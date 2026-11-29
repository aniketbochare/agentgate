# AgentGate

**A production-style GenAI platform in miniature: an LLM gateway, a versioned prompt library, a RAG service, an agent runtime with human-in-the-loop handoff, and an eval harness that gates CI — all hand-rolled, all runnable offline in five minutes.**

AgentGate distils the systems I ran in production for a conversational-AI platform (multi-tenant LLM traffic, prompt management for dozens of enterprise brands, RAG-backed agents, eval-gated releases) into one small, readable codebase. No LangChain, no framework magic: every subsystem is plain Python you can trace end to end, because the point of this project is that I can defend every line of it.

## Architecture

```mermaid
flowchart LR
    Client([Client]) --> API[FastAPI API layer]
    API --> GW[LLM Gateway<br/>routing · fallback · cost ledger]
    API --> PL[Prompt Library<br/>versions · experiments · rollback]
    API --> RAG[RAG Service<br/>ingest · retrieve · cite]
    API --> AG[Agent Runtime<br/>tools · trace · handoff]
    PL -. resolves prompts at request time .-> GW
    RAG -. generates through .-> GW
    AG -. answers via .-> RAG
    GW --> Mock[Mock provider<br/>deterministic, offline]
    GW --> OAI[OpenAI]
    GW --> GEM[Gemini]
    EV[Eval harness<br/>golden set · thresholds] -. CI gate .-> GW
    EV -. CI gate .-> PL
    EV -. CI gate .-> RAG
```

## The five subsystems

| Subsystem | What it does | Production problem it mirrors |
|---|---|---|
| **LLM Gateway** (`app/gateway/`) | One interface over multiple providers; per-tenant routing table; retry-once + fallback chain; per-request cost/latency/error ledger with a `/gateway/stats` rollup | Multi-provider traffic for many tenants, where one provider's outage or price change can't be allowed to become your outage |
| **Prompt Library** (`app/prompts/`) | Prompts as data: versioned per (tenant, name), draft/active/archived, activate + rollback, deterministic hash-based experiment splits, `{{variable}}` rendering | Prompt changes without code deploys — with the safety rails (versions, rollback, canary %) that make that safe for enterprise tenants |
| **RAG service** (`app/rag/`) | Ingestion with sentence-aware chunking, local deterministic embeddings, cosine retrieval, grounded answers with citations appended by the service (never left to the model) | Support answers that must be traceable to a policy document, not vibes |
| **Agent runtime** (`app/agents/`) | Tool registry (RAG query, calculator, clock, handoff), a step-budgeted loop, a full trace returned with every run, and `human_handoff` as a first-class terminal state | Agents that act on real accounts need audit trails and a designed escape hatch to a human — not an exception |
| **Eval harness** (`app/evals/`) | Golden dataset (~12 cases) scored for faithfulness, answer relevance, context precision and an LLM-as-judge interface; exits non-zero below thresholds | The CI gate that stops a "harmless prompt tweak" from silently degrading answer quality for every tenant |

The centrepiece integration: `POST /gateway/chat` accepts a `prompt_name`, resolves it through the Prompt Library (experiment-aware) at request time, and reports which version answered. Prompts change; the gateway doesn't redeploy.

## Quickstart (5 minutes, no API keys)

```bash
git clone <this repo> && cd agentgate
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

./demo.sh            # boots the server and walks every subsystem end to end
```

Or run the server yourself:

```bash
uvicorn app.main:app --port 8000
curl localhost:8000/health
curl -X POST localhost:8000/rag/ingest -H 'content-type: application/json' \
  -d '{"documents":[{"id":"refunds","title":"Refund Policy","text":"Refunds are available within 30 days of purchase."}]}'
curl -X POST localhost:8000/rag/query -H 'content-type: application/json' \
  -d '{"question":"How long do I have to get a refund?"}'
```

Docker: `docker compose up --build` serves the same API on port 8000.

**Live models (optional):** set `OPENAI_API_KEY` and/or `GEMINI_API_KEY` (see `.env.example`) and the default tenant routes to the live provider with the mock as fallback. With no keys, everything runs on the deterministic mock provider — including the tests and the eval gate.

## Demo walkthrough

`demo.py` boots the real server and exercises, in order: prompt creation + rendering → gateway chat with the prompt resolved through the library → the deliberately broken `flaky` tenant (primary model "down", fallback answers, ledger shows the errors) → cost/latency/error stats → ingesting the sample NimbusDesk policy docs in `data/sample_docs/` → a grounded RAG answer with citations → an agent doing arithmetic with a full tool trace → an agent refusing to handle an angry customer and handing off to a human → the eval scorecard.

## Design trade-offs

- **Hand-rolled over LangChain.** Frameworks hide exactly the decisions this project exists to show: routing, chunking, scoring, the agent loop. The dependencies are FastAPI, pydantic, httpx, pytest — nothing else.
- **Hashing bag-of-words embeddings.** Deterministic, offline, zero-download — and honestly *not* semantic ("car" ≠ "automobile"). Retrieval quality is the eval harness's job to measure, and the embedder is one seam (`app/rag/embeddings.py`) to swap for a real model without touching the store or API.
- **In-memory stores.** The ledger, prompt library and vector store are process-local by design. The classes are the seams: production swaps are Redis/Postgres for prompts and ledger, pgvector or a vector DB for chunks, a queue for ingestion — construction changes, call sites don't.
- **Extractive mock answers.** The mock provider answers RAG questions by ranking retrieved sentences, so offline answers are grounded in the retrieved context instead of invented. That is also what makes the eval gate meaningful without keys.
- **Citations appended by the service.** Models forget citations; services don't. The RAG layer appends `[doc-id]` markers for the chunks actually retrieved.
- **What production would add:** authN/Z and per-tenant API keys, rate limiting and budget caps in the gateway, prompt-change approvals, PII redaction before provider calls, streaming, distributed tracing, and a real judge model behind the `Judge` interface that the mock implements offline.

## Testing and the eval gate

```bash
python -m pytest -q        # 41 tests: routing/fallback, ledger math, prompt
                           # versioning/rollback/experiment determinism, RAG
                           # ranking, agent loop + handoff, scoring, HTTP API
python -m app.evals.run    # prints the scorecard; exit 1 if any metric is
                           # below app/evals/thresholds.json
```

Both run in CI (GitHub Actions and GitLab CI are included). The eval gate is the interesting half: unit tests prove the code does what it says; the eval gate proves the *system* still answers well after a prompt or retrieval change.

## Project layout

```
app/
  main.py          FastAPI entrypoint (+ /health)
  api.py           thin HTTP layer over the subsystems
  state.py         construction + seeded prompts
  gateway/         providers (mock/OpenAI/Gemini), router, ledger, models
  prompts/         versioned prompt library: experiments, rollback, render
  rag/             embeddings, chunking, vector store, grounded answering
  agents/          runtime (policy/runtime split, trace, handoff) + tools
  evals/           golden.jsonl, thresholds.json, scoring, run.py (CI gate)
data/sample_docs/  five fictional NimbusDesk policy docs for the demo/evals
tests/             pytest suite (41 tests)
demo.py / demo.sh  end-to-end offline demo against the real server
Dockerfile, docker-compose.yml, .github/workflows/ci.yml, .gitlab-ci.yml
```

## License

MIT
