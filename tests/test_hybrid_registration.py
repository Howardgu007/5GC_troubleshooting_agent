import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from free5gc_agent import hybrid_registration as hybrid


class HybridRegistrationTests(unittest.TestCase):
    identity = "a" * 64
    document_hash = "b" * 64
    log = Path(__file__).resolve().parents[1] / "examples/amf-registration-auth-failure.log"

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        database = self.root / hybrid.DATABASE
        database.parent.mkdir(parents=True)
        self.chunk_rows = {}
        conn = sqlite3.connect(database)
        self.addCleanup(conn.close)
        conn.execute("""CREATE VIRTUAL TABLE clauses USING fts5(
            title, body, clause UNINDEXED, spec_id UNINDEXED, release UNINDEXED,
            version UNINDEXED, source_url UNINDEXED, document UNINDEXED, document_sha256 UNINDEXED
        )""")
        for scope in hybrid.SCOPES:
            chunks = []
            for clause, marker in scope.anchors:
                title = scope.keyword.strip('"')
                body = f"{marker or title} is described here. More context follows."
                provenance = (f"https://www.3gpp.org/{scope.spec_id}", f"{scope.spec_id}.docx", self.document_hash)
                conn.execute("INSERT INTO clauses VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                             (title, body, clause, *scope.pin, *provenance))
                split = body.index("More")
                for start, end in ((0, split), (split, len(body))):
                    chunks.append({"id": f"{clause}:{start}", "spec_id": scope.spec_id, "release": hybrid.RELEASE,
                                   "version": scope.version, "clause": clause, "title": title, "topic": "test",
                                   "source_url": provenance[0], "document": provenance[1],
                                   "document_sha256": self.document_hash, "body_start": start, "body_end": end,
                                   "excerpt": body[start:end]})
            conn.execute("INSERT INTO clauses VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                         (title, body, clause, scope.spec_id, hybrid.RELEASE, "17.0.0", *provenance))
            collection = f"test_{scope.spec_id}"
            self.chunk_rows[collection] = chunks
            self.publish(scope, collection, chunks)
        conn.commit()

    def publish(self, scope, collection, chunks):
        directory = self.root / scope.corpus
        directory.mkdir(parents=True, exist_ok=True)
        payload = "\n".join(json.dumps(row) for row in chunks).encode()
        manifest = {"spec_id": scope.spec_id, "release": hybrid.RELEASE, "version": scope.version,
                    "chunks_sha256": hybrid.digest(payload), "chunks": len(chunks)}
        receipt = {**manifest, "model": hybrid.MODEL, "model_digest": self.identity,
                   "dimensions": hybrid.DIMENSIONS, "verified": len(chunks), "collection": collection}
        (directory / "chunks.jsonl").write_bytes(payload)
        (directory / "corpus.json").write_text(json.dumps(manifest), encoding="utf-8")
        (directory / "milvus-receipt.json").write_text(json.dumps(receipt), encoding="utf-8")

    def mock_search(self, port, path, body, **kwargs):
        self.assertEqual(port, 19530)
        self.assertEqual(path, "/v2/vectordb/entities/search")
        chunks = self.chunk_rows[body["collectionName"]]
        scope = next(scope for scope in hybrid.SCOPES if scope.spec_id == chunks[0]["spec_id"])
        self.assertEqual(body["filter"], f'spec_id == "{scope.spec_id}" and version == "{scope.version}"')
        self.assertEqual(len(body["data"][0]), hybrid.DIMENSIONS)
        return {"code": 0, "data": [{field: row[field] for field in hybrid.INDEX_FIELDS} for row in chunks]}

    def run_hybrid(self):
        vector = [1.0] * hybrid.DIMENSIONS
        with (patch.object(hybrid, "model_digest", return_value=self.identity),
              patch.object(hybrid, "embed", return_value=[vector, vector]),
              patch.object(hybrid, "http_json", side_effect=self.mock_search)):
            return hybrid.diagnose(self.root, self.log, 11434, 19530)

    def test_fuses_duplicate_chunks_into_one_clause_and_pins_both_versions(self):
        result = self.run_hybrid()

        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["assessment"]["observed_at"], 3)
        self.assertEqual(result["evidence_gap"]["root_cause"], "undetermined")
        for branch, scope in zip(result["branches"], hybrid.SCOPES, strict=True):
            self.assertEqual(branch["vector_hits"], len(scope.anchors))
            self.assertEqual(branch["keyword_hits"], len(scope.anchors))
            self.assertEqual(len(branch["ranked_clauses"]), len(scope.anchors))
            for row in branch["ranked_clauses"]:
                self.assertEqual(row["version"], scope.version)
                self.assertEqual(set(row["ranks"]), {"keyword", "vector"})

    def test_falls_back_to_keyword_when_ollama_is_unavailable(self):
        with patch.object(hybrid, "model_digest", side_effect=RuntimeError("Ollama unreachable")):
            result = hybrid.diagnose(self.root, self.log, 11434, 19530)

        self.assertEqual(result["status"], "partial")
        for branch in result["branches"]:
            self.assertEqual(branch["vector_status"], "unavailable")
            self.assertEqual(branch["vector_error"], "Ollama unreachable")
            self.assertTrue(branch["anchor_evidence"])
            self.assertEqual(set(branch["ranked_clauses"][0]["ranks"]), {"keyword"})

    def test_rejects_vector_excerpt_that_does_not_match_sqlite(self):
        scope = hybrid.SCOPES[0]
        collection = f"test_{scope.spec_id}"
        chunks = self.chunk_rows[collection]
        chunks[0]["excerpt"] = "Different excerpt"
        self.publish(scope, collection, chunks)

        result = self.run_hybrid()

        self.assertEqual(result["status"], "partial")
        rejected, healthy = result["branches"]
        self.assertEqual(rejected["vector_status"], "unavailable")
        self.assertIn("original text in SQLite", rejected["vector_error"])
        self.assertEqual(rejected["vector_hits"], 0)
        self.assertEqual(healthy["vector_status"], "ok")
