"""Phase 13 tests: Hospital system integration REST API, HMAC-signed webhooks, CSV sync & outage resilience."""

from __future__ import annotations

import json
from pathlib import Path
import time
from typing import Any

from fastapi.testclient import TestClient

from app.config import Settings
from app.integration_service import WebhookSendResult, verify_webhook_signature
from app.main import create_app


def _phase13_settings(tmp_path: Path) -> Settings:
    return Settings(
        audio_output_dir=tmp_path / "captured_audio",
        sqlite_db_path=tmp_path / "phase13.db",
        database_url="",
        sarvam_api_key="",
        sarvam_enable_live_stt=False,
        exotel_enable_greeting=False,
        followup_auto_enabled=False,
        exotel_sms_mock=True,
        enforce_access_control=True,
        auth_secret="phase13-test-secret",
        supervisor_username="superadmin",
        supervisor_password="super-secret-password",
    )


def _login(client: TestClient, username: str, password: str) -> dict[str, str]:
    resp = client.post("/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def test_sample_hospital_integration_sync_signed_webhooks_and_csv_export(tmp_path: Path) -> None:
    received_events: list[dict[str, Any]] = []

    async def mock_hms_receiver(url: str, headers: dict[str, str], body_bytes: bytes) -> WebhookSendResult:
        received_events.append(
            {
                "url": url,
                "headers": headers,
                "body_bytes": body_bytes,
                "json": json.loads(body_bytes.decode("utf-8")),
            }
        )
        return WebhookSendResult(ok=True, http_status=202)

    app = create_app(_phase13_settings(tmp_path), webhook_sender=mock_hms_receiver)
    with TestClient(app) as client:
        assert client.get("/health").json()["phase"] >= 13
        sup_hdr = _login(client, "superadmin", "super-secret-password")

        # Verify documented REST API spec & OpenAPI schema
        docs_info = client.get("/api/v1/integration/docs").json()
        assert "HMAC-SHA256" in docs_info["webhook_signing"]["algorithm"]
        openapi = client.get("/openapi.json").json()
        assert "/api/v1/integration/patients/sync" in openapi["paths"]
        assert "/api/v1/integration/ambulances/sync" in openapi["paths"]
        assert "/api/v1/integration/webhooks" in openapi["paths"]

        # Create Hospital A & Hospital B
        client.post(
            "/hospitals",
            headers=sup_hdr,
            json={
                "hospital_id": "HOSP-HMS-A",
                "name": "HMS Alpha Hospital",
                "admin_username": "hms_a_admin",
                "admin_password": "pw",
                "ambulances": [
                    {"ambulance_id": "AMB-HMS-A1", "unit_name": "Alpha Unit 1", "lat": 18.52, "lon": 73.85},
                ],
            },
        )
        client.post(
            "/hospitals",
            headers=sup_hdr,
            json={
                "hospital_id": "HOSP-HMS-B",
                "name": "HMS Beta Hospital",
                "admin_username": "hms_b_admin",
                "admin_password": "pw",
                "patients_csv": "+919777777777,Beta Exclusive Patient,true\n",
            },
        )

        a_hdr = _login(client, "hms_a_admin", "pw")
        b_hdr = _login(client, "hms_b_admin", "pw")

        # 1) Register signed webhook for Hospital A
        secret = "hms-alpha-signing-secret-xyz"
        wh_res = client.post(
            "/api/v1/integration/webhooks",
            headers=a_hdr,
            json={
                "name": "Alpha EHR Receiver",
                "target_url": "https://ehr.alpha-hospital.org/api/triage-webhook",
                "signing_secret": secret,
                "events": ["dispatch.confirmed", "ambulance.released", "patients.synced", "ambulance.synced"],
            },
        )
        assert wh_res.status_code == 200, wh_res.text

        # 2) Sample HMS pushes patient records via JSON REST + raw CSV
        sync_p = client.post(
            "/api/v1/integration/patients/sync",
            headers=a_hdr,
            json={
                "patients": [
                    {"phone_number": "+919822100001", "name": "Priya Nair", "priority_flag": True},
                    {"phone_number": "+919822100002", "name": "Vikram Rao", "priority_flag": False},
                ]
            },
        )
        assert sync_p.status_code == 200
        assert sync_p.json()["synced_count"] == 2

        imp_csv_p = client.post(
            "/api/v1/integration/patients/import.csv",
            headers=a_hdr,
            content="phone_number,name,priority_flag\n+919822100003,Neha Shah,true\n",
            headers_extra=None,
        ) if False else client.post(
            "/api/v1/integration/patients/import.csv",
            headers={**a_hdr, "Content-Type": "text/csv"},
            content="phone_number,name,priority_flag\n+919822100003,Neha Shah,true\n",
        )
        assert imp_csv_p.status_code == 200
        assert imp_csv_p.json()["imported_count"] == 1

        # 3) Sample HMS pushes ambulance GPS & adds unit via REST + CSV
        sync_a = client.post(
            "/api/v1/integration/ambulances/sync",
            headers=a_hdr,
            json={
                "ambulances": [
                    {"ambulance_id": "AMB-HMS-A1", "lat": 18.531, "lon": 73.849, "availability": True},
                    {"ambulance_id": "AMB-HMS-A2", "unit_name": "Alpha Cardiac 2", "vehicle_type": "Cardiac", "lat": 18.51, "lon": 73.84},
                ]
            },
        )
        assert sync_a.status_code == 200
        assert sync_a.json()["synced_count"] == 2

        # 4) Emergency call comes in -> Dispatcher dispatches & later releases unit -> HMS receives signed events!
        sim = client.post(
            "/calls/simulate",
            headers=a_hdr,
            json={
                "phone_number": "+919822100001",
                "original_text": "Severe chest pain near Shivajinagar",
                "english_text": "Severe chest pain near Shivajinagar",
                "lat": 18.53,
                "lon": 73.85,
            },
        ).json()
        inc_id = sim["incident"]["incident_id"]
        assert sim["incident"]["priority_customer"] is True

        disp = client.post(
            f"/incidents/{inc_id}/dispatch",
            headers=a_hdr,
            json={"ambulance_id": "AMB-HMS-A1", "dispatcher_name": "Alpha Admin"},
        )
        assert disp.status_code == 200

        rel = client.post("/ambulances/AMB-HMS-A1/release", headers=a_hdr, json={"reason": "Admitted to ICU"})
        assert rel.status_code == 200

        # Wait briefly for background async webhook worker
        deadline = time.time() + 2.0
        while time.time() < deadline and not any(e["json"]["event_type"] == "ambulance.released" for e in received_events):
            time.sleep(0.03)

        ev_types = [e["json"]["event_type"] for e in received_events]
        assert "patients.synced" in ev_types
        assert "ambulance.synced" in ev_types
        assert "dispatch.confirmed" in ev_types
        assert "ambulance.released" in ev_types

        # Verify cryptographic HMAC-SHA256 signatures on every received event!
        for evt in received_events:
            hdrs = evt["headers"]
            assert hdrs["X-Triage-Hospital-Id"] == "HOSP-HMS-A"
            assert verify_webhook_signature(
                secret,
                hdrs["X-Triage-Timestamp"],
                evt["body_bytes"],
                hdrs["X-Triage-Signature"],
            )

        # Verify CSV exports for Hospital A (strictly isolated from Hospital B!)
        pat_csv = client.get("/api/v1/integration/patients/export.csv", headers=a_hdr).text
        assert "Priya Nair" in pat_csv
        assert "Neha Shah" in pat_csv
        assert "Beta Exclusive Patient" not in pat_csv

        amb_csv = client.get("/api/v1/integration/ambulances/export.csv", headers=a_hdr).text
        assert "AMB-HMS-A1" in amb_csv and "AMB-HMS-A2" in amb_csv

        inc_csv = client.get("/api/v1/integration/incidents/export.csv", headers=a_hdr).text
        assert inc_id in inc_csv

        # Hospital B has zero deliveries & sees none of Alpha's exports
        assert len(client.get("/api/v1/integration/webhooks/deliveries", headers=b_hdr).json()["deliveries"]) == 0


def test_triage_keeps_working_when_hospital_software_is_down(tmp_path: Path) -> None:
    async def offline_hms_sender(_url: str, _headers: dict[str, str], _body: bytes) -> WebhookSendResult:
        return WebhookSendResult(ok=False, http_status=503, error="Hospital HMS server unreachable (503)")

    app = create_app(_phase13_settings(tmp_path), webhook_sender=offline_hms_sender)
    with TestClient(app) as client:
        sup_hdr = _login(client, "superadmin", "super-secret-password")
        client.post(
            "/hospitals",
            headers=sup_hdr,
            json={
                "hospital_id": "HOSP-OFFLINE",
                "name": "Offline HMS Resilience Hospital",
                "admin_username": "off_admin",
                "admin_password": "pw",
                "ambulances": [
                    {"ambulance_id": "AMB-OFF-01", "unit_name": "Unit 01", "lat": 18.52, "lon": 73.85},
                ],
            },
        )
        hdr = _login(client, "off_admin", "pw")
        client.post(
            "/api/v1/integration/webhooks",
            headers=hdr,
            json={"name": "Broken HMS", "target_url": "https://down.hospital.local/hook", "signing_secret": "sec"},
        )

        # Even though hospital software is completely down, emergency triage, queue & dispatch succeed normally!
        sim = client.post(
            "/calls/simulate",
            headers=hdr,
            json={
                "phone_number": "+919811112222",
                "original_text": "Major accident victim unconscious and bleeding",
                "english_text": "Major accident victim unconscious and bleeding",
                "lat": 18.522,
                "lon": 73.852,
            },
        )
        assert sim.status_code == 200
        inc_id = sim.json()["incident"]["incident_id"]
        assert sim.json()["incident"]["urgency_level"] == "Critical"

        disp = client.post(
            f"/incidents/{inc_id}/dispatch",
            headers=hdr,
            json={"ambulance_id": "AMB-OFF-01", "dispatcher_name": "Dispatcher Offline Check"},
        )
        assert disp.status_code == 200
        assert disp.json()["ambulance"]["availability"] is False

        # Background webhook records failed status & raises non-blocking alert without breaking triage!
        deadline = time.time() + 2.0
        deliveries = []
        while time.time() < deadline:
            deliveries = client.get("/api/v1/integration/webhooks/deliveries", headers=hdr).json()["deliveries"]
            if deliveries and deliveries[0]["status"] == "failed":
                break
            time.sleep(0.05)

        assert deliveries and deliveries[0]["status"] == "failed"
        assert "503" in deliveries[0]["last_error"]
        alerts = client.get("/alerts", headers=hdr).json()["alerts"]
        assert any(a["source"] == "webhook" for a in alerts)
