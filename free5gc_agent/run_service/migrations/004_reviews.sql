ALTER TABLE agent_runs.cases
    ADD COLUMN evidence_revision integer NOT NULL DEFAULT 0 CHECK (evidence_revision >= 0);

CREATE TABLE agent_runs.evidence_withdrawals (
    tenant_id text NOT NULL,
    case_id text NOT NULL,
    run_id uuid NOT NULL,
    evidence_id uuid NOT NULL,
    operation_id text NOT NULL,
    requested_revision integer NOT NULL,
    evidence_revision integer NOT NULL CHECK (evidence_revision = requested_revision + 1),
    reason text NOT NULL,
    withdrawn_by text NOT NULL,
    withdrawn_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id, run_id, evidence_id),
    UNIQUE (tenant_id, run_id, operation_id),
    FOREIGN KEY (tenant_id, run_id, evidence_id) REFERENCES agent_runs.run_evidence,
    FOREIGN KEY (tenant_id, case_id, run_id) REFERENCES agent_runs.runs (tenant_id, case_id, run_id)
);

CREATE TABLE agent_runs.report_versions (
    tenant_id text NOT NULL,
    run_id uuid NOT NULL,
    version integer NOT NULL CHECK (version > 0),
    evidence_revision integer NOT NULL CHECK (evidence_revision >= 0),
    audit_status text NOT NULL CHECK (audit_status IN ('references_verified', 'needs_review')),
    source_checks jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id, run_id, version),
    UNIQUE (tenant_id, run_id, evidence_revision),
    FOREIGN KEY (tenant_id, run_id) REFERENCES agent_runs.runs
);

CREATE TABLE agent_runs.report_evidence (
    tenant_id text NOT NULL,
    run_id uuid NOT NULL,
    version integer NOT NULL,
    evidence_id uuid NOT NULL,
    summary text NOT NULL,
    PRIMARY KEY (tenant_id, run_id, version, evidence_id),
    FOREIGN KEY (tenant_id, run_id, version) REFERENCES agent_runs.report_versions,
    FOREIGN KEY (tenant_id, run_id, evidence_id) REFERENCES agent_runs.run_evidence
);

CREATE INDEX report_evidence_source ON agent_runs.report_evidence (tenant_id, run_id, evidence_id, version);
CREATE INDEX awaiting_audit_queue ON agent_runs.runs (tenant_id, created_at, run_id)
    WHERE status = 'awaiting_audit';
