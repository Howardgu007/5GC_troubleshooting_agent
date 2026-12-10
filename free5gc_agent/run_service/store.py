"""PostgreSQL transactions for case input registration, Run admission and Run reads."""

from uuid import UUID, uuid4

import psycopg
from psycopg import IsolationLevel
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .models import Identity, Run, RunRequest, sha256_json


class InputNotFoundError(Exception):
    pass


class InputRevisionConflictError(Exception):
    pass


class IdempotencyConflictError(Exception):
    pass


_RUN_COLUMNS = """
    r.run_id, r.case_id, r.input_revision, r.spec_version,
    r.workflow_revision, r.status, r.created_at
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


def _get_admission(conn, tenant_id: str, key: str) -> dict | None:
    return conn.execute(f"""
        SELECT {_RUN_COLUMNS}, i.request_sha256, c.input_sha256
        FROM agent_runs.idempotency_keys AS i
        JOIN agent_runs.runs AS r USING (tenant_id, run_id)
        JOIN agent_runs.case_inputs AS c USING (tenant_id, case_id, input_revision)
        WHERE i.tenant_id = %s AND i.idempotency_key = %s
    """, (tenant_id, key)).fetchone()


def _fingerprint(request: RunRequest, input_sha256: str) -> str:
    return sha256_json({"input_sha256": input_sha256, **request.model_dump()})


def _replay(existing: dict, request: RunRequest) -> tuple[Run, bool]:
    if existing["request_sha256"] != _fingerprint(request, existing["input_sha256"]):
        raise IdempotencyConflictError
    return Run.model_validate(existing), False


class RunStore:
    def __init__(self, dsn: str):
        self.dsn = dsn

    def get(self, tenant_id: str, run_id: UUID) -> Run | None:
        with psycopg.connect(self.dsn, row_factory=dict_row, connect_timeout=3) as conn:
            row = conn.execute(f"""
                SELECT {_RUN_COLUMNS} FROM agent_runs.runs AS r
                WHERE r.tenant_id = %s AND r.run_id = %s
            """, (tenant_id, run_id)).fetchone()
        return Run.model_validate(row) if row is not None else None

    def submit(
        self, identity: Identity, key: str, request: RunRequest, workflow_revision: str,
    ) -> tuple[Run, bool]:
        tenant_id = identity.tenant_id
        with psycopg.connect(self.dsn, row_factory=dict_row, connect_timeout=3) as conn:
            conn.isolation_level = IsolationLevel.READ_COMMITTED
            existing = _get_admission(conn, tenant_id, key)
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
                INSERT INTO agent_runs.idempotency_keys (tenant_id, idempotency_key, run_id, request_sha256)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (tenant_id, idempotency_key) DO NOTHING
                RETURNING run_id
            """, (tenant_id, key, run_id, _fingerprint(request, case_input["input_sha256"]))).fetchone()
            if reserved is None:
                # A separate statement sees the winner committed after this transaction started.
                existing = _get_admission(conn, tenant_id, key)
                if existing is None:
                    raise RuntimeError("Committed Run admission could not be read.")
                return _replay(existing, request)

            row = conn.execute(f"""
                INSERT INTO agent_runs.runs AS r
                    (tenant_id, run_id, case_id, input_revision, spec_version, workflow_revision, created_by)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                RETURNING {_RUN_COLUMNS}
            """, (
                tenant_id, run_id, request.case_id, request.input_revision, request.spec_version,
                workflow_revision, identity.actor_id,
            )).fetchone()
            conn.execute("INSERT INTO agent_runs.run_tasks (tenant_id, run_id) VALUES (%s, %s)", (tenant_id, run_id))
            return Run.model_validate(row), True
