"""Inject report mutations and source outages against a real four-domain replay."""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from copy import deepcopy
from pathlib import Path

from replay_four_domains import ALTERNATE_AMF_COMMIT, CASE, CORPUS, LOG, ROOT, SPEC_VERSION, require, run_case


def run_audit(args, report: Path, log: Path, corpus: Path) -> dict:
    process = subprocess.run([
        sys.executable, "-B", "-m", "free5gc_agent.audit_report",
        "--report", str(report), "--case", str(CASE), "--log", str(log), "--log-origin", "synthetic",
        "--version", SPEC_VERSION, "--mcp-url", args.mcp_url,
        "--free5gc-repo", str(args.free5gc_repo.resolve()), "--amf-repo", str(args.amf_repo.resolve()),
        "--history-cases", str(corpus),
    ], cwd=ROOT, capture_output=True, encoding="utf-8", timeout=60,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    require(process.returncode in (0, 1) and bool(process.stdout), process.stderr)
    result = json.loads(process.stdout)
    require(result["report_sha256"] == hashlib.sha256(report.read_bytes()).hexdigest(),
            "Audit must bind the verdict to the exact report bytes.")
    require(process.returncode == (0 if result["status"] == "references_verified" else 1),
            "Audit exit status must match the review decision.")
    return result


def audit_replays(args) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        log = directory / LOG.name
        lines = LOG.read_bytes().splitlines()
        # A real cause line in the input with the same text and an unrelated UE ID.
        other_ue = lines[3].replace(b"NGAP_ID:21]", b"NGAP_ID:22]")
        require(other_ue != lines[3], "Wrong-UE fixture must use a different UE.")
        log.write_bytes(b"\n".join([*lines, other_ue]) + b"\n")
        control = run_case(args, CASE, log, CORPUS, SPEC_VERSION)
        require(control["assessment"]["nas_5gmm_cause"]["line"] == 4, "Unexpected original cause location.")
        require(len(control["historical_evidence"]) == 2, "Expected two historical cases.")
        subprocess.run(
            ["git", "-C", str(args.amf_repo), "cat-file", "-e", f"{ALTERNATE_AMF_COMMIT}^{{commit}}"],
            check=True, timeout=10,
        )
        report = directory / "report.json"
        result = {}

        def check(name: str, document: dict, expected: dict, *, source_log=log, corpus=CORPUS) -> None:
            report.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
            audit = result[name] = run_audit(args, report, source_log, corpus)
            require(audit["status"] == ("needs_review" if expected else "references_verified"), name)
            observed = {key: value for key, value in audit["checks"].items() if value["status"] != "verified"}
            require(audit["checks"].keys() == {"case", "log", "spec", "code", "history"}, "Missing audit check.")
            require(observed == expected, f"{name}: expected {expected}, got {observed}")

        check("control", control, {})

        wrong_log = deepcopy(control)
        wrong_log["assessment"]["nas_5gmm_cause"]["line"] = 5
        check("wrong-ue-log-line", wrong_log, {
            "log": {"status": "mismatch", "paths": ["$.assessment.nas_5gmm_cause.line"]},
        })

        wrong_version = deepcopy(control)
        wrong_version["normative_evidence"][0]["version"] = "17.14.0"
        check("wrong-spec-version", wrong_version, {
            "spec": {"status": "mismatch", "paths": ["$.normative_evidence[0].version"]},
        })

        wrong_excerpt = deepcopy(control)
        wrong_excerpt["normative_evidence"][0]["excerpt"] += " Modified text."
        check("wrong-spec-excerpt", wrong_excerpt, {
            "spec": {"status": "mismatch", "paths": ["$.normative_evidence[0].excerpt"]},
        })

        wrong_commit = deepcopy(control)
        wrong_commit["implementation_evidence"][0]["commit"] = ALTERNATE_AMF_COMMIT
        check("wrong-amf-commit", wrong_commit, {
            "code": {"status": "mismatch", "paths": ["$.implementation_evidence[0].commit"]},
        })

        wrong_runtime = deepcopy(wrong_commit)
        wrong_runtime["case"]["runtime"]["amf_commit"] = ALTERNATE_AMF_COMMIT
        check("self-consistent-wrong-runtime", wrong_runtime, {
            "case": {"status": "mismatch", "paths": ["$.case.runtime.amf_commit"]},
            "code": {"status": "mismatch", "paths": ["$.implementation_evidence[0].commit"]},
        })

        wrong_history = deepcopy(control)
        cases = wrong_history["historical_evidence"]
        cases[0]["case"]["source"][0]["url"] = cases[1]["case"]["source"][0]["url"]
        check("wrong-historical-source", wrong_history, {
            "history": {"status": "mismatch", "paths": ["$.historical_evidence[0].case.source[0].url"]},
        })

        check("history-unavailable", control, {
            "history": {"status": "source_unavailable", "reason": "HISTORY_FILE_UNREADABLE",
                        "source_status": "unavailable"},
        }, corpus=directory / "missing.jsonl")

        check("log-unavailable", control, {
            "log": {"status": "source_unavailable", "reason": "LOG_UNREADABLE", "source_status": "unavailable"},
            "code": {"status": "source_unavailable", "reason": "LOG_REQUIRED_FOR_CODE_BINDING",
                     "source_status": "dependency_unavailable"},
            "history": {"status": "source_unavailable", "reason": "LOG_REQUIRED_FOR_APPLICABILITY",
                        "source_status": "dependency_unavailable"},
        }, source_log=directory / "missing.log")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mcp-url", default="http://127.0.0.1:8765/mcp")
    parser.add_argument("--free5gc-repo", type=Path, required=True)
    parser.add_argument("--amf-repo", type=Path, required=True)
    parser.add_argument("--out", type=Path, help="Write per-scenario audit results as JSON.")
    args = parser.parse_args()
    results = audit_replays(args)
    if args.out:
        args.out.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for name, audit in results.items():
        affected = ", ".join(f"{area}={check['status']}" for area, check in audit["checks"].items()
                             if check["status"] != "verified")
        print(f"{name}: {audit['status']} ({affected or 'all checks verified'})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
