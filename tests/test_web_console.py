"""The demo console: served by FastAPI at /, assets under /web/."""
from fastapi.testclient import TestClient

from app.main import create_app


def test_console_serves_at_root():
    client = TestClient(create_app())
    resp = client.get("/")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    body = resp.text
    assert "AgentGate" in body
    assert "Voice flow" in body
    assert 'id="tenant"' in body
    assert 'id="micBtn"' in body


def test_console_assets_served():
    client = TestClient(create_app())
    js = client.get("/web/app.js")
    assert js.status_code == 200
    assert "/gateway/chat/stream" in js.text
    assert "/agents/resume" in js.text
    css = client.get("/web/style.css")
    assert css.status_code == 200
    vercel = client.get("/web/vercel.json")
    assert vercel.status_code == 200
    assert "rewrites" in vercel.json()
