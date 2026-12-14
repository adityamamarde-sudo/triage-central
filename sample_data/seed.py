"""
SafeLine 112: Synthetic Seed Data Loader
Populates the prototype database with controlled, 100% synthetic incident scenarios.
Strictly adheres to safety rules: no real caller phone numbers, no real medical records.
"""

import json
import time
from pathlib import Path
from db.database import get_db, init_db
from triage_engine import SafeLineTriageEngine
from services.recording_manager import save_call_recording
from core.logger import get_logger

logger = get_logger("seed")
engine = SafeLineTriageEngine()

DATA_PATH = Path(__file__).parent / "synthetic_calls.json"

def seed_database(force: bool = False, db_path: str = None):
    """Loads synthetic calls into the database if empty or force=True."""
    init_db(db_path)
    conn = get_db(db_path)
    cursor = conn.cursor()
    
    cursor.execute("SELECT COUNT(*) FROM calls")
    count = cursor.fetchone()[0]
    
    if count > 0 and not force:
        logger.info(f"Database already contains {count} calls. Skipping seed (use force=True to reseed).")
        conn.close()
        return count

    if force and count > 0:
        logger.warning("Force reseed requested: clearing existing calls and audit logs.")
        cursor.execute("DELETE FROM calls")
        cursor.execute("DELETE FROM audit_log")
        conn.commit()

    if not DATA_PATH.exists():
        logger.error(f"Seed file not found: {DATA_PATH}")
        conn.close()
        return 0

    with open(DATA_PATH, "r", encoding="utf-8") as f:
        scenarios = json.load(f)

    logger.info(f"Seeding {len(scenarios)} synthetic emergency scenarios...")
    
    now = time.time()
    for idx, sc in enumerate(scenarios):
        # Stagger arrival times slightly so dynamic queue ranking has realistic wait times
        time_offset = (len(scenarios) - idx) * 35.0
        
        # Determine reception line (seed across user's lines 9395107858 & 9359107858, and 112, 108)
        if sc.get("received_on_phone"):
            received_line = str(sc["received_on_phone"])
        elif idx in (0, 3):
            received_line = "9395107858"
        elif idx in (1, 4):
            received_line = "9359107858"
        elif idx % 2 == 1:
            received_line = "112"
        else:
            received_line = "108"

        # Execute 7-layer triage pipeline
        call = engine.process_call(
            caller_phone=sc["phone"],
            location_name=sc["location"],
            lat=sc["lat"],
            lon=sc["lon"],
            transcript=sc["transcript"],
            location_provenance=sc.get("location_provenance", "CALLER_REPORTED"),
            source=sc.get("source", "VOICE_SIMULATOR"),
            audio_reference=sc.get("audio_reference"),
            is_silent=sc.get("is_silent", False),
            silence_seconds=sc.get("silence_sec", 0),
            repeat_prank_count=sc.get("repeat_pranks", 0)
        )
        
        # Generate and store synthetic standard audio recording for browser preview
        rec_meta = save_call_recording(call["call_id"])
        call["recording_filename"] = rec_meta["filename"]
        call["audio_reference"] = rec_meta["url"]
        call["received_on_phone"] = received_line
        
        arrival_ts = now - time_offset
        call["arrival_time"] = arrival_ts

        # Phase 4 Demo: Seed one scenario as a dropped call in active callback lifecycle
        is_dropped_demo = (idx == 2)
        initial_state = "CALL_BACK_PENDING" if is_dropped_demo else call["state"]
        cb_status = "IN_PROGRESS" if is_dropped_demo else "NONE"
        cb_attempts = 1 if is_dropped_demo else 0
        cb_last = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now - 12)) if is_dropped_demo else None
        cb_next = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now + 18)) if is_dropped_demo else None

        # Phase 5 Demo: Seed SYN-002 (idx==1) as an AI-First session with immediate critical handover
        is_ai_demo = (idx == 1)
        if is_ai_demo:
            handling_mode = "AI_FIRST"
            initial_state = "PENDING_HANDOVER"
            handover_status = "PENDING_HANDOVER"
            handover_reason = "CRITICAL_INDICATOR"
            handover_ts = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now - 8))
            dialog_turns = [
                {
                    "turn_id": 1,
                    "speaker": "AI_ASSISTANT",
                    "text": "I am an automated emergency intake assistant. I am collecting your details for immediate dispatch. What is your exact emergency?",
                    "timestamp": time.strftime("%H:%M:%S", time.gmtime(now - 20)),
                    "is_handover_announcement": False
                },
                {
                    "turn_id": 2,
                    "speaker": "CALLER",
                    "text": sc["transcript"],
                    "timestamp": time.strftime("%H:%M:%S", time.gmtime(now - 14)),
                    "confidence": 0.95
                },
                {
                    "turn_id": 3,
                    "speaker": "AI_ASSISTANT",
                    "text": "I am connecting you to an emergency dispatch operator right now. Please stay on the line.",
                    "timestamp": time.strftime("%H:%M:%S", time.gmtime(now - 8)),
                    "is_handover_announcement": True
                }
            ]
            handover_pkg = {
                "call_id": call["call_id"],
                "reason": "CRITICAL_INDICATOR",
                "trigger_phrase": "cardiac symptoms, not breathing properly",
                "timestamp": handover_ts,
                "urgency_score": call["urgency_score"],
                "urgency_level": call["urgency_level"],
                "caller_phone": call["caller_phone"],
                "location_name": call["location_name"],
                "extracted_entities": {
                    "incident_type": "Cardiac Arrest / Severe Chest Pain",
                    "location": call["location_name"],
                    "casualties": 1,
                    "safety_hazards": "Unconscious / Not breathing properly"
                },
                "dialog_turns": dialog_turns,
                "confidence_score": 0.95,
                "recommended_action": "Immediate ALS (Advanced Life Support) Unit Dispatch"
            }
        else:
            handling_mode = "HUMAN_FIRST"
            handover_status = "NONE"
            handover_reason = None
            handover_ts = None
            dialog_turns = []
            handover_pkg = None
        
        # Insert into database with full provenance metadata
        cursor.execute("""
        INSERT INTO calls (
            call_id, caller_phone, caller_number_masked, source, location_name, location_provenance, lat, lon,
            transcript, transcript_original, language_detected, audio_reference,
            is_junk, junk_reason, urgency_score, urgency_level, reason_codes,
            speech_confidence, needs_human_review, state, arrival_time,
            dispatched_time, ambulance_assigned, operator_notes,
            received_on_phone, recording_filename, ruleset_version, structured_extraction,
            callback_attempts, callback_max_retries, callback_last_attempt, callback_next_attempt, callback_status,
            handling_mode, handover_status, handover_reason, handover_timestamp, handover_accepted_by,
            handover_package, dialog_turns,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), datetime('now'))
        """, (
            call["call_id"], call["caller_phone"], call["caller_number_masked"], call["source"],
            call["location_name"], call["location_provenance"], call["lat"], call["lon"],
            call["normalized_transcript"], sc["transcript"], call["language_detected"], call["audio_reference"],
            1 if call["is_junk_flagged"] else 0, call["junk_reason"],
            call["urgency_score"], call["urgency_level"], json.dumps(call["reason_codes"]),
            call["speech_confidence"], 1 if (call["needs_human_review"] or is_dropped_demo or is_ai_demo) else 0,
            initial_state, arrival_ts, 0.0, "", f"Scenario: {sc['title']}",
            call["received_on_phone"], call["recording_filename"],
            call.get("ruleset_version", "v3.0.0-phase3"),
            json.dumps(call.get("structured_extraction", {})),
            cb_attempts, 3, cb_last, cb_next, cb_status,
            handling_mode, handover_status, handover_reason, handover_ts, None,
            json.dumps(handover_pkg) if handover_pkg else None,
            json.dumps(dialog_turns) if dialog_turns else None
        ))

        # Append to audit log
        cursor.execute("""
        INSERT INTO audit_log (timestamp, call_id, from_state, to_state, action, operator_id, reason_notes)
        VALUES (datetime('now'), ?, 'NONE', ?, 'SEED_CALL_INGESTED', 'SEED_HARNESS', ?)
        """, (
            call["call_id"], initial_state,
            f"Synthetically generated call [{sc['scenario_id']}]: {sc['title']} | Score={call['urgency_score']} | Line={received_line}" + (" [DROPPED_CALL_ACTIVE_REDIAL]" if is_dropped_demo else "") + (" [AI_FIRST_HANDOVER_PENDING]" if is_ai_demo else "")
        ))

    conn.commit()
    conn.close()
    logger.info(f"Successfully seeded {len(scenarios)} synthetic emergency calls.")
    return len(scenarios)

if __name__ == "__main__":
    seed_database(force=True)

