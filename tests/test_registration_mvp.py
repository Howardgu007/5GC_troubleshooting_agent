import json
import tempfile
import unittest
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path

import httpx2
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from free5gc_agent.__main__ import investigate
from free5gc_agent.ollama_summary import OllamaClient
from free5gc_agent.registration import read_registration
from free5gc_agent.spec_mcp import SearchResult, SpecMcpClient


FIXTURE = Path(__file__).resolve().parents[1] / "examples" / "amf-registration-auth-failure.log"
MCP_URL = "http://127.0.0.1:8765/mcp"
OLLAMA_URL = "http://127.0.0.1:11434"
MODEL = "qwen3.5:9b"
DOCX_SHA256 = "7525655589b2afbf913a3194f9970b01989d35eeca26250266ddf155370499ba"
CAUSE_LINE = "[WARN][AMF][GMM][AMF_UE_NGAP_ID:21] Authentication Failure 5GMM Cause: Synch Failure\n"


def result_for(version="17.15.0"):
    return {
        "schema_version": 1,
        "spec_id": "23.502",
        "release": 17,
        "resolved_version": version,
        "hits": [{
            "spec_id": "23.502",
            "release": 17,
            "version": version,
            "clause": "4.2.2.2.2",
            "title": "General Registration",
            "excerpt": "Test excerpt about the registration procedure.",
            "source_url": "https://www.3gpp.org/ftp/Specs/archive/23_series/23.502/23502-hf0.zip",
            "document": "23502-hf0.docx",
            "document_sha256": DOCX_SHA256,
        }],
    }


class RegistrationTests(unittest.TestCase):
    def test_reads_example(self):
        events, assessment = read_registration(FIXTURE)
        self.assertEqual([event.line for event in events], [1, 2, 3])
        self.assertEqual("authentication_failure_observed", assessment.outcome)
        self.assertEqual(3, assessment.observed_at)

    def test_ignores_events_from_another_ue(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "amf.log"
            log.write_text(FIXTURE.read_text(encoding="utf-8") +
                           "\n[INFO][AMF][GMM][AMF_UE_NGAP_ID:22] Send Registration Accept\n",
                           encoding="utf-8")
            events, assessment = read_registration(log)
        self.assertEqual(3, len(events))
        self.assertEqual("authentication_failure_observed", assessment.outcome)

    def test_nas_cause_retains_the_failure_and_original_cause_lines(self):
        trace = FIXTURE.read_text(encoding="utf-8")
        trace += CAUSE_LINE.replace("ID:21", "ID:22") + CAUSE_LINE
        trace += "[INFO][AMF][GMM][AMF_UE_NGAP_ID:21] Send Authentication Reject\n"
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "amf.log"
            log.write_text(trace, encoding="utf-8")
            _, assessment = read_registration(log)
        self.assertEqual(6, assessment.observed_at)
        self.assertEqual(
            {"cause": "synchronization_failure", "line": 5, "failure_line": 3},
            assessment.to_payload()["nas_5gmm_cause"],
        )

    def test_missing_or_ambiguous_nas_cause_is_withheld(self):
        trace = FIXTURE.read_text(encoding="utf-8")
        prefix = "".join(trace.splitlines(keepends=True)[:2])
        request = trace.splitlines(keepends=True)[1]
        cases = (
            (trace + CAUSE_LINE.replace("ID:21", "ID:22"), "authentication_failure_observed"),
            (prefix + CAUSE_LINE, "registration_outcome_unknown"),
            (trace + CAUSE_LINE + request, "registration_outcome_unknown"),
            (trace + CAUSE_LINE + CAUSE_LINE.replace("Synch Failure", "Mac Failure"),
             "authentication_failure_observed"),
            (trace + CAUSE_LINE.replace("Synch Failure", "Unsupported diagnostic text"),
             "authentication_failure_observed"),
        )
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "amf.log"
            for content, outcome in cases:
                with self.subTest(content=content):
                    log.write_text(content, encoding="utf-8")
                    _, assessment = read_registration(log)
                    self.assertEqual(outcome, assessment.outcome)
                    self.assertIsNone(assessment.nas_5gmm_cause)

    def test_structured_ids_keep_another_ues_completion_out_of_the_attempt(self):
        prefix = "[INFO][AMF][Gmm][amf_ue_ngap_id:RU:1,AU:"
        own = prefix + "11(3GPP)][supi:SUPI:] "
        other = prefix + "12(3GPP)][supi:REDACTED] "
        trace = (
            f"{own}Handle Registration Request\n"
            f"{own}Send Authentication Request\n"
            f"{other}Handle Registration Complete\n"
        )
        accept = f"{own}Send Registration Accept\n"
        cases = (
            ("", "registration_outcome_unknown", [1, 2], 1),
            (accept, "registration_accept_sent", [1, 2, 4], 4),
            (accept + f"{own}Handle Registration Complete\n", "registration_complete_observed", [1, 2, 4, 5], 5),
        )
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "amf.log"
            for terminal_event, outcome, lines, observed_at in cases:
                with self.subTest(outcome=outcome):
                    log.write_text(trace + terminal_event, encoding="utf-8")
                    events, assessment = read_registration(log)
                    self.assertEqual(lines, [event.line for event in events])
                    self.assertEqual(outcome, assessment.outcome)
                    self.assertEqual(observed_at, assessment.observed_at)

    def test_rejects_unscoped_logs(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "amf.log"
            for content in ("[INFO][AMF][GMM] Send Authentication Request\n", FIXTURE.read_text() * 2):
                with self.subTest(content=content):
                    log.write_text(content, encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, "exactly one"):
                        read_registration(log)


class MVPTests(unittest.IsolatedAsyncioTestCase):
    async def run_pipeline(
        self, spec_result=None, *, spec_error=None, summary_lines=None, model_status=200, show_progress=False,
        log_path=FIXTURE, selection_overrides=None,
    ):
        server = MCPServer("3GPP test endpoint")
        requested = []
        ollama_calls = []

        @server.tool()
        def search_3gpp_clauses(spec_id: str, scope: dict, query: str, limit: int) -> SearchResult:
            requested.append((spec_id, scope, query, limit))
            if spec_error is not None:
                raise ToolError(spec_error)
            return SearchResult.model_validate(spec_result if spec_result is not None else result_for())

        def mock_ollama(request: httpx2.Request):
            ollama_calls.append(request.url.path)
            if request.url.path == "/api/tags":
                return httpx2.Response(model_status, json={"models": [{"name": MODEL}]})
            self.assertEqual("/api/chat", request.url.path)
            payload = json.loads(request.content)
            self.assertEqual(MODEL, payload["model"])
            self.assertFalse(payload["stream"])
            prompt = json.loads(payload["messages"][1]["content"])
            self.assertEqual(DOCX_SHA256, prompt["spec_evidence"]["document_sha256"])
            self.assertNotIn("AMF_UE_NGAP_ID", payload["messages"][1]["content"])
            summary = {
                "outcome": prompt["assessment"]["outcome"],
                "observation_lines": summary_lines if summary_lines is not None else [1, 3],
                "clause": "4.2.2.2.2",
            }
            if selection_overrides:
                summary.update(selection_overrides)
            return httpx2.Response(200, json={"done": True, "message": {"content": json.dumps(summary)}})

        app = server.streamable_http_app(stateless_http=True, json_response=True)
        observations, assessment = read_registration(log_path)
        async with (
            app.router.lifespan_context(app),
            httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app)) as mcp_http,
            httpx2.AsyncClient(transport=httpx2.MockTransport(mock_ollama)) as ollama_http,
        ):
            report = await investigate(
                log_path.name, observations, assessment, "17.15.0",
                SpecMcpClient(mcp_http, MCP_URL), OllamaClient(ollama_http, OLLAMA_URL, MODEL),
                show_progress=show_progress,
            )
        self.assertEqual([("23.502", {"mode": "version", "version": "17.15.0"}, "4.2.2.2.2", 1)], requested)
        return report, ollama_calls

    async def test_mcp_connection_error_preserves_cause(self):
        def refuse(request: httpx2.Request):
            raise httpx2.ConnectError("Connection refused", request=request)

        async with httpx2.AsyncClient(transport=httpx2.MockTransport(refuse)) as http:
            lookup = await SpecMcpClient(http, MCP_URL).registration_clause("17.15.0")

        self.assertEqual("unavailable", lookup.status)
        self.assertIn(MCP_URL, lookup.error)
        self.assertIn("ConnectError: Connection refused", lookup.error)
        self.assertNotIn("ExceptionGroup", lookup.error)
        self.assertIsNone(lookup.evidence)

    async def test_complete_registration_report(self):
        with redirect_stderr(StringIO()) as stderr:
            report, calls = await self.run_pipeline(show_progress=True)
        progress = stderr.getvalue()
        self.assertIn("TS 23.502 V17.15.0", progress)
        self.assertIn("4.2.2.2.2，正在等待 Ollama", progress)
        self.assertEqual(["/api/tags", "/api/chat"], calls)
        self.assertEqual("complete", report["status"])
        self.assertEqual("authentication_failure_observed", report["assessment"]["outcome"])
        self.assertEqual("undetermined", report["evidence_gap"]["root_cause"])
        self.assertIn("5GMM", report["evidence_gap"]["next_evidence"])
        self.assertEqual(DOCX_SHA256, report["normative_evidence"][0]["document_sha256"])
        self.assertEqual([1, 3], report["explanation"]["observation_lines"])

    async def test_nas_cause_and_neutral_root_cause_are_rendered_from_log_evidence(self):
        trace = FIXTURE.read_text(encoding="utf-8") + CAUSE_LINE
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "amf.log"
            log.write_text(trace, encoding="utf-8")
            report, _ = await self.run_pipeline(log_path=log, summary_lines=[1, 3, 4])
            missing_citation, _ = await self.run_pipeline(log_path=log, summary_lines=[1, 3])
        self.assertEqual("complete", report["status"])
        self.assertEqual("synchronization_failure", report["assessment"]["nas_5gmm_cause"]["cause"])
        self.assertEqual("undetermined", report["evidence_gap"]["root_cause"])
        self.assertIn("AUSF/UDM", report["evidence_gap"]["next_evidence"])
        self.assertNotIn("NAS", report["evidence_gap"]["next_evidence"])
        self.assertIn("第 4 行", report["explanation"]["summary_zh"])
        self.assertIn("同步失败", report["explanation"]["summary_zh"])
        self.assertEqual("UNVERIFIED_SUMMARY_REFERENCES", missing_citation["ollama"]["error"])
        self.assertNotIn("explanation", missing_citation)

    async def test_withholding_failure_event_leaves_the_outcome_unknown(self):
        lines = FIXTURE.read_text(encoding="utf-8").splitlines(keepends=True)
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "amf.log"
            log.write_text("".join(lines[:2]), encoding="utf-8")
            report, _ = await self.run_pipeline(model_status=503, log_path=log)
        self.assertEqual("registration_outcome_unknown", report["assessment"]["outcome"])
        self.assertEqual([1, 2], [item["line"] for item in report["observations"]])
        self.assertEqual("undetermined", report["evidence_gap"]["root_cause"])
        self.assertIn("same AMF UE", report["evidence_gap"]["next_evidence"])

    async def test_empty_and_out_of_scope_evidence_skip_llm(self):
        empty = dict(result_for(), hits=[])
        wrong_hit = result_for()
        wrong_hit["hits"][0]["version"] = "17.16.0"
        for evidence, status in ((empty, "empty"), (result_for("17.16.0"), "invalid_response"),
                                 (wrong_hit, "invalid_response")):
            with self.subTest(status=status):
                report, calls = await self.run_pipeline(evidence)
                self.assertEqual([], calls)
                self.assertEqual(status, report["mcp"]["status"])
                self.assertEqual("partial", report["status"])
                self.assertEqual([], report["normative_evidence"])

    async def test_tool_error_and_ollama_unavailable_leave_observations(self):
        spec_error, calls = await self.run_pipeline(spec_error="VERSION_NOT_INDEXED")
        self.assertEqual([], calls)
        self.assertEqual("VERSION_NOT_INDEXED", spec_error["mcp"]["error"])
        model_error, calls = await self.run_pipeline(model_status=503)
        self.assertEqual(["/api/tags"], calls)
        self.assertEqual("partial", model_error["status"])
        self.assertEqual("OLLAMA_HTTP_503", model_error["ollama"]["error"])
        self.assertEqual(3, len(model_error["observations"]))
        self.assertEqual(1, len(model_error["normative_evidence"]))

    async def test_rejects_unknown_summary_reference(self):
        report, _ = await self.run_pipeline(summary_lines=[3, 99])
        self.assertEqual("partial", report["status"])
        self.assertEqual("UNVERIFIED_SUMMARY_REFERENCES", report["ollama"]["error"])
        self.assertNotIn("explanation", report)

    async def test_rejects_model_outcome_override_or_unverified_prose(self):
        cases = (
            ({"outcome": "registration_complete_observed"}, "UNVERIFIED_SUMMARY_OUTCOME"),
            ({"summary_zh": "已确认某个根因。"}, "INVALID_OLLAMA_RESPONSE"),
        )
        for override, error in cases:
            with self.subTest(override=override):
                report, _ = await self.run_pipeline(selection_overrides=override)
                self.assertEqual("partial", report["status"])
                self.assertEqual("authentication_failure_observed", report["assessment"]["outcome"])
                self.assertEqual("undetermined", report["evidence_gap"]["root_cause"])
                self.assertEqual(error, report["ollama"]["error"])
                self.assertNotIn("explanation", report)
