"""Eval harness: `python -m app.evals.run`.

Loads the golden dataset, exercises the real services in-process (RAG +
prompt library, gateway on the mock provider), scores every case, prints a
scorecard, and exits non-zero if any aggregate metric falls below
thresholds.json. That exit code is the CI gate: a prompt edit or retrieval
change that regresses quality fails the build instead of reaching users.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from ..state import build_state
from .scoring import MockJudge, answer_relevance, context_precision, faithfulness

HERE = Path(__file__).parent
ROOT = HERE.parent.parent
SAMPLE_DOCS = ROOT / "data" / "sample_docs"


def load_sample_docs() -> list[dict]:
    docs = []
    for path in sorted(SAMPLE_DOCS.glob("*.md")):
        raw = path.read_text(encoding="utf-8")
        lines = raw.splitlines()
        title = lines[0].lstrip("# ").strip() if lines else path.stem
        body = "\n".join(lines[1:]).strip()  # title is metadata, not content
        docs.append({"id": path.stem, "title": title, "text": body})
    return docs


def load_cases() -> list[dict]:
    return [json.loads(line) for line in (HERE / "golden.jsonl").read_text().splitlines() if line.strip()]


def evaluate_cases(state) -> list[dict]:
    """Run every golden case and return per-case details: the case,
    the answer the system produced, and its four scores. main()
    prints these as the scorecard; the observatory exports
    (langsmith_export, braintrust_export) consume the same shape, so
    the gate and the exports can never disagree about a run."""
    judge = MockJudge()
    details = []
    for case in load_cases():
        if case["type"] == "rag":
            result = state.rag.query("default", case["question"], k=3)
            answer = result["answer"]
            context = "\n".join(s["text"] for s in result["sources"])
            retrieved = [s["doc_id"] for s in result["sources"]]
            scores = {
                "faithfulness": faithfulness(answer, context),
                "answer_relevance": answer_relevance(answer, case["expected_keywords"]),
                "context_precision": context_precision(retrieved, case["relevant_docs"]),
                "judge": judge.score(case["question"], answer, case["expected_keywords"]),
            }
            question = case["question"]
        elif case["type"] == "prompt":
            rendered = state.prompts.render(case["tenant"], case["name"], case.get("variables", {}))
            answer = rendered.text
            scores = {
                "faithfulness": 1.0,  # a template render is grounded by construction
                "answer_relevance": answer_relevance(answer, case["expected_keywords"]),
                "context_precision": 1.0,
                "judge": judge.score(case["name"], answer, case["expected_keywords"]),
            }
            question = case["name"]
        else:
            continue
        details.append(
            {"id": case["id"], "type": case["type"], "question": question, "answer": answer, "scores": scores, "case": case}
        )
    return details


def main(argv: list[str] | None = None) -> int:
    import sys

    argv = list(sys.argv[1:] if argv is None else argv)
    state = build_state()
    for doc in load_sample_docs():
        state.rag_store.ingest(doc["id"], doc["title"], doc["text"])

    details = evaluate_cases(state)
    rows = [(d["id"], d["scores"]) for d in details]

    metrics = ["faithfulness", "answer_relevance", "context_precision", "judge"]
    aggregates = {m: round(sum(r[1][m] for r in rows) / len(rows), 4) for m in metrics}

    print("=" * 78)
    print("AgentGate eval scorecard (mock provider, offline)")
    print("=" * 78)
    header = f"{'case':<28}" + "".join(f"{m:>12}" for m in metrics)
    print(header)
    for case_id, scores in rows:
        print(f"{case_id:<28}" + "".join(f"{scores[m]:>12.3f}" for m in metrics))
    print("-" * 78)
    print(f"{'AGGREGATE':<28}" + "".join(f"{aggregates[m]:>12.3f}" for m in metrics))

    # Publish the aggregates for observability (Chapter 4): gauges in
    # this process, and last_scores.json as the bridge to the app
    # process, whose /metrics exposes them — the series the
    # faithfulness-regression alert watches. Written pass or fail:
    # a failing score is exactly when the alert matters.
    try:
        from ..metrics import REGISTRY, record_eval_scores

        record_eval_scores(REGISTRY, aggregates)
        (HERE / "last_scores.json").write_text(json.dumps(aggregates, indent=2) + "\n")
    except Exception:
        pass

    # Observatory export (Chapter 5): --export braintrust ships this
    # run's per-case scores to Braintrust as an experiment. It is an
    # explicit operator flag — never automatic, never in CI — and a
    # failed export warns without touching the gate's verdict: the
    # observatory observes; the gate decides.
    if "--export" in argv:
        target = argv[argv.index("--export") + 1] if argv.index("--export") + 1 < len(argv) else ""
        if target == "braintrust":
            try:
                from .braintrust_export import export_run

                print(f"braintrust export: {export_run(details, aggregates)}")
            except Exception as exc:
                print(f"braintrust export failed (gate verdict unaffected): {exc}")
        else:
            print(f"unknown --export target '{target}' (supported: braintrust)")

    thresholds = json.loads((HERE / "thresholds.json").read_text())
    failed = {m: (aggregates[m], t) for m, t in thresholds.items() if aggregates[m] < t}
    if failed:
        print("\nCI GATE: FAIL")
        for m, (got, want) in failed.items():
            print(f"  {m}: {got:.3f} < threshold {want}")
        return 1
    print("\nCI GATE: PASS (all metrics at or above thresholds)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
