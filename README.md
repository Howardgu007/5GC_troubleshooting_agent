# free5GC Troubleshooting Agent

A versioned retrieval-augmented agent for 5G core-network troubleshooting: it grounds
answers in **3GPP Release-17 specifications** with full provenance (spec / release /
version / clause / SHA-256 / official URL) and correlates them with **live AMF logs**.

The retrieval layer is a hybrid RAG — **BM25 (SQLite FTS5) + dense vectors (Milvus) fused
with RRF** — evaluated on a self-built clause-level benchmark.

## Why this is hard

Generic RAG over PDFs breaks on 3GPP for three reasons:

1. **Specifications evolve across releases** — the same clause number changes meaning
   between versions. Citing the wrong release is worse than not citing at all.
2. **Heavy cross-references** — the answer is often not in the clause you matched, but in
   another spec it points to (e.g. "see TS 24.501").
3. **Auditability** — every retrieved fact must trace back to a specific version and
   source document.

This project treats *version governance, provenance, and hybrid retrieval* as first-class
concerns instead of bolting them on after the fact.

## Architecture

```mermaid
flowchart LR
    subgraph Spec["3GPP spec service (separate repo)"]
        W[Watcher] --> V[Validate] --> O[Outbox] --> H[Webhook] --> I[Inbox]
        I --> WK[Worker: parse DOCX]
        WK --> FTS[(SQLite FTS5)]
        WK --> G[Golden regression gate]
        G --> AV[Active version]
    end
    subgraph Agent["This repo"]
        LOG[AMF log] --> P[Event parser]
        P --> Q[Sub-questions]
        Q --> MCP[3GPP MCP client]
        MCP --> HYB[Hybrid retrieval: FTS5 + Milvus + RRF]
        HYB --> EV[Evidence + provenance]
        EV --> SUM[Ollama summary]
        SUM --> REP[Report]
    end
    AV --> MCP
```

The 3GPP spec ingestion service lives in a companion repository:
[`Howardgu007/3gpp_spec_downloader`](https://github.com/Howardgu007/3gpp_spec_downloader).

## Retrieval quality

Evaluated on a self-built clause-level benchmark (50 queries, 5 types, 46 answerable,
6 specs). See [`rag-eval/README.md`](rag-eval/README.md) for the full reproducible report.

| Mode | Recall@5 | MRR@5 | nDCG@5 |
| --- | ---: | ---: | ---: |
| FTS5 baseline (production `query_clauses`) | 0.4964 | 0.4529 | 0.4542 |
| Dense (Qwen3-embedding 0.6B) | 0.6630 | 0.5714 | 0.5660 |
| Dense (BGE-M3) | 0.7029 | 0.5659 | 0.5899 |
| BGE-M3 sparse | 0.7065 | 0.5391 | 0.5631 |
| **Hybrid (BM25 + dense + RRF)** | **0.8116** | **0.7152** | **0.7148** |

Controlled ablations (Qwen vs BGE-M3 dense/sparse, identical chunks and queries) showed
the retrieval **architecture — not the embedding model — is the binding constraint**, and
that a same-model sparse signal underperforms BM25 as a fusion partner.

## Corpus

14 Release-17 specifications (6,043 clauses, 6,897 vector chunks): TS 23.501/502/503,
24.501, 29.5xx (SBA services), 33.501 (security), 38.413 (NGAP).

## Repository layout

```
free5gc_agent/   Agent: log parsing, MCP client, hybrid retrieval, Ollama summary
rag-eval/        Evaluation: qrels, eval harness, ablation scripts, report
examples/        Sample AMF registration auth-failure logs
tests/           Unit tests
specs/           Project specifications and design docs
integrations/    Patches bridging the 3GPP spec service
```

## Getting started

Requirements: Python 3.12+, a running 3GPP MCP service, Ollama (`qwen3.5:9b`,
`qwen3-embedding:0.6b`), and a Milvus Standalone at `127.0.0.1:19530`.

```bash
# run the troubleshooting agent against a registration log
python -m free5gc_agent --log examples/amf-registration-auth-failure.log --model qwen3.5:9b

# reproduce the retrieval evaluation
python rag-eval/eval_retrieval.py --top-k 5
```

## Limitations

- Evaluation set is self-built and single-annotated; cross-spec reference resolution and
  near-miss "no answer" rejection are separate, not-yet-scored axes.
- Single-machine local deployment — not a multi-tenant/production service.

## License

[MIT](LICENSE)
