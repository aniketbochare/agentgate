"""HTTP layer. Deliberately thin: all behaviour lives in the subsystem
classes, which is what makes them unit-testable without a server."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from .agents import AgentRuntime, build_tools
from .gateway import Message, ProviderError
from .prompts import PromptNotFound

router = APIRouter()


def state(request: Request):
    return request.app.state.agentgate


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


@router.post("/gateway/chat")
def gateway_chat(req: ChatRequest, request: Request):
    st = state(request)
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
    try:
        completion = st.gateway.chat(req.tenant, messages)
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
    }


@router.get("/gateway/stats")
def gateway_stats(request: Request):
    return state(request).gateway.stats()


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
    documents: list[Document]


class RagQueryRequest(BaseModel):
    tenant: str = "default"
    question: str
    k: int = 4


@router.post("/rag/ingest", status_code=201)
def rag_ingest(req: IngestRequest, request: Request):
    store = state(request).rag_store
    total = 0
    per_doc = {}
    for doc in req.documents:
        n = store.ingest(doc.id, doc.title, doc.text)
        per_doc[doc.id] = n
        total += n
    return {"ingested_chunks": total, "documents": per_doc, "store_size": len(store)}


@router.post("/rag/query")
def rag_query(req: RagQueryRequest, request: Request):
    return state(request).rag.query(req.tenant, req.question, k=req.k)


# --------------------------------------------------------------------------
# Agents
# --------------------------------------------------------------------------
class AgentRunRequest(BaseModel):
    tenant: str = "default"
    task: str


@router.post("/agents/run")
def agent_run(req: AgentRunRequest, request: Request):
    st = state(request)
    runtime = AgentRuntime(build_tools(st.rag, req.tenant))
    result = runtime.run(req.task)
    return {
        "status": result.status,
        "answer": result.answer,
        "trace": [
            {"step": s.index, "tool": s.tool, "arguments": s.arguments, "result": s.result} for s in result.trace
        ],
    }
