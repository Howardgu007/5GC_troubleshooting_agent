"""Development checks against a disposable, explicitly configured PostgreSQL."""

import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient
from psycopg import connect

from free5gc_agent.investigation.api import MAX_BODY, create_app
from free5gc_agent.investigation.contracts import Actor, CaseInput, RunInput, Search, ToolResult
from free5gc_agent.investigation.planner import Completion
from free5gc_agent.investigation.store import Limits, RunStore
from free5gc_agent.investigation.tools import TOOL_VERSION, SealedMaterialTool
from free5gc_agent.investigation.worker import Worker

TEST_DSN = os.environ.get("AMF_INVESTIGATION_TEST_DSN")
TOKEN = "fixture-owner-credential-000"
OTHER_TOKEN = "fixture-reader-credential-000"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


class ScriptedPlanner:
    binding = {"model": "script", "digest": "fixture", "prompt_sha256": "fixture"}

    def __init__(self, *, invalid=False):
        self.invalid = invalid
        self.calls = 0
        self.contexts = []

    def propose(self, context, *, timeout, output_tokens):
        self.calls += 1
        self.contexts.append(context)
        if self.invalid:
            return Completion('{"action":{"kind":"search","target":"extra"}}', 40, 15)
        goal = {"key": "g1", "question": context["case"]["description"]}
        seen = context["observations"]
        hypotheses = []
        if not seen:
            action = {"kind": "search", "objective": "g1", "reason": "look for the correlated event",
                      "search": {"domain": "log", "term": "associated"}}
        elif seen[-1]["status"] != "found":
            action = {"kind": "request_input", "objective": "g1", "reason": "correlated event missing",
                      "question": "Provide the log slice for the same attempt."}
        elif seen[-1]["query"]["domain"] == "log":
            action = {"kind": "search", "objective": "g1", "reason": "check the associated code path",
                      "search": {"domain": "source", "term": "handler"}}
        else:
            action = {"kind": "finish", "objective": "g1", "reason": "report the evidence and uncertainty"}
            hypotheses = [{"key": "h1", "objective": "g1", "explanation": "The handler may explain the event.",
                           "supports": [seen[0]["evidence"][0]["id"], seen[1]["evidence"][0]["id"]]}]
        return Completion(json.dumps({"objectives": [goal], "hypotheses": hypotheses, "action": action}), 80, 45)


class MissingLog(SealedMaterialTool):
    def search(self, snapshot, request, *, timeout):
        if request.domain == "log":
            return ToolResult(status="needs_input")
        return super().search(snapshot, request, timeout=timeout)


class RepeatingPlanner(ScriptedPlanner):
    def propose(self, context, *, timeout, output_tokens):
        return super().propose({**context, "observations": []}, timeout=timeout, output_tokens=output_tokens)


class PlannedSearches:
    binding = ScriptedPlanner.binding

    def __init__(self, queries, *, cite_after_first=False):
        self.queries = iter(queries)
        self.cite_after_first = cite_after_first

    def propose(self, context, *, timeout, output_tokens):
        search = next(self.queries, None)
        action = {"kind": "finish", "objective": "case", "reason": "summarize the evidence"}
        if search is not None:
            domain, term = search
            action.update(kind="search", search={"domain": domain, "term": term})
        hypotheses = []
        if self.cite_after_first and context["observations"]:
            evidence = context["observations"][0]["evidence"][0]
            hypotheses = [{
                "key": "cause", "objective": "case", "explanation": "The peer may have failed.",
                "supports": [evidence["id"]],
            }]
        return Completion(json.dumps({"action": action, "hypotheses": hypotheses}), 80, 45)


def fixture(description="Connection stalled after a signaling event", label=None):
    return {
        "description": description,
        "source_revision": "fixture-r1",
        "label": label,
        "materials": [
            {"material_id": "log-line", "domain": "log", "locator": "fixture:L14",
             "text": "associated signaling event for attempt A"},
            {"material_id": "code-line", "domain": "source", "locator": "synthetic-commit:handler.go:12",
             "text": "handler checks whether the event is complete"},
        ],
    }


class SearchTests(unittest.TestCase):
    def test_narrative_fallback_preserves_exact_match_domain_and_identifiers(self):
        case = fixture()
        case["materials"] = [
            {"material_id": key, "domain": domain, "locator": key, "text": text}
            for key, domain, text in (
                ("log-a", "log", "The configuration update for CT-17 was rejected."),
                ("log-b", "log", "Configuration update rejected for CT-18."),
                ("log-c", "log", "Configuration update accepted."),
                ("source-a", "source", "AMF configuration update was rejected."),
            )
        ]
        snapshot = CaseInput.model_validate(case)
        tool = SealedMaterialTool()
        for term, expected in (
            ("configuration update rejected", ["log-b"]),
            ("the configuration was rejected", ["log-a", "log-b"]),
            ("CT-17", ["log-a"]),
            ("CT-19", []),
            ("configuration rejected 17", []),
        ):
            with self.subTest(term=term):
                result = tool.search(snapshot, Search(domain="log", term=term), timeout=1)
                self.assertEqual(result.material_ids, expected)


@unittest.skipUnless(TEST_DSN, "set AMF_INVESTIGATION_TEST_DSN to a disposable database")
class RuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.store = RunStore(TEST_DSN)
        cls.store.migrate()
        # A restarted API can open an already migrated database.
        cls.store.migrate()

    def setUp(self):
        self.actor = Actor(tenant="fixture", user="operator")
        self.client = TestClient(create_app(
            self.store, {TOKEN: self.actor, OTHER_TOKEN: Actor(tenant="fixture", user="other")},
            ScriptedPlanner.binding,
        ))

    def post(self, path, body, key=None):
        headers = {**AUTH, **({"Idempotency-Key": key} if key else {})}
        return self.client.post(path, json=body, headers=headers)

    def seed(self, body=None):
        response = self.post("/v1/investigation-cases", body or fixture())
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def submit(self, data, key):
        response = self.post("/v1/investigations", data, key)
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()["run_id"]

    def drain(self, planner, tool=None):
        worker = Worker(self.store, planner, tool)
        for _ in range(15):
            if not worker.once():
                return
        self.fail("worker failed to terminate investigation")

    def read(self, run_id, path="/replay"):
        response = self.client.get(f"/v1/investigations/{run_id}{path}", headers=AUTH)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_same_revision_different_observation_and_supplement(self):
        request = self.seed()
        full_run = self.submit(request, "paired-present")
        present = ScriptedPlanner()
        self.drain(present)
        missing_run = self.submit(request, "paired-missing")
        missing = ScriptedPlanner()
        self.drain(missing, MissingLog())
        full = self.read(full_run)
        gap = self.read(missing_run)
        self.assertEqual(full["run"]["revision_id"], gap["run"]["revision_id"])
        self.assertEqual(present.contexts[0], missing.contexts[0])
        self.assertEqual([event["kind"] for event in full["events"]], ["plan", "search", "plan", "search", "plan"])
        self.assertEqual(full["report"]["content"]["objectives"]["g1"]["diagnosis"], "candidate")
        self.assertEqual(gap["run"]["status"], "awaiting_input")
        self.assertEqual(len(gap["events"]), 3)
        self.assertEqual(gap["run"]["state"]["clarification"]["objective"], "g1")
        self.assertEqual(self.read(full_run), full)

        revision_request = {"expected_parent_revision": request["revision_id"],
                            "snapshot": {**fixture(), "source_revision": "fixture-r2"}}
        revision_url = f"/v1/investigation-cases/{request['case_id']}/revisions"
        revision = self.post(revision_url, revision_request, "supplement")
        self.assertEqual(revision.status_code, 201, revision.text)
        self.assertEqual(self.post(revision_url, revision_request, "supplement").json(), revision.json())
        successor_request = {**revision.json(), "prior_run_id": missing_run}
        successor = self.submit(successor_request, "successor")
        self.assertEqual(self.post("/v1/investigations", successor_request, "successor").json()["run_id"], successor)
        self.assertEqual(self.post("/v1/investigations", successor_request, "other-successor").status_code, 409)
        self.assertEqual(self.read(missing_run, "")["stop_reason"], "superseded_input")
        self.drain(ScriptedPlanner())

    def test_replacement_case_and_idempotency(self):
        request = self.seed(fixture("Unexpected peer signaling after a configuration change", "unknown"))
        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(executor.map(lambda _: self.post("/v1/investigations", request, "replay"), range(2)))
        self.assertEqual(sorted(response.status_code for response in responses), [200, 202])
        run_id = responses[0].json()["run_id"]
        self.assertEqual(responses[1].json()["run_id"], run_id)
        other = self.client.get(f"/v1/investigations/{run_id}", headers={"Authorization": f"Bearer {OTHER_TOKEN}"})
        self.assertEqual(other.status_code, 404)
        conflict = self.post("/v1/investigations", {**request, "prior_run_id": run_id}, "replay")
        self.assertEqual(conflict.status_code, 409)
        self.drain(ScriptedPlanner())
        self.assertEqual(self.read(run_id, "")["status"], "completed")

    def test_budget_capacity_and_payload_boundaries(self):
        self.store = RunStore(TEST_DSN, Limits(max_live_runs=1, max_plans=1))
        self.client = TestClient(create_app(self.store, {TOKEN: self.actor}, ScriptedPlanner.binding))
        request = self.seed()
        run_id = self.submit(request, "capacity")
        oversized = self.client.post("/v1/investigation-cases", headers=AUTH, content=b"a" * (MAX_BODY + 1))
        self.assertEqual(oversized.status_code, 413)
        other = self.seed()
        self.assertEqual(self.post("/v1/investigations", other, "new").status_code, 503)
        self.assertEqual(self.post("/v1/investigations", request, "capacity").status_code, 200)
        planner = ScriptedPlanner()
        self.drain(planner)
        run = self.read(run_id)
        self.assertEqual(planner.calls, 1)
        self.assertEqual(run["run"]["stop_reason"], "model_budget")
        self.assertEqual([attempt["kind"] for attempt in run["attempts"]], ["plan", "search"])
        self.assertTrue(run["report"]["content"]["objectives"]["g1"]["evidence"])

    def test_invalid_plan_never_dispatches_a_tool(self):
        run_id = self.submit(self.seed(), "invalid")
        self.drain(ScriptedPlanner(invalid=True))
        record = self.read(run_id)
        self.assertEqual(record["run"]["stop_reason"], "invalid_plan")
        self.assertEqual([attempt["kind"] for attempt in record["attempts"]], ["plan"])

    def test_missing_source_blocks_repeated_dispatch_and_asks_for_material(self):
        request = self.seed()
        run_id = self.submit(request, "missing-source")
        self.drain(RepeatingPlanner(), MissingLog())
        result = self.read(run_id)
        self.assertEqual(result["run"]["status"], "awaiting_input")
        self.assertEqual(result["run"]["stop_reason"], "source_needs_input")
        self.assertEqual([attempt["kind"] for attempt in result["attempts"]], ["plan", "search", "plan"])
        revision = self.post(f"/v1/investigation-cases/{request['case_id']}/revisions", {
            "expected_parent_revision": request["revision_id"],
            "snapshot": {**fixture(), "source_revision": "fixture-supplement"},
        }, "repeated-source-supplement").json()
        self.submit({**revision, "prior_run_id": run_id}, "repeated-source-successor")
        self.drain(ScriptedPlanner())

    def test_duplicate_material_reuses_evidence_and_parks_with_a_clarification(self):
        run_id = self.submit(self.seed(), "duplicate-material")
        self.drain(PlannedSearches([("log", "associated"), ("log", "signaling"), ("log", "event")]))
        replay = self.read(run_id)
        observations = replay["run"]["state"]["observations"]
        first, second = observations
        self.assertEqual(first["new_evidence_ids"], [first["evidence"][0]["id"]])
        self.assertEqual(second["evidence"], first["evidence"])
        self.assertEqual(second["new_evidence_ids"], [])
        self.assertEqual(replay["run"]["status"], "awaiting_input")
        self.assertEqual(replay["run"]["stop_reason"], "no_new_evidence")
        self.assertEqual(replay["events"][-1]["record"]["rejected_action"], "no_new_evidence")
        self.assertEqual(len(replay["report"]["content"]["objectives"]["case"]["evidence"]), 1)
        self.assertEqual(sum(row["kind"] == "search" for row in replay["attempts"]), 2)

    def test_source_only_claim_requests_log_and_supplement_replaces_run(self):
        original = fixture()
        original["materials"] = [original["materials"][1]]
        seeded = self.seed(original)
        run_id = self.submit(seeded, "source-only")
        self.drain(PlannedSearches([("source", "handler")], cite_after_first=True))
        replay = self.read(run_id)
        self.assertEqual(replay["run"]["status"], "awaiting_input")
        self.assertEqual(replay["run"]["stop_reason"], "incident_log_needed")
        self.assertIn("attempt identifier", replay["run"]["state"]["clarification"]["question"])
        self.assertIn("cause", replay["run"]["state"]["hypotheses"])
        report = replay["report"]["content"]["objectives"]["case"]
        self.assertEqual(report["diagnosis"], "undetermined")
        self.assertEqual(report["claims"], [])
        self.assertIn({"hypothesis_id": "cause", "reason": "missing_incident_log"}, report["gaps"])

        revision_url = f"/v1/investigation-cases/{seeded['case_id']}/revisions"
        revision = self.post(revision_url, {
            "expected_parent_revision": seeded["revision_id"],
            "snapshot": {**fixture(), "source_revision": "with-incident-log"},
        }, "supply-incident-log")
        self.assertEqual(revision.status_code, 201, revision.text)
        successor_body = {**revision.json(), "prior_run_id": run_id}
        successor = self.submit(successor_body, "from-source-only")
        self.assertEqual(self.post("/v1/investigations", successor_body, "from-source-only").json(),
                         {"run_id": successor})
        self.drain(ScriptedPlanner())
        followup = self.read(successor)
        self.assertEqual(followup["run"]["revision_id"], revision.json()["revision_id"])
        self.assertEqual(followup["run"]["prior_run_id"], run_id)
        self.assertEqual(self.read(run_id, "")["stop_reason"], "superseded_input")
        self.assertEqual(followup["report"]["content"]["objectives"]["g1"]["diagnosis"], "candidate")

    def test_search_budget_parks_without_creating_an_extra_attempt(self):
        limits = Limits(max_searches=1)
        self.store = RunStore(TEST_DSN, limits)
        self.client = TestClient(create_app(self.store, {TOKEN: self.actor}, ScriptedPlanner.binding))
        run_id = self.submit(self.seed(), "search-budget")
        self.drain(PlannedSearches([("source", "handler"), ("log", "associated")]))
        replay = self.read(run_id)
        self.assertEqual(replay["run"]["status"], "awaiting_input")
        self.assertEqual(replay["run"]["stop_reason"], "search_budget")
        self.assertIn("authorized log or trace", replay["run"]["state"]["clarification"]["question"])
        self.assertEqual([row["kind"] for row in replay["attempts"]], ["plan", "search", "plan"])

    def test_dispatched_unknown_blocks_redispatch_and_late_result(self):
        run_id = self.submit(self.seed(), "interrupted")
        job = self.store.claim(ScriptedPlanner.binding, TOOL_VERSION)
        self.assertEqual(str(job.run_id), run_id)
        self.assertTrue(self.store.dispatch(job))
        with connect(TEST_DSN) as connection:
            connection.execute("UPDATE agent_investigation.tasks SET lease_until=clock_timestamp()-interval '1 second' WHERE run_id=%s", (job.run_id,))
        self.assertIsNone(self.store.claim(ScriptedPlanner.binding, TOOL_VERSION))
        interrupted = self.read(run_id)
        self.assertEqual(interrupted["run"]["stop_reason"], "interrupted_dispatch_unknown")
        self.assertEqual([attempt["status"] for attempt in interrupted["attempts"]], ["unknown"])

        queued = self.submit(self.seed(), "waiting-for-capacity")
        self.assertIsNone(self.store.claim(ScriptedPlanner.binding, TOOL_VERSION))
        self.assertFalse(self.store.complete(job, state=job.state, record={}, elapsed_ms=2, tokens=(1, 1)))
        self.assertEqual(self.read(run_id)["events"], [])
        self.drain(ScriptedPlanner())
        self.assertEqual(self.read(queued, "")["status"], "completed")

    def test_expired_reserved_worker_cannot_commit(self):
        run_id = self.submit(self.seed(), "lease")
        job = self.store.claim(ScriptedPlanner.binding, TOOL_VERSION)
        self.assertEqual(str(job.run_id), run_id)
        with connect(TEST_DSN) as connection:
            connection.execute("UPDATE agent_investigation.tasks SET lease_until=clock_timestamp()-interval '1 second' WHERE run_id=%s", (job.run_id,))
        self.assertFalse(self.store.dispatch(job))
        self.assertFalse(self.store.complete(job, state=job.state, record={}, elapsed_ms=1, tokens=(1, 1)))
        self.drain(ScriptedPlanner())
        self.assertEqual(self.read(run_id, "")["status"], "completed")


if __name__ == "__main__":
    unittest.main()
