"""Run intake integration tests against an isolated PostgreSQL database."""

import json
import os
import secrets
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import psycopg
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo

from free5gc_agent.run_service.api import create_app
from free5gc_agent.run_service.migrate import migrate
from free5gc_agent.run_service.models import Identity
from free5gc_agent.run_service.store import (
    InputRevisionConflictError,
    RunStore,
    register_case_input,
)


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
        password = secrets.token_hex(18)
        with psycopg.connect(cls.admin_dsn) as conn:
            conn.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(cls.role), sql.Literal(password),
            ))
        cls.addClassCleanup(cls._drop_role)
        cls.runtime_dsn = make_conninfo(cls.admin_dsn, user=cls.role, password=password)
        migrate(cls.admin_dsn, cls.role)

    @classmethod
    def _drop_role(cls):
        with psycopg.connect(cls.admin_dsn) as conn:
            name = sql.Identifier(cls.role)
            conn.execute(sql.SQL("DROP OWNED BY {}").format(name))
            conn.execute(sql.SQL("DROP ROLE {}").format(name))

    def setUp(self):
        self.identity = Identity(tenant_id=uuid4().hex, actor_id="test-investigator")
        self.store = RunStore(self.runtime_dsn)
        self.digest = register_case_input(
            self.admin_dsn, self.identity, REQUEST["case_id"], REQUEST["input_revision"], INPUT,
        )

    def client(self, identity=None, revision="registration-v1", raise_server_exceptions=True):
        return TestClient(
            create_app(self.store, identity or self.identity, revision),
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
