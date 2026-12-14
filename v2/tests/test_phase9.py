"""Phase 9 tests: Exotel DLT SMS API, templates, background asyncio queue, retries, and webhooks."""

from __future__ import annotations

import asyncio
from pathlib import Path
import time

from fastapi.testclient import TestClient
import httpx
import pytest

from app.config import Settings
from app.main import create_app
from app.sms_service import (
    SmsSendResult,
    default_exotel_sms_sender,
    render_sms_template,
)


def _phase9_settings(tmp_path: Path, **overrides) -> Settings:
    defaults = {
        "sqlite_db_path": tmp_path / "phase9.db",
        "audio_output_dir": tmp_path / "audio",
        "sarvam_enable_live_stt": False,
        "gemini_enable_llm_scoring": False,
        "enforce_access_control": False,
        "followup_auto_enabled": False,
        "sms_max_retries": 1,
        "sms_retry_backoff_s": 0.01,
    }
    defaults.update(overrides)
    return Settings(**defaults)


def _wait_for_sms_done(client: TestClient, incident_id: str, sms_id: str, timeout_s: float = 3.0) -> dict:
    """Poll /sms/messages until a queued background SMS settles on simulated/sent/delivered/failed."""
    deadline = time.monotonic() + timeout_s
    last_row: dict = {}
    while time.monotonic() < deadline:
        rows = client.get(f"/sms/messages?incident_id={incident_id}").json()["messages"]
        match = next((r for r in rows if r["id"] == sms_id), None)
        if match is not None:
            last_row = match
            if match["status"] not in ("queued", "sending", "retrying"):
                return match
        time.sleep(0.03)
    raise AssertionError(f"SMS {sms_id} did not settle within {timeout_s}s: {last_row}")


def test_dlt_templates_render_and_exotel_http_request_format(tmp_path: Path, monkeypatch) -> None:
    """Verify all 4 spec templates render and Exotel DLT HTTP API request fields match docs."""
    d_body = render_sms_template("dispatched", range="10 to 20 minutes", link="https://tc.in/track/abc")
    assert "Estimated arrival: 10 to 20 minutes" in d_body
    assert "Track: https://tc.in/track/abc" in d_body

    w_body = render_sms_template("waiting", count=2, range="30 to 40 minutes")
    assert "Ambulances free now: 2" in w_body
    assert "30 to 40 minutes" in w_body
    assert "call 108" in w_body

    e_body = render_sms_template("estimate_changed", range="45 to 55 minutes", link="https://tc.in/track/abc")
    assert "changed to 45 to 55 minutes" in e_body

    t_body = render_sms_template("tracking_link", link="https://tc.in/track/abc")
    assert "https://tc.in/track/abc" in t_body

    captured: dict = {}

    class _FakeResp:
        content = b'{"SMSMessage":{"Sid":"EX-SMS-9911","Status":"queued"}}'

        def raise_for_status(self):
            return None

        def json(self):
            return {"SMSMessage": {"Sid": "EX-SMS-9911", "Status": "queued"}}

    class _FakeAsyncClient:
        def __init__(self, timeout=12.0):
            captured["timeout"] = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, auth=None, data=None):
            captured["url"] = url
            captured["auth"] = auth
            captured["data"] = dict(data)
            return _FakeResp()

    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)

    cfg = _phase9_settings(
        tmp_path,
        exotel_account_sid="triagecentral1",
        exotel_api_key="key123",
        exotel_api_token="tok456",
        exotel_subdomain="api.in.exotel.com",
        exotel_sender_id="TRGCNT",
        dlt_entity_id="110199999999999",
        dlt_template_dispatched_id="120717000000001",
    )
    res = asyncio.run(
        default_exotel_sms_sender(
            cfg,
            {
                "template_key": "dispatched",
                "to_phone": "+919822011223",
                "body": d_body,
            },
            status_callback_url="https://tc.in/sms/status-callback",
        )
    )
    assert res.ok is True
    assert res.provider_message_id == "EX-SMS-9911"
    assert captured["url"] == "https://api.in.exotel.com/v1/Accounts/triagecentral1/Sms/send.json"
    assert captured["auth"] == ("key123", "tok456")
    assert captured["data"]["From"] == "TRGCNT"
    assert captured["data"]["To"] == "+919822011223"
    assert captured["data"]["DltEntityId"] == "110199999999999"
    assert captured["data"]["DltTemplateId"] == "120717000000001"
    assert captured["data"]["StatusCallback"] == "https://tc.in/sms/status-callback"


def test_mock_sender_used_while_dlt_pending_on_dispatch(tmp_path: Path) -> None:
    """When DLT IDs are missing, dispatch queues SMS cleanly and mock sender simulates delivery."""
    app = create_app(_phase9_settings(tmp_path))
    with TestClient(app) as client:
        sim = client.post(
            "/calls/simulate",
            json={
                "phone_number": "+919822000111",
                "english_text": "Patient collapsed unconscious after crash",
                "landmark": "FC Road",
            },
        ).json()
        inc_id = sim["incident"]["incident_id"]

        disp = client.post(
            f"/incidents/{inc_id}/dispatch",
            json={"dispatcher_name": "Aditya", "ambulance_id": "AMB-108-ALS-01"},
        )
        assert disp.status_code == 200
        sms_job = disp.json()["sms_job"]
        assert sms_job["template_key"] == "dispatched"
        assert sms_job["status"] == "queued"

        sms_id = sms_job["id"]

        settled = _wait_for_sms_done(client, inc_id, sms_id)
        assert settled["status"] == "simulated"
        assert settled["provider_message_id"].startswith("MOCK-SMS-")
        assert "/track/" in settled["body"]


def test_background_sms_never_delays_dispatch_and_handles_callbacks(tmp_path: Path) -> None:
    """Slow SMS provider must not block dispatch response; status callback updates delivery & alerts."""
    sent_jobs: list[dict] = []

    async def slow_sender(job: dict) -> SmsSendResult:
        sent_jobs.append(job)
        await asyncio.sleep(0.18)
        return SmsSendResult(ok=True, status="sent", provider_message_id=f"EXO-{job['id']}")

    app = create_app(_phase9_settings(tmp_path), sms_sender=slow_sender)
    with TestClient(app) as client:
        sim = client.post(
            "/calls/simulate",
            json={
                "phone_number": "+919811223344",
                "english_text": "Severe chest pain near Station",
                "landmark": "Pune Station",
            },
        ).json()
        inc_id = sim["incident"]["incident_id"]

        t0 = time.monotonic()
        disp = client.post(
            f"/incidents/{inc_id}/dispatch",
            json={"dispatcher_name": "Aditya", "ambulance_id": "AMB-108-ALS-02"},
        )
        elapsed = time.monotonic() - t0
        assert disp.status_code == 200
        assert elapsed < 0.12
        sms_id = disp.json()["sms_job"]["id"]

        settled = _wait_for_sms_done(client, inc_id, sms_id)
        assert len(sent_jobs) == 1
        assert settled["status"] == "sent"
        provider_sid = settled["provider_message_id"]
        assert provider_sid == f"EXO-{sms_id}"

        # Delivery callback -> delivered
        cb_ok = client.post(
            "/sms/status-callback",
            data={"SmsSid": provider_sid, "Status": "delivered"},
        )
        assert cb_ok.status_code == 200
        assert cb_ok.json()["sms"]["status"] == "delivered"

        # Queue another waiting SMS and simulate provider delivery failure via callback
        wait_res = client.post(
            "/sms/send",
            json={"incident_id": inc_id, "template_key": "waiting"},
        )
        assert wait_res.status_code == 200
        wait_id = wait_res.json()["sms"]["id"]
        _wait_for_sms_done(client, inc_id, wait_id)
        wait_sid = f"EXO-{wait_id}"

        cb_fail = client.post(
            "/sms/status-callback",
            json={"Sid": wait_sid, "Status": "undelivered", "ErrorMessage": "DND blocked"},
        )
        assert cb_fail.status_code == 200
        assert cb_fail.json()["sms"]["status"] == "failed"

        alerts = client.get("/alerts").json()["alerts"]
        assert any(a["source"] == "sms" and "DND blocked" in a["detail"] for a in alerts)


def test_sms_failure_retries_alerts_dispatcher_and_allows_manual_retry(tmp_path: Path) -> None:
    """Transient failures retry; exhausted failures alert dashboard; manual retry recovers."""
    should_fail = {"flag": True}
    attempt_counter = {"count": 0}

    async def flaky_sender(job: dict) -> SmsSendResult:
        attempt_counter["count"] += 1
        if should_fail["flag"]:
            return SmsSendResult(ok=False, status="failed", provider_message_id="", error="503 Gateway Timeout")
        return SmsSendResult(ok=True, status="sent", provider_message_id=f"RECOVERED-{job['id']}")

    app = create_app(
        _phase9_settings(tmp_path, sms_max_retries=2, sms_retry_backoff_s=0.01),
        sms_sender=flaky_sender,
    )
    with TestClient(app) as client:
        sim = client.post(
            "/calls/simulate",
            json={
                "phone_number": "+919765432100",
                "english_text": "High fever and fracture pain",
                "landmark": "Kothrud",
            },
        ).json()
        inc_id = sim["incident"]["incident_id"]

        res = client.post(
            "/sms/send",
            json={"incident_id": inc_id, "template_key": "tracking_link"},
        )
        assert res.status_code == 200
        sms_id = res.json()["sms"]["id"]

        settled_fail = _wait_for_sms_done(client, inc_id, sms_id)
        # 1 initial + 2 retries = 3 attempts
        assert attempt_counter["count"] == 3
        assert settled_fail["status"] == "failed"
        assert settled_fail["attempts"] == 3
        assert "503 Gateway Timeout" in settled_fail["last_error"]

        alerts = client.get("/alerts").json()["alerts"]
        assert any(a["source"] == "sms" and "503 Gateway Timeout" in a["detail"] for a in alerts)

        # Provider recovers -> dispatcher clicks Retry
        should_fail["flag"] = False
        retry_res = client.post(f"/sms/messages/{sms_id}/retry")
        assert retry_res.status_code == 200
        settled_ok = _wait_for_sms_done(client, inc_id, sms_id)
        assert settled_ok["status"] == "sent"
        assert settled_ok["provider_message_id"] == f"RECOVERED-{sms_id}"
