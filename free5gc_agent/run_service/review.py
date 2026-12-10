"""Independently recheck active evidence and build a versioned report."""

from .evidence import Evidence
from .evidence_collection import (
    Collection, EvidenceSources, collect_history, collect_source, collect_spec, from_log,
)
from .report_models import DOMAINS, ClaimDraft, ReportDraft, ReviewSnapshot
from .report_store import ReportStore
from .run_inputs import InputError, read_log, registered_input


def _summarize(item: Evidence) -> str:
    locator = item.locator
    if item.domain == "log":
        assessment = item.details["assessment"]
        return f"AMF log line {assessment['observed_at']} records {assessment['outcome']}."
    if item.domain == "spec":
        return f"TS {locator['spec_id']} V{locator['version']} clause {locator['clause']} is the pinned reference."
    if item.domain == "source":
        return f"The AMF branch {item.details['branch']} is anchored at {locator['path']}:{locator['line']}."
    return f"Historical case {locator['case_id']} is {item.details['applicability']['status']} for this input."


def audit_snapshot(snapshot: ReviewSnapshot, sources: EvidenceSources) -> ReportDraft:
    try:
        registered = registered_input(
            snapshot.payload, case_id=snapshot.case_id,
            input_sha256=snapshot.input_sha256, workflow_revision=snapshot.workflow_revision,
        )
    except InputError as exc:
        return ReportDraft(dict.fromkeys(DOMAINS, exc.code), ())

    recorded = {domain: [item for item in snapshot.evidence if item.domain == domain] for domain in DOMAINS}
    trace = None
    log_error = None
    if registered.log and any(recorded[domain] for domain in ("log", "source", "history")):
        try:
            trace = read_log(registered.log)
        except InputError as exc:
            log_error = exc.code
    assessment = trace.assessment if trace else None

    checks = {}
    claims = []
    for domain in DOMAINS:
        items = recorded[domain]
        if not items:
            checks[domain] = "no_active_evidence"
            continue
        if domain == "spec":
            fresh = collect_spec(sources, snapshot.spec_version)
        elif log_error:
            fresh = Collection(log_error)
        elif domain == "log":
            fresh = (
                from_log(trace, registered.case, snapshot.input_revision, registered.log.origin)
                if trace is not None and registered.log is not None else Collection("not_attached")
            )
        elif domain == "source":
            fresh = collect_source(sources, registered.case, assessment)
        else:
            fresh = collect_history(sources, registered.case, assessment)
        if fresh.status != "found":
            checks[domain] = fresh.status
            continue
        verified = [
            item for item in items if any(
                item.locator == reference.locator and item.content_sha256 == reference.content_sha256
                and item.details == reference.details for reference in fresh.records
            )
        ]
        checks[domain] = "verified" if len(verified) == len(items) else "reference_mismatch"
        claims.extend(ClaimDraft(item.evidence_id, _summarize(item)) for item in verified)
    return ReportDraft(checks, tuple(claims))


def review_once(store: ReportStore, tenant_id: str, sources: EvidenceSources) -> dict | None:
    snapshot = store.next_review(tenant_id)
    if snapshot is None:
        return None
    draft = audit_snapshot(snapshot, sources)
    version = store.publish(tenant_id, snapshot, draft)
    if version is None:
        return {"run_id": str(snapshot.run_id), "step": "review_report", "outcome": "superseded_review"}
    return {
        "run_id": str(snapshot.run_id), "step": "review_report",
        "outcome": draft.audit_status, "report_version": version,
    }
