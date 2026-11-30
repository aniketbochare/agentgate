# Diagrams

Every diagram in the design document, rendered from text sources that live beside the images in [`docs/diagrams/`](diagrams/) — so each figure can be reviewed, diffed, and regenerated like code. Mermaid sources (`.mmd`) render natively on GitHub; Graphviz sources (`.dot`) render with `dot -Tsvg`; the cost chart is computed by [`cost_chart.py`](diagrams/cost_chart.py) from the same assumptions as the design document's scale math, so the picture and the numbers cannot drift apart.

For the guided live version of this material, see [**Watch it work — the three-act demo**](demo.md).

---

## 1. System context and trust boundaries

![System context and trust boundaries](diagrams/01_context.png)

Five trust zones, from the public internet to the tenant data stores. **What it proves:** the security story is drawn, not asserted — every external actor sits outside a named boundary, and the console is shown honestly inside the untrusted zone (it sends no credentials).

## 2. Container view

![Container view](diagrams/02_container.png)

The deployable pieces — API, gateway, prompt library, RAG, agent runtime, eval harness, stores — and what talks to what. **What it proves:** the platform is one coherent system with a single policy layer, not a pile of scripts.

## 3. Chat request sequence

![Chat request sequence](diagrams/03_chat_seq.png)

One chat request end to end: tenant enforcement, prompt resolution, guardrail screen, rate limit, cache, ladder hop, ledger write. **What it proves:** policy runs *before* generation, in a fixed order, every time — there is no side door around screening, pricing, or the record.

## 4. Human-handoff sequence

![Human-handoff sequence](diagrams/04_hitl_seq.png)

The agent hits a handoff trigger, executes LangGraph `interrupt()`, checkpoints under a `thread_id`, and resumes only when a human decision arrives via `POST /agents/resume`. **What it proves:** the handoff is a genuine checkpointed pause in a state machine, not a status flag.

## 5. Agent state machine

![Agent state machine](diagrams/05_agent_state.png)

Plan → Execute → Finalize, with the Handoff → Paused branch. **What it proves:** agent behavior is a designed state machine with an explicit human gate — including the honest note that paused threads do not yet expire (issue L-4 in the design document, §4.18).

## 6. Circuit-breaker states

![Circuit-breaker states](diagrams/06_breaker_state.png)

Closed → Open after 3 consecutive failures → Half-Open after a 30 s cooldown → Closed on a successful probe. **What it proves:** resilience is policy with numbers, executed in the open — a dead provider is skipped and the failure stays on the record.

## 7. Event outbox sequence

![Event outbox sequence](diagrams/07_outbox_seq.png)

Events are inserted into a SQLite outbox in the request path (id = trace id), then relayed to Kafka with bounded retries and a dead-letter topic. **What it proves:** a dead broker cannot fail the chat, and delivery is at-least-once with an idempotent consumer — the ledger, not the stream, remains the record.

## 8. Model release pipeline

![Model release pipeline](diagrams/08_release.png)

Fine-tune → eval gate → deterministic canary → promotion or rollback. **What it proves:** model changes earn their traffic through the same gate as code changes; nothing is promoted on vibes.

## 9. Tenant erasure flow

![Tenant erasure flow](diagrams/09_erasure.png)

`POST /admin/tenants/{tenant}/erase` — admin-only, fail-closed — walks every store seam and purges per tenant, with the ledger retained as anonymized tombstones. **What it proves:** erasure is a designed operation with an audit trail, not a manual cleanup.

## 10. Data model

![Data model](diagrams/10_er.png)

The entities: prompts keyed by (tenant, name), append-only ledger entries, per-tenant knowledge stores, checkpointed agent threads, eval cases. **What it proves:** the tenant is a scope that keys everything — isolation is visible in the schema itself, not bolted on as a filter.

## 11. Deployment view

![Deployment view](diagrams/11_deploy.png)

The scale-to-zero GCP shape: Cloud Run, Qdrant, BigQuery ledger sink, Pub/Sub / Kafka eventing, Terraform throughout. **What it proves:** the production path is designed and scripted — and the one component that bills for merely existing (a Vertex AI Vector Search endpoint) is deliberately excluded from automation.

## 12. Cost chart — monthly spend by route

![Cost chart](diagrams/12_cost.png)

Modelled monthly model spend at 47M conversations/month, computed by [`cost_chart.py`](diagrams/cost_chart.py) from the prices in `app/gateway/models.py`. **What it proves:** routing is the cost policy. All-Claude ≈ **$691K/month**; all-Gemini ≈ $278K; the cost ladder at paid open-weight rates ≈ **$175K/month (−75%)** — the planning number. The ≈$125K figure sometimes quoted for the ladder assumes the 70% open-weight rung rides a free tier; no free tier is sized for 338B tokens a month, so $125K is an optimistic bound, not the plan.
