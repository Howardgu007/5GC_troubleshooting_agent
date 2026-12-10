"""Adapt existing four-domain tool results into scoped ledger references."""

import asyncio
import re
from dataclasses import dataclass
from pathlib import Path

import httpx2

from ..case_history import lookup_history
from ..case_input import CaseInput
from ..code_evidence import lookup_amf_source
from ..registration import NasCauseEvidence, RegistrationAssessment, RegistrationTrace
from ..spec_mcp import SpecLookup, SpecMcpClient
from .evidence import EvidenceDraft
from .models import sha256_json


@dataclass(frozen=True)
class EvidenceSources:
    mcp_url: str | None = None
    free5gc_repo: Path | None = None
    amf_repo: Path | None = None
    history_cases: Path | None = None


@dataclass(frozen=True)
class Collection:
    status: str
    records: tuple[EvidenceDraft, ...] = ()


def log_assessment(preparation: dict | None) -> RegistrationAssessment | None:
    if preparation is None or "assessment" not in preparation:
        return None
    assessment = dict(preparation["assessment"])
    if cause := assessment.get("nas_5gmm_cause"):
        assessment["nas_5gmm_cause"] = NasCauseEvidence(**cause)
    return RegistrationAssessment(**assessment)


def from_log(
    trace: RegistrationTrace, case: CaseInput, revision: str, origin: str,
) -> Collection:
    details = {
        "observations": [{"line": event.line, "event": event.event} for event in trace.observations],
        "assessment": trace.assessment.to_payload(),
    }
    lines = {event.line for event in trace.observations}
    if cause := trace.assessment.nas_5gmm_cause:
        lines.update((cause.line, cause.failure_line))
    locator = {
        "input_revision": revision, "log_sha256": trace.sha256, "log_origin": origin, "lines": sorted(lines),
    }
    if case.time_window:
        locator["time_window"] = case.time_window.model_dump(mode="json")
    return Collection("found", (EvidenceDraft("log", locator, sha256_json(details), details),))


async def _query_spec(url: str, version: str) -> SpecLookup:
    async with httpx2.AsyncClient(timeout=8.0, trust_env=False) as http:
        return await SpecMcpClient(http, url).registration_clause(version)


def collect_spec(sources: EvidenceSources, version: str) -> Collection:
    if sources.mcp_url is None:
        return Collection("not_configured")
    lookup = asyncio.run(_query_spec(sources.mcp_url, version))
    evidence = lookup.evidence
    if lookup.status != "found" or evidence is None:
        return Collection(lookup.status if lookup.status != "found" else "invalid_response")
    if evidence.version != version or evidence.release != int(version.split(".", 1)[0]):
        return Collection("version_mismatch")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.docx", evidence.document, re.IGNORECASE):
        return Collection("invalid_reference")
    locator = evidence.model_dump(exclude={"excerpt", "title"})
    return Collection("found", (
        EvidenceDraft("spec", locator, sha256_json(evidence.model_dump()), {}),
    ))


def collect_source(sources: EvidenceSources, case: CaseInput, assessment: RegistrationAssessment | None) -> Collection:
    if sources.free5gc_repo is None or sources.amf_repo is None:
        return Collection("not_configured")
    lookup = lookup_amf_source(sources.free5gc_repo, sources.amf_repo, case.runtime, assessment)
    evidence = lookup.evidence
    if lookup.status != "found" or evidence is None:
        return Collection(lookup.status if lookup.status != "found" else "invalid_reference")
    if case.runtime is None or case.runtime.amf_commit != evidence.commit:
        return Collection("version_mismatch")
    locator = {
        "repository": evidence.repository, "free5gc_commit": case.runtime.free5gc_commit,
        "commit": evidence.commit, "path": evidence.path, "line": evidence.line,
    }
    details = {"branch": evidence.branch, "log_line": evidence.log_line}
    return Collection("found", (
        EvidenceDraft("source", locator, sha256_json({"excerpt": evidence.excerpt}), details),
    ))


def collect_history(
    sources: EvidenceSources, case: CaseInput, assessment: RegistrationAssessment | None,
) -> Collection:
    if sources.history_cases is None:
        return Collection("not_configured")
    lookup = lookup_history(sources.history_cases, case, assessment)
    if lookup.status != "found":
        return Collection(lookup.status)
    if lookup.corpus_sha256 is None or not lookup.evidence:
        return Collection("invalid_corpus")
    records = []
    for hit in lookup.evidence:
        card = hit["case"]
        locator = {
            "case_id": card["id"], "corpus_line": hit["corpus_line"],
            "corpus_sha256": lookup.corpus_sha256,
        }
        details = {"applicability": hit["applicability"], "evidence_status": card["evidence_status"]}
        records.append(EvidenceDraft("history", locator, sha256_json(card), details))
    return Collection("found", tuple(records))
