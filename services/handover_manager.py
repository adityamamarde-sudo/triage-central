"""
TriageCentral: Phase 5 Human Handover & Session Lifecycle Manager
Orchestrates the transfer of control between the AI Assistant and Human Operator:
- Stores and retrieves structured Handover Packages
- Enforces state machine transitions to PENDING_HANDOVER and IN_PROGRESS
- Logs immutable audit entries recording who accepted handover and when
- Enforces the core safety invariant: AI cannot close, downgrade, or dispatch
"""

import json
from typing import Dict, Optional, Tuple
from datetime import datetime, timezone

from core.logger import get_logger
from core.states import CallState, HandoverStatus, HandoverReason, HandlingMode
from db.database import get_db
from services.ai_assistant import AIAssistantSession

logger = get_logger("handover")

# In-memory storage for active interactive conversational sessions
_ACTIVE_SESSIONS: Dict[str, AIAssistantSession] = {}


def get_or_create_session(call_id: str, caller_phone: str = "",
                          received_on_phone: str = "112",
                          language: str = "en-IN") -> AIAssistantSession:
    """Retrieves an existing AI conversation session or initializes a fresh one."""
    if call_id not in _ACTIVE_SESSIONS:
        _ACTIVE_SESSIONS[call_id] = AIAssistantSession(
            call_id=call_id,
            caller_phone=caller_phone,
            received_on_phone=received_on_phone,
            language=language
        )
    return _ACTIVE_SESSIONS[call_id]


def initiate_handover(call_id: str, reason: str, details: str = "",
                      package: Optional[Dict] = None,
                      actor: str = "AI_ASSISTANT_ENGINE") -> Tuple[bool, Dict]:
    """
    Initiates a human handover for a call:
    - Sets state to PENDING_HANDOVER
    - Saves structured handover package
    - Logs immutable audit record
    """
    conn = get_db()
    c = conn.cursor()
    c.execute("SELECT state, caller_phone, urgency_score FROM calls WHERE call_id = ?", (call_id,))
    row = c.fetchone()
    if not row:
        conn.close()
        return False, {"error": f"Call {call_id} not found"}

    old_state = row["state"]
    if old_state in ("CLOSED", "CLOSED_BY_OPERATOR"):
        conn.close()
        return False, {"error": f"Cannot initiate handover on closed call {call_id}"}

    ts_now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    pkg_json = json.dumps(package) if package else json.dumps({
        "call_id": call_id,
        "handover_reason": reason,
        "details": details,
        "timestamp": ts_now
    })

    c.execute("""
    UPDATE calls
    SET state = 'PENDING_HANDOVER',
        handover_status = ?,
        handover_reason = ?,
        handover_timestamp = ?,
        handover_package = ?,
        needs_human_review = 1,
        updated_at = datetime('now')
    WHERE call_id = ?
    """, (HandoverStatus.PENDING_HANDOVER, reason, ts_now, pkg_json, call_id))

    c.execute("""
    INSERT INTO audit_log (timestamp, call_id, from_state, to_state, action, operator_id, reason_notes)
    VALUES (datetime('now'), ?, ?, 'PENDING_HANDOVER', 'AI_HANDOVER_INITIATED', ?, ?)
    """, (call_id, old_state, actor, f"Handover triggered: {reason} | {details}"))

    conn.commit()
    conn.close()

    logger.warning(f"HANDOVER: [{call_id}] Handover initiated by {actor} ({reason})")

    return True, {
        "call_id": call_id,
        "old_state": old_state,
        "new_state": CallState.PENDING_HANDOVER,
        "handover_status": HandoverStatus.PENDING_HANDOVER,
        "handover_reason": reason,
        "details": details,
        "timestamp": ts_now
    }


def accept_handover(call_id: str, operator_id: str, notes: str = "") -> Tuple[bool, Dict]:
    """
    Human dispatcher formally accepts handover of the active call:
    - Transitions call to IN_PROGRESS
    - Marks handover_status = 'HANDOVER_ACCEPTED'
    - Records accepting operator identity and timestamp in audit log
    """
    if not operator_id or not operator_id.strip():
        return False, {"error": "Operator ID is strictly required to accept handover."}

    conn = get_db()
    c = conn.cursor()
    c.execute("SELECT state, caller_phone, handover_status, handover_reason FROM calls WHERE call_id = ?", (call_id,))
    row = c.fetchone()
    if not row:
        conn.close()
        return False, {"error": f"Call {call_id} not found"}

    old_state = row["state"]
    if old_state in ("CLOSED", "CLOSED_BY_OPERATOR"):
        conn.close()
        return False, {"error": f"Cannot accept handover on closed call {call_id}"}

    ts_now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    c.execute("""
    UPDATE calls
    SET state = 'IN_PROGRESS',
        handover_status = ?,
        handover_accepted_by = ?,
        handling_mode = 'HUMAN_FIRST',
        updated_at = datetime('now')
    WHERE call_id = ?
    """, (HandoverStatus.HANDOVER_ACCEPTED, operator_id.strip(), call_id))

    c.execute("""
    INSERT INTO audit_log (timestamp, call_id, from_state, to_state, action, operator_id, reason_notes)
    VALUES (datetime('now'), ?, ?, 'IN_PROGRESS', 'AI_HANDOVER_ACCEPTED_BY_HUMAN', ?, ?)
    """, (call_id, old_state, operator_id.strip(), f"Human dispatcher accepted live control. {notes}".strip()))

    conn.commit()
    conn.close()

    logger.info(f"HANDOVER: [{call_id}] Handover accepted by {operator_id}")

    return True, {
        "call_id": call_id,
        "old_state": old_state,
        "new_state": CallState.IN_PROGRESS,
        "handover_status": HandoverStatus.HANDOVER_ACCEPTED,
        "operator_id": operator_id.strip(),
        "accepted_at": ts_now,
        "notes": notes
    }


def get_handover_package(call_id: str) -> Optional[Dict]:
    """Retrieves full handover package and dialogue history for an active incident."""
    conn = get_db()
    c = conn.cursor()
    c.execute("""
    SELECT call_id, caller_phone, caller_number_masked, received_on_phone, location_name,
           state, urgency_score, urgency_level, reason_codes, structured_extraction,
           handling_mode, handover_status, handover_reason, handover_timestamp,
           handover_accepted_by, handover_package, dialog_turns, audio_reference
    FROM calls WHERE call_id = ?
    """, (call_id,))
    row = c.fetchone()
    conn.close()

    if not row:
        return None

    call = dict(row)
    if call.get("handover_package"):
        try:
            call["handover_package"] = json.loads(call["handover_package"])
        except Exception:
            pass

    if call.get("dialog_turns"):
        try:
            call["dialog_turns"] = json.loads(call["dialog_turns"])
        except Exception:
            pass

    return call

