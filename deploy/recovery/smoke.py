"""Measure an isolated, full PostgreSQL backup and restore of a protected Run."""

from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime
import json
import os
from pathlib import Path
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
from deploy.kong.smoke import Lab, OFFICIAL_INPUTS, REQUEST, ROOT, expect, run, wait_for  # noqa: E402
from deploy.recovery.archive import Archive, RestoreRefused  # noqa: E402

KONG = HERE.parent / "kong"


DOMAINS = {"log", "spec", "source", "history"}
GAP_CASE = "AMF-RESTORE-GAP"
GAP_VIEWER = "gap-viewer"
MISSING_RUN = "00000000-0000-0000-0000-000000000000"


class DrillLab(Lab):
    def __init__(self, directory, source=None):
        super().__init__(directory, True, False)
        self.env["AGENT_RUN_QUEUE_LIMIT"] = "20"
        self.project = self.project.replace("5gca-kong-", "5gca-recovery-")
        if source is not None:
            self.image = source.image
            self.env["AGENT_IMAGE"] = self.image
            self.own_image = False
            self.ssl = source.ssl

    def helper(self, action, *args, worker=False):
        service = "worker" if worker else "admin"
        options = []
        if action == "target-roles":
            for role in ("RUN_API", "RUN_WORKER", "RUN_REVIEWER"):
                options.extend(("-e", f"FIXTURE_{role}_PASSWORD"))
        if action == "permissions":
            options.extend(("-e", "AGENT_RUN_DSN"))
        result = self.compose(
            "run", "-T", "--rm", "--no-deps", "--entrypoint", "python", *options,
            "-v", f"{HERE / 'recovery_fixture.py'}:/recovery/recovery_fixture.py:ro",
            "-v", f"{KONG / 'smoke_fixture.py'}:/recovery/kong_fixture.py:ro",
            service, "-B", "/recovery/recovery_fixture.py", action, *map(str, args),
        )
        return json.loads(result.stdout)

    def pg(self, *args, data=None, check=True):
        # The database is always the postgres container of this ephemeral project.
        command = ["docker", "compose", "--project-name", self.project]
        for path in self.files:
            command.extend(("-f", str(path)))
        return run([*command, "exec", "-T", "postgres", *args], env=self.env, input_data=data, check=check)

    def sql(self, statement):
        return self.pg("psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-U", "agent_admin", "-d", "agent_runs",
                       "-c", statement).stdout.decode().strip()

    def system_id(self):
        return self.sql("SELECT system_identifier FROM pg_control_system()")

    def now(self):
        return datetime.fromisoformat(self.sql("SELECT clock_timestamp()"))

    def start_database(self):
        self.compose("up", "-d", "--wait", "--wait-timeout", "60", "postgres")

    def start_api(self):
        self.compose("up", "-d", "--no-deps", "run-api")
        self.restart_gateway(KONG / "kong.yaml")

    def fence(self):
        self.compose("stop", "kong", "run-api", "worker")
        self.assert_fenced()

    def assert_fenced(self):
        active = self.compose("ps", "--status", "running", "--services").stdout.decode().split()
        assert not set(active) & {"kong", "run-api", "worker"}, active

    def submit_case(self, token, key, case="AMF-DEMO-001"):
        headers, body = expect(202, self.request(
            "POST", "/v1/runs", bearer=token, key=key, body={**REQUEST, "case_id": case},
        ))
        assert headers["location"] == f"/v1/runs/{body['run_id']}"
        return body["run_id"]

    def restore(self, archive):
        self.assert_fenced()
        empty = self.sql("""
            SELECT NOT EXISTS (
                SELECT 1 FROM pg_namespace WHERE nspname NOT LIKE 'pg_%' AND nspname NOT IN ('information_schema', 'public')
            ) AND NOT EXISTS (
                SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'public'
            )
        """) == "t"
        contents = archive.restore_input(self.system_id(), empty=empty)
        self.pg("pg_restore", "--list", data=contents)
        self.restore_transaction(contents)
        assert self.helper("target-roles") == [], "Unexpected migration after restoring identical schema"

    def restore_transaction(self, contents, *, check=True):
        return self.pg("pg_restore", "--dbname=agent_runs", "--username=agent_admin", "--single-transaction",
                       "--exit-on-error", "--no-owner", "--no-privileges", data=contents, check=check)


@dataclass
class DrillGate:
    pending_replays: set[str] = field(default_factory=set)
    pending_revocations: set[str] = field(default_factory=set)
    api_ready: bool = False

    def open_api(self, source, target):
        source.assert_fenced()
        if self.pending_revocations:
            raise RestoreRefused("Restore read probe is blocked by an unresolved revocation.")
        target.start_api()
        self.api_ready = True

    def replay(self, target, operator, key):
        if not self.api_ready or key in self.pending_replays:
            raise RestoreRefused("Replay is outside the reconciled restore boundary.")
        return target.submit(operator, key)

    def allow_workers(self, source):
        source.assert_fenced()
        if not self.api_ready or self.pending_replays or self.pending_revocations:
            raise RestoreRefused("Worker activation is blocked by unresolved restore differences.")


def must_refuse(action, message):
    try:
        action()
    except RestoreRefused as error:
        assert message in str(error), error
    else:
        raise AssertionError("The recovery preflight did not refuse the action")


def seed_source(source):
    source.helper("seed")
    token = source.token("operator")
    reviewer = source.token("reviewer")
    primary = source.submit_case(token, "restore-original")
    other = [source.submit_case(token, f"restore-ledger-{number}") for number in range(3)]
    gap_model = source.submit_case(token, "restore-gap-model", GAP_CASE)
    source.compose("up", "-d", "worker")
    for run_id in [primary, *other, gap_model]:
        report = source.report(f"/v1/runs/{run_id}", token, 1)
        assert report["status"] == "references_verified", report
        assert {claim["domain"] for claim in report["claims"]} == DOMAINS

    reservations = source.helper("seed-ledger", primary, *other, worker=True)
    source.helper("ledger", reservations[2])
    original = source.report(f"/v1/runs/{primary}", token, 1)
    spec_id = next(claim["evidence_id"] for claim in original["claims"] if claim["domain"] == "spec")
    path = f"/v1/runs/{primary}/evidence/{spec_id}/withdraw"
    operation = {"operation_id": "restore-spec", "expected_revision": 0, "reason": "Recovery fixture"}
    withdrawal = expect(200, source.request("POST", path, bearer=reviewer, body=operation))[1]
    v2 = source.report(f"/v1/runs/{primary}", token, 2)
    assert v2["status"] == "needs_review" and v2["source_checks"]["spec"] == "no_active_evidence"
    hidden = source.report(f"/v1/runs/{primary}", token, 1)
    assert any(claim["evidence_id"] == spec_id and claim["summary"] is None for claim in hidden["claims"])
    source.fixture("revoke", "viewer", "viewer")
    source.compose("stop", "worker")

    checkpoint = source.submit_case(token, "restore-checkpoint")
    assert source.helper("advance", checkpoint, 1, worker=True) == ["validate_case_input"]
    source.helper("hold", checkpoint, worker=True)
    audit = source.submit_case(token, "restore-awaiting-audit")
    source.helper("advance", audit, 6, worker=True)
    expired = source.submit_case(token, "restore-deadline")
    source.helper("expire-deadline", expired)
    return {
        "primary": primary, "withdrawn_spec": spec_id, "withdrawal": withdrawal, "v1": hidden, "v2": v2,
        "model_attempts": reservations, "gap_model": gap_model, "checkpoint": checkpoint, "audit": audit,
        "expired": expired, "checkpoint_state": source.helper("task", checkpoint),
    }


def backup(source, fixtures, directory):
    # Capture the application snapshot after all external writers are fenced.
    source.fence()
    assert source.sql("""
        SELECT COUNT(*) FROM pg_stat_activity
        WHERE datname = current_database() AND pid <> pg_backend_pid()
          AND (usename IN ('run_api', 'run_worker', 'run_reviewer') OR backend_xid IS NOT NULL)
    """) == "0"
    source.sql("""
        CREATE TABLE public.restore_drill_markers (name text PRIMARY KEY, recorded_at timestamptz NOT NULL
            DEFAULT clock_timestamp())
    """)
    marker = source.sql("INSERT INTO public.restore_drill_markers(name) VALUES ('backup') RETURNING recorded_at")
    before = source.now()
    contents = source.pg("pg_dump", "--format=custom", "--username=agent_admin", "--dbname=agent_runs").stdout
    after = source.now()
    archive = Archive.write(directory / "run.dump", contents, source.system_id())
    source.pg("pg_restore", "--list", data=contents)
    ledger = source.helper("ledger")
    attempts = fixtures["model_attempts"]
    assert [ledger[item][0] for item in attempts] == ["reported", "unknown", "reserved", "dispatched"]
    assert ledger[attempts[2]][4] is False and ledger[attempts[3]][4] is True
    sources = source.helper("sources")
    assert set(sources) == DOMAINS
    manifest = {
        "agent_commit": run(["git", "-c", f"safe.directory={ROOT}", "rev-parse", "HEAD"]).stdout.decode().strip(),
        "image_id": run(["docker", "image", "inspect", "--format", "{{.Id}}", source.image]).stdout.decode().strip(),
        "source_system": archive.source_system, "source_postgres": source.sql("SHOW server_version"),
        "bytes": archive.byte_count, "sha256": archive.digest,
        "dump_seconds": seconds(before, after), "marker": marker,
        "migration_versions": source.sql("SELECT string_agg(version::text, ',' ORDER BY version) FROM agent_runs.schema_migrations"),
        "inventory": source.helper("inventory"), "sources": sources,
        "ledger": {item: details[:4] for item, details in ledger.items()},
    }
    migrations = ROOT / "free5gc_agent" / "run_service" / "migrations"
    expected = sorted(int(path.name.split("_", 1)[0]) for path in migrations.glob("*.sql"))
    assert manifest["migration_versions"] == ",".join(map(str, expected))
    (directory / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return archive, manifest, after


def seconds(earlier, later):
    elapsed = (later - earlier).total_seconds()
    assert elapsed >= 0, "Clock moved backwards during the drill"
    return round(elapsed, 3)


def prepare_target(target, archive, manifest):
    target.start_database()
    begin = target.now()
    target.restore(archive)
    end = target.now()
    assert target.system_id() != manifest["source_system"]
    assert target.sql("SHOW server_version") == manifest["source_postgres"]
    assert target.sql("SELECT recorded_at FROM public.restore_drill_markers WHERE name = 'backup'") == manifest["marker"]
    assert target.helper("inventory") == manifest["inventory"]
    assert target.helper("sources") == manifest["sources"]
    assert {item: state[:4] for item, state in target.helper("ledger").items()} == manifest["ledger"]
    assert target.helper("permissions") is True
    return seconds(begin, end)


def verify_planned(source, target, archive, manifest, fixtures, fault):
    elapsed = prepare_target(target, archive, manifest)
    print("PASS D-R01 independent PostgreSQL restore, full ledger and evidence inventory", flush=True)
    gate = DrillGate()
    gate.open_api(source, target)
    token = source.token("operator")
    primary = f"/v1/runs/{fixtures['primary']}"
    assert target.report(primary, token, 1) == fixtures["v1"]
    assert target.report(primary, token, 2) == fixtures["v2"]
    missing = expect(404, target.request("GET", f"/v1/runs/{MISSING_RUN}/reports/1",
                                         bearer=source.token("viewer")))[1]
    for actor, tenant in (("viewer", None), ("outsider", "other-tenant")):
        bearer = source.token(actor) if tenant is None else source.token(actor, tenant=tenant)
        assert expect(404, target.request("GET", primary + "/reports/1", bearer=bearer))[1] == missing
    read_ready = target.now()
    print("PASS D-R02 restored grants, revoked token, and cross-tenant reads", flush=True)

    normal, replay = expect(200, gate.replay(target, token, "restore-original"))
    assert replay["run_id"] == fixtures["primary"] and normal["location"] == primary
    expect(409, target.request("POST", "/v1/runs", bearer=token, key="restore-original",
                               body={**REQUEST, "spec_version": "17.16.0"}))
    withdrawal_path = f"{primary}/evidence/{fixtures['withdrawn_spec']}/withdraw"
    event = expect(200, target.request("POST", withdrawal_path, bearer=source.token("reviewer"), body={
        "operation_id": "restore-spec", "expected_revision": 0, "reason": "Recovery fixture",
    }))[1]
    assert event == fixtures["withdrawal"]
    gate.allow_workers(source)
    held = fixtures["checkpoint"]
    assert target.helper("task", held) == fixtures["checkpoint_state"] and fixtures["checkpoint_state"]["lease_live"]
    assert target.helper("claim-probe", worker=True) is None
    assert target.helper("task", fixtures["expired"])["error"] == "run_deadline_exceeded"
    assert target.helper("claim-probe", worker=True) is None
    assert target.helper("task", held) == fixtures["checkpoint_state"]
    # Change only this disposable target's clock-dependent lease to exercise expiry promptly.
    target.helper("expire-lease", held)
    resumed = json.loads(target.compose("run", "-T", "--rm", "--no-deps", "worker", "--once").stdout)
    assert resumed == {"run_id": held, "step": "parse_registration_log", "outcome": "completed"}, resumed
    assert target.helper("task", held)["steps"] == ["validate_case_input", "parse_registration_log"]
    worker_ready = target.now()
    print("PASS D-R03 original key, unexpired lease, resumed checkpoint, and expired deadline", flush=True)
    target.compose("up", "-d", "spec")
    wait_for(lambda: target.compose("exec", "-T", "spec", "python", "-c",
                                    "import socket; socket.create_connection(('spec', 8765), 1).close()",
                                    check=False).returncode == 0, "restored four-source MCP")
    result = target.helper("review", worker=True)
    assert result["run_id"] == fixtures["audit"] and result["outcome"] == "references_verified", result
    report = target.report(f"/v1/runs/{fixtures['audit']}", token, 1)
    assert {claim["domain"] for claim in report["claims"]} == DOMAINS
    completed = target.now()
    target.fence()
    return {
        "fault_utc": fault.isoformat(), "read_ready_utc": read_ready.isoformat(),
        "worker_ready_utc": worker_ready.isoformat(), "restore_seconds": elapsed,
        "observed_rpo_seconds": seconds(datetime.fromisoformat(manifest["marker"]), fault),
        "api_rto_seconds": seconds(fault, read_ready), "worker_rto_seconds": seconds(fault, worker_ready),
        "verified_four_sources_rto_seconds": seconds(fault, completed), "missing_business_records": 0,
        "target_system": target.system_id(),
    }


def verify_unavailable_source(target, archive, manifest, fixtures):
    prepare_target(target, archive, manifest)
    result = target.helper("review", worker=True)
    assert result["run_id"] == fixtures["audit"] and result["outcome"] == "needs_review", result
    report = target.helper("report", fixtures["audit"], 1)
    assert report["status"] == "needs_review"
    assert report["source_checks"]["spec"] not in ("verified", "no_active_evidence"), report
    assert {domain for domain in DOMAINS if report["source_checks"][domain] == "verified"} == DOMAINS - {"spec"}
    target.assert_fenced()
    print("PASS D-R04 four-source re-audit and explicit failure with official MCP disconnected", flush=True)


def create_gap(source, directory, fixtures):
    source.start_api()
    operator = source.token("operator")
    run_id = source.submit_case(operator, "restore-gap-submit")
    source.fixture("revoke", GAP_VIEWER, "viewer")
    expect(404, source.request("GET", f"/v1/runs/{fixtures['primary']}/reports/1",
                               bearer=source.token(GAP_VIEWER)))
    receipt = source.helper("gap-model", fixtures["gap_model"], worker=True)
    gap = {"run_id": run_id, "key": "restore-gap-submit", "revoked": GAP_VIEWER, "model_receipt": receipt}
    journal = directory / "post-backup-events.json"
    journal.write_text(json.dumps(gap, indent=2), encoding="utf-8")
    source.fence()
    return journal, source.now()


def verify_gap(source, target, archive, manifest, fixtures, journal, fault):
    restore_seconds = prepare_target(target, archive, manifest)
    gap = json.loads(journal.read_text(encoding="utf-8"))
    receipt = gap["model_receipt"]
    assert receipt["run_id"] == fixtures["gap_model"] and receipt["http_requests"] == 1
    assert datetime.fromisoformat(manifest["marker"]) < datetime.fromisoformat(receipt["sent_utc"]) <= fault
    gate = DrillGate({gap["key"]}, {gap["revoked"]})
    target.assert_fenced()
    before = target.helper("inventory")
    assert target.helper("ledger").get(receipt["attempt_id"]) is None
    must_refuse(lambda: gate.open_api(source, target), "revocation")
    must_refuse(lambda: gate.replay(target, source.token("operator"), gap["key"]), "boundary")
    must_refuse(lambda: gate.allow_workers(source), "unresolved")
    result = target.helper("model-disabled", fixtures["gap_model"], worker=True)
    assert result["status"] == "model_disabled"
    assert target.helper("inventory") == before
    target.fixture("revoke", gap["revoked"], "viewer")
    gate.pending_revocations.remove(gap["revoked"])
    gate.open_api(source, target)
    operator = source.token("operator")
    expect(404, target.request("GET", f"/v1/runs/{gap['run_id']}", bearer=operator))
    expect(404, target.request("GET", f"/v1/runs/{fixtures['primary']}/reports/1",
                               bearer=source.token(GAP_VIEWER)))
    expect(200, target.request("GET", f"/v1/runs/{fixtures['primary']}/reports/1", bearer=operator))
    read_ready = target.now()
    must_refuse(lambda: gate.replay(target, operator, gap["key"]), "boundary")
    must_refuse(lambda: gate.allow_workers(source), "unresolved")
    target.fence()
    print("PASS D-R05 journal matched post-snapshot gaps and blocked unverified replay and model dispatch", flush=True)
    return {
        "fault_utc": fault.isoformat(), "read_ready_utc": read_ready.isoformat(),
        "restore_seconds": restore_seconds, "observed_rpo_seconds": seconds(datetime.fromisoformat(manifest["marker"]), fault),
        "api_rto_seconds": seconds(fault, read_ready), "worker_ready_utc": None, "model_ready_utc": None,
        "missing_business_records": {"run": 1, "revocation": 1, "model_attempt": 1},
        "target_system": target.system_id(),
    }


def verify_failed_restore(target, archive, directory):
    target.start_database()
    damage = directory / "damaged.dump"
    damage.write_bytes(archive.path.read_bytes()[:archive.byte_count // 2])
    damaged = Archive(damage, archive.source_system, archive.digest, archive.byte_count)
    must_refuse(lambda: target.restore(damaged), "digest")
    target.assert_fenced()
    system = target.system_id()
    contents = archive.restore_input(system, empty=True)
    # Inject an error after otherwise-valid preflight. The event trigger fails late in the restore transaction.
    target.sql("""
        CREATE TABLE public.restore_drill_sentinel (value integer);
        INSERT INTO public.restore_drill_sentinel VALUES (7);
        CREATE FUNCTION public.fail_restore_drill() RETURNS event_trigger LANGUAGE plpgsql AS $fn$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_event_trigger_ddl_commands() WHERE object_identity = 'agent_runs.usage_events')
               AND to_regclass('agent_runs.cases') IS NOT NULL THEN
                RAISE EXCEPTION 'drill failure after earlier restore objects';
            END IF;
        END;
        $fn$;
        CREATE EVENT TRIGGER fail_restore_drill ON ddl_command_end WHEN TAG IN ('CREATE TABLE')
            EXECUTE FUNCTION public.fail_restore_drill();
    """)
    failure = target.restore_transaction(contents, check=False)
    assert failure.returncode and b"drill failure after earlier restore objects" in failure.stderr, failure.stderr
    assert target.sql("SELECT value FROM public.restore_drill_sentinel") == "7"
    assert target.sql("SELECT to_regnamespace('agent_runs') IS NULL") == "t"
    target.assert_fenced()


def main():
    if len(sys.argv) != 1:
        raise SystemExit("The recovery drill uses only provisioned fixture databases and accepts no arguments.")
    missing = [name for name in OFFICIAL_INPUTS if not os.environ.get(name)]
    if missing:
        raise SystemExit("Set all four official-source inputs for the recovery drill: " + ", ".join(missing))
    with tempfile.TemporaryDirectory(prefix="5gca-recovery-") as temporary, ExitStack() as stack:
        directory = Path(temporary)
        source = DrillLab(directory)
        stack.callback(source.stop)
        source.start()
        fixtures = seed_source(source)
        archive, manifest, planned_fault = backup(source, fixtures, directory)

        def new_target():
            lab = DrillLab(directory, source)
            stack.callback(lab.stop)
            return lab

        planned = verify_planned(source, new_target(), archive, manifest, fixtures, planned_fault)
        journal, gap_fault = create_gap(source, directory, fixtures)
        gap_result = verify_gap(source, new_target(), archive, manifest, fixtures, journal, gap_fault)
        verify_failed_restore(new_target(), archive, directory)
        # This fresh restore uses the original archive after the injected failure, then tests a missing source.
        verify_unavailable_source(new_target(), archive, manifest, fixtures)
        print("PASS D-R06 corrupt input refused, late failure rolled back, fresh-target retry succeeded", flush=True)
        measurements = {
            "archive": {key: manifest[key] for key in ("sha256", "bytes", "dump_seconds", "marker", "agent_commit",
                                                       "image_id", "source_system", "source_postgres", "migration_versions")},
            "planned": planned, "post_backup_gap": gap_result,
        }
        print(json.dumps(measurements, sort_keys=True), flush=True)
        print("PASS D-R07 measured recovery point and independent read / Worker readiness", flush=True)


if __name__ == "__main__":
    main()
