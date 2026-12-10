"""Structured evidence references returned by the private Run API."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel


EvidenceDomain = Literal["log", "spec", "source", "history"]
EVIDENCE_STEPS: dict[str, EvidenceDomain] = {
    "record_log_evidence": "log",
    "collect_spec_evidence": "spec",
    "collect_source_evidence": "source",
    "collect_history_evidence": "history",
}


@dataclass(frozen=True)
class EvidenceDraft:
    domain: EvidenceDomain
    locator: dict
    content_sha256: str
    details: dict


class Evidence(BaseModel):
    evidence_id: UUID
    domain: EvidenceDomain
    step_index: int
    locator: dict
    content_sha256: str
    details: dict
    created_at: datetime
    status: Literal["active", "withdrawn"] = "active"


class EvidenceList(BaseModel):
    items: list[Evidence]
    source_status: dict[EvidenceDomain, str]
    evidence_revision: int
