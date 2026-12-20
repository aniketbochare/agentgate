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

Durability (ADR 0018, closing design-doc gap G-4): surveys now get
the ledger's sink treatment. With `SURVEY_JSONL_PATH` set, every
record is also appended to a JSONL file, and the service reloads
from it at construction — a restart no longer silently deletes the
CSAT dataset the fine-tuning flywheel runs on. The sink is a seam
(`SurveySink`), shaped exactly like the ledger's, so a Postgres
implementation later is a construction change. Failure posture is
the ledger's too: a sink failure is counted (`sink_errors`), never
raised into the submission path — durability is observability-grade
plumbing, and a customer who just rated a resolution must not see
an error because a disk write failed.
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path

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


# ----------------------------------------------------------------------
# Durability sink (ADR 0018) — the ledger sink's pattern, applied to
# survey records: append-only JSONL on local disk, env-selected,
# inert when unconfigured.
# ----------------------------------------------------------------------
SURVEY_JSONL_ENV = "SURVEY_JSONL_PATH"


class SurveySink:
    """Sink contract: append one record, load them all back, and
    replace the whole contents (the erasure path — a tenant purge
    rewrites the file without that tenant's records)."""

    def append(self, record: dict) -> None:
        raise NotImplementedError

    def load(self) -> list[dict]:
        raise NotImplementedError

    def replace_all(self, records: list[dict]) -> None:
        raise NotImplementedError


class JsonlSurveySink(SurveySink):
    """One JSON object per line. Appends open the file per write —
    crash-safe without fsync bookkeeping, the right trade at demo
    volume, exactly as JsonlLedgerSink argues. `replace_all` writes
    a temp file and renames over the original (the registry's
    atomic-write pattern), so a crash mid-purge cannot leave a
    half-erased file."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def append(self, record: dict) -> None:
        line = json.dumps(record)
        with self._lock, self.path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    def load(self) -> list[dict]:
        if not self.path.is_file():
            return []
        records = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                records.append(json.loads(line))
        return records

    def replace_all(self, records: list[dict]) -> None:
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        with self._lock:
            tmp.write_text(
                "".join(json.dumps(r) + "\n" for r in records), encoding="utf-8"
            )
            os.replace(tmp, self.path)


def build_survey_sink(env: dict | None = None) -> SurveySink | None:
    """Env-selected sink factory. None when SURVEY_JSONL_PATH is
    unset, which reproduces the pre-ADR-0018 in-memory behaviour."""
    env = os.environ if env is None else env
    path = (env.get(SURVEY_JSONL_ENV) or "").strip()
    return JsonlSurveySink(path) if path else None


class SurveyService:
    def __init__(
        self,
        *,
        gateway: Gateway,
        screen: GuardrailScreen | None = None,
        publisher=None,
        scorer=None,
        sink: SurveySink | None = None,
    ):
        self.gateway = gateway
        self.screen = screen or GuardrailScreen()
        self.publisher = publisher  # events.EventPublisher or None
        self.scorer = scorer or GatewaySentimentScorer(gateway)
        self._records: dict[str, list[dict]] = {}  # tenant -> [record]
        # Durability (ADR 0018): an explicit sink wins; otherwise the
        # env factory decides (None = in-memory only, as before).
        self.sink = sink if sink is not None else build_survey_sink()
        self.sink_errors = 0
        if self.sink is not None:
            self._restore()

    def _restore(self) -> None:
        """Reload durable records at construction. A sink that
        cannot be read degrades to empty with the failure counted
        and logged — the service must still start (a survey outage
        is bad; an API outage because of surveys is worse)."""
        try:
            for record in self.sink.load():
                tenant = record.get("tenant")
                if tenant:
                    self._records.setdefault(tenant, []).append(record)
        except Exception:
            self.sink_errors += 1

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
            screened = self.screen.screen([Message(role="user", content=feedback_text)], tenant=tenant)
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
        if self.sink is not None:
            try:
                self.sink.append(record)
            except Exception:
                # Counted, never raised (the ledger sink's posture):
                # the record is safe in memory; the durable copy has
                # a gap, and the counter is how an operator knows.
                self.sink_errors += 1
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

    def purge_tenant(self, tenant: str) -> int:
        """Remove every record belonging to `tenant` (tenant
        erasure, ADR 0017) — from memory and, when a sink is
        configured, from the durable copy too (rewritten without
        the tenant's records, so a restart cannot resurrect them).
        Returns how many records were removed. A sink rewrite
        failure propagates: erasure must never report success for
        a durable copy it failed to purge."""
        removed = self._records.pop(tenant, [])
        if self.sink is not None and removed:
            remaining = [r for records in self._records.values() for r in records]
            self.sink.replace_all(remaining)
        return len(removed)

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
