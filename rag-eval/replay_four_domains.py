"""Check evidence isolation on the real case CLI with a local spec MCP and pinned repos."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"
CASE = EXAMPLES / "amf-registration-case.json"
LOG = EXAMPLES / "amf-registration-sync-failure.log"
CORPUS = EXAMPLES / "public-fault-cases.jsonl"
SPEC_VERSION = "17.15.0"
DOCUMENT_SHA256 = "7525655589b2afbf913a3194f9970b01989d35eeca26250266ddf155370499ba"
ALTERNATE_AMF_COMMIT = "e677956010827159394054e4af490ca564dc9ebc"


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def run_case(args, case: Path, log: Path, corpus: Path, version: str) -> dict:
    command = [
        sys.executable, "-B", "-m", "free5gc_agent", "--case", str(case), "--log", str(log),
        "--log-origin", "synthetic", "--version", version, "--mcp-url", args.mcp_url,
        "--free5gc-repo", str(args.free5gc_repo.resolve()), "--amf-repo", str(args.amf_repo.resolve()),
        "--history-cases", str(corpus),
    ]
    process = subprocess.run(
        command, cwd=ROOT, capture_output=True, encoding="utf-8", timeout=35,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    require(process.returncode == 2 and bool(process.stdout), process.stderr.strip())
    report = json.loads(process.stdout)
    require(report["status"] == "partial", "Expected a structured partial report.")
    require(report["evidence_gap"]["root_cause"] == "undetermined",
            "Synthetic replay is missing definitive root-cause evidence.")
    return report


def preserve_fields(reference: dict, changed: dict, *fields: str) -> None:
    for field in fields:
        require(changed[field] == reference[field], f"Independent evidence changed: {field}.")


def replay(args) -> dict:
    run = {}
    run["control"] = control = run_case(args, CASE, LOG, CORPUS, SPEC_VERSION)
    require(control["assessment"]["nas_5gmm_cause"]["line"] == 4, "Missing the NAS cause reference.")
    norm = control["normative_evidence"]
    require(len(norm) == 1 and (norm[0]["version"], norm[0]["document_sha256"]) == (SPEC_VERSION, DOCUMENT_SHA256),
            "Control must use the pinned TS 23.502 document from the actual MCP service.")
    code = control["implementation_evidence"]
    require(len(code) == 1 and code[0]["commit"] == control["case"]["runtime"]["amf_commit"]
            and code[0]["line"] == 2251 and code[0]["log_line"] == 4,
            "Control must use the pinned AMF source reference.")
    cases = {entry["case"]["id"]: entry["applicability"]["status"] for entry in control["historical_evidence"]}
    require(cases.get("F01") == "not_applicable" and cases.get("F07") == "reference_only",
            "Control must retain the history applicability distinctions.")

    with tempfile.TemporaryDirectory() as scratch:
        directory = Path(scratch)
        truncated = directory / "cause-withheld.log"
        truncated.write_bytes(b"".join(LOG.read_bytes().splitlines(keepends=True)[:3]))
        mismatch = directory / "conflicting-amf-commit.json"
        case = json.loads(CASE.read_bytes())
        case["runtime"]["amf_commit"] = ALTERNATE_AMF_COMMIT
        mismatch.write_text(json.dumps(case), encoding="utf-8")

        run["cause-withheld"] = withheld = run_case(args, CASE, truncated, CORPUS, SPEC_VERSION)
        require(withheld["assessment"] == {"outcome": "authentication_failure_observed", "observed_at": 3},
                "Withholding the cause must preserve the underlying observed failure.")
        require(withheld["code"]["status"] == "skipped_missing_anchor" and not withheld["implementation_evidence"],
                "Withholding the cause must withdraw the source claim.")
        require(all(hit["applicability"]["status"] != "applicable" for hit in withheld["historical_evidence"]),
                "A case must have a supported cause to be marked applicable.")
        preserve_fields(control, withheld, "normative_evidence")

        run["amf-commit-conflict"] = wrong_code = run_case(args, mismatch, LOG, CORPUS, SPEC_VERSION)
        require(wrong_code["code"]["error"] == "AMF_GITLINK_MISMATCH" and not wrong_code["implementation_evidence"],
                "The wrong AMF commit must withdraw the source reference.")
        preserve_fields(control, wrong_code, "observations", "assessment", "normative_evidence",
                        "historical_evidence", "evidence_gap")

        run["spec-version-unavailable"] = missing_spec = run_case(args, CASE, LOG, CORPUS, "17.99.0")
        require(missing_spec["mcp"] == {"status": "tool_error", "error": "VERSION_NOT_INDEXED"}
                and not missing_spec["normative_evidence"],
                "An unindexed version must produce no clause reference.")
        preserve_fields(control, missing_spec, "observations", "assessment", "implementation_evidence",
                        "historical_evidence", "evidence_gap")

        run["history-unavailable"] = missing_history = run_case(args, CASE, LOG, directory / "missing.jsonl", SPEC_VERSION)
        require(missing_history["history"]["status"] == "unavailable" and not missing_history["historical_evidence"],
                "A missing case corpus must produce no historical references.")
        preserve_fields(control, missing_history, "observations", "assessment", "normative_evidence",
                        "implementation_evidence", "evidence_gap")

    return run


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mcp-url", default="http://127.0.0.1:8765/mcp")
    parser.add_argument("--free5gc-repo", type=Path, required=True)
    parser.add_argument("--amf-repo", type=Path, required=True)
    parser.add_argument("--out", type=Path, help="Write validated per-replay CLI reports as JSON.")
    args = parser.parse_args()
    reports = replay(args)
    if args.out:
        args.out.write_text(json.dumps(reports, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for name, report in reports.items():
        print(f"{name}: {report['assessment']['outcome']}, "
              f"mcp={report['mcp']['status']}, code={report['code']['status']}, history={report['history']['status']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
