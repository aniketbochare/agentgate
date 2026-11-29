# 0011 — Speech as a governed platform channel, and the survey loop

**Status:** Accepted (2026-11-29)

## Context

Two gaps separated the demo from the production systems it
miniaturizes:

1. **Voice was a browser side-channel.** The console recognized
   speech with the Web Speech API and synthesized with
   speechSynthesis or a browser-held ElevenLabs key. That meant
   voice traffic bypassed everything the platform exists for — no
   tenant scoping, no guardrail screening, no cost ledger — and a
   provider key sat in the browser, where keys do not belong.
   Production voice (the CCaaS world this mirrors) is a *channel the
   platform operates*, with the same governance as chat.
2. **Resolutions produced no signal.** The platform resolved
   conversations and forgot them. Production platforms close the
   loop: CSAT and free-text feedback on resolved conversations are
   the quality signal that dashboards show and — curated — the
   fine-tuning dataset builder (ADR 0010) learns from.

## Decision

**Speech moves server-side** (`app/speech/`), behind provider seams
with the platform's usual selection shape:

- STT: Groq Whisper first (its key already powers the ladder's free
  rung), an OpenAI-compatible Whisper endpoint as the alternate.
- TTS: ElevenLabs first, an OpenAI-compatible TTS endpoint as the
  alternate.
- Both directions sit behind the API-key auth model (they incur
  provider cost and write ledger entries — the definition of a
  mutating endpoint here). Every call writes a cost-ledger entry
  through the gateway's own record path: STT priced per audio
  minute, TTS per 1K characters, from speech tables beside the token
  table in `app/gateway/models.py`.
- Transcripts pass the guardrail screen before they are returned for
  use — PII redacted by the active engine, blocking-rule matches
  refused outright. Synthesis text is screened the same way. Audio
  is processed in memory and never persisted by the service.
- The console prefers the platform endpoints when
  `GET /speech/status` reports a configured provider (MediaRecorder
  → `/speech/transcribe`; replies via `/speech/synthesize`) and
  keeps the browser path as the documented fallback when the server
  has no speech keys. The fallback is a feature: a keyless offline
  demo still talks.

**The survey loop** (`app/surveys.py`) attaches to resolution:

- The offer rule lives in exactly one place
  (`SurveyService.offer_for_status`): a survey is offered **only**
  when a conversation resolved — never on escalated, handed-off or
  unresolved conversations. Agent-run responses carry the offer (or
  `null`); the console renders it in agent mode.
- The instrument is three fields: CSAT 1–5, an optional
  issue-resolved confirmation, and one open question ("What could we
  have done better?"). Free text is PII-scrubbed by the guardrail
  screen and sentiment-scored through the gateway on the tenant's
  route (cheap rungs first; a deterministic lexicon scorer is the
  named offline stand-in, `SURVEY_SENTIMENT=lexicon`).
- Records are structured and tenant-scoped; each completion emits a
  `survey.completed` event through the platform publisher seam; the
  aggregate read (`GET /surveys/summary`: count, mean CSAT,
  sentiment distribution, resolution-confirmation rate) sits behind
  the admin key — the one aggregate read of customer sentiment, and
  gated as such.

## Consequences

- Voice inherits the platform's disciplines instead of bypassing
  them: the ledger shows what a voice minute costs next to what a
  chat turn costs (Section 9 of the design doc has the comparison),
  and a poisoned transcript is refused by the same screen that
  guards typed input.
- The flywheel is explicit: resolution records + survey records are
  the dataset builder's inputs, so today's CSAT 2 with a comment is
  tomorrow's training signal — with the guardrail screen between the
  customer and the dataset in both directions.
- Honest limits: speech providers are fake-tested only in this repo
  (transports are injected; no live audio call is made in tests or
  CI), survey storage is in-memory demo state like the rest of the
  platform's, and the sentiment classifier is a one-word gateway
  prompt — adequate for a three-way distribution, not a research
  instrument, and labelled accordingly.
