"""Server-side speech: STT and TTS as governed platform channels.

Until now, voice in the console was browser-only (Web Speech API for
recognition, speechSynthesis or a browser-held ElevenLabs key for
synthesis) — fine for a demo, but it meant speech bypassed everything
the platform exists for: no tenant scoping, no cost ledger, no
guardrails, and the provider key sat in the browser. This module
brings speech onto the platform, with the same shape as every other
capability:

- **Provider seams, cheapest-governed first.** STT: Groq's Whisper
  endpoint first (the key already powers the ladder's free rung),
  an OpenAI-compatible Whisper endpoint as the alternate. TTS:
  ElevenLabs first, an OpenAI-compatible TTS endpoint as the
  alternate. Selection is env/config, like every other seam; no key,
  no provider, and the API says so honestly (503) while the console
  falls back to the browser path (documented in the console docs).
- **Every call is ledgered.** STT is priced per audio minute, TTS
  per 1K characters, from the speech tables in
  `app.gateway.models` — a voice conversation costs money in exactly
  the same ledger a chat does.
- **Transcripts pass the guardrail seam** before they are returned
  for use: PII shapes are redacted by the same screen that guards
  chat, and a transcript that trips a blocking rule is refused, not
  forwarded to the LLM. Synthesis text is screened the same way.
- **Tenant-scoped by construction.** The service holds no cross-
  tenant state; the tenant is a parameter of every call and is what
  the ledger records. Audio bytes are processed in memory and never
  persisted by the service.

Transports are injectable callables so tests run entirely on fakes —
no network, no keys, no audio files leave the test process.
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass

from ..gateway import Message
from ..gateway.models import STT_PRICES_PER_MINUTE, TTS_PRICES_PER_1K_CHARS, LedgerEntry
from ..guardrails import GuardrailScreen

GROQ_STT_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
GROQ_STT_MODEL = "whisper-large-v3-turbo"
ELEVENLABS_TTS_URL = "https://api.elevenlabs.io/v1/text-to-speech"
ELEVENLABS_TTS_MODEL = "eleven_multilingual_v2"
# ElevenLabs' public default voice ("Rachel") — a config value, not a
# secret; ELEVENLABS_VOICE_ID overrides it per deployment.
ELEVENLABS_DEFAULT_VOICE = "21m00Tcm4TlvDq8ikWAM"


class SpeechError(Exception):
    """Base class for speech failures."""


class NoSpeechProvider(SpeechError):
    """The requested direction (STT or TTS) has no provider
    configured. The API maps this to 503; the console falls back to
    the browser path."""


class SpeechBlocked(SpeechError):
    """The guardrail screen blocked the content (a transcript or a
    synthesis text tripping a blocking rule)."""


@dataclass
class Transcription:
    transcript: str  # guardrail-screened (PII-redacted) text
    duration_seconds: float
    language: str
    provider: str
    model: str
    cost_usd: float


@dataclass
class Synthesis:
    audio: bytes
    content_type: str
    characters: int
    provider: str
    model: str
    cost_usd: float


def _default_transport():
    """The real HTTP transport (httpx, lazily imported — a core
    dependency, but the import stays local so the module loads in
    environments that only ever use fakes)."""

    def post(url, *, headers=None, data=None, files=None, json_body=None, timeout=60.0):
        import httpx

        return httpx.post(url, headers=headers or {}, data=data, files=files, json=json_body, timeout=timeout)

    return post


# ---------------------------------------------------------------------------
# STT providers
# ---------------------------------------------------------------------------
class GroqSTTProvider:
    name = "groq"
    model = GROQ_STT_MODEL

    def __init__(self, api_key: str, transport=None):
        self.api_key = api_key
        self.transport = transport or _default_transport()

    def transcribe(self, audio: bytes, *, filename: str = "audio.webm", content_type: str = "audio/webm") -> dict:
        resp = self.transport(
            GROQ_STT_URL,
            headers={"Authorization": f"Bearer {self.api_key}"},
            data={"model": self.model, "response_format": "verbose_json"},
            files={"file": (filename, audio, content_type)},
        )
        resp.raise_for_status()
        body = resp.json()
        return {
            "text": body.get("text", ""),
            "duration_seconds": float(body.get("duration", 0.0)),
            "language": body.get("language", ""),
        }


class OpenAICompatibleSTTProvider:
    """Any Whisper-shaped endpoint (OpenAI itself, a self-hosted
    faster-whisper server, a cloud gateway): same multipart shape,
    configurable base URL and model."""

    name = "openai-compatible"

    def __init__(self, base_url: str, api_key: str = "", model: str = "whisper-1", transport=None):
        self.url = base_url.rstrip("/") + "/audio/transcriptions"
        self.api_key = api_key
        self.model = model
        self.transport = transport or _default_transport()

    def transcribe(self, audio: bytes, *, filename: str = "audio.webm", content_type: str = "audio/webm") -> dict:
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        resp = self.transport(
            self.url,
            headers=headers,
            data={"model": self.model, "response_format": "verbose_json"},
            files={"file": (filename, audio, content_type)},
        )
        resp.raise_for_status()
        body = resp.json()
        return {
            "text": body.get("text", ""),
            "duration_seconds": float(body.get("duration", 0.0)),
            "language": body.get("language", ""),
        }


# ---------------------------------------------------------------------------
# TTS providers
# ---------------------------------------------------------------------------
class ElevenLabsTTSProvider:
    name = "elevenlabs"
    model = ELEVENLABS_TTS_MODEL

    def __init__(self, api_key: str, default_voice: str = ELEVENLABS_DEFAULT_VOICE, transport=None):
        self.api_key = api_key
        self.default_voice = default_voice
        self.transport = transport or _default_transport()

    def synthesize(self, text: str, voice_id: str | None = None) -> tuple[bytes, str]:
        voice = voice_id or self.default_voice
        resp = self.transport(
            f"{ELEVENLABS_TTS_URL}/{voice}",
            headers={"xi-api-key": self.api_key, "Content-Type": "application/json"},
            json_body={"text": text, "model_id": self.model},
        )
        resp.raise_for_status()
        return resp.content, resp.headers.get("content-type", "audio/mpeg")


class OpenAICompatibleTTSProvider:
    name = "openai-compatible"

    def __init__(self, base_url: str, api_key: str = "", model: str = "tts-1", default_voice: str = "alloy", transport=None):
        self.url = base_url.rstrip("/") + "/audio/speech"
        self.api_key = api_key
        self.model = model
        self.default_voice = default_voice
        self.transport = transport or _default_transport()

    def synthesize(self, text: str, voice_id: str | None = None) -> tuple[bytes, str]:
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        resp = self.transport(
            self.url,
            headers=headers,
            json_body={
                "model": self.model,
                "input": text,
                "voice": voice_id or self.default_voice,
                "response_format": "mp3",
            },
        )
        resp.raise_for_status()
        return resp.content, resp.headers.get("content-type", "audio/mpeg")


# ---------------------------------------------------------------------------
# The service
# ---------------------------------------------------------------------------
class SpeechService:
    def __init__(self, *, stt=None, tts=None, ledger_record=None, screen: GuardrailScreen | None = None):
        self.stt = stt
        self.tts = tts
        # The ledger seam is the gateway's own record callable
        # (state passes Gateway._record), so a speech call lands in
        # the same ledger — and the same sink — as a chat call.
        # `entries` mirrors everything locally for tests and for
        # callers without a gateway.
        self.ledger_record = ledger_record
        self.entries: list[LedgerEntry] = []
        self.screen = screen or GuardrailScreen()

    def _emit(self, entry: LedgerEntry) -> None:
        self.entries.append(entry)
        if self.ledger_record is not None:
            try:
                self.ledger_record(entry)
            except Exception:
                pass  # a ledger sink failure never fails a speech call

    def status(self) -> dict:
        return {
            "stt": {"configured": self.stt is not None, "provider": self.stt.name if self.stt else None},
            "tts": {"configured": self.tts is not None, "provider": self.tts.name if self.tts else None},
        }

    def _screen_text(self, text: str, *, what: str) -> str:
        screened = self.screen.screen([Message(role="user", content=text)])
        if screened.blocked:
            raise SpeechBlocked(f"{what} blocked by the guardrail screen ({screened.blocking_rule})")
        return screened.messages[0].content

    def transcribe(self, tenant: str, audio: bytes, *, filename: str = "audio.webm", content_type: str = "audio/webm") -> Transcription:
        if self.stt is None:
            raise NoSpeechProvider(
                "no STT provider configured (set GROQ_API_KEY, or SPEECH_STT_BASE_URL for an OpenAI-compatible endpoint)"
            )
        started = time.perf_counter()
        raw = self.stt.transcribe(audio, filename=filename, content_type=content_type)
        latency_ms = (time.perf_counter() - started) * 1000.0
        transcript = self._screen_text(raw["text"], what="transcript")
        minutes = raw["duration_seconds"] / 60.0
        per_minute = STT_PRICES_PER_MINUTE.get((self.stt.name, self.stt.model), 0.0)
        cost = round(minutes * per_minute, 6)
        self._emit(
            LedgerEntry(
                provider=f"speech-stt:{self.stt.name}",
                model=self.stt.model,
                tenant=tenant,
                tokens_in=0,
                tokens_out=0,
                cost_usd=cost,
                latency_ms=latency_ms,
                ok=True,
                cached=False,
            )
        )
        return Transcription(
            transcript=transcript,
            duration_seconds=raw["duration_seconds"],
            language=raw["language"],
            provider=self.stt.name,
            model=self.stt.model,
            cost_usd=cost,
        )

    def synthesize(self, tenant: str, text: str, voice_id: str | None = None) -> Synthesis:
        if self.tts is None:
            raise NoSpeechProvider(
                "no TTS provider configured (set ELEVENLABS_API_KEY, or SPEECH_TTS_BASE_URL for an OpenAI-compatible endpoint)"
            )
        clean = self._screen_text(text, what="synthesis text")
        started = time.perf_counter()
        audio, content_type = self.tts.synthesize(clean, voice_id)
        latency_ms = (time.perf_counter() - started) * 1000.0
        characters = len(clean)
        per_1k = TTS_PRICES_PER_1K_CHARS.get((self.tts.name, self.tts.model), 0.0)
        cost = round(characters / 1000.0 * per_1k, 6)
        self._emit(
            LedgerEntry(
                provider=f"speech-tts:{self.tts.name}",
                model=self.tts.model,
                tenant=tenant,
                tokens_in=0,
                tokens_out=0,
                cost_usd=cost,
                latency_ms=latency_ms,
                ok=True,
                cached=False,
            )
        )
        return Synthesis(
            audio=audio,
            content_type=content_type,
            characters=characters,
            provider=self.tts.name,
            model=self.tts.model,
            cost_usd=cost,
        )


def build_speech_service(env: dict | None = None, *, ledger_record=None, screen: GuardrailScreen | None = None) -> SpeechService:
    """Env-selected providers, the platform's usual shape:

    - STT: GROQ_API_KEY -> Groq Whisper; else SPEECH_STT_BASE_URL ->
      OpenAI-compatible (SPEECH_STT_API_KEY / SPEECH_STT_MODEL).
    - TTS: ELEVENLABS_API_KEY -> ElevenLabs (ELEVENLABS_VOICE_ID for
      the default voice); else SPEECH_TTS_BASE_URL -> OpenAI-
      compatible (SPEECH_TTS_API_KEY / SPEECH_TTS_MODEL /
      SPEECH_TTS_VOICE).

    Keys arrive via the caller's env mapping, which app.state builds
    through the secrets seam — a vault-held key configures speech
    exactly like an env-held one.
    """
    env = os.environ if env is None else env

    def get(name: str) -> str:
        return (env.get(name) or "").strip()

    stt = None
    if get("GROQ_API_KEY"):
        stt = GroqSTTProvider(get("GROQ_API_KEY"))
    elif get("SPEECH_STT_BASE_URL"):
        stt = OpenAICompatibleSTTProvider(
            get("SPEECH_STT_BASE_URL"),
            api_key=get("SPEECH_STT_API_KEY"),
            model=get("SPEECH_STT_MODEL") or "whisper-1",
        )
    tts = None
    if get("ELEVENLABS_API_KEY"):
        tts = ElevenLabsTTSProvider(
            get("ELEVENLABS_API_KEY"), default_voice=get("ELEVENLABS_VOICE_ID") or ELEVENLABS_DEFAULT_VOICE
        )
    elif get("SPEECH_TTS_BASE_URL"):
        tts = OpenAICompatibleTTSProvider(
            get("SPEECH_TTS_BASE_URL"),
            api_key=get("SPEECH_TTS_API_KEY"),
            model=get("SPEECH_TTS_MODEL") or "tts-1",
            default_voice=get("SPEECH_TTS_VOICE") or "alloy",
        )
    return SpeechService(stt=stt, tts=tts, ledger_record=ledger_record, screen=screen)
