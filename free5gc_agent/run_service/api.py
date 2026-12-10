"""Private HTTP entry point for persistent investigation intake."""

import os
from typing import Annotated
from uuid import UUID

import psycopg
from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import TypeAdapter

from .evidence import Evidence, EvidenceList
from .models import WORKFLOW_REVISION, IdempotencyKey, Identity, Revision, Run, RunRequest
from .store import IdempotencyConflictError, InputNotFoundError, QueueFullError, RunStore


def create_app(store: RunStore, identity: Identity, workflow_revision: str = WORKFLOW_REVISION) -> FastAPI:
    revision = TypeAdapter(Revision).validate_python(workflow_revision)
    app = FastAPI(title="5GC Agent Run API")

    @app.exception_handler(psycopg.OperationalError)
    async def unavailable(_request: Request, _error: psycopg.OperationalError) -> JSONResponse:
        return JSONResponse({"detail": "Run database temporarily unavailable."}, status_code=503)

    @app.post("/v1/runs", status_code=202, responses={200: {"model": Run, "description": "Existing Run"}})
    def submit(
        request: RunRequest, response: Response,
        key: Annotated[IdempotencyKey, Header(alias="Idempotency-Key")],
    ) -> Run:
        try:
            run, created = store.submit(identity, key, request, revision)
        except InputNotFoundError as exc:
            raise HTTPException(404, "Case input revision not found.") from exc
        except IdempotencyConflictError as exc:
            raise HTTPException(409, "Idempotency key belongs to a different request.") from exc
        except QueueFullError as exc:
            raise HTTPException(503, "Run queue is full.", headers={"Retry-After": "5"}) from exc
        response.headers["Location"] = f"/v1/runs/{run.run_id}"
        response.status_code = 202 if created else 200
        return run

    @app.get("/v1/runs/{run_id}")
    def get(run_id: UUID) -> Run:
        run = store.get(identity.tenant_id, run_id)
        if run is None:
            raise HTTPException(404, "Run not found.")
        return run

    @app.get("/v1/runs/{run_id}/evidence")
    def list_evidence(run_id: UUID) -> EvidenceList:
        details = store.list_evidence(identity.tenant_id, run_id)
        if details is None:
            raise HTTPException(404, "Run not found.")
        return details

    @app.get("/v1/runs/{run_id}/evidence/{evidence_id}")
    def get_evidence(run_id: UUID, evidence_id: UUID) -> Evidence:
        item = store.get_evidence(identity.tenant_id, run_id, evidence_id)
        if item is None:
            raise HTTPException(404, "Evidence not found.")
        return item

    return app


def from_environment() -> FastAPI:
    return create_app(
        RunStore(
            os.environ["AGENT_RUN_DSN"],
            queue_limit=int(os.environ.get("AGENT_RUN_QUEUE_LIMIT", "100")),
            run_timeout_seconds=int(os.environ.get("AGENT_RUN_TIMEOUT_SECONDS", "900")),
        ),
        Identity(tenant_id=os.environ["AGENT_RUN_TENANT_ID"], actor_id=os.environ["AGENT_RUN_ACTOR_ID"]),
        os.environ.get("AGENT_RUN_WORKFLOW_REVISION", WORKFLOW_REVISION),
    )
