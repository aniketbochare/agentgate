"""Post-resolution surveys: the platform asks, scores, and remembers.

The rule, stated once and enforced in one place: **a survey is
offered only when a conversation resolved.** Never on an escalated
conversation (the customer just got handed to a human — surveying
them about the bot is tone-deaf and the data is meaningless), never
on an unresolved or abandoned one. `offer_for_status` is the single
mapping from runtime outcomes to that rule, and the API attaches its
result to agent-run responses.

The instrument is deliberately small — CSAT (1–5), an optional
"was your issue resolved?" confirmation, and one open question
("What could we have done better?") — because survey response rates
die with length, and because these three fields are the ones the
platform can act on:

- CSAT + confirmation feed the quality dashboards (mean CSAT,
  sentiment distribution — `summary()`, behind the admin key).
- The free text is sentiment-scored through the gateway on the
  tenant's ordinary route — whose first rungs are the cheap models,
  which is the right price for a three-way classification — and
  stored PII-scrubbed through the guardrail screen.
- The stored records are, with the resolution records themselves,
  the fine-tuning dataset builder's signal source (ADR 0010): what
  customers said about resolved conversations is exactly the data
  the next adapter should learn from. That flywheel is why surveys
  live in the platform and not in a form tool.

Storage is in-memory and tenant-scoped, like the rest of the demo
state; every completed survey also emits a `survey.completed`
analytics event through the platform's event publisher seam
(fire-and-forget, failure-isolated, like `conversation.completed`).
"""
from __future__ import annotations

from datetime import datetime, timezone

from .gateway import Gateway, Message
from .guardrails import GuardrailScreen

EVENT_SURVEY_COMPLETED = "survey.completed"
SURVEY_QUESTION = "What could we have done better?"

# Runtime/agent statuses that mean "this conversation resolved".
# completed (agent runtimes) and resolved (conversation vocabulary)
# qualify; needs_human / escalated / max_steps / unresolved do not.
RESOLVED_STATUSES = {"resolved", "completed"}

_SENTIMENT_SYSTEM = (
    "You classify customer feedback sentiment. Reply with exactly one word: "
    "POSITIVE, NEUTRAL, or NEGATIVE."
)
_POSITIVE_WORDS = {"great", "excellent", "amazing", "helpful", "fast", "love", "perfect", "awesome", "good", "easy"}
_NEGATIVE_WORDS = {"terrible", "awful", "slow", "useless", "bad", "frustrating", "horrible", "broken", "worst", "angry"}


def survey_instrument() -> dict:
    """The offer payload the console/runtime renders."""
    return {
        "csat": {"label": "How would you rate this resolution?", "scale": [1, 2, 3, 4, 5]},
        "resolved_confirmation": {"label": "Was your issue resolved?", "optional": True},
        "feedback": {"label": SURVEY_QUESTION, "optional": True},
    }


class GatewaySentimentScorer:
    """Sentiment via the tenant's gateway route (cheap rungs first —
    the ladder is the cost control). Unparseable replies degrade to
    neutral: a classifier shrug must never fail a survey submission.
    """

    def __init__(self, gateway: Gateway):
        self.gateway = gateway

    def score(self, tenant: str, text: str) -> dict:
        try:
            completion = self.gateway.chat(
                tenant,
                [
                    Message(role="system", content=_SENTIMENT_SYSTEM),
                    Message(role="user", content=text[:2000]),
                ],
                use_cache=False,
            )
            reply = completion.text.upper()
        except Exception:
            return {"label": "neutral", "score": 0.0}
        if "NEGATIVE" in reply:
            return {"label": "negative", "score": -1.0}
        if "POSITIVE" in reply:
            return {"label": "positive", "score": 1.0}
        return {"label": "neutral", "score": 0.0}


class LexiconSentimentScorer:
    """Deterministic offline stand-in (SURVEY_SENTIMENT=lexicon):
    word-list scoring for tests, CI and keyless demos. Named as a
    stand-in wherever it is selected — the production scorer is the
    gateway one above."""

    def score(self, tenant: str, text: str) -> dict:
        words = {w.strip(".,!?;:") for w in text.lower().split()}
        pos = len(words & _POSITIVE_WORDS)
        neg = len(words & _NEGATIVE_WORDS)
        if pos > neg:
            return {"label": "positive", "score": 1.0}
        if neg > pos:
            return {"label": "negative", "score": -1.0}
        return {"label": "neutral", "score": 0.0}


class SurveyService:
    def __init__(self, *, gateway: Gateway, screen: GuardrailScreen | None = None, publisher=None, scorer=None):
        self.gateway = gateway
        self.screen = screen or GuardrailScreen()
        self.publisher = publisher  # events.EventPublisher or None
        self.scorer = scorer or GatewaySentimentScorer(gateway)
        self._records: dict[str, list[dict]] = {}  # tenant -> [record]

    # ------------------------------------------------------------------
    # The offer rule
    # ------------------------------------------------------------------
    def offer_for_status(self, status: str | None) -> dict | None:
        """The survey instrument when the conversation resolved, else
        None. The one place the rule lives."""
        if status and status.lower() in RESOLVED_STATUSES:
            return survey_instrument()
        return None

    # ------------------------------------------------------------------
    # Submission + storage
    # ------------------------------------------------------------------
    def submit(
        self,
        tenant: str,
        *,
        conversation_id: str,
        csat: int,
        feedback_text: str = "",
        resolved_confirmed: bool | None = None,
    ) -> dict:
        if not isinstance(csat, int) or isinstance(csat, bool) or not 1 <= csat <= 5:
            raise ValueError(f"csat must be an integer in [1, 5], got {csat!r}")
        clean_text = ""
        text_blocked = False
        if feedback_text.strip():
            screened = self.screen.screen([Message(role="user", content=feedback_text)])
            if screened.blocked:
                # Keep the CSAT (the customer's rating is valid data);
                # drop text that trips a blocking rule, and say so in
                # the record rather than silently storing it.
                text_blocked = True
            else:
                clean_text = screened.messages[0].content
        sentiment = self.scorer.score(tenant, clean_text) if clean_text else {"label": "none", "score": 0.0}
        record = {
            "conversation_id": conversation_id,
            "tenant": tenant,
            "csat": csat,
            "resolved_confirmed": resolved_confirmed,
            "feedback_text": clean_text,
            "text_blocked": text_blocked,
            "sentiment": sentiment,
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        self._records.setdefault(tenant, []).append(record)
        if self.publisher is not None:
            try:
                self.publisher.publish(
                    EVENT_SURVEY_COMPLETED,
                    {
                        "tenant": tenant,
                        "conversation_id": conversation_id,
                        "csat": csat,
                        "sentiment": sentiment["label"],
                        "resolved_confirmed": resolved_confirmed,
                    },
                )
            except Exception:
                pass  # analytics must never fail a survey, like the chat path
        return record

    def list(self, tenant: str) -> list[dict]:
        return list(self._records.get(tenant, []))

    def summary(self, tenant: str) -> dict:
        records = self._records.get(tenant, [])
        distribution = {"positive": 0, "neutral": 0, "negative": 0, "none": 0}
        for record in records:
            distribution[record["sentiment"]["label"]] = distribution.get(record["sentiment"]["label"], 0) + 1
        confirmed = [r for r in records if r["resolved_confirmed"] is not None]
        return {
            "tenant": tenant,
            "count": len(records),
            "mean_csat": round(sum(r["csat"] for r in records) / len(records), 3) if records else None,
            "sentiment_distribution": distribution,
            "resolved_confirmation_rate": (
                round(sum(1 for r in confirmed if r["resolved_confirmed"]) / len(confirmed), 3) if confirmed else None
            ),
        }
