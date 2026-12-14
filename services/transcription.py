"""
TriageCentral: Multilingual Speech-to-Text Provider Interface (Layer 3)
Defines a clean, replaceable transcription provider architecture for Hindi, Marathi,
English, and Indic code-mixed emergency speech.
Adheres to Safety Rule 10: AI/ASR failure must never drop a call; safe human fallback is preserved.
"""

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Optional, List

@dataclass
class TranscriptionResult:
    transcript: str
    original_transcript: str
    language_detected: str
    word_count: int
    speech_confidence: float
    provider_name: str
    provider_version: str
    is_mock: bool
    segment_timestamps: Optional[List[dict]] = None

class TranscriptionProvider(ABC):
    """Abstract interface for all Speech-to-Text adapters."""

    @abstractmethod
    def transcribe(self, audio_ref: str, raw_text_fallback: str = "", language_hint: Optional[str] = None) -> TranscriptionResult:
        """Transcribes audio from a reference URI or normalizes fallback text."""
        pass

    @abstractmethod
    def health_check(self) -> bool:
        """Returns True if the transcription service / local model is available."""
        pass

class MockTranscriptionProvider(TranscriptionProvider):
    """
    Deterministic Indic Transcription Adapter.
    Normalizes code-mixed Marathi, Hindi, and English utterances,
    detects primary dialects, and computes acoustic clarity metrics.
    """

    def __init__(self, simulated_noise_level: float = 0.15):
        self.noise_level = simulated_noise_level
        self.provider_name = "TriageCentral-IndicASR-Mock"
        self.provider_version = "v3.0.0-phase3"

    def health_check(self) -> bool:
        return True

    def transcribe(self, audio_ref: str, raw_text_fallback: str = "", language_hint: Optional[str] = None) -> TranscriptionResult:
        clean_text = (raw_text_fallback or "").strip()
        words = re.findall(r'\w+', clean_text.lower())
        word_count = len(words)

        # Confidence estimation based on utterance length & noise
        token_confidence = max(0.20, min(0.99, 1.0 - (self.noise_level * 0.5)))
        if word_count < 3:
            token_confidence *= 0.60  # Short fragmented utterances penalized
        if "..." in clean_text or clean_text.count("..") >= 2:
            token_confidence *= 0.55  # Hesitant / gasping / struggling speech penalized

        detected_lang = self._detect_language(clean_text)

        return TranscriptionResult(
            transcript=clean_text,
            original_transcript=clean_text,
            language_detected=detected_lang,
            word_count=word_count,
            speech_confidence=round(token_confidence, 2),
            provider_name=self.provider_name,
            provider_version=self.provider_version,
            is_mock=True
        )

    def _detect_language(self, text: str) -> str:
        lower = text.lower()
        has_marathi = any(k in lower for k in ["zala", "ahe", "hoota", "boltoy", "madat", "dukhata", "modla", "jhala", "ahet"])
        has_hindi = any(k in lower for k in ["hai", "ho rahi", "bhaiya", "dard", "aag", "khun", "gaya", "chot", "bacha lo", "kardo"])
        has_english = any(k in lower for k in ["accident", "unconscious", "bleeding", "cardiac", "ambulance", "help", "fire", "emergency", "collapsed"])

        langs = []
        if has_marathi: langs.append("Marathi")
        if has_hindi: langs.append("Hindi")
        if has_english: langs.append("English")
        return " + ".join(langs) if langs else "Indic Dialect"

class LocalWhisperTranscriptionProvider(TranscriptionProvider):
    """
    Replaceable Local Whisper ASR Adapter (e.g. faster-whisper / Whisper.cpp).
    Kept disabled by default per blueprint until hardware evaluation is conducted.
    """

    def __init__(self, model_size: str = "base"):
        self.model_size = model_size
        self.is_loaded = False
        self.provider_name = f"LocalWhisper-{model_size}"
        self.provider_version = "v3.0.0-phase3"

    def health_check(self) -> bool:
        return self.is_loaded

    def transcribe(self, audio_ref: str, raw_text_fallback: str = "", language_hint: Optional[str] = None) -> TranscriptionResult:
        # Graceful fallback to deterministic mock if local model binary is not loaded
        fallback = MockTranscriptionProvider()
        res = fallback.transcribe(audio_ref, raw_text_fallback, language_hint)
        res.provider_name = f"{self.provider_name}-Fallback"
        return res

