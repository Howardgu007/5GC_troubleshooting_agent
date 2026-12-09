"""Build a SEPARATE BGE-M3 vector index for the 14-spec Rel-17 corpus.

Reads the already-verified chunks.jsonl of every spec (the same chunks the
qwen3-embedding:0.6b index used), re-embeds them with BGE-M3, and writes them
into NEW Milvus collections so the existing Qwen collections are never touched.

Collection naming:  bge3_{spec}_v{version}_{model_digest[:12]}
Receipt file:       <derived>/<spec>/<version>/<profile>/bge-m3-receipt.json
                    (existing milvus-receipt.json is left intact)

Resumable: specs that already have a bge-m3-receipt.json are skipped; a
collection that exists WITHOUT a receipt (a partial/failed build) is dropped
and rebuilt. Transient Ollama/Milvus errors are retried with backoff.

Prerequisite:  ollama pull bge-m3

Usage:
  python build_bge_m3_index.py [--root <local_db>] [--spec 23.502] [--batch 8]
                                [--force] [--ollama-port 11434] [--milvus-port 19530]
"""

import argparse
import hashlib
import json
import math
import re
import sys
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

BGE_MODEL = "bge-m3"            # resolves to bge-m3:latest / bge-m3:567m, whichever is pulled
DIMENSIONS = 1024
RELEASE = 17
SPECS = {
    "23.501": "17.15.0", "23.502": "17.15.0", "23.503": "17.11.0",
    "24.501": "17.18.1", "29.500": "17.16.0", "29.502": "17.14.0",
    "29.503": "17.22.0", "29.507": "17.11.0", "29.509": "17.12.0",
    "29.510": "17.16.0", "29.518": "17.18.0", "29.531": "17.12.0",
    "33.501": "17.16.0", "38.413": "17.15.0",
}
PROFILE = {"23.502": "amf-v1"}
PROFILE_DEFAULT = "amf-text-v1"
DERIVED = Path("3gpp/data/derived")
FIELDS = ("id", "spec_id", "version", "clause")


def http_json(port: int, path: str, body=None, *, timeout: int = 120):
    headers = {"Content-Type": "application/json", "Accept-Type-Allow-Int64": "false"}
    request = Request(f"http://127.0.0.1:{port}{path}",
                      data=json.dumps(body).encode() if body is not None else None, headers=headers)
    try:
        with build_opener(ProxyHandler({})).open(request, timeout=timeout) as response:
            return json.load(response)
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:400]
        raise RuntimeError(f"HTTP {exc.code} {path}: {detail}") from exc


def with_retry(fn, *args, attempts: int = 4, backoff: float = 3.0, **kwargs):
    last = None
    for attempt in range(attempts):
        try:
            return fn(*args, **kwargs)
        except (OSError, RuntimeError, ValueError) as exc:
            last = exc
            if attempt == attempts - 1:
                raise
            wait = backoff * (attempt + 1)
            print(f"    transient error, retry {attempt + 1}/{attempts - 1} in {wait:g}s: {exc}",
                  file=sys.stderr, flush=True)
            time.sleep(wait)
    raise last


def resolve_model(port: int) -> tuple[str, str]:
    models = http_json(port, "/api/tags", timeout=5)["models"]
    for entry in models:
        name = entry.get("name", "")
        if name == BGE_MODEL or name.startswith(BGE_MODEL + ":"):
            digest = entry.get("digest", "")
            if re.fullmatch(r"[0-9a-f]{64}", digest):
                return name, digest
    raise RuntimeError(f"Ollama needs the local model {BGE_MODEL}. Run: ollama pull {BGE_MODEL}")


def embed(port: int, inputs: list[str], model: str, *, timeout: int = 180) -> list[list[float]]:
    result = http_json(port, "/api/embed", {"model": model, "input": inputs, "truncate": False},
                       timeout=timeout)
    vectors = result["embeddings"]
    if len(vectors) != len(inputs) or any(
        len(v) != DIMENSIONS or not all(map(math.isfinite, v)) or not any(v) for v in vectors
    ):
        raise RuntimeError("BGE-M3 returned malformed, zero or wrong-dimension vectors.")
    return vectors


def batches(items, size):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def build_spec(root: Path, spec: str, version: str, identity: str, model_name: str,
               ollama_port: int, milvus_port: int, batch_size: int, force: bool) -> dict:
    directory = root / DERIVED / spec / version / PROFILE.get(spec, PROFILE_DEFAULT)
    receipt_path = directory / "bge-m3-receipt.json"
    if receipt_path.is_file() and not force:
        return json.loads(receipt_path.read_bytes())

    chunks = [json.loads(line) for line in (directory / "chunks.jsonl").read_bytes().splitlines()]
    if not chunks or len({c["id"] for c in chunks}) != len(chunks):
        raise ValueError(f"Bad chunks.jsonl for {spec}@{version}.")

    collection = f"bge3_{spec.replace('.', '')}_v{version.replace('.', '')}_{identity[:12]}"

    def milvus(path, body):
        result = http_json(milvus_port, "/v2/vectordb/" + path, body)
        if result.get("code") != 0:
            raise RuntimeError(f"Milvus {path}: code={result.get('code')} {result.get('message', '')}")
        return result.get("data")

    # drop any partial collection (exists without a valid receipt)
    if collection in milvus("collections/list", {}):
        print(f"  dropping existing partial collection {collection}", file=sys.stderr, flush=True)
        with_retry(milvus, "collections/drop", {"collectionName": collection})

    fields = [{"fieldName": f, "dataType": "VarChar", "elementTypeParams": {"max_length": 64}}
              for f in FIELDS]
    fields[0]["isPrimary"] = True
    fields.append({"fieldName": "embedding", "dataType": "FloatVector",
                   "elementTypeParams": {"dim": DIMENSIONS}})
    milvus("collections/create", {
        "collectionName": collection,
        "schema": {"autoID": False, "enableDynamicField": False, "fields": fields},
        "indexParams": [{"fieldName": "embedding", "indexName": "embedding_flat",
                         "metricType": "COSINE", "indexType": "FLAT"}],
    })
    with_retry(milvus, "collections/load", {"collectionName": collection})

    written = 0
    for n, batch in enumerate(batches(chunks, batch_size), 1):
        texts = [f"3GPP TS {spec} V{version} {c['clause']} {c['title']}\n{c['excerpt']}" for c in batch]
        vectors = with_retry(embed, ollama_port, texts, model_name)
        entities = [{**{f: c[f] for f in FIELDS}, "embedding": v}
                    for c, v in zip(batch, vectors, strict=True)]
        result = with_retry(milvus, "entities/upsert", {"collectionName": collection, "data": entities})
        if result.get("upsertCount") != len(entities):
            raise RuntimeError("Milvus upsert count mismatch.")
        written += len(entities)
        if n % 10 == 0 or n * batch_size >= len(chunks):
            print(f"  {spec} {written}/{len(chunks)}", file=sys.stderr, flush=True)

    milvus("collections/flush", {"collectionName": collection})
    receipt = {
        "spec_id": spec, "release": RELEASE, "version": version,
        "collection": collection, "model": model_name, "model_digest": identity,
        "dimensions": DIMENSIONS, "chunks": len(chunks), "verified": len(chunks),
        "chunks_sha256": hashlib.sha256((directory / "chunks.jsonl").read_bytes()).hexdigest(),
    }
    receipt_path.write_text(json.dumps(receipt, ensure_ascii=False, sort_keys=True) + "\n",
                            encoding="utf-8")
    return receipt


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2] / "local_db")
    parser.add_argument("--spec", help="Build a single spec (smoke test).")
    parser.add_argument("--batch", type=int, default=8)
    parser.add_argument("--force", action="store_true", help="Rebuild even if a receipt exists.")
    parser.add_argument("--ollama-port", type=int, default=11434)
    parser.add_argument("--milvus-port", type=int, default=19530)
    args = parser.parse_args()

    try:
        model_name, identity = resolve_model(args.ollama_port)
    except (OSError, RuntimeError, KeyError, ValueError) as exc:
        print(f"BGE-M3 not ready: {exc}", file=sys.stderr)
        return 1
    print(f"BGE-M3 model: {model_name}  digest: {identity}")

    specs = {args.spec: SPECS[args.spec]} if args.spec else SPECS
    if args.spec and args.spec not in SPECS:
        parser.error(f"--spec must be one of {sorted(SPECS)}")

    total, skipped = 0, 0
    for spec, version in specs.items():
        try:
            receipt = build_spec(args.root, spec, version, identity, model_name,
                                 args.ollama_port, args.milvus_port, args.batch, args.force)
            total += receipt["chunks"]
            print(f"{spec}@{version} -> {receipt['collection']} ({receipt['chunks']} chunks)")
        except (OSError, RuntimeError, KeyError, ValueError) as exc:
            print(f"{spec}@{version} failed: {exc}", file=sys.stderr)
            return 1
    print(f"BGE-M3 index complete: {total} chunks across {len(specs)} specs.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
