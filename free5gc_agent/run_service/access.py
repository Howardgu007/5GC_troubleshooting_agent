"""Case grants and the lock shared by case writes, review and grant changes."""

import json
from typing import Literal
from uuid import UUID

import psycopg

from .models import Identity


CaseRole = Literal["viewer", "operator", "reviewer"]
CASE_ROLES = ("viewer", "operator", "reviewer")


class CaseNotVisibleError(Exception):
    pass


class CaseActionForbiddenError(Exception):
    pass


def lock_case(conn, tenant_id: str, case_id: str) -> None:
    key = json.dumps([tenant_id, case_id], ensure_ascii=False)
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 81749))", (key,))


def case_roles(conn, tenant_id: str, case_id: str, actor_id: str) -> set[str]:
    return {row["role"] for row in conn.execute("""
        SELECT role FROM agent_runs.case_grants
        WHERE tenant_id = %s AND case_id = %s AND actor_id = %s
    """, (tenant_id, case_id, actor_id))}


def require_case_role(conn, identity: Identity, case_id: str, role: CaseRole) -> None:
    roles = case_roles(conn, identity.tenant_id, case_id, identity.actor_id)
    if not roles:
        raise CaseNotVisibleError
    if role not in roles:
        raise CaseActionForbiddenError


def visible_run(conn, tenant_id: str, run_id: UUID, actor_id: str | None) -> bool:
    run = conn.execute("""
        SELECT case_id FROM agent_runs.runs WHERE tenant_id = %s AND run_id = %s
    """, (tenant_id, run_id)).fetchone()
    return run is not None and (
        actor_id is None or bool(case_roles(conn, tenant_id, run["case_id"], actor_id))
    )


def change_case_grant(dsn: str, identity: Identity, case_id: str, role: CaseRole, *, grant: bool) -> bool:
    with psycopg.connect(dsn, connect_timeout=3) as conn:
        lock_case(conn, identity.tenant_id, case_id)
        case = conn.execute("""
            SELECT 1 FROM agent_runs.cases WHERE tenant_id = %s AND case_id = %s
        """, (identity.tenant_id, case_id)).fetchone()
        if case is None:
            raise CaseNotVisibleError
        params = (identity.tenant_id, case_id, identity.actor_id, role)
        if grant:
            return conn.execute("""
                INSERT INTO agent_runs.case_grants (tenant_id, case_id, actor_id, role)
                VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING
            """, params).rowcount == 1
        return conn.execute("""
            DELETE FROM agent_runs.case_grants
            WHERE tenant_id = %s AND case_id = %s AND actor_id = %s AND role = %s
        """, params).rowcount == 1
