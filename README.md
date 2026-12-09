# free5GC Troubleshooting Agent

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
2. **Retrieves** TS 23.502 §4.2.2.2.2 from MCP at the requested version and verifies
   document provenance.
3. **Records** the observed outcome and its source line. A recognized NAS 5GMM
   cause includes its own line and the matching Authentication Failure line.
4. **Renders** a summary from the program's assessment and validated citations.
   Ollama selects citations, and missing root-cause evidence yields `undetermined`.

Example output:

```
log:     Authentication Failure at line 3
spec:    TS 23.502 §4.2.2.2.2 General Registration      (v17.15.0)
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

Use Python 3.12+ and install the Agent with `python -m pip install -e .`.
The 3GPP MCP supplies versioned normative evidence. A local Ollama model enables
the optional case summary.

### Run a case with or without an AMF attachment

```bash
# Same synthetic case, first with a symptom only and then with an AMF attachment.
python -m free5gc_agent --case examples/amf-registration-case.json
python -m free5gc_agent --case examples/amf-registration-case.json \
  --log examples/amf-registration-sync-failure.log --log-origin synthetic
```

The case JSON contains `case_id`, `description`, and an optional `time_window`
whose start and end include timezone offsets. The window is supplied context.
Attach one bounded AMF log slice with `--log`. The report records its basename,
SHA-256 and declared origin alongside the original line numbers. The default
origin is `user_supplied`. Use `public_replay`, `synthetic` or `lab_capture` for
known sample provenance. Without an attachment, the observation list is empty
and the report identifies the AMF evidence to collect. A referenced unreadable
or invalid attachment produces an input error on stderr.

Case mode invokes Ollama only when an AMF log and an explicit `--model` are supplied
and MCP returns the requested clause. The CLI emits JSON and exits 2 for valid
partial reports. The local case regression uses a stub for the spec lookup.

```bash
python -m unittest discover -s tests -p test_case_intake.py -v
```

### Run an AMF log directly

```bash
# run the troubleshooting agent against a registration log
python -m free5gc_agent --log examples/amf-registration-auth-failure.log --model qwen3.5:9b
```

For a replay, pass a log slice from one AMF process with one registration request.
The parser correlates events by the AMF UE NGAP ID in both the legacy numeric tag
and the structured `RU:…,AU:…(3GPP)` tag. The report includes an `evidence_gap`
with the next evidence to collect when authentication fails, registration
acceptance is unconfirmed, or the registration outcome is unknown.

## Limitations

- Verified with a synthetic sample and replays of published free5GC logs.
  Fresh free5GC and UERANSIM lab captures are a separate acceptance step.
- Single-machine local deployment — not a multi-tenant/production service.

## License

[MIT](LICENSE)
