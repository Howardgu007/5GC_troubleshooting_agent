CREATE TABLE agent_runs.model_budget_windows (
    tenant_id text NOT NULL,
    budget_day_utc date NOT NULL,
    limit_tokens bigint NOT NULL CHECK (limit_tokens >= 0),
    configured_by text NOT NULL,
    configured_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    overrun_at timestamptz,
    PRIMARY KEY (tenant_id, budget_day_utc)
);

CREATE TABLE agent_runs.model_calls (
    tenant_id text NOT NULL,
    logical_call_id uuid NOT NULL,
    run_id uuid NOT NULL,
    report_version integer NOT NULL,
    evidence_revision integer NOT NULL CHECK (evidence_revision >= 0),
    input_sha256 text NOT NULL CHECK (input_sha256 ~ '^[a-f0-9]{64}$'),
    profile_sha256 text NOT NULL CHECK (profile_sha256 ~ '^[a-f0-9]{64}$'),
    PRIMARY KEY (tenant_id, logical_call_id),
    UNIQUE (tenant_id, run_id, report_version),
    FOREIGN KEY (tenant_id, run_id, report_version) REFERENCES agent_runs.report_versions (tenant_id, run_id, version)
);

CREATE TABLE agent_runs.usage_events (
    tenant_id text NOT NULL,
    attempt_id uuid NOT NULL,
    logical_call_id uuid NOT NULL,
    budget_day_utc date NOT NULL,
    provider text NOT NULL CHECK (provider = 'ollama'),
    model text NOT NULL,
    model_digest text NOT NULL CHECK (model_digest ~ '^[a-f0-9]{64}$'),
    provider_request_id text,
    estimated_input_tokens integer NOT NULL CHECK (estimated_input_tokens >= 0),
    estimate_version text NOT NULL,
    input_limit integer NOT NULL CHECK (input_limit > 0),
    output_limit integer NOT NULL CHECK (output_limit > 0),
    reserved_tokens bigint GENERATED ALWAYS AS (input_limit::bigint + output_limit) STORED,
    state text NOT NULL CHECK (state IN ('reserved', 'dispatched', 'released', 'unknown', 'reported')),
    input_tokens bigint CHECK (input_tokens >= 0),
    output_tokens bigint CHECK (output_tokens >= 0),
    selection jsonb,
    reason text,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    lease_until timestamptz NOT NULL,
    dispatched_at timestamptz,
    finished_at timestamptz,
    PRIMARY KEY (tenant_id, attempt_id),
    FOREIGN KEY (tenant_id, logical_call_id) REFERENCES agent_runs.model_calls,
    FOREIGN KEY (tenant_id, budget_day_utc) REFERENCES agent_runs.model_budget_windows,
    CHECK ((state = 'reported' AND input_tokens IS NOT NULL AND output_tokens IS NOT NULL)
        OR (state <> 'reported' AND input_tokens IS NULL AND output_tokens IS NULL)),
    CHECK ((dispatched_at IS NOT NULL) = (state IN ('dispatched', 'unknown', 'reported'))),
    CHECK ((finished_at IS NOT NULL) = (state IN ('released', 'unknown', 'reported'))),
    CHECK (selection IS NULL OR state IN ('unknown', 'reported'))
);

CREATE UNIQUE INDEX model_call_active_or_sent ON agent_runs.usage_events (tenant_id, logical_call_id)
    WHERE state <> 'released';
CREATE INDEX model_usage_by_window ON agent_runs.usage_events (tenant_id, budget_day_utc);
