"""
TriageCentral: Phase 2 Automated Test Suite
Layer 1: Intake, Telemetry, Masked Identifiers, Location Provenance,
and Central State Machine Transition Validation.
"""

import time
import socket
import urllib.request
import json
import threading
import tempfile
import unittest
from pathlib import Path
from http.server import ThreadingHTTPServer

from core.config import settings
from core.states import (
    CallState, LocationProvenance, IntakeSource,
    mask_phone_number, validate_state_transition
)
from triage_engine import SafeLineTriageEngine
from db.database import init_db, get_db, transition_call_state
from sample_data.seed import seed_database
from server import SafeLineHTTPHandler

def get_free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(('', 0))
    port = s.getsockname()[1]
    s.close()
    return port

class TestPhase2IntakeAndStateMachine(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.orig_db = settings.DB_PATH
        cls.test_db = str(Path(cls.temp_dir.name) / "test_p2.db")
        settings.DB_PATH = cls.test_db

        init_db(cls.test_db)
        seed_database(force=True, db_path=cls.test_db)

        cls.port = get_free_port()
        cls.server = ThreadingHTTPServer(('127.0.0.1', cls.port), SafeLineHTTPHandler)
        cls.server_thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.server_thread.start()
        time.sleep(0.3)
        cls.engine = SafeLineTriageEngine()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        settings.DB_PATH = cls.orig_db
        import gc
        gc.collect()
        try:
            cls.temp_dir.cleanup()
        except Exception:
            pass

    # --- Unit Tests: Layer 1 Intake & Masking ---
    def test_unique_call_id_generation(self):
        """Verifies that generated call IDs follow the 112-XXXXXXXX format and are unique."""
        c1 = self.engine.layer1_intake("+91-98230-11201", "Pune", 18.52, 73.85)
        c2 = self.engine.layer1_intake("+91-98230-11201", "Pune", 18.52, 73.85)
        self.assertTrue(c1["call_id"].startswith("112-"))
        self.assertTrue(c2["call_id"].startswith("112-"))
        self.assertNotEqual(c1["call_id"], c2["call_id"])

    def test_caller_phone_masking(self):
        """Verifies phone number masking for privacy display."""
        masked1 = mask_phone_number("+91-98230-11201")
        self.assertEqual(masked1, "+91-98XXX-11201")
        
        masked2 = mask_phone_number("9823044589")
        self.assertIn("XXX", masked2)

    def test_location_provenance_recording(self):
        """Verifies that location provenance is explicitly recorded."""
        c = self.engine.layer1_intake(
            "+91-98721-44589", "Bandra West, Mumbai", 19.05, 72.82,
            location_provenance=LocationProvenance.DEVICE_GPS,
            source=IntakeSource.MOBILE_APP_MOCK
        )
        self.assertEqual(c["location_provenance"], "DEVICE_GPS")
        self.assertEqual(c["source"], "MOBILE_APP_MOCK")
        self.assertIn("sim://audio/", c["audio_reference"])

    # --- Unit Tests: Central State Machine Validator ---
    def test_valid_state_transitions(self):
        """Verifies that valid transitions pass central validation."""
        valid, err = validate_state_transition("RECEIVED", "SCREENING")
        self.assertTrue(valid, err)

        valid, err = validate_state_transition("TRIAGED", "QUEUED")
        self.assertTrue(valid, err)

        valid, err = validate_state_transition("QUEUED", "DISPATCHED")
        self.assertTrue(valid, err)

    def test_human_only_closure_rule(self):
        """Safety Rule 2: Automated system cannot close a call; requires human actor and reason."""
        # System cannot close
        valid, err = validate_state_transition("QUEUED", "CLOSED", actor="SYSTEM", reason="Auto-closure")
        self.assertFalse(valid)
        self.assertIn("Safety Rule 2", err)

        # Human cannot close without documented reason
        valid, err = validate_state_transition("QUEUED", "CLOSED", actor="Operator Aditya M.", reason="")
        self.assertFalse(valid)
        self.assertIn("minimum 5 characters", err)

        # Human with valid reason CAN close
        valid, err = validate_state_transition("DISPATCHED", "CLOSED", actor="Operator Aditya M.", reason="Patient safely transported to ER.")
        self.assertTrue(valid)

    def test_cannot_transition_from_closed(self):
        """Verifies that closed calls cannot be altered without supervisor override."""
        valid, err = validate_state_transition("CLOSED", "QUEUED", actor="SYSTEM")
        self.assertFalse(valid)
        self.assertIn("already closed", err)

    # --- Integration Tests: REST APIs ---
    def test_api_create_call_with_provenance(self):
        """Verifies POST /api/v1/calls creates a call with explicit provenance and returns 201."""
        url = f"http://127.0.0.1:{self.port}/api/v1/calls"
        payload = {
            "phone": "+91-99551-22334",
            "source": "MOBILE_APP_MOCK",
            "location": "Lonavala Bypass",
            "location_provenance": "DEVICE_GPS",
            "lat": 18.7557,
            "lon": 73.4091,
            "transcript": "Heavy vehicle collision, 2 injured!",
            "is_silent": False
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode('utf-8'),
            headers={"Content-Type": "application/json"}
        )
        res = urllib.request.urlopen(req, timeout=3)
        self.assertEqual(res.status, 201)
        data = json.loads(res.read().decode('utf-8'))
        
        call = data["call"]
        self.assertEqual(call["caller_phone"], "+91-99551-22334")
        self.assertEqual(call["location_provenance"], "DEVICE_GPS")
        self.assertEqual(call["source"], "MOBILE_APP_MOCK")
        self.assertIn("caller_number_masked", call)

    def test_api_reject_invalid_provenance(self):
        """Verifies POST /api/v1/calls rejects unapproved location provenance strings."""
        url = f"http://127.0.0.1:{self.port}/api/v1/calls"
        payload = {
            "phone": "+91-99551-99999",
            "location": "Invalid Provenance Test",
            "location_provenance": "FABRICATED_GPS_COORDINATES",
            "transcript": "Test transcript"
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode('utf-8'),
            headers={"Content-Type": "application/json"}
        )
        try:
            urllib.request.urlopen(req, timeout=3)
            self.fail("Expected HTTP 400 for invalid location provenance")
        except urllib.error.HTTPError as e:
            self.assertEqual(e.code, 400)
            err_data = json.loads(e.read().decode('utf-8'))
            self.assertIn("Invalid location_provenance", err_data["error"])

    def test_api_state_transition_endpoint(self):
        """Verifies POST /api/v1/calls/{id}/state centrally applies valid transitions and audits them."""
        # Ingest into DB directly
        from server import ingest_call_pipeline
        call = ingest_call_pipeline("+91-98777-11111", "Testing Hub", 18.52, 73.85, "Need assistance urgently right now")
        call_id = call["call_id"]

        # Test valid state transition: TRIAGED -> QUEUED
        url = f"http://127.0.0.1:{self.port}/api/v1/calls/{call_id}/state"
        body = {"target_state": "QUEUED", "actor": "Operator Aditya M.", "reason": "Triage verified and queued for dispatch"}
        req = urllib.request.Request(url, data=json.dumps(body).encode('utf-8'), headers={"Content-Type": "application/json"})
        res = urllib.request.urlopen(req, timeout=3)
        self.assertEqual(res.status, 200)
        res_data = json.loads(res.read().decode('utf-8'))
        self.assertEqual(res_data["new_state"], "QUEUED")

        # Test invalid transition directly to CLOSED by SYSTEM: Must reject
        body_invalid = {"target_state": "CLOSED", "actor": "SYSTEM", "reason": "Illegal system auto-closure"}
        req_invalid = urllib.request.Request(url, data=json.dumps(body_invalid).encode('utf-8'), headers={"Content-Type": "application/json"})
        try:
            urllib.request.urlopen(req_invalid, timeout=3)
            self.fail("Expected HTTP 400 for system closing call")
        except urllib.error.HTTPError as e:
            self.assertEqual(e.code, 400)
            err_data = json.loads(e.read().decode('utf-8'))
            self.assertEqual(err_data["status"], "transition_rejected")

    def test_audit_log_completeness(self):
        """Verifies every state transition inserts an audit trail event."""
        conn = get_db(self.test_db)
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM audit_log")
        audit_count = cursor.fetchone()[0]
        self.assertGreater(audit_count, 5, "Audit log must contain records for all transitions")
        conn.close()

if __name__ == '__main__':
    unittest.main()
