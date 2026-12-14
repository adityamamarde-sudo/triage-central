# TriageCentral: REST API Specification (v1)

Base URL: `http://localhost:8080/api/v1`  
Legacy Aliases: Available under `/api/...` for full backwards compatibility with prototype UI.

---

## 1. System & Health

### `GET /health` or `GET /api/v1/health`
Verifies backend connectivity, database responsiveness, and active adapter statuses.

**Response `200 OK` (Healthy) or `503 Service Unavailable`:**
```json
{
  "status": "ok",
  "app": "TriageCentral",
  "version": "1.0.0-phase1",
  "environment": "development",
  "timestamp": "2026-11-04T10:45:00.000000Z",
  "uptime_seconds": 128.4,
  "db_status": "healthy",
  "adapters": {
    "asr": "disabled",
    "telephony": "mock",
    "slm": "disabled"
  }
}
```

---

## 2. Caller Emergency Tracking & Lookup

### `GET /api/v1/callers/{phone}`
Tracks complete historical and incoming emergency call records, clinical urgency trends, repeat prank flags, and active queue positions for any specified phone number or fragment.

**Example Request:**
`GET /api/v1/callers/98230` or `GET /api/v1/callers/%2B91-98230-11201`

**Response `200 OK` (Found):**
```json
{
  "status": "success",
  "phone": "98230",
  "matched_phone": "+91-98230-11201",
  "found": true,
  "total_calls": 2,
  "active_emergencies": 1,
  "max_urgency_score": 5.0,
  "average_urgency_score": 4.5,
  "latest_state": "TRIAGED",
  "latest_location": "Pune-Mumbai Expressway, KM 42",
  "is_repeat_caller": true,
  "has_prank_history": false,
  "history": [
    {
      "call_id": "112-E84F19B2",
      "caller_phone": "+91-98230-11201",
      "location_name": "Pune-Mumbai Expressway, KM 42",
      "transcript": "Gadi ka bohot bada accident zala ahe, do log unconscious ahet!",
      "urgency_score": 5.0,
      "urgency_level": "LEVEL 5 - CRITICAL",
      "reason_codes": ["[ACCIDENT: +2.0]", "[UNCONSCIOUS: +3.0]"],
      "state": "TRIAGED",
      "arrival_time": 1730718500.0
    }
  ],
  "audit_events": [ ... ]
}
```

---

## 3. Calls & Incident Intake

### `POST /api/v1/calls`
Ingests a simulated emergency call into the 7-layer pipeline.

**Request Body:**
```json
{
  "phone": "+91-98230-11201",
  "location": "Pune-Mumbai Expressway, KM 42",
  "location_provenance": "CALLER_REPORTED",
  "lat": 18.7512,
  "lon": 73.4125,
  "transcript": "Gadi ka bohot bada accident zala ahe, do log unconscious ahet!",
  "is_silent": false,
  "silence_sec": 0.0,
  "repeat_pranks": 0
}
```

**Response `201 Created`:**
```json
{
  "status": "success",
  "call": {
    "call_id": "112-E84F19B2",
    "caller_phone": "+91-98230-11201",
    "location_name": "Pune-Mumbai Expressway, KM 42",
    "location_provenance": "CALLER_REPORTED",
    "urgency_score": 5.0,
    "urgency_level": "LEVEL 5 - CRITICAL",
    "reason_codes": [
      "[ACCIDENT: +2.0]",
      "[UNCONSCIOUS: +3.0]",
      "[SAFETY_FLOOR_RULE: UNCONSCIOUS >= Level 4]"
    ],
    "needs_human_review": false,
    "state": "TRIAGED",
    "speech_confidence": 0.92
  }
}
```

---

### `GET /api/v1/calls`
Returns current calls grouped into dispatch queues:
- `active_queue`: Ranked dynamically by `rank_score = urgency * (1 + alpha * wait_seconds)`
- `hold_hopper`: Calls flagged by Layer 2 junk/silence filter awaiting operator confirmation
- `dispatched_list`: Incidents with assigned ambulance units
- `closed_list`: Incidents explicitly resolved and closed by an authorized human operator

---

### `GET /api/v1/calls/{call_id}`
Returns granular metadata, full normalized transcript, provenance, reason tags, and state history for a specific call.

---

## 3. Operator Actions & Dispatch Controls

### `POST /api/v1/calls/{call_id}/state`
Phase 2 central state transition endpoint. Centrally validates transitions against the state machine graph, ensures human-only closures, and appends an immutable audit event.

**Request Body:**
```json
{
  "target_state": "QUEUED",
  "actor": "Operator Aditya M.",
  "reason": "Triage verified and queued for ambulance dispatch."
}
```

**Response `200 OK` (Accepted):**
```json
{
  "status": "transition_accepted",
  "call_id": "112-E84F19B2",
  "state": "QUEUED"
}
```

**Response `400 Bad Request` (Rejected):**
```json
{
  "status": "transition_rejected",
  "error": "Safety Rule 2 Violation: Automated systems cannot close an emergency call. Only an authorized human operator may close a call."
}
```

---

### `POST /api/v1/calls/{call_id}/dispatch`
Authorizes emergency vehicle dispatch to an active incident.

**Request Body:**
```json
{
  "ambulance_id": "EMS-108-ALS-04",
  "operator_name": "Operator Aditya M.",
  "hospital": "Sassoon General Hospital ER"
}
```

**Response `200 OK`:**
```json
{
  "status": "dispatched",
  "call_id": "112-E84F19B2",
  "ambulance": "EMS-108-ALS-04"
}
```

---

### `POST /api/v1/calls/{call_id}/override`
Allows an authorized human operator to alter urgency score with mandatory rationale logging. (Safety Rule: System never lowers score automatically).

**Request Body:**
```json
{
  "new_urgency": 3.0,
  "operator_name": "Operator Aditya M.",
  "reason": "Direct vocal triage verified patient is conscious and ambulatory."
}
```

---

### `POST /api/v1/calls/{call_id}/drop`
Simulates sudden caller disconnect on an active emergency. Triggers Layer 7 automated SIP callback queue.

---

### `POST /api/v1/calls/{call_id}/close`
Explicitly closes an incident with operator identity and documented reason.

---

## 5. Monitored Inbound Reception Lines & Audio Streaming (Phase 3)

### `GET /api/v1/lines`
Returns all monitored reception phone numbers (e.g. `9359107858`, `112`, `108`) with live call statistics.

### `POST /api/v1/lines`
Registers a new telephone number to monitor incoming emergency calls.
```json
{
  "phone_number": "9359107858",
  "label": "User Emergency Reception Line - 9359107858"
}
```

### `GET /api/v1/lines/{phone}/calls`
Retrieves all emergency calls received on the specified number, including audio stream URLs, transcripts, urgency classifications, and reason codes.

### `POST /api/v1/lines/{phone}/simulate-call`
Simulates an incoming emergency call directly to that line. The call is recorded (standard 16-bit PCM WAV saved in `recordings/`), normalized, classified with explainable urgency rules, and stored.

### `GET /recordings/{filename}`
Streams the persisted 16-bit mono PCM WAV audio recording with `Content-Type: audio/wav`.

---

## 6. Human Operator Transcript Correction (Phase 3)

### `POST /api/v1/calls/{call_id}/transcript`
Allows an authorized human dispatcher to submit a corrected transcript after listening to the audio stream.
- Preserves raw `transcript_original` intact in the database.
- Immediately re-evaluates Layer 4 urgency rules (including negation context detection).
- Recalculates urgency score and clinical indicators.
- Emits an immutable `OPERATOR_TRANSCRIPT_CORRECTION` audit event.

**Request Body:**
```json
{
  "transcript": "Bohot heavy accident zala ahe, bohot bleeding ho rahi hai!",
  "operator_id": "Operator Aditya M.",
  "notes": "Phonetic correction after reviewing recording audio stream"
}
```

---

## 7. Audit & Analytics

### `GET /api/v1/audit`
Returns the tamper-evident audit trail with timestamp, transition states, actor ID, and rationale notes.

### `GET /api/v1/metrics`
Returns system observability metrics:
- `total_calls`: Total processed
- `active_in_queue`: Pending operator action
- `dispatched_count`: Dispatched
- `held_for_review`: Screening hopper count
- `dropped_calls_recovered`: Reconnected callbacks
- `calls_with_no_state`: Target = 0 (Guarantees zero silent failures)

---

## 8. Priority Queue, Callback Lifecycle & Real Telephony (Phase 4)

### `GET /api/v1/queue`
Delivers the mathematically ranked dispatch priority queue partitioned into operational categories:
- `active_queue`: Dynamically prioritized by Rank Score formula with multi-factor tie-breaking key `(-rank_score, -urgency_score, arrival_time, call_id)`.
- `hold_hopper`: Held screening & review items.
- `dispatched_list`: Incidents dispatched to emergency units.
- `closed_list`: Terminated incidents.

### `GET /api/v1/calls/{call_id}/events`
Returns the chronological audit event timeline for an individual call.
**Response:**
```json
{
  "status": "success",
  "call_id": "112-E84F19B2",
  "total_events": 3,
  "events": [
    {
      "log_id": 14,
      "timestamp": "2026-11-04 12:30:15",
      "from_state": "NONE",
      "to_state": "TRIAGED",
      "action": "REAL_INBOUND_TELEPHONY_INGESTED",
      "operator_id": "TELEPHONY_BRIDGE",
      "reason_notes": "Live call received on line 9395107858 from +91-98230-77112"
    }
  ]
}
```

### `POST /api/v1/calls/{call_id}/callback`
Executes an operational action in the callback task lifecycle for a dropped call.
- `action`: `"retry"` (schedules next outbound attempt), `"reconnect"` (transitions to `RECONNECTED_CALLBACK`), `"fail"` (escalates to `CALLBACK_FAILED`).

### `GET /api/v1/telephony/status`
Returns the real-life telephony listener status, active monitored lines (`9395107858` and `9359107858`), total calls ingested, and webhook endpoints.

### `POST /api/v1/telephony/webhook/inbound` (and `/twilio`, `/exotel`)
Carrier telephony webhook accepting inbound SIP calls from Twilio Voice, Exotel, Plivo, FreePBX, or mobile gateways.
- Parses `From`, `To` (`9395107858`), speech transcript or audio file.
- Executes full 7-layer triage pipeline.
- Persists audio in `recordings/`.
- Returns carrier-compliant TwiML response for live carrier trunks.

### `POST /api/v1/telephony/real-call`
Direct endpoint for ingesting live phone call audio or speech transcripts received on user's personal number `9395107858`.
- Ingests caller phone, target line, location, and speech transcript or audio stream.
- Computes AI clinical extraction, urgency level, priority queue rank score, and generates browser-playable WAV recording.

---

## 9. Hybrid AI Assistant & Live Handover (Phase 5)

### `POST /api/v1/calls/{call_id}/ai-session/start`
Initiates an autonomous AI-First intake session. Guarantees the mandatory AI identity disclosure greeting on Turn 1.
**Response:**
```json
{
  "status": "success",
  "call_id": "112-E84F19B2",
  "session_id": "AIS-112-E84F19B2-A1B2",
  "disclosure": "I am an automated emergency intake assistant. I am collecting your details for immediate dispatch.",
  "current_question": "What is your exact emergency?",
  "handling_mode": "AI_FIRST",
  "turns": [
    {
      "turn_id": 1,
      "speaker": "AI_ASSISTANT",
      "text": "I am an automated emergency intake assistant. I am collecting your details for immediate dispatch. What is your exact emergency?",
      "timestamp": "12:35:10"
    }
  ]
}
```

### `POST /api/v1/calls/{call_id}/ai-session/turn`
Processes a caller speech utterance in an active AI-First session. Evaluates immediate handover triggers (acute symptoms, human operator requests, low speech confidence <0.65). If no triggers fire, advances through the structured protocol: Incident -> Location -> Casualties -> Safety Posture.
**Request Body:**
```json
{
  "speech": "My father collapsed with acute chest pain, he is unconscious!",
  "confidence": 0.95
}
```
**Response (Handover Triggered):**
```json
{
  "status": "handover_triggered",
  "call_id": "112-E84F19B2",
  "session_id": "AIS-112-E84F19B2-A1B2",
  "handover_triggered": true,
  "handover_reason": "CRITICAL_INDICATOR",
  "trigger_phrase": "chest pain, unconscious",
  "announcement": "I am connecting you to an emergency dispatch operator right now. Please stay on the line.",
  "handover_package": { ... },
  "turns": [ ... ]
}
```

### `GET /api/v1/calls/{call_id}/handover`
Retrieves the context-preserving Handover Package for an emergency incident pending human takeover.
**Response:**
```json
{
  "status": "success",
  "call_id": "112-E84F19B2",
  "handover_status": "PENDING_HANDOVER",
  "handover_package": {
    "call_id": "112-E84F19B2",
    "reason": "CRITICAL_INDICATOR",
    "trigger_phrase": "unconscious, severe bleeding",
    "urgency_score": 5.0,
    "urgency_level": "LEVEL 5 - CRITICAL",
    "extracted_entities": {
      "incident_type": "Road Accident / Unconscious",
      "location": "Pune-Mumbai Expressway, KM 42",
      "casualties": 2,
      "safety_hazards": "Active bleeding"
    },
    "dialog_turns": [ ... ],
    "recommended_action": "Immediate ALS (Advanced Life Support) Unit Dispatch"
  }
}
```

### `POST /api/v1/calls/{call_id}/handover/accept`
Formally audited endpoint for human dispatchers to accept live call takeover. Requires mandatory operator ID and rationale notes. Updates call state to `OPERATOR_DISPATCH_QUEUE` and logs tamper-proof event in `audit_log`.
**Request Body:**
```json
{
  "operator_id": "Operator Aditya M. (CAD-704)",
  "notes": "Dispatcher accepted live audio stream and confirmed patient status."
}
```
**Response:**
```json
{
  "status": "success",
  "call_id": "112-E84F19B2",
  "handover_status": "HANDOVER_ACCEPTED",
  "state": "OPERATOR_DISPATCH_QUEUE",
  "accepted_by": "Operator Aditya M. (CAD-704)",
  "timestamp": "2026-11-04 12:36:02"
}
```

### `POST /api/v1/calls/{call_id}/handover/trigger`
Allows human operators to forcibly interrupt an AI-First dialogue session and demand immediate live takeover.
**Request Body:**
```json
{
  "operator_id": "Operator Aditya M. (CAD-704)",
  "notes": "Operator detected severe background distress and initiated manual takeover.",
  "reason": "OPERATOR_TRIGGERED"
}
```

---

## 8. Hospital Network & Pre-Arrival Coordination (Phase 6)

### `GET /api/v1/hospitals`
Returns registered regional trauma centers and emergency departments in Pune metro area with real-time operational availability, bed/ICU capacities, active trauma bay readiness, and divert status.

**Response `200 OK`:**
```json
{
  "status": "success",
  "hospitals": [
    {
      "id": "HOSP-PUNE-01",
      "name": "Sassoon General Hospital (Govt Level 1 Trauma Center)",
      "city": "Pune",
      "district": "Pune Central",
      "trauma_level": "Level 1 Trauma Center",
      "total_beds": 250,
      "available_beds": 38,
      "icu_beds_available": 7,
      "burn_beds_available": 4,
      "ambulances_on_site": 3,
      "status": "ACCEPTING",
      "divert_reason": null,
      "phone": "+91-20-2612-8000"
    }
  ]
}
```

### `GET /api/v1/hospitals/{hospital_id}`
Retrieves a specific hospital profile by ID.

### `POST /api/v1/hospitals/{hospital_id}/capacity`
Updates hospital bed, ICU, burn unit, ambulance counts, or operational status. Enforces strict server-side RBAC: requires `ADMIN` or `SUPERVISOR` role. Rejects `OPERATOR` or `DISPATCHER` with HTTP 403.

**Request Body:**
```json
{
  "available_beds": 35,
  "icu_beds_available": 6,
  "burn_beds_available": 3,
  "ambulances_on_site": 2,
  "status": "ACCEPTING",
  "actor_role": "ADMIN",
  "actor_id": "USER-707"
}
```

**Response `200 OK`:**
```json
{
  "status": "success",
  "hospital": { "id": "HOSP-PUNE-01", "available_beds": 35, ... }
}
```

### `POST /api/v1/calls/{call_id}/pre-arrival`
Issues a formal Trauma Pre-Arrival Alert to an ER receiving facility with strict data provenance separation (Caller-Reported vs. AI-Extracted vs. Human-Verified). Requires `DISPATCHER`, `SUPERVISOR`, or `ADMIN` role. Issues an advisory warning if hospital is `DIVERTING`.

**Request Body:**
```json
{
  "hospital_id": "HOSP-PUNE-01",
  "assigned_ambulance": "EMS-108-ALS-04",
  "eta_minutes": 8,
  "dispatcher_instructions": "Prepare trauma resuscitation bay 2; bilateral chest decompression possible.",
  "actor_role": "DISPATCHER",
  "actor_id": "USER-706"
}
```

**Response `200 OK`:**
```json
{
  "status": "success",
  "notification": {
    "notification_id": "PAN-7C4D33C8-27DCFE",
    "call_id": "112-7C4D33C8",
    "hospital_id": "HOSP-PUNE-01",
    "hospital_name": "Sassoon General Hospital (Govt Level 1 Trauma Center)",
    "data_provenance": {
      "caller_reported": {
        "location": "Pune-Mumbai Expressway, KM 42",
        "location_provenance": "CALLER_REPORTED",
        "raw_statement": "Gadi ka bohot bada accident zala ahe..."
      },
      "ai_extracted": {
        "urgency_score": 5.0,
        "urgency_level": "LEVEL 5 - CRITICAL",
        "reason_codes": ["[UNCONSCIOUS: +3.0]", "[ACCIDENT: +2.0]"]
      },
      "human_verified": {
        "authorizing_role": "DISPATCHER",
        "authorizing_user": "USER-706",
        "assigned_ambulance": "EMS-108-ALS-04",
        "eta_minutes": 8
      }
    },
    "delivery_status": "ACKNOWLEDGED",
    "hospital_ack_details": "Simulated ER Intake Auto-Ack: Trauma Bay Standby activated."
  }
}
```

### `GET /api/v1/calls/{call_id}/pre-arrival`
Returns all pre-arrival notifications dispatched for a specific call.

### `GET /api/v1/pre-arrival`
Returns all pre-arrival notifications across the network.

### `GET /api/v1/users`
Lists available CAD personnel personas for role-based testing (`OPERATOR`, `DISPATCHER`, `SUPERVISOR`, `ADMIN`).

---

## 9. Evaluation, Health & Administration (Phase 7)

### `GET /api/v1/admin/benchmarks`
Executes the live automated system benchmark suite across 7 regional Indic language scenarios (Hindi, Marathi, Code-Mixed, Negation, Acoustic Gasping). Computes exact empirical metrics: under-triage rate, latency, unresolved count, word error rate, and verifies security invariants.

**Response `200 OK`:**
```json
{
  "status": "success",
  "timestamp": "2026-11-04 19:00:37",
  "under_triage_rate": 0.0,
  "under_triage_target": 0.0,
  "under_triage_pass": true,
  "avg_time_to_suggested_priority_ms": 0.15,
  "time_target_ms": 100.0,
  "time_target_pass": true,
  "unresolved_calls_count": 0,
  "unresolved_target": 0,
  "unresolved_target_pass": true,
  "speech_wer": 0.0,
  "handover_success_rate": 75.0,
  "audit_completeness_pct": 100.0,
  "total_audited_events": 69,
  "dialect_performance": [
    { "scenario_id": "BM-01", "name": "English", "accuracy": 100.0, "latency_ms": 0.5 },
    { "scenario_id": "BM-02", "name": "Code-Mixed (Marathi+Hindi)", "accuracy": 100.0, "latency_ms": 0.11 },
    { "scenario_id": "BM-03", "name": "Hindi", "accuracy": 100.0, "latency_ms": 0.08 },
    { "scenario_id": "BM-04", "name": "Marathi", "accuracy": 100.0, "latency_ms": 0.09 },
    { "scenario_id": "BM-05", "name": "Hindi (Negation)", "accuracy": 100.0, "latency_ms": 0.11 },
    { "scenario_id": "BM-06", "name": "Marathi (Negation)", "accuracy": 100.0, "latency_ms": 0.07 },
    { "scenario_id": "BM-07", "name": "Code-Mixed (Gasping)", "accuracy": 100.0, "latency_ms": 0.07 }
  ],
  "security_invariants": {
    "caller_id_masking": "ACTIVE (E.164 +9198XXX1201)",
    "data_provenance_enforced": "ACTIVE (Caller vs AI vs Human)",
    "rbac_enforcement": "ACTIVE (Operator, Dispatcher, Supervisor, Admin)",
    "automated_downgrade_blocked": "ENFORCED (Server-side validation)",
    "zero_silent_drop_failures": "ENFORCED (Automated callback task lifecycle)"
  }
}
```

### `GET /api/v1/admin/system-health`
Returns deep system diagnostics, database schema version, active network hospitals, applied migrations count (6/6), and active safety invariants.



