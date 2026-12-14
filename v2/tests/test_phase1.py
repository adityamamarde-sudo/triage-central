"""Phase 1 tests: FastAPI WebSocket server + Exotel AgentStream WAV streamer."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import socket
import wave

from fastapi.testclient import TestClient
import pytest
import uvicorn

from app.config import Settings
from app.exotel_protocol import encode_pcm_chunk
from app.main import create_app
from scripts.stream_wav_exotel import generate_synthetic_wav, read_wav_pcm, stream_wav_file


def _free_port() -> int:
    """Bind an ephemeral TCP port on localhost and return its port number."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_health_endpoint(tmp_path: Path) -> None:
    """Verify /health reports ok and zero active sessions initially."""
    app = create_app(Settings(audio_output_dir=tmp_path, sarvam_enable_live_stt=False))
    with TestClient(app) as client:
        resp = client.get("/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert data["phase"] >= 1
    assert data["active_sessions"] == 0
    assert data["completed_sessions"] == 0


def test_exotel_websocket_receives_complete_audio_and_closes_cleanly(tmp_path: Path) -> None:
    """Verify connected -> start -> media -> stop captures exact PCM bytes and closes cleanly."""
    source_wav = tmp_path / "source.wav"
    generate_synthetic_wav(source_wav, duration_seconds=0.8, sample_rate=8000, freq_hz=520.0)
    expected_pcm, sample_rate = read_wav_pcm(source_wav)

    capture_dir = tmp_path / "captured"
    app = create_app(Settings(audio_output_dir=capture_dir, sarvam_enable_live_stt=False, exotel_enable_greeting=False))

    with TestClient(app) as client:
        with client.websocket_connect("/ws/exotel?sample-rate=8000") as ws:
            ws.send_json({"event": "connected", "protocol": "CallStream", "version": "1.0.0"})
            ws.send_json(
                {
                    "event": "start",
                    "sequence_number": "1",
                    "stream_sid": "MZ_TEST_001",
                    "start": {
                        "stream_sid": "MZ_TEST_001",
                        "call_sid": "CA_TEST_001",
                        "account_sid": "AC_TEST",
                        "from": "+919000000001",
                        "to": "+918000000112",
                        "media_format": {
                            "encoding": "audio/x-raw",
                            "sample_rate": str(sample_rate),
                            "bit_rate": "16",
                        },
                    },
                }
            )

            chunk_size = 3200
            for idx, offset in enumerate(range(0, len(expected_pcm), chunk_size), start=1):
                chunk = expected_pcm[offset : offset + chunk_size]
                ws.send_json(
                    {
                        "event": "media",
                        "sequence_number": str(idx + 1),
                        "stream_sid": "MZ_TEST_001",
                        "media": {
                            "track": "inbound",
                            "chunk": idx,
                            "timestamp": str(idx * 200),
                            "payload": encode_pcm_chunk(chunk),
                        },
                    }
                )

            ws.send_json(
                {
                    "event": "stop",
                    "sequence_number": "99",
                    "stream_sid": "MZ_TEST_001",
                    "stop": {
                        "call_sid": "CA_TEST_001",
                        "account_sid": "AC_TEST",
                        "reason": "callended",
                    },
                }
            )

            close_msg = ws.receive()
            assert close_msg["type"] == "websocket.close"
            assert close_msg["code"] == 1000

        sessions_resp = client.get("/sessions")
        assert sessions_resp.status_code == 200
        data = sessions_resp.json()
        assert data["active"] == []
        assert len(data["completed"]) == 1

        summary = data["completed"][0]
        assert summary["state"] == "CLOSED"
        assert summary["closed_cleanly"] is True
        assert summary["call_sid"] == "CA_TEST_001"
        assert summary["stream_sid"] == "MZ_TEST_001"
        assert summary["bytes_received"] == len(expected_pcm)

        captured_wav = Path(summary["output_wav_path"])
        assert captured_wav.exists()
        captured_pcm, captured_rate = read_wav_pcm(captured_wav)
        assert captured_rate == sample_rate
        assert captured_pcm == expected_pcm


@pytest.mark.asyncio
async def test_live_wav_streamer_end_to_end(tmp_path: Path) -> None:
    """Stream a non-aligned WAV file over real WebSocket to live Uvicorn server."""
    source_wav = tmp_path / "live_test.wav"
    # 1.37s @ 8kHz = 10960 samples = 21920 bytes (not a multiple of 3200 bytes)
    generate_synthetic_wav(source_wav, duration_seconds=1.37, sample_rate=8000, freq_hz=660.0)
    expected_pcm, expected_rate = read_wav_pcm(source_wav)

    capture_dir = tmp_path / "captured_live"
    app = create_app(Settings(audio_output_dir=capture_dir, sarvam_enable_live_stt=False))
    port = _free_port()

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    serve_task = asyncio.create_task(server.serve())

    try:
        while not server.started:
            await asyncio.sleep(0.02)

        result = await stream_wav_file(
            source_wav,
            ws_url=f"ws://127.0.0.1:{port}/ws/exotel",
            chunk_bytes=3200,
            chunk_delay_ms=0.0,
            call_sid="CA_LIVE_001",
            stream_sid="MZ_LIVE_001",
        )

        assert result["close_code"] == 1000
        assert result["bytes_sent"] == len(expected_pcm)
        assert result["chunks_sent"] == 7  # 6 x 3200 + 1 x 2720

        manager = app.state.session_manager
        assert len(manager.active_sessions) == 0
        assert len(manager.completed_sessions) == 1

        session = manager.completed_sessions[0]
        assert session.closed_cleanly is True
        assert session.state == "CLOSED"
        assert session.bytes_received == len(expected_pcm)
        assert session.output_wav_path is not None

        with wave.open(str(session.output_wav_path), "rb") as wf:
            assert wf.getnchannels() == 1
            assert wf.getsampwidth() == 2
            assert wf.getframerate() == expected_rate
            assert wf.readframes(wf.getnframes()) == expected_pcm
    finally:
        server.should_exit = True
        await serve_task


def test_abrupt_disconnect_marks_session_disconnected_without_losing_audio(tmp_path: Path) -> None:
    """Verify abrupt WebSocket close without `stop` still finalizes and cleans up active sessions."""
    source_wav = tmp_path / "abrupt.wav"
    generate_synthetic_wav(source_wav, duration_seconds=0.25, sample_rate=8000)
    expected_pcm, _ = read_wav_pcm(source_wav)

    app = create_app(Settings(audio_output_dir=tmp_path / "captured", sarvam_enable_live_stt=False))
    with TestClient(app) as client:
        with client.websocket_connect("/ws/exotel") as ws:
            ws.send_json({"event": "connected", "protocol": "CallStream", "version": "1.0.0"})
            ws.send_json(
                {
                    "event": "start",
                    "sequence_number": "1",
                    "stream_sid": "MZ_ABRUPT",
                    "start": {"stream_sid": "MZ_ABRUPT", "call_sid": "CA_ABRUPT"},
                }
            )
            ws.send_json(
                {
                    "event": "media",
                    "sequence_number": "2",
                    "stream_sid": "MZ_ABRUPT",
                    "media": {"chunk": 1, "payload": encode_pcm_chunk(expected_pcm)},
                }
            )
            # Close without sending `stop`

        data = client.get("/sessions").json()
        assert data["active"] == []
        assert len(data["completed"]) == 1
        summary = data["completed"][0]
        assert summary["state"] == "DISCONNECTED"
        assert summary["closed_cleanly"] is False
        assert summary["bytes_received"] == len(expected_pcm)
        assert Path(summary["output_wav_path"]).exists()


def test_malformed_messages_do_not_crash_session(tmp_path: Path) -> None:
    """Verify invalid JSON or bad base64 returns an error frame and keeps the stream usable."""
    source_wav = tmp_path / "recover.wav"
    generate_synthetic_wav(source_wav, duration_seconds=0.2, sample_rate=8000)
    expected_pcm, _ = read_wav_pcm(source_wav)

    app = create_app(Settings(audio_output_dir=tmp_path / "captured", sarvam_enable_live_stt=False, exotel_enable_greeting=False))
    with TestClient(app) as client:
        with client.websocket_connect("/ws/exotel") as ws:
            ws.send_text("not-valid-json")
            err1 = json.loads(ws.receive_text())
            assert err1["event"] == "error"

            ws.send_json(
                {
                    "event": "media",
                    "sequence_number": "1",
                    "stream_sid": "MZ_RECOVER",
                    "media": {"chunk": 1, "payload": "!!!invalid-base64!!!"},
                }
            )
            err2 = json.loads(ws.receive_text())
            assert err2["event"] == "error"

            ws.send_json(
                {
                    "event": "start",
                    "sequence_number": "2",
                    "stream_sid": "MZ_RECOVER",
                    "start": {"stream_sid": "MZ_RECOVER", "call_sid": "CA_RECOVER"},
                }
            )
            ws.send_json(
                {
                    "event": "media",
                    "sequence_number": "3",
                    "stream_sid": "MZ_RECOVER",
                    "media": {"chunk": 2, "payload": encode_pcm_chunk(expected_pcm)},
                }
            )
            ws.send_json(
                {
                    "event": "stop",
                    "sequence_number": "4",
                    "stream_sid": "MZ_RECOVER",
                    "stop": {"call_sid": "CA_RECOVER", "reason": "callended"},
                }
            )
            close_msg = ws.receive()
            assert close_msg["code"] == 1000

        summary = client.get("/sessions").json()["completed"][0]
        assert summary["closed_cleanly"] is True
        captured_pcm, _ = read_wav_pcm(Path(summary["output_wav_path"]))
        assert captured_pcm == expected_pcm
