# Contributing to AgentGate

AgentGate is a multi-tenant GenAI bot platform that must demo and test
**fully offline**. Most of the rules below exist to protect that one
property. If you're an AI coding assistant, read `CLAUDE.md` too — it has
the architecture map; this file is the human-facing version of the same
contract.

## Dev setup

```bash
make setup        # creates .venv and installs requirements.txt
make run          # server + console at http://localhost:8000
```

No API keys are needed for any of this. Keys only activate live
providers; see `.env.example`. Optional local Qdrant:
`make docker-up`, then `export QDRANT_URL=http://localhost:6333`.

## Make targets

| Target | What it does |
|---|---|
| `make setup` | Create `.venv`, install dependencies |
| `make run` | Run the FastAPI server on port 8000 |
| `make demo` | Scripted end-to-end demo (offline) — must exit 0 |
| `make test` | Full pytest suite (offline) |
| `make eval` | Eval gate — must exit 0 |
| `make lint` | Not yet configured (see below) |
| `make docker-up` / `make docker-down` | Start/stop the compose stack (app + Qdrant) |

## Test and eval expectations

- **No network in tests.** Fake HTTP at the `httpx` layer, fake `litellm`
  via `sys.modules`, run Qdrant through its `:memory:` client. A test
  that needs a key or a socket is written wrong.
- **Every new provider or integration ships with offline tests in the
  same change.**
- **The eval gate is a gate.** If you change prompts, retrieval,
  chunking, or the mock's grounding behaviour, run `make eval`. A red
  gate means the change is not done. Do not lower the thresholds in
  `app/evals/thresholds.json` to make it pass — fix the behaviour, or
  extend the golden set deliberately and say why in the PR.
- CI (`.github/workflows/ci.yml`) runs tests + eval gate on every push
  and PR. Both must be green locally before you push.

## The invariants (do not break these)

1. **Offline by default.** With zero env keys set: the test suite passes,
   the eval gate exits 0, `./demo.sh` exits 0, and the server boots and
   serves the console. New integrations are env-gated with a working
   offline fallback (mock provider / in-memory store / hashing embedder /
   no-op tracing).
2. **Everything generates through the Gateway.** LangChain uses
   `GatewayChatModel`, LangGraph tools call the RAG services, the API
   calls the gateway. Never call a provider SDK from feature code.
3. **One policy layer.** Guardrails, rate limiting, cache, circuit
   breakers and the cost ledger live in `Gateway`/`router.py` — never
   inside a provider. LiteLLM is transport only; its internal Router
   stays unused (ADR 0002).
4. **Costs are estimates and labelled as such.** Prices live only in
   `ESTIMATED_PRICES_PER_1M` (`app/gateway/models.py`).
5. **Model availability is config.** Use the `default_*_model()` helpers
   and env overrides (`AGENTGATE_GEMINI_MODEL`, `AGENTGATE_GROQ_MODEL`);
   never hardcode a model name in a route or a test when a helper exists.
6. **Never commit an API key.** Keys come from env vars only. The
   console's ElevenLabs key is typed into the page and used browser-side
   only.
7. **Response shapes are contracts.** `/rag/query`, `/agents/run`,
   `/agents/resume` and the `Completion` dataclass keep their fields; the
   console and evals depend on them.
8. **Per-tenant state goes through the factories in `app/state.py`.**
   No module-level singletons for tenant data.

The reasoning behind the big ones lives in `docs/adr/`.

## Pull request checklist

- [ ] `make test`, `make eval`, and `make demo` all pass locally
- [ ] New provider/integration has offline tests in the same change
- [ ] Route changes update the routing tables in `README.md`
- [ ] No keys, tokens, or `.env` files committed
- [ ] Thresholds in `app/evals/thresholds.json` unchanged (or the change
      is deliberate and explained above)
- [ ] Significant design decisions get an ADR in `docs/adr/`
- [ ] `CHANGELOG.md` updated under Unreleased

## Lint

`ruff` is not configured yet — `make lint` says so rather than pretending.
When it lands, it lands with a config in the same change and this section
gets rewritten.
