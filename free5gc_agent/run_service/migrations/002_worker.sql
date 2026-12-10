ALTER TABLE agent_runs.runs
    DROP CONSTRAINT runs_status_check,
    ADD CONSTRAINT runs_status_check CHECK (status IN (
        'queued', 'running', 'retry_wait', 'awaiting_evidence', 'succeeded', 'failed', 'needs_review'
    )),
    ADD COLUMN checkpoint_step integer NOT NULL DEFAULT 0 CHECK (checkpoint_step >= 0),
    ADD COLUMN last_error text;

ALTER TABLE agent_runs.run_tasks
    ADD COLUMN deadline_at timestamptz NOT NULL DEFAULT (clock_timestamp() + interval '15 minutes'),
    ADD COLUMN lease_until timestamptz,
    ADD COLUMN finished_at timestamptz,
    ADD COLUMN lease_epoch bigint NOT NULL DEFAULT 0 CHECK (lease_epoch >= 0),
    ADD COLUMN attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0);

CREATE INDEX run_task_queue ON agent_runs.run_tasks (tenant_id, available_at, run_id)
    WHERE finished_at IS NULL;

CREATE TABLE agent_runs.run_steps (
    tenant_id text NOT NULL,
    run_id uuid NOT NULL,
    step_index integer NOT NULL CHECK (step_index >= 0),
    step_name text NOT NULL,
    lease_epoch bigint NOT NULL CHECK (lease_epoch > 0),
    output jsonb NOT NULL,
    completed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id, run_id, step_index),
    FOREIGN KEY (tenant_id, run_id) REFERENCES agent_runs.runs
);
