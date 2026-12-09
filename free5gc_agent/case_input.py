"""Validate the registration case metadata collected before evidence retrieval."""

from pathlib import Path
from typing import Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator


MAX_CASE_BYTES = 32 * 1024
LOG_ORIGINS = ("user_supplied", "synthetic", "public_replay", "lab_capture")


class CaseTimeWindow(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    start: AwareDatetime
    end: AwareDatetime

    @model_validator(mode="after")
    def validate_order(self) -> Self:
        if self.start >= self.end:
            raise ValueError("The time window must end after it starts.")
        return self


class CaseRuntime(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    implementation: Literal["free5gc"]
    free5gc_commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    amf_commit: str = Field(pattern=r"^[0-9a-f]{40}$")


class CaseInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True, hide_input_in_errors=True)

    case_id: str = Field(min_length=1, max_length=128)
    description: str = Field(min_length=1, max_length=4096)
    software_version: str | None = Field(
        default=None, max_length=32, pattern=r"^v?[0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9.-]+)?$",
    )
    time_window: CaseTimeWindow | None = None
    runtime: CaseRuntime | None = None


def read_case(path: Path) -> CaseInput:
    with path.open("rb") as stream:
        document = stream.read(MAX_CASE_BYTES + 1)
    if len(document) > MAX_CASE_BYTES:
        raise ValueError("Provide a case JSON file no larger than 32 KiB.")
    return CaseInput.model_validate_json(document.decode("utf-8-sig"))
