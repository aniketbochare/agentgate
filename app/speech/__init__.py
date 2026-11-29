"""Speech service (Chapter 3): server-side STT/TTS behind provider
seams — see service.py for the design. Voice stops being a browser
side-channel and becomes a governed platform channel: tenant-scoped,
guardrail-screened, and cost-ledgered like every other call.
"""
from .service import (
    ElevenLabsTTSProvider,
    GroqSTTProvider,
    NoSpeechProvider,
    OpenAICompatibleSTTProvider,
    OpenAICompatibleTTSProvider,
    SpeechBlocked,
    SpeechError,
    SpeechService,
    Synthesis,
    Transcription,
    build_speech_service,
)

__all__ = [
    "ElevenLabsTTSProvider",
    "GroqSTTProvider",
    "NoSpeechProvider",
    "OpenAICompatibleSTTProvider",
    "OpenAICompatibleTTSProvider",
    "SpeechBlocked",
    "SpeechError",
    "SpeechService",
    "Synthesis",
    "Transcription",
    "build_speech_service",
]
