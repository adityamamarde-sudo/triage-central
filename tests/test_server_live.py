"""
TriageCentral: Integration Test for Live Server Endpoints
Verifies that the HTTP server responds correctly to GET /health, GET /api/v1/calls,
caller emergency tracking endpoints (/api/v1/callers/{phone}), and CORS on an isolated DB.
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
from server import SafeLineHTTPHandler
from db.database import init_db
from sample_data.seed import seed_database

def get_free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(('', 0))
    port = s.getsockname()[1]
    s.close()
    return port

class TestLiveServerEndpoints(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Use isolated temporary database for test determinism
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.orig_db_path = settings.DB_PATH
        settings.DB_PATH = str(Path(cls.temp_dir.name) / "test_live.db")
        
        init_db()
        seed_database(force=True)
        
        cls.port = get_free_port()
        cls.server = ThreadingHTTPServer(('127.0.0.1', cls.port), SafeLineHTTPHandler)
        cls.server_thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.server_thread.start()
        time.sleep(0.3)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        settings.DB_PATH = cls.orig_db_path
        cls.temp_dir.cleanup()

    def test_health_endpoint(self):
        url = f"http://127.0.0.1:{self.port}/health"
        req = urllib.request.urlopen(url, timeout=3)
        self.assertEqual(req.status, 200)
        data = json.loads(req.read().decode('utf-8'))
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["app"], "TriageCentral")
        self.assertEqual(data["db_status"], "healthy")

    def test_api_v1_health_endpoint(self):
        url = f"http://127.0.0.1:{self.port}/api/v1/health"
        req = urllib.request.urlopen(url, timeout=3)
        self.assertEqual(req.status, 200)
        data = json.loads(req.read().decode('utf-8'))
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["app"], "TriageCentral")
        self.assertIn("uptime_seconds", data)

    def test_api_v1_calls_endpoint(self):
        url = f"http://127.0.0.1:{self.port}/api/v1/calls"
        req = urllib.request.urlopen(url, timeout=3)
        self.assertEqual(req.status, 200)
        data = json.loads(req.read().decode('utf-8'))
        self.assertIn("active_queue", data)
        self.assertIn("hold_hopper", data)
        self.assertGreaterEqual(data["total_count"], 1)

    def test_track_caller_existing(self):
        """Verifies caller emergency history tracker for a known number (e.g. 98230)."""
        url = f"http://127.0.0.1:{self.port}/api/v1/callers/98230"
        req = urllib.request.urlopen(url, timeout=3)
        self.assertEqual(req.status, 200)
        data = json.loads(req.read().decode('utf-8'))
        self.assertTrue(data["found"])
        self.assertEqual(data["status"], "success")
        self.assertGreaterEqual(data["total_calls"], 1)
        self.assertIn("history", data)
        self.assertIn("max_urgency_score", data)
        self.assertGreaterEqual(data["max_urgency_score"], 4.5)
        self.assertEqual(data["history"][0]["urgency_level"], "LEVEL 5 - CRITICAL")

    def test_track_caller_nonexistent(self):
        """Verifies caller tracking returns clean zero-state for an unknown number."""
        url = f"http://127.0.0.1:{self.port}/api/v1/callers/0000000000"
        req = urllib.request.urlopen(url, timeout=3)
        self.assertEqual(req.status, 200)
        data = json.loads(req.read().decode('utf-8'))
        self.assertFalse(data["found"])
        self.assertEqual(data["total_calls"], 0)
        self.assertEqual(len(data["history"]), 0)

    def test_filter_calls_by_phone(self):
        """Verifies querying /api/v1/calls with ?phone= filter returns only matching numbers."""
        url = f"http://127.0.0.1:{self.port}/api/v1/calls?phone=98230"
        req = urllib.request.urlopen(url, timeout=3)
        self.assertEqual(req.status, 200)
        data = json.loads(req.read().decode('utf-8'))
        for call in data["active_queue"]:
            self.assertIn("98230", call["caller_phone"])

    def test_cors_options(self):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/v1/calls",
            headers={"Origin": "http://localhost:3000"},
            method="OPTIONS"
        )
        resp = urllib.request.urlopen(req, timeout=3)
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), "*")

if __name__ == '__main__':
    unittest.main()
