"""Langfuse hooks: hard-off without env vars, wired with them.

The fake handler/client classes keep this fully offline — no Langfuse
server is contacted in tests.
"""
import app.observability as obs


def _reset(monkeypatch):
    monkeypatch.setattr(obs, "_langfuse_client", None)
    monkeypatch.setattr(obs, "_langfuse_callback", None)
    monkeypatch.setattr(obs, "_langfuse_resolved", False)


def test_langfuse_fully_off_without_env(monkeypatch):
    _reset(monkeypatch)
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)
    assert obs.langfuse_enabled() is False
    assert obs.get_langfuse_client() is None
    assert obs.get_langfuse_callback() is None
    assert obs.langchain_config() == {}
    assert obs.langchain_config("trace-1") == {"metadata": {"trace_id": "trace-1"}}
    with obs.trace_span("gateway.chat", tenant="t") as span:
        assert span is None


def test_langfuse_callback_attached_when_configured(monkeypatch):
    _reset(monkeypatch)
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-test")

    class FakeHandler:
        pass

    monkeypatch.setattr("langfuse.langchain.CallbackHandler", FakeHandler)
    assert obs.langfuse_enabled() is True
    handler = obs.get_langfuse_callback()
    assert isinstance(handler, FakeHandler)
    config = obs.langchain_config("trace-9")
    assert config["callbacks"] == [handler]
    assert config["metadata"] == {"trace_id": "trace-9"}


def test_trace_span_noop_when_client_unavailable(monkeypatch):
    _reset(monkeypatch)
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-test")
    # Even with keys set, a client that fails to construct must never
    # break the product path — the span degrades to a no-op.
    monkeypatch.setattr(obs, "_langfuse_resolved", True)
    monkeypatch.setattr(obs, "_langfuse_client", None)
    with obs.trace_span("gateway.chat") as span:
        assert span is None
