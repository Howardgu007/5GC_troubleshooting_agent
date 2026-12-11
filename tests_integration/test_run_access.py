"""Stage C access acceptance over HTTP against a disposable PostgreSQL database."""

import hashlib
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import jwt
import psycopg
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

from free5gc_agent.run_service.access import change_case_grant, lock_case
from free5gc_agent.run_service.api import create_app
from free5gc_agent.run_service.evidence_collection import EvidenceSources
from free5gc_agent.run_service.migrate import migrate
from free5gc_agent.run_service.models import Identity, sha256_json
from free5gc_agent.run_service.report_store import ReportStore
from free5gc_agent.run_service.review import review_once
from free5gc_agent.run_service.store import RunStore, register_case_input
from free5gc_agent.run_service.worker import run_once
from free5gc_agent.run_service.worker_store import WorkerStore


ROOT = Path(__file__).resolve().parents[1]
CASE = json.loads((ROOT / "examples/amf-registration-case.json").read_text(encoding="utf-8"))
LOG = ROOT / "examples/amf-registration-sync-failure.log"
REQUEST = {"case_id": CASE["case_id"], "input_revision": "v1", "spec_version": "17.15.0"}
ISSUER = "https://issuer.example.invalid"
AUDIENCE = "stage-c-run-api"
KEY_ID = "stage-c-test"
WITHDRAW = {"operation_id": "retire", "expected_revision": 0, "reason": "Superseded fixture"}


class RunAccessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cluster_dsn = os.environ.get("AGENT_RUN_TEST_DSN")
        if not cls.cluster_dsn:
            raise unittest.SkipTest("Set AGENT_RUN_TEST_DSN to an isolated PostgreSQL test database.")
        suffix = uuid4().hex
        cls.database = "access_" + suffix
        cls.roles = tuple(f"access_{role}_{suffix}" for role in ("api", "worker", "review"))
        password = secrets.token_hex(16)
        with psycopg.connect(cls.cluster_dsn, autocommit=True) as conn:
            for role in cls.roles:
                conn.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(role), sql.Literal(password),
                ))
                cls.addClassCleanup(cls.drop_object, "ROLE", role)
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(cls.database)))
            cls.addClassCleanup(cls.drop_object, "DATABASE", cls.database)
        cls.admin_dsn = make_conninfo(cls.cluster_dsn, dbname=cls.database)
        cls.runtime_dsn, cls.worker_dsn, cls.reviewer_dsn = (
            make_conninfo(cls.admin_dsn, user=role, password=password) for role in cls.roles
        )
        cls.seed_previous_schema()
        cls.applied = migrate(cls.admin_dsn, *cls.roles)

        temp = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.signer = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.other_signer = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public_key = temp / "key.pem"
        public_key.write_bytes(cls.signer.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo,
        ))
        cls.app_env = {
            **os.environ, "AGENT_RUN_DSN": cls.runtime_dsn, "AGENT_RUN_REVIEWER_DSN": cls.reviewer_dsn,
            "AGENT_RUN_TOKEN_ISSUER": ISSUER, "AGENT_RUN_TOKEN_AUDIENCE": AUDIENCE,
            "AGENT_RUN_TOKEN_KEY_ID": KEY_ID, "AGENT_RUN_TOKEN_PUBLIC_KEY": str(public_key),
        }
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        cls.http = cls.enterClassContext(httpx.Client(
            base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=8,
        ))
        cls.server_log = temp / "api.log"
        with cls.server_log.open("wb") as log:
            api = subprocess.Popen(
                [sys.executable, "-B", "-m", "uvicorn",
                 "free5gc_agent.run_service.api:protected_from_environment", "--factory",
                 "--host", "127.0.0.1", "--port", str(port), "--no-access-log"],
                cwd=ROOT, env=cls.app_env, stdout=log, stderr=subprocess.STDOUT,
            )
        cls.addClassCleanup(cls.stop_api, api)
        for _ in range(100):
            try:
                if cls.http.get("/v1/runs/" + str(uuid4())).status_code == 401:
                    break
            except httpx.ConnectError:
                pass
            if api.poll() is not None:
                break
            time.sleep(0.1)
        else:
            raise RuntimeError("Protected Run API did not become ready.")
        if api.poll() is not None:
            raise RuntimeError(cls.server_log.read_text(encoding="utf-8", errors="replace"))

    @classmethod
    def drop_object(cls, kind, name):
        with psycopg.connect(cls.cluster_dsn, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP {} {}").format(sql.SQL(kind), sql.Identifier(name)))

    @staticmethod
    def stop_api(process):
        if process.poll() is None:
            if os.name == "nt":
                # The Windows virtual environment launcher starts a separate Python process.
                subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                               capture_output=True, timeout=5, check=True)
            else:
                process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)

    @classmethod
    def seed_previous_schema(cls):
        """Apply the genuine B7 SQL, then insert a Run, its old key and report before migration 005."""
        cls.legacy = Identity(tenant_id="pre-stage-c", actor_id="legacy-operator")
        cls.old_run = uuid4()
        migrations = ROOT / "free5gc_agent/run_service/migrations"
        with psycopg.connect(cls.admin_dsn) as conn:
            conn.execute("CREATE SCHEMA agent_runs")
            conn.execute("CREATE TABLE agent_runs.schema_migrations (version integer PRIMARY KEY, sha256 text NOT NULL)")
            for version in range(1, 5):
                source, = migrations.glob(f"{version:03d}_*.sql")
                statement = source.read_text(encoding="utf-8")
                conn.execute(statement)
                conn.execute("INSERT INTO agent_runs.schema_migrations VALUES (%s, %s)",
                             (version, hashlib.sha256(statement.encode("utf-8")).hexdigest()))
        payload = {"case": CASE, "log": None}
        digest = register_case_input(cls.admin_dsn, cls.legacy, REQUEST["case_id"], "v1", payload)
        with psycopg.connect(cls.admin_dsn) as conn:
            conn.execute("""
                INSERT INTO agent_runs.runs
                    (tenant_id, run_id, case_id, input_revision, spec_version, workflow_revision, status, created_by)
                VALUES (%s, %s, %s, 'v1', '17.15.0', 'registration-v1', 'needs_review', %s)
            """, (cls.legacy.tenant_id, cls.old_run, REQUEST["case_id"], cls.legacy.actor_id))
            conn.execute("""
                INSERT INTO agent_runs.idempotency_keys (tenant_id, idempotency_key, run_id, request_sha256)
                VALUES (%s, 'pre-upgrade', %s, %s)
            """, (cls.legacy.tenant_id, cls.old_run, sha256_json({**REQUEST, "input_sha256": digest})))
            conn.execute("""
                INSERT INTO agent_runs.report_versions
                    (tenant_id, run_id, version, evidence_revision, audit_status, source_checks)
                VALUES (%s, %s, 1, 0, 'needs_review', %s)
            """, (cls.legacy.tenant_id, cls.old_run, Jsonb(
                dict.fromkeys(("log", "spec", "source", "history"), "no_active_evidence"),
            )))

    def setUp(self):
        self.tenant = "test-" + uuid4().hex
        self.other_tenant = "other-" + uuid4().hex
        self.other_case = "AMF-DEMO-002"
        for tenant, case in ((self.tenant, REQUEST["case_id"]), (self.tenant, self.other_case),
                             (self.other_tenant, REQUEST["case_id"])):
            register_case_input(
                self.admin_dsn, Identity(tenant_id=tenant, actor_id="registrar"), case, "v1",
                {"case": {**CASE, "case_id": case}, "log": {
                    "path": str(LOG), "sha256": hashlib.sha256(LOG.read_bytes()).hexdigest(), "origin": "synthetic",
                }},
            )

    def grant(self, actor, role, *, case=REQUEST["case_id"], tenant=None):
        return change_case_grant(self.admin_dsn, Identity(tenant_id=tenant or self.tenant, actor_id=actor),
                                 case, role, grant=True)

    def token(self, actor="operator", *, tenant=None, signer=None, token_type="at+jwt", **changes):
        claims = {"iss": ISSUER, "aud": AUDIENCE, "sub": actor, "tenant_id": tenant or self.tenant,
                  "exp": int((datetime.now(UTC) + timedelta(minutes=10)).timestamp()), **changes}
        return jwt.encode({key: value for key, value in claims.items() if value is not None},
                          signer or self.signer, algorithm="RS256", headers={"kid": KEY_ID, "typ": token_type})

    def post(self, token, *, key="submit", payload=REQUEST, extra=None):
        headers = {"Idempotency-Key": key, **(extra or {})}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        return self.http.post("/v1/runs", json=payload, headers=headers)

    def counts(self):
        with psycopg.connect(self.admin_dsn) as conn:
            return tuple(conn.execute(sql.SQL("SELECT count(*) FROM agent_runs.{} WHERE tenant_id = %s").format(
                sql.Identifier(table),
            ), (self.tenant,)).fetchone()[0] for table in ("runs", "run_tasks", "idempotency_keys"))

    def completed_run(self):
        self.grant("operator", "operator")
        response = self.post(self.token())
        self.assertEqual(response.status_code, 202, response.text)
        worker = WorkerStore(self.worker_dsn, self.tenant)
        for _ in range(6):
            self.assertEqual(run_once(worker)["outcome"], "completed")
        reports = ReportStore(self.worker_dsn)
        self.assertEqual(review_once(reports, self.tenant, EvidenceSources())["report_version"], 1)
        return response.headers["Location"]

    def auth(self, actor="operator", **options):
        return {"Authorization": f"Bearer {self.token(actor, **options)}"}

    def wait_for_lock(self, conn, user, event, *, application_name=None):
        for _ in range(80):
            conn.execute("SELECT pg_stat_clear_snapshot()")
            waiting = conn.execute("""
                SELECT 1 FROM pg_stat_activity
                WHERE usename = %s AND wait_event_type = 'Lock' AND wait_event = %s
                  AND (%s::text IS NULL OR application_name = %s)
            """, (user, event, application_name, application_name)).fetchone()
            if waiting:
                return
            time.sleep(0.05)
        self.fail(f"{user} did not wait for the expected {event} lock.")

    def test_C_A01_verified_actor_and_authorized_idempotency(self):
        self.grant("operator", "operator")
        bearer = self.token()
        first = self.post(bearer, extra={"X-Actor-Id": "spoof", "X-Tenant-Id": self.other_tenant})
        self.assertEqual(first.status_code, 202, first.text)
        request_id = first.headers["X-Request-ID"]
        for _ in range(20):
            log = self.server_log.read_text(encoding="utf-8")
            if f"request_id={request_id}" in log:
                break
            time.sleep(0.05)
        self.assertIn(f"request_id={request_id} method=POST route=/v1/runs status=202 auth=verified", log)
        self.assertNotIn(bearer, log)
        replay = self.post(bearer)
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.json()["run_id"], first.json()["run_id"])
        self.assertEqual(self.post(bearer, payload={**REQUEST, "spec_version": "17.16.0"}).status_code, 409)
        self.assertEqual(self.counts(), (1, 1, 1))
        with psycopg.connect(self.admin_dsn) as conn:
            self.assertEqual(conn.execute("""
                SELECT tenant_id, created_by FROM agent_runs.runs WHERE run_id = %s
            """, (first.json()["run_id"],)).fetchone(), (self.tenant, "operator"))

    def test_C_A02_invalid_tokens_leave_no_state(self):
        self.grant("operator", "operator")
        invalid = {
            "missing": None, "expired": self.token(exp=1), "signature": self.token(signer=self.other_signer),
            "issuer": self.token(iss="https://wrong.invalid"), "audience": self.token(aud="wrong-audience"),
            "missing_tenant": self.token(tenant_id=None), "missing_subject": self.token(sub=None),
            "missing_expiry": self.token(exp=None), "wrong_type": self.token(token_type="JWT"),
            "future_nbf": self.token(nbf=int(time.time()) + 3600), "malformed": "invalid",
        }
        for reason, bearer in invalid.items():
            with self.subTest(reason=reason):
                result = self.post(bearer, extra={"X-Actor-Id": "operator", "X-Tenant-Id": self.tenant})
                self.assertEqual(result.status_code, 401, result.text)
                self.assertEqual(result.headers["Cache-Control"], "no-store")
        self.assertEqual(self.counts(), (0, 0, 0))

    def test_C_A03_cross_case_and_cross_tenant_visibility(self):
        route = self.completed_run()
        own = self.auth()
        evidence = self.http.get(route + "/evidence", headers=own).json()["items"][0]["evidence_id"]
        self.grant("outsider", "operator", case=self.other_case)
        self.grant("operator", "operator", tenant=self.other_tenant)
        absent = "/v1/runs/" + str(uuid4())
        for group, headers in (("other case", self.auth("outsider")),
                               ("other tenant", self.auth(tenant=self.other_tenant))):
            for endpoint in ("", "/evidence", f"/evidence/{evidence}", "/reports", "/reports/1"):
                with self.subTest(endpoint=endpoint, group=group):
                    self.assertEqual(self.http.get(route + endpoint, headers=own).status_code, 200)
                    denied = self.http.get(route + endpoint, headers=headers)
                    missing = self.http.get(absent + endpoint, headers=headers)
                    self.assertEqual((denied.status_code, denied.json()), (404, missing.json()))
                    self.assertEqual(denied.headers["Cache-Control"], "no-store")
            denied = self.http.post(route + f"/evidence/{evidence}/withdraw", headers=headers, json=WITHDRAW)
            missing = self.http.post(absent + f"/evidence/{evidence}/withdraw", headers=headers, json=WITHDRAW)
            self.assertEqual((denied.status_code, denied.json()), (404, missing.json()))
        unauthorized = self.post(self.token("outsider"))
        missing = self.post(self.token("outsider"), payload={**REQUEST, "case_id": "missing"})
        self.assertEqual((unauthorized.status_code, unauthorized.json()), (404, missing.json()))

    def test_C_A04_roles_and_verified_withdrawal_actor(self):
        route = self.completed_run()
        for actor, role in (("observer", "viewer"), ("reviewer", "reviewer")):
            self.grant(actor, role)
            self.assertEqual(self.post(self.token(actor), key=actor).status_code, 403)
        report = self.http.get(route + "/reports/1", headers=self.auth()).json()
        claim, = report["claims"]
        self.assertTrue(claim["summary"])
        withdraw_url = route + f"/evidence/{claim['evidence_id']}/withdraw"
        for actor in ("operator", "observer"):
            response = self.http.post(withdraw_url, headers=self.auth(actor), json=WITHDRAW)
            self.assertEqual(response.status_code, 403, response.text)
        with psycopg.connect(self.reviewer_dsn) as conn:
            self.assertEqual(conn.execute("""
                SELECT count(*) FROM agent_runs.evidence_withdrawals WHERE tenant_id = %s
            """, (self.tenant,)).fetchone()[0], 0)
        allowed = self.http.post(withdraw_url, headers=self.auth("reviewer"), json=WITHDRAW)
        self.assertEqual(allowed.status_code, 200, allowed.text)
        self.assertEqual(allowed.json()["withdrawn_by"], "reviewer")
        self.assertEqual(review_once(ReportStore(self.worker_dsn), self.tenant, EvidenceSources())["report_version"], 2)
        old_claim, = self.http.get(route + "/reports/1", headers=self.auth()).json()["claims"]
        self.assertEqual((old_claim["summary"], old_claim["evidence_status"]), (None, "withdrawn"))
        self.assertEqual(self.http.get(route + "/reports/2", headers=self.auth()).json()["claims"], [])

    def test_C_A05_revocation_blocks_waiting_writes_and_replay(self):
        route = self.completed_run()
        bearer = self.token()
        headers = {"Authorization": f"Bearer {bearer}"}
        self.assertEqual(self.http.get(route + "/reports/1", headers=headers).status_code, 200)
        evidence, = self.http.get(route + "/evidence", headers=headers).json()["items"]
        withdraw_path = route + f"/evidence/{evidence['evidence_id']}/withdraw"
        self.grant("reviewer", "reviewer")
        with ThreadPoolExecutor(max_workers=2) as pool:
            with psycopg.connect(self.admin_dsn) as conn:
                lock_case(conn, self.tenant, REQUEST["case_id"])
                conn.execute("""
                    DELETE FROM agent_runs.case_grants WHERE tenant_id = %s AND case_id = %s
                """, (self.tenant, REQUEST["case_id"]))
                pending = pool.submit(self.post, bearer, key="pending-during-revoke")
                withdrawal = pool.submit(self.http.post, withdraw_path, headers=self.auth("reviewer"), json=WITHDRAW)
                self.wait_for_lock(conn, self.roles[0], "advisory")
                self.wait_for_lock(conn, self.roles[2], "advisory")
            self.assertEqual(pending.result(timeout=10).status_code, 404)
            self.assertEqual(withdrawal.result(timeout=10).status_code, 404)
        self.assertEqual(self.post(bearer).status_code, 404)
        self.assertEqual(self.http.get(route + "/reports/1", headers=headers).status_code, 404)
        self.assertEqual(self.counts(), (1, 1, 1))
        with psycopg.connect(self.admin_dsn) as conn:
            self.assertEqual(conn.execute("""
                SELECT count(*) FROM agent_runs.evidence_withdrawals WHERE tenant_id = %s
            """, (self.tenant,)).fetchone()[0], 0)

    def test_C_A05_admission_committed_before_revocation_is_retained(self):
        self.grant("operator", "operator")
        actor = Identity(tenant_id=self.tenant, actor_id="operator")
        bearer = self.token()
        revoke_dsn = make_conninfo(self.admin_dsn, application_name="stage-c-lock-test")
        with ThreadPoolExecutor(max_workers=2) as pool:
            with psycopg.connect(self.admin_dsn) as conn:
                admin_user = conn.execute("SELECT current_user").fetchone()[0]
                conn.execute("LOCK TABLE agent_runs.idempotency_keys IN SHARE MODE")
                pending = pool.submit(self.post, bearer)
                self.wait_for_lock(conn, self.roles[0], "relation")
                revocation = pool.submit(
                    change_case_grant, revoke_dsn, actor, REQUEST["case_id"], "operator", grant=False,
                )
                self.wait_for_lock(conn, admin_user, "advisory", application_name="stage-c-lock-test")
            self.assertEqual(pending.result(timeout=10).status_code, 202)
            self.assertTrue(revocation.result(timeout=10))
        self.assertEqual(self.post(bearer).status_code, 404)
        self.assertEqual(self.counts(), (1, 1, 1))

    def test_C_A06_scope_and_previous_schema_upgrade(self):
        self.assertEqual(self.applied, [5, 6])
        self.assertEqual(migrate(self.admin_dsn, *self.roles), [])
        self.grant("operator", "operator")
        self.grant("operator", "operator", case=self.other_case)
        self.grant("another", "operator")
        submissions = (("operator", REQUEST), ("operator", {**REQUEST, "case_id": self.other_case}),
                       ("another", REQUEST))
        first = [self.post(self.token(actor), payload=payload) for actor, payload in submissions]
        self.assertEqual([item.status_code for item in first], [202, 202, 202])
        self.assertEqual(len({item.json()["run_id"] for item in first}), 3)
        bearer = self.token()
        with ThreadPoolExecutor(max_workers=4) as pool:
            concurrent = [pool.submit(self.post, bearer, key="concurrent") for _ in range(4)]
            retries = [request.result(timeout=10) for request in concurrent]
        self.assertEqual(sorted(item.status_code for item in retries), [200, 200, 200, 202])
        self.assertEqual(len({item.json()["run_id"] for item in retries}), 1)
        self.assertEqual(self.counts(), (4, 4, 4))
        legacy_route = f"/v1/runs/{self.old_run}"
        legacy_headers = self.auth(self.legacy.actor_id, tenant=self.legacy.tenant_id)
        self.assertEqual(self.http.get(legacy_route + "/reports/1", headers=legacy_headers).status_code, 404)
        for action, expected in (("grant-case", 200), ("revoke-case", 404)):
            admin = subprocess.run(
                [sys.executable, "-B", "-m", "free5gc_agent.run_service.admin", action,
                 "--tenant", self.legacy.tenant_id, "--actor", self.legacy.actor_id,
                 "--case-id", REQUEST["case_id"], "--role", "viewer"],
                cwd=ROOT, env={**os.environ, "AGENT_RUN_ADMIN_DSN": self.admin_dsn},
                capture_output=True, text=True, timeout=12,
            )
            self.assertEqual(admin.returncode, 0, admin.stderr)
            self.assertTrue(json.loads(admin.stdout)["changed"])
            self.assertEqual(self.http.get(legacy_route + "/reports/1", headers=legacy_headers).status_code, expected)
        store = RunStore(self.runtime_dsn)
        with TestClient(create_app(store, self.legacy)) as demo:
            replay = demo.post("/v1/runs", json=REQUEST, headers={"Idempotency-Key": "pre-upgrade"})
            self.assertEqual(replay.status_code, 200, replay.text)
            self.assertEqual(replay.json()["run_id"], str(self.old_run))
        with psycopg.connect(self.runtime_dsn) as conn:
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                conn.execute("DELETE FROM agent_runs.case_grants")

    def test_C_A07_protected_factory_rejects_missing_settings(self):
        for key in ("AGENT_RUN_TOKEN_ISSUER", "AGENT_RUN_TOKEN_PUBLIC_KEY"):
            env = {name: value for name, value in self.app_env.items() if name != key}
            env.update(AGENT_RUN_TENANT_ID="demo", AGENT_RUN_ACTOR_ID="operator")
            result = subprocess.run(
                [sys.executable, "-B", "-c",
                 "from free5gc_agent.run_service.api import protected_from_environment;"
                 "protected_from_environment()"],
                cwd=ROOT, env=env, capture_output=True, text=True, timeout=15,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(key, result.stderr)
