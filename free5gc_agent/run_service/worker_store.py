"""Claim and commit one investigation step using a short PostgreSQL lease."""

from dataclasses import dataclass
from uuid import UUID

import psycopg
from psycopg import IsolationLevel
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


STEPS = ("validate_case_input", "parse_registration_log")


class LostLeaseError(Exception):
    pass


@dataclass(frozen=True)
class Claim:
    run_id: UUID
    case_id: str
    input_revision: str
    input_sha256: str
    spec_version: str
    workflow_revision: str
    step_index: int
    lease_epoch: int
    attempts: int
    payload: dict

    @property
    def step_name(self) -> str:
        return STEPS[self.step_index]


class WorkerStore:
    def __init__(
        self, dsn: str, tenant_id: str, *, lease_seconds: int = 30,
        max_attempts: int = 3, retry_seconds: int = 5,
    ):
        if not (1 <= lease_seconds <= 300 and 1 <= max_attempts <= 100 and 0 <= retry_seconds <= 300):
            raise ValueError("Set lease seconds to 1–300, attempts to 1–100 and retry seconds to 0–300.")
        self.dsn = dsn
        self.tenant_id = tenant_id
        self.lease_seconds = lease_seconds
        self.max_attempts = max_attempts
        self.retry_seconds = retry_seconds

    def claim(self) -> Claim | None:
        with psycopg.connect(self.dsn, row_factory=dict_row, connect_timeout=3) as conn:
            conn.isolation_level = IsolationLevel.READ_COMMITTED
            task = conn.execute("""
                SELECT run_id, attempts, deadline_at <= clock_timestamp() AS expired
                FROM agent_runs.run_tasks
                WHERE tenant_id = %s AND finished_at IS NULL
                    AND (deadline_at <= clock_timestamp() OR (
                        available_at <= clock_timestamp()
                        AND (lease_until IS NULL OR lease_until <= clock_timestamp())
                    ))
                ORDER BY available_at, run_id
                LIMIT 1
                FOR UPDATE SKIP LOCKED
            """, (self.tenant_id,)).fetchone()
            if task is None:
                return None
            params = (self.tenant_id, task["run_id"])
            if task["expired"] or task["attempts"] >= self.max_attempts:
                error = "run_deadline_exceeded" if task["expired"] else "step_attempts_exhausted"
                conn.execute("""
                    UPDATE agent_runs.run_tasks SET lease_until = NULL, finished_at = clock_timestamp()
                    WHERE tenant_id = %s AND run_id = %s
                """, params)
                conn.execute("""
                    UPDATE agent_runs.runs SET status = 'failed', last_error = %s
                    WHERE tenant_id = %s AND run_id = %s
                """, (error, *params))
                return None

            leased = conn.execute("""
                UPDATE agent_runs.run_tasks
                SET lease_until = LEAST(deadline_at, clock_timestamp() + %s * interval '1 second'),
                    lease_epoch = lease_epoch + 1, attempts = attempts + 1
                WHERE tenant_id = %s AND run_id = %s
                RETURNING lease_epoch, attempts
            """, (self.lease_seconds, *params)).fetchone()
            run = conn.execute("""
                UPDATE agent_runs.runs SET status = 'running'
                WHERE tenant_id = %s AND run_id = %s
                RETURNING run_id, case_id, input_revision, spec_version, workflow_revision,
                    checkpoint_step AS step_index
            """, params).fetchone()
            source = conn.execute("""
                SELECT payload, input_sha256
                FROM agent_runs.case_inputs
                WHERE tenant_id = %s AND case_id = %s AND input_revision = %s
            """, (self.tenant_id, run["case_id"], run["input_revision"])).fetchone()
            return Claim(**run, **leased, **source)

    def _release(self, conn, claim: Claim, *, finished: bool, delay_seconds: int, attempts: int) -> None:
        updated = conn.execute("""
            UPDATE agent_runs.run_tasks
            SET available_at = clock_timestamp() + %s * interval '1 second',
                lease_until = NULL,
                finished_at = CASE WHEN %s THEN clock_timestamp() END,
                attempts = %s
            WHERE tenant_id = %s AND run_id = %s AND lease_epoch = %s
                AND finished_at IS NULL AND lease_until > clock_timestamp()
            RETURNING run_id
        """, (
            delay_seconds, finished, attempts,
            self.tenant_id, claim.run_id, claim.lease_epoch,
        )).fetchone()
        if updated is None:
            raise LostLeaseError

    def complete(self, claim: Claim, output: dict) -> None:
        next_step = claim.step_index + 1
        finished = next_step == len(STEPS)
        with psycopg.connect(self.dsn, connect_timeout=3) as conn:
            self._release(conn, claim, finished=finished, delay_seconds=0, attempts=0)
            conn.execute("""
                INSERT INTO agent_runs.run_steps (tenant_id, run_id, step_index, step_name, lease_epoch, output)
                VALUES (%s, %s, %s, %s, %s, %s)
            """, (self.tenant_id, claim.run_id, claim.step_index, claim.step_name, claim.lease_epoch, Jsonb(output)))
            updated = conn.execute("""
                UPDATE agent_runs.runs
                SET status = %s, checkpoint_step = %s, last_error = NULL
                WHERE tenant_id = %s AND run_id = %s AND checkpoint_step = %s
            """, (
                "awaiting_evidence" if finished else "queued", next_step,
                self.tenant_id, claim.run_id, claim.step_index,
            ))
            if updated.rowcount != 1:
                raise LostLeaseError

    def fail(self, claim: Claim, error: str, *, retryable: bool) -> None:
        retry = retryable and claim.attempts < self.max_attempts
        with psycopg.connect(self.dsn, connect_timeout=3) as conn:
            self._release(
                conn, claim, finished=not retry,
                delay_seconds=self.retry_seconds if retry else 0, attempts=claim.attempts,
            )
            conn.execute("""
                UPDATE agent_runs.runs SET status = %s, last_error = %s
                WHERE tenant_id = %s AND run_id = %s
            """, ("retry_wait" if retry else "failed", error, self.tenant_id, claim.run_id))
