"""Phase 2 tests: Live Sarvam Realtime STT + English translation while audio plays."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import socket
from typing import Any

import httpx
import pytest
import uvicorn

from app.config import Settings
from app.main import create_app
from app.sarvam_client import (
    SarvamLiveSession,
    SarvamTranslator,
    build_sarvam_ws_url,
)
from scripts.stream_wav_exotel import generate_synthetic_wav, read_wav_pcm, stream_wav_file


def _free_port() -> int:
    """Bind an ephemeral TCP port on localhost and return its port number."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _FakeSarvamWebSocket:
    """In-memory stand-in for Sarvam Realtime STT WebSocket emitting live partials."""

    def __init__(
        self,
        *,
        language_code: str,
        partial_text: str,
        final_text: str,
        confidence: float = 0.97,
    ) -> None:
        self.language_code = language_code
        self.partial_text = partial_text
        self.final_text = final_text
        self.confidence = confidence
        self.sent_frames: list[dict[str, Any]] = []
        self.audio_frames_received = 0
        self._incoming: asyncio.Queue[str | None] = asyncio.Queue()

    async def send(self, raw_message: str) -> None:
        payload = json.loads(raw_message)
        self.sent_frames.append(payload)
        event = payload.get("event")

        if event == "audio_input":
            self.audio_frames_received += 1
            if self.audio_frames_received == 1:
                await self._incoming.put(json.dumps({"event": "vad.speech_start"}))
            elif self.audio_frames_received == 2:
                await self._incoming.put(
                    json.dumps(
                        {
                            "event": "transcript.partial",
                            "utterance_idx": 0,
                            "text": self.partial_text,
                            "language": self.language_code,
                            "speech_start_s": 0.032,
                            "speech_end_s": 0.4,
                        }
                    )
                )
        elif event == "end":
            await self._incoming.put(json.dumps({"event": "vad.speech_end"}))
            await self._incoming.put(
                json.dumps(
                    {
                        "event": "transcript.final",
                        "utterance_idx": 0,
                        "text": self.final_text,
                        "language": self.language_code,
                        "language_confidence": self.confidence,
                        "speech_start_s": 0.032,
                        "speech_end_s": 1.2,
                    }
                )
            )
            await self._incoming.put(json.dumps({"event": "session.end", "audio_duration_s": 1.2}))
            await self._incoming.put(None)

    def __aiter__(self) -> _FakeSarvamWebSocket:
        return self

    async def __anext__(self) -> str:
        item = await self._incoming.get()
        if item is None:
            raise StopAsyncIteration
        return item


def test_build_sarvam_ws_url_uses_documented_params() -> None:
    """Verify Sarvam Realtime WebSocket query parameters match docs.sarvam.ai."""
    cfg = Settings(sarvam_api_key="test-key")
    url = build_sarvam_ws_url(cfg, sample_rate=8000, language_code="auto")
    assert url.startswith("wss://api.sarvam.ai/speech-to-text-realtime/ws?")
    assert "model=saaras%3Av4" in url
    assert "language_code=auto" in url
    assert "sample_rate=8000" in url
    assert "encoding=linear16" in url
    assert "vad_signals=true" in url


@pytest.mark.asyncio
async def test_translator_skips_english_and_translates_indic_text() -> None:
    """Verify English skips /translate while Hindi calls POST /translate and caches."""
    calls: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        calls.append({"headers": dict(request.headers), "body": body})
        return httpx.Response(200, json={"translated_text": "Send an ambulance immediately"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        translator = SarvamTranslator(api_key="sk_test_dummy", http_client=http_client)

        en_out = await translator.translate_to_english("Chest pain emergency", "en-IN")
        assert en_out == "Chest pain emergency"
        assert len(calls) == 0

        hi_out_1 = await translator.translate_to_english("जल्दी एम्बुलेंस भेजो", "hi-IN")
        hi_out_2 = await translator.translate_to_english("जल्दी एम्बुलेंस भेजो", "hi-IN")
        assert hi_out_1 == "Send an ambulance immediately"
        assert hi_out_2 == "Send an ambulance immediately"
        assert len(calls) == 1
        assert calls[0]["headers"]["api-subscription-key"] == "sk_test_dummy"
        assert calls[0]["body"]["target_language_code"] == "en-IN"
        assert calls[0]["body"]["model"] == "mayura:v1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("lang_code", "partial_orig", "final_orig", "partial_en", "final_en"),
    [
        (
            "en-IN",
            "My father collapsed with",
            "My father collapsed with severe chest pain and cannot breathe.",
            "My father collapsed with",
            "My father collapsed with severe chest pain and cannot breathe.",
        ),
        (
            "hi-IN",
            "जल्दी एम्बुलेंस भेजो",
            "जल्दी एम्बुलेंस भेजो, हाईवे पर एक्सीडेंट हुआ है और मरीज बेहोश है।",
            "Send an ambulance quickly",
            "Send an ambulance quickly, there was an accident on the highway and the patient is unconscious.",
        ),
        (
            "mr-IN",
            "लवकर रुग्णवाहिका पाठवा",
            "लवकर रुग्णवाहिका पाठवा, घरात सिलेंडरचा स्फोट झाला आहे.",
            "Send an ambulance quickly",
            "Send an ambulance quickly, a cylinder blast happened at home.",
        ),
    ],
)
async def test_live_transcription_streams_while_audio_plays_three_languages(
    tmp_path: Path,
    lang_code: str,
    partial_orig: str,
    final_orig: str,
    partial_en: str,
    final_en: str,
) -> None:
    """Verify partial & final original + English text appear while audio plays for EN, HI, MR."""
    wav_path = tmp_path / f"call_{lang_code}.wav"
    # 6 chunks of 3200 bytes = 19200 bytes = 1.2s @ 8kHz
    generate_synthetic_wav(wav_path, duration_seconds=1.2, sample_rate=8000)
    expected_pcm, _ = read_wav_pcm(wav_path)

    translation_map = {
        partial_orig: partial_en,
        final_orig: final_en,
    }

    def translate_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        src = body.get("input", "")
        return httpx.Response(200, json={"translated_text": translation_map.get(src, src)})

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(translate_handler))
    fake_ws = _FakeSarvamWebSocket(
        language_code=lang_code,
        partial_text=partial_orig,
        final_text=final_orig,
    )

    @asynccontextmanager
    async def fake_connector(url: str, additional_headers: dict[str, str] | None = None):
        assert "wss://api.sarvam.ai/speech-to-text-realtime/ws" in url
        assert additional_headers and additional_headers["Api-Subscription-Key"] == "test-key"
        await fake_ws._incoming.put(json.dumps({"event": "session.begin", "request_id": "req_123"}))
        yield fake_ws

    def factory(settings: Settings, sample_rate: int, language_hint: str | None, on_t: Any, on_e: Any):
        translator = SarvamTranslator(
            api_key=settings.sarvam_api_key,
            http_client=http_client,
        )
        return SarvamLiveSession(
            settings,
            sample_rate=sample_rate,
            language_code=language_hint,
            on_transcript=on_t,
            on_error=on_e,
            translator=translator,
            ws_connector=fake_connector,
        )

    cfg = Settings(
        audio_output_dir=tmp_path / "captured",
        sarvam_api_key="test-key",
        sarvam_enable_live_stt=True,
    )
    app = create_app(cfg, sarvam_session_factory=factory)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    serve_task = asyncio.create_task(server.serve())

    try:
        while not server.started:
            await asyncio.sleep(0.02)

        result = await stream_wav_file(
            wav_path,
            ws_url=f"ws://127.0.0.1:{port}/ws/exotel",
            chunk_bytes=3200,
            chunk_delay_ms=15.0,
            language_code="auto",
        )

        assert result["close_code"] == 1000
        assert result["bytes_sent"] == len(expected_pcm)

        manager = app.state.session_manager
        assert len(manager.completed_sessions) == 1
        session = manager.completed_sessions[0]
        summary = session.to_summary()

        assert summary["stt_status"] == "completed"
        assert summary["detected_language"] == lang_code
        assert summary["language_confidence"] == pytest.approx(0.97)
        assert summary["original_transcript"] == final_orig
        assert summary["english_transcript"] == final_en

        partials = [e for e in summary["transcript_events"] if not e["is_final"]]
        finals = [e for e in summary["transcript_events"] if e["is_final"]]
        assert len(partials) >= 1
        assert len(finals) == 1
        # Partial text arrived while audio chunks were still being streamed
        assert any(
            e["received_during_stream"] and e["chunks_received_at_event"] < result["chunks_sent"]
            for e in partials
        )
        assert partials[0]["original_text"] == partial_orig
        assert partials[0]["english_text"] == partial_en
    finally:
        server.should_exit = True
        await serve_task
        await http_client.aclose()


@pytest.mark.asyncio
async def test_sarvam_failure_records_error_without_dropping_audio(tmp_path: Path) -> None:
    """Verify STT connection failure does not drop the call or lose captured audio."""
    wav_path = tmp_path / "fallback.wav"
    generate_synthetic_wav(wav_path, duration_seconds=0.4, sample_rate=8000)
    expected_pcm, _ = read_wav_pcm(wav_path)

    @asynccontextmanager
    async def failing_connector(url: str, additional_headers: dict[str, str] | None = None):
        raise ConnectionError("Simulated Sarvam outage")
        yield  # pragma: no cover

    def factory(settings: Settings, sample_rate: int, language_hint: str | None, on_t: Any, on_e: Any):
        return SarvamLiveSession(
            settings,
            sample_rate=sample_rate,
            language_code=language_hint,
            on_transcript=on_t,
            on_error=on_e,
            ws_connector=failing_connector,
        )

    cfg = Settings(
        audio_output_dir=tmp_path / "captured",
        sarvam_api_key="test-key",
        sarvam_enable_live_stt=True,
    )
    app = create_app(cfg, sarvam_session_factory=factory)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    serve_task = asyncio.create_task(server.serve())

    try:
        while not server.started:
            await asyncio.sleep(0.02)

        result = await stream_wav_file(
            wav_path,
            ws_url=f"ws://127.0.0.1:{port}/ws/exotel",
            chunk_bytes=3200,
            chunk_delay_ms=0.0,
        )
        assert result["close_code"] == 1000
        session = app.state.session_manager.completed_sessions[0]
        assert session.closed_cleanly is True
        assert session.bytes_received == len(expected_pcm)
        assert session.stt_status == "error"
        assert "Simulated Sarvam outage" in session.stt_error
    finally:
        server.should_exit = True
        await serve_task
