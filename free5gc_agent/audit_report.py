"""Verify a four-domain registration report against independently supplied sources."""

import argparse
import asyncio
import hashlib
import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path

import httpx2

from .case_history import lookup_history
from .case_input import LOG_ORIGINS, CaseInput, read_case
from .code_evidence import lookup_amf_source
from .registration import load_registration_trace
from .spec_mcp import VERSION_PATTERN, SpecMcpClient, endpoint


MAX_REPORT_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True)
class AuditSources:
    case: CaseInput
    log: Path
    log_origin: str
    version: str
    free5gc_repo: Path
    amf_repo: Path
    history_cases: Path


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Report JSON contains duplicate object keys.")
    return result


def _reject_constant(_: str) -> None:
    raise ValueError("Report JSON contains a non-finite number.")


def read_report(path: Path) -> tuple[dict, str]:
    with path.open("rb") as stream:
        raw = stream.read(MAX_REPORT_BYTES + 1)
    if len(raw) > MAX_REPORT_BYTES:
        raise ValueError("Provide a report no larger than 8 MiB.")
    report = json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    if not isinstance(report, dict):
        raise ValueError("Expected a report JSON object.")
    return report, hashlib.sha256(raw).hexdigest()


def _differences(actual: object, expected: object, path: str) -> list[str]:
    if type(actual) is not type(expected):
        return [path]
    if isinstance(expected, dict):
        differences = [path] if actual.keys() - expected.keys() else []
        for key, value in expected.items():
            field = f"{path}.{key}"
            differences.extend(_differences(actual[key], value, field) if key in actual else [field])
        return differences
    if isinstance(expected, list):
        if len(actual) != len(expected):
            return [path]
        return [
            field for index, (item, value) in enumerate(zip(actual, expected, strict=True))
            for field in _differences(item, value, f"{path}[{index}]")
        ]
    return [] if actual == expected else [path]


def _check(report: dict, expected: dict) -> dict:
    paths = []
    for key, value in expected.items():
        path = f"$.{key}"
        paths.extend(_differences(report[key], value, path) if key in report else [path])
    return {"status": "mismatch" if paths else "verified", "paths": paths}


def _unavailable(reason: str, source_status: str) -> dict:
    return {"status": "source_unavailable", "reason": reason, "source_status": source_status}


async def audit(report: dict, sources: AuditSources, spec: SpecMcpClient) -> dict:
    checks = {"case": _check(report, {"case": sources.case.model_dump(mode="json", exclude_none=True)})}
    clause = await spec.registration_clause(sources.version)
    if clause.evidence is None:
        checks["spec"] = _unavailable(clause.error or "SPEC_REFERENCE_UNAVAILABLE", clause.status)
    else:
        checks["spec"] = _check(report, {
            "spec_version": sources.version, "normative_evidence": [clause.evidence.model_dump()],
            "mcp": {"status": clause.status, "error": clause.error},
        })

    try:
        trace = load_registration_trace(sources.log)
    except (OSError, ValueError) as exc:
        checks["log"] = _unavailable(
            "LOG_UNREADABLE" if isinstance(exc, OSError) else "LOG_INVALID", "unavailable",
        )
        checks["code"] = _unavailable("LOG_REQUIRED_FOR_CODE_BINDING", "dependency_unavailable")
        checks["history"] = _unavailable("LOG_REQUIRED_FOR_APPLICABILITY", "dependency_unavailable")
    else:
        checks["log"] = _check(report, {
            "log": sources.log.name,
            "log_source": {"file": sources.log.name, "sha256": trace.sha256, "origin": sources.log_origin},
            "observations": [asdict(item) for item in trace.observations],
            "assessment": trace.assessment.to_payload(),
        })
        code = lookup_amf_source(sources.free5gc_repo, sources.amf_repo, sources.case.runtime, trace.assessment)
        if code.status in ("found", "skipped_missing_anchor"):
            checks["code"] = _check(report, {
                "implementation_evidence": [asdict(code.evidence)] if code.evidence else [],
                "code": {"status": code.status, "error": code.error},
            })
        else:
            checks["code"] = _unavailable(code.error or "CODE_REFERENCE_UNAVAILABLE", code.status)

        history = lookup_history(sources.history_cases, sources.case, trace.assessment)
        if history.status in ("found", "empty"):
            checks["history"] = _check(report, {
                "historical_evidence": history.evidence,
                "history": {"status": history.status, "error": history.error,
                            "corpus": sources.history_cases.name, "corpus_sha256": history.corpus_sha256},
            })
        else:
            checks["history"] = _unavailable(history.error or "HISTORY_REFERENCE_UNAVAILABLE", history.status)
    verified = all(check["status"] == "verified" for check in checks.values())
    return {"schema_version": 1, "status": "references_verified" if verified else "needs_review", "checks": checks}


async def _run(report: dict, sources: AuditSources, mcp_url: str) -> dict:
    async with httpx2.AsyncClient(timeout=8.0, trust_env=False) as http:
        return await audit(report, sources, SpecMcpClient(http, mcp_url))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", required=True, type=Path, help="Registration report JSON to audit.")
    parser.add_argument("--case", required=True, type=Path, help="Trusted registration case JSON.")
    parser.add_argument("--log", required=True, type=Path, help="Trusted AMF log attachment.")
    parser.add_argument("--log-origin", choices=LOG_ORIGINS, default="user_supplied")
    parser.add_argument("--free5gc-repo", required=True, type=Path, help="Trusted local free5GC Git repository.")
    parser.add_argument("--amf-repo", required=True, type=Path, help="Trusted local AMF Git repository.")
    parser.add_argument("--history-cases", required=True, type=Path, help="Trusted historical JSONL corpus.")
    parser.add_argument("--version", default="17.15.0", help="Trusted TS 23.502 version.")
    parser.add_argument("--mcp-url", type=endpoint, default="http://127.0.0.1:8765/mcp")
    args = parser.parse_args()
    if len(args.version) > 32 or not re.fullmatch(VERSION_PATTERN, args.version):
        parser.error("--version must be a full TS 23.502 version, for example 17.15.0.")
    try:
        case = read_case(args.case)
        report, report_sha256 = read_report(args.report)
    except (OSError, ValueError, RecursionError) as exc:
        parser.error(f"Could not read audit inputs: {exc}")
    sources = AuditSources(
        case, args.log, args.log_origin, args.version, args.free5gc_repo, args.amf_repo, args.history_cases,
    )
    result = asyncio.run(_run(report, sources, args.mcp_url))
    result["report_sha256"] = report_sha256
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["status"] == "references_verified" else 1


if __name__ == "__main__":
    raise SystemExit(main())
