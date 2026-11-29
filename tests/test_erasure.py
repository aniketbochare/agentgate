"""Tenant erasure (ADR 0017, gap G-3).

The claim under test: one admin operation removes a tenant from
every store — vector store/KB, prompts, surveys (memory *and* the
durable sink), agent threads, response cache, canary config,
fine-tuning registry, dataset artifacts — while the other tenant's
data stays byte-identical, the ledger is retained but anonymized,
an audit record with counts (and no tenant content) is written,
partial failures are reported as partial, and nobody but the
fail-closed admin gate can invoke it: not anonymous callers, not
tenant principals, and not anyone when no admin key is configured.
"""
import json
from dataclasses import asdict

import pytest
from fastapi.testclient import TestClient

from app.agents.graph import GraphResumeError
from app.finetuning import ModelRegistry
from app.main import create_app
from app.surveys import JsonlSurveySink, SurveyService
from app.gateway import Gateway, MockProvider
from app.surveys import LexiconSentimentScorer

ADMIN_KEY = "admin-key-999"
ADMIN = {"Authorization": f"Bearer {ADMIN_KEY}"}
ACME_KEY = "acme-key-111"
ACME = {"Authorization": f"Bearer {ACME_KEY}"}
ANGRY = "I am furious, I want to cancel my account and speak to a human"
ACME_SECRET = "ACME-SECRET-GREETING"
ACME_FEEDBACK = "acme private feedback about the refund"


def _seed_tenant(client: TestClient, tenant: str, marker: str):
    resp = client.post(
        "/prompts",
        json={"tenant": tenant, "name": "greeter", "template": f"{marker} GREETING {{{{name}}}}", "note": "v1"},
        headers=ADMIN,
    )
    assert resp.status_code == 201
    resp = client.post(
        "/rag/articles",
        json={"tenant": tenant, "title": f"{tenant} Refunds", "text": f"{tenant} refunds take 9 days."},
        headers=ADMIN,
    )
    assert resp.status_code == 201
    resp = client.post(
        "/surveys",
        json={
            "tenant": tenant,
            "conversation_id": f"conv-{tenant}",
            "csat": 5,
            "feedback_text": f"{tenant} private feedback about the refund",
            "resolved_confirmed": True,
        },
    )
    assert resp.status_code == 201
    resp = client.post(
        "/finetuning/models",
        json={
            "tenant": tenant,
            "model_id": f"{tenant}-model",
            "base_model": "base-1",
            "adapter_uri": f"file:///adapters/{tenant}",
            "dataset_hash": "abc123",
        },
        headers=ADMIN,
    )
    assert resp.status_code == 201


@pytest.fixture()
def seeded(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTGATE_API_KEY", ADMIN_KEY)
    monkeypatch.setenv("FINETUNING_REGISTRY_PATH", str(tmp_path / "registry.json"))
    monkeypatch.setenv("ERASURE_AUDIT_PATH", str(tmp_path / "erasure-audit.jsonl"))
    monkeypatch.setenv("SURVEY_JSONL_PATH", str(tmp_path / "surveys.jsonl"))
    monkeypatch.delenv("AGENTGATE_TENANT_KEYS", raising=False)
    app = create_app()
    client = TestClient(app)
    st = app.state.agentgate

    _seed_tenant(client, "acme", "ACME-SECRET")
    _seed_tenant(client, "globex", "GLOBEX")
    # An ingested (non-KB) document for acme: only the store's own
    # document index knows about it — erasure must find it there.
    resp = client.post(
        "/rag/ingest",
        json={"tenant": "acme", "documents": [{"id": "acme-handbook", "title": "Handbook", "text": "Acme handbook: escalate billing disputes to tier two."}]},
        headers=ADMIN,
    )
    assert resp.status_code == 201
    # Chats: ledger entries for both tenants + a cache entry for acme.
    chat_body = {"tenant": "acme", "user_message": "How do refunds work?"}
    assert client.post("/gateway/chat", json=chat_body).status_code == 200
    assert client.post("/gateway/chat", json=chat_body).json()["cache_hit"] is True
    assert client.post("/gateway/chat", json={"tenant": "globex", "user_message": "hello"}).status_code == 200
    # Canary configs for both tenants.
    st.gateway.canary.set("acme", "acme-model", 50, actor="test")
    st.gateway.canary.set("globex", "globex-model", 50, actor="test")
    # Paused agent threads for both tenants.
    acme_thread = st.agent_graph.run("acme", ANGRY)["thread_id"]
    globex_thread = st.agent_graph.run("globex", ANGRY)["thread_id"]
    # Dataset artifacts on disk for both tenants.
    for tenant in ("acme", "globex"):
        d = tmp_path / tenant
        d.mkdir()
        (d / "train.jsonl").write_text('{"messages": []}\n', encoding="utf-8")
        (d / "manifest.json").write_text("{}\n", encoding="utf-8")
    return {
        "client": client,
        "st": st,
        "tmp_path": tmp_path,
        "acme_thread": acme_thread,
        "globex_thread": globex_thread,
    }


def _globex_snapshot(env) -> str:
    client, st = env["client"], env["st"]
    snapshot = {
        "prompt": client.get("/prompts/globex/greeter", headers=ADMIN).json(),
        "articles": client.get("/rag/articles", params={"tenant": "globex"}).json(),
        "survey_summary": client.get("/surveys/summary", params={"tenant": "globex"}, headers=ADMIN).json(),
        "survey_records": st.surveys.list("globex"),
        "models": client.get("/finetuning/models", params={"tenant": "globex"}).json(),
        "ledger": [asdict(e) for e in st.gateway.ledger if e.tenant == "globex"],
        "canary": st.gateway.canary.get("globex").as_dict(),
        "thread_tenant": st.agent_graph.thread_tenant(env["globex_thread"]),
    }
    return json.dumps(snapshot, sort_keys=True, default=str)


def test_erasure_removes_acme_everywhere_and_leaves_globex_byte_identical(seeded):
    client, st, tmp_path = seeded["client"], seeded["st"], seeded["tmp_path"]
    globex_before = _globex_snapshot(seeded)
    acme_ledger_before = sum(1 for e in st.gateway.ledger if e.tenant == "acme")
    assert acme_ledger_before >= 1

    resp = client.post("/admin/tenants/acme/erase", headers=ADMIN)
    assert resp.status_code == 200
    report = resp.json()
    assert report["status"] == "complete"
    assert report["audit"]["written"] is True
    stores = report["stores"]
    assert stores["vector_store"]["documents_removed"] >= 2  # KB article + ingested handbook
    assert stores["vector_store"]["kb_articles_removed"] == 1
    assert stores["prompts"]["records_removed"] == 1
    assert stores["surveys"]["records_removed"] == 1
    assert stores["agent_threads"]["threads_removed"] == 1
    assert stores["agent_threads"]["checkpoints_deleted"] == 1
    assert stores["response_cache"]["entries_removed"] >= 1
    assert stores["canary_config"]["configs_removed"] == 1
    assert stores["finetuning_registry"]["models_removed"] == 1
    assert stores["dataset_artifacts"]["files_removed"] == 2
    assert stores["ledger"]["entries_anonymized"] == acme_ledger_before
    # The ledger at this instant: retained, anonymized. (The
    # verification calls below are *new* activity by a tenant named
    # acme — they ledger fresh entries, which is correct: erasure
    # removes what existed, it does not ban the name.)
    assert not any(e.tenant == "acme" for e in st.gateway.ledger)
    assert sum(1 for e in st.gateway.ledger if e.tenant == "erased") == acme_ledger_before

    # --- acme leaves no retrievable residue -------------------------
    assert client.get("/prompts/acme/greeter", headers=ADMIN).status_code == 404
    assert client.get("/rag/articles", params={"tenant": "acme"}).json()["articles"] == []
    rag = client.post("/rag/query", json={"tenant": "acme", "question": "how long do refunds take?"})
    assert rag.status_code == 200
    assert not any("acme" in s["doc_id"] for s in rag.json()["sources"])
    assert client.get("/surveys/summary", params={"tenant": "acme"}, headers=ADMIN).json()["count"] == 0
    assert client.get("/finetuning/models", params={"tenant": "acme"}).json()["models"] == []
    assert st.gateway.canary.get("acme") is None
    assert st.agent_graph.thread_tenant(seeded["acme_thread"]) is None
    with pytest.raises(GraphResumeError):
        st.agent_graph.resume(seeded["acme_thread"], True, tenant="acme")
    # The cached answer is gone: the identical chat is a miss now.
    again = client.post("/gateway/chat", json={"tenant": "acme", "user_message": "How do refunds work?"})
    assert again.json()["cache_hit"] is False
    # Registry on disk agrees.
    assert ModelRegistry(tmp_path / "registry.json").list("acme") == []
    # Dataset directory is gone; globex's survives.
    assert not (tmp_path / "acme").exists()
    assert (tmp_path / "globex" / "train.jsonl").exists()
    # The survey sink cannot resurrect acme on a rebuild.
    rebuilt = SurveyService(
        gateway=Gateway(providers={"mock": MockProvider()}),
        scorer=LexiconSentimentScorer(),
        sink=JsonlSurveySink(tmp_path / "surveys.jsonl"),
    )
    assert rebuilt.list("acme") == []
    assert len(rebuilt.list("globex")) == 1

    # --- globex is byte-identical -----------------------------------
    assert _globex_snapshot(seeded) == globex_before

    # --- the audit record: counts, no content ------------------------
    lines = (tmp_path / "erasure-audit.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    audit = json.loads(lines[0])
    assert audit["tenant"] == "acme"
    assert audit["status"] == "complete"
    assert audit["stores"]["surveys"]["removed"] == 1
    raw = lines[0]
    assert ACME_SECRET not in raw
    assert ACME_FEEDBACK not in raw
    assert "acme-model" not in raw  # model ids are not in the durable record


def test_erasure_partial_failure_is_reported_not_hidden(seeded, monkeypatch):
    client, st = seeded["client"], seeded["st"]

    def boom(tenant):
        raise RuntimeError("prompt store is on fire")

    monkeypatch.setattr(st.prompts, "purge_tenant", boom)
    resp = client.post("/admin/tenants/acme/erase", headers=ADMIN)
    assert resp.status_code == 200
    report = resp.json()
    assert report["status"] == "partial"
    assert report["stores"]["prompts"]["status"] == "failed"
    # The failure did not stop the other stores being purged.
    assert report["stores"]["surveys"]["records_removed"] == 1
    assert report["stores"]["finetuning_registry"]["models_removed"] == 1
    audit = json.loads((seeded["tmp_path"] / "erasure-audit.jsonl").read_text().strip().splitlines()[0])
    assert audit["status"] == "partial"


def test_erasure_requires_the_admin_gate(seeded):
    client = seeded["client"]
    # Anonymous, with an admin key configured.
    assert client.post("/admin/tenants/acme/erase").status_code == 401
    # A wrong key.
    assert (
        client.post("/admin/tenants/acme/erase", headers={"Authorization": "Bearer nope"}).status_code == 401
    )


def test_erasure_fails_closed_with_no_admin_key_configured(monkeypatch, tmp_path):
    monkeypatch.delenv("AGENTGATE_API_KEY", raising=False)
    monkeypatch.setenv("ERASURE_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    client = TestClient(create_app())
    # Demo mode opens other writes — erasure is NOT one of them.
    assert client.post("/admin/tenants/acme/erase").status_code == 401


def test_tenant_principal_cannot_erase_itself_or_others(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENTGATE_API_KEY", ADMIN_KEY)
    monkeypatch.setenv("AGENTGATE_TENANT_KEYS", f"acme={ACME_KEY}")
    monkeypatch.setenv("ERASURE_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    client = TestClient(create_app())
    assert client.post("/admin/tenants/acme/erase", headers=ACME).status_code == 401
    assert client.post("/admin/tenants/globex/erase", headers=ACME).status_code == 401
    # And the admin still can.
    assert client.post("/admin/tenants/acme/erase", headers=ADMIN).status_code == 200
