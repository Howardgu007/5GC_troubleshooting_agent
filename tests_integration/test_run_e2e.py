"""B7 process-level acceptance against PostgreSQL and the official 3GPP MCP index.

Set all four AGENT_RUN_B7_* sources and AGENT_RUN_TEST_DSN. Missing inputs skip
the test rather than silently replacing a source with a mock.
"""

import hashlib
import json
import os
import secrets
import socket
import subprocess
import sys
import time
import unittest
from pathlib import Path
from uuid import uuid4

import httpx
import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from free5gc_agent.run_service.migrate import migrate
from free5gc_agent.run_service.models import Identity
from free5gc_agent.run_service.store import register_case_input


ROOT = Path(__file__).resolve().parents[1]
CASE = ROOT / "examples" / "amf-registration-case.json"
LOG = ROOT / "examples" / "amf-registration-sync-failure.log"
HISTORY = ROOT / "examples" / "public-fault-cases.jsonl"
SPEC_SHA256 = "7525655589b2afbf913a3194f9970b01989d35eeca26250266ddf155370499ba"


class RunEndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        names = (
            "AGENT_RUN_TEST_DSN", "AGENT_RUN_B7_MCP_URL",
            "AGENT_RUN_B7_FREE5GC_REPO", "AGENT_RUN_B7_AMF_REPO",
        )
        missing = [name for name in names if not os.environ.get(name)]
        if missing:
            raise unittest.SkipTest("B7 official-source environment missing: " + ", ".join(missing))
        cls.admin_dsn = os.environ["AGENT_RUN_TEST_DSN"]
        cls.roles = ["b7_" + uuid4().hex for _ in range(3)]
        password = secrets.token_hex(18)
        with psycopg.connect(cls.admin_dsn) as conn:
            for role in cls.roles:
                conn.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(role), sql.Literal(password),
                ))
                cls.addClassCleanup(cls._drop_role, role)
        cls.runtime_dsn, cls.worker_dsn, cls.reviewer_dsn = (
            make_conninfo(cls.admin_dsn, user=role, password=password) for role in cls.roles
        )
        migrate(cls.admin_dsn, *cls.roles)

    @classmethod
    def _drop_role(cls, role):
        with psycopg.connect(cls.admin_dsn) as conn:
            conn.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
            conn.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))

    def _worker_env(self, tenant):
        container = bool(os.environ.get("AGENT_RUN_B7_IMAGE"))
        return {
            **os.environ,
            "AGENT_RUN_WORKER_DSN": self.worker_dsn,
            "AGENT_RUN_TENANT_ID": tenant,
            "AGENT_RUN_MCP_URL": os.environ["AGENT_RUN_B7_MCP_URL"],
            "AGENT_RUN_FREE5GC_REPO": os.environ["AGENT_RUN_B7_FREE5GC_REPO"],
            "AGENT_RUN_AMF_REPO": os.environ["AGENT_RUN_B7_AMF_REPO"],
            "AGENT_RUN_HISTORY_CASES": "/src/examples/public-fault-cases.jsonl" if container else str(HISTORY),
        }

    def _app_command(self, args, env, *, name=None):
        image = os.environ.get("AGENT_RUN_B7_IMAGE")
        if not image:
            return [sys.executable, "-B", *args], ROOT
        command = [
            "docker", "run", "--rm", "--pull", "never", "--network", "host",
            "--mount", f"type=bind,src={ROOT},dst=/src,readonly", "--workdir", "/src",
        ]
        if name:
            command.extend(("--name", name))
        for key in env:
            if key.startswith("AGENT_RUN_") and key not in ("AGENT_RUN_TEST_DSN", "AGENT_RUN_B7_IMAGE"):
                command.extend(("--env", key))
        return [*command, "--entrypoint", "python", image, "-B", *args], ROOT

    def _worker(self, tenant):
        env = self._worker_env(tenant)
        command, cwd = self._app_command(
            ["-m", "free5gc_agent.run_service.worker", "--once"], env,
        )
        result = subprocess.run(
            command, cwd=cwd, env=env, capture_output=True, text=True, timeout=25,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def _crash_after_first_checkpoint(self, tenant):
        code = """
import os
from free5gc_agent.run_service.worker import inspect_step
from free5gc_agent.run_service.worker_store import WorkerStore

store = WorkerStore(os.environ['AGENT_RUN_WORKER_DSN'], os.environ['AGENT_RUN_TENANT_ID'])
claim = store.claim()
assert claim is not None and claim.step_name == 'validate_case_input'
store.complete(claim, inspect_step(claim))
os._exit(38)
"""
        env = self._worker_env(tenant)
        command, cwd = self._app_command(["-c", code], env)
        result = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 38, result.stderr)

    def test_api_crash_recovery_four_sources_withdrawal_and_reaudit(self):
        tenant = "b7-" + uuid4().hex
        identity = Identity(tenant_id=tenant, actor_id="b7-reviewer")
        case = json.loads(CASE.read_text(encoding="utf-8"))
        digest = hashlib.sha256(LOG.read_bytes()).hexdigest()
        container = bool(os.environ.get("AGENT_RUN_B7_IMAGE"))
        register_case_input(self.admin_dsn, identity, case["case_id"], "b7-v1", {
            "case": case, "log": {"path": "/src/examples/amf-registration-sync-failure.log" if container else str(LOG),
                                 "sha256": digest, "origin": "synthetic"},
        })
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        env = {
            **os.environ, "AGENT_RUN_DSN": self.runtime_dsn,
            "AGENT_RUN_REVIEWER_DSN": self.reviewer_dsn,
            "AGENT_RUN_TENANT_ID": tenant, "AGENT_RUN_ACTOR_ID": identity.actor_id,
        }
        api_name = "b7-api-" + uuid4().hex if container else None
        command, cwd = self._app_command(
            ["-m", "uvicorn", "free5gc_agent.run_service.api:from_environment",
             "--factory", "--host", "127.0.0.1", "--port", str(port)], env, name=api_name,
        )
        api = subprocess.Popen(command, cwd=cwd, env=env, stdout=subprocess.DEVNULL,
                               stderr=subprocess.PIPE, text=True)
        self.addCleanup(self._stop_api, api, api_name)
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=5) as client:
            for _ in range(200):
                try:
                    ready = client.get("/openapi.json")
                    if ready.status_code == 200:
                        break
                except httpx.ConnectError:
                    pass
                if api.poll() is not None:
                    self.fail("Run API exited during startup: " + api.stderr.read())
                time.sleep(0.1)
            else:
                self.fail("Run API did not become ready")

            accepted = client.post("/v1/runs", json={
                "case_id": case["case_id"], "input_revision": "b7-v1", "spec_version": "17.15.0",
            }, headers={"Idempotency-Key": "b7-e2e"})
            self.assertEqual(accepted.status_code, 202, accepted.text)
            run_id = accepted.json()["run_id"]
            run_url = f"/v1/runs/{run_id}"

            # Exit the first Worker after its checkpoint transaction, before its next claim.
            self._crash_after_first_checkpoint(tenant)
            self.assertEqual(client.get(run_url).json()["checkpoint_step"], 1)
            results = [self._worker(tenant) for _ in range(6)]
            self.assertEqual([item["step"] for item in results], [
                "parse_registration_log", "record_log_evidence", "collect_spec_evidence",
                "collect_source_evidence", "collect_history_evidence", "review_report",
            ])
            self.assertTrue(all(item["outcome"] == "completed" for item in results[:5]))
            evidence = client.get(run_url + "/evidence").json()
            self.assertEqual(evidence["source_status"], dict.fromkeys(
                ("log", "spec", "source", "history"), "found",
            ))
            by_domain = {item["domain"]: item for item in evidence["items"]}
            self.assertEqual(set(by_domain), {"log", "spec", "source", "history"})
            self.assertEqual(by_domain["log"]["locator"]["log_sha256"], digest)
            self.assertIn(4, by_domain["log"]["locator"]["lines"])
            self.assertEqual(by_domain["spec"]["locator"]["document_sha256"], SPEC_SHA256)
            self.assertEqual(by_domain["source"]["locator"]["commit"], case["runtime"]["amf_commit"])
            report_url = run_url + "/reports"
            v1 = client.get(report_url + "/1").json()
            self.assertEqual((v1["status"], v1["root_cause"]), ("references_verified", "undetermined"))
            self.assertEqual({item["domain"] for item in v1["claims"]}, set(by_domain))

            spec_id = by_domain["spec"]["evidence_id"]
            withdraw_url = run_url + f"/evidence/{spec_id}/withdraw"
            request = {"operation_id": "b7-withdraw-spec", "expected_revision": 0,
                       "reason": "B7 review of spec applicability"}
            withdrawn = client.post(withdraw_url, json=request)
            self.assertEqual(withdrawn.status_code, 200, withdrawn.text)
            self.assertEqual(client.post(withdraw_url, json=request).json(), withdrawn.json())
            self.assertEqual(client.post(withdraw_url, json={**request, "reason": "changed"}).status_code, 409)
            stale = client.get(report_url + "/1").json()
            self.assertEqual(stale["status"], "needs_review")
            spec_claim = next(item for item in stale["claims"] if item["domain"] == "spec")
            self.assertEqual((spec_claim["evidence_status"], spec_claim["summary"]), ("withdrawn", None))
            second = self._worker(tenant)
            self.assertEqual((second["step"], second["outcome"], second["report_version"]),
                             ("review_report", "needs_review", 2))
            v2 = client.get(report_url + "/2").json()
            self.assertEqual((v2["status"], v2["root_cause"]), ("needs_review", "undetermined"))
            self.assertEqual(v2["source_checks"]["spec"], "no_active_evidence")
            self.assertNotIn(spec_id, [claim["evidence_id"] for claim in v2["claims"]])
            self.assertEqual([item["version"] for item in client.get(report_url).json()], [2, 1])

    @staticmethod
    def _stop_api(process, name):
        if name:
            subprocess.run(["docker", "stop", "--time", "2", name],
                           capture_output=True, text=True, timeout=10)
        if process.poll() is None:
            process.terminate()
        try:
            process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate(timeout=5)
