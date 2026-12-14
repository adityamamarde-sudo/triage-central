"""Phase 10 tests: AI voice callback (Exotel outbound flow, Voicebot WS, Sarvam TTS/STT, DTMF & retries)."""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
import time

from fastapi.testclient import TestClient
import httpx
import pytest
from starlette.websockets import WebSocketDisconnect

from app.callback_service import (
    build_callback_script,
    default_exotel_call_details_fetcher,
    default_exotel_callback_dialer,
    parse_exotel_users_response,
    synthesize_sarvam_tts_pcm,
)
from app.config import Settings
from app.exotel_protocol import encode_pcm_chunk
from app.greeting import EXOTEL_ALIGNMENT_BYTES, EXOTEL_MIN_OUTBOUND_CHUNK, generate_chime_pcm
from app.main import create_app
from app.sarvam_client import TranscriptUpdate


def _phase10_settings(tmp_path: Path, **overrides) -> Settings:
    defaults = {
        "sqlite_db_path": tmp_path / "phase10.db",
        "audio_output_dir": tmp_path / "audio",
        "sarvam_api_key": "",
        "sarvam_enable_live_stt": False,
        "gemini_enable_llm_scoring": False,
        "enforce_access_control": False,
        "followup_auto_enabled": False,
        "voice_callback_max_retries": 2,
    }
    defaults.update(overrides)
    return Settings(**defaults)


def test_exotel_outbound_call_details_and_sarvam_tts_non_diagnostic_script(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Verify Exotel Calls/connect & Call Details requests, plus Sarvam TTS & fixed script."""
    script_en = build_callback_script(
        {"medical_level": 3, "status": "TRIAGED", "eta_range": "20 to 30 minutes"},
        purpose="confirmation",
        language_code="en-IN",
        free_ambulances=2,
    )
    assert "TRIAGED" in script_en
    assert "20 to 30 minutes" in script_en
    assert "Press 1" in script_en and "press 2" in script_en and "press 0" in script_en
    assert "diagnosis" not in script_en.lower() and "prescri" not in script_en.lower()

    script_hi = build_callback_script(
        {"medical_level": 2, "status": "DISPATCHED", "eta_range": "10 to 15 minutes"},
        purpose="confirmation",
        language_code="hi-IN",
        free_ambulances=1,
    )
    assert "DISPATCHED" in script_hi and "10 to 15 minutes" in script_hi

    http_calls: list[dict] = []

    class _FakeResp:
        def __init__(self, body: dict):
            self._body = body
            self.status_code = 200
            self.text = json.dumps(body)
            self.content = self.text.encode("utf-8")

        def raise_for_status(self):
            return None

        def json(self):
            return self._body

    class _FakeAsyncClient:
        def __init__(self, timeout=10.0):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, auth=None, data=None, json=None, headers=None):
            http_calls.append({"method": "POST", "url": url, "auth": auth, "data": data, "json": json, "headers": headers})
            if "Calls/connect" in url:
                return _FakeResp({"Call": {"Sid": "CA-OUT-1001", "Status": "in-progress"}})
            if "text-to-speech" in url:
                # Minimal base64 raw bytes (non-RIFF fallback handled cleanly)
                fake_b64 = base64.b64encode(generate_chime_pcm(8000)).decode("ascii")
                return _FakeResp({"audios": [fake_b64]})
            return _FakeResp({})

        async def get(self, url, auth=None):
            http_calls.append({"method": "GET", "url": url, "auth": auth})
            return _FakeResp({"Call": {"Sid": "CA-OUT-1001", "Status": "no-answer", "Duration": 0}})

    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)

    cfg = _phase10_settings(
        tmp_path,
        exotel_account_sid="triagecentral1",
        exotel_api_key="k1",
        exotel_api_token="t1",
        exotel_subdomain="api.in.exotel.com",
        exotel_caller_id="02048565903",
        exotel_flow_id="1421125",
        public_base_url="https://tc.ngrok-free.dev",
        sarvam_api_key="sk_test_tts",
    )

    dial_res = asyncio.run(
        default_exotel_callback_dialer(cfg, {"id": "CB-123", "phone_number": "+919822011223"})
    )
    assert dial_res.ok is True
    assert dial_res.exotel_call_sid == "CA-OUT-1001"
    dial_req = http_calls[0]
    assert dial_req["url"] == "https://api.in.exotel.com/v1/Accounts/triagecentral1/Calls/connect.json"
    pairs = dict(dial_req["data"])
    assert pairs["From"] == "+919822011223"
    assert pairs["CallerId"] == "02048565903"
    assert pairs["Url"] == "https://my.exotel.com/triagecentral1/exoml/start_voice/1421125"
    assert pairs["CustomField"] == "callback_id=CB-123"
    assert pairs["StatusCallback"] == "https://tc.ngrok-free.dev/voice-callbacks/status-callback"

    details = asyncio.run(default_exotel_call_details_fetcher(cfg, "CA-OUT-1001"))
    assert details["Status"] == "no-answer"

    pcm, mode = asyncio.run(synthesize_sarvam_tts_pcm(cfg, script_hi, "hi-IN"))
    assert mode == "sarvam_tts" and len(pcm) > 0
    tts_req = [c for c in http_calls if "text-to-speech" in c["url"]][0]
    assert tts_req["json"]["target_language_code"] == "hi-IN"
    assert tts_req["json"]["speech_sample_rate"] == 8000


def _consume_media_until_mark(ws, target_mark: str | None = None) -> list[dict]:
    frames = []
    for _ in range(40):
        msg = ws.receive_json()
        frames.append(msg)
        if msg.get("event") == "mark":
            if target_mark is None or msg.get("mark", {}).get("name") == target_mark:
                break
    return frames


def test_dtmf_all_keypresses_wrong_key_and_silence_rules(tmp_path: Path) -> None:
    """Done when: tests cover keypresses 1, 2 (human confirm), 0 (transfer), wrong key, and silence."""
    app = create_app(_phase10_settings(tmp_path))
    with TestClient(app) as client:
        # 1) Level 3 call -> press 1 confirms ambulance; also wrong key 9 never cancels
        inc1 = client.post(
            "/calls/simulate",
            json={"phone_number": "+919800001111", "english_text": "High fever and fracture pain"},
        ).json()["incident"]
        cb1 = client.post(
            f"/incidents/{inc1['incident_id']}/voice-callback",
            json={"purpose": "confirmation"},
        ).json()["callback"]

        with client.websocket_connect(f"/ws/exotel/callback?sample-rate=8000&callback_id={cb1['id']}") as ws:
            ws.send_json({"event": "connected", "protocol": "CallStream", "version": "1.0.0"})
            ws.send_json(
                {
                    "event": "start",
                    "sequence_number": "1",
                    "stream_sid": "MZ_CB_1",
                    "start": {"stream_sid": "MZ_CB_1", "call_sid": "CA_CB_1", "custom_parameters": {"callback_id": cb1["id"]}},
                }
            )
            prompt_frames = _consume_media_until_mark(ws, "callback_prompt_done")
            media_frames = [f for f in prompt_frames if f.get("event") == "media"]
            assert len(media_frames) >= 1
            for mf in media_frames:
                pcm_len = len(base64.b64decode(mf["media"]["payload"]))
                assert pcm_len >= EXOTEL_MIN_OUTBOUND_CHUNK
                assert pcm_len % EXOTEL_ALIGNMENT_BYTES == 0

            # Wrong key 9 -> must NOT cancel, alerts dispatcher, prompts retry
            ws.send_json({"event": "dtmf", "stream_sid": "MZ_CB_1", "dtmf": {"digit": "9"}})
            _consume_media_until_mark(ws, "wrong_key")
            inc_mid = client.get(f"/incidents/{inc1['incident_id']}").json()
            assert inc_mid["status"] != "CANCELLED"
            assert inc_mid["confirmation_state"] == "PENDING"
            assert any("Wrong DTMF key" in a["detail"] for a in client.get("/alerts").json()["alerts"])

            # Press 1 -> confirms ambulance
            ws.send_json({"event": "dtmf", "stream_sid": "MZ_CB_1", "dtmf": {"digit": "1"}})
            ws.send_json({"event": "stop", "sequence_number": "2", "stream_sid": "MZ_CB_1", "stop": {"call_sid": "CA_CB_1"}})

        inc_after_1 = client.get(f"/incidents/{inc1['incident_id']}").json()
        assert inc_after_1["confirmation_state"] == "CONFIRMED_BY_CALLER"

        # 2) Level 2 call -> press 2 ("own transport") MUST require human confirmation before cancel
        inc2 = client.post(
            "/calls/simulate",
            json={"phone_number": "+919800002222", "english_text": "Severe chest pain"},
        ).json()["incident"]
        cb2 = client.post(
            f"/incidents/{inc2['incident_id']}/voice-callback",
            json={"purpose": "confirmation"},
        ).json()["callback"]

        with client.websocket_connect(f"/ws/exotel/callback?callback_id={cb2['id']}") as ws:
            ws.send_json({"event": "connected", "protocol": "CallStream", "version": "1.0.0"})
            ws.send_json({"event": "start", "sequence_number": "1", "stream_sid": "MZ_CB_2", "start": {"stream_sid": "MZ_CB_2", "call_sid": "CA_CB_2"}})
            _consume_media_until_mark(ws, "callback_prompt_done")
            ws.send_json({"event": "dtmf", "stream_sid": "MZ_CB_2", "dtmf": {"digit": "2"}})
            ws.send_json({"event": "stop", "sequence_number": "2", "stream_sid": "MZ_CB_2", "stop": {"call_sid": "CA_CB_2"}})

        inc2_after = client.get(f"/incidents/{inc2['incident_id']}").json()
        assert inc2_after["confirmation_state"] == "CANCEL_REQUESTED_HUMAN_CONFIRM"

        # 3) Press 0 -> immediate human transfer & clear event
        cb0 = client.post(f"/incidents/{inc2['incident_id']}/voice-callback", json={"purpose": "confirmation"}).json()["callback"]
        with client.websocket_connect(f"/ws/exotel/callback?callback_id={cb0['id']}") as ws:
            ws.send_json({"event": "connected", "protocol": "CallStream", "version": "1.0.0"})
            ws.send_json({"event": "start", "sequence_number": "1", "stream_sid": "MZ_CB_0", "start": {"stream_sid": "MZ_CB_0", "call_sid": "CA_CB_0"}})
            _consume_media_until_mark(ws, "callback_prompt_done")
            ws.send_json({"event": "dtmf", "stream_sid": "MZ_CB_0", "dtmf": {"digit": "0"}})
            evts = []
            for _ in range(25):
                try:
                    msg = ws.receive_json()
                    evts.append(msg)
                    if msg.get("event") == "clear":
                        break
                except WebSocketDisconnect:
                    break
            assert any(e.get("event") == "clear" for e in evts)

        cb0_row = [c for c in client.get(f"/voice-callbacks?incident_id={inc2['incident_id']}").json()["callbacks"] if c["id"] == cb0["id"]][0]
        assert cb0_row["status"] == "TRANSFERRED_TO_HUMAN"
        assert cb0_row["outcome"] == "TRANSFERRED_HUMAN"

        # 4) Silence -> never cancels, marks SILENCE_RETRY, alerts dispatcher
        cb_sil = client.post(f"/incidents/{inc1['incident_id']}/voice-callback", json={"purpose": "confirmation"}).json()["callback"]
        with client.websocket_connect(f"/ws/exotel/callback?callback_id={cb_sil['id']}") as ws:
            ws.send_json({"event": "connected", "protocol": "CallStream", "version": "1.0.0"})
            ws.send_json({"event": "start", "sequence_number": "1", "stream_sid": "MZ_SIL", "start": {"stream_sid": "MZ_SIL", "call_sid": "CA_SIL"}})
            _consume_media_until_mark(ws, "callback_prompt_done")
            ws.send_json({"event": "stop", "sequence_number": "2", "stream_sid": "MZ_SIL", "stop": {"call_sid": "CA_SIL"}})

        cb_sil_row = [c for c in client.get(f"/voice-callbacks?incident_id={inc1['incident_id']}").json()["callbacks"] if c["id"] == cb_sil["id"]][0]
        assert cb_sil_row["outcome"] == "SILENCE_RETRY"
        assert any("silent" in a["detail"].lower() for a in client.get("/alerts").json()["alerts"])


def test_worsening_symptom_and_twice_unclear_speech_transfer_to_human(tmp_path: Path) -> None:
    """Speech: worsening symptom OR 2 unclear turns transfers to human immediately & alerts."""
    scripted_utterances = ["uhhh mumble noise", "garbled static", "He stopped breathing and collapsed unconscious"]
    idx = {"i": 0}

    class _FakeSarvamSession:
        def __init__(self, on_transcript):
            self.on_transcript = on_transcript
            self.concurrency_limiter = None
            self.on_reconnect = None
            self.call_id = ""
            self.is_active = True
            self._frames = 0

        async def start(self) -> bool:
            return True

        async def send_audio_base64(self, _payload: str) -> None:
            self._frames += 1
            if self._frames in (1, 2):
                pos = idx["i"]
                idx["i"] += 1
                text = scripted_utterances[min(pos, len(scripted_utterances) - 1)]
                self.on_transcript(
                    TranscriptUpdate(
                        event_type="transcript.final",
                        is_final=True,
                        original_text=text,
                        english_text=text,
                        language_code="en-IN",
                        language_confidence=0.92,
                    )
                )

        async def close(self, send_end: bool = True) -> None:
            self.is_active = False

    def _factory(_settings, _rate, _lang, on_transcript, _on_error):
        return _FakeSarvamSession(on_transcript)

    app = create_app(
        _phase10_settings(tmp_path, sarvam_enable_live_stt=True),
        sarvam_session_factory=_factory,
    )
    chunk_b64 = encode_pcm_chunk(b"\x01\x00" * 160)

    with TestClient(app) as client:
        # Case A: Twice unclear speech -> transfers to human
        inc = client.post(
            "/calls/simulate",
            json={"phone_number": "+919800003333", "english_text": "Suspected ankle fracture"},
        ).json()["incident"]
        cb_u = client.post(f"/incidents/{inc['incident_id']}/voice-callback", json={"purpose": "confirmation"}).json()["callback"]

        with client.websocket_connect(f"/ws/exotel/callback?callback_id={cb_u['id']}") as ws:
            ws.send_json({"event": "connected", "protocol": "CallStream", "version": "1.0.0"})
            ws.send_json({"event": "start", "sequence_number": "1", "stream_sid": "MZ_U1", "start": {"stream_sid": "MZ_U1", "call_sid": "CA_U1"}})
            _consume_media_until_mark(ws, "callback_prompt_done")
            ws.send_json({"event": "media", "stream_sid": "MZ_U1", "media": {"payload": chunk_b64}})
            _consume_media_until_mark(ws, "unclear_retry")
            ws.send_json({"event": "media", "stream_sid": "MZ_U1", "media": {"payload": chunk_b64}})
            evts = []
            for _ in range(25):
                try:
                    msg = ws.receive_json()
                    evts.append(msg)
                    if msg.get("event") == "clear":
                        break
                except WebSocketDisconnect:
                    break
            assert any(e.get("event") == "clear" for e in evts)

        cb_u_row = [c for c in client.get(f"/voice-callbacks?incident_id={inc['incident_id']}").json()["callbacks"] if c["id"] == cb_u["id"]][0]
        assert cb_u_row["unclear_count"] == 2
        assert cb_u_row["outcome"] == "UNCLEAR_TWICE_HUMAN_TRANSFER"
        assert cb_u_row["transfer_requested"] is True

        # Case B: Worsening symptom -> escalates score, alerts, transfers immediately
        cb_w = client.post(f"/incidents/{inc['incident_id']}/voice-callback", json={"purpose": "waiting_update"}).json()["callback"]
        with client.websocket_connect(f"/ws/exotel/callback?callback_id={cb_w['id']}") as ws:
            ws.send_json({"event": "connected", "protocol": "CallStream", "version": "1.0.0"})
            ws.send_json({"event": "start", "sequence_number": "1", "stream_sid": "MZ_W1", "start": {"stream_sid": "MZ_W1", "call_sid": "CA_W1"}})
            _consume_media_until_mark(ws, "callback_prompt_done")
            ws.send_json({"event": "media", "stream_sid": "MZ_W1", "media": {"payload": chunk_b64}})
            evts = []
            for _ in range(25):
                try:
                    msg = ws.receive_json()
                    evts.append(msg)
                    if msg.get("event") == "clear":
                        break
                except WebSocketDisconnect:
                    break
            assert any(e.get("event") == "clear" for e in evts)

        cb_w_row = [c for c in client.get(f"/voice-callbacks?incident_id={inc['incident_id']}").json()["callbacks"] if c["id"] == cb_w["id"]][0]
        assert cb_w_row["worsening_reported"] is True
        assert cb_w_row["outcome"] == "WORSENING_SYMPTOM_TRANSFER"
        inc_escalated = client.get(f"/incidents/{inc['incident_id']}").json()
        assert inc_escalated["medical_score"] >= 85
        assert inc_escalated["medical_level"] <= 2


def test_no_answer_status_callback_retries_and_arrival_followup_voicebot(tmp_path: Path) -> None:
    """Verify StatusCallback no-answer auto-retry + dispatcher alert + arrival follow-up DTMF 1 & 2."""
    dial_attempts = {"n": 0}

    async def _mock_dialer(cb_row: dict) -> object:
        from app.callback_service import CallbackDialResult

        dial_attempts["n"] += 1
        return CallbackDialResult(
            ok=True,
            exotel_call_sid=f"CA-RETRY-{dial_attempts['n']}",
            status="RINGING",
            mode="mock_exotel",
        )

    async def _mock_details(sid: str):
        return {"Sid": sid, "Status": "no-answer", "Duration": 0}

    app = create_app(
        _phase10_settings(tmp_path, voice_callback_max_retries=2),
        callback_dialer=_mock_dialer,
        call_details_fetcher=_mock_details,
    )
    with TestClient(app) as client:
        inc = client.post(
            "/calls/simulate",
            json={"phone_number": "+919800004444", "english_text": "Road accident"},
        ).json()["incident"]

        # 1. Start arrival follow-up call -> Exotel reports no-answer -> triggers retry #2 + alert
        cb = client.post(
            f"/incidents/{inc['incident_id']}/voice-callback",
            json={"purpose": "arrival_followup"},
        ).json()["callback"]
        assert cb["attempt_count"] == 1
        assert cb["exotel_call_sid"] == "CA-RETRY-1"

        scb = client.post(
            "/voice-callbacks/status-callback",
            data={"CallSid": "CA-RETRY-1", "Status": "no-answer", "CustomField": f"callback_id={cb['id']}"},
        )
        assert scb.status_code == 200
        cb_retried = scb.json()["callback"]
        assert cb_retried["attempt_count"] == 2
        assert cb_retried["exotel_call_sid"] == "CA-RETRY-2"
        assert any("unanswered/failed" in a["detail"] for a in client.get("/alerts").json()["alerts"])

        # 2. On retry, caller answers and presses 2 (needs more help)
        with client.websocket_connect(f"/ws/exotel/callback?callback_id={cb['id']}") as ws:
            ws.send_json({"event": "connected", "protocol": "CallStream", "version": "1.0.0"})
            ws.send_json({"event": "start", "sequence_number": "1", "stream_sid": "MZ_ARR", "start": {"stream_sid": "MZ_ARR", "call_sid": "CA-RETRY-2"}})
            _consume_media_until_mark(ws, "callback_prompt_done")
            ws.send_json({"event": "dtmf", "stream_sid": "MZ_ARR", "dtmf": {"digit": "2"}})

        cb_done = client.get(f"/voice-callbacks?incident_id={inc['incident_id']}").json()["callbacks"][0]
        assert cb_done["outcome"] == "NEEDS_MORE_HELP"
        assert cb_done["ambulance_arrived"] is False
        assert cb_done["more_help_needed"] is True
        assert cb_done["transfer_requested"] is True


def test_bilingual_callback_plays_caller_language_then_english_same_call(tmp_path: Path) -> None:
    """AI callback speaks caller's language first (e.g. Marathi/Hindi), then English instructions."""
    tts_calls: list[tuple[str, str]] = []

    async def _recording_tts(text: str, lang: str) -> tuple[bytes, str]:
        tts_calls.append((lang, text))
        return generate_chime_pcm(8000), "mock_tts"

    app = create_app(_phase10_settings(tmp_path), tts_synthesizer=_recording_tts)
    with TestClient(app) as client:
        # 1. Marathi caller -> speaks mr-IN first, then en-IN in same call
        inc_mr = client.post(
            "/calls/simulate",
            json={
                "phone_number": "+919800005555",
                "language_code": "mr-IN",
                "original_text": "माझा भाऊ बेशुद्ध पडला आहे",
                "english_text": "My brother collapsed unconscious",
            },
        ).json()["incident"]
        cb_mr = client.post(
            f"/incidents/{inc_mr['incident_id']}/voice-callback",
            json={"purpose": "confirmation", "language_code": "mr-IN"},
        ).json()["callback"]

        tts_calls.clear()
        with client.websocket_connect(f"/ws/exotel/callback?callback_id={cb_mr['id']}") as ws:
            ws.send_json({"event": "connected", "protocol": "CallStream", "version": "1.0.0"})
            ws.send_json({"event": "start", "sequence_number": "1", "stream_sid": "MZ_MR", "start": {"stream_sid": "MZ_MR", "call_sid": "CA_MR"}})
            _consume_media_until_mark(ws, "callback_prompt_done")
            ws.send_json({"event": "dtmf", "stream_sid": "MZ_MR", "dtmf": {"digit": "1"}})
            dtmf_ack_frames = _consume_media_until_mark(ws, "confirmed_1")
            assert dtmf_ack_frames[0]["event"] == "clear"

        assert len(tts_calls) == 4
        assert tts_calls[0][0] == "mr-IN"
        assert "ट्रायएज" in tts_calls[0][1]
        assert tts_calls[1][0] == "en-IN"
        assert "Press 0" in tts_calls[1][1] or "press 0" in tts_calls[1][1].lower()
        assert tts_calls[2][0] == "mr-IN"
        assert tts_calls[3][0] == "en-IN"
        assert "Confirmed" in tts_calls[3][1]

        # 2. Hindi caller -> speaks hi-IN first, then en-IN in same call
        cb_hi = client.post(
            f"/incidents/{inc_mr['incident_id']}/voice-callback",
            json={"purpose": "waiting_update", "language_code": "hi-IN"},
        ).json()["callback"]
        tts_calls.clear()
        with client.websocket_connect(f"/ws/exotel/callback?callback_id={cb_hi['id']}") as ws:
            ws.send_json({"event": "connected", "protocol": "CallStream", "version": "1.0.0"})
            ws.send_json({"event": "start", "sequence_number": "1", "stream_sid": "MZ_HI", "start": {"stream_sid": "MZ_HI", "call_sid": "CA_HI"}})
            _consume_media_until_mark(ws, "callback_prompt_done")
            ws.send_json({"event": "dtmf", "stream_sid": "MZ_HI", "dtmf": {"digit": "1"}})
            _consume_media_until_mark(ws, "confirmed_1")

        assert len(tts_calls) == 4
        assert tts_calls[0][0] == "hi-IN"
        assert "ट्राइएज" in tts_calls[0][1]
        assert tts_calls[1][0] == "en-IN"
        assert tts_calls[2][0] == "hi-IN"
        assert tts_calls[3][0] == "en-IN"


def test_laptop_human_transfer_popup_and_two_way_audio_bridge(tmp_path: Path) -> None:
    """When human_transfer_mode=laptop, DTMF 0 shows popup and bridges 2-way laptop <-> phone audio."""
    app = create_app(_phase10_settings(tmp_path, human_transfer_mode="laptop"))
    caller_pcm = b"\x11\x22" * 160
    laptop_pcm = b"\x33\x44" * 1600  # 3200 bytes (200ms 8kHz)

    with TestClient(app) as client:
        with client.websocket_connect("/ws/exotel?sample-rate=8000") as exotel_ws:
            exotel_ws.send_json({"event": "connected", "protocol": "CallStream", "version": "1.0.0"})
            exotel_ws.send_json(
                {
                    "event": "start",
                    "sequence_number": "1",
                    "stream_sid": "MZ_LAPTOP_1",
                    "start": {
                        "stream_sid": "MZ_LAPTOP_1",
                        "call_sid": "CA_LAPTOP_1",
                        "from": "+919359107858",
                        "to": "+912048565903",
                    },
                }
            )
            # Caller presses 0 -> clears buffered TTS immediately, holds open & triggers laptop popup
            exotel_ws.send_json({"event": "dtmf", "stream_sid": "MZ_LAPTOP_1", "dtmf": {"digit": "0"}})
            hold_frames = _consume_media_until_mark(exotel_ws, "hold_done")
            assert hold_frames[0]["event"] == "clear"

            transfers = client.get("/human-transfers").json()["transfers"]
            assert len(transfers) == 1
            assert transfers[0]["call_id"] == "CA_LAPTOP_1"
            assert transfers[0]["phone_number"] == "+919359107858"
            assert transfers[0]["human_transfer_state"] == "REQUESTED"

            # Dispatcher picks up call on laptop -> clears any hold audio immediately
            with client.websocket_connect("/ws/dispatcher-bridge/CA_LAPTOP_1") as bridge_ws:
                conn_evt = bridge_ws.receive_json()
                assert conn_evt["event_type"] == "bridge.connected"
                assert conn_evt["call_id"] == "CA_LAPTOP_1"
                bridge_clear = exotel_ws.receive_json()
                assert bridge_clear["event"] == "clear"

                # 1. Phone -> Laptop speaker
                exotel_ws.send_json(
                    {
                        "event": "media",
                        "sequence_number": "2",
                        "stream_sid": "MZ_LAPTOP_1",
                        "media": {"chunk": 1, "payload": encode_pcm_chunk(caller_pcm)},
                    }
                )
                audio_to_laptop = bridge_ws.receive_json()
                assert audio_to_laptop["event_type"] == "audio.chunk"
                assert base64.b64decode(audio_to_laptop["pcm_b64"]) == caller_pcm

                # 2. Laptop mic -> Caller phone
                bridge_ws.send_json(
                    {
                        "event_type": "dispatcher.audio",
                        "pcm_b64": encode_pcm_chunk(laptop_pcm),
                    }
                )
                to_phone = exotel_ws.receive_json()
                assert to_phone["event"] == "media"
                assert base64.b64decode(to_phone["media"]["payload"]) == laptop_pcm

                # 3. Dispatcher hangs up -> closes Exotel stream cleanly
                bridge_ws.send_json({"event_type": "hangup"})

            final_evt = exotel_ws.receive_json()
            assert final_evt["event"] == "clear"


def test_active_employees_endpoint_and_pstn_employee_transfer(tmp_path: Path) -> None:
    """Verify active Exotel employees listing and transferring an active call to a chosen employee."""
    sample_ccm_payload = {
        "response": [
            {
                "code": 200,
                "status": "success",
                "data": {
                    "id": "u-active-1",
                    "first_name": "Aditya",
                    "last_name": "Mamarde",
                    "email": "aditya@example.com",
                    "role": "admin",
                    "devices": [
                        {
                            "id": 1,
                            "contact_uri": "+919359107858",
                            "available": True,
                            "verified": True,
                            "status": "free",
                        }
                    ],
                },
            },
            {
                "code": 200,
                "status": "success",
                "data": {
                    "id": "u-active-2",
                    "first_name": "Sandeep",
                    "last_name": "Sharma",
                    "email": "sandeep@example.com",
                    "role": "user",
                    "devices": [
                        {
                            "id": 2,
                            "contact_uri": "+918079059940",
                            "available": True,
                            "verified": True,
                            "status": "free",
                        }
                    ],
                },
            },
            {
                "code": 200,
                "status": "success",
                "data": {
                    "id": "u-inactive-3",
                    "first_name": "Gautam",
                    "last_name": "Agrawal",
                    "email": "gautam@example.com",
                    "role": "user",
                    "devices": [
                        {
                            "id": 3,
                            "contact_uri": "+919858967820",
                            "available": False,
                            "verified": False,
                            "status": "busy",
                        }
                    ],
                },
            },
        ]
    }

    parsed_all = parse_exotel_users_response(sample_ccm_payload)
    parsed_only_active = [u for u in parsed_all if u["active"]]
    assert len(parsed_all) == 3
    assert len(parsed_only_active) == 2
    assert [u["name"] for u in parsed_only_active] == ["Aditya Mamarde", "Sandeep Sharma"]

    async def _mock_users_fetcher():
        return parsed_all

    app = create_app(
        _phase10_settings(
            tmp_path,
            human_transfer_mode="laptop",
            human_agent_numbers="+919999999999",
        ),
        exotel_users_fetcher=_mock_users_fetcher,
    )

    with TestClient(app) as client:
        active_res = client.get("/employees/active")
        assert active_res.status_code == 200
        active_data = active_res.json()
        assert active_data["count"] == 2
        assert active_data["employees"][1]["phone_number"] == "+918079059940"

        all_res = client.get("/employees/active?include_inactive=true")
        assert all_res.status_code == 200
        assert all_res.json()["count"] == 3

        # Open a live Voicebot session then transfer it specifically to Sandeep (+918079059940)
        with client.websocket_connect("/ws/exotel/callback?incident_id=INC-EMP-1") as ws:
            ws.send_json({"event": "connected", "protocol": "CallStream", "version": "1.0.0"})
            ws.send_json(
                {
                    "event": "start",
                    "sequence_number": "1",
                    "stream_sid": "MZ_EMP_1",
                    "start": {
                        "stream_sid": "MZ_EMP_1",
                        "call_sid": "CA_EMP_1",
                        "from": "+919820012345",
                        "to": "+912048565903",
                    },
                }
            )
            tr = client.post(
                "/calls/CA_EMP_1/transfer",
                json={
                    "target": "+918079059940",
                    "employee_name": "Sandeep Sharma",
                    "mode": "pstn",
                    "reason": "Transferred to active employee Sandeep Sharma",
                },
            )
            assert tr.status_code == 200
            tr_json = tr.json()
            assert tr_json["transfer_target"] == "+918079059940"
            assert tr_json["status"] == "transfer_initiated"
            assert tr_json["employee_name"] == "Sandeep Sharma"

        # Exotel Connect applet queries /exotel/connect-params with CallSid=CA_EMP_1
        conn = client.get("/exotel/connect-params?CallSid=CA_EMP_1")
        assert conn.status_code == 200
        assert conn.json()["destination"]["numbers"] == ["+918079059940"]

        conn_txt = client.get("/exotel/connect-agent?CallSid=CA_EMP_1")
        assert conn_txt.status_code == 200
        assert conn_txt.text == "+918079059940"

        # Unmapped CallSid falls back to default HUMAN_AGENT_NUMBERS
        fallback_conn = client.get("/exotel/connect-params?CallSid=CA_OTHER")
        assert fallback_conn.status_code == 200
        assert fallback_conn.json()["destination"]["numbers"] == ["+919999999999"]


def test_caller_hangup_ends_laptop_bridge_and_rejects_stale_live_audio(tmp_path: Path) -> None:
    """When the caller cuts the phone call, laptop bridge closes cleanly and stale live audio WS refuses connection."""
    app = create_app(_phase10_settings(tmp_path, human_transfer_mode="laptop", exotel_enable_greeting=False))
    with TestClient(app) as client:
        with client.websocket_connect("/ws/dashboard") as dash_ws:
            _ = dash_ws.receive_json()  # dashboard.connected

            with client.websocket_connect("/ws/exotel") as exotel_ws:
                exotel_ws.send_json({"event": "connected", "protocol": "CallStream", "version": "1.0.0"})
                exotel_ws.send_json(
                    {
                        "event": "start",
                        "sequence_number": "1",
                        "stream_sid": "MZ_CUT_1",
                        "start": {
                            "stream_sid": "MZ_CUT_1",
                            "call_sid": "CA_CUT_1",
                            "from": "+919359107858",
                            "to": "+912048565903",
                        },
                    }
                )
                # Dispatcher clicks "Talk from Laptop" directly (no DTMF 0 needed)
                with client.websocket_connect("/ws/dispatcher-bridge/CA_CUT_1") as bridge_ws:
                    conn_evt = bridge_ws.receive_json()
                    assert conn_evt["event_type"] == "bridge.connected"

                    # Caller cuts call from phone -> Exotel sends stop
                    exotel_ws.send_json(
                        {
                            "event": "stop",
                            "sequence_number": "2",
                            "stream_sid": "MZ_CUT_1",
                            "stop": {"call_sid": "CA_CUT_1", "reason": "caller hung up"},
                        }
                    )
                    # Laptop bridge must close immediately rather than hanging open
                    with pytest.raises(WebSocketDisconnect):
                        bridge_ws.receive_json()

            # Dashboard receives both human_transfer.ended and call.ended
            seen_types = []
            for _ in range(10):
                evt = dash_ws.receive_json()
                seen_types.append(evt.get("event_type"))
                if "human_transfer.ended" in seen_types and "call.ended" in seen_types:
                    break
            assert "human_transfer.ended" in seen_types
            assert "call.ended" in seen_types

        # Opening /ws/calls/{call_id}/audio after call ended must refuse rather than hanging open
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/ws/calls/CA_CUT_1/audio") as stale_ws:
                stale_ws.receive_json()


@pytest.mark.asyncio
async def test_sarvam_partial_punctuation_deduplication(tmp_path: Path) -> None:
    """Repeated partial transcripts differing only in punctuation should not spam events."""
    from app.sarvam_client import SarvamLiveSession

    emitted: list[TranscriptUpdate] = []
    sess = SarvamLiveSession(_phase10_settings(tmp_path), on_transcript=lambda u: emitted.append(u))
    await sess._handle_transcript_event("transcript.partial", {"text": "accident", "language": "en-IN"})
    await sess._handle_transcript_event("transcript.partial", {"text": "accident,", "language": "en-IN"})
    await sess._handle_transcript_event("transcript.partial", {"text": "accident.", "language": "en-IN"})
    assert len(emitted) == 1
    assert emitted[0].original_text == "accident"


def test_rest_stt_fallback_finalizes_missing_transcript_on_hangup(tmp_path: Path) -> None:
    """If streaming STT only emits partials before hangup, REST STT fallback finalizes accurate text."""
    class _PartialOnlySarvam:
        def __init__(self, on_transcript):
            self.on_transcript = on_transcript
            self.concurrency_limiter = None
            self.on_reconnect = None
            self.call_id = ""
            self.is_active = True

        async def start(self) -> bool:
            return True

        async def send_audio_base64(self, _payload: str) -> None:
            self.on_transcript(
                TranscriptUpdate(
                    event_type="transcript.partial",
                    original_text="Hello, are you listening?",
                    english_text="Hello, are you listening?",
                    language_code="en-IN",
                    is_final=False,
                )
            )

        async def close(self, send_end: bool = True, drain_timeout: float = 3.5) -> None:
            self.is_active = False

    async def _mock_rest_transcriber(_cfg: Settings, wav_bytes: bytes) -> TranscriptUpdate:
        assert wav_bytes[:4] == b"RIFF"
        return TranscriptUpdate(
            event_type="transcript.final",
            original_text="इथे एक्सीडेंट झाला आहे, लवकर रुग्णवाहिका पाठवा.",
            english_text="There has been an accident here, please send an ambulance quickly.",
            language_code="mr-IN",
            is_final=True,
            language_confidence=0.95,
        )

    app = create_app(
        _phase10_settings(tmp_path, sarvam_enable_live_stt=True, exotel_enable_greeting=False),
        sarvam_session_factory=lambda _c, _sr, _l, on_t, _on_e: _PartialOnlySarvam(on_t),
        rest_stt_transcriber=_mock_rest_transcriber,
    )
    loud_pcm = (b"\x00\x10" * 1600)
    with TestClient(app) as client:
        with client.websocket_connect("/ws/exotel") as ws:
            ws.send_json({"event": "connected", "protocol": "CallStream", "version": "1.0.0"})
            ws.send_json(
                {
                    "event": "start",
                    "sequence_number": "1",
                    "stream_sid": "MZ_REST_1",
                    "start": {
                        "stream_sid": "MZ_REST_1",
                        "call_sid": "CA_REST_1",
                        "from": "+919359107858",
                        "to": "+912048565903",
                    },
                }
            )
            ws.send_json(
                {
                    "event": "media",
                    "stream_sid": "MZ_REST_1",
                    "media": {"chunk": 1, "payload": encode_pcm_chunk(loud_pcm)},
                }
            )
            ws.send_json(
                {
                    "event": "stop",
                    "sequence_number": "2",
                    "stream_sid": "MZ_REST_1",
                    "stop": {"call_sid": "CA_REST_1", "reason": "caller hung up"},
                }
            )

        summary = client.get("/calls/CA_REST_1").json()
        assert summary["detected_language"] == "mr-IN"
        assert "लवकर रुग्णवाहिका पाठवा" in summary["original_transcript"]
        assert "ambulance" in summary["english_transcript"].lower()
        assert summary["urgency_score"] >= 80




