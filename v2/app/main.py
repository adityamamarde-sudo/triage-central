"""FastAPI server for Exotel, Sarvam STT/TTS, 7-layer triage, dispatch, Dashboard, DLT SMS & AI Voice Callbacks (Phases 1-10)."""

from __future__ import annotations

import asyncio
import base64
import binascii
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import hmac
import io
import json
import logging
import math
from pathlib import Path
import struct
from typing import Any, Callable
import uuid
import wave

from fastapi import Body, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError

from app.auth import create_session_token, verify_session_token
from app.config import Settings, get_settings
from app.dispatch_service import extract_landmark_hint, send_location_sms
from app.followup_service import (
    FollowupCallerFn,
    FollowupCallResult,
    classify_followup_outcome,
    default_exotel_followup_caller,
)
from app.storage import download_wav_from_supabase, upload_wav_to_supabase
from app.exotel_protocol import (
    ClearEvent,
    ConnectedEvent,
    DtmfEvent,
    MarkEvent,
    MediaEvent,
    StartEvent,
    StopEvent,
    encode_pcm_chunk,
    parse_exotel_event,
)
from app.filtering import compute_pcm_rms
from app.greeting import build_outbound_media_frames, load_greeting_pcm
from app.repository import (
    AmbulanceAlreadyAssignedError,
    IncidentAlreadyDispatchedError,
    NotFoundError,
    SQLiteTriageRepository,
    build_repository,
)
from app.sarvam_client import (
    SarvamConcurrencyLimiter,
    SarvamLiveSession,
    TranscriptUpdate,
    transcribe_wav_rest,
)
from app.scoring import (
    GeminiUrgencyAdvisor,
    LLMAdvisorFn,
    LLMAssessment,
)
from app.stream_session import CallStreamSession, SessionManager
from app.sms_service import (
    SmsQueueService,
    SmsSenderFn,
    is_dlt_sms_live_configured,
)
from app.callback_service import (
    CallbackDialerFn,
    CallbackDialResult,
    CallDetailsFetcherFn,
    DtmfDecision,
    ExotelUsersFetcherFn,
    TtsSynthesizerFn,
    build_bilingual_callback_parts,
    build_callback_script,
    classify_callback_speech,
    default_exotel_call_details_fetcher,
    default_exotel_callback_dialer,
    default_exotel_users_fetcher,
    detect_worsening_symptoms,
    evaluate_dtmf_action,
    get_bilingual_phrase_parts,
    get_script_phrase,
    normalize_exotel_call_status,
    synthesize_bilingual_tts_pcm,
    synthesize_sarvam_tts_pcm,
)

logger = logging.getLogger("triage_central.ws")

SarvamSessionFactory = Callable[
    [
        Settings,
        int,
        str | None,
        Callable[[TranscriptUpdate], Any],
        Callable[[str], Any],
    ],
    SarvamLiveSession,
]


def _default_sarvam_factory(
    settings: Settings,
    sample_rate: int,
    language_code: str | None,
    on_transcript: Callable[[TranscriptUpdate], Any],
    on_error: Callable[[str], Any],
) -> SarvamLiveSession:
    """Construct a default SarvamLiveSession using environment settings."""
    return SarvamLiveSession(
        settings,
        sample_rate=sample_rate,
        language_code=language_code,
        on_transcript=on_transcript,
        on_error=on_error,
    )


def _parse_sample_rate_param(raw: str | None, fallback: int) -> int:
    """Parse optional `sample-rate` query parameter from WebSocket URL."""
    if not raw:
        return fallback
    try:
        rate = int(raw)
        return rate if rate > 0 else fallback
    except ValueError:
        return fallback


def _resolve_http_base_url(request: Request, cfg: Settings) -> str:
    """Build the public https:// or http:// base URL from PUBLIC_BASE_URL or headers."""
    if cfg.public_base_url:
        return cfg.public_base_url.strip().rstrip("/")
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "http").split(",")[0].strip().lower()
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc).split(",")[0].strip()
    return f"{proto}://{host}"


def _resolve_ws_base_url(request: Request, cfg: Settings) -> str:
    """Build the public wss:// or ws:// base URL from PUBLIC_BASE_URL or ngrok headers."""
    http_base = _resolve_http_base_url(request, cfg)
    if http_base.startswith("https://"):
        return "wss://" + http_base[len("https://") :]
    if http_base.startswith("http://"):
        return "ws://" + http_base[len("http://") :]
    return http_base


def _build_location_share_html(token: str, call_id: str, existing_landmark: str) -> str:
    """Render a lightweight mobile-friendly GPS + landmark share page for callers."""
    safe_landmark = existing_landmark.replace('"', "&quot;")
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Triage Central — Share Emergency Location</title>
  <style>
    body {{ font-family: system-ui, sans-serif; background: #0f172a; color: #f8fafc; padding: 1.5rem; max-width: 480px; margin: 0 auto; }}
    .card {{ background: #1e293b; border-radius: 12px; padding: 1.25rem; border: 1px solid #334155; }}
    h1 {{ font-size: 1.25rem; margin-bottom: 0.5rem; color: #f87171; }}
    p {{ font-size: 0.92rem; color: #cbd5e1; margin-bottom: 1rem; }}
    input, button {{ width: 100%; padding: 0.75rem; border-radius: 8px; margin-top: 0.5rem; font-size: 1rem; }}
    input {{ background: #0f172a; color: #f8fafc; border: 1px solid #475569; }}
    button {{ background: #ef4444; color: white; border: none; font-weight: 700; cursor: pointer; }}
    .ok {{ color: #34d399; font-weight: 600; margin-top: 0.75rem; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>Triage Central Emergency Location</h1>
    <p>Tap below to share your live GPS location with ambulance dispatch (Call {call_id}).</p>
    <button onclick="shareGps()">Share My Current GPS Location</button>
    <p style="margin-top: 1rem;">Or type a nearby landmark / street:</p>
    <input id="landmark" type="text" placeholder="e.g. Near Deccan Bus Stop" value="{safe_landmark}" />
    <button style="background:#2563eb;" onclick="submitManual()">Send Landmark</button>
    <div id="status" class="ok"></div>
  </div>
  <script>
    async function postLoc(payload) {{
      const res = await fetch('/share-location/{token}', {{
        method: 'POST',
        headers: {{ 'Content-Type': 'application/json' }},
        body: JSON.stringify(payload)
      }});
      const data = await res.json();
      document.getElementById('status').textContent = res.ok ? 'Location received by dispatch!' : (data.detail || 'Error');
    }}
    function shareGps() {{
      if (!navigator.geolocation) {{
        document.getElementById('status').textContent = 'GPS unavailable; please enter a landmark.';
        return;
      }}
      navigator.geolocation.getCurrentPosition(
        pos => postLoc({{ lat: pos.coords.latitude, lon: pos.coords.longitude, landmark: document.getElementById('landmark').value }}),
        () => document.getElementById('status').textContent = 'Permission denied; please enter a landmark.'
      );
    }}
    function submitManual() {{
      const lm = document.getElementById('landmark').value.trim();
      if (!lm) return;
      postLoc({{ lat: 18.5204, lon: 73.8567, landmark: lm, location_text: lm }});
    }}
  </script>
</body>
</html>"""


def create_app(
    settings: Settings | None = None,
    *,
    sarvam_session_factory: SarvamSessionFactory | None = None,
    llm_advisor: LLMAdvisorFn | None = None,
    repository: Any | None = None,
    followup_caller: FollowupCallerFn | None = None,
    sms_sender: SmsSenderFn | None = None,
    callback_dialer: CallbackDialerFn | None = None,
    call_details_fetcher: CallDetailsFetcherFn | None = None,
    tts_synthesizer: TtsSynthesizerFn | None = None,
    exotel_users_fetcher: ExotelUsersFetcherFn | None = None,
    rest_stt_transcriber: Callable[[Settings, bytes], Any] | None = None,
) -> FastAPI:
    """Create and configure the Triage Central FastAPI application."""
    cfg = settings or get_settings()
    factory = sarvam_session_factory or _default_sarvam_factory
    logging.basicConfig(
        level=getattr(logging, cfg.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )

    gemini_client: GeminiUrgencyAdvisor | None = None
    active_llm_advisor: LLMAdvisorFn | None = llm_advisor
    if active_llm_advisor is None and cfg.gemini_enable_llm_scoring and cfg.gemini_api_key:
        gemini_client = GeminiUrgencyAdvisor(cfg.gemini_api_key, model=cfg.gemini_model)
        active_llm_advisor = gemini_client.assess

    repo = repository or build_repository(cfg.database_url, cfg.resolve_sqlite_path())
    owns_repo = repository is None
    pending_followup_tasks: set[asyncio.Task[Any]] = set()

    async def _default_followup(fup: dict[str, Any]) -> FollowupCallResult:
        return await default_exotel_followup_caller(cfg, fup)

    active_followup_caller: FollowupCallerFn = followup_caller or _default_followup

    async def _default_cb_dialer(cb_row: dict[str, Any]) -> CallbackDialResult:
        return await default_exotel_callback_dialer(cfg, cb_row)

    async def _default_details_fetcher(sid: str) -> dict[str, Any] | None:
        return await default_exotel_call_details_fetcher(cfg, sid)

    async def _default_tts(text: str, lang: str) -> tuple[bytes, str]:
        return await synthesize_sarvam_tts_pcm(cfg, text, lang)

    async def _default_users_fetcher() -> list[dict[str, Any]]:
        return await default_exotel_users_fetcher(cfg)

    active_callback_dialer: CallbackDialerFn = callback_dialer or _default_cb_dialer
    active_details_fetcher: CallDetailsFetcherFn = call_details_fetcher or _default_details_fetcher
    active_tts_synthesizer: TtsSynthesizerFn = tts_synthesizer or _default_tts
    active_users_fetcher: ExotelUsersFetcherFn = exotel_users_fetcher or _default_users_fetcher

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        sms_queue.start()
        yield
        await sms_queue.stop()
        for task in list(pending_followup_tasks):
            task.cancel()
        if pending_followup_tasks:
            await asyncio.gather(*list(pending_followup_tasks), return_exceptions=True)
        if gemini_client is not None:
            await gemini_client.close()
        if owns_repo and hasattr(repo, "close"):
            repo.close()

    app = FastAPI(
        title="Triage Central — Exotel + Sarvam + Dispatch Server",
        version="0.10.0",
        lifespan=lifespan,
    )
    manager = SessionManager(
        output_dir=cfg.resolve_audio_dir(),
        default_sample_rate=cfg.default_sample_rate,
    )
    limiter = SarvamConcurrencyLimiter(cfg.sarvam_max_concurrent_streams)
    system_alerts: list[dict[str, Any]] = []
    pending_laptop_transfers: dict[str, dict[str, Any]] = {}
    pending_pstn_transfers: dict[str, str] = {}

    def _record_system_alert(source: str, detail: str, call_id: str = "") -> None:
        alert = {
            "source": source,
            "detail": detail,
            "call_id": call_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        system_alerts.append(alert)
        logger.error("SYSTEM ALERT [%s] call_id=%s: %s", source, call_id, detail)
        manager.broadcast_event({"event_type": "system.alert", **alert})

    sms_queue = SmsQueueService(
        settings=cfg,
        repository=repo,
        sender=sms_sender,
        on_update=lambda sms_row: manager.broadcast_event({"event_type": "sms.updated", "sms": sms_row}),
        on_failure=lambda sms_row: _record_system_alert(
            "sms",
            f"SMS delivery failed ({sms_row.get('template_key')}) to {sms_row.get('to_phone')}: {sms_row.get('last_error') or 'delivery error'}",
            str(sms_row.get("call_id") or ""),
        ),
    )

    app.state.settings = cfg
    app.state.session_manager = manager
    app.state.concurrency_limiter = limiter
    app.state.repository = repo
    app.state.system_alerts = system_alerts
    app.state.sms_queue = sms_queue
    app.state.pending_laptop_transfers = pending_laptop_transfers

    async def _upload_recording_if_configured(session: CallStreamSession) -> None:
        """Upload finalized WAV to Supabase Storage when configured."""
        if not session.output_wav_path or not cfg.supabase_url or not cfg.supabase_service_key:
            return
        cloud_ref = await upload_wav_to_supabase(cfg, session.output_wav_path)
        if cloud_ref:
            session.custom_parameters["cloud_audio_url"] = cloud_ref
            _sync_session_to_db(session)
            manager.broadcast_event(
                {
                    "event_type": "recording.uploaded",
                    "call_id": session.call_id,
                    "cloud_audio_url": cloud_ref,
                }
            )

    def _sync_session_to_db(session: CallStreamSession) -> None:
        """Persist current session & triage state into DB; never crash on DB error (Safety Rule 4)."""
        try:
            combined_text = f"{session.original_transcript} {session.english_transcript}".strip()
            landmark_hint = extract_landmark_hint(combined_text)
            cloud_or_local_wav = session.custom_parameters.get("cloud_audio_url") or (
                str(session.output_wav_path) if session.output_wav_path else None
            )
            repo.sync_call_and_incident(
                call_id=session.call_id,
                phone_number=session.from_number,
                start_time=session.started_at,
                status=session.state,
                original_transcript=session.original_transcript,
                english_transcript=session.english_transcript,
                flags=session.filter_flags,
                detected_language=session.detected_language,
                output_wav_path=str(cloud_or_local_wav) if cloud_or_local_wav else None,
                symptoms=session.matched_codes,
                score=session.urgency_score,
                reasons=session.urgency_reasons,
                red_flag_override=session.red_flag_override,
                needs_human_review=session.needs_human_review,
                landmark_hint=landmark_hint,
                priority_customer=session.priority_customer,
            )
        except Exception as exc:
            msg = f"Database error: {exc}"
            _record_system_alert("database", msg, session.call_id)
            session.flag_human_review(msg)

    @app.get("/health")
    async def health() -> dict[str, Any]:
        """Liveness, phase, concurrency, and live call telemetry."""
        dlt_live = is_dlt_sms_live_configured(cfg)
        return {
            "status": "ok",
            "phase": 10,
            "enforce_access_control": cfg.enforce_access_control,
            "followup_auto_enabled": cfg.followup_auto_enabled,
            "sarvam_configured": bool(cfg.sarvam_api_key),
            "gemini_configured": bool(cfg.gemini_api_key),
            "exotel_configured": bool(cfg.exotel_account_sid),
            "exotel_dlt_configured": dlt_live,
            "exotel_flow_configured": bool(cfg.exotel_flow_id),
            "sms_mock_mode": not dlt_live,
            "database_backend": type(repo).__name__,
            "active_sessions": len(manager.active_sessions),
            "completed_sessions": len(manager.completed_sessions),
            "active_calls": len(manager.active_sessions),
            "total_calls": len(manager.calls_by_id),
            "active_stt_streams": limiter.active,
            "max_concurrent_stt_streams": limiter.limit,
            "peak_concurrent_stt_streams": limiter.peak_active,
            "system_alerts_count": len(system_alerts),
        }

    # -----------------------------------------------------------------
    # Dispatcher Auth & Role-Based Access Control (Phases 7 & 8)
    # -----------------------------------------------------------------
    def _extract_token(request: Request) -> str:
        auth_header = request.headers.get("Authorization", "")
        if auth_header.lower().startswith("bearer "):
            return auth_header[7:].strip()
        return str(request.query_params.get("token") or "").strip()

    def _extract_ws_token(websocket: WebSocket) -> str:
        auth_header = websocket.headers.get("authorization", "")
        if auth_header.lower().startswith("bearer "):
            return auth_header[7:].strip()
        return str(websocket.query_params.get("token") or "").strip()

    def _require_auth(
        request: Request,
        allowed_roles: tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        """Enforce bearer token authentication and optional role check when enabled."""
        if not cfg.enforce_access_control:
            return {
                "sub": cfg.dispatcher_username,
                "name": "Control Room Dispatcher",
                "role": "Dispatcher",
            }
        token = _extract_token(request)
        if not token:
            raise HTTPException(status_code=401, detail="Authentication required")
        claims = verify_session_token(token, cfg.auth_secret)
        if claims is None:
            raise HTTPException(status_code=401, detail="Session expired or invalid")
        if allowed_roles and claims.get("role") not in allowed_roles:
            raise HTTPException(
                status_code=403,
                detail=f"Role '{claims.get('role')}' is not authorized for this action",
            )
        return claims

    def _authenticate_account(username: str, password: str) -> tuple[str, str, str] | None:
        accounts = [
            (cfg.dispatcher_username, cfg.dispatcher_password, "Control Room Dispatcher", "Dispatcher"),
            (cfg.supervisor_username, cfg.supervisor_password, "Emergency Supervisor", "Supervisor"),
            (cfg.viewer_username, cfg.viewer_password, "Audit Viewer", "ReadOnly"),
        ]
        for expected_user, expected_pass, display_name, role in accounts:
            if not expected_user or not expected_pass:
                continue
            u_ok = hmac.compare_digest(username.encode("utf-8"), expected_user.encode("utf-8"))
            p_ok = hmac.compare_digest(password.encode("utf-8"), expected_pass.encode("utf-8"))
            if u_ok and p_ok:
                return expected_user, display_name, role
        return None

    @app.post("/auth/login")
    async def auth_login(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Authenticate dispatcher, supervisor, or viewer credentials and issue a signed token."""
        username = str(payload.get("username") or "").strip()
        password = str(payload.get("password") or "")
        matched = _authenticate_account(username, password)
        if matched is None:
            raise HTTPException(status_code=401, detail="Invalid username or password")

        matched_user, display_name, role = matched
        token = create_session_token(
            username=matched_user,
            display_name=display_name,
            role=role,
            secret=cfg.auth_secret,
        )
        return {
            "access_token": token,
            "token_type": "bearer",
            "user": {
                "username": matched_user,
                "display_name": display_name,
                "role": role,
            },
        }

    @app.get("/auth/me")
    async def auth_me(request: Request) -> dict[str, Any]:
        """Validate the caller's dispatcher session token and return user profile."""
        token = _extract_token(request)
        if not token:
            raise HTTPException(status_code=401, detail="Authentication required")
        claims = verify_session_token(token, cfg.auth_secret)
        if claims is None:
            raise HTTPException(status_code=401, detail="Session expired or invalid")
        return {
            "user": {
                "username": claims.get("sub", cfg.dispatcher_username),
                "display_name": claims.get("name", "Control Room Dispatcher"),
                "role": claims.get("role", "Dispatcher"),
                "exp": claims.get("exp"),
            }
        }

    @app.post("/auth/logout")
    async def auth_logout() -> dict[str, str]:
        """Stateless logout acknowledgement for dashboard client."""
        return {"status": "logged_out"}

    async def _execute_followup_check(
        followup_id: str,
        *,
        simulated_result: FollowupCallResult | None = None,
        actor: str = "SYSTEM_FOLLOWUP",
    ) -> dict[str, Any]:
        """Run or record post-dispatch arrival confirmation; raise alert on no-answer or help needed."""
        fup = repo.get_followup(followup_id)
        if fup is None:
            raise NotFoundError(f"Follow-up {followup_id} not found")

        if simulated_result is not None:
            result = simulated_result
        else:
            try:
                result = await active_followup_caller(fup)
            except Exception as exc:
                result = FollowupCallResult(answered=False, error=str(exc))

        status, needs_alert, detail = classify_followup_outcome(result)
        updated = repo.record_followup_outcome(
            followup_id=followup_id,
            status=status,
            ambulance_arrived=result.ambulance_arrived,
            more_help_needed=result.more_help_needed,
            caller_response=result.caller_response or detail,
            dispatcher_alert_created=needs_alert,
            actor=actor,
        )
        if needs_alert:
            alert_msg = f"Post-dispatch follow-up alert for {fup['incident_id']} ({fup['phone_number']}): {detail}"
            _record_system_alert("followup", alert_msg, fup["call_id"])
            manager.broadcast_event({"event_type": "followup.alert", "followup": updated, "detail": alert_msg})
        else:
            manager.broadcast_event({"event_type": "followup.completed", "followup": updated})
        return updated

    def _schedule_followup_task(incident_id: str, actor: str) -> dict[str, Any] | None:
        """Create DB follow-up record and spawn background timer when auto follow-up is enabled."""
        if not cfg.followup_auto_enabled:
            return None
        try:
            fup = repo.schedule_followup(incident_id=incident_id, actor=actor)
        except Exception as exc:
            _record_system_alert("database", f"Failed to schedule follow-up: {exc}", incident_id)
            return None

        async def _runner() -> None:
            try:
                if cfg.followup_delay_seconds > 0:
                    await asyncio.sleep(cfg.followup_delay_seconds)
                await _execute_followup_check(fup["id"], actor="SYSTEM_FOLLOWUP")
            except asyncio.CancelledError:
                return
            except Exception as exc:
                _record_system_alert("followup", f"Background follow-up error: {exc}", fup["call_id"])

        task = asyncio.create_task(_runner())
        pending_followup_tasks.add(task)
        task.add_done_callback(pending_followup_tasks.discard)
        return fup

    @app.get("/alerts")
    async def list_alerts(request: Request) -> dict[str, Any]:
        """Return active system alerts (Safety Rule 4 + Phase 8 follow-up alerts)."""
        _require_auth(request)
        return {"alerts": list(system_alerts)}

    @app.post("/alerts/clear")
    async def clear_alerts(request: Request) -> dict[str, Any]:
        """Dismiss current runtime alerts from the dashboard banner."""
        _require_auth(request, ("Dispatcher", "Supervisor"))
        cleared = len(system_alerts)
        system_alerts.clear()
        return {"status": "cleared", "cleared_count": cleared}

    @app.get("/exotel/stream-url")
    async def exotel_stream_url(request: Request) -> dict[str, str]:
        """Dynamic URL endpoint for Exotel Voicebot Applet (returns `{\"url\": \"wss://...\"}`)."""
        ws_base = _resolve_ws_base_url(request, cfg)
        sample_rate = _parse_sample_rate_param(
            request.query_params.get("sample-rate"), cfg.default_sample_rate
        )
        return {"url": f"{ws_base}/ws/exotel?sample-rate={sample_rate}"}

    def _resolve_connect_numbers(request: Request) -> list[str]:
        call_sid = str(request.query_params.get("CallSid") or request.query_params.get("call_sid") or "").strip()
        if call_sid:
            chosen = pending_pstn_transfers.get(call_sid)
            if chosen:
                return [chosen]
            sess = manager.get_call(call_sid)
            if sess and sess.transfer_target and sess.transfer_target != "LAPTOP_DISPATCHER":
                return [n.strip() for n in sess.transfer_target.split(",") if n.strip()]
        return [n.strip() for n in cfg.human_agent_numbers.split(",") if n.strip()]

    @app.get("/exotel/connect-agent", response_class=PlainTextResponse)
    async def exotel_connect_agent(request: Request) -> PlainTextResponse:
        """Dynamic URL endpoint for Exotel Connect Dial Whom (respects selected employee target)."""
        numbers = ",".join(_resolve_connect_numbers(request))
        if not numbers:
            raise HTTPException(status_code=503, detail="HUMAN_AGENT_NUMBERS is not configured")
        return PlainTextResponse(content=numbers, status_code=200)

    @app.get("/exotel/connect-params")
    async def exotel_connect_params(request: Request) -> JSONResponse:
        """Dynamic URL JSON endpoint for Exotel Connect Applet (routes to selected employee)."""
        numbers = _resolve_connect_numbers(request)
        if not numbers:
            raise HTTPException(status_code=503, detail="HUMAN_AGENT_NUMBERS is not configured")
        body: dict[str, Any] = {
            "fetch_after_attempt": False,
            "destination": {"numbers": numbers},
            "record": False,
        }
        if cfg.exotel_caller_id:
            body["outgoing_phone_number"] = cfg.exotel_caller_id
        return JSONResponse(content=body, status_code=200)

    @app.post("/triage/evaluate")
    async def evaluate_transcript_endpoint(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Evaluate an arbitrary transcript through the 7 filtering layers and 0-100 scorer."""
        transcript_en = str(payload.get("english_transcript") or payload.get("transcript") or "")
        transcript_orig = str(payload.get("original_transcript") or transcript_en)
        caller_phone = str(payload.get("from") or "")
        duration_s = float(payload.get("audio_duration_seconds", 2.0))
        conf_raw = payload.get("language_confidence")
        lang_conf = float(conf_raw) if conf_raw is not None else 0.95

        temp = CallStreamSession(
            session_id="eval",
            output_dir=cfg.resolve_audio_dir(),
            call_id="eval",
            from_number=caller_phone,
        )
        temp.final_original_segments = [transcript_orig] if transcript_orig else []
        temp.final_english_segments = [transcript_en] if transcript_en else []
        temp.language_confidence = lang_conf
        temp.bytes_received = int(duration_s * temp.sample_rate * 2)
        if temp.bytes_received > 0 and payload.get("is_silent"):
            temp._pcm_buffer.extend(b"\x00" * temp.bytes_received)
        elif temp.bytes_received > 0:
            temp._pcm_buffer.extend(b"\x00\x04" * (temp.bytes_received // 2))

        llm_res: LLMAssessment | None = None
        llm_err = ""
        if active_llm_advisor is not None and transcript_en.strip():
            try:
                llm_res = await active_llm_advisor(transcript_en)
            except Exception as exc:
                llm_err = str(exc)

        prior = manager.caller_history.get_prior_non_emergency_count(caller_phone)
        temp.evaluate_triage(
            prior_non_emergency_calls=prior,
            llm_assessment=llm_res,
            llm_error=llm_err,
            low_confidence_threshold=cfg.low_confidence_threshold,
            min_speech_seconds=cfg.min_speech_seconds,
            silent_rms_threshold=cfg.silent_rms_threshold,
            repeated_call_threshold=cfg.repeated_call_threshold,
        )
        return temp.to_summary()

    # -----------------------------------------------------------------
    # Phase 6: Location Sharing, Priority Queue, Ambulances & Dispatch
    # -----------------------------------------------------------------
    @app.get("/queue")
    async def get_priority_queue(request: Request, include_dispatched: bool = False) -> dict[str, Any]:
        """Return prioritized emergency queue (medical score separate from wait time)."""
        _require_auth(request)
        try:
            items = repo.list_queue(include_dispatched=include_dispatched)
            return {"count": len(items), "items": items}
        except Exception as exc:
            _record_system_alert("database", str(exc))
            raise HTTPException(status_code=503, detail=f"Database error: {exc}")

    @app.get("/incidents/{incident_id}")
    async def get_incident_detail(request: Request, incident_id: str) -> dict[str, Any]:
        """Retrieve an incident with nearest free ambulance suggestion."""
        _require_auth(request)
        try:
            inc = repo.get_incident(incident_id)
        except Exception as exc:
            _record_system_alert("database", str(exc))
            raise HTTPException(status_code=503, detail=f"Database error: {exc}")
        if inc is None:
            raise HTTPException(status_code=404, detail="Incident not found")
        return inc

    @app.post("/calls/{call_id}/location-link")
    async def send_caller_location_link(request: Request, call_id: str) -> dict[str, Any]:
        """Generate a location-sharing link and SMS it to the caller."""
        _require_auth(request, ("Dispatcher", "Supervisor"))
        try:
            inc = repo.get_incident(call_id)
        except Exception as exc:
            _record_system_alert("database", str(exc), call_id)
            raise HTTPException(status_code=503, detail=f"Database error: {exc}")
        if inc is None:
            raise HTTPException(status_code=404, detail="Call/incident not found")

        phone = inc.get("phone_number", "")
        base_url = _resolve_http_base_url(request, cfg)
        try:
            tok_info = repo.create_location_token(call_id=inc["call_id"], sms_status="pending")
        except Exception as exc:
            _record_system_alert("database", str(exc), call_id)
            raise HTTPException(status_code=503, detail=f"Database error: {exc}")

        share_url = f"{base_url}/share-location/{tok_info['token']}"
        sms_result = await send_location_sms(cfg, to_phone=phone, share_url=share_url)
        return {
            "token": tok_info["token"],
            "call_id": inc["call_id"],
            "incident_id": inc["incident_id"],
            "phone_number": phone,
            "share_url": share_url,
            "sms_status": sms_result["sms_status"],
            "sms_detail": sms_result["detail"],
        }

    @app.post("/incidents/{incident_id}/tracking-link")
    async def create_private_tracking_link(
        request: Request,
        incident_id: str,
        payload: dict[str, Any] | None = Body(default=None),
    ) -> dict[str, Any]:
        """Create a private expiring tracking link (/track/{token}) for the caller."""
        _require_auth(request, ("Dispatcher", "Supervisor"))
        ttl_seconds = int((payload or {}).get("ttl_seconds") or 3600)
        try:
            tok = repo.create_tracking_token(incident_id=incident_id, ttl_seconds=ttl_seconds)
        except NotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        base_url = _resolve_http_base_url(request, cfg)
        return {
            **tok,
            "track_url": f"{base_url}/track/{tok['token']}",
        }

    @app.get("/track/{token}/json")
    async def get_tracking_status_json(token: str) -> dict[str, Any]:
        """Return JSON status, ambulance assignment, and ETA range for a tracking token."""
        info = repo.get_tracking_view(token)
        if info is None:
            raise HTTPException(status_code=404, detail="Tracking link not found")
        if info.get("expired"):
            raise HTTPException(status_code=410, detail="Tracking link has expired")
        return info

    @app.get("/track/{token}", response_class=HTMLResponse)
    async def view_private_tracking_page(token: str) -> HTMLResponse:
        """Serve private expiring HTML tracking page for the caller."""
        info = repo.get_tracking_view(token)
        if info is None:
            raise HTTPException(status_code=404, detail="Tracking link not found")
        if info.get("expired"):
            return HTMLResponse(
                content="<html><body style='font-family:sans-serif;padding:2rem;background:#0f172a;color:#f8fafc'><h2>Tracking Link Expired</h2><p>Please call 112 or the emergency helpline if you still need assistance.</p></body></html>",
                status_code=410,
            )
        amb = info.get("assigned_ambulance")
        amb_text = f"{amb['id']} ({amb['unit_name']})" if amb else "Assigning next available unit"
        html = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>Triage Central — Live Ambulance Tracker</title>
  <style>
    body {{ font-family: system-ui, sans-serif; background: #080d17; color: #f1f5f9; padding: 1.5rem; margin: 0; }}
    .card {{ max-width: 520px; margin: 1.5rem auto; background: #131e33; border: 1px solid #253657; border-radius: 14px; padding: 1.25rem; }}
    .badge {{ display: inline-block; padding: 0.2rem 0.65rem; border-radius: 999px; background: #1d4ed8; font-weight: 700; font-size: 0.85rem; }}
    .eta {{ font-size: 1.4rem; font-weight: 800; color: #86efac; margin: 0.6rem 0; }}
  </style>
</head>
<body>
  <div class="card">
    <h2>Triage Central Live Tracker</h2>
    <span class="badge" id="status">{info['status']} (Level {info['medical_level']})</span>
    <div class="eta" id="eta">ETA: {info.get('eta_range') or 'Estimating...'}</div>
    <p><strong>Ambulance:</strong> <span id="amb">{amb_text}</span></p>
    <p><strong>Landmark:</strong> {info.get('landmark') or 'Shared location'}</p>
    <p style="font-size:0.85rem;color:#94a3b8;">Confirmation policy: {info['confirmation_rule']['instruction']}</p>
    <p style="font-size:0.78rem;color:#64748b;">Private link expires at {info['expires_at']}</p>
  </div>
  <script>
    setInterval(async () => {{
      const r = await fetch('/track/{token}/json');
      if (!r.ok) return;
      const d = await r.json();
      document.getElementById('status').textContent = d.status + ' (Level ' + d.medical_level + ')';
      document.getElementById('eta').textContent = 'ETA: ' + (d.eta_range || 'Estimating...');
      document.getElementById('amb').textContent = d.assigned_ambulance ? (d.assigned_ambulance.id + ' (' + d.assigned_ambulance.unit_name + ')') : 'Assigning next available unit';
    }}, 5000);
  </script>
</body>
</html>"""
        return HTMLResponse(content=html, status_code=200)

    @app.post("/incidents/{incident_id}/confirm-cancel")
    async def confirm_incident_cancellation(
        request: Request,
        incident_id: str,
        payload: dict[str, Any] = Body(...),
    ) -> dict[str, Any]:
        """Require human confirmation before cancelling an ambulance request (Spec Page 5)."""
        claims = _require_auth(request, ("Dispatcher", "Supervisor"))
        dispatcher_name = str(payload.get("dispatcher_name") or claims.get("name") or "").strip()
        reason = str(payload.get("reason") or "Caller reported own transport — dispatcher confirmed").strip()
        if not dispatcher_name:
            raise HTTPException(status_code=422, detail="dispatcher_name is required to confirm cancellation")
        try:
            updated = repo.set_confirmation_state(
                incident_id=incident_id,
                confirmation_state="CANCELLED_BY_DISPATCHER",
                actor=dispatcher_name,
                reason=reason,
            )
            return {"status": "cancelled_by_human", "incident": updated}
        except NotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.post("/queue/reclassify")
    async def reclassify_queue_endpoint(
        request: Request,
        payload: dict[str, Any] | None = Body(default=None),
    ) -> dict[str, Any]:
        """Re-compute queue order, ETA ranges, 108/partner escalations, and optional ETA-change SMS."""
        claims = _require_auth(request, ("Dispatcher", "Supervisor"))
        notify_sms = bool((payload or {}).get("notify_sms", False))
        actor = str(claims.get("name") or "DISPATCHER")
        base_url = _resolve_http_base_url(request, cfg)
        items = repo.list_queue(include_dispatched=False)
        escalated = [i for i in items if i.get("escalate_108")]
        for item in escalated:
            _record_system_alert("escalation_108", item.get("escalation_reason", "Escalate to 108"), item["call_id"])

        eta_sms_jobs: list[dict[str, Any]] = []
        for item in items:
            new_range = str(item.get("eta_range") or "")
            old_range = str(item.get("eta_range_text") or "")
            if hasattr(repo, "update_incident_eta_range") and new_range and new_range != old_range:
                repo.update_incident_eta_range(item["incident_id"], new_range)
                if notify_sms and old_range and item.get("phone_number") and hasattr(repo, "create_sms_message"):
                    tok = repo.create_tracking_token(incident_id=item["incident_id"], ttl_seconds=3600)
                    eta_sms_jobs.append(
                        sms_queue.enqueue(
                            to_phone=item["phone_number"],
                            template_key="estimate_changed",
                            context={"range": new_range, "link": f"{base_url}/track/{tok['token']}"},
                            incident_id=item["incident_id"],
                            call_id=item["call_id"],
                            actor=actor,
                        )
                    )
        return {
            "count": len(items),
            "escalated_108_count": len(escalated),
            "eta_sms_queued": len(eta_sms_jobs),
            "items": items,
        }

    @app.get("/share-location/{token}", response_class=HTMLResponse)
    async def view_location_share_page(token: str) -> HTMLResponse:
        """Serve caller GPS/landmark sharing web page."""
        tok = repo.get_location_token(token)
        if tok is None:
            raise HTTPException(status_code=404, detail="Invalid or expired location link")
        inc = repo.get_incident(tok["incident_id"]) or {}
        html = _build_location_share_html(token, tok["call_id"], inc.get("landmark", ""))
        return HTMLResponse(content=html, status_code=200)

    @app.post("/share-location/{token}")
    async def submit_location_share(token: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Receive GPS coordinates + optional landmark from caller's location-sharing link."""
        if payload.get("lat") is None or payload.get("lon") is None:
            raise HTTPException(status_code=422, detail="lat and lon are required")
        try:
            updated = repo.submit_location_by_token(
                token,
                lat=float(payload["lat"]),
                lon=float(payload["lon"]),
                location_text=str(payload.get("location_text") or ""),
                landmark=str(payload.get("landmark") or ""),
            )
            return {"status": "location_updated", "incident": updated}
        except NotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except Exception as exc:
            _record_system_alert("database", str(exc))
            raise HTTPException(status_code=503, detail=f"Database error: {exc}")

    @app.post("/incidents/{incident_id}/location")
    async def update_incident_location_manual(
        request: Request,
        incident_id: str,
        payload: dict[str, Any] = Body(...),
    ) -> dict[str, Any]:
        """Allow manual dispatcher entry of coordinates, address, or landmark."""
        claims = _require_auth(request, ("Dispatcher", "Supervisor"))
        lat = float(payload["lat"]) if payload.get("lat") is not None else None
        lon = float(payload["lon"]) if payload.get("lon") is not None else None
        location_text = str(payload.get("location_text") or "")
        landmark = str(payload.get("landmark") or "")
        source = str(payload.get("location_source") or ("manual" if (lat is not None and lon is not None) else "landmark"))
        actor = str(payload.get("dispatcher_name") or claims.get("name") or "DISPATCHER")
        try:
            updated = repo.update_incident_location(
                incident_id,
                lat=lat,
                lon=lon,
                location_text=location_text,
                landmark=landmark,
                location_source=source,
                actor=actor,
            )
            return {"status": "location_updated", "incident": updated}
        except NotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except Exception as exc:
            _record_system_alert("database", str(exc))
            raise HTTPException(status_code=503, detail=f"Database error: {exc}")

    @app.post("/incidents/{incident_id}/dispatch")
    async def confirm_ambulance_dispatch(
        request: Request,
        incident_id: str,
        payload: dict[str, Any] = Body(...),
    ) -> dict[str, Any]:
        """Confirm ambulance dispatch (Safety Rule 2) and schedule post-dispatch follow-up."""
        _require_auth(request, ("Dispatcher", "Supervisor"))
        dispatcher_name = str(payload.get("dispatcher_name") or "").strip()
        ambulance_id = str(payload.get("ambulance_id") or "").strip()
        reason = str(payload.get("reason") or "Dispatcher confirmed nearest free ambulance")
        if not dispatcher_name:
            raise HTTPException(status_code=422, detail="dispatcher_name is required (human confirmation)")
        if not ambulance_id:
            raise HTTPException(status_code=422, detail="ambulance_id is required")

        try:
            dispatch_res = repo.confirm_dispatch(
                incident_id=incident_id,
                ambulance_id=ambulance_id,
                dispatcher_name=dispatcher_name,
                reason=reason,
            )
            fup = _schedule_followup_task(incident_id, actor=dispatcher_name)
            if fup is not None:
                dispatch_res["followup"] = fup
            if hasattr(repo, "create_sms_message") and hasattr(repo, "create_tracking_token"):
                inc_info = repo.get_incident(incident_id)
                if inc_info and inc_info.get("phone_number"):
                    tok = repo.create_tracking_token(incident_id=inc_info["incident_id"], ttl_seconds=3600)
                    base_url = _resolve_http_base_url(request, cfg)
                    amb = dispatch_res.get("ambulance") or {}
                    eta_min = None
                    if inc_info.get("nearest_ambulance") and inc_info["nearest_ambulance"].get("id") == amb.get("id"):
                        eta_min = inc_info["nearest_ambulance"].get("eta_minutes")
                    eta_str = inc_info.get("eta_range") or (f"{max(2, eta_min - 5)} to {eta_min + 5} minutes" if eta_min else "10 to 20 minutes")
                    dispatch_res["sms_job"] = sms_queue.enqueue(
                        to_phone=inc_info["phone_number"],
                        template_key="dispatched",
                        context={"range": eta_str, "link": f"{base_url}/track/{tok['token']}"},
                        incident_id=inc_info["incident_id"],
                        call_id=inc_info["call_id"],
                        actor=dispatcher_name,
                    )
            return dispatch_res
        except NotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except (AmbulanceAlreadyAssignedError, IncidentAlreadyDispatchedError) as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except Exception as exc:
            _record_system_alert("database", str(exc))
            raise HTTPException(status_code=503, detail=f"Database error: {exc}")

    @app.post("/incidents/{incident_id}/override")
    async def override_score_endpoint(
        request: Request,
        incident_id: str,
        payload: dict[str, Any] = Body(...),
    ) -> dict[str, Any]:
        """Human dispatcher urgency score override with mandatory audit reason."""
        claims = _require_auth(request, ("Dispatcher", "Supervisor"))
        dispatcher_name = str(payload.get("dispatcher_name") or claims.get("name") or "").strip()
        reason = str(payload.get("reason") or "").strip()
        if payload.get("new_score") is None:
            raise HTTPException(status_code=422, detail="new_score is required")
        if not dispatcher_name or not reason:
            raise HTTPException(status_code=422, detail="dispatcher_name and reason are required")
        try:
            updated = repo.override_incident_score(
                incident_id=incident_id,
                new_score=int(payload["new_score"]),
                dispatcher_name=dispatcher_name,
                reason=reason,
            )
            return {"status": "overridden", "incident": updated}
        except NotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except Exception as exc:
            _record_system_alert("database", str(exc))
            raise HTTPException(status_code=503, detail=f"Database error: {exc}")

    @app.get("/ambulances")
    async def list_ambulances(request: Request) -> dict[str, Any]:
        """List all ambulances with coordinates, availability, and assigned incident."""
        _require_auth(request)
        try:
            items = repo.list_ambulances()
            return {"count": len(items), "ambulances": items}
        except Exception as exc:
            _record_system_alert("database", str(exc))
            raise HTTPException(status_code=503, detail=f"Database error: {exc}")

    @app.post("/ambulances/release-all")
    async def release_all_ambulances_endpoint(request: Request) -> dict[str, Any]:
        """Reset all ambulances back to available status."""
        claims = _require_auth(request, ("Dispatcher", "Supervisor"))
        actor = str(claims.get("name") or "DISPATCHER")
        items = repo.release_all_ambulances(actor=actor)
        manager.broadcast_event({"event_type": "fleet.updated"})
        return {"status": "released_all", "count": len(items), "ambulances": items}

    @app.post("/ambulances/{ambulance_id}/release")
    async def release_single_ambulance_endpoint(
        request: Request,
        ambulance_id: str,
        payload: dict[str, Any] | None = Body(default=None),
    ) -> dict[str, Any]:
        """Mark a dispatched ambulance available again after completing its trip."""
        claims = _require_auth(request, ("Dispatcher", "Supervisor"))
        actor = str(claims.get("name") or "DISPATCHER")
        reason = str((payload or {}).get("reason") or "Trip completed / ambulance returned to available duty")
        try:
            amb = repo.release_ambulance(ambulance_id, actor=actor, reason=reason)
            manager.broadcast_event({"event_type": "fleet.updated", "ambulance_id": ambulance_id})
            return {"status": "released", "ambulance": amb}
        except NotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.post("/admin/clear-calls")
    async def admin_clear_calls(
        request: Request,
        payload: dict[str, Any] | None = Body(default=None),
    ) -> dict[str, Any]:
        """Clear simulated/demo calls or all calls from DB + in-memory session registry."""
        _require_auth(request, ("Dispatcher", "Supervisor"))
        mode = str((payload or {}).get("mode") or "demo").strip().lower()
        if mode not in ("demo", "all"):
            raise HTTPException(status_code=422, detail="mode must be 'demo' or 'all'")

        result = repo.clear_calls(mode=mode)
        if mode == "all":
            manager.calls_by_id.clear()
            manager.completed_sessions.clear()
            manager.active_sessions.clear()
            pending_laptop_transfers.clear()
            pending_pstn_transfers.clear()
            system_alerts.clear()
        else:
            demo_ids = [
                cid
                for cid, s in list(manager.calls_by_id.items())
                if cid.startswith(("sim-", "CA", "mic-")) or s.from_number.startswith("+919000")
            ]
            for cid in demo_ids:
                pending_laptop_transfers.pop(cid, None)
                pending_pstn_transfers.pop(cid, None)
                sess = manager.calls_by_id.pop(cid, None)
                if sess is not None:
                    manager.active_sessions.pop(sess.session_id, None)
                    if sess in manager.completed_sessions:
                        manager.completed_sessions.remove(sess)

        manager.broadcast_event({"event_type": "queue.cleared", "mode": mode})
        return {"status": "cleared", "mode": mode, **result}

    @app.post("/admin/clear-logs")
    async def admin_clear_logs(request: Request) -> dict[str, Any]:
        """Clear audit log rows and runtime alert banner entries."""
        _require_auth(request, ("Dispatcher", "Supervisor"))
        deleted_logs = repo.clear_audit_logs()
        cleared_alerts = len(system_alerts)
        system_alerts.clear()
        return {"status": "cleared", "deleted_logs": deleted_logs, "cleared_alerts": cleared_alerts}

    @app.delete("/calls/{call_id}")
    async def delete_single_call(request: Request, call_id: str) -> dict[str, Any]:
        """Delete a single call/incident from queue and DB."""
        _require_auth(request, ("Dispatcher", "Supervisor"))
        sess = manager.calls_by_id.pop(call_id, None)
        if sess is not None:
            manager.active_sessions.pop(sess.session_id, None)
            if sess in manager.completed_sessions:
                manager.completed_sessions.remove(sess)
        deleted = repo.delete_call(call_id)
        if not deleted and sess is None:
            raise HTTPException(status_code=404, detail="Call not found")
        manager.broadcast_event({"event_type": "queue.cleared", "call_id": call_id})
        return {"status": "deleted", "call_id": call_id}

    @app.get("/patients")
    async def list_patients(request: Request) -> dict[str, Any]:
        """List synthetic patients."""
        _require_auth(request)
        try:
            return {"patients": repo.list_patients()}
        except Exception as exc:
            _record_system_alert("database", str(exc))
            raise HTTPException(status_code=503, detail=f"Database error: {exc}")

    @app.post("/patients")
    async def upsert_patient_endpoint(
        request: Request,
        payload: dict[str, Any] = Body(...),
    ) -> dict[str, Any]:
        """Create or update a synthetic patient (including priority_flag tie-breaker)."""
        _require_auth(request, ("Dispatcher", "Supervisor"))
        phone = str(payload.get("phone_number") or "").strip()
        if not phone:
            raise HTTPException(status_code=422, detail="phone_number is required")
        patient = repo.upsert_patient(
            phone,
            name=str(payload.get("name") or "Synthetic Caller"),
            priority_flag=bool(payload.get("priority_flag", False)),
        )
        return {"patient": patient}

    @app.get("/audit-logs")
    async def list_audit_logs(request: Request, limit: int = 100) -> dict[str, Any]:
        """Retrieve immutable audit log entries."""
        _require_auth(request)
        try:
            return {"logs": repo.list_audit_logs(limit=limit)}
        except Exception as exc:
            _record_system_alert("database", str(exc))
            raise HTTPException(status_code=503, detail=f"Database error: {exc}")

    # -----------------------------------------------------------------
    # Phase 8: Post-Dispatch Follow-Up Callbacks
    # -----------------------------------------------------------------
    @app.get("/followups")
    async def list_followups_endpoint(
        request: Request,
        incident_id: str | None = None,
    ) -> dict[str, Any]:
        """List scheduled and completed post-dispatch follow-ups."""
        _require_auth(request)
        try:
            items = repo.list_followups(incident_id=incident_id)
            return {"count": len(items), "followups": items}
        except Exception as exc:
            _record_system_alert("database", str(exc))
            raise HTTPException(status_code=503, detail=f"Database error: {exc}")

    @app.post("/incidents/{incident_id}/followup")
    async def trigger_incident_followup(
        request: Request,
        incident_id: str,
        payload: dict[str, Any] | None = Body(default=None),
    ) -> dict[str, Any]:
        """Trigger or record an immediate post-dispatch ambulance arrival check."""
        claims = _require_auth(request, ("Dispatcher", "Supervisor"))
        actor = str(claims.get("name") or "DISPATCHER")
        try:
            fup = repo.schedule_followup(incident_id=incident_id, actor=actor)
        except NotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

        body = payload or {}
        sim_result: FollowupCallResult | None = None
        if "answered" in body or "ambulance_arrived" in body or "more_help_needed" in body:
            sim_result = FollowupCallResult(
                answered=bool(body.get("answered", False)),
                ambulance_arrived=body.get("ambulance_arrived"),
                more_help_needed=body.get("more_help_needed"),
                caller_response=str(body.get("caller_response") or ""),
            )

        updated = await _execute_followup_check(fup["id"], simulated_result=sim_result, actor=actor)
        return {"status": "checked", "followup": updated}

    @app.post("/followups/{followup_id}/outcome")
    async def submit_followup_outcome(
        request: Request,
        followup_id: str,
        payload: dict[str, Any] = Body(...),
    ) -> dict[str, Any]:
        """Record caller's answer (or no-answer) to an automated follow-up check."""
        claims = _require_auth(request, ("Dispatcher", "Supervisor"))
        actor = str(claims.get("name") or "DISPATCHER")
        sim_result = FollowupCallResult(
            answered=bool(payload.get("answered", False)),
            ambulance_arrived=payload.get("ambulance_arrived"),
            more_help_needed=payload.get("more_help_needed"),
            caller_response=str(payload.get("caller_response") or ""),
            error=str(payload.get("error") or ""),
        )
        try:
            updated = await _execute_followup_check(followup_id, simulated_result=sim_result, actor=actor)
            return {"status": "recorded", "followup": updated}
        except NotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    # -----------------------------------------------------------------
    # Phase 9: Exotel DLT SMS Outbox, Background Queue & Webhooks
    # -----------------------------------------------------------------
    @app.get("/sms/messages")
    async def list_sms_messages_endpoint(
        request: Request,
        incident_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        """List queued, sent, delivered, simulated, and failed SMS records."""
        _require_auth(request)
        if not hasattr(repo, "list_sms_messages"):
            return {"count": 0, "messages": []}
        items = repo.list_sms_messages(incident_id=incident_id, status=status, limit=limit)
        return {"count": len(items), "messages": items}

    @app.post("/sms/send")
    async def enqueue_sms_endpoint(
        request: Request,
        payload: dict[str, Any] = Body(...),
    ) -> dict[str, Any]:
        """Queue a DLT-templated SMS in the background without blocking dispatch."""
        claims = _require_auth(request, ("Dispatcher", "Supervisor"))
        actor = str(claims.get("name") or "DISPATCHER")
        template_key = str(payload.get("template_key") or "").strip()
        incident_id = str(payload.get("incident_id") or "").strip() or None
        to_phone = str(payload.get("to_phone") or "").strip()
        ctx = dict(payload.get("context") or {})

        inc = repo.get_incident(incident_id) if incident_id else None
        if incident_id and inc is None:
            raise HTTPException(status_code=404, detail=f"Incident {incident_id} not found")
        if inc is not None:
            incident_id = inc["incident_id"]
            if not to_phone:
                to_phone = str(inc.get("phone_number") or "")
            if "range" not in ctx:
                ctx["range"] = inc.get("eta_range") or "Estimating"
            if "count" not in ctx:
                ambs = repo.list_ambulances()
                ctx["count"] = sum(1 for a in ambs if a.get("availability"))
            if "link" not in ctx and hasattr(repo, "create_tracking_token"):
                base_url = _resolve_http_base_url(request, cfg)
                tok = repo.create_tracking_token(incident_id=incident_id, ttl_seconds=3600)
                ctx["link"] = f"{base_url}/track/{tok['token']}"

        try:
            row = sms_queue.enqueue(
                to_phone=to_phone,
                template_key=template_key,
                context=ctx,
                incident_id=incident_id,
                call_id=inc["call_id"] if inc is not None else payload.get("call_id"),
                actor=actor,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))

        return {"status": "queued", "sms": row}

    @app.post("/sms/messages/{sms_id}/retry")
    async def retry_sms_endpoint(request: Request, sms_id: str) -> dict[str, Any]:
        """Re-enqueue a failed or stalled SMS message for background delivery."""
        claims = _require_auth(request, ("Dispatcher", "Supervisor"))
        actor = str(claims.get("name") or "DISPATCHER")
        try:
            row = sms_queue.requeue_existing(sms_id, actor=actor)
        except NotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        return {"status": "requeued", "sms": row}

    async def _parse_webhook_payload(request: Request) -> dict[str, Any]:
        """Parse Exotel webhook body cleanly whether delivered as JSON or form-urlencoded."""
        content_type = (request.headers.get("content-type") or "").lower()
        if "application/json" in content_type:
            raw = await request.json()
            return raw if isinstance(raw, dict) else {}
        form = await request.form()
        return {k: v for k, v in form.items()}

    @app.post("/sms/status-callback")
    async def exotel_sms_status_callback(request: Request) -> dict[str, Any]:
        """Receive Exotel SMS delivery receipt webhook (form or JSON) and alert on failures."""
        payload = await _parse_webhook_payload(request)
        updated = sms_queue.handle_status_callback(payload)
        if updated is None:
            return {"status": "ignored", "detail": "Matching provider_message_id not found"}
        return {"status": "updated", "sms": updated}

    # -----------------------------------------------------------------
    # Phase 10: AI Voice Callbacks (Exotel Outbound Flow + Voicebot WS)
    # -----------------------------------------------------------------
    def _emit_callback_update(cb_row: dict[str, Any]) -> dict[str, Any]:
        manager.broadcast_event({"event_type": "voice_callback.updated", "callback": cb_row})
        return cb_row

    async def _dial_voice_callback(callback_id: str, *, actor: str = "SYSTEM") -> dict[str, Any]:
        cb = repo.get_voice_callback(callback_id)
        if cb is None:
            raise NotFoundError(f"Voice callback {callback_id} not found")
        attempt = int(cb.get("attempt_count", 0)) + 1
        dial_res = await active_callback_dialer(cb)
        if dial_res.ok:
            updated = repo.update_voice_callback(
                callback_id,
                actor=actor,
                reason=f"Outbound callback attempt {attempt} ({dial_res.mode})",
                exotel_call_sid=dial_res.exotel_call_sid,
                status=dial_res.status,
                attempt_count=attempt,
                last_error="",
            )
            return _emit_callback_update(updated)

        err = dial_res.error or "Exotel outbound call failed"
        _record_system_alert(
            "voice_callback",
            f"AI voice callback failed for {cb.get('phone_number')}: {err}",
            str(cb.get("call_id") or ""),
        )
        updated = repo.update_voice_callback(
            callback_id,
            actor=actor,
            reason=f"Attempt {attempt} failed: {err}",
            status="FAILED",
            attempt_count=attempt,
            last_error=err,
            outcome="CALL_FAILED_ALERT",
        )
        return _emit_callback_update(updated)

    async def _process_callback_terminal_status(
        cb: dict[str, Any],
        *,
        raw_status: str,
        call_sid: str = "",
        actor: str = "EXOTEL_WEBHOOK",
    ) -> dict[str, Any]:
        norm_status = normalize_exotel_call_status(raw_status)
        if call_sid and norm_status in ("NO_ANSWER", "FAILED"):
            details = await active_details_fetcher(call_sid)
            if isinstance(details, dict) and details.get("Status"):
                norm_status = normalize_exotel_call_status(str(details["Status"]))

        if norm_status == "COMPLETED":
            updated = repo.update_voice_callback(
                cb["id"],
                actor=actor,
                reason="Exotel call completed",
                status="COMPLETED" if not cb.get("transfer_requested") else cb["status"],
                completed_at=datetime.now(timezone.utc).isoformat(),
            )
            return _emit_callback_update(updated)

        if norm_status in ("NO_ANSWER", "FAILED"):
            _record_system_alert(
                "voice_callback",
                f"AI voice callback unanswered/failed ({norm_status}) for {cb.get('phone_number')} — request NOT cancelled.",
                str(cb.get("call_id") or ""),
            )
            can_retry = int(cb.get("attempt_count", 0)) <= int(cb.get("max_retries", cfg.voice_callback_max_retries))
            repo.update_voice_callback(
                cb["id"],
                actor=actor,
                reason=f"Terminal status {norm_status}; preserving request",
                status="RETRY_SCHEDULED" if can_retry else norm_status,
                outcome=f"{norm_status}_RETRY" if can_retry else norm_status,
                last_error=f"Exotel terminal status: {norm_status}",
            )
            if can_retry:
                return await _dial_voice_callback(cb["id"], actor="CALLBACK_RETRY")
            return _emit_callback_update(repo.get_voice_callback(cb["id"]) or cb)

        updated = repo.update_voice_callback(cb["id"], actor=actor, status=norm_status)
        return _emit_callback_update(updated)

    @app.get("/voice-callbacks")
    async def list_voice_callbacks_endpoint(
        request: Request,
        incident_id: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        """List AI voice callbacks and their outcomes."""
        _require_auth(request)
        if not hasattr(repo, "list_voice_callbacks"):
            return {"count": 0, "callbacks": []}
        items = repo.list_voice_callbacks(incident_id=incident_id, limit=limit)
        return {"count": len(items), "callbacks": items}

    @app.post("/incidents/{incident_id}/voice-callback")
    async def start_voice_callback_endpoint(
        request: Request,
        incident_id: str,
        payload: dict[str, Any] | None = Body(default=None),
    ) -> dict[str, Any]:
        """Initiate an outbound Exotel Voicebot AI callback for confirmation or arrival check."""
        claims = _require_auth(request, ("Dispatcher", "Supervisor"))
        actor = str(claims.get("name") or "DISPATCHER")
        body = payload or {}
        purpose = str(body.get("purpose") or "confirmation").strip()
        if purpose not in ("confirmation", "arrival_followup", "waiting_update"):
            raise HTTPException(status_code=422, detail="purpose must be confirmation, arrival_followup, or waiting_update")

        inc = repo.get_incident(incident_id)
        if inc is None:
            raise HTTPException(status_code=404, detail=f"Incident {incident_id} not found")

        lang = str(body.get("language_code") or inc.get("detected_language") or "en-IN").strip() or "en-IN"
        ambs = repo.list_ambulances()
        free_count = sum(1 for a in ambs if a.get("availability"))
        native_part, en_part = build_bilingual_callback_parts(
            inc,
            purpose=purpose,
            language_code=lang,
            free_ambulances=free_count,
        )
        script = f"[{lang}] {native_part} || [en-IN] {en_part}" if native_part else en_part
        cb = repo.create_voice_callback(
            incident_id=inc["incident_id"],
            call_id=inc["call_id"],
            phone_number=str(inc.get("phone_number") or ""),
            purpose=purpose,
            language_code=lang,
            medical_level=int(inc.get("medical_level") or 3),
            max_retries=cfg.voice_callback_max_retries,
            bot_script_played=script,
            actor=actor,
        )
        updated = await _dial_voice_callback(cb["id"], actor=actor)
        return {"status": updated["status"], "callback": updated}

    @app.post("/voice-callbacks/status-callback")
    async def exotel_voice_status_callback(request: Request) -> dict[str, Any]:
        """Handle Exotel StatusCallback for outbound AI callbacks; retry unanswered calls & alert."""
        payload = await _parse_webhook_payload(request)
        call_sid = str(payload.get("CallSid") or payload.get("call_sid") or "").strip()
        raw_status = str(payload.get("Status") or payload.get("CallStatus") or "").strip()
        custom = str(payload.get("CustomField") or "").strip()

        cb: dict[str, Any] | None = None
        if custom:
            cb_id = custom.split("callback_id=")[-1].split("&")[0].strip()
            if cb_id:
                cb = repo.get_voice_callback(cb_id)
        if cb is None and call_sid:
            cb = repo.get_voice_callback_by_exotel_sid(call_sid)
        if cb is None:
            return {"status": "ignored", "detail": "Matching voice callback not found"}

        updated = await _process_callback_terminal_status(cb, raw_status=raw_status, call_sid=call_sid)
        return {"status": "processed", "callback": updated}

    @app.post("/voice-callbacks/{callback_id}/poll-details")
    async def poll_voice_callback_details(request: Request, callback_id: str) -> dict[str, Any]:
        """Fallback poll of Exotel Call Details API if StatusCallback was missed."""
        _require_auth(request, ("Dispatcher", "Supervisor"))
        cb = repo.get_voice_callback(callback_id)
        if cb is None:
            raise HTTPException(status_code=404, detail=f"Voice callback {callback_id} not found")
        details = await active_details_fetcher(cb.get("exotel_call_sid") or "")
        if not details:
            return {"status": "unchanged", "callback": cb}
        raw_status = str(details.get("Status") or "completed")
        updated = await _process_callback_terminal_status(
            cb,
            raw_status=raw_status,
            call_sid=str(cb.get("exotel_call_sid") or ""),
            actor="CALL_DETAILS_API",
        )
        return {"status": "polled", "details": details, "callback": updated}

    # -----------------------------------------------------------------
    # Sessions, Calls, Full Recordings & Live WebSockets
    # -----------------------------------------------------------------
    @app.get("/sessions")
    async def list_sessions(request: Request) -> dict[str, Any]:
        """List active and completed call stream sessions."""
        _require_auth(request)
        return {
            "active": [s.to_summary() for s in manager.active_sessions.values()],
            "completed": [s.to_summary() for s in manager.completed_sessions],
        }

    @app.get("/sessions/{session_id}")
    async def get_session_detail(request: Request, session_id: str) -> dict[str, Any]:
        """Retrieve a single session summary by session_id or call_id."""
        _require_auth(request)
        session = manager.get_session(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="Session not found")
        return session.to_summary()

    @app.get("/calls")
    async def list_calls(request: Request) -> dict[str, Any]:
        """List all calls keyed by canonical call_id with concurrency telemetry."""
        _require_auth(request)
        return {
            "calls": {call_id: s.to_summary() for call_id, s in manager.calls_by_id.items()},
            "active_count": len(manager.active_sessions),
            "completed_count": len(manager.completed_sessions),
            "active_stt_streams": limiter.active,
            "max_concurrent_stt_streams": limiter.limit,
            "peak_concurrent_stt_streams": limiter.peak_active,
        }

    @app.get("/calls/live")
    async def list_live_calls(request: Request) -> dict[str, Any]:
        """List only calls currently live on the server."""
        _require_auth(request)
        live = manager.get_live_calls()
        return {
            "live_count": len(live),
            "calls": [s.to_summary() for s in live],
        }

    @app.get("/recordings")
    async def list_recordings(request: Request, limit: int = 100) -> dict[str, Any]:
        """Return full metadata for every recorded call audio WAV (disk + live session details)."""
        _require_auth(request)
        rows = repo.list_recordings(limit=limit)
        seen_calls: set[str] = set()
        enriched: list[dict[str, Any]] = []

        def _inspect_wav(path_str: str | None) -> tuple[int | None, int | None, float | None, str | None]:
            if not path_str:
                return None, None, None, None
            if path_str.startswith("supabase://"):
                return None, cfg.default_sample_rate, None, path_str.split("/")[-1]
            p = Path(path_str)
            if not p.is_file():
                return None, None, None, None
            size = p.stat().st_size
            try:
                with wave.open(str(p), "rb") as wf:
                    sr = wf.getframerate()
                    dur = round(wf.getnframes() / float(sr), 2) if sr > 0 else None
                    return size, sr, dur, p.name
            except Exception:
                return size, None, None, p.name

        for row in rows:
            cid = row["call_id"]
            seen_calls.add(cid)
            sess = manager.get_call(cid)
            fsize, wav_sr, wav_dur, fname = _inspect_wav(row.get("output_wav_path"))
            enriched.append(
                {
                    **row,
                    "session_id": sess.session_id if sess else "",
                    "sample_rate": sess.sample_rate if sess else (wav_sr or cfg.default_sample_rate),
                    "audio_duration_seconds": sess.duration_seconds() if sess else wav_dur,
                    "bytes_received": sess.bytes_received if sess else (fsize or 0),
                    "chunks_received": sess.chunks_received if sess else 0,
                    "file_size_bytes": fsize,
                    "wav_filename": fname,
                    "stt_status": sess.stt_status if sess else "completed",
                    "language_confidence": sess.language_confidence if sess else None,
                    "audio_url": f"/calls/{cid}/audio",
                }
            )

        for cid, sess in manager.calls_by_id.items():
            if cid in seen_calls:
                continue
            if sess.bytes_received == 0 and not sess.output_wav_path:
                continue
            enriched.append(
                {
                    "call_id": cid,
                    "incident_id": cid,
                    "phone_number": sess.from_number,
                    "start_time": sess.started_at,
                    "call_status": sess.state,
                    "incident_status": "LIVE",
                    "medical_score": sess.urgency_score,
                    "symptoms": list(sess.matched_codes),
                    "flags": list(sess.filter_flags),
                    "detected_language": sess.detected_language,
                    "original_transcript": sess.original_transcript,
                    "english_transcript": sess.english_transcript,
                    "output_wav_path": str(sess.output_wav_path) if sess.output_wav_path else None,
                    "session_id": sess.session_id,
                    "sample_rate": sess.sample_rate,
                    "audio_duration_seconds": sess.duration_seconds(),
                    "bytes_received": sess.bytes_received,
                    "chunks_received": sess.chunks_received,
                    "file_size_bytes": sess.output_wav_path.stat().st_size if (sess.output_wav_path and sess.output_wav_path.is_file()) else sess.bytes_received,
                    "wav_filename": sess.output_wav_path.name if sess.output_wav_path else f"{cid}_live.wav",
                    "stt_status": sess.stt_status,
                    "language_confidence": sess.language_confidence,
                    "audio_url": f"/calls/{cid}/audio",
                }
            )
        return {"count": len(enriched), "recordings": enriched}

    @app.post("/calls/simulate")
    async def simulate_test_call(request: Request, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Ingest a simulated emergency call through the full triage + DB pipeline."""
        _require_auth(request, ("Dispatcher", "Supervisor"))
        phone_number = str(payload.get("phone_number") or "+919820012345").strip()
        language_code = str(payload.get("language_code") or "en-IN").strip()
        original_text = str(payload.get("original_text") or "").strip()
        english_text = str(payload.get("english_text") or original_text).strip()
        if not original_text and not english_text and not payload.get("silent"):
            raise HTTPException(
                status_code=422,
                detail="Provide original_text/english_text or set silent=true",
            )

        confidence = float(payload.get("confidence", 0.94 if not payload.get("silent") else 0.35))
        duration_s = float(payload.get("duration_seconds", 0.2 if payload.get("silent") else 1.5))
        silent = bool(payload.get("silent", False))
        keep_live = bool(payload.get("keep_live", False))
        priority_customer = bool(payload.get("priority_customer", False))

        sample_rate = cfg.default_sample_rate
        pcm_bytes = b""
        if not silent:
            sample_dir = Path(__file__).resolve().parent.parent / "sample_audio"
            sample_name = str(payload.get("sample_audio_file") or "").strip()
            if not sample_name and bool(payload.get("use_sample_voice", True)):
                sample_map = {
                    "en-IN": "emergency_en.wav",
                    "hi-IN": "emergency_hi.wav",
                    "mr-IN": "emergency_mr.wav",
                }
                sample_name = sample_map.get(language_code, "")
            if sample_name:
                sample_path = (sample_dir / sample_name).resolve()
                if sample_path.is_file() and sample_path.parent == sample_dir.resolve():
                    try:
                        with wave.open(str(sample_path), "rb") as wf:
                            if wf.getsampwidth() == 2 and wf.getnchannels() == 1:
                                sample_rate = wf.getframerate()
                                pcm_bytes = wf.readframes(wf.getnframes())
                    except Exception:
                        pcm_bytes = b""

        if not pcm_bytes:
            num_samples = max(1, int(sample_rate * max(0.1, duration_s)))
            if silent:
                pcm_bytes = b"\x00\x00" * num_samples
            else:
                pcm_bytes = b"".join(
                    struct.pack("<h", int(1800 * math.sin(2.0 * math.pi * 440.0 * idx / sample_rate)))
                    for idx in range(num_samples)
                )

        session = manager.create_session(sample_rate=sample_rate)
        sim_call_id = f"sim-{uuid.uuid4().hex[:8]}"
        start_event = StartEvent(
            event="start",
            stream_sid=f"sim-stream-{uuid.uuid4().hex[:8]}",
            start={
                "stream_sid": f"sim-stream-{uuid.uuid4().hex[:8]}",
                "call_sid": sim_call_id,
                "account_sid": cfg.exotel_account_sid or "sim-account",
                "from": phone_number,
                "to": "112",
                "custom_parameters": {
                    "call_id": sim_call_id,
                    "priority_customer": "true" if priority_customer else "false",
                },
                "media_format": {
                    "encoding": "slin",
                    "sample_rate": sample_rate,
                    "bit_rate": 16,
                },
            },
        )
        session = manager.bind_call_id(session, start_event)
        session.stt_status = "streaming" if keep_live else "completed"
        session._pcm_buffer.extend(pcm_bytes)
        session.bytes_received = len(pcm_bytes)
        session.chunks_received = max(1, len(pcm_bytes) // 320)
        actual_duration = session.duration_seconds() or duration_s

        prior = manager.caller_history.get_prior_non_emergency_count(phone_number)
        if original_text or english_text:
            session.handle_transcript_update(
                TranscriptUpdate(
                    event_type="transcript.final",
                    original_text=original_text,
                    english_text=english_text,
                    language_code=language_code,
                    is_final=True,
                    language_confidence=confidence,
                    start_s=0.0,
                    end_s=actual_duration,
                ),
                prior_non_emergency_calls=prior,
                low_confidence_threshold=cfg.low_confidence_threshold,
                min_speech_seconds=cfg.min_speech_seconds,
                silent_rms_threshold=cfg.silent_rms_threshold,
                repeated_call_threshold=cfg.repeated_call_threshold,
            )
        else:
            session.detected_language = language_code
            session.language_confidence = confidence
            session.evaluate_triage(
                prior_non_emergency_calls=prior,
                low_confidence_threshold=cfg.low_confidence_threshold,
                min_speech_seconds=cfg.min_speech_seconds,
                silent_rms_threshold=cfg.silent_rms_threshold,
                repeated_call_threshold=cfg.repeated_call_threshold,
            )

        if bool(payload.get("run_llm", False)) and active_llm_advisor is not None:
            try:
                llm_res = await active_llm_advisor(session.english_transcript)
                session.evaluate_triage(
                    prior_non_emergency_calls=prior,
                    llm_assessment=llm_res,
                    low_confidence_threshold=cfg.low_confidence_threshold,
                    min_speech_seconds=cfg.min_speech_seconds,
                    silent_rms_threshold=cfg.silent_rms_threshold,
                    repeated_call_threshold=cfg.repeated_call_threshold,
                )
            except Exception as exc:
                _record_system_alert("scoring", f"Simulated LLM scoring failed: {exc}", session.call_id)
                session.flag_human_review(f"LLM scoring error: {exc}")

        if not keep_live:
            manager.caller_history.record_call_outcome(
                session.call_id,
                phone_number,
                has_emergency_content=bool(session.matched_codes and session.urgency_score >= 40),
            )
            manager.complete_session(session, abrupt=False, transferred=False)

        _sync_session_to_db(session)
        synced = repo.get_incident(session.call_id)
        if synced is not None:
            inc_id = synced["incident_id"]
            if payload.get("lat") is not None and payload.get("lon") is not None:
                repo.update_incident_location(
                    inc_id,
                    lat=float(payload["lat"]),
                    lon=float(payload["lon"]),
                    location_text=str(payload.get("location_text") or payload.get("landmark") or ""),
                    landmark=str(payload.get("landmark") or ""),
                    location_source="manual",
                    actor="SIMULATOR",
                )
            elif payload.get("landmark"):
                repo.update_incident_location(
                    inc_id,
                    lat=None,
                    lon=None,
                    location_text=str(payload["landmark"]),
                    landmark=str(payload["landmark"]),
                    location_source="landmark",
                    actor="SIMULATOR",
                )

        return {
            "status": "simulated",
            "call_id": session.call_id,
            "call": session.to_summary(),
            "incident": repo.get_incident(session.call_id),
        }

    @app.post("/calls/simulate-audio")
    async def simulate_mic_audio_call(
        request: Request,
        payload: dict[str, Any] = Body(...),
    ) -> dict[str, Any]:
        """Ingest recorded microphone WAV audio, save full recording, and run live Sarvam STT."""
        _require_auth(request, ("Dispatcher", "Supervisor"))
        wav_b64 = str(payload.get("wav_base64") or "").strip()
        if not wav_b64:
            raise HTTPException(status_code=422, detail="wav_base64 is required")
        try:
            raw_wav = base64.b64decode(wav_b64, validate=True)
            with wave.open(io.BytesIO(raw_wav), "rb") as wf:
                if wf.getnchannels() != 1 or wf.getsampwidth() != 2:
                    raise HTTPException(status_code=422, detail="WAV must be mono 16-bit PCM")
                sample_rate = wf.getframerate()
                pcm_bytes = wf.readframes(wf.getnframes())
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"Invalid WAV payload: {exc}")

        phone_number = str(payload.get("phone_number") or "+919820012345").strip()
        language_code = str(payload.get("language_code") or cfg.sarvam_language_code).strip()
        priority_customer = bool(payload.get("priority_customer", False))

        session = manager.create_session(sample_rate=sample_rate)
        call_id = f"mic-{uuid.uuid4().hex[:8]}"
        start_event = StartEvent(
            event="start",
            stream_sid=f"mic-stream-{uuid.uuid4().hex[:8]}",
            start={
                "stream_sid": f"mic-stream-{uuid.uuid4().hex[:8]}",
                "call_sid": call_id,
                "account_sid": "mic-recorder",
                "from": phone_number,
                "to": "112",
                "custom_parameters": {
                    "call_id": call_id,
                    "priority_customer": "true" if priority_customer else "false",
                },
                "media_format": {"encoding": "slin", "sample_rate": sample_rate, "bit_rate": 16},
            },
        )
        session = manager.bind_call_id(session, start_event)
        session._pcm_buffer.extend(pcm_bytes)
        session.bytes_received = len(pcm_bytes)
        chunk_bytes = max(320, int(sample_rate * 2 * 0.1))
        session.chunks_received = max(1, (len(pcm_bytes) + chunk_bytes - 1) // chunk_bytes)

        pending_llm_tasks: set[asyncio.Task[None]] = set()
        sarvam_session = await _start_sarvam_for_session(session, language_code, pending_llm_tasks)
        if sarvam_session is not None and sarvam_session.is_active:
            for offset in range(0, len(pcm_bytes), chunk_bytes):
                chunk = pcm_bytes[offset : offset + chunk_bytes]
                await sarvam_session.send_audio_base64(base64.b64encode(chunk).decode("ascii"))
                await asyncio.sleep(0.02)
            await sarvam_session.close(send_end=True)
            if session.stt_status in ("streaming", "reconnecting"):
                session.stt_status = "completed"

        if pending_llm_tasks:
            await asyncio.gather(*list(pending_llm_tasks), return_exceptions=True)

        fallback_text = str(payload.get("fallback_text") or "").strip()
        if not session.original_transcript and fallback_text:
            prior = manager.caller_history.get_prior_non_emergency_count(phone_number)
            session.handle_transcript_update(
                TranscriptUpdate(
                    event_type="transcript.final",
                    original_text=fallback_text,
                    english_text=fallback_text,
                    language_code=language_code,
                    is_final=True,
                    language_confidence=0.9,
                ),
                prior_non_emergency_calls=prior,
            )

        prior = manager.caller_history.get_prior_non_emergency_count(phone_number)
        session.evaluate_triage(
            prior_non_emergency_calls=prior,
            low_confidence_threshold=cfg.low_confidence_threshold,
            min_speech_seconds=cfg.min_speech_seconds,
            silent_rms_threshold=cfg.silent_rms_threshold,
            repeated_call_threshold=cfg.repeated_call_threshold,
        )
        manager.caller_history.record_call_outcome(
            session.call_id,
            phone_number,
            has_emergency_content=bool(session.matched_codes and session.urgency_score >= 40),
        )
        manager.complete_session(session, abrupt=False, transferred=False)
        await _upload_recording_if_configured(session)
        _sync_session_to_db(session)
        synced = repo.get_incident(session.call_id)
        if synced is not None and payload.get("landmark"):
            repo.update_incident_location(
                synced["incident_id"],
                lat=None,
                lon=None,
                location_text=str(payload["landmark"]),
                landmark=str(payload["landmark"]),
                location_source="landmark",
                actor="MIC_RECORDER",
            )
        return {
            "status": "recorded",
            "call_id": session.call_id,
            "call": session.to_summary(),
            "incident": repo.get_incident(session.call_id),
        }

    @app.get("/calls/{call_id}/audio")
    async def get_call_audio(request: Request, call_id: str, download: bool = False) -> Response:
        """Serve full recorded or live WAV audio from local disk or Supabase Storage (no-cache)."""
        _require_auth(request)
        session = manager.get_call(call_id)
        cloud_ref: str | None = (
            session.custom_parameters.get("cloud_audio_url") if session is not None else None
        )
        wav_path: Path | None = session.output_wav_path if session is not None else None
        if wav_path is None and not cloud_ref:
            inc = repo.get_incident(call_id)
            raw_path = str((inc or {}).get("output_wav_path") or "")
            if raw_path.startswith("supabase://"):
                cloud_ref = raw_path
            elif raw_path:
                wav_path = Path(raw_path)
        if wav_path is None and not cloud_ref:
            audio_dir = cfg.resolve_audio_dir()
            if audio_dir.is_dir():
                matches = sorted(audio_dir.glob(f"{call_id}_*.wav"))
                if matches:
                    wav_path = matches[-1]

        disposition = f"attachment; filename={call_id}.wav" if download else f"inline; filename={call_id}.wav"
        no_cache_headers = {
            "Content-Disposition": disposition,
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        }
        if wav_path is not None and wav_path.is_file():
            return FileResponse(
                path=wav_path,
                media_type="audio/wav",
                headers=no_cache_headers,
            )

        if cloud_ref:
            cloud_bytes = await download_wav_from_supabase(cfg, cloud_ref)
            if cloud_bytes:
                return Response(
                    content=cloud_bytes,
                    media_type="audio/wav",
                    headers=no_cache_headers,
                )

        if session is not None:
            live_wav = session.build_live_wav_bytes()
            if live_wav:
                return Response(
                    content=live_wav,
                    media_type="audio/wav",
                    headers=no_cache_headers,
                )

        raise HTTPException(status_code=404, detail="Captured audio WAV not found")

    @app.get("/calls/{call_id}")
    async def get_call_detail(request: Request, call_id: str) -> dict[str, Any]:
        """Retrieve a canonical call record by call_id."""
        _require_auth(request)
        session = manager.get_call(call_id)
        if session is None:
            raise HTTPException(status_code=404, detail="Call not found")
        return session.to_summary()

    @app.get("/employees/active")
    async def list_active_employees(
        request: Request,
        include_inactive: bool = False,
    ) -> dict[str, Any]:
        """List active Exotel co-workers/employees available to receive transferred calls."""
        _require_auth(request)
        all_employees = await active_users_fetcher()
        items = all_employees if include_inactive else [e for e in all_employees if e.get("active")]
        return {
            "count": len(items),
            "total_employees": len(all_employees),
            "active_count": sum(1 for e in all_employees if e.get("active")),
            "employees": items,
        }

    @app.post("/calls/{call_id}/transfer")
    async def transfer_call_to_human(
        request: Request,
        call_id: str,
        payload: dict[str, Any] | None = Body(default=None),
    ) -> dict[str, Any]:
        """Trigger immediate handoff of an active Voicebot call to a chosen employee or human agent."""
        claims = _require_auth(request, ("Dispatcher", "Supervisor"))
        session = manager.get_call(call_id)
        if session is None:
            raise HTTPException(status_code=404, detail="Call not found")
        if session.state in ("CLOSED", "DISCONNECTED", "TRANSFERRED"):
            raise HTTPException(status_code=409, detail=f"Call is already {session.state}")

        body = payload or {}
        target = str(body.get("target") or cfg.human_agent_numbers).strip()
        employee_name = str(body.get("employee_name") or "").strip()
        mode = str(body.get("mode") or "pstn").strip().lower()
        reason = str(
            body.get("reason")
            or (f"Transferred to active employee {employee_name} ({target})" if employee_name else "Operator requested transfer to human agent")
        )
        pending_pstn_transfers[call_id] = target
        pending_laptop_transfers.pop(call_id, None)
        manager.broadcast_event({"event_type": "human_transfer.ended", "call_id": call_id})

        if mode == "pstn":
            # Ensure /ws/exotel hands off to Exotel Connect immediately instead of holding in laptop mode
            session.human_transfer_state = "NONE"
            session.request_transfer(target, reason=reason)
            if session.callback_id and hasattr(repo, "update_voice_callback"):
                _emit_callback_update(
                    repo.update_voice_callback(
                        session.callback_id,
                        actor=str(claims.get("name") or "DISPATCHER"),
                        reason=reason,
                        status="TRANSFERRED_TO_HUMAN",
                        outcome=f"TRANSFERRED_TO_{employee_name or target}",
                        transfer_requested=True,
                        completed_at=datetime.now(timezone.utc).isoformat(),
                    )
                )
            session.close_outbound_bridge()
        else:
            session.request_transfer(target, reason=reason)

        _sync_session_to_db(session)
        return {
            "status": "transfer_initiated",
            "call_id": call_id,
            "transfer_target": target,
            "employee_name": employee_name,
            "transfer_reason": reason,
        }

    @app.websocket("/ws/dashboard")
    async def subscribe_dashboard_events(websocket: WebSocket) -> None:
        """Global WebSocket stream pushing live transcripts, calls, and alerts to Dashboard."""
        if cfg.enforce_access_control:
            tok = _extract_ws_token(websocket)
            if not tok or verify_session_token(tok, cfg.auth_secret) is None:
                await websocket.close(code=4401, reason="Unauthorized")
                return

        await websocket.accept()
        queue = manager.subscribe_events()
        try:
            await websocket.send_json(
                {
                    "event_type": "dashboard.connected",
                    "active_calls": len(manager.active_sessions),
                }
            )
            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=1.0)
                    await websocket.send_json(item)
                except asyncio.TimeoutError:
                    await websocket.send_json({"event_type": "ping"})
        except WebSocketDisconnect:
            pass
        finally:
            manager.unsubscribe_events(queue)

    @app.websocket("/ws/calls/{call_id}/audio")
    async def stream_live_caller_audio(websocket: WebSocket, call_id: str) -> None:
        """Stream live 16-bit PCM caller audio chunks in real time to browser Listen Live player."""
        if cfg.enforce_access_control:
            tok = _extract_ws_token(websocket)
            if not tok or verify_session_token(tok, cfg.auth_secret) is None:
                await websocket.close(code=4401, reason="Unauthorized")
                return

        session = manager.get_session(call_id)
        if session is None:
            await websocket.close(code=4404, reason="Call not found")
            return
        if session.state not in ("CONNECTED", "STREAMING", "TRANSFER_PENDING"):
            await websocket.close(code=1000, reason="Call already ended")
            return

        await websocket.accept()
        await websocket.send_json(
            {
                "event_type": "audio.init",
                "call_id": session.call_id,
                "sample_rate": session.sample_rate,
                "channels": 1,
                "state": session.state,
            }
        )
        audio_queue = session.subscribe_audio()
        try:
            while session.state in ("CONNECTED", "STREAMING", "TRANSFER_PENDING") or not audio_queue.empty():
                try:
                    chunk = await asyncio.wait_for(audio_queue.get(), timeout=0.25)
                    await websocket.send_json(
                        {
                            "event_type": "audio.chunk",
                            "sample_rate": session.sample_rate,
                            "pcm_b64": base64.b64encode(chunk).decode("ascii"),
                        }
                    )
                except asyncio.TimeoutError:
                    continue
            try:
                await websocket.send_json({"event_type": "audio.ended", "call_id": session.call_id})
                await websocket.close(code=1000, reason="call_ended")
            except Exception:
                pass
        except WebSocketDisconnect:
            pass
        finally:
            session.unsubscribe_audio(audio_queue)

    # -----------------------------------------------------------------
    # Laptop Human Transfer Queue & Full-Duplex Dispatcher Audio Bridge
    # -----------------------------------------------------------------
    @app.get("/human-transfers")
    async def list_human_transfers(request: Request) -> dict[str, Any]:
        """List active calls requesting human pickup or currently bridged on laptop."""
        _require_auth(request)
        active = [
            info
            for info in pending_laptop_transfers.values()
            if info.get("call_id") in manager.calls_by_id
            and manager.calls_by_id[info["call_id"]].state in ("CONNECTED", "STREAMING", "TRANSFER_PENDING")
        ]
        return {"count": len(active), "transfers": active}

    @app.post("/calls/{call_id}/human-bridge/hangup")
    async def hangup_human_bridge(request: Request, call_id: str) -> dict[str, Any]:
        """End a bridged/held human transfer call from the dispatcher laptop."""
        _require_auth(request, ("Dispatcher", "Supervisor"))
        session = manager.get_call(call_id)
        pending_laptop_transfers.pop(call_id, None)
        manager.broadcast_event({"event_type": "human_transfer.ended", "call_id": call_id})
        if session is None:
            raise HTTPException(status_code=404, detail="Call not found")
        session.close_outbound_bridge()
        return {"status": "hung_up", "call_id": call_id}

    @app.websocket("/ws/dispatcher-bridge/{call_id}")
    async def dispatcher_laptop_audio_bridge(websocket: WebSocket, call_id: str) -> None:
        """Full-duplex 2-way voice bridge between dispatcher's laptop browser and caller's Exotel stream."""
        if cfg.enforce_access_control:
            tok = _extract_ws_token(websocket)
            if not tok or verify_session_token(tok, cfg.auth_secret) is None:
                await websocket.close(code=4401, reason="Unauthorized")
                return

        session = manager.get_session(call_id) or manager.get_call(call_id)
        if session is None or session.state not in ("CONNECTED", "STREAMING", "TRANSFER_PENDING"):
            await websocket.close(code=4404, reason="Active call not found")
            return

        await websocket.accept()
        session.human_transfer_state = "CONNECTED"
        session.clear_outbound_bridge()
        if call_id in pending_laptop_transfers:
            pending_laptop_transfers[call_id]["human_transfer_state"] = "CONNECTED"
        if session.callback_id and hasattr(repo, "update_voice_callback"):
            cb_upd = repo.update_voice_callback(
                session.callback_id,
                actor="LAPTOP_DISPATCHER",
                reason="Dispatcher answered call on laptop",
                status="CONNECTED_TO_HUMAN",
                outcome="BRIDGED_LAPTOP_CALL",
                transfer_requested=True,
            )
            _emit_callback_update(cb_upd)
        manager.broadcast_event(
            {
                "event_type": "human_transfer.connected",
                "call_id": session.call_id,
                "phone_number": session.from_number,
            }
        )
        await websocket.send_json(
            {
                "event_type": "bridge.connected",
                "call_id": session.call_id,
                "phone_number": session.from_number,
                "sample_rate": session.sample_rate,
            }
        )

        audio_queue = session.subscribe_audio()
        hangup_requested = False

        async def _send_caller_to_laptop() -> None:
            while session.state in ("CONNECTED", "STREAMING", "TRANSFER_PENDING") or not audio_queue.empty():
                try:
                    chunk = await asyncio.wait_for(audio_queue.get(), timeout=0.25)
                    await websocket.send_json(
                        {
                            "event_type": "audio.chunk",
                            "sample_rate": session.sample_rate,
                            "pcm_b64": base64.b64encode(chunk).decode("ascii"),
                        }
                    )
                except asyncio.TimeoutError:
                    continue

        async def _recv_laptop_to_caller() -> None:
            nonlocal hangup_requested
            while True:
                msg = await websocket.receive()
                if msg.get("type") == "websocket.disconnect":
                    break
                if msg.get("bytes"):
                    session.enqueue_outbound_audio(msg["bytes"])
                    continue
                txt = msg.get("text")
                if not txt:
                    continue
                data = json.loads(txt)
                etype = data.get("event_type")
                if etype == "dispatcher.audio" and data.get("pcm_b64"):
                    pcm = base64.b64decode(data["pcm_b64"])
                    session.enqueue_outbound_audio(pcm)
                elif etype == "hangup":
                    hangup_requested = True
                    break

        sender_task = asyncio.create_task(_send_caller_to_laptop())
        receiver_task = asyncio.create_task(_recv_laptop_to_caller())
        try:
            done, pending = await asyncio.wait(
                {sender_task, receiver_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for p in pending:
                p.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        except WebSocketDisconnect:
            pass
        finally:
            session.unsubscribe_audio(audio_queue)
            pending_laptop_transfers.pop(session.call_id, None)
            manager.broadcast_event({"event_type": "human_transfer.ended", "call_id": session.call_id})
            if hangup_requested:
                session.close_outbound_bridge()
            try:
                await websocket.close(code=1000, reason="bridge_ended")
            except Exception:
                pass

    @app.websocket("/ws/transcripts/{session_id}")
    async def subscribe_transcripts(websocket: WebSocket, session_id: str) -> None:
        """Stream live partial, final, triage, and alert events for a session or call_id."""
        session = manager.get_session(session_id)
        if session is None:
            await websocket.close(code=4404, reason="Session not found")
            return

        await websocket.accept()
        queue = session.subscribe_transcripts()
        try:
            for existing in session.transcript_events:
                await websocket.send_json(existing)

            while session.state in ("CONNECTED", "STREAMING", "TRANSFER_PENDING") or not queue.empty():
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=0.25)
                    await websocket.send_json(item)
                except asyncio.TimeoutError:
                    continue
        except WebSocketDisconnect:
            pass
        finally:
            session.unsubscribe_transcripts(queue)

    async def _run_llm_triage_update(session: CallStreamSession) -> None:
        """Invoke raise-only LLM advisor on finalized speech and refresh 7-layer triage."""
        if active_llm_advisor is None:
            return
        text_for_llm = session.english_transcript or session.original_transcript
        if not text_for_llm.strip():
            return
        prior = manager.caller_history.get_prior_non_emergency_count(session.from_number)
        try:
            assessment = await active_llm_advisor(text_for_llm)
            snapshot = session.evaluate_triage(
                prior_non_emergency_calls=prior,
                llm_assessment=assessment,
                low_confidence_threshold=cfg.low_confidence_threshold,
                min_speech_seconds=cfg.min_speech_seconds,
                silent_rms_threshold=cfg.silent_rms_threshold,
                repeated_call_threshold=cfg.repeated_call_threshold,
            )
            _sync_session_to_db(session)
            for queue in list(session._subscribers):
                queue.put_nowait(
                    {
                        "event_type": "triage.updated",
                        "call_id": session.call_id,
                        "session_id": session.session_id,
                        "triage": snapshot,
                    }
                )
        except Exception as exc:
            err_msg = str(exc)
            session.evaluate_triage(
                prior_non_emergency_calls=prior,
                llm_error=err_msg,
                low_confidence_threshold=cfg.low_confidence_threshold,
                min_speech_seconds=cfg.min_speech_seconds,
                silent_rms_threshold=cfg.silent_rms_threshold,
                repeated_call_threshold=cfg.repeated_call_threshold,
            )
            session.flag_human_review(f"LLM scoring failed: {err_msg}")
            _record_system_alert("scoring", err_msg, session.call_id)
            _sync_session_to_db(session)

    async def _start_sarvam_for_session(
        session: CallStreamSession,
        language_hint: str | None,
        pending_llm_tasks: set[asyncio.Task[None]],
        on_transcript_cb: Callable[[TranscriptUpdate], Any] | None = None,
    ) -> SarvamLiveSession | None:
        """Initialize and connect SarvamLiveSession with live triage & fallback rules."""
        if not cfg.sarvam_enable_live_stt:
            session.stt_status = "disabled"
            return None
        if not cfg.sarvam_api_key and sarvam_session_factory is None:
            session.stt_status = "unconfigured"
            return None

        def on_transcript(update: TranscriptUpdate) -> None:
            prior = manager.caller_history.get_prior_non_emergency_count(session.from_number)
            session.handle_transcript_update(
                update,
                prior_non_emergency_calls=prior,
                low_confidence_threshold=cfg.low_confidence_threshold,
                min_speech_seconds=cfg.min_speech_seconds,
                silent_rms_threshold=cfg.silent_rms_threshold,
                repeated_call_threshold=cfg.repeated_call_threshold,
            )
            _sync_session_to_db(session)
            if update.is_final and active_llm_advisor is not None:
                task = asyncio.create_task(_run_llm_triage_update(session))
                pending_llm_tasks.add(task)
                task.add_done_callback(pending_llm_tasks.discard)
            if on_transcript_cb is not None:
                on_transcript_cb(update)

        def on_error(err: str) -> None:
            session.stt_error = err
            session.flag_human_review(err, stt_status="error")
            _record_system_alert("transcription", err, session.call_id)

        def on_reconnect(attempt: int) -> None:
            session.stt_reconnect_attempts = attempt
            session.stt_status = "reconnecting"

        sarvam_sess = factory(
            cfg,
            session.sample_rate,
            language_hint,
            on_transcript,
            on_error,
        )
        sarvam_sess.call_id = session.call_id
        if sarvam_sess.concurrency_limiter is None:
            sarvam_sess.concurrency_limiter = limiter
        if sarvam_sess.on_reconnect is None:
            sarvam_sess.on_reconnect = on_reconnect

        try:
            connected = await sarvam_sess.start()
        except Exception as exc:
            on_error(f"Sarvam STT start exception: {exc}")
            return None
        if connected:
            session.stt_status = "streaming"
            return sarvam_sess

        if sarvam_sess.concurrency_rejected:
            session.flag_human_review(
                session.stt_error or "Sarvam concurrency limit reached; routed to human review.",
                stt_status="concurrency_limit_human_fallback",
            )
        elif session.stt_status != "error":
            session.flag_human_review(
                session.stt_error or "Sarvam STT unavailable; routed to human review.",
                stt_status="unavailable",
            )
        return None

    async def _finalize_rest_stt_if_missing(
        session: CallStreamSession,
        pending_llm_tasks: set[asyncio.Task[None]],
    ) -> None:
        """Run Sarvam REST STT (`saaras:v3`) on audible call audio if streaming emitted no final text."""
        if not cfg.sarvam_enable_live_stt or session.final_original_segments:
            return
        if session.stt_status in ("error", "disabled", "unconfigured", "concurrency_limit_human_fallback"):
            return
        if not cfg.sarvam_api_key and rest_stt_transcriber is None:
            return
        if session.bytes_received < 1600:
            return
        rms = compute_pcm_rms(bytes(session._pcm_buffer))
        if rms < min(cfg.silent_rms_threshold, 50.0):
            return

        wav_bytes = session.build_live_wav_bytes()
        if not wav_bytes:
            return

        transcriber = rest_stt_transcriber or transcribe_wav_rest
        update = await transcriber(cfg, wav_bytes)
        if update is None or not update.original_text.strip():
            return

        prior = manager.caller_history.get_prior_non_emergency_count(session.from_number)
        session.handle_transcript_update(
            update,
            prior_non_emergency_calls=prior,
            low_confidence_threshold=cfg.low_confidence_threshold,
            min_speech_seconds=cfg.min_speech_seconds,
            silent_rms_threshold=cfg.silent_rms_threshold,
            repeated_call_threshold=cfg.repeated_call_threshold,
        )
        session.stt_status = "completed"
        if active_llm_advisor is not None:
            task = asyncio.create_task(_run_llm_triage_update(session))
            pending_llm_tasks.add(task)
            task.add_done_callback(pending_llm_tasks.discard)
        _sync_session_to_db(session)

    async def _send_greeting(websocket: WebSocket, session: CallStreamSession) -> None:
        """Send an Exotel-aligned outbound PCM greeting followed by a mark event."""
        if not cfg.exotel_enable_greeting or not session.stream_sid:
            return
        pcm = load_greeting_pcm(cfg.resolve_greeting_wav_path(), sample_rate=session.sample_rate)
        frames = build_outbound_media_frames(pcm, session.stream_sid, mark_name="greeting_done")
        for frame in frames:
            await websocket.send_json(frame)
        session.greeting_sent = True
        session.greeting_bytes = len(pcm)

    async def _run_outbound_audio_pump(ws: WebSocket, sess: CallStreamSession) -> None:
        """Stream dispatcher microphone PCM bytes toward the live Exotel WebSocket with bounded latency."""
        try:
            while True:
                pcm_or_none = await sess._outbound_audio_queue.get()
                # Drop stale buffered mic frames if queue backs up (>200ms) so live audio stays real-time
                while pcm_or_none not in (None, b"__CLEAR__") and sess._outbound_audio_queue.qsize() >= 2:
                    try:
                        nxt = sess._outbound_audio_queue.get_nowait()
                        if nxt in (None, b"__CLEAR__"):
                            pcm_or_none = nxt
                            break
                        pcm_or_none = nxt
                    except asyncio.QueueEmpty:
                        break

                if pcm_or_none is None:
                    if sess.stream_sid:
                        await ws.send_json({"event": "clear", "stream_sid": sess.stream_sid})
                    await ws.close(code=1000, reason="dispatcher_hangup")
                    break
                if pcm_or_none == b"__CLEAR__":
                    if sess.stream_sid:
                        await ws.send_json({"event": "clear", "stream_sid": sess.stream_sid})
                    continue
                if sess.stream_sid:
                    if len(pcm_or_none) >= 320 and len(pcm_or_none) % 320 == 0 and len(pcm_or_none) <= 96000:
                        await ws.send_json(
                            {
                                "event": "media",
                                "stream_sid": sess.stream_sid,
                                "media": {"payload": encode_pcm_chunk(pcm_or_none)},
                            }
                        )
                    else:
                        for frame in build_outbound_media_frames(pcm_or_none, sess.stream_sid, mark_name=""):
                            await ws.send_json(frame)
        except (asyncio.CancelledError, WebSocketDisconnect, RuntimeError):
            pass

    async def _activate_laptop_hold(
        sess: CallStreamSession,
        *,
        reason: str,
        cb_id: str = "",
        incident_id: str = "",
        phone_number: str = "",
    ) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        sess.human_transfer_state = "REQUESTED"
        sess.transfer_requested = True
        sess.transfer_reason = reason
        sess.transfer_target = "LAPTOP_DISPATCHER"
        sess.transfer_requested_at = now_iso
        sess.state = "TRANSFER_PENDING"
        if cb_id:
            sess.callback_id = cb_id
        info = {
            "event_type": "human_transfer.requested",
            "call_id": sess.call_id,
            "incident_id": incident_id or f"INC-{sess.call_id}",
            "callback_id": cb_id,
            "phone_number": phone_number or sess.from_number,
            "reason": reason,
            "human_transfer_state": "REQUESTED",
            "timestamp": now_iso,
        }
        pending_laptop_transfers[sess.call_id] = dict(info)
        manager.broadcast_event(info)

    @app.websocket("/ws/exotel")
    async def exotel_stream(websocket: WebSocket) -> None:
        """Accept Exotel AgentStream WebSocket, transcribe live, filter, score, and persist."""
        query_rate = websocket.query_params.get("sample-rate")
        sample_rate = _parse_sample_rate_param(query_rate, cfg.default_sample_rate)

        await websocket.accept()
        session = manager.create_session(sample_rate=sample_rate)

        sarvam_session: SarvamLiveSession | None = None
        outbound_pump_task: asyncio.Task[None] | None = None
        pending_llm_tasks: set[asyncio.Task[None]] = set()
        stop_received = False
        transferred = False

        try:
            while True:
                recv_task = asyncio.create_task(websocket.receive_text())
                transfer_task = asyncio.create_task(session._transfer_event.wait())
                done, pending = await asyncio.wait(
                    {recv_task, transfer_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for p in pending:
                    p.cancel()
                    try:
                        await p
                    except (asyncio.CancelledError, WebSocketDisconnect):
                        pass

                if transfer_task in done and session.transfer_requested:
                    if cfg.human_transfer_mode.lower() == "laptop" and session.human_transfer_state != "NONE":
                        session._transfer_event.clear()
                    else:
                        transferred = True
                        if session.stream_sid:
                            await websocket.send_json({"event": "clear", "stream_sid": session.stream_sid})
                        if sarvam_session is not None:
                            await sarvam_session.close(send_end=True)
                            if session.stt_status in ("streaming", "reconnecting"):
                                session.stt_status = "completed"
                        await websocket.close(code=1000, reason="transfer_to_human")
                        break

                try:
                    raw_text = recv_task.result()
                except RuntimeError:
                    break
                try:
                    payload = json.loads(raw_text)
                    if not isinstance(payload, dict):
                        raise ValueError("WebSocket message must be a JSON object")
                    event = parse_exotel_event(payload)
                except (json.JSONDecodeError, ValidationError, ValueError) as exc:
                    session.error = str(exc)
                    await websocket.send_json({"event": "error", "detail": str(exc)})
                    continue

                if isinstance(event, ConnectedEvent):
                    session.protocol = event.protocol
                    session.protocol_version = event.version
                elif isinstance(event, StartEvent):
                    session = manager.bind_call_id(session, event)
                    if outbound_pump_task is None:
                        outbound_pump_task = asyncio.create_task(_run_outbound_audio_pump(websocket, session))
                    await _send_greeting(websocket, session)
                    lang_hint = str(session.custom_parameters.get("language_code") or cfg.sarvam_language_code)
                    sarvam_session = await _start_sarvam_for_session(
                        session, lang_hint, pending_llm_tasks
                    )
                    _sync_session_to_db(session)
                elif isinstance(event, MediaEvent):
                    try:
                        session.handle_media(event)
                    except (binascii.Error, ValueError) as exc:
                        session.error = f"Invalid base64 media payload: {exc}"
                        await websocket.send_json({"event": "error", "detail": session.error})
                        continue

                    if sarvam_session is not None and sarvam_session.is_active:
                        await sarvam_session.send_audio_base64(event.media.payload)
                elif isinstance(event, DtmfEvent):
                    digit = event.dtmf.digit
                    session.dtmf_digits.append(digit)
                    if cfg.exotel_dtmf_transfer_digit and digit == cfg.exotel_dtmf_transfer_digit:
                        if cfg.human_transfer_mode.lower() == "laptop":
                            if session.stream_sid:
                                await websocket.send_json({"event": "clear", "stream_sid": session.stream_sid})
                            await _activate_laptop_hold(
                                session,
                                reason=f"Caller pressed DTMF {digit} requesting human transfer",
                                phone_number=session.from_number,
                            )
                            lang_cur = session.detected_language or "en-IN"
                            nat_h, en_h = get_bilingual_phrase_parts(lang_cur, "hold_for_human")
                            pcm_h, _ = await synthesize_bilingual_tts_pcm(
                                active_tts_synthesizer,
                                text_native=nat_h,
                                native_lang=lang_cur,
                                text_english=en_h,
                                sample_rate=session.sample_rate,
                            )
                            if session.stream_sid:
                                for frame in build_outbound_media_frames(pcm_h, session.stream_sid, mark_name="hold_done"):
                                    await websocket.send_json(frame)
                            _sync_session_to_db(session)
                        else:
                            session.request_transfer(
                                cfg.human_agent_numbers,
                                reason=f"Caller pressed DTMF {digit} for human transfer",
                            )
                            transferred = True
                            if session.stream_sid:
                                await websocket.send_json({"event": "clear", "stream_sid": session.stream_sid})
                            if sarvam_session is not None:
                                await sarvam_session.close(send_end=True)
                                if session.stt_status in ("streaming", "reconnecting"):
                                    session.stt_status = "completed"
                            await websocket.close(code=1000, reason="transfer_to_human")
                            break
                elif isinstance(event, MarkEvent):
                    if event.mark.name == "greeting_done":
                        session.greeting_mark_ack = True
                elif isinstance(event, ClearEvent):
                    logger.debug("Clear event call_id=%s", session.call_id)
                elif isinstance(event, StopEvent):
                    stop_received = True
                    if sarvam_session is not None:
                        await sarvam_session.close(send_end=True)
                        if session.stt_status in ("streaming", "reconnecting"):
                            session.stt_status = "completed"
                    await _finalize_rest_stt_if_missing(session, pending_llm_tasks)
                    if pending_llm_tasks:
                        await asyncio.gather(*list(pending_llm_tasks), return_exceptions=True)
                    prior = manager.caller_history.get_prior_non_emergency_count(session.from_number)
                    session.evaluate_triage(
                        prior_non_emergency_calls=prior,
                        low_confidence_threshold=cfg.low_confidence_threshold,
                        min_speech_seconds=cfg.min_speech_seconds,
                        silent_rms_threshold=cfg.silent_rms_threshold,
                        repeated_call_threshold=cfg.repeated_call_threshold,
                    )
                    session.handle_stop(event)
                    _sync_session_to_db(session)
                    await websocket.close(code=1000, reason="stream stopped cleanly")
                    break
        except WebSocketDisconnect:
            logger.info(
                "WebSocket disconnected call_id=%s session_id=%s stop_received=%s",
                session.call_id,
                session.session_id,
                stop_received,
            )
        finally:
            if outbound_pump_task is not None:
                outbound_pump_task.cancel()
            was_transfer_active = pending_laptop_transfers.pop(session.call_id, None) is not None or session.human_transfer_state != "NONE"
            session.close_outbound_bridge()
            if was_transfer_active:
                session.human_transfer_state = "ENDED"
                manager.broadcast_event({"event_type": "human_transfer.ended", "call_id": session.call_id})
            if sarvam_session is not None:
                await sarvam_session.close(send_end=stop_received or transferred)
                if session.stt_status in ("streaming", "reconnecting"):
                    session.stt_status = "completed" if (stop_received or transferred) else "disconnected"
            await _finalize_rest_stt_if_missing(session, pending_llm_tasks)
            if pending_llm_tasks:
                await asyncio.gather(*list(pending_llm_tasks), return_exceptions=True)
            prior = manager.caller_history.get_prior_non_emergency_count(session.from_number)
            session.evaluate_triage(
                prior_non_emergency_calls=prior,
                low_confidence_threshold=cfg.low_confidence_threshold,
                min_speech_seconds=cfg.min_speech_seconds,
                silent_rms_threshold=cfg.silent_rms_threshold,
                repeated_call_threshold=cfg.repeated_call_threshold,
            )
            manager.caller_history.record_call_outcome(
                session.call_id,
                session.from_number,
                has_emergency_content=bool(session.matched_codes and session.urgency_score >= 40),
            )
            manager.complete_session(session, abrupt=not (stop_received or transferred), transferred=transferred)
            if outbound_pump_task is not None:
                await asyncio.gather(outbound_pump_task, return_exceptions=True)
            await _upload_recording_if_configured(session)
            _sync_session_to_db(session)

    @app.websocket("/ws/exotel/callback")
    async def exotel_callback_stream(websocket: WebSocket) -> None:
        """Handle Voicebot AgentStream WebSocket for Phase 10 AI voice callbacks (TTS + STT + DTMF)."""
        query_rate = websocket.query_params.get("sample-rate")
        sample_rate = _parse_sample_rate_param(query_rate, cfg.default_sample_rate)
        await websocket.accept()

        session = manager.create_session(sample_rate=sample_rate)
        sarvam_session: SarvamLiveSession | None = None
        outbound_pump_task: asyncio.Task[None] | None = None
        pending_llm_tasks: set[asyncio.Task[None]] = set()
        speech_queue: asyncio.Queue[tuple[str, str]] = asyncio.Queue()

        cb_row: dict[str, Any] | None = None
        stream_sid = ""
        responded = False
        transferred = False
        stop_received = False

        async def _play_bilingual_tts(
            text_native: str,
            native_lang: str,
            text_english: str,
            mark_name: str = "callback_tts",
        ) -> None:
            if not stream_sid or not (text_native or text_english):
                return
            pcm, _mode = await synthesize_bilingual_tts_pcm(
                active_tts_synthesizer,
                text_native=text_native,
                native_lang=native_lang,
                text_english=text_english,
                sample_rate=session.sample_rate,
            )
            for frame in build_outbound_media_frames(pcm, stream_sid, mark_name=mark_name):
                await websocket.send_json(frame)

        async def _play_bilingual_phrase(lang: str, phrase_key: str) -> None:
            nat_text, en_text = get_bilingual_phrase_parts(lang, phrase_key)
            await _play_bilingual_tts(nat_text, lang, en_text, mark_name=phrase_key)

        async def _transfer_now_or_hold_laptop(reason: str, lang: str, *, mark_key: str = "transfer") -> bool:
            nonlocal transferred
            transferred = True
            mode = (str(websocket.query_params.get("transfer_mode") or cfg.human_transfer_mode or "pstn")).lower()
            if stream_sid:
                await websocket.send_json({"event": "clear", "stream_sid": stream_sid})
            if mode == "laptop":
                await _play_bilingual_phrase(lang, "hold_for_human")
                await _activate_laptop_hold(
                    session,
                    reason=reason,
                    cb_id=cb_row["id"] if cb_row else "",
                    incident_id=str(cb_row.get("incident_id") or "") if cb_row else "",
                    phone_number=str(cb_row.get("phone_number") or session.from_number) if cb_row else session.from_number,
                )
                return False
            await _play_bilingual_phrase(lang, mark_key)
            if stream_sid:
                await websocket.send_json({"event": "clear", "stream_sid": stream_sid})
            if sarvam_session is not None:
                await sarvam_session.close(send_end=True)
            await websocket.close(code=1000, reason=reason)
            return True

        async def _apply_decision(decision: DtmfDecision, *, lang: str, source_tag: str) -> bool:
            nonlocal cb_row, responded
            if cb_row is None:
                return False
            cb_id = cb_row["id"]
            if decision.outcome != "WRONG_KEY_RETRY":
                responded = True

            if decision.confirmation_state and cb_row.get("incident_id"):
                repo.set_confirmation_state(
                    incident_id=cb_row["incident_id"],
                    confirmation_state=decision.confirmation_state,
                    actor=source_tag,
                    reason=decision.detail,
                )

            if decision.alert_dispatcher:
                _record_system_alert("voice_callback", decision.detail, str(cb_row.get("call_id") or ""))

            use_laptop = (str(websocket.query_params.get("transfer_mode") or cfg.human_transfer_mode or "pstn")).lower() == "laptop"
            done_now = (decision.transfer_to_human and not use_laptop) or decision.outcome in (
                "CONFIRMED_AMBULANCE",
                "OWN_TRANSPORT_PENDING_HUMAN",
                "ARRIVED_OK",
                "NEEDS_MORE_HELP",
            )
            new_status = (
                ("AWAITING_HUMAN_PICKUP" if use_laptop else "TRANSFERRED_TO_HUMAN")
                if decision.transfer_to_human
                else ("COMPLETED" if done_now else cb_row["status"])
            )
            cb_row = _emit_callback_update(
                repo.update_voice_callback(
                    cb_id,
                    actor=source_tag,
                    reason=decision.detail,
                    status=new_status,
                    outcome=decision.outcome,
                    transfer_requested=decision.transfer_to_human,
                    ambulance_arrived=decision.ambulance_arrived,
                    more_help_needed=decision.more_help_needed,
                    completed_at=datetime.now(timezone.utc).isoformat() if done_now else None,
                )
            )
            if decision.transfer_to_human:
                return await _transfer_now_or_hold_laptop(decision.detail or "transfer_to_human", lang, mark_key=decision.prompt_key or "transfer")
            if decision.prompt_key:
                await _play_bilingual_phrase(lang, decision.prompt_key)
            return False

        async def _handle_speech_turn(text_en: str, original_text: str) -> bool:
            nonlocal cb_row, responded
            if cb_row is None or session.human_transfer_state in ("REQUESTED", "CONNECTED"):
                return False
            lang = cb_row.get("language_code") or "en-IN"
            cb_id = cb_row["id"]
            cb_row = repo.update_voice_callback(
                cb_id,
                actor="SARVAM_STT",
                last_transcript=text_en or original_text,
            )
            worsening, score_val, reasons = detect_worsening_symptoms(text_en)
            if worsening:
                responded = True
                if cb_row.get("incident_id"):
                    inc = repo.get_incident(cb_row["incident_id"])
                    if inc is not None and int(inc.get("medical_score", 0)) < max(85, score_val):
                        repo.override_incident_score(
                            incident_id=inc["incident_id"],
                            new_score=max(85, score_val),
                            dispatcher_name="AI_CALLBACK_WORSENING",
                            reason=f"Caller reported worsening symptoms during callback: {text_en[:120]} ({', '.join(reasons)})",
                        )
                _record_system_alert(
                    "voice_callback",
                    f"Worsening symptoms reported during AI callback: '{text_en[:100]}' — transferring to human!",
                    str(cb_row.get("call_id") or ""),
                )
                use_laptop = (str(websocket.query_params.get("transfer_mode") or cfg.human_transfer_mode or "pstn")).lower() == "laptop"
                cb_row = _emit_callback_update(
                    repo.update_voice_callback(
                        cb_id,
                        actor="SARVAM_STT",
                        reason="Worsening symptoms triggered human transfer",
                        status="AWAITING_HUMAN_PICKUP" if use_laptop else "TRANSFERRED_TO_HUMAN",
                        outcome="WORSENING_SYMPTOM_TRANSFER",
                        worsening_reported=True,
                        transfer_requested=True,
                        completed_at=None if use_laptop else datetime.now(timezone.utc).isoformat(),
                    )
                )
                return await _transfer_now_or_hold_laptop("Worsening symptoms reported on AI callback", lang, mark_key="transfer")

            intent = classify_callback_speech(text_en, purpose=cb_row.get("purpose") or "confirmation")
            intent_digit_map = {
                "human": "0",
                "confirm_ambulance": "1",
                "arrived_ok": "1",
                "own_transport": "2",
                "needs_help": "2",
            }
            if intent in intent_digit_map:
                decision = evaluate_dtmf_action(
                    intent_digit_map[intent],
                    medical_level=int(cb_row.get("medical_level") or 3),
                    purpose=cb_row.get("purpose") or "confirmation",
                )
                return await _apply_decision(decision, lang=lang, source_tag="SARVAM_STT")

            new_unclear = int(cb_row.get("unclear_count", 0)) + 1
            if new_unclear >= 2:
                responded = True
                _record_system_alert(
                    "voice_callback",
                    f"Caller speech unclear {new_unclear} times on AI callback — transferring to human.",
                    str(cb_row.get("call_id") or ""),
                )
                use_laptop = (str(websocket.query_params.get("transfer_mode") or cfg.human_transfer_mode or "pstn")).lower() == "laptop"
                cb_row = _emit_callback_update(
                    repo.update_voice_callback(
                        cb_id,
                        actor="SARVAM_STT",
                        reason="Unclear caller speech twice; human transfer",
                        status="AWAITING_HUMAN_PICKUP" if use_laptop else "TRANSFERRED_TO_HUMAN",
                        outcome="UNCLEAR_TWICE_HUMAN_TRANSFER",
                        unclear_count=new_unclear,
                        transfer_requested=True,
                        completed_at=None if use_laptop else datetime.now(timezone.utc).isoformat(),
                    )
                )
                return await _transfer_now_or_hold_laptop("Speech unclear twice on AI callback", lang, mark_key="transfer")

            cb_row = _emit_callback_update(
                repo.update_voice_callback(
                    cb_id,
                    actor="SARVAM_STT",
                    unclear_count=new_unclear,
                    reason="Unclear speech (1st attempt) — re-prompting caller",
                )
            )
            await _play_bilingual_phrase(lang, "unclear_retry")
            return False

        try:
            while True:
                recv_task = asyncio.create_task(websocket.receive_text())
                speech_task = asyncio.create_task(speech_queue.get())
                done, pending = await asyncio.wait(
                    {recv_task, speech_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for p in pending:
                    p.cancel()
                    try:
                        await p
                    except (asyncio.CancelledError, WebSocketDisconnect):
                        pass

                if speech_task in done:
                    t_en, t_orig = speech_task.result()
                    if await _handle_speech_turn(t_en, t_orig):
                        break

                if recv_task not in done:
                    continue

                try:
                    raw_text = recv_task.result()
                except RuntimeError:
                    break
                try:
                    payload = json.loads(raw_text)
                    event = parse_exotel_event(payload)
                except (json.JSONDecodeError, ValidationError, ValueError) as exc:
                    await websocket.send_json({"event": "error", "detail": str(exc)})
                    continue

                if isinstance(event, ConnectedEvent):
                    session.protocol = event.protocol
                    session.protocol_version = event.version
                elif isinstance(event, StartEvent):
                    session = manager.bind_call_id(session, event)
                    stream_sid = event.stream_sid
                    if outbound_pump_task is None:
                        outbound_pump_task = asyncio.create_task(_run_outbound_audio_pump(websocket, session))
                    cb_id = str(
                        session.custom_parameters.get("callback_id")
                        or websocket.query_params.get("callback_id")
                        or ""
                    ).strip()
                    if cb_id:
                        cb_row = repo.get_voice_callback(cb_id)
                    if cb_row is None and event.start.call_sid:
                        cb_row = repo.get_voice_callback_by_exotel_sid(event.start.call_sid)
                    if cb_row is not None:
                        session.callback_id = cb_row["id"]
                        if not session.from_number:
                            session.from_number = str(cb_row.get("phone_number") or "")
                        lang = cb_row.get("language_code") or "en-IN"
                        inc = repo.get_incident(cb_row["incident_id"]) if cb_row.get("incident_id") else None
                        if inc and lang in ("", "auto"):
                            lang = inc.get("detected_language") or "en-IN"
                        ambs = repo.list_ambulances()
                        free_count = sum(1 for a in ambs if a.get("availability"))
                        inc_for_script = inc or {
                            "medical_level": cb_row.get("medical_level", 3),
                            "status": "WAITING",
                            "eta_range": "being estimated by dispatch",
                        }
                        native_part, en_part = build_bilingual_callback_parts(
                            inc_for_script,
                            purpose=cb_row.get("purpose") or "confirmation",
                            language_code=lang,
                            free_ambulances=free_count,
                        )
                        combined_script = f"[{lang}] {native_part} || [en-IN] {en_part}" if native_part else en_part
                        cb_row = _emit_callback_update(
                            repo.update_voice_callback(
                                cb_row["id"],
                                actor="VOICEBOT_WS",
                                status="IN_PROGRESS",
                                exotel_call_sid=cb_row.get("exotel_call_sid") or event.start.call_sid,
                                bot_script_played=combined_script,
                            )
                        )
                        await _play_bilingual_tts(native_part, lang, en_part, mark_name="callback_prompt_done")

                    def _on_cb_transcript(upd: TranscriptUpdate) -> None:
                        if upd.is_final:
                            speech_queue.put_nowait((upd.english_text or upd.original_text, upd.original_text))

                    lang_hint = (cb_row.get("language_code") if cb_row else None) or cfg.sarvam_language_code
                    sarvam_session = await _start_sarvam_for_session(
                        session,
                        lang_hint,
                        pending_llm_tasks,
                        on_transcript_cb=_on_cb_transcript,
                    )
                elif isinstance(event, MediaEvent):
                    session.handle_media(event)
                    if sarvam_session is not None and sarvam_session.is_active:
                        await sarvam_session.send_audio_base64(event.media.payload)
                elif isinstance(event, DtmfEvent):
                    digit = event.dtmf.digit
                    session.dtmf_digits.append(digit)
                    if stream_sid:
                        await websocket.send_json({"event": "clear", "stream_sid": stream_sid})
                    if cb_row is not None:
                        existing_digits = (cb_row.get("dtmf_received") or "") + digit
                        cb_row = repo.update_voice_callback(
                            cb_row["id"],
                            actor="VOICEBOT_DTMF",
                            dtmf_received=existing_digits,
                        )
                        decision = evaluate_dtmf_action(
                            digit,
                            medical_level=int(cb_row.get("medical_level") or 3),
                            purpose=cb_row.get("purpose") or "confirmation",
                        )
                        if await _apply_decision(decision, lang=cb_row.get("language_code") or "en-IN", source_tag="VOICEBOT_DTMF"):
                            break
                elif isinstance(event, StopEvent):
                    stop_received = True
                    while not speech_queue.empty():
                        t_en, t_orig = speech_queue.get_nowait()
                        if await _handle_speech_turn(t_en, t_orig):
                            break
                    if sarvam_session is not None:
                        await sarvam_session.close(send_end=True)
                    await websocket.close(code=1000, reason="callback_stream_stopped")
                    break
        except WebSocketDisconnect:
            logger.info("Callback WebSocket disconnected session_id=%s", session.session_id)
        finally:
            if outbound_pump_task is not None:
                outbound_pump_task.cancel()
            was_transfer_active = pending_laptop_transfers.pop(session.call_id, None) is not None or session.human_transfer_state != "NONE"
            session.close_outbound_bridge()
            if was_transfer_active:
                session.human_transfer_state = "ENDED"
                manager.broadcast_event({"event_type": "human_transfer.ended", "call_id": session.call_id})
            if sarvam_session is not None:
                await sarvam_session.close(send_end=stop_received or transferred)
            if cb_row is not None and not responded and not transferred:
                _record_system_alert(
                    "voice_callback",
                    f"Caller silent or disconnected without input on AI callback ({cb_row['id']}) — request NOT cancelled; retry queued.",
                    str(cb_row.get("call_id") or ""),
                )
                _emit_callback_update(
                    repo.update_voice_callback(
                        cb_row["id"],
                        actor="VOICEBOT_WS",
                        reason="Silence or no input on callback; preserving request and alerting dispatcher",
                        status="SILENCE_NO_INPUT",
                        outcome="SILENCE_RETRY",
                    )
                )
            manager.complete_session(session, abrupt=not (stop_received or transferred), transferred=transferred)
            if outbound_pump_task is not None:
                await asyncio.gather(outbound_pump_task, return_exceptions=True)

    # -----------------------------------------------------------------
    # Phase 7 React + Leaflet Dashboard (Built SPA Static Serving)
    # -----------------------------------------------------------------
    frontend_dist = Path(__file__).resolve().parent.parent / "frontend" / "dist"
    assets_dir = frontend_dist / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="frontend-assets")

    @app.get("/", include_in_schema=False)
    async def serve_dashboard() -> Any:
        """Serve the built React + Leaflet dispatcher dashboard at root URL."""
        index_html = frontend_dist / "index.html"
        if index_html.is_file():
            return FileResponse(path=index_html, media_type="text/html")
        return HTMLResponse(
            content=(
                "<html><body style='font-family:sans-serif;padding:2rem'>"
                "<h1>Triage Central Backend Running</h1>"
                "<p>Frontend bundle not built yet. Run <code>npm install && npm run build</code> "
                "inside <code>v2/frontend</code>.</p>"
                "</body></html>"
            ),
            status_code=200,
        )

    return app


app = create_app()
