"""HTTP layer. Deliberately thin: all behaviour lives in the subsystem
classes, which is what makes them unit-testable without a server.

The chat endpoints are where the cross-cutting concerns meet, in the
order a request meets them:

    trace id (middleware) -> guardrail screen -> rate limit -> cache ->
    circuit breaker -> provider (router, inside the gateway)
"""
from __future__ import annotations

import hmac
import json
import os

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from .agents import AgentRuntime, build_tools
from .gateway import Message, ProviderError, make_cache_key, retry_after_header
from .metrics import REGISTRY as METRICS
from .observability import log_event, new_trace_id
from .prompts import PromptNotFound

router = APIRouter()


# --------------------------------------------------------------------------
# API-key auth for state-mutating / admin endpoints.
#
# The model (SECURITY.md has the full statement):
#
# - The key is `AGENTGATE_API_KEY`, resolved through the secrets seam
#   (env by default, the OpenBao overlay when configured — the overlay
#   runs at startup, before this module ever reads the environment).
# - When the key is SET, mutating endpoints require
#   `Authorization: Bearer <key>`, compared in constant time
#   (`hmac.compare_digest`). Failures return 401 and log a structured
#   event naming the failure *category* only — the presented value is
#   never logged, echoed, or put in a URL.
# - When the key is UNSET, mutating endpoints run in open demo mode
#   (the offline-demo default; startup logs a warning saying so).
#   Read-only GETs and the conversational endpoints (chat, RAG query,
#   agent runs) are the demo surface and stay open either way.
# - Model promotion is the exception: it fails closed. With no key
#   configured, `require_promotion_key` refuses outright — a
#   privileged, hard-to-reverse action is never available
#   unauthenticated, demo mode or not.
# --------------------------------------------------------------------------
API_KEY_ENV = "AGENTGATE_API_KEY"


def _presented_token(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    return auth[len("Bearer ") :].strip() if auth.startswith("Bearer ") else ""


def _bearer_ok(request: Request, configured: str) -> bool:
    token = _presented_token(request)
    if token and hmac.compare_digest(token, configured):
        return True
    log_event(
        "api_auth_failed",
        category="missing_authorization_header" if not token else "token_mismatch",
        method=request.method,
        path=request.url.path,
    )
    return False


def _unauthorized(message: str):
    raise HTTPException(status_code=401, detail={"error": "unauthorized", "message": message})


def require_admin_key(request: Request) -> str:
    """Gate for state-mutating endpoints. Returns the actor label the
    endpoint records for the action ("api-key" when authenticated,
    "local-demo" in open demo mode)."""
    configured = os.environ.get(API_KEY_ENV, "")
    if not configured:
        return "local-demo"
    if not _bearer_ok(request, configured):
        _unauthorized(f"this endpoint requires the {API_KEY_ENV} bearer token")
    return "api-key"


def require_promotion_key(request: Request) -> str:
    """Fail-closed gate for fine-tuned model promotion: no configured
    key, no promotion — for anyone, including local callers."""
    configured = os.environ.get(API_KEY_ENV, "")
    if not configured:
        log_event(
            "api_promotion_refused",
            category="api_key_not_configured",
            method=request.method,
            path=request.url.path,
        )
        _unauthorized(f"model promotion is disabled until {API_KEY_ENV} is configured")
    if not _bearer_ok(request, configured):
        _unauthorized(f"model promotion requires the {API_KEY_ENV} bearer token")
    return "api-key"


def state(request: Request):
    return request.app.state.agentgate


def trace_id_of(request: Request) -> str:
    """The middleware stamps request.state.trace_id; fall back to a fresh
    id so endpoints still work when mounted without the middleware."""
    return getattr(request.state, "trace_id", None) or new_trace_id()


# --------------------------------------------------------------------------
# Metrics (Chapter 4): the Prometheus exposition of the process-wide
# registry. Open like /health — it carries counts and latencies, never
# payloads or secrets; scrape it from Alloy/Prometheus on a trusted
# network (see SECURITY.md).
# --------------------------------------------------------------------------
@router.get("/metrics")
def metrics_endpoint():
    return Response(content=METRICS.render(), media_type="text/plain; version=0.0.4")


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
            req.tenant,
            messages,
            cache_key=cache_key,
            use_cache=req.cache,
            trace_id=trace_id,
            bucket_key=req.bucket_key,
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
        for event in st.gateway.chat_stream(
            req.tenant, messages, trace_id=trace_id, bucket_key=req.bucket_key
        ):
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


@router.post("/prompts", status_code=201, dependencies=[Depends(require_admin_key)])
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


@router.post("/prompts/{tenant}/{name}/activate/{version}", dependencies=[Depends(require_admin_key)])
def activate_prompt(tenant: str, name: str, version: int, request: Request):
    try:
        rec = state(request).prompts.activate(tenant, name, version)
    except PromptNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"tenant": tenant, "name": name, "active_version": rec.active_version}


@router.post("/prompts/{tenant}/{name}/rollback", dependencies=[Depends(require_admin_key)])
def rollback_prompt(tenant: str, name: str, request: Request):
    try:
        rec = state(request).prompts.rollback(tenant, name)
    except PromptNotFound as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"tenant": tenant, "name": name, "active_version": rec.active_version}


@router.post("/prompts/{tenant}/{name}/experiment", dependencies=[Depends(require_admin_key)])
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


@router.post("/rag/ingest", status_code=201, dependencies=[Depends(require_admin_key)])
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


@router.post("/rag/articles", status_code=201, dependencies=[Depends(require_admin_key)])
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


@router.delete("/rag/articles/{article_id}", dependencies=[Depends(require_admin_key)])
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
    import time as _time

    _started = _time.perf_counter()
    try:
        result = service.query(req.tenant, req.question, k=req.k, trace_id=trace_id)
    except Exception:
        METRICS.inc("agentgate_rag_requests_total", {"tenant": req.tenant, "status": "error"})
        raise
    METRICS.inc("agentgate_rag_requests_total", {"tenant": req.tenant, "status": "ok"})
    METRICS.observe("agentgate_rag_latency_seconds", {"tenant": req.tenant}, _time.perf_counter() - _started)
    return result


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
    import time as _time

    _agent_started = _time.perf_counter()
    st = state(request)
    trace_id = trace_id_of(request)
    # Prefer the LangGraph runtime (real interrupt-based handoff); the
    # hand-rolled runtime answers when LangGraph is absent. Same contract.
    if st.agent_graph is not None:
        result = st.agent_graph.run(req.tenant, req.task, thread_id=req.thread_id, trace_id=trace_id)
        response = {**result, "trace_id": trace_id}
    else:
        runtime = AgentRuntime(build_tools(st.rag, req.tenant))
        result = runtime.run(req.task)
        response = {
            "status": result.status,
            "answer": result.answer,
            "trace": [
                {"step": s.index, "tool": s.tool, "arguments": s.arguments, "result": s.result} for s in result.trace
            ],
            "thread_id": None,
            "trace_id": trace_id,
        }
    # The survey loop (Chapter 3): an offer is attached only when the
    # conversation resolved — offer_for_status is the one place that
    # rule lives; escalated/unresolved runs get null, always.
    if st.surveys is not None:
        response["survey_offer"] = st.surveys.offer_for_status(response.get("status"))
    METRICS.inc("agentgate_agent_runs_total", {"tenant": req.tenant, "status": str(response.get("status"))})
    METRICS.observe("agentgate_agent_run_duration_seconds", {"tenant": req.tenant}, _time.perf_counter() - _agent_started)
    return response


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


# --------------------------------------------------------------------------
# Fine-tuning pipeline (ADR 0010)
#
# The registry is tenant-scoped in the class itself; the API adds the
# auth model on top: reads are open like the platform's other GETs,
# writes sit behind the admin key, and promotion sits behind the
# fail-closed promotion gate. A cross-tenant access is a 404 here —
# the API does not confirm that another tenant's model exists.
# --------------------------------------------------------------------------
class ModelRegisterRequest(BaseModel):
    tenant: str
    model_id: str
    base_model: str
    adapter_uri: str
    dataset_hash: str


class TenantScopedRequest(BaseModel):
    tenant: str


class DatasetBuildRequest(BaseModel):
    tenant: str = "default"
    records: list[dict]
    eval_fraction: float = 0.1


def _registry(request: Request):
    registry = state(request).finetuning_registry
    if registry is None:
        raise HTTPException(status_code=503, detail="fine-tuning registry is not configured")
    return registry


def _registry_error(exc: Exception):
    from .finetuning import RegistryError, TenantAccessError

    if isinstance(exc, TenantAccessError):
        raise HTTPException(status_code=404, detail="model not found for this tenant") from exc
    if isinstance(exc, KeyError):
        raise HTTPException(status_code=404, detail="model not found for this tenant") from exc
    if isinstance(exc, RegistryError):
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    raise exc


@router.get("/finetuning/models")
def list_finetuned_models(request: Request, tenant: str = "default"):
    registry = _registry(request)
    return {"tenant": tenant, "models": registry.list(tenant)}


@router.post("/finetuning/models", status_code=201)
def register_finetuned_model(req: ModelRegisterRequest, request: Request, actor: str = Depends(require_admin_key)):
    registry = _registry(request)
    try:
        entry = registry.register(
            req.tenant,
            req.model_id,
            base_model=req.base_model,
            adapter_uri=req.adapter_uri,
            dataset_hash=req.dataset_hash,
            actor=actor,
        )
    except Exception as exc:
        _registry_error(exc)
    return entry


@router.post("/finetuning/models/{model_id}/promote")
def promote_finetuned_model(
    model_id: str, req: TenantScopedRequest, request: Request, actor: str = Depends(require_promotion_key)
):
    from .finetuning import PromotionBlocked

    registry = _registry(request)
    try:
        entry = registry.promote(req.tenant, model_id, actor=actor)
    except PromotionBlocked as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        _registry_error(exc)
    return entry


@router.post("/finetuning/models/{model_id}/retire")
def retire_finetuned_model(
    model_id: str, req: TenantScopedRequest, request: Request, actor: str = Depends(require_admin_key)
):
    registry = _registry(request)
    try:
        entry = registry.retire(req.tenant, model_id, actor=actor)
    except Exception as exc:
        _registry_error(exc)
    return entry


# --------------------------------------------------------------------------
# Canary rollouts (ADR 0014): how much of a tenant's traffic a
# promoted model serves. Changing the split is as privileged as
# promotion itself — it decides what customers actually get — so both
# writes sit behind require_promotion_key and fail closed with it.
# Reads are open, like the model list: a percent is not a secret, and
# the console/ops tooling needs it. Rollback is setting percent to 0
# (the config is kept, so the rollback is itself on record); DELETE
# removes the config entirely.
# --------------------------------------------------------------------------
class CanaryRequest(BaseModel):
    tenant: str
    percent: int = Field(ge=0, le=100)


def _canary_manager(request: Request):
    return state(request).gateway.canary


@router.get("/finetuning/canary")
def list_canary_configs(request: Request, tenant: str | None = None):
    manager = _canary_manager(request)
    configs = manager.all()
    if tenant is not None:
        configs = [c for c in configs if c["tenant"] == tenant]
    return {"canary": configs}


@router.post("/finetuning/models/{model_id}/canary")
def set_canary_config(
    model_id: str, req: CanaryRequest, request: Request, actor: str = Depends(require_promotion_key)
):
    registry = _registry(request)
    try:
        entry = registry.get(req.tenant, model_id)
    except Exception as exc:
        _registry_error(exc)
    if entry["status"] != "promoted":
        raise HTTPException(
            status_code=409,
            detail=f"model '{model_id}' is {entry['status']}; only a promoted model can take canary traffic",
        )
    gateway = state(request).gateway
    if "finetuned" not in gateway.providers:
        raise HTTPException(
            status_code=503,
            detail=(
                "no fine-tuned serving endpoint is configured "
                "(FINETUNED_MODEL_BASE_URL or VLLM_BASE_URL); a canary needs somewhere to send traffic"
            ),
        )
    config = _canary_manager(request).set(
        req.tenant, model_id, req.percent, provider="finetuned", actor=actor
    )
    log_event(
        "canary_config_updated",
        tenant=req.tenant,
        model_id=model_id,
        percent=req.percent,
        actor=actor,
    )
    return config.as_dict()


@router.delete("/finetuning/models/{model_id}/canary")
def clear_canary_config(
    model_id: str, request: Request, tenant: str, actor: str = Depends(require_promotion_key)
):
    manager = _canary_manager(request)
    config = manager.get(tenant)
    if config is None or config.model_id != model_id:
        raise HTTPException(status_code=404, detail="no canary config for this tenant and model")
    manager.clear(tenant)
    log_event("canary_config_cleared", tenant=tenant, model_id=model_id, actor=actor)
    return {"tenant": tenant, "model_id": model_id, "cleared": True}


@router.post("/finetuning/datasets", dependencies=[Depends(require_admin_key)])
def build_finetuning_dataset(req: DatasetBuildRequest, request: Request):
    """Curate resolution records into a dataset and return the
    manifest. Tenant-scoped by construction: records belonging to
    other tenants are refused, not filtered — a mixed-tenant payload
    is a caller bug, and silent filtering would hide it."""
    from .finetuning import build_dataset

    foreign = sorted({r.get("tenant", "default") for r in req.records} - {req.tenant})
    if foreign:
        raise HTTPException(
            status_code=422,
            detail=f"records for other tenants present ({', '.join(foreign)}); datasets are built per tenant",
        )
    try:
        result = build_dataset(req.records, eval_fraction=req.eval_fraction)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"tenant": req.tenant, "manifest": result.manifest}


# --------------------------------------------------------------------------
# Speech (Chapter 3): server-side STT/TTS as platform channels.
#
# Both directions sit behind the admin key — they incur provider cost
# and write ledger entries, which is the platform model's definition
# of a mutating endpoint. /speech/status is an open read: it reports
# only whether a provider is configured (never a key), which is what
# the console needs to choose server speech vs the browser fallback.
# --------------------------------------------------------------------------
class SynthesizeRequest(BaseModel):
    tenant: str = "default"
    text: str
    voice_id: str | None = None


def _speech(request: Request):
    speech = state(request).speech
    if speech is None:
        raise HTTPException(status_code=503, detail="speech service is not configured")
    return speech


def _speech_error(exc: Exception):
    from .speech import NoSpeechProvider, SpeechBlocked

    if isinstance(exc, NoSpeechProvider):
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if isinstance(exc, SpeechBlocked):
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    raise HTTPException(status_code=502, detail=f"speech provider error: {type(exc).__name__}") from exc


@router.get("/speech/status")
def speech_status(request: Request):
    return _speech(request).status()


@router.post("/speech/transcribe", dependencies=[Depends(require_admin_key)])
async def speech_transcribe(
    request: Request,
    tenant: str = Form("default"),
    file: UploadFile = File(...),
):
    speech = _speech(request)
    audio = await file.read()
    try:
        result = speech.transcribe(
            tenant, audio, filename=file.filename or "audio.webm", content_type=file.content_type or "audio/webm"
        )
    except Exception as exc:
        _speech_error(exc)
    METRICS.inc(
        "agentgate_speech_requests_total",
        {"tenant": tenant, "kind": "stt", "provider": result.provider, "status": "ok"},
    )
    METRICS.inc(
        "agentgate_speech_cost_usd_total",
        {"tenant": tenant, "kind": "stt", "provider": result.provider},
        result.cost_usd,
    )
    return {
        "tenant": tenant,
        "transcript": result.transcript,
        "duration_seconds": result.duration_seconds,
        "language": result.language,
        "provider": result.provider,
        "model": result.model,
        "cost_usd": result.cost_usd,
        "trace_id": trace_id_of(request),
    }


@router.post("/speech/synthesize", dependencies=[Depends(require_admin_key)])
def speech_synthesize(req: SynthesizeRequest, request: Request):
    speech = _speech(request)
    try:
        result = speech.synthesize(req.tenant, req.text, req.voice_id)
    except Exception as exc:
        _speech_error(exc)
    METRICS.inc(
        "agentgate_speech_requests_total",
        {"tenant": req.tenant, "kind": "tts", "provider": result.provider, "status": "ok"},
    )
    METRICS.inc(
        "agentgate_speech_cost_usd_total",
        {"tenant": req.tenant, "kind": "tts", "provider": result.provider},
        result.cost_usd,
    )
    return Response(
        content=result.audio,
        media_type=result.content_type,
        headers={
            "X-Speech-Provider": result.provider,
            "X-Speech-Model": result.model,
            "X-Speech-Characters": str(result.characters),
            "X-Speech-Cost-Usd": str(result.cost_usd),
        },
    )


# --------------------------------------------------------------------------
# Surveys (Chapter 3): the post-resolution loop.
#
# Submission is customer-facing, so it is open like the conversational
# endpoints — the offer rule (resolved conversations only) is the
# control, enforced where offers are made (agent runs). The summary
# is an operator read over tenant data, so it sits behind the admin
# key even though it is a GET: it is the one read that aggregates
# customer sentiment, and the spec for it is explicit.
# --------------------------------------------------------------------------
class SurveySubmitRequest(BaseModel):
    tenant: str = "default"
    conversation_id: str
    csat: int
    feedback_text: str = ""
    resolved_confirmed: bool | None = None


@router.post("/surveys", status_code=201)
def submit_survey(req: SurveySubmitRequest, request: Request):
    surveys = state(request).surveys
    if surveys is None:
        raise HTTPException(status_code=503, detail="survey service is not configured")
    try:
        record = surveys.submit(
            req.tenant,
            conversation_id=req.conversation_id,
            csat=req.csat,
            feedback_text=req.feedback_text,
            resolved_confirmed=req.resolved_confirmed,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    METRICS.inc("agentgate_surveys_total", {"tenant": req.tenant})
    _summary = surveys.summary(req.tenant)
    if _summary["mean_csat"] is not None:
        METRICS.set_gauge("agentgate_survey_csat_mean", {"tenant": req.tenant}, _summary["mean_csat"])
    return record


@router.get("/surveys/summary", dependencies=[Depends(require_admin_key)])
def survey_summary(request: Request, tenant: str = "default"):
    surveys = state(request).surveys
    if surveys is None:
        raise HTTPException(status_code=503, detail="survey service is not configured")
    return surveys.summary(tenant)
