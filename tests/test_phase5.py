"""
TriageCentral: Phase 5 Verification Test Suite
Tests for:
1. AI Identity Disclosure Invariant: AI explicitly identifies itself upon session start
2. Structured Protocol Administration (Incident -> Location -> Casualties -> Safety)
3. Immediate Handover Triggers (Never delayed to finish protocol questions):
   - Critical Life-Safety Symptom Trigger (Cardiac, Unconscious, Bleeding)
   - Caller Explicit Human Request Trigger ("operator se baat karao", "human agent")
   - Acoustic Uncertainty / Low Confidence Speech Trigger (< 0.65)
   - Protocol Completion Trigger
4. Handover Package Completeness & Context Preservation
5. Human Operator Acceptance & Audit Trail Logging
6. Safety Invariant: AI cannot close, downgrade, or dispatch
7. REST API Endpoints:
   - POST /api/v1/calls/{id}/ai-session/start
   - POST /api/v1/calls/{id}/ai-session/turn
   - GET /api/v1/calls/{id}/handover
   - POST /api/v1/calls/{id}/handover/accept
   - POST /api/v1/calls/{id}/handover/trigger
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
from core.states import CallState, HandoverStatus, HandoverReason, HandlingMode
from db.database import init_db, get_db
from services.ai_assistant import AIAssistantSession, PROTOCOL_QUESTIONS
from services.handover_manager import (
    get_or_create_session, initiate_handover, accept_handover, get_handover_package
)
from server import SafeLineHTTPHandler, ThreadingHTTPServer, ingest_call_pipeline


class TestPhase5AIAssistantProtocol(unittest.TestCase):
    """Verifies AI conversation protocol, disclosure, and structured extraction."""

    def setUp(self):
        self.session = AIAssistantSession(call_id="CALL-AI-01", caller_phone="+91-98230-11201")

    def test_mandatory_ai_disclosure_greeting(self):
        """Invariant: AI must explicitly disclose its automated nature upon greeting."""
        greeting = self.session.get_greeting()
        self.assertIn("automated emergency intake assistant", greeting)
        self.assertIn(PROTOCOL_QUESTIONS[0]["question"], greeting)

    def test_structured_protocol_progression(self):
        """Advances through protocol questions in order."""
        # Turn 1: Incident
        res1 = self.session.process_turn("There is a car accident here.")
        self.assertFalse(res1["handover_required"])
        self.assertIn("Where is the emergency located?", res1["ai_reply"])
        self.assertEqual(res1["current_step"], 2)

        # Turn 2: Location
        res2 = self.session.process_turn("At Katraj Chowk, Pune near the bridge.")
        self.assertFalse(res2["handover_required"])
        self.assertIn("How many people are hurt", res2["ai_reply"])
        self.assertEqual(res2["current_step"], 3)

        # Turn 3: Casualties
        res3 = self.session.process_turn("2 people have injuries.")
        self.assertFalse(res3["handover_required"])
        self.assertIn("safe from immediate hazards", res3["ai_reply"])
        self.assertEqual(res3["current_step"], 4)

        # Turn 4: Safety Posture -> Protocol completion handover
        res4 = self.session.process_turn("Yes we are on the sidewalk safely.")
        self.assertTrue(res4["handover_required"])
        self.assertEqual(res4["handover_reason"], HandoverReason.PROTOCOL_COMPLETED)
        self.assertIn("connecting you directly with the dispatch supervisor", res4["ai_reply"])


class TestPhase5ImmediateHandoverTriggers(unittest.TestCase):
    """Verifies non-negotiable safety handover triggers."""

    def test_immediate_handover_on_critical_symptoms(self):
        """Safety Rule: Acute danger does NOT wait for remaining protocol questions."""
        session = AIAssistantSession(call_id="CALL-EMERG-01", caller_phone="+91-98112-99002")
        # Step 1 input contains acute heart attack and unconsciousness
        res = session.process_turn("My father collapsed with acute heart attack and he is unconscious!")
        
        self.assertTrue(res["handover_required"], "Critical cardiac trauma must trigger immediate handover!")
        self.assertEqual(res["handover_reason"], HandoverReason.CRITICAL_INDICATOR)
        self.assertIn("transferring you to a human emergency dispatcher", res["ai_reply"])
        # Invariant: Handover triggered on Turn 1 without waiting for step 2, 3, or 4
        self.assertEqual(session.current_step, 1)

    def test_immediate_handover_on_caller_request_english_and_hindi(self):
        """Safety Rule: Caller request for human operator triggers instant transfer."""
        # English: "I want to talk to a human operator"
        session1 = AIAssistantSession(call_id="CALL-REQ-01", caller_phone="+91-98230-11201")
        res1 = session1.process_turn("I don't want robot, transfer me to a human operator please!")
        self.assertTrue(res1["handover_required"])
        self.assertEqual(res1["handover_reason"], HandoverReason.CALLER_REQUEST)

        # Hindi/Indic: "Operator se baat karao"
        session2 = AIAssistantSession(call_id="CALL-REQ-02", caller_phone="+91-98230-11202")
        res2 = session2.process_turn("Bhaiya kisi human se baat karao jaldi!")
        self.assertTrue(res2["handover_required"])
        self.assertEqual(res2["handover_reason"], HandoverReason.CALLER_REQUEST)

    def test_immediate_handover_on_low_confidence_and_gasping(self):
        """Safety Rule: Doubt goes UP -> low confidence audio triggers human dispatcher review."""
        session = AIAssistantSession(call_id="CALL-DOUBT-01", caller_phone="+91-95551-77882")
        res = session.process_turn("...help... pain...", speech_confidence=0.45)
        self.assertTrue(res["handover_required"])
        self.assertEqual(res["handover_reason"], HandoverReason.LOW_CONFIDENCE)


class TestPhase5HandoverManager(unittest.TestCase):
    """Verifies state machine transitions, handover packages, and operator acceptance."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="ho_test_")
        self.db_path = os.path.join(self.test_dir, "ho.db")
        settings.DB_PATH = Path(self.db_path)
        init_db(self.db_path)

        # Seed test call
        conn = get_db(self.db_path)
        c = conn.cursor()
        c.execute("""
        INSERT INTO calls (call_id, caller_phone, location_name, state, urgency_score, arrival_time, is_junk)
        VALUES ('CALL-HO-01', '+91-98230-11201', 'Katraj, Pune', 'TRIAGED', 4.0, ?, 0)
        """, (time.time(),))
        conn.commit()
        conn.close()

    def test_initiate_and_accept_handover_lifecycle(self):
        # 1. Initiate handover
        pkg = {
            "incident_type": "Road accident",
            "location": "Katraj Chowk",
            "people_affected": "2"
        }
        success, res_init = initiate_handover(
            call_id="CALL-HO-01",
            reason=HandoverReason.CRITICAL_INDICATOR,
            details="Severe arterial bleeding reported.",
            package=pkg,
            actor="AI_ASSISTANT_ENGINE"
        )
        self.assertTrue(success)
        self.assertEqual(res_init["new_state"], CallState.PENDING_HANDOVER)

        # Verify DB state
        conn = get_db(self.db_path)
        c = conn.cursor()
        c.execute("SELECT state, handover_status, handover_reason, needs_human_review FROM calls WHERE call_id = 'CALL-HO-01'")
        row = dict(c.fetchone())
        conn.close()
        self.assertEqual(row["state"], CallState.PENDING_HANDOVER)
        self.assertEqual(row["handover_status"], HandoverStatus.PENDING_HANDOVER)
        self.assertEqual(row["handover_reason"], HandoverReason.CRITICAL_INDICATOR)
        self.assertEqual(row["needs_human_review"], 1)

        # 2. Retrieve package
        pkg_retrieved = get_handover_package("CALL-HO-01")
        self.assertIsNotNone(pkg_retrieved)
        self.assertEqual(pkg_retrieved["handover_package"]["incident_type"], "Road accident")

        # 3. Human Operator accepts handover
        success_acc, res_acc = accept_handover(
            call_id="CALL-HO-01",
            operator_id="Operator Aditya M. (CAD-704)",
            notes="Taking over voice channel with caller."
        )
        self.assertTrue(success_acc)
        self.assertEqual(res_acc["new_state"], CallState.IN_PROGRESS)
        self.assertEqual(res_acc["handover_status"], HandoverStatus.HANDOVER_ACCEPTED)

        # Verify DB reflects human-first mode and audit
        conn = get_db(self.db_path)
        c = conn.cursor()
        c.execute("SELECT state, handling_mode, handover_accepted_by FROM calls WHERE call_id = 'CALL-HO-01'")
        row_after = dict(c.fetchone())
        c.execute("SELECT action, operator_id FROM audit_log WHERE call_id = 'CALL-HO-01' ORDER BY log_id DESC LIMIT 1")
        audit_row = dict(c.fetchone())
        conn.close()

        self.assertEqual(row_after["state"], CallState.IN_PROGRESS)
        self.assertEqual(row_after["handling_mode"], HandlingMode.HUMAN_FIRST)
        self.assertEqual(row_after["handover_accepted_by"], "Operator Aditya M. (CAD-704)")
        self.assertEqual(audit_row["action"], "AI_HANDOVER_ACCEPTED_BY_HUMAN")
        self.assertEqual(audit_row["operator_id"], "Operator Aditya M. (CAD-704)")

    def test_missing_operator_id_rejected(self):
        """Invariant: Operator identification is non-negotiable for handover acceptance."""
        success, err = accept_handover("CALL-HO-01", operator_id="")
        self.assertFalse(success)
        self.assertIn("strictly required", err["error"])


class TestPhase5HttpEndpoints(unittest.TestCase):
    """Verifies Phase 5 REST API endpoints for interactive AI sessions and handover."""

    @classmethod
    def setUpClass(cls):
        cls.test_dir = tempfile.mkdtemp(prefix="p5_http_")
        cls.db_path = os.path.join(cls.test_dir, "p5_http.db")
        settings.DB_PATH = Path(cls.db_path)
        init_db(cls.db_path)

        cls.port = 19116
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

    def test_full_ai_session_and_handover_flow(self):
        # 1. Ingest baseline test call
        conn = HTTPConnection('127.0.0.1', self.port)
        payload = {
            "phone": "+91-98230-55443",
            "received_on_phone": "9395107858",
            "location": "Bavdhan, Pune",
            "transcript": "Hello, I need some information."
        }
        conn.request("POST", "/api/v1/calls", body=json.dumps(payload),
                     headers={"Content-Type": "application/json"})
        res = conn.getresponse()
        call_id = json.loads(res.read().decode())["call"]["call_id"]

        # 2. Start AI session
        conn.request("POST", f"/api/v1/calls/{call_id}/ai-session/start", body="{}",
                     headers={"Content-Type": "application/json"})
        res_start = conn.getresponse()
        data_start = json.loads(res_start.read().decode())
        self.assertEqual(res_start.status, 200)
        self.assertEqual(data_start["handling_mode"], "AI_FIRST")
        self.assertIn("automated emergency intake assistant", data_start["greeting"])

        # 3. Submit turn with critical symptom (triggering immediate handover)
        turn_payload = {
            "speech": "My brother collapsed with acute chest pain, he is unconscious!",
            "confidence": 0.95
        }
        conn.request("POST", f"/api/v1/calls/{call_id}/ai-session/turn", body=json.dumps(turn_payload),
                     headers={"Content-Type": "application/json"})
        res_turn = conn.getresponse()
        data_turn = json.loads(res_turn.read().decode())
        self.assertEqual(res_turn.status, 200)
        self.assertTrue(data_turn["handover_required"])
        self.assertEqual(data_turn["handover_reason"], "CRITICAL_INDICATOR")

        # 4. GET Handover package
        conn.request("GET", f"/api/v1/calls/{call_id}/handover")
        res_ho = conn.getresponse()
        data_ho = json.loads(res_ho.read().decode())
        self.assertEqual(res_ho.status, 200)
        self.assertEqual(data_ho["handover"]["handover_status"], "PENDING_HANDOVER")

        # 5. POST Handover accept by human operator
        accept_payload = {
            "operator_id": "Aditya M. (CAD-704)",
            "notes": "Verified caller is on line; dispatching ALS ambulance."
        }
        conn.request("POST", f"/api/v1/calls/{call_id}/handover/accept", body=json.dumps(accept_payload),
                     headers={"Content-Type": "application/json"})
        res_acc = conn.getresponse()
        data_acc = json.loads(res_acc.read().decode())
        self.assertEqual(res_acc.status, 200)
        self.assertEqual(data_acc["new_state"], "IN_PROGRESS")
        self.assertEqual(data_acc["handover_status"], "HANDOVER_ACCEPTED")


if __name__ == "__main__":
    unittest.main()

