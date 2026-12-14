"""
TriageCentral: Phase 4 Verification Test Suite
Tests for:
1. Dynamic Queue Math Formula, Wait Cap (1800s), Score Cap (100.0) & Review Boost (1.2x)
2. Starvation Prevention over Elapsed Wait Time
3. Deterministic Multi-Factor Tie-Breaking Key (-rank, -urgency, arrival, call_id)
4. Partitioning into Active Queue, Hold Hopper, Dispatched & Closed
5. Automated Callback Task Lifecycle & State Transitions:
   - Abrupt Disconnect Detection (trigger_call_drop)
   - Incremental Retry Attempts & Scheduling (1 -> 2 -> 3)
   - Exhausted Retries Escalation to CALLBACK_FAILED with Human Review Flag
   - Successful Reconnection to RECONNECTED_CALLBACK
6. API Endpoints:
   - GET /api/v1/queue
   - GET /api/v1/calls/{id}/events (Chronological Event Audit Timeline)
   - POST /api/v1/calls/{id}/callback
   - GET /api/v1/telephony/status
   - POST /api/v1/telephony/webhook/inbound & /api/v1/telephony/real-call (Targeting 9395107858)
"""

import os
import json
import time
import tempfile
import unittest
from pathlib import Path
from http.client import HTTPConnection
from threading import Thread

from core.config import settings
from db.database import init_db, get_db
from core.queue_manager import calculate_call_metrics, partition_and_rank_calls
from services.callback_manager import trigger_call_drop, record_callback_attempt, get_call_audit_events
from services.telephony_bridge import normalize_inbound_phone, parse_carrier_webhook
from server import SafeLineHTTPHandler, ThreadingHTTPServer, ingest_call_pipeline


class TestPhase4QueueManager(unittest.TestCase):
    """Verifies mathematical correctness of priority queue formula and tie-breaking."""

    def test_queue_formula_standard(self):
        # Urgency 4.0, wait 60s, alpha 0.05, no boost
        # expected = 4.0 * (1 + 0.05 * 60) = 4.0 * (1 + 3.0) = 16.0
        rank, wait = calculate_call_metrics(urgency_score=4.0, arrival_time=time.time() - 60.0, needs_human_review=False)
        self.assertAlmostEqual(rank, 16.0, delta=0.5)
        self.assertAlmostEqual(wait, 60.0, delta=1.0)

    def test_queue_formula_with_review_boost(self):
        # Urgency 3.0, wait 20s, alpha 0.05, review boost 1.2
        # Base = 3.0 * (1 + 0.05 * 20) = 3.0 * 2.0 = 6.0
        # Boosted = 6.0 * 1.2 = 7.2
        rank, _ = calculate_call_metrics(urgency_score=3.0, arrival_time=time.time() - 20.0, needs_human_review=True)
        self.assertAlmostEqual(rank, 7.2, delta=0.3)

    def test_wait_time_and_rank_score_caps(self):
        # Very old call (wait 5000 seconds)
        # Wait time capped at 1800.0, rank capped at 100.0
        rank, wait = calculate_call_metrics(urgency_score=5.0, arrival_time=time.time() - 5000.0, needs_human_review=False)
        self.assertEqual(wait, 1800.0)
        self.assertEqual(rank, 100.0)

    def test_starvation_prevention(self):
        # Old Level 3 call waiting 300 seconds vs Fresh Level 4 call waiting 5 seconds
        # Old: 3.0 * (1 + 0.05 * 300) = 3.0 * 16.0 = 48.0
        # Fresh: 4.0 * (1 + 0.05 * 5) = 4.0 * 1.25 = 5.0
        now = time.time()
        call_old = {
            "call_id": "CALL-OLD",
            "urgency_score": 3.0,
            "arrival_time": now - 300.0,
            "needs_human_review": False,
            "state": "RECEIVED",
            "is_junk": 0
        }
        call_fresh = {
            "call_id": "CALL-FRESH",
            "urgency_score": 4.0,
            "arrival_time": now - 5.0,
            "needs_human_review": False,
            "state": "RECEIVED",
            "is_junk": 0
        }
        res = partition_and_rank_calls([call_fresh, call_old])
        ranked_ids = [c["call_id"] for c in res["active_queue"]]
        # Old waiting call must be prioritized above fresh call to prevent starvation
        self.assertEqual(ranked_ids, ["CALL-OLD", "CALL-FRESH"])

    def test_deterministic_tie_breaking(self):
        now = time.time()
        # Two calls with exact same rank score and urgency, different arrival times
        call_earlier = {
            "call_id": "CALL-EARLY",
            "urgency_score": 4.0,
            "arrival_time": now - 10.0,
            "needs_human_review": False,
            "state": "RECEIVED",
            "is_junk": 0
        }
        call_later = {
            "call_id": "CALL-LATE",
            "urgency_score": 4.0,
            "arrival_time": now - 5.0,
            "needs_human_review": False,
            "state": "RECEIVED",
            "is_junk": 0
        }
        res = partition_and_rank_calls([call_later, call_earlier])
        ranked_ids = [c["call_id"] for c in res["active_queue"]]
        self.assertEqual(ranked_ids[0], "CALL-EARLY")


class TestPhase4CallbackLifecycle(unittest.TestCase):
    """Verifies state machine transitions for dropped call recovery."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="cb_test_")
        self.db_path = os.path.join(self.test_dir, "cb.db")
        settings.DB_PATH = Path(self.db_path)
        init_db(self.db_path)

        # Seed test call
        conn = get_db(self.db_path)
        c = conn.cursor()
        c.execute("""
        INSERT INTO calls (call_id, caller_phone, location_name, state, urgency_score, arrival_time, is_junk)
        VALUES ('CALL-DROP-01', '+91-9395107858', 'Civil Hospital Chowk, Pune', 'RECEIVED', 4.5, ?, 0)
        """, (time.time(),))
        conn.commit()
        conn.close()

    def test_trigger_call_drop(self):
        success, msg = trigger_call_drop("CALL-DROP-01", actor="CARRIER_SIP_MONITOR", reason="Signal dropped")
        self.assertTrue(success)

        conn = get_db(self.db_path)
        c = conn.cursor()
        c.execute("SELECT state, callback_status, callback_attempts FROM calls WHERE call_id = 'CALL-DROP-01'")
        row = c.fetchone()
        conn.close()

        self.assertEqual(row["state"], "CALL_BACK_PENDING")
        self.assertEqual(row["callback_status"], "PENDING")
        self.assertEqual(row["callback_attempts"], 0)

    def test_callback_retry_and_exhaustion(self):
        trigger_call_drop("CALL-DROP-01")

        # Attempt 1 (Busy)
        res1 = record_callback_attempt("CALL-DROP-01", outcome="BUSY")
        self.assertEqual(res1["new_state"], "CALL_BACK_PENDING")
        self.assertEqual(res1["attempts"], 1)
        self.assertEqual(res1["callback_status"], "IN_PROGRESS")

        # Attempt 2 (No Answer)
        res2 = record_callback_attempt("CALL-DROP-01", outcome="NO_ANSWER")
        self.assertEqual(res2["new_state"], "CALL_BACK_PENDING")
        self.assertEqual(res2["attempts"], 2)

        # Attempt 3 (Failed - Reaches max 3)
        res3 = record_callback_attempt("CALL-DROP-01", outcome="FAILED")
        self.assertEqual(res3["new_state"], "CALLBACK_FAILED")
        self.assertEqual(res3["attempts"], 3)
        self.assertEqual(res3["callback_status"], "EXHAUSTED")

        # Verify DB reflects human review escalation
        conn = get_db(self.db_path)
        c = conn.cursor()
        c.execute("SELECT state, needs_human_review, callback_status FROM calls WHERE call_id = 'CALL-DROP-01'")
        row = c.fetchone()
        conn.close()

        self.assertEqual(row["state"], "CALLBACK_FAILED")
        self.assertEqual(row["needs_human_review"], 1)

    def test_callback_reconnection(self):
        trigger_call_drop("CALL-DROP-01")
        res = record_callback_attempt("CALL-DROP-01", outcome="ANSWERED", actor="VOICE_RECONNECT")
        self.assertEqual(res["new_state"], "RECONNECTED_CALLBACK")
        self.assertEqual(res["callback_status"], "RECONNECTED")

        # Verify audit events
        events = get_call_audit_events("CALL-DROP-01")
        self.assertGreaterEqual(len(events), 2)
        actions = [e["action"] for e in events]
        self.assertIn("ABRUPT_CALL_DROP_DETECTED", actions)
        self.assertIn("CALLBACK_RECONNECTED_SUCCESS", actions)


class TestPhase4HttpEndpoints(unittest.TestCase):
    """Verifies Phase 4 API endpoints including real telephony webhook ingestion."""

    @classmethod
    def setUpClass(cls):
        cls.test_dir = tempfile.mkdtemp(prefix="p4_http_")
        cls.db_path = os.path.join(cls.test_dir, "p4_http.db")
        settings.DB_PATH = Path(cls.db_path)
        init_db(cls.db_path)

        cls.port = 19115
        cls.server = ThreadingHTTPServer(('127.0.0.1', cls.port), SafeLineHTTPHandler)
        cls.server_thread = Thread(target=cls.server.serve_forever, daemon=True)
        cls.server_thread.start()
        time.sleep(0.3)

    @classmethod
    def tearDownClass(cls):
        try:
            cls.server.shutdown()
            cls.server.server_close()
        except Exception:
            pass
        time.sleep(0.2)

    def test_get_queue_endpoint(self):
        conn = HTTPConnection('127.0.0.1', self.port)
        conn.request("GET", "/api/v1/queue")
        res = conn.getresponse()
        data = json.loads(res.read().decode())
        self.assertEqual(res.status, 200)
        self.assertIn("active_queue", data)
        self.assertIn("hold_hopper", data)
        self.assertIn("dispatched_list", data)

    def test_telephony_status_and_monitored_lines(self):
        conn = HTTPConnection('127.0.0.1', self.port)
        conn.request("GET", "/api/v1/telephony/status")
        res = conn.getresponse()
        data = json.loads(res.read().decode())
        self.assertEqual(res.status, 200)
        self.assertTrue(data.get("listener_active"))
        lines = [l["phone_number"] for l in data.get("monitored_lines", [])]
        # Verify user numbers are registered
        self.assertIn("9395107858", lines)
        self.assertIn("9359107858", lines)

    def test_real_phone_ingestion_endpoint(self):
        payload = {
            "caller_phone": "+91-98230-77112",
            "received_on_phone": "9395107858",
            "location": "FC Road, Deccan, Pune",
            "transcript": "Severe heart attack, patient is unconscious and not breathing!"
        }
        conn = HTTPConnection('127.0.0.1', self.port)
        conn.request("POST", "/api/v1/telephony/real-call", body=json.dumps(payload),
                     headers={"Content-Type": "application/json"})
        res = conn.getresponse()
        data = json.loads(res.read().decode())
        self.assertEqual(res.status, 201)
        self.assertEqual(data["status"], "success")

        call = data["call"]
        self.assertEqual(call["received_on_phone"], "9395107858")
        self.assertGreaterEqual(call["urgency_score"], 4.5)
        self.assertTrue(call.get("recording_filename"))
        self.assertTrue(data.get("session_id"))

        # Test chronological event audit timeline endpoint
        call_id = call["call_id"]
        conn.request("GET", f"/api/v1/calls/{call_id}/events")
        res_ev = conn.getresponse()
        data_ev = json.loads(res_ev.read().decode())
        self.assertEqual(res_ev.status, 200)
        self.assertEqual(data_ev["call_id"], call_id)
        self.assertGreaterEqual(len(data_ev["events"]), 1)
        actions = [e["action"] for e in data_ev["events"]]
        self.assertIn("REAL_INBOUND_TELEPHONY_INGESTED", actions)

    def test_telephony_carrier_webhook_endpoint(self):
        # Test carrier webhook (e.g. Twilio Voice format)
        payload = {
            "From": "+91-98112-99002",
            "To": "9395107858",
            "SpeechResult": "Major road accident on expressway, ambulance required immediately!",
            "CallSid": "CA1234567890abcdef"
        }
        conn = HTTPConnection('127.0.0.1', self.port)
        conn.request("POST", "/api/v1/telephony/webhook/inbound", body=json.dumps(payload),
                     headers={"Content-Type": "application/json"})
        res = conn.getresponse()
        data = json.loads(res.read().decode())
        self.assertEqual(res.status, 201)
        self.assertEqual(data["call"]["received_on_phone"], "9395107858")
        self.assertEqual(data["session_id"], "CA1234567890abcdef")


if __name__ == "__main__":
    unittest.main()
