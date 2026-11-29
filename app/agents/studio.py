"""LangGraph Studio / `langgraph dev` entrypoint (Chapter 5).

Exposes the agent's compiled graph as `graph` so the LangGraph CLI
can serve it for visual debugging:

    pip install -r requirements-optional.txt   # langgraph-cli
    langgraph dev                              # reads langgraph.json

What is real and what is not, stated plainly (ADR 0013): the graph
itself — nodes, edges, interrupt-based handoff, checkpointer — is
the production code path from app/agents/graph.py, unchanged. Studio
is a *viewer/debugger over that graph*: it needs the LangGraph CLI
(the `langgraph dev` server) or the hosted LangGraph Platform, and
neither is bundled with or required by this repo. The API's own
/agent endpoints remain the supported way to run the agent here;
Studio is for stepping through state transitions visually during
development.
"""
from __future__ import annotations

from ..state import build_state


def _build_graph():
    state = build_state()
    if state.agent_graph is None:
        raise RuntimeError(
            "the LangGraph runtime is not available in this environment "
            "(langgraph is an optional extra) — Studio has no graph to serve"
        )
    return state.agent_graph.graph


graph = _build_graph()
