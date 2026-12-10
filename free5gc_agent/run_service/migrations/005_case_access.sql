CREATE TABLE agent_runs.case_grants (
    tenant_id text NOT NULL,
    case_id text NOT NULL,
    actor_id text NOT NULL,
    role text NOT NULL CHECK (role IN ('viewer', 'operator', 'reviewer')),
    PRIMARY KEY (tenant_id, case_id, actor_id, role),
    FOREIGN KEY (tenant_id, case_id) REFERENCES agent_runs.cases
);

ALTER TABLE agent_runs.idempotency_keys
    ADD COLUMN key_scope text NOT NULL DEFAULT ''
        CHECK (key_scope = '' OR key_scope ~ '^[a-f0-9]{64}$'),
    DROP CONSTRAINT idempotency_keys_pkey,
    ADD PRIMARY KEY (tenant_id, key_scope, idempotency_key);
