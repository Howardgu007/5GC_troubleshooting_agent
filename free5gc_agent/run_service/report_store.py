"""Consistent snapshots, versioned report publication and evidence withdrawal."""

from uuid import UUID

import psycopg
from psycopg import IsolationLevel
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .access import lock_case, require_case_role, visible_run
from .evidence import Evidence
from .models import Identity
from .report_models import DOMAINS, ReportClaim, ReportDraft, ReportVersion, ReviewSnapshot, Withdrawal, WithdrawalRequest


class WithdrawalConflictError(Exception):
    pass


def _lock_case_revision(conn, tenant_id: str, case_id: str) -> int | None:
    lock_case(conn, tenant_id, case_id)
    row = conn.execute("""
        SELECT evidence_revision FROM agent_runs.cases WHERE tenant_id = %s AND case_id = %s
    """, (tenant_id, case_id)).fetchone()
    return row["evidence_revision"] if row is not None else None


def _withdrawal_view(conn, tenant_id: str, run_id: UUID, row: dict) -> Withdrawal:
    affected = conn.execute("""
        SELECT version FROM agent_runs.report_evidence
        WHERE tenant_id = %s AND run_id = %s AND evidence_id = %s ORDER BY version
    """, (tenant_id, run_id, row["evidence_id"])).fetchall()
    return Withdrawal.model_validate({**row, "affected_versions": [item["version"] for item in affected]})


class ReportStore:
    def __init__(self, dsn: str):
        self.dsn = dsn

    def next_review(self, tenant_id: str) -> ReviewSnapshot | None:
        with psycopg.connect(self.dsn, row_factory=dict_row, connect_timeout=3) as conn:
            conn.isolation_level = IsolationLevel.REPEATABLE_READ
            run = conn.execute("""
                SELECT r.run_id, r.case_id, r.input_revision, r.spec_version, r.workflow_revision,
                    c.evidence_revision, i.input_sha256, i.payload
                FROM agent_runs.runs AS r
                JOIN agent_runs.cases AS c USING (tenant_id, case_id)
                JOIN agent_runs.case_inputs AS i USING (tenant_id, case_id, input_revision)
                WHERE r.tenant_id = %s AND r.status = 'awaiting_audit'
                ORDER BY r.created_at, r.run_id
                LIMIT 1
            """, (tenant_id,)).fetchone()
            if run is None:
                return None
            items = conn.execute("""
                SELECT e.evidence_id, e.domain, e.step_index, e.locator, e.content_sha256,
                    e.details, e.created_at
                FROM agent_runs.run_evidence AS e
                WHERE e.tenant_id = %s AND e.run_id = %s AND NOT EXISTS (
                    SELECT 1 FROM agent_runs.evidence_withdrawals AS w
                    WHERE w.tenant_id = e.tenant_id AND w.run_id = e.run_id AND w.evidence_id = e.evidence_id
                )
                ORDER BY e.step_index, e.evidence_id
            """, (tenant_id, run["run_id"])).fetchall()
            return ReviewSnapshot(**run, evidence=tuple(Evidence.model_validate(item) for item in items))

    def publish(self, tenant_id: str, snapshot: ReviewSnapshot, report: ReportDraft) -> int | None:
        params = (tenant_id, snapshot.run_id)
        ids = {claim.evidence_id for claim in report.claims}
        audited = {item.evidence_id: item.domain for item in snapshot.evidence}
        if len(ids) != len(report.claims) or not ids.issubset(audited):
            raise ValueError("Report references must be distinct members of the audited Run snapshot.")
        if report.audit_status == "references_verified" and (
            ids != set(audited) or set(audited.values()) != set(DOMAINS)
        ):
            raise ValueError("A verified report must cite the full audited four-domain snapshot.")
        with psycopg.connect(self.dsn, row_factory=dict_row, connect_timeout=3) as conn:
            conn.isolation_level = IsolationLevel.READ_COMMITTED
            current = _lock_case_revision(conn, tenant_id, snapshot.case_id)
            if current != snapshot.evidence_revision:
                return None
            pending = conn.execute("""
                SELECT 1 FROM agent_runs.runs
                WHERE tenant_id = %s AND run_id = %s AND case_id = %s AND status = 'awaiting_audit'
            """, (*params, snapshot.case_id)).fetchone()
            if pending is None:
                return None
            if ids:
                active = conn.execute("""
                    SELECT count(*) AS count
                    FROM agent_runs.run_evidence AS e
                    WHERE e.tenant_id = %s AND e.run_id = %s AND e.evidence_id = ANY(%s)
                        AND NOT EXISTS (
                            SELECT 1 FROM agent_runs.evidence_withdrawals AS w
                            WHERE w.tenant_id = e.tenant_id AND w.run_id = e.run_id AND w.evidence_id = e.evidence_id
                        )
                """, (*params, list(ids))).fetchone()
                if active["count"] != len(ids):
                    raise ValueError("A report reference is withdrawn or does not belong to this Run.")
            version = conn.execute("""
                INSERT INTO agent_runs.report_versions
                    (tenant_id, run_id, version, evidence_revision, audit_status, source_checks)
                SELECT %s, %s, COALESCE(MAX(version), 0) + 1, %s, %s, %s
                FROM agent_runs.report_versions WHERE tenant_id = %s AND run_id = %s
                RETURNING version
            """, (*params, current, report.audit_status, Jsonb(report.source_checks), *params)).fetchone()["version"]
            for claim in report.claims:
                conn.execute("""
                    INSERT INTO agent_runs.report_evidence (tenant_id, run_id, version, evidence_id, summary)
                    VALUES (%s, %s, %s, %s, %s)
                """, (*params, version, claim.evidence_id, claim.summary))
            conn.execute("""
                UPDATE agent_runs.runs SET status = %s, last_error = NULL
                WHERE tenant_id = %s AND run_id = %s
            """, ("succeeded" if report.audit_status == "references_verified" else "needs_review", *params))
            return version

    def withdraw(
        self, identity: Identity, run_id: UUID, evidence_id: UUID, request: WithdrawalRequest,
        *, enforce_grants: bool = False,
    ) -> Withdrawal | None:
        params = (identity.tenant_id, run_id)
        with psycopg.connect(self.dsn, row_factory=dict_row, connect_timeout=3) as conn:
            conn.isolation_level = IsolationLevel.READ_COMMITTED
            run = conn.execute("""
                SELECT case_id FROM agent_runs.runs WHERE tenant_id = %s AND run_id = %s
            """, params).fetchone()
            if run is None:
                return None
            case_id = run["case_id"]
            revision = _lock_case_revision(conn, identity.tenant_id, case_id)
            if revision is None:
                return None
            if enforce_grants:
                require_case_role(conn, identity, case_id, "reviewer")
            replay = conn.execute("""
                SELECT * FROM agent_runs.evidence_withdrawals
                WHERE tenant_id = %s AND run_id = %s AND operation_id = %s
            """, (*params, request.operation_id)).fetchone()
            if replay is not None:
                if (replay["evidence_id"], replay["requested_revision"], replay["reason"]) != (
                    evidence_id, request.expected_revision, request.reason,
                ):
                    raise WithdrawalConflictError("Withdrawal operation ID belongs to a different request.")
                return _withdrawal_view(conn, *params, replay)

            evidence = conn.execute("""
                SELECT 1 FROM agent_runs.run_evidence WHERE tenant_id = %s AND run_id = %s AND evidence_id = %s
            """, (*params, evidence_id)).fetchone()
            if evidence is None:
                return None
            if revision != request.expected_revision:
                raise WithdrawalConflictError("Evidence revision has changed.")
            event = conn.execute("""
                INSERT INTO agent_runs.evidence_withdrawals (
                    tenant_id, case_id, run_id, evidence_id, operation_id, requested_revision,
                    evidence_revision, reason, withdrawn_by
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (tenant_id, run_id, evidence_id) DO NOTHING
                RETURNING *
            """, (
                identity.tenant_id, case_id, run_id, evidence_id, request.operation_id,
                revision, revision + 1, request.reason, identity.actor_id,
            )).fetchone()
            if event is None:
                raise WithdrawalConflictError("Evidence has already been withdrawn.")
            conn.execute("""
                UPDATE agent_runs.cases SET evidence_revision = %s
                WHERE tenant_id = %s AND case_id = %s
            """, (revision + 1, identity.tenant_id, case_id))
            view = _withdrawal_view(conn, *params, event)
            latest = conn.execute("""
                SELECT MAX(version) AS version FROM agent_runs.report_versions
                WHERE tenant_id = %s AND run_id = %s
            """, params).fetchone()["version"]
            if latest in view.affected_versions:
                conn.execute("""
                    UPDATE agent_runs.runs SET status = 'awaiting_audit', last_error = 'evidence_withdrawn'
                    WHERE tenant_id = %s AND run_id = %s
                """, params)
            return view

    def list_reports(
        self, tenant_id: str, run_id: UUID, version: int | None = None, *, actor_id: str | None = None,
    ) -> list[ReportVersion] | None:
        params = (tenant_id, run_id)
        with psycopg.connect(self.dsn, row_factory=dict_row, connect_timeout=3) as conn:
            conn.isolation_level = IsolationLevel.REPEATABLE_READ
            if not visible_run(conn, tenant_id, run_id, actor_id):
                return None
            reports = conn.execute("""
                SELECT version, evidence_revision, audit_status, source_checks, created_at
                FROM agent_runs.report_versions
                WHERE tenant_id = %s AND run_id = %s AND (%s::integer IS NULL OR version = %s)
                ORDER BY version DESC
            """, (*params, version, version)).fetchall()
            claims = {}
            for row in conn.execute("""
                SELECT c.version, c.evidence_id, e.domain,
                    CASE WHEN w.evidence_id IS NULL THEN c.summary END AS summary,
                    CASE WHEN w.evidence_id IS NULL THEN 'active' ELSE 'withdrawn' END AS evidence_status
                FROM agent_runs.report_evidence AS c
                JOIN agent_runs.run_evidence AS e USING (tenant_id, run_id, evidence_id)
                LEFT JOIN agent_runs.evidence_withdrawals AS w USING (tenant_id, run_id, evidence_id)
                WHERE c.tenant_id = %s AND c.run_id = %s AND (%s::integer IS NULL OR c.version = %s)
                ORDER BY e.step_index, c.evidence_id
            """, (*params, version, version)):
                claims.setdefault(row["version"], []).append(ReportClaim.model_validate(row))
            results = []
            for report in reports:
                related = claims.get(report["version"], [])
                status = "needs_review" if any(item.evidence_status == "withdrawn" for item in related) else report["audit_status"]
                results.append(ReportVersion.model_validate({**report, "status": status, "claims": related}))
            return results
