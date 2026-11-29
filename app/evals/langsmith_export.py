"""Export the eval harness's golden set (and, on request, an
experiment) to LangSmith — the hosted observatory (Chapter 5,
ADR 0013).

    python -m app.evals.langsmith_export              # dataset only
    python -m app.evals.langsmith_export --experiment # dataset + run

The hard rule this module exists inside: **the local harness is the
CI gate; LangSmith is an observatory.** Nothing here is imported by
the gate, CI, or the request path. Exporting is an operator action
that requires LANGSMITH_API_KEY (resolved through the secrets seam —
env or the OpenBao document); without a key the command refuses with
the reason, and without the `langsmith` package (an optional extra)
it refuses with the install line. Neither refusal is a failure of
the platform; both are the seam working as designed.

What goes where:

- The golden set becomes a LangSmith **dataset** (`agentgate-golden`
  by default): one example per case, inputs = the question, outputs =
  the expected keywords + relevant docs — the same ground truth the
  local harness scores against.
- With `--experiment`, LangSmith's `evaluate` runs the platform's own
  answer path (the eval runner's scoring targets: the RAG service on
  the mock/extractive path, or the prompt-render path) against the
  dataset with evaluators that wrap `app.evals.scoring` — so the
  hosted experiment and the local gate compute the same metrics from
  the same code, and any disagreement between them is itself a
  finding.
"""
from __future__ import annotations

import argparse
import sys

DATASET_NAME = "agentgate-golden"


def build_examples(cases: list[dict]) -> list[dict]:
    """Golden cases -> LangSmith example payloads (pure; tested).
    RAG cases carry a question; prompt-render cases carry the prompt
    name + variables — both shapes are exported faithfully."""
    examples = []
    for case in cases:
        inputs = {"case_id": case["id"], "type": case["type"]}
        if case["type"] == "rag":
            inputs["question"] = case["question"]
        else:
            inputs["prompt_name"] = case.get("name", "")
            inputs["variables"] = case.get("variables", {})
        examples.append(
            {
                "inputs": inputs,
                "outputs": {
                    "expected_keywords": case.get("expected_keywords", []),
                    "relevant_docs": case.get("relevant_docs", []),
                },
            }
        )
    return examples


def export_dataset(client, cases: list[dict], dataset_name: str = DATASET_NAME) -> dict:
    """Create the dataset if absent and upload any missing examples.
    Idempotent by case id: re-running an export is a no-op for cases
    already present."""
    if client.has_dataset(dataset_name=dataset_name):
        dataset = client.read_dataset(dataset_name=dataset_name)
        existing = {
            (ex.inputs or {}).get("case_id")
            for ex in client.list_examples(dataset_id=dataset.id)
        }
    else:
        dataset = client.create_dataset(
            dataset_name, description="AgentGate golden set — exported from app/evals/golden.jsonl. The local harness remains the CI gate; this is the hosted observatory copy."
        )
        existing = set()
    created = 0
    for example in build_examples(cases):
        if example["inputs"]["case_id"] in existing:
            continue
        client.create_example(
            inputs=example["inputs"], outputs=example["outputs"], dataset_id=dataset.id
        )
        created += 1
    return {"dataset": dataset_name, "examples_total": len(cases), "examples_created": created}


def scoring_evaluators():
    """LangSmith evaluators wrapping app.evals.scoring — the same
    metric functions the local gate uses, in the hosted shape
    (run, example) -> {key, score}. The context an evaluator needs
    (the case's relevant document text) rides in the example inputs
    via the target's outputs in this implementation: the target
    returns the retrieved context alongside the answer."""

    from .scoring import answer_relevance, faithfulness

    def _faithfulness(run, example):
        outputs = run.outputs or {}
        return {
            "key": "faithfulness",
            "score": faithfulness(outputs.get("answer", ""), outputs.get("context", "")),
        }

    def _relevance(run, example):
        outputs = run.outputs or {}
        keywords = (example.outputs or {}).get("expected_keywords", [])
        return {"key": "answer_relevance", "score": answer_relevance(outputs.get("answer", ""), keywords)}

    return [_faithfulness, _relevance]


def run_experiment(client, dataset_name: str = DATASET_NAME) -> dict:
    """Run LangSmith evaluate() over the dataset's RAG cases with the
    platform's own answer path as the target. (The prompt-render cases
    are exported to the dataset for completeness; the experiment's
    target is the RAG path, so it runs over the RAG examples.) The
    target answers through the eval runner's own construction — the
    relevant document as context, the extractive mock — and returns
    the context it used, so the evaluators score exactly what the
    local gate scores."""
    from .run import load_cases, load_sample_docs

    docs = {d["id"]: d for d in load_sample_docs()}
    cases = {c["id"]: c for c in load_cases()}
    rag_examples = [ex for ex in build_examples(load_cases()) if ex["inputs"]["type"] == "rag"]

    def target(inputs: dict) -> dict:
        case = cases[inputs["case_id"]]
        context = "\n".join(docs[d]["text"] for d in case.get("relevant_docs", []) if d in docs)
        from ..gateway import Message, MockProvider

        prompt = f"<<CONTEXT>>\n{context}\n<<END_CONTEXT>>\n\nQuestion: {inputs['question']}"
        answer = MockProvider().complete([Message(role="user", content=prompt)], "mock-1", "default").text
        return {"answer": answer, "context": context}

    result = client.evaluate(
        target,
        data=rag_examples,
        evaluators=scoring_evaluators(),
        experiment_prefix="agentgate-golden",
    )
    return {"dataset": dataset_name, "experiment": str(result)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Export the AgentGate golden set to LangSmith")
    parser.add_argument("--dataset", default=DATASET_NAME)
    parser.add_argument("--experiment", action="store_true", help="also run a LangSmith experiment over the dataset")
    args = parser.parse_args(argv)

    from ..observability import langsmith_enabled
    from ..secrets import apply_secrets_overlay

    apply_secrets_overlay()  # a vault-held key counts, like everywhere
    if not langsmith_enabled():
        print(
            "error: LANGSMITH_API_KEY is not set (env or OpenBao). LangSmith export is "
            "opt-in; the local eval harness remains the CI gate either way.",
            file=sys.stderr,
        )
        return 2
    try:
        from langsmith import Client
    except ImportError:
        print(
            "error: the langsmith package is not installed (optional extra). "
            "Install it with: pip install -r requirements-optional.txt",
            file=sys.stderr,
        )
        return 2
    from .run import load_cases

    client = Client()
    summary = export_dataset(client, load_cases(), args.dataset)
    print(f"dataset export: {summary}")
    if args.experiment:
        print(f"experiment: {run_experiment(client, args.dataset)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
