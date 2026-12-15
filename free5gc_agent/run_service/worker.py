"""Prepare cases and collect evidence in leased, restartable Run steps."""

import argparse
import json
import os
import time
from pathlib import Path
from uuid import UUID

import psycopg
from pydantic import TypeAdapter

from ..spec_mcp import endpoint
from .evidence_collection import (
    Collection, EvidenceSources, collect_history, collect_source, collect_spec, from_log, log_assessment,
)
from .model_run import ModelProfile, summarize_run
from .model_usage import ModelUsageStore
from .models import Name
from .report_store import ReportStore
from .review import review_once
from .run_inputs import InputError, RegisteredInput, read_log, registered_input
from .worker_store import PREPARATION_STEPS, Claim, LostLeaseError, WorkerStore


def _registered_input(claim: Claim) -> RegisteredInput:
    return registered_input(
        claim.payload, case_id=claim.case_id, input_sha256=claim.input_sha256,
        workflow_revision=claim.workflow_revision,
    )


def inspect_step(claim: Claim) -> dict:
    registered = _registered_input(claim)
    if claim.step_index == 0:
        return {"case_id": claim.case_id, "input_sha256": claim.input_sha256,
                "input_revision": claim.input_revision, "spec_version": claim.spec_version,
                "log_attached": registered.log is not None}
    if registered.log is None:
        return {"log_status": "not_attached"}
    trace = read_log(registered.log)
    return {
        "log_status": "parsed",
        "log_sha256": trace.sha256,
        "log_origin": registered.log.origin,
        "assessment": trace.assessment.to_payload(),
        "observation_lines": [observation.line for observation in trace.observations],
    }


def collect_step(claim: Claim, sources: EvidenceSources) -> Collection:
    registered = _registered_input(claim)
    if claim.step_name == "record_log_evidence":
        log = registered.log
        if log is None:
            return Collection("not_attached")
        return from_log(read_log(log), registered.case, claim.input_revision, log.origin)
    if claim.step_name == "collect_spec_evidence":
        return collect_spec(sources, claim.spec_version)
    assessment = log_assessment(claim.log_preparation)
    if claim.step_name == "collect_source_evidence":
        return collect_source(sources, registered.case, assessment)
    return collect_history(sources, registered.case, assessment)


def run_once(store: WorkerStore, sources: EvidenceSources | None = None) -> dict | None:
    claim = store.claim()
    if claim is None:
        return None
    try:
        try:
            records = ()
            if claim.step_index < len(PREPARATION_STEPS):
                output = inspect_step(claim)
            else:
                collection = collect_step(claim, sources or EvidenceSources())
                records = collection.records
                output = {"source_status": collection.status}
        except InputError as exc:
            store.fail(claim, exc.code, retryable=exc.retryable)
            outcome = exc.code
        else:
            store.complete(claim, output, records)
            outcome = "completed"
    except LostLeaseError:
        outcome = "lease_lost"
    return {"run_id": str(claim.run_id), "step": claim.step_name, "outcome": outcome}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument("--once", action="store_true", help="Process at most one queued step or report review.")
    operation.add_argument("--summarize-run", type=UUID, help="Attempt one budgeted summary for an audited Run.")
    parser.add_argument("--report-version", type=int)
    parser.add_argument("--poll-seconds", type=float, default=1.0)
    args = parser.parse_args()
    if not 0.1 <= args.poll_seconds <= 60:
        parser.error("--poll-seconds must be between 0.1 and 60.")
    if args.summarize_run is None and args.report_version is not None:
        parser.error("--report-version requires --summarize-run.")
    if args.summarize_run is not None:
        if args.report_version is None or not 1 <= args.report_version <= 2147483647:
            parser.error("Set --report-version to a positive report version.")
        try:
            tenant = TypeAdapter(Name).validate_python(os.environ["AGENT_RUN_TENANT_ID"])
            model_store = ModelUsageStore(os.environ["AGENT_RUN_WORKER_DSN"], tenant)
            profile = ModelProfile.from_environment()
        except KeyError as exc:
            parser.error(f"Set {exc.args[0]} for the Worker.")
        except (ValueError, argparse.ArgumentTypeError) as exc:
            parser.error(str(exc))
        print(json.dumps(summarize_run(model_store, args.summarize_run, args.report_version, profile)))
        return 0
    try:
        store = WorkerStore(
            os.environ["AGENT_RUN_WORKER_DSN"],
            TypeAdapter(Name).validate_python(os.environ["AGENT_RUN_TENANT_ID"]),
            lease_seconds=int(os.environ.get("AGENT_RUN_LEASE_SECONDS", "30")),
            max_attempts=int(os.environ.get("AGENT_RUN_MAX_ATTEMPTS", "3")),
            retry_seconds=int(os.environ.get("AGENT_RUN_RETRY_SECONDS", "5")),
        )
        spec_url = os.environ.get("AGENT_RUN_MCP_URL")
        free5gc_repo = os.environ.get("AGENT_RUN_FREE5GC_REPO")
        amf_repo = os.environ.get("AGENT_RUN_AMF_REPO")
        history_cases = os.environ.get("AGENT_RUN_HISTORY_CASES")
        if bool(free5gc_repo) != bool(amf_repo):
            parser.error("Set AGENT_RUN_FREE5GC_REPO and AGENT_RUN_AMF_REPO together.")
        sources = EvidenceSources(
            endpoint(spec_url) if spec_url else None,
            Path(free5gc_repo) if free5gc_repo else None,
            Path(amf_repo) if amf_repo else None,
            Path(history_cases) if history_cases else None,
        )
    except KeyError as exc:
        parser.error(f"Set {exc.args[0]} for the Worker.")
    except (ValueError, argparse.ArgumentTypeError) as exc:
        parser.error(str(exc))

    reports = ReportStore(store.dsn)
    prefer_review = False
    try:
        while True:
            if prefer_review:
                result = review_once(reports, store.tenant_id, sources) or run_once(store, sources)
            else:
                result = run_once(store, sources) or review_once(reports, store.tenant_id, sources)
            if result is not None:
                print(json.dumps(result), flush=True)
                prefer_review = result["step"] != "review_report"
            if args.once:
                return 0
            if result is None:
                time.sleep(args.poll_seconds)
    except KeyboardInterrupt:
        return 0
    except psycopg.Error as exc:
        parser.exit(1, f"Worker database command failed ({type(exc).__name__}).\n")


if __name__ == "__main__":
    raise SystemExit(main())
