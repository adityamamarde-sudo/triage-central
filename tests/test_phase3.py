"""
TriageCentral: Phase 3 Verification Test Suite
Tests for:
1. Indic Multilingual Speech Normalization (Layer 3)
2. Explainable Negation Detection in Urgency Scoring (Layer 4)
3. Confidence Guardrail & Ambiguity Handling (Layer 5)
4. Audio Recording Persistence & Playback Delivery
5. Inbound Monitored Lines Management (including user line 9359107858)
6. Receiving, Recording & Triaging Calls on Line 9359107858
7. Operator Transcript Correction & Audit Trail Preservation
"""

import os
import json
import time
import shutil
import tempfile
import unittest
from pathlib import Path
from http.client import HTTPConnection
from threading import Thread

from core.config import settings
from db.database import init_db, get_db
from triage_engine import SafeLineTriageEngine
from services.transcription import MockTranscriptionProvider
from services.recording_manager import save_call_recording, get_recording_path
from server import SafeLineHTTPHandler, ThreadingHTTPServer, ingest_call_pipeline

class TestPhase3TriageAndMonitoredLines(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.test_dir = tempfile.mkdtemp(prefix="triagecentral_phase3_test_")
        cls.test_db_path = os.path.join(cls.test_dir, "test_p3.db")
        settings.DB_PATH = Path(cls.test_db_path)
        init_db(cls.test_db_path)

        # Seed monitored lines
        conn = get_db(cls.test_db_path)
        c = conn.cursor()
        c.execute("INSERT OR IGNORE INTO monitored_lines (phone_number, label, is_active, created_at) VALUES ('9359107858', 'User Line 9359107858', 1, datetime('now'))")
        c.execute("INSERT OR IGNORE INTO monitored_lines (phone_number, label, is_active, created_at) VALUES ('112', 'National Emergency 112', 1, datetime('now'))")
        conn.commit()
        conn.close()

        # Start isolated server
        cls.port = 19114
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
        try:
            shutil.rmtree(cls.test_dir, ignore_errors=True)
        except Exception:
            pass

    def test_01_layer3_mock_transcription(self):
        """Validates Layer 3 multilingual transcription provider normalizes text and calculates confidence."""
        provider = MockTranscriptionProvider(simulated_noise_level=0.1)
        res = provider.transcribe("sim://audio/sample.wav", raw_text_fallback="Bohot heavy accident zala ahe, do log behosh ahet")
        self.assertGreater(len(res.transcript), 5)
        self.assertGreaterEqual(res.word_count, 8)
        self.assertGreaterEqual(res.speech_confidence, 0.70)
        self.assertIn("Marathi", res.language_detected)

    def test_02_layer4_negation_detection(self):
        """Validates Layer 4 explainable negation detection: 'koi accident nahi hua' does NOT trigger Level 4/5."""
        engine = SafeLineTriageEngine()
        
        # Scenario 1: Negated symptom
        negated_text = "Hello control room, rasta band hai kya? Koi accident nahi hua hai, sab theek hai."
        res_neg = engine.layer4_urgency_scorer(negated_text)
        
        self.assertLess(res_neg["urgency_score"], 3.0, "Negated accident must not yield high emergency score")
        self.assertFalse(res_neg["safety_floor_triggered"], "Safety floor must not trigger on negated keywords")
        self.assertTrue(any("NEGATED" in tag for tag in res_neg["reason_codes"]), "Reason codes must display negated tag")
        self.assertIn("accident", res_neg["structured_extraction"]["negated_indicators"])

        # Scenario 2: Unnegated critical symptoms
        severe_text = "Bohot heavy accident zala ahe, driver behosh ahe and bohot bleeding hot ahe!"
        res_sev = engine.layer4_urgency_scorer(severe_text)
        self.assertGreaterEqual(res_sev["urgency_score"], 4.5, "Severe unnegated accident must reach Level 5")
        self.assertIn("accident", res_sev["structured_extraction"]["reported_indicators"])
        self.assertIn("behosh", res_sev["structured_extraction"]["reported_indicators"])

    def test_03_layer5_confidence_doubt_goes_up(self):
        """Validates Layer 5 Invariant: Ambiguity and doubt escalates urgency score to >= 3.5 (never down)."""
        engine = SafeLineTriageEngine()
        
        # Short transcript (< 3 words)
        short_asr = {
            "normalized_transcript": "help please",
            "transcript_original": "help please",
            "word_count": 2,
            "speech_confidence": 0.85,
            "language_detected": "English",
            "asr_provider": "MockIndicASR"
        }
        urgency_result = {
            "urgency_score": 1.0,
            "urgency_level": "LEVEL 1 — NON-EMERGENCY",
            "reason_codes": ["[BASELINE]"]
        }
        
        conf = engine.layer5_confidence_check(short_asr, urgency_result)
        self.assertTrue(conf["needs_human_review"])
        self.assertGreaterEqual(urgency_result["urgency_score"], 3.5, "Doubt must raise score to safety review floor >= 3.5")
        self.assertTrue(any("DOUBT_GOES_UP" in r for r in urgency_result["reason_codes"]))

    def test_04_recording_manager_audio_generation(self):
        """Validates recording manager generates a valid standard 16-bit PCM WAV file."""
        call_id = "TEST-REC-001"
        meta = save_call_recording(call_id, duration_seconds=1.5)
        self.assertTrue(os.path.exists(meta["filepath"]))
        self.assertGreater(meta["file_size_bytes"], 1000)
        self.assertTrue(meta["filename"].endswith(".wav"))

        path = get_recording_path(meta["filename"])
        self.assertIsNotNone(path)
        self.assertTrue(path.exists())

    def test_05_monitored_lines_api_endpoints(self):
        """Validates GET and POST /api/v1/lines endpoints."""
        conn = HTTPConnection("127.0.0.1", self.port)
        
        # 1. GET /api/v1/lines
        conn.request("GET", "/api/v1/lines")
        res = conn.getresponse()
        self.assertEqual(res.status, 200)
        data = json.loads(res.read().decode('utf-8'))
        self.assertIn("monitored_lines", data)
        phones = [line["phone_number"] for line in data["monitored_lines"]]
        self.assertIn("9359107858", phones)

        # 2. POST /api/v1/lines (register new line)
        post_body = json.dumps({"phone_number": "9876543210", "label": "District Control Line"})
        conn.request("POST", "/api/v1/lines", post_body, {"Content-Type": "application/json"})
        res_post = conn.getresponse()
        self.assertEqual(res_post.status, 201)
        post_data = json.loads(res_post.read().decode('utf-8'))
        self.assertEqual(post_data["line"]["phone_number"], "9876543210")
        conn.close()

    def test_06_inbound_emergency_call_to_line_9359107858(self):
        """
        Validates User Feature:
        Incoming call received on 9359107858 is recorded, triaged, stored, and queryable.
        """
        conn = HTTPConnection("127.0.0.1", self.port)
        
        payload = json.dumps({
            "caller_phone": "+91-91234-56789",
            "location": "Swargate Bus Stand, Pune",
            "transcript": "Heavy cardiac attack zala ahe, patient unconscious ahe and saans nahi le pa raha!",
            "location_provenance": "CELL_TOWER_TRIANGULATION"
        })
        
        conn.request("POST", "/api/v1/lines/9359107858/simulate-call", payload, {"Content-Type": "application/json"})
        res = conn.getresponse()
        self.assertEqual(res.status, 201)
        data = json.loads(res.read().decode('utf-8'))
        
        call = data["call"]
        call_id = call["call_id"]
        self.assertEqual(call["received_on_phone"], "9359107858")
        self.assertGreaterEqual(call["urgency_score"], 4.5, "Cardiac + Unconscious must be Level 5")
        self.assertTrue(call["recording_filename"].endswith(".wav"))
        self.assertTrue(call["audio_reference"].startswith("/recordings/"))

        # Query calls specifically received on 9359107858
        conn.request("GET", "/api/v1/lines/9359107858/calls")
        res_line = conn.getresponse()
        self.assertEqual(res_line.status, 200)
        line_data = json.loads(res_line.read().decode('utf-8'))
        self.assertGreaterEqual(line_data["total_calls"], 1)
        found = [c for c in line_data["calls"] if c["call_id"] == call_id]
        self.assertTrue(len(found) == 1)
        self.assertEqual(found[0]["received_on_phone"], "9359107858")
        conn.close()

    def test_07_recording_audio_streaming(self):
        """Validates streaming the generated WAV file via /recordings/{filename}."""
        call_id = "STREAM-TEST-001"
        rec = save_call_recording(call_id, duration_seconds=1.0)
        filename = rec["filename"]

        conn = HTTPConnection("127.0.0.1", self.port)
        conn.request("GET", f"/recordings/{filename}")
        res = conn.getresponse()
        self.assertEqual(res.status, 200)
        self.assertEqual(res.getheader("Content-Type"), "audio/wav")
        audio_bytes = res.read()
        self.assertGreater(len(audio_bytes), 500)
        self.assertEqual(audio_bytes[:4], b"RIFF")
        conn.close()

    def test_08_operator_transcript_correction_and_audit(self):
        """
        Validates operator transcript correction:
        Preserves original transcript, recalculates urgency score, and logs immutable audit trail.
        """
        # Ingest a call with ambiguous text
        call = ingest_call_pipeline(
            phone="+91-99881-22334",
            location="Deccan Gymkhana, Pune",
            lat=18.5167,
            lon=73.8415,
            transcript="Rasta band ahe, koi accident nahi",
            received_on_phone="9359107858"
        )
        call_id = call["call_id"]
        original_score = call["urgency_score"]
        self.assertLess(original_score, 3.0)

        conn = HTTPConnection("127.0.0.1", self.port)
        
        # Operator listens to audio and realizes caller said: "Accident zala ahe, bohot bleeding ho rahi hai!"
        correction_payload = json.dumps({
            "transcript": "Bohot heavy accident zala ahe, bohot bleeding ho rahi hai!",
            "operator_id": "Operator Neha P.",
            "notes": "Phonetic correction after reviewing recording audio stream"
        })
        conn.request("POST", f"/api/v1/calls/{call_id}/transcript", correction_payload, {"Content-Type": "application/json"})
        res = conn.getresponse()
        self.assertEqual(res.status, 200)
        corr_data = json.loads(res.read().decode('utf-8'))
        
        self.assertEqual(corr_data["call_id"], call_id)
        self.assertEqual(corr_data["transcript_original"], "Rasta band ahe, koi accident nahi")
        self.assertEqual(corr_data["transcript_corrected"], "Bohot heavy accident zala ahe, bohot bleeding ho rahi hai!")
        self.assertGreaterEqual(corr_data["urgency_score"], 4.0, "Urgency must be recalculated based on corrected text")

        # Verify audit log entry exists
        conn.request("GET", "/api/v1/audit")
        res_audit = conn.getresponse()
        audit_data = json.loads(res_audit.read().decode('utf-8'))
        matching_audits = [a for a in audit_data["audit_log"] if a["call_id"] == call_id and a["action"] == "OPERATOR_TRANSCRIPT_CORRECTION"]
        self.assertTrue(len(matching_audits) >= 1)
        self.assertIn("Operator Neha P.", matching_audits[0]["operator_id"])
        conn.close()

if __name__ == '__main__':
    unittest.main()

