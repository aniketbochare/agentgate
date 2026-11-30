# 0020 — Transcript email: the resolution loop's records artifact, screened and audited

**Status:** Accepted (2026-11-29)

## Context

The resolution loop had two halves: surveys ask the customer how it
went (ADR 0011, made durable by ADR 0018), and the fine-tuning
flywheel learns from what happened. It was missing the artifact the
customer's own organization asks for: **the transcript**. When a
conversation resolves, enterprise customers — and their compliance
teams — want the record of what the AI said in their own systems,
not in the vendor's console. "The platform emails the customer a
screened, audited transcript" is a records feature; "your agents
can copy-paste the chat window" is not.

Building it naively is easy and wrong. The naive version takes the
conversation text and an email address and sends — which puts
unscreened model output (and whatever PII the customer typed) into
an uncontrolled channel, stores the customer's address wherever
convenient, duplicates on every retry, and has no answer for the
erasure operation (ADR 0017) or the tenant boundary (ADR 0015).
The interesting design work is not the sending; it is the PII
posture, the idempotency, and the interplay with the platform's
existing rules. This ADR records those decisions.

## Decision

### 1. The rule: resolved only, and the vocabulary is shared, not copied

A transcript is offered only when a conversation **resolved** — the
survey rule, deliberately: never on an escalated conversation (the
human agent's system owns that record) and never on an unresolved
or abandoned one. The status set is `app.surveys.RESOLVED_STATUSES`,
**imported** by `app/transcripts.py`, so the two features cannot
drift apart on what "resolved" means. The rule lives in one place:
`TranscriptService.handle_resolution`, called by the API when the
resolving request carries a `customer_email`, and by nothing else.

### 2. Trigger modes: direct by default, event when the deployment wants the stream

`TRANSCRIPT_TRIGGER_MODE` mirrors `SURVEY_TRIGGER_MODE` (ADR 0019)
for the same reasons:

- `direct` (default) — the API delivers in-process at resolution
  time, synchronous with the response the customer is already
  looking at. No broker, no second process, nothing to operate.
- `event` — the API **stages** the delivery (screened content +
  recipient, in a JSONL staging store) and the event-workflow
  consumer discharges it when the conversation's
  `conversation.completed` event arrives, per-tenant FIFO. The
  compose `kafka` profile selects this mode for both services.

The event is the *release signal*, not the data carrier. ADR 0019
deliberately keeps customer text off the event bus, and a customer
email address is more sensitive than message text — so the payload
shape does not change at all. The staged store, shared by the two
processes like the consumer snapshot, carries the content. This is
the honest miniature of the production shape (a transactional
outbox row beside the resolution record, discharged by a worker);
the seam is the store interface, and a Postgres-backed store drops
in without touching the service.

**Idempotency is structural, at the (tenant, conversation_id)
unit.** A conversation that reaches a terminal outcome — sent, or
blocked by the screen — is never processed again: terminal state is
rebuilt from the durable send records at startup, so a restart
cannot resend. A claim set closes the concurrent-duplicate race
inside a process. In event mode, discharge *deletes* the staged
job, so a redelivered event finds nothing to send; the consumer's
own event-id dedupe is the second lock. A provider failure is not
terminal: event-mode retries are bounded (`TRANSCRIPT_MAX_ATTEMPTS`,
default 3), after which the job is dropped and the failure stands
on the record. Tests prove each of these, including across
restarts of both services.

### 3. Provider: stdlib SMTP first, behind a seam; the default sends nothing

`EmailSender` is a seam in the speech pattern: env-selected,
injectable transport, offline default.

- **`LogEmailSender` (default)** — "delivery" is an in-memory
  outbox plus a structured log line carrying the *redacted*
  recipient. The demo and the test suite send no real email, like
  the Null event publisher sends no real events.
- **`SmtpEmailSender`** — real delivery through any SMTP relay via
  the standard library's `smtplib`. This is the first real provider
  *because* it is stdlib: it adds **no dependency at all** — not
  even an optional one, so `requirements.txt` and
  `requirements-optional.txt` are both untouched — and it works
  with every mailbox and relay an operator already has (corporate
  relay, app-password mailbox, local debug server). A metered ESP
  API (SendGrid/SES/Postmark) is one more class behind the same
  seam the day a deployment wants one; nothing about the service
  changes when it lands.

Selection follows the platform conventions: explicit
`EMAIL_PROVIDER` wins; `EMAIL_SMTP_HOST` implies SMTP; otherwise
log. An unknown provider name is a startup error, not a silent
fallback — a typo must not quietly reroute customer email to a log
file.

### 4. PII: the content is screened; the address is barely stored

The two kinds of PII get different treatments, because they have
different jobs:

- **Transcript content** passes the guardrail screen before it is
  rendered or staged: the screen's redacted copies are what gets
  emailed (`[REDACTED-SSN]` and friends), and a blocking rule means
  **no email at all**, with the rule id on the send record. System
  messages are filtered out before screening — a system prompt is
  operator IP and never appears in a customer artifact, enforced in
  the service rather than left to callers.
- **The customer's address** is needed exactly once, at send time.
  The durable send record — the audit trail — stores only a
  **SHA-256 hash** of the normalized address (the join key) and a
  **redacted form** (`j***@example.com`, enough for an operator to
  recognize the recipient, useless for contacting them). The raw
  address appears in no record, no log line (log events carry the
  redaction), no metric label, and no API response. The one place
  it exists durably is a staged job in event mode — delivery
  requires it, the way an outbox row holds its payload — and
  discharge deletes the job. Header injection is refused at the
  boundary: an address with whitespace or control characters is
  not valid input, and subject/from-name values are single-lined
  before they can become headers.

The send record itself is the audit record: tenant, conversation
id, discharging event id (event mode), provider, status
(sent/failed/blocked), reason (rule id or exception class — never
message content), provider message id, cost, timestamp. Failures
are counted (`failures`, the `agentgate_transcript_emails_total`
metric) and recorded per attempt, and **never raised** into the
conversation path: a customer whose conversation resolved must not
see an error because a mail server is down.

### 5. Consent, stated plainly

The address arrives on the resolving request (`customer_email` on
`POST /agents/run`). In production, the customer supplies or
confirms the address in the chat itself; the demo takes the
supplied field at face value. The platform never harvests
addresses from anywhere else, never uses one for anything but this
transcript, and sends exactly one transcript per resolved
conversation. There is no marketing surface here to opt out of;
the artifact is the customer's own record of their own
conversation.

### 6. Configuration: per-tenant, fail-closed, through the secrets seam

`AGENTGATE_TENANT_TRANSCRIPTS` is a JSON object mapping tenant →
`{enabled, from_name, from_address, reply_to, subject}` — JSON,
unlike the `k=v` lists budgets and keys use, because the value is a
record of five fields and does not fit `tenant=value` without
inventing a second grammar; it arrives through the same env/OpenBao
seam as every other config, so a vault document can hold it
verbatim. Global `TRANSCRIPT_FROM_*` / `TRANSCRIPT_REPLY_TO` /
`TRANSCRIPT_SUBJECT_TEMPLATE` provide fallbacks. **Fail-closed:**
malformed JSON, a non-object entry, `"enabled": false`, or no
resolvable from-address all mean the tenant is not configured —
a typo must never silently *enable* a customer-facing email
channel. A tenant with no config gets no transcripts; other
tenants are unaffected. When tenants are configured, the boot log
says so (the budgets convention), naming tenants and provider —
never an address.

### 7. Cost: ledgered like speech, priced honestly at $0.00

Every send records a ledger entry through the gateway's own
`Gateway._record` seam (the speech pattern), so transcript volume
appears in the same per-tenant rollups as chat and speech. The
price comes from `EMAIL_PRICES_PER_MESSAGE` in the gateway price
table: **$0.00 for both shipped routes** — not a rounding shortcut
but the truth: the SMTP route sends through the operator's own
relay, which carries no per-message platform fee, and the log
route sends nothing. A metered ESP joins the table with its
published per-message price the day its provider class exists;
inventing a price for a route that does not meter would corrupt
the ledger's one rule — every figure is sourced or labelled.

### 8. Budget caps do not gate transcript sends — decided, not overlooked

ADR 0016's caps refuse *provider spend* pre-flight. A transcript
send is not gated by them, for three reasons: it is the **record
of spend already incurred**, not new discretionary spend; its
marginal cost is ~zero on both shipped routes; and refusing a
customer their own conversation record because the tenant's
*model* budget is exhausted would punish the customer for the
tenant's billing state — the exact inversion of what the record
is for. Volume is still visible (ledger + metric), so an abusive
pattern is observable; if a future metered ESP makes sends a real
cost line, the cap question reopens with a per-send price in hand.

### 9. Erasure: both stores join the walk

`app/erasure.py` gains a `transcripts` section: send records are
purged from memory and the durable sink (rewritten without the
tenant, so a restart cannot resurrect them), staged jobs are
purged with them — the raw address and screened content they hold
die with the job — and terminal-state keys are cleared. The other
tenant's records are byte-identical afterwards, proven by test.
The ledger entries a send created follow the ledger's own policy
(ADR 0017): retained, anonymized to the `erased` tombstone.
Operator configuration (the tenant's transcript config itself) is
not tenant data and stays, per the same ADR's boundary.

### 10. Content: plain, complete, unbranded

One screened source renders two ways: plain text and simple HTML
(no PDF, no branding engine — the per-tenant from-name is the
brand surface, deliberately). The transcript carries the brand
name, the date, the conversation reference id, a resolution
summary line, and the messages in order, labelled for the reader
("You" / the brand). HTML output escapes everything it embeds,
because transcript content is customer- and model-authored text
being placed inside markup.

## Alternatives considered

- **SendGrid (or SES/Postmark) as the first provider.** A metered
  ESP is the production default at scale — deliverability,
  bounces, suppression lists. Rejected as the *first* provider
  here: it adds an SDK dependency and an account requirement to
  prove a channel that stdlib SMTP proves with neither. The seam
  is the decision; the ESP is a later class behind it, priced in
  the table when it lands.
- **Carry the transcript in the event payload.** One less store —
  and customer text plus a customer email address on a
  general-purpose bus with replay and retention semantics designed
  for operational data. ADR 0019 already refused this for training
  text; refusing it for transcripts is the same call, stronger.
- **A separate transcript microservice.** The discharge worker is
  already a separate *process* in event mode (the event-workflow
  consumer). A separate service boundary buys nothing at this
  scale and costs a second deployment unit; the module seam is
  where the split would happen.
- **Store the raw address "for support lookups."** The hash is the
  lookup key — support can verify "did we email the holder of
  address X about conversation Y" by hashing X. The raw address
  buys convenience for a case the hash already covers, at the
  price of a PII store with breach value. Rejected.
- **Gate sends on budget caps for consistency.** Considered and
  rejected in §8: consistency with the spend-control rule is not
  the same as correctness — the transcript is a record, not a
  purchase.
- **PDF attachment.** Records teams ask for PDFs; customers read
  email. Text + HTML covers the inbox artifact; a PDF renderer is
  a dependency and a formatting engine for a v2 ask, noted rather
  than built.

## Honest limits

- **No bounce/complaint handling.** SMTP delivery is fire-and-
  record: a relay acceptance is `sent`. Bounce processing,
  suppression lists, and deliverability monitoring are the ESP
  chapter that §3's alternative names; nothing here pretends to
  them.
- **The staging store is a shared file in the miniature.** In
  event mode the API and the consumer both write the staging
  store (stage / discharge-rewrite) at demo write rates; the
  production shape is the transactional store beside the outbox
  (ADR 0019's own stated end-state), behind the same store seam.
- **Direct mode is synchronous.** The send happens inside the
  resolving request (bounded by `EMAIL_SMTP_TIMEOUT`, default
  15s, and a failure never fails the request). A deployment that
  cares about tail latency over delivery decoupling selects
  event mode — that is what the mode is for.
- **Screening is the platform's screen.** The guardrails are
  deterministic rules plus the Presidio option (ADR 0005): they
  redact known PII shapes and block known injection patterns;
  they are a floor, not a guarantee that no sensitive string can
  appear in a transcript. The blocking posture (no send on a
  block) is the conservative default where the screen is unsure.
- **One conversation, one transcript — by conversation id.** The
  agent-run surface gives a run one task/answer pair, so the
  transcript is that pair; a multi-turn chat surface feeding the
  same service passes its full message list, and the service is
  written against the list, not the pair.
