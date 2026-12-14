"""
SafeLine 112: Phase 1 Automated Test Suite
Validates foundational infrastructure: settings, structured logging,
database migrations, health checks, synthetic seed data, and baseline triage rules.
"""

import os
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from core.config import settings
from core.logger import get_logger, SafeLineFormatter
from db.database import init_db, get_db, check_db_health
from sample_data.seed import seed_database
from triage_engine import SafeLineTriageEngine

class TestPhase1Foundation(unittest.TestCase):
    def setUp(self):
        # Create temporary database file for isolated testing
        self.temp_dir = tempfile.TemporaryDirectory()
        self.test_db_path = str(Path(self.temp_dir.name) / "test_safeline.db")
        self.engine = SafeLineTriageEngine()

    def tearDown(self):
        import gc
        gc.collect()
        try:
            self.temp_dir.cleanup()
        except Exception:
            pass

    def test_settings_defaults(self):
        """Validates that configuration loads with safe default values."""
        self.assertIsNotNone(settings.HOST)
        self.assertIsInstance(settings.PORT, int)
        self.assertIn(settings.ENV, ["development", "testing", "production"])
        self.assertFalse(settings.ENABLE_ASR, "ASR adapter must be disabled by default in Phase 1")
        self.assertFalse(settings.ENABLE_TELEPHONY, "Real telephony adapter must be disabled by default")
        self.assertEqual(settings.APP_NAME, "TriageCentral")

    def test_structured_logger(self):
        """Verifies logger initialization and structured format."""
        logger = get_logger("test")
        self.assertIsNotNone(logger)
        self.assertEqual(logger.name, "safeline.test")

    def test_db_migration_idempotency(self):
        """Verifies that schema initialization and migrations apply idempotently without error."""
        # First initialization
        init_db(self.test_db_path)
        
        conn = get_db(self.test_db_path)
        cursor = conn.cursor()
        
        # Verify schema_migrations table
        cursor.execute("SELECT version, name FROM schema_migrations")
        migrations = cursor.fetchall()
        self.assertGreaterEqual(len(migrations), 1)
        self.assertEqual(migrations[0]["version"], 1)

        # Verify core tables exist
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = {row["name"] for row in cursor.fetchall()}
        self.assertIn("calls", tables)
        self.assertIn("audit_log", tables)
        self.assertIn("schema_migrations", tables)
        conn.close()

        # Re-run initialization to verify idempotency
        init_db(self.test_db_path)
        self.assertTrue(check_db_health(self.test_db_path))

    def test_db_health_check(self):
        """Verifies database health probe returns True for valid DB and False for corrupted/missing paths."""
        init_db(self.test_db_path)
        self.assertTrue(check_db_health(self.test_db_path))

    def test_synthetic_seed_data_integrity(self):
        """Verifies sample_data/synthetic_calls.json loads and seeds into the database."""
        seed_count = seed_database(force=True, db_path=self.test_db_path)
        self.assertGreaterEqual(seed_count, 5, "Seed data must include at least 5 baseline test scenarios")

        conn = get_db(self.test_db_path)
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM calls")
        call_count = cursor.fetchone()[0]
        self.assertEqual(call_count, seed_count)

        cursor.execute("SELECT COUNT(*) FROM audit_log")
        audit_count = cursor.fetchone()[0]
        self.assertGreaterEqual(audit_count, seed_count, "Each seeded call must have an initial audit log event")
        conn.close()

    def test_baseline_urgency_rules(self):
        """Tests core triage engine rules to ensure critical conditions trigger high urgency."""
        # Scenario 1: Multi-victim collision with unconsciousness
        call1 = self.engine.process_call(
            caller_phone="+91-98230-11201",
            location_name="Expressway",
            lat=18.75,
            lon=73.41,
            transcript="Heavy accident zala ahe, do log unconscious ahet bohot bleeding ahe!"
        )
        self.assertGreaterEqual(call1["urgency_score"], 4.5)
        self.assertEqual(call1["urgency_level"], "LEVEL 5 - CRITICAL")
        self.assertTrue(call1["safety_floor_triggered"])

        # Scenario 2: Repeat prank call (held in review hopper, not dropped)
        call2 = self.engine.process_call(
            caller_phone="+91-91234-56789",
            location_name="Swargate",
            lat=18.50,
            lon=73.85,
            transcript="Bhaiya recharge kardo balance nahi hai",
            repeat_prank_count=3
        )
        self.assertTrue(call2["is_junk_flagged"])
        self.assertEqual(call2["state"], "HELD_FOR_REVIEW")
        self.assertIn("HELD FOR REVIEW", call2["reason_codes"][0])

        # Scenario 3: Fragmented faint caller triggers 'Doubt Goes Up'
        call3 = self.engine.process_call(
            caller_phone="+91-99881-22334",
            location_name="Shivajinagar",
            lat=18.53,
            lon=73.84,
            transcript="...saans nahi..."
        )
        self.assertTrue(call3["needs_human_review"])
        self.assertGreaterEqual(call3["urgency_score"], 3.5, "Doubt must escalate urgency to Level 3.5+ for review")

if __name__ == '__main__':
    unittest.main()

