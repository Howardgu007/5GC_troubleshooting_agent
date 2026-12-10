CREATE TABLE agent_runs.cases (
    tenant_id text NOT NULL,
    case_id text NOT NULL,
    created_by text NOT NULL,
    PRIMARY KEY (tenant_id, case_id)
);

CREATE TABLE agent_runs.case_inputs (
    tenant_id text NOT NULL,
    case_id text NOT NULL,
    input_revision text NOT NULL,
    payload jsonb NOT NULL,
    input_sha256 text NOT NULL CHECK (input_sha256 ~ '^[a-f0-9]{64}$'),
    created_by text NOT NULL,
    PRIMARY KEY (tenant_id, case_id, input_revision),
    FOREIGN KEY (tenant_id, case_id) REFERENCES agent_runs.cases
);

CREATE TABLE agent_runs.runs (
    tenant_id text NOT NULL,
    run_id uuid NOT NULL,
    case_id text NOT NULL,
    input_revision text NOT NULL,
    spec_version text NOT NULL,
    workflow_revision text NOT NULL,
    status text NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'running', 'retry_wait', 'succeeded', 'failed', 'needs_review')),
    created_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (tenant_id, run_id),
    FOREIGN KEY (tenant_id, case_id, input_revision) REFERENCES agent_runs.case_inputs
);

CREATE TABLE agent_runs.idempotency_keys (
    tenant_id text NOT NULL,
    idempotency_key text NOT NULL,
    run_id uuid NOT NULL,
    request_sha256 text NOT NULL CHECK (request_sha256 ~ '^[a-f0-9]{64}$'),
    PRIMARY KEY (tenant_id, idempotency_key),
    FOREIGN KEY (tenant_id, run_id) REFERENCES agent_runs.runs
        DEFERRABLE INITIALLY DEFERRED
);

CREATE TABLE agent_runs.run_tasks (
    tenant_id text NOT NULL,
    run_id uuid NOT NULL,
    available_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (tenant_id, run_id),
    FOREIGN KEY (tenant_id, run_id) REFERENCES agent_runs.runs
);
