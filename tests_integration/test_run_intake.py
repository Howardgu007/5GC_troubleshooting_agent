"""Run intake integration tests against an isolated PostgreSQL database."""

import hashlib
import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import psycopg
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo

from free5gc_agent.code_evidence import HANDLER, SYNC_BRANCH, SYNC_LOG
from free5gc_agent.run_service.api import create_app
from free5gc_agent.run_service.evidence_collection import EvidenceSources
from free5gc_agent.run_service.migrate import migrate
from free5gc_agent.run_service.models import Identity, Run, RunRequest
from free5gc_agent.run_service.report_models import ClaimDraft, ReportDraft, WithdrawalRequest
from free5gc_agent.run_service.report_store import ReportStore
from free5gc_agent.run_service.review import audit_snapshot, review_once
from free5gc_agent.run_service.store import (
    InputRevisionConflictError,
    RunStore,
    register_case_input,
)
from free5gc_agent.run_service.worker import collect_step, inspect_step, run_once
from free5gc_agent.run_service.worker_store import LostLeaseError, WorkerStore
from free5gc_agent.spec_mcp import ClauseEvidence, SpecLookup


CASE_PATH = Path(__file__).resolve().parents[1] / "examples" / "amf-registration-case.json"
INPUT = {"case": json.loads(CASE_PATH.read_text(encoding="utf-8")), "log": None}
REQUEST = {"case_id": INPUT["case"]["case_id"], "input_revision": "v1", "spec_version": "17.15.0"}


class RunIntakeIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.admin_dsn = os.environ.get("AGENT_RUN_TEST_DSN")
        if not cls.admin_dsn:
            raise unittest.SkipTest("Set AGENT_RUN_TEST_DSN to an isolated PostgreSQL test database.")
        cls.role = "intake_test_" + uuid4().hex
        cls.worker_role = "worker_test_" + uuid4().hex
        cls.reviewer_role = "reviewer_test_" + uuid4().hex
        password = secrets.token_hex(18)
        with psycopg.connect(cls.admin_dsn) as conn:
            for name in (cls.role, cls.worker_role, cls.reviewer_role):
                conn.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(name), sql.Literal(password),
                ))
                cls.addClassCleanup(cls._drop_role, name)
        cls.runtime_dsn = make_conninfo(cls.admin_dsn, user=cls.role, password=password)
        cls.worker_dsn = make_conninfo(cls.admin_dsn, user=cls.worker_role, password=password)
        cls.reviewer_dsn = make_conninfo(cls.admin_dsn, user=cls.reviewer_role, password=password)
        migrate(cls.admin_dsn, cls.role, cls.worker_role, cls.reviewer_role)

    @classmethod
    def _drop_role(cls, role):
        with psycopg.connect(cls.admin_dsn) as conn:
            name = sql.Identifier(role)
            conn.execute(sql.SQL("DROP OWNED BY {}").format(name))
            conn.execute(sql.SQL("DROP ROLE {}").format(name))

    def setUp(self):
        self.identity = Identity(tenant_id=uuid4().hex, actor_id="test-investigator")
        self.store = RunStore(self.runtime_dsn)
        self.digest = register_case_input(
            self.admin_dsn, self.identity, REQUEST["case_id"], REQUEST["input_revision"], INPUT,
        )

    def client(self, identity=None, revision="registration-v1", raise_server_exceptions=True, *, reviewer=None):
        return TestClient(
            create_app(self.store, identity or self.identity, revision, reviewer=reviewer),
            raise_server_exceptions=raise_server_exceptions,
        )

    def _counts(self):
        tenant = self.identity.tenant_id
        with psycopg.connect(self.admin_dsn) as conn:
            return conn.execute("""
                SELECT
                    (SELECT count(*) FROM agent_runs.runs WHERE tenant_id = %(tenant)s),
                    (SELECT count(*) FROM agent_runs.run_tasks WHERE tenant_id = %(tenant)s),
                    (SELECT count(*) FROM agent_runs.idempotency_keys WHERE tenant_id = %(tenant)s)
            """, {"tenant": tenant}).fetchone()

    def test_concurrent_submission_creates_one_run_and_initial_task(self):
        def post(_):
            with self.client() as client:
                return client.post("/v1/runs", json=REQUEST, headers={"Idempotency-Key": "same-key"})

        with ThreadPoolExecutor(max_workers=20) as pool:
            replies = list(pool.map(post, range(20)))
        self.assertEqual(sorted(reply.status_code for reply in replies), [200] * 19 + [202])
        self.assertEqual(len({reply.json()["run_id"] for reply in replies}), 1)
        self.assertEqual(self._counts(), (1, 1, 1))

    def test_replay_survives_api_restart_and_rejects_changed_request(self):
        headers = {"Idempotency-Key": "retry-after-lost-response"}
        with self.client() as client:
            accepted = client.post("/v1/runs", json=REQUEST, headers=headers)
        self.assertEqual(accepted.status_code, 202, accepted.text)
        saved = accepted.json()
        self.assertEqual(saved["status"], "queued")
        location = accepted.headers["Location"]
        self.assertEqual(location, f"/v1/runs/{saved['run_id']}")

        with self.client(revision="registration-v2") as restarted:
            self.assertEqual(restarted.get(location).json(), saved)
            replay = restarted.post("/v1/runs", json=REQUEST, headers=headers)
            self.assertEqual(replay.status_code, 200)
            self.assertEqual(replay.json(), saved)
            conflict = restarted.post("/v1/runs", json={**REQUEST, "input_revision": "v2"}, headers=headers)
            self.assertEqual(conflict.status_code, 409)
            self.assertEqual(restarted.post("/v1/runs", json=REQUEST).status_code, 422)
            self.assertEqual(
                restarted.post("/v1/runs", json={**REQUEST, "tenant_id": "other"}, headers=headers).status_code, 422,
            )
            self.assertEqual(restarted.post(
                "/v1/runs", json={**REQUEST, "input_revision": "absent"},
                headers={"Idempotency-Key": "missing-input"},
            ).status_code, 404)
        self.assertEqual(self._counts(), (1, 1, 1))

    def test_tenants_share_no_runs_or_idempotency_keys(self):
        other = Identity(tenant_id=uuid4().hex, actor_id="other-investigator")
        headers = {"Idempotency-Key": "tenant-scoped"}
        with self.client() as client, self.client(other) as other_client:
            first = client.post("/v1/runs", json=REQUEST, headers=headers)
            self.assertEqual(first.status_code, 202, first.text)
            self.assertEqual(other_client.get(first.headers["Location"]).status_code, 404)
            self.assertEqual(other_client.post("/v1/runs", json=REQUEST, headers=headers).status_code, 404)
            register_case_input(self.admin_dsn, other, REQUEST["case_id"], REQUEST["input_revision"], INPUT)
            second = other_client.post("/v1/runs", json=REQUEST, headers=headers)
            self.assertEqual(second.status_code, 202, second.text)
            self.assertNotEqual(first.json()["run_id"], second.json()["run_id"])
            self.assertEqual(client.get(second.headers["Location"]).status_code, 404)
            with psycopg.connect(self.runtime_dsn) as conn:
                with self.assertRaises(psycopg.errors.ForeignKeyViolation):
                    conn.execute(
                        "INSERT INTO agent_runs.run_tasks (tenant_id, run_id) VALUES (%s, %s)",
                        (other.tenant_id, first.json()["run_id"]),
                    )

    def test_task_insert_failure_rolls_back_idempotency_and_run(self):
        headers = {"Idempotency-Key": "atomic"}
        with psycopg.connect(self.admin_dsn) as conn:
            conn.execute(sql.SQL("REVOKE INSERT ON agent_runs.run_tasks FROM {}").format(sql.Identifier(self.role)))
        try:
            with self.client(raise_server_exceptions=False) as client:
                self.assertEqual(client.post("/v1/runs", json=REQUEST, headers=headers).status_code, 500)
            self.assertEqual(self._counts(), (0, 0, 0))
        finally:
            migrate(self.admin_dsn, self.role)
        with self.client() as client:
            self.assertEqual(client.post("/v1/runs", json=REQUEST, headers=headers).status_code, 202)
        self.assertEqual(self._counts(), (1, 1, 1))

    def test_repeat_migration_preserves_data_and_runtime_cannot_change_input(self):
        self.assertEqual(
            register_case_input(self.admin_dsn, self.identity, REQUEST["case_id"], REQUEST["input_revision"], INPUT),
            self.digest,
        )
        with self.assertRaises(InputRevisionConflictError):
            changed = {**INPUT, "case": {**INPUT["case"], "description": "Other contents"}}
            register_case_input(self.admin_dsn, self.identity, REQUEST["case_id"], REQUEST["input_revision"], changed)
        with self.client() as client:
            accepted = client.post("/v1/runs", json=REQUEST, headers={"Idempotency-Key": "saved"})
            self.assertEqual(accepted.status_code, 202, accepted.text)
            self.assertEqual(migrate(self.admin_dsn, self.role), [])
            self.assertEqual(client.get(accepted.headers["Location"]).json(), accepted.json())
        with psycopg.connect(self.runtime_dsn) as conn:
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                conn.execute("UPDATE agent_runs.case_inputs SET input_sha256 = repeat('0', 64)")

    def _worker(self, **settings):
        return WorkerStore(self.worker_dsn, self.identity.tenant_id, **settings)

    def _queued_run(self, key="worker-case", revision="v1") -> Run:
        run, created = self.store.submit(
            self.identity, key, RunRequest.model_validate({**REQUEST, "input_revision": revision}), "registration-v1",
        )
        self.assertTrue(created)
        return run

    def _step_outputs(self, run: Run) -> list[tuple]:
        with psycopg.connect(self.admin_dsn) as conn:
            return conn.execute("""
                SELECT step_name, lease_epoch, output
                FROM agent_runs.run_steps
                WHERE tenant_id = %s AND run_id = %s ORDER BY step_index
            """, (self.identity.tenant_id, run.run_id)).fetchall()

    def _expire_lease(self, run: Run) -> None:
        with psycopg.connect(self.admin_dsn) as conn:
            conn.execute("""
                UPDATE agent_runs.run_tasks SET lease_until = clock_timestamp() - interval '1 second'
                WHERE tenant_id = %s AND run_id = %s
            """, (self.identity.tenant_id, run.run_id))

    def _crash_worker(self, *, before_commit: bool) -> None:
        # Exit a child process on each side of the actual checkpoint transaction.
        code = """
import os
from free5gc_agent.run_service.worker import inspect_step
from free5gc_agent.run_service.worker_store import WorkerStore

class CrashBeforeCommit(WorkerStore):
    def _release(self, conn, claim, **options):
        super()._release(conn, claim, **options)
        os._exit(37)

worker = CrashBeforeCommit if os.environ["TEST_EXIT_POINT"] == "before" else WorkerStore
store = worker(os.environ["TEST_WORKER_DSN"], os.environ["TEST_WORKER_TENANT"])
claim = store.claim()
assert claim is not None
store.complete(claim, inspect_step(claim))
os._exit(38)
"""
        process = subprocess.run(
            [sys.executable, "-B", "-c", code],
            env={
                **os.environ,
                "TEST_WORKER_DSN": self.worker_dsn,
                "TEST_WORKER_TENANT": self.identity.tenant_id,
                "TEST_EXIT_POINT": "before" if before_commit else "after",
            },
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(process.returncode, 37 if before_commit else 38, process.stderr)

    def test_crash_before_commit_replays_the_same_step_after_lease_expiry(self):
        run = self._queued_run()
        self._crash_worker(before_commit=True)
        active = self.store.get(self.identity.tenant_id, run.run_id)
        self.assertEqual((active.status, active.checkpoint_step), ("running", 0))
        self.assertEqual(self._step_outputs(run), [])
        store = self._worker()
        self.assertIsNone(store.claim())

        self._expire_lease(run)
        outcome = run_once(store)
        self.assertEqual(outcome["step"], "validate_case_input")
        steps = self._step_outputs(run)
        self.assertEqual([(name, epoch) for name, epoch, _ in steps], [("validate_case_input", 2)])
        self.assertEqual(self.store.get(self.identity.tenant_id, run.run_id).checkpoint_step, 1)

    def test_crash_after_commit_resumes_at_log_and_keeps_the_first_step(self):
        path = CASE_PATH.with_name("amf-registration-sync-failure.log")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        payload = {**INPUT, "log": {"path": str(path), "sha256": digest, "origin": "synthetic"}}
        register_case_input(self.admin_dsn, self.identity, REQUEST["case_id"], "locked-log", payload)
        run = self._queued_run(revision="locked-log")
        self._crash_worker(before_commit=False)
        active = self.store.get(self.identity.tenant_id, run.run_id)
        self.assertEqual((active.status, active.checkpoint_step), ("queued", 1))

        cli = subprocess.run(
            [sys.executable, "-B", "-m", "free5gc_agent.run_service.worker", "--once"],
            env={**os.environ, "AGENT_RUN_WORKER_DSN": self.worker_dsn, "AGENT_RUN_TENANT_ID": self.identity.tenant_id},
            capture_output=True, text=True, timeout=15, check=True,
        )
        self.assertEqual(json.loads(cli.stdout), {
            "run_id": str(run.run_id), "step": "parse_registration_log", "outcome": "completed",
        })
        steps = self._step_outputs(run)
        self.assertEqual([(name, epoch) for name, epoch, _ in steps], [
            ("validate_case_input", 1), ("parse_registration_log", 2),
        ])
        self.assertEqual(steps[-1][-1]["log_sha256"], digest)
        self.assertEqual(steps[-1][-1]["assessment"]["nas_5gmm_cause"]["cause"], "synchronization_failure")
        complete = self.store.get(self.identity.tenant_id, run.run_id)
        self.assertEqual((complete.status, complete.checkpoint_step), ("awaiting_evidence", 2))
        self.assertEqual(self._worker().claim().step_name, "record_log_evidence")

    def test_expired_worker_cannot_release_or_commit_a_newer_lease(self):
        run = self._queued_run()
        store = self._worker()
        previous = store.claim()
        self._expire_lease(run)
        current = self._worker().claim()
        self.assertEqual(current.lease_epoch, previous.lease_epoch + 1)
        with self.assertRaises(LostLeaseError):
            store.complete(previous, {"stale": True})
        with self.assertRaises(LostLeaseError):
            store.fail(previous, "stale_error", retryable=False)
        self.assertEqual(self._step_outputs(run), [])
        store.complete(current, inspect_step(current))
        self.assertEqual(self._step_outputs(run)[0][1], current.lease_epoch)

    def test_worker_skips_a_queue_row_locked_by_another_transaction(self):
        first = self._queued_run("locked")
        other = self._queued_run("unlocked")
        with psycopg.connect(self.admin_dsn) as conn:
            conn.execute("""
                SELECT 1 FROM agent_runs.run_tasks WHERE tenant_id = %s AND run_id = %s FOR UPDATE
            """, (self.identity.tenant_id, first.run_id))
            claim = self._worker().claim()
            self.assertEqual(claim.run_id, other.run_id)

    def test_unavailable_log_retries_then_exhausts_and_expired_run_fails(self):
        path = CASE_PATH.with_name("worker-log-not-present.txt")
        payload = {**INPUT, "log": {"path": str(path), "sha256": "0" * 64, "origin": "synthetic"}}
        register_case_input(self.admin_dsn, self.identity, REQUEST["case_id"], "missing-log", payload)
        run = self._queued_run("missing", "missing-log")
        store = self._worker(max_attempts=2, retry_seconds=0)
        self.assertEqual(run_once(store)["outcome"], "completed")
        self.assertEqual(run_once(store)["outcome"], "registered_log_unavailable")
        retry = self.store.get(self.identity.tenant_id, run.run_id)
        self.assertEqual((retry.status, retry.checkpoint_step), ("retry_wait", 1))
        self.assertEqual(run_once(store)["outcome"], "registered_log_unavailable")
        failed = self.store.get(self.identity.tenant_id, run.run_id)
        self.assertEqual((failed.status, failed.checkpoint_step, failed.last_error),
                         ("failed", 1, "registered_log_unavailable"))
        self.assertEqual(len(self._step_outputs(run)), 1)
        self.assertIsNone(store.claim())

        expired = self._queued_run("deadline")
        with psycopg.connect(self.admin_dsn) as conn:
            conn.execute("""
                UPDATE agent_runs.run_tasks SET deadline_at = clock_timestamp() - interval '1 second'
                WHERE tenant_id = %s AND run_id = %s
            """, (self.identity.tenant_id, expired.run_id))
        self.assertIsNone(store.claim())
        state = self.store.get(self.identity.tenant_id, expired.run_id)
        self.assertEqual((state.status, state.checkpoint_step, state.last_error),
                         ("failed", 0, "run_deadline_exceeded"))

        abandoned = self._queued_run("exhausted")
        single_attempt = self._worker(max_attempts=1)
        self.assertEqual(single_attempt.claim().run_id, abandoned.run_id)
        self._expire_lease(abandoned)
        self.assertIsNone(single_attempt.claim())
        state = self.store.get(self.identity.tenant_id, abandoned.run_id)
        self.assertEqual((state.status, state.checkpoint_step, state.last_error),
                         ("failed", 0, "step_attempts_exhausted"))

    def test_queue_capacity_serializes_new_requests_but_allows_replay(self):
        with psycopg.connect(self.admin_dsn) as conn:
            active = conn.execute("""
                SELECT count(*) FROM agent_runs.runs
                WHERE status IN ('queued', 'running', 'retry_wait', 'awaiting_evidence')
            """).fetchone()[0]
        self.store = RunStore(self.runtime_dsn, queue_limit=active + 1)

        def submit(key):
            with self.client() as client:
                return client.post("/v1/runs", json=REQUEST, headers={"Idempotency-Key": key})

        keys = ["at-capacity-1", "at-capacity-2"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(submit, keys))
        self.assertEqual(sorted(r.status_code for r in responses), [202, 503])
        self.assertEqual(self._counts(), (1, 1, 1))
        accepted, rejected = sorted(zip(keys, responses), key=lambda item: item[1].status_code)
        self.assertEqual(rejected[1].headers["Retry-After"], "5")
        repeated = submit(accepted[0])
        self.assertEqual(repeated.status_code, 200)
        self.assertEqual(repeated.json(), accepted[1].json())

    def test_runtime_role_cannot_change_worker_state(self):
        run = self._queued_run()
        with psycopg.connect(self.runtime_dsn) as conn:
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                conn.execute(
                    "UPDATE agent_runs.runs SET checkpoint_step = 1 WHERE tenant_id = %s AND run_id = %s",
                    (self.identity.tenant_id, run.run_id),
                )

    def _evidence_run(self, case=None) -> Run:
        path = CASE_PATH.with_name("amf-registration-sync-failure.log")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        case = case or INPUT["case"]
        payload = {"case": case, "log": {"path": str(path), "sha256": digest, "origin": "synthetic"}}
        register_case_input(self.admin_dsn, self.identity, case["case_id"], "ledger-v1", payload)
        run, created = self.store.submit(
            self.identity, "evidence-run",
            RunRequest.model_validate({**REQUEST, "case_id": case["case_id"], "input_revision": "ledger-v1"}),
            "registration-v1",
        )
        self.assertTrue(created)
        return run

    def _pinned_case(self) -> tuple[dict, Path, Path]:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        hooks = root / "empty-hooks"
        hooks.mkdir()
        free5gc_repo, amf_repo = root / "free5gc", root / "amf"

        def git(repo, *command):
            return subprocess.run(
                ["git", "-C", str(repo), "-c", "user.name=Ledger fixture",
                 "-c", "user.email=fixture@example.invalid", "-c", f"core.hooksPath={hooks}", *command],
                capture_output=True, text=True, check=True, timeout=10,
            ).stdout.strip()

        for repo in (free5gc_repo, amf_repo):
            repo.mkdir()
            git(repo, "init", "--quiet", "--object-format=sha1")
        handler = amf_repo / HANDLER
        handler.parent.mkdir(parents=True)
        handler.write_text(f"package gmm\n\ncase ie.{SYNC_BRANCH}:\n    {SYNC_LOG}\n", encoding="utf-8")
        git(amf_repo, "add", "--", HANDLER)
        git(amf_repo, "commit", "--quiet", "-m", "Synthetic evidence anchor")
        amf_commit = git(amf_repo, "rev-parse", "HEAD")
        git(free5gc_repo, "update-index", "--add", "--cacheinfo", f"160000,{amf_commit},NFs/amf")
        git(free5gc_repo, "commit", "--quiet", "-m", "Synthetic AMF gitlink")
        runtime = {
            "implementation": "free5gc", "amf_commit": amf_commit, "free5gc_commit": git(free5gc_repo, "rev-parse", "HEAD"),
        }
        return {**INPUT["case"], "runtime": runtime}, free5gc_repo, amf_repo

    @staticmethod
    def _spec(version="17.15.0") -> SpecLookup:
        return SpecLookup("found", ClauseEvidence(
            spec_id="23.502", release=17, version=version, clause="4.2.2.2.2",
            title="General Registration", excerpt="Synthetic clause text not returned by the Run API.",
            source_url="https://www.3gpp.org/ftp/Specs/archive/23_series/23.502/23502-hf0.zip",
            document="23502-hf0.docx", document_sha256="a" * 64,
        ))

    def test_four_sources_are_bound_to_a_run_and_read_by_evidence_id(self):
        case, free5gc_repo, amf_repo = self._pinned_case()
        run = self._evidence_run(case)
        worker = self._worker()
        sources = EvidenceSources(
            "http://spec.fixture/mcp", free5gc_repo, amf_repo, CASE_PATH.with_name("public-fault-cases.jsonl"),
        )
        with patch("free5gc_agent.run_service.evidence_collection._query_spec", return_value=self._spec()) as spec:
            outcomes = [run_once(worker, sources) for _ in range(6)]
            spec.assert_awaited_once_with(sources.mcp_url, "17.15.0")
        self.assertTrue(all(outcome["outcome"] == "completed" for outcome in outcomes))
        self.assertIsNone(worker.claim())
        with self.client() as client:
            final = client.get(f"/v1/runs/{run.run_id}").json()
            self.assertEqual((final["status"], final["checkpoint_step"]), ("awaiting_audit", 6))
            url = f"/v1/runs/{run.run_id}/evidence"
            result = client.get(url)
            self.assertEqual(result.status_code, 200, result.text)
            ledger = result.json()
            self.assertEqual(ledger["source_status"], dict.fromkeys(("log", "spec", "source", "history"), "found"))
            by_domain = {item["domain"]: item for item in ledger["items"]}
            self.assertEqual(set(by_domain), {"log", "spec", "source", "history"})
            self.assertIn(4, by_domain["log"]["locator"]["lines"])
            self.assertEqual(by_domain["spec"]["locator"]["version"], "17.15.0")
            self.assertEqual(by_domain["source"]["locator"]["commit"], case["runtime"]["amf_commit"])
            self.assertEqual(by_domain["history"]["locator"]["corpus_sha256"],
                             hashlib.sha256(sources.history_cases.read_bytes()).hexdigest())
            self.assertNotIn("Synthetic clause text", result.text)
            self.assertNotIn("AMF_UE_NGAP_ID", result.text)
            evidence_id = by_domain["spec"]["evidence_id"]
            self.assertEqual(client.get(f"{url}/{evidence_id}").json(), by_domain["spec"])
            other_run = self._queued_run("other-run")
            self.assertEqual(client.get(f"/v1/runs/{other_run.run_id}/evidence/{evidence_id}").status_code, 404)
        other = Identity(tenant_id=uuid4().hex, actor_id="other")
        with self.client(other) as client:
            self.assertEqual(client.get(url).status_code, 404)
            self.assertEqual(client.get(f"{url}/{evidence_id}").status_code, 404)

    def test_wrong_spec_version_and_unconfigured_sources_leave_explicit_gaps(self):
        run = self._evidence_run()
        worker = self._worker()
        sources = EvidenceSources(mcp_url="http://spec.fixture/mcp")
        with patch("free5gc_agent.run_service.evidence_collection._query_spec", return_value=self._spec("17.16.0")):
            for _ in range(6):
                run_once(worker, sources)
        ledger = self.store.list_evidence(self.identity.tenant_id, run.run_id)
        self.assertEqual(ledger.source_status, {
            "log": "found", "spec": "version_mismatch", "source": "not_configured", "history": "not_configured",
        })
        self.assertEqual([item.domain for item in ledger.items], ["log"])
        self.assertEqual(self.store.get(self.identity.tenant_id, run.run_id).status, "awaiting_audit")

    def test_evidence_commit_is_atomic_and_duplicate_references_are_deduplicated(self):
        run = self._evidence_run()
        worker = self._worker()
        self.assertEqual(run_once(worker)["step"], "validate_case_input")
        self.assertEqual(run_once(worker)["step"], "parse_registration_log")
        claim = worker.claim()
        collection = collect_step(claim, EvidenceSources())
        output = {"source_status": collection.status}
        foreign_case = {**INPUT, "case": {**INPUT["case"], "case_id": "another-case"}}
        register_case_input(self.admin_dsn, self.identity, "another-case", "v1", foreign_case)
        with self.assertRaises(psycopg.errors.ForeignKeyViolation):
            worker.complete(replace(claim, case_id="another-case"), output, collection.records)
        self.assertEqual(self.store.get(self.identity.tenant_id, run.run_id).checkpoint_step, 2)
        self.assertEqual(self.store.list_evidence(self.identity.tenant_id, run.run_id).items, [])
        self.assertEqual(len(self._step_outputs(run)), 2)

        worker.complete(claim, output, collection.records * 2)
        with self.assertRaises(LostLeaseError):
            worker.complete(claim, output, collection.records)
        ledger = self.store.list_evidence(self.identity.tenant_id, run.run_id)
        self.assertEqual(len(ledger.items), 1)
        self.assertEqual(ledger.items[0].domain, "log")
        self.assertEqual(self.store.get(self.identity.tenant_id, run.run_id).checkpoint_step, 3)

    def _review_fixture(self) -> tuple[Run, EvidenceSources]:
        case, free5gc, amf = self._pinned_case()
        run = self._evidence_run(case)
        sources = EvidenceSources(
            "http://spec.fixture/mcp", free5gc, amf, CASE_PATH.with_name("public-fault-cases.jsonl"),
        )
        with patch("free5gc_agent.run_service.evidence_collection._query_spec", return_value=self._spec()):
            for _ in range(6):
                self.assertEqual(run_once(self._worker(), sources)["outcome"], "completed")
        return run, sources

    def _publish_report(self, sources: EvidenceSources) -> dict:
        with patch("free5gc_agent.run_service.evidence_collection._query_spec", return_value=self._spec()):
            result = review_once(ReportStore(self.worker_dsn), self.identity.tenant_id, sources)
        self.assertIsNotNone(result)
        return result

    def test_report_versions_respect_withdrawal_and_preserve_unrelated_reports(self):
        run, sources = self._review_fixture()
        self.assertEqual(self._publish_report(sources)["outcome"], "references_verified")

        request = RunRequest.model_validate({**REQUEST, "input_revision": "ledger-v1"})
        companion, _ = self.store.submit(self.identity, "companion", request, "registration-v1")
        with patch("free5gc_agent.run_service.evidence_collection._query_spec", return_value=self._spec()):
            for _ in range(6):
                self.assertEqual(run_once(self._worker(), sources)["outcome"], "completed")
        self.assertEqual(self._publish_report(sources)["run_id"], str(companion.run_id))

        report_url = f"/v1/runs/{run.run_id}/reports"
        reviewer = ReportStore(self.reviewer_dsn)
        with self.client(reviewer=reviewer) as client, self.client() as read_only:
            original = client.get(f"{report_url}/1").json()
            self.assertEqual(original["status"], "references_verified")
            self.assertEqual(original["root_cause"], "undetermined")
            spec = next(claim for claim in original["claims"] if claim["domain"] == "spec")
            source_url = f"/v1/runs/{run.run_id}/evidence/{spec['evidence_id']}"
            revoke = {"operation_id": "withdraw-spec", "expected_revision": 0, "reason": "Review wrong applicability"}
            self.assertEqual(read_only.post(f"{source_url}/withdraw", json=revoke).status_code, 403)
            event = client.post(f"{source_url}/withdraw", json=revoke)
            self.assertEqual(event.status_code, 200, event.text)
            self.assertEqual(event.json()["affected_versions"], [1])
            self.assertEqual(event.json()["withdrawn_by"], self.identity.actor_id)
            self.assertEqual(client.post(f"{source_url}/withdraw", json=revoke).json(), event.json())
            self.assertEqual(
                client.post(f"{source_url}/withdraw", json={**revoke, "reason": "Different"}).status_code, 409,
            )
            item = read_only.get(source_url).json()
            self.assertEqual((item["status"], item["locator"], item["details"]), ("withdrawn", {}, {}))
            self.assertEqual(read_only.get(f"/v1/runs/{run.run_id}/evidence").json()["evidence_revision"], 1)
            historical = client.get(f"{report_url}/1").json()
            self.assertEqual((historical["audit_status"], historical["status"]),
                             ("references_verified", "needs_review"))
            redacted = next(claim for claim in historical["claims"] if claim["domain"] == "spec")
            self.assertEqual((redacted["evidence_status"], redacted["summary"]), ("withdrawn", None))
            unaffected = client.get(f"/v1/runs/{companion.run_id}/reports/1").json()
            self.assertEqual(unaffected["status"], "references_verified")
            self.assertEqual(self._publish_report(sources)["report_version"], 2)
            latest = client.get(report_url).json()
            self.assertEqual([entry["version"] for entry in latest], [2, 1])
            self.assertEqual(latest[0]["source_checks"]["spec"], "no_active_evidence")
            self.assertEqual(latest[0]["status"], "needs_review")
            self.assertNotIn(spec["evidence_id"], [claim["evidence_id"] for claim in latest[0]["claims"]])
            self.assertEqual(client.get(f"{report_url}/1").json(), historical)
        with psycopg.connect(self.admin_dsn) as conn:
            count = conn.execute("""
                SELECT count(*) FROM agent_runs.evidence_withdrawals WHERE tenant_id = %s AND run_id = %s
            """, (self.identity.tenant_id, run.run_id)).fetchone()[0]
            self.assertEqual(count, 1)
            stored = conn.execute("""
                SELECT summary FROM agent_runs.report_evidence WHERE tenant_id = %s AND run_id = %s
                    AND version = 1 AND evidence_id = %s
            """, (self.identity.tenant_id, run.run_id, spec["evidence_id"])).fetchone()[0]
            self.assertEqual(stored, spec["summary"])

    def test_publication_and_withdrawal_are_serialized_on_case_revision(self):
        run, sources = self._review_fixture()
        reviews = ReportStore(self.worker_dsn)
        snapshot = reviews.next_review(self.identity.tenant_id)
        with patch("free5gc_agent.run_service.evidence_collection._query_spec", return_value=self._spec()):
            draft = audit_snapshot(snapshot, sources)
        self.assertEqual(draft.audit_status, "references_verified")
        with self.assertRaises(ValueError):
            reviews.publish(self.identity.tenant_id, snapshot, ReportDraft(draft.source_checks, ()))
        witness = next(item for item in snapshot.evidence if item.domain == "spec")
        request = WithdrawalRequest(operation_id="race-withdraw", expected_revision=0, reason="Withdraw during review")
        barrier = threading.Barrier(2, timeout=10)

        def publish():
            barrier.wait()
            return reviews.publish(self.identity.tenant_id, snapshot, draft)

        def withdraw():
            barrier.wait()
            return ReportStore(self.reviewer_dsn).withdraw(self.identity, run.run_id, witness.evidence_id, request)

        with ThreadPoolExecutor(max_workers=2) as pool:
            publication = pool.submit(publish)
            cancellation = pool.submit(withdraw)
            version, event = publication.result(timeout=20), cancellation.result(timeout=20)
        self.assertEqual(event.evidence_revision, 1)
        self.assertEqual(event.affected_versions, [1] if version is not None else [])
        self.assertIsNone(reviews.publish(self.identity.tenant_id, snapshot, draft))
        for report in reviews.list_reports(self.identity.tenant_id, run.run_id):
            self.assertEqual(report.status, "needs_review")
            self.assertTrue(all(claim.evidence_id != witness.evidence_id or not claim.summary for claim in report.claims))
        self.assertEqual(self._publish_report(sources)["outcome"], "needs_review")

    def test_independent_review_rejects_drift_and_foreign_references(self):
        run, sources = self._review_fixture()
        reviews = ReportStore(self.worker_dsn)
        snapshot = reviews.next_review(self.identity.tenant_id)
        with patch("free5gc_agent.run_service.evidence_collection._query_spec", return_value=self._spec("17.16.0")):
            draft = audit_snapshot(snapshot, sources)
        self.assertEqual(draft.source_checks["spec"], "version_mismatch")
        with self.assertRaises(ValueError):
            reviews.publish(self.identity.tenant_id, snapshot, ReportDraft(
                draft.source_checks, (ClaimDraft(uuid4(), "Foreign evidence"),),
            ))
        self.assertEqual(reviews.publish(self.identity.tenant_id, snapshot, draft), 1)
        self.assertEqual(self.store.get(self.identity.tenant_id, run.run_id).status, "needs_review")
        report = reviews.list_reports(self.identity.tenant_id, run.run_id)[0]
        self.assertEqual(report.status, "needs_review")
        self.assertNotIn("spec", [claim.domain for claim in report.claims])
