"""Phase 12 tests: Hospital onboarding, CSV patient import, 3 phone modes, caller-ID preservation & failover."""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def _phase12_settings(tmp_path: Path) -> Settings:
    return Settings(
        audio_output_dir=tmp_path / "captured_audio",
        sqlite_db_path=tmp_path / "phase12.db",
        database_url="",
        sarvam_api_key="",
        sarvam_enable_live_stt=False,
        exotel_enable_greeting=False,
        followup_auto_enabled=False,
        exotel_sms_mock=True,
        enforce_access_control=True,
        auth_secret="phase12-test-secret",
        supervisor_username="superadmin",
        supervisor_password="super-secret-password",
    )


def _login(client: TestClient, username: str, password: str) -> dict[str, str]:
    resp = client.post("/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def test_hospital_onboarding_csv_import_and_test_call_without_code_changes(tmp_path: Path) -> None:
    app = create_app(_phase12_settings(tmp_path))
    with TestClient(app) as client:
        assert client.get("/health").json()["phase"] >= 12
        sup_hdr = _login(client, "superadmin", "super-secret-password")

        # Onboard brand-new hospital via API only (no code edits): details + staff + ambulances + CSV patients
        csv_payload = (
            "phone_number,name,priority_flag\n"
            "+919820010101,Meera Deshpande,true\n"
            "+919820010102,Suresh Patil,false\n"
            "bad,Invalid Row,false\n"
        )
        res = client.post(
            "/hospitals",
            headers=sup_hdr,
            json={
                "hospital_id": "HOSP-NEW-01",
                "name": "Sahyadri Trauma Care",
                "city": "Pune",
                "phone_mode": "call_forwarding",
                "public_helpline_number": "+912066001111",
                "exotel_virtual_number": "+918044009999",
                "human_agent_numbers": "+919123456701,+919123456702",
                "fallback_pstn_numbers": "+919123456701,+919123456702",
                "admin_username": "sahyadri_admin",
                "admin_password": "sah-pass-123",
                "staff": [
                    {"username": "sahyadri_disp", "password": "sah-disp-pass", "role": "Dispatcher"},
                ],
                "ambulances": [
                    {
                        "ambulance_id": "AMB-SAH-01",
                        "unit_name": "Sahyadri ALS 01",
                        "vehicle_type": "ALS",
                        "lat": 18.515,
                        "lon": 73.842,
                    }
                ],
                "patients_csv": csv_payload,
            },
        )
        assert res.status_code == 200, res.text
        data = res.json()
        assert data["hospital"]["hospital_id"] == "HOSP-NEW-01"
        assert data["hospital"]["phone_mode"] == "call_forwarding"
        assert data["patients_import"]["imported_count"] == 2
        assert data["patients_import"]["skipped_count"] == 1

        disp_hdr = _login(client, "sahyadri_disp", "sah-disp-pass")

        # Also test standalone CSV import endpoint & onboarding status checklist
        more_csv = client.post(
            "/patients/import-csv",
            headers=disp_hdr,
            json={"csv_text": "+919820010103,Anil Kale,vip\n"},
        )
        assert more_csv.status_code == 200
        assert more_csv.json()["imported_count"] == 1
        assert len(client.get("/patients", headers=disp_hdr).json()["patients"]) == 3

        status_res = client.get("/hospitals/current/onboarding-status", headers=disp_hdr)
        assert status_res.status_code == 200
        st = status_res.json()
        assert st["checklist"]["details_configured"] is True
        assert st["checklist"]["phone_configured"] is True
        assert st["checklist"]["failover_staff_configured"] is True
        assert st["checklist"]["ambulances_added"] is True
        assert st["checklist"]["patients_imported"] is True
        assert st["telephony_endpoints"]["failover_staff_numbers"] == ["+919123456701", "+919123456702"]

        # Pass an automated onboarding test call preserving original caller ID
        tcall = client.post(
            "/hospitals/current/test-call",
            headers=disp_hdr,
            json={"caller_phone": "+919820010101", "trunk_from": "+912066001111"},
        )
        assert tcall.status_code == 200, tcall.text
        tc = tcall.json()
        assert tc["status"] == "passed"
        assert tc["routing_matched"] is True
        assert tc["caller_number_preserved"] is True
        assert tc["preserved_caller_number"] == "+919820010101"
        assert tc["incident"]["priority_customer"] is True
        assert tc["failover_staff_numbers"] == ["+919123456701", "+919123456702"]


def test_three_phone_options_caller_preservation_and_failover(tmp_path: Path) -> None:
    app = create_app(_phase12_settings(tmp_path))
    with TestClient(app) as client:
        sup_hdr = _login(client, "superadmin", "super-secret-password")

        # Hospital 1: Call Forwarding (public helpline -> Exotel virtual number)
        client.post(
            "/hospitals",
            headers=sup_hdr,
            json={
                "hospital_id": "HOSP-FWD",
                "name": "Forwarding General Hospital",
                "phone_mode": "call_forwarding",
                "public_helpline_number": "+912077001111",
                "exotel_virtual_number": "+918044001111",
                "human_agent_numbers": "+919800011111",
                "fallback_pstn_numbers": "+919800011111",
                "admin_username": "fwd_admin",
                "admin_password": "pw",
            },
        )
        # Hospital 2: Existing PBX over SIP StreamKit
        client.post(
            "/hospitals",
            headers=sup_hdr,
            json={
                "hospital_id": "HOSP-SIP",
                "name": "PBX StreamKit Medical",
                "phone_mode": "sip_pbx",
                "public_helpline_number": "+912077002222",
                "sip_pbx_uri": "sip:emergency@pbx.hospitaltwo.org:5060",
                "human_agent_numbers": "+919800022222",
                "fallback_pstn_numbers": "+919800022299",
                "admin_username": "sip_admin",
                "admin_password": "pw",
            },
        )
        # Hospital 3: Dedicated New Exotel Number
        client.post(
            "/hospitals",
            headers=sup_hdr,
            json={
                "hospital_id": "HOSP-EXO",
                "name": "New ExoPhone Clinic",
                "phone_mode": "exotel_number",
                "exotel_virtual_number": "+912048565333",
                "human_agent_numbers": "+919800033333",
                "admin_username": "exo_admin",
                "admin_password": "pw",
            },
        )

        fwd_hdr = _login(client, "fwd_admin", "pw")
        sip_hdr = _login(client, "sip_admin", "pw")
        exo_hdr = _login(client, "exo_admin", "pw")

        pcm_b64 = base64.b64encode(b"\x10\x02" * 320).decode("ascii")

        # 1) Test Call Forwarding via /ws/exotel: preserves original caller even when ForwardedFrom/Diversion present
        with client.websocket_connect("/ws/exotel") as ws1:
            ws1.send_json({"event": "connected", "protocol": "CallStream", "version": "1.0.0"})
            ws1.send_json(
                {
                    "event": "start",
                    "sequence_number": "1",
                    "stream_sid": "s-fwd",
                    "start": {
                        "stream_sid": "s-fwd",
                        "call_sid": "CA_FWD_TEST",
                        "from": "+912077001111",
                        "to": "+918044001111",
                        "custom_parameters": {
                            "original_caller": "+919922001122",
                            "ForwardedFrom": "+912077001111",
                        },
                    },
                }
            )
            ws1.send_json({"event": "media", "stream_sid": "s-fwd", "media": {"payload": pcm_b64}})
            ws1.send_json({"event": "stop", "stream_sid": "s-fwd"})

        q_fwd = client.get("/queue", headers=fwd_hdr).json()["items"]
        assert len(q_fwd) == 1
        assert q_fwd[0]["call_id"] == "CA_FWD_TEST"
        assert q_fwd[0]["phone_number"] == "+919922001122"
        assert client.get("/exotel/connect-agent", params={"CallSid": "CA_FWD_TEST"}).text == "+919800011111"

        # 2) Test SIP StreamKit PBX routing & hospital-specific desk transfer
        with client.websocket_connect("/ws/exotel") as ws2:
            ws2.send_json({"event": "connected", "protocol": "CallStream", "version": "1.0.0"})
            ws2.send_json(
                {
                    "event": "start",
                    "sequence_number": "1",
                    "stream_sid": "s-sip",
                    "start": {
                        "stream_sid": "s-sip",
                        "call_sid": "CA_SIP_TEST",
                        "from": "sip:+919922003344@pbx.hospitaltwo.org",
                        "to": "+912077002222",
                        "custom_parameters": {
                            "sip_pbx_uri": "sip:emergency@pbx.hospitaltwo.org:5060",
                        },
                    },
                }
            )
            ws2.send_json({"event": "media", "stream_sid": "s-sip", "media": {"payload": pcm_b64}})
            ws2.send_json({"event": "stop", "stream_sid": "s-sip"})

        q_sip = client.get("/queue", headers=sip_hdr).json()["items"]
        assert len(q_sip) == 1
        assert q_sip[0]["call_id"] == "CA_SIP_TEST"
        assert q_sip[0]["phone_number"] == "+919922003344"

        # Connect params include Hospital 2's SIP PBX + desk failover, NOT Hospital 1's!
        conn_sip = client.get("/exotel/connect-params", params={"CallSid": "CA_SIP_TEST"}).json()
        assert "sip:emergency@pbx.hospitaltwo.org:5060" in conn_sip["destination"]["numbers"]
        assert "+919800022299" in conn_sip["destination"]["numbers"]

        # Failover endpoint when SIP or forwarding fails ALWAYS returns Hospital's PSTN desk numbers (and logs alert)
        fail_sip = client.post("/exotel/failover-connect", params={"To": "+912077002222", "reason": "sip_timeout"})
        assert fail_sip.status_code == 200
        assert fail_sip.json()["hospital_id"] == "HOSP-SIP"
        assert fail_sip.json()["destination"]["numbers"] == ["+919800022299"]
        assert fail_sip.json()["failover"] is True
        sip_alerts = client.get("/alerts", headers=sip_hdr).json()["alerts"]
        assert any(a["source"] == "telephony_failover" for a in sip_alerts)

        # 3) Test Dedicated New Exotel Number routing
        with client.websocket_connect("/ws/exotel") as ws3:
            ws3.send_json({"event": "connected", "protocol": "CallStream", "version": "1.0.0"})
            ws3.send_json(
                {
                    "event": "start",
                    "sequence_number": "1",
                    "stream_sid": "s-exo",
                    "start": {
                        "stream_sid": "s-exo",
                        "call_sid": "CA_EXO_TEST",
                        "from": "+919922005566",
                        "to": "+912048565333",
                    },
                }
            )
            ws3.send_json({"event": "media", "stream_sid": "s-exo", "media": {"payload": pcm_b64}})
            ws3.send_json({"event": "stop", "stream_sid": "s-exo"})

        q_exo = client.get("/queue", headers=exo_hdr).json()["items"]
        assert len(q_exo) == 1 and q_exo[0]["call_id"] == "CA_EXO_TEST"
        assert client.get("/exotel/connect-agent", params={"CallSid": "CA_EXO_TEST"}).text == "+919800033333"
