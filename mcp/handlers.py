"""Tool handlers for the AgentGate MCP server.

These functions are the server: they call the platform's service layer
in-process (state -> guardrails -> gateway / RAG service / per-tenant
store), exactly the objects the HTTP API calls — no HTTP hop, no second
implementation of any behaviour. `server.py` is only the MCP protocol
wiring around them, which is why this module imports nothing from the
`mcp` SDK and is unit-testable without it installed.

State is a lazily built singleton (the MCP host starts one server
process per client), and every handler accepts `state=` so tests inject
a fresh one.
"""
from __future__ import annotations

import sys
from pathlib import Path

# Allow running from the mcp/ directory (python mcp/server.py) where the
# repo root is not on sys.path.
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.api import _slugify  # the API's article-id logic, reused verbatim
from app.gateway import Message, ProviderError
from app.state import build_state

_state = None


def get_state():
    global _state
    if _state is None:
        _state = build_state()
    return _state


def _resolve(state):
    return state if state is not None else get_state()


def gateway_chat(tenant: str, message: str, state=None) -> dict:
    """One routed chat turn for a tenant: guardrail screen first (the
    same order as POST /gateway/chat), then the gateway. Returns the
    completion plus the provider/model/cost that served it."""
    st = _resolve(state)
    screened = st.guardrails.screen([Message(role="user", content=message)])
    if screened.blocked:
        return {"error": "guardrail_blocked", "rule": screened.blocking_rule}
    try:
        completion = st.gateway.chat(tenant, screened.messages)
    except ProviderError as exc:
        return {"error": "provider_error", "detail": str(exc)}
    return {
        "text": completion.text,
        "provider": completion.provider,
        "model": completion.model,
        "tokens_in": completion.tokens_in,
        "tokens_out": completion.tokens_out,
        "cost_usd": completion.cost_usd,
        "latency_ms": completion.latency_ms,
        "guardrail_redactions": screened.redaction_rules,
    }


def rag_query(tenant: str, question: str, state=None) -> dict:
    """Grounded answer from the tenant's knowledge base, with sources —
    the same service (and response shape) as POST /rag/query."""
    st = _resolve(state)
    service = st.rag_chain if st.rag_chain is not None else st.rag
    return service.query(tenant, question)


def kb_add_article(tenant: str, title: str, text: str, state=None) -> dict:
    """Ingest one article into the tenant's own vector store, through
    the same chunk + embed path as POST /rag/articles."""
    st = _resolve(state)
    if not text.strip():
        return {"error": "empty_article_text"}
    registry = st.kb_articles.setdefault(tenant, [])
    base = f"kb-{_slugify(title)}"
    doc_id = base
    suffix = 2
    while any(a["id"] == doc_id for a in registry):
        doc_id = f"{base}-{suffix}"
        suffix += 1
    chunks = st.store_factory(tenant).ingest(doc_id, title, text)
    entry = {"id": doc_id, "title": title, "chunks": chunks}
    registry.append(entry)
    return {**entry, "tenant": tenant}


def kb_list_articles(tenant: str, state=None) -> dict:
    """The tenant's injected articles: id, title, chunk count."""
    st = _resolve(state)
    return {"tenant": tenant, "articles": list(st.kb_articles.get(tenant, []))}


# The tool registry server.py exposes; kept here so tests can assert the
# surface without the SDK.
TOOLS = {
    "gateway_chat": gateway_chat,
    "rag_query": rag_query,
    "kb_add_article": kb_add_article,
    "kb_list_articles": kb_list_articles,
}
