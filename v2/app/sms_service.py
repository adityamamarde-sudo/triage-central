"""Phase 9: Exotel DLT SMS client, mock sender, and background asyncio delivery queue."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
from typing import Any, Awaitable, Callable
import uuid

import httpx

from app.config import Settings

logger = logging.getLogger("triage_central.sms")

SMS_TEMPLATES: dict[str, str] = {
    "dispatched": (
        "Your ambulance is on the way. Estimated arrival: {range}. Track: {link}. "
        "If the patient gets worse, call us now."
    ),
    "waiting": (
        "Ambulances free now: {count}. Estimated arrival at your location: {range}. "
        "This may change. You may arrange other transport; tell us so we can update your request. "
        "If the patient gets worse, call us now or call 108."
    ),
    "estimate_changed": (
        "Triage Central update: Your ambulance estimated arrival has changed to {range}. "
        "Track: {link}. If the patient gets worse, call us now or call 108."
    ),
    "tracking_link": (
        "Triage Central Emergency: Share your GPS location or view live ambulance status: {link}. "
        "If the patient gets worse, call us now."
    ),
}

_TEMPLATE_FIELD_MAP: dict[str, str] = {
    "dispatched": "dlt_template_dispatched_id",
    "waiting": "dlt_template_waiting_id",
    "estimate_changed": "dlt_template_estimate_changed_id",
    "tracking_link": "dlt_template_tracking_id",
}


@dataclass(frozen=True)
class SmsSendResult:
    """Normalized outcome returned by an SMS transport (Exotel HTTP or local mock)."""

    ok: bool
    status: str
    provider_message_id: str
    error: str = ""
    detail: str = ""


SmsSenderFn = Callable[[dict[str, Any]], Awaitable[SmsSendResult]]


def render_sms_template(template_key: str, **context: Any) -> str:
    """Render one of the approved DLT templates with safe defaults for optional placeholders."""
    if template_key not in SMS_TEMPLATES:
        raise ValueError(f"Unsupported SMS template '{template_key}'. Valid: {', '.join(SMS_TEMPLATES)}")
    safe_ctx = {
        "range": str(context.get("range") or context.get("eta_range") or "Estimating"),
        "link": str(context.get("link") or context.get("track_url") or ""),
        "count": str(context.get("count") if context.get("count") is not None else "0"),
    }
    return SMS_TEMPLATES[template_key].format(**safe_ctx).strip()


def dlt_template_id_for(settings: Settings, template_key: str) -> str:
    """Return configured DLT template ID for a template key."""
    attr = _TEMPLATE_FIELD_MAP.get(template_key, "")
    return str(getattr(settings, attr, "") or "").strip() if attr else ""


def resolve_sender_id(settings: Settings) -> str:
    """Resolve DLT Header/Sender ID (falling back to Exotel caller ID if unset)."""
    return (settings.exotel_sender_id or settings.exotel_caller_id or "").strip()


def is_dlt_sms_live_configured(settings: Settings, template_key: str = "") -> bool:
    """Return True only when Exotel credentials, DLT entity ID, sender ID, and template ID are set."""
    if settings.exotel_sms_mock:
        return False
    base_ready = bool(
        settings.exotel_account_sid
        and settings.exotel_api_key
        and settings.exotel_api_token
        and resolve_sender_id(settings)
        and settings.dlt_entity_id
    )
    if not base_ready:
        return False
    if template_key:
        return bool(dlt_template_id_for(settings, template_key))
    return any(bool(dlt_template_id_for(settings, k)) for k in _TEMPLATE_FIELD_MAP)


def normalize_exotel_sms_status(raw_status: str) -> str:
    """Normalize Exotel SMS API and webhook status values into local delivery states."""
    low = (raw_status or "").strip().lower()
    if low in {"delivered", "success", "completed"}:
        return "delivered"
    if low in {"failed", "undelivered", "rejected", "expired", "dnd_failed", "dropped", "error"}:
        return "failed"
    if low in {"simulated", "mock"}:
        return "simulated"
    if low in {"queued", "sending", "submitted", "sent", "accepted", "in-progress"}:
        return "sent" if low in {"sent", "submitted", "accepted"} else low
    return "sent" if low else "failed"


def _normalize_subdomain(raw_subdomain: str) -> str:
    cleaned = (raw_subdomain or "api.in.exotel.com").strip()
    cleaned = cleaned.replace("https://", "").replace("http://", "").strip("/")
    return cleaned or "api.in.exotel.com"


async def default_exotel_sms_sender(
    settings: Settings,
    job: dict[str, Any],
    *,
    status_callback_url: str = "",
) -> SmsSendResult:
    """Send SMS via Exotel DLT SMS API, or return simulated result while DLT approval is pending."""
    template_key = str(job.get("template_key") or "")
    dlt_template_id = str(job.get("dlt_template_id") or dlt_template_id_for(settings, template_key)).strip()
    dlt_entity_id = str(job.get("dlt_entity_id") or settings.dlt_entity_id or "").strip()
    sender_id = str(job.get("sender_id") or resolve_sender_id(settings)).strip()
    to_phone = str(job.get("to_phone") or "").strip()
    body = str(job.get("body") or "").strip()

    if (
        settings.exotel_sms_mock
        or not settings.exotel_account_sid
        or not settings.exotel_api_key
        or not settings.exotel_api_token
        or not sender_id
        or not dlt_entity_id
        or not dlt_template_id
    ):
        mock_sid = f"MOCK-SMS-{uuid.uuid4().hex[:12].upper()}"
        logger.info("Mock DLT SMS [%s] to=%s sid=%s", template_key, to_phone, mock_sid)
        return SmsSendResult(
            ok=True,
            status="simulated",
            provider_message_id=mock_sid,
            detail="Mock SMS sender used (Exotel DLT credentials or template ID pending).",
        )

    if not to_phone:
        return SmsSendResult(
            ok=False,
            status="failed",
            provider_message_id="",
            error="Missing recipient phone number",
        )

    subdomain = _normalize_subdomain(settings.exotel_subdomain)
    url = f"https://{subdomain}/v1/Accounts/{settings.exotel_account_sid}/Sms/send.json"
    form_data: dict[str, str] = {
        "From": sender_id,
        "To": to_phone,
        "Body": body,
        "DltEntityId": dlt_entity_id,
        "DltTemplateId": dlt_template_id,
    }
    if status_callback_url and status_callback_url.startswith(("http://", "https://")):
        form_data["StatusCallback"] = status_callback_url

    try:
        async with httpx.AsyncClient(timeout=12.0) as client:
            resp = await client.post(
                url,
                auth=(settings.exotel_api_key, settings.exotel_api_token),
                data=form_data,
            )
            resp.raise_for_status()
            data = resp.json() if resp.content else {}
        sms_obj = data.get("SMSMessage") or data.get("sms_message") or data
        sid = str(sms_obj.get("Sid") or sms_obj.get("sid") or sms_obj.get("id") or "")
        status = normalize_exotel_sms_status(str(sms_obj.get("Status") or "sent"))
        return SmsSendResult(
            ok=(status != "failed"),
            status=status,
            provider_message_id=sid,
            error="" if status != "failed" else f"Exotel returned failure status: {sms_obj}",
            detail="Submitted via Exotel DLT SMS API.",
        )
    except Exception as exc:
        logger.warning("Exotel DLT SMS error template=%s to=%s err=%s", template_key, to_phone, exc)
        return SmsSendResult(
            ok=False,
            status="failed",
            provider_message_id="",
            error=str(exc),
        )


class SmsQueueService:
    """Background asyncio queue for non-blocking DLT SMS delivery, retries, and dispatcher alerts."""

    def __init__(
        self,
        *,
        settings: Settings,
        repository: Any,
        sender: SmsSenderFn | None = None,
        on_update: Callable[[dict[str, Any]], Any] | None = None,
        on_failure: Callable[[dict[str, Any]], Any] | None = None,
    ) -> None:
        self.settings = settings
        self.repository = repository
        self.sender = sender
        self.on_update = on_update
        self.on_failure = on_failure
        self._queue: asyncio.Queue[str] | None = None
        self._worker_task: asyncio.Task[None] | None = None
        self._inflight: set[str] = set()

    def _ensure_queue(self) -> asyncio.Queue[str]:
        if self._queue is None:
            self._queue = asyncio.Queue()
        return self._queue

    def _effective_callback_url(self) -> str:
        base = (self.settings.public_base_url or "").strip().rstrip("/")
        return f"{base}/sms/status-callback" if base.startswith(("http://", "https://")) else ""

    async def _send_via_configured(self, job: dict[str, Any]) -> SmsSendResult:
        if self.sender is not None:
            return await self.sender(job)
        return await default_exotel_sms_sender(
            self.settings,
            job,
            status_callback_url=self._effective_callback_url(),
        )

    def start(self) -> None:
        """Start background queue consumer loop if an asyncio event loop is running."""
        if self._worker_task is not None and not self._worker_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
            self._ensure_queue()
            self._worker_task = loop.create_task(self._worker_loop(), name="triage-sms-worker")
        except RuntimeError:
            self._worker_task = None

    async def stop(self) -> None:
        """Gracefully cancel the background SMS worker on application shutdown."""
        if self._worker_task is not None:
            self._worker_task.cancel()
            await asyncio.gather(self._worker_task, return_exceptions=True)
            self._worker_task = None

    def _emit_update(self, row: dict[str, Any]) -> None:
        if self.on_update is not None:
            try:
                self.on_update(row)
            except Exception:
                logger.exception("SMS update callback failed")

    def _emit_failure(self, row: dict[str, Any]) -> None:
        if self.on_failure is not None:
            try:
                self.on_failure(row)
            except Exception:
                logger.exception("SMS failure alert callback failed")

    def enqueue(
        self,
        *,
        to_phone: str,
        template_key: str,
        context: dict[str, Any] | None = None,
        incident_id: str | None = None,
        call_id: str | None = None,
        hospital_id: str = "HOSP-DEFAULT",
        actor: str = "SYSTEM",
        body_override: str | None = None,
    ) -> dict[str, Any]:
        """Persist SMS job and enqueue it asynchronously without blocking caller/dispatch flow."""
        body = body_override if body_override is not None else render_sms_template(template_key, **(context or {}))
        dlt_tpl_id = dlt_template_id_for(self.settings, template_key)
        sender_id = resolve_sender_id(self.settings)

        row = self.repository.create_sms_message(
            hospital_id=hospital_id,
            incident_id=incident_id,
            call_id=call_id,
            to_phone=to_phone,
            template_key=template_key,
            dlt_entity_id=self.settings.dlt_entity_id,
            dlt_template_id=dlt_tpl_id,
            sender_id=sender_id,
            body=body,
            max_retries=self.settings.sms_max_retries,
            status="queued",
            actor=actor,
        )
        self._emit_update(row)
        self.start()
        self._ensure_queue().put_nowait(row["id"])
        return row

    def requeue_existing(self, sms_id: str, *, actor: str = "DISPATCHER") -> dict[str, Any]:
        """Re-enqueue an existing SMS message record (e.g., manual retry after failure)."""
        row = self.repository.update_sms_delivery(
            sms_id,
            status="queued",
            last_error="",
            actor=actor,
            reason="Manual retry queued by dispatcher",
        )
        self._emit_update(row)
        self.start()
        self._ensure_queue().put_nowait(row["id"])
        return row

    async def flush(self, timeout_s: float = 5.0) -> None:
        """Wait until all currently queued SMS items have been processed (used in tests)."""
        if self._queue is not None:
            await asyncio.wait_for(self._queue.join(), timeout=timeout_s)

    async def _worker_loop(self) -> None:
        q = self._ensure_queue()
        while True:
            sms_id = await q.get()
            try:
                await self._deliver_with_retries(sms_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Unhandled error in SMS worker for sms_id=%s", sms_id)
            finally:
                q.task_done()

    async def _deliver_with_retries(self, sms_id: str) -> None:
        job = self.repository.get_sms_message(sms_id)
        if job is None:
            return
        max_attempts = max(1, int(job.get("max_retries", self.settings.sms_max_retries)) + 1)
        backoff = max(0.0, float(self.settings.sms_retry_backoff_s))
        base_attempts = int(job.get("attempts", 0))

        for offset in range(1, max_attempts + 1):
            attempt_num = base_attempts + offset
            latest = self.repository.get_sms_message(sms_id) or job
            if not str(latest.get("to_phone") or "").strip():
                failed_row = self.repository.update_sms_delivery(
                    sms_id,
                    status="failed",
                    attempts=attempt_num,
                    last_error="Missing recipient phone number",
                    reason="Cannot send SMS without phone number",
                )
                self._emit_update(failed_row)
                self._emit_failure(failed_row)
                return

            try:
                res = await self._send_via_configured(latest)
            except Exception as exc:
                res = SmsSendResult(ok=False, status="failed", provider_message_id="", error=str(exc))

            if res.ok and res.status != "failed":
                sent_at = datetime.now(timezone.utc).isoformat()
                updated = self.repository.update_sms_delivery(
                    sms_id,
                    status=res.status,
                    attempts=attempt_num,
                    provider_message_id=res.provider_message_id,
                    last_error="",
                    sent_at=sent_at,
                    reason=res.detail or f"SMS {res.status}",
                )
                self._emit_update(updated)
                return

            err_msg = res.error or res.detail or "Exotel SMS delivery attempt failed"
            if offset < max_attempts:
                retrying_row = self.repository.update_sms_delivery(
                    sms_id,
                    status="retrying",
                    attempts=attempt_num,
                    provider_message_id=res.provider_message_id or latest.get("provider_message_id", ""),
                    last_error=err_msg,
                    reason=f"Attempt {attempt_num} failed; scheduling retry",
                )
                self._emit_update(retrying_row)
                if backoff > 0:
                    await asyncio.sleep(backoff)
            else:
                failed_row = self.repository.update_sms_delivery(
                    sms_id,
                    status="failed",
                    attempts=attempt_num,
                    provider_message_id=res.provider_message_id or latest.get("provider_message_id", ""),
                    last_error=err_msg,
                    reason=f"SMS failed after {attempt_num} attempts: {err_msg}",
                )
                self._emit_update(failed_row)
                self._emit_failure(failed_row)

    def handle_status_callback(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        """Process Exotel delivery webhook and alert dispatchers if final delivery failed."""
        provider_id = str(
            payload.get("SmsSid")
            or payload.get("Sid")
            or payload.get("MessageSid")
            or payload.get("sid")
            or ""
        ).strip()
        raw_status = str(payload.get("Status") or payload.get("SmsStatus") or payload.get("status") or "")
        err = str(
            payload.get("DetailedStatus")
            or payload.get("ErrorMessage")
            or payload.get("DetailedStatusCode")
            or payload.get("ErrorCode")
            or ""
        ).strip()
        if not provider_id:
            return None
        norm = normalize_exotel_sms_status(raw_status)
        if norm == "failed" and not err:
            err = f"Exotel reported delivery status '{raw_status or 'failed'}'"
        updated = self.repository.update_sms_by_provider_id(
            provider_id,
            status=norm,
            last_error=err,
        )
        if updated is None:
            return None
        self._emit_update(updated)
        if norm == "failed":
            self._emit_failure(updated)
        return updated
