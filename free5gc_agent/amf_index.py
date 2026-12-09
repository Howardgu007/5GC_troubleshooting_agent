"""Prepare and index the first TS 23.502 AMF corpus with local Ollama and Milvus."""

import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
from collections import Counter
from contextlib import closing
from pathlib import Path
from time import monotonic, sleep
from urllib.request import ProxyHandler, Request, build_opener


SPEC, RELEASE, VERSION = "23.502", 17, "17.15.0"
MODEL, DIMENSIONS = "qwen3-embedding:0.6b", 1024
ARCHIVE_SHA = "aab5b3deac98ff314cdf17d8ce684f976f94a56092361cdff1751cc2a5868718"
DOCUMENT_SHA = "7525655589b2afbf913a3194f9970b01989d35eeca26250266ddf155370499ba"
RAW_PATH = Path("data/raw/3gpp/23.502/17.15.0")
MANIFEST_PATH = Path("data/manifests/3gpp_specs.json")
CORPUS_PATH = Path("3gpp/data/derived/23.502/17.15.0/amf-v1")
DEFAULT_ROOT = Path("local_db")
MAX_CHARS, BATCH = 2600, 8
INDEX_FIELDS = ("id", "spec_id", "version", "clause", "topic", "document_sha256")
SCOPES = {
    "4.2": "access_mobility",
    "4.9.1": "radio_handover",
    "4.10": "location_reporting",
    "5.2.2": "namf_services",
    "4.3.2.2": "session_establishment",
    "4.3.3.2": "session_modification",
    "4.3.4.2": "session_release",
    "4.5.1": "subscriber_data",
    "4.5.3": "subscriber_data",
}
SMOKE_QUERY = "终端初次接入 5G 网络时，AMF 如何处理注册和鉴权？"


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def json_bytes(data) -> bytes:
    return json.dumps(data, ensure_ascii=False, sort_keys=True).encode("utf-8")


def write_file(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file() and path.read_bytes() == data:
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(data)
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def topic_for(clause: str, title: str) -> str | None:
    for prefix, topic in SCOPES.items():
        if clause == prefix or clause.startswith(prefix + "."):
            return topic
    if re.search(r"\b(?:AMF|Namf\w*)\b|Access and Mobility Management Function", title, re.I):
        return "amf_named_procedure"
    return None


def split_body(body: str):
    start = 0
    while start < len(body):
        end = min(start + MAX_CHARS, len(body))
        if end < len(body):
            floor = start + MAX_CHARS // 2
            boundary = body.rfind("\n", floor, end)
            if boundary < 0:
                boundary = body.rfind(" ", floor, end)
            if boundary >= 0:
                end = boundary + 1
        chunk = body[start:end]
        if chunk.strip():
            yield start, end, chunk
        start = end


def prepare(root: Path, source: Path) -> dict:
    source_manifest = json.loads((source / MANIFEST_PATH).read_bytes())
    key = f"{SPEC}@{VERSION}"
    entry = source_manifest["specifications"][key]
    if (entry["sha256"], entry["files"][0]["sha256"]) != (ARCHIVE_SHA, DOCUMENT_SHA):
        raise ValueError("Source manifest differs from the verified TC-18 baseline.")

    verified = {}
    for path, expected in ((RAW_PATH / "23502-hf0.zip", ARCHIVE_SHA),
                           (RAW_PATH / "extracted/23502-hf0.docx", DOCUMENT_SHA)):
        data = (source / path).read_bytes()
        if digest(data) != expected:
            raise ValueError(f"Source hash mismatch: {path}")
        verified[path] = data

    database = source / "data/index/spec_clauses.sqlite3"
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        rows = conn.execute(
            """SELECT clause, title, body, source_url FROM clauses
               WHERE spec_id=? AND release=? AND version=? AND document_sha256=? ORDER BY rowid""",
            (SPEC, RELEASE, VERSION, DOCUMENT_SHA),
        ).fetchall()
    if len(rows) != 859 or len({row[0] for row in rows}) != 859:
        raise ValueError("Expected 859 distinct clause numbers from the verified baseline.")

    chunks = []
    topics = Counter()
    for clause, title, body, url in rows:
        topic = topic_for(clause, title)
        if not topic:
            continue
        topics[topic] += 1
        for start, end, excerpt in split_body(body):
            identifier = digest(json_bytes([SPEC, VERSION, DOCUMENT_SHA, clause, start, end, excerpt]))
            chunks.append({
                "id": identifier, "spec_id": SPEC, "release": RELEASE, "version": VERSION,
                "clause": clause, "title": title, "topic": topic, "source_url": url,
                "document": "23502-hf0.docx", "document_sha256": DOCUMENT_SHA,
                "body_start": start, "body_end": end, "excerpt": excerpt,
            })
    if not {"4.2.2.2.2", "4.2.2.2.3", "5.2.2.1"} <= {chunk["clause"] for chunk in chunks}:
        raise ValueError("AMF corpus is missing required registration or Namf clauses.")

    for path, data in verified.items():
        destination = root / "3gpp" / path
        if destination.exists() and digest(destination.read_bytes()) != digest(data):
            raise ValueError(f"Existing source file has a different hash: {destination}")
    manifest = root / "3gpp" / MANIFEST_PATH
    staged = json.loads(manifest.read_bytes()) if manifest.is_file() else {
        "schema_version": 1, "specifications": {},
    }
    previous = staged["specifications"].get(key, entry)
    if previous["sha256"] != ARCHIVE_SHA or previous["files"][0]["sha256"] != DOCUMENT_SHA:
        raise ValueError("An existing manifest entry refers to different 3GPP files.")
    staged["specifications"][key] = previous
    for path, data in verified.items():
        write_file(root / "3gpp" / path, data)
    write_file(manifest, json_bytes(staged) + b"\n")

    payload = b"\n".join(map(json_bytes, chunks)) + b"\n"
    metadata = {
        "spec_id": SPEC, "release": RELEASE, "version": VERSION, "profile": "amf-v1",
        "document_sha256": DOCUMENT_SHA, "archive_sha256": ARCHIVE_SHA,
        "clauses": sum(topics.values()), "chunks": len(chunks), "chunks_sha256": digest(payload),
        "clauses_by_topic": dict(topics),
    }
    write_file(root / CORPUS_PATH / "chunks.jsonl", payload)
    write_file(root / CORPUS_PATH / "corpus.json", json_bytes(metadata) + b"\n")
    return metadata


def docker(*args: str, timeout: float = 12) -> str:
    try:
        result = subprocess.run(["docker", *args], capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"Docker {args[0]} did not respond within {timeout:g}s.") from exc
    if result.returncode:
        message = result.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(message or f"Docker {args[0]} failed.")
    # Docker's structured output is UTF-8 regardless of the Windows ANSI code page.
    return result.stdout.decode("utf-8").strip()


def docker_json(*args: str):
    output = docker(*args)
    if args[0] == "ps":
        return [json.loads(line) for line in output.splitlines() if line.strip()]
    return json.loads(output)


def docker_source(source: str) -> Path:
    if os.name == "nt":
        match = re.match(r"^/(?:run/desktop/mnt/host|host_mnt|mnt)/([a-z])(?:/|$)", source, re.I)
        if match:
            return Path(match[1] + ":/" + source[match.end():])
    return Path(source)


def verify_storage(root: Path, port: int) -> None:
    listing = docker_json("ps", "--format", "json")
    ids = [item["ID"] for item in listing]
    containers = docker_json("inspect", *ids) if ids else []
    matched = [entry for entry in containers if any(
        binding["HostPort"] == str(port)
        for binding in (entry["NetworkSettings"]["Ports"] or {}).get("19530/tcp") or []
    )]
    if len(matched) != 1:
        raise RuntimeError(f"Expected one running Milvus container publishing local port {port}.")
    primary = matched[0]
    if "milvus" not in primary["Config"]["Image"].lower():
        raise RuntimeError(f"Docker port {port} is not published by a Milvus image.")

    base = (root / "milvus").resolve()
    targets = [(primary, "/var/lib/milvus")]
    project = (primary["Config"].get("Labels") or {}).get("com.docker.compose.project")
    for container in containers:
        labels = container["Config"].get("Labels") or {}
        if project and labels.get("com.docker.compose.project") == project:
            image = container["Config"]["Image"].lower()
            if "etcd" in image:
                targets.append((container, "/etcd"))
            if "minio" in image:
                targets.append((container, "/minio_data"))

    for container, target in targets:
        mounts = {mount["Destination"]: mount for mount in container["Mounts"]}
        mount = mounts.get(target)
        if not mount or not mount["RW"] or mount["Type"] != "bind":
            raise RuntimeError(f"{container['Name']} needs a writable bind mount for {target} under {base}.")
        if not docker_source(mount["Source"]).resolve().is_relative_to(base):
            raise RuntimeError(f"{container['Name']} stores {target} outside {base}.")


def http_json(port: int, path: str, body=None, *, token: str = "", timeout: int = 60):
    headers = {"Content-Type": "application/json", "Accept-Type-Allow-Int64": "false"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(f"http://127.0.0.1:{port}{path}",
                      data=json_bytes(body) if body is not None else None, headers=headers)
    try:
        with build_opener(ProxyHandler({})).open(request, timeout=timeout) as response:
            return json.load(response)
    except OSError as exc:
        raise RuntimeError(f"Local API port {port} {path}: {exc}") from exc


def model_digest(port: int) -> str:
    models = http_json(port, "/api/tags", timeout=5)["models"]
    identity = next((item["digest"] for item in models if item["name"] == MODEL), "")
    if not re.fullmatch(r"[0-9a-f]{64}", identity):
        raise RuntimeError(f"Ollama needs the local model {MODEL} and its digest.")
    return identity


def embed(port: int, inputs: list[str], *, timeout: int = 180) -> list[list[float]]:
    result = http_json(port, "/api/embed", {"model": MODEL, "input": inputs, "truncate": False}, timeout=timeout)
    vectors = result["embeddings"]
    if len(vectors) != len(inputs) or any(
        len(vector) != DIMENSIONS or not all(map(math.isfinite, vector)) or not any(vector)
        for vector in vectors
    ):
        raise RuntimeError("Ollama returned malformed, zero or wrong-dimension vectors.")
    return vectors


def batch_items(items: list, size: int):
    for start in range(0, len(items), size):
        yield items[start:start + size]


def index_corpus(root: Path, ollama_port: int, milvus_port: int, *,
                 corpus_path: Path = CORPUS_PATH, smoke_query: str = SMOKE_QUERY,
                 expected_model_digest: str | None = None) -> dict:
    corpus = root / corpus_path
    metadata = json.loads((corpus / "corpus.json").read_bytes())
    spec, version = metadata["spec_id"], metadata["version"]
    if not re.fullmatch(r"[0-9]{2}\.[0-9]{3}", spec) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("Invalid specification or version in the corpus manifest.")
    payload = (corpus / "chunks.jsonl").read_bytes()
    if digest(payload) != metadata["chunks_sha256"]:
        raise ValueError("Prepared AMF corpus hash does not match its manifest.")
    chunks = [json.loads(line) for line in payload.splitlines()]
    if not chunks or len(chunks) != metadata["chunks"] or len({chunk["id"] for chunk in chunks}) != len(chunks):
        raise ValueError("Prepared AMF corpus count or chunk identifiers do not match.")
    if any((row["spec_id"], row["version"]) != (spec, version) for row in chunks):
        raise ValueError("Prepared AMF corpus contains a different specification or version.")

    verify_storage(root, milvus_port)
    identity = model_digest(ollama_port)
    if expected_model_digest is not None and identity != expected_model_digest:
        raise RuntimeError("The installed Ollama model differs from the verified AMF embedding model.")
    collection = (f"ts{spec.replace('.', '')}_v{version.replace('.', '')}_amf_"
                  f"{identity[:12]}_{metadata['chunks_sha256'][:12]}")
    target = {"collectionName": collection}
    token = os.environ.get("MILVUS_TOKEN", "")

    def milvus(path, body):
        result = http_json(milvus_port, "/v2/vectordb/" + path, body, token=token)
        if result.get("code") != 0:
            raise RuntimeError(f"Milvus {path}: code={result.get('code')} {result.get('message', '')}")
        return result.get("data")

    def get_rows(ids):
        return milvus("entities/query", {
            **target, "filter": f"id in {json.dumps(ids)}", "limit": len(ids),
            "outputFields": list(INDEX_FIELDS), "consistencyLevel": "Strong",
        })

    query = f"Instruct: Retrieve the relevant 3GPP AMF procedure clauses.\nQuery: {smoke_query}"
    query_vector = embed(ollama_port, [query])[0]
    if model_digest(ollama_port) != identity:
        raise RuntimeError("The Ollama model digest changed during query embedding.")
    if collection not in milvus("collections/list", {}):
        fields = [{"fieldName": field, "dataType": "VarChar", "elementTypeParams": {"max_length": 64}}
                  for field in INDEX_FIELDS]
        fields[0]["isPrimary"] = True
        fields.append({"fieldName": "embedding", "dataType": "FloatVector",
                       "elementTypeParams": {"dim": DIMENSIONS}})
        milvus("collections/create", {
            **target, "schema": {"autoID": False, "enableDynamicField": False, "fields": fields},
            "indexParams": [{"fieldName": "embedding", "indexName": "embedding_flat",
                             "metricType": "COSINE", "indexType": "FLAT"}],
        })
    milvus("collections/load", target)
    deadline = monotonic() + 60
    while milvus("collections/get_load_state", target)["loadState"] != "LoadStateLoaded":
        if monotonic() >= deadline:
            raise RuntimeError("Timed out waiting for the Milvus collection to load.")
        sleep(1)

    written = 0
    for batch_number, batch in enumerate(batch_items(chunks, BATCH), start=1):
        existing = {row["id"] for row in get_rows([row["id"] for row in batch])}
        pending = [row for row in batch if row["id"] not in existing]
        if pending:
            if model_digest(ollama_port) != identity:
                raise RuntimeError("The Ollama model digest changed during indexing.")
            vectors = embed(ollama_port, [f"3GPP TS {spec} V{version} {r['clause']} {r['title']}\n{r['excerpt']}"
                                          for r in pending])
            if model_digest(ollama_port) != identity:
                raise RuntimeError("The Ollama model digest changed during embedding.")
            entities = [{**{field: row[field] for field in INDEX_FIELDS}, "embedding": vector}
                        for row, vector in zip(pending, vectors, strict=True)]
            result = milvus("entities/upsert", {**target, "data": entities})
            if result["upsertCount"] != len(entities):
                raise RuntimeError("Milvus upsert count did not match the batch.")
            written += len(entities)
        if batch_number % 5 == 0 or batch_number * BATCH >= len(chunks):
            processed = min(len(chunks), batch_number * BATCH)
            print(f"AMF chunks processed {processed}/{len(chunks)}", file=sys.stderr, flush=True)

    milvus("collections/flush", target)
    for batch in batch_items(chunks, 64):
        expected = {row["id"]: {field: row[field] for field in INDEX_FIELDS} for row in batch}
        actual = {row["id"]: {field: row[field] for field in INDEX_FIELDS} for row in get_rows(list(expected))}
        if actual != expected:
            raise RuntimeError("Milvus readback did not match the staged AMF manifest.")

    hits = milvus("entities/search", {
        **target, "data": [query_vector], "annsField": "embedding", "limit": 5,
        "filter": f'spec_id == "{spec}" and version == "{version}"',
        "outputFields": ["clause", "version"], "consistencyLevel": "Strong",
    })
    if not hits or any(hit.get("version") != version for hit in hits):
        raise RuntimeError("Milvus smoke search returned no same-version evidence.")
    receipt = {**metadata, "collection": collection, "model": MODEL, "model_digest": identity,
               "dimensions": DIMENSIONS, "newly_written": written, "verified": len(chunks),
               "smoke_query": smoke_query, "smoke_hits": hits}
    write_file(corpus / "milvus-receipt.json", json_bytes(receipt) + b"\n")
    return receipt


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--prepare-from", type=Path, help="Extract from the verified TC-18 data root, then exit.")
    parser.add_argument("--ollama-port", type=int, default=11434)
    parser.add_argument("--milvus-port", type=int, default=19530)
    args = parser.parse_args()
    root = args.root.resolve()
    try:
        if args.prepare_from is not None:
            result = prepare(root, args.prepare_from.resolve())
        else:
            result = index_corpus(root, args.ollama_port, args.milvus_port)
    except (KeyError, OSError, RuntimeError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        print(f"AMF indexing stopped: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
