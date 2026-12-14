"""Phase 4 tests: Exotel dynamic URLs, greeting playback, human transfer, and two live phones."""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
import socket
import wave

from fastapi.testclient import TestClient
import httpx
import pytest
import uvicorn
import websockets

from app.config import Settings
from app.exotel_protocol import encode_pcm_chunk
from app.greeting import EXOTEL_ALIGNMENT_BYTES, EXOTEL_MIN_OUTBOUND_CHUNK
from app.main import create_app
from scripts.stream_wav_exotel import generate_synthetic_wav, read_wav_pcm


def _free_port() -> int:
    """Bind an ephemeral TCP port on localhost and return its port number."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_exotel_dynamic_stream_url_and_connect_agent_endpoints(tmp_path: Path) -> None:
    """Verify /exotel/stream-url (ngrok headers) and /exotel/connect-agent match Exotel specs."""
    cfg = Settings(
        audio_output_dir=tmp_path,
        sarvam_enable_live_stt=False,
        human_agent_numbers="+919800000101, +919800000102",
    )
    app = create_app(cfg)
    with TestClient(app) as client:
        stream_resp = client.get(
            "/exotel/stream-url",
            headers={
                "x-forwarded-proto": "https",
                "x-forwarded-host": "triage-demo.ngrok-free.app",
            },
        )
        assert stream_resp.status_code == 200
        assert stream_resp.json() == {
            "url": "wss://triage-demo.ngrok-free.app/ws/exotel?sample-rate=8000"
        }

        connect_resp = client.get("/exotel/connect-agent")
        assert connect_resp.status_code == 200
        assert connect_resp.headers["content-type"].startswith("text/plain")
        assert connect_resp.text == "+919800000101,+919800000102"


def test_outbound_greeting_is_320_byte_aligned_and_sends_mark(tmp_path: Path) -> None:
    """Verify server plays short 320-byte-aligned PCM greeting + mark on call start."""
    greeting_wav = tmp_path / "greeting.wav"
    generate_synthetic_wav(greeting_wav, duration_seconds=0.5, sample_rate=8000, freq_hz=700.0)

    cfg = Settings(
        audio_output_dir=tmp_path / "captured",
        sarvam_enable_live_stt=False,
        exotel_enable_greeting=True,
        exotel_greeting_wav_path=greeting_wav,
    )
    app = create_app(cfg)

    with TestClient(app) as client:
        with client.websocket_connect("/ws/exotel?sample-rate=8000") as ws:
            ws.send_json({"event": "connected", "protocol": "CallStream", "version": "1.0.0"})
            ws.send_json(
                {
                    "event": "start",
                    "sequence_number": "1",
                    "stream_sid": "MZ_GREET_01",
                    "start": {
                        "stream_sid": "MZ_GREET_01",
                        "call_sid": "CA_GREET_01",
                        "from": "+919800000011",
                        "to": "+918047491899",
                    },
                }
            )

            outbound_frames = []
            while True:
                frame = ws.receive_json()
                outbound_frames.append(frame)
                if frame.get("event") == "mark":
                    break

            media_frames = [f for f in outbound_frames if f["event"] == "media"]
            assert len(media_frames) >= 1
            for mf in media_frames:
                assert mf["stream_sid"] == "MZ_GREET_01"
                raw_pcm = base64.b64decode(mf["media"]["payload"])
                assert len(raw_pcm) >= EXOTEL_MIN_OUTBOUND_CHUNK
                assert len(raw_pcm) % EXOTEL_ALIGNMENT_BYTES == 0

            mark_frame = outbound_frames[-1]
            assert mark_frame == {
                "event": "mark",
                "stream_sid": "MZ_GREET_01",
                "mark": {"name": "greeting_done"},
            }

            # Echo mark back as Exotel does once playback finishes
            ws.send_json(mark_frame)
            ws.send_json(
                {
                    "event": "stop",
                    "sequence_number": "2",
                    "stream_sid": "MZ_GREET_01",
                    "stop": {"call_sid": "CA_GREET_01", "reason": "callended"},
                }
            )
            close_msg = ws.receive()
            assert close_msg["code"] == 1000

        call = client.get("/calls/CA_GREET_01").json()
        assert call["greeting_sent"] is True
        assert call["greeting_bytes"] == 8000  # 0.5s * 8000 * 2
        assert call["greeting_mark_ack"] is True


def test_dtmf_zero_triggers_clean_human_transfer(tmp_path: Path) -> None:
    """Pressing DTMF '0' sends clear, closes WebSocket with 1000 so Connect applet dials human."""
    cfg = Settings(
        audio_output_dir=tmp_path / "captured",
        sarvam_enable_live_stt=False,
        exotel_enable_greeting=False,
        human_agent_numbers="+919811112222",
        exotel_dtmf_transfer_digit="0",
    )
    app = create_app(cfg)

    with TestClient(app) as client:
        with client.websocket_connect("/ws/exotel") as ws:
            ws.send_json({"event": "connected", "protocol": "CallStream", "version": "1.0.0"})
            ws.send_json(
                {
                    "event": "start",
                    "sequence_number": "1",
                    "stream_sid": "MZ_DTMF_01",
                    "start": {"stream_sid": "MZ_DTMF_01", "call_sid": "CA_DTMF_01"},
                }
            )
            ws.send_json(
                {
                    "event": "dtmf",
                    "sequence_number": "2",
                    "stream_sid": "MZ_DTMF_01",
                    "dtmf": {"digit": "0", "duration": "160"},
                }
            )
            clear_msg = ws.receive_json()
            assert clear_msg == {"event": "clear", "stream_sid": "MZ_DTMF_01"}
            close_msg = ws.receive()
            assert close_msg["type"] == "websocket.close"
            assert close_msg["code"] == 1000

        call = client.get("/calls/CA_DTMF_01").json()
        assert call["state"] == "TRANSFERRED"
        assert call["transfer_requested"] is True
        assert call["transfer_target"] == "+919811112222"
        assert call["dtmf_digits"] == ["0"]


@pytest.mark.asyncio
async def test_two_phones_call_together_both_appear_live_and_can_transfer(tmp_path: Path) -> None:
    """Done when: two phones can call together, both appear live in /calls/live, and transfer works."""
    wav1 = tmp_path / "phone1.wav"
    wav2 = tmp_path / "phone2.wav"
    generate_synthetic_wav(wav1, duration_seconds=0.4, sample_rate=8000, freq_hz=440.0)
    generate_synthetic_wav(wav2, duration_seconds=0.4, sample_rate=8000, freq_hz=660.0)
    pcm1, _ = read_wav_pcm(wav1)
    pcm2, _ = read_wav_pcm(wav2)

    cfg = Settings(
        audio_output_dir=tmp_path / "captured",
        sarvam_enable_live_stt=False,
        exotel_enable_greeting=True,
        human_agent_numbers="+919877776666",
    )
    app = create_app(cfg)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    serve_task = asyncio.create_task(server.serve())

    try:
        while not server.started:
            await asyncio.sleep(0.02)

        ws_url = f"ws://127.0.0.1:{port}/ws/exotel?sample-rate=8000"
        async with websockets.connect(ws_url) as ws1, websockets.connect(ws_url) as ws2:
            for ws, cid, msid, phone in [
                (ws1, "CA_PHONE_1", "MZ_PHONE_1", "+919800000001"),
                (ws2, "CA_PHONE_2", "MZ_PHONE_2", "+919800000002"),
            ]:
                await ws.send(json.dumps({"event": "connected", "protocol": "CallStream", "version": "1.0.0"}))
                await ws.send(
                    json.dumps(
                        {
                            "event": "start",
                            "sequence_number": "1",
                            "stream_sid": msid,
                            "start": {
                                "stream_sid": msid,
                                "call_sid": cid,
                                "from": phone,
                                "to": "+918047491899",
                            },
                        }
                    )
                )

            # Both callers receive greeting frames + mark
            for ws in (ws1, ws2):
                while True:
                    msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
                    if msg.get("event") == "mark":
                        break

            # Both callers send live media
            await ws1.send(
                json.dumps(
                    {
                        "event": "media",
                        "sequence_number": "2",
                        "stream_sid": "MZ_PHONE_1",
                        "media": {"chunk": 1, "payload": encode_pcm_chunk(pcm1)},
                    }
                )
            )
            await ws2.send(
                json.dumps(
                    {
                        "event": "media",
                        "sequence_number": "2",
                        "stream_sid": "MZ_PHONE_2",
                        "media": {"chunk": 1, "payload": encode_pcm_chunk(pcm2)},
                    }
                )
            )
            await asyncio.sleep(0.05)

            # Verify BOTH calls appear live simultaneously!
            async with httpx.AsyncClient() as client:
                live_resp = await client.get(f"http://127.0.0.1:{port}/calls/live")
                assert live_resp.status_code == 200
                live_data = live_resp.json()
                assert live_data["live_count"] == 2
                live_ids = {c["call_id"]: c for c in live_data["calls"]}
                assert set(live_ids.keys()) == {"CA_PHONE_1", "CA_PHONE_2"}
                assert live_ids["CA_PHONE_1"]["from"] == "+919800000001"
                assert live_ids["CA_PHONE_2"]["from"] == "+919800000002"
                assert live_ids["CA_PHONE_1"]["greeting_sent"] is True
                assert live_ids["CA_PHONE_2"]["greeting_sent"] is True

                # Trigger API human transfer on phone 1 while phone 2 stays live
                tx_resp = await client.post(
                    f"http://127.0.0.1:{port}/calls/CA_PHONE_1/transfer",
                    json={"reason": "Dispatcher ready for call 1"},
                )
                assert tx_resp.status_code == 200

            # Phone 1 receives `clear` and clean close 1000 to hand off to Connect applet
            clear1 = json.loads(await asyncio.wait_for(ws1.recv(), timeout=3.0))
            assert clear1 == {"event": "clear", "stream_sid": "MZ_PHONE_1"}
            await asyncio.wait_for(ws1.wait_closed(), timeout=3.0)
            assert ws1.close_code == 1000

            # Phone 2 ends normally with stop
            await ws2.send(
                json.dumps(
                    {
                        "event": "stop",
                        "sequence_number": "3",
                        "stream_sid": "MZ_PHONE_2",
                        "stop": {"call_sid": "CA_PHONE_2", "reason": "callended"},
                    }
                )
            )
            await asyncio.wait_for(ws2.wait_closed(), timeout=3.0)
            assert ws2.close_code == 1000

        async with httpx.AsyncClient() as client:
            c1 = (await client.get(f"http://127.0.0.1:{port}/calls/CA_PHONE_1")).json()
            c2 = (await client.get(f"http://127.0.0.1:{port}/calls/CA_PHONE_2")).json()
        assert c1["state"] == "TRANSFERRED"
        assert c1["transfer_target"] == "+919877776666"
        assert c2["state"] == "CLOSED"
        assert c2["closed_cleanly"] is True
    finally:
        server.should_exit = True
        await serve_task
