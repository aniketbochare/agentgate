"""Scoring functions for the eval harness.

These are deliberately simple, transparent metrics — the kind you can defend
line-by-line in an interview, and swap for heavier machinery (RAGAS, a real
judge model) at exactly these seams.

- faithfulness:       are the answer's content tokens grounded in the context?
- answer_relevance:   does the answer cover the case's expected key points?
- context_precision:  of the documents retrieved, how many were relevant?
"""
from __future__ import annotations

from ..rag import tokenize

STOPWORDS = {
    "the", "a", "an", "and", "or", "of", "to", "in", "is", "are", "was", "were",
    "for", "on", "with", "by", "at", "from", "as", "it", "its", "this", "that",
    "be", "can", "you", "your", "we", "our", "they", "their", "if", "than",
    "then", "so", "such", "into", "over", "per", "any", "all", "based",
    "retrieved", "documents", "document",
}


def content_tokens(text: str) -> set[str]:
    return {t for t in tokenize(text) if t not in STOPWORDS and len(t) > 2}


def faithfulness(answer: str, context: str) -> float:
    answer_tokens = content_tokens(answer)
    if not answer_tokens:
        return 1.0
    context_tokens = set(tokenize(context))
    grounded = {t for t in answer_tokens if t in context_tokens}
    return round(len(grounded) / len(answer_tokens), 4)


def answer_relevance(answer: str, expected_keywords: list[str]) -> float:
    if not expected_keywords:
        return 1.0
    lowered = answer.lower()
    hits = sum(1 for kw in expected_keywords if kw.lower() in lowered)
    return round(hits / len(expected_keywords), 4)


def context_precision(retrieved_doc_ids: list[str], relevant_doc_ids: list[str]) -> float:
    unique = list(dict.fromkeys(retrieved_doc_ids))
    if not unique:
        return 0.0
    relevant = set(relevant_doc_ids)
    return round(sum(1 for d in unique if d in relevant) / len(unique), 4)


class Judge:
    """LLM-as-judge interface. Implementations return a 0..1 score."""

    def score(self, question: str, answer: str, expected_keywords: list[str]) -> float:
        raise NotImplementedError


class MockJudge(Judge):
    """Deterministic offline judge: blends key-point coverage with a
    groundedness proxy (answer tokens appearing in the question's domain
    vocabulary). Stands in for a real judge model in CI."""

    def score(self, question: str, answer: str, expected_keywords: list[str]) -> float:
        coverage = answer_relevance(answer, expected_keywords)
        q_tokens = content_tokens(question)
        a_tokens = content_tokens(answer)
        topical = len(q_tokens & a_tokens) / len(q_tokens) if q_tokens else 0.0
        return round(0.7 * coverage + 0.3 * topical, 4)


class GatewayJudge(Judge):
    """Judge backed by a live model through the gateway. Asks for a bare
    0..1 score; unparseable replies score 0 rather than crashing the run."""

    def __init__(self, gateway, tenant: str = "default"):
        self.gateway = gateway
        self.tenant = tenant

    def score(self, question: str, answer: str, expected_keywords: list[str]) -> float:
        from ..gateway import Message

        prompt = (
            "Score this answer from 0 to 1 for correctness and completeness. "
            "Reply with only the number.\n"
            f"Question: {question}\nExpected key points: {', '.join(expected_keywords)}\nAnswer: {answer}"
        )
        try:
            completion = self.gateway.chat(self.tenant, [Message(role="user", content=prompt)])
            return max(0.0, min(1.0, float(completion.text.strip().split()[0])))
        except Exception:
            return 0.0
