"""Administrator commands to migrate the database and register immutable case input."""

import argparse
import json
import os
from datetime import date
from pathlib import Path
from uuid import UUID

import psycopg
from pydantic import TypeAdapter

from ..case_input import LOG_ORIGINS, read_case
from ..registration import load_registration_trace
from .access import CASE_ROLES, CaseNotVisibleError, change_case_grant
from .migrate import migrate
from .model_usage import model_usage, set_model_budget
from .models import Identity, Name, Revision
from .store import InputRevisionConflictError, register_case_input


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    migration = commands.add_parser("migrate")
    migration.add_argument("--runtime-role", required=True)
    migration.add_argument("--worker-role")
    migration.add_argument("--reviewer-role")
    register = commands.add_parser("register-case")
    register.add_argument("--tenant", required=True)
    register.add_argument("--actor", required=True)
    register.add_argument("--case", type=Path, required=True)
    register.add_argument("--input-revision", required=True)
    register.add_argument("--log", type=Path)
    register.add_argument("--log-origin", choices=LOG_ORIGINS)
    for action in ("grant-case", "revoke-case"):
        grant = commands.add_parser(action)
        grant.add_argument("--tenant", required=True)
        grant.add_argument("--case-id", required=True)
        grant.add_argument("--actor", required=True, help="Subject receiving or losing the case role.")
        grant.add_argument("--role", required=True, choices=CASE_ROLES)
    for action in ("set-model-budget", "model-usage"):
        budget = commands.add_parser(action)
        budget.add_argument("--tenant", required=True)
        budget.add_argument("--utc-day", required=True, type=date.fromisoformat)
        if action == "set-model-budget":
            budget.add_argument("--limit-tokens", required=True, type=int)
            budget.add_argument("--actor", required=True)
        else:
            budget.add_argument("--run-id", type=UUID)
    args = parser.parse_args()
    dsn = os.environ.get("AGENT_RUN_ADMIN_DSN")
    if not dsn:
        parser.error("Set AGENT_RUN_ADMIN_DSN for the database administration role.")

    try:
        if args.action == "migrate":
            applied = migrate(dsn, args.runtime_role, args.worker_role, args.reviewer_role)
            print(json.dumps({"applied": applied}))
        elif args.action == "register-case":
            if args.log_origin and args.log is None:
                parser.error("--log-origin requires --log.")
            identity = Identity(tenant_id=args.tenant, actor_id=args.actor)
            revision = TypeAdapter(Revision).validate_python(args.input_revision)
            case = read_case(args.case)
            payload = {"case": case.model_dump(mode="json", exclude_none=True), "log": None}
            if args.log is not None:
                path = args.log.resolve(strict=True)
                trace = load_registration_trace(path)
                payload["log"] = {
                    "path": str(path), "sha256": trace.sha256, "origin": args.log_origin or "user_supplied",
                }
            digest = register_case_input(dsn, identity, case.case_id, revision, payload)
            print(json.dumps({"case_id": case.case_id, "input_revision": revision, "input_sha256": digest}))
        elif args.action == "set-model-budget":
            identity = Identity(tenant_id=args.tenant, actor_id=args.actor)
            set_model_budget(dsn, identity.tenant_id, args.utc_day, args.limit_tokens, identity.actor_id)
            print(json.dumps({"tenant_id": identity.tenant_id, "budget_day_utc": args.utc_day.isoformat(),
                              "limit_tokens": args.limit_tokens}))
        elif args.action == "model-usage":
            tenant = TypeAdapter(Name).validate_python(args.tenant)
            print(json.dumps(model_usage(dsn, tenant, args.utc_day, args.run_id)))
        else:
            identity = Identity(tenant_id=args.tenant, actor_id=args.actor)
            case_id = TypeAdapter(Name).validate_python(args.case_id)
            changed = change_case_grant(
                dsn, identity, case_id, args.role, grant=args.action == "grant-case",
            )
            print(json.dumps({"case_id": case_id, "role": args.role, "changed": changed}))
    except InputRevisionConflictError:
        parser.error("Input revision already refers to different content. Choose a new revision.")
    except CaseNotVisibleError:
        parser.error("Case not found in the configured tenant.")
    except psycopg.Error as exc:
        parser.exit(1, f"Database command failed ({type(exc).__name__}).\n")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
