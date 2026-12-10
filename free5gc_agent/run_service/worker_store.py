"""Claim and commit one investigation step using a short PostgreSQL lease."""

from dataclasses import dataclass
from uuid import NAMESPACE_URL, UUID, uuid5

import psycopg
from psycopg import IsolationLevel
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .evidence import EVIDENCE_STEPS, EvidenceDraft
from .models import sha256_json

PREPARATION_STEPS = ("validate_case_input", "parse_registration_log")
STEPS = (*PREPARATION_STEPS, *EVIDENCE_STEPS)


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
    log_preparation: dict | None = None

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
            preparation = None
            if run["step_index"] >= len(PREPARATION_STEPS):
                row = conn.execute("""
                    SELECT output FROM agent_runs.run_steps
                    WHERE tenant_id = %s AND run_id = %s AND step_name = 'parse_registration_log'
                        AND step_index = 1
                """, params).fetchone()
                if row is not None:
                    preparation = row["output"]
            return Claim(**run, **leased, **source, log_preparation=preparation)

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

    def complete(self, claim: Claim, output: dict, records: tuple[EvidenceDraft, ...] = ()) -> None:
        next_step = claim.step_index + 1
        finished = next_step == len(STEPS)
        if any(record.domain != EVIDENCE_STEPS.get(claim.step_name) for record in records):
            raise ValueError("Evidence does not belong to the claimed step.")
        status = "queued"
        if finished:
            status = "awaiting_audit"
        elif next_step == len(PREPARATION_STEPS):
            status = "awaiting_evidence"
        with psycopg.connect(self.dsn, connect_timeout=3) as conn:
            self._release(conn, claim, finished=finished, delay_seconds=0, attempts=0)
            conn.execute("""
                INSERT INTO agent_runs.run_steps (tenant_id, run_id, step_index, step_name, lease_epoch, output)
                VALUES (%s, %s, %s, %s, %s, %s)
            """, (self.tenant_id, claim.run_id, claim.step_index, claim.step_name, claim.lease_epoch, Jsonb(output)))
            for record in records:
                locator_sha256 = sha256_json(record.locator)
                key = sha256_json({
                    "tenant": self.tenant_id, "case": claim.case_id, "run": str(claim.run_id),
                    "step": claim.step_index, "domain": record.domain,
                    "locator": locator_sha256, "content": record.content_sha256,
                })
                evidence_id = uuid5(NAMESPACE_URL, f"urn:5gca:run-evidence:v1:{key}")
                conn.execute("""
                    INSERT INTO agent_runs.run_evidence (
                        tenant_id, case_id, run_id, step_index, evidence_id, domain,
                        locator, locator_sha256, content_sha256, details
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (tenant_id, run_id, step_index, domain, locator_sha256, content_sha256) DO NOTHING
                """, (
                    self.tenant_id, claim.case_id, claim.run_id, claim.step_index, evidence_id, record.domain,
                    Jsonb(record.locator), locator_sha256, record.content_sha256, Jsonb(record.details),
                ))
            updated = conn.execute("""
                UPDATE agent_runs.runs
                SET status = %s, checkpoint_step = %s, last_error = NULL
                WHERE tenant_id = %s AND run_id = %s AND checkpoint_step = %s
            """, (
                status, next_step,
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
