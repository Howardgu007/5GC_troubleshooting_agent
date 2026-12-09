"""Run the free5GC registration troubleshooting MVP."""

import argparse
import asyncio
import json
import os
import re
import sys
from dataclasses import asdict
from pathlib import Path
from urllib.parse import urlsplit

import httpx2

from .case_history import lookup_history
from .case_input import LOG_ORIGINS, CaseInput, read_case
from .code_evidence import lookup_amf_source
from .ollama_summary import OllamaClient
from .registration import Observation, RegistrationAssessment, RegistrationTrace, load_registration_trace
from .spec_mcp import VERSION_PATTERN, SpecMcpClient


async def investigate(
    log_name: str | None, observations: list[Observation], assessment: RegistrationAssessment | None,
    version: str, spec: SpecMcpClient, ollama: OllamaClient | None, *, show_progress: bool = False,
) -> dict:
    if show_progress:
        print(f"正在查询 3GPP MCP，TS 23.502 V{version}", file=sys.stderr, flush=True)
    lookup = await spec.registration_clause(version)
    report = {
        "status": "partial",
        "log": log_name,
        "spec_version": version,
        "observations": [asdict(obs) for obs in observations],
        "assessment": assessment.to_payload() if assessment else {"outcome": "registration_outcome_unknown"},
        "normative_evidence": [],
        "mcp": {"status": lookup.status, "error": lookup.error},
        "ollama": {"status": "skipped_missing_spec_evidence", "model": ollama.model if ollama else None},
    }
    if assessment is None:
        report["evidence_gap"] = {
            "root_cause": "undetermined", "reason": "log_not_provided",
            "next_evidence": "Provide the AMF log with the Registration Request and subsequent events for this attempt.",
        }
        report["ollama"]["status"] = "skipped_missing_log"
    elif next_evidence := assessment.next_evidence():
        report["evidence_gap"] = {"root_cause": "undetermined", "next_evidence": next_evidence}
    if lookup.evidence is None:
        return report
    report["normative_evidence"] = [lookup.evidence.model_dump()]
    if assessment is None:
        return report
    if ollama is None:
        report["ollama"]["status"] = "skipped_no_model"
        return report
    if show_progress:
        print(f"已取得条款 {lookup.evidence.clause}，正在等待 Ollama（{ollama.model}）生成摘要。",
              file=sys.stderr, flush=True)
    summary = await ollama.summarize(observations, assessment, lookup.evidence)
    report["ollama"] = {"status": summary.status, "model": ollama.model, "error": summary.error}
    if summary.explanation is not None:
        report["explanation"] = summary.explanation.model_dump()
        report["status"] = "complete"
    return report


async def run(args: argparse.Namespace, case: CaseInput | None, trace: RegistrationTrace | None) -> dict:
    async with httpx2.AsyncClient(timeout=8.0, trust_env=False) as http:
        ollama = OllamaClient(http, args.ollama_url, args.model) if trace and args.model else None
        report = await investigate(
            args.log.name if trace else None, trace.observations if trace else [],
            trace.assessment if trace else None, args.version,
            SpecMcpClient(http, args.mcp_url),
            ollama,
            show_progress=True,
        )
    if case is not None:
        report["case"] = case.model_dump(mode="json", exclude_none=True)
        report["log_source"] = {
            "file": args.log.name, "sha256": trace.sha256, "origin": args.log_origin or "user_supplied",
        } if trace is not None else None
        if args.free5gc_repo is not None:
            source = lookup_amf_source(
                args.free5gc_repo, args.amf_repo, case.runtime, trace.assessment if trace else None,
            )
            report["code"] = {"status": source.status, "error": source.error}
            report["implementation_evidence"] = [asdict(source.evidence)] if source.evidence else []
        if args.history_cases is not None:
            history = lookup_history(args.history_cases, case, trace.assessment if trace else None)
            report["history"] = {
                "status": history.status, "error": history.error, "corpus": args.history_cases.name,
                "corpus_sha256": history.corpus_sha256,
            }
            report["historical_evidence"] = history.evidence
    return report


def endpoint(value: str) -> str:
    try:
        url = urlsplit(value)
        valid = (url.scheme in ("http", "https") and url.hostname and url.username is None
                 and not url.query and not url.fragment and url.port != 0)
    except ValueError:
        valid = False
    if not valid:
        raise argparse.ArgumentTypeError("Use an HTTP(S) URL with a host and no credentials or query.")
    return value


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", type=Path, help="Registration case JSON with an optional AMF log attachment.")
    parser.add_argument("--log", type=Path, help="Single-attempt AMF registration log slice.")
    parser.add_argument("--log-origin", choices=LOG_ORIGINS, help="Declared origin of a case log attachment.")
    parser.add_argument("--free5gc-repo", type=Path, help="Local free5GC Git repository for the case's runtime pin.")
    parser.add_argument("--amf-repo", type=Path, help="Local free5GC AMF Git repository for source evidence.")
    parser.add_argument("--history-cases", type=Path, help="Local JSONL corpus of historical case summaries.")
    parser.add_argument("--version", default="17.15.0", help="Pinned TS 23.502 version.")
    parser.add_argument("--mcp-url", type=endpoint, default="http://127.0.0.1:8765/mcp")
    parser.add_argument("--ollama-url", type=endpoint, default="http://127.0.0.1:11434")
    parser.add_argument("--model", help="Installed Ollama model tag. Optional with --case.")
    args = parser.parse_args()
    if args.case is None and args.log is None:
        parser.error("Provide --case or --log.")
    if args.log_origin and (args.case is None or args.log is None):
        parser.error("--log-origin requires both --case and --log.")
    if args.history_cases is not None and args.case is None:
        parser.error("--history-cases requires --case.")
    if args.free5gc_repo is not None or args.amf_repo is not None:
        if args.case is None or args.free5gc_repo is None or args.amf_repo is None:
            parser.error("Source evidence requires --case, --free5gc-repo and --amf-repo together.")
    if args.case is None and args.model is None:
        args.model = os.environ.get("OLLAMA_MODEL")
    if args.model is not None:
        args.model = args.model.strip()
    if args.model == "" or (args.case is None and args.model is None):
        parser.error("Set --model to a locally installed Ollama model tag.")
    if len(args.version) > 32 or not re.fullmatch(VERSION_PATTERN, args.version):
        parser.error("--version must be a full TS 23.502 version, for example 17.15.0.")
    try:
        case = read_case(args.case) if args.case is not None else None
    except OSError as exc:
        parser.error(f"Could not read case: {exc}")
    except ValueError as exc:
        parser.error(f"Invalid case: {exc}")
    try:
        trace = load_registration_trace(args.log) if args.log is not None else None
    except OSError as exc:
        parser.error(f"Could not read AMF log: {exc}")
    except ValueError as exc:
        parser.error(f"Invalid AMF log: {exc}")
    report = asyncio.run(run(args, case, trace))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["status"] == "complete" else 2


if __name__ == "__main__":
    raise SystemExit(main())
