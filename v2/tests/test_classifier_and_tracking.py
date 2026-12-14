"""Tests for Pages 4-6 Classifier, Strict Queue Key, 100-Call Dispatch, ETA Range, 108 Escalation & Private Tracking."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.dispatch_service import estimate_eta_range, sort_queue_items
from app.main import create_app
from app.repository import AmbulanceAlreadyAssignedError, IncidentAlreadyDispatchedError, SQLiteTriageRepository
from app.scoring import classify


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        audio_output_dir=tmp_path / "audio",
        sqlite_db_path=tmp_path / "spec_pages4_6.db",
        exotel_enable_greeting=False,
        sarvam_enable_live_stt=False,
        followup_auto_enabled=False,
    )


def test_classify_levels_and_llm_raise_only() -> None:
    """Spec Page 4: classify() assigns levels 1-4 and LLM may only lower level number (raise urgency)."""
    assert classify(["UNCONSCIOUS"]) == 1
    assert classify(["CHEST_PAIN"]) == 2
    assert classify(["SUSPECTED_FRACTURE"]) == 3
    assert classify([], unclear=True) == 3
    assert classify(["MINOR_COMPLAINT"]) == 4

    # LLM can raise urgency (4 -> 2) but never lower urgency (1 -> 3)
    assert classify(["MINOR_COMPLAINT"], llm_level=2) == 2
    assert classify(["NOT_BREATHING"], llm_level=3) == 1


def test_registered_level2_beats_older_unregistered_level2() -> None:
    """Required test (Spec Page 5): registered level 2 caller beats unregistered level 2 who waited longer."""
    unreg_older_l2 = {
        "incident_id": "INC-UNREG-L2-OLD",
        "medical_level": 2,
        "medical_score": 84,
        "priority_customer": False,
        "waiting_since": "2026-12-13T10:00:00+00:00",
    }
    reg_newer_l2 = {
        "incident_id": "INC-REG-L2-NEW",
        "medical_level": 2,
        "medical_score": 82,
        "priority_customer": True,
        "waiting_since": "2026-12-13T10:15:00+00:00",
    }
    ordered = sort_queue_items([unreg_older_l2, reg_newer_l2])
    assert [x["incident_id"] for x in ordered] == ["INC-REG-L2-NEW", "INC-UNREG-L2-OLD"]


def test_unregistered_level1_beats_registered_levels_2_3_4() -> None:
    """Required test (Spec Page 5): unregistered level 1 beats every registered level 2, 3, and 4 caller."""
    reg_l2 = {
        "incident_id": "INC-REG-L2",
        "medical_level": 2,
        "medical_score": 85,
        "priority_customer": True,
        "waiting_since": "2026-12-13T09:00:00+00:00",
    }
    reg_l3 = {
        "incident_id": "INC-REG-L3",
        "medical_level": 3,
        "medical_score": 58,
        "priority_customer": True,
        "waiting_since": "2026-12-13T09:01:00+00:00",
    }
    reg_l4 = {
        "incident_id": "INC-REG-L4",
        "medical_level": 4,
        "medical_score": 20,
        "priority_customer": True,
        "waiting_since": "2026-12-13T09:02:00+00:00",
    }
    unreg_l1 = {
        "incident_id": "INC-UNREG-L1",
        "medical_level": 1,
        "medical_score": 95,
        "priority_customer": False,
        "waiting_since": "2026-12-13T10:30:00+00:00",
    }
    ordered = sort_queue_items([reg_l4, reg_l2, reg_l3, unreg_l1])
    assert [x["incident_id"] for x in ordered] == [
        "INC-UNREG-L1",
        "INC-REG-L2",
        "INC-REG-L3",
        "INC-REG-L4",
    ]


def test_hundred_waiting_calls_and_five_ambulances_never_double_assign(tmp_path: Path) -> None:
    """Required test (Spec Page 5): 100 waiting calls and 5 ambulances never produce a double assignment."""
    repo = SQLiteTriageRepository(tmp_path / "100calls.db")
    base_time = datetime(2026, 12, 13, 10, 0, 0, tzinfo=timezone.utc)

    for i in range(100):
        cid = f"C100-{i:03d}"
        repo.sync_call_and_incident(
            call_id=cid,
            phone_number=f"+91970000{i:04d}",
            start_time=(base_time + timedelta(seconds=i)).isoformat(),
            status="CLOSED",
            original_transcript="Accident chest pain",
            english_transcript="Accident chest pain",
            flags=[],
            detected_language="en-IN",
            output_wav_path=None,
            symptoms=["UNCONSCIOUS"] if i % 10 == 0 else ["CHEST_PAIN"],
            score=94 if i % 10 == 0 else 82,
            reasons=["Test symptom"],
            red_flag_override=(i % 10 == 0),
            needs_human_review=False,
            priority_customer=(i % 5 == 0),
        )

    queue = repo.list_queue()
    assert len(queue) == 100
    # Top items must all be Level 1 (red flags) before Level 2
    assert all(item["medical_level"] == 1 for item in queue[:10])

    ambulances = [a["id"] for a in repo.list_ambulances()]
    assert len(ambulances) == 5

    # Hammer dispatch with 100 concurrent attempts fighting over 5 ambulances
    assigned_pairs: list[tuple[str, str]] = []

    def try_dispatch(idx: int) -> None:
        inc_id = queue[idx]["incident_id"]
        amb_id = ambulances[idx % len(ambulances)]
        try:
            res = repo.confirm_dispatch(
                incident_id=inc_id,
                ambulance_id=amb_id,
                dispatcher_name=f"Disp-{idx % 3}",
            )
            assigned_pairs.append((res["incident"]["incident_id"], res["ambulance"]["id"]))
        except (AmbulanceAlreadyAssignedError, IncidentAlreadyDispatchedError):
            pass

    with ThreadPoolExecutor(max_workers=20) as pool:
        list(pool.map(try_dispatch, range(100)))

    assigned_ambs = [amb for _, amb in assigned_pairs]
    assigned_incs = [inc for inc, _ in assigned_pairs]
    assert len(assigned_ambs) == len(set(assigned_ambs)) <= 5
    assert len(assigned_incs) == len(set(assigned_incs)) <= 5
    repo.close()


def test_eta_range_108_escalation_confirm_cancel_and_expiring_tracking_link(tmp_path: Path) -> None:
    """Verify ETA ranges, 108 escalation on 0 free units, human cancel confirmation, and expiring /track/{token}."""
    r1 = estimate_eta_range(travel_minutes=12, queue_position=1, free_ambulances=3, uncertain_location=False)
    assert "to" in r1["eta_range"]
    r2 = estimate_eta_range(travel_minutes=12, queue_position=8, free_ambulances=0, total_ambulances=5, uncertain_location=True)
    assert r2["eta_max_minutes"] > r1["eta_max_minutes"]

    app = create_app(_settings(tmp_path))
    with TestClient(app) as client:
        sim = client.post(
            "/calls/simulate",
            json={
                "phone_number": "+919855511122",
                "original_text": "Patient unconscious heavy bleeding!",
                "english_text": "Patient unconscious heavy bleeding!",
                "lat": 18.5204,
                "lon": 73.8567,
            },
        ).json()
        inc_id = sim["incident"]["incident_id"]
        assert sim["incident"]["medical_level"] == 1
        assert "to" in sim["incident"]["eta_range"]

        # Create private tracking link and verify HTML + JSON
        trk = client.post(f"/incidents/{inc_id}/tracking-link", json={"ttl_seconds": 600}).json()
        page = client.get(f"/track/{trk['token']}")
        assert page.status_code == 200
        assert "Triage Central Live Tracker" in page.text
        assert client.get(f"/track/{trk['token']}/json").status_code == 200

        # Expired token returns 410 Gone
        repo = app.state.repository
        repo._conn.execute(
            "UPDATE tracking_tokens SET expires_at = ? WHERE token = ?",
            ((datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(), trk["token"]),
        )
        repo._conn.commit()
        assert client.get(f"/track/{trk['token']}").status_code == 410
        assert client.get(f"/track/{trk['token']}/json").status_code == 410

        # Human cancellation confirmation requires dispatcher_name and audits
        assert client.post(f"/incidents/{inc_id}/confirm-cancel", json={"dispatcher_name": "Disp A"}).status_code == 200

        # Exhaust all 5 ambulances -> verify Level 1/2 waiting call triggers escalate_108 alert
        for idx, amb in enumerate(client.get("/ambulances").json()["ambulances"]):
            other = client.post(
                "/calls/simulate",
                json={"phone_number": f"+91986660000{idx}", "original_text": "Chest pain"},
            ).json()["incident"]["incident_id"]
            client.post(f"/incidents/{other}/dispatch", json={"ambulance_id": amb["id"], "dispatcher_name": "Disp A"})

        wait_crit = client.post(
            "/calls/simulate",
            json={"phone_number": "+919877788899", "original_text": "Not breathing unconscious"},
        ).json()["incident"]
        assert wait_crit["escalate_108"] is True

        reclass = client.post("/queue/reclassify").json()
        assert reclass["escalated_108_count"] >= 1
        alerts = client.get("/alerts").json()["alerts"]
        assert any(a["source"] == "escalation_108" for a in alerts)
