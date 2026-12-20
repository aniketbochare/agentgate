"""Output guardrails (ADR 0022): screen what the model says, on every
generation path, under the tenant's policy pack.

Runs inside the Gateway (`Gateway.chat` / `chat_stream`), so RAG, the
agent, surveys and evals are covered without each caller remembering
to screen. Rules, all deterministic, no model call:

- `output.system_prompt_leak` (block) — the completion contains a
  verbatim run of LEAK_MIN_CHARS+ characters (case- and
  whitespace-normalised) from any `system` message of the request.
  RAG context travels in the user message, so extractive answers
  don't trip it.
- `output.denied_term` (block) — a term from the pack's
  `blocked_terms`, case-insensitive, on word boundaries.
- `output.pii.ssn|credit_card|email|phone` — the input side's
  detectors (`detect.py`); redact or block per the pack.

A blocked output is replaced by OUTPUT_BLOCKED_TEXT. Rule ids are
reported; matched content never is.

Streaming (`OutputStreamScreen`): a stream can't be un-sent, so the
screen holds back the tail and releases only up to the last whitespace
at least `window` chars before the end, never cutting through a
pattern match. Redaction is complete on every released segment, and a
leak (50 chars) is detected while still inside the 64-char window.
The cost is that the client reads ~64 chars behind the provider.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..gateway.models import Message
from .detect import CARD_BARE, CARD_GROUPED, EMAIL, MAX_SPACED_MATCH_CHARS, PHONE, PII_DETECTORS, SSN
from .policy import PolicyPack, PolicyRegistry

OUTPUT_BLOCKED_TEXT = (
    "I can't share that response: it was withheld by the platform's output guardrails."
)
LEAK_MIN_CHARS = 50
HOLDBACK_CHARS = 64
LEAK_RULE = "output.system_prompt_leak"
TERM_RULE = "output.denied_term"

assert HOLDBACK_CHARS > max(LEAK_MIN_CHARS, MAX_SPACED_MATCH_CHARS)

_WS = re.compile(r"\s+")


def _normalise(text: str) -> str:
    return _WS.sub(" ", text).strip().lower()


class LeakIndex:
    """Every LEAK_MIN_CHARS-long window of the request's normalised
    system messages, as a set: membership per output window is O(1)."""

    def __init__(self, messages: list[Message], min_chars: int = LEAK_MIN_CHARS):
        self.min_chars = min_chars
        self.shingles: set[str] = set()
        for m in messages:
            if m.role != "system":
                continue
            text = _normalise(m.content)
            for i in range(len(text) - min_chars + 1):
                self.shingles.add(text[i : i + min_chars])

    def found(self, text: str) -> bool:
        if not self.shingles:
            return False
        t = _normalise(text)
        n = self.min_chars
        return any(t[i : i + n] in self.shingles for i in range(len(t) - n + 1))


def _term_patterns(pack: PolicyPack) -> list[re.Pattern]:
    return [re.compile(r"(?<!\w)" + re.escape(t) + r"(?!\w)", re.IGNORECASE) for t in pack.blocked_terms]


def _apply_pii(text: str, pack: PolicyPack) -> tuple[str, list[tuple[str, str]]]:
    """Run the pack's output PII rules over `text`. Returns the redacted
    text and the (rule_id, action) pairs that fired."""
    fired: list[tuple[str, str]] = []
    for rule_id, detector in PII_DETECTORS.items():
        action = pack.output_action(rule_id)
        if action == "off":
            continue
        text, n = detector(text)
        if n:
            fired.append((f"output.{rule_id}", action))
    return text, fired


@dataclass
class OutputVerdict:
    text: str
    rules: list[str]
    blocked: bool
    blocking_rule: str | None


@dataclass
class _TenantCounters:
    hits_by_rule: dict[str, int] = field(default_factory=dict)
    blocked_outputs: int = 0
    redacted_outputs: int = 0


class OutputScreen:
    def __init__(self, policies: PolicyRegistry | None = None, metrics=None):
        self.policies = policies if policies is not None else PolicyRegistry()
        self.metrics = metrics
        self._counters: dict[str, _TenantCounters] = {}

    # -- bookkeeping ------------------------------------------------------
    def _record(self, tenant: str, fired: list[tuple[str, str]], blocked: bool) -> None:
        if not fired:
            return
        c = self._counters.setdefault(tenant, _TenantCounters())
        for rule_id, action in fired:
            c.hits_by_rule[rule_id] = c.hits_by_rule.get(rule_id, 0) + 1
            if self.metrics is not None:
                self.metrics.inc(
                    "agentgate_guardrail_output_total",
                    {"tenant": tenant, "rule": rule_id, "action": action},
                )
        if blocked:
            c.blocked_outputs += 1
        elif any(a == "redact" for _, a in fired):
            c.redacted_outputs += 1

    # -- non-streaming ----------------------------------------------------
    def screen(self, tenant: str, text: str, messages: list[Message]) -> OutputVerdict:
        pack = self.policies.for_tenant(tenant)
        fired: list[tuple[str, str]] = []
        if pack.system_prompt_leak == "block" and LeakIndex(messages).found(text):
            fired.append((LEAK_RULE, "block"))
        if any(p.search(text) for p in _term_patterns(pack)):
            fired.append((TERM_RULE, "block"))
        redacted, pii_fired = _apply_pii(text, pack)
        fired.extend(pii_fired)
        blocking = next((r for r, a in fired if a == "block"), None)
        self._record(tenant, fired, blocking is not None)
        return OutputVerdict(
            text=OUTPUT_BLOCKED_TEXT if blocking else redacted,
            rules=[r for r, _ in fired],
            blocked=blocking is not None,
            blocking_rule=blocking,
        )

    # -- streaming --------------------------------------------------------
    def stream(self, tenant: str, messages: list[Message]) -> "OutputStreamScreen":
        return OutputStreamScreen(self, tenant, self.policies.for_tenant(tenant), messages)

    # -- stats ------------------------------------------------------------
    def stats(self) -> dict:
        tenants = sorted(set(self._counters) | set(self.policies.assignments))
        rows = []
        for t in tenants:
            c = self._counters.get(t, _TenantCounters())
            rows.append(
                {
                    "tenant": t,
                    "pack": self.policies.pack_name(t),
                    "hits_by_rule": dict(c.hits_by_rule),
                    "blocked_outputs": c.blocked_outputs,
                    "redacted_outputs": c.redacted_outputs,
                }
            )
        return {
            "default_pack": self.policies.pack_name(None),
            "tenants": rows,
            "packs": {name: p.describe() for name, p in sorted(self.policies.packs.items())},
        }


@dataclass
class StreamStep:
    text: str  # screened text safe to send now ("" = nothing yet)
    blocking_rule: str | None = None


class OutputStreamScreen:
    """Holdback-window screen for one stream. Call `feed(chunk)` per
    provider chunk and `finish()` once; send each returned `text`; stop
    at the first step with a `blocking_rule`."""

    def __init__(self, screen: OutputScreen, tenant: str, pack: PolicyPack, messages: list[Message]):
        self._screen = screen
        self.tenant = tenant
        self.pack = pack
        self._leak = LeakIndex(messages) if pack.system_prompt_leak == "block" else None
        self._terms = _term_patterns(pack)
        longest_term = max((len(t) for t in pack.blocked_terms), default=0)
        self.window = max(HOLDBACK_CHARS, longest_term + 1)
        self.raw = ""
        self._released = 0  # index into raw: everything before it was sent
        self._fired: list[tuple[str, str]] = []
        self._done = False

    @property
    def rules(self) -> list[str]:
        return [r for r, _ in self._fired]

    def _check_blocks(self, upto: int) -> str | None:
        """Leak and denied-term checks on raw[:upto] (text whose tokens
        are complete). Returns the blocking rule id or None."""
        text = self.raw[:upto]
        if self._leak is not None and self._leak.found(text):
            return LEAK_RULE
        if any(p.search(text) for p in self._terms):
            return TERM_RULE
        return None

    def _safe_cut(self, limit: int) -> int:
        """Largest whitespace index <= limit (and > released) that does
        not fall inside any detector or term match in the unreleased
        text. Returns self._released when nothing can be released."""
        region_start = self._released
        cut = self.raw.rfind(" ", region_start, limit + 1)
        for ws in ("\n", "\t"):
            cut = max(cut, self.raw.rfind(ws, region_start, limit + 1))
        if cut <= region_start:
            return region_start
        region = self.raw[region_start:]
        spans: list[tuple[int, int]] = []
        for pattern in (SSN, CARD_GROUPED, CARD_BARE, EMAIL, PHONE, *self._terms):
            spans.extend((region_start + m.start(), region_start + m.end()) for m in pattern.finditer(region))
        moved = True
        while moved:
            moved = False
            for start, end in spans:
                if start < cut < end:
                    cut = start
                    moved = True
        return max(cut, region_start)

    def _block(self, rule_id: str) -> StreamStep:
        self._fired.append((rule_id, "block"))
        self._screen._record(self.tenant, self._fired, True)
        self._done = True
        return StreamStep(text="", blocking_rule=rule_id)

    def _release(self, cut: int) -> StreamStep:
        segment = self.raw[self._released : cut]
        self._released = cut
        redacted, fired = _apply_pii(segment, self.pack)
        for rule_id, action in fired:
            if action == "block":
                return self._block(rule_id)
            if (rule_id, action) not in self._fired:
                self._fired.append((rule_id, action))
        return StreamStep(text=redacted)

    def feed(self, chunk: str) -> StreamStep:
        if self._done:
            return StreamStep(text="")
        self.raw += chunk
        # Block checks see every complete token (up to the last
        # whitespace), so a term isn't matched as a prefix of a longer
        # word that is still arriving.
        last_ws = max(self.raw.rfind(" "), self.raw.rfind("\n"), self.raw.rfind("\t"))
        if last_ws > 0:
            rule = self._check_blocks(last_ws)
            if rule:
                return self._block(rule)
        cut = self._safe_cut(len(self.raw) - self.window)
        if cut <= self._released:
            return StreamStep(text="")
        return self._release(cut)

    def finish(self) -> StreamStep:
        if self._done:
            return StreamStep(text="")
        rule = self._check_blocks(len(self.raw))
        if rule:
            return self._block(rule)
        step = self._release(len(self.raw))
        if step.blocking_rule is None:
            self._done = True
            self._screen._record(self.tenant, self._fired, False)
        return step
