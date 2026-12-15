"""Authenticated local API for versioned case intake and run inspection."""

import hashlib
import hmac
from typing import Annotated
from uuid import UUID

import psycopg
from fastapi import Depends, FastAPI, Header, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from .contracts import Actor, CaseInput, RevisionInput, RunInput
from .store import RunStore, StoreError
from .tools import TOOL_VERSION

Idempotency = Annotated[str, Header(alias="Idempotency-Key", pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")]
MAX_BODY = 192 * 1024


class RequestBodyLimit:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST":
            await self.app(scope, receive, send)
            return
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > MAX_BODY:
                await JSONResponse({"error": "request_too_large"}, status_code=413)(scope, receive, send)
                return
            body.extend(chunk)
            if not message.get("more_body", False):
                break

        async def replay():
            nonlocal body
            if body is None:
                return await receive()
            message = {"type": "http.request", "body": bytes(body), "more_body": False}
            body = None
            return message

        await self.app(scope, replay, send)


def create_app(store: RunStore, credentials: dict[str, Actor], planner_binding: dict) -> FastAPI:
    if not credentials or any(not 24 <= len(token) <= 256 for token in credentials):
        raise ValueError("configure local credentials between 24 and 256 characters")
    actors = [(hashlib.sha256(token.encode()).digest(), value) for token, value in credentials.items()]
    app = FastAPI(title="AMF Investigation V0", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(RequestBodyLimit)

    @app.exception_handler(StoreError)
    async def store_error(_request: Request, error: StoreError):
        headers = {"WWW-Authenticate": "Bearer"} if error.status == 401 else None
        return JSONResponse({"error": error.code}, status_code=error.status, headers=headers)

    @app.exception_handler(psycopg.OperationalError)
    async def database_error(_request: Request, _error: psycopg.OperationalError):
        return JSONResponse({"error": "store_unavailable"}, status_code=503)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request: Request, error: RequestValidationError):
        return JSONResponse(
            {"error": "invalid_request", "fields": [list(issue["loc"]) for issue in error.errors()]},
            status_code=422,
        )

    def principal(authorization: Annotated[str, Header()] = ""):
        scheme, _, token = authorization.partition(" ")
        if scheme.casefold() == "bearer" and len(token) <= 256:
            candidate = hashlib.sha256(token.encode()).digest()
            for digest, actor in actors:
                if hmac.compare_digest(candidate, digest):
                    return actor
        raise StoreError("authentication_required", 401)

    @app.post("/v1/investigation-cases", status_code=201)
    def create_case(snapshot: CaseInput, actor: Actor = Depends(principal)):
        return store.create_case(actor, snapshot)

    @app.post("/v1/investigation-cases/{case_id}/revisions", status_code=201)
    def revise(case_id: UUID, revision: RevisionInput, key: Idempotency, response: Response,
               actor: Actor = Depends(principal)):
        result, created = store.revise(actor, case_id, revision, key)
        if not created:
            response.status_code = 200
        return result

    @app.post("/v1/investigations", status_code=202)
    def submit(request: RunInput, key: Idempotency, response: Response, actor: Actor = Depends(principal)):
        run_id, created = store.admit(actor, request, key, planner_binding, TOOL_VERSION)
        if not created:
            response.status_code = 200
        return {"run_id": run_id}

    @app.get("/v1/investigations/{run_id}")
    def run(run_id: UUID, actor: Actor = Depends(principal)):
        result = store.run(actor, run_id)
        state = result.pop("state")
        result["objectives"] = state["objectives"]
        result["clarification"] = state["clarification"]
        return result

    @app.get("/v1/investigations/{run_id}/replay")
    def replay(run_id: UUID, actor: Actor = Depends(principal)):
        return store.replay(actor, run_id)

    @app.get("/v1/investigations/{run_id}/report")
    def report(run_id: UUID, actor: Actor = Depends(principal)):
        result = store.replay(actor, run_id)["report"]
        if result is None:
            raise StoreError("report_not_ready", 404)
        return result

    return app
