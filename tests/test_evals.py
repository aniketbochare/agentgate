import pytest

from app.evals import MockJudge, answer_relevance, context_precision, faithfulness


def test_faithfulness_fully_grounded():
    context = "Refunds are available within 30 days of purchase."
    assert faithfulness("Refunds are available within 30 days.", context) == 1.0


def test_faithfulness_ungrounded_scores_low():
    context = "Refunds are available within 30 days of purchase."
    score = faithfulness("The moon landing happened in 1969 near Tranquility Base.", context)
    assert score < 0.35


def test_answer_relevance_keyword_coverage():
    assert answer_relevance("The plan costs 49 dollars", ["49", "dollars"]) == 1.0
    assert answer_relevance("The plan costs 49 dollars", ["49", "euros"]) == 0.5
    assert answer_relevance("nothing relevant here", ["49"]) == 0.0
    assert answer_relevance("anything", []) == 1.0


def test_context_precision_dedupes_and_scores():
    assert context_precision(["a", "b", "a", "c"], ["a", "c"]) == pytest.approx(2 / 3, abs=1e-3)
    assert context_precision([], ["a"]) == 0.0
    assert context_precision(["a"], ["a"]) == 1.0


def test_mock_judge_is_deterministic_and_bounded():
    judge = MockJudge()
    a = judge.score("What is the refund window?", "Refunds within 30 days.", ["30", "refund"])
    b = judge.score("What is the refund window?", "Refunds within 30 days.", ["30", "refund"])
    assert a == b
    assert 0.0 <= a <= 1.0
    assert a > 0.5
