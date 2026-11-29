"""The eval gate for fine-tuned models: base vs candidate, scored by
the platform's own eval harness, decided by stated thresholds.

The comparison runs the golden RAG cases through two gateway tenants —
the tenant whose route serves the base model and the tenant whose
route serves the candidate adapter — with each case's relevant
document supplied as the retrieval context, exactly the prompt shape
the platform's RAG path builds. Scoring reuses `app.evals.scoring`
(faithfulness, answer relevance, and the judge interface) so a
fine-tuned model is held to the same metrics as a prompt change.

The decision rule is a *regression* rule, stated here so it can be
argued with: the candidate is promotable only if neither faithfulness
nor answer relevance drops more than `max_regression` (default 0.02,
absolute) below the base model on the same cases. A candidate may be
*better* — that is the point of fine-tuning — but "no worse, within
noise" is the bar for putting it in front of a tenant's customers,
because the candidate's win is cost, not quality: it earns its route
by being cheaper at equal quality.

`evaluate_and_record` is the orchestrator the API and the runbook
call: score both, compare, write the result into the registry (where
`promote()` will enforce it), and return the comparison report.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from ..evals.scoring import MockJudge, answer_relevance, faithfulness
from ..gateway import Message

GATED_METRICS = ("faithfulness", "answer_relevance")


@dataclass
class GateThresholds:
    max_regression: float = 0.02  # absolute drop tolerated per gated metric


@dataclass
class GateResult:
    passed: bool
    base_scores: dict
    candidate_scores: dict
    deltas: dict
    failures: list[str] = field(default_factory=list)

    def report(self) -> dict:
        return {
            "passed": self.passed,
            "base_scores": self.base_scores,
            "candidate_scores": self.candidate_scores,
            "deltas": self.deltas,
            "failures": self.failures,
        }


def golden_cases_with_context() -> list[dict]:
    """Golden RAG cases joined with their relevant documents' text —
    the comparison set. Same files the eval harness loads."""
    from ..evals.run import load_cases, load_sample_docs

    docs = {d["id"]: d for d in load_sample_docs()}
    cases = []
    for case in load_cases():
        if case["type"] != "rag":
            continue
        context = "\n".join(docs[d]["text"] for d in case["relevant_docs"] if d in docs)
        cases.append({**case, "context": context})
    return cases


def gateway_answer_fn(gateway, tenant: str):
    """An answer function over one gateway tenant: the case's context
    in the platform's <<CONTEXT>> prompt shape, the case's question,
    one gateway call. Which model answers is entirely the tenant's
    route — that is what makes base-vs-candidate a routing change,
    not a code change."""

    def answer(case: dict) -> str:
        prompt = f"<<CONTEXT>>\n{case['context']}\n<<END_CONTEXT>>\n\nQuestion: {case['question']}"
        completion = gateway.chat(tenant, [Message(role="user", content=prompt)], use_cache=False)
        return completion.text

    return answer


def score_answer_fn(answer_fn, cases: list[dict], judge=None) -> dict:
    """Aggregate the harness metrics for one answer function."""
    judge = judge or MockJudge()
    totals = {"faithfulness": 0.0, "answer_relevance": 0.0, "judge": 0.0}
    for case in cases:
        answer = answer_fn(case)
        totals["faithfulness"] += faithfulness(answer, case["context"])
        totals["answer_relevance"] += answer_relevance(answer, case["expected_keywords"])
        totals["judge"] += judge.score(case["question"], answer, case["expected_keywords"])
    n = len(cases) or 1
    return {metric: round(total / n, 4) for metric, total in totals.items()}


def compare_scorecards(
    base_scores: dict, candidate_scores: dict, thresholds: GateThresholds | None = None
) -> GateResult:
    thresholds = thresholds or GateThresholds()
    deltas = {
        metric: round(candidate_scores[metric] - base_scores[metric], 4) for metric in GATED_METRICS
    }
    failures = [
        f"{metric} regressed by {-deltas[metric]:.4f} (allowed {thresholds.max_regression})"
        for metric in GATED_METRICS
        if deltas[metric] < -thresholds.max_regression
    ]
    return GateResult(
        passed=not failures,
        base_scores=base_scores,
        candidate_scores=candidate_scores,
        deltas=deltas,
        failures=failures,
    )


def evaluate_and_record(
    gateway,
    registry,
    *,
    tenant: str,
    model_id: str,
    base_tenant: str,
    candidate_tenant: str,
    actor: str,
    thresholds: GateThresholds | None = None,
    cases: list[dict] | None = None,
) -> GateResult:
    """Score base vs candidate, compare, record into the registry.

    `tenant`/`model_id` name the registry entry (tenant-scoped, like
    everything in the registry); `base_tenant`/`candidate_tenant` are
    the gateway tenants whose routes serve the two models.
    """
    cases = cases if cases is not None else golden_cases_with_context()
    base_scores = score_answer_fn(gateway_answer_fn(gateway, base_tenant), cases)
    candidate_scores = score_answer_fn(gateway_answer_fn(gateway, candidate_tenant), cases)
    result = compare_scorecards(base_scores, candidate_scores, thresholds)
    registry.record_eval(
        tenant,
        model_id,
        base_scores=base_scores,
        candidate_scores=candidate_scores,
        deltas=result.deltas,
        passed=result.passed,
        actor=actor,
    )
    return result
