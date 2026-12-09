import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from test_case_intake import CASE, EXAMPLES, FAILURE, run_cli


PUBLIC_CORPUS = EXAMPLES / "public-fault-cases.jsonl"


def record(case_id, **changes):
    return {
        "id": case_id,
        "implementation": "free5gc",
        "version": "v4.3.0",
        "stage": "authentication",
        "authentication_protocol": "5gs_nas",
        "nas_cause": "synchronization_failure",
        "evidence_date": "2026-01-01",
        "title": "AMF synchronization failure",
        "observed": "Synthetic fixture of an authentication failure with Synch Failure.",
        "anchors": ["Synch Failure", "AMF"],
        "resolution": "A historical operator reported recovery.",
        "evidence_status": "reported_recovery",
        "limit": "Synthetic test record.",
        "source": [{"url": "https://example.invalid/history", "locator": "Sample comment"}],
        **changes,
    }


class HistoricalCaseTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.case = self.directory / "case.json"
        self.corpus = self.directory / "history.jsonl"
        case = json.loads(CASE.read_bytes())
        case["software_version"] = "4.3.0"
        case["description"] = "AMF 报鉴权同步失败。"
        self.case.write_text(json.dumps(case, ensure_ascii=False), encoding="utf-8")

    def write_records(self, *records):
        raw = b"\n".join(json.dumps(item, ensure_ascii=False).encode("utf-8") for item in records) + b"\n"
        self.corpus.write_bytes(raw)
        return hashlib.sha256(raw).hexdigest()

    def report(self, *, corpus=None, log=FAILURE):
        options = ["--case", self.case, "--history-cases", corpus or self.corpus]
        if log:
            options += ["--log", log, "--log-origin", "synthetic"]
        code, out, err, calls = run_cli(*options)
        self.assertEqual(2, code, err)
        self.assertEqual(1, calls)
        return json.loads(out)

    def test_cli_filters_implementation_and_stage_and_preserves_current_root_cause(self):
        corpus_sha = self.write_records(
            record("OPEN5GS", implementation="open5gs"),
            record("OTHER-STAGE", stage="session_establishment"),
            record("APPLICABLE"),
        )
        report = self.report()
        self.assertEqual("found", report["history"]["status"])
        self.assertEqual(corpus_sha, report["history"]["corpus_sha256"])
        items = report["historical_evidence"]
        self.assertEqual(["APPLICABLE"], [item["case"]["id"] for item in items])
        self.assertEqual({"status": "applicable", "reasons": []}, items[0]["applicability"])
        self.assertEqual(3, items[0]["corpus_line"])
        self.assertEqual("https://example.invalid/history", items[0]["case"]["source"][0]["url"])
        self.assertEqual("authentication_failure_observed", report["assessment"]["outcome"])
        self.assertEqual("undetermined", report["evidence_gap"]["root_cause"])
        self.assertEqual("found", report["mcp"]["status"])

    def test_cli_keeps_wrong_version_and_protocol_as_explicitly_inapplicable(self):
        self.write_records(
            record("OLD", version="v3.0.6"),
            record("WLAN", version="v4.3.0", authentication_protocol="wlan_eap"),
            record("MAC", nas_cause="mac_failure"),
        )
        report = self.report()
        evidence = {item["case"]["id"]: item["applicability"] for item in report["historical_evidence"]}
        self.assertEqual({"status": "not_applicable", "reasons": ["software_version_mismatch"]}, evidence["OLD"])
        self.assertEqual({"status": "not_applicable", "reasons": ["authentication_protocol_mismatch"]},
                         evidence["WLAN"])
        self.assertEqual({"status": "not_applicable", "reasons": ["nas_cause_mismatch"]}, evidence["MAC"])
        self.assertEqual("undetermined", report["evidence_gap"]["root_cause"])

    def test_cli_requires_observation_and_version_for_historical_applicability(self):
        self.write_records(record("PINNED"), record("UNVERSIONED", version=None))
        no_log = self.report(log=None)
        self.assertEqual([], no_log["observations"])
        self.assertTrue(no_log["historical_evidence"])
        for item in no_log["historical_evidence"]:
            self.assertEqual("reference_only", item["applicability"]["status"])
            self.assertIn("current_authentication_not_observed", item["applicability"]["reasons"])
        observed = self.report()
        unversioned = next(item for item in observed["historical_evidence"] if item["case"]["id"] == "UNVERSIONED")
        self.assertEqual("reference_only", unversioned["applicability"]["status"])
        self.assertIn("historical_version_unknown", unversioned["applicability"]["reasons"])

    def test_bundled_cases_report_observations_and_history_with_distinct_statuses(self):
        report = self.report(corpus=PUBLIC_CORPUS)
        evidence = {item["case"]["id"]: item for item in report["historical_evidence"]}
        self.assertEqual("unresolved", evidence["F01"]["case"]["evidence_status"])
        self.assertEqual("not_applicable", evidence["F01"]["applicability"]["status"])
        self.assertEqual("reference_only", evidence["F07"]["applicability"]["status"])
        self.assertEqual("undetermined", report["evidence_gap"]["root_cause"])

    def test_cli_preserves_local_and_normative_evidence_when_history_is_bad(self):
        missing = self.report()
        self.assertEqual("unavailable", missing["history"]["status"])
        self.write_records(record("DUP"), record("DUP"))
        invalid = self.report()
        self.assertEqual("invalid_corpus", invalid["history"]["status"])
        self.write_records(record("VALID", anchors=["unrelated"], title="Different case",
                                  observed="An unrelated event.", stage="management"))
        empty = self.report()
        self.assertEqual("empty", empty["history"]["status"])
        for report in (missing, invalid, empty):
            self.assertEqual("authentication_failure_observed", report["assessment"]["outcome"])
            self.assertEqual("found", report["mcp"]["status"])
            self.assertEqual([], report["historical_evidence"])
