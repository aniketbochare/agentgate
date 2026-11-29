#!/usr/bin/env python3
"""AgentGate end-to-end demo — runs fully offline (mock provider).

Boots the real server with uvicorn, then walks every subsystem over HTTP:
prompt library -> gateway chat (prompt resolved through the library) ->
fallback + cost stats -> RAG ingest/query with citations -> agent runs
(including a human handoff) -> the eval scorecard.

Usage:  python demo.py            (uses the current interpreter)
        ./demo.sh                 (same, via the project venv if present)
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).parent
PORT = 8077
BASE = f"http://127.0.0.1:{PORT}"


def show(title: str, payload) -> None:
    print(f"\n{'=' * 72}\n{title}\n{'=' * 72}")
    print(json.dumps(payload, indent=2)[:1400])


def wait_for_health(proc: subprocess.Popen, timeout: float = 30.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"server exited early with code {proc.returncode}")
        try:
            # trust_env=False: a localhost demo must ignore proxy env vars.
            if httpx.get(f"{BASE}/health", timeout=1.0, trust_env=False).status_code == 200:
                return
        except httpx.HTTPError:
            time.sleep(0.25)
    raise RuntimeError("server did not become healthy in time")


def load_sample_docs() -> list[dict]:
    docs = []
    for path in sorted((ROOT / "data" / "sample_docs").glob("*.md")):
        lines = path.read_text(encoding="utf-8").splitlines()
        docs.append({"id": path.stem, "title": lines[0].lstrip("# ").strip(), "text": "\n".join(lines[1:]).strip()})
    return docs


def main() -> int:
    env = {k: v for k, v in os.environ.items() if k not in ("OPENAI_API_KEY", "GEMINI_API_KEY")}
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT)],
        cwd=ROOT,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        wait_for_health(proc)
        client = httpx.Client(base_url=BASE, timeout=10.0, trust_env=False)

        show("1. Health", client.get("/health").json())

        created = client.post(
            "/prompts",
            json={
                "tenant": "demo",
                "name": "support-assistant",
                "template": "You are the support assistant for {{product}}. Tone: {{tone}}.",
                "note": "demo v1",
            },
        )
        show("2. Prompt Library — created prompt (versioned, no code deploy)", created.json())
        rendered = client.post(
            "/prompts/render",
            json={"tenant": "demo", "name": "support-assistant", "variables": {"product": "NimbusDesk", "tone": "warm and brief"}},
        )
        show("3. Prompt Library — rendered with variables", rendered.json())

        chat = client.post(
            "/gateway/chat",
            json={
                "tenant": "demo",
                "prompt_name": "support-assistant",
                "prompt_variables": {"product": "NimbusDesk", "tone": "warm and brief"},
                "user_message": "A customer asks where their order is.",
            },
        )
        show("4. Gateway — chat with the prompt resolved through the library", chat.json())

        flaky = client.post("/gateway/chat", json={"tenant": "flaky", "user_message": "Are you up?"})
        show("5. Gateway — 'flaky' tenant: primary is down, fallback answers", flaky.json())
        show("6. Gateway — cost/latency/error ledger after those calls", client.get("/gateway/stats").json())

        ingest = client.post("/rag/ingest", json={"documents": load_sample_docs()})
        show("7. RAG — ingested the sample NimbusDesk docs", ingest.json())
        rag = client.post("/rag/query", json={"question": "How long do I have to get a refund, and how is it paid?"})
        show("8. RAG — grounded answer with citations", rag.json())

        agent = client.post("/agents/run", json={"task": "What is 12 * 8 + 4?"})
        show("9. Agent — calculator tool with a full trace", agent.json())
        handoff = client.post(
            "/agents/run", json={"task": "I am furious about a double charge, cancel my account, I want a human"}
        )
        show("10. Agent — human-in-the-loop handoff instead of acting", handoff.json())
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    print(f"\n{'=' * 72}\n11. Eval harness — the CI gate (python -m app.evals.run)\n{'=' * 72}")
    eval_run = subprocess.run([sys.executable, "-m", "app.evals.run"], cwd=ROOT, env=env)
    print(f"\nDemo complete. Eval exit code: {eval_run.returncode} (0 = gate passed)")
    return eval_run.returncode


if __name__ == "__main__":
    sys.exit(main())
