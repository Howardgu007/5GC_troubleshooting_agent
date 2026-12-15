"""Exercise a named PostgreSQL recovery point using isolated base and WAL volumes."""

from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
from deploy.kong.smoke import OFFICIAL_INPUTS, ROOT, TENANT, expect, run, wait_for  # noqa: E402
from deploy.recovery.smoke import DOMAINS, GAP_CASE, GAP_VIEWER, DrillGate, DrillLab, must_refuse, seconds  # noqa: E402


SEGMENT_BYTES = 1024 * 1024
KEEP_KEY = "pitr-keep"
LATE_KEY = "pitr-after"
DATA_PATH = "/var/lib/postgresql/data"


@dataclass(frozen=True)
class Point:
    name: str
    lsn: str
    segment: str
    utc: datetime


class PhysicalLab(DrillLab):
    def __init__(self, directory, source=None, point=None, *, missing_wal=False):
        super().__init__(directory, source)
        self.project = self.project.replace("5gca-recovery-", "5gca-pitr-")
        if self.own_image:
            self.image = f"5gca-pitr-agent:{self.project}"
            self.env["AGENT_IMAGE"] = self.image
        self.base_volume = source.base_volume if source else f"{self.project}_physical"
        self.wal_volume = source.wal_volume if source else f"{self.project}_wal"
        postgres = {
            "volumes": [
                f"{HERE / 'wal.sh'}:/pitr-tools/wal.sh:ro",
                "physical:/backup" + (":ro" if source else ""),
                "wal:/archive" + (":ro" if source else ""),
            ],
        }
        if source is None:
            postgres["environment"] = {"POSTGRES_INITDB_ARGS": "--wal-segsize=1"}
            postgres["command"] = [
                "postgres", "-c", "wal_level=replica", "-c", "archive_mode=on",
                "-c", "track_commit_timestamp=on",
                "-c", "archive_command=sh /pitr-tools/wal.sh archive %p %f /archive",
            ]
        else:
            # A physical copy preserves role passwords and the PostgreSQL system identifier.
            for key in ("AGENT_RUN_DSN", "AGENT_RUN_WORKER_DSN", "AGENT_RUN_REVIEWER_DSN", "AGENT_RUN_ADMIN_DSN",
                        "AGENT_RUN_ADMIN_PASSWORD"):
                self.env[key] = source.env[key]
            archive = "/backup/missing" if missing_wal else "/archive"
            postgres["command"] = [
                "postgres", "-c", "hot_standby=on", "-c", "archive_mode=off", "-c", "primary_conninfo=",
                "-c", "track_commit_timestamp=on",
                "-c", f"restore_command=sh /pitr-tools/wal.sh restore %p %f {archive}",
                "-c", f"recovery_target_name={point.name}", "-c", f"recovery_target_timeline={int(point.segment[:8], 16)}",
                "-c", "recovery_target_action=pause",
            ]
        volumes = {"physical": {"name": self.base_volume}, "wal": {"name": self.wal_volume}}
        if source is not None:
            for volume in volumes.values():
                volume["external"] = True
        overlay = directory / (self.project + ".json")
        overlay.write_text(json.dumps({"services": {"postgres": postgres}, "volumes": volumes}), encoding="utf-8")
        self.files.append(overlay)

    def database_container(self):
        container = self.compose("ps", "-aq", "postgres").stdout.decode().strip()
        info, = json.loads(run(["docker", "inspect", container]).stdout)
        assert info["Config"]["Labels"]["com.docker.compose.project"] == self.project
        assert not info["HostConfig"]["PortBindings"], "PostgreSQL must have no published port"
        return info

    def prepare_source(self):
        self.compose("run", "-T", "--rm", "--no-deps", "--entrypoint", "sh", "postgres", "-ceu",
                     "install -d -m 0700 -o postgres -g postgres /archive /backup")
        self.start()
        self.helper("seed")
        assert int(self.sql("SELECT pg_size_bytes(current_setting('wal_segment_size'))")) == SEGMENT_BYTES
        self.compose("up", "-d", "worker")

    def prepare_target(self, source):
        self.assert_fenced()
        self.compose("create", "postgres")
        source_info = source.database_container()
        target_info = self.database_container()
        assert source_info["Id"] != target_info["Id"] and not source_info["State"]["Running"]
        source_mounts = {mount["Destination"]: mount for mount in source_info["Mounts"]}
        target_mounts = {mount["Destination"]: mount for mount in target_info["Mounts"]}
        assert target_mounts[DATA_PATH]["Type"] == "volume" and target_mounts[DATA_PATH]["RW"]
        assert target_mounts[DATA_PATH]["Name"] != source_mounts[DATA_PATH]["Name"]
        for path in ("/archive", "/backup"):
            assert target_mounts[path]["Name"] == source_mounts[path]["Name"] and not target_mounts[path]["RW"]
        assert source_info["HostConfig"]["NetworkMode"] != target_info["HostConfig"]["NetworkMode"]
        self.compose(
            "run", "-T", "--rm", "--no-deps", "--entrypoint", "sh", "postgres", "-ceu",
            'test -z "$(find "$PGDATA" -mindepth 1 -maxdepth 1 -print -quit)"; '
            'pg_verifybackup --quiet /backup/base; cp -a /backup/base/. "$PGDATA/"; '
            'test ! -e "$PGDATA/standby.signal"; touch "$PGDATA/recovery.signal"; '
            'chown postgres:postgres "$PGDATA/recovery.signal"; chmod 0700 "$PGDATA"',
        )
        self.compose("up", "-d", "postgres")

    def start_api(self):
        self.compose("up", "-d", "--no-deps", "run-api")
        self.restart_gateway(HERE / "kong-read.yaml")

    def reached(self, point):
        result = self.pg(
            "psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-U", "agent_admin", "-d", "agent_runs", "-c",
            "SELECT pg_is_in_recovery(), pg_get_wal_replay_pause_state(), "
            "current_setting('recovery_target_name'), pg_last_wal_replay_lsn()",
            check=False,
        )
        if result.returncode:
            return False
        recovery, state, name, replayed = result.stdout.decode().strip().split("|")
        return recovery == "t" and state == "paused" and name == point.name and position(replayed) >= position(point.lsn)

    def archived(self, segment):
        return self.pg("test", "-r", f"/archive/{segment}", check=False).returncode == 0


def position(lsn):
    high, low = lsn.split("/", 1)
    return (int(high, 16) << 32) | int(low, 16)


def wal_range(timeline, first, last):
    per_log = 2**32 // SEGMENT_BYTES
    for segment in range(position(first) // SEGMENT_BYTES, position(last) // SEGMENT_BYTES + 1):
        yield f"{timeline:08X}{segment // per_log:08X}{segment % per_log:08X}"


def mark(source, name):
    # All marker names are fixture constants.
    lsn, file_name = source.sql(f"""
        SELECT point, pg_walfile_name(point) FROM (SELECT pg_create_restore_point('{name}') AS point) AS marked
    """).split("|")
    return Point(name, lsn, file_name, source.now())


def run_receipt(source, run_id, key):
    committed, wal = source.sql(f"""
        SELECT pg_xact_commit_timestamp(xmin), pg_current_wal_flush_lsn() FROM agent_runs.idempotency_keys
        WHERE tenant_id = '{TENANT}' AND run_id = '{run_id}' AND idempotency_key = '{key}'
    """).split("|")
    return {"run_id": run_id, "key": key, "committed_utc": datetime.fromisoformat(committed).isoformat(), "flush_lsn": wal}


def online_basebackup(source, operator):
    command = ["docker", "compose", "--project-name", source.project]
    for file in source.files:
        command.extend(("-f", str(file)))
    before = source.now()
    process = subprocess.Popen([
        *command, "exec", "-T", "postgres", "runuser", "-u", "postgres", "--",
        "pg_basebackup", "--username=agent_admin", "--pgdata=/backup/base", "--format=plain",
        "--wal-method=stream", "--checkpoint=fast", "--max-rate=1024k", "--no-password",
    ], env=source.env, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        wait_for(lambda: source.sql("SELECT count(*) FROM pg_stat_progress_basebackup WHERE phase = 'streaming database files'") == "1",
                 "online base backup streaming", timeout=40)
        during = source.submit_case(operator, KEEP_KEY)
        receipt = source.now()
        submitted = run_receipt(source, during, KEEP_KEY)
        assert source.sql("SELECT count(*) FROM pg_stat_progress_basebackup") == "1", (
            "Run receipt must be captured before the online base backup finishes"
        )
        _, err = process.communicate(timeout=150)
        if process.returncode:
            raise RuntimeError(err.decode(errors="replace"))
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()
    finished = source.now()
    source.pg("pg_verifybackup", "--quiet", "/backup/base")
    manifest = json.loads(source.pg("cat", "/backup/base/backup_manifest").stdout)
    assert str(manifest["System-Identifier"]) == source.system_id()
    assert before <= datetime.fromisoformat(submitted["committed_utc"]) <= receipt <= finished
    print("PASS D-P01 online base backup, verified manifest, and committed Run during streaming", flush=True)
    return during, manifest, {
        "backup_start_utc": before.isoformat(), "submit_receipt_utc": receipt.isoformat(),
        "backup_end_utc": finished.isoformat(), "backup_seconds": seconds(before, finished),
        "keep_run": submitted,
        "postgres": source.sql("SHOW server_version"),
        "manifest_sha256": source.pg("sha256sum", "/backup/base/backup_manifest").stdout.decode().split()[0],
        "image_id": run(["docker", "image", "inspect", "--format", "{{.Id}}", source.image]).stdout.decode().strip(),
        "migrations": source.sql("SELECT string_agg(version::text, ',' ORDER BY version) FROM agent_runs.schema_migrations"),
        "wal_ranges": manifest["WAL-Ranges"], "source_system": source.system_id(),
    }


def model_commit(lab, attempt_id):
    return datetime.fromisoformat(lab.sql(f"""
        SELECT pg_xact_commit_timestamp(xmin) FROM agent_runs.usage_events
        WHERE tenant_id = '{TENANT}' AND attempt_id = '{attempt_id}' AND state = 'reported'
    """))


def archive_fixture(source, operator, manifest, late_model):
    # Deliberately block archive publication while the named point is written.
    failures = int(source.sql("SELECT failed_count FROM pg_stat_archiver"))
    source.pg("touch", "/archive/.drill-blocked")
    point = mark(source, "pitr_drill_keep")
    source.sql("SELECT pg_switch_wal()")
    wait_for(lambda: int(source.sql("SELECT failed_count FROM pg_stat_archiver")) > failures,
             "injected archive failure", timeout=45)
    assert not source.archived(point.segment), "Blocked archive collected the required WAL"
    failed = int(source.sql("SELECT failed_count FROM pg_stat_archiver"))
    source.pg("rm", "--", "/archive/.drill-blocked")

    late_run = source.submit_case(operator, LATE_KEY)
    late_submission = run_receipt(source, late_run, LATE_KEY)
    source.fixture("revoke", GAP_VIEWER, "viewer")
    receipt = source.helper("gap-model", late_model, worker=True)
    last_commit = model_commit(source, receipt["attempt_id"])
    latest = mark(source, "pitr_drill_latest")
    source.sql("SELECT pg_switch_wal()")
    wait_for(lambda: source.archived(point.segment) and source.archived(latest.segment),
             "continuous archive after retry", timeout=100)
    durable = source.now()
    timeline = int(point.segment[:8], 16)
    ranges = manifest["WAL-Ranges"]
    assert len(ranges) == 1 and ranges[0]["Timeline"] == timeline
    names = list(wal_range(timeline, ranges[0]["End-LSN"], latest.lsn))
    assert point.segment in names and all(source.archived(name) for name in names)
    assert source.pg("test", "!", "-e", "/backup/base/pg_wal/" + point.segment, check=False).returncode == 0
    archived_bytes = source.pg("sha256sum", *(f"/archive/{name}" for name in names)).stdout.decode().splitlines()
    hashes = dict(zip(names, (line.split()[0] for line in archived_bytes), strict=True))

    source.pg("runuser", "-u", "postgres", "--", "sh", "/pitr-tools/wal.sh", "archive",
              "/archive/" + point.segment, point.segment, "/archive")
    source.pg("sh", "-c", "printf 'different bytes' > /backup/wal-conflict")
    fingerprint = source.pg("sha256sum", "/archive/" + point.segment).stdout
    conflict = source.pg("runuser", "-u", "postgres", "--", "sh", "/pitr-tools/wal.sh", "archive",
                         "/backup/wal-conflict", point.segment, "/archive", check=False)
    assert conflict.returncode and b"WAL archive conflict" in conflict.stderr
    assert source.pg("sha256sum", "/archive/" + point.segment).stdout == fingerprint
    print("PASS D-P04 real archiver failure, catch-up, idempotent publication, and collision refusal", flush=True)
    return point, latest, {
        "late_submission": late_submission, "revoked": GAP_VIEWER, "receipt": receipt,
        "last_business_commit_utc": last_commit.isoformat(),
        "archive_failures_observed": failed - failures,
        "continuous_wal_sha256": hashes,
        "archive_observed_utc": durable.isoformat(),
        "latest_archive_delay_seconds": seconds(latest.utc, durable),
    }


def check_paused_identity(target, source_system, point):
    wait_for(lambda: target.reached(point), f"PostgreSQL paused at {point.name}", timeout=50)
    paused = target.now()
    assert target.system_id() == source_system
    target.assert_fenced()
    logs = target.compose("logs", "--no-color", "postgres").stdout.decode(errors="replace")
    assert f'recovery stopping at restore point "{point.name}"' in logs, logs
    return paused


def missing_wal_refuses_promotion(target, source, point):
    target.prepare_target(source)

    def cannot_reach_target():
        logs = target.compose("logs", "--no-color", "postgres").stdout.decode(errors="replace")
        return point.segment in logs and "recovery ended before configured recovery target was reached" in logs

    wait_for(cannot_reach_target, "required WAL rejected by PostgreSQL", timeout=25)
    target.assert_fenced()
    assert not target.reached(point)
    target.compose("stop", "postgres")


def selected_probe(source, target, point, gap, keep_run, retained_attempt, fault, source_system, expected_report):
    source.assert_fenced()
    assert "postgres" not in source.compose("ps", "--status", "running", "--services").stdout.decode().split()
    target.prepare_target(source)
    paused = check_paused_identity(target, source_system, point)
    report = target.helper("report", keep_run, 1)
    assert report == expected_report
    receipt = gap["receipt"]
    ledger = target.helper("ledger")
    assert ledger[retained_attempt][:4] == ["unknown", None, None, 70]
    assert receipt["attempt_id"] not in ledger
    assert target.sql("SHOW archive_mode") == "off" and target.sql("SELECT count(*) FROM pg_stat_wal_receiver") == "0"
    late_run = gap["late_submission"]["run_id"]
    assert target.sql(f"""
        SELECT count(*) FROM agent_runs.runs WHERE tenant_id = '{TENANT}' AND run_id = '{late_run}'
    """) == "0"
    assert target.sql(f"""
        SELECT count(*) FROM agent_runs.case_grants
        WHERE actor_id = '{GAP_VIEWER}' AND tenant_id = '{TENANT}'
    """) == "1"
    print("PASS D-P02 named recovery target paused; keep Run and report restored; later Run excluded", flush=True)

    late_key = gap["late_submission"]["key"]
    gate = DrillGate({late_key}, {GAP_VIEWER})
    must_refuse(lambda: gate.open_api(source, target), "revocation")
    must_refuse(lambda: gate.allow_workers(source), "unresolved")
    # Verify the source fence and the exact paused point again immediately before ending recovery.
    source.assert_fenced()
    assert target.reached(point)
    target.sql("SELECT pg_wal_replay_resume()")
    wait_for(lambda: target.sql("SELECT pg_is_in_recovery()") == "f", "explicit recovery completion")
    target.sql("CHECKPOINT")
    promoted_timeline = int(target.sql("SELECT timeline_id FROM pg_control_checkpoint()"))
    assert promoted_timeline > int(point.segment[:8], 16)
    target.fixture("revoke", GAP_VIEWER, "viewer")
    gate.pending_revocations.remove(GAP_VIEWER)
    gate.open_api(source, target)
    token = source.token("operator")
    path = f"/v1/runs/{keep_run}/reports/1"
    assert expect(200, target.request("GET", path, bearer=token))[1] == report
    expect(404, target.request("GET", path, bearer=source.token(GAP_VIEWER)))
    must_refuse(lambda: gate.replay(target, token, late_key), "boundary")
    for key in (KEEP_KEY, late_key, "pitr-new"):
        _, denied = expect(404, target.submit(token, key))
        assert denied["message"] == "no Route matched with those values"
    must_refuse(lambda: gate.allow_workers(source), "unresolved")
    assert target.helper("model-disabled", receipt["run_id"], worker=True)["status"] == "model_disabled"
    assert receipt["attempt_id"] not in target.helper("ledger")
    read_ready = target.now()
    target.fence()
    print("PASS D-P06 source fenced, new timeline, revocation restored, uncertain writes and model held", flush=True)
    return {
        "paused_utc": paused.isoformat(), "read_ready_utc": read_ready.isoformat(),
        "pause_rto_seconds": seconds(fault, paused), "api_read_rto_seconds": seconds(fault, read_ready),
        "worker_ready_utc": None, "model_ready_utc": None, "promoted_timeline": promoted_timeline,
    }


def main():
    if len(sys.argv) != 1:
        raise SystemExit("PITR drill accepts fixture inputs only through the documented environment variables.")
    missing = [name for name in OFFICIAL_INPUTS if not os.environ.get(name)]
    if missing:
        raise SystemExit("Set all four official-source inputs for PITR: " + ", ".join(missing))
    with tempfile.TemporaryDirectory(prefix="5gca-pitr-") as tmp, ExitStack() as stack:
        directory = Path(tmp)
        source = PhysicalLab(directory)
        stack.callback(source.stop)
        source.prepare_source()
        operator = source.token("operator")
        late_model = source.submit_case(operator, "pitr-late-model", GAP_CASE)
        assert source.report(f"/v1/runs/{late_model}", operator, 1)["status"] == "references_verified"
        keep, manifest, metrics = online_basebackup(source, operator)
        expected_report = source.report(f"/v1/runs/{keep}", operator, 1)
        assert expected_report["status"] == "references_verified"
        assert {claim["domain"] for claim in expected_report["claims"]} == DOMAINS
        metrics["sources"] = source.helper("sources")
        assert set(metrics["sources"]) == DOMAINS
        seed_attempt, = source.helper("seed-unknown", keep, worker=True)
        source.compose("stop", "worker")
        point, latest, gap = archive_fixture(source, operator, manifest, late_model)
        (directory / "pitr-journal.json").write_text(json.dumps(gap, indent=2), encoding="utf-8")
        source.pg("sh", "-ceu", 'cp -a /backup/base /backup/corrupt; printf x >> /backup/corrupt/postgresql.conf')
        corrupted = source.pg("pg_verifybackup", "--quiet", "/backup/corrupt", check=False)
        assert corrupted.returncode and b"postgresql.conf" in corrupted.stderr, corrupted.stderr
        source.pg("pg_verifybackup", "--quiet", "/backup/base")
        source.pg("sh", "-ceu", 'cp -a /archive /backup/missing; rm -- "/backup/missing/$1"', "copy", point.segment)
        source.fence()
        fault = source.now()
        source.compose("stop", "postgres")
        gap = json.loads((directory / "pitr-journal.json").read_text(encoding="utf-8"))
        sent = datetime.fromisoformat(gap["receipt"]["sent_utc"])
        commit = datetime.fromisoformat(gap["last_business_commit_utc"])
        late_submission = datetime.fromisoformat(gap["late_submission"]["committed_utc"])
        assert point.utc < late_submission < sent <= commit < latest.utc
        assert gap["receipt"]["http_requests"] == 1

        def target_at(target_point, *, missing_wal=False):
            target = PhysicalLab(directory, source, target_point, missing_wal=missing_wal)
            stack.callback(target.stop)
            return target

        missing_wal_refuses_promotion(target_at(point, missing_wal=True), source, point)
        selected = selected_probe(
            source, target_at(point), point, gap, keep, seed_attempt, fault, metrics["source_system"], expected_report,
        )
        print("PASS D-P03 bad base rejected, required WAL gap held closed, complete chain restored", flush=True)

        tail = target_at(latest)
        tail.prepare_target(source)
        check_paused_identity(tail, metrics["source_system"], latest)
        late_run = gap["late_submission"]["run_id"]
        assert tail.sql(f"SELECT count(*) FROM agent_runs.runs WHERE run_id = '{late_run}'") == "1"
        assert tail.helper("ledger")[gap["receipt"]["attempt_id"]][:3] == ["reported", 13, 7]
        assert model_commit(tail, gap["receipt"]["attempt_id"]) == commit
        assert tail.sql("""
            SELECT count(*) FROM agent_runs.case_grants
            WHERE actor_id = 'gap-viewer' AND tenant_id = 'kong-acceptance'
        """) == "0"
        print("PASS D-P05 retention dry-run checked by the preceding unit tests", flush=True)
        print("PASS D-P07 latest archived point restored separately and compared with chosen rollback", flush=True)
        print(json.dumps({
            "backup": metrics, "archive": gap, "fault_utc": fault.isoformat(),
            "chosen_point": {"utc": point.utc.isoformat(), "lsn": point.lsn, "segment": point.segment},
            "latest_point": {"utc": latest.utc.isoformat(), "lsn": latest.lsn, "segment": latest.segment},
            "observed_archive_rpo_seconds": seconds(commit, fault),
            "selected_rollback_seconds": seconds(point.utc, fault), "selected": selected,
        }, sort_keys=True), flush=True)


if __name__ == "__main__":
    main()
