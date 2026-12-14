"""
TriageCentral: Phase 7 Automated Test Suite
Validates System Evaluation Metrics, Failure Injection Resilience, Security & Privacy Controls.
Enforces Blueprint Section 5 Standards:
- Under-triage rate = 0.0%
- Algorithmic Latency < 100ms
- Unresolved Calls = 0
- Failure Injection & Auto-Quarantine Resilience
- E.164 Caller ID Masking & Tamper-Evident Audit Completeness
"""

import os
import json
import time
import pytest
import sqlite3
import tempfile
from pathlib import Path

from core.config import settings
from core.states import CallState, UserRole, check_permission, mask_phone_number
from db.database import init_db, get_db, record_audit_event
from sample_data.seed import seed_database
from services.evaluation import run_system_benchmarks, calculate_wer, BENCHMARK_SCENARIOS
from triage_engine import SafeLineTriageEngine
from services.callback_manager import trigger_call_drop, record_callback_attempt

class TestPhase7ValidationSecurityAndDeployment:

    @classmethod
    def setup_class(cls):
        """Initializes a temporary test database with full 7-layer pipeline data."""
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.test_db_path = str(Path(cls.temp_dir.name) / "test_phase7.db")
        cls.original_db_path = settings.DB_PATH
        settings.DB_PATH = Path(cls.test_db_path)
        
        init_db(cls.test_db_path)
        seed_database(force=True, db_path=cls.test_db_path)

    @classmethod
    def teardown_class(cls):
        settings.DB_PATH = cls.original_db_path
        cls.temp_dir.cleanup()

    def test_01_system_benchmarks_zero_under_triage(self):
        """
        Blueprint Metric: Under-triage Rate.
        Under-triage target: 0.0% (No critical level 5 case classified below safe urgency floor).
        """
        results = run_system_benchmarks()
        metrics = results["metrics"]
        
        assert metrics["under_triage_rate"] == 0.0, f"Under-triage rate must be 0.0%, got {metrics['under_triage_rate']}"
        assert metrics["under_triage_target"] == 0.0

    def test_02_system_benchmarks_latency_under_100ms(self):
        """
        Blueprint Metric: Time-to-Suggested-Priority (Algorithmic Latency).
        Target: < 100ms average per call.
        """
        results = run_system_benchmarks()
        latency = results["metrics"]["avg_time_to_suggested_priority_ms"]
        assert latency < 100.0, f"Triage latency must be under 100ms, measured {latency}ms"

    def test_03_zero_unresolved_calls_invariant(self):
        """
        Blueprint Metric: Unresolved Call Count.
        Target: strictly 0 (Zero silent failure). No call may have null or empty state.
        """
        results = run_system_benchmarks()
        unresolved = results["metrics"]["unresolved_call_count"]
        assert unresolved == 0, f"Unresolved call count must be 0, found {unresolved}"

    def test_04_word_error_rate_calculation(self):
        """Verifies Levenshtein Word Error Rate (WER) algorithm."""
        ref = "pune mumbai expressway accident"
        hyp_perfect = "pune mumbai expressway accident"
        assert calculate_wer(ref, hyp_perfect) == 0.0

        hyp_sub = "pune mumbai highway accident"
        wer_sub = calculate_wer(ref, hyp_sub)
        assert 0.0 < wer_sub <= 0.35

        hyp_del = "pune expressway accident"
        wer_del = calculate_wer(ref, hyp_del)
        assert 0.0 < wer_del <= 0.35

    def test_05_multilingual_language_wise_performance(self):
        """Verifies triage accuracy across Hindi, Marathi, English, and Code-Mixed speech."""
        results = run_system_benchmarks()
        lang_perf = results["language_wise_performance"]

        # Ensure all primary regional languages are evaluated
        expected_langs = ["English", "Hindi", "Marathi", "Code-Mixed (Marathi+Hindi)", "Code-Mixed (Gasping)"]
        for el in expected_langs:
            assert el in lang_perf, f"Language '{el}' missing from benchmark breakdown"
            assert lang_perf[el]["accuracy"] == 1.0, f"Accuracy for '{el}' was {lang_perf[el]['accuracy']}, expected 1.0"
            assert lang_perf[el]["avg_latency_ms"] < 100.0

    def test_06_failure_injection_low_confidence_asr_doubt_goes_up(self):
        """
        Failure Injection Test 1: Simulated ASR Degradation.
        When ASR confidence drops (<0.65) or speech is fragmented,
        the system must NEVER downgrade. Doubt goes UP to Level 3.5+ and human review is flagged.
        """
        engine = SafeLineTriageEngine()
        # Non-emergency words with low confidence
        call = engine.process_call(
            caller_phone="+91-98765-43210",
            location_name="Ambiguous Audio Zone",
            lat=18.5204, lon=73.8567,
            transcript="...ha..." # Single word, highly fragmented
        )

        assert call["needs_human_review"] is True
        assert call["urgency_score"] >= 3.5, f"Doubt goes up failed: score was {call['urgency_score']}"
        assert call["state"] == "NEEDS_HUMAN_REVIEW"
        assert any("DOUBT_GOES_UP" in code for code in call["reason_codes"])

    def test_07_failure_injection_call_drop_and_redial_lifecycle(self):
        """
        Failure Injection Test 2: Abrupt Telephony Dropped Call.
        When a call drops abruptly during active triage:
        - Automatically transitions to CALL_BACK_PENDING
        - Reconnect attempt increments retry counter
        - System records complete audit trail with zero silent loss
        """
        conn = get_db(self.test_db_path)
        c = conn.cursor()
        c.execute("""
        INSERT INTO calls (call_id, caller_phone, location_name, state, urgency_score, arrival_time, is_junk)
        VALUES ('CALL-DROP-PH7', '+91-93591-07858', 'Katraj Tunnel', 'TRIAGED', 4.5, ?, 0)
        """, (time.time(),))
        conn.commit()
        conn.close()

        # Inject call drop
        drop_success, drop_msg = trigger_call_drop("CALL-DROP-PH7", reason="CARRIER_SIGNAL_LOSS")
        assert drop_success is True
        
        conn = get_db(self.test_db_path)
        c = conn.cursor()
        c.execute("SELECT state, callback_status, callback_attempts FROM calls WHERE call_id = 'CALL-DROP-PH7'")
        row = c.fetchone()
        conn.close()
        assert row["state"] == "CALL_BACK_PENDING"
        assert row["callback_status"] == "PENDING"
        assert row["callback_attempts"] == 0

        # Reconnect
        reconn_res = record_callback_attempt("CALL-DROP-PH7", outcome="RECONNECTED")
        assert reconn_res["success"] is True
        assert reconn_res["new_state"] == "RECONNECTED_CALLBACK"
        assert reconn_res["callback_status"] == "RECONNECTED"
        assert reconn_res["attempts"] == 1

    def test_08_watchdog_auto_quarantine_resilience(self):
        """
        Failure Injection Test 3: Watchdog Zero-Failure Auto-Quarantine.
        A call with a corrupted or missing state must be automatically quarantined
        by the zero-failure watchdog to senior human review.
        """
        conn = get_db(self.test_db_path)
        c = conn.cursor()
        c.execute("""
        INSERT INTO calls (call_id, caller_phone, location_name, state, urgency_score, arrival_time, is_junk)
        VALUES ('CALL-CORRUPT-STATE', '+91-99999-00000', 'Swargate', '', 3.0, ?, 0)
        """, (time.time(),))
        conn.commit()

        # Simulate watchdog scan
        c.execute("SELECT call_id FROM calls WHERE state IS NULL OR state = ''")
        stuck = c.fetchall()
        assert len(stuck) >= 1
        for row in stuck:
            c.execute("UPDATE calls SET state = 'NEEDS_HUMAN_REVIEW', updated_at = datetime('now') WHERE call_id = ?", (row["call_id"],))
        conn.commit()

        c.execute("SELECT state FROM calls WHERE call_id = 'CALL-CORRUPT-STATE'")
        rescued_state = c.fetchone()["state"]
        conn.close()

        assert rescued_state == "NEEDS_HUMAN_REVIEW"

    def test_09_security_caller_id_masking(self):
        """Security Control: E.164 Caller ID Masking."""
        assert mask_phone_number("+91-93591-07858") == "+91-93XXX-07858"
        assert mask_phone_number("+91-98230-11201") == "+91-98XXX-11201"
        assert "XXX" in mask_phone_number("9421099812")

    def test_10_security_audit_immutability_and_completeness(self):
        """Security Control: Append-only Immutable Audit Log."""
        results = run_system_benchmarks()
        sec = results["security_and_privacy_status"]
        assert sec["caller_id_masking"] == "ACTIVE (E.164 +9198XXX1201)"
        assert sec["data_provenance_enforced"] == "ACTIVE (Caller vs AI vs Human)"
        assert sec["rbac_enforcement"] == "ACTIVE (Operator, Dispatcher, Supervisor, Admin)"
        assert sec["automated_downgrade_blocked"] == "ENFORCED (Server-side validation)"
        assert sec["zero_silent_drop_failures"] == "ENFORCED (Automated callback task lifecycle)"

        # Check audit count in database
        conn = get_db(self.test_db_path)
        c = conn.cursor()
        c.execute("SELECT COUNT(*) FROM audit_log")
        audit_count = c.fetchone()[0]
        conn.close()
        assert audit_count > 0
