"""Standalone 50-call concurrent WebSocket load test script (Phase 8)."""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
import socket
import struct
import sys
import tempfile
import threading

import uvicorn
import websockets

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from app.sarvam_client import TranscriptUpdate  # noqa: E402


class _FastMockSpeech:
    is_active = True
    call_id = ""
    concurrency_limiter = None
    on_reconnect = None
    concurrency_rejected = False

    def __init__(self, cb: object) -> None:
        self._cb = cb

    async def start(self) -> bool:
        return True

    async def send_audio_base64(self, _p: str) -> None:
        return None

    async def close(self, *, send_end: bool = True) -> None:
        if self.is_active:
            self.is_active = False
            text = f"Caller {self.call_id}: highway crash unconscious bleeding."
            self._cb(
                TranscriptUpdate(
                    event_type="transcript.final",
                    original_text=text,
                    english_text=text,
                    language_code="en-IN",
                    is_final=True,
                    language_confidence=0.95,
                )
            )


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


async def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        cfg = Settings(
            audio_output_dir=tmp_path / "audio",
            sqlite_db_path=tmp_path / "load50.db",
            exotel_enable_greeting=False,
            sarvam_api_key="mock-load-key",
            sarvam_max_concurrent_streams=60,
            followup_auto_enabled=False,
        )
        app = create_app(cfg, sarvam_session_factory=lambda _c, _sr, _l, cb, _e: _FastMockSpeech(cb))
        port = _free_port()
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        t = threading.Thread(target=server.run, daemon=True)
        t.start()
        while not server.started:
            await asyncio.sleep(0.05)

        payload = base64.b64encode(struct.pack("<160h", *([800, -800] * 80))).decode("ascii")

        async def call_worker(i: int) -> None:
            cid = f"CA_CLI_{i:02d}"
            sid = f"ST_CLI_{i:02d}"
            async with websockets.connect(f"ws://127.0.0.1:{port}/ws/exotel?sample-rate=8000") as ws:
                await ws.send(json.dumps({"event": "connected", "protocol": "CallStream", "version": "1.0.0"}))
                await ws.send(
                    json.dumps(
                        {
                            "event": "start",
                            "stream_sid": sid,
                            "start": {
                                "stream_sid": sid,
                                "call_sid": cid,
                                "account_sid": "load50",
                                "from": f"+91970000{i:04d}",
                                "to": "112",
                                "media_format": {"encoding": "slin", "sample_rate": 8000, "bit_rate": 16},
                            },
                        }
                    )
                )
                for _ in range(4):
                    await ws.send(json.dumps({"event": "media", "stream_sid": sid, "media": {"payload": payload}}))
                await ws.send(json.dumps({"event": "stop", "stream_sid": sid, "stop": {"call_sid": cid}}))
                await asyncio.wait_for(ws.wait_closed(), timeout=5.0)

        await asyncio.gather(*(call_worker(i) for i in range(1, 51)))
        server.should_exit = True
        t.join(timeout=5.0)
        print(f"PASSED: {len(app.state.session_manager.calls_by_id)} concurrent calls processed cleanly.")


if __name__ == "__main__":
    asyncio.run(main())
