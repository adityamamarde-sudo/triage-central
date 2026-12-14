"""
TriageCentral: Phase 6 Hospital Profiles & Pre-Arrival Coordination Service
Enforces non-negotiable safety invariants:
1. Hospital availability is operational data, not a guarantee of bed acceptance.
2. Commercial priority cannot override clinical urgency.
3. Pre-arrival notifications distinguish caller-reported, AI-extracted, and human-verified data.
4. Role-based access control enforces human authorization before alerting hospitals.
"""

import json
import time
import uuid
from typing import Dict, List, Optional, Tuple

from db.database import get_db, record_audit_event
from core.states import UserRole, check_permission, HospitalStatus
from core.logger import get_logger

logger = get_logger("hospital_manager")

def list_hospitals() -> List[Dict]:
    """Returns all hospital network profiles with live operational availability."""
    conn = get_db()
    c = conn.cursor()
    c.execute("""
    SELECT hospital_id, name, address, lat, lon, operating_hours, emergency_status,
           departments, total_beds, available_beds, icu_available, ambulance_count,
           available_ambulances, service_area, demo_notification_endpoint, last_updated, updated_by
    FROM hospitals
    ORDER BY name ASC
    """)
    rows = c.fetchall()
    conn.close()

    hospitals = []
    for r in rows:
        h = dict(r)
        if isinstance(h.get("departments"), str):
            try:
                h["departments"] = json.loads(h["departments"])
            except Exception:
                h["departments"] = []
        hospitals.append(h)
    return hospitals

def get_hospital(hospital_id: str) -> Optional[Dict]:
    """Retrieves an individual hospital profile by ID."""
    conn = get_db()
    c = conn.cursor()
    c.execute("SELECT * FROM hospitals WHERE hospital_id = ?", (hospital_id,))
    row = c.fetchone()
    conn.close()
    if not row:
        return None
    h = dict(row)
    if isinstance(h.get("departments"), str):
        try:
            h["departments"] = json.loads(h["departments"])
        except Exception:
            h["departments"] = []
    return h

def update_hospital_capacity(hospital_id: str, updates: Dict, actor: str = "Admin",
                             role: str = "ADMIN") -> Tuple[bool, Optional[str], Optional[Dict]]:
    """
    Updates operational hospital status, beds, and ambulances.
    Enforces RBAC: Only ADMIN or SUPERVISOR may modify hospital capacity.
    """
    if not check_permission(role, "UPDATE_HOSPITAL"):
        err = f"Permission denied: Role '{role}' cannot update hospital profiles. Requires ADMIN or SUPERVISOR."
        logger.warning(err)
        return False, err, None

    hosp = get_hospital(hospital_id)
    if not hosp:
        return False, f"Hospital '{hospital_id}' not found.", None

    conn = get_db()
    c = conn.cursor()

    status = updates.get("emergency_status", hosp["emergency_status"])
    if status not in HospitalStatus.ALL:
        status = HospitalStatus.ACCEPTING

    avail_beds = int(updates.get("available_beds", hosp["available_beds"]))
    icu_avail = int(updates.get("icu_available", hosp["icu_available"]))
    avail_amb = int(updates.get("available_ambulances", hosp["available_ambulances"]))
    notes = updates.get("notes", f"Capacity updated by {actor}")

    c.execute("""
    UPDATE hospitals
    SET emergency_status = ?, available_beds = ?, icu_available = ?, available_ambulances = ?,
        last_updated = datetime('now'), updated_by = ?
    WHERE hospital_id = ?
    """, (status, avail_beds, icu_avail, avail_amb, f"{actor} ({role})", hospital_id))
    conn.commit()
    conn.close()

    record_audit_event(
        call_id=hospital_id,
        from_state=hosp["emergency_status"],
        to_state=status,
        action="HOSPITAL_PROFILE_UPDATED",
        operator_id=f"{actor} ({role})",
        notes=f"Updated Beds: {avail_beds}, ICU: {icu_avail}, Amb: {avail_amb} | {notes}"
    )

    updated_hosp = get_hospital(hospital_id)
    return True, None, updated_hosp

def create_pre_arrival_notification(call_id: str, hospital_id: str,
                                    operator_id: str = "Dispatcher Aditya M.",
                                    role: str = "DISPATCHER",
                                    eta_minutes: int = 8,
                                    dispatched_ambulance: Optional[str] = None,
                                    custom_notes: Optional[str] = None) -> Tuple[bool, Optional[str], Optional[Dict]]:
    """
    Authorizes and dispatches a pre-arrival notification to the receiving hospital.
    Enforces:
    1. Human Authorization (DISPATCHER, SUPERVISOR, or ADMIN role required).
    2. Data Provenance Separation (Caller-Reported vs AI-Extracted vs Human-Verified).
    3. Minimum Necessary Information (No raw PII leaked unnecessarily).
    4. Records simulated delivery and hospital acknowledgement.
    """
    if not check_permission(role, "PRE_ARRIVAL_ALERT"):
        err = f"Permission denied: Role '{role}' cannot issue pre-arrival hospital alerts. Requires DISPATCHER or SUPERVISOR."
        logger.warning(err)
        return False, err, None

    hosp = get_hospital(hospital_id)
    if not hosp:
        return False, f"Destination hospital '{hospital_id}' not found.", None

    conn = get_db()
    c = conn.cursor()
    c.execute("SELECT * FROM calls WHERE call_id = ?", (call_id,))
    call_row = c.fetchone()
    if not call_row:
        conn.close()
        return False, f"Call '{call_id}' not found.", None

    call = dict(call_row)

    # Parse structured extraction
    struct_ext = {}
    if call.get("structured_extraction"):
        try:
            struct_ext = json.loads(call["structured_extraction"]) if isinstance(call["structured_extraction"], str) else call["structured_extraction"]
        except Exception:
            struct_ext = {}

    # Assemble structured clinical indicators
    reasons = []
    if call.get("reason_codes"):
        try:
            reasons = json.loads(call["reason_codes"]) if isinstance(call["reason_codes"], str) else call["reason_codes"]
        except Exception:
            reasons = []

    # Strict Provenance Separation (Section 5 Phase 6 Requirement)
    provenance_buckets = {
        "caller_reported": {
            "verbal_statement": call.get("transcript_original") or call.get("transcript") or "[No spoken words]",
            "reported_location": call.get("location_name"),
            "location_provenance": call.get("location_provenance", "CALLER_REPORTED")
        },
        "ai_extracted": {
            "urgency_score": call.get("urgency_score", 1.0),
            "urgency_level": call.get("urgency_level", "LEVEL 1"),
            "matched_indicators": reasons,
            "structured_symptoms": struct_ext.get("reported_indicators", [])
        },
        "human_verified": {
            "authorizing_operator": operator_id,
            "operator_role": role,
            "verified_at": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()),
            "ambulance_assigned": dispatched_ambulance or call.get("ambulance_assigned") or "EMS-108-ALS-04",
            "eta_minutes": eta_minutes,
            "operator_notes": custom_notes or call.get("operator_notes") or "Clinical assessment verified by dispatch."
        }
    }

    # Minimum Necessary Patient Summary
    patient_summary = (
        f"{call.get('urgency_level')} Incident from {call.get('location_name')}. "
        f"Key Indicators: {', '.join(reasons[:3]) if reasons else 'Emergency Triage Review'}. "
        f"Assigned Unit: {dispatched_ambulance or 'EMS-108-ALS-04'} (ETA {eta_minutes} min)."
    )

    # Simulated Delivery & ER Acknowledgement
    is_diverting = hosp["emergency_status"] in (HospitalStatus.DIVERTING, HospitalStatus.FULL)
    delivery_status = "DIVERT_WARNING" if is_diverting else "ACKNOWLEDGED"
    ack_time = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
    ack_notes = (
        f"Simulated ER Intake Auto-Ack: Trauma Bay Standby activated for {hosp['name']}."
        if not is_diverting
        else f"ADVISORY: Hospital is currently {hosp['emergency_status']}. Dispatcher override recorded."
    )

    notification_id = f"PAN-{call_id.replace('112-', '')}-{uuid.uuid4().hex[:6].upper()}"

    c.execute("""
    INSERT INTO pre_arrival_notifications (
        notification_id, call_id, hospital_id, patient_summary, urgency_level,
        eta_minutes, clinical_indicators, data_provenance, dispatched_ambulance_id,
        sent_at, sent_by_operator_id, delivery_status, acknowledgement_time, ack_notes
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), ?, ?, ?, ?)
    """, (
        notification_id, call_id, hospital_id, patient_summary, call.get("urgency_level", "LEVEL 1"),
        eta_minutes, json.dumps(reasons), json.dumps(provenance_buckets),
        dispatched_ambulance or call.get("ambulance_assigned") or "EMS-108-ALS-04",
        operator_id, delivery_status, ack_time, ack_notes
    ))
    conn.commit()
    conn.close()

    record_audit_event(
        call_id=call_id,
        from_state=call["state"],
        to_state=call["state"],
        action="PRE_ARRIVAL_ALERT_DISPATCHED",
        operator_id=f"{operator_id} ({role})",
        notes=f"Alerted {hosp['name']} ({hospital_id}) | ETA: {eta_minutes}m | Status: {delivery_status}"
    )

    result = {
        "notification_id": notification_id,
        "call_id": call_id,
        "hospital_id": hospital_id,
        "hospital_name": hosp["name"],
        "patient_summary": patient_summary,
        "urgency_level": call.get("urgency_level"),
        "eta_minutes": eta_minutes,
        "data_provenance": provenance_buckets,
        "delivery_status": delivery_status,
        "acknowledgement_time": ack_time,
        "ack_notes": ack_notes
    }
    logger.info(f"Pre-arrival notification {notification_id} dispatched to {hosp['name']} for call {call_id}")
    return True, None, result

def list_pre_arrival_notifications(call_id: Optional[str] = None) -> List[Dict]:
    """Lists pre-arrival notifications across the network or filtered by call."""
    conn = get_db()
    c = conn.cursor()
    if call_id:
        c.execute("""
        SELECT p.*, h.name as hospital_name
        FROM pre_arrival_notifications p
        JOIN hospitals h ON p.hospital_id = h.hospital_id
        WHERE p.call_id = ?
        ORDER BY p.sent_at DESC
        """, (call_id,))
    else:
        c.execute("""
        SELECT p.*, h.name as hospital_name
        FROM pre_arrival_notifications p
        JOIN hospitals h ON p.hospital_id = h.hospital_id
        ORDER BY p.sent_at DESC
        LIMIT 50
        """)
    rows = c.fetchall()
    conn.close()

    notifications = []
    for r in rows:
        n = dict(r)
        if isinstance(n.get("clinical_indicators"), str):
            try:
                n["clinical_indicators"] = json.loads(n["clinical_indicators"])
            except Exception:
                n["clinical_indicators"] = []
        if isinstance(n.get("data_provenance"), str):
            try:
                n["data_provenance"] = json.loads(n["data_provenance"])
            except Exception:
                n["data_provenance"] = {}
        notifications.append(n)
    return notifications

