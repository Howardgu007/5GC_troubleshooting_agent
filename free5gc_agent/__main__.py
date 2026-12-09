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

from .ollama_summary import OllamaClient
from .registration import Observation, RegistrationAssessment, read_registration
from .spec_mcp import VERSION_PATTERN, SpecMcpClient


NEXT_EVIDENCE = {
    "authentication_failure_observed": "NAS 5GMM cause and correlated AUSF/UDM logs for the same AMF UE.",
    "registration_accept_sent": "Registration Complete or UE-side registration status for the same AMF UE.",
    "registration_outcome_unknown": "Later AMF events or UE-side registration status for the same AMF UE.",
}


async def investigate(
    log_name: str, observations: list[Observation], assessment: RegistrationAssessment,
    version: str, spec: SpecMcpClient, ollama: OllamaClient, *, show_progress: bool = False,
) -> dict:
    if show_progress:
        print(f"正在查询 3GPP MCP，TS 23.502 V{version}", file=sys.stderr, flush=True)
    lookup = await spec.registration_clause(version)
    report = {
        "status": "partial",
        "log": log_name,
        "spec_version": version,
        "observations": [asdict(obs) for obs in observations],
        "assessment": asdict(assessment),
        "normative_evidence": [],
        "mcp": {"status": lookup.status, "error": lookup.error},
        "ollama": {"status": "skipped_missing_spec_evidence", "model": ollama.model},
    }
    if next_evidence := NEXT_EVIDENCE.get(assessment.outcome):
        report["evidence_gap"] = {"root_cause": "undetermined", "next_evidence": next_evidence}
    if lookup.evidence is None:
        return report
    report["normative_evidence"] = [lookup.evidence.model_dump()]
    if show_progress:
        print(f"已取得条款 {lookup.evidence.clause}，正在等待 Ollama（{ollama.model}）生成摘要。",
              file=sys.stderr, flush=True)
    summary = await ollama.summarize(observations, assessment, lookup.evidence)
    report["ollama"] = {"status": summary.status, "model": ollama.model, "error": summary.error}
    if summary.explanation is not None:
        report["explanation"] = summary.explanation.model_dump()
        report["status"] = "complete"
    return report


async def run(args, observations, assessment) -> dict:
    async with httpx2.AsyncClient(timeout=8.0, trust_env=False) as http:
        return await investigate(
            args.log.name, observations, assessment, args.version,
            SpecMcpClient(http, args.mcp_url),
            OllamaClient(http, args.ollama_url, args.model),
            show_progress=True,
        )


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
    parser.add_argument("--log", type=Path, required=True, help="Single-attempt AMF registration log slice.")
    parser.add_argument("--version", default="17.15.0", help="Pinned TS 23.502 version.")
    parser.add_argument("--mcp-url", type=endpoint, default="http://127.0.0.1:8765/mcp")
    parser.add_argument("--ollama-url", type=endpoint, default="http://127.0.0.1:11434")
    parser.add_argument("--model", default=os.environ.get("OLLAMA_MODEL"), help="Installed Ollama model tag.")
    args = parser.parse_args()
    if not args.model or not args.model.strip():
        parser.error("Set --model to a locally installed Ollama model tag.")
    args.model = args.model.strip()
    if len(args.version) > 32 or not re.fullmatch(VERSION_PATTERN, args.version):
        parser.error("--version must be a full TS 23.502 version, for example 17.15.0.")
    try:
        observations, assessment = read_registration(args.log)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    report = asyncio.run(run(args, observations, assessment))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["status"] == "complete" else 2


if __name__ == "__main__":
    raise SystemExit(main())
