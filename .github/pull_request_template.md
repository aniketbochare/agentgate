## What and why

<!-- What does this change do, and what problem does it solve? Link the
issue if there is one. -->

## Changes

<!-- The notable changes, in review order. -->

## Checklist

- [ ] `make test`, `make eval`, and `make demo` all pass locally (offline, no keys set)
- [ ] New provider/integration ships with offline tests in this change — no network in tests
- [ ] Route changes update the routing tables in `README.md`
- [ ] No API keys, tokens, or `.env` files committed
- [ ] Eval thresholds in `app/evals/thresholds.json` unchanged (or the change is deliberate and explained above)
- [ ] Response shapes preserved (`/rag/query`, `/agents/run`, `/agents/resume`, `Completion`) — or the break is called out above
- [ ] Significant design decision? An ADR was added to `docs/adr/`
- [ ] `CHANGELOG.md` updated under Unreleased
