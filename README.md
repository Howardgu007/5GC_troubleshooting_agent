# free5GC Troubleshooting Agent

A 5G core-network troubleshooting agent: it parses **AMF logs**, retrieves the governing
**3GPP Release-17 specification** clauses, and produces a report that separates observed
facts, spec expectations, and honest "not enough evidence" gaps.

## What it does

Given an AMF log (for example a failed UE registration), the agent:

1. **Parses** the log into per-UE events — `Registration Request → Authentication Request
   → Authentication Failure`.
2. **Pins** the relevant spec versions and retrieves the clauses that govern each step.
3. **Correlates** every spec claim with the exact log line that triggered it.
4. **Generates** a citation-backed summary. When the evidence cannot establish a root
   cause, it reports `undetermined` rather than guessing.

Example output:

```
log:     Authentication Failure at line 3
spec:    TS 23.502 §4.2.2.2.2 General Registration      (v17.15.0)
         TS 24.501 §8.2.4  AUTHENTICATION FAILURE         (v17.18.1)
verdict: authentication_failure_observed; root cause undetermined (missing NAS 5GMM cause)
```

## Why provenance and versioning matter

Troubleshooting against 3GPP is harder than a generic document search for three reasons:

1. **Specifications evolve across releases** — the same clause number changes meaning
   between versions. Citing the wrong release is worse than not citing at all.
2. **Heavy cross-references** — the answer is often not in the clause you matched, but in
   another spec it points to (e.g. "see TS 24.501").
3. **Auditability** — every claim must trace back to a specific version and source document.

So the agent treats *versioned provenance* and *evidence separation* (observed vs spec vs
inferred) as first-class, instead of producing free-form answers.

## How it grounds answers (retrieval)

The grounding layer is a **hybrid retrieval** over the 14 Release-17 specs:

- **Lexical** — SQLite FTS5 (BM25, title-weighted), exact clause-number lookup.
- **Semantic** — dense vectors in Milvus (Qwen3 / BGE-M3 embeddings).
- **Fusion** — RRF over both paths, filtered to a single spec + version, then resolved
  back to the original clause text with provenance.

It degrades gracefully: when the vector store is unavailable it falls back to same-version
FTS5 and reports the degradation reason.

### Measured retrieval quality

Evaluated on a self-built clause-level benchmark (50 queries, 5 types, 46 answerable,
6 specs). See [`rag-eval/README.md`](rag-eval/README.md) for the reproducible report.

| Mode | Recall@5 | MRR@5 | nDCG@5 |
| --- | ---: | ---: | ---: |
| FTS5 baseline | 0.4964 | 0.4529 | 0.4542 |
| Dense (Qwen3) | 0.6630 | 0.5714 | 0.5660 |
| Dense (BGE-M3) | 0.7029 | 0.5659 | 0.5899 |
| **Hybrid (BM25 + dense + RRF)** | **0.8116** | **0.7152** | **0.7148** |

Controlled ablations showed the retrieval **architecture — not the embedding model — is
the binding constraint**, and that a same-model sparse signal underperforms BM25 as a
fusion partner.

## Architecture

```mermaid
flowchart LR
    subgraph Spec["3GPP spec service (separate repo)"]
        W[Watcher] --> V[Validate] --> H[Webhook] --> WK[Worker: parse DOCX]
        WK --> FTS[(SQLite FTS5)]
        WK --> G[Golden regression gate] --> AV[Active version]
    end
    subgraph Agent["This repo"]
        LOG[AMF log] --> P[Event parser]
        P --> Q[Sub-questions]
        Q --> MCP[3GPP MCP client]
        MCP --> HYB[Hybrid retrieval: FTS5 + Milvus + RRF]
        HYB --> EV[Evidence + provenance]
        EV --> SUM[Ollama summary] --> REP[Report]
    end
    AV --> MCP
```

The 3GPP ingestion service lives in a companion repository:
[`Howardgu007/3gpp_spec_downloader`](https://github.com/Howardgu007/3gpp_spec_downloader).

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

- Currently demonstrated with a synthetic AMF authentication-failure log; real free5GC +
  UERANSIM end-to-end runs are the next step.
- Evaluation set is self-built and single-annotated; cross-spec reference resolution and
  near-miss "no answer" rejection are separate, not-yet-scored axes.
- Single-machine local deployment — not a multi-tenant/production service.

## License

[MIT](LICENSE)
