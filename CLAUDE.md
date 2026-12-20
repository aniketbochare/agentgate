# AgentGate — instructions for AI coding assistants

AgentGate is a multi-tenant GenAI bot platform: an LLM gateway (routing,
fallback, circuit breakers, rate limiting, cache, cost ledger), a versioned
Prompt Library, RAG (LangChain over in-memory or Qdrant stores), a LangGraph
agent with human-in-the-loop interrupts, an eval harness that gates CI, and
a no-build-step web console (`web/`). It must demo and test **fully offline**
on a deterministic mock provider; real services activate only via env vars.

## Architecture map

```
app/
  gateway/     providers.py (Mock/OpenAI/Anthropic/Gemini/xAI/LiteLLM),
               router.py (Gateway: policy pipeline + route tables),
               models.py (Message/Completion + ESTIMATED_PRICES_PER_1M),
               resilience.py (breakers, token bucket, cache), ledger.py
  prompts/     Prompt Library: versioned templates, experiments, rollback
  rag/         store.py (in-memory VectorStore + RagService),
               qdrant_store.py, embeddings.py (hashing | Gemini),
               chain.py (LangChain: GatewayChatModel -> gateway -> answer)
  agents/      graph.py (LangGraph StateGraph, interrupt() handoff),
               runtime.py (hand-rolled reference implementation), tools.py
  evals/       golden set + metrics + run.py (the CI gate)
  finetuning/  dataset.py (curation via the guardrail screen), train.py
               (LoRA/QLoRA job; dry-run validates, never fakes a run),
               gate.py (base-vs-adapter via the eval harness),
               registry.py (tenant-scoped audit; promote() enforces the
               gate), serving.py (promoted adapter -> canary config /
               gateway route; endpoint = FINETUNED_MODEL_BASE_URL,
               falling back to VLLM_BASE_URL)
  gateway/canary.py  canary rollouts (ADR 0014): deterministic hash
               bucketing, arm-labelled metrics; writes sit behind
               require_promotion_key — never add a second gate
  gateway/providers.py  SelfHostedProvider (ADR 0014): vLLM endpoint,
               joins only when VLLM_BASE_URL is set
  speech/      server-side STT/TTS (ADR 0011): provider seams, screen
               before use, ledger via Gateway._record
  surveys.py   post-resolution survey loop (ADR 0011): offer only on
               resolved status (offer_for_status), gateway sentiment,
               tenant-scoped records, gated summary
  metrics.py   dependency-free Prometheus registry (ADR 0012); the
               gateway instruments itself from Gateway._record — never
               add a second accounting path
  otel.py      env-gated OTel tracing (ADR 0012): init_otel fails soft
  observability.py  Langfuse + LangSmith seams: langchain_config()
               attaches per-tenant tracers; LangSmith is env-gated
               and NEVER a gate/CI dependency (ADR 0013)
  secrets/     provider seam (env default, OpenBao overlay — ADR 0008)
  auth.py      AGENTGATE_API_KEY dependencies: require_admin_key (open
               demo default), require_promotion_key (fails closed)
  tenancy.py   tenant identity (ADR 0015): principal resolution
               (admin / tenant / anonymous) + authorize_tenant — the
               ONE policy function every tenant-scoped endpoint goes
               through via api.enforce_tenant; enforcement is active
               iff AGENTGATE_TENANT_KEYS is set; cross-tenant denial
               is 404 (non-disclosure), never 403
  gateway/budget.py  per-tenant budget caps (ADR 0016):
               AGENTGATE_TENANT_BUDGETS; enforcer fed by the ledger
               via Gateway._record, enforced pre-flight AFTER the
               cache (hits are free, never blocked); hard reject
               (BudgetExceeded -> API 402), never silent downgrade
  erasure.py   tenant erasure (ADR 0017): walks every store seam,
               per-store report, partial is reported never hidden;
               ledger is retained + anonymized (tombstone "erased"),
               never deleted; audit log is counts-only; endpoint
               behind require_promotion_key (fail closed)
  surveys.py sink  survey durability (ADR 0018): SURVEY_JSONL_PATH
               selects JsonlSurveySink; service reloads at boot;
               sink failures counted (sink_errors), never raised —
               except in purge_tenant, where they propagate
  transcripts.py  transcript email (ADR 0020): resolved-only (the
               surveys rule — RESOLVED_STATUSES is imported, never
               copied); TRANSCRIPT_TRIGGER_MODE direct|event (event
               = staged here, discharged by event_workflow off
               conversation.completed); content screened before
               render/stage, system messages filtered; send records
               hold address hash + redaction ONLY — the raw address
               lives solely in a staged job until discharge; email
               seam = log sender default, stdlib SMTP real route
               (no new dependency); sends ledger via Gateway._record
               at EMAIL_PRICES_PER_MESSAGE ($0.00); budget caps do
               NOT gate sends (ADR 0020 §8); erasure walks both
               stores (records + staging)
  guardrails/  screen.py (input, API-run), output.py (output, run
               INSIDE Gateway.chat/chat_stream — ADR 0022; streams use
               a holdback window), policy.py (per-tenant packs via
               AGENTGATE_TENANT_POLICIES; prompt_injection.* and
               SSN/card are floors no pack can turn off), detect.py
               (PII detectors shared by both sides — never fork them)
  observability.py (Langfuse, env-gated), state.py, api.py, main.py
  events.py    conversation.completed publisher seam (NullPublisher default)
  gateway/sinks.py   ledger persistence (JSONL / BigQuery, env-selected)
  rag/vertex_store.py  Vertex AI Vector Search store (env-selected)
mcp/           MCP server: handlers.py (service-layer tools, SDK-free) +
               server.py (FastMCP wiring, lazy SDK import)
infra/         Terraform for the GCP demo deployment (docs/deployment.md)
web/           index.html + app.js + style.css (no build step, no framework)
tests/         pytest suite — offline only, fakes for every external call
```

Key seam: **everything generates through the Gateway.** LangChain uses
`GatewayChatModel` (a `BaseChatModel` over `Gateway.chat`), LangGraph tools
call the RAG services, the API calls the gateway. Never call a provider SDK
from feature code.

## Invariants — do not break these

1. **Offline by default.** With zero env keys set: the full test suite
   passes, `python -m app.evals.run` exits 0, `./demo.sh` exits 0, and the
   server boots and serves the console. New integrations must be env-gated
   with a working offline fallback (mock provider / in-memory store /
   hashing embedder / no-op tracing).
2. **No network in tests.** Fake HTTP at the `httpx` layer, fake `litellm`
   via `sys.modules`, Qdrant via its `:memory:` client. If a test needs a
   key or a socket, it is written wrong.
3. **The gateway contract.** Providers implement
   `complete(messages, model, tenant) -> Completion` and
   `stream_complete(...) -> Iterator[str]` (generator returning the final
   `Completion` via `StopIteration.value`). All policy (guardrails, rate
   limit, cache, breaker, ledger) lives in `Gateway`/`router.py` — never
   inside a provider.
4. **One policy layer.** LiteLLM is transport only; its internal
   Router/fallback is deliberately unused. Same rule for any future
   transport.
5. **The eval gate is a gate.** If you change prompts, retrieval, chunking
   or the mock's grounding behaviour, run the eval; a red gate means the
   change is not done. Do not lower thresholds to make it pass — fix the
   behaviour or extend the golden set deliberately (see the
   `run-the-eval-gate` skill).
6. **Costs are estimates and labelled as such.** Prices live only in
   `ESTIMATED_PRICES_PER_1M` (`app/gateway/models.py`). Account facts
   (Groq free tier = $0, Gemini credits) are documented where encoded.
7. **Model availability is config.** Provider default models come from
   helpers (`default_gemini_model()`, `default_groq_model()`) with env
   overrides (`AGENTGATE_GEMINI_MODEL`, `AGENTGATE_GROQ_MODEL`) — never
   hardcode a model name in a route or a test when a helper exists.
8. **Never hardcode or commit an API key.** Keys come from env vars only;
   the console's ElevenLabs key is typed into the page and used
   browser-side only.

## How to run things

```bash
python -m pytest -q              # full suite (offline)
python -m app.evals.run          # eval gate — must exit 0
./demo.sh                        # scripted end-to-end demo (offline)
uvicorn app.main:app --port 8000 # server + console at http://localhost:8000
docker compose up qdrant -d      # optional local Qdrant (then set QDRANT_URL)
```

Use the project venv (`.venv/bin/python`) if the system python lacks deps.

## Coding conventions

- Plain, readable Python over clever Python; the platform core is
  deliberately hand-rolled and commented at decision points (read the
  docstrings before refactoring — several encode live-verified facts about
  provider behaviour, e.g. Anthropic's stream usage events, Groq's
  Cloudflare User-Agent requirement).
- Heavy/optional imports (langchain, langgraph, qdrant, langfuse, litellm)
  are imported lazily or guarded, so the core runs without them.
- Phase 3 dependencies (presidio-analyzer, google-cloud-*, the mcp SDK)
  live ONLY in `requirements-optional.txt`, imported lazily at their
  env-gated seams (ADR 0007). Core `requirements.txt` does not grow for
  a cloud integration; if a seam can't work that way, it stays a seam
  with fake-tested code and the dependency stays opt-in. CI installs
  core only — that is what enforces this.
- Every new provider/integration ships with offline tests in the same
  change. Route changes update `README.md`'s routing tables in the same
  change.
- Response shapes are contracts: `/rag/query`, `/agents/run`,
  `/agents/resume` and the `Completion` dataclass keep their fields; the
  console and evals depend on them.
- Per-tenant state is resolved through factories in `app/state.py`
  (`store_factory(tenant)`) — do not add module-level singletons for
  tenant data.
