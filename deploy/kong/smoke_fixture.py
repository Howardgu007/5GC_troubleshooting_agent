"""Container helpers used only by the disposable Kong acceptance suite."""

import asyncio
import hashlib
import json
import os
import sys
from pathlib import Path

import psycopg
from psycopg import sql

from free5gc_agent.run_service.access import change_case_grant
from free5gc_agent.run_service.migrate import migrate
from free5gc_agent.run_service.models import Identity
from free5gc_agent.run_service.store import register_case_input


TENANT = "kong-acceptance"
CASE_ID = "AMF-DEMO-001"
ROLES = ("run_api", "run_worker", "run_reviewer")


def init(dsn):
    with psycopg.connect(dsn) as conn:
        for role in ROLES:
            password = os.environ[f"FIXTURE_{role.upper()}_PASSWORD"]
            conn.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(role), sql.Literal(password),
            ))
    migrate(dsn, *ROLES)
    case = json.loads(Path("/app/examples/amf-registration-case.json").read_text(encoding="utf-8"))
    log = Path("/app/examples/amf-registration-sync-failure.log")
    register_case_input(dsn, Identity(tenant_id=TENANT, actor_id="fixture-admin"), CASE_ID, "v1", {
        "case": case,
        "log": {"path": str(log), "sha256": hashlib.sha256(log.read_bytes()).hexdigest(), "origin": "synthetic"},
    })
    for actor, role in (("operator", "operator"), ("reviewer", "reviewer"), ("viewer", "viewer")):
        change_case_grant(dsn, Identity(tenant_id=TENANT, actor_id=actor), CASE_ID, role, grant=True)


def state(dsn):
    with psycopg.connect(dsn) as conn:
        result = {}
        for table in ("runs", "run_tasks", "idempotency_keys", "evidence_withdrawals"):
            result[table] = conn.execute(sql.SQL(
                "SELECT count(*) FROM agent_runs.{} WHERE tenant_id = %s",
            ).format(sql.Identifier(table)), (TENANT,)).fetchone()[0]
        return result


def delayed_api():
    from free5gc_agent.run_service.api import protected_from_environment

    app = protected_from_environment()
    delay_next = True

    async def wrapper(scope, receive, send):
        nonlocal delay_next
        selected = (
            scope["type"] == "http" and scope["method"] == "POST" and scope["path"] == "/v1/runs"
            and (b"idempotency-key", b"gateway-timeout") in scope["headers"]
        )
        delay = selected and delay_next
        if selected:
            delay_next = False
            print("kong-fixture: timeout request reached upstream", flush=True)

        async def delayed_send(message):
            if delay and message["type"] == "http.response.start" and message["status"] == 202:
                # At response start, the real admission transaction has committed.
                await asyncio.sleep(4)
            await send(message)

        await app(scope, receive, delayed_send)

    return wrapper


def spec_app():
    from mcp.server.transport_security import TransportSecuritySettings
    from spec_rag.mcp_server import create_server

    return create_server(Path("/catalog")).streamable_http_app(
        stateless_http=True, json_response=True,
        transport_security=TransportSecuritySettings(
            allowed_hosts=["spec:8765"], allowed_origins=["http://spec:8765"],
        ),
    )


def jwks_app():
    import jwt
    from cryptography.hazmat.primitives.serialization import load_pem_public_key
    from fastapi import FastAPI

    public_key = load_pem_public_key(Path("/run/issuer/token-public.pem").read_bytes())
    key = jwt.algorithms.RSAAlgorithm.to_jwk(public_key, as_dict=True)
    app = FastAPI()

    @app.get("/keys")
    def keys():
        return {"keys": [{**key, "kid": "kong-test", "alg": "RS256", "use": "sig"}]}

    return app


if __name__ == "__main__":
    target = os.environ["AGENT_RUN_ADMIN_DSN"]
    action = sys.argv[1]
    if action == "init":
        init(target)
    elif action == "state":
        print(json.dumps(state(target)))
    elif action == "revoke":
        actor, role = sys.argv[2:]
        assert change_case_grant(target, Identity(tenant_id=TENANT, actor_id=actor), CASE_ID, role, grant=False)
    else:
        raise SystemExit("Expected init, state or revoke")
