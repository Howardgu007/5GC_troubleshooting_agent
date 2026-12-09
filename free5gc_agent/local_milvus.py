"""Start the local Milvus Standalone instance used by the AMF import."""

import argparse
import json
import subprocess
import sys
from pathlib import Path
from time import monotonic, sleep

from .amf_index import DEFAULT_ROOT, docker, docker_source


CONTAINER = "5gc-amf-milvus"
IMAGE_REPOSITORY = "milvusdb/milvus"
PORT = "19530"


def select_image(explicit: str | None) -> str:
    if explicit:
        docker("image", "inspect", explicit, "--format", "{{.Id}}")
        return explicit
    lines = docker("image", "ls", "--no-trunc", IMAGE_REPOSITORY, "--format", "{{json .}}")
    images = {}
    for line in lines.splitlines():
        entry = json.loads(line)
        if entry["Tag"] != "<none>":
            images[entry["ID"]] = f"{entry['Repository']}:{entry['Tag']}"
    if not images:
        raise RuntimeError(f"No local {IMAGE_REPOSITORY} image found. Pass an installed image with --image.")
    if len(images) != 1:
        choices = ", ".join(sorted(images.values()))
        raise RuntimeError(f"Multiple local Milvus images found. Select --image from {choices}.")
    return next(iter(images.values()))


def inspect(container: str) -> dict:
    return json.loads(docker("inspect", "--type", "container", container))[0]


def start(root: Path, image: str | None) -> None:
    print("Checking Docker Engine (up to 10s) ...", flush=True)
    if docker("info", "--format", "{{.OSType}}", timeout=10) != "linux":
        raise RuntimeError("Switch Docker Desktop to its Linux containers engine.")

    directory = root / "milvus"
    data = directory / "data"
    etcd = directory / "config/embedEtcd.yaml"
    config = directory / "config/user.yaml"
    for path in (etcd, config):
        if not path.is_file():
            raise RuntimeError(f"Local Milvus configuration file is missing: {path}")
    data.mkdir(parents=True, exist_ok=True)

    print(f"Checking the {CONTAINER} container and data mount ...", flush=True)
    container = docker("ps", "-a", "--filter", f"name=^/{CONTAINER}$", "--format", "{{.ID}}")
    if container:
        current = inspect(container)
        mount = next((m for m in current["Mounts"] if m["Destination"] == "/var/lib/milvus"), None)
        if (not mount or mount["Type"] != "bind" or not mount["RW"]
                or docker_source(mount["Source"]).resolve() != data.resolve()):
            raise RuntimeError(f"Existing {CONTAINER} uses a different data mount. It was left intact.")
        port_bindings = current["HostConfig"]["PortBindings"].get(f"{PORT}/tcp") or []
        if not any(p["HostPort"] == PORT and p["HostIp"] == "127.0.0.1" for p in port_bindings):
            raise RuntimeError(f"Existing {CONTAINER} does not publish 127.0.0.1:{PORT}.")
        if not current["State"]["Running"]:
            print(f"Starting the existing {CONTAINER} container ...", flush=True)
            docker("start", container, timeout=45)
    else:
        running = docker("ps", "--format", "{{.ID}}").splitlines()
        existing = json.loads(docker("inspect", "--type", "container", *running)) if running else []
        for current in existing:
            if any(docker_source(mount["Source"]).resolve() == data.resolve()
                   for mount in current["Mounts"] if mount["Type"] == "bind"):
                raise RuntimeError(f"{current['Name']} is already using {data}.")
            for bindings in (current["NetworkSettings"]["Ports"] or {}).values():
                if any(binding["HostPort"] == PORT for binding in bindings or []):
                    raise RuntimeError(f"{current['Name']} is already publishing host port {PORT}.")
        image = select_image(image)
        print(f"Creating {CONTAINER} from {image} ...", flush=True)
        container = docker(
            "run", "-d", "--pull=never", "--name", CONTAINER,
            "--security-opt", "seccomp:unconfined",
            "--publish", f"127.0.0.1:{PORT}:{PORT}",
            "--env", "ETCD_USE_EMBED=true",
            "--env", "ETCD_DATA_DIR=/var/lib/milvus/etcd",
            "--env", "ETCD_CONFIG_PATH=/milvus/configs/embedEtcd.yaml",
            "--env", "COMMON_STORAGETYPE=local",
            "--env", "DEPLOY_MODE=STANDALONE",
            "--mount", f"type=bind,source={data},target=/var/lib/milvus",
            "--mount", f"type=bind,source={etcd},target=/milvus/configs/embedEtcd.yaml,readonly",
            "--mount", f"type=bind,source={config},target=/milvus/configs/user.yaml,readonly",
            "--health-cmd", "curl -fsS http://127.0.0.1:9091/healthz",
            "--health-interval", "5s", "--health-timeout", "4s",
            "--health-start-period", "90s", "--health-retries", "3",
            image, "milvus", "run", "standalone", timeout=45,
        )

    print(f"Waiting for {CONTAINER} at 127.0.0.1:{PORT} ...", flush=True)
    deadline = monotonic() + 150
    next_progress = monotonic() + 10
    while monotonic() < deadline:
        state = inspect(container)["State"]
        health = state.get("Health", {}).get("Status")
        if state["Running"] and health == "healthy":
            print(f"Milvus healthy at 127.0.0.1:{PORT}; data: {data}")
            return
        if not state["Running"] or health == "unhealthy":
            break
        now = monotonic()
        if now >= next_progress:
            print(f"Milvus health status: {health or 'pending'}", flush=True)
            next_progress = now + 10
        sleep(2)
    raise RuntimeError(f"{CONTAINER} did not become healthy. Run: docker logs --tail 40 {CONTAINER}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--image", help="Choose an already installed image if several are present.")
    args = parser.parse_args()
    try:
        start(args.root.resolve(), args.image)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"Milvus startup stopped: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
