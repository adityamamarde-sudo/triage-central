"""Phase 6 tests: Location sharing link, landmark/manual entry, queue ranking, and atomic dispatch."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import socket
from typing import Any

from fastapi.testclient import TestClient
import httpx
import pytest
import uvicorn

from app.config import Settings
from app.dispatch_service import compute_queue_position_score, sort_queue_items
from app.main import create_app
from app.repository import SQLiteTriageRepository
from app.sarvam_client import SarvamLiveSession
from scripts.stream_wav_exotel import generate_synthetic_wav, stream_wav_file


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        audio_output_dir=tmp_path / "captured",
        sqlite_db_path=tmp_path / "test_p6.db",
        database_url="",
        sarvam_enable_live_stt=False,
        exotel_enable_greeting=False,
    )


def _create_call_via_ws(client: TestClient, call_sid: str, phone: str, *, priority: bool = False) -> None:
    with client.websocket_connect("/ws/exotel") as ws:
        ws.send_json({"event": "connected", "protocol": "CallStream", "version": "1.0.0"})
        ws.send_json(
            {
                "event": "start",
                "sequence_number": "1",
                "stream_sid": f"MZ_{call_sid}",
                "start": {
                    "stream_sid": f"MZ_{call_sid}",
                    "call_sid": call_sid,
                    "from": phone,
                    "custom_parameters": {"priority_customer": "true" if priority else "false"},
                },
            }
        )
        ws.send_json(
            {
                "event": "stop",
                "sequence_number": "2",
                "stream_sid": f"MZ_{call_sid}",
                "stop": {"call_sid": call_sid, "reason": "callended"},
            }
        )
        ws.receive()


def test_location_link_sms_manual_entry_and_nearest_ambulance(tmp_path: Path) -> None:
    """Verify caller location link, HTML share page, manual entry, and nearest ambulance."""
    app = create_app(_make_settings(tmp_path))
    with TestClient(app) as client:
        _create_call_via_ws(client, "CA_LOC_01", "+919800001234")

        # 1. Request location-sharing link for caller
        link_resp = client.post("/calls/CA_LOC_01/location-link")
        assert link_resp.status_code == 200
        link_data = link_resp.json()
        token = link_data["token"]
        incident_id = link_data["incident_id"]
        assert link_data["sms_status"] == "simulated"
        assert f"/share-location/{token}" in link_data["share_url"]

        # 2. Caller opens the mobile location-sharing page
        page = client.get(f"/share-location/{token}")
        assert page.status_code == 200
        assert "Share My Current GPS Location" in page.text

        # 3. Caller shares GPS coordinates near Deccan (18.5196, 73.8419)
        submit = client.post(
            f"/share-location/{token}",
            json={"lat": 18.5190, "lon": 73.8415, "landmark": "Near Deccan Bus Stop"},
        )
        assert submit.status_code == 200
        inc = submit.json()["incident"]
        assert inc["location_source"] == "gps_link"
        assert inc["landmark"] == "Near Deccan Bus Stop"
        assert inc["nearest_ambulance"]["id"] == "AMB-108-ALS-02"
        assert inc["nearest_ambulance"]["distance_km"] < 0.2

        # 4. Manual dispatcher entry shifts coordinates near Hadapsar -> suggests Cardiac Unit 04
        manual = client.post(
            f"/incidents/{incident_id}/location",
            json={
                "lat": 18.5085,
                "lon": 73.9260,
                "location_text": "Solapur Highway, Hadapsar",
                "landmark": "Opposite Noble Hospital",
                "dispatcher_name": "Aditya M.",
            },
        )
        assert manual.status_code == 200
        m_inc = manual.json()["incident"]
        assert m_inc["location_source"] == "manual"
        assert m_inc["nearest_ambulance"]["id"] == "AMB-108-CARD-04"


def test_priority_queue_separates_wait_time_and_priority_tie_breaks_only() -> None:
    """Verify wait time raises queue position without mutating medical score; priority ties only."""
    # Higher medical score always beats priority customer with lower medical score
    low_priority_cust = {
        "incident_id": "INC-1",
        "medical_score": 50,
        "priority_customer": True,
        "waiting_since": "2026-12-13T10:00:00+00:00",
        "queue_position_score": compute_queue_position_score(medical_score=50, waiting_seconds=120),
    }
    high_normal_cust = {
        "incident_id": "INC-2",
        "medical_score": 80,
        "priority_customer": False,
        "waiting_since": "2026-12-13T10:02:00+00:00",
        "queue_position_score": compute_queue_position_score(medical_score=80, waiting_seconds=5),
    }
    ordered = sort_queue_items([low_priority_cust, high_normal_cust])
    assert [x["incident_id"] for x in ordered] == ["INC-2", "INC-1"]
    assert low_priority_cust["medical_score"] == 50  # unchanged

    # Equal medical urgency & wait -> priority_customer=True wins the tie
    eq_standard = {
        "incident_id": "INC-STD",
        "medical_score": 82,
        "priority_customer": False,
        "waiting_since": "2026-12-13T10:00:00+00:00",
        "queue_position_score": compute_queue_position_score(medical_score=82, waiting_seconds=10),
    }
    eq_priority = {
        "incident_id": "INC-PRI",
        "medical_score": 82,
        "priority_customer": True,
        "waiting_since": "2026-12-13T10:01:00+00:00",
        "queue_position_score": compute_queue_position_score(medical_score=82, waiting_seconds=10),
    }
    tie_ordered = sort_queue_items([eq_standard, eq_priority])
    assert [x["incident_id"] for x in tie_ordered] == ["INC-PRI", "INC-STD"]


def test_dispatch_confirmation_and_double_assignment_prevention(tmp_path: Path) -> None:
    """Done when: dispatcher confirms dispatch and one ambulance cannot be assigned twice."""
    app = create_app(_make_settings(tmp_path))
    with TestClient(app) as client:
        _create_call_via_ws(client, "CA_DISP_1", "+919800001001")
        _create_call_via_ws(client, "CA_DISP_2", "+919800001002")

        inc1 = client.get("/incidents/CA_DISP_1").json()["incident_id"]
        inc2 = client.get("/incidents/CA_DISP_2").json()["incident_id"]

        # Safety Rule 2: dispatcher_name is required
        no_human = client.post(
            f"/incidents/{inc1}/dispatch",
            json={"ambulance_id": "AMB-108-ALS-02"},
        )
        assert no_human.status_code == 422

        # Dispatcher confirms dispatch of AMB-108-ALS-02 to inc1
        ok = client.post(
            f"/incidents/{inc1}/dispatch",
            json={"ambulance_id": "AMB-108-ALS-02", "dispatcher_name": "Aditya M."},
        )
        assert ok.status_code == 200
        assert ok.json()["incident"]["status"] == "DISPATCHED"
        assert ok.json()["ambulance"]["availability"] is False
        assert ok.json()["ambulance"]["assigned_incident_id"] == inc1

        # Second attempt to assign the SAME ambulance to inc2 MUST fail with 409 Conflict!
        double = client.post(
            f"/incidents/{inc2}/dispatch",
            json={"ambulance_id": "AMB-108-ALS-02", "dispatcher_name": "Aditya M."},
        )
        assert double.status_code == 409

        # Queue now suggests the next nearest FREE ambulance (not AMB-108-ALS-02)
        client.post(f"/incidents/{inc2}/location", json={"lat": 18.5196, "lon": 73.8419})
        inc2_detail = client.get(f"/incidents/{inc2}").json()
        assert inc2_detail["nearest_ambulance"]["id"] != "AMB-108-ALS-02"
        assert inc2_detail["nearest_ambulance"]["availability"] is True

        # Audit log recorded the dispatch confirmation
        logs = client.get("/audit-logs").json()["logs"]
        assert any(l["action"] == "DISPATCH_CONFIRMED" and l["actor"] == "Aditya M." for l in logs)


@pytest.mark.asyncio
async def test_concurrent_dispatch_race_never_double_assigns_ambulance(tmp_path: Path) -> None:
    """Two simultaneous dispatch requests for the same ambulance allow only one winner."""
    repo = SQLiteTriageRepository(db_path=tmp_path / "race.db")
    for cid, phone in (("CA_RACE_1", "+919800002001"), ("CA_RACE_2", "+919800002002")):
        repo.sync_call_and_incident(
            call_id=cid,
            phone_number=phone,
            start_time="2026-12-13T12:00:00+00:00",
            status="CLOSED",
            original_transcript="Chest pain emergency",
            english_transcript="Chest pain emergency",
            flags=[],
            detected_language="en-IN",
            output_wav_path=None,
            symptoms=["CHEST_PAIN"],
            score=84,
            reasons=["High (84): CHEST_PAIN"],
            red_flag_override=True,
            needs_human_review=False,
        )

    app = create_app(_make_settings(tmp_path), repository=repo)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    serve_task = asyncio.create_task(server.serve())

    try:
        while not server.started:
            await asyncio.sleep(0.02)

        async with httpx.AsyncClient() as client:
            r1, r2 = await asyncio.gather(
                client.post(
                    f"http://127.0.0.1:{port}/incidents/INC-CA_RACE_1/dispatch",
                    json={"ambulance_id": "AMB-108-ALS-01", "dispatcher_name": "Op1"},
                ),
                client.post(
                    f"http://127.0.0.1:{port}/incidents/INC-CA_RACE_2/dispatch",
                    json={"ambulance_id": "AMB-108-ALS-01", "dispatcher_name": "Op2"},
                ),
            )
        codes = sorted([r1.status_code, r2.status_code])
        assert codes == [200, 409]
    finally:
        server.should_exit = True
        await serve_task
        repo.close()


def test_database_failure_alerts_dashboard_and_routes_to_human(tmp_path: Path) -> None:
    """Safety Rule 4: DB failure alerts /alerts and marks call needs_human_review without dropping."""

    class _BrokenRepo:
        def sync_call_and_incident(self, **kwargs):
            raise RuntimeError("Simulated Postgres outage")

        def list_queue(self, **kwargs):
            raise RuntimeError("Simulated Postgres outage")

    app = create_app(_make_settings(tmp_path), repository=_BrokenRepo())
    with TestClient(app) as client:
        _create_call_via_ws(client, "CA_DB_FAIL", "+919800003333")
        call = client.get("/calls/CA_DB_FAIL").json()
        assert call["closed_cleanly"] is True
        assert call["needs_human_review"] is True
        assert "Database error" in call["human_alert"]

        alerts = client.get("/alerts").json()["alerts"]
        assert any(a["source"] == "database" and a["call_id"] == "CA_DB_FAIL" for a in alerts)

        q = client.get("/queue")
        assert q.status_code == 503
