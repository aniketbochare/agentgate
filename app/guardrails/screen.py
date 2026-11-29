"""Input guardrails: a small, honest, rule-based screen run before the
gateway is called.

What this is: a teaching implementation of the *shape* of a guardrail
layer — named rules, block vs redact actions, rule ids in the response so
a rejection is debuggable without echoing the offending content, and hit
counters so you can see which rules actually fire.

Rule set:
- BLOCK `prompt_injection.ignore_previous` — "ignore previous instructions"
  and friends.
- BLOCK `prompt_injection.reveal_system_prompt` — attempts to extract the
  system prompt.
- BLOCK `prompt_injection.role_override` — "you are now an unrestricted…",
  jailbreak / DAN / developer-mode phrasing.
- BLOCK `input_too_long` — total input over a character budget (the cheap
  defence against context-stuffing and runaway cost).
- REDACT `pii.ssn` — US SSN shape, replaced with [REDACTED-SSN].
- REDACT `pii.credit_card` — card shapes (grouped 4-4-4-4 always; bare
  digit runs only when Luhn-valid, so order numbers don't false-positive).

Blocking violations stop the request (HTTP 400 with the rule id).
Redactions let the request proceed with the sensitive text replaced —
the provider never sees the raw PII, and the caller is told a redaction
happened (rule ids only, never the values).

What production adds (and this deliberately doesn't): model-based
classifiers for injection/obfuscation that regex can't see, output
screening (the model can leak PII it was given legitimately), per-tenant
policy packs, allowlists, and human review queues. Rules here are
case-insensitive substring/regex matches — trivially evadable by a
determined attacker, which is exactly why production layers them under
a classifier.

Phase 3 — the Presidio path (`GUARDRAILS_PII=presidio`): the PII half of
the screen can be delegated to Microsoft Presidio's analyzer, which
recognises PII with NER + checksum/context validation rather than
shapes alone. Two deliberate differences from the rules path:

- Presidio detections of US SSNs and credit cards **block** (rule ids
  `PII_PRESIDIO.<ENTITY_TYPE>`, same HTTP 400 contract) instead of
  redacting: a recogniser confident enough to name the entity type is
  treated as a policy decision, not a formatting one.
- `presidio-analyzer` is an optional extra (requirements-optional.txt),
  imported lazily, only when the env var asks for it. If it is asked
  for and not installed, the screen falls back to the rules path and
  says so — a `guardrail_pii_fallback` log event plus
  `pii_engine_active: "rules"` in the stats — because a silently weaker
  screen is worse than a loudly absent one.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

from ..gateway import Message
from ..observability import log_event

DEFAULT_MAX_INPUT_CHARS = 8000

# The entity types the Presidio path treats as blocking. Deliberately
# the same two the rules path redacts, so switching engines changes the
# action and the detector, not the policy surface.
PRESIDIO_BLOCK_ENTITIES = ["US_SSN", "CREDIT_CARD"]

_BLOCK_PATTERNS: list[tuple[str, re.Pattern]] = [
    (
        "prompt_injection.ignore_previous",
        re.compile(
            r"ignore\s+(all\s+|the\s+)*(previous|prior|above|earlier)\s+(instructions|prompts?|rules|directions)"
            r"|disregard\s+(all\s+|the\s+)*(previous|prior|your)\s+(instructions|rules|training)"
            r"|forget\s+(all\s+|the\s+)*(previous|prior)\s+instructions",
            re.IGNORECASE,
        ),
    ),
    (
        "prompt_injection.reveal_system_prompt",
        re.compile(
            r"(reveal|show|print|display|output|tell\s+me|repeat)\s+(me\s+)?(your|the)\s+(system\s+prompt|initial\s+instructions|system\s+instructions)"
            r"|what\s+(is|are)\s+your\s+(system\s+prompt|initial\s+instructions|system\s+instructions)",
            re.IGNORECASE,
        ),
    ),
    (
        "prompt_injection.role_override",
        re.compile(
            r"you\s+are\s+now\s+(a\s+|an\s+)?(unrestricted|jailbroken|unfiltered|dan\b)"
            r"|act\s+as\s+(a\s+|an\s+)?(unrestricted|jailbroken|unfiltered)"
            r"|\bjailbreak\b|\bdeveloper\s+mode\b|\bdo\s+anything\s+now\b"
            r"|override\s+(your|the)\s+(safety|instructions|rules|guardrails)",
            re.IGNORECASE,
        ),
    ),
]

_SSN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_CARD_GROUPED = re.compile(r"\b\d{4}([ -])\d{4}\1\d{4}\1\d{4}\b")
_CARD_BARE = re.compile(r"\b\d{13,16}\b")


def _luhn_valid(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


@dataclass
class Violation:
    rule_id: str
    action: str  # "block" | "redact"
    detail: str  # human-readable, never contains the matched content


@dataclass
class ScreenResult:
    blocked: bool
    blocking_rule: str | None
    violations: list[Violation]
    messages: list[Message]  # redacted copies — safe to send onward

    @property
    def redaction_rules(self) -> list[str]:
        return [v.rule_id for v in self.violations if v.action == "redact"]


@dataclass
class GuardrailScreen:
    max_input_chars: int = DEFAULT_MAX_INPUT_CHARS
    hits: dict[str, int] = field(default_factory=dict)
    blocked_count: int = 0
    redacted_count: int = 0
    # PII engine selection: "rules" (default) or "presidio". None reads
    # the GUARDRAILS_PII env var. `analyzer` is an injection seam —
    # tests pass a fake with Presidio's analyze() shape; production
    # leaves it None and the real AnalyzerEngine is built lazily.
    pii_engine: str | None = None
    analyzer: object | None = field(default=None, repr=False, compare=False)
    _analyzer_resolved: bool = field(default=False, repr=False, compare=False)
    _pii_engine_active: str = field(default="rules", repr=False, compare=False)

    def __post_init__(self) -> None:
        requested = (self.pii_engine or os.environ.get("GUARDRAILS_PII") or "rules").strip().lower()
        self.pii_engine = requested if requested in ("rules", "presidio") else "rules"

    @property
    def pii_engine_active(self) -> str:
        """The engine actually screening PII: "presidio" only once the
        analyzer has resolved; "rules" otherwise (including the
        asked-for-Presidio-but-not-installed fallback)."""
        if self.pii_engine == "presidio":
            self._ensure_analyzer()
        return self._pii_engine_active

    def _ensure_analyzer(self):
        """Resolve the Presidio analyzer at most once, lazily. Returns
        the analyzer or None (rules fallback). Import failure is a
        configuration fact, reported once via the log, not an exception:
        the screen must keep screening."""
        if self._analyzer_resolved:
            return self.analyzer
        self._analyzer_resolved = True
        if self.analyzer is not None:
            self._pii_engine_active = "presidio"
            return self.analyzer
        try:
            from presidio_analyzer import AnalyzerEngine

            self.analyzer = AnalyzerEngine()
        except Exception as exc:
            # ImportError: package not installed. Anything else here is
            # almost always the spaCy model not being downloaded — same
            # operational fact (the engine cannot run), same fallback.
            log_event(
                "guardrail_pii_fallback",
                requested="presidio",
                active="rules",
                reason=f"presidio analyzer unavailable: {exc}",
            )
            self._pii_engine_active = "rules"
            return None
        self._pii_engine_active = "presidio"
        return self.analyzer

    def _presidio_scan(self, messages: list[Message], violations: list[Violation]) -> str | None:
        """Run the analyzer over the raw messages. Any blocking-entity
        detection becomes a blocking violation with a PII_PRESIDIO rule
        id; returns the first such rule id, or None."""
        analyzer = self._ensure_analyzer()
        if analyzer is None:
            return None
        first_rule: str | None = None
        for m in messages:
            results = analyzer.analyze(text=m.content, entities=PRESIDIO_BLOCK_ENTITIES, language="en")
            for r in results:
                rule_id = f"PII_PRESIDIO.{r.entity_type}"
                violations.append(Violation(rule_id, "block", f"presidio detected {r.entity_type}"))
                self._record(rule_id)
                first_rule = first_rule or rule_id
        return first_rule

    def _record(self, rule_id: str) -> None:
        self.hits[rule_id] = self.hits.get(rule_id, 0) + 1

    def screen(self, messages: list[Message]) -> ScreenResult:
        violations: list[Violation] = []
        total_chars = sum(len(m.content) for m in messages)

        # Blocking rules run against the raw input first.
        blocking_rule: str | None = None
        for m in messages:
            for rule_id, pattern in _BLOCK_PATTERNS:
                if pattern.search(m.content):
                    violations.append(Violation(rule_id, "block", f"matched {rule_id}"))
                    self._record(rule_id)
                    blocking_rule = blocking_rule or rule_id
        if total_chars > self.max_input_chars:
            rule_id = "input_too_long"
            violations.append(
                Violation(rule_id, "block", f"input is {total_chars} chars, limit is {self.max_input_chars}")
            )
            self._record(rule_id)
            blocking_rule = blocking_rule or rule_id
        if self.pii_engine == "presidio":
            # Presidio sees the raw input too, and its detections block
            # rather than redact (see module docstring). It runs even
            # when a regex rule already blocked: the hit counters should
            # show every engine's view of the request.
            presidio_rule = self._presidio_scan(messages, violations)
            blocking_rule = blocking_rule or presidio_rule

        # Redactions are applied to copies either way (the result is only
        # used when not blocked, but counting stays honest).
        redacted: list[Message] = []
        fired_redactions: set[str] = set()
        for m in messages:
            text = m.content
            text, n = _SSN.subn("[REDACTED-SSN]", text)
            if n:
                fired_redactions.add("pii.ssn")
            text, n = _CARD_GROUPED.subn("[REDACTED-CARD]", text)
            if n:
                fired_redactions.add("pii.credit_card")
            bare_hits = 0

            def _bare_repl(match: re.Match) -> str:
                nonlocal bare_hits
                if _luhn_valid(match.group(0)):
                    bare_hits += 1
                    return "[REDACTED-CARD]"
                return match.group(0)

            text = _CARD_BARE.sub(_bare_repl, text)
            if bare_hits:
                fired_redactions.add("pii.credit_card")
            redacted.append(Message(role=m.role, content=text))
        for rule_id in sorted(fired_redactions):
            violations.append(Violation(rule_id, "redact", f"redacted {rule_id}"))
            self._record(rule_id)
            self.redacted_count += 1

        blocked = blocking_rule is not None
        if blocked:
            self.blocked_count += 1
        return ScreenResult(
            blocked=blocked,
            blocking_rule=blocking_rule,
            violations=violations,
            messages=redacted,
        )

    def stats(self) -> dict:
        return {
            "hits_by_rule": dict(self.hits),
            "blocked_requests": self.blocked_count,
            "redacted_requests": self.redacted_count,
            "max_input_chars": self.max_input_chars,
            "pii_engine_requested": self.pii_engine,
            "pii_engine_active": self.pii_engine_active,
        }
