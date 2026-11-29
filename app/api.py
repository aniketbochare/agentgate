"""HTTP layer. Deliberately thin: all behaviour lives in the subsystem
classes, which is what makes them unit-testable without a server.

The chat endpoints are where the cross-cutting concerns meet, in the
order a request meets them:

    trace id (middleware) -> guardrail screen -> rate limit -> cache ->
    circuit breaker -> provider (router, inside the gateway)
"""
from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from .agents import AgentRuntime, build_tools
from .gateway import Message, ProviderError, make_cache_key, retry_after_header
from .observability import new_trace_id
from .prompts import PromptNotFound

router = APIRouter()


def state(request: Request):
    return request.app.state.agentgate


def trace_id_of(request: Request) -> str:
    """The middleware stamps request.state.trace_id; fall back to a fresh
    id so endpoints still work when mounted without the middleware."""
    return getattr(request.state, "trace_id", None) or new_trace_id()


# --------------------------------------------------------------------------
# Gateway
# --------------------------------------------------------------------------
class ChatMessage(BaseModel):
    role: str = "user"
    content: str


class ChatRequest(BaseModel):
    tenant: str = "default"
    user_message: str | None = None
    messages: list[ChatMessage] | None = None
    prompt_name: str | None = None
    prompt_variables: dict[str, str] = Field(default_factory=dict)
    bucket_key: str | None = None
    cache: bool = True  # `cache: false` bypasses the response cache read


def _resolve_messages(st, req: ChatRequest) -> tuple[list[Message], int | None, bool]:
    """Prompt-library resolution + message assembly, shared by the plain
    and streaming chat endpoints. The assembled list (resolved prompt
    included — defence in depth) is what the guardrail screen sees."""
    messages: list[Message] = []
    prompt_version = None
    via_experiment = False
    if req.prompt_name:
        try:
            rendered = st.prompts.render(req.tenant, req.prompt_name, req.prompt_variables, req.bucket_key)
        except PromptNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        prompt_version, via_experiment = rendered.version, rendered.via_experiment
        messages.append(Message(role="system", content=rendered.text))
    if req.messages:
        messages.extend(Message(role=m.role, content=m.content) for m in req.messages)
    if req.user_message:
        messages.append(Message(role="user", content=req.user_message))
    if not messages:
        raise HTTPException(status_code=422, detail="provide user_message or messages")
    return messages, prompt_version, via_experiment


def _screen_and_limit(st, req: ChatRequest, messages: list[Message], trace_id: str):
    """Guardrails first (blocked input shouldn't spend rate-limit tokens),
    then the tenant's token bucket. Returns (screened_messages, redactions)
    or a ready-to-return error response."""
    screened = st.guardrails.screen(messages)
    if screened.blocked:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "guardrail_blocked",
                "rule": screened.blocking_rule,
                "message": "request blocked by input guardrails; the offending content is not echoed back",
                "trace_id": trace_id,
            },
        )
    allowed, retry_after = st.gateway.limiter.allow(req.tenant)
    if not allowed:
        return JSONResponse(
            status_code=429,
            content={
                "error": "rate_limited",
                "tenant": req.tenant,
                "retry_after_seconds": round(retry_after, 3),
                "trace_id": trace_id,
            },
            headers={"Retry-After": retry_after_header(retry_after)},
        )
    return screened.messages, screened.redaction_rules


@router.post("/gateway/chat")
def gateway_chat(req: ChatRequest, request: Request):
    st = state(request)
    trace_id = trace_id_of(request)
    messages, prompt_version, via_experiment = _resolve_messages(st, req)
    checked = _screen_and_limit(st, req, messages, trace_id)
    if isinstance(checked, JSONResponse):
        return checked
    messages, redactions = checked
    # The cache key names the route's primary model: if routing changes,
    # old entries become unreachable instead of silently wrong.
    model = st.gateway.route_for(req.tenant).primary[1]
    cache_key = make_cache_key(req.tenant, req.prompt_name, prompt_version, messages, model)
    try:
        completion = st.gateway.chat(
            req.tenant, messages, cache_key=cache_key, use_cache=req.cache, trace_id=trace_id
        )
    except ProviderError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {
        "text": completion.text,
        "provider": completion.provider,
        "model": completion.model,
        "tokens_in": completion.tokens_in,
        "tokens_out": completion.tokens_out,
        "cost_usd": completion.cost_usd,
        "latency_ms": completion.latency_ms,
        "prompt_version": prompt_version,
        "prompt_via_experiment": via_experiment,
        "cache_hit": completion.cached,
        "guardrail_redactions": redactions,
        "trace_id": trace_id,
    }


@router.post("/gateway/chat/stream")
def gateway_chat_stream(req: ChatRequest, request: Request):
    """Server-Sent Events: `data:` lines carrying token events, then a
    final done event with provider/model/tokens/cost (or an error event).
    Streams are never cached — a cached stream would be a recording, not
    a stream — but guardrails and rate limiting apply exactly as on the
    plain endpoint, and both are enforced *before* the stream opens."""
    st = state(request)
    trace_id = trace_id_of(request)
    messages, _prompt_version, _via = _resolve_messages(st, req)
    checked = _screen_and_limit(st, req, messages, trace_id)
    if isinstance(checked, JSONResponse):
        return checked
    messages, _redactions = checked

    def event_source():
        for event in st.gateway.chat_stream(req.tenant, messages, trace_id=trace_id):
            yield f"data: {json.dumps(event)}\n\n"

    return StreamingResponse(
        event_source(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/gateway/stats")
def gateway_stats(request: Request):
    st = state(request)
    stats = st.gateway.stats()
    stats["guardrails"] = st.guardrails.stats()
    return stats


# --------------------------------------------------------------------------
# Prompt Library
# --------------------------------------------------------------------------
class PromptCreate(BaseModel):
    tenant: str
    name: str
    template: str
    note: str = ""
    activate: bool = True


class RenderRequest(BaseModel):
    tenant: str
    name: str
    variables: dict[str, str] = Field(default_factory=dict)
    bucket_key: str | None = None


class ExperimentRequest(BaseModel):
    version: int
    percent: int


@router.post("/prompts", status_code=201)
def create_prompt(req: PromptCreate, request: Request):
    version = state(request).prompts.create(req.tenant, req.name, req.template, req.note, req.activate)
    return {"tenant": req.tenant, "name": req.name, "version": version.version, "status": version.status}


@router.get("/prompts")
def list_prompts(request: Request):
    return {"prompts": state(request).prompts.list_prompts()}


@router.get("/prompts/{tenant}/{name}")
def get_prompt(tenant: str, name: str, request: Request):
    st = state(request)
    try:
        rec = st.prompts.get(tenant, name)
    except PromptNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {
        "tenant": rec.tenant,
        "name": rec.name,
        "active_version": rec.active_version,
        "versions": [
            {"version": v.version, "status": v.status, "note": v.note, "template": v.template}
            for v in sorted(rec.versions.values(), key=lambda x: x.version)
        ],
        "experiment": (
            {"version": rec.experiment.version, "percent": rec.experiment.percent} if rec.experiment else None
        ),
    }


@router.post("/prompts/{tenant}/{name}/activate/{version}")
def activate_prompt(tenant: str, name: str, version: int, request: Request):
    try:
        rec = state(request).prompts.activate(tenant, name, version)
    except PromptNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"tenant": tenant, "name": name, "active_version": rec.active_version}


@router.post("/prompts/{tenant}/{name}/rollback")
def rollback_prompt(tenant: str, name: str, request: Request):
    try:
        rec = state(request).prompts.rollback(tenant, name)
    except PromptNotFound as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"tenant": tenant, "name": name, "active_version": rec.active_version}


@router.post("/prompts/{tenant}/{name}/experiment")
def set_experiment(tenant: str, name: str, req: ExperimentRequest, request: Request):
    try:
        rec = state(request).prompts.set_experiment(tenant, name, req.version, req.percent)
    except PromptNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"tenant": tenant, "name": name, "experiment": {"version": rec.experiment.version, "percent": rec.experiment.percent}}


@router.post("/prompts/render")
def render_prompt(req: RenderRequest, request: Request):
    try:
        rendered = state(request).prompts.render(req.tenant, req.name, req.variables, req.bucket_key)
    except PromptNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"text": rendered.text, "version": rendered.version, "via_experiment": rendered.via_experiment}


# --------------------------------------------------------------------------
# RAG
# --------------------------------------------------------------------------
class Document(BaseModel):
    id: str
    title: str
    text: str


class IngestRequest(BaseModel):
    tenant: str = "default"
    documents: list[Document]


class RagQueryRequest(BaseModel):
    tenant: str = "default"
    question: str
    k: int = 4


@router.post("/rag/ingest", status_code=201)
def rag_ingest(req: IngestRequest, request: Request):
    store = state(request).store_factory(req.tenant)
    total = 0
    per_doc = {}
    for doc in req.documents:
        n = store.ingest(doc.id, doc.title, doc.text)
        per_doc[doc.id] = n
        total += n
    return {"ingested_chunks": total, "documents": per_doc, "store_size": len(store), "tenant": req.tenant}


# --------------------------------------------------------------------------
# Knowledge base: user-injected articles (the console's KB panel)
#
# An article is one document in the tenant's own vector store, ingested
# through the exact same chunk + embed path as /rag/ingest — which is
# why chat answers cite injected articles with the same [doc-id]
# citations as the sample docs. The registry (title + chunk count) lives
# in app state; the chunks live in the tenant's store.
# --------------------------------------------------------------------------
class ArticleRequest(BaseModel):
    tenant: str = "default"
    title: str
    text: str


def _slugify(title: str) -> str:
    import re

    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:48].strip("-")
    return slug or "article"


@router.post("/rag/articles", status_code=201)
def add_article(req: ArticleRequest, request: Request):
    st = state(request)
    if not req.text.strip():
        raise HTTPException(status_code=422, detail="article text is empty")
    registry = st.kb_articles.setdefault(req.tenant, [])
    base = f"kb-{_slugify(req.title)}"
    doc_id = base
    suffix = 2
    while any(a["id"] == doc_id for a in registry):
        doc_id = f"{base}-{suffix}"
        suffix += 1
    chunks = st.store_factory(req.tenant).ingest(doc_id, req.title, req.text)
    entry = {"id": doc_id, "title": req.title, "chunks": chunks}
    registry.append(entry)
    return {**entry, "tenant": req.tenant}


@router.get("/rag/articles")
def list_articles(request: Request, tenant: str = "default"):
    st = state(request)
    return {"tenant": tenant, "articles": list(st.kb_articles.get(tenant, []))}


@router.delete("/rag/articles/{article_id}")
def delete_article(article_id: str, request: Request, tenant: str = "default"):
    st = state(request)
    registry = st.kb_articles.get(tenant, [])
    entry = next((a for a in registry if a["id"] == article_id), None)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"no article '{article_id}' for tenant '{tenant}'")
    removed = st.store_factory(tenant).delete(article_id)
    registry.remove(entry)
    return {"deleted": article_id, "tenant": tenant, "chunks_removed": removed}


@router.post("/rag/query")
def rag_query(req: RagQueryRequest, request: Request):
    st = state(request)
    trace_id = trace_id_of(request)
    # Prefer the LangChain chain (retriever -> Prompt Library -> gateway
    # wrapper); the Phase 1 service answers when LangChain is absent.
    # Both return the identical response shape.
    service = st.rag_chain if st.rag_chain is not None else st.rag
    return service.query(req.tenant, req.question, k=req.k, trace_id=trace_id)


# --------------------------------------------------------------------------
# Agents
# --------------------------------------------------------------------------
class AgentRunRequest(BaseModel):
    tenant: str = "default"
    task: str
    thread_id: str | None = None


class AgentResumeRequest(BaseModel):
    thread_id: str
    approved: bool


@router.post("/agents/run")
def agent_run(req: AgentRunRequest, request: Request):
    st = state(request)
    trace_id = trace_id_of(request)
    # Prefer the LangGraph runtime (real interrupt-based handoff); the
    # hand-rolled runtime answers when LangGraph is absent. Same contract.
    if st.agent_graph is not None:
        result = st.agent_graph.run(req.tenant, req.task, thread_id=req.thread_id, trace_id=trace_id)
        return {**result, "trace_id": trace_id}
    runtime = AgentRuntime(build_tools(st.rag, req.tenant))
    result = runtime.run(req.task)
    return {
        "status": result.status,
        "answer": result.answer,
        "trace": [
            {"step": s.index, "tool": s.tool, "arguments": s.arguments, "result": s.result} for s in result.trace
        ],
        "thread_id": None,
        "trace_id": trace_id,
    }


@router.post("/agents/resume")
def agent_resume(req: AgentResumeRequest, request: Request):
    """Deliver a human decision to a paused (needs_human) LangGraph run."""
    st = state(request)
    if st.agent_graph is None:
        raise HTTPException(
            status_code=409,
            detail="agent resume requires the LangGraph runtime, which is not available in this deployment",
        )
    from .agents.graph import GraphResumeError

    try:
        result = st.agent_graph.resume(req.thread_id, req.approved, trace_id=trace_id_of(request))
    except GraphResumeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {**result, "trace_id": trace_id_of(request)}
