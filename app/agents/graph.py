"""LangGraph agent runtime — the Phase 2 successor to `runtime.py`.

Same contract, real machinery:

    run(tenant, task) -> {status, answer, trace, thread_id}
    resume(thread_id, approved) -> same shape, after a human decision

Graph shape:

    START -> plan -> (route) -> execute -> finalize -> END
                           +-> handoff -> finalize -> END

- `plan` reuses the deterministic planner from the hand-rolled runtime
  (the policy is deliberately unchanged — what Phase 2 replaces is the
  *runtime*, and being able to say exactly that is the interview point).
- `execute` runs the planned tool calls and records the trace.
- `handoff` calls LangGraph's `interrupt()`: the graph genuinely pauses,
  its state is checkpointed under the caller's `thread_id`, and nothing
  else runs until `resume()` supplies a human decision via
  `Command(resume=...)`. That is the production human-in-the-loop pattern
  (approval queues, agent supervision consoles) rather than a status
  string the caller is trusted to honour.

The checkpointer is selectable (Chapter 5): LangGraph's in-memory
saver by default — right for a demo and for tests — or a SQLite saver
(`LANGGRAPH_CHECKPOINTER=sqlite`, optional extra) so paused agents
survive process restarts on one box; a multi-replica deployment swaps
in the Postgres checkpointer, with no graph changes either way.
`build_checkpointer` below is the whole selection seam.

This module imports langgraph at top level on purpose: `app.state`
imports it inside a try/except ImportError and falls back to the
hand-rolled runtime when LangGraph is not installed.
"""
from __future__ import annotations

import os
import uuid
from typing import TypedDict

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from ..observability import langchain_config, log_event
from ..rag import RagService
from .runtime import AgentRuntime
from .tools import build_tools


def build_checkpointer(env: dict | None = None):
    """The checkpoint backend for agent threads.

    - default / `memory`: MemorySaver — thread state in-process.
    - `sqlite`: SqliteSaver on a local file (LANGGRAPH_CHECKPOINT_PATH,
      default data/langgraph-checkpoints.sqlite) — thread state that
      survives restarts, including a paused human handoff. Needs the
      langgraph-checkpoint-sqlite optional extra; without it, the
      selection fails soft to memory and logs why, because an agent
      runtime that refuses to start over a checkpoint store is worse
      than one that says its threads are ephemeral today.
    """
    env = os.environ if env is None else env
    kind = (env.get("LANGGRAPH_CHECKPOINTER") or "memory").strip().lower()
    if kind == "sqlite":
        try:
            import sqlite3
            from pathlib import Path

            from langgraph.checkpoint.sqlite import SqliteSaver

            path = (env.get("LANGGRAPH_CHECKPOINT_PATH") or "data/langgraph-checkpoints.sqlite").strip()
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            return SqliteSaver(sqlite3.connect(path, check_same_thread=False))
        except ImportError:
            log_event(
                "langgraph_checkpointer_fallback",
                level="warning",
                detail="LANGGRAPH_CHECKPOINTER=sqlite but langgraph-checkpoint-sqlite is not "
                "installed; falling back to the in-memory checkpointer (threads will not "
                "survive a restart). Install the optional extras to enable it.",
            )
    return MemorySaver()


class GraphResumeError(RuntimeError):
    """Raised when resume() names a thread with no paused handoff."""


class ThreadTenantMismatch(RuntimeError):
    """Raised when a caller acts on a thread owned by another tenant
    (ADR 0015). Kept distinct from GraphResumeError so the API layer
    can answer 404 — the non-disclosure response — instead of the
    409 a genuinely unpaused thread gets: a caller from tenant B
    must not be able to distinguish "tenant A's thread exists and is
    paused" from "no such thread"."""


class AgentState(TypedDict, total=False):
    task: str
    tenant: str
    plan: list  # list of [tool_name, arguments] pairs from the planner
    trace: list  # list of {step, tool, arguments, result} dicts
    findings: list
    status: str
    answer: str
    handoff_reason: str
    handoff_approved: bool


class GraphAgentRunner:
    def __init__(self, rag: RagService, max_steps: int = 5, checkpointer=None):
        self.rag = rag
        self.max_steps = max_steps
        # Thread ownership (ADR 0015): thread_id -> tenant that
        # started the run. The checkpointed graph state also carries
        # the tenant (AgentState.tenant) and resume() prefers that —
        # it survives a restart on the SQLite checkpointer, where
        # this in-memory map does not.
        self._thread_tenants: dict[str, str] = {}
        # The planner is policy, not runtime: reuse it verbatim so the
        # two runtimes can be compared step for step.
        self._planner = AgentRuntime({}, max_steps=max_steps)

        builder = StateGraph(AgentState)
        builder.add_node("plan", self._plan_node)
        builder.add_node("execute", self._execute_node)
        builder.add_node("handoff", self._handoff_node)
        builder.add_node("finalize", self._finalize_node)
        builder.add_edge(START, "plan")
        builder.add_conditional_edges(
            "plan", self._route_after_plan, {"execute": "execute", "handoff": "handoff"}
        )
        builder.add_edge("execute", "finalize")
        builder.add_edge("handoff", "finalize")
        builder.add_edge("finalize", END)
        self.graph = builder.compile(checkpointer=checkpointer if checkpointer is not None else build_checkpointer())

    # -- nodes ---------------------------------------------------------------
    def _plan_node(self, state: AgentState) -> dict:
        plan = self._planner._plan(state["task"])[: self.max_steps]
        return {"plan": [[name, args] for name, args in plan], "trace": [], "findings": []}

    def _route_after_plan(self, state: AgentState) -> str:
        if any(name == "human_handoff" for name, _args in state["plan"]):
            return "handoff"
        return "execute"

    def _execute_node(self, state: AgentState) -> dict:
        tools = build_tools(self.rag, state["tenant"])
        trace: list[dict] = []
        findings: list[str] = []
        for i, (tool_name, args) in enumerate(state["plan"], start=1):
            tool = tools.get(tool_name)
            result = tool(args) if tool is not None else {"error": f"unknown tool '{tool_name}'"}
            trace.append({"step": i, "tool": tool_name, "arguments": args, "result": result})
            if "answer" in result:
                findings.append(str(result["answer"]))
            elif "result" in result:
                findings.append(f"{args.get('expression', '')} = {result['result']}")
            elif "utc" in result:
                findings.append(f"Current UTC time: {result['utc']}")
        return {"trace": trace, "findings": findings}

    def _handoff_node(self, state: AgentState) -> dict:
        args = next(a for n, a in state["plan"] if n == "human_handoff")
        reason = str(args.get("reason", "human approval required"))
        # The pause. Execution stops here; the checkpointer persists the
        # state under the thread id, and this node re-runs from the top
        # when resume() supplies the decision — so nothing before the
        # interrupt may have side effects. (Ours doesn't: it only reads.)
        decision = interrupt(
            {
                "type": "human_handoff",
                "reason": reason,
                "task": state["task"],
                "tenant": state["tenant"],
            }
        )
        approved = bool(decision.get("approved")) if isinstance(decision, dict) else bool(decision)
        trace = [
            {
                "step": 1,
                "tool": "human_handoff",
                "arguments": args,
                "result": {"handoff": True, "reason": reason, "approved": approved},
            }
        ]
        return {"trace": trace, "handoff_reason": reason, "handoff_approved": approved}

    def _finalize_node(self, state: AgentState) -> dict:
        if "handoff_approved" in state:
            reason = state.get("handoff_reason", "")
            if state["handoff_approved"]:
                answer = (
                    f"This task was escalated to a human and approved for human handling. "
                    f"Reason: {reason}"
                )
            else:
                answer = (
                    f"This task was escalated to a human, who declined to proceed. "
                    f"Reason: {reason}"
                )
            return {"status": "completed", "answer": answer}
        findings = state.get("findings", [])
        answer = " ".join(findings) if findings else "Task completed with no findings."
        return {"status": "completed", "answer": answer}

    # -- public API ------------------------------------------------------------
    def _config(self, thread_id: str, trace_id: str | None, tenant: str | None = None) -> dict:
        config = langchain_config(trace_id, tenant)
        config["configurable"] = {"thread_id": thread_id}
        return config

    def thread_tenant(self, thread_id: str) -> str | None:
        """The tenant that owns a thread, when known: the
        checkpointed state first (authoritative, restart-proof),
        then this process's run registry. None when the thread is
        unknown to both — the caller decides what that means (the
        API layer treats an unknown thread as not-found anyway)."""
        snapshot = self.graph.get_state(self._config(thread_id, None))
        if snapshot and snapshot.values:
            tenant = snapshot.values.get("tenant")
            if tenant:
                return str(tenant)
        return self._thread_tenants.get(thread_id)

    def run(
        self,
        tenant: str,
        task: str,
        *,
        thread_id: str | None = None,
        trace_id: str | None = None,
    ) -> dict:
        thread_id = thread_id or uuid.uuid4().hex
        owner = self.thread_tenant(thread_id)
        if owner is not None and owner != tenant:
            # Thread-id squatting: a caller-supplied thread_id that
            # already belongs to another tenant is refused before
            # any state is touched — otherwise the invoke below
            # would write tenant B's task into tenant A's checkpoint.
            raise ThreadTenantMismatch(f"thread '{thread_id}' belongs to another tenant")
        self._thread_tenants[thread_id] = tenant
        result = self.graph.invoke({"task": task, "tenant": tenant}, self._config(thread_id, trace_id, tenant))
        return self._to_response(result, thread_id)

    def resume(
        self, thread_id: str, approved: bool, *, tenant: str | None = None, trace_id: str | None = None
    ) -> dict:
        if tenant is not None:
            owner = self.thread_tenant(thread_id)
            if owner is not None and owner != tenant:
                raise ThreadTenantMismatch(f"thread '{thread_id}' belongs to another tenant")
        snapshot = self.graph.get_state(self._config(thread_id, trace_id))
        if not snapshot or not snapshot.next:
            raise GraphResumeError(f"no paused agent run for thread_id '{thread_id}'")
        result = self.graph.invoke(
            Command(resume={"approved": approved}), self._config(thread_id, trace_id)
        )
        return self._to_response(result, thread_id)

    # -- erasure (ADR 0017) ----------------------------------------------------
    def threads_for_tenant(self, tenant: str) -> list[str]:
        """Thread ids owned by `tenant`, from the run registry.
        (Threads restored from a checkpointer after a restart whose
        runs this process did not see are found by the ownership
        check in `thread_tenant`; the registry is the enumerable
        set this process knows — the erasure report states counts,
        and a restart-erasure pass over the checkpoint store is
        the documented production completion.)"""
        return [tid for tid, owner in self._thread_tenants.items() if owner == tenant]

    def purge_tenant(self, tenant: str) -> dict:
        """Delete every thread the tenant owns (tenant erasure):
        the checkpoint (via the saver's delete_thread when it
        offers one) and the run-registry entry. Returns counts,
        including how many checkpoints the saver could not delete
        — reported, never hidden."""
        deleted = 0
        undeletable = 0
        saver = getattr(self.graph, "checkpointer", None)
        delete_thread = getattr(saver, "delete_thread", None)
        for thread_id in self.threads_for_tenant(tenant):
            if delete_thread is not None:
                try:
                    delete_thread(thread_id)
                    deleted += 1
                except Exception:
                    undeletable += 1
            else:
                undeletable += 1
            self._thread_tenants.pop(thread_id, None)
        return {
            "threads_removed": deleted + undeletable,
            "checkpoints_deleted": deleted,
            "checkpoints_undeletable": undeletable,
        }

    # -- shaping ---------------------------------------------------------------
    def _to_response(self, result: dict, thread_id: str) -> dict:
        interrupts = result.get("__interrupt__") or []
        if interrupts:
            payload = interrupts[0].value or {}
            reason = str(payload.get("reason", "human approval required"))
            trace = list(result.get("trace", []))
            trace.append(
                {
                    "step": len(trace) + 1,
                    "tool": "human_handoff",
                    "arguments": {"reason": reason},
                    "result": {"handoff": True, "reason": reason, "pending": True},
                }
            )
            return {
                "status": "needs_human",
                "answer": (
                    f"This task needs a human. Reason: {reason} "
                    f"(paused — resume with thread_id '{thread_id}')"
                ),
                "trace": trace,
                "thread_id": thread_id,
            }
        return {
            "status": result.get("status", "completed"),
            "answer": result.get("answer", ""),
            "trace": result.get("trace", []),
            "thread_id": thread_id,
        }
