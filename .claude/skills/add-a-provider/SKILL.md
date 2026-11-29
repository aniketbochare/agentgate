---
name: add-a-provider
description: Add a new LLM provider behind the AgentGate gateway interface — native HTTP/SDK class or a LiteLLM model string — including routing, the cost table, and offline tests. Use when asked to support a new model vendor or model in AgentGate.
---

# Add a provider to AgentGate

Decide first: **can LiteLLM carry it?** If the vendor is in LiteLLM's
catalog, no new class is needed — just route a model string (step 4) and
add a price row (step 3). Write a native provider class only when the
vendor has a materially different API shape (like Anthropic's Messages
API) or streaming semantics LiteLLM handles poorly.

## 1. Native provider class (only if needed)

In `app/gateway/providers.py`, subclass `BaseProvider` (or
`OpenAIProvider` for OpenAI-compatible APIs — see `XAIProvider`):

- Set `name` (lowercase, used in routes/ledger) and `KEY_ENV` (the env
  var holding the key; the provider self-declares availability).
- Implement `complete(messages, model, tenant) -> Completion` and
  `stream_complete(messages, model, tenant)` as a generator that yields
  text chunks and **returns** the final `Completion` (the gateway reads
  it from `StopIteration.value`).
- Convert every upstream failure into `ProviderError` — the router's
  fallback/breaker logic keys off it; a raw exception escaping breaks
  the chain.
- Pull usage (tokens in/out) from the response; compute cost with
  `price_for(provider, model, tokens_in, tokens_out)` from
  `app/gateway/models.py`. Never invent a price inline.
- Register the class in `build_providers()`: construct it only when its
  key env var is set, so offline behaviour is unchanged.

## 2. Model default via a helper

If routes will reference the model, add a `default_<vendor>_model()`
helper next to `default_gemini_model()` / `default_groq_model()` with an
`AGENTGATE_<VENDOR>_MODEL` env override, and document *why* that default
(model availability is per-account; note any live verification). Export
the helper from `app/gateway/__init__.py`.

## 3. Cost table

Add rows to `ESTIMATED_PRICES_PER_1M` in `app/gateway/models.py`:
`(provider_name, model_name) -> (input_usd_per_1m, output_usd_per_1m)`.
Prices are estimates for the ledger and labelled as such; use the
vendor's published list price. Free-tier/account-credit situations get a
comment explaining the account fact (see the Groq rows).

## 4. Routing

In `Gateway._install_live_routes()` (`app/gateway/router.py`):

- Add the provider to the default chain only if it should serve general
  traffic, in cost order (free → credit-backed → premium), and/or add a
  pinned demo tenant (`<vendor>-live`) or a LiteLLM-string route.
- Always end chains with `("mock", "mock-1")` — the offline safety net.
- LiteLLM strings look like `"<vendor>/<model>"`; for Groq remember the
  Cloudflare User-Agent is already handled by `LiteLLMProvider`.

## 5. Tests (offline, same change)

- Fake the transport: monkeypatch `httpx` (native) or inject a fake
  `litellm` module into `sys.modules` (see `tests/test_litellm_provider.py`
  for the pattern; note `build_providers()` tolerates a spec-less fake).
- Cover: dispatch (right model string reaches the transport), usage/cost
  landing in the ledger, upstream exception → `ProviderError` → router
  falls back to the next chain entry, breaker opens at threshold,
  streaming chunks + final Completion.
- If routes changed, assert the new route table in a test.

## 6. Docs + verification

- Update `README.md`: providers table row, routing examples, and
  `.env.example` with the new key var.
- Run the full bar: `python -m pytest -q`, `python -m app.evals.run`
  (exit 0), `./demo.sh` (exit 0) — all with **no keys set**, then state
  explicitly which live path still needs verification with a real key.
