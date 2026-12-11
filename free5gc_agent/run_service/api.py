"""Private HTTP entry point for persistent investigation intake."""

import logging
import os
from typing import Annotated
from uuid import UUID, uuid4

import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import TypeAdapter

from .access import CaseActionForbiddenError, CaseNotVisibleError
from .evidence import Evidence, EvidenceList
from .jwks import KeyServiceUnavailableError
from .models import WORKFLOW_REVISION, IdempotencyKey, Identity, Revision, Run, RunRequest
from .report_models import ReportVersion, Withdrawal, WithdrawalRequest
from .report_store import ReportStore, WithdrawalConflictError
from .store import IdempotencyConflictError, InputNotFoundError, QueueFullError, RunStore
from .token_auth import InvalidAccessTokenError, TokenVerifier


def create_app(
    store: RunStore, identity: Identity | None, workflow_revision: str = WORKFLOW_REVISION,
    *, reviewer: ReportStore | None = None, verifier: TokenVerifier | None = None,
) -> FastAPI:
    if (identity is None) == (verifier is None):
        raise ValueError("Configure exactly one Run API identity source.")
    revision = TypeAdapter(Revision).validate_python(workflow_revision)
    app = FastAPI(title="5GC Agent Run API", lifespan=verifier.lifespan if verifier is not None else None)
    reports = ReportStore(store.dsn)
    protected = verifier is not None

    if verifier is not None:
        access_log = logging.getLogger("uvicorn.error.run_access")

        @app.middleware("http")
        async def authenticate(request: Request, call_next):
            request_id = uuid4().hex
            values = request.headers.getlist("authorization")
            scheme, _, token = values[0].partition(" ") if len(values) == 1 else ("", "", "")
            try:
                if scheme.lower() != "bearer" or not token or len(token) > 8192 or any(
                    char.isspace() for char in token
                ):
                    raise InvalidAccessTokenError
                request.state.identity = await verifier.verify(token)
            except InvalidAccessTokenError:
                response = JSONResponse({"detail": "Invalid or missing access token."}, status_code=401,
                                        headers={"WWW-Authenticate": "Bearer"})
                auth_result = "rejected"
            except KeyServiceUnavailableError:
                response = JSONResponse({"detail": "Access token verification temporarily unavailable."},
                                        status_code=503)
                auth_result = "dependency_unavailable"
            else:
                response = await call_next(request)
                auth_result = "verified"
            response.headers["Cache-Control"] = "no-store"
            response.headers["X-Request-ID"] = request_id
            access_log.info(
                "request_id=%s method=%s route=%s status=%d auth=%s",
                request_id, request.method, getattr(request.scope.get("route"), "path", "-"),
                response.status_code, auth_result,
            )
            return response

    def current_identity(request: Request) -> Identity:
        return identity if identity is not None else request.state.identity

    Principal = Annotated[Identity, Depends(current_identity)]

    @app.exception_handler(CaseActionForbiddenError)
    async def action_forbidden(_request: Request, _error: CaseActionForbiddenError) -> JSONResponse:
        return JSONResponse({"detail": "Action not permitted for this case."}, status_code=403)

    @app.exception_handler(psycopg.OperationalError)
    async def unavailable(_request: Request, _error: psycopg.OperationalError) -> JSONResponse:
        return JSONResponse({"detail": "Run database temporarily unavailable."}, status_code=503)

    @app.post("/v1/runs", status_code=202, responses={200: {"model": Run, "description": "Existing Run"}})
    def submit(
        request: RunRequest, response: Response, principal: Principal,
        key: Annotated[IdempotencyKey, Header(alias="Idempotency-Key")],
    ) -> Run:
        try:
            run, created = store.submit(principal, key, request, revision, enforce_grants=protected)
        except (InputNotFoundError, CaseNotVisibleError) as exc:
            raise HTTPException(404, "Case input revision not found.") from exc
        except IdempotencyConflictError as exc:
            raise HTTPException(409, "Idempotency key belongs to a different request.") from exc
        except QueueFullError as exc:
            raise HTTPException(503, "Run queue is full.", headers={"Retry-After": "5"}) from exc
        response.headers["Location"] = f"/v1/runs/{run.run_id}"
        response.status_code = 202 if created else 200
        return run

    @app.get("/v1/runs/{run_id}")
    def get(run_id: UUID, principal: Principal) -> Run:
        run = store.get(principal.tenant_id, run_id, actor_id=principal.actor_id if protected else None)
        if run is None:
            raise HTTPException(404, "Run not found.")
        return run

    @app.get("/v1/runs/{run_id}/evidence")
    def list_evidence(run_id: UUID, principal: Principal) -> EvidenceList:
        details = store.list_evidence(principal.tenant_id, run_id,
                                      actor_id=principal.actor_id if protected else None)
        if details is None:
            raise HTTPException(404, "Run not found.")
        return details

    @app.get("/v1/runs/{run_id}/evidence/{evidence_id}")
    def get_evidence(run_id: UUID, evidence_id: UUID, principal: Principal) -> Evidence:
        item = store.get_evidence(principal.tenant_id, run_id, evidence_id,
                                  actor_id=principal.actor_id if protected else None)
        if item is None:
            raise HTTPException(404, "Evidence not found.")
        return item

    @app.get("/v1/runs/{run_id}/reports")
    def list_reports(run_id: UUID, principal: Principal) -> list[ReportVersion]:
        versions = reports.list_reports(principal.tenant_id, run_id,
                                        actor_id=principal.actor_id if protected else None)
        if versions is None:
            raise HTTPException(404, "Run not found.")
        return versions

    @app.get("/v1/runs/{run_id}/reports/{version}")
    def get_report(run_id: UUID, version: int, principal: Principal) -> ReportVersion:
        if not 1 <= version <= 2147483647:
            raise HTTPException(404, "Report version not found.")
        versions = reports.list_reports(principal.tenant_id, run_id, version,
                                        actor_id=principal.actor_id if protected else None)
        if not versions:
            raise HTTPException(404, "Report version not found.")
        return versions[0]

    @app.post("/v1/runs/{run_id}/evidence/{evidence_id}/withdraw")
    def withdraw(run_id: UUID, evidence_id: UUID, request: WithdrawalRequest, principal: Principal) -> Withdrawal:
        if reviewer is None:
            if protected and store.get(principal.tenant_id, run_id, actor_id=principal.actor_id) is None:
                raise HTTPException(404, "Evidence not found.")
            raise HTTPException(403, "This API instance has no evidence reviewer configured.")
        try:
            event = reviewer.withdraw(principal, run_id, evidence_id, request, enforce_grants=protected)
        except CaseNotVisibleError as exc:
            raise HTTPException(404, "Evidence not found.") from exc
        except WithdrawalConflictError as exc:
            raise HTTPException(409, str(exc)) from exc
        if event is None:
            raise HTTPException(404, "Evidence not found.")
        return event

    return app


def _configured_app(identity: Identity | None, verifier: TokenVerifier | None = None) -> FastAPI:
    reviewer_dsn = os.environ.get("AGENT_RUN_REVIEWER_DSN")
    return create_app(
        RunStore(
            os.environ["AGENT_RUN_DSN"],
            queue_limit=int(os.environ.get("AGENT_RUN_QUEUE_LIMIT", "100")),
            run_timeout_seconds=int(os.environ.get("AGENT_RUN_TIMEOUT_SECONDS", "900")),
        ),
        identity,
        os.environ.get("AGENT_RUN_WORKFLOW_REVISION", WORKFLOW_REVISION),
        reviewer=ReportStore(reviewer_dsn) if reviewer_dsn else None,
        verifier=verifier,
    )


def from_environment() -> FastAPI:
    """Start the fixed-identity, loopback demo API."""
    return _configured_app(
        Identity(tenant_id=os.environ["AGENT_RUN_TENANT_ID"], actor_id=os.environ["AGENT_RUN_ACTOR_ID"]),
    )


def protected_from_environment() -> FastAPI:
    """Start the protected API and fail startup if token verification is unconfigured."""
    return _configured_app(None, verifier=TokenVerifier.from_environment())
