"""Consume the read-only TS 23.502 evidence contract."""

import argparse
from dataclasses import dataclass
from typing import Annotated, Literal
from urllib.parse import urlsplit

import httpx2
from mcp import Client, MCPError
from mcp.client.streamable_http import streamable_http_client
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError


TOOL = "search_3gpp_clauses"
PROTOCOL = "2026-07-28"
SPEC_ID = "23.502"
CLAUSE = "4.2.2.2.2"
VERSION_PATTERN = r"^[1-9][0-9]{0,8}\.[0-9]+\.[0-9]+$"
KNOWN_ERRORS = (
    "INVALID_ARGUMENT",
    "VERSION_NOT_INDEXED",
    "NO_ACTIVE_VERSION",
    "INDEX_UNAVAILABLE",
    "TEMPORARILY_UNAVAILABLE",
)


def endpoint(value: str) -> str:
    try:
        url = urlsplit(value)
        valid = (url.scheme in ("http", "https") and url.hostname and url.username is None
                 and not url.query and not url.fragment and url.port != 0)
    except ValueError:
        valid = False
    if not valid:
        raise argparse.ArgumentTypeError("Use an HTTP(S) URL with a host and no credentials or query.")
    return value


class ClauseEvidence(BaseModel):
    model_config = ConfigDict(strict=True, str_strip_whitespace=True)
    spec_id: Literal["23.502"]
    release: int = Field(ge=1)
    version: Annotated[str, StringConstraints(pattern=VERSION_PATTERN, max_length=32)]
    clause: Literal["4.2.2.2.2"]
    title: str = Field(min_length=1)
    excerpt: str = Field(min_length=1)
    source_url: Annotated[str, StringConstraints(
        pattern=r"^https://www\.3gpp\.org/ftp/Specs/archive/23_series/23\.502/23502-[a-z0-9]+\.zip$",
    )]
    document: str = Field(min_length=1)
    document_sha256: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]


class SearchResult(BaseModel):
    model_config = ConfigDict(strict=True)
    schema_version: Literal[1]
    spec_id: Literal["23.502"]
    release: int = Field(ge=1)
    resolved_version: Annotated[str, StringConstraints(pattern=VERSION_PATTERN, max_length=32)]
    hits: list[ClauseEvidence] = Field(max_length=1)


@dataclass(frozen=True)
class SpecLookup:
    status: Literal["found", "empty", "unavailable", "tool_error", "invalid_response"]
    evidence: ClauseEvidence | None = None
    error: str | None = None


def _transport_error(error: Exception) -> str:
    if isinstance(error, ExceptionGroup):
        return " | ".join(dict.fromkeys(_transport_error(item) for item in error.exceptions))
    if isinstance(error, httpx2.HTTPStatusError):
        return f"HTTP {error.response.status_code} {error.response.reason_phrase}".rstrip()
    detail = " ".join(str(error).split())[:240]
    name = type(error).__name__
    return f"{name}: {detail}" if detail else name


class SpecMcpClient:
    def __init__(self, http: httpx2.AsyncClient, endpoint: str):
        self.http = http
        self.endpoint = endpoint

    async def registration_clause(self, version: str) -> SpecLookup:
        transport = streamable_http_client(self.endpoint, http_client=self.http)
        try:
            async with Client(transport, mode=PROTOCOL, read_timeout_seconds=8.0) as client:
                response = await client.call_tool(TOOL, {
                    "spec_id": SPEC_ID,
                    "scope": {"mode": "version", "version": version},
                    "query": CLAUSE,
                    "limit": 1,
                })
        except (MCPError, httpx2.HTTPError, OSError, ExceptionGroup) as exc:
            return SpecLookup("unavailable", error=f"{self.endpoint}: {_transport_error(exc)}")

        if response.is_error:
            message = " ".join(getattr(item, "text", "") for item in response.content)
            error = next((code for code in KNOWN_ERRORS if code in message), "MCP_TOOL_ERROR")
            return SpecLookup("tool_error", error=error)

        try:
            data = response.structured_content
            if data is None or type(data.get("schema_version")) is not int:
                raise ValueError("Missing or invalid MCP schema version.")
            result = SearchResult.model_validate(data)
            if (result.resolved_version, result.release) != (version, int(version.split(".", 1)[0])):
                raise ValueError("MCP result did not use the requested version.")
            if not result.hits:
                return SpecLookup("empty")
            evidence = result.hits[0]
            if (evidence.version, evidence.release) != (result.resolved_version, result.release):
                raise ValueError("Clause evidence does not match the result version.")
        except (ValidationError, ValueError):
            return SpecLookup("invalid_response", error="MCP_RESPONSE_CONTRACT_MISMATCH")
        return SpecLookup("found", evidence=evidence)
