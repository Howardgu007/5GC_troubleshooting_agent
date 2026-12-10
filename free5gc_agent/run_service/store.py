"""PostgreSQL transactions for case input registration, Run admission and Run reads."""

from uuid import UUID, uuid4

import psycopg
from psycopg import IsolationLevel
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .access import lock_case, require_case_role, visible_run
from .evidence import EVIDENCE_STEPS, Evidence, EvidenceList
from .models import Identity, Run, RunRequest, sha256_json


class InputNotFoundError(Exception):
    pass


class InputRevisionConflictError(Exception):
    pass


class IdempotencyConflictError(Exception):
    pass


class QueueFullError(Exception):
    pass


_RUN_COLUMNS = """
    r.run_id, r.case_id, r.input_revision, r.spec_version,
    r.workflow_revision, r.status, r.created_at, r.checkpoint_step, r.last_error
"""

_EVIDENCE_VIEW = """
    SELECT e.evidence_id, e.domain, e.step_index, e.content_sha256, e.created_at,
        CASE WHEN w.evidence_id IS NULL THEN e.locator ELSE '{}'::jsonb END AS locator,
        CASE WHEN w.evidence_id IS NULL THEN e.details ELSE '{}'::jsonb END AS details,
        CASE WHEN w.evidence_id IS NULL THEN 'active' ELSE 'withdrawn' END AS status
    FROM agent_runs.run_evidence AS e
    LEFT JOIN agent_runs.evidence_withdrawals AS w USING (tenant_id, run_id, evidence_id)
"""


def register_case_input(
    dsn: str, identity: Identity, case_id: str, input_revision: str, payload: dict,
) -> str:
    digest = sha256_json(payload)
    with psycopg.connect(dsn, connect_timeout=3) as conn:
        conn.isolation_level = IsolationLevel.READ_COMMITTED
        conn.execute("""
            INSERT INTO agent_runs.cases (tenant_id, case_id, created_by)
            VALUES (%s, %s, %s) ON CONFLICT DO NOTHING
        """, (identity.tenant_id, case_id, identity.actor_id))
        params = (identity.tenant_id, case_id, input_revision)
        inserted = conn.execute("""
            INSERT INTO agent_runs.case_inputs
                (tenant_id, case_id, input_revision, payload, input_sha256, created_by)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT DO NOTHING
            RETURNING input_sha256
        """, (*params, Jsonb(payload), digest, identity.actor_id)).fetchone()
        if inserted is None:
            existing = conn.execute("""
                SELECT input_sha256 FROM agent_runs.case_inputs
                WHERE tenant_id = %s AND case_id = %s AND input_revision = %s
            """, params).fetchone()
            if existing is None or existing[0] != digest:
                raise InputRevisionConflictError
    return digest


def _get_admission(conn, tenant_id: str, scope: str, key: str) -> dict | None:
    return conn.execute(f"""
        SELECT {_RUN_COLUMNS}, i.request_sha256, c.input_sha256
        FROM agent_runs.idempotency_keys AS i
        JOIN agent_runs.runs AS r USING (tenant_id, run_id)
        JOIN agent_runs.case_inputs AS c USING (tenant_id, case_id, input_revision)
        WHERE i.tenant_id = %s AND i.key_scope = %s AND i.idempotency_key = %s
    """, (tenant_id, scope, key)).fetchone()


def _fingerprint(request: RunRequest, input_sha256: str) -> str:
    return sha256_json({"input_sha256": input_sha256, **request.model_dump()})


def _replay(existing: dict, request: RunRequest) -> tuple[Run, bool]:
    if existing["request_sha256"] != _fingerprint(request, existing["input_sha256"]):
        raise IdempotencyConflictError
    return Run.model_validate(existing), False


class RunStore:
    def __init__(self, dsn: str, *, queue_limit: int = 100, run_timeout_seconds: int = 900):
        if not (1 <= queue_limit <= 10000 and 1 <= run_timeout_seconds <= 86400):
            raise ValueError("Set a queue limit of 1–10000 and a Run timeout of 1–86400 seconds.")
        self.dsn = dsn
        self.queue_limit = queue_limit
        self.run_timeout_seconds = run_timeout_seconds

    def get(self, tenant_id: str, run_id: UUID, *, actor_id: str | None = None) -> Run | None:
        with psycopg.connect(self.dsn, row_factory=dict_row, connect_timeout=3) as conn:
            conn.isolation_level = IsolationLevel.REPEATABLE_READ
            if actor_id is not None and not visible_run(conn, tenant_id, run_id, actor_id):
                return None
            row = conn.execute(f"""
                SELECT {_RUN_COLUMNS} FROM agent_runs.runs AS r
                WHERE r.tenant_id = %s AND r.run_id = %s
            """, (tenant_id, run_id)).fetchone()
        return Run.model_validate(row) if row is not None else None

    def list_evidence(self, tenant_id: str, run_id: UUID, *, actor_id: str | None = None) -> EvidenceList | None:
        params = (tenant_id, run_id)
        with psycopg.connect(self.dsn, row_factory=dict_row, connect_timeout=3) as conn:
            conn.isolation_level = IsolationLevel.REPEATABLE_READ
            if actor_id is not None and not visible_run(conn, tenant_id, run_id, actor_id):
                return None
            visible = conn.execute("""
                SELECT c.evidence_revision FROM agent_runs.runs AS r
                JOIN agent_runs.cases AS c USING (tenant_id, case_id)
                WHERE r.tenant_id = %s AND r.run_id = %s
            """, params).fetchone()
            if visible is None:
                return None
            records = conn.execute(f"""
                {_EVIDENCE_VIEW}
                WHERE e.tenant_id = %s AND e.run_id = %s
                ORDER BY e.step_index, e.evidence_id
            """, params).fetchall()
            steps = conn.execute("""
                SELECT step_name, output->>'source_status' AS status
                FROM agent_runs.run_steps WHERE tenant_id = %s AND run_id = %s
            """, params)
            return EvidenceList(
                items=[Evidence.model_validate(record) for record in records],
                source_status={EVIDENCE_STEPS[s["step_name"]]: s["status"] for s in steps
                               if s["step_name"] in EVIDENCE_STEPS and s["status"] is not None},
                evidence_revision=visible["evidence_revision"],
            )

    def get_evidence(
        self, tenant_id: str, run_id: UUID, evidence_id: UUID, *, actor_id: str | None = None,
    ) -> Evidence | None:
        with psycopg.connect(self.dsn, row_factory=dict_row, connect_timeout=3) as conn:
            conn.isolation_level = IsolationLevel.REPEATABLE_READ
            if actor_id is not None and not visible_run(conn, tenant_id, run_id, actor_id):
                return None
            row = conn.execute(f"""
                {_EVIDENCE_VIEW}
                WHERE e.tenant_id = %s AND e.run_id = %s AND e.evidence_id = %s
            """, (tenant_id, run_id, evidence_id)).fetchone()
        return Evidence.model_validate(row) if row is not None else None

    def submit(
        self, identity: Identity, key: str, request: RunRequest, workflow_revision: str,
        *, enforce_grants: bool = False,
    ) -> tuple[Run, bool]:
        tenant_id = identity.tenant_id
        with psycopg.connect(self.dsn, row_factory=dict_row, connect_timeout=3) as conn:
            conn.isolation_level = IsolationLevel.READ_COMMITTED
            scope = ""
            if enforce_grants:
                lock_case(conn, tenant_id, request.case_id)
                require_case_role(conn, identity, request.case_id, "operator")
                scope = sha256_json({"actor_id": identity.actor_id, "case_id": request.case_id})
            existing = _get_admission(conn, tenant_id, scope, key)
            if existing is not None:
                return _replay(existing, request)

            case_input = conn.execute("""
                SELECT input_sha256 FROM agent_runs.case_inputs
                WHERE tenant_id = %s AND case_id = %s AND input_revision = %s
            """, (tenant_id, request.case_id, request.input_revision)).fetchone()
            if case_input is None:
                raise InputNotFoundError

            run_id = uuid4()
            reserved = conn.execute("""
                INSERT INTO agent_runs.idempotency_keys (tenant_id, key_scope, idempotency_key, run_id, request_sha256)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (tenant_id, key_scope, idempotency_key) DO NOTHING
                RETURNING run_id
            """, (tenant_id, scope, key, run_id, _fingerprint(request, case_input["input_sha256"]))).fetchone()
            if reserved is None:
                # A separate statement sees the winner committed after this transaction started.
                existing = _get_admission(conn, tenant_id, scope, key)
                if existing is None:
                    raise RuntimeError("Committed Run admission could not be read.")
                return _replay(existing, request)

            # Serialize only admission, so concurrent new Runs cannot exceed capacity.
            conn.execute("SELECT pg_advisory_xact_lock(1965937488, 2)")
            active = conn.execute("""
                SELECT count(*) AS count FROM agent_runs.runs
                WHERE status IN ('queued', 'running', 'retry_wait', 'awaiting_evidence')
            """).fetchone()
            if active["count"] >= self.queue_limit:
                raise QueueFullError

            row = conn.execute(f"""
                INSERT INTO agent_runs.runs AS r
                    (tenant_id, run_id, case_id, input_revision, spec_version, workflow_revision, created_by)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                RETURNING {_RUN_COLUMNS}
            """, (
                tenant_id, run_id, request.case_id, request.input_revision, request.spec_version,
                workflow_revision, identity.actor_id,
            )).fetchone()
            conn.execute("""
                INSERT INTO agent_runs.run_tasks (tenant_id, run_id, deadline_at)
                VALUES (%s, %s, clock_timestamp() + %s * interval '1 second')
            """, (tenant_id, run_id, self.run_timeout_seconds))
            return Run.model_validate(row), True
