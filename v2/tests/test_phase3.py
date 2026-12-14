"""Phase 3 tests: Concurrent calls keyed by call_id, reconnects, limits, and error handling."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import socket
from typing import Any
from urllib.parse import urlencode

import httpx
import pytest
import uvicorn

from app.config import Settings
from app.exotel_protocol import encode_pcm_chunk
from app.main import create_app
from app.sarvam_client import SarvamLiveSession, SarvamTranslator
from scripts.stream_wav_exotel import generate_synthetic_wav, read_wav_pcm, stream_wav_file


def _free_port() -> int:
    """Bind an ephemeral TCP port on localhost and return its port number."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _TaggedFakeSarvamWS:
    """Fake Sarvam WS that emits transcripts uniquely tagged to one call_id."""

    def __init__(
        self,
        *,
        call_tag: str,
        lang_code: str,
        partial_text: str,
        final_text: str,
        drop_after_frames: int | None = None,
        hold_event: asyncio.Event | None = None,
    ) -> None:
        self.call_tag = call_tag
        self.lang_code = lang_code
        self.partial_text = partial_text
        self.final_text = final_text
        self.drop_after_frames = drop_after_frames
        self.hold_event = hold_event
        self.audio_frames = 0
        self._incoming: asyncio.Queue[str | None] = asyncio.Queue()

    async def send(self, raw_message: str) -> None:
        payload = json.loads(raw_message)
        ev = payload.get("event")
        if ev == "audio_input":
            self.audio_frames += 1
            if self.drop_after_frames is not None and self.audio_frames >= self.drop_after_frames:
                await self._incoming.put(None)  # abrupt close before session.end
                return
            if self.audio_frames == 1:
                await self._incoming.put(
                    json.dumps(
                        {
                            "event": "transcript.partial",
                            "text": self.partial_text,
                            "language": self.lang_code,
                        }
                    )
                )
        elif ev == "end":
            if self.hold_event is not None:
                await self.hold_event.wait()
            await self._incoming.put(
                json.dumps(
                    {
                        "event": "transcript.final",
                        "text": self.final_text,
                        "language": self.lang_code,
                        "language_confidence": 0.99,
                    }
                )
            )
            await self._incoming.put(json.dumps({"event": "session.end", "audio_duration_s": 1.0}))
            await self._incoming.put(None)

    def __aiter__(self) -> _TaggedFakeSarvamWS:
        return self

    async def __anext__(self) -> str:
        item = await self._incoming.get()
        if item is None:
            raise StopAsyncIteration
        return item


@pytest.mark.asyncio
async def test_ten_concurrent_calls_zero_mixed_transcripts(tmp_path: Path) -> None:
    """Run 10 simulated calls concurrently and confirm strict call_id transcript isolation."""
    specs = []
    langs = ["en-IN", "hi-IN", "mr-IN"]
    for i in range(1, 11):
        cid = f"CA_CONC_{i:02d}"
        lang = langs[(i - 1) % len(langs)]
        wav_path = tmp_path / f"call_{i:02d}.wav"
        generate_synthetic_wav(
            wav_path,
            duration_seconds=0.8,
            sample_rate=8000,
            freq_hz=300.0 + i * 35.0,
        )
        if lang == "en-IN":
            orig = f"Emergency caller {cid} chest pain at sector {i}"
            en = orig
        elif lang == "hi-IN":
            orig = f"कॉलर {cid} हाईवे पर दुर्घटना सेक्टर {i}"
            en = f"Caller {cid} highway accident at sector {i}"
        else:
            orig = f"कॉलर {cid} घरगुती अपघात विभाग {i}"
            en = f"Caller {cid} domestic emergency at ward {i}"

        specs.append(
            {
                "call_id": cid,
                "lang": lang,
                "wav_path": wav_path,
                "partial_orig": f"partial {cid}",
                "final_orig": orig,
                "partial_en": f"partial_en {cid}",
                "final_en": en,
            }
        )

    specs_by_id = {s["call_id"]: s for s in specs}

    def translate_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        text = body.get("input", "")
        for s in specs:
            if text == s["partial_orig"]:
                return httpx.Response(200, json={"translated_text": s["partial_en"]})
            if text == s["final_orig"]:
                return httpx.Response(200, json={"translated_text": s["final_en"]})
        return httpx.Response(200, json={"translated_text": text})

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(translate_handler))

    def factory(settings: Settings, sample_rate: int, language_hint: str | None, on_t: Any, on_e: Any):
        call_tag = str(language_hint or "")

        @asynccontextmanager
        async def connector(url: str, additional_headers: dict[str, str] | None = None):
            # language_hint carries the call_id in custom_parameters for deterministic routing in test
            spec = specs_by_id[call_tag]
            ws = _TaggedFakeSarvamWS(
                call_tag=call_tag,
                lang_code=spec["lang"],
                partial_text=spec["partial_orig"],
                final_text=spec["final_orig"],
            )
            await ws._incoming.put(json.dumps({"event": "session.begin", "request_id": f"req_{call_tag}"}))
            yield ws

        translator = SarvamTranslator(api_key=settings.sarvam_api_key, http_client=http_client)
        return SarvamLiveSession(
            settings,
            sample_rate=sample_rate,
            language_code="auto",
            on_transcript=on_t,
            on_error=on_e,
            translator=translator,
            ws_connector=connector,
        )

    cfg = Settings(
        audio_output_dir=tmp_path / "captured",
        sarvam_api_key="test-key",
        sarvam_enable_live_stt=True,
        sarvam_max_concurrent_streams=10,
    )
    app = create_app(cfg, sarvam_session_factory=factory)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    serve_task = asyncio.create_task(server.serve())

    try:
        while not server.started:
            await asyncio.sleep(0.02)

        stream_tasks = [
            stream_wav_file(
                s["wav_path"],
                ws_url=f"ws://127.0.0.1:{port}/ws/exotel",
                chunk_bytes=3200,
                chunk_delay_ms=10.0,
                call_sid=s["call_id"],
                stream_sid=f"MZ_{s['call_id']}",
                language_code=s["call_id"],
            )
            for s in specs
        ]
        results = await asyncio.gather(*stream_tasks)
        assert all(r["close_code"] == 1000 for r in results)

        async with httpx.AsyncClient() as client:
            calls_resp = await client.get(f"http://127.0.0.1:{port}/calls")
        assert calls_resp.status_code == 200
        payload = calls_resp.json()

        assert payload["active_count"] == 0
        assert payload["active_stt_streams"] == 0
        assert payload["peak_concurrent_stt_streams"] <= 10
        assert len(payload["calls"]) == 10

        for s in specs:
            cid = s["call_id"]
            record = payload["calls"][cid]
            assert record["state"] == "CLOSED"
            assert record["closed_cleanly"] is True
            assert record["detected_language"] == s["lang"]
            assert record["original_transcript"] == s["final_orig"]
            assert record["english_transcript"] == s["final_en"]

            # Confirm zero cross-contamination from any other call_id
            for other in specs:
                if other["call_id"] != cid:
                    assert other["call_id"] not in record["original_transcript"]
                    assert other["call_id"] not in record["english_transcript"]

            expected_pcm, _ = read_wav_pcm(s["wav_path"])
            captured_pcm, _ = read_wav_pcm(Path(record["output_wav_path"]))
            assert captured_pcm == expected_pcm
    finally:
        server.should_exit = True
        await serve_task
        await http_client.aclose()


@pytest.mark.asyncio
async def test_sarvam_mid_call_disconnect_reconnects_cleanly(tmp_path: Path) -> None:
    """If Sarvam WS drops mid-call, SarvamLiveSession reconnects and completes transcription."""
    wav_path = tmp_path / "reconnect_stt.wav"
    generate_synthetic_wav(wav_path, duration_seconds=0.8, sample_rate=8000)

    connect_count = 0

    def factory(settings: Settings, sample_rate: int, language_hint: str | None, on_t: Any, on_e: Any):
        @asynccontextmanager
        async def flaky_connector(url: str, additional_headers: dict[str, str] | None = None):
            nonlocal connect_count
            connect_count += 1
            if connect_count == 1:
                ws = _TaggedFakeSarvamWS(
                    call_tag="CA_FLAKY",
                    lang_code="en-IN",
                    partial_text="First leg partial",
                    final_text="unused",
                    drop_after_frames=2,
                )
            else:
                ws = _TaggedFakeSarvamWS(
                    call_tag="CA_FLAKY",
                    lang_code="en-IN",
                    partial_text="Mild fever",
                    final_text="Mild fever and cough recovered after reconnect.",
                )
            await ws._incoming.put(json.dumps({"event": "session.begin", "request_id": f"req_{connect_count}"}))
            yield ws

        return SarvamLiveSession(
            settings,
            sample_rate=sample_rate,
            language_code="en-IN",
            on_transcript=on_t,
            on_error=on_e,
            ws_connector=flaky_connector,
        )

    cfg = Settings(
        audio_output_dir=tmp_path / "captured",
        sarvam_api_key="test-key",
        sarvam_enable_live_stt=True,
        sarvam_max_reconnect_attempts=2,
        sarvam_reconnect_backoff_s=0.05,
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
            chunk_delay_ms=40.0,
            call_sid="CA_FLAKY",
            stream_sid="MZ_FLAKY",
        )
        assert result["close_code"] == 1000

        async with httpx.AsyncClient() as client:
            record = (await client.get(f"http://127.0.0.1:{port}/calls/CA_FLAKY")).json()
        assert connect_count == 2
        assert record["stt_reconnect_attempts"] == 1
        assert record["stt_status"] == "completed"
        assert "Mild fever and cough recovered after reconnect." in record["english_transcript"]
        assert record["needs_human_review"] is False
    finally:
        server.should_exit = True
        await serve_task


@pytest.mark.asyncio
async def test_sarvam_exhausted_reconnects_routes_to_human_without_hanging_up(tmp_path: Path) -> None:
    """Safety Rule 1 & 4: permanent STT failure never drops the call and alerts dashboard."""
    wav_path = tmp_path / "perm_fail.wav"
    generate_synthetic_wav(wav_path, duration_seconds=0.4, sample_rate=8000)
    expected_pcm, _ = read_wav_pcm(wav_path)

    attempts = 0

    def factory(settings: Settings, sample_rate: int, language_hint: str | None, on_t: Any, on_e: Any):
        @asynccontextmanager
        async def failing_connector(url: str, additional_headers: dict[str, str] | None = None):
            nonlocal attempts
            attempts += 1
            raise ConnectionError("Sarvam unreachable")
            yield  # pragma: no cover

        return SarvamLiveSession(
            settings,
            sample_rate=sample_rate,
            language_code="auto",
            on_transcript=on_t,
            on_error=on_e,
            ws_connector=failing_connector,
        )

    cfg = Settings(
        audio_output_dir=tmp_path / "captured",
        sarvam_api_key="test-key",
        sarvam_enable_live_stt=True,
        sarvam_max_reconnect_attempts=2,
        sarvam_reconnect_backoff_s=0.02,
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
            call_sid="CA_PERM_FAIL",
        )
        assert result["close_code"] == 1000
        assert attempts == 3  # 1 initial + 2 reconnect retries

        async with httpx.AsyncClient() as client:
            record = (await client.get(f"http://127.0.0.1:{port}/calls/CA_PERM_FAIL")).json()
        assert record["closed_cleanly"] is True
        assert record["bytes_received"] == len(expected_pcm)
        assert record["stt_reconnect_attempts"] == 2
        assert record["needs_human_review"] is True
        assert "Sarvam" in record["human_alert"]
    finally:
        server.should_exit = True
        await serve_task


@pytest.mark.asyncio
async def test_exotel_call_reconnect_resumes_same_call_id(tmp_path: Path) -> None:
    """If an Exotel call reconnects with the same call_sid, resume the canonical call_id record."""
    wav_path = tmp_path / "two_legs.wav"
    generate_synthetic_wav(wav_path, duration_seconds=0.4, sample_rate=8000)
    full_pcm, _ = read_wav_pcm(wav_path)
    leg1_pcm = full_pcm[:3200]
    leg2_pcm = full_pcm[3200:]

    import websockets
    from fastapi.testclient import TestClient

    app = create_app(
        Settings(
            audio_output_dir=tmp_path / "captured",
            sarvam_enable_live_stt=False,
            exotel_enable_greeting=False,
        )
    )
    with TestClient(app) as client:
        # Leg 1: drops abruptly without `stop`
        with client.websocket_connect("/ws/exotel") as ws1:
            ws1.send_json({"event": "connected", "protocol": "CallStream", "version": "1.0.0"})
            ws1.send_json(
                {
                    "event": "start",
                    "sequence_number": "1",
                    "stream_sid": "MZ_LEG_1",
                    "start": {"stream_sid": "MZ_LEG_1", "call_sid": "CA_RESUME_01"},
                }
            )
            ws1.send_json(
                {
                    "event": "media",
                    "sequence_number": "2",
                    "stream_sid": "MZ_LEG_1",
                    "media": {"chunk": 1, "payload": encode_pcm_chunk(leg1_pcm)},
                }
            )

        mid_call = client.get("/calls/CA_RESUME_01").json()
        assert mid_call["state"] == "DISCONNECTED"
        assert mid_call["bytes_received"] == len(leg1_pcm)

        # Leg 2: reconnects with same call_sid and sends stop
        with client.websocket_connect("/ws/exotel") as ws2:
            ws2.send_json({"event": "connected", "protocol": "CallStream", "version": "1.0.0"})
            ws2.send_json(
                {
                    "event": "start",
                    "sequence_number": "1",
                    "stream_sid": "MZ_LEG_2",
                    "start": {"stream_sid": "MZ_LEG_2", "call_sid": "CA_RESUME_01"},
                }
            )
            ws2.send_json(
                {
                    "event": "media",
                    "sequence_number": "2",
                    "stream_sid": "MZ_LEG_2",
                    "media": {"chunk": 1, "payload": encode_pcm_chunk(leg2_pcm)},
                }
            )
            ws2.send_json(
                {
                    "event": "stop",
                    "sequence_number": "3",
                    "stream_sid": "MZ_LEG_2",
                    "stop": {"call_sid": "CA_RESUME_01", "reason": "callended"},
                }
            )
            close_msg = ws2.receive()
            assert close_msg["code"] == 1000

        resumed = client.get("/calls/CA_RESUME_01").json()
        assert resumed["reconnect_count"] == 1
        assert resumed["state"] == "CLOSED"
        assert resumed["closed_cleanly"] is True
        assert resumed["bytes_received"] == len(full_pcm)
        captured_pcm, _ = read_wav_pcm(Path(resumed["output_wav_path"]))
        assert captured_pcm == full_pcm


@pytest.mark.asyncio
async def test_concurrency_limit_enforced_with_human_fallback(tmp_path: Path) -> None:
    """Calls beyond the Sarvam plan concurrency limit stay live and alert for human review."""
    wav_path = tmp_path / "limit.wav"
    generate_synthetic_wav(wav_path, duration_seconds=0.4, sample_rate=8000)

    release_first_two = asyncio.Event()
    two_slots_acquired = asyncio.Event()
    started_count = 0

    def factory(settings: Settings, sample_rate: int, language_hint: str | None, on_t: Any, on_e: Any):
        @asynccontextmanager
        async def slow_connector(url: str, additional_headers: dict[str, str] | None = None):
            nonlocal started_count
            started_count += 1
            if started_count >= 2:
                two_slots_acquired.set()
            ws = _TaggedFakeSarvamWS(
                call_tag=str(language_hint or "call"),
                lang_code="en-IN",
                partial_text="Within plan limit",
                final_text="Mild fever within plan limit.",
                hold_event=release_first_two,
            )
            await ws._incoming.put(json.dumps({"event": "session.begin", "request_id": "req_lim"}))
            yield ws

        return SarvamLiveSession(
            settings,
            sample_rate=sample_rate,
            language_code="en-IN",
            on_transcript=on_t,
            on_error=on_e,
            ws_connector=slow_connector,
        )

    cfg = Settings(
        audio_output_dir=tmp_path / "captured",
        sarvam_api_key="test-key",
        sarvam_enable_live_stt=True,
        sarvam_max_concurrent_streams=2,
        exotel_enable_greeting=False,
    )
    app = create_app(cfg, sarvam_session_factory=factory)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    serve_task = asyncio.create_task(server.serve())

    try:
        while not server.started:
            await asyncio.sleep(0.02)

        # Start 2 calls first and wait deterministically until both hold the 2 slots
        first_two = [
            asyncio.create_task(
                stream_wav_file(
                    wav_path,
                    ws_url=f"ws://127.0.0.1:{port}/ws/exotel",
                    chunk_bytes=3200,
                    chunk_delay_ms=20.0,
                    call_sid=f"CA_LIM_{i}",
                )
            )
            for i in (1, 2)
        ]
        await asyncio.wait_for(two_slots_acquired.wait(), timeout=5.0)
        overflow_two = [
            asyncio.create_task(
                stream_wav_file(
                    wav_path,
                    ws_url=f"ws://127.0.0.1:{port}/ws/exotel",
                    chunk_bytes=3200,
                    chunk_delay_ms=0.0,
                    call_sid=f"CA_LIM_{i}",
                )
            )
            for i in (3, 4)
        ]

        overflow_results = await asyncio.gather(*overflow_two)
        release_first_two.set()
        first_results = await asyncio.gather(*first_two)
        stream_results = [*first_results, *overflow_results]
        assert all(r["close_code"] == 1000 for r in stream_results)

        async with httpx.AsyncClient() as client:
            calls_data = (await client.get(f"http://127.0.0.1:{port}/calls")).json()

        assert calls_data["peak_concurrent_stt_streams"] == 2
        assert calls_data["active_stt_streams"] == 0

        overflow_alerts = [
            calls_data["calls"][f"CA_LIM_{i}"]
            for i in (3, 4)
        ]
        for rec in overflow_alerts:
            assert rec["closed_cleanly"] is True
            assert rec["stt_status"] == "concurrency_limit_human_fallback"
            assert rec["needs_human_review"] is True
            assert "concurrency limit" in rec["human_alert"].lower()
    finally:
        server.should_exit = True
        await serve_task
