"""Inference & MLOps (ADR 0014): the self-hosted vLLM route, canary
rollouts for promoted models, and streamed-call accounting.

Everything runs offline. The vLLM server is faked at the httpx layer
(the provider speaks the OpenAI wire shape, so the fake is an
OpenAI-shaped response); canary behaviour is exercised against the
mock provider with distinguishable model names. No GPU, no vLLM
process, no network — live serving is a runbook step, stated as such
in the ADR.
"""
import contextlib
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app.finetuning import ModelRegistry
from app.finetuning.serving import install_promoted_routes
from app.gateway import Gateway, Message, MockProvider, Route
from app.gateway.canary import CanaryManager, bucket_for
from app.gateway.models import price_for
from app.gateway.providers import SelfHostedProvider, build_providers
from app.main import create_app
from app.metrics import MetricsRegistry

MSGS = [Message(role="user", content="How do I reset my password?")]
BASE_MODEL = "Qwen/Qwen2.5-3B-Instruct"
MODEL_ID = "agentgate-slm-qwen2.5-3b-lora-v1"
VLLM_URL = "http://localhost:8001/v1"

KEY_VARS = (
    "GEMINI_API_KEY", "GOOGLE_API_KEY", "ANTHROPIC_API_KEY", "XAI_API_KEY",
    "OPENAI_API_KEY", "GROQ_API_KEY", "FIREWORKS_API_KEY", "NEBIUS_API_KEY",
    "TOGETHER_API_KEY", "GOOGLE_CLOUD_PROJECT", "VERTEXAI_PROJECT",
    "OLLAMA_HOST", "VLLM_BASE_URL", "VLLM_API_KEY", "AGENTGATE_SELF_HOSTED_MODEL",
)


def _clear_env(monkeypatch):
    for var in KEY_VARS:
        monkeypatch.delenv(var, raising=False)


# ---------------------------------------------------------------------------
# Fake OpenAI-shaped transport for the self-hosted provider
# ---------------------------------------------------------------------------
class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


def _completion_payload(text="served by our own GPU", prompt_tokens=1000, completion_tokens=1000):
    return {
        "choices": [{"message": {"content": text}}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens},
    }


@pytest.fixture()
def fake_vllm(monkeypatch):
    """httpx.post faked to a vLLM-shaped endpoint; records requests."""
    calls = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append({"url": url, "headers": headers, "json": json})
        return _FakeResponse(_completion_payload())

    monkeypatch.setattr(httpx, "post", fake_post)
    return calls


# ---------------------------------------------------------------------------
# Self-hosted provider + route
# ---------------------------------------------------------------------------
def test_selfhosted_provider_joins_only_with_vllm_base_url(monkeypatch):
    _clear_env(monkeypatch)
    assert "selfhosted" not in build_providers()
    monkeypatch.setenv("VLLM_BASE_URL", VLLM_URL)
    providers = build_providers()
    provider = providers["selfhosted"]
    assert isinstance(provider, SelfHostedProvider)
    assert provider.URL == VLLM_URL + "/chat/completions"
    # Keyless by default: vLLM's documented placeholder bearer.
    assert provider.api_key == "EMPTY"
    monkeypatch.setenv("VLLM_API_KEY", "vllm-key")
    assert build_providers()["selfhosted"].api_key == "vllm-key"


def test_selfhosted_route_serves_and_ledgers_at_the_modelled_estimate(fake_vllm):
    gateway = Gateway(
        providers={"selfhosted": SelfHostedProvider(VLLM_URL), "mock": MockProvider()}
    )
    route = gateway.route_for("self-hosted")
    assert route.primary == ("selfhosted", BASE_MODEL)

    completion = gateway.chat("self-hosted", MSGS)
    assert completion.provider == "selfhosted" and completion.model == BASE_MODEL
    assert completion.text == "served by our own GPU"
    # The request went to our endpoint with a bearer header.
    assert fake_vllm[0]["url"] == VLLM_URL + "/chat/completions"
    assert fake_vllm[0]["headers"]["Authorization"].startswith("Bearer ")
    # Ledger: one ok entry, priced at the modelled estimate —
    # 1000 in + 1000 out at $0.05/1M each way.
    entry = gateway.ledger[-1]
    assert entry.ok and entry.provider == "selfhosted" and entry.model == BASE_MODEL
    assert entry.cost_usd == pytest.approx(price_for("selfhosted", BASE_MODEL, 1000, 1000))
    assert entry.cost_usd == pytest.approx(0.0001)


def test_selfhosted_stream_is_ledgered_from_the_final_usage_chunk(monkeypatch):
    lines = [
        'data: {"choices": [{"delta": {"content": "served "}}]}',
        'data: {"choices": [{"delta": {"content": "by vLLM"}}]}',
        'data: {"choices": [], "usage": {"prompt_tokens": 40, "completion_tokens": 9}}',
        "data: [DONE]",
    ]

    class _Stream:
        def raise_for_status(self):
            pass

        def iter_lines(self):
            return iter(lines)

    @contextlib.contextmanager
    def fake_stream(method, url, headers=None, json=None, timeout=None):
        yield _Stream()

    monkeypatch.setattr(httpx, "stream", fake_stream)
    gateway = Gateway(
        providers={"selfhosted": SelfHostedProvider(VLLM_URL), "mock": MockProvider()}
    )
    events = list(gateway.chat_stream("self-hosted", MSGS))
    assert "".join(e["text"] for e in events if e["type"] == "token") == "served by vLLM"
    done = events[-1]
    assert done["type"] == "done" and done["provider"] == "selfhosted"
    # Usage came from the stream's final usage chunk, not estimates.
    assert done["tokens_in"] == 40 and done["tokens_out"] == 9
    entry = gateway.ledger[-1]
    assert entry.ok and entry.provider == "selfhosted"
    assert entry.tokens_in == 40 and entry.tokens_out == 9
    assert entry.cost_usd == pytest.approx(price_for("selfhosted", BASE_MODEL, 40, 9))


# ---------------------------------------------------------------------------
# Canary bucketing
# ---------------------------------------------------------------------------
def test_bucket_for_is_deterministic_and_bounded():
    seen = {bucket_for("acme", MODEL_ID, "conv-1") for _ in range(50)}
    assert len(seen) == 1
    assert 0 <= seen.pop() <= 99
    # A different model over the same conversations buckets independently.
    assert any(
        bucket_for("acme", MODEL_ID, f"conv-{i}") != bucket_for("acme", "other-model", f"conv-{i}")
        for i in range(20)
    )


def test_canary_decide_distribution_and_edges():
    manager = CanaryManager()
    manager.set("acme", MODEL_ID, 50, provider="finetuned")
    arms = [manager.decide("acme", f"conv-{i}").arm for i in range(2000)]
    share = arms.count("canary") / len(arms)
    assert 0.4 < share < 0.6
    # Same key, same arm — across calls and across manager instances.
    twin = CanaryManager()
    twin.set("acme", MODEL_ID, 50, provider="finetuned")
    assert all(
        manager.decide("acme", f"conv-{i}").arm == twin.decide("acme", f"conv-{i}").arm
        for i in range(100)
    )
    # Edges: 0% is a standing rollback (decision exists, arm never
    # canary); 100% is the completed rollout.
    manager.set("acme", MODEL_ID, 0, provider="finetuned")
    assert all(manager.decide("acme", f"conv-{i}").arm == "incumbent" for i in range(200))
    manager.set("acme", MODEL_ID, 100, provider="finetuned")
    assert all(manager.decide("acme", f"conv-{i}").arm == "canary" for i in range(200))
    # Tenant scoping: no config, no decision.
    assert manager.decide("globex", "conv-1") is None


def test_canary_percent_is_validated():
    manager = CanaryManager()
    for bad in (-1, 101, 5.5, "50"):
        with pytest.raises(ValueError):
            manager.set("acme", MODEL_ID, bad)


# ---------------------------------------------------------------------------
# Canary behaviour in the gateway
# ---------------------------------------------------------------------------
def _canary_gateway(percent, hop=("mock", "mock-canary"), metrics=None):
    gateway = Gateway(
        providers={"mock": MockProvider()},
        routes={"*": Route(primary=("mock", "mock-1"))},
        metrics=metrics,
    )
    gateway.canary.set("acme", hop[1], percent, provider=hop[0])
    return gateway


def test_gateway_splits_traffic_by_bucket_and_is_stable_per_conversation():
    gateway = _canary_gateway(50)
    served = {}
    for i in range(200):
        key = f"conv-{i}"
        served[key] = gateway.chat("acme", MSGS, bucket_key=key).model
    assert set(served.values()) == {"mock-canary", "mock-1"}
    share = list(served.values()).count("mock-canary") / len(served)
    assert 0.3 < share < 0.7
    # Stability: re-asking the same conversations repeats the split.
    for key, model in served.items():
        assert gateway.chat("acme", MSGS, bucket_key=key).model == model
    # Other tenants are untouched by acme's canary.
    assert gateway.chat("globex", MSGS, bucket_key="conv-1").model == "mock-1"


def test_canary_rollback_is_a_config_flip():
    gateway = _canary_gateway(100)
    assert gateway.chat("acme", MSGS, bucket_key="conv-1").model == "mock-canary"
    gateway.canary.set("acme", "mock-canary", 0, provider="mock")
    assert gateway.chat("acme", MSGS, bucket_key="conv-1").model == "mock-1"
    gateway.canary.clear("acme")
    assert gateway.canary.decide("acme", "conv-1") is None
    assert gateway.chat("acme", MSGS, bucket_key="conv-1").model == "mock-1"


def test_canary_failure_falls_back_and_arms_are_labelled_in_metrics():
    registry = MetricsRegistry()
    gateway = _canary_gateway(100, hop=("mock", "mock-unstable"), metrics=registry)
    completion = gateway.chat("acme", MSGS, bucket_key="conv-1")
    assert completion.model == "mock-1"  # the incumbent absorbed it
    labels = {"tenant": "acme", "model": "mock-unstable"}
    # The failed canary hop (retried once) is canary-arm error; the
    # rescue is an incumbent-arm success.
    assert registry.counter_value(
        "agentgate_canary_requests_total", {**labels, "arm": "canary", "outcome": "error"}
    ) >= 1
    assert registry.counter_value(
        "agentgate_canary_requests_total", {**labels, "arm": "incumbent", "outcome": "ok"}
    ) == 1
    assert "agentgate_canary_requests_total" in registry.render()


def test_canary_arm_bypasses_the_response_cache():
    gateway = _canary_gateway(0)
    first = gateway.chat("acme", MSGS, cache_key="k1", bucket_key="conv-1")
    assert first.model == "mock-1"
    # The incumbent answer is now cached under k1; a canary-bucketed
    # repeat must still reach the canary model, not the cache.
    gateway.canary.set("acme", "mock-canary", 100, provider="mock")
    canaried = gateway.chat("acme", MSGS, cache_key="k1", bucket_key="conv-1")
    assert canaried.model == "mock-canary" and not canaried.cached
    # And the canary answer must not overwrite the incumbent's entry.
    gateway.canary.set("acme", "mock-canary", 0, provider="mock")
    again = gateway.chat("acme", MSGS, cache_key="k1", bucket_key="conv-1")
    assert again.model == "mock-1" and again.cached


def test_streamed_canary_call_is_ledgered_with_the_canary_model():
    gateway = _canary_gateway(100)
    events = list(gateway.chat_stream("acme", MSGS, bucket_key="conv-1"))
    assert events[-1]["type"] == "done" and events[-1]["model"] == "mock-canary"
    entry = gateway.ledger[-1]
    assert entry.ok and entry.model == "mock-canary"


# ---------------------------------------------------------------------------
# Serving install: canary wiring + the VLLM_BASE_URL reconciliation
# ---------------------------------------------------------------------------
@pytest.fixture()
def registry(tmp_path):
    return ModelRegistry(tmp_path / "registry.json")


def _promote(registry, tenant="acme"):
    registry.register(
        tenant, MODEL_ID, base_model=BASE_MODEL,
        adapter_uri=f"file:///adapters/{MODEL_ID}", dataset_hash="d" * 64, actor="op",
    )
    registry.record_eval(
        tenant, MODEL_ID,
        base_scores={"faithfulness": 0.9}, candidate_scores={"faithfulness": 0.9},
        deltas={"faithfulness": 0.0}, passed=True, actor="eval-job",
    )
    registry.promote(tenant, MODEL_ID, actor="op")


def test_install_with_canary_uses_vllm_endpoint_and_leaves_the_route_alone(registry):
    _promote(registry)
    gateway = Gateway(providers={"mock": MockProvider()})
    env = {"VLLM_BASE_URL": VLLM_URL, "FINETUNED_CANARY_PERCENT": "5"}
    installed = install_promoted_routes(gateway, registry=registry, env=env, canary=gateway.canary)
    assert installed == [{"tenant": "acme", "model_id": MODEL_ID, "canary_percent": 5}]
    # The finetuned provider fell back to the vLLM endpoint — one
    # process serves base + adapters.
    assert gateway.providers["finetuned"].URL == VLLM_URL + "/chat/completions"
    # The route is untouched: traffic shaping is the canary's job.
    assert gateway.route_for("acme").primary == ("mock", "mock-1")
    config = gateway.canary.get("acme")
    assert config.percent == 5 and config.model_id == MODEL_ID and config.provider == "finetuned"


def test_install_with_canary_defaults_to_full_rollout_and_explicit_url_wins(registry):
    _promote(registry)
    gateway = Gateway(providers={"mock": MockProvider()})
    env = {"VLLM_BASE_URL": "http://vllm:8000/v1", "FINETUNED_MODEL_BASE_URL": "http://hosted:9000/v1"}
    installed = install_promoted_routes(gateway, registry=registry, env=env, canary=gateway.canary)
    assert installed[0]["canary_percent"] == 100
    # An explicit fine-tuned endpoint beats the shared vLLM one.
    assert gateway.providers["finetuned"].URL == "http://hosted:9000/v1/chat/completions"


# ---------------------------------------------------------------------------
# API: canary writes are promotion-gated, fail closed
# ---------------------------------------------------------------------------
@pytest.fixture()
def canary_app(monkeypatch, tmp_path):
    """An app whose acme tenant has a promoted, served model."""
    monkeypatch.setenv("FINETUNING_REGISTRY_PATH", str(tmp_path / "registry.json"))
    monkeypatch.setenv("AGENTGATE_API_KEY", API_KEY)
    monkeypatch.setenv("FINETUNED_MODEL_BASE_URL", VLLM_URL)
    app = create_app()
    st = app.state.agentgate
    _promote(st.finetuning_registry)
    install_promoted_routes(
        st.gateway, registry=st.finetuning_registry,
        env={"FINETUNED_MODEL_BASE_URL": VLLM_URL}, canary=st.gateway.canary,
    )
    return app


API_KEY = "canary-key"
AUTH = {"Authorization": "Bearer " + API_KEY}
CANARY_URL = f"/finetuning/models/{MODEL_ID}/canary"


def test_api_canary_set_list_and_clear(canary_app):
    client = TestClient(canary_app)
    # Writes fail closed behind the promotion key.
    assert client.post(CANARY_URL, json={"tenant": "acme", "percent": 5}).status_code == 401
    created = client.post(CANARY_URL, json={"tenant": "acme", "percent": 5}, headers=AUTH)
    assert created.status_code == 200
    assert created.json()["percent"] == 5 and created.json()["model_id"] == MODEL_ID
    listed = client.get("/finetuning/canary", params={"tenant": "acme"})
    assert [c["percent"] for c in listed.json()["canary"]] == [5]
    # Rollback by percent, then clear entirely — both gated.
    rolled = client.post(CANARY_URL, json={"tenant": "acme", "percent": 0}, headers=AUTH)
    assert rolled.json()["percent"] == 0
    assert client.request("DELETE", CANARY_URL, params={"tenant": "acme"}).status_code == 401
    cleared = client.request("DELETE", CANARY_URL, params={"tenant": "acme"}, headers=AUTH)
    assert cleared.json()["cleared"] is True
    assert client.get("/finetuning/canary").json()["canary"] == []


def test_api_canary_requires_a_promoted_served_model(canary_app):
    client = TestClient(canary_app)
    st = canary_app.state.agentgate
    st.finetuning_registry.register(
        "acme", "candidate-model", base_model=BASE_MODEL,
        adapter_uri="file:///adapters/c", dataset_hash="d" * 64, actor="op",
    )
    # A candidate cannot take traffic.
    resp = client.post(
        "/finetuning/models/candidate-model/canary",
        json={"tenant": "acme", "percent": 5}, headers=AUTH,
    )
    assert resp.status_code == 409
    # Another tenant's model is not even confirmable.
    resp = client.post(CANARY_URL, json={"tenant": "globex", "percent": 5}, headers=AUTH)
    assert resp.status_code == 404
    # Percent is range-checked by the request model.
    resp = client.post(CANARY_URL, json={"tenant": "acme", "percent": 101}, headers=AUTH)
    assert resp.status_code == 422


def test_api_canary_fails_closed_without_an_api_key(monkeypatch, tmp_path):
    monkeypatch.setenv("FINETUNING_REGISTRY_PATH", str(tmp_path / "registry.json"))
    monkeypatch.delenv("AGENTGATE_API_KEY", raising=False)
    client = TestClient(create_app())
    # Even in open demo mode, canary writes refuse: no key configured.
    resp = client.post(CANARY_URL, json={"tenant": "acme", "percent": 5})
    assert resp.status_code == 401
