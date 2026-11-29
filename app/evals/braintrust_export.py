"""Export an eval run to Braintrust — the eval-experiment
observatory (Chapter 5, ADR 0013, as amended).

    python -m app.evals.run --export braintrust     # after a gate run
    python -m app.evals.braintrust_export           # standalone re-run + export

Braintrust is the eval dialect of AI-native product companies:
datasets and *experiments* — a named run over a dataset, with a
score per example per metric. That maps one-to-one onto this
harness's output, so the export is a translation, not a second
evaluation: per golden case, one experiment event carrying the
question (input), the system's answer (output), the expected
keywords (expected), and all four scores (faithfulness,
answer_relevance, context_precision, judge).

Same hard rules as LangSmith, because they are the platform's rules
for every hosted observatory:

- **The local harness is the only CI gate.** This module is never
  imported by the gate's decision path; the `--export` hook in
  run.py fires *after* scoring and cannot change the exit code.
- **Never automatic.** Export happens on an explicit CLI/flag, with
  BRAINTRUST_API_KEY configured (secrets seam — env or OpenBao).
  No key: the CLI refuses with the reason; the flag warns and the
  gate verdict stands.
- **Data leaves the box only then.** Braintrust is a hosted SaaS;
  questions and answers go to its API when, and only when, an
  operator exports (SECURITY.md).

Implementation choice, recorded in ADR 0013: **plain REST via httpx**
(three endpoints: project, experiment, event insert) rather than
the braintrust SDK. The SDK's centre of gravity is its own `Eval`
framework, which wants to own the run loop — and the run loop here
belongs to the local harness by design. Three REST calls keep the
harness in charge and add no dependency (httpx is already core).
The transport is injectable, so tests exercise the full client
against a fake — no network, no account.
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timezone

API_BASE = "https://api.braintrust.dev"
DEFAULT_PROJECT = "agentgate"


def _default_transport():
    def request(method, url, *, headers=None, params=None, json_body=None, timeout=30.0):
        import httpx

        return httpx.request(method, url, headers=headers or {}, params=params, json=json_body, timeout=timeout)

    return request


class BraintrustClient:
    """The three REST calls the export needs, nothing more."""

    def __init__(self, api_key: str, *, base_url: str = API_BASE, transport=None):
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.transport = transport or _default_transport()

    def _call(self, method, path, **kwargs):
        resp = self.transport(
            method,
            f"{self.base_url}{path}",
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
            **kwargs,
        )
        resp.raise_for_status()
        return resp.json()

    def ensure_project(self, name: str) -> str:
        existing = self._call("GET", "/v1/project", params={"project_name": name})
        objects = existing.get("objects") or []
        if objects:
            return objects[0]["id"]
        created = self._call("POST", "/v1/project", json_body={"name": name})
        return created["id"]

    def create_experiment(self, project_id: str, name: str) -> str:
        created = self._call(
            "POST", "/v1/experiment", json_body={"project_id": project_id, "name": name}
        )
        return created["id"]

    def insert_events(self, experiment_id: str, events: list[dict]) -> dict:
        return self._call(
            "POST", f"/v1/experiment/{experiment_id}/insert", json_body={"events": events}
        )


def build_events(details: list[dict]) -> list[dict]:
    """Per-case run details (app.evals.run.evaluate_cases) ->
    Braintrust experiment events (pure; tested)."""
    events = []
    for detail in details:
        case = detail["case"]
        events.append(
            {
                "input": detail["question"],
                "output": detail["answer"],
                "expected": case.get("expected_keywords", []),
                "scores": {
                    "faithfulness": detail["scores"]["faithfulness"],
                    "answer_relevance": detail["scores"]["answer_relevance"],
                    "context_precision": detail["scores"]["context_precision"],
                    "judge": detail["scores"]["judge"],
                },
                "metadata": {"case_id": detail["id"], "case_type": detail["type"]},
            }
        )
    return events


def export_run(details: list[dict], aggregates: dict, client: BraintrustClient | None = None, *, project_name: str = DEFAULT_PROJECT) -> dict:
    """Export one completed eval run as a Braintrust experiment.
    Builds the client from BRAINTRUST_API_KEY when none is injected;
    raises RuntimeError with the reason when no key is configured —
    callers decide whether that is fatal (the CLI) or a warning (the
    run.py flag, where the gate verdict must stand)."""
    if client is None:
        api_key = (os.environ.get("BRAINTRUST_API_KEY") or "").strip()
        if not api_key:
            raise RuntimeError(
                "BRAINTRUST_API_KEY is not set (env or OpenBao); Braintrust export is opt-in"
            )
        client = BraintrustClient(api_key)
    project_id = client.ensure_project(project_name)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    experiment_id = client.create_experiment(project_id, f"golden-eval-{stamp}")
    events = build_events(details)
    client.insert_events(experiment_id, events)
    return {
        "project": project_name,
        "experiment_id": experiment_id,
        "events": len(events),
        "aggregates": aggregates,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Re-run the AgentGate eval harness and export the run to Braintrust")
    parser.add_argument("--project", default=DEFAULT_PROJECT)
    args = parser.parse_args(argv)

    from ..secrets import apply_secrets_overlay

    apply_secrets_overlay()  # a vault-held key counts, like everywhere
    if not (os.environ.get("BRAINTRUST_API_KEY") or "").strip():
        print(
            "error: BRAINTRUST_API_KEY is not set (env or OpenBao). Braintrust export is "
            "opt-in; the local eval harness remains the CI gate either way.",
            file=sys.stderr,
        )
        return 2
    from ..state import build_state
    from .run import evaluate_cases, load_sample_docs

    state = build_state()
    for doc in load_sample_docs():
        state.rag_store.ingest(doc["id"], doc["title"], doc["text"])
    details = evaluate_cases(state)
    metrics = ["faithfulness", "answer_relevance", "context_precision", "judge"]
    aggregates = {m: round(sum(d["scores"][m] for d in details) / len(details), 4) for m in metrics}
    print(f"braintrust export: {export_run(details, aggregates, project_name=args.project)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
