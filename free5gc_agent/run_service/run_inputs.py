"""Verify registered input and its attached AMF log against immutable digests."""

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..case_input import CaseInput
from ..registration import RegistrationTrace, load_registration_trace
from .models import WORKFLOW_REVISION, sha256_json


class InputError(Exception):
    def __init__(self, code: str, *, retryable: bool = False):
        super().__init__(code)
        self.code = code
        self.retryable = retryable


class LogInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    path: Path
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    origin: Literal["user_supplied", "synthetic", "public_replay", "lab_capture"]


class RegisteredInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    case: CaseInput
    log: LogInput | None


def registered_input(
    payload: dict, *, case_id: str, input_sha256: str, workflow_revision: str,
) -> RegisteredInput:
    if workflow_revision != WORKFLOW_REVISION:
        raise InputError("unsupported_workflow_revision")
    if sha256_json(payload) != input_sha256:
        raise InputError("case_input_changed")
    try:
        registered = RegisteredInput.model_validate_json(json.dumps(payload))
    except ValidationError as exc:
        raise InputError("invalid_case_input") from exc
    if registered.case.case_id != case_id or (registered.log and not registered.log.path.is_absolute()):
        raise InputError("invalid_case_input")
    return registered


def read_log(log: LogInput) -> RegistrationTrace:
    try:
        trace = load_registration_trace(log.path)
    except OSError as exc:
        raise InputError("registered_log_unavailable", retryable=True) from exc
    except ValueError as exc:
        raise InputError("invalid_registered_log") from exc
    if trace.sha256 != log.sha256:
        raise InputError("registered_log_changed")
    return trace
