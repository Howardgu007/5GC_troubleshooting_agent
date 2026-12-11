"""Run operations inside the disposable recovery project's containers."""

from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
from threading import Thread
from uuid import UUID

import psycopg
from psycopg import sql

from free5gc_agent.run_service.access import change_case_grant
from free5gc_agent.run_service.evidence_collection import EvidenceSources
from free5gc_agent.run_service.migrate import migrate
from free5gc_agent.run_service.model_run import ModelProfile, summarize_run
from free5gc_agent.run_service.model_usage import ModelUsageStore, Reservation, set_model_budget
from free5gc_agent.run_service.models import Identity, sha256_json
from free5gc_agent.run_service.report_store import ReportStore
from free5gc_agent.run_service.review import review_once
from free5gc_agent.run_service.store import register_case_input
from free5gc_agent.run_service.worker import run_once
from free5gc_agent.run_service.worker_store import WorkerStore

from kong_fixture import CASE_ID, ROLES, TENANT


GAP_CASE = "AMF-RESTORE-GAP"
GAP_VIEWER = "gap-viewer"
DIGEST = "a" * 64


def configure_target(dsn):
    with psycopg.connect(dsn) as conn:
        for role in ROLES:
            conn.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(role), sql.Literal(os.environ[f"FIXTURE_{role.upper()}_PASSWORD"]),
            ))
    return migrate(dsn, *ROLES)


def seed(dsn):
    with psycopg.connect(dsn) as conn:
        payload, = conn.execute("""
            SELECT payload FROM agent_runs.case_inputs WHERE tenant_id = %s AND case_id = %s AND input_revision = 'v1'
        """, (TENANT, CASE_ID)).fetchone()
    identity = Identity(tenant_id=TENANT, actor_id="fixture-admin")
    payload["case"]["case_id"] = GAP_CASE
    register_case_input(dsn, identity, GAP_CASE, "v1", payload)
    change_case_grant(dsn, Identity(tenant_id=TENANT, actor_id="operator"), GAP_CASE, "operator", grant=True)
    assert change_case_grant(dsn, Identity(tenant_id=TENANT, actor_id=GAP_VIEWER), CASE_ID, "viewer", grant=True)
    set_model_budget(dsn, TENANT, datetime.now(UTC).date(), 900, "fixture-admin")


def inventory(dsn):
    with psycopg.connect(dsn) as conn:
        conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        tables = conn.execute("""
            SELECT tablename FROM pg_tables WHERE schemaname = 'agent_runs' ORDER BY tablename
        """).fetchall()
        result = {}
        for table, in tables:
            rows = conn.execute(sql.SQL("""
                SELECT row FROM (SELECT to_jsonb(t) AS row FROM agent_runs.{} AS t) AS snapshot
                ORDER BY row::text
            """).format(sql.Identifier(table))).fetchall()
            result[table] = {"rows": len(rows), "sha256": sha256_json([row for row, in rows])}
        return result


def sources_manifest(dsn):
    with psycopg.connect(dsn) as conn:
        rows = conn.execute("""
            SELECT domain, locator, content_sha256 FROM agent_runs.run_evidence
            WHERE tenant_id = %s AND case_id = %s ORDER BY step_index, evidence_id
        """, (TENANT, CASE_ID)).fetchall()
    distinct = {}
    for domain, locator, digest in rows:
        distinct[domain] = {"locator": locator, "content_sha256": digest}
    return distinct


def task(dsn, run_id):
    with psycopg.connect(dsn) as conn:
        row = conn.execute("""
            SELECT r.status, r.checkpoint_step, r.last_error, t.lease_epoch, t.lease_until > clock_timestamp()
            FROM agent_runs.runs AS r JOIN agent_runs.run_tasks AS t USING (tenant_id, run_id)
            WHERE r.tenant_id = %s AND r.run_id = %s
        """, (TENANT, run_id)).fetchone()
        steps = conn.execute("""
            SELECT step_name FROM agent_runs.run_steps WHERE tenant_id = %s AND run_id = %s ORDER BY step_index
        """, (TENANT, run_id)).fetchall()
    return dict(zip(("status", "checkpoint", "error", "lease_epoch", "lease_live"), row),
                steps=[step for step, in steps])


def fixture_clock(dsn, run_id, *, deadline):
    with psycopg.connect(dsn) as conn:
        column = sql.Identifier("deadline_at" if deadline else "lease_until")
        changed = conn.execute(sql.SQL("""
            UPDATE agent_runs.run_tasks SET {} = clock_timestamp() - interval '1 second'
            WHERE tenant_id = %s AND run_id = %s AND finished_at IS NULL
        """).format(column), (TENANT, run_id))
        assert changed.rowcount == 1


def verify_runtime_grants():
    dsn = os.environ["AGENT_RUN_DSN"]
    for statement in (
        "UPDATE agent_runs.run_tasks SET attempts = attempts WHERE false",
        "DELETE FROM agent_runs.usage_events WHERE false",
        "DELETE FROM agent_runs.case_grants WHERE false",
    ):
        with psycopg.connect(dsn) as conn:
            try:
                conn.execute(statement)
            except psycopg.errors.InsufficientPrivilege:
                continue
        raise AssertionError("API role unexpectedly has a privileged write grant")
    return True


def worker_sources():
    return EvidenceSources(
        os.environ.get("AGENT_RUN_MCP_URL") or None, Path(os.environ["AGENT_RUN_FREE5GC_REPO"]),
        Path(os.environ["AGENT_RUN_AMF_REPO"]), Path(os.environ["AGENT_RUN_HISTORY_CASES"]),
    )


def advance(dsn, run_id, steps):
    store = WorkerStore(dsn, TENANT)
    result = []
    for _ in range(steps):
        item = run_once(store, worker_sources())
        assert item and item["run_id"] == run_id and item["outcome"] == "completed", item
        result.append(item["step"])
    return result


def hold(dsn, run_id):
    claim = WorkerStore(dsn, TENANT, lease_seconds=300).claim()
    assert claim and str(claim.run_id) == run_id and claim.step_name == "parse_registration_log"
    return claim.lease_epoch


def seed_ledger(dsn, run_ids, states=("reported", "unknown", "expired", "dispatched")):
    store = ModelUsageStore(dsn, TENANT)
    ids = []
    for run_id, state in zip(run_ids, states, strict=True):
        target = store.target(UUID(run_id), 1)
        assert target is not None
        # Stable metadata for held states. The post-backup case uses true local HTTP, below.
        reservation = store.reserve(target, input_hash="b" * 64, profile_hash="c" * 64, model="restore:local",
                                    digest=DIGEST, estimate=20, input_limit=50, output_limit=20)
        assert isinstance(reservation, Reservation), reservation
        ids.append(str(reservation.attempt_id))
        if state == "expired":
            continue
        assert store.dispatch(target, reservation, 180) == "dispatched"
        if state != "dispatched":
            counts = (11, 9) if state == "reported" else None
            result = store.settle(reservation, counts, None, "recovery fixture")
            assert result["status"] == ("settled" if counts else "usage_unknown"), result
    return ids


def ledger_state(dsn, expire_id=None):
    with psycopg.connect(dsn) as conn:
        if expire_id:
            changed = conn.execute("""
                UPDATE agent_runs.usage_events SET lease_until = clock_timestamp() - interval '1 second'
                WHERE tenant_id = %s AND attempt_id = %s AND state = 'reserved'
            """, (TENANT, expire_id))
            assert changed.rowcount == 1
        return {str(attempt): [state, input_count, output_count, int(reserved), live]
                for attempt, state, input_count, output_count, reserved, live in conn.execute("""
                    SELECT attempt_id, state, input_tokens, output_tokens, reserved_tokens,
                           lease_until > clock_timestamp()
                    FROM agent_runs.usage_events WHERE tenant_id = %s
                """, (TENANT,))}


def gap_model(dsn, run_id):
    received = []

    class Endpoint(BaseHTTPRequestHandler):
        def do_GET(self):
            assert self.path == "/api/tags"
            self.reply({"models": [{"name": "restore:local", "digest": DIGEST}]})

        def do_POST(self):
            assert self.path == "/api/chat"
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            evidence = json.loads(request["messages"][1]["content"])
            received.append(datetime.now(UTC).isoformat())
            self.reply({"done": True, "prompt_eval_count": 13, "eval_count": 7, "message": {"content": json.dumps({
                "outcome": evidence["assessment"]["outcome"],
                "observation_lines": evidence["required_observation_lines"],
                "clause": evidence["spec_evidence"]["clause"],
            })}})

        def reply(self, data):
            body = json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            profile = ModelProfile(f"http://127.0.0.1:{server.server_port}", "restore:local", DIGEST, 50, 20, 5)
            result = summarize_run(ModelUsageStore(dsn, TENANT), UUID(run_id), 1, profile)
        finally:
            server.shutdown()
            thread.join()
    assert result["status"] == "generated" and len(received) == 1, result
    return {"attempt_id": result["attempt_id"], "run_id": run_id, "sent_utc": received[0],
            "input_tokens": 13, "output_tokens": 7, "http_requests": len(received)}


def main():
    action, *args = sys.argv[1:]
    if action in ("advance", "hold", "claim-probe", "review", "seed-ledger", "seed-unknown", "gap-model", "model-disabled"):
        worker = os.environ["AGENT_RUN_WORKER_DSN"]
        if action == "advance":
            return advance(worker, args[0], int(args[1]))
        if action == "hold":
            return hold(worker, args[0])
        if action == "claim-probe":
            claim = WorkerStore(worker, TENANT).claim()
            return None if claim is None else str(claim.run_id)
        if action == "review":
            return review_once(ReportStore(worker), TENANT, worker_sources())
        if action == "seed-ledger":
            return seed_ledger(worker, args)
        if action == "seed-unknown":
            return seed_ledger(worker, args, ("unknown",))
        if action == "model-disabled":
            return summarize_run(ModelUsageStore(worker, TENANT), UUID(args[0]), 1, None)
        return gap_model(worker, args[0])
    admin = os.environ["AGENT_RUN_ADMIN_DSN"]
    if action == "target-roles":
        return configure_target(admin)
    if action == "seed":
        return seed(admin)
    if action == "inventory":
        return inventory(admin)
    if action == "sources":
        return sources_manifest(admin)
    if action == "task":
        return task(admin, args[0])
    if action == "report":
        reports = ReportStore(admin).list_reports(TENANT, UUID(args[0]), int(args[1]))
        return reports[0].model_dump(mode="json") if reports else None
    if action in ("expire-lease", "expire-deadline"):
        return fixture_clock(admin, args[0], deadline=action == "expire-deadline")
    if action == "permissions":
        return verify_runtime_grants()
    if action == "ledger":
        return ledger_state(admin, *args)
    raise SystemExit("Unknown recovery fixture action.")


if __name__ == "__main__":
    print(json.dumps(main(), sort_keys=True))
