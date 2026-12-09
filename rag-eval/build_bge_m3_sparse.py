"""Build a SEPARATE BGE-M3 SPARSE (lexical) index for the 14-spec Rel-17 corpus.

Unlike the Ollama round (dense only), this uses FlagEmbedding to extract BGE-M3's
native sparse/lexical weights, and stores them as Milvus SPARSE_FLOAT_VECTOR in
new collections. Existing Qwen and BGE-M3-dense collections are untouched.

Prerequisites:
  pip install FlagEmbedding
  # first run downloads BAAI/bge-m3 (~2.2 GB) from Hugging Face

Collection naming:  bgesparse_{spec}_v{version}_{chunks_sha256[:12]}
Receipt file:       <derived>/<spec>/<version>/<profile>/bge-m3-sparse-receipt.json

Usage:
  python build_bge_m3_sparse.py [--root <local_db>] [--spec 23.502] [--batch 32]
                                 [--milvus-port 19530]
"""

import argparse
import hashlib
import json
import sys
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from FlagEmbedding import BGEM3FlagModel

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
MODEL_ID = "BAAI/bge-m3"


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


def build_spec(model, root: Path, spec: str, version: str, milvus_port: int, batch_size: int,
               force: bool) -> dict:
    directory = root / DERIVED / spec / version / PROFILE.get(spec, PROFILE_DEFAULT)
    receipt_path = directory / "bge-m3-sparse-receipt.json"
    if receipt_path.is_file() and not force:
        return json.loads(receipt_path.read_bytes())

    chunks = [json.loads(line) for line in (directory / "chunks.jsonl").read_bytes().splitlines()]
    texts = [f"3GPP TS {spec} V{version} {c['clause']} {c['title']}\n{c['excerpt']}" for c in chunks]
    chunks_sha = hashlib.sha256((directory / "chunks.jsonl").read_bytes()).hexdigest()
    collection = f"bgesparse_{spec.replace('.', '')}_v{version.replace('.', '')}_{chunks_sha[:12]}"

    def milvus(path, body):
        result = http_json(milvus_port, "/v2/vectordb/" + path, body)
        if result.get("code") != 0:
            raise RuntimeError(f"Milvus {path}: code={result.get('code')} {result.get('message', '')}")
        return result.get("data")

    if collection in milvus("collections/list", {}):
        print(f"  dropping existing partial collection {collection}", file=sys.stderr, flush=True)
        milvus("collections/drop", {"collectionName": collection})

    fields = [{"fieldName": f, "dataType": "VarChar", "elementTypeParams": {"max_length": 64}}
              for f in FIELDS]
    fields[0]["isPrimary"] = True
    fields.append({"fieldName": "sparse", "dataType": "SparseFloatVector"})
    milvus("collections/create", {
        "collectionName": collection,
        "schema": {"autoID": False, "enableDynamicField": False, "fields": fields},
        "indexParams": [{"fieldName": "sparse", "indexName": "sparse_inverted",
                         "metricType": "IP", "indexType": "SPARSE_INVERTED_INDEX"}],
    })
    milvus("collections/load", {"collectionName": collection})

    written = 0
    for start in range(0, len(chunks), batch_size):
        batch = chunks[start:start + batch_size]
        out = model.encode(texts[start:start + batch_size], batch_size=batch_size, max_length=8192,
                           return_dense=False, return_sparse=True, return_colbert_vecs=False)
        weights = out["lexical_weights"]
        entities = [{**{f: c[f] for f in FIELDS},
                     "sparse": {int(k): float(v) for k, v in w.items()}}
                    for c, w in zip(batch, weights, strict=True)]
        result = milvus("entities/upsert", {"collectionName": collection, "data": entities})
        if result.get("upsertCount") != len(entities):
            raise RuntimeError("Milvus sparse upsert count mismatch.")
        written += len(entities)
        if (start // batch_size) % 5 == 0 or start + batch_size >= len(chunks):
            print(f"  {spec} {written}/{len(chunks)}", file=sys.stderr, flush=True)

    milvus("collections/flush", {"collectionName": collection})
    receipt = {
        "spec_id": spec, "release": RELEASE, "version": version,
        "collection": collection, "model": MODEL_ID,
        "chunks": len(chunks), "verified": len(chunks), "chunks_sha256": chunks_sha,
        "field": "sparse",
    }
    receipt_path.write_text(json.dumps(receipt, ensure_ascii=False, sort_keys=True) + "\n",
                            encoding="utf-8")
    return receipt


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2] / "local_db")
    parser.add_argument("--spec", help="Build a single spec (smoke test).")
    parser.add_argument("--batch", type=int, default=32)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--milvus-port", type=int, default=19530)
    args = parser.parse_args()

    specs = {args.spec: SPECS[args.spec]} if args.spec else SPECS
    if args.spec and args.spec not in SPECS:
        parser.error(f"--spec must be one of {sorted(SPECS)}")

    print(f"Loading {MODEL_ID} (use_fp16=True) ...", file=sys.stderr, flush=True)
    model = BGEM3FlagModel(MODEL_ID, use_fp16=True)

    total = 0
    for spec, version in specs.items():
        try:
            receipt = build_spec(model, args.root, spec, version, args.milvus_port, args.batch, args.force)
            total += receipt["chunks"]
            print(f"{spec}@{version} -> {receipt['collection']} ({receipt['chunks']} chunks)")
        except (OSError, RuntimeError, KeyError, ValueError) as exc:
            print(f"{spec}@{version} failed: {exc}", file=sys.stderr)
            return 1
    print(f"BGE-M3 sparse index complete: {total} chunks across {len(specs)} specs.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
