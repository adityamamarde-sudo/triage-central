# SafeLine 112: Comprehensive Test Plan

## 1. Test Strategy Overview
SafeLine 112 verifies safety, correctness, and determinism across seven layers of triage logic and REST API endpoints. Automated tests validate that the system fails safely, enforces human authority, and never drops emergency calls.

Test execution commands:
```bash
# Run all automated tests via pytest
pytest tests/ -v

# Run with Python standard unittest runner
python -m unittest discover -s tests -p "test_*.py" -v
```

---

## 2. Test Suites by Phase (69/69 Tests Verified Passing)

### Phase 1: Foundation, Health & Configuration (`tests/test_phase1.py` - 6 Tests)
- `test_baseline_urgency_rules`: Verifies keyword-based clinical urgency rule scoring.
- `test_db_health_check`: Confirms DB health probe is responsive.
- `test_db_migration_idempotency`: Confirms that running `init_db()` multiple times does not corrupt or duplicate schema tables.
- `test_settings_defaults`: Validates configuration defaults and environment variable overrides.
- `test_structured_logger`: Checks that log records contain timestamps, log levels, and actor names.
- `test_synthetic_seed_data_integrity`: Validates `sample_data/synthetic_calls.json` structure and idempotent seeding.

### Phase 2: Layer 1 Intake & State Machine (`tests/test_phase2.py` - 10 Tests)
- `test_unique_call_id_generation`: Verifies unique `112-XXXXXXXX` ID generation.
- `test_caller_phone_masking`: Verifies E.164 phone number masking (`+91-98XXX-XXXXX`).
- `test_location_provenance_recording`: Verifies location provenance tags (`CALLER_REPORTED`, etc.).
- `test_valid_state_transitions`: Validates finite state machine traversal across triage lifecycle.
- `test_cannot_transition_from_closed`: Asserts terminal `CLOSED` state immutability.
- `test_human_only_closure_rule`: Ensures only authorized human operators can close calls.
- `test_audit_log_completeness`: Confirms tamper-evident audit log creation for every state mutation.
- `test_api_create_call_with_provenance`: Tests REST `POST /api/v1/calls` with location provenance.
- `test_api_reject_invalid_provenance`: Verifies rejection of calls lacking provenance.
- `test_api_state_transition_endpoint`: Tests REST `POST /api/v1/calls/{id}/state`.

### Phase 3: Layers 2–5 Triage & Monitored Lines (`tests/test_phase3.py` - 8 Tests)
- `test_01_layer3_mock_transcription`: Tests Marathi, Hindi, English code-mixed transcription.
- `test_02_layer4_negation_detection`: Tests negation context windows (*"koi accident nahi hua"* -> Level 1).
- `test_03_layer5_confidence_doubt_goes_up`: Fragmented speech escalates urgency to Level 4.0+.
- `test_04_recording_manager_audio_generation`: Tests generation of 16-bit PCM WAV audio files.
- `test_05_monitored_lines_api_endpoints`: Verifies registration and retrieval of monitored reception lines.
- `test_06_inbound_emergency_call_to_line_9359107858`: Ingests and routes call to user line `9359107858`.
- `test_07_recording_audio_streaming`: Validates HTTP audio streaming with Range headers.
- `test_08_operator_transcript_correction_and_audit`: Verifies human transcript corrections and audit logging.

### Phase 4: Dynamic Queue & Callback Lifecycle (`tests/test_phase4.py` - 12 Tests)
- `test_queue_formula_standard`: Tests dynamic ranking $\text{Priority} = \text{Urgency} \times (1 + \alpha \times \text{Wait})$.
- `test_queue_formula_with_review_boost`: Verifies 1.2x boost for human-review flagged calls.
- `test_starvation_prevention`: Proves older calls ascend queue over newer lower-urgency calls.
- `test_wait_time_and_rank_score_caps`: Asserts mathematical bounds $[0.0, 100.0]$.
- `test_deterministic_tie_breaking`: Verifies reproducible queue sorting on equal scores.
- `test_trigger_call_drop`: Simulates abrupt carrier disconnect and transition to `CALL_BACK_PENDING`.
- `test_callback_retry_and_exhaustion`: Tests automated redial lifecycle up to max retries.
- `test_callback_reconnection`: Verifies successful caller reconnection restoration.
- `test_get_queue_endpoint`: Validates REST `GET /api/v1/queue`.
- `test_telephony_carrier_webhook_endpoint`: Tests carrier webhook ingestion (`POST /api/v1/telephony/inbound`).
- `test_real_phone_ingestion_endpoint`: Ingests calls from user phone `9359107858`.
- `test_telephony_status_and_monitored_lines`: Tests telephony carrier status endpoint.

### Phase 5: AI Assistant Protocol & Handover (`tests/test_phase5.py` - 7 Tests)
- `test_mandatory_ai_disclosure_greeting`: Verifies mandatory AI identity disclosure statement.
- `test_structured_protocol_progression`: Tests 4-question intake progression.
- `test_immediate_handover_on_caller_request_english_and_hindi`: Instant human transfer on request.
- `test_immediate_handover_on_critical_symptoms`: Instant transfer on unconscious/chest pain.
- `test_immediate_handover_on_low_confidence_and_gasping`: Low acoustic confidence triggers handover.
- `test_initiate_and_accept_handover_lifecycle`: Verifies structured handover package preservation.
- `test_missing_operator_id_rejected`: Enforces operator identification on takeover.
- `test_full_ai_session_and_handover_flow`: End-to-end REST API verification.

### Phase 6: Hospital Network & Pre-Arrival Coordination (`tests/test_phase6.py` - 8 Tests)
- `test_01_hospital_network_seeding_and_retrieval`: Validates 4 Pune trauma hospitals and availability.
- `test_02_rbac_permissions_matrix`: Tests role permissions for Operator, Dispatcher, Supervisor, Admin.
- `test_03_hospital_capacity_update_by_admin`: Confirms Admin capacity updates succeed.
- `test_04_hospital_capacity_update_rejected_for_unauthorized_role`: Asserts Operator is blocked (HTTP 403).
- `test_05_pre_arrival_notification_data_provenance_separation`: Asserts caller, AI, and human provenance isolation.
- `test_06_pre_arrival_rejected_for_operator_role`: Rejects Operator pre-arrival issuance.
- `test_07_divert_status_advisory_warning`: Verifies divert advisory warning without blocking triage.
- `test_08_list_pre_arrival_notifications`: Tests network-wide pre-arrival alert queries.

### Phase 7: Validation, Security & Deployment (`tests/test_phase7.py` - 10 Tests)
- `test_01_system_benchmarks_zero_under_triage`: Verifies strictly 0.0% under-triage across 7 benchmarks.
- `test_02_system_benchmarks_latency_under_100ms`: Asserts triage execution latency < 100ms.
- `test_03_zero_unresolved_calls_invariant`: Asserts 0 unresolved calls invariant.
- `test_04_word_error_rate_calculation`: Validates Levenshtein Word Error Rate computation.
- `test_05_multilingual_language_wise_performance`: Asserts 100% accuracy across Indic dialects.
- `test_06_failure_injection_low_confidence_asr_doubt_goes_up`: Verifies hesitation/noise escalation.
- `test_07_failure_injection_call_drop_and_redial_lifecycle`: Tests carrier drop resilience.
- `test_08_watchdog_auto_quarantine_resilience`: Verifies watchdog isolation of corrupted calls.
- `test_09_security_caller_id_masking`: Verifies E.164 phone masking in API outputs.
- `test_10_security_audit_immutability_and_completeness`: Verifies append-only audit trail integrity.

### Live Server Integration (`tests/test_server_live.py` - 8 Tests)
- Validates live `/health`, `/api/v1/health`, `/api/v1/calls`, `/api/v1/callers/{phone}`, and CORS handling.


---

## 3. Synthetic Benchmark Cases

| Scenario ID | Test Condition | Expected Urgency | Expected Action |
|---|---|---|---|
| `SYN-001` | Multi-victim highway collision (Marathi + Hindi) | Level 5 Critical | Immediate ALS ambulance candidate |
| `SYN-002` | Acute cardiac collapse (English) | Level 5 Critical | Immediate ALS ambulance candidate |
| `SYN-003` | Motorbike fracture / bleeding | Level 4 Urgent | Priority BLS ambulance candidate |
| `SYN-004` | Repeat prank balance inquiry | Level 1 Non-emergency | Held in review hopper; not deleted |
| `SYN-005` | Faint whisper / fragmented speech | Flagged Level 3.5+ | Human review required (Doubt goes up) |
| `SYN-006` | LPG cylinder blast & fire | Level 5 Critical | Fire & trauma dispatch notification |
| `SYN-007` | 5s continuous silence on line | Level 1 Held | Review hopper; operator callback |
| `SYN-008` | Negated symptom query ("no accident") | Level 1 Non-emergency | Context check prevent false positive |

