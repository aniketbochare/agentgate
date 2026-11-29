# 0013 — The LangChain ecosystem: LangSmith as observatory, never as gate

**Status:** Accepted (2026-11-29)

## Context

LangChain's ecosystem is the industry's default toolkit for this
class of platform, and the repo already used two pieces of it where
they genuinely fit: LangChain (LCEL) composing the RAG path, and
LangGraph running the agent. Three questions remained: LangSmith
(the hosted tracing/evals platform), deeper LangGraph persistence,
and deeper LangChain in ingestion/retrieval. Each got a different
answer, because "use the ecosystem" is not a decision — deciding
*where each piece earns its place* is.

## Decision

**LangSmith: yes, as the hosted LLM observatory — env-gated,
per-tenant, and never a dependency.**

- With `LANGSMITH_API_KEY` set (secrets seam), LangChain RAG chains
  and LangGraph runs carry a `LangChainTracer` bound to a per-tenant
  project (`agentgate-<tenant>`), attached through the same
  `langchain_config()` that already carried the Langfuse callback —
  both may ride one run.
- The eval harness can **export** its golden set to a LangSmith
  dataset, and run a hosted experiment whose evaluators wrap the
  harness's own scoring functions (`app/evals/langsmith_export.py`).
- **The hard rule:** the local harness remains the CI gate.
  LangSmith is never imported by the gate, CI, or a request path
  decision. With no key, behaviour is byte-identical to before. The
  reason is structural, not sentimental: a release gate that depends
  on a hosted SaaS's availability, pricing tier and data policies is
  not a gate you own. An observatory you can lose is fine; a gate
  you can lose is not.
- The trade is stated wherever LangSmith is mentioned: it is a
  hosted service, so enabling it sends run data (prompts, inputs,
  outputs) off the box (SECURITY.md). Langfuse remains the
  self-hosted alternative behind the same callback seam, and
  OTel/LGTM (ADR 0012) remains the system-level plane. Three layers,
  three different things seen: LangSmith/Langfuse see *LLM runs*;
  Prometheus/Loki/Tempo see *the system*; the ledger sees *the
  money*. They coexist because they do not substitute for each
  other.

**LangGraph: checkpointing becomes a selection, not a constant.**
`LANGGRAPH_CHECKPOINTER=sqlite` (optional extra) persists thread
state — including a paused human handoff — across restarts on one
box; memory stays the default; Postgres is the documented
multi-replica step. The selection fails soft to memory with a logged
reason. For debugging, `langgraph.json` + `app/agents/studio.py`
expose the real compiled graph to LangGraph Studio via the CLI —
with the boundary stated in the module: Studio is a viewer over the
production graph that needs the LangGraph CLI/platform; it is not
bundled, and the API remains the supported run path.

**LangChain in the RAG layer: the splitter yes, the retriever
composition no — on evidence.**

- KB chunking now prefers `RecursiveCharacterTextSplitter`
  (langchain-text-splitters, optional) — the ecosystem standard,
  separator-aware — with the repo's hand-rolled splitter as the
  fallback for the core install, which carries no LangChain at all
  (ADR 0007). The chunking *contract* is what tests pin.
- Loaders: ingestion here is API-payload-based (articles arrive as
  text through `POST /rag/articles`), so file loaders would be
  decoration; the sample-corpus path reads its own directory.
  Skipped, deliberately.
- Retriever composition (multi-query, contextual compression): not
  adopted. The eval gate localizes the retrieval weakness precisely
  — context precision 0.552, attributable to the hashing embedder's
  semantics, not to query formulation. Multi-query would multiply
  gateway calls (and cost) per question to fix a problem the
  measurements say lives in the embeddings. If a real embedder
  lands and precision still lags, this decision is revisited with
  new measurements — that is what the gate is for.

**The gateway core stays framework-free.** None of this changes the
Phase 1 decision: routing, breakers, ledger and policy are plain
Python, because they are the differentiator and must stay readable.
LangChain composes *around* the gateway (chains call it through
`GatewayChatModel`); it does not absorb it.

## Consequences

- The ecosystem story is now complete and arguable piece by piece:
  LangChain composes RAG, LangGraph runs agents, LangSmith observes
  LLM runs and hosts the eval dataset, Langfuse is the self-hosted
  tracing alternative, and each adoption — and each refusal — has a
  reason recorded here rather than a logo on a slide.
- Two new optional extras (langchain-text-splitters,
  langgraph-checkpoint-sqlite) plus langsmith declared directly;
  the core install is unchanged, and every new path degrades to the
  previous behaviour without its package or its key.

## Amendment: Braintrust, the eval-experiment dialect

LangSmith covers the LangChain ecosystem's dialect of evals (datasets tied to
traces). AI-native product teams increasingly speak a different dialect:
**eval experiments** — a run is a named experiment, each case an event with
input/output/expected and a score map. Braintrust is that dialect's reference
tool, so AgentGate exports to it too, behind the same seam discipline:

- `app/evals/braintrust_export.py` uploads one experiment per eval run:
  per-case scores (faithfulness, answer relevance, context precision, judge)
  with the question, the system's answer and the expected keywords.
- Triggered only by an explicit flag — `python -m app.evals.run --export
  braintrust`, or the standalone module. Never automatic, never in CI. The
  export runs *after* the gate verdict is computed and cannot change it.
- **Plain REST via httpx, no SDK.** The export needs three calls (project
  lookup/create, experiment create, event insert). The Braintrust SDK's
  `Eval` framework wants to own the run loop — and the run loop belongs to
  the local harness by this ADR's central rule. httpx is already a core
  dependency, so the export costs no new package. (Rejected: adding the
  `braintrust` SDK to requirements-optional.txt for three HTTP calls.)
- `BRAINTRUST_API_KEY` via the secrets seam; the key travels only in the
  `Authorization` header, never in a URL, never logged.
- Braintrust, like LangSmith, is a **hosted SaaS**: with a key configured,
  eval data (questions, answers, scores) leaves the box on an explicit
  export. SECURITY.md states it for both.

The eval story, in three dialects: the **local gate** decides (CI),
**LangSmith** observes in the LangChain ecosystem's dialect, **Braintrust**
tracks experiments in the AI-native product-company dialect — all three read
the same golden set and the same `app.evals.scoring` scorers, so the numbers
are comparable across all three by construction.
