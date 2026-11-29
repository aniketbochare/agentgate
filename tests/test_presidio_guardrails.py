"""Presidio PII path: blocking detections, engine selection, fallback.

Presidio itself is an optional extra and is NOT installed in the test
environment — these tests inject a fake with the AnalyzerEngine.analyze
shape, which is exactly the seam the implementation is written against.
The one test that exercises the real resolution path asserts the
fallback that must occur when the package is absent.
"""
import importlib.util
import re
import types

import pytest
from fastapi.testclient import TestClient

from app.gateway import Message
from app.guardrails import GuardrailScreen
from app.main import create_app

_SSN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_CARD = re.compile(r"\b\d{4}([ -])\d{4}\1\d{4}\1\d{4}\b")


class FakeAnalyzer:
    """Presidio-shaped fake: finds SSNs and grouped card numbers and
    names their entity types, like the real recognisers do."""

    def __init__(self):
        self.calls: list[dict] = []

    def analyze(self, text, entities=None, language="en"):
        self.calls.append({"text": text, "entities": entities, "language": language})
        results = []
        for m in _SSN.finditer(text):
            results.append(
                types.SimpleNamespace(entity_type="US_SSN", start=m.start(), end=m.end(), score=0.85)
            )
        for m in _CARD.finditer(text):
            results.append(
                types.SimpleNamespace(entity_type="CREDIT_CARD", start=m.start(), end=m.end(), score=0.9)
            )
        wanted = set(entities or [])
        return [r for r in results if r.entity_type in wanted]


def presidio_screen(analyzer=None):
    return GuardrailScreen(pii_engine="presidio", analyzer=analyzer or FakeAnalyzer())


def test_presidio_ssn_blocks_with_presidio_rule_id():
    result = presidio_screen().screen([Message(role="user", content="My SSN is 123-45-6789")])
    assert result.blocked
    assert result.blocking_rule == "PII_PRESIDIO.US_SSN"


def test_presidio_credit_card_blocks_with_presidio_rule_id():
    result = presidio_screen().screen(
        [Message(role="user", content="Charge 4242 4242 4242 4242 please")]
    )
    assert result.blocked
    assert result.blocking_rule == "PII_PRESIDIO.CREDIT_CARD"


def test_presidio_clean_input_passes_and_analyzer_is_asked_for_blocking_entities():
    analyzer = FakeAnalyzer()
    result = presidio_screen(analyzer).screen(
        [Message(role="user", content="How long do I have to get a refund?")]
    )
    assert not result.blocked
    assert analyzer.calls[0]["entities"] == ["US_SSN", "CREDIT_CARD"]
    assert analyzer.calls[0]["language"] == "en"


def test_presidio_engine_selected_by_env(monkeypatch):
    monkeypatch.setenv("GUARDRAILS_PII", "presidio")
    screen = GuardrailScreen(analyzer=FakeAnalyzer())
    assert screen.pii_engine == "presidio"
    assert screen.pii_engine_active == "presidio"
    assert screen.stats()["pii_engine_requested"] == "presidio"
    assert screen.stats()["pii_engine_active"] == "presidio"


def test_rules_engine_unchanged_by_default():
    screen = GuardrailScreen()
    assert screen.pii_engine == "rules"
    result = screen.screen([Message(role="user", content="My SSN is 123-45-6789")])
    assert not result.blocked  # rules path redacts, it does not block
    assert result.redaction_rules == ["pii.ssn"]


@pytest.mark.skipif(
    importlib.util.find_spec("presidio_analyzer") is not None,
    reason="presidio-analyzer is installed here; the fallback path only exists without it",
)
def test_presidio_requested_but_not_installed_falls_back_to_rules_loudly():
    screen = GuardrailScreen(pii_engine="presidio")
    result = screen.screen([Message(role="user", content="My SSN is 123-45-6789")])
    # The screen keeps screening: rules redact the SSN, nothing blocks,
    # and the stats say plainly that the requested engine is not active.
    assert not result.blocked
    assert "123-45-6789" not in result.messages[0].content
    assert screen.pii_engine_active == "rules"
    assert screen.stats()["pii_engine_requested"] == "presidio"
    assert screen.stats()["pii_engine_active"] == "rules"


def test_presidio_block_surfaces_as_http_400_with_rule_id():
    app = create_app()
    app.state.agentgate.guardrails = presidio_screen()
    client = TestClient(app)
    resp = client.post(
        "/gateway/chat",
        json={"tenant": "default", "user_message": "My SSN is 123-45-6789, check my account"},
    )
    assert resp.status_code == 400
    detail = resp.json()["detail"]
    assert detail["error"] == "guardrail_blocked"
    assert detail["rule"] == "PII_PRESIDIO.US_SSN"
    # The offending content is never echoed back.
    assert "123-45-6789" not in resp.text
