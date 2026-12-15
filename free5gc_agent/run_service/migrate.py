"""Apply numbered SQL migrations with checksum validation and a database lock."""

import hashlib
from importlib.resources import files

import psycopg
from psycopg import sql


def migrate(
    dsn: str, runtime_role: str, worker_role: str | None = None, reviewer_role: str | None = None,
) -> list[int]:
    applied = []
    source = files(__package__).joinpath("migrations")
    migrations = sorted((item for item in source.iterdir() if item.name.endswith(".sql")), key=lambda item: item.name)
    with psycopg.connect(dsn, connect_timeout=3) as conn:
        conn.execute("SELECT pg_advisory_xact_lock(1965937488, 1)")
        conn.execute("CREATE SCHEMA IF NOT EXISTS agent_runs")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS agent_runs.schema_migrations (
                version integer PRIMARY KEY,
                sha256 text NOT NULL
            )
        """)
        recorded = dict(conn.execute("SELECT version, sha256 FROM agent_runs.schema_migrations"))
        versions = {int(item.name.split("_", 1)[0]) for item in migrations}
        if set(recorded) - versions:
            raise ValueError("The database contains a migration newer than this Agent checkout.")
        for migration in migrations:
            version = int(migration.name.split("_", 1)[0])
            statement = migration.read_text(encoding="utf-8")
            checksum = hashlib.sha256(statement.encode("utf-8")).hexdigest()
            if version in recorded:
                if recorded[version] != checksum:
                    raise ValueError(f"Recorded migration {version} differs from the installed SQL.")
                continue
            conn.execute(statement)
            conn.execute(
                "INSERT INTO agent_runs.schema_migrations (version, sha256) VALUES (%s, %s)",
                (version, checksum),
            )
            applied.append(version)

        role = sql.Identifier(runtime_role)
        conn.execute(sql.SQL("GRANT USAGE ON SCHEMA agent_runs TO {}").format(role))
        conn.execute(sql.SQL("GRANT SELECT ON agent_runs.case_inputs TO {}").format(role))
        conn.execute(sql.SQL("GRANT SELECT ON agent_runs.run_steps, agent_runs.run_evidence TO {}").format(role))
        conn.execute(sql.SQL("""
            GRANT SELECT ON agent_runs.cases, agent_runs.case_grants, agent_runs.evidence_withdrawals,
                agent_runs.report_versions, agent_runs.report_evidence TO {}
        """).format(role))
        conn.execute(sql.SQL("""
            GRANT SELECT, INSERT ON agent_runs.runs, agent_runs.run_tasks,
                agent_runs.idempotency_keys TO {}
        """).format(role))
        if worker_role is not None:
            worker = sql.Identifier(worker_role)
            conn.execute(sql.SQL("GRANT USAGE ON SCHEMA agent_runs TO {}").format(worker))
            conn.execute(sql.SQL("""
                GRANT SELECT ON agent_runs.case_inputs, agent_runs.runs, agent_runs.run_tasks TO {}
            """).format(worker))
            conn.execute(sql.SQL("""
                GRANT UPDATE (status, checkpoint_step, last_error) ON agent_runs.runs TO {}
            """).format(worker))
            conn.execute(sql.SQL("""
                GRANT UPDATE (available_at, lease_until, finished_at, lease_epoch, attempts)
                ON agent_runs.run_tasks TO {}
            """).format(worker))
            conn.execute(sql.SQL("GRANT SELECT, INSERT ON agent_runs.run_steps, agent_runs.run_evidence TO {}").format(worker))
            conn.execute(sql.SQL("GRANT SELECT ON agent_runs.cases, agent_runs.evidence_withdrawals TO {}").format(worker))
            conn.execute(sql.SQL("""
                GRANT SELECT, INSERT ON agent_runs.report_versions, agent_runs.report_evidence TO {}
            """).format(worker))
            conn.execute(sql.SQL("""
                GRANT SELECT ON agent_runs.model_budget_windows TO {}
            """).format(worker))
            conn.execute(sql.SQL("""
                GRANT UPDATE (overrun_at) ON agent_runs.model_budget_windows TO {}
            """).format(worker))
            conn.execute(sql.SQL("GRANT SELECT, INSERT ON agent_runs.model_calls TO {}").format(worker))
            conn.execute(sql.SQL("GRANT SELECT, INSERT ON agent_runs.usage_events TO {}").format(worker))
            conn.execute(sql.SQL("""
                GRANT UPDATE (state, input_tokens, output_tokens, provider_request_id, selection, reason,
                    dispatched_at, finished_at, lease_until) ON agent_runs.usage_events TO {}
            """).format(worker))
        if reviewer_role is not None:
            reviewer = sql.Identifier(reviewer_role)
            conn.execute(sql.SQL("GRANT USAGE ON SCHEMA agent_runs TO {}").format(reviewer))
            conn.execute(sql.SQL("""
                GRANT SELECT ON agent_runs.cases, agent_runs.case_grants, agent_runs.runs, agent_runs.run_evidence,
                    agent_runs.report_versions, agent_runs.report_evidence TO {}
            """).format(reviewer))
            conn.execute(sql.SQL("GRANT UPDATE (evidence_revision) ON agent_runs.cases TO {}").format(reviewer))
            conn.execute(sql.SQL("GRANT UPDATE (status, last_error) ON agent_runs.runs TO {}").format(reviewer))
            conn.execute(sql.SQL("GRANT SELECT, INSERT ON agent_runs.evidence_withdrawals TO {}").format(reviewer))
    return applied
