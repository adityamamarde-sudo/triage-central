"""Per-call WebSocket stream session state, WAV capture, live transcripts, and triage."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
import io
from pathlib import Path
import re
import time
from typing import Any, Callable
import uuid
import wave

from app.exotel_protocol import MediaEvent, StartEvent, StopEvent
from app.filtering import (
    CallerHistoryTracker,
    compute_pcm_rms,
    evaluate_seven_layers,
)
from app.sarvam_client import TranscriptUpdate
from app.scoring import (
    LLMAssessment,
    merge_rule_and_llm_score,
    score_transcript_rules,
)

SAMPLE_WIDTH_BYTES = 2  # 16-bit linear PCM
CHANNELS = 1  # mono


def _safe_filename_part(value: str) -> str:
    """Sanitize identifiers used in output WAV filenames."""
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "_", value)
    return cleaned or "unknown"


def _join_segments(segments: list[str], partial: str) -> str:
    """Combine finalized transcript segments with an active partial segment."""
    parts = [s.strip() for s in segments if s.strip()]
    if partial.strip():
        parts.append(partial.strip())
    return " ".join(parts)


@dataclass
class CallStreamSession:
    """Tracks lifecycle, PCM audio, live transcripts, 7 filtering layers, and 0-100 score."""

    session_id: str
    output_dir: Path
    sample_rate: int = 8000
    hospital_id: str = "HOSP-DEFAULT"
    call_id: str = ""
    state: str = "CONNECTED"
    protocol: str = "CallStream"
    protocol_version: str = "1.0.0"
    stream_sid: str = ""
    call_sid: str = ""
    account_sid: str = ""
    from_number: str = ""
    to_number: str = ""
    encoding: str = "audio/x-raw"
    custom_parameters: dict[str, Any] = field(default_factory=dict)
    chunks_received: int = 0
    bytes_received: int = 0
    dtmf_digits: list[str] = field(default_factory=list)
    reconnect_count: int = 0
    closed_cleanly: bool = False
    stop_reason: str = ""
    error: str = ""
    started_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    ended_at: str = ""
    output_wav_path: Path | None = None

    # Phase 2 & 3: Live Sarvam STT, reconnects, and human fallback alerts
    detected_language: str = ""
    language_confidence: float | None = None
    stt_status: str = "idle"
    stt_error: str = ""
    stt_reconnect_attempts: int = 0
    needs_human_review: bool = False
    human_alert: str = ""
    final_original_segments: list[str] = field(default_factory=list)
    final_english_segments: list[str] = field(default_factory=list)
    partial_original_text: str = ""
    partial_english_text: str = ""
    transcript_events: list[dict[str, Any]] = field(default_factory=list)

    # Phase 4: Outbound greeting & human transfer state
    greeting_sent: bool = False
    greeting_bytes: int = 0
    greeting_mark_ack: bool = False
    transfer_requested: bool = False
    transfer_reason: str = ""
    transfer_target: str = ""
    transfer_requested_at: str = ""
    human_transfer_state: str = "NONE"
    callback_id: str = ""

    # Phase 5: 7 filtering layers + 0-100 urgency score (wait time kept separate)
    urgency_score: int = 0
    rule_urgency_score: int = 0
    llm_urgency_score: int | None = None
    urgency_level: str = "Low"
    urgency_reasons: list[str] = field(default_factory=list)
    matched_codes: list[str] = field(default_factory=list)
    negated_codes: list[str] = field(default_factory=list)
    red_flag_override: bool = False
    move_up_immediately: bool = False
    hold_for_review: bool = False
    filter_flags: list[str] = field(default_factory=list)
    filter_reasons: list[str] = field(default_factory=list)
    filter_layers: list[dict[str, Any]] = field(default_factory=list)
    llm_error: str = ""
    priority_customer: bool = False

    _started_monotonic: float = field(default_factory=time.monotonic, repr=False)
    _ended_monotonic: float | None = field(default=None, repr=False)
    _pcm_buffer: bytearray = field(default_factory=bytearray, repr=False)
    _finalized: bool = field(default=False, repr=False)
    _subscribers: set[asyncio.Queue[dict[str, Any]]] = field(default_factory=set, repr=False)
    _audio_subscribers: set[asyncio.Queue[bytes]] = field(default_factory=set, repr=False)
    _transfer_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    _outbound_audio_queue: asyncio.Queue[bytes | None] = field(default_factory=asyncio.Queue, repr=False)
    _last_llm_assessment: LLMAssessment | None = field(default=None, repr=False)
    _system_human_review: bool = field(default=False, repr=False)
    _on_event_callback: Callable[[dict[str, Any]], None] | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not self.call_id:
            self.call_id = f"pending-{self.session_id}"

    @property
    def original_transcript(self) -> str:
        """Full original-language transcript (final segments plus latest partial)."""
        return _join_segments(self.final_original_segments, self.partial_original_text)

    @property
    def english_transcript(self) -> str:
        """Full English transcript (final segments plus latest partial)."""
        return _join_segments(self.final_english_segments, self.partial_english_text)

    def waiting_seconds(self) -> float:
        """Elapsed waiting time in seconds, stored separately from medical urgency."""
        end = self._ended_monotonic if self._ended_monotonic is not None else time.monotonic()
        return round(max(0.0, end - self._started_monotonic), 2)

    def handle_start(self, event: StartEvent) -> None:
        """Apply metadata from an Exotel `start` event and open the streaming state."""
        meta = event.start
        self.stream_sid = event.stream_sid or meta.stream_sid
        self.call_sid = meta.call_sid
        self.call_id = str(meta.custom_parameters.get("call_id") or meta.call_sid or self.session_id)
        self.account_sid = meta.account_sid
        raw_orig = (
            meta.custom_parameters.get("original_caller")
            or meta.custom_parameters.get("OriginalCaller")
            or meta.custom_parameters.get("P-Asserted-Identity")
            or meta.custom_parameters.get("p_asserted_identity")
            or meta.from_number
        )
        orig_str = str(raw_orig or "").strip()
        if orig_str.lower().startswith("sip:") and "@" in orig_str:
            orig_str = orig_str[4:].split("@", 1)[0].strip()
        self.from_number = orig_str
        self.to_number = meta.to_number
        self.custom_parameters = dict(meta.custom_parameters)
        if self.from_number and not self.custom_parameters.get("original_caller"):
            self.custom_parameters["original_caller"] = self.from_number
        self.priority_customer = str(meta.custom_parameters.get("priority_customer", "")).lower() in {
            "1",
            "true",
            "yes",
        }
        self.encoding = meta.media_format.encoding
        self.sample_rate = meta.media_format.sample_rate_hz(default=self.sample_rate)
        self.state = "STREAMING"

    def handle_media(self, event: MediaEvent) -> int:
        """Decode base64 PCM bytes from an Exotel `media` frame and buffer them."""
        if not self.stream_sid:
            self.stream_sid = event.stream_sid
        pcm_bytes = event.media.decode_pcm()
        self._pcm_buffer.extend(pcm_bytes)
        self.chunks_received += 1
        self.bytes_received += len(pcm_bytes)
        for q in list(self._audio_subscribers):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(pcm_bytes)
            except asyncio.QueueFull:
                pass
        return len(pcm_bytes)

    def evaluate_triage(
        self,
        *,
        prior_non_emergency_calls: int = 0,
        llm_assessment: LLMAssessment | None = None,
        llm_error: str = "",
        low_confidence_threshold: float = 0.65,
        min_speech_seconds: float = 0.6,
        silent_rms_threshold: float = 80.0,
        repeated_call_threshold: int = 2,
    ) -> dict[str, Any]:
        """Run the 0-100 urgency scorer and all 7 filtering layers on current call state."""
        if llm_assessment is not None:
            self._last_llm_assessment = llm_assessment
        active_llm = llm_assessment if llm_assessment is not None else self._last_llm_assessment

        combined_text = f"{self.original_transcript} {self.english_transcript}".strip()
        rule_res = score_transcript_rules(combined_text)
        merged = merge_rule_and_llm_score(rule_res, active_llm, llm_error=llm_error)

        rms = compute_pcm_rms(bytes(self._pcm_buffer)) if self._pcm_buffer else None
        filt = evaluate_seven_layers(
            original_transcript=self.original_transcript,
            english_transcript=self.english_transcript,
            audio_duration_s=self.duration_seconds(),
            audio_rms=rms,
            language_confidence=self.language_confidence,
            caller_phone=self.from_number,
            prior_non_emergency_calls=prior_non_emergency_calls,
            score_result=merged,
            llm_assessment=active_llm,
            stt_error=self.stt_error,
            low_confidence_threshold=low_confidence_threshold,
            min_speech_seconds=min_speech_seconds,
            silent_rms_threshold=silent_rms_threshold,
            repeated_call_threshold=repeated_call_threshold,
        )

        self.urgency_score = merged.score
        self.rule_urgency_score = merged.rule_score
        self.llm_urgency_score = merged.llm_score
        self.urgency_level = merged.level
        self.urgency_reasons = merged.reasons
        self.matched_codes = merged.matched_codes
        self.negated_codes = merged.negated_codes
        self.llm_error = merged.llm_error
        self.red_flag_override = filt.red_flag_override
        self.move_up_immediately = filt.move_up_immediately
        self.hold_for_review = filt.hold_for_review
        self.filter_flags = filt.active_flags
        self.filter_reasons = filt.reasons
        self.filter_layers = [layer.to_dict() for layer in filt.flags]

        # Recompute triage review from current 7-layer state while preserving system/STT alerts
        self.needs_human_review = self._system_human_review or filt.needs_human_review
        if filt.needs_human_review and not self.human_alert and filt.reasons:
            self.human_alert = filt.reasons[0]
        elif not self.needs_human_review and not self._system_human_review:
            self.human_alert = ""

        return {
            "urgency_score": self.urgency_score,
            "urgency_level": self.urgency_level,
            "urgency_reasons": list(self.urgency_reasons),
            "filter_flags": list(self.filter_flags),
            "red_flag_override": self.red_flag_override,
            "move_up_immediately": self.move_up_immediately,
            "hold_for_review": self.hold_for_review,
            "needs_human_review": self.needs_human_review,
        }

    def request_transfer(self, target_numbers: str, reason: str = "Human transfer requested") -> None:
        """Signal the active WebSocket leg to hand off cleanly to Exotel's Connect applet."""
        self.transfer_requested = True
        self.transfer_target = target_numbers
        self.transfer_reason = reason
        self.transfer_requested_at = datetime.now(timezone.utc).isoformat()
        self.state = "TRANSFER_PENDING"
        self._system_human_review = True
        self.needs_human_review = True
        self.human_alert = f"Transferring to human ({target_numbers}): {reason}"
        self._transfer_event.set()

        record = {
            "event_type": "system.transfer",
            "call_id": self.call_id,
            "session_id": self.session_id,
            "transfer_target": target_numbers,
            "transfer_reason": reason,
            "received_at": self.transfer_requested_at,
        }
        for queue in list(self._subscribers):
            queue.put_nowait(record)
        if self._on_event_callback is not None:
            self._on_event_callback(record)

    def flag_human_review(self, reason: str, *, stt_status: str | None = None) -> None:
        """Raise a human-review alert (Safety Rule 4) and notify live subscribers."""
        self._system_human_review = True
        self.needs_human_review = True
        self.human_alert = reason
        if stt_status:
            self.stt_status = stt_status

        alert_record = {
            "event_type": "system.alert",
            "call_id": self.call_id,
            "session_id": self.session_id,
            "needs_human_review": True,
            "human_alert": reason,
            "received_at": datetime.now(timezone.utc).isoformat(),
        }
        for queue in list(self._subscribers):
            queue.put_nowait(alert_record)
        if self._on_event_callback is not None:
            self._on_event_callback(alert_record)

    def handle_transcript_update(
        self,
        update: TranscriptUpdate,
        *,
        prior_non_emergency_calls: int = 0,
        low_confidence_threshold: float = 0.65,
        min_speech_seconds: float = 0.6,
        silent_rms_threshold: float = 80.0,
        repeated_call_threshold: int = 2,
    ) -> dict[str, Any]:
        """Record a live partial/final transcript, update filtering & scoring, and notify subscribers."""
        if update.language_code and update.language_code != "auto":
            self.detected_language = update.language_code
        if update.language_confidence is not None:
            self.language_confidence = update.language_confidence

        if update.is_final:
            if update.original_text.strip():
                self.final_original_segments.append(update.original_text.strip())
            if update.english_text.strip():
                self.final_english_segments.append(update.english_text.strip())
            self.partial_original_text = ""
            self.partial_english_text = ""
        else:
            self.partial_original_text = update.original_text
            self.partial_english_text = update.english_text

        triage_snapshot = self.evaluate_triage(
            prior_non_emergency_calls=prior_non_emergency_calls,
            low_confidence_threshold=low_confidence_threshold,
            min_speech_seconds=min_speech_seconds,
            silent_rms_threshold=silent_rms_threshold,
            repeated_call_threshold=repeated_call_threshold,
        )

        event_record = {
            **update.to_dict(),
            "hospital_id": self.hospital_id,
            "call_id": self.call_id,
            "session_id": self.session_id,
            "received_during_stream": self.state == "STREAMING",
            "chunks_received_at_event": self.chunks_received,
            "original_transcript": self.original_transcript,
            "english_transcript": self.english_transcript,
            "triage": triage_snapshot,
        }
        self.transcript_events.append(event_record)

        for queue in list(self._subscribers):
            queue.put_nowait(event_record)
        if self._on_event_callback is not None:
            self._on_event_callback(event_record)

        return event_record

    def subscribe_audio(self) -> asyncio.Queue[bytes]:
        """Subscribe to real-time 16-bit PCM audio frames while caller is speaking."""
        queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=200)
        self._audio_subscribers.add(queue)
        return queue

    def unsubscribe_audio(self, queue: asyncio.Queue[bytes]) -> None:
        """Remove a live audio subscriber queue."""
        self._audio_subscribers.discard(queue)

    def enqueue_outbound_audio(self, pcm_bytes: bytes) -> None:
        """Push dispatcher microphone PCM bytes toward the caller's live Exotel stream."""
        if pcm_bytes:
            self._outbound_audio_queue.put_nowait(pcm_bytes)

    def clear_outbound_bridge(self) -> None:
        """Flush buffered outbound audio and send an immediate Exotel clear frame."""
        while not self._outbound_audio_queue.empty():
            try:
                item = self._outbound_audio_queue.get_nowait()
                if item is None:
                    self._outbound_audio_queue.put_nowait(None)
                    return
            except asyncio.QueueEmpty:
                break
        self._outbound_audio_queue.put_nowait(b"__CLEAR__")

    def close_outbound_bridge(self) -> None:
        """Signal the Exotel outbound audio pump / session to end cleanly."""
        self.human_transfer_state = "ENDED"
        self._outbound_audio_queue.put_nowait(None)

    def build_live_wav_bytes(self) -> bytes | None:
        """Render current PCM buffer into an in-memory WAV payload even mid-call."""
        if not self._pcm_buffer:
            return None
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(CHANNELS)
            wf.setsampwidth(SAMPLE_WIDTH_BYTES)
            wf.setframerate(self.sample_rate)
            wf.writeframes(bytes(self._pcm_buffer))
        return buf.getvalue()

    def subscribe_transcripts(self) -> asyncio.Queue[dict[str, Any]]:
        """Subscribe to real-time transcript and triage updates for this session."""
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._subscribers.add(queue)
        return queue

    def unsubscribe_transcripts(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        """Remove a live transcript subscriber queue."""
        self._subscribers.discard(queue)

    def handle_stop(self, event: StopEvent) -> Path | None:
        """Finalize WAV output and mark the stream cleanly closed."""
        if not self.call_sid and event.stop.call_sid:
            self.call_sid = event.stop.call_sid
        self.stop_reason = event.stop.reason or "callended"
        self.closed_cleanly = True
        self.state = "TRANSFERRED" if self.transfer_requested else "CLOSED"
        return self.finalize()

    def finalize(self, *, abrupt: bool = False, transferred: bool = False) -> Path | None:
        """Flush buffered PCM audio to a standard WAV file once."""
        if self._finalized:
            return self.output_wav_path

        self._finalized = True
        self._ended_monotonic = time.monotonic()
        self.ended_at = datetime.now(timezone.utc).isoformat()
        if transferred or self.transfer_requested:
            self.closed_cleanly = True
            self.state = "TRANSFERRED"
            if not self.stop_reason:
                self.stop_reason = "transfer_to_human"
        elif abrupt and not self.closed_cleanly:
            self.state = "DISCONNECTED"

        if not self._pcm_buffer:
            return None

        self.output_dir.mkdir(parents=True, exist_ok=True)
        call_tag = _safe_filename_part(self.call_id or self.call_sid or self.stream_sid or self.session_id)
        wav_path = self.output_dir / f"{call_tag}_{self.session_id}.wav"

        with wave.open(str(wav_path), "wb") as wf:
            wf.setnchannels(CHANNELS)
            wf.setsampwidth(SAMPLE_WIDTH_BYTES)
            wf.setframerate(self.sample_rate)
            wf.writeframes(bytes(self._pcm_buffer))

        self.output_wav_path = wav_path
        return wav_path

    def duration_seconds(self) -> float:
        """Compute captured audio duration in seconds from received PCM byte count."""
        bytes_per_second = self.sample_rate * CHANNELS * SAMPLE_WIDTH_BYTES
        if bytes_per_second <= 0:
            return 0.0
        return round(self.bytes_received / bytes_per_second, 3)

    def to_summary(self) -> dict[str, Any]:
        """Return a JSON-serializable summary of this call session."""
        return {
            "hospital_id": self.hospital_id,
            "call_id": self.call_id,
            "session_id": self.session_id,
            "state": self.state,
            "stream_sid": self.stream_sid,
            "call_sid": self.call_sid,
            "account_sid": self.account_sid,
            "from": self.from_number,
            "to": self.to_number,
            "encoding": self.encoding,
            "sample_rate": self.sample_rate,
            "chunks_received": self.chunks_received,
            "bytes_received": self.bytes_received,
            "audio_duration_seconds": self.duration_seconds(),
            "waiting_seconds": self.waiting_seconds(),
            "priority_customer": self.priority_customer,
            "dtmf_digits": list(self.dtmf_digits),
            "reconnect_count": self.reconnect_count,
            "closed_cleanly": self.closed_cleanly,
            "stop_reason": self.stop_reason,
            "error": self.error,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "output_wav_path": str(self.output_wav_path) if self.output_wav_path else None,
            "detected_language": self.detected_language,
            "language_confidence": self.language_confidence,
            "stt_status": self.stt_status,
            "stt_error": self.stt_error,
            "stt_reconnect_attempts": self.stt_reconnect_attempts,
            "needs_human_review": self.needs_human_review,
            "human_alert": self.human_alert,
            "greeting_sent": self.greeting_sent,
            "greeting_bytes": self.greeting_bytes,
            "greeting_mark_ack": self.greeting_mark_ack,
            "transfer_requested": self.transfer_requested,
            "transfer_reason": self.transfer_reason,
            "transfer_target": self.transfer_target,
            "transfer_requested_at": self.transfer_requested_at,
            "human_transfer_state": self.human_transfer_state,
            "callback_id": self.callback_id,
            "urgency_score": self.urgency_score,
            "rule_urgency_score": self.rule_urgency_score,
            "llm_urgency_score": self.llm_urgency_score,
            "urgency_level": self.urgency_level,
            "urgency_reasons": list(self.urgency_reasons),
            "matched_codes": list(self.matched_codes),
            "negated_codes": list(self.negated_codes),
            "red_flag_override": self.red_flag_override,
            "move_up_immediately": self.move_up_immediately,
            "hold_for_review": self.hold_for_review,
            "filter_flags": list(self.filter_flags),
            "filter_reasons": list(self.filter_reasons),
            "filter_layers": list(self.filter_layers),
            "llm_error": self.llm_error,
            "original_transcript": self.original_transcript,
            "english_transcript": self.english_transcript,
            "transcript_events": list(self.transcript_events),
        }


class SessionManager:
    """Registry for active and completed call streams, keyed by canonical call_id."""

    def __init__(self, output_dir: Path, default_sample_rate: int = 8000) -> None:
        self.output_dir = output_dir
        self.default_sample_rate = default_sample_rate
        self.active_sessions: dict[str, CallStreamSession] = {}
        self.completed_sessions: list[CallStreamSession] = []
        self.calls_by_id: dict[str, CallStreamSession] = {}
        self.caller_history = CallerHistoryTracker()
        self._event_subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    def subscribe_events(self) -> asyncio.Queue[dict[str, Any]]:
        """Subscribe to global dashboard stream events (calls + live transcripts + alerts)."""
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=400)
        self._event_subscribers.add(queue)
        return queue

    def unsubscribe_events(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        """Unsubscribe from global dashboard stream events."""
        self._event_subscribers.discard(queue)

    def broadcast_event(self, record: dict[str, Any]) -> None:
        """Fan out a stream event to connected dashboard WebSockets without blocking."""
        for queue in list(self._event_subscribers):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(record)
            except asyncio.QueueFull:
                pass

    def create_session(
        self,
        sample_rate: int | None = None,
        *,
        hospital_id: str = "HOSP-DEFAULT",
    ) -> CallStreamSession:
        """Allocate and register a new provisional stream session scoped to a hospital."""
        session_id = uuid.uuid4().hex[:12]
        session = CallStreamSession(
            session_id=session_id,
            output_dir=self.output_dir,
            sample_rate=sample_rate or self.default_sample_rate,
            hospital_id=hospital_id or "HOSP-DEFAULT",
            _on_event_callback=self.broadcast_event,
        )
        self.active_sessions[session_id] = session
        return session

    def bind_call_id(
        self,
        provisional_session: CallStreamSession,
        event: StartEvent,
    ) -> CallStreamSession:
        """Key the session by canonical call_id, resuming an existing call if reconnecting."""
        meta = event.start
        call_id = str(meta.custom_parameters.get("call_id") or meta.call_sid or provisional_session.session_id)

        existing = self.calls_by_id.get(call_id)
        if existing is not None and existing is not provisional_session:
            self.active_sessions.pop(provisional_session.session_id, None)
            if existing in self.completed_sessions:
                self.completed_sessions.remove(existing)
            existing._finalized = False
            existing._ended_monotonic = None
            existing._transfer_event.clear()
            existing._outbound_audio_queue = asyncio.Queue()
            existing.human_transfer_state = "NONE"
            existing.transfer_requested = False
            existing.closed_cleanly = False
            existing.stop_reason = ""
            existing.ended_at = ""
            existing.reconnect_count += 1
            existing._on_event_callback = self.broadcast_event
            existing.handle_start(event)
            self.active_sessions[existing.session_id] = existing
            self.broadcast_event(
                {
                    "event_type": "call.started",
                    "hospital_id": existing.hospital_id,
                    "call_id": existing.call_id,
                    "session_id": existing.session_id,
                    "from": existing.from_number,
                    "sample_rate": existing.sample_rate,
                    "received_at": datetime.now(timezone.utc).isoformat(),
                }
            )
            return existing

        provisional_session.handle_start(event)
        self.calls_by_id[call_id] = provisional_session
        self.broadcast_event(
            {
                "event_type": "call.started",
                "hospital_id": provisional_session.hospital_id,
                "call_id": provisional_session.call_id,
                "session_id": provisional_session.session_id,
                "from": provisional_session.from_number,
                "sample_rate": provisional_session.sample_rate,
                "received_at": datetime.now(timezone.utc).isoformat(),
            }
        )
        return provisional_session

    def complete_session(
        self,
        session: CallStreamSession,
        *,
        abrupt: bool = False,
        transferred: bool = False,
    ) -> None:
        """Finalize a session and move it from active to completed."""
        session.finalize(abrupt=abrupt, transferred=transferred)
        self.active_sessions.pop(session.session_id, None)
        if session not in self.completed_sessions:
            self.completed_sessions.append(session)
        self.broadcast_event(
            {
                "event_type": "call.ended",
                "hospital_id": session.hospital_id,
                "call_id": session.call_id,
                "session_id": session.session_id,
                "state": session.state,
                "audio_duration_seconds": session.duration_seconds(),
                "output_wav_path": str(session.output_wav_path) if session.output_wav_path else None,
                "received_at": datetime.now(timezone.utc).isoformat(),
            }
        )

    def get_session(self, session_id: str, *, hospital_id: str | None = None) -> CallStreamSession | None:
        """Look up a session by session_id or call_id, optionally scoped to hospital_id."""
        found: CallStreamSession | None = None
        if session_id in self.active_sessions:
            found = self.active_sessions[session_id]
        elif session_id in self.calls_by_id:
            found = self.calls_by_id[session_id]
        else:
            for session in self.completed_sessions:
                if session.session_id == session_id:
                    found = session
                    break
        if found is not None and hospital_id is not None and found.hospital_id != hospital_id:
            return None
        return found

    def get_call(self, call_id: str, *, hospital_id: str | None = None) -> CallStreamSession | None:
        """Look up the canonical session keyed by call_id, optionally scoped to hospital_id."""
        found = self.calls_by_id.get(call_id)
        if found is not None and hospital_id is not None and found.hospital_id != hospital_id:
            return None
        return found

    def get_live_calls(self, *, hospital_id: str | None = None) -> list[CallStreamSession]:
        """Return all calls currently live (optionally filtered by hospital_id)."""
        if hospital_id is None:
            return list(self.active_sessions.values())
        return [s for s in self.active_sessions.values() if s.hospital_id == hospital_id]
