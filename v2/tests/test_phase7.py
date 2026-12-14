"""Phase 7 tests: Dispatcher Auth, Simulated Full Call Flow, WAV Audio, and React Dashboard SPA."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        audio_output_dir=tmp_path / "audio",
        sqlite_db_path=tmp_path / "phase7.db",
        dispatcher_username="dispatcher",
        dispatcher_password="secret-demo-password",
        auth_secret="phase7-test-signing-key",
    )


def test_dispatcher_auth_login_me_and_logout(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path))
    with TestClient(app) as client:
        bad = client.post("/auth/login", json={"username": "dispatcher", "password": "wrong"})
        assert bad.status_code == 401

        unauth = client.get("/auth/me")
        assert unauth.status_code == 401

        ok = client.post(
            "/auth/login",
            json={"username": "dispatcher", "password": "secret-demo-password"},
        )
        assert ok.status_code == 200
        body = ok.json()
        token = body["access_token"]
        assert body["user"]["username"] == "dispatcher"

        me = client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert me.status_code == 200
        assert me.json()["user"]["role"] == "Dispatcher"

        out = client.post("/auth/logout")
        assert out.status_code == 200


def test_full_call_handling_flow_through_dashboard_endpoints(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path))
    with TestClient(app) as client:
        health = client.get("/health").json()
        assert health["phase"] >= 7

        # 1. Simulate a critical emergency call (full end-to-end ingestion -> scoring -> DB)
        sim = client.post(
            "/calls/simulate",
            json={
                "phone_number": "+919822011223",
                "language_code": "hi-IN",
                "original_text": "सीने में तेज दर्द और सांस लेने में तकलीफ",
                "english_text": "Severe chest pain and breathing difficulty near FC Road Signal",
                "confidence": 0.94,
                "duration_seconds": 1.8,
                "landmark": "FC Road Signal, Pune",
            },
        )
        assert sim.status_code == 200
        sim_data = sim.json()
        call_id = sim_data["call_id"]
        inc_id = sim_data["incident"]["incident_id"]
        assert sim_data["call"]["urgency_score"] >= 80
        assert sim_data["call"]["detected_language"] == "hi-IN"

        # 2. Verify captured WAV audio stream endpoint works
        audio_res = client.get(f"/calls/{call_id}/audio")
        assert audio_res.status_code == 200
        assert audio_res.headers["content-type"].startswith("audio/wav")
        assert audio_res.content[:4] == b"RIFF"

        # 3. Verify call is visible in Priority Queue
        queue_res = client.get("/queue")
        assert queue_res.status_code == 200
        items = queue_res.json()["items"]
        assert any(i["incident_id"] == inc_id for i in items)

        # 4. Generate location-sharing SMS link and submit caller GPS coordinates
        link_res = client.post(f"/calls/{call_id}/location-link")
        assert link_res.status_code == 200
        tok = link_res.json()["token"]

        gps_res = client.post(
            f"/share-location/{tok}",
            json={"lat": 18.5284, "lon": 73.8415, "landmark": "Near Fergusson College Gate"},
        )
        assert gps_res.status_code == 200
        inc_after_loc = client.get(f"/incidents/{inc_id}").json()
        assert inc_after_loc["lat"] == 18.5284
        nearest_amb = inc_after_loc["nearest_ambulance"]
        assert nearest_amb is not None

        # 5. Dispatcher overrides urgency score with audit reason
        ovr_res = client.post(
            f"/incidents/{inc_id}/override",
            json={
                "new_score": 97,
                "reason": "Caller reports patient turning blue",
                "dispatcher_name": "Dispatcher A",
            },
        )
        assert ovr_res.status_code == 200
        assert ovr_res.json()["incident"]["medical_score"] == 97

        # 6. Human dispatcher confirms ambulance dispatch
        disp_res = client.post(
            f"/incidents/{inc_id}/dispatch",
            json={
                "ambulance_id": nearest_amb["id"],
                "dispatcher_name": "Dispatcher A",
            },
        )
        assert disp_res.status_code == 200
        assert disp_res.json()["incident"]["status"] == "DISPATCHED"
        assert disp_res.json()["incident"]["assigned_ambulance_id"] == nearest_amb["id"]

        # 7. Audit log captured all key transitions
        logs = client.get("/audit-logs").json()["logs"]
        actions = {log["action"] for log in logs}
        assert "SCORE_OVERRIDDEN" in actions
        assert "DISPATCH_CONFIRMED" in actions
        assert "LOCATION_UPDATED" in actions


def test_silent_simulated_call_routes_to_human_review(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path))
    with TestClient(app) as client:
        res = client.post(
            "/calls/simulate",
            json={
                "phone_number": "+919988776655",
                "language_code": "en-IN",
                "silent": True,
                "duration_seconds": 0.25,
                "confidence": 0.35,
            },
        )
        assert res.status_code == 200
        call = res.json()["call"]
        assert call["needs_human_review"] is True
        assert "silent_or_short_call" in call["filter_flags"]
        assert "human_review_required" in call["filter_flags"]


def test_dashboard_root_serves_react_bundle(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path))
    with TestClient(app) as client:
        res = client.get("/")
        assert res.status_code == 200
        assert "text/html" in res.headers["content-type"]
        assert "Triage Central" in res.text
        dist_index = Path(__file__).resolve().parent.parent / "frontend" / "dist" / "index.html"
        if dist_index.is_file():
            assert 'id="root"' in res.text
