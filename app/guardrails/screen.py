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
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..gateway import Message

DEFAULT_MAX_INPUT_CHARS = 8000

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
        }
