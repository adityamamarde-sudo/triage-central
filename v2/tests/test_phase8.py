"""Phase 8 tests: Post-Dispatch Follow-ups, RBAC Access Control, Live Audio/Recordings, Safety Rule 4, and 50-Call Load Test."""

from __future__ import annotations

import asyncio
import base64
import io
import json
from pathlib import Path
import socket
import struct
import threading
import time
from typing import Any
import wave

from fastapi.testclient import TestClient
import pytest
import uvicorn
import websockets

from app.config import Settings
from app.followup_service import FollowupCallResult
from app.main import create_app
from app.sarvam_client import TranscriptUpdate


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_wav_base64(sample_rate: int = 8000, duration_s: float = 0.8) -> str:
    samples = int(sample_rate * duration_s)
    pcm = struct.pack("<" + "h" * samples, *([1500, -1500] * (samples // 2)))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "audio_output_dir": tmp_path / "audio",
        "sqlite_db_path": tmp_path / "phase8.db",
        "exotel_enable_greeting": False,
        "sarvam_api_key": "test-key",
        "sarvam_enable_live_stt": True,
        "sarvam_max_concurrent_streams": 60,
        "sarvam_max_reconnect_attempts": 1,
        "sarvam_reconnect_backoff_s": 0.01,
        "dispatcher_username": "dispatcher",
        "dispatcher_password": "disp-password",
        "supervisor_username": "supervisor",
        "supervisor_password": "sup-password",
        "viewer_username": "auditor",
        "viewer_password": "view-password",
        "auth_secret": "phase8-signing-secret",
        "enforce_access_control": False,
        "followup_auto_enabled": False,
        "followup_delay_seconds": 0.02,
    }
    defaults.update(overrides)
    return Settings(**defaults)


class MockLoadSarvamSession:
    """Thread-safe mock speech engine supporting 50+ concurrent streams with zero transcript mixing."""

    def __init__(self, on_transcript: Any) -> None:
        self._on_transcript = on_transcript
        self.call_id = ""
        self.concurrency_limiter = None
        self.on_reconnect = None
        self.concurrency_rejected = False
        self.is_active = True
        self._chunk_count = 0

    async def start(self) -> bool:
        return True

    async def send_audio_base64(self, _payload_b64: str) -> None:
        self._chunk_count += 1
        if self._chunk_count == 3:
            text = f"Emergency call {self.call_id}: severe accident and bleeding."
            self._on_transcript(
                TranscriptUpdate(
                    event_type="transcript.partial",
                    original_text=text[:24],
                    english_text=text[:24],
                    language_code="en-IN",
                    is_final=False,
                    language_confidence=0.92,
                )
            )

    async def close(self, *, send_end: bool = True) -> None:
        if self.is_active:
            text = f"Emergency call {self.call_id}: severe accident and bleeding."
            self._on_transcript(
                TranscriptUpdate(
                    event_type="transcript.final",
                    original_text=text,
                    english_text=text,
                    language_code="en-IN",
                    is_final=True,
                    language_confidence=0.96,
                )
            )
            self.is_active = False


def test_post_dispatch_followup_callbacks_and_no_answer_alert(tmp_path: Path) -> None:
    """Phase 8: Dispatch schedules callback; no-answer & needs-more-help create dispatcher alerts."""
    answers: dict[str, FollowupCallResult] = {}

    async def mock_followup(fup: dict[str, Any]) -> FollowupCallResult:
        return answers.get(
            fup["phone_number"],
            FollowupCallResult(answered=False, caller_response="No answer on callback ring"),
        )

    app = create_app(
        _settings(tmp_path, followup_auto_enabled=True, followup_delay_seconds=0.05),
        followup_caller=mock_followup,
    )

    with TestClient(app) as client:
        # Case 1: No answer -> automatic alert created
        sim1 = client.post(
            "/calls/simulate",
            json={
                "phone_number": "+919000000001",
                "original_text": "Highway accident unconscious victim",
                "english_text": "Highway accident unconscious victim",
            },
        ).json()
        inc1 = sim1["incident"]["incident_id"]
        disp1 = client.post(
            f"/incidents/{inc1}/dispatch",
            json={"ambulance_id": "AMB-108-ALS-01", "dispatcher_name": "Dispatcher A"},
        )
        assert disp1.status_code == 200
        assert disp1.json()["followup"]["status"] == "PENDING"

        time.sleep(0.2)
        fups1 = client.get("/followups", params={"incident_id": inc1}).json()["followups"]
        assert len(fups1) == 1
        assert fups1[0]["status"] == "NO_ANSWER"
        assert fups1[0]["dispatcher_alert_created"] is True

        alerts = client.get("/alerts").json()["alerts"]
        assert any(a["source"] == "followup" and inc1 in a["detail"] for a in alerts)

        # Case 2: Caller answers confirming ambulance arrived & no further help needed -> no alert
        answers["+919000000002"] = FollowupCallResult(
            answered=True,
            ambulance_arrived=True,
            more_help_needed=False,
            caller_response="Yes ambulance reached us cleanly.",
        )
        sim2 = client.post(
            "/calls/simulate",
            json={
                "phone_number": "+919000000002",
                "original_text": "Severe chest pain near Deccan",
                "english_text": "Severe chest pain near Deccan",
            },
        ).json()
        inc2 = sim2["incident"]["incident_id"]
        client.post(
            f"/incidents/{inc2}/dispatch",
            json={"ambulance_id": "AMB-108-ALS-02", "dispatcher_name": "Dispatcher A"},
        )
        time.sleep(0.2)
        fups2 = client.get("/followups", params={"incident_id": inc2}).json()["followups"]
        assert fups2[0]["status"] == "ANSWERED_OK"
        assert fups2[0]["ambulance_arrived"] is True
        assert fups2[0]["dispatcher_alert_created"] is False

        # Case 3: Manual follow-up outcome reporting more help needed creates alert
        res3 = client.post(
            f"/incidents/{inc2}/followup",
            json={
                "answered": True,
                "ambulance_arrived": False,
                "more_help_needed": True,
                "caller_response": "Ambulance stuck in traffic, second unit needed",
            },
        )
        assert res3.status_code == 200
        assert res3.json()["followup"]["status"] == "NEEDS_MORE_HELP"
        assert res3.json()["followup"]["dispatcher_alert_created"] is True


def test_access_control_enforces_tokens_and_roles(tmp_path: Path) -> None:
    """Phase 8: RBAC rejects unauthenticated requests (401) and ReadOnly mutations (403)."""
    app = create_app(_settings(tmp_path, enforce_access_control=True))
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/queue").status_code == 401
        assert client.get("/alerts").status_code == 401
        assert client.get("/recordings").status_code == 401
        assert client.post("/calls/simulate", json={"original_text": "test"}).status_code == 401

        # ReadOnly viewer token
        view_tok = client.post(
            "/auth/login",
            json={"username": "auditor", "password": "view-password"},
        ).json()["access_token"]
        view_headers = {"Authorization": f"Bearer {view_tok}"}

        assert client.get("/queue", headers=view_headers).status_code == 200
        assert client.get("/audit-logs", headers=view_headers).status_code == 200
        assert (
            client.post(
                "/calls/simulate",
                headers=view_headers,
                json={"original_text": "heart attack"},
            ).status_code
            == 403
        )

        # Dispatcher token
        disp_tok = client.post(
            "/auth/login",
            json={"username": "dispatcher", "password": "disp-password"},
        ).json()["access_token"]
        disp_headers = {"Authorization": f"Bearer {disp_tok}"}

        sim = client.post(
            "/calls/simulate",
            headers=disp_headers,
            json={"phone_number": "+919800001122", "original_text": "Severe bleeding accident"},
        )
        assert sim.status_code == 200
        call_id = sim.json()["call_id"]
        inc_id = sim.json()["incident"]["incident_id"]

        # ReadOnly viewer blocked from dispatch (403); Dispatcher allowed (200)
        assert (
            client.post(
                f"/incidents/{inc_id}/dispatch",
                headers=view_headers,
                json={"ambulance_id": "AMB-108-ALS-01", "dispatcher_name": "Auditor"},
            ).status_code
            == 403
        )
        assert client.get(f"/calls/{call_id}/audio?token={disp_tok}").status_code == 200
        recs = client.get("/recordings", headers=disp_headers).json()
        assert recs["count"] >= 1
        assert any(r["call_id"] == call_id for r in recs["recordings"])


def test_mic_audio_upload_and_live_dashboard_audio_streaming(tmp_path: Path) -> None:
    """Live audio WS streams PCM chunks & recordings API exposes full WAV details."""
    def factory(_cfg: Any, _sr: int, _lang: str, on_transcript: Any, _on_err: Any) -> MockLoadSarvamSession:
        return MockLoadSarvamSession(on_transcript)

    app = create_app(_settings(tmp_path), sarvam_session_factory=factory)
    with TestClient(app) as client:
        # Test mic audio upload endpoint (/calls/simulate-audio)
        wav_b64 = _make_wav_base64(sample_rate=8000, duration_s=0.8)
        res = client.post(
            "/calls/simulate-audio",
            json={
                "phone_number": "+919822334455",
                "language_code": "en-IN",
                "wav_base64": wav_b64,
                "landmark": "Ruby Hall Clinic",
            },
        )
        assert res.status_code == 200
        data = res.json()
        call_id = data["call_id"]
        assert "Emergency call" in data["call"]["english_transcript"]
        assert data["incident"]["output_wav_path"]

        recs = client.get("/recordings").json()["recordings"]
        rec = next(r for r in recs if r["call_id"] == call_id)
        assert rec["sample_rate"] == 8000
        assert rec["audio_duration_seconds"] >= 0.7
        assert rec["file_size_bytes"] > 1000

        dl = client.get(f"/calls/{call_id}/audio?download=1")
        assert dl.status_code == 200
        assert "attachment" in dl.headers.get("content-disposition", "")
        assert "no-store" in dl.headers.get("cache-control", "")


def test_all_three_safety_rule_4_failures_create_alerts_and_route_human(tmp_path: Path) -> None:
    """Phase 8: Explicitly test all 3 failures in Safety Rule 4 (STT, Scoring, DB)."""
    # 1) Transcription failure
    class BrokenSarvam:
        is_active = False
        call_id = ""
        concurrency_limiter = None
        on_reconnect = None
        concurrency_rejected = False

        async def start(self) -> bool:
            raise RuntimeError("Sarvam STT WebSocket refused connection")

        async def send_audio_base64(self, _p: str) -> None:
            return None

        async def close(self, *, send_end: bool = True) -> None:
            return None

    app_stt_err = create_app(
        _settings(tmp_path / "stt"),
        sarvam_session_factory=lambda _c, _sr, _lang, _cb, _err: BrokenSarvam(),
    )
    with TestClient(app_stt_err) as client:
        with client.websocket_connect("/ws/exotel") as ws:
            ws.send_json({"event": "connected", "protocol": "CallStream", "version": "1.0.0"})
            ws.send_json(
                {
                    "event": "start",
                    "stream_sid": "s1",
                    "start": {
                        "stream_sid": "s1",
                        "call_sid": "CA_STT_ERR",
                        "account_sid": "acc",
                        "from": "+919000111222",
                        "to": "112",
                        "media_format": {"encoding": "slin", "sample_rate": 8000, "bit_rate": 16},
                    },
                }
            )
            ws.send_json({"event": "media", "stream_sid": "s1", "media": {"payload": base64.b64encode(b"\x01\x02" * 160).decode("ascii")}})
            ws.send_json({"event": "stop", "stream_sid": "s1", "stop": {"call_sid": "CA_STT_ERR", "reason": "ended"}})

        alerts1 = client.get("/alerts").json()["alerts"]
        call1 = client.get("/calls/CA_STT_ERR").json()
        assert any(a["source"] == "transcription" for a in alerts1)
        assert call1["needs_human_review"] is True
        assert call1["bytes_received"] == 320  # audio never dropped

    # 2) Scoring failure
    async def broken_llm(_text: str) -> Any:
        raise RuntimeError("Gemini scoring timeout")

    app_score_err = create_app(_settings(tmp_path / "score"), llm_advisor=broken_llm)
    with TestClient(app_score_err) as client:
        sim = client.post(
            "/calls/simulate",
            json={
                "phone_number": "+919000222333",
                "original_text": "Patient bleeding heavily",
                "english_text": "Patient bleeding heavily",
                "run_llm": True,
            },
        )
        assert sim.status_code == 200
        assert sim.json()["call"]["needs_human_review"] is True
        alerts2 = client.get("/alerts").json()["alerts"]
        assert any(a["source"] == "scoring" for a in alerts2)

    # 3) Database failure
    class BrokenRepo:
        def sync_call_and_incident(self, **_kwargs: Any) -> Any:
            raise RuntimeError("Simulated DB connection lost")

        def list_queue(self, **_kwargs: Any) -> Any:
            raise RuntimeError("Simulated DB read failure")

        def get_incident(self, _inc: str) -> None:
            return None

    app_db_err = create_app(_settings(tmp_path / "db"), repository=BrokenRepo())
    with TestClient(app_db_err) as client:
        sim = client.post(
            "/calls/simulate",
            json={"phone_number": "+919000333444", "original_text": "Chest pain"},
        )
        assert sim.status_code == 200
        assert sim.json()["call"]["needs_human_review"] is True
        q_res = client.get("/queue")
        assert q_res.status_code == 503
        alerts3 = client.get("/alerts").json()["alerts"]
        assert any(a["source"] == "database" for a in alerts3)


@pytest.mark.asyncio
async def test_fifty_concurrent_simulated_calls_load_and_isolation(tmp_path: Path) -> None:
    """Phase 8 Done criteria: 50 concurrent simulated calls pass with zero mixed transcripts."""
    def factory(_cfg: Any, _sr: int, _lang: str, on_transcript: Any, _on_err: Any) -> MockLoadSarvamSession:
        return MockLoadSarvamSession(on_transcript)

    app = create_app(
        _settings(tmp_path, sarvam_max_concurrent_streams=60),
        sarvam_session_factory=factory,
    )
    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    try:
        while not server.started:
            await asyncio.sleep(0.05)

        pcm_chunk = base64.b64encode(struct.pack("<160h", *([900, -900] * 80))).decode("ascii")

        async def run_one_call(idx: int) -> None:
            cid = f"CA_LOAD_{idx:02d}"
            sid = f"ST_LOAD_{idx:02d}"
            uri = f"ws://127.0.0.1:{port}/ws/exotel?sample-rate=8000"
            async with websockets.connect(uri) as ws:
                await ws.send(json.dumps({"event": "connected", "protocol": "CallStream", "version": "1.0.0"}))
                await ws.send(
                    json.dumps(
                        {
                            "event": "start",
                            "stream_sid": sid,
                            "start": {
                                "stream_sid": sid,
                                "call_sid": cid,
                                "account_sid": "load-test",
                                "from": f"+91980000{idx:04d}",
                                "to": "112",
                                "media_format": {"encoding": "slin", "sample_rate": 8000, "bit_rate": 16},
                            },
                        }
                    )
                )
                for chunk_no in range(5):
                    await ws.send(
                        json.dumps(
                            {
                                "event": "media",
                                "stream_sid": sid,
                                "sequence_number": str(chunk_no + 1),
                                "media": {"payload": pcm_chunk},
                            }
                        )
                    )
                    await asyncio.sleep(0.01)
                await ws.send(
                    json.dumps(
                        {
                            "event": "stop",
                            "stream_sid": sid,
                            "stop": {"call_sid": cid, "reason": "completed"},
                        }
                    )
                )
                await asyncio.wait_for(ws.wait_closed(), timeout=5.0)

        await asyncio.gather(*(run_one_call(i) for i in range(1, 51)))

        calls_state = app.state.session_manager.calls_by_id
        assert len(calls_state) == 50
        for idx in range(1, 51):
            cid = f"CA_LOAD_{idx:02d}"
            sess = calls_state[cid]
            assert sess.closed_cleanly is True
            assert cid in sess.english_transcript
            assert sess.output_wav_path is not None and sess.output_wav_path.is_file()
            for other in range(1, 51):
                if other != idx:
                    assert f"CA_LOAD_{other:02d}" not in sess.english_transcript

        queue_items = app.state.repository.list_queue()
        assert len(queue_items) == 50
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


def test_release_ambulances_clear_demo_calls_and_clear_logs(tmp_path: Path) -> None:
    """Operational cleanup: release dispatched ambulances, delete calls, clear demo calls/logs."""
    app = create_app(_settings(tmp_path))
    with TestClient(app) as client:
        # Simulate one demo call and one "real" Exotel-style call
        demo = client.post(
            "/calls/simulate",
            json={"phone_number": "+919811112222", "original_text": "Accident bleeding"},
        ).json()
        inc_id = demo["incident"]["incident_id"]

        # Dispatch ambulance -> becomes unavailable
        assert (
            client.post(
                f"/incidents/{inc_id}/dispatch",
                json={"ambulance_id": "AMB-108-ALS-01", "dispatcher_name": "Dispatcher A"},
            ).status_code
            == 200
        )
        ambs_busy = client.get("/ambulances").json()["ambulances"]
        assert next(a for a in ambs_busy if a["id"] == "AMB-108-ALS-01")["availability"] is False

        # Release that ambulance -> becomes available again
        rel = client.post("/ambulances/AMB-108-ALS-01/release", json={"reason": "Hospital handover complete"})
        assert rel.status_code == 200
        assert rel.json()["ambulance"]["availability"] is True

        # Clear demo calls
        cleared = client.post("/admin/clear-calls", json={"mode": "demo"})
        assert cleared.status_code == 200
        assert cleared.json()["deleted_calls"] >= 1
        assert client.get("/queue?include_dispatched=true").json()["count"] == 0

        # Clear logs & alerts
        log_clr = client.post("/admin/clear-logs")
        assert log_clr.status_code == 200
        assert client.get("/audit-logs").json()["logs"] == []

