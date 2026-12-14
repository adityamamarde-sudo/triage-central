# SafeLine 112: Safety Rules & Privacy Framework

## 1. Non-Negotiable Safety Principles

SafeLine 112 is governed by strict safety constraints designed to prevent silent failures, misclassification, and unauthorized automation in emergency dispatch environments.

### 1. No Silent Failures
- **Invariant:** Every call entered into the system must possess a valid, auditable state.
- **Enforcement:** If a system exception occurs, or if state evaluation fails, the call is immediately flagged as `NEEDS_HUMAN_REVIEW` or `SYSTEM_ERROR`. Calls can never be dropped from the dispatcher's queue without human sign-off.
- **Metric:** `calls_with_no_state == 0` is continuously monitored.

### 2. Humans Lower Urgency; The System Does Not
- **Invariant:** The automated pipeline is permitted to raise urgency or trigger escalations, but **only an authorized human operator may lower an urgency level or close a call**.
- **Enforcement:** Downgrades require operator identity (`operator_name`) and mandatory rationale (`reason`). The transaction is recorded in an immutable audit table.

### 3. Doubt Goes UP, Not Down
- **Invariant:** When speech recognition confidence is low, the audio is muffled/noisy, or the transcript is fragmented (< 3 words), the call is escalated for priority operator review.
- **Enforcement:** Muddled or brief calls (e.g. *"...gir gaya... saans..."*) are raised to Urgency Level 3.5+ rather than assumed to be low-priority.

### 4. Junk is Held, Not Deleted
- **Invariant:** Calls flagged as silence, background noise, or repeat pranks remain visible in the dispatcher's **Review Hopper**.
- **Rationale:** A silent line may indicate severe trauma, choking, domestic violence, or an incapacitated caller unable to speak. Automated deletion is strictly prohibited.

### 5. Explainable Reasoning
- **Invariant:** Urgency scores must never be opaque numbers.
- **Enforcement:** Every calculated score is accompanied by exact matched token weights (e.g., `[UNCONSCIOUS: +3.0]`, `[ACCIDENT: +2.0]`) and safety-floor triggers, enabling operators to audit recommendations in under two seconds.

### 6. Dropped Calls are Followed Up
- **Invariant:** Calls ending abruptly with reported trauma or emergency indicators trigger an automatic telephony callback loop.
- **Enforcement:** Unanswered redials alert supervisors for physical patrol dispatch.

---

## 2. Privacy & Data Protection Safeguards

### 1. Synthetic Data Only
- SafeLine 112 operates strictly on **100% synthetic, fictional test scenarios**.
- Committing, ingesting, or storing real emergency call recordings, real phone numbers, or identifiable patient information is prohibited.

### 2. Identifier Masking
- All caller numbers displayed on dispatcher screens or logs are masked (e.g., `+91-98XXX-XXXXX` or synthetic UUID-derived identifiers).

### 3. Location Provenance Integrity
- Location data must be labeled with its genuine origin:
  - `CALLER_REPORTED`: Stated verbally by caller.
  - `DEVICE_GPS`: Lat/Lon provided by mobile device OS (simulated in demo).
  - `CELL_ESTIMATE`: Cell tower triangulation radius.
  - `OPERATOR_CONFIRMED`: Verified by dispatcher during dialogue.
- **Prohibition:** Cell tower estimates must never be represented as precise GPS coordinates.

### 4. Role-Based Access Control (RBAC) Matrix (Phase 6 Implementation)
SafeLine 112 enforces server-side role validation via `core/states.check_permission()` across all privileged mutations:
- **`OPERATOR`:** Ingests calls, conducts triage evaluation, corrects speech recognition transcripts. (Cannot dispatch ambulances, cannot override urgency downward, cannot issue hospital pre-arrival alerts).
- **`DISPATCHER`:** Authorizes ambulance dispatches, initiates hospital pre-arrival alerts, overrides queue urgency with justification, triggers/accepts AI handovers.
- **`SUPERVISOR`:** Overrides queues, manages dropped-call escalations, updates hospital capacity profiles, reviews audit logs, authorizes incident closure.
- **`ADMIN`:** Full system administration, hospital profile creation/updates, executes benchmark suites, inspects system telemetry.

```python
# Server-side validation invariant
def check_permission(user_role: UserRole, required_roles: list[UserRole], action_name: str) -> bool:
    if user_role not in required_roles:
        raise PermissionError(f"Permission denied: Role '{user_role.value}' cannot {action_name}.")
```

### 5. Strict Pre-Arrival Data Provenance Separation (Phase 6 Invariant)
To protect patient safety and clinical integrity, all Trauma Pre-Arrival Notifications transmitted to hospital emergency rooms strictly isolate three independent data categories:
1. `caller_reported`: Raw verbal statements and location provenance (origin source tagged as `CALLER_REPORTED`).
2. `ai_extracted`: Algorithmic urgency score, matched token reason codes, and NLP-extracted symptom entities.
3. `human_verified`: Authorizing dispatcher user persona, assigned ambulance unit, verified travel ETA, and clinical ER preparation directives.

### 6. Zero Under-Triage Safety Guarantee (Phase 7 Benchmark Invariant)
- **Target:** **Strictly 0.0% Under-Triage Rate**.
- **Definition:** An under-triage error occurs whenever an incident with life-threatening criteria (cardiac collapse, respiratory failure, unconsciousness, severe hemorrhage) is assigned an urgency score < 4.0.
- **Verification:** Empirically verified across 7 regional Indic language scenarios in `services/evaluation.py` and automated test `tests/test_phase7.py::test_01_system_benchmarks_zero_under_triage`.

---

## 3. Medical & Operational Disclaimers
1. **Advisory Tool:** SafeLine 112 is an assistive triage prototype. It does not provide medical diagnoses, treatment instructions, or legal dispatch warrants.
2. **Clinical Urgency Overrides Commercial Priority:** Commercial status, hospital affiliations, VIP memberships, or payment terms must never influence queue ranking.
3. **Hospital Availability is Advisory:** ER bed availability and trauma bay status are operational advisory indicators, never a contractual guarantee of hospital acceptance. Divert status issues an advisory warning (`DIVERT_WARNING`) but never blocks critical triage.
4. **Sandbox Boundary:** The software does not place real phone calls to emergency numbers (`112`, `108`, `911`, etc.) or interact with actual municipal emergency response networks.


