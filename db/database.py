"""
SafeLine 112: Database & Migration Management
Manages SQLite connections, schema versioning, and initial database setup.
Ensures zero silent data corruption and strict auditability.
"""

import sqlite3
import json
from pathlib import Path
from core.config import settings
from core.logger import get_logger

logger = get_logger("db")

def get_db(db_path: str = None) -> sqlite3.Connection:
    """Returns an active SQLite connection configured with Row factory."""
    target_path = db_path or settings.DB_PATH
    Path(target_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target_path)
    conn.row_factory = sqlite3.Row
    # Enable WAL mode for high concurrency in multi-threaded HTTP server
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn

def apply_migrations(conn: sqlite3.Connection):
    """Executes version-controlled schema migrations idempotently."""
    cursor = conn.cursor()
    
    # 1. Migration tracking table
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS schema_migrations (
        version INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        applied_at TEXT NOT NULL
    )
    """)
    conn.commit()

    # Get applied versions
    cursor.execute("SELECT version FROM schema_migrations")
    applied = {row[0] for row in cursor.fetchall()}

    # Migration 1: Initial Core Schema (Calls, Audit Log)
    if 1 not in applied:
        logger.info("Applying Migration 001: Initial Core Incident & Audit Schema")
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS calls (
            call_id TEXT PRIMARY KEY,
            caller_phone TEXT NOT NULL,
            location_name TEXT NOT NULL,
            location_provenance TEXT DEFAULT 'CALLER_REPORTED',
            lat REAL,
            lon REAL,
            transcript TEXT,
            transcript_original TEXT,
            transcript_corrected TEXT,
            audio_reference TEXT,
            language_detected TEXT,
            is_junk INTEGER DEFAULT 0,
            junk_reason TEXT,
            urgency_score REAL DEFAULT 1.0,
            urgency_level TEXT DEFAULT 'LEVEL 1 — NON-EMERGENCY',
            reason_codes TEXT,
            speech_confidence REAL DEFAULT 1.0,
            needs_human_review INTEGER DEFAULT 0,
            state TEXT NOT NULL DEFAULT 'RECEIVED',
            arrival_time REAL NOT NULL,
            dispatched_time REAL DEFAULT 0.0,
            ambulance_assigned TEXT DEFAULT '',
            operator_notes TEXT DEFAULT '',
            created_at TEXT,
            updated_at TEXT
        )
        """)

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS audit_log (
            log_id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            call_id TEXT NOT NULL,
            from_state TEXT,
            to_state TEXT NOT NULL,
            action TEXT NOT NULL,
            operator_id TEXT NOT NULL DEFAULT 'SYSTEM',
            reason_notes TEXT
        )
        """)
        
        # Indexing for high-frequency queries
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_calls_state ON calls(state);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_calls_arrival ON calls(arrival_time);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_audit_call ON audit_log(call_id);")

        cursor.execute("""
        INSERT INTO schema_migrations (version, name, applied_at)
        VALUES (1, '001_initial_core_schema', datetime('now'))
        """)
        conn.commit()

    # Migration 2: Phase 2 Intake & Telemetry Enhancements
    if 2 not in applied:
        logger.info("Applying Migration 002: Phase 2 Intake Telemetry & Masked Identifiers")
        cursor.execute("PRAGMA table_info(calls);")
        existing_cols = {col[1] for col in cursor.fetchall()}
        if "caller_number_masked" not in existing_cols:
            cursor.execute("ALTER TABLE calls ADD COLUMN caller_number_masked TEXT;")
        if "source" not in existing_cols:
            cursor.execute("ALTER TABLE calls ADD COLUMN source TEXT DEFAULT 'VOICE_SIMULATOR';")
        
        cursor.execute("""
        INSERT INTO schema_migrations (version, name, applied_at)
        VALUES (2, '002_phase2_intake_telemetry', datetime('now'))
        """)
        conn.commit()

    # Migration 3: Phase 3 Transcription, Monitored Inbound Reception Lines & Audio Recordings
    if 3 not in applied:
        logger.info("Applying Migration 003: Monitored Reception Lines, Recordings & Structured Extraction")
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS monitored_lines (
            line_id INTEGER PRIMARY KEY AUTOINCREMENT,
            phone_number TEXT UNIQUE NOT NULL,
            label TEXT NOT NULL,
            is_active INTEGER DEFAULT 1,
            created_at TEXT NOT NULL
        )
        """)

        # Seed default monitored lines including user's line 9359107858
        default_lines = [
            ("9359107858", "User Emergency Reception Line - 9359107858"),
            ("112", "National Emergency Helpline - 112"),
            ("108", "State Medical Ambulance Dispatch Line - 108")
        ]
        for phone, label in default_lines:
            cursor.execute("""
            INSERT OR IGNORE INTO monitored_lines (phone_number, label, is_active, created_at)
            VALUES (?, ?, 1, datetime('now'))
            """, (phone, label))

        cursor.execute("PRAGMA table_info(calls);")
        existing_cols = {col[1] for col in cursor.fetchall()}
        if "received_on_phone" not in existing_cols:
            cursor.execute("ALTER TABLE calls ADD COLUMN received_on_phone TEXT DEFAULT '112';")
        if "recording_filename" not in existing_cols:
            cursor.execute("ALTER TABLE calls ADD COLUMN recording_filename TEXT;")
        if "ruleset_version" not in existing_cols:
            cursor.execute("ALTER TABLE calls ADD COLUMN ruleset_version TEXT DEFAULT 'v3.0.0-phase3';")
        if "structured_extraction" not in existing_cols:
            cursor.execute("ALTER TABLE calls ADD COLUMN structured_extraction TEXT;")

        cursor.execute("CREATE INDEX IF NOT EXISTS idx_calls_received_on ON calls(received_on_phone);")

        cursor.execute("""
        INSERT INTO schema_migrations (version, name, applied_at)
        VALUES (3, '003_phase3_transcription_and_monitored_lines', datetime('now'))
        """)
        conn.commit()

    # Migration 4: Phase 4 Priority Queue, Callback Lifecycle & Telephony Sessions
    if 4 not in applied:
        logger.info("Applying Migration 004: Priority Queue Determinism, Callback Lifecycle & Telephony Bridge")
        cursor.execute("PRAGMA table_info(calls);")
        existing_cols = {col[1] for col in cursor.fetchall()}
        
        if "callback_attempts" not in existing_cols:
            cursor.execute("ALTER TABLE calls ADD COLUMN callback_attempts INTEGER DEFAULT 0;")
        if "callback_max_retries" not in existing_cols:
            cursor.execute("ALTER TABLE calls ADD COLUMN callback_max_retries INTEGER DEFAULT 3;")
        if "callback_last_attempt" not in existing_cols:
            cursor.execute("ALTER TABLE calls ADD COLUMN callback_last_attempt TEXT;")
        if "callback_next_attempt" not in existing_cols:
            cursor.execute("ALTER TABLE calls ADD COLUMN callback_next_attempt TEXT;")
        if "callback_status" not in existing_cols:
            cursor.execute("ALTER TABLE calls ADD COLUMN callback_status TEXT DEFAULT 'NONE';")
        if "telephony_session_id" not in existing_cols:
            cursor.execute("ALTER TABLE calls ADD COLUMN telephony_session_id TEXT;")

        # Ensure both user lines (9395107858 and 9359107858) are registered in monitored_lines
        monitored_seeds = [
            ("9395107858", "User Live Real Phone Line - 9395107858"),
            ("9359107858", "User Emergency Reception Line - 9359107858"),
            ("112", "National Emergency Helpline - 112"),
            ("108", "State Medical Ambulance Dispatch Line - 108")
        ]
        for phone, label in monitored_seeds:
            cursor.execute("""
            INSERT OR IGNORE INTO monitored_lines (phone_number, label, is_active, created_at)
            VALUES (?, ?, 1, datetime('now'))
            """, (phone, label))

        cursor.execute("CREATE INDEX IF NOT EXISTS idx_calls_callback ON calls(callback_status);")

        cursor.execute("""
        INSERT INTO schema_migrations (version, name, applied_at)
        VALUES (4, '004_phase4_queue_and_callback_lifecycle', datetime('now'))
        """)
        conn.commit()

    # Migration 5: Phase 5 Hybrid AI Assistant, Conversation Protocol & Handover
    if 5 not in applied:
        logger.info("Applying Migration 005: Hybrid AI Assistant Protocol, Conversation Turns & Human Handover")
        cursor.execute("PRAGMA table_info(calls);")
        existing_cols = {col[1] for col in cursor.fetchall()}
        
        if "handling_mode" not in existing_cols:
            cursor.execute("ALTER TABLE calls ADD COLUMN handling_mode TEXT DEFAULT 'HUMAN_FIRST';")
        if "handover_status" not in existing_cols:
            cursor.execute("ALTER TABLE calls ADD COLUMN handover_status TEXT DEFAULT 'NONE';")
        if "handover_reason" not in existing_cols:
            cursor.execute("ALTER TABLE calls ADD COLUMN handover_reason TEXT;")
        if "handover_timestamp" not in existing_cols:
            cursor.execute("ALTER TABLE calls ADD COLUMN handover_timestamp TEXT;")
        if "handover_accepted_by" not in existing_cols:
            cursor.execute("ALTER TABLE calls ADD COLUMN handover_accepted_by TEXT;")
        if "handover_package" not in existing_cols:
            cursor.execute("ALTER TABLE calls ADD COLUMN handover_package TEXT;")
        if "dialog_turns" not in existing_cols:
            cursor.execute("ALTER TABLE calls ADD COLUMN dialog_turns TEXT;")

        cursor.execute("CREATE INDEX IF NOT EXISTS idx_calls_handover ON calls(handover_status);")

        cursor.execute("""
        INSERT INTO schema_migrations (version, name, applied_at)
        VALUES (5, '005_phase5_hybrid_ai_and_handover', datetime('now'))
        """)
        conn.commit()

    # Migration 6: Phase 6 Hospital Profiles, Network Capacity, Pre-Arrival Notifications & RBAC
    if 6 not in applied:
        logger.info("Applying Migration 006: Hospital Profiles, Pre-Arrival Coordination & Role-Based Access")
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS hospitals (
            hospital_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            address TEXT NOT NULL,
            lat REAL NOT NULL,
            lon REAL NOT NULL,
            operating_hours TEXT DEFAULT '24/7 Emergency & Trauma',
            emergency_status TEXT DEFAULT 'ACCEPTING',
            departments TEXT NOT NULL,
            total_beds INTEGER DEFAULT 100,
            available_beds INTEGER DEFAULT 15,
            icu_available INTEGER DEFAULT 3,
            ambulance_count INTEGER DEFAULT 5,
            available_ambulances INTEGER DEFAULT 2,
            service_area TEXT DEFAULT 'Pune Urban & Highway Corridor',
            demo_notification_endpoint TEXT DEFAULT 'mock://hosp/pune/er/notify',
            last_updated TEXT DEFAULT (datetime('now')),
            updated_by TEXT DEFAULT 'System Admin'
        );
        """)

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS pre_arrival_notifications (
            notification_id TEXT PRIMARY KEY,
            call_id TEXT NOT NULL,
            hospital_id TEXT NOT NULL,
            patient_summary TEXT NOT NULL,
            urgency_level TEXT NOT NULL,
            eta_minutes INTEGER DEFAULT 8,
            clinical_indicators TEXT,
            data_provenance TEXT NOT NULL,
            dispatched_ambulance_id TEXT,
            sent_at TEXT DEFAULT (datetime('now')),
            sent_by_operator_id TEXT NOT NULL,
            delivery_status TEXT DEFAULT 'DELIVERED',
            acknowledgement_time TEXT,
            ack_notes TEXT,
            FOREIGN KEY (call_id) REFERENCES calls(call_id),
            FOREIGN KEY (hospital_id) REFERENCES hospitals(hospital_id)
        );
        """)

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            role TEXT NOT NULL,
            badge_id TEXT NOT NULL,
            is_active INTEGER DEFAULT 1,
            created_at TEXT DEFAULT (datetime('now'))
        );
        """)

        # Seed initial realistic hospitals
        initial_hospitals = [
            ("HOSP-PUNE-01", "Sassoon General Hospital (Govt Level 1 Trauma Center)", "Station Road, Pune", 18.5283, 73.8741, "24/7 Emergency & Trauma", "ACCEPTING", json.dumps(["Level 1 Trauma Bay", "Resuscitation Unit", "Cardiac Cath Lab", "Emergency Surgery"]), 250, 42, 8, 8, 3, "Pune Central, Pune-Mumbai Expressway corridor", "mock://hosp/pune/er/notify"),
            ("HOSP-PUNE-02", "KEM Hospital Pune (Cardiac & Neuro Emergency)", "489 Rasta Peth, Pune", 18.5204, 73.8688, "24/7 Cardiac & Neuro ER", "ACCEPTING", json.dumps(["Cardiac ICU", "Neuro Emergency", "Stroke Unit", "Trauma Care"]), 180, 24, 5, 6, 2, "Pune East & Solapur Highway", "mock://hosp/pune/kem/notify"),
            ("HOSP-PUNE-03", "Ruby Hall Clinic (Specialized Burns & Critical Care)", "40 Sassoon Road, Pune", 18.5332, 73.8785, "24/7 Burns & Multi-Organ Trauma", "BUSY", json.dumps(["Specialized Burns Unit", "Toxicology ICU", "Organ Trauma"]), 150, 11, 2, 4, 1, "Pune North & Nagar Road", "mock://hosp/pune/ruby/notify"),
            ("HOSP-PUNE-04", "Deenanath Mangeshkar Hospital (Pediatric & Multi-Specialty ER)", "Near Mhatre Bridge, Erandwane, Pune", 18.5034, 73.8315, "24/7 Pediatric & Emergency Ward", "ACCEPTING", json.dumps(["Pediatric Trauma", "NICU/PICU", "Advanced Resuscitation"]), 200, 31, 6, 5, 2, "Pune West, Sinhagad Road & Katraj", "mock://hosp/pune/dmh/notify")
        ]

        for h in initial_hospitals:
            cursor.execute("""
            INSERT OR IGNORE INTO hospitals (
                hospital_id, name, address, lat, lon, operating_hours, emergency_status, departments,
                total_beds, available_beds, icu_available, ambulance_count, available_ambulances,
                service_area, demo_notification_endpoint, last_updated, updated_by
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), 'System Seeder')
            """, h)

        # Seed RBAC users
        initial_users = [
            ("USER-704", "Aditya M.", "ADMIN", "CAD-704"),
            ("USER-705", "Priya S.", "SUPERVISOR", "CAD-705"),
            ("USER-706", "Rahul K.", "DISPATCHER", "CAD-706"),
            ("USER-707", "Sneha V.", "OPERATOR", "CAD-707")
        ]
        for u in initial_users:
            cursor.execute("""
            INSERT OR IGNORE INTO users (user_id, name, role, badge_id, is_active, created_at)
            VALUES (?, ?, ?, ?, 1, datetime('now'))
            """, u)

        cursor.execute("CREATE INDEX IF NOT EXISTS idx_notifications_call ON pre_arrival_notifications(call_id);")

        cursor.execute("""
        INSERT INTO schema_migrations (version, name, applied_at)
        VALUES (6, '006_phase6_hospital_network_and_prearrival', datetime('now'))
        """)
        conn.commit()

    # Safe column additions if existing DB was from earlier draft without provenance columns

    # Safe column additions if existing DB was from earlier draft without provenance columns
    cursor.execute("PRAGMA table_info(calls);")
    cols = [col[1] for col in cursor.fetchall()]
    new_cols = [
        ("location_provenance", "TEXT DEFAULT 'CALLER_REPORTED'"),
        ("caller_number_masked", "TEXT"),
        ("source", "TEXT DEFAULT 'VOICE_SIMULATOR'"),
        ("received_on_phone", "TEXT DEFAULT '112'"),
        ("recording_filename", "TEXT"),
        ("ruleset_version", "TEXT DEFAULT 'v3.0.0-phase3'"),
        ("structured_extraction", "TEXT"),
        ("transcript_original", "TEXT"),
        ("transcript_corrected", "TEXT"),
        ("audio_reference", "TEXT"),
        ("created_at", "TEXT"),
        ("updated_at", "TEXT")
    ]
    for col_name, col_def in new_cols:
        if col_name not in cols:
            cursor.execute(f"ALTER TABLE calls ADD COLUMN {col_name} {col_def}")
            conn.commit()

def init_db(db_path: str = None):
    """Initializes database schema and ensures all migrations are applied."""
    conn = get_db(db_path)
    try:
        apply_migrations(conn)
        logger.info(f"Database successfully initialized at {db_path or settings.DB_PATH}")
    finally:
        conn.close()

def check_db_health(db_path: str = None) -> bool:
    """Verifies database connectivity and queryability."""
    try:
        conn = get_db(db_path)
        cursor = conn.cursor()
        cursor.execute("SELECT 1")
        result = cursor.fetchone()
        conn.close()
        return result is not None and result[0] == 1
    except Exception as e:
        logger.error(f"Database health check failed: {e}")
        return False

def record_audit_event(call_id: str, from_state: str, to_state: str, action: str,
                       operator_id: str = "SYSTEM", notes: str = "", db_path: str = None):
    """Appends an immutable audit event to audit_log table."""
    conn = get_db(db_path)
    try:
        cursor = conn.cursor()
        cursor.execute("""
        INSERT INTO audit_log (timestamp, call_id, from_state, to_state, action, operator_id, reason_notes)
        VALUES (datetime('now'), ?, ?, ?, ?, ?, ?)
        """, (call_id, from_state, to_state, action, operator_id, notes))
        conn.commit()
    finally:
        conn.close()

def transition_call_state(call_id: str, target_state: str, actor: str = "SYSTEM",
                          reason: str = "", db_path: str = None):
    """
    Centrally validates and applies a call state transition.
    Returns (True, None) on success, or (False, error_reason) on validation rejection.
    """
    from core.states import validate_state_transition

    conn = get_db(db_path)
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT state FROM calls WHERE call_id = ?", (call_id,))
        row = cursor.fetchone()
        if not row:
            return False, f"Call '{call_id}' not found in registry."

        current_state = row["state"]
        is_valid, err_msg = validate_state_transition(current_state, target_state, actor=actor, reason=reason)
        if not is_valid:
            logger.warning(f"Rejected state transition for [{call_id}]: {err_msg}")
            return False, err_msg

        cursor.execute("""
        UPDATE calls 
        SET state = ?, updated_at = datetime('now')
        WHERE call_id = ?
        """, (target_state, call_id))
        conn.commit()

        # Audit the successful transition
        record_audit_event(call_id, current_state, target_state, f"STATE_CHANGED_TO_{target_state}",
                           operator_id=actor, notes=reason, db_path=db_path)
        logger.info(f"Transitioned [{call_id}]: {current_state} -> {target_state} by {actor}")
        return True, None
    finally:
        conn.close()


