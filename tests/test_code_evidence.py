import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from copy import deepcopy
from dataclasses import replace
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from free5gc_agent import audit_report
from free5gc_agent.registration import read_registration
from test_case_intake import CASE, FAILURE, LOOKUP, run_cli


HANDLER = "internal/gmm/handler.go"
LOG_STATEMENT = 'ue.GmmLog.Warn("Authentication Failure 5GMM Cause: Synch Failure")'
GIT = shutil.which("git")


@unittest.skipUnless(GIT, "Git is required for source evidence tests")
class CodeEvidenceTests(unittest.TestCase):
    @classmethod
    def git(cls, repository, *args):
        return subprocess.run(
            [GIT, "-C", str(repository), "-c", "user.name=Test",
             "-c", "user.email=test@example.invalid", "-c", f"core.hooksPath={cls.hooks}",
             *args],
            capture_output=True, encoding="utf-8", check=True, timeout=10,
        ).stdout.strip()

    @classmethod
    def setUpClass(cls):
        sandbox = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.amf_repo = sandbox / "amf"
        cls.free5gc_repo = sandbox / "free5gc"
        cls.hooks = sandbox / "empty-hooks"
        cls.hooks.mkdir()
        for repo in (cls.amf_repo, cls.free5gc_repo):
            repo.mkdir()
            cls.git(repo, "init", "-q", "--object-format=sha1")

        handler = cls.amf_repo / HANDLER
        handler.parent.mkdir(parents=True)
        fixture = (
            "package gmm\n\n"
            "func HandleAuthenticationFailure(ue *UE, cause uint8) {\n"
            "    switch cause {\n"
            "    case ie.Cause5GMM_SynchFailure:\n"
            f"        {LOG_STATEMENT}\n"
            "    }\n}\n"
        )
        handler.write_text(fixture, encoding="utf-8")
        cls.git(cls.amf_repo, "add", "--", HANDLER)
        cls.git(cls.amf_repo, "commit", "-qm", "AMF fixture")
        cls.amf_commit = cls.git(cls.amf_repo, "rev-parse", "HEAD")
        handler.write_text("// Alternate version moves the anchor.\n" + fixture, encoding="utf-8")
        cls.git(cls.amf_repo, "commit", "-qam", "Alternate AMF fixture")
        cls.alternate_commit = cls.git(cls.amf_repo, "rev-parse", "HEAD")

        cls.git(cls.free5gc_repo, "update-index", "--add", "--cacheinfo", f"160000,{cls.amf_commit},NFs/amf")
        cls.git(cls.free5gc_repo, "commit", "-qm", "Pin the AMF gitlink")
        cls.free5gc_commit = cls.git(cls.free5gc_repo, "rev-parse", "HEAD")

    def setUp(self):
        self.sandbox = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.case = self.sandbox / "case.json"

    def write_case(self, *, runtime=True, amf_commit=None):
        case = json.loads(CASE.read_bytes())
        case.pop("runtime", None)
        if runtime:
            case["runtime"] = {
                "implementation": "free5gc", "free5gc_commit": self.free5gc_commit,
                "amf_commit": amf_commit or self.amf_commit,
            }
        self.case.write_text(json.dumps(case), encoding="utf-8")

    def report(self, *, log=FAILURE, amf_repo=None, history=None):
        args = ["--case", self.case, "--free5gc-repo", self.free5gc_repo,
                "--amf-repo", amf_repo or self.amf_repo]
        if log:
            args += ["--log", log, "--log-origin", "synthetic"]
        if history is not None:
            args += ["--history-cases", history]
        exit_code, stdout, stderr, mcp_calls = run_cli(*args)
        self.assertEqual(2, exit_code, stderr)
        self.assertEqual(1, mcp_calls, stderr)
        return json.loads(stdout)

    def test_cli_reports_the_pinned_blob_even_when_checkout_is_at_a_later_commit(self):
        self.write_case()
        report = self.report()
        self.assertEqual({"status": "found", "error": None}, report["code"])
        self.assertEqual([{
            "repository": "free5gc/amf", "commit": self.amf_commit, "path": HANDLER,
            "line": 6, "excerpt": LOG_STATEMENT,
            "branch": "Cause5GMM_SynchFailure", "log_line": 4,
        }], report["implementation_evidence"])
        self.assertEqual("undetermined", report["evidence_gap"]["root_cause"])

    def test_cli_rejects_wrong_existing_amf_commit_without_losing_other_evidence(self):
        self.write_case()
        correct = self.report()
        self.write_case(amf_commit=self.alternate_commit)
        mismatch = self.report()
        self.assertEqual({"status": "version_mismatch", "error": "AMF_GITLINK_MISMATCH"}, mismatch["code"])
        self.assertEqual([], mismatch["implementation_evidence"])
        for name in ("assessment", "observations", "normative_evidence", "evidence_gap"):
            self.assertEqual(correct[name], mismatch[name])

    def test_cli_skips_source_claim_when_cause_or_runtime_is_missing(self):
        self.write_case(runtime=False)
        report = self.report()
        self.assertEqual("skipped_missing_runtime", report["code"]["status"])
        self.assertEqual([], report["implementation_evidence"])
        self.write_case()
        for log in (None, CASE.parent / "amf-registration-auth-failure.log"):
            with self.subTest(log=log):
                report = self.report(log=log)
                self.assertEqual("skipped_missing_anchor", report["code"]["status"])
                self.assertEqual([], report["implementation_evidence"])

    def test_cli_degrades_on_unavailable_git_without_losing_observation(self):
        self.write_case()
        report = self.report(amf_repo=self.sandbox / "unavailable")
        self.assertEqual({"status": "unavailable", "error": "GIT_READ_FAILED"}, report["code"])
        self.assertEqual([], report["implementation_evidence"])
        self.assertEqual("synchronization_failure", report["assessment"]["nas_5gmm_cause"]["cause"])
        self.assertEqual("found", report["mcp"]["status"])

    def test_independent_verifier_rejects_modified_reference_fields(self):
        from free5gc_agent.case_input import read_case
        from free5gc_agent.code_evidence import CodeEvidence, verify_amf_source

        self.write_case()
        runtime = read_case(self.case).runtime
        _, assessment = read_registration(FAILURE)
        cause = assessment.nas_5gmm_cause
        reference = CodeEvidence(**self.report()["implementation_evidence"][0])
        self.assertTrue(verify_amf_source(self.amf_repo, runtime, cause, reference))
        for altered in (
            replace(reference, line=7), replace(reference, excerpt="Invented excerpt"),
            replace(reference, commit=self.alternate_commit), replace(reference, log_line=3),
        ):
            with self.subTest(altered=altered):
                self.assertFalse(verify_amf_source(self.amf_repo, runtime, cause, altered))

    def test_four_domain_audit_cli_accepts_control_and_rejects_wrong_version_or_commit(self):
        self.write_case()
        history = CASE.with_name("public-fault-cases.jsonl")
        control = self.report(history=history)
        for domain in ("observations", "normative_evidence", "implementation_evidence", "historical_evidence"):
            self.assertTrue(control[domain], domain)

        wrong_version = deepcopy(control)
        wrong_version["normative_evidence"][0]["version"] = "17.14.0"
        wrong_commit = deepcopy(control)
        wrong_commit["implementation_evidence"][0]["commit"] = self.alternate_commit
        report_path = self.sandbox / "four-domain-report.json"
        argv = [
            "audit_report", "--report", report_path, "--case", self.case, "--log", FAILURE,
            "--log-origin", "synthetic", "--free5gc-repo", self.free5gc_repo,
            "--amf-repo", self.amf_repo, "--history-cases", history,
            "--version", LOOKUP.evidence.version,
        ]
        for name, document, domain, location in (
            ("control", control, None, None),
            ("wrong-version", wrong_version, "spec", "$.normative_evidence[0].version"),
            ("wrong-commit", wrong_commit, "code", "$.implementation_evidence[0].commit"),
        ):
            with self.subTest(name=name):
                raw = json.dumps(document, ensure_ascii=False).encode("utf-8")
                report_path.write_bytes(raw)
                output = StringIO()
                with (patch.object(sys, "argv", list(map(str, argv))),
                      patch.object(audit_report.SpecMcpClient, "registration_clause", return_value=LOOKUP) as mcp,
                      redirect_stdout(output)):
                    code = audit_report.main()
                mcp.assert_awaited_once_with(LOOKUP.evidence.version)
                result = json.loads(output.getvalue())
                self.assertEqual(hashlib.sha256(raw).hexdigest(), result["report_sha256"])
                self.assertEqual(0 if domain is None else 1, code)
                self.assertEqual("references_verified" if domain is None else "needs_review", result["status"])
                expected = {key: {"status": "verified", "paths": []}
                            for key in ("case", "log", "spec", "code", "history")}
                if domain is not None:
                    expected[domain] = {"status": "mismatch", "paths": [location]}
                self.assertEqual(expected, result["checks"])
