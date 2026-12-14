"""Phase 14 tests: Product site + demo form, usage tracking, billing protection, status page & backup/restore."""

from __future__ import annotations

import base64
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def _phase14_settings(tmp_path: Path) -> Settings:
    return Settings(
        audio_output_dir=tmp_path / "captured_audio",
        sqlite_db_path=tmp_path / "phase14.db",
        database_url="",
        sarvam_api_key="",
        sarvam_enable_live_stt=False,
        exotel_enable_greeting=False,
        followup_auto_enabled=False,
        exotel_sms_mock=True,
        enforce_access_control=True,
        auth_secret="phase14-test-secret",
        supervisor_username="superadmin",
        supervisor_password="super-secret-password",
    )


def _login(client: TestClient, username: str, password: str) -> dict[str, str]:
    resp = client.post("/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def test_product_website_demo_form_status_page_and_monitoring(tmp_path: Path) -> None:
    app = create_app(_phase14_settings(tmp_path))
    with TestClient(app) as client:
        assert client.get("/health").json()["phase"] >= 14

        # Public product website
        prod = client.get("/product")
        assert prod.status_code == 200
        assert "Request a Live Hospital Demo" in prod.text
        assert "Starter" in prod.text and "Enterprise" in prod.text

        # Demo request form submission
        bad_demo = client.post("/api/public/demo-requests", json={"hospital_name": "Test"})
        assert bad_demo.status_code == 422
        demo = client.post(
            "/api/public/demo-requests",
            json={
                "hospital_name": "Deenanath Memorial",
                "contact_name": "Dr. Kulkarni",
                "email": "kulkarni@dmh.org",
                "phone": "+919822000111",
                "city": "Pune",
                "fleet_size": 12,
                "notes": "Want forwarding + HMS integration",
            },
        )
        assert demo.status_code == 200
        demo_id = demo.json()["demo_request"]["id"]

        # Public status page & JSON status
        st_html = client.get("/status")
        assert st_html.status_code == 200
        assert "SYSTEM STATUS" in st_html.text.upper()
        st_json = client.get("/status/json").json()
        assert st_json["status"] == "operational"
        assert st_json["emergency_calls_protected"] is True
        assert st_json["components"]["database"] == "operational"

        # Platform Admin can inspect demo requests & monitoring telemetry
        sup_hdr = _login(client, "superadmin", "super-secret-password")
        leads = client.get("/ops/demo-requests", headers=sup_hdr).json()["demo_requests"]
        assert any(r["id"] == demo_id and r["hospital_name"] == "Deenanath Memorial" for r in leads)
        mon = client.get("/ops/monitoring", headers=sup_hdr).json()
        assert "hospital_usage" in mon and mon["emergency_calls_protected"] is True


def test_per_hospital_usage_visibility_and_never_cut_off_emergency_calls(tmp_path: Path) -> None:
    app = create_app(_phase14_settings(tmp_path))
    with TestClient(app) as client:
        sup_hdr = _login(client, "superadmin", "super-secret-password")

        client.post(
            "/hospitals",
            headers=sup_hdr,
            json={
                "hospital_id": "HOSP-OPS-A",
                "name": "Ops Hospital A",
                "phone_numbers": ["+912055001111"],
                "admin_username": "ops_a",
                "admin_password": "pw",
                "ambulances": [
                    {"ambulance_id": "AMB-OPSA-1", "unit_name": "Ops A 1", "lat": 18.52, "lon": 73.85},
                ],
            },
        )
        client.post(
            "/hospitals",
            headers=sup_hdr,
            json={
                "hospital_id": "HOSP-OPS-B",
                "name": "Ops Hospital B",
                "phone_numbers": ["+912055002222"],
                "admin_username": "ops_b",
                "admin_password": "pw",
            },
        )
        a_hdr = _login(client, "ops_a", "pw")
        b_hdr = _login(client, "ops_b", "pw")

        # Generate distinct usage at Hospital A vs Hospital B
        sim_a = client.post(
            "/calls/simulate",
            headers=a_hdr,
            json={"phone_number": "+919811111111", "original_text": "Unconscious patient at A", "english_text": "Unconscious patient at A"},
        ).json()
        inc_a = sim_a["incident"]["incident_id"]
        client.post(
            f"/incidents/{inc_a}/dispatch",
            headers=a_hdr,
            json={"ambulance_id": "AMB-OPSA-1", "dispatcher_name": "Ops A Admin"},
        )
        client.post(
            "/calls/simulate",
            headers=b_hdr,
            json={"phone_number": "+919822222222", "original_text": "Mild fever inquiry at B", "english_text": "Mild fever inquiry at B"},
        )

        # Verify per-hospital usage visibility
        usage_a = client.get("/ops/usage", headers=a_hdr).json()
        usage_b = client.get("/ops/usage", headers=b_hdr).json()
        assert usage_a["usage"]["calls_handled"] == 1
        assert usage_a["usage"]["dispatched_count"] == 1
        assert usage_a["usage"]["sms_messages_sent"] >= 1
        assert usage_b["usage"]["calls_handled"] == 1
        assert usage_b["usage"]["dispatched_count"] == 0

        # Platform supervisor sees usage per hospital
        all_usage = client.get("/ops/usage/all", headers=sup_hdr).json()["hospitals"]
        assert len(all_usage) >= 3

        # Handover protection rule: cannot cut off without handover_agreed=True & handover_notes!
        bad_cutover = client.put(
            "/ops/subscription",
            headers=a_hdr,
            json={"billing_status": "handover_agreed", "handover_agreed": False},
        )
        assert bad_cutover.status_code == 422

        # Unpaid / past_due + over-quota NEVER cuts off emergency calls!
        past_due = client.put(
            "/ops/subscription",
            headers=a_hdr,
            json={"plan_tier": "starter", "billing_status": "past_due", "monthly_call_quota": 1},
        )
        assert past_due.status_code == 200
        assert past_due.json()["subscription"]["emergency_calls_protected"] is True

        # Hospital A still receives live Exotel emergency calls even while past_due and over_quota!
        pcm_b64 = base64.b64encode(b"\x10\x02" * 320).decode("ascii")
        with client.websocket_connect("/ws/exotel") as ws:
            ws.send_json({"event": "connected", "protocol": "CallStream", "version": "1.0.0"})
            ws.send_json(
                {
                    "event": "start",
                    "sequence_number": "1",
                    "stream_sid": "s-bill-test",
                    "start": {"stream_sid": "s-bill-test", "call_sid": "CA_PAST_DUE_OK", "from": "+919899998888", "to": "+912055001111"},
                }
            )
            ws.send_json({"event": "media", "stream_sid": "s-bill-test", "media": {"payload": pcm_b64}})
            ws.send_json({"event": "stop", "stream_sid": "s-bill-test"})

        usage_a_after = client.get("/ops/usage", headers=a_hdr).json()
        assert usage_a_after["usage"]["calls_handled"] == 2
        assert usage_a_after["usage"]["over_quota"] is True
        assert usage_a_after["emergency_calls_allowed"] is True


def test_verified_database_backup_and_restore(tmp_path: Path) -> None:
    app = create_app(_phase14_settings(tmp_path))
    with TestClient(app) as client:
        sup_hdr = _login(client, "superadmin", "super-secret-password")

        # Populate realistic hospital data: VIP patient + critical incident + backup creation
        client.post(
            "/patients",
            headers=sup_hdr,
            json={"phone_number": "+919822990001", "name": "Backup Test Patient", "priority_flag": True},
        )
        sim = client.post(
            "/calls/simulate",
            headers=sup_hdr,
            json={
                "phone_number": "+919822990001",
                "original_text": "Unconscious heart attack before backup",
                "english_text": "Unconscious heart attack before backup",
            },
        ).json()
        inc_id = sim["incident"]["incident_id"]
        assert len(client.get("/queue", headers=sup_hdr).json()["items"]) == 1

        # Take verified backup snapshot
        bkp_res = client.post("/ops/backups", headers=sup_hdr)
        assert bkp_res.status_code == 200, bkp_res.text
        bkp = bkp_res.json()["backup"]
        assert bkp["size_bytes"] > 0
        assert len(bkp["sha256"]) == 64
        assert bkp["tables_summary"]["incidents"] >= 1

        # Simulate catastrophic data wipe after backup
        clear_res = client.post("/admin/clear-calls", headers=sup_hdr, json={"mode": "all"})
        assert clear_res.status_code == 200
        assert len(client.get("/queue?include_dispatched=true", headers=sup_hdr).json()["items"]) == 0

        # Restore from backup and confirm full state is recovered!
        rest_res = client.post(f"/ops/backups/{bkp['id']}/restore", headers=sup_hdr)
        assert rest_res.status_code == 200, rest_res.text
        restored = rest_res.json()
        assert restored["status"] == "restored"
        assert restored["restored_counts"]["incidents"] >= 1

        q_after = client.get("/queue?include_dispatched=true", headers=sup_hdr).json()["items"]
        assert any(item["incident_id"] == inc_id for item in q_after)
        pts_after = client.get("/patients", headers=sup_hdr).json()["patients"]
        assert any(p["name"] == "Backup Test Patient" for p in pts_after)
