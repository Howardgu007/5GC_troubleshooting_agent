"""Local V0 migration, API and worker commands."""

import argparse
import json
import os
import time

from .api import create_app
from .contracts import Actor
from .planner import LocalOllama
from .store import Limits, RunStore
from .worker import Worker


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("migrate", "serve", "work"))
    parser.add_argument("--port", type=int, default=8790)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    limits = Limits(**json.loads(os.environ.get("AMF_INVESTIGATION_LIMITS", "{}")))
    store = RunStore(os.environ["AMF_INVESTIGATION_DSN"], limits)
    if args.command == "migrate":
        store.migrate()
        return

    planner = LocalOllama(
        os.environ["AMF_INVESTIGATION_OLLAMA_ORIGIN"],
        os.environ["AMF_INVESTIGATION_MODEL"],
        os.environ["AMF_INVESTIGATION_MODEL_DIGEST"],
    )
    if args.command == "serve":
        import uvicorn

        raw = json.loads(os.environ["AMF_INVESTIGATION_ACTORS"])
        credentials = {token: Actor.model_validate(item) for token, item in raw.items()}
        uvicorn.run(create_app(store, credentials, planner.binding), host="127.0.0.1", port=args.port)
        return
    worker = Worker(store, planner)
    if args.once:
        worker.once()
        return
    while True:
        if not worker.once():
            time.sleep(0.25)


if __name__ == "__main__":
    main()
