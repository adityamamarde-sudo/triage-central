"""Phase 13: Signed webhook dispatcher and HMS integration helpers (non-blocking)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import logging
from typing import Any, Awaitable, Callable

import httpx

logger = logging.getLogger("triage_central.integration")


@dataclass(frozen=True)
class WebhookSendResult:
    """Normalized outcome of sending a signed webhook HTTP request."""

    ok: bool
    http_status: int | None = None
    error: str = ""


WebhookSenderFn = Callable[[str, dict[str, str], bytes], Awaitable[WebhookSendResult]]


def sign_webhook_payload(secret: str, timestamp: str, body_bytes: bytes) -> str:
    """Compute `sha256=<hex>` HMAC-SHA256 over `{timestamp}.{body}`."""
    msg = f"{timestamp}.".encode("utf-8") + body_bytes
    digest = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_webhook_signature(
    secret: str,
    timestamp: str,
    body_bytes: bytes,
    signature_header: str,
) -> bool:
    """Constant-time verification helper for hospital systems consuming Triage Central webhooks."""
    if not secret or not timestamp or not signature_header:
        return False
    expected = sign_webhook_payload(secret, timestamp, body_bytes)
    return hmac.compare_digest(expected, signature_header.strip())


async def default_http_webhook_sender(
    url: str,
    headers: dict[str, str],
    body_bytes: bytes,
) -> WebhookSendResult:
    """Deliver signed webhook JSON with short timeout; never raises."""
    if not url.startswith(("http://", "https://")):
        return WebhookSendResult(ok=False, http_status=None, error=f"Invalid webhook URL: {url}")
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post(url, content=body_bytes, headers=headers)
            if 200 <= resp.status_code < 300:
                return WebhookSendResult(ok=True, http_status=resp.status_code)
            return WebhookSendResult(
                ok=False,
                http_status=resp.status_code,
                error=f"HTTP {resp.status_code}: {resp.text[:160]}",
            )
    except Exception as exc:
        return WebhookSendResult(ok=False, http_status=None, error=str(exc))


class WebhookDispatcher:
    """Non-blocking background asyncio queue delivering signed webhooks with failure isolation."""

    def __init__(
        self,
        *,
        repository: Any,
        sender: WebhookSenderFn | None = None,
        on_delivery_update: Callable[[dict[str, Any]], Any] | None = None,
        on_delivery_failure: Callable[[dict[str, Any]], Any] | None = None,
        max_retries: int = 1,
        retry_backoff_s: float = 0.05,
    ) -> None:
        self.repository = repository
        self.sender = sender or default_http_webhook_sender
        self.on_delivery_update = on_delivery_update
        self.on_delivery_failure = on_delivery_failure
        self.max_retries = max_retries
        self.retry_backoff_s = retry_backoff_s
        self._queue: asyncio.Queue[str] | None = None
        self._worker_task: asyncio.Task[None] | None = None

    def _ensure_queue(self) -> asyncio.Queue[str]:
        if self._queue is None:
            self._queue = asyncio.Queue()
        return self._queue

    def start(self) -> None:
        """Start background worker when an asyncio event loop is running."""
        if self._worker_task is not None and not self._worker_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
            self._ensure_queue()
            self._worker_task = loop.create_task(self._worker_loop(), name="triage-webhook-worker")
        except RuntimeError:
            self._worker_task = None

    async def stop(self) -> None:
        """Stop background webhook worker cleanly on shutdown."""
        if self._worker_task is not None:
            self._worker_task.cancel()
            await asyncio.gather(self._worker_task, return_exceptions=True)
            self._worker_task = None

    def emit_event(
        self,
        *,
        hospital_id: str,
        event_type: str,
        payload: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """Persist delivery jobs for matching hospital webhooks and queue them asynchronously."""
        if not hasattr(self.repository, "list_webhooks"):
            return []
        hooks = self.repository.list_webhooks(hospital_id=hospital_id, active_only=True, include_secret=True)
        if not hooks:
            return []
        queued_rows: list[dict[str, Any]] = []
        ts = datetime.now(timezone.utc).isoformat()
        full_body_obj = {
            "event_type": event_type,
            "hospital_id": hospital_id,
            "timestamp": ts,
            "data": payload,
        }
        body_bytes = json.dumps(full_body_obj, separators=(",", ":"), sort_keys=True).encode("utf-8")

        for hook in hooks:
            allowed_events = hook.get("events") or ["*"]
            if "*" not in allowed_events and event_type not in allowed_events:
                continue
            secret = str(hook.get("signing_secret") or "")
            sig = sign_webhook_payload(secret, ts, body_bytes) if secret else ""
            row = self.repository.record_webhook_delivery(
                hospital_id=hospital_id,
                webhook_id=hook["id"],
                event_type=event_type,
                payload_json=body_bytes.decode("utf-8"),
                signature=sig,
                status="pending",
                timestamp=ts,
            )
            queued_rows.append(row)
            self.start()
            self._ensure_queue().put_nowait(row["id"])
        return queued_rows

    async def _worker_loop(self) -> None:
        q = self._ensure_queue()
        while True:
            delivery_id = await q.get()
            try:
                await self._deliver_one(delivery_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Unexpected error delivering webhook %s", delivery_id)
            finally:
                q.task_done()

    async def _deliver_one(self, delivery_id: str) -> None:
        row = self.repository.get_webhook_delivery(delivery_id)
        if row is None:
            return
        hook = self.repository.get_webhook(row["webhook_id"], hospital_id=row["hospital_id"], include_secret=True)
        if hook is None:
            return

        body_str = str(row.get("payload_json") or "{}")
        body_bytes = body_str.encode("utf-8")
        try:
            parsed = json.loads(body_str)
            ts = str(parsed.get("timestamp") or row.get("created_at") or datetime.now(timezone.utc).isoformat())
        except Exception:
            ts = str(row.get("created_at") or datetime.now(timezone.utc).isoformat())

        sig = str(row.get("signature") or "")
        if not sig and hook.get("signing_secret"):
            sig = sign_webhook_payload(str(hook["signing_secret"]), ts, body_bytes)

        headers = {
            "Content-Type": "application/json",
            "X-Triage-Event": str(row["event_type"]),
            "X-Triage-Hospital-Id": str(row["hospital_id"]),
            "X-Triage-Delivery-Id": str(row["id"]),
            "X-Triage-Timestamp": ts,
        }
        if sig:
            headers["X-Triage-Signature"] = sig

        attempts = int(row.get("attempts") or 0)
        last_res = WebhookSendResult(ok=False, error="Not attempted")
        for attempt_idx in range(1 + max(0, self.max_retries)):
            attempts += 1
            last_res = await self.sender(hook["target_url"], headers, body_bytes)
            if last_res.ok:
                updated = self.repository.update_webhook_delivery(
                    delivery_id,
                    status="delivered",
                    attempts=attempts,
                    http_status=last_res.http_status,
                    last_error="",
                    delivered_at=datetime.now(timezone.utc).isoformat(),
                )
                if self.on_delivery_update:
                    self.on_delivery_update(updated)
                return
            if attempt_idx < self.max_retries:
                await asyncio.sleep(self.retry_backoff_s)

        updated = self.repository.update_webhook_delivery(
            delivery_id,
            status="failed",
            attempts=attempts,
            http_status=last_res.http_status,
            last_error=last_res.error or "Webhook delivery failed",
        )
        if self.on_delivery_update:
            self.on_delivery_update(updated)
        if self.on_delivery_failure:
            self.on_delivery_failure(updated)
