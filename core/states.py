"""
TriageCentral: Core Call States and Central State Machine Validator
Enforces the non-negotiable safety invariant:
1. Every call maintains an explicit, auditable state.
2. State transitions must be validated centrally; invalid transitions are rejected.
3. The system/AI may raise urgency or request review; only an authorized human may lower urgency or close a call with a recorded reason.
4. A system failure never silently removes a call from active dispatcher visibility.
"""

from typing import Set, Dict, Tuple, Optional

# Valid Lifecycle States per Section 2.3 of Blueprint
class CallState:
    RECEIVED = "RECEIVED"
    SCREENING = "SCREENING"
    PROCESSING = "PROCESSING"
    NEEDS_HUMAN_REVIEW = "NEEDS_HUMAN_REVIEW"
    QUEUED = "QUEUED"
    IN_PROGRESS = "IN_PROGRESS"
    ESCALATED = "ESCALATED"
    DISPATCHED = "DISPATCHED"
    CLOSED = "CLOSED"
    
    # Additional Resilience States
    HELD_FOR_REVIEW = "HELD_FOR_REVIEW"          # Layer 2 junk/silence hopper
    DROPPED_CALLBACK_PENDING = "CALL_BACK_PENDING" # Telephony drop detected
    CALLBACK_ATTEMPTED = "CALLBACK_ATTEMPTED"
    CALLBACK_FAILED = "CALLBACK_FAILED"
    RECONNECTED_CALLBACK = "RECONNECTED_CALLBACK"
    PENDING_HANDOVER = "PENDING_HANDOVER"        # Phase 5: AI-to-Human Handover Requested
    SYSTEM_ERROR = "SYSTEM_ERROR"

# Phase 5: Call Handling Modes
class HandlingMode:
    HUMAN_FIRST = "HUMAN_FIRST"   # Human operator handles, AI assists in parallel
    AI_FIRST = "AI_FIRST"         # Disclosed AI assistant collects protocol answers, transfers on trigger
    FALLBACK = "FALLBACK"         # Component error or glitch forces immediate human handover

    ALL = {HUMAN_FIRST, AI_FIRST, FALLBACK}

# Phase 5: Handover Status
class HandoverStatus:
    NONE = "NONE"
    PENDING_HANDOVER = "PENDING_HANDOVER"
    HANDOVER_ACCEPTED = "HANDOVER_ACCEPTED"

    ALL = {NONE, PENDING_HANDOVER, HANDOVER_ACCEPTED}

# Phase 5: Handover Reasons
class HandoverReason:
    CRITICAL_INDICATOR = "CRITICAL_INDICATOR"     # Acute trauma or high danger reported
    CALLER_REQUEST = "CALLER_REQUEST"             # Caller explicitly requested a human operator
    LOW_CONFIDENCE = "LOW_CONFIDENCE"             # ASR uncertainty, gasping, or ambiguous speech
    TIMEOUT = "TIMEOUT"                           # Silence or no response from caller
    COMPONENT_FAILURE = "COMPONENT_FAILURE"       # AI/ASR model error or network glitch
    PROTOCOL_COMPLETED = "PROTOCOL_COMPLETED"     # All 4 protocol questions gathered
    OPERATOR_TRIGGERED = "OPERATOR_TRIGGERED"     # Operator clicked manual takeover

    ALL = {
        CRITICAL_INDICATOR, CALLER_REQUEST, LOW_CONFIDENCE,
        TIMEOUT, COMPONENT_FAILURE, PROTOCOL_COMPLETED, OPERATOR_TRIGGERED
    }

# Phase 6: Role-Based Access Control (RBAC) Roles
class UserRole:
    OPERATOR = "OPERATOR"       # Intake, audio review, transcript correction
    DISPATCHER = "DISPATCHER"   # Ambulance dispatch, pre-arrival alert, handover takeover
    SUPERVISOR = "SUPERVISOR"   # Overrides, closure review, hospital routing, callback escalation
    ADMIN = "ADMIN"             # System configuration, ruleset updates, hospital capacity management

    ALL = {OPERATOR, DISPATCHER, SUPERVISOR, ADMIN}

def check_permission(role: str, action: str) -> bool:
    """Enforces server-side authority invariants per role."""
    r = (role or "").strip().upper()
    if r == UserRole.ADMIN:
        return True
    if r == UserRole.SUPERVISOR:
        return action in {
            "DISPATCH_AMBULANCE", "PRE_ARRIVAL_ALERT", "CLOSE_INCIDENT",
            "UPDATE_HOSPITAL", "OVERRIDE_URGENCY", "ACCEPT_HANDOVER", "EDIT_TRANSCRIPT"
        }
    if r == UserRole.DISPATCHER:
        return action in {
            "DISPATCH_AMBULANCE", "PRE_ARRIVAL_ALERT", "ACCEPT_HANDOVER",
            "OVERRIDE_URGENCY", "EDIT_TRANSCRIPT"
        }
    if r == UserRole.OPERATOR:
        return action in {"EDIT_TRANSCRIPT", "ACCEPT_HANDOVER"}
    return False

# Phase 6: Hospital Emergency Status
class HospitalStatus:
    ACCEPTING = "ACCEPTING"   # Active intake open
    BUSY = "BUSY"             # Extended triage wait
    DIVERTING = "DIVERTING"   # Diverting trauma / ER at capacity
    FULL = "FULL"             # No beds / divert all non-critical

    ALL = {ACCEPTING, BUSY, DIVERTING, FULL}

# Valid Location Provenance per Section 3.1
class LocationProvenance:
    CALLER_REPORTED = "CALLER_REPORTED"
    DEVICE_GPS = "DEVICE_GPS"
    CELL_ESTIMATE = "CELL_ESTIMATE"
    OPERATOR_CONFIRMED = "OPERATOR_CONFIRMED"
    UNKNOWN = "UNKNOWN"

    ALL = {CALLER_REPORTED, DEVICE_GPS, CELL_ESTIMATE, OPERATOR_CONFIRMED, UNKNOWN}

# Valid Intake Sources
class IntakeSource:
    VOICE_SIMULATOR = "VOICE_SIMULATOR"
    FORM_INTAKE = "FORM_INTAKE"
    MOBILE_APP_MOCK = "MOBILE_APP_MOCK"
    SIP_SIMULATOR = "SIP_SIMULATOR"
    CAD_OPERATOR_MANUAL = "CAD_OPERATOR_MANUAL"
    TELEPHONY_WEBHOOK = "TELEPHONY_WEBHOOK"
    REAL_PHONE_INGEST = "REAL_PHONE_INGEST"

    ALL = {VOICE_SIMULATOR, FORM_INTAKE, MOBILE_APP_MOCK, SIP_SIMULATOR, CAD_OPERATOR_MANUAL, TELEPHONY_WEBHOOK, REAL_PHONE_INGEST}

# Allowed Directed State Transitions
# Map: current_state -> set of valid target states
ALLOWED_TRANSITIONS: Dict[str, Set[str]] = {
    # Initial ingestion states
    "NONE": {CallState.RECEIVED, CallState.INTAKE if hasattr(CallState, 'INTAKE') else "INTAKE", CallState.SCREENING, CallState.TRIAGED if hasattr(CallState, 'TRIAGED') else "TRIAGED", CallState.NEEDS_HUMAN_REVIEW, CallState.HELD_FOR_REVIEW},
    CallState.RECEIVED: {CallState.SCREENING, CallState.PROCESSING, CallState.NEEDS_HUMAN_REVIEW, CallState.HELD_FOR_REVIEW, CallState.SYSTEM_ERROR},
    CallState.SCREENING: {CallState.PROCESSING, CallState.HELD_FOR_REVIEW, CallState.NEEDS_HUMAN_REVIEW, CallState.SYSTEM_ERROR},
    CallState.PROCESSING: {CallState.QUEUED, CallState.NEEDS_HUMAN_REVIEW, CallState.HELD_FOR_REVIEW, CallState.ESCALATED, "TRIAGED", CallState.SYSTEM_ERROR},
    
    # Active Operational States
    "INTAKE": {CallState.PROCESSING, CallState.SCREENING, CallState.QUEUED, CallState.NEEDS_HUMAN_REVIEW, CallState.HELD_FOR_REVIEW, "TRIAGED", CallState.PENDING_HANDOVER, CallState.SYSTEM_ERROR},
    "TRIAGED": {CallState.QUEUED, CallState.IN_PROGRESS, CallState.ESCALATED, CallState.DISPATCHED, CallState.NEEDS_HUMAN_REVIEW, CallState.DROPPED_CALLBACK_PENDING, CallState.PENDING_HANDOVER, CallState.CLOSED, CallState.SYSTEM_ERROR},
    CallState.QUEUED: {CallState.IN_PROGRESS, CallState.ESCALATED, CallState.DISPATCHED, CallState.NEEDS_HUMAN_REVIEW, CallState.DROPPED_CALLBACK_PENDING, CallState.PENDING_HANDOVER, CallState.CLOSED, CallState.SYSTEM_ERROR},
    CallState.NEEDS_HUMAN_REVIEW: {CallState.IN_PROGRESS, CallState.QUEUED, CallState.ESCALATED, CallState.DISPATCHED, CallState.CLOSED, CallState.DROPPED_CALLBACK_PENDING, CallState.PENDING_HANDOVER, CallState.SYSTEM_ERROR},
    CallState.HELD_FOR_REVIEW: {CallState.PROCESSING, CallState.QUEUED, CallState.NEEDS_HUMAN_REVIEW, CallState.CLOSED, CallState.SYSTEM_ERROR},
    CallState.IN_PROGRESS: {CallState.ESCALATED, CallState.DISPATCHED, CallState.NEEDS_HUMAN_REVIEW, CallState.DROPPED_CALLBACK_PENDING, CallState.PENDING_HANDOVER, CallState.CLOSED, CallState.SYSTEM_ERROR},
    CallState.ESCALATED: {CallState.DISPATCHED, CallState.IN_PROGRESS, CallState.DROPPED_CALLBACK_PENDING, CallState.PENDING_HANDOVER, CallState.CLOSED, CallState.SYSTEM_ERROR},
    CallState.PENDING_HANDOVER: {CallState.IN_PROGRESS, "TRIAGED", CallState.QUEUED, CallState.ESCALATED, CallState.DISPATCHED, CallState.NEEDS_HUMAN_REVIEW, CallState.DROPPED_CALLBACK_PENDING, CallState.CLOSED, CallState.SYSTEM_ERROR},
    
    # Dispatched & Closure States
    CallState.DISPATCHED: {CallState.IN_PROGRESS, CallState.CLOSED, CallState.DROPPED_CALLBACK_PENDING, CallState.SYSTEM_ERROR},
    "CLOSED_BY_OPERATOR": set(), # Terminal state
    CallState.CLOSED: set(),      # Terminal state

    # Telephony Recovery States
    CallState.DROPPED_CALLBACK_PENDING: {CallState.CALLBACK_ATTEMPTED, CallState.RECONNECTED_CALLBACK, CallState.CALLBACK_FAILED, CallState.CLOSED, CallState.SYSTEM_ERROR},
    CallState.CALLBACK_ATTEMPTED: {CallState.RECONNECTED_CALLBACK, CallState.CALLBACK_FAILED, CallState.DROPPED_CALLBACK_PENDING, CallState.CLOSED, CallState.SYSTEM_ERROR},
    CallState.CALLBACK_FAILED: {CallState.ESCALATED, CallState.NEEDS_HUMAN_REVIEW, CallState.CLOSED, CallState.SYSTEM_ERROR},
    CallState.RECONNECTED_CALLBACK: {CallState.IN_PROGRESS, CallState.QUEUED, CallState.DISPATCHED, CallState.CLOSED, CallState.SYSTEM_ERROR},

    # Fault State (Always recoverable by human operator)
    CallState.SYSTEM_ERROR: {CallState.NEEDS_HUMAN_REVIEW, CallState.QUEUED, CallState.IN_PROGRESS, CallState.CLOSED}
}

def mask_phone_number(phone: str) -> str:
    """Masks caller phone number for privacy display (e.g. +91-98230-11201 -> +91-98XXX-11201)."""
    if not phone or len(phone) < 7:
        return "+91-XXXXX-XXXXX"
    # Keep country/prefix and last 4-5 digits, mask middle
    cleaned = phone.strip()
    if "-" in cleaned:
        parts = cleaned.split("-")
        if len(parts) >= 3:
            return f"{parts[0]}-{parts[1][:2]}XXX-{parts[-1]}"
    if len(cleaned) >= 10:
        return f"{cleaned[:5]}XXX{cleaned[-4:]}"
    return f"{cleaned[:3]}XXXX{cleaned[-2:]}"

def validate_state_transition(current_state: str, next_state: str, actor: str = "SYSTEM", reason: str = "") -> Tuple[bool, Optional[str]]:
    """
    Centrally validates whether a transition from current_state to next_state is permitted.
    Returns (True, None) if permitted, or (False, error_message) if prohibited.
    
    Safety Invariants Checked:
    1. Transition must be explicitly defined in ALLOWED_TRANSITIONS.
    2. Cannot transition from a terminal CLOSED state.
    3. System/Automated actor cannot close a call (Only authorized human with reason).
    4. Closure requires an authorized human actor and non-empty rationale.
    """
    curr = (current_state or "NONE").upper()
    nxt = (next_state or "").upper()

    # Terminal state check
    if curr in (CallState.CLOSED, "CLOSED_BY_OPERATOR"):
        return False, f"Illegal transition: Call is already closed ({curr}) and cannot be reopened without supervisor audit."

    # Closure authorization check (Safety Rule 2)
    if nxt in (CallState.CLOSED, "CLOSED_BY_OPERATOR"):
        if actor.upper() in ("SYSTEM", "SYSTEM_PIPELINE", "SEED_HARNESS", "AUTO", "AI"):
            return False, "Safety Rule 2 Violation: Automated systems cannot close an emergency call. Only an authorized human operator may close a call."
        if not reason or len(reason.strip()) < 5:
            return False, "Safety Rule 2 Violation: Closing a call requires a documented rationale (minimum 5 characters)."

    # Graph validity check
    allowed = ALLOWED_TRANSITIONS.get(curr, set())
    # Also support alias checks
    if nxt not in allowed and not (nxt == "CLOSED" and "CLOSED_BY_OPERATOR" in allowed):
        return False, f"Invalid state transition: Cannot transition from '{curr}' to '{nxt}'. Allowed targets: {sorted(list(allowed))}"

    return True, None

