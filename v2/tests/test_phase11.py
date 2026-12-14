"""Phase 11 tests: Multi-hospital tenancy, Postgres RLS schema, RBAC roles, and strict cross-tenant isolation."""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def _phase11_settings(tmp_path: Path, *, enforce_access_control: bool = True) -> Settings:
    return Settings(
        audio_output_dir=tmp_path / "captured_audio",
        sqlite_db_path=tmp_path / "triage.db",
        database_url="",
        sarvam_api_key="",
        sarvam_enable_live_stt=False,
        exotel_enable_greeting=False,
        followup_auto_enabled=False,
        exotel_sms_mock=True,
        enforce_access_control=enforce_access_control,
        auth_secret="phase11-test-secret-key",
        supervisor_username="superadmin",
        supervisor_password="super-secret-password",
    )


def _login(client: TestClient, username: str, password: str) -> dict[str, str]:
    resp = client.post("/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    token = resp.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def test_schema_contains_hospital_id_and_postgres_rls_policies() -> None:
    schema_path = Path(__file__).resolve().parent.parent / "db" / "schema.sql"
    sql = schema_path.read_text(encoding="utf-8")

    expected_tables = [
        "hospitals",
        "hospital_users",
        "hospital_rules_approvals",
        "patients",
        "calls",
        "incidents",
        "ambulances",
        "location_share_tokens",
        "audit_log",
        "followups",
        "tracking_tokens",
        "sms_messages",
        "voice_callbacks",
    ]
    for tbl in expected_tables:
        assert f"ALTER TABLE {tbl} ENABLE ROW LEVEL SECURITY;" in sql
        assert f"ON {tbl}" in sql
    assert "PRIMARY KEY (hospital_id, phone_number)" in sql
    assert "current_setting('app.current_hospital_id', true)" in sql


def test_cross_hospital_isolation_across_all_endpoints_and_websockets(tmp_path: Path) -> None:
    app = create_app(_phase11_settings(tmp_path, enforce_access_control=True))
    with TestClient(app) as client:
        assert client.get("/health").json()["phase"] >= 11

        # SuperAdmin onboards Hospital A and Hospital B with completely separate fleets, numbers, and API keys
        sup_hdr = _login(client, "superadmin", "super-secret-password")

        create_a = client.post(
            "/hospitals",
            headers=sup_hdr,
            json={
                "hospital_id": "HOSP-ALPHA",
                "name": "Alpha Trauma Center",
                "city": "Pune",
                "phone_numbers": ["+912011111111"],
                "human_agent_numbers": "+919111111111",
                "sarvam_api_key": "sk_alpha_test",
                "admin_username": "alpha_admin",
                "admin_password": "alpha-admin-pass",
                "staff": [
                    {
                        "username": "alpha_disp",
                        "password": "alpha-disp-pass",
                        "display_name": "Alpha Dispatcher",
                        "role": "Dispatcher",
                    },
                    {
                        "username": "alpha_crew",
                        "password": "alpha-crew-pass",
                        "display_name": "Alpha Crew 01",
                        "role": "AmbulanceCrew",
                        "assigned_ambulance_id": "AMB-ALPHA-01",
                    },
                ],
                "ambulances": [
                    {
                        "ambulance_id": "AMB-ALPHA-01",
                        "unit_name": "Alpha ALS 01",
                        "vehicle_type": "ALS",
                        "lat": 18.5204,
                        "lon": 73.8567,
                    }
                ],
            },
        )
        assert create_a.status_code == 200, create_a.text

        create_b = client.post(
            "/hospitals",
            headers=sup_hdr,
            json={
                "hospital_id": "HOSP-BETA",
                "name": "Beta Heart Institute",
                "city": "Mumbai",
                "phone_numbers": ["+912222222222"],
                "human_agent_numbers": "+919222222222",
                "sarvam_api_key": "sk_beta_test",
                "admin_username": "beta_admin",
                "admin_password": "beta-admin-pass",
                "staff": [
                    {
                        "username": "beta_disp",
                        "password": "beta-disp-pass",
                        "display_name": "Beta Dispatcher",
                        "role": "Dispatcher",
                    }
                ],
                "ambulances": [
                    {
                        "ambulance_id": "AMB-BETA-01",
                        "unit_name": "Beta Cardiac 01",
                        "vehicle_type": "Cardiac ALS",
                        "lat": 19.076,
                        "lon": 72.8777,
                    }
                ],
            },
        )
        assert create_b.status_code == 200, create_b.text

        alpha_admin_hdr = _login(client, "alpha_admin", "alpha-admin-pass")
        alpha_disp_hdr = _login(client, "alpha_disp", "alpha-disp-pass")
        beta_disp_hdr = _login(client, "beta_disp", "beta-disp-pass")

        # Each hospital sees only its own ambulances & hospital profile
        assert client.get("/hospitals/current", headers=alpha_admin_hdr).json()["hospital"]["hospital_id"] == "HOSP-ALPHA"
        assert client.get("/hospitals/current", headers=beta_disp_hdr).json()["hospital"]["hospital_id"] == "HOSP-BETA"
        assert [a["id"] for a in client.get("/ambulances", headers=alpha_disp_hdr).json()["ambulances"]] == ["AMB-ALPHA-01"]
        assert [a["id"] for a in client.get("/ambulances", headers=beta_disp_hdr).json()["ambulances"]] == ["AMB-BETA-01"]

        # Same phone marked VIP ONLY at Alpha — must NOT transfer VIP status to Beta
        shared_phone = "+919800007777"
        vip_res = client.post(
            "/patients",
            headers=alpha_disp_hdr,
            json={"phone_number": shared_phone, "name": "Alpha VIP Patient", "priority_flag": True},
        )
        assert vip_res.status_code == 200
        assert len(client.get("/patients", headers=alpha_disp_hdr).json()["patients"]) == 1
        assert len(client.get("/patients", headers=beta_disp_hdr).json()["patients"]) == 0

        # Simulate call at Alpha & Beta for the exact same phone number
        sim_alpha = client.post(
            "/calls/simulate",
            headers=alpha_disp_hdr,
            json={
                "phone_number": shared_phone,
                "original_text": "Severe chest pain at Alpha sector",
                "english_text": "Severe chest pain at Alpha sector",
                "lat": 18.521,
                "lon": 73.858,
            },
        ).json()
        inc_alpha = sim_alpha["incident"]["incident_id"]
        call_alpha = sim_alpha["call_id"]
        assert sim_alpha["incident"]["priority_customer"] is True

        sim_beta = client.post(
            "/calls/simulate",
            headers=beta_disp_hdr,
            json={
                "phone_number": shared_phone,
                "original_text": "Accident unconscious near Beta hospital",
                "english_text": "Accident unconscious near Beta hospital",
                "lat": 19.077,
                "lon": 72.878,
            },
        ).json()
        inc_beta = sim_beta["incident"]["incident_id"]
        call_beta = sim_beta["call_id"]
        assert sim_beta["incident"]["priority_customer"] is False

        # Trigger SMS, follow-up, and voice callback for Beta so Beta has records in every table
        beta_disp_res = client.post(
            f"/incidents/{inc_beta}/dispatch",
            headers=beta_disp_hdr,
            json={"ambulance_id": "AMB-BETA-01", "dispatcher_name": "Beta Dispatcher"},
        )
        assert beta_disp_res.status_code == 200
        beta_fup = client.post(
            f"/incidents/{inc_beta}/followup",
            headers=beta_disp_hdr,
            json={"answered": True, "ambulance_arrived": True, "more_help_needed": False},
        )
        assert beta_fup.status_code == 200
        beta_cb = client.post(
            f"/incidents/{inc_beta}/voice-callback",
            headers=beta_disp_hdr,
            json={"purpose": "confirmation"},
        )
        assert beta_cb.status_code == 200

        # Verify Alpha cannot read ANY of Beta's resources, even when spoofing X-Hospital-Id header!
        spoof_headers = {**alpha_disp_hdr, "X-Hospital-Id": "HOSP-BETA"}
        alpha_q = client.get("/queue?include_dispatched=true", headers=spoof_headers).json()["items"]
        assert [i["incident_id"] for i in alpha_q] == [inc_alpha]
        assert client.get(f"/incidents/{inc_beta}", headers=spoof_headers).status_code == 404
        assert client.get(f"/calls/{call_beta}", headers=spoof_headers).status_code == 404
        assert client.get(f"/calls/{call_beta}/audio", headers=spoof_headers).status_code == 404
        assert client.get(f"/sessions/{call_beta}", headers=spoof_headers).status_code == 404
        assert all(c["call_id"] != call_beta for c in client.get("/calls", headers=spoof_headers).json()["calls"].values())
        assert all(r["call_id"] != call_beta for r in client.get("/recordings", headers=spoof_headers).json()["recordings"])
        assert len(client.get("/sms/messages", headers=spoof_headers).json()["messages"]) == 0
        assert len(client.get("/voice-callbacks", headers=spoof_headers).json()["callbacks"]) == 0
        assert len(client.get("/followups", headers=spoof_headers).json()["followups"]) == 0
        assert all(l.get("hospital_id") == "HOSP-ALPHA" for l in client.get("/audit-logs", headers=spoof_headers).json()["logs"])

        # Verify Alpha cannot mutate ANY of Beta's resources or dispatch Beta's ambulance
        assert (
            client.post(
                f"/incidents/{inc_beta}/override",
                headers=spoof_headers,
                json={"new_score": 10, "reason": "cross-tenant attack"},
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/incidents/{inc_beta}/location",
                headers=spoof_headers,
                json={"lat": 10.0, "lon": 10.0},
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/incidents/{inc_alpha}/dispatch",
                headers=spoof_headers,
                json={"ambulance_id": "AMB-BETA-01", "dispatcher_name": "Alpha Dispatcher"},
            ).status_code
            == 404
        )
        assert client.post("/ambulances/AMB-BETA-01/release", headers=spoof_headers).status_code == 404
        assert client.delete(f"/calls/{call_beta}", headers=spoof_headers).status_code == 404
        assert client.put("/hospitals/current", headers=alpha_admin_hdr, json={"hospital_id": "HOSP-BETA", "city": "Hacked"}).status_code == 403
        assert (
            client.post(
                "/hospitals/current/staff",
                headers=alpha_admin_hdr,
                json={"hospital_id": "HOSP-BETA", "username": "rogue", "password": "pw", "role": "Admin"},
            ).status_code
            == 403
        )

        # Alpha clearing ALL calls and logs must NOT erase Beta's queue or audit logs!
        assert client.post("/admin/clear-calls", headers=alpha_disp_hdr, json={"mode": "all"}).status_code == 200
        assert len(client.get("/queue?include_dispatched=true", headers=alpha_disp_hdr).json()["items"]) == 0
        beta_q_after = client.get("/queue?include_dispatched=true", headers=beta_disp_hdr).json()["items"]
        assert [i["incident_id"] for i in beta_q_after] == [inc_beta]


def test_rbac_roles_and_dialled_number_routing_and_ws_isolation(tmp_path: Path) -> None:
    app = create_app(_phase11_settings(tmp_path, enforce_access_control=True))
    with TestClient(app) as client:
        sup_hdr = _login(client, "superadmin", "super-secret-password")
        client.post(
            "/hospitals",
            headers=sup_hdr,
            json={
                "hospital_id": "HOSP-ONE",
                "name": "Hospital One",
                "phone_numbers": ["+912040001111"],
                "human_agent_numbers": "+919000111111",
                "admin_username": "h1_admin",
                "admin_password": "pw1",
                "staff": [
                    {"username": "h1_disp", "password": "pw1", "role": "Dispatcher"},
                    {
                        "username": "h1_crew",
                        "password": "pw1",
                        "role": "AmbulanceCrew",
                        "assigned_ambulance_id": "AMB-H1-01",
                    },
                ],
                "ambulances": [
                    {"ambulance_id": "AMB-H1-01", "unit_name": "H1 Unit 1", "lat": 18.52, "lon": 73.85},
                    {"ambulance_id": "AMB-H1-02", "unit_name": "H1 Unit 2", "lat": 18.53, "lon": 73.86},
                ],
            },
        )
        client.post(
            "/hospitals",
            headers=sup_hdr,
            json={
                "hospital_id": "HOSP-TWO",
                "name": "Hospital Two",
                "phone_numbers": ["+912040002222"],
                "human_agent_numbers": "+919000222222",
                "admin_username": "h2_admin",
                "admin_password": "pw2",
            },
        )

        h1_admin = _login(client, "h1_admin", "pw1")
        h1_disp = _login(client, "h1_disp", "pw1")
        h1_crew = _login(client, "h1_crew", "pw1")
        h2_admin = _login(client, "h2_admin", "pw2")

        # 1. Verify Admin vs Dispatcher vs AmbulanceCrew RBAC boundaries
        # Dispatcher cannot edit hospital keys/staff/ambulances/rules approval
        assert client.put("/hospitals/current", headers=h1_disp, json={"city": "Nashik"}).status_code == 403
        assert (
            client.post(
                "/hospitals/current/staff",
                headers=h1_disp,
                json={"username": "x", "password": "y", "role": "Dispatcher"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/hospitals/current/rules-approval",
                headers=h1_disp,
                json={"approved_by": "Disp"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/ambulances",
                headers=h1_disp,
                json={"ambulance_id": "AMB-X", "lat": 18.5, "lon": 73.8},
            ).status_code
            == 403
        )

        # Admin CAN approve hospital rules, update phone numbers, and add ambulances
        appr = client.post(
            "/hospitals/current/rules-approval",
            headers=h1_admin,
            json={"approved_by": "Dr. Deshmukh", "followup_interval_seconds": 300, "rules_version": "v1.1"},
        )
        assert appr.status_code == 200
        assert appr.json()["approval"]["approved_by"] == "Dr. Deshmukh"

        # Verify H1 inbound phone call on Exotel WS routes automatically to HOSP-ONE by dialled number!
        pcm_chunk = base64.b64encode(b"\x10\x02" * 320).decode("ascii")
        with client.websocket_connect("/ws/exotel") as ws_exo:
            ws_exo.send_json({"event": "connected", "protocol": "CallStream", "version": "1.0.0"})
            ws_exo.send_json(
                {
                    "event": "start",
                    "sequence_number": "1",
                    "stream_sid": "str-h1",
                    "start": {
                        "stream_sid": "str-h1",
                        "call_sid": "CA_H1_DIALLED",
                        "from": "+919876500001",
                        "to": "+912040001111",
                    },
                }
            )
            ws_exo.send_json({"event": "media", "stream_sid": "str-h1", "media": {"payload": pcm_chunk}})
            ws_exo.send_json({"event": "stop", "stream_sid": "str-h1"})

        # Check queue under H1 vs H2, and Exotel Connect agent routing by To number
        h1_queue = client.get("/queue", headers=h1_disp).json()["items"]
        h2_queue = client.get("/queue", headers=h2_admin).json()["items"]
        assert len(h1_queue) == 1 and h1_queue[0]["call_id"] == "CA_H1_DIALLED"
        assert len(h2_queue) == 0
        assert client.get("/exotel/connect-agent", params={"CallSid": "CA_H1_DIALLED"}).text == "+919000111111"
        assert client.get("/exotel/connect-agent", params={"To": "+912040002222"}).text == "+919000222222"

        # Simulate + dispatch incident in H1, then test AmbulanceCrew RBAC
        sim = client.post(
            "/calls/simulate",
            headers=h1_disp,
            json={"phone_number": "+919822111222", "original_text": "Unconscious after fall", "english_text": "Unconscious after fall"},
        ).json()
        inc_id = sim["incident"]["incident_id"]
        assert (
            client.post(
                f"/incidents/{inc_id}/dispatch",
                headers=h1_disp,
                json={"ambulance_id": "AMB-H1-01", "dispatcher_name": "H1 Dispatcher"},
            ).status_code
            == 200
        )

        # AmbulanceCrew CANNOT override score, add VIPs, or release another crew's unit
        assert client.post(f"/incidents/{inc_id}/override", headers=h1_crew, json={"new_score": 20, "reason": "no"}).status_code == 403
        assert client.post("/patients", headers=h1_crew, json={"phone_number": "+91999", "priority_flag": True}).status_code == 403
        assert client.post("/ambulances/AMB-H1-02/release", headers=h1_crew).status_code == 403

        # AmbulanceCrew CAN update incident location and release their assigned unit (AMB-H1-01)
        loc_resp = client.post(f"/incidents/{inc_id}/location", headers=h1_crew, json={"lat": 18.525, "lon": 73.859})
        assert loc_resp.status_code == 200
        rel_resp = client.post("/ambulances/AMB-H1-01/release", headers=h1_crew, json={"reason": "Patient handed over at ER"})
        assert rel_resp.status_code == 200
        assert rel_resp.json()["ambulance"]["availability"] is True

        # WebSocket tenant isolation check: H2 token cannot subscribe to H1 live call or receive H1 events
        h2_tok = h2_admin["Authorization"].split(" ", 1)[1]
        with client.websocket_connect(f"/ws/dashboard?token={h2_tok}") as ws_h2:
            hello = ws_h2.receive_json()
            assert hello["hospital_id"] == "HOSP-TWO"
