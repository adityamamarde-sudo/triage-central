"""Sarvam AI Realtime Streaming STT and Text Translation client (Phases 2 & 3)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
import io
import json
import logging
import time
from typing import Any, Awaitable, Callable
from urllib.parse import urlencode
import wave

import httpx
import websockets

from app.config import Settings

logger = logging.getLogger("triage_central.sarvam")

SUPPORTED_STT_RATES = {8000, 16000}


class SarvamConcurrencyLimiter:
    """Tracks and enforces the Sarvam plan's concurrent live STT stream limit."""

    def __init__(self, limit: int) -> None:
        self.limit = max(1, limit)
        self._active = 0
        self.peak_active = 0

    @property
    def active(self) -> int:
        """Current number of active Sarvam STT streams."""
        return self._active

    def try_acquire(self) -> bool:
        """Atomically reserve one concurrent STT slot if under the plan limit."""
        if self._active >= self.limit:
            return False
        self._active += 1
        if self._active > self.peak_active:
            self.peak_active = self._active
        return True

    def release(self) -> None:
        """Release one concurrent STT slot."""
        if self._active > 0:
            self._active -= 1


@dataclass
class TranscriptUpdate:
    """Represents a single live partial or final transcript update."""

    event_type: str  # "transcript.partial" | "transcript.final"
    original_text: str
    english_text: str
    language_code: str
    is_final: bool
    language_confidence: float | None = None
    received_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    start_s: float | None = None
    end_s: float | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize update to a JSON-friendly dictionary."""
        return {
            "event_type": self.event_type,
            "original_text": self.original_text,
            "english_text": self.english_text,
            "language_code": self.language_code,
            "is_final": self.is_final,
            "language_confidence": self.language_confidence,
            "received_at": self.received_at,
            "start_s": self.start_s,
            "end_s": self.end_s,
        }


def build_sarvam_ws_url(
    settings: Settings,
    *,
    sample_rate: int = 8000,
    language_code: str | None = None,
    mode: str | None = None,
) -> str:
    """Build the Sarvam Realtime STT WebSocket URL with documented query parameters."""
    validated_rate = sample_rate if sample_rate in SUPPORTED_STT_RATES else 16000
    params = {
        "language_code": language_code or settings.sarvam_language_code,
        "model": settings.sarvam_stt_model,
        "mode": mode or settings.sarvam_stt_mode,
        "stream_type": settings.sarvam_stream_type,
        "sample_rate": str(validated_rate),
        "encoding": "linear16",
        "vad_signals": "true",
    }
    sep = "&" if "?" in settings.sarvam_stt_ws_url else "?"
    return f"{settings.sarvam_stt_ws_url}{sep}{urlencode(params)}"


class SarvamTranslator:
    """Translates non-English transcripts to English via Sarvam POST /translate."""

    def __init__(
        self,
        api_key: str,
        translate_url: str = "https://api.sarvam.ai/translate",
        model: str = "mayura:v1",
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.api_key = api_key
        self.translate_url = translate_url
        self.model = model
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=10.0)
        self._cache: dict[tuple[str, str], str] = {}

    async def close(self) -> None:
        """Close the underlying HTTP client if owned by this instance."""
        if self._owns_client:
            await self._client.aclose()

    async def translate_to_english(self, text: str, source_language_code: str) -> str:
        """Translate text to English (`en-IN`), returning original text if already English."""
        cleaned = text.strip()
        if not cleaned:
            return ""

        lang_norm = (source_language_code or "").strip().lower()
        if lang_norm.startswith("en"):
            return cleaned

        source_code = source_language_code if source_language_code and lang_norm != "unknown" else "auto"
        cache_key = (source_code, cleaned)
        if cache_key in self._cache:
            return self._cache[cache_key]

        if not self.api_key:
            return ""

        payload: dict[str, Any] = {
            "input": cleaned[:1000],
            "source_language_code": source_code,
            "target_language_code": "en-IN",
            "model": self.model,
        }
        if self.model == "mayura:v1":
            payload["mode"] = "modern-colloquial"

        resp = await self._client.post(
            self.translate_url,
            headers={
                "api-subscription-key": self.api_key,
                "Content-Type": "application/json",
            },
            json=payload,
        )
        resp.raise_for_status()
        data = resp.json()
        translated = str(data.get("translated_text", "")).strip()
        if translated:
            self._cache[cache_key] = translated
        return translated


TranscriptCallback = Callable[[TranscriptUpdate], Awaitable[None] | None]
ErrorCallback = Callable[[str], Awaitable[None] | None]
ReconnectCallback = Callable[[int], Awaitable[None] | None]
WsConnector = Callable[..., Any]


class SarvamLiveSession:
    """Manages a live Sarvam Realtime STT stream with reconnects and concurrency tracking."""

    def __init__(
        self,
        settings: Settings,
        *,
        call_id: str = "",
        sample_rate: int = 8000,
        language_code: str | None = None,
        on_transcript: TranscriptCallback | None = None,
        on_error: ErrorCallback | None = None,
        on_reconnect: ReconnectCallback | None = None,
        translator: SarvamTranslator | None = None,
        ws_connector: WsConnector | None = None,
        concurrency_limiter: SarvamConcurrencyLimiter | None = None,
        partial_translate_interval_s: float = 0.4,
    ) -> None:
        self.settings = settings
        self.call_id = call_id
        self.sample_rate = sample_rate
        self.language_code = language_code or settings.sarvam_language_code
        self.on_transcript = on_transcript
        self.on_error = on_error
        self.on_reconnect = on_reconnect
        self._owns_translator = translator is None
        self.translator = translator or SarvamTranslator(
            api_key=settings.sarvam_api_key,
            translate_url=settings.sarvam_translate_url,
            model=settings.sarvam_translate_model,
        )
        self._ws_connector = ws_connector or websockets.connect
        self.concurrency_limiter = concurrency_limiter
        self._partial_translate_interval_s = partial_translate_interval_s

        self._ws: Any = None
        self._ws_ctx: Any = None
        self._receiver_task: asyncio.Task[None] | None = None
        self._started = False
        self._closed = False
        self._reconnecting = False
        self._received_session_end = False
        self._slot_acquired = False
        self._send_lock = asyncio.Lock()
        self._reconnect_lock = asyncio.Lock()
        self._pending_reconnect_audio: list[str] = []

        self.session_request_id: str = ""
        self.vad_speaking: bool = False
        self.reconnect_attempts: int = 0
        self.concurrency_rejected: bool = False
        self._last_partial_text: str = ""
        self._last_partial_translate_at: float = 0.0
        self._latest_partial_en: str = ""

    @property
    def is_active(self) -> bool:
        """Whether the Sarvam STT session can accept audio frames (active or reconnecting)."""
        return self._started and not self._closed and (self._ws is not None or self._reconnecting)

    async def _open_ws(self) -> None:
        """Open a fresh Sarvam WebSocket connection and start its receiver task."""
        ws_url = build_sarvam_ws_url(
            self.settings,
            sample_rate=self.sample_rate,
            language_code=self.language_code,
        )
        headers = {"Api-Subscription-Key": self.settings.sarvam_api_key}
        self._received_session_end = False
        self._ws_ctx = self._ws_connector(ws_url, additional_headers=headers)
        self._ws = await self._ws_ctx.__aenter__()
        self._receiver_task = asyncio.create_task(self._receive_loop())
        logger.info("Sarvam Realtime STT connected call_id=%s url=%s", self.call_id, ws_url)

    async def _close_ws_only(self) -> None:
        """Close the current WebSocket context without releasing the concurrency slot."""
        if self._ws_ctx is not None:
            try:
                await self._ws_ctx.__aexit__(None, None, None)
            except Exception:
                pass
        self._ws = None
        self._ws_ctx = None

    def _release_slot(self) -> None:
        """Release the concurrency limiter slot once if acquired."""
        if self._slot_acquired and self.concurrency_limiter is not None:
            self.concurrency_limiter.release()
            self._slot_acquired = False

    async def start(self) -> bool:
        """Acquire a concurrency slot (if configured) and connect to Sarvam Realtime STT."""
        if self._started or self._closed:
            return self.is_active

        if not self.settings.sarvam_api_key and self._ws_connector is websockets.connect:
            logger.info("SARVAM_API_KEY not configured; skipping live Sarvam WebSocket connection.")
            return False

        if self.concurrency_limiter is not None:
            if not self.concurrency_limiter.try_acquire():
                self.concurrency_rejected = True
                await self._emit_error(
                    f"Sarvam concurrency limit ({self.concurrency_limiter.limit}) reached; routing call to human review."
                )
                return False
            self._slot_acquired = True

        max_attempts = max(0, self.settings.sarvam_max_reconnect_attempts)
        last_exc: Exception | None = None
        for attempt in range(max_attempts + 1):
            try:
                await self._open_ws()
                self._started = True
                return True
            except Exception as exc:
                last_exc = exc
                await self._close_ws_only()
                if attempt < max_attempts:
                    self.reconnect_attempts += 1
                    await self._notify_reconnect()
                    await asyncio.sleep(self.settings.sarvam_reconnect_backoff_s * (2**attempt))

        await self._emit_error(f"Sarvam WebSocket connection failed: {last_exc}")
        await self.close(send_end=False)
        return False

    async def _reconnect(self, reason: str) -> bool:
        """Attempt to re-establish a dropped Sarvam WebSocket mid-call."""
        async with self._reconnect_lock:
            if self._closed or self._received_session_end:
                return False
            if self._ws is not None and not self._reconnecting:
                return True

            self._reconnecting = True
            await self._close_ws_only()

            max_attempts = max(0, self.settings.sarvam_max_reconnect_attempts)
            for attempt in range(max_attempts):
                if self._closed:
                    break
                self.reconnect_attempts += 1
                await self._notify_reconnect()
                logger.warning(
                    "Reconnecting Sarvam STT call_id=%s attempt=%s/%s reason=%s",
                    self.call_id,
                    attempt + 1,
                    max_attempts,
                    reason,
                )
                await asyncio.sleep(self.settings.sarvam_reconnect_backoff_s * (2**attempt))
                try:
                    await self._open_ws()
                    self._reconnecting = False
                    # Flush buffered chunks captured during the reconnect window
                    pending = list(self._pending_reconnect_audio)
                    self._pending_reconnect_audio.clear()
                    for audio_b64 in pending:
                        await self._send_frame_raw(audio_b64)
                    return True
                except Exception as exc:
                    await self._close_ws_only()
                    reason = str(exc)

            self._reconnecting = False
            self._pending_reconnect_audio.clear()
            await self._emit_error(
                f"Sarvam STT disconnected and failed after {max_attempts} reconnect attempt(s): {reason}"
            )
            self._closed = True
            self._release_slot()
            return False

    async def _send_frame_raw(self, audio_b64: str) -> None:
        """Send a single audio_input JSON frame on the currently open WebSocket."""
        frame = json.dumps({"event": "audio_input", "audio": audio_b64})
        async with self._send_lock:
            if self._ws is not None and not self._closed:
                await self._ws.send(frame)

    async def send_audio_base64(self, audio_b64: str) -> None:
        """Send a base64-encoded PCM chunk to Sarvam, buffering/reconnecting if needed."""
        if not self.is_active:
            return
        if self._reconnecting or self._ws is None:
            if len(self._pending_reconnect_audio) < 50:
                self._pending_reconnect_audio.append(audio_b64)
            return

        try:
            await self._send_frame_raw(audio_b64)
        except Exception as exc:
            if len(self._pending_reconnect_audio) < 50:
                self._pending_reconnect_audio.append(audio_b64)
            self._ws = None
            await self._reconnect(f"send error: {exc}")

    async def _receive_loop(self) -> None:
        """Continuously read partial/final transcripts and VAD events from Sarvam."""
        ws = self._ws
        if ws is None:
            return

        unexpected_drop: str | None = None
        try:
            async for raw_message in ws:
                try:
                    event_data = json.loads(raw_message)
                except json.JSONDecodeError:
                    continue

                event_type = event_data.get("event")
                if event_type == "session.begin":
                    self.session_request_id = str(event_data.get("request_id", ""))
                elif event_type == "vad.speech_start":
                    self.vad_speaking = True
                elif event_type == "vad.speech_end":
                    self.vad_speaking = False
                elif event_type in ("transcript.partial", "transcript.final"):
                    await self._handle_transcript_event(event_type, event_data)
                elif event_type == "session.end":
                    self._received_session_end = True
                    break
                elif event_type == "error":
                    msg = str(event_data.get("message") or event_data)
                    if event_data.get("is_fatal", False):
                        unexpected_drop = msg
                        break
                    await self._emit_error(f"Sarvam non-fatal error: {msg}")
            else:
                if not self._closed and not self._received_session_end:
                    unexpected_drop = "Sarvam WebSocket stream ended unexpectedly"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not self._closed and not self._received_session_end:
                unexpected_drop = f"Sarvam receiver error: {exc}"

        if unexpected_drop and not self._closed and not self._received_session_end:
            self._ws = None
            await self._reconnect(unexpected_drop)

    async def _handle_transcript_event(self, event_type: str, data: dict[str, Any]) -> None:
        """Process `transcript.partial` or `transcript.final` and attach English text."""
        original_text = str(data.get("text") or data.get("transcript") or "").strip()
        if not original_text:
            return

        is_final = event_type == "transcript.final"
        if not is_final:
            normalized_cur = original_text.strip(" .,!?।")
            normalized_prev = self._last_partial_text.strip(" .,!?।")
            if original_text == self._last_partial_text or (normalized_cur and normalized_cur == normalized_prev):
                return
            self._last_partial_text = original_text
        else:
            self._last_partial_text = ""
            self._latest_partial_en = ""

        detected_lang = str(
            data.get("language") or data.get("language_code") or self.language_code or "auto"
        )

        english_text = ""
        is_english = detected_lang.lower().startswith("en")
        if is_english:
            english_text = original_text
        else:
            now = time.monotonic()
            should_translate = is_final or (
                len(original_text) >= 3
                and (
                    self._last_partial_translate_at == 0.0
                    or (now - self._last_partial_translate_at) >= self._partial_translate_interval_s
                )
            )
            if should_translate:
                try:
                    english_text = await self.translator.translate_to_english(
                        original_text, detected_lang
                    )
                    if not is_final and english_text:
                        self._last_partial_translate_at = now
                        self._latest_partial_en = english_text
                except Exception as exc:
                    await self._emit_error(f"Sarvam translation error: {exc}")
            elif not is_final:
                english_text = self._latest_partial_en

        confidence_raw = data.get("language_confidence")
        confidence = float(confidence_raw) if confidence_raw is not None else None
        start_raw = data.get("speech_start_s", data.get("start_s"))
        end_raw = data.get("speech_end_s", data.get("end_s"))
        start_s = float(start_raw) if start_raw is not None else None
        end_s = float(end_raw) if end_raw is not None else None

        update = TranscriptUpdate(
            event_type=event_type,
            original_text=original_text,
            english_text=english_text or (original_text if is_english else ""),
            language_code=detected_lang,
            is_final=is_final,
            language_confidence=confidence,
            start_s=start_s,
            end_s=end_s,
        )
        if self.on_transcript is not None:
            res = self.on_transcript(update)
            if asyncio.iscoroutine(res):
                await res

    async def _notify_reconnect(self) -> None:
        """Notify session listener about a Sarvam reconnect attempt."""
        if self.on_reconnect is not None:
            res = self.on_reconnect(self.reconnect_attempts)
            if asyncio.iscoroutine(res):
                await res

    async def _emit_error(self, message: str) -> None:
        """Log and forward errors to the registered callback."""
        logger.warning("call_id=%s %s", self.call_id, message)
        if self.on_error is not None:
            res = self.on_error(message)
            if asyncio.iscoroutine(res):
                await res

    async def close(self, *, send_end: bool = True, drain_timeout: float = 3.5) -> None:
        """Send `end` to Sarvam, drain trailing final transcripts, and clean up resources."""
        if self._closed:
            self._release_slot()
            if self._owns_translator:
                await self.translator.close()
            return

        self._closed = True
        self._reconnecting = False
        self._pending_reconnect_audio.clear()

        if self._ws is not None and send_end:
            try:
                async with self._send_lock:
                    await self._ws.send(json.dumps({"event": "end"}))
            except Exception:
                pass

        if self._receiver_task is not None and asyncio.current_task() is not self._receiver_task:
            try:
                await asyncio.wait_for(self._receiver_task, timeout=drain_timeout)
            except asyncio.TimeoutError:
                self._receiver_task.cancel()
                try:
                    await self._receiver_task
                except asyncio.CancelledError:
                    pass
            except Exception:
                pass

        await self._close_ws_only()
        self._release_slot()

        if self._owns_translator:
            await self.translator.close()

        self._receiver_task = None


def _split_wav_chunks(wav_bytes: bytes, max_chunk_seconds: float = 25.0) -> list[bytes]:
    """Split a long WAV into <=25s WAV chunks to stay within Sarvam REST 30s per-request limit."""
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            rate = wf.getframerate()
            channels = wf.getnchannels()
            width = wf.getsampwidth()
            n_frames = wf.getnframes()
            if rate <= 0 or n_frames <= int(rate * (max_chunk_seconds + 2.0)):
                return [wav_bytes]
            chunk_frames = int(rate * max_chunk_seconds)
            chunks: list[bytes] = []
            for offset in range(0, n_frames, chunk_frames):
                wf.setpos(offset)
                raw = wf.readframes(min(chunk_frames, n_frames - offset))
                if not raw:
                    continue
                buf = io.BytesIO()
                with wave.open(buf, "wb") as out_wf:
                    out_wf.setnchannels(channels)
                    out_wf.setsampwidth(width)
                    out_wf.setframerate(rate)
                    out_wf.writeframes(raw)
                chunks.append(buf.getvalue())
            return chunks or [wav_bytes]
    except Exception:
        return [wav_bytes]


async def transcribe_wav_rest(
    settings: Settings,
    wav_bytes: bytes,
    *,
    filename: str = "call.wav",
    content_type: str = "audio/wav",
    language_code: str | None = None,
) -> TranscriptUpdate | None:
    """Batch Sarvam REST STT (`saaras:v3`) + English translation for recorded call audio."""
    if not settings.sarvam_api_key or not wav_bytes:
        return None

    stt_url = "https://api.sarvam.ai/speech-to-text"
    audio_chunks = _split_wav_chunks(wav_bytes) if content_type == "audio/wav" else [wav_bytes]
    form_data: dict[str, str] = {"model": "saaras:v3", "mode": "transcribe"}
    if language_code and language_code.strip().lower() not in ("", "auto", "unknown"):
        form_data["language_code"] = language_code.strip()

    transcript_parts: list[str] = []
    detected_lang = "en-IN"
    conf_scores: list[float] = []
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            for idx, chunk_bytes in enumerate(audio_chunks):
                chunk_name = filename if len(audio_chunks) == 1 else f"chunk_{idx}_{filename}"
                resp = await client.post(
                    stt_url,
                    headers={"api-subscription-key": settings.sarvam_api_key},
                    files={"file": (chunk_name, chunk_bytes, content_type)},
                    data=form_data,
                )
                resp.raise_for_status()
                data = resp.json()
                txt = str(data.get("transcript") or "").strip()
                if txt:
                    transcript_parts.append(txt)
                chunk_lang = str(data.get("language_code") or "").strip()
                if chunk_lang and (idx == 0 or not detected_lang):
                    detected_lang = chunk_lang
                if data.get("language_probability") is not None:
                    conf_scores.append(float(data["language_probability"]))
    except Exception as exc:
        logger.warning("Sarvam REST STT failed: %s", exc)
        if not transcript_parts:
            return None

    transcript = " ".join(transcript_parts).strip()
    if not transcript:
        return None

    lang_code = detected_lang or "en-IN"
    confidence = sum(conf_scores) / len(conf_scores) if conf_scores else 0.9

    english_text = transcript
    if not lang_code.lower().startswith("en"):
        translator = SarvamTranslator(
            api_key=settings.sarvam_api_key,
            translate_url=settings.sarvam_translate_url,
            model=settings.sarvam_translate_model,
        )
        try:
            translated = await translator.translate_to_english(transcript, lang_code)
            if translated:
                english_text = translated
        except Exception as exc:
            logger.warning("Sarvam REST STT translation fallback failed: %s", exc)
        finally:
            await translator.close()

    return TranscriptUpdate(
        event_type="transcript.final",
        original_text=transcript,
        english_text=english_text,
        language_code=lang_code,
        is_final=True,
        language_confidence=round(confidence, 4),
    )
