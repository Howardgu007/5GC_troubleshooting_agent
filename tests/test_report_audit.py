import tempfile
import unittest
from pathlib import Path

from free5gc_agent.audit_report import _check, read_report


class AuditReportTests(unittest.TestCase):
    def test_comparison_requires_exact_json_types_and_present_fields(self):
        actual = {"observations": [{"line": True}], "assessment": {"outcome": "observed"}}
        expected = {"observations": [{"line": 1}], "assessment": {"outcome": "observed", "observed_at": 1}}
        self.assertEqual(_check(actual, expected), {
            "status": "mismatch", "paths": ["$.observations[0].line", "$.assessment.observed_at"],
        })

    def test_report_rejects_ambiguous_json(self):
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "report.json"
            for raw, message in (
                (b'{"assessment":{"observed_at":1,"observed_at":2}}', "duplicate object keys"),
                (b'{"assessment":{"observed_at":NaN}}', "non-finite number"),
                (b'[]', "Expected a report JSON object"),
            ):
                with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, message):
                    report.write_bytes(raw)
                    read_report(report)
