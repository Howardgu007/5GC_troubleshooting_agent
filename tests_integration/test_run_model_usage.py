"""Model usage acceptance against an isolated PostgreSQL database."""

import json
import os
import secrets
import subprocess
import sys
import unittest
from datetime import UTC, date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from unittest.mock import patch
from uuid import UUID, uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

from free5gc_agent.run_service.migrate import migrate
from free5gc_agent.run_service.model_usage import ModelUsageStore, Reservation, set_model_budget
from free5gc_agent.run_service.models import WORKFLOW_REVISION, Identity, RunRequest, sha256_json
from free5gc_agent.run_service.report_models import WithdrawalRequest
from free5gc_agent.run_service.report_store import ReportStore
from free5gc_agent.run_service.store import RunStore, register_case_input


ROOT = Path(__file__).resolve().parents[1]
CASE = json.loads((ROOT / "examples/amf-registration-case.json").read_text(encoding="utf-8"))
MODEL = "fixture:local"
DIGEST = "a" * 64
SELECTION = {"outcome": "authentication_failure_observed", "observation_lines": [3], "clause": "4.2.2.2.2"}
DOMAINS = ("log", "spec", "source", "history")


class ModelEndpoint(ThreadingHTTPServer):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.server.tags_seen.set()
            self.server.tags_ready.wait(5)
            self.reply({"models": [{"name": MODEL, "digest": DIGEST}]})

        def do_POST(self):
            self.server.calls.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.server.chat_seen.set()
            self.server.chat_ready.wait(5)
            self.reply(self.server.response)

        def reply(self, payload):
            body = json.dumps(payload).encode()
            try:
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except ConnectionError:
                pass

        def log_message(self, _format, *_args):
            pass

    def __init__(self):
        super().__init__(("127.0.0.1", 0), self.Handler)
        self.url = f"http://127.0.0.1:{self.server_port}"
        self.calls = []
        self.response = {"done": True, "prompt_eval_count": 24, "eval_count": 16,
                         "message": {"content": json.dumps(SELECTION)}}
        self.tags_seen, self.tags_ready = Event(), Event()
        self.chat_seen, self.chat_ready = Event(), Event()
        self.tags_ready.set()
        self.chat_ready.set()


class ModelUsageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cluster = os.environ.get("AGENT_RUN_TEST_DSN")
        if not cls.cluster:
            raise unittest.SkipTest("Set AGENT_RUN_TEST_DSN to an isolated PostgreSQL test database.")
        suffix = uuid4().hex[:16]
        roles = tuple(f"model_{kind}_{suffix}" for kind in ("api", "worker", "reviewer"))
        password = secrets.token_hex(16)
        database = f"model_{suffix}"
        with psycopg.connect(cls.cluster, autocommit=True) as conn:
            for role in roles:
                conn.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(role), sql.Literal(password),
                ))
                cls.addClassCleanup(cls.drop, "ROLE", role)
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
            cls.addClassCleanup(cls.drop, "DATABASE", database)
        cls.admin = make_conninfo(cls.cluster, dbname=database)
        cls.api, cls.worker, cls.reviewer = (
            make_conninfo(cls.admin, user=role, password=password) for role in roles
        )
        cls.roles = roles
        migrate(cls.admin, *roles)

    @classmethod
    def drop(cls, kind, name):
        with psycopg.connect(cls.cluster, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP {} {}").format(sql.SQL(kind), sql.Identifier(name)))

    def setUp(self):
        self.tenant = "usage-" + uuid4().hex
        self.day = datetime.now(UTC).date().isoformat()
        self.endpoint = ModelEndpoint()
        worker = Thread(target=self.endpoint.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(self.endpoint.server_close)
        self.addCleanup(worker.join, 5)
        self.addCleanup(self.endpoint.shutdown)
        self.addCleanup(self.endpoint.tags_ready.set)
        self.addCleanup(self.endpoint.chat_ready.set)

    def admin_command(self, *args):
        process = subprocess.run(
            [sys.executable, "-B", "-m", "free5gc_agent.run_service.admin", *args],
            cwd=ROOT, env={**os.environ, "AGENT_RUN_ADMIN_DSN": self.admin},
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(process.returncode, 0, process.stderr)
        return json.loads(process.stdout)

    def budget(self, limit=100, tenant=None):
        self.admin_command("set-model-budget", "--tenant", tenant or self.tenant, "--utc-day", self.day,
                           "--limit-tokens", str(limit), "--actor", "fixture-admin")

    def usage(self, tenant=None):
        return self.admin_command("model-usage", "--tenant", tenant or self.tenant, "--utc-day", self.day)

    def seed_report(self, tenant=None, extra_observations=0):
        identity = Identity(tenant_id=tenant or self.tenant, actor_id="fixture-admin")
        case_id = CASE["case_id"]
        register_case_input(self.admin, identity, case_id, "v1", {"case": CASE, "log": None})
        request = RunRequest(case_id=case_id, input_revision="v1", spec_version="17.15.0")
        run, _ = RunStore(self.api).submit(identity, uuid4().hex, request, WORKFLOW_REVISION)
        tenant_id, run_id = identity.tenant_id, run.run_id
        evidence = {}
        with psycopg.connect(self.admin) as conn:
            conn.execute("UPDATE agent_runs.runs SET status = 'succeeded' WHERE tenant_id = %s AND run_id = %s",
                         (tenant_id, run_id))
            revision, = conn.execute("""
                SELECT evidence_revision FROM agent_runs.cases WHERE tenant_id = %s AND case_id = %s
            """, (tenant_id, case_id)).fetchone()
            conn.execute("""
                INSERT INTO agent_runs.report_versions
                    (tenant_id, run_id, version, evidence_revision, audit_status, source_checks)
                VALUES (%s, %s, 1, %s, 'references_verified', %s)
            """, (tenant_id, run_id, revision, Jsonb(dict.fromkeys(DOMAINS, "verified"))))
            for index, domain in enumerate(DOMAINS):
                locator = {"spec_id": "23.502", "version": "17.15.0", "clause": "4.2.2.2.2"} if (
                    domain == "spec"
                ) else {"domain": domain}
                details = {"observations": [{"line": 3, "event": "AUTHENTICATION_FAILURE"}] + [
                               {"line": line, "event": "AUTHENTICATION_REQUEST"}
                               for line in range(4, 4 + extra_observations)
                           ],
                           "assessment": {"outcome": SELECTION["outcome"], "observed_at": 3},
                           "ignored": "never-send-this-fixture"} if domain == "log" else {}
                evidence[domain] = uuid4()
                conn.execute("""
                    INSERT INTO agent_runs.run_steps (tenant_id, run_id, step_index, step_name, lease_epoch, output)
                    VALUES (%s, %s, %s, %s, 1, '{}')
                """, (tenant_id, run_id, index, domain))
                conn.execute("""
                    INSERT INTO agent_runs.run_evidence
                        (tenant_id, case_id, run_id, step_index, evidence_id, domain, locator,
                         locator_sha256, content_sha256, details)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """, (tenant_id, case_id, run_id, index, evidence[domain], domain, Jsonb(locator),
                      sha256_json(locator), sha256_json(details), Jsonb(details)))
                conn.execute("""
                    INSERT INTO agent_runs.report_evidence (tenant_id, run_id, version, evidence_id, summary)
                    VALUES (%s, %s, 1, %s, %s)
                """, (tenant_id, run_id, evidence[domain], domain))
        return run_id, evidence

    def start_summary(self, run, tenant=None, *, exit_after=None, **settings):
        env = {
            **os.environ, "AGENT_RUN_TENANT_ID": tenant or self.tenant, "AGENT_RUN_WORKER_DSN": self.worker,
            "AGENT_RUN_MODEL_URL": self.endpoint.url, "AGENT_RUN_MODEL_TAG": MODEL,
            "AGENT_RUN_MODEL_DIGEST": DIGEST, "AGENT_RUN_MODEL_CONTEXT_TOKENS": "50",
            "AGENT_RUN_MODEL_OUTPUT_TOKENS": "20", "AGENT_RUN_MODEL_TIMEOUT_SECONDS": "2", **settings,
        }
        command = ["-m", "free5gc_agent.run_service.worker"]
        if exit_after:
            command = ["-c", """
import os
import sys
from free5gc_agent.run_service.model_usage import ModelUsageStore
from free5gc_agent.run_service.worker import main

method = sys.argv.pop(1)
original = getattr(ModelUsageStore, method)

def interrupted(self, *args, **kwargs):
    result = original(self, *args, **kwargs)
    if method == "settle" or result == "dispatched":
        os._exit(47)
    return result

setattr(ModelUsageStore, method, interrupted)
raise SystemExit(main())
""", exit_after]
        process = subprocess.Popen(
            [sys.executable, "-B", *command, "--summarize-run", str(run), "--report-version", "1"],
            cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.addCleanup(self.stop_process, process)
        return process

    @staticmethod
    def stop_process(process):
        if process.poll() is None:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True, timeout=5)
            else:
                process.kill()
        process.communicate(timeout=10)

    def result(self, process, timeout=15):
        out, err = process.communicate(timeout=timeout)
        self.assertEqual(process.returncode, 0, err)
        return json.loads(out)

    def summarize(self, run, tenant=None, **settings):
        return self.result(self.start_summary(run, tenant, **settings))

    def assert_report_unchanged(self, run):
        version, = ReportStore(self.api).list_reports(self.tenant, run)
        self.assertEqual((version.version, version.root_cause), (1, "undetermined"))

    def test_C_M01_settles_actual_usage_and_keeps_report(self):
        self.budget(160)
        run, _ = self.seed_report()
        result = self.summarize(run)
        self.assertEqual((result["status"], result["usage_source"]), ("generated", "provider_reported"), result)
        self.assertEqual(result["explanation"]["observation_lines"], [3])
        request, = self.endpoint.calls
        self.assertEqual(request["options"], {"temperature": 0, "num_ctx": 50, "num_predict": 20})
        self.assertNotIn("never-send-this-fixture", json.dumps(request))
        usage = self.usage()
        self.assertEqual((usage["confirmed_input_tokens"], usage["confirmed_output_tokens"],
                          usage["reserved_tokens"]), (24, 16, 0))
        self.assert_report_unchanged(run)
        invalid, _ = self.seed_report()
        self.endpoint.response["message"] = {"content": json.dumps({**SELECTION, "observation_lines": [99]})}
        result = self.summarize(invalid)
        self.assertEqual((result["status"], result["usage_source"]), ("invalid_response", "provider_reported"))
        self.assertEqual(self.usage()["confirmed_output_tokens"], 32)

    def test_C_M02_competing_processes_share_only_their_tenant_budget(self):
        self.budget()
        first, _ = self.seed_report()
        second, _ = self.seed_report()
        other_tenant = self.tenant + "-other"
        third, _ = self.seed_report(other_tenant)
        self.budget(100, other_tenant)
        self.endpoint.chat_ready.clear()
        holding = self.start_summary(first, AGENT_RUN_MODEL_TIMEOUT_SECONDS="12")
        self.assertTrue(self.endpoint.chat_seen.wait(8))
        try:
            self.assertEqual(self.usage()["reserved_tokens"], 70)
            self.assertEqual(self.summarize(second)["status"], "budget_exhausted")
            self.assertEqual(self.summarize(first, other_tenant)["status"], "report_unavailable")
            independent = self.start_summary(third, other_tenant, AGENT_RUN_MODEL_TIMEOUT_SECONDS="12")
        finally:
            self.endpoint.chat_ready.set()
        self.assertEqual(self.result(holding)["status"], "generated")
        self.assertEqual(self.result(independent)["status"], "generated")
        self.assertEqual(len(self.endpoint.calls), 2)
        self.assertEqual(self.usage()["confirmed_input_tokens"], 24)
        self.assertEqual(self.usage(other_tenant)["confirmed_input_tokens"], 24)

    def test_C_M03_replay_and_conflicting_receipt_do_not_duplicate_usage(self):
        self.budget(200)
        run, _ = self.seed_report()
        self.endpoint.chat_ready.clear()
        first = self.start_summary(run, exit_after="settle", AGENT_RUN_MODEL_TIMEOUT_SECONDS="12")
        self.assertTrue(self.endpoint.chat_seen.wait(8))
        try:
            self.assertEqual(self.summarize(run)["status"], "in_progress")
        finally:
            self.endpoint.chat_ready.set()
        out, err = first.communicate(timeout=15)
        self.assertEqual((first.returncode, out), (47, ""), err)
        replay = self.summarize(run)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["status"], "generated")
        receipt = Reservation(UUID(replay["attempt_id"]), date.fromisoformat(self.day))
        store = ModelUsageStore(self.worker, self.tenant)
        self.assertEqual(store.settle(receipt, (24, 16), SELECTION, None)["status"], "settled")
        with self.assertLogs("free5gc_agent.run_service.model_usage", "ERROR"):
            self.assertEqual(store.settle(receipt, (50, 16), SELECTION, None)["status"], "settlement_conflict")
        self.assertEqual(self.usage()["confirmed_input_tokens"], 24)
        self.assertEqual(len(self.endpoint.calls), 1)

    def expire_leases(self):
        with psycopg.connect(self.admin) as conn:
            conn.execute("""
                UPDATE agent_runs.usage_events SET lease_until = clock_timestamp() - interval '1 second'
                WHERE tenant_id = %s AND state IN ('reserved', 'dispatched')
            """, (self.tenant,))

    def test_C_M04_worker_exit_before_and_after_dispatch(self):
        self.budget(240)
        before, _ = self.seed_report()
        self.endpoint.tags_ready.clear()
        preflight = self.start_summary(before)
        self.assertTrue(self.endpoint.tags_seen.wait(8))
        self.stop_process(preflight)
        self.endpoint.tags_ready.set()
        self.expire_leases()
        self.assertEqual(self.summarize(before)["status"], "generated")
        self.assertEqual(len(self.endpoint.calls), 1)
        self.assertEqual(self.usage()["unknown_tokens"], 0)
        after, _ = self.seed_report()
        self.endpoint.chat_seen.clear()
        self.endpoint.chat_ready.clear()
        dispatched = self.start_summary(after, AGENT_RUN_MODEL_TIMEOUT_SECONDS="12")
        self.assertTrue(self.endpoint.chat_seen.wait(8))
        self.stop_process(dispatched)
        self.endpoint.chat_ready.set()
        self.expire_leases()
        self.assertEqual(self.summarize(after)["status"], "usage_unknown")
        self.assertEqual(self.usage()["unknown_tokens"], 70)
        allowed, _ = self.seed_report()
        stopped = self.start_summary(allowed, exit_after="dispatch")
        out, err = stopped.communicate(timeout=15)
        self.assertEqual((stopped.returncode, out), (47, ""), err)
        self.expire_leases()
        self.assertEqual(self.summarize(allowed)["status"], "usage_unknown")
        self.assertEqual(self.usage()["unknown_tokens"], 140)
        self.assertEqual(len(self.endpoint.calls), 2)

    def test_C_M04_provider_timeout_and_invalid_usage_hold_budget(self):
        self.budget(210)
        slow, _ = self.seed_report()
        self.endpoint.chat_ready.clear()
        try:
            result = self.summarize(slow, AGENT_RUN_MODEL_TIMEOUT_SECONDS="1")
        finally:
            self.endpoint.chat_ready.set()
        self.assertEqual((result["status"], result["reason"]), ("usage_unknown", "MODEL_TIMEOUT"))
        for count in (None, True):
            uncounted, _ = self.seed_report()
            self.endpoint.response["prompt_eval_count"] = count
            self.assertEqual(self.summarize(uncounted)["usage_source"], "unknown")
        usage = self.usage()
        self.assertEqual((usage["unknown_tokens"], usage["confirmed_input_tokens"]), (210, 0))
        skipped, _ = self.seed_report()
        self.assertEqual(self.summarize(skipped)["status"], "budget_exhausted")
        self.assertEqual(len(self.endpoint.calls), 3)

    def test_C_M05_rollover_and_actual_overrun(self):
        yesterday, today = date(2025, 1, 1), date(2025, 1, 2)
        for day in (yesterday, today):
            set_model_budget(self.admin, self.tenant, day, 250, "fixture-admin")
        store = ModelUsageStore(self.worker, self.tenant)
        runs = [store.target(self.seed_report()[0], 1) for _ in range(3)]
        profile = {"input_hash": "b" * 64, "profile_hash": "c" * 64, "model": MODEL, "digest": DIGEST,
                   "estimate": 30, "input_limit": 50, "output_limit": 20}
        with patch("free5gc_agent.run_service.model_usage.UTC_DAY", f"DATE '{yesterday}'"):
            sent = store.reserve(runs[0], **profile)
            retained = store.reserve(runs[1], **profile)
            self.assertEqual(store.dispatch(runs[0], sent, 12), "dispatched")
        with patch("free5gc_agent.run_service.model_usage.UTC_DAY", f"DATE '{today}'"):
            self.assertEqual(store.dispatch(runs[1], retained, 12), "window_changed")
            self.assertEqual(store.reserve(runs[1], **profile).budget_day, today)
            self.assertEqual(store.settle(sent, (64, 18), SELECTION, None)["status"], "settled")
        with patch("free5gc_agent.run_service.model_usage.UTC_DAY", f"DATE '{yesterday}'"):
            self.assertEqual(store.reserve(runs[2], **profile)["status"], "budget_exhausted")
        prior = self.admin_command("model-usage", "--tenant", self.tenant, "--utc-day", str(yesterday))
        self.assertEqual((prior["confirmed_input_tokens"], prior["confirmed_output_tokens"],
                          prior["reserved_tokens"], prior["overrun_blocked"]), (64, 18, 0, True))
        self.assert_report_unchanged(runs[0].run_id)

    def withdraw(self, run_id, evidence_id, revision):
        return ReportStore(self.reviewer).withdraw(
            Identity(tenant_id=self.tenant, actor_id="fixture-admin"), run_id, evidence_id,
            WithdrawalRequest(operation_id=uuid4().hex, expected_revision=revision, reason="Fixture withdrawal"),
        )

    def test_C_M06_withdrawal_blocks_dispatch_or_hides_a_late_result(self):
        self.budget(200)
        stale, evidence = self.seed_report()
        self.endpoint.tags_ready.clear()
        request = self.start_summary(stale)
        self.assertTrue(self.endpoint.tags_seen.wait(8))
        try:
            self.assertEqual(self.withdraw(stale, evidence["log"], 0).evidence_revision, 1)
        finally:
            self.endpoint.tags_ready.set()
        self.assertEqual(self.result(request)["status"], "report_unavailable")
        self.assertEqual(len(self.endpoint.calls), 0)
        running, evidence = self.seed_report()
        self.endpoint.chat_ready.clear()
        request = self.start_summary(running, AGENT_RUN_MODEL_TIMEOUT_SECONDS="12")
        self.assertTrue(self.endpoint.chat_seen.wait(8))
        try:
            self.assertEqual(self.withdraw(running, evidence["log"], 1).evidence_revision, 2)
        finally:
            self.endpoint.chat_ready.set()
        stale_response = self.result(request)
        self.assertEqual(stale_response["status"], "report_unavailable")
        self.assertNotIn("explanation", stale_response)
        self.assertEqual(self.usage()["confirmed_input_tokens"], 24)
        self.assertEqual(self.usage()["reserved_tokens"], 0)
        self.assertNotIn("never-send-this-fixture", json.dumps(self.endpoint.calls))

    def test_C_M07_budget_administration_and_migration_are_repeatable(self):
        self.assertEqual(migrate(self.admin, *self.roles), [])
        self.admin_command("set-model-budget", "--tenant", self.tenant, "--utc-day", self.day,
                           "--limit-tokens", "100", "--actor", "fixture-admin")
        result = self.admin_command("model-usage", "--tenant", self.tenant, "--utc-day", self.day)
        self.assertEqual(result["limit_tokens"], 100)
        self.assertEqual(result["confirmed_input_tokens"], 0)
        self.assertEqual(result["confirmed_output_tokens"], 0)
        self.assertEqual(result["unknown_tokens"], 0)
        with psycopg.connect(self.api) as conn, self.assertRaises(psycopg.errors.InsufficientPrivilege):
            conn.execute("DELETE FROM agent_runs.usage_events")

    def test_C_M07_disabled_unconfigured_and_unreachable_budget_keep_report(self):
        run, _ = self.seed_report()
        disabled = dict.fromkeys(("AGENT_RUN_MODEL_URL", "AGENT_RUN_MODEL_TAG", "AGENT_RUN_MODEL_DIGEST",
                                 "AGENT_RUN_MODEL_CONTEXT_TOKENS", "AGENT_RUN_MODEL_OUTPUT_TOKENS"), "")
        self.assertEqual(self.summarize(run, **disabled)["status"], "model_disabled")
        self.assertEqual(self.summarize(run)["status"], "budget_unconfigured")
        bad_dsn = "postgresql://postgres@127.0.0.1:1/postgres?connect_timeout=1"
        self.assertEqual(self.summarize(run, AGENT_RUN_WORKER_DSN=bad_dsn)["status"], "budget_unavailable")
        self.assert_report_unchanged(run)
        self.assertEqual(self.endpoint.calls, [])

    def test_C_M08_real_local_ollama_usage_fields_and_limits(self):
        names = ("AGENT_RUN_REAL_OLLAMA_URL", "AGENT_RUN_REAL_OLLAMA_TAG", "AGENT_RUN_REAL_OLLAMA_DIGEST")
        if not all(os.environ.get(name) for name in names):
            self.skipTest("Set the real local Ollama URL, model tag and digest to run C-M08.")
        profile = {
            "AGENT_RUN_MODEL_URL": os.environ[names[0]], "AGENT_RUN_MODEL_TAG": os.environ[names[1]],
            "AGENT_RUN_MODEL_DIGEST": os.environ[names[2]], "AGENT_RUN_MODEL_CONTEXT_TOKENS": "2048",
            "AGENT_RUN_MODEL_OUTPUT_TOKENS": "192", "AGENT_RUN_MODEL_TIMEOUT_SECONDS": "120",
        }
        self.budget(2 * (2048 + 192))
        measured = []
        for extra in (0, 12):
            run, _ = self.seed_report(extra_observations=extra)
            result = self.result(self.start_summary(run, **profile), timeout=140)
            self.assertEqual((result["status"], result.get("usage_source")), ("generated", "provider_reported"), result)
            self.assertEqual(result["explanation"]["observation_lines"][0], 3)
            with psycopg.connect(self.admin) as conn:
                raw = conn.execute("""
                    SELECT input_tokens, output_tokens, estimated_input_tokens
                    FROM agent_runs.usage_events
                    WHERE tenant_id = %s AND attempt_id = %s
                """, (self.tenant, UUID(result["attempt_id"]))).fetchone()
            self.assertTrue(0 < raw[0] <= 2048 and 0 < raw[1] <= 192, raw)
            self.assert_report_unchanged(run)
            measured.append(raw)
        self.assertGreater(measured[1][0], measured[0][0])
        self.assertEqual(self.usage()["reserved_tokens"], 0)
        print(f"Real Ollama input/output/estimated-input tokens, short and extended: {measured}", flush=True)
