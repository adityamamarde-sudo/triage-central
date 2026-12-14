"""
TriageCentral: Layer 7 Automated Callback Lifecycle & Redial Daemon (Phase 4)
Manages the complete lifecycle for abruptly disconnected emergency calls:
- Detects drops and schedules outbound redial attempts
- Enforces configurable retry policies (e.g. max 3 attempts)
- Elevates failed callbacks into critical operator alerts (never silently dropped)
- Records every retry attempt and outcome in the tamper-evident audit log
"""

import time
from datetime import datetime, timezone
from typing import Dict, Tuple, Optional

from core.config import settings
from core.logger import get_logger
from db.database import get_db

logger = get_logger("callback")

def trigger_call_drop(call_id: str, actor: str = "SYSTEM_TELEPHONY_MONITOR",
                      reason: str = "Carrier signal lost abruptly during voice triage") -> Tuple[bool, str]:
    """
    Simulates abrupt caller disconnection.
    Transitions call to CALL_BACK_PENDING and initiates the automated callback lifecycle.
    """
    conn = get_db()
    c = conn.cursor()
    c.execute("SELECT state, urgency_score, caller_phone FROM calls WHERE call_id = ?", (call_id,))
    row = c.fetchone()
    if not row:
        conn.close()
        return False, f"Call {call_id} not found"
        
    old_state = row["state"]
    if old_state in ("CLOSED", "CLOSED_BY_OPERATOR"):
        conn.close()
        return False, f"Cannot drop already closed call {call_id}"
        
    ts_now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    c.execute("""
    UPDATE calls
    SET state = 'CALL_BACK_PENDING',
        callback_status = 'PENDING',
        callback_attempts = 0,
        callback_last_attempt = NULL,
        callback_next_attempt = ?,
        updated_at = datetime('now')
    WHERE call_id = ?
    """, (ts_now, call_id))
    
    # Audit log entry
    c.execute("""
    INSERT INTO audit_log (timestamp, call_id, from_state, to_state, action, operator_id, reason_notes)
    VALUES (datetime('now'), ?, ?, 'CALL_BACK_PENDING', 'ABRUPT_CALL_DROP_DETECTED', ?, ?)
    """, (call_id, old_state, actor, f"Carrier drop: {reason}. Auto-callback lifecycle queued."))
    
    conn.commit()
    conn.close()
    logger.warning(f"CALLBACK: [{call_id}] Disconnected abruptly. Status set to PENDING.")
    return True, "Call drop registered; callback sequence queued."

def record_callback_attempt(call_id: str, outcome: str = "BUSY",
                            actor: str = "SYSTEM_SIP_AUTO_DIALER",
                            notes: str = "") -> Dict:
    """
    Executes a callback attempt for a dropped call.
    Outcomes:
        'ANSWERED' -> transitions to RECONNECTED_CALLBACK
        'BUSY' / 'NO_ANSWER' / 'FAILED' -> increments attempt count; if >= max_retries, escalates to CALLBACK_FAILED
    """
    conn = get_db()
    c = conn.cursor()
    c.execute("""
    SELECT call_id, state, caller_phone, callback_attempts, callback_max_retries, urgency_score
    FROM calls WHERE call_id = ?
    """, (call_id,))
    row = c.fetchone()
    if not row:
        conn.close()
        return {"success": False, "error": f"Call {call_id} not found"}
        
    call = dict(row)
    old_state = call["state"]
    current_attempts = call.get("callback_attempts") or 0
    max_retries = call.get("callback_max_retries") or getattr(settings, "CALLBACK_MAX_RETRIES", 3)
    new_attempts = current_attempts + 1
    
    clean_outcome = outcome.upper().strip()
    ts_now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    
    if clean_outcome in ("ANSWERED", "CONNECTED", "RECONNECTED"):
        new_state = "RECONNECTED_CALLBACK"
        cb_status = "RECONNECTED"
        action = "CALLBACK_RECONNECTED_SUCCESS"
        audit_note = f"Caller re-established connection on attempt #{new_attempts}. Resuming triage."
    elif new_attempts >= max_retries:
        new_state = "CALLBACK_FAILED"
        cb_status = "EXHAUSTED"
        action = "CALLBACK_RETRIES_EXHAUSTED_ALERT"
        audit_note = f"CRITICAL OPERATOR ALERT: {new_attempts}/{max_retries} automated callback attempts failed. Senior dispatcher manual follow-up required!"
    else:
        new_state = "CALL_BACK_PENDING"
        cb_status = "IN_PROGRESS"
        action = f"CALLBACK_ATTEMPT_{new_attempts}_FAILED"
        audit_note = f"Attempt #{new_attempts}/{max_retries} resulted in '{clean_outcome}'. Redial retry scheduled."

    c.execute("""
    UPDATE calls
    SET state = ?,
        callback_status = ?,
        callback_attempts = ?,
        callback_last_attempt = ?,
        needs_human_review = CASE WHEN ? = 'CALLBACK_FAILED' THEN 1 ELSE needs_human_review END,
        updated_at = datetime('now')
    WHERE call_id = ?
    """, (new_state, cb_status, new_attempts, ts_now, new_state, call_id))
    
    c.execute("""
    INSERT INTO audit_log (timestamp, call_id, from_state, to_state, action, operator_id, reason_notes)
    VALUES (datetime('now'), ?, ?, ?, ?, ?, ?)
    """, (call_id, old_state, new_state, action, actor, f"{audit_note} {notes}".strip()))
    
    conn.commit()
    conn.close()
    
    logger.info(f"CALLBACK: [{call_id}] Attempt #{new_attempts} -> {new_state} ({cb_status})")
    
    return {
        "success": True,
        "call_id": call_id,
        "old_state": old_state,
        "new_state": new_state,
        "callback_status": cb_status,
        "attempts": new_attempts,
        "max_retries": max_retries,
        "outcome": clean_outcome,
        "message": audit_note
    }

def get_call_audit_events(call_id: str) -> list:
    """Returns chronological audit timeline for a specific call."""
    conn = get_db()
    c = conn.cursor()
    c.execute("SELECT * FROM audit_log WHERE call_id = ? ORDER BY log_id ASC", (call_id,))
    events = [dict(r) for r in c.fetchall()]
    conn.close()
    return events

