#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
image=${1:?Usage: bash deploy/smoke.sh LOCAL_IMAGE}
image_id=$(docker image inspect --format '{{.Id}}' "$image")
report=$(mktemp)
trap 'rm -f "$report"' EXIT

docker run --rm --network none --pull never --entrypoint git "$image_id" --version
status=0
docker run --rm --network none --pull never "$image_id" \
    --case examples/amf-registration-case.json \
    --log examples/amf-registration-sync-failure.log --log-origin synthetic \
    --history-cases examples/public-fault-cases.jsonl >"$report" || status=$?
if [[ $status != 2 ]]; then
    cat "$report" >&2
    printf 'Expected CLI exit 2 for a partial report, got %s\n' "$status" >&2
    exit 1
fi

python3 - "$report" <<'PY'
import hashlib
import json
import sys
from pathlib import Path

report = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
fixture = Path("examples/amf-registration-sync-failure.log")
assert report["status"] == "partial", report
assert report["case"]["case_id"] == "AMF-DEMO-001", report
assert report["log_source"] == {
    "file": fixture.name,
    "sha256": hashlib.sha256(fixture.read_bytes()).hexdigest(),
    "origin": "synthetic",
}, report
assert report["assessment"]["nas_5gmm_cause"] == {
    "cause": "synchronization_failure",
    "line": 4,
    "failure_line": 3,
}, report
assert report["history"]["status"] == "found" and report["historical_evidence"], report
assert report["mcp"]["status"] == "unavailable" and not report["normative_evidence"], report
assert report["evidence_gap"]["root_cause"] == "undetermined", report
print("PASS Agent image, fixture provenance, and missing-MCP degradation")
PY
