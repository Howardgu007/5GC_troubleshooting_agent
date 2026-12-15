"""Model budget windows and persisted generation attempts."""

import logging
from dataclasses import dataclass
from datetime import date
from uuid import UUID, uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .access import lock_case


USAGE_TOTALS = """
    COALESCE(SUM(input_tokens), 0)::bigint AS confirmed_input_tokens,
    COALESCE(SUM(output_tokens), 0)::bigint AS confirmed_output_tokens,
    COALESCE(SUM(reserved_tokens) FILTER (WHERE state IN ('reserved', 'dispatched')), 0)::bigint
        AS reserved_tokens,
    COALESCE(SUM(reserved_tokens) FILTER (WHERE state = 'unknown'), 0)::bigint AS unknown_tokens
"""
UTC_DAY = "(clock_timestamp() AT TIME ZONE 'UTC')::date"
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SummaryTarget:
    run_id: UUID
    version: int
    case_id: str
    evidence_revision: int
    log: dict
    specification: dict


@dataclass(frozen=True)
class Reservation:
    attempt_id: UUID
    budget_day: date


class ModelUsageStore:
    def __init__(self, dsn: str, tenant_id: str):
        self.dsn = dsn
        self.tenant_id = tenant_id

    def connect(self):
        conn = psycopg.connect(self.dsn, connect_timeout=3, row_factory=dict_row)
        conn.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
        return conn

    def target(self, run_id: UUID, version: int) -> SummaryTarget | None:
        with self.connect() as conn:
            return self._target(conn, run_id, version)

    def _target(self, conn, run_id: UUID, version: int) -> SummaryTarget | None:
        rows = conn.execute("""
            SELECT r.case_id, p.evidence_revision, e.domain, e.locator, e.details
            FROM agent_runs.runs AS r
            JOIN agent_runs.cases AS c USING (tenant_id, case_id)
            JOIN agent_runs.report_versions AS p USING (tenant_id, run_id)
            JOIN agent_runs.report_evidence AS link USING (tenant_id, run_id, version)
            JOIN agent_runs.run_evidence AS e USING (tenant_id, run_id, evidence_id)
            WHERE r.tenant_id = %s AND r.run_id = %s AND p.version = %s
              AND r.status = 'succeeded' AND p.audit_status = 'references_verified'
              AND p.evidence_revision = c.evidence_revision AND e.domain IN ('log', 'spec')
              AND NOT EXISTS (
                  SELECT 1 FROM agent_runs.report_versions AS newer
                  WHERE newer.tenant_id = p.tenant_id AND newer.run_id = p.run_id AND newer.version > p.version
              )
        """, (self.tenant_id, run_id, version)).fetchall()
        by_domain = {row["domain"]: row for row in rows}
        if len(rows) != 2 or set(by_domain) != {"log", "spec"}:
            return None
        log, spec = by_domain["log"], by_domain["spec"]
        return SummaryTarget(run_id, version, log["case_id"], log["evidence_revision"], log["details"],
                             {key: spec["locator"][key] for key in ("spec_id", "version", "clause")})

    def _windows(self, conn, days: list[date]) -> dict:
        rows = conn.execute("""
            SELECT budget_day_utc, limit_tokens, overrun_at
            FROM agent_runs.model_budget_windows
            WHERE tenant_id = %s AND budget_day_utc = ANY(%s::date[]) ORDER BY budget_day_utc FOR UPDATE
        """, (self.tenant_id, days)).fetchall()
        return {row["budget_day_utc"]: row for row in rows}

    def _expire(self, conn, days: list[date]) -> None:
        conn.execute("""
            UPDATE agent_runs.usage_events
            SET state = CASE state WHEN 'reserved' THEN 'released' ELSE 'unknown' END,
                reason = CASE state WHEN 'reserved' THEN 'preflight_lease_expired' ELSE 'dispatch_lease_expired' END,
                finished_at = clock_timestamp()
            WHERE tenant_id = %s AND budget_day_utc = ANY(%s::date[])
              AND state IN ('reserved', 'dispatched') AND lease_until <= clock_timestamp()
        """, (self.tenant_id, days))

    def _attempt(self, conn, call_id: UUID) -> dict | None:
        return conn.execute("""
            SELECT attempt_id, budget_day_utc, state, selection, reason
            FROM agent_runs.usage_events
            WHERE tenant_id = %s AND logical_call_id = %s AND state <> 'released'
        """, (self.tenant_id, call_id)).fetchone()

    def reserve(self, target: SummaryTarget, *, input_hash: str, profile_hash: str,
                model: str, digest: str, estimate: int, input_limit: int, output_limit: int) -> Reservation | dict:
        with self.connect() as conn:
            lock_case(conn, self.tenant_id, target.case_id)
            if self._target(conn, target.run_id, target.version) != target:
                return {"status": "report_unavailable"}
            call = conn.execute("""
                SELECT logical_call_id, input_sha256, profile_sha256 FROM agent_runs.model_calls
                WHERE tenant_id = %s AND run_id = %s AND report_version = %s
            """, (self.tenant_id, target.run_id, target.version)).fetchone()
            call_id = call["logical_call_id"] if call is not None else uuid4()
            day = conn.execute(f"SELECT {UTC_DAY} AS day").fetchone()["day"]
            prior = self._attempt(conn, call_id)
            days = list({day, prior["budget_day_utc"]} if prior else {day})
            windows = self._windows(conn, days)
            self._expire(conn, days)
            if prior := self._attempt(conn, call_id):
                return {
                    "status": {"reserved": "in_progress", "dispatched": "in_progress",
                               "unknown": "usage_unknown", "reported": "settled"}[prior["state"]],
                    "selection": prior["selection"], "reason": prior["reason"], "replayed": True,
                    "attempt_id": str(prior["attempt_id"]),
                }
            if call is not None and (call["input_sha256"], call["profile_sha256"]) != (input_hash, profile_hash):
                return {"status": "model_profile_changed"}
            releases = conn.execute("""
                SELECT COUNT(*) AS count FROM agent_runs.usage_events
                WHERE tenant_id = %s AND logical_call_id = %s AND state = 'released' AND reason <> 'window_changed'
            """, (self.tenant_id, call_id)).fetchone()["count"]
            if releases >= 2:
                return {"status": "preflight_attempts_exhausted"}
            window = windows.get(day)
            if window is None:
                return {"status": "budget_unconfigured"}
            totals = conn.execute(f"""
                SELECT {USAGE_TOTALS} FROM agent_runs.usage_events WHERE tenant_id = %s AND budget_day_utc = %s
            """, (self.tenant_id, day)).fetchone()
            used = sum(totals.values())
            if window["overrun_at"] or used + input_limit + output_limit > window["limit_tokens"]:
                return {"status": "budget_exhausted"}
            if call is None:
                conn.execute("""
                    INSERT INTO agent_runs.model_calls (
                        tenant_id, logical_call_id, run_id, report_version, evidence_revision,
                        input_sha256, profile_sha256
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                """, (self.tenant_id, call_id, target.run_id, target.version, target.evidence_revision,
                      input_hash, profile_hash))
            attempt_id = uuid4()
            conn.execute("""
                INSERT INTO agent_runs.usage_events (
                    tenant_id, attempt_id, logical_call_id, budget_day_utc, provider, model, model_digest,
                    estimated_input_tokens, estimate_version, input_limit, output_limit, state, lease_until
                ) VALUES (%s, %s, %s, %s, 'ollama', %s, %s, %s, 'utf8-bytes-div4-v1', %s, %s, 'reserved',
                    clock_timestamp() + interval '15 seconds')
            """, (self.tenant_id, attempt_id, call_id, day, model, digest, estimate, input_limit, output_limit))
            return Reservation(attempt_id, day)

    def _release(self, conn, reservation: Reservation, reason: str) -> None:
        conn.execute("""
            UPDATE agent_runs.usage_events SET state = 'released', reason = %s, finished_at = clock_timestamp()
            WHERE tenant_id = %s AND attempt_id = %s AND state = 'reserved'
        """, (reason, self.tenant_id, reservation.attempt_id))

    def release(self, reservation: Reservation, reason: str) -> None:
        with self.connect() as conn:
            self._windows(conn, [reservation.budget_day])
            self._release(conn, reservation, reason)

    def dispatch(self, target: SummaryTarget, reservation: Reservation, timeout: int) -> str:
        with self.connect() as conn:
            lock_case(conn, self.tenant_id, target.case_id)
            windows = self._windows(conn, [reservation.budget_day])
            if self._target(conn, target.run_id, target.version) != target:
                self._release(conn, reservation, "report_unavailable")
                return "report_unavailable"
            day = conn.execute(f"SELECT {UTC_DAY} AS day").fetchone()["day"]
            if day != reservation.budget_day:
                self._release(conn, reservation, "window_changed")
                return "window_changed"
            if windows[day]["overrun_at"] is not None:
                self._release(conn, reservation, "budget_exhausted")
                return "budget_exhausted"
            row = conn.execute("""
                UPDATE agent_runs.usage_events
                SET state = 'dispatched', dispatched_at = clock_timestamp(),
                    lease_until = clock_timestamp() + %s * interval '1 second'
                WHERE tenant_id = %s AND attempt_id = %s AND state = 'reserved' AND lease_until > clock_timestamp()
                RETURNING attempt_id
            """, (timeout + 10, self.tenant_id, reservation.attempt_id)).fetchone()
            return "dispatched" if row else "preflight_lease_lost"

    def settle(self, reservation: Reservation, counts: tuple[int, int] | None,
               selection: dict | None, reason: str | None) -> dict:
        with self.connect() as conn:
            self._windows(conn, [reservation.budget_day])
            row = conn.execute("""
                SELECT state, input_tokens, output_tokens, input_limit, output_limit, selection, reason
                FROM agent_runs.usage_events WHERE tenant_id = %s AND attempt_id = %s
            """, (self.tenant_id, reservation.attempt_id)).fetchone()
            if row["state"] == "reported":
                if counts is not None and counts != (row["input_tokens"], row["output_tokens"]):
                    logger.error("model_settlement_conflict attempt_id=%s", reservation.attempt_id)
                    return {"status": "settlement_conflict"}
                return {"status": "settled", "selection": row["selection"], "reason": row["reason"]}
            if row["state"] not in ("dispatched", "unknown"):
                return {"status": "settlement_conflict"}
            if row["state"] == "unknown" and counts is None and row["selection"] is not None:
                return {"status": "usage_unknown", "selection": row["selection"], "reason": row["reason"]}
            if counts is not None and any(
                actual > row[limit] for actual, limit in zip(counts, ("input_limit", "output_limit"))
            ):
                conn.execute("""
                    UPDATE agent_runs.model_budget_windows SET overrun_at = COALESCE(overrun_at, clock_timestamp())
                    WHERE tenant_id = %s AND budget_day_utc = %s
                """, (self.tenant_id, reservation.budget_day))
            conn.execute("""
                UPDATE agent_runs.usage_events
                SET state = %s, input_tokens = %s, output_tokens = %s, selection = %s,
                    reason = %s, finished_at = clock_timestamp()
                WHERE tenant_id = %s AND attempt_id = %s
            """, ("reported" if counts is not None else "unknown", *(counts or (None, None)),
                  Jsonb(selection or row["selection"]) if selection or row["selection"] else None,
                  reason, self.tenant_id, reservation.attempt_id))
        return {"status": "settled" if counts is not None else "usage_unknown",
                "selection": selection or row["selection"], "reason": reason}


def set_model_budget(dsn: str, tenant: str, day: date, limit: int, actor: str) -> None:
    if not 0 <= limit <= 2**63 - 1:
        raise ValueError("Set --limit-tokens to a nonnegative 64-bit integer.")
    with psycopg.connect(dsn, connect_timeout=3) as conn:
        conn.execute("""
            INSERT INTO agent_runs.model_budget_windows (tenant_id, budget_day_utc, limit_tokens, configured_by)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (tenant_id, budget_day_utc) DO UPDATE
            SET limit_tokens = EXCLUDED.limit_tokens, configured_by = EXCLUDED.configured_by,
                configured_at = clock_timestamp()
        """, (tenant, day, limit, actor))
        current = conn.execute(f"""
            SELECT {USAGE_TOTALS} FROM agent_runs.usage_events WHERE tenant_id = %s AND budget_day_utc = %s
        """, (tenant, day)).fetchone()
        if sum(current) > limit:
            raise ValueError("The new model budget cannot be below existing confirmed and reserved usage.")


def model_usage(dsn: str, tenant: str, day: date, run_id: UUID | None = None) -> dict:
    with psycopg.connect(dsn, connect_timeout=3, row_factory=dict_row) as conn:
        conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        window = conn.execute("""
            SELECT limit_tokens, overrun_at IS NOT NULL AS overrun_blocked
            FROM agent_runs.model_budget_windows WHERE tenant_id = %s AND budget_day_utc = %s
        """, (tenant, day)).fetchone()
        totals = conn.execute(f"""
            SELECT {USAGE_TOTALS} FROM agent_runs.usage_events WHERE tenant_id = %s AND budget_day_utc = %s
        """, (tenant, day)).fetchone()
        groups = conn.execute(f"""
            SELECT c.run_id::text, e.provider, e.model, {USAGE_TOTALS},
                   COUNT(*) FILTER (WHERE dispatched_at IS NOT NULL) AS dispatched_attempts
            FROM agent_runs.usage_events AS e
            JOIN agent_runs.model_calls AS c USING (tenant_id, logical_call_id)
            WHERE e.tenant_id = %s AND e.budget_day_utc = %s AND (%s::uuid IS NULL OR c.run_id = %s)
            GROUP BY c.run_id, e.provider, e.model ORDER BY c.run_id, e.provider, e.model
        """, (tenant, day, run_id, run_id)).fetchall()
    return {
        "tenant_id": tenant, "budget_day_utc": day.isoformat(),
        **(window or {"limit_tokens": None, "overrun_blocked": False}), **totals, "runs": groups,
    }
