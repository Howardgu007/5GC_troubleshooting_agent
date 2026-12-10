ALTER TABLE agent_runs.runs
    DROP CONSTRAINT runs_status_check,
    ADD CONSTRAINT runs_status_check CHECK (status IN (
        'queued', 'running', 'retry_wait', 'awaiting_evidence', 'awaiting_audit',
        'succeeded', 'failed', 'needs_review'
    )),
    ADD CONSTRAINT runs_case_scope UNIQUE (tenant_id, case_id, run_id);

CREATE TABLE agent_runs.run_evidence (
    tenant_id text NOT NULL,
    case_id text NOT NULL,
    run_id uuid NOT NULL,
    step_index integer NOT NULL,
    evidence_id uuid NOT NULL,
    domain text NOT NULL CHECK (domain IN ('log', 'spec', 'source', 'history')),
    locator jsonb NOT NULL,
    locator_sha256 text NOT NULL CHECK (locator_sha256 ~ '^[a-f0-9]{64}$'),
    content_sha256 text NOT NULL CHECK (content_sha256 ~ '^[a-f0-9]{64}$'),
    details jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id, run_id, evidence_id),
    UNIQUE (tenant_id, run_id, step_index, domain, locator_sha256, content_sha256),
    FOREIGN KEY (tenant_id, case_id, run_id) REFERENCES agent_runs.runs (tenant_id, case_id, run_id),
    FOREIGN KEY (tenant_id, run_id, step_index) REFERENCES agent_runs.run_steps
);

UPDATE agent_runs.run_tasks AS t
SET finished_at = NULL, available_at = clock_timestamp(),
    deadline_at = GREATEST(t.deadline_at, clock_timestamp() + interval '15 minutes')
FROM agent_runs.runs AS r
WHERE t.tenant_id = r.tenant_id AND t.run_id = r.run_id
    AND t.finished_at IS NOT NULL
    AND r.status = 'awaiting_evidence' AND r.checkpoint_step = 2
    AND r.workflow_revision = 'registration-v1';
