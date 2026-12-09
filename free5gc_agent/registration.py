"""Recognize registration events in a single, bounded AMF log slice."""

import re
from dataclasses import dataclass
from pathlib import Path


MAX_LOG_BYTES = 2 * 1024 * 1024
GMM_LINE = re.compile(
    r"\[(?:INFO|WARN|ERRO|ERROR|DEBU|TRAC)\]\[AMF\]\[GMM\]"
    r"(?P<tags>(?:\[[^\]\r\n]*\])*)\s+(?P<message>.+)$",
    re.IGNORECASE,
)
UE_ID = re.compile(
    r"\[AMF_UE_NGAP_ID:\s*(?:([0-9]+)|RU:[0-9]+,AU:([0-9]+)\([^()\[\]]+\))\]",
    re.IGNORECASE,
)
EVENTS = {
    "handle registration request": "registration_request",
    "send authentication request": "authentication_request_sent",
    "handle authentication failure": "authentication_failure_received",
    "send authentication reject": "authentication_reject_sent",
    "send registration accept": "registration_accept_sent",
    "handle registration complete": "registration_complete_received",
}
FAILURE_EVENTS = {"authentication_failure_received", "authentication_reject_sent"}


@dataclass(frozen=True)
class Observation:
    line: int
    event: str


@dataclass(frozen=True)
class RegistrationAssessment:
    outcome: str
    observed_at: int


def read_registration(log_path: Path) -> tuple[list[Observation], RegistrationAssessment]:
    with log_path.open("rb") as stream:
        raw_log = stream.read(MAX_LOG_BYTES + 1)
    if len(raw_log) > MAX_LOG_BYTES:
        raise ValueError("Provide an AMF log slice no larger than 2 MiB.")

    trace = []
    for line_number, line in enumerate(raw_log.decode("utf-8-sig").splitlines(), 1):
        match = GMM_LINE.search(line)
        if not match:
            continue
        event = EVENTS.get(match["message"].strip().casefold())
        if event:
            ue = UE_ID.search(match["tags"])
            amf_ue_id = (ue[1] or ue[2]) if ue else None
            trace.append((amf_ue_id, Observation(line_number, event)))

    requests = [entry for entry in trace if entry[1].event == "registration_request"]
    if len(requests) != 1:
        raise ValueError("Provide a log slice with exactly one AMF Handle Registration Request.")
    ue_id, request = requests[0]
    observations = [obs for ue, obs in trace if ue == ue_id and obs.line >= request.line]
    if ue_id is None and len(observations) != sum(obs.line >= request.line for _, obs in trace):
        raise ValueError("Registration Request has no UE ID in a trace with mixed UE IDs.")

    for obs in reversed(observations):
        if obs.event in FAILURE_EVENTS:
            return observations, RegistrationAssessment("authentication_failure_observed", obs.line)
        if obs.event == "registration_complete_received":
            return observations, RegistrationAssessment("registration_complete_observed", obs.line)
        if obs.event == "registration_accept_sent":
            return observations, RegistrationAssessment("registration_accept_sent", obs.line)
    return observations, RegistrationAssessment("registration_outcome_unknown", request.line)
