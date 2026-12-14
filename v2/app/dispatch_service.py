"""Location sharing, landmark extraction, queue ranking, and SMS helpers (Phase 6)."""

from __future__ import annotations

import logging
import math
import re
from typing import Any

import httpx

from app.config import Settings

logger = logging.getLogger("triage_central.dispatch")

LANDMARK_PATTERNS = [
    r"\b(?:near|opposite|opp\.?|behind|beside|next to|in front of|at)\s+([A-Za-z0-9\s,'-]{3,60})",
    r"(?:के पास|के सामने|के पीछे|जवळ|समोर)\s+([^\.,!\n]{3,60})",
]


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Compute great-circle distance in kilometers between two WGS84 points."""
    r = 6371.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return round(2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a)), 3)


def estimate_eta_minutes(distance_km: float, avg_speed_kmh: float = 35.0) -> int:
    """Estimate road response ETA in minutes from straight-line distance."""
    if distance_km <= 0:
        return 1
    # Apply 1.3x urban road-winding factor over straight-line distance
    minutes = (distance_km * 1.3 / max(10.0, avg_speed_kmh)) * 60.0
    return max(1, int(round(minutes)))


def extract_landmark_hint(text: str) -> str:
    """Extract a spoken landmark phrase from English or Indic call transcripts."""
    cleaned = (text or "").strip()
    if not cleaned:
        return ""
    for pat in LANDMARK_PATTERNS:
        m = re.search(pat, cleaned, flags=re.IGNORECASE)
        if m:
            candidate = m.group(0).strip(" .,;!?")
            if len(candidate) >= 4:
                return candidate[:120]
    return ""


def compute_queue_position_score(
    *,
    medical_score: int,
    waiting_seconds: float,
    red_flag_override: bool = False,
) -> float:
    """Compute display queue position score while preserving medical_score separately."""
    wait_boost = min(15.0, max(0.0, float(waiting_seconds)) * 0.05)
    rf_boost = 10.0 if red_flag_override else 0.0
    return round(float(medical_score) + wait_boost + rf_boost, 3)


def _derive_level(item: dict[str, Any]) -> int:
    if item.get("medical_level") in (1, 2, 3, 4):
        return int(item["medical_level"])
    score = int(item.get("medical_score", 0))
    unclear = bool(item.get("needs_human_review", False))
    if score >= 90:
        return 1
    if score >= 70:
        return 2
    if score >= 40 or unclear:
        return 3
    return 4


def sort_queue_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Order incidents by spec queue_key: (level, not registered, created_at/waiting_since)."""
    return sorted(
        items,
        key=lambda x: (
            _derive_level(x),
            not bool(x.get("priority_customer", False)),
            str(x.get("waiting_since") or x.get("created_at") or ""),
            -int(x.get("medical_score", 0)),
            str(x.get("incident_id", "")),
        ),
    )


def confirmation_rule_for_level(level: int) -> dict[str, str]:
    """Return confirmation policy per spec page 5 Confirmation table."""
    if level == 1:
        return {
            "mode": "AUTO_ON_DISPATCH",
            "instruction": "Dispatch as soon as dispatcher confirms. No keypress needed.",
        }
    if level == 2:
        return {
            "mode": "PROCEED_HUMAN_CANCEL",
            "instruction": "Dispatch proceeds. Caller may press 2 for other transport; human confirms before cancelling.",
        }
    return {
        "mode": "VOICE_KEYPRESS",
        "instruction": "AI callback: press 1 to request ambulance, 2 for own transport, 0 for human.",
    }


def estimate_eta_range(
    *,
    travel_minutes: int | None,
    queue_position: int = 1,
    free_ambulances: int = 1,
    total_ambulances: int = 5,
    avg_turnaround_minutes: int = 25,
    uncertain_location: bool = False,
) -> dict[str, Any]:
    """Estimate arrival range string (e.g. '40 to 50 minutes') accounting for queue backlog & uncertainty."""
    base_travel = travel_minutes if travel_minutes is not None else 12
    if free_ambulances >= max(1, queue_position):
        center = base_travel
        spread = 5 if not uncertain_location else 8
    elif total_ambulances > 0:
        ahead_busy = max(1, queue_position - free_ambulances)
        waves = max(1, math.ceil(ahead_busy / max(1, total_ambulances)))
        center = base_travel + waves * avg_turnaround_minutes
        spread = 10 if uncertain_location else 7
    else:
        return {
            "eta_min_minutes": None,
            "eta_max_minutes": None,
            "eta_range": "No reliable estimate available (no ambulances in fleet)",
        }

    low = max(2, center - spread)
    high = max(low + 5, center + spread)
    return {
        "eta_min_minutes": int(low),
        "eta_max_minutes": int(high),
        "eta_range": f"{int(low)} to {int(high)} minutes",
    }


def build_escalation_advice(*, level: int, free_ambulances: int) -> dict[str, Any]:
    """Flag Level 1 & 2 calls for 108/partner dispatch immediately when no ambulance is free."""
    if level in (1, 2) and free_ambulances <= 0:
        return {
            "escalate_108": True,
            "reason": f"Level {level} urgent call with 0 free ambulances — send to 108 or partner service at once.",
        }
    return {"escalate_108": False, "reason": ""}


async def send_location_sms(
    settings: Settings,
    *,
    to_phone: str,
    share_url: str,
) -> dict[str, str]:
    """Send caller location-sharing link via Exotel SMS API, or simulate if unconfigured."""
    body = (
        f"Triage Central Emergency: Tap this link to share your live GPS location "
        f"or reply with a nearby landmark: {share_url}"
    )
    if not (
        settings.exotel_account_sid
        and settings.exotel_api_key
        and settings.exotel_api_token
        and settings.exotel_caller_id
    ):
        logger.info("Simulated location SMS to=%s url=%s", to_phone, share_url)
        return {"sms_status": "simulated", "detail": "Exotel SMS credentials not configured; simulated locally."}

    url = (
        f"https://{settings.exotel_api_key}:{settings.exotel_api_token}"
        f"@api.exotel.com/v1/Accounts/{settings.exotel_account_sid}/Sms/send.json"
    )
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                url,
                data={
                    "From": settings.exotel_caller_id,
                    "To": to_phone,
                    "Body": body,
                },
            )
            resp.raise_for_status()
        return {"sms_status": "sent", "detail": "SMS delivered via Exotel."}
    except Exception as exc:
        logger.warning("Exotel SMS send failed to=%s: %s", to_phone, exc)
        return {"sms_status": "failed", "detail": str(exc)}
