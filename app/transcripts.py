"""Transcript email: the resolution loop's records artifact (ADR 0020).

When a conversation resolves, the customer gets the transcript in
their inbox. It reads as a courtesy; in enterprise deals it is a
records feature — the customer's own compliance team wants the
artifact of what the AI said, and "the platform emails it, screened
and audited" is a different answer from "your agents can copy-paste
the chat window."

The rule, shared with surveys and enforced in exactly one place
(`handle_resolution`): **a transcript is offered only when a
conversation resolved.** Never on an escalated conversation (the
human agent's system owns that record), never on an unresolved or
abandoned one. The status vocabulary is the survey module's
`RESOLVED_STATUSES`, imported — the two features cannot drift apart
on what "resolved" means.

Trigger modes (`TRANSCRIPT_TRIGGER_MODE`), mirroring
`SURVEY_TRIGGER_MODE` (ADR 0019):

- `direct` (default) — the API sends in-process at resolution time,
  synchronously with the response the customer is already looking
  at, no broker needed.
- `event` — the API *stages* the delivery (screened content +
  recipient, in the staging store) and the event-workflow consumer
  discharges it when the conversation's completion event arrives.
  The event is the release signal, not the data carrier: ADR 0019
  keeps customer text off the bus on purpose, so the staged store —
  shared by the two processes like the consumer snapshot — carries
  the content, and per-tenant FIFO discharge pairs signals with
  staged jobs in resolution order. The staged store is also the
  idempotency record: a discharged job is gone, so neither a
  redelivered event nor a consumer restart can send it twice.

PII is the real design work here, and it is not symmetric:

- **Transcript content** passes the guardrail screen before it is
  rendered or staged: redactions are applied to the copy that
  leaves the building, and a blocking rule means no email at all,
  with the rule id recorded. System messages are filtered out
  before screening — a system prompt is operator IP and never
  appears in a customer artifact, enforced here rather than left
  to callers.
- **The customer's address** is needed exactly once, at send time.
  The durable send record stores only a SHA-256 hash (the join key
  for "did we already email this customer about this
  conversation") and a redacted form (`a***@example.com`) for
  operator recognition — never the raw address, and the raw
  address never appears in a log line. In event mode the staged
  job necessarily holds the raw address until discharge (delivery
  requires it, the way an outbox row holds its payload); discharge
  deletes the job, and tenant erasure purges staged jobs with
  everything else.

Consent, stated plainly: the address arrives on the resolving
request (`customer_email` on `POST /agents/run`) — in production
the customer supplies or confirms it in the chat itself; the demo
takes the supplied field at face value. The platform never harvests
addresses from anywhere else, and an address is used for exactly
one thing: this transcript, once.

Cost: every send is ledgered through the gateway's own record seam
(the speech pattern), priced from `EMAIL_PRICES_PER_MESSAGE` —
$0.00 for both shipped routes, because the SMTP route sends through
the operator's own relay and carries no per-message platform fee.
The ledger entry exists so volume is visible in the same rollups
as everything else, not because the platform invents a price.
Budget caps (ADR 0016) do **not** gate transcript sends: a
transcript is the record of spend already incurred, it is
near-zero marginal cost, and refusing a customer their records
because the tenant's *model* budget is spent would punish the
customer for the tenant's billing state. ADR 0020 records that
decision and its reasoning.

Failures are counted (`failures`, per-attempt send records), never
raised into the chat path: a customer whose conversation resolved
must not see an error because a mail server is down.
"""
from __future__ import annotations

import hashlib
import html
import json
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .gateway import Message
from .gateway.models import EMAIL_PRICES_PER_MESSAGE, LedgerEntry
from .guardrails import GuardrailScreen
from .observability import log_event
from .surveys import RESOLVED_STATUSES

TRIGGER_MODE_ENV = "TRANSCRIPT_TRIGGER_MODE"
TENANT_CONFIG_ENV = "AGENTGATE_TENANT_TRANSCRIPTS"
RECORDS_PATH_ENV = "TRANSCRIPT_JSONL_PATH"
STAGING_PATH_ENV = "TRANSCRIPT_STAGING_PATH"
MAX_ATTEMPTS_ENV = "TRANSCRIPT_MAX_ATTEMPTS"
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_SUBJECT_TEMPLATE = "Your conversation transcript — {conversation_id}"
TRIGGER_MODES = ("direct", "event")

_EMAIL_RE = re.compile(r"^[^@\s\r\n]{1,64}@[^@\s\r\n]{1,255}\.[^@\s\r\n]{1,63}$")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ----------------------------------------------------------------------
# The customer's address: validation, redaction, hashing
# ----------------------------------------------------------------------
def valid_address(address: str) -> bool:
    """Conservative shape check. Anything with whitespace or a
    header-breaking character is not an address; it is refused
    before it can reach a store, a header, or a log."""
    return bool(address) and len(address) <= 320 and bool(_EMAIL_RE.match(address))


def redact_address(address: str) -> str:
    """`a***@example.com` — enough for an operator to recognise the
    recipient in a record, useless for contacting them."""
    local, _, domain = address.partition("@")
    return f"{local[:1]}***@{domain}" if local else "***"


def hash_address(address: str) -> str:
    """SHA-256 of the normalised address: the audit join key. Two
    records for the same customer share a hash; the hash cannot be
    turned back into the address."""
    return hashlib.sha256(address.strip().lower().encode("utf-8")).hexdigest()


def _sanitize_header(value: str) -> str:
    """One line, no CR/LF: a config value or template result must
    never become a second header."""
    return " ".join(str(value).replace("\r", " ").replace("\n", " ").split())


# ----------------------------------------------------------------------
# Per-tenant configuration
# ----------------------------------------------------------------------
@dataclass(frozen=True)
class TranscriptTenantConfig:
    tenant: str
    from_name: str
    from_address: str
    reply_to: str = ""
    subject_template: str = DEFAULT_SUBJECT_TEMPLATE


def parse_tenant_transcripts(raw: str | None, defaults: dict) -> dict[str, TranscriptTenantConfig]:
    """Parse `AGENTGATE_TENANT_TRANSCRIPTS`: a JSON object mapping
    tenant -> {enabled, from_name, from_address, reply_to, subject}.

    JSON, unlike the k=v lists budgets and keys use, because the
    per-tenant value here is a record, not a scalar — five fields
    do not fit `tenant=value` without inventing a second grammar.
    The value arrives through the same env/secrets seam as every
    other config (an OpenBao document can hold it verbatim).

    Fail-closed throughout: malformed JSON, a non-object entry, an
    entry without a resolvable from_address, or `"enabled": false`
    all mean the tenant is NOT configured — a typo in this config
    must never silently enable a customer-facing email channel.
    """
    if not raw or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        log_event(
            "transcript_config_invalid",
            level="warning",
            detail="AGENTGATE_TENANT_TRANSCRIPTS is not valid JSON; transcript email is disabled for all tenants.",
        )
        return {}
    if not isinstance(parsed, dict):
        return {}
    configs: dict[str, TranscriptTenantConfig] = {}
    for tenant, entry in parsed.items():
        if not isinstance(entry, dict) or entry.get("enabled") is False:
            continue
        from_address = str(entry.get("from_address") or defaults.get("from_address") or "").strip()
        if not from_address or not valid_address(from_address):
            continue
        configs[str(tenant)] = TranscriptTenantConfig(
            tenant=str(tenant),
            from_name=str(entry.get("from_name") or defaults.get("from_name") or tenant),
            from_address=from_address,
            reply_to=str(entry.get("reply_to") or defaults.get("reply_to") or ""),
            subject_template=str(entry.get("subject") or defaults.get("subject_template") or DEFAULT_SUBJECT_TEMPLATE),
        )
    return configs


def tenant_transcript_configs(env: dict | None = None) -> dict[str, TranscriptTenantConfig]:
    env = os.environ if env is None else env
    defaults = {
        "from_name": (env.get("TRANSCRIPT_FROM_NAME") or "").strip(),
        "from_address": (env.get("TRANSCRIPT_FROM_ADDRESS") or "").strip(),
        "reply_to": (env.get("TRANSCRIPT_REPLY_TO") or "").strip(),
        "subject_template": (env.get("TRANSCRIPT_SUBJECT_TEMPLATE") or "").strip(),
    }
    return parse_tenant_transcripts(env.get(TENANT_CONFIG_ENV), defaults)


def trigger_mode(env: dict | None = None) -> str:
    env = os.environ if env is None else env
    mode = (env.get(TRIGGER_MODE_ENV) or "direct").strip().lower()
    if mode not in TRIGGER_MODES:
        raise ValueError(f"{TRIGGER_MODE_ENV} must be one of {TRIGGER_MODES}, got {mode!r}")
    return mode


# ----------------------------------------------------------------------
# Email providers: the seam (speech's shape — env-selected, injectable
# transport, offline default that sends nothing real)
# ----------------------------------------------------------------------
class TranscriptError(Exception):
    """Base class for transcript delivery failures."""


class EmailSender:
    """Provider contract: deliver one message, return a provider
    message id (or "" when the provider gives none). Raise on
    failure — the service counts it and moves on."""

    name = "base"
    model = "base"

    def send(self, *, to: str, from_address: str, from_name: str, reply_to: str,
             subject: str, text: str, html_body: str) -> str:
        raise NotImplementedError


class LogEmailSender(EmailSender):
    """The offline default: "delivery" is an in-memory outbox plus a
    structured log line carrying the REDACTED recipient. Nothing
    leaves the process — the demo and the test suite send no real
    email, exactly like the Null event publisher sends no real
    events. `sent` is the fake's mailbox for tests and demos; it is
    process-local state, not a record store (the durable record is
    the service's send record, which never holds a raw address)."""

    name = "log"
    model = "log"

    def __init__(self):
        self.sent: list[dict] = []

    def send(self, *, to: str, from_address: str, from_name: str, reply_to: str,
             subject: str, text: str, html_body: str) -> str:
        message_id = f"log-{uuid.uuid4().hex[:12]}"
        self.sent.append(
            {
                "message_id": message_id,
                "to": to,
                "from_address": from_address,
                "from_name": from_name,
                "reply_to": reply_to,
                "subject": subject,
                "text": text,
                "html": html_body,
            }
        )
        log_event(
            "transcript_email_sent",
            provider=self.name,
            recipient=redact_address(to),
            message_id=message_id,
        )
        return message_id


class SmtpEmailSender(EmailSender):
    """Real delivery through any SMTP relay, stdlib only.

    Why SMTP is the first real provider (ADR 0020): `smtplib` is in
    the standard library, so this route adds no dependency at all —
    not even an optional one — and it works with every mailbox and
    relay an operator already has (a corporate relay, a Gmail app
    password, a local debug server). A metered ESP API (SendGrid
    and friends) is one more class behind this same seam the day a
    deployment wants one; it is not needed to prove the channel.

    The transport factory is injectable so tests drive a fake SMTP
    client; production builds a real `smtplib.SMTP`.
    """

    name = "smtp"
    model = "smtp"

    def __init__(self, host: str, *, port: int = 587, username: str = "", password: str = "",
                 starttls: bool = True, timeout: float = 15.0, transport_factory=None):
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.starttls = starttls
        self.timeout = timeout
        self._transport_factory = transport_factory

    def _connect(self):
        if self._transport_factory is not None:
            return self._transport_factory(self.host, self.port, timeout=self.timeout)
        import smtplib

        return smtplib.SMTP(self.host, self.port, timeout=self.timeout)

    def send(self, *, to: str, from_address: str, from_name: str, reply_to: str,
             subject: str, text: str, html_body: str) -> str:
        from email.message import EmailMessage
        from email.utils import formataddr

        message = EmailMessage()
        message["From"] = formataddr((_sanitize_header(from_name), from_address))
        message["To"] = to
        if reply_to:
            message["Reply-To"] = reply_to
        message["Subject"] = _sanitize_header(subject)
        message.set_content(text)
        message.add_alternative(html_body, subtype="html")
        with self._connect() as client:
            if self.starttls and hasattr(client, "starttls"):
                client.starttls()
            if self.username:
                client.login(self.username, self.password)
            client.send_message(message)
        return str(message.get("Message-ID") or "")


def build_email_sender(env: dict | None = None) -> EmailSender:
    """Env selection, the platform's usual conventions: an explicit
    `EMAIL_PROVIDER` wins; `EMAIL_SMTP_HOST` implies SMTP; otherwise
    the log sender (nothing real is sent)."""
    env = os.environ if env is None else env
    selected = (env.get("EMAIL_PROVIDER") or "").strip().lower()
    host = (env.get("EMAIL_SMTP_HOST") or "").strip()
    if selected == "smtp" or (not selected and host):
        if not host:
            raise RuntimeError("EMAIL_PROVIDER=smtp requires EMAIL_SMTP_HOST")
        return SmtpEmailSender(
            host,
            port=int(env.get("EMAIL_SMTP_PORT") or 587),
            username=(env.get("EMAIL_SMTP_USERNAME") or "").strip(),
            password=env.get("EMAIL_SMTP_PASSWORD") or "",
            starttls=(env.get("EMAIL_SMTP_STARTTLS") or "true").strip().lower() != "false",
            timeout=float(env.get("EMAIL_SMTP_TIMEOUT") or 15.0),
        )
    if selected in ("", "log"):
        return LogEmailSender()
    raise RuntimeError(f"EMAIL_PROVIDER={selected!r} is not a known provider; expected smtp or log")


# ----------------------------------------------------------------------
# Rendering: one screened source, two plain renderings (text + simple
# HTML). No PDF, no branding engine — the per-tenant from-name is the
# brand surface, deliberately.
# ----------------------------------------------------------------------
_ROLE_LABELS = {"user": "You", "assistant": "Assistant"}


def _label(role: str, brand: str) -> str:
    if role == "assistant":
        return brand
    return _ROLE_LABELS.get(role, role.replace("_", " ").title())


def render_transcript(
    config: TranscriptTenantConfig,
    *,
    conversation_id: str,
    messages: list[Message],
    summary: str,
    when: str,
) -> tuple[str, str, str]:
    """Render (subject, text, html) from the SCREENED messages.
    System messages never reach this function (the service filters
    them); the renderer additionally escapes everything it puts in
    HTML, because transcript content is customer- and model-authored
    text being placed inside markup."""
    brand = config.from_name
    try:
        subject = config.subject_template.format(
            brand=brand, tenant=config.tenant, conversation_id=conversation_id, date=when[:10]
        )
    except (KeyError, IndexError, ValueError):
        subject = DEFAULT_SUBJECT_TEMPLATE.format(conversation_id=conversation_id)
    subject = _sanitize_header(subject)

    lines = [
        f"{brand} — conversation transcript",
        f"Date: {when}",
        f"Reference: {conversation_id}",
        "",
        summary,
        "",
        "-" * 60,
        "",
    ]
    html_parts = [
        f"<h1>{html.escape(brand)} — conversation transcript</h1>",
        f"<p>Date: {html.escape(when)}<br>Reference: {html.escape(conversation_id)}</p>",
        f"<p>{html.escape(summary)}</p>",
        "<hr>",
    ]
    for message in messages:
        label = _label(message.role, brand)
        lines.append(f"{label}:")
        lines.append(message.content)
        lines.append("")
        html_parts.append(
            f"<p><strong>{html.escape(label)}:</strong><br>{html.escape(message.content)}</p>"
        )
    return subject, "\n".join(lines).rstrip() + "\n", "\n".join(html_parts) + "\n"


# ----------------------------------------------------------------------
# Durable stores (the surveys sink pattern, ADR 0018: append-only
# JSONL, atomic replace for rewrites, env-selected, inert when
# unconfigured). Two stores with two different PII postures:
#
# - Send records: the audit trail. Hash + redaction only, ever.
# - Staged jobs (event mode): pending deliveries. These hold the
#   raw recipient and the screened content because delivery needs
#   them; a job is deleted the moment it discharges, and erasure
#   purges the store. Nothing else in the platform keeps a raw
#   customer address.
# ----------------------------------------------------------------------
class JsonlStore:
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


def _job_key(tenant: str, conversation_id: str) -> str:
    return f"{tenant}\x00{conversation_id}"


class TranscriptService:
    """Owns the resolved-only rule, the screening, the rendering,
    the delivery (now or staged), the audit record, and the
    idempotency that makes "exactly one transcript per resolved
    conversation" structural rather than hoped for.

    Idempotency unit: (tenant, conversation_id). A conversation
    that reached a terminal outcome — sent, or blocked by the
    screen — is never processed again, including after a restart:
    terminal state is rebuilt from the durable send records at
    construction. A failed send is NOT terminal (the provider may
    recover); event-mode retries are bounded by `max_attempts`.
    """

    def __init__(
        self,
        *,
        sender: EmailSender | None = None,
        screen: GuardrailScreen | None = None,
        ledger_record=None,
        configs: dict[str, TranscriptTenantConfig] | None = None,
        trigger_mode: str = "direct",
        records_store: JsonlStore | None = None,
        staging_store: JsonlStore | None = None,
        metrics=None,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    ):
        if trigger_mode not in TRIGGER_MODES:
            raise ValueError(f"trigger_mode must be one of {TRIGGER_MODES}, got {trigger_mode!r}")
        self.sender = sender or LogEmailSender()
        self.screen = screen or GuardrailScreen()
        # The ledger seam is the gateway's own record callable (the
        # speech pattern): a transcript send lands in the same
        # ledger — and the same sink — as a chat or a speech call.
        # `entries` mirrors everything locally for tests and for the
        # event-workflow process, which has no gateway.
        self.ledger_record = ledger_record
        self.entries: list[LedgerEntry] = []
        self.configs = configs if configs is not None else {}
        self.trigger_mode = trigger_mode
        self.records_store = records_store
        self.staging_store = staging_store
        self.metrics = metrics
        self.max_attempts = max_attempts
        self.failures = 0
        self.sink_errors = 0
        self._records: dict[str, list[dict]] = {}  # tenant -> [send record]
        self._terminal: dict[str, str] = {}  # job key -> terminal status ("sent" | "blocked")
        self._staged: dict[str, dict] = {}  # job key -> staged job (insertion-ordered: FIFO)
        self._claimed: set[str] = set()  # job keys mid-processing (the duplicate check's race guard)
        self._lock = threading.Lock()
        self._restore()

    # -- construction / restore --------------------------------------
    def _restore(self) -> None:
        """Rebuild records, terminal state, and staged jobs from the
        durable stores. A store that cannot be read degrades to
        empty with the failure counted — the service must still
        start (the surveys posture)."""
        if self.records_store is not None:
            try:
                for record in self.records_store.load():
                    tenant = record.get("tenant")
                    if not tenant:
                        continue
                    self._records.setdefault(tenant, []).append(record)
                    if record.get("status") in ("sent", "blocked"):
                        self._terminal[_job_key(tenant, record.get("conversation_id", ""))] = record["status"]
            except Exception:
                self.sink_errors += 1
        if self.staging_store is not None:
            try:
                for job in self.staging_store.load():
                    if job.get("tenant") and job.get("conversation_id"):
                        self._staged[_job_key(job["tenant"], job["conversation_id"])] = job
            except Exception:
                self.sink_errors += 1

    # -- configuration -------------------------------------------------
    def config_for(self, tenant: str) -> TranscriptTenantConfig | None:
        return self.configs.get(tenant)

    # -- the rule ------------------------------------------------------
    def handle_resolution(
        self,
        tenant: str,
        *,
        conversation_id: str,
        customer_email: str | None,
        messages: list[Message],
        status: str | None,
        summary: str | None = None,
        event_id: str | None = None,
    ) -> dict:
        """The one entry point for a finished conversation. Returns
        an outcome dict; never raises for a delivery problem.

        Outcomes: not_resolved | disabled | no_address |
        invalid_address | duplicate | blocked | staged | sent |
        failed. Only blocked/sent/failed write a send record (the
        audit trail is about deliveries, not about offers declined
        by the rule — the surveys posture)."""
        base = {"tenant": tenant, "conversation_id": conversation_id}
        if not status or status.lower() not in RESOLVED_STATUSES:
            return {**base, "outcome": "not_resolved"}
        config = self.config_for(tenant)
        if config is None:
            return {**base, "outcome": "disabled"}
        if not customer_email or not customer_email.strip():
            return {**base, "outcome": "no_address"}
        address = customer_email.strip()
        if not valid_address(address):
            return {**base, "outcome": "invalid_address"}
        key = _job_key(tenant, conversation_id)
        with self._lock:
            if key in self._terminal:
                return {**base, "outcome": "duplicate", "prior_status": self._terminal[key]}
            if key in self._staged:
                return {**base, "outcome": "duplicate", "prior_status": "staged"}
            if key in self._claimed:
                return {**base, "outcome": "duplicate", "prior_status": "in_progress"}
            # Claim the conversation before the (unlocked) screen
            # and send, so two simultaneous resolutions of the same
            # conversation cannot both deliver. The claim is
            # released when processing ends; durable state
            # (terminal / staged) is what later calls check.
            self._claimed.add(key)
        try:
            return self._process_resolution(
                tenant,
                config,
                key=key,
                conversation_id=conversation_id,
                address=address,
                messages=messages,
                summary=summary,
                event_id=event_id,
            )
        finally:
            with self._lock:
                self._claimed.discard(key)

    def _process_resolution(
        self,
        tenant: str,
        config: TranscriptTenantConfig,
        *,
        key: str,
        conversation_id: str,
        address: str,
        messages: list[Message],
        summary: str | None,
        event_id: str | None,
    ) -> dict:
        base = {"tenant": tenant, "conversation_id": conversation_id}
        # System messages are operator IP: filtered before the
        # screen ever sees them, so they cannot reach a rendering,
        # a staging row, or an inbox.
        visible = [m for m in messages if m.role != "system"]
        screened = self.screen.screen(visible, tenant=tenant)
        if screened.blocked:
            record = self._write_record(
                tenant,
                conversation_id=conversation_id,
                address=address,
                status="blocked",
                reason=screened.blocking_rule or "",
                event_id=event_id,
            )
            with self._lock:
                self._terminal[key] = "blocked"
            self._count_metric(tenant, "blocked")
            return {**base, "outcome": "blocked", "rule": screened.blocking_rule, "record": record}
        clean = screened.messages
        when = _now()
        summary_text = summary or (
            f"This conversation was resolved on {when[:10]}. "
            "Your transcript follows for your records."
        )
        subject, text, html_body = render_transcript(
            config,
            conversation_id=conversation_id,
            messages=clean,
            summary=summary_text,
            when=when,
        )
        if self.trigger_mode == "event":
            job = {
                "tenant": tenant,
                "conversation_id": conversation_id,
                "recipient": address,
                "subject": subject,
                "text": text,
                "html": html_body,
                "attempts": 0,
                "staged_at": when,
            }
            with self._lock:
                self._staged[key] = job
                self._persist_staged_locked()
            log_event("transcript_staged", tenant=tenant, conversation_id=conversation_id)
            return {**base, "outcome": "staged"}
        return self._deliver(
            tenant,
            config,
            conversation_id=conversation_id,
            address=address,
            subject=subject,
            text=text,
            html_body=html_body,
            event_id=event_id,
        )

    # -- event mode: discharge -----------------------------------------
    def discharge_staged(self, tenant: str, *, event_id: str | None = None) -> dict:
        """Deliver the tenant's oldest staged transcript (FIFO).

        Called by the event-workflow consumer when a
        conversation.completed event for this tenant arrives: the
        event is the release signal, this store is the content
        carrier. The job is removed from staging only on a terminal
        outcome (sent, or attempts exhausted); a retryable failure
        keeps the job with its attempt counted, so the next signal
        can retry it. A redelivered event after a successful
        discharge finds no job and changes nothing — that, plus the
        consumer's own event-id dedupe, is what makes the send
        exactly-once in effect."""
        with self._lock:
            key = next((k for k, job in self._staged.items() if job["tenant"] == tenant), None)
            job = self._staged.get(key) if key else None
            if job is not None:
                if key in self._claimed:
                    return {"tenant": tenant, "outcome": "duplicate", "prior_status": "in_progress"}
                self._claimed.add(key)
        if job is None:
            return {"tenant": tenant, "outcome": "no_staged_job"}
        try:
            return self._discharge_job(tenant, key, job, event_id=event_id)
        finally:
            with self._lock:
                self._claimed.discard(key)

    def _discharge_job(self, tenant: str, key: str, job: dict, *, event_id: str | None) -> dict:
        config = self.config_for(tenant)
        if config is None:
            # Config was withdrawn after staging: the job can never
            # be delivered as addressed. Drop it and say so in the
            # record rather than retrying forever.
            with self._lock:
                self._staged.pop(key, None)
                self._persist_staged_locked()
            record = self._write_record(
                tenant,
                conversation_id=job["conversation_id"],
                address=job["recipient"],
                status="failed",
                reason="tenant_config_withdrawn",
                event_id=event_id,
            )
            return {"tenant": tenant, "outcome": "failed", "record": record}
        outcome = self._deliver(
            tenant,
            config,
            conversation_id=job["conversation_id"],
            address=job["recipient"],
            subject=job["subject"],
            text=job["text"],
            html_body=job["html"],
            event_id=event_id,
        )
        with self._lock:
            if outcome["outcome"] == "sent":
                self._staged.pop(key, None)
                self._persist_staged_locked()
            elif outcome["outcome"] == "failed":
                job["attempts"] = int(job.get("attempts", 0)) + 1
                if job["attempts"] >= self.max_attempts:
                    self._staged.pop(key, None)
                self._persist_staged_locked()
        return outcome

    # -- delivery --------------------------------------------------------
    def _deliver(
        self,
        tenant: str,
        config: TranscriptTenantConfig,
        *,
        conversation_id: str,
        address: str,
        subject: str,
        text: str,
        html_body: str,
        event_id: str | None,
    ) -> dict:
        started = time.perf_counter()
        try:
            message_id = self.sender.send(
                to=address,
                from_address=config.from_address,
                from_name=config.from_name,
                reply_to=config.reply_to,
                subject=subject,
                text=text,
                html_body=html_body,
            )
        except Exception as exc:  # noqa: BLE001 - counted, never raised into a request path
            self.failures += 1
            record = self._write_record(
                tenant,
                conversation_id=conversation_id,
                address=address,
                status="failed",
                reason=type(exc).__name__,
                event_id=event_id,
            )
            self._count_metric(tenant, "failed")
            log_event(
                "transcript_email_failed",
                level="warning",
                tenant=tenant,
                conversation_id=conversation_id,
                provider=self.sender.name,
                recipient=redact_address(address),
                error=type(exc).__name__,
            )
            return {"tenant": tenant, "conversation_id": conversation_id, "outcome": "failed", "record": record}
        latency_ms = (time.perf_counter() - started) * 1000.0
        cost = EMAIL_PRICES_PER_MESSAGE.get(self.sender.name, 0.0)
        self._emit_ledger(tenant, cost, latency_ms)
        record = self._write_record(
            tenant,
            conversation_id=conversation_id,
            address=address,
            status="sent",
            reason="",
            event_id=event_id,
            message_id=message_id,
            cost_usd=cost,
        )
        with self._lock:
            self._terminal[_job_key(tenant, conversation_id)] = "sent"
        self._count_metric(tenant, "sent")
        return {
            "tenant": tenant,
            "conversation_id": conversation_id,
            "outcome": "sent",
            "message_id": message_id,
            "record": record,
        }

    def _emit_ledger(self, tenant: str, cost: float, latency_ms: float) -> None:
        entry = LedgerEntry(
            provider=f"email:{self.sender.name}",
            model=self.sender.model,
            tenant=tenant,
            tokens_in=0,
            tokens_out=0,
            cost_usd=cost,
            latency_ms=latency_ms,
            ok=True,
            cached=False,
        )
        self.entries.append(entry)
        if self.ledger_record is not None:
            try:
                self.ledger_record(entry)
            except Exception:
                pass  # a ledger sink failure never fails a delivery (the speech posture)

    def _count_metric(self, tenant: str, status: str) -> None:
        if self.metrics is not None:
            try:
                self.metrics.inc(
                    "agentgate_transcript_emails_total", {"tenant": tenant, "status": status}
                )
            except Exception:
                pass  # metrics are observability, never the delivery path

    # -- records ---------------------------------------------------------
    def _write_record(
        self,
        tenant: str,
        *,
        conversation_id: str,
        address: str,
        status: str,
        reason: str,
        event_id: str | None,
        message_id: str = "",
        cost_usd: float = 0.0,
    ) -> dict:
        """The audit record. Hash + redaction only — the raw address
        and the transcript content are never written here, by
        construction (this function does not receive the content)."""
        record = {
            "record_id": uuid.uuid4().hex,
            "tenant": tenant,
            "conversation_id": conversation_id,
            "event_id": event_id,
            "recipient_hash": hash_address(address),
            "recipient_redacted": redact_address(address),
            "provider": self.sender.name,
            "status": status,
            "reason": reason,
            "message_id": message_id,
            "cost_usd": cost_usd,
            "created_at": _now(),
        }
        with self._lock:
            self._records.setdefault(tenant, []).append(record)
        if self.records_store is not None:
            try:
                self.records_store.append(record)
            except Exception:
                # Counted, never raised (the ledger sink's posture):
                # the delivery already happened; the durable audit
                # copy has a gap, and the counter is how an operator
                # knows.
                self.sink_errors += 1
        return record

    def list_records(self, tenant: str) -> list[dict]:
        return list(self._records.get(tenant, []))

    def staged_jobs(self, tenant: str) -> list[dict]:
        return [job for job in self._staged.values() if job["tenant"] == tenant]

    def _persist_staged_locked(self) -> None:
        """Rewrite the staging store from memory. Caller holds the
        lock. A failure propagates: claiming a job was unstaged
        when the durable copy still holds it (with a raw address)
        would be a compliance falsehood — the erasure posture from
        ADR 0018, applied to the store that holds PII."""
        if self.staging_store is not None:
            self.staging_store.replace_all(list(self._staged.values()))

    # -- erasure (ADR 0017) ----------------------------------------------
    def purge_tenant(self, tenant: str) -> dict:
        """Remove every trace of `tenant` (tenant erasure): send
        records from memory and the durable sink (rewritten without
        them, so a restart cannot resurrect them), staged jobs —
        raw address and screened content included — and the
        terminal-state keys. Returns counts. A sink rewrite failure
        propagates, as with surveys: erasure never reports success
        for a durable copy it failed to purge."""
        with self._lock:
            records = self._records.pop(tenant, [])
            staged_keys = [k for k, job in self._staged.items() if job["tenant"] == tenant]
            for k in staged_keys:
                self._staged.pop(k, None)
            terminal_keys = [k for k in self._terminal if k.startswith(f"{tenant}\x00")]
            for k in terminal_keys:
                self._terminal.pop(k, None)
            if self.staging_store is not None and staged_keys:
                self._persist_staged_locked()
        if self.records_store is not None and records:
            remaining = [r for rows in self._records.values() for r in rows]
            self.records_store.replace_all(remaining)
        return {"records_removed": len(records), "staged_removed": len(staged_keys)}


def build_transcript_service(
    env: dict | None = None,
    *,
    screen: GuardrailScreen | None = None,
    ledger_record=None,
    metrics=None,
) -> TranscriptService:
    """Env-selected construction, the platform's usual shape. The
    service is always constructed (like surveys); with no tenant
    configured it simply declines every resolution as `disabled`,
    which is the feature's off state."""
    env = os.environ if env is None else env
    records_path = (env.get(RECORDS_PATH_ENV) or "").strip()
    staging_path = (env.get(STAGING_PATH_ENV) or "").strip()
    return TranscriptService(
        sender=build_email_sender(env),
        screen=screen,
        ledger_record=ledger_record,
        configs=tenant_transcript_configs(env),
        trigger_mode=trigger_mode(env),
        records_store=JsonlStore(records_path) if records_path else None,
        staging_store=JsonlStore(staging_path) if staging_path else None,
        metrics=metrics,
        max_attempts=int(env.get(MAX_ATTEMPTS_ENV) or DEFAULT_MAX_ATTEMPTS),
    )
