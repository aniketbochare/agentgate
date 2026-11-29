# 0003 — LangGraph for agent handoffs

**Status:** Accepted (Phase 2, 2026-11-29)

## Context

The agent runtime has one behaviour that is easy to fake and hard to do
properly: the human handoff. When a task needs a person — the angry
customer the bot must not handle — the run has to *pause*, hold its state
for as long as the human takes, and resume exactly where it stopped with
the human's decision as input.

The Phase 1 hand-rolled runtime (`app/agents/runtime.py`) implements the
agent loop honestly, but its handoff is a status flag, not a pause: there
is no checkpointed state machine to suspend and resume. Bolting one on
would mean re-implementing durable execution — a solved problem we don't
need to solve again to demonstrate the platform.

## Decision

Re-implement the runtime as a LangGraph `StateGraph`
(`app/agents/graph.py`):

```
START -> plan -> (route) -> execute -> finalize -> END
                         +-> handoff -> finalize -> END
```

The handoff node calls LangGraph's `interrupt()`; the graph pauses with
its state checkpointed under a `thread_id`, and
`POST /agents/resume {thread_id, approved}` delivers the human decision
via `Command(resume=...)`. The planner policy is reused verbatim from the
hand-rolled runtime — what changed is the machinery, not the decisions.
The hand-rolled runtime stays in the tree as the reference implementation
and the zero-framework fallback.

```mermaid
stateDiagram-v2
    [*] --> plan
    plan --> execute: tools suffice
    plan --> handoff: human required
    execute --> finalize
    handoff --> paused: interrupt() — state checkpointed under thread_id
    paused --> handoff: POST /agents/resume · Command(resume = decision)
    handoff --> finalize: decision applied
    finalize --> [*]
```

The `paused` state is the whole point: it is a real, checkpointed stop —
not a status flag the caller polls — and resume re-enters the handoff node
with the human's decision as its return value.

## Consequences

- Pause/resume is real: a handoff survives in checkpointed state, and the
  console's Approve / Decline buttons act on an actually-paused graph.
- The checkpointer is in-memory, so paused agents do not survive a
  process restart. The Postgres/Redis checkpointer is a construction swap
  at one seam — the same trade-off shape as the limiter and cache
  (ADR 0001) — and is the first change a production deployment makes here.
- One framework dependency, at one seam. LangGraph tools call the same
  RAG services and the same gateway, so agent traffic keeps per-tenant
  routing, cost accounting and guardrails (ADR 0001 holds).
- Both runtimes are covered by offline tests, including an
  interrupt-and-resume test, so the hand-rolled reference can't silently
  drift from the graph's behaviour.
