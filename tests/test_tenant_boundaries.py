"""Tenant boundaries (ADR 0015): adversarial cross-tenant tests.

The claim under test: with per-tenant keys configured
(`AGENTGATE_TENANT_KEYS`), a credential bound to tenant A cannot
read, list, modify, resume, retrieve, cache-hit or export tenant
B's data — on any surface — and the refusal never confirms that
B's data exists (404, the non-disclosure response). With no tenant
keys configured, the documented demo posture is pinned instead:
tenant is a routing label and the surface stays open.

Surfaces covered: chat (+ cache), prompt library (get/list/render),
RAG + KB articles, agent run/resume (API and runner), fine-tuning
model list + dataset builder, canary list, gateway stats, surveys,
and the MCP tool handlers under a tenant binding.
"""
import importlib.util
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.agents.graph import GraphAgentRunner, ThreadTenantMismatch
from app.finetuning import build_dataset
from app.gateway import Gateway, MockProvider
from app.main import create_app
from app.rag import RagService, VectorStore
from app.state import build_state
from app.tenancy import (
    Principal,
    TenantDenied,
    authorize_tenant,
    enforcement_active,
    parse_tenant_keys,
    principal_for,
)

ADMIN_KEY = "admin-key-999"
ACME_KEY = "acme-key-111"
GLOBEX_KEY = "globex-key-222"
ADMIN = {"Authorization": f"Bearer {ADMIN_KEY}"}
ACME = {"Authorization": f"Bearer {ACME_KEY}"}
GLOBEX = {"Authorization": f"Bearer {GLOBEX_KEY}"}
TENANT_KEYS = f"acme={ACME_KEY},globex={GLOBEX_KEY}"
ANGRY = "I am furious, I want to cancel my account and speak to a human"

ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mcp_handlers = _load("agentgate_mcp_handlers_tenant", ROOT / "mcp" / "handlers.py")


@pytest.fixture()
def bound_client(monkeypatch) -> TestClient:
    monkeypatch.setenv("AGENTGATE_API_KEY", ADMIN_KEY)
    monkeypatch.setenv("AGENTGATE_TENANT_KEYS", TENANT_KEYS)
    return TestClient(create_app())


@pytest.fixture()
def open_client(monkeypatch) -> TestClient:
    monkeypatch.delenv("AGENTGATE_API_KEY", raising=False)
    monkeypatch.delenv("AGENTGATE_TENANT_KEYS", raising=False)
    return TestClient(create_app())


def _seed_acme_prompt(client: TestClient):
    resp = client.post(
        "/prompts",
        json={"tenant": "acme", "name": "greeter", "template": "ACME SECRET GREETING {{name}}", "note": "v1"},
        headers=ADMIN,
    )
    assert resp.status_code == 201


def _seed_acme_article(client: TestClient) -> str:
    resp = client.post(
        "/rag/articles",
        json={"tenant": "acme", "title": "Acme Refunds", "text": "Acme refunds take 9 days."},
        headers=ADMIN,
    )
    assert resp.status_code == 201
    return resp.json()["id"]


# ---------------------------------------------------------------------------
# The tenancy core
# ---------------------------------------------------------------------------
def test_parse_tenant_keys_and_principal_resolution(monkeypatch):
    monkeypatch.setenv("AGENTGATE_API_KEY", ADMIN_KEY)
    monkeypatch.setenv("AGENTGATE_TENANT_KEYS", TENANT_KEYS)
    assert parse_tenant_keys(TENANT_KEYS) == {ACME_KEY: "acme", GLOBEX_KEY: "globex"}
    assert parse_tenant_keys("garbage,,acme=") == {}
    assert principal_for(f"Bearer {ADMIN_KEY}") == Principal("admin")
    assert principal_for(f"Bearer {ACME_KEY}") == Principal("tenant", "acme")
    assert principal_for("Bearer nope") == Principal("anonymous")
    assert principal_for(None) == Principal("anonymous")
    assert enforcement_active()


def test_authorize_tenant_denial_statuses(monkeypatch):
    monkeypatch.setenv("AGENTGATE_TENANT_KEYS", TENANT_KEYS)
    authorize_tenant(Principal("admin"), "anyone")
    authorize_tenant(Principal("tenant", "acme"), "acme")
    with pytest.raises(TenantDenied) as mismatch:
        authorize_tenant(Principal("tenant", "acme"), "globex")
    assert mismatch.value.status == 404  # non-disclosure, not 403
    with pytest.raises(TenantDenied) as anon:
        authorize_tenant(Principal("anonymous"), "acme")
    assert anon.value.status == 401


def test_enforcement_inactive_without_tenant_keys(monkeypatch):
    monkeypatch.delenv("AGENTGATE_TENANT_KEYS", raising=False)
    assert not enforcement_active()
    # Demo posture: no denial for anyone, exactly as before ADR 0015.
    authorize_tenant(Principal("anonymous"), "acme")
    authorize_tenant(Principal("tenant", "acme"), "globex")


# ---------------------------------------------------------------------------
# Chat + response cache
# ---------------------------------------------------------------------------
def test_chat_requires_the_tenants_own_credential(bound_client):
    ok = bound_client.post("/gateway/chat", json={"tenant": "acme", "user_message": "hi"}, headers=ACME)
    assert ok.status_code == 200
    cross = bound_client.post("/gateway/chat", json={"tenant": "globex", "user_message": "hi"}, headers=ACME)
    assert cross.status_code == 404
    anon = bound_client.post("/gateway/chat", json={"tenant": "acme", "user_message": "hi"})
    assert anon.status_code == 401
    admin = bound_client.post("/gateway/chat", json={"tenant": "globex", "user_message": "hi"}, headers=ADMIN)
    assert admin.status_code == 200


def test_response_cache_never_serves_another_tenants_entry(bound_client):
    body = {"tenant": "acme", "user_message": "what is the refund window?"}
    first = bound_client.post("/gateway/chat", json=body, headers=ACME)
    assert first.json()["cache_hit"] is False
    second = bound_client.post("/gateway/chat", json=body, headers=ACME)
    assert second.json()["cache_hit"] is True
    # Same message, other tenant: must be a miss — the cache key
    # carries the tenant, so globex can never be served acme's entry.
    other = bound_client.post(
        "/gateway/chat", json={**body, "tenant": "globex"}, headers=GLOBEX
    )
    assert other.status_code == 200
    assert other.json()["cache_hit"] is False


# ---------------------------------------------------------------------------
# Prompt Library
# ---------------------------------------------------------------------------
def test_prompt_get_and_render_are_tenant_bound(bound_client):
    _seed_acme_prompt(bound_client)
    assert bound_client.get("/prompts/acme/greeter", headers=ACME).status_code == 200
    cross = bound_client.get("/prompts/acme/greeter", headers=GLOBEX)
    assert cross.status_code == 404
    assert "ACME SECRET GREETING" not in cross.text
    assert bound_client.get("/prompts/acme/greeter").status_code == 401
    render = bound_client.post(
        "/prompts/render",
        json={"tenant": "acme", "name": "greeter", "variables": {"name": "X"}},
        headers=GLOBEX,
    )
    assert render.status_code == 404
    own_render = bound_client.post(
        "/prompts/render",
        json={"tenant": "acme", "name": "greeter", "variables": {"name": "X"}},
        headers=ACME,
    )
    assert own_render.status_code == 200
    assert "ACME SECRET GREETING" in own_render.json()["text"]


def test_prompt_list_is_filtered_to_the_callers_tenant(bound_client):
    _seed_acme_prompt(bound_client)
    globex_view = bound_client.get("/prompts", headers=GLOBEX).json()["prompts"]
    assert all(p["tenant"] == "globex" for p in globex_view)
    assert not any(p["name"] == "greeter" for p in globex_view)
    acme_view = bound_client.get("/prompts", headers=ACME).json()["prompts"]
    assert any(p["tenant"] == "acme" and p["name"] == "greeter" for p in acme_view)
    assert bound_client.get("/prompts").status_code == 401
    admin_view = bound_client.get("/prompts", headers=ADMIN).json()["prompts"]
    assert any(p["name"] == "greeter" for p in admin_view)


# ---------------------------------------------------------------------------
# RAG / knowledge base
# ---------------------------------------------------------------------------
def test_kb_articles_and_rag_query_are_tenant_bound(bound_client):
    _seed_acme_article(bound_client)
    own = bound_client.get("/rag/articles", params={"tenant": "acme"}, headers=ACME)
    assert own.status_code == 200
    assert len(own.json()["articles"]) == 1
    assert bound_client.get("/rag/articles", params={"tenant": "acme"}, headers=GLOBEX).status_code == 404
    assert bound_client.get("/rag/articles", params={"tenant": "acme"}).status_code == 401
    cross_query = bound_client.post(
        "/rag/query", json={"tenant": "acme", "question": "how long do refunds take?"}, headers=GLOBEX
    )
    assert cross_query.status_code == 404
    own_query = bound_client.post(
        "/rag/query", json={"tenant": "acme", "question": "how long do refunds take?"}, headers=ACME
    )
    assert own_query.status_code == 200


# ---------------------------------------------------------------------------
# Agents: run + resume ownership
# ---------------------------------------------------------------------------
def _make_runner() -> GraphAgentRunner:
    store = VectorStore()
    store.ingest("refunds", "Refund Policy", "Refunds are available within 30 days.")
    rag = RagService(store, Gateway(providers={"mock": MockProvider()}))
    return GraphAgentRunner(rag)


def test_runner_resume_rejects_another_tenant():
    runner = _make_runner()
    paused = runner.run("acme", ANGRY)
    assert paused["status"] == "needs_human"
    with pytest.raises(ThreadTenantMismatch):
        runner.resume(paused["thread_id"], approved=True, tenant="globex")
    # The thread is still paused for its owner after the refusal.
    done = runner.resume(paused["thread_id"], approved=True, tenant="acme")
    assert done["status"] == "completed"


def test_runner_run_refuses_to_squat_on_another_tenants_thread():
    runner = _make_runner()
    paused = runner.run("acme", ANGRY)
    with pytest.raises(ThreadTenantMismatch):
        runner.run("globex", "a different task", thread_id=paused["thread_id"])


def test_api_resume_is_tenant_bound(bound_client):
    run = bound_client.post("/agents/run", json={"tenant": "acme", "task": ANGRY}, headers=ACME)
    assert run.status_code == 200
    thread_id = run.json()["thread_id"]
    # Another tenant's credential: 404 — the endpoint does not even
    # confirm the thread exists.
    cross = bound_client.post("/agents/resume", json={"thread_id": thread_id, "approved": True}, headers=GLOBEX)
    assert cross.status_code == 404
    # Anonymous: 401.
    anon = bound_client.post("/agents/resume", json={"thread_id": thread_id, "approved": True})
    assert anon.status_code == 401
    # A body tenant that disagrees with the credential: also 404.
    lying = bound_client.post(
        "/agents/resume", json={"thread_id": thread_id, "approved": True, "tenant": "globex"}, headers=ACME
    )
    assert lying.status_code == 404
    # The owning tenant resumes fine.
    own = bound_client.post("/agents/resume", json={"thread_id": thread_id, "approved": True}, headers=ACME)
    assert own.status_code == 200
    assert own.json()["status"] == "completed"


# ---------------------------------------------------------------------------
# Fine-tuning: model list, dataset builder
# ---------------------------------------------------------------------------
def test_finetuning_model_list_is_tenant_bound(monkeypatch, tmp_path):
    # The registry is file-backed; point it at a throwaway file so
    # the test never touches the deployment's real registry.
    monkeypatch.setenv("AGENTGATE_API_KEY", ADMIN_KEY)
    monkeypatch.setenv("AGENTGATE_TENANT_KEYS", TENANT_KEYS)
    monkeypatch.setenv("FINETUNING_REGISTRY_PATH", str(tmp_path / "registry.json"))
    bound_client = TestClient(create_app())
    created = bound_client.post(
        "/finetuning/models",
        json={
            "tenant": "acme",
            "model_id": "acme-ft-1",
            "base_model": "qwen",
            "adapter_uri": "file:///tmp/a",
            "dataset_hash": "abc",
        },
        headers=ADMIN,
    )
    assert created.status_code == 201
    own = bound_client.get("/finetuning/models", params={"tenant": "acme"}, headers=ACME)
    assert [m["model_id"] for m in own.json()["models"]] == ["acme-ft-1"]
    assert bound_client.get("/finetuning/models", params={"tenant": "acme"}, headers=GLOBEX).status_code == 404
    other = bound_client.get("/finetuning/models", params={"tenant": "globex"}, headers=GLOBEX)
    assert other.json()["models"] == []


def test_dataset_builder_refuses_foreign_records_in_the_core():
    records = [
        {"tenant": "acme", "user": "q1", "assistant": "a1"},
        {"tenant": "globex", "user": "q2", "assistant": "a2"},
    ]
    with pytest.raises(ValueError, match="other tenants"):
        build_dataset(records, eval_fraction=0.0, tenant="acme")
    own = build_dataset(records[:1], eval_fraction=0.0, tenant="acme")
    assert own.manifest["tenants"] == ["acme"]


def test_dataset_endpoint_still_refuses_mixed_payloads(bound_client):
    resp = bound_client.post(
        "/finetuning/datasets",
        json={
            "tenant": "acme",
            "records": [
                {"tenant": "acme", "user": "q1", "assistant": "a1"},
                {"tenant": "globex", "user": "q2", "assistant": "a2"},
            ],
        },
        headers=ADMIN,
    )
    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# Canary list + gateway stats: cross-tenant aggregates
# ---------------------------------------------------------------------------
def test_canary_list_and_stats_are_filtered_per_tenant(bound_client):
    state = bound_client.app.state.agentgate
    state.gateway.canary.set("acme", "acme-ft-1", 25, provider="finetuned", actor="test")
    bound_client.post("/gateway/chat", json={"tenant": "acme", "user_message": "hi"}, headers=ACME)
    bound_client.post("/gateway/chat", json={"tenant": "globex", "user_message": "hi"}, headers=GLOBEX)

    canary_globex = bound_client.get("/finetuning/canary", headers=GLOBEX).json()["canary"]
    assert canary_globex == []
    canary_acme = bound_client.get("/finetuning/canary", headers=ACME).json()["canary"]
    assert [c["tenant"] for c in canary_acme] == ["acme"]
    assert bound_client.get("/finetuning/canary").status_code == 401
    canary_admin = bound_client.get("/finetuning/canary", headers=ADMIN).json()["canary"]
    assert [c["tenant"] for c in canary_admin] == ["acme"]

    stats = bound_client.get("/gateway/stats", headers=ACME).json()
    assert stats["tenant_view"] == "acme"
    assert {g["tenant"] for g in stats["groups"]} == {"acme"}
    assert {c["tenant"] for c in stats["canary"]} == {"acme"}
    assert {t["tenant"] for t in stats["rate_limiter"]["tenants"]} <= {"acme"}
    assert bound_client.get("/gateway/stats").status_code == 401
    admin_stats = bound_client.get("/gateway/stats", headers=ADMIN).json()
    assert {g["tenant"] for g in admin_stats["groups"]} == {"acme", "globex"}


# ---------------------------------------------------------------------------
# Surveys: no CSAT poisoning across tenants
# ---------------------------------------------------------------------------
def test_survey_submission_is_tenant_bound(bound_client):
    payload = {"tenant": "acme", "conversation_id": "c1", "csat": 1, "feedback_text": "awful"}
    assert bound_client.post("/surveys", json=payload).status_code == 401
    assert bound_client.post("/surveys", json=payload, headers=GLOBEX).status_code == 404
    own = bound_client.post("/surveys", json=payload, headers=ACME)
    assert own.status_code == 201
    summary = bound_client.get("/surveys/summary", params={"tenant": "acme"}, headers=ADMIN)
    assert summary.json()["count"] == 1


# ---------------------------------------------------------------------------
# MCP handlers under a tenant binding
# ---------------------------------------------------------------------------
def test_mcp_handlers_refuse_other_tenants_when_bound():
    state = build_state()
    added = mcp_handlers.kb_add_article(
        "globex", "Globex Secret", "Globex-only content.", state=state, bound_tenant="acme"
    )
    assert added["error"] == "tenant_not_authorized"
    # Nothing was written under globex by the refused call.
    assert mcp_handlers.kb_list_articles("globex", state=state)["articles"] == []
    chat = mcp_handlers.gateway_chat("globex", "hi", state=state, bound_tenant="acme")
    assert chat["error"] == "tenant_not_authorized"
    query = mcp_handlers.rag_query("globex", "anything?", state=state, bound_tenant="acme")
    assert query["error"] == "tenant_not_authorized"
    # The bound tenant itself works normally.
    ok = mcp_handlers.kb_add_article(
        "acme", "Acme Note", "Acme-only content.", state=state, bound_tenant="acme"
    )
    assert ok["tenant"] == "acme"
    assert len(mcp_handlers.kb_list_articles("acme", state=state, bound_tenant="acme")["articles"]) == 1


def test_mcp_bound_tenant_from_env():
    assert mcp_handlers.bound_tenant_from_env({"AGENTGATE_MCP_TENANT": " acme "}) == "acme"
    assert mcp_handlers.bound_tenant_from_env({}) is None
    assert mcp_handlers.bound_tenant_from_env({"AGENTGATE_MCP_TENANT": " "}) is None


# ---------------------------------------------------------------------------
# Demo posture pinned: no tenant keys -> open, as documented
# ---------------------------------------------------------------------------
def test_demo_mode_without_tenant_keys_stays_open(open_client):
    # This test pins the *documented* demo posture (SECURITY.md,
    # ADR 0015): without AGENTGATE_TENANT_KEYS the tenant is a
    # routing label, not a credential boundary. If this test ever
    # needs to change, the docs must change in the same commit.
    _seed = open_client.post(
        "/prompts",
        json={"tenant": "acme", "name": "greeter", "template": "Hello {{name}}", "note": "v1"},
    )
    assert _seed.status_code == 201
    assert open_client.get("/prompts/acme/greeter").status_code == 200
    chat = open_client.post("/gateway/chat", json={"tenant": "globex", "user_message": "hi"})
    assert chat.status_code == 200
    assert open_client.get("/gateway/stats").status_code == 200
