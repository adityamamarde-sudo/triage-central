"""Post-dispatch automated follow-up callback service (Phase 8)."""

from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import Any, Awaitable, Callable

import httpx

from app.config import Settings

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class FollowupCallResult:
    """Outcome of attempting a post-dispatch confirmation call."""

    answered: bool
    ambulance_arrived: bool | None = None
    more_help_needed: bool | None = None
    caller_response: str = ""
    error: str = ""


FollowupCallerFn = Callable[[dict[str, Any]], Awaitable[FollowupCallResult]]


async def default_exotel_followup_caller(
    settings: Settings,
    followup: dict[str, Any],
) -> FollowupCallResult:
    """Attempt an outbound Exotel verification call when credentials exist; else prototype simulation."""
    phone = str(followup.get("phone_number") or "").strip()
    if (
        settings.exotel_api_key
        and settings.exotel_api_token
        and settings.exotel_account_sid
        and settings.exotel_caller_id
        and phone
    ):
        url = (
            f"https://api.exotel.com/v1/Accounts/{settings.exotel_account_sid}/Calls/connect.json"
        )
        stream_host = settings.public_base_url.rstrip("/")
        app_url = f"{stream_host}/exotel/followup-twiml?followup_id={followup['id']}" if stream_host else ""
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(
                    url,
                    auth=(settings.exotel_api_key, settings.exotel_api_token),
                    data={
                        "From": settings.exotel_caller_id,
                        "To": phone,
                        "CallerId": settings.exotel_caller_id,
                        "Url": app_url,
                    },
                )
                if resp.status_code < 400:
                    return FollowupCallResult(
                        answered=False,
                        caller_response="Exotel outbound follow-up placed; awaiting caller confirmation or response.",
                    )
                return FollowupCallResult(
                    answered=False,
                    error=f"Exotel follow-up HTTP {resp.status_code}: {resp.text[:160]}",
                )
        except Exception as exc:
            logger.warning("Exotel follow-up error for %s: %s", followup["id"], exc)
            return FollowupCallResult(answered=False, error=str(exc))

    # Prototype offline mode when Exotel API credentials are omitted:
    # Default simulates no-answer alert so dispatcher manually confirms/records outcome,
    # unless explicitly triggered via API with simulated outcome.
    return FollowupCallResult(
        answered=False,
        caller_response="No answer during automated post-dispatch callback check (prototype mode).",
    )


def classify_followup_outcome(result: FollowupCallResult) -> tuple[str, bool, str]:
    """Map FollowupCallResult into (status, needs_dispatcher_alert, alert_reason)."""
    if result.error:
        return (
            "NO_ANSWER",
            True,
            f"Follow-up callback failed/unanswered: {result.error}",
        )
    if not result.answered:
        return (
            "NO_ANSWER",
            True,
            "No answer on post-dispatch follow-up call — dispatcher verification required.",
        )
    if result.more_help_needed or result.ambulance_arrived is False:
        detail = (
            "Caller reports ambulance has not arrived yet or needs additional medical help."
        )
        return ("NEEDS_MORE_HELP", True, detail)
    return ("ANSWERED_OK", False, "Caller confirmed ambulance arrived and no further help needed.")
