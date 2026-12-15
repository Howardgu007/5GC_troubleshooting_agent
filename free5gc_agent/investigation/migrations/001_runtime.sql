CREATE TABLE IF NOT EXISTS agent_investigation.cases (
    id uuid PRIMARY KEY,
    tenant text NOT NULL,
    owner text NOT NULL,
    head uuid NOT NULL
);

CREATE TABLE IF NOT EXISTS agent_investigation.revisions (
    id uuid PRIMARY KEY,
    case_id uuid NOT NULL REFERENCES agent_investigation.cases(id),
    parent_id uuid REFERENCES agent_investigation.revisions(id),
    request_key text NOT NULL,
    fingerprint text NOT NULL,
    snapshot jsonb NOT NULL,
    UNIQUE (case_id, request_key),
    UNIQUE (case_id, id)
);

CREATE TABLE IF NOT EXISTS agent_investigation.runs (
    id uuid PRIMARY KEY,
    case_id uuid NOT NULL,
    revision_id uuid NOT NULL,
    prior_run_id uuid UNIQUE REFERENCES agent_investigation.runs(id),
    tenant text NOT NULL,
    owner text NOT NULL,
    request_key text NOT NULL,
    fingerprint text NOT NULL,
    status text NOT NULL CHECK (status IN
        ('queued','running','awaiting_input','completed','stopped','failed')),
    stop_reason text,
    manifest jsonb NOT NULL,
    state jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    deadline timestamptz NOT NULL,
    FOREIGN KEY (case_id, revision_id) REFERENCES agent_investigation.revisions(case_id, id),
    UNIQUE (tenant, owner, case_id, request_key)
);

CREATE TABLE IF NOT EXISTS agent_investigation.tasks (
    run_id uuid PRIMARY KEY REFERENCES agent_investigation.runs(id),
    kind text NOT NULL CHECK (kind IN ('plan','search')),
    operation integer NOT NULL CHECK (operation > 0),
    payload jsonb NOT NULL,
    lease_epoch bigint NOT NULL DEFAULT 0,
    lease_until timestamptz
);

CREATE TABLE IF NOT EXISTS agent_investigation.attempts (
    run_id uuid NOT NULL REFERENCES agent_investigation.runs(id),
    operation integer NOT NULL,
    lease_epoch bigint NOT NULL,
    kind text NOT NULL CHECK (kind IN ('plan','search')),
    status text NOT NULL CHECK (status IN
        ('reserved','dispatched','completed','unknown','released')),
    started_at timestamptz,
    ended_at timestamptz,
    elapsed_ms bigint CHECK (elapsed_ms >= 0),
    input_tokens bigint CHECK (input_tokens >= 0),
    output_tokens bigint CHECK (output_tokens >= 0),
    PRIMARY KEY (run_id, operation, lease_epoch)
);

CREATE TABLE IF NOT EXISTS agent_investigation.events (
    run_id uuid NOT NULL REFERENCES agent_investigation.runs(id),
    operation integer NOT NULL,
    kind text NOT NULL,
    record jsonb NOT NULL,
    PRIMARY KEY (run_id, operation)
);

CREATE TABLE IF NOT EXISTS agent_investigation.reports (
    run_id uuid NOT NULL REFERENCES agent_investigation.runs(id),
    version integer NOT NULL CHECK (version > 0),
    content jsonb NOT NULL,
    PRIMARY KEY (run_id, version)
);

CREATE INDEX IF NOT EXISTS investigation_runs_live
    ON agent_investigation.runs (deadline, created_at)
    WHERE status IN ('queued','running','awaiting_input');
