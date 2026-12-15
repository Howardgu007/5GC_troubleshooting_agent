# free5GC Troubleshooting Agent

## Dynamic investigation V0

This branch adds a local API and PostgreSQL Worker for investigating versioned cases.
One planner receives observations from authorized, read-only case materials and proposes
the next action. The Worker validates the action and records plans, attempts, evidence
and candidate reports. The registration CLI below remains a separate compatibility entry point.

Install the investigation runtime in an isolated Python environment:

~~~text
python -m pip install ".[investigation]"
~~~

Use an isolated PostgreSQL database. Set `AMF_INVESTIGATION_DSN`, `AMF_INVESTIGATION_OLLAMA_ORIGIN`
(a loopback origin such as `http://127.0.0.1:11434`), `AMF_INVESTIGATION_MODEL`,
and `AMF_INVESTIGATION_MODEL_DIGEST` (the installed model's full SHA-256 digest).
For the API, set `AMF_INVESTIGATION_ACTORS` to a JSON map from a local bearer credential
of 24–256 characters to `{"tenant":"sandbox","user":"operator"}`. Use separate roles and
credentials for schema migration and runtime access. The runtime requires read and write
access to the `agent_investigation` tables.

~~~text
python -m free5gc_agent.investigation migrate
python -m free5gc_agent.investigation serve
python -m free5gc_agent.investigation work
~~~

Run the API and Worker in separate terminals. The API listens on `127.0.0.1:8790`.
`AMF_INVESTIGATION_LIMITS` can override positive integer limits such as `max_live_runs`,
`max_plans` or `run_seconds` using JSON.

1. Submit a JSON snapshot to `POST /v1/investigation-cases` with the bearer credential.
   Supply a `description`, `source_revision`, and optionally a `label` and `materials`.
   Each material has a `material_id`, `domain` (`log`, `source` or `history`), `locator`, and `text`.
   Use synthetic or approved, redacted inputs for this stage.
2. Submit the returned `case_id` and `revision_id` to `POST /v1/investigations`, with an
   `Idempotency-Key` header. Poll `GET /v1/investigations/{run_id}`.
3. Retrieve `/report` or `/replay` under that Run. For a request for more evidence,
   append a revision at `POST /v1/investigation-cases/{case_id}/revisions` using
   `expected_parent_revision` and the updated `snapshot`. Start a successor with
   the new `revision_id`, `prior_run_id`, and a new idempotency key.

V0 currently searches only the sealed materials in each case. Reports contain candidate
hypotheses and gaps. Approved specification lookup, automatic confirmation, real Jira
intake and diagnostic accuracy evaluation have separate implementation and validation
requirements. A model dispatch with unknown usage retains its capacity reservation in
this stage; recovery of those reservations needs an operator reconciliation path.

For a scripted-planner development check, install `httpx` for FastAPI's test client and set
`AMF_INVESTIGATION_TEST_DSN` to a disposable PostgreSQL database, then run:

~~~text
python -B -m unittest discover -s tests_integration -p test_v0_investigation.py -v
~~~

With the local model settings above, run `python -B -m tests_integration.smoke_local_planner`
to check the model adapter on paired synthetic observations. This check runs separately
from the PostgreSQL integration tests.

## Registration CLI

A 5G core-network troubleshooting agent: it parses **AMF logs**, queries the governing
**3GPP Release-17 specification** clauses through the spec service's **MCP** interface,
and produces a report that separates observed facts, spec expectations, and honest
"not enough evidence" gaps.

## Architecture

```mermaid
flowchart TD
    A["AMF log"] --> B["Parse per-UE events<br/>(registration / auth / ...)"]
    B --> C["Split into sub-questions<br/>+ pin spec versions"]
    C --> D["MCP client"]
    D -->|"search_3gpp_clauses"| E["3GPP spec service<br/>(MCP: versioned clause search)"]
    E -->|"clause + version + SHA-256"| D
    D --> F["Spec evidence"]
    B --> G["Correlate evidence with log lines"]
    F --> G
    G --> H["Ollama summary<br/>(qwen3.5:9b)"]
    H --> I["Report<br/>observed / spec / undetermined"]
```

The 3GPP spec service is a separate repository
([`Howardgu007/3gpp_spec_downloader`](https://github.com/Howardgu007/3gpp_spec_downloader))
and is consumed here only through its **MCP** interface.

> This repository also hosts the retrieval-layer experiments (hybrid BM25 + dense + RRF)
> and their evaluation in [`rag-eval/`](rag-eval/) — see
> [`rag-eval/README.md`](rag-eval/README.md).

## What it does

Given an AMF log (for example a failed UE registration), the agent:

1. **Parses** the log into per-UE events — `Registration Request → Authentication Request
   → Authentication Failure`.
2. **Pins** the relevant spec versions and retrieves the clauses that govern each step
   via MCP.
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

1. **Specifications evolve across releases** — the same clause number changes meaning
   between versions. Citing the wrong release is worse than not citing at all.
2. **Heavy cross-references** — the answer is often not in the clause you matched, but in
   another spec it points to (e.g. "see TS 24.501").
3. **Auditability** — every claim must trace back to a specific version and source
   document.

So the agent treats *versioned provenance* and *evidence separation* (observed vs spec vs
inferred) as first-class, and degrades gracefully when a dependency is unavailable.

## Repository layout

```
free5gc_agent/   Agent: log parsing, MCP client, Ollama summary, retrieval experiments
rag-eval/        Retrieval-layer evaluation: qrels, harness, ablation scripts, report
examples/        Sample AMF registration auth-failure logs
tests/           Unit tests
specs/           Project specifications and design docs
integrations/    Patches bridging the 3GPP spec service
```

## Getting started

Requirements: Python 3.12+, a running 3GPP spec service MCP, and Ollama (`qwen3.5:9b`).

```bash
# run the troubleshooting agent against a registration log
python -m free5gc_agent --log examples/amf-registration-auth-failure.log --model qwen3.5:9b
```

## Limitations

- Currently demonstrated with a synthetic AMF authentication-failure log; real free5GC +
  UERANSIM end-to-end runs are the next step.
- Single-machine local deployment — not a multi-tenant/production service.

## License

[MIT](LICENSE)
