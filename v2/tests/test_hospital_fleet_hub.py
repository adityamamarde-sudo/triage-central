"""Tests for the Hospital Details Hub: hospital location, ambulance registration, live tracking, monitor-to-driver call, forwarding employee directory, and Database Explorer."""

from __future__ import annotations

import base64
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def _hub_settings(tmp_path: Path) -> Settings:
    return Settings(
        audio_output_dir=tmp_path / "captured_audio",
        sqlite_db_path=tmp_path / "hub_test.db",
        database_url="",
        sarvam_api_key="",
        sarvam_enable_live_stt=False,
        exotel_enable_greeting=False,
        followup_auto_enabled=False,
        exotel_sms_mock=True,
        enforce_access_control=True,
        auth_secret="hospital-fleet-hub-secret",
        supervisor_username="superadmin",
        supervisor_password="super-secret-password",
    )


def _login(client: TestClient, username: str, password: str) -> dict[str, str]:
    resp = client.post("/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def test_hospital_location_ambulance_registration_live_gps_and_driver_call(tmp_path: Path) -> None:
    app = create_app(_hub_settings(tmp_path))
    with TestClient(app) as client:
        headers = _login(client, "superadmin", "super-secret-password")

        # 1. Update hospital details + physical address & map coordinates
        upd = client.put(
            "/hospitals/current",
            headers=headers,
            json={
                "name": "Deenanath Trauma Center",
                "city": "Pune",
                "address": "Erandwane, Karve Road, Pune 411004",
                "lat": 18.5089,
                "lon": 73.8331,
                "public_helpline_number": "+912066001122",
            },
        )
        assert upd.status_code == 200, upd.text
        hosp = upd.json()["hospital"]
        assert hosp["name"] == "Deenanath Trauma Center"
        assert hosp["address"] == "Erandwane, Karve Road, Pune 411004"
        assert hosp["lat"] == 18.5089
        assert hosp["lon"] == 73.8331

        # 2. Register ambulance with registration number + driver info + coordinates
        reg = client.post(
            "/ambulances",
            headers=headers,
            json={
                "ambulance_id": "AMB-108-TRAUMA-09",
                "unit_name": "Erandwane ICU 09",
                "vehicle_type": "Cardiac ALS",
                "registration_number": "MH-12-TC-1089",
                "driver_name": "Ramesh Pawar",
                "driver_phone": "+919822001089",
                "lat": 18.5095,
                "lon": 73.8340,
            },
        )
        assert reg.status_code == 200, reg.text
        amb = reg.json()["ambulance"]
        assert amb["id"] == "AMB-108-TRAUMA-09"
        assert amb["registration_number"] == "MH-12-TC-1089"
        assert amb["driver_name"] == "Ramesh Pawar"
        assert amb["driver_phone"] == "+919822001089"
        assert amb["tracking_token"]

        # Verify unit appears in GET /ambulances with full metadata
        fleet = client.get("/ambulances", headers=headers).json()["ambulances"]
        found = next(a for a in fleet if a["id"] == "AMB-108-TRAUMA-09")
        assert found["registration_number"] == "MH-12-TC-1089"
        assert found["tracking_token"] == amb["tracking_token"]

        # 3. Live GPS update by authenticated dispatcher
        gps_put = client.put(
            "/ambulances/AMB-108-TRAUMA-09/location",
            headers=headers,
            json={"lat": 18.5155, "lon": 73.8411},
        )
        assert gps_put.status_code == 200, gps_put.text
        assert gps_put.json()["ambulance"]["lat"] == 18.5155
        assert gps_put.json()["ambulance"]["lon"] == 73.8411

        # 4. Live GPS beacon page + ping by tracking token (driver's mobile browser)
        beacon_html = client.get(f"/track-ambulance/{amb['tracking_token']}")
        assert beacon_html.status_code == 200
        assert "MH-12-TC-1089" in beacon_html.text
        assert "Ramesh Pawar" in beacon_html.text

        beacon_post = client.post(
            f"/track-ambulance/{amb['tracking_token']}",
            json={"lat": 18.5222, "lon": 73.8505},
        )
        assert beacon_post.status_code == 200, beacon_post.text
        assert beacon_post.json()["ambulance"]["lat"] == 18.5222
        assert beacon_post.json()["ambulance"]["lon"] == 73.8505

        # 5. Call ambulance driver directly from the hospital monitor
        drv_call = client.post("/ambulances/AMB-108-TRAUMA-09/call-driver", headers=headers, json={})
        assert drv_call.status_code == 200, drv_call.text
        assert drv_call.json()["ambulance_id"] == "AMB-108-TRAUMA-09"
        assert drv_call.json()["driver_phone"] == "+919822001089"
        assert drv_call.json()["driver_name"] == "Ramesh Pawar"
        assert drv_call.json()["exotel_call_sid"]


def test_employee_directory_call_forwarding_database_explorer_and_isolation(tmp_path: Path) -> None:
    app = create_app(_hub_settings(tmp_path))
    with TestClient(app) as client:
        hosp_a_headers = _login(client, "superadmin", "super-secret-password")

        # Onboard isolated Hospital B
        b_resp = client.post(
            "/hospitals",
            headers=hosp_a_headers,
            json={
                "hospital_id": "HOSP-CITY-B",
                "name": "City Care Hospital",
                "city": "Mumbai",
                "address": "Dadar West, Mumbai",
                "lat": 19.0176,
                "lon": 72.8562,
                "phone_numbers": ["+912240001122"],
                "admin_username": "city_admin",
                "admin_password": "city-password-123",
            },
        )
        assert b_resp.status_code == 200, b_resp.text
        hosp_b_headers = _login(client, "city_admin", "city-password-123")

        # Add employees in Hospital A
        emp_a1 = client.post(
            "/hospitals/current/employees",
            headers=hosp_a_headers,
            json={
                "name": "Dr. Sneha Joshi",
                "phone_number": "+919822112233",
                "role_title": "Emergency CMO",
                "department": "Trauma",
            },
        )
        assert emp_a1.status_code == 200, emp_a1.text
        emp_a1_id = emp_a1.json()["employee"]["id"]

        emp_a2 = client.post(
            "/hospitals/current/employees",
            headers=hosp_a_headers,
            json={
                "name": "Nurse Kiran Mane",
                "phone_number": "+919822114455",
                "role_title": "Triage Nurse",
                "department": "ER Desk",
            },
        )
        assert emp_a2.status_code == 200, emp_a2.text
        emp_a2_id = emp_a2.json()["employee"]["id"]

        # Toggle Nurse Kiran offline & verify active employees endpoint respects it
        patch_resp = client.patch(
            f"/hospitals/current/employees/{emp_a2_id}",
            headers=hosp_a_headers,
            json={"active": False},
        )
        assert patch_resp.status_code == 200
        assert patch_resp.json()["employee"]["active"] is False

        active_a = client.get("/employees/active", headers=hosp_a_headers).json()
        active_phones = [e["phone_number"] for e in active_a["employees"] if e.get("active")]
        assert "+919822112233" in active_phones
        assert "+919822114455" not in active_phones

        # Forward an active incoming call in Hospital A to Dr. Sneha Joshi
        pcm_chunk = base64.b64encode(b"\x01\x00" * 160).decode("ascii")
        with client.websocket_connect("/ws/exotel") as ws:
            ws.send_json({"event": "connected"})
            ws.send_json(
                {
                    "event": "start",
                    "stream_sid": "stream-emp-fwd",
                    "start": {
                        "stream_sid": "stream-emp-fwd",
                        "call_sid": "call-emp-fwd-01",
                        "account_sid": "acct-a",
                        "from": "+919359107858",
                        "to": "112",
                        "media_format": {"encoding": "slin", "sample_rate": 8000, "bit_rate": 16},
                    },
                }
            )
            ws.send_json({"event": "media", "stream_sid": "stream-emp-fwd", "media": {"payload": pcm_chunk}})
            live = client.get("/calls/live", headers=hosp_a_headers).json()
            assert "call-emp-fwd-01" in [c["call_id"] for c in live["calls"]]

            fwd = client.post(
                "/calls/call-emp-fwd-01/transfer",
                headers=hosp_a_headers,
                json={"target": "+919822112233", "employee_name": "Dr. Sneha Joshi", "mode": "pstn"},
            )
            assert fwd.status_code == 200, fwd.text
            assert fwd.json()["transfer_target"] == "+919822112233"

        # Add Hospital B employee & verify cross-hospital isolation on employees + DB overview
        emp_b = client.post(
            "/hospitals/current/employees",
            headers=hosp_b_headers,
            json={
                "name": "Dr. Rajesh Nair",
                "phone_number": "+919820998877",
                "role_title": "ICU Head",
            },
        )
        assert emp_b.status_code == 200

        db_a = client.get("/hospitals/current/database-overview", headers=hosp_a_headers).json()
        db_b = client.get("/hospitals/current/database-overview", headers=hosp_b_headers).json()

        assert db_a["hospital_id"] == "HOSP-DEFAULT"
        assert db_b["hospital_id"] == "HOSP-CITY-B"
        assert db_b["hospital"]["address"] == "Dadar West, Mumbai"
        assert all(e["hospital_id"] == "HOSP-DEFAULT" for e in db_a["tables"]["employees"])
        assert all(e["hospital_id"] == "HOSP-CITY-B" for e in db_b["tables"]["employees"])
        assert "ambulances" in db_a["tables"]
        assert "incidents" in db_a["tables"]
        assert "patients" in db_a["tables"]
        assert "staff_users" in db_a["tables"]
        assert "audit_logs" in db_a["tables"]

        # Delete employee in Hospital A (and ensure Hospital B cannot delete Hospital A employee)
        cross_del = client.delete(f"/hospitals/current/employees/{emp_a1_id}", headers=hosp_b_headers)
        assert cross_del.status_code == 404

        own_del = client.delete(f"/hospitals/current/employees/{emp_a1_id}", headers=hosp_a_headers)
        assert own_del.status_code == 200


def test_exotel_callback_preserves_env_subdomain_and_retries_cluster_on_401(
    tmp_path: Path, monkeypatch
) -> None:
    """Ensure HOSP-DEFAULT never overrides EXOTEL_SUBDOMAIN with api.in.exotel.com, and 401 retries companion cluster."""
    import httpx
    from app.callback_service import default_exotel_callback_dialer

    captured_urls: list[str] = []

    class _FakeResp:
        def __init__(self, status_code: int, body: dict):
            self.status_code = status_code
            self._body = body
            self.content = b"x"
            self.text = str(body)

        def json(self):
            return self._body

    class _FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url: str, **kwargs):
            captured_urls.append(url)
            if "api.in.exotel.com" in url:
                return _FakeResp(401, {"RestException": {"Status": 401, "Message": "Unauthorized", "Code": 34010}})
            return _FakeResp(200, {"Call": {"Sid": "EXO-RETRY-OK-01"}})

    # 1. Verify HOSP-DEFAULT row doesn't have hardcoded api.in.exotel.com overriding env settings
    app = create_app(_hub_settings(tmp_path))
    with TestClient(app) as client:
        headers = _login(client, "superadmin", "super-secret-password")
        hosp = client.get("/hospitals/current", headers=headers).json()["hospital"]
        assert hosp["exotel_subdomain"] == ""

    # 2. Verify 401 on api.in.exotel.com automatically retries api.exotel.com and succeeds
    import asyncio
    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)
    cfg = Settings(
        audio_output_dir=tmp_path / "captured_audio",
        sqlite_db_path=tmp_path / "retry.db",
        exotel_account_sid="triagecentral1",
        exotel_api_key="key123",
        exotel_api_token="tok456",
        exotel_subdomain="api.in.exotel.com",
        exotel_caller_id="02048565903",
        exotel_flow_id="1421163",
    )
    res = asyncio.run(
        default_exotel_callback_dialer(
            cfg,
            {"id": "CB-RETRY-1", "phone_number": "+919359107858"},
        )
    )
    assert res.ok is True
    assert res.exotel_call_sid == "EXO-RETRY-OK-01"
    assert len(captured_urls) == 2
    assert "api.in.exotel.com" in captured_urls[0]
    assert "api.exotel.com" in captured_urls[1]


def test_ai_callback_prewarm_and_parallel_tts_starts_under_two_seconds(
    tmp_path: Path, monkeypatch
) -> None:
    """Verify TTS pre-warms at dial time and parallel synthesis avoids sequential multi-second delay."""
    import asyncio
    import time
    import httpx
    from app.callback_service import synthesize_bilingual_tts_pcm
    from app.greeting import generate_chime_pcm

    # 1. Parallel bilingual synthesis runs concurrently (takes ~0.25s instead of 0.50s)
    async def _slow_tts(text: str, lang: str):
        await asyncio.sleep(0.25)
        return generate_chime_pcm(8000), "slow_mock"

    t0 = time.perf_counter()
    pcm, mode = asyncio.run(
        synthesize_bilingual_tts_pcm(
            _slow_tts,
            text_native="नमस्ते",
            native_lang="hi-IN",
            text_english="Hello",
            sample_rate=8000,
        )
    )
    elapsed_parallel = time.perf_counter() - t0
    assert mode == "slow_mock+en"
    assert len(pcm) > 0
    assert elapsed_parallel < 0.42

    # 2. Live dial triggers pre-warm immediately so WS StartEvent streams audio right away
    tts_requests: list[str] = []

    class _FakeResp:
        def __init__(self, body: dict):
            self._body = body
            self.status_code = 200
            self.text = "ok"
            self.content = b"ok"

        def raise_for_status(self):
            return None

        def json(self):
            return self._body

    class _FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url: str, **kwargs):
            if "Calls/connect" in url:
                await asyncio.sleep(0.15)
                return _FakeResp({"Call": {"Sid": "CA-PREWARM-1", "Status": "in-progress"}})
            if "text-to-speech" in url:
                lang_code = (kwargs.get("json") or {}).get("target_language_code", "en-IN")
                tts_requests.append(lang_code)
                await asyncio.sleep(0.15)
                fake_b64 = base64.b64encode(generate_chime_pcm(8000)).decode("ascii")
                return _FakeResp({"audios": [fake_b64]})
            return _FakeResp({})

    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)

    cfg = Settings(
        audio_output_dir=tmp_path / "captured_audio",
        sqlite_db_path=tmp_path / "prewarm.db",
        database_url="",
        sarvam_api_key="sk_prewarm_live_key",
        sarvam_enable_live_stt=False,
        exotel_enable_greeting=False,
        followup_auto_enabled=False,
        exotel_sms_mock=True,
        exotel_account_sid="triagecentral1",
        exotel_api_key="k1",
        exotel_api_token="t1",
        exotel_subdomain="api.exotel.com",
        exotel_caller_id="02048565903",
        exotel_flow_id="1421163",
        enforce_access_control=False,
    )
    app = create_app(cfg)
    with TestClient(app) as client:
        inc = client.post(
            "/calls/simulate",
            json={
                "phone_number": "+919359107858",
                "language_code": "hi-IN",
                "original_text": "अस्पताल सहायता चाहिए",
                "english_text": "Need hospital help",
            },
        ).json()["incident"]

        cb = client.post(
            f"/incidents/{inc['incident_id']}/voice-callback",
            json={"purpose": "confirmation", "language_code": "hi-IN"},
        ).json()["callback"]
        assert cb["id"] in app.state.prewarmed_cb_tts

        # Simulate brief ring delay then caller answers -> WS audio must arrive almost instantaneously (< 0.25s)
        import time as _t
        _t.sleep(0.20)
        with client.websocket_connect(f"/ws/exotel/callback?callback_id={cb['id']}") as ws:
            ws.send_json({"event": "connected", "protocol": "CallStream", "version": "1.0.0"})
            ws.send_json({"event": "start", "sequence_number": "1", "stream_sid": "MZ_PW", "start": {"stream_sid": "MZ_PW", "call_sid": "CA-PREWARM-1"}})
            t_start = _t.perf_counter()
            first_msg = ws.receive_json()
            first_audio_delay = _t.perf_counter() - t_start
            assert first_msg["event"] == "media"
            assert first_audio_delay < 0.25
            # Drain until callback_prompt_done mark
            for _ in range(30):
                m = ws.receive_json()
                if m.get("event") == "mark" and m.get("mark", {}).get("name") == "callback_prompt_done":
                    break
            assert "hi-IN" in tts_requests and "en-IN" in tts_requests


def test_close_call_ends_human_transfer_permanently_without_reappearing(tmp_path: Path) -> None:
    """Verify clicking Close Call / hangup closes the call, clears /human-transfers, and blocks re-triggering."""
    cfg = Settings(
        audio_output_dir=tmp_path / "captured_audio",
        sqlite_db_path=tmp_path / "close_call.db",
        database_url="",
        sarvam_api_key="",
        sarvam_enable_live_stt=False,
        exotel_enable_greeting=False,
        followup_auto_enabled=False,
        exotel_sms_mock=True,
        human_transfer_mode="laptop",
        enforce_access_control=False,
    )
    app = create_app(cfg)
    with TestClient(app) as client:
        with client.websocket_connect("/ws/exotel?sample-rate=8000") as ws:
            ws.send_json({"event": "connected", "protocol": "CallStream", "version": "1.0.0"})
            ws.send_json(
                {
                    "event": "start",
                    "sequence_number": "1",
                    "stream_sid": "MZ_CLOSE_1",
                    "start": {
                        "stream_sid": "MZ_CLOSE_1",
                        "call_sid": "CA_CLOSE_1",
                        "from": "+919359107858",
                        "to": "112",
                    },
                }
            )
            # Caller presses 0 requesting human dispatcher pickup
            ws.send_json({"event": "dtmf", "stream_sid": "MZ_CLOSE_1", "dtmf": {"digit": "0"}})
            for _ in range(25):
                m = ws.receive_json()
                if m.get("event") == "mark" and m.get("mark", {}).get("name") == "hold_done":
                    break

            pending = client.get("/human-transfers").json()["transfers"]
            assert any(t["call_id"] == "CA_CLOSE_1" and t["human_transfer_state"] == "REQUESTED" for t in pending)

            # Dispatcher clicks Close Call (/human-bridge/hangup)
            hang = client.post("/calls/CA_CLOSE_1/human-bridge/hangup")
            assert hang.status_code == 200
            assert hang.json()["status"] == "hung_up"

            # Transfer must stay gone even if a trailing DTMF 0 arrives right before WS finishes closing
            try:
                ws.send_json({"event": "dtmf", "stream_sid": "MZ_CLOSE_1", "dtmf": {"digit": "0"}})
            except Exception:
                pass

            after = client.get("/human-transfers").json()["transfers"]
            assert not any(t["call_id"] == "CA_CLOSE_1" for t in after)

            # Calling hangup a second time (e.g. double-click) returns clean 200 OK instead of 404
            hang2 = client.post("/calls/CA_CLOSE_1/human-bridge/hangup")
            assert hang2.status_code == 200


def test_upload_recorded_call_file_analyzes_and_triggers_ai_callback(tmp_path: Path) -> None:
    """Verify uploading a recorded call WAV performs full STT/triage/queue/audio save and AI callback."""
    import io
    import wave
    from app.sarvam_client import TranscriptUpdate

    # Build a synthetic audible 8kHz mono 16-bit WAV recording
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(8000)
        wf.writeframes(b"\x20\x05" * 8000)
    wav_b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    async def _mock_rest_stt(settings, wav_bytes):
        return TranscriptUpdate(
            event_type="transcript.final",
            original_text="हाईवे पर एक्सीडेंट हुआ है, मरीज बेहोश है और बहुत खून बह रहा है।",
            english_text="There was a highway accident, patient is unconscious and bleeding heavily.",
            language_code="hi-IN",
            is_final=True,
            language_confidence=0.95,
        )

    app = create_app(_hub_settings(tmp_path), rest_stt_transcriber=_mock_rest_stt)
    with TestClient(app) as client:
        headers = _login(client, "superadmin", "super-secret-password")
        res = client.post(
            "/calls/upload-recorded",
            headers=headers,
            json={
                "phone_number": "+919359107858",
                "language_code": "auto",
                "wav_base64": wav_b64,
                "landmark": "Swargate, Pune",
                "priority_customer": True,
                "trigger_ai_callback": True,
                "callback_purpose": "confirmation",
            },
        )
        assert res.status_code == 200, res.text
        data = res.json()
        assert data["status"] == "analyzed"
        inc = data["incident"]
        assert inc["phone_number"] == "+919359107858"
        assert inc["urgency_level"] == "Critical"
        assert inc["medical_score"] >= 90
        assert inc["detected_language"] == "hi-IN"
        assert inc["landmark"] == "Swargate, Pune"
        assert inc["priority_customer"] is True

        # Verify audio recording is stored and playable via /calls/{call_id}/audio
        wav_resp = client.get(f"/calls/{data['call_id']}/audio", headers=headers)
        assert wav_resp.status_code == 200
        assert wav_resp.content[:4] == b"RIFF"

        # Verify incident appears in queue & AI callback was initiated on that exact caller number
        queue_items = client.get("/queue", headers=headers).json()["items"]
        assert any(q["incident_id"] == inc["incident_id"] for q in queue_items)
        cb = data["callback"]
        assert cb is not None
        assert cb["phone_number"] == "+919359107858"
        assert cb["language_code"] == "hi-IN"
