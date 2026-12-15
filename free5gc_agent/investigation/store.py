"""PostgreSQL transactions for admission, leased work and replay."""

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import timedelta
from importlib.resources import files
from uuid import UUID, uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .contracts import Actor, CaseInput, RevisionInput, RunInput
from .reports import candidate_report

ADMISSION_LOCK = 48190251
DISPATCH_LOCK = 48190252


class StoreError(Exception):
    def __init__(self, code: str, status: int):
        super().__init__(code)
        self.code, self.status = code, status


@dataclass(frozen=True)
class Limits:
    max_live_runs: int = 6
    max_model_in_flight: int = 1
    max_plans: int = 5
    max_searches: int = 4
    max_tokens: int = 65536
    context_tokens: int = 8192
    output_tokens: int = 1024
    run_seconds: int = 300
    call_seconds: int = 25
    active_ms: int = 150000

    def __post_init__(self):
        if any(type(value) is not int or value < 1 for value in asdict(self).values()):
            raise ValueError("investigation limits must be positive integers")


@dataclass(frozen=True)
class Job:
    run_id: UUID
    operation: int
    epoch: int
    kind: str
    payload: dict
    manifest: dict
    state: dict
    snapshot: CaseInput
    timeout: float


def _hash(value: dict) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _initial_state(description: str) -> dict:
    return {
        "objectives": {"case": {"key": "case", "question": description, "context_ids": []}},
        "hypotheses": {}, "observations": [], "clarification": None,
    }


def _same(existing: dict, fingerprint: str):
    if existing["fingerprint"] != fingerprint:
        raise StoreError("idempotency_conflict", 409)


class RunStore:
    def __init__(self, dsn: str, limits: Limits = Limits()):
        self.dsn, self.limits = dsn, limits

    def _connect(self):
        return psycopg.connect(self.dsn, row_factory=dict_row, connect_timeout=4)

    def migrate(self):
        with self._connect() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (ADMISSION_LOCK,))
            conn.execute("CREATE SCHEMA IF NOT EXISTS agent_investigation")
            conn.execute("CREATE TABLE IF NOT EXISTS agent_investigation.migrations (version text PRIMARY KEY, sha256 text NOT NULL)")
            migrations = files(__package__).joinpath("migrations")
            for item in sorted(migrations.iterdir(), key=lambda path: path.name):
                if not item.name.endswith(".sql"):
                    continue
                source = item.read_text(encoding="utf-8")
                digest = hashlib.sha256(source.encode()).hexdigest()
                installed = conn.execute(
                    "SELECT sha256 FROM agent_investigation.migrations WHERE version=%s", (item.name,)
                ).fetchone()
                if installed:
                    if installed["sha256"] != digest:
                        raise RuntimeError(f"migration changed: {item.name}")
                    continue
                conn.execute(source)
                conn.execute("INSERT INTO agent_investigation.migrations VALUES (%s,%s)", (item.name, digest))

    def _case(self, conn, actor: Actor, case_id: UUID, *, lock=False):
        query = "SELECT * FROM agent_investigation.cases WHERE id=%s AND tenant=%s AND owner=%s"
        found = conn.execute(query + (" FOR UPDATE" if lock else ""), (case_id, actor.tenant, actor.user)).fetchone()
        if not found:
            raise StoreError("case_not_found", 404)
        return found

    def create_case(self, actor: Actor, snapshot: CaseInput) -> dict:
        case_id, revision_id = uuid4(), uuid4()
        data = snapshot.model_dump(mode="json")
        with self._connect() as conn:
            conn.execute("INSERT INTO agent_investigation.cases VALUES (%s,%s,%s,%s)",
                         (case_id, actor.tenant, actor.user, revision_id))
            conn.execute("INSERT INTO agent_investigation.revisions VALUES (%s,%s,NULL,%s,%s,%s)",
                         (revision_id, case_id, f"initial-{revision_id}", _hash(data), Jsonb(data)))
        return {"case_id": case_id, "revision_id": revision_id}

    def revise(self, actor: Actor, case_id: UUID, request: RevisionInput, key: str) -> tuple[dict, bool]:
        digest = _hash(request.model_dump(mode="json"))
        with self._connect() as conn:
            case = self._case(conn, actor, case_id, lock=True)
            existing = conn.execute(
                "SELECT id,fingerprint FROM agent_investigation.revisions WHERE case_id=%s AND request_key=%s",
                (case_id, key),
            ).fetchone()
            if existing:
                _same(existing, digest)
                return {"case_id": case_id, "revision_id": existing["id"]}, False
            if case["head"] != request.expected_parent_revision:
                raise StoreError("revision_conflict", 409)
            revision_id = uuid4()
            conn.execute("INSERT INTO agent_investigation.revisions VALUES (%s,%s,%s,%s,%s,%s)",
                         (revision_id, case_id, case["head"], key, digest, Jsonb(request.snapshot.model_dump())))
            conn.execute("UPDATE agent_investigation.cases SET head=%s WHERE id=%s", (revision_id, case_id))
        return {"case_id": case_id, "revision_id": revision_id}, True

    def admit(self, actor: Actor, request: RunInput, key: str, planner_binding: dict, tool_version: str):
        digest = _hash(request.model_dump(mode="json"))
        with self._connect() as conn:
            self._case(conn, actor, request.case_id)
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (ADMISSION_LOCK,))
            existing = conn.execute(
                """SELECT id,fingerprint FROM agent_investigation.runs
                   WHERE tenant=%s AND owner=%s AND case_id=%s AND request_key=%s""",
                (actor.tenant, actor.user, request.case_id, key),
            ).fetchone()
            if existing:
                _same(existing, digest)
                return existing["id"], False
            revision = conn.execute(
                "SELECT parent_id,snapshot FROM agent_investigation.revisions WHERE case_id=%s AND id=%s",
                (request.case_id, request.revision_id),
            ).fetchone()
            if not revision:
                raise StoreError("revision_not_found", 404)
            prior = None
            if request.prior_run_id:
                prior = conn.execute(
                    """SELECT status,revision_id,state,deadline > clock_timestamp() AS live
                       FROM agent_investigation.runs WHERE id=%s AND case_id=%s AND tenant=%s AND owner=%s
                       FOR UPDATE""",
                    (request.prior_run_id, request.case_id, actor.tenant, actor.user),
                ).fetchone()
                if not prior:
                    raise StoreError("run_not_found", 404)
                if prior["status"] != "awaiting_input" or not prior["live"] or revision["parent_id"] != prior["revision_id"]:
                    raise StoreError("successor_conflict", 409)
            active = conn.execute(
                """SELECT count(*) AS n FROM agent_investigation.runs
                   WHERE status IN ('queued','running','awaiting_input') AND deadline > clock_timestamp()"""
            ).fetchone()["n"]
            if active - int(prior is not None) >= self.limits.max_live_runs:
                raise StoreError("run_capacity_reached", 503)
            run_id = uuid4()
            manifest = {
                "revision_id": str(request.revision_id),
                "input_sha256": _hash(revision["snapshot"]),
                "planner": planner_binding,
                "tool": tool_version,
                "policy": "local-investigation/v1",
                "limits": asdict(self.limits),
            }
            conn.execute(
                """INSERT INTO agent_investigation.runs
                   (id,case_id,revision_id,prior_run_id,tenant,owner,request_key,fingerprint,status,manifest,state,deadline)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'queued',%s,%s,clock_timestamp()+%s)""",
                (run_id, request.case_id, request.revision_id, request.prior_run_id, actor.tenant,
                 actor.user, key, digest, Jsonb(manifest), Jsonb(_initial_state(revision["snapshot"]["description"])),
                 timedelta(seconds=self.limits.run_seconds)),
            )
            conn.execute("INSERT INTO agent_investigation.tasks (run_id,kind,operation,payload) VALUES (%s,'plan',1,%s)",
                         (run_id, Jsonb({})))
            if prior:
                self._finish(conn, request.prior_run_id, prior["state"], "stopped", "superseded_input")
        return run_id, True

    def _run(self, conn, actor: Actor, run_id: UUID):
        result = conn.execute(
            """SELECT id,case_id,revision_id,prior_run_id,status,stop_reason,manifest,state,created_at,deadline
               FROM agent_investigation.runs WHERE id=%s AND tenant=%s AND owner=%s""",
            (run_id, actor.tenant, actor.user),
        ).fetchone()
        if not result:
            raise StoreError("run_not_found", 404)
        return result

    def run(self, actor: Actor, run_id: UUID):
        with self._connect() as conn:
            return self._run(conn, actor, run_id)

    def replay(self, actor: Actor, run_id: UUID) -> dict:
        with self._connect() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            run = self._run(conn, actor, run_id)
            events = conn.execute(
                "SELECT operation,kind,record FROM agent_investigation.events WHERE run_id=%s ORDER BY operation",
                (run_id,),
            ).fetchall()
            attempts = conn.execute(
                """SELECT operation,lease_epoch,kind,status,elapsed_ms,input_tokens,output_tokens
                   FROM agent_investigation.attempts WHERE run_id=%s ORDER BY operation,lease_epoch""",
                (run_id,),
            ).fetchall()
            report = conn.execute(
                "SELECT version,content FROM agent_investigation.reports WHERE run_id=%s ORDER BY version DESC LIMIT 1",
                (run_id,),
            ).fetchone()
        return {"run": run, "events": events, "attempts": attempts, "report": report}

    def _finish(self, conn, run_id: UUID, state: dict, status: str, reason: str | None):
        conn.execute("DELETE FROM agent_investigation.tasks WHERE run_id=%s", (run_id,))
        conn.execute("UPDATE agent_investigation.runs SET status=%s,stop_reason=%s,state=%s WHERE id=%s",
                     (status, reason, Jsonb(state), run_id))
        report = candidate_report(state, status=status, reason=reason)
        conn.execute(
            """INSERT INTO agent_investigation.reports (run_id,version,content)
               SELECT %s,coalesce(max(version),0)+1,%s FROM agent_investigation.reports WHERE run_id=%s""",
            (run_id, Jsonb(report), run_id),
        )

    def claim(self, planner_binding: dict, tool_version: str) -> Job | None:
        with self._connect() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (DISPATCH_LOCK,))
            parked = conn.execute(
                """SELECT id,state FROM agent_investigation.runs WHERE status='awaiting_input'
                   AND deadline <= clock_timestamp() ORDER BY deadline LIMIT 1 FOR UPDATE SKIP LOCKED"""
            ).fetchone()
            if parked:
                self._finish(conn, parked["id"], parked["state"], "stopped", "run_deadline")
            occupied = conn.execute(
                """SELECT count(*) AS n FROM agent_investigation.attempts
                   WHERE kind='plan' AND status IN ('reserved','dispatched','unknown')"""
            ).fetchone()["n"]
            row = conn.execute(
                """SELECT t.*,r.deadline,r.manifest,r.state,v.snapshot,clock_timestamp() AS now
                   FROM agent_investigation.tasks t JOIN agent_investigation.runs r ON r.id=t.run_id
                   JOIN agent_investigation.revisions v ON v.id=r.revision_id
                   WHERE (t.lease_until IS NULL OR t.lease_until <= clock_timestamp())
                   AND (t.kind='search' OR %s OR t.lease_until IS NOT NULL OR r.deadline <= clock_timestamp())
                   ORDER BY r.created_at,t.run_id LIMIT 1 FOR UPDATE OF t,r SKIP LOCKED""",
                (occupied < self.limits.max_model_in_flight,),
            ).fetchone()
            if not row:
                return None
            latest = conn.execute(
                """SELECT status FROM agent_investigation.attempts WHERE run_id=%s AND operation=%s AND lease_epoch=%s""",
                (row["run_id"], row["operation"], row["lease_epoch"]),
            ).fetchone()
            if latest and latest["status"] == "dispatched":
                conn.execute(
                    """UPDATE agent_investigation.attempts SET status='unknown',ended_at=clock_timestamp()
                       WHERE run_id=%s AND operation=%s AND lease_epoch=%s""",
                    (row["run_id"], row["operation"], row["lease_epoch"]),
                )
                self._finish(conn, row["run_id"], row["state"], "stopped", "interrupted_dispatch_unknown")
                return None
            if latest and latest["status"] == "reserved":
                conn.execute(
                    """UPDATE agent_investigation.attempts SET status='released',ended_at=clock_timestamp()
                       WHERE run_id=%s AND operation=%s AND lease_epoch=%s""",
                    (row["run_id"], row["operation"], row["lease_epoch"]),
                )
                if row["kind"] == "plan":
                    occupied -= 1
            manifest = row["manifest"]
            limits = Limits(**manifest["limits"])
            combined = conn.execute(
                """SELECT count(*) FILTER (WHERE kind='plan') AS plans,
                          count(*) FILTER (WHERE kind='search') AS searches,
                          coalesce(sum(input_tokens+output_tokens),0) AS tokens,
                          coalesce(sum(elapsed_ms),0) AS active
                   FROM agent_investigation.attempts WHERE run_id=%s AND status='completed'""",
                (row["run_id"],),
            ).fetchone()
            remaining = (row["deadline"] - row["now"]).total_seconds()
            timeout = min(remaining, limits.call_seconds, (limits.active_ms - combined["active"]) / 1000)
            reason = None
            if remaining <= 0:
                reason = "run_deadline"
            elif timeout <= 0:
                reason = "activity_budget"
            elif manifest["planner"] != planner_binding or manifest["tool"] != tool_version:
                reason = "binding_unavailable"
            elif row["kind"] == "plan" and (
                combined["plans"] >= limits.max_plans
                or combined["tokens"] + limits.context_tokens + limits.output_tokens > limits.max_tokens
            ):
                reason = "model_budget"
            elif row["kind"] == "search" and combined["searches"] >= limits.max_searches:
                reason = "search_budget"
            if reason:
                self._finish(conn, row["run_id"], row["state"], "stopped", reason)
                return None
            if row["kind"] == "plan" and occupied >= self.limits.max_model_in_flight:
                conn.execute("UPDATE agent_investigation.tasks SET lease_until=NULL WHERE run_id=%s", (row["run_id"],))
                conn.execute("UPDATE agent_investigation.runs SET status='queued' WHERE id=%s", (row["run_id"],))
                return None
            epoch = row["lease_epoch"] + 1
            conn.execute(
                """UPDATE agent_investigation.tasks SET lease_epoch=%s,lease_until=clock_timestamp()+%s
                   WHERE run_id=%s""",
                (epoch, timedelta(seconds=timeout + 5), row["run_id"]),
            )
            conn.execute("UPDATE agent_investigation.runs SET status='running' WHERE id=%s", (row["run_id"],))
            conn.execute(
                """INSERT INTO agent_investigation.attempts (run_id,operation,lease_epoch,kind,status)
                   VALUES (%s,%s,%s,%s,'reserved')""",
                (row["run_id"], row["operation"], epoch, row["kind"]),
            )
            return Job(row["run_id"], row["operation"], epoch, row["kind"], row["payload"], manifest,
                       row["state"], CaseInput.model_validate(row["snapshot"]), timeout)

    @staticmethod
    def _lock_job(conn, job: Job):
        return conn.execute(
            """SELECT r.deadline <= clock_timestamp() AS expired FROM agent_investigation.tasks t
               JOIN agent_investigation.runs r ON r.id=t.run_id
               WHERE t.run_id=%s AND t.operation=%s AND t.lease_epoch=%s AND
                 t.lease_until > clock_timestamp() AND r.status='running' FOR UPDATE OF t,r""",
            (job.run_id, job.operation, job.epoch),
        ).fetchone()

    def dispatch(self, job: Job) -> bool:
        with self._connect() as conn:
            row = self._lock_job(conn, job)
            if not row or row["expired"]:
                return False
            return conn.execute(
                """UPDATE agent_investigation.attempts SET status='dispatched',started_at=clock_timestamp()
                   WHERE run_id=%s AND operation=%s AND lease_epoch=%s AND status='reserved'""",
                (job.run_id, job.operation, job.epoch),
            ).rowcount == 1

    def complete(self, job: Job, *, state: dict, record: dict, elapsed_ms: int, tokens: tuple[int, int] | None,
                 next_kind: str | None = None, payload: dict | None = None,
                 status: str = "completed", reason: str | None = None, unknown: bool = False) -> bool:
        with self._connect() as conn:
            locked = self._lock_job(conn, job)
            usage = conn.execute(
                """UPDATE agent_investigation.attempts SET status=%s,ended_at=clock_timestamp(),
                      elapsed_ms=%s,input_tokens=%s,output_tokens=%s
                   WHERE run_id=%s AND operation=%s AND lease_epoch=%s AND status IN ('dispatched','unknown')""",
                ("unknown" if unknown else "completed", elapsed_ms, *(tokens or (None, None)),
                 job.run_id, job.operation, job.epoch),
            )
            if not locked or usage.rowcount != 1:
                # A late receipt can settle usage, never change the current investigation.
                return False
            conn.execute("INSERT INTO agent_investigation.events VALUES (%s,%s,%s,%s)",
                         (job.run_id, job.operation, job.kind, Jsonb(record)))
            if locked["expired"]:
                next_kind, status, reason = None, "stopped", "run_deadline"
            if next_kind:
                conn.execute(
                    """UPDATE agent_investigation.tasks SET kind=%s,operation=operation+1,payload=%s,lease_until=NULL
                       WHERE run_id=%s""",
                    (next_kind, Jsonb(payload or {}), job.run_id),
                )
                conn.execute("UPDATE agent_investigation.runs SET state=%s,status='queued' WHERE id=%s",
                             (Jsonb(state), job.run_id))
            else:
                self._finish(conn, job.run_id, state, status, reason)
        return True
