import hashlib
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from free5gc_agent.__main__ import main
from free5gc_agent.spec_mcp import ClauseEvidence, SpecLookup
from test_registration_mvp import result_for


EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
CASE = EXAMPLES / "amf-registration-case.json"
FAILURE = EXAMPLES / "amf-registration-sync-failure.log"
LOOKUP = SpecLookup("found", ClauseEvidence.model_validate(result_for()["hits"][0]))


class CaseIntakeTests(unittest.TestCase):
    def run_cli(self, *args, lookup=LOOKUP):
        stdout, stderr = StringIO(), StringIO()
        with (patch.object(sys, "argv", ["free5gc_agent", *map(str, args)]),
              patch("free5gc_agent.__main__.SpecMcpClient.registration_clause", return_value=lookup) as mcp,
              patch("free5gc_agent.__main__.OllamaClient") as ollama,
              redirect_stdout(stdout), redirect_stderr(stderr)):
            try:
                code = main()
            except SystemExit as exc:
                code = exc.code
            ollama.assert_not_called()
        return code, stdout.getvalue(), stderr.getvalue(), mcp.await_count

    def test_same_case_changes_assessment_when_log_evidence_is_added_or_removed(self):
        original = FAILURE.read_bytes()
        with tempfile.TemporaryDirectory() as directory:
            truncated = Path(directory) / FAILURE.name
            truncated.write_bytes(b"".join(original.splitlines(keepends=True)[:2]))
            reports = []
            for log in (None, FAILURE, truncated):
                options = ["--case", CASE]
                if log is not None:
                    options += ["--log", log, "--log-origin", "synthetic"]
                code, stdout, stderr, mcp_calls = self.run_cli(*options)
                self.assertEqual(2, code, stderr)
                self.assertEqual(1, mcp_calls)
                reports.append(json.loads(stdout))

        missing, attached, withheld = reports
        for report in reports:
            self.assertEqual("AMF-DEMO-001", report["case"]["case_id"])
            self.assertEqual("17.15.0", report["normative_evidence"][0]["version"])
            self.assertEqual("undetermined", report["evidence_gap"]["root_cause"])
        self.assertEqual([], missing["observations"])
        self.assertIsNone(missing["log_source"])
        self.assertEqual({"outcome": "registration_outcome_unknown"}, missing["assessment"])
        self.assertEqual("skipped_missing_log", missing["ollama"]["status"])
        self.assertIn("Registration Request", missing["evidence_gap"]["next_evidence"])
        self.assertEqual("skipped_no_model", attached["ollama"]["status"])
        self.assertEqual("authentication_failure_observed", attached["assessment"]["outcome"])
        self.assertEqual({"cause": "synchronization_failure", "line": 4, "failure_line": 3},
                         attached["assessment"]["nas_5gmm_cause"])
        self.assertEqual({"file": FAILURE.name, "sha256": hashlib.sha256(original).hexdigest(),
                          "origin": "synthetic"}, attached["log_source"])
        self.assertEqual([1, 2], [item["line"] for item in withheld["observations"]])
        self.assertEqual({"outcome": "registration_outcome_unknown", "observed_at": 1},
                         withheld["assessment"])
        self.assertNotEqual(attached["log_source"]["sha256"], withheld["log_source"]["sha256"])

    def test_no_attachment_returns_report_when_mcp_is_unavailable(self):
        code, stdout, _, mcp_calls = self.run_cli(
            "--case", CASE, lookup=SpecLookup("unavailable", error="test offline"),
        )
        self.assertEqual(2, code)
        self.assertEqual(1, mcp_calls)
        report = json.loads(stdout)
        self.assertEqual("unavailable", report["mcp"]["status"])
        self.assertEqual([], report["normative_evidence"])
        self.assertEqual("undetermined", report["evidence_gap"]["root_cause"])

    def test_invalid_case_and_bad_attachment_are_input_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "missing.log"
            invalid = Path(directory) / "invalid.log"
            invalid.write_bytes(b"\xff")
            options = (
                (("--case", CASE, "--log", missing), "Could not read AMF log"),
                (("--case", CASE, "--log", invalid), "Invalid AMF log"),
                (("--case", CASE, "--log", CASE), "exactly one AMF Handle Registration Request"),
                (("--case", CASE, "--log-origin", "synthetic"), "--log-origin requires"),
            )
            for args, error in options:
                with self.subTest(error=error):
                    code, stdout, stderr, mcp_calls = self.run_cli(*args)
                    self.assertEqual(2, code)
                    self.assertIn(error, stderr)
                    self.assertEqual("", stdout)
                    self.assertEqual(0, mcp_calls)

    def test_case_rejects_empty_description_and_backward_time_window(self):
        case = json.loads(CASE.read_text(encoding="utf-8"))
        window = case["time_window"]
        reversed_window = {"start": window["end"], "end": window["start"]}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "case.json"
            for changes, field in (({"description": " "}, "description"),
                                   ({"time_window": reversed_window}, "time_window")):
                with self.subTest(field=field):
                    path.write_text(json.dumps(case | changes), encoding="utf-8")
                    code, stdout, stderr, mcp_calls = self.run_cli("--case", path)
                    self.assertEqual(2, code)
                    self.assertEqual("", stdout)
                    self.assertIn("Invalid case", stderr)
                    self.assertIn(field, stderr)
                    self.assertEqual(0, mcp_calls)
