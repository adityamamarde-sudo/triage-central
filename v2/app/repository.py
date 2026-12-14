"""Database repository for calls, incidents, patients, ambulances, and audit logs.

Supports Supabase PostgreSQL + PostGIS when DATABASE_URL is configured, and falls
back cleanly to local SQLite with atomic transactions for prototype/test execution.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import csv
import hashlib
import io
import json
import logging
from pathlib import Path
import sqlite3
import threading
from typing import Any
import uuid

from app.auth import DEFAULT_HOSPITAL_ID, hash_password, verify_password
from app.dispatch_service import (
    build_escalation_advice,
    compute_queue_position_score,
    confirmation_rule_for_level,
    estimate_eta_minutes,
    estimate_eta_range,
    haversine_km,
    sort_queue_items,
)
from app.scoring import classify, score_to_level, score_to_medical_level

logger = logging.getLogger("triage_central.db")

DEFAULT_SEED_AMBULANCES = [
    ("AMB-108-ALS-01", "ALS Unit 01 (Shivajinagar)", "ALS", 18.5308, 73.8475),
    ("AMB-108-ALS-02", "ALS Unit 02 (Deccan)", "ALS", 18.5196, 73.8419),
    ("AMB-108-BLS-03", "BLS Unit 03 (Kothrud)", "BLS", 18.5074, 73.8077),
    ("AMB-108-CARD-04", "Cardiac Unit 04 (Hadapsar)", "Cardiac ALS", 18.5089, 73.9259),
    ("AMB-108-ALS-05", "ALS Unit 05 (Dadar Mumbai)", "ALS", 19.0178, 72.8478),
]


class AmbulanceAlreadyAssignedError(Exception):
    """Raised when attempting to dispatch an ambulance that is already assigned."""


class IncidentAlreadyDispatchedError(Exception):
    """Raised when attempting to dispatch an incident that already has an ambulance."""


class NotFoundError(Exception):
    """Raised when a target call, incident, ambulance, or token does not exist."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_phone_digits(phone: str) -> str:
    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    return digits[-10:] if len(digits) >= 10 else digits


def _parse_dt_seconds_since(iso_ts: str) -> float:
    try:
        dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - dt).total_seconds())
    except Exception:
        return 0.0


@dataclass
class SQLiteTriageRepository:
    """Thread-safe SQLite repository with atomic ambulance dispatch locking."""

    db_path: Path

    def __post_init__(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()
        self._seed_ambulances()

    def close(self) -> None:
        """Close the SQLite connection cleanly."""
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.executescript(
                """
                PRAGMA foreign_keys = ON;

                CREATE TABLE IF NOT EXISTS hospitals (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    city TEXT NOT NULL DEFAULT 'Pune',
                    address TEXT NOT NULL DEFAULT '',
                    lat REAL,
                    lon REAL,
                    phone_numbers TEXT NOT NULL DEFAULT '[]',
                    exotel_account_sid TEXT NOT NULL DEFAULT '',
                    exotel_api_key TEXT NOT NULL DEFAULT '',
                    exotel_api_token TEXT NOT NULL DEFAULT '',
                    exotel_subdomain TEXT NOT NULL DEFAULT '',
                    exotel_caller_id TEXT NOT NULL DEFAULT '',
                    exotel_sender_id TEXT NOT NULL DEFAULT '',
                    exotel_flow_id TEXT NOT NULL DEFAULT '',
                    human_agent_numbers TEXT NOT NULL DEFAULT '',
                    phone_mode TEXT NOT NULL DEFAULT 'exotel_number',
                    public_helpline_number TEXT NOT NULL DEFAULT '',
                    exotel_virtual_number TEXT NOT NULL DEFAULT '',
                    sip_pbx_uri TEXT NOT NULL DEFAULT '',
                    fallback_pstn_numbers TEXT NOT NULL DEFAULT '',
                    sarvam_api_key TEXT NOT NULL DEFAULT '',
                    gemini_api_key TEXT NOT NULL DEFAULT '',
                    rules_approved INTEGER NOT NULL DEFAULT 0,
                    rules_approved_by TEXT NOT NULL DEFAULT '',
                    rules_approved_at TEXT,
                    rules_config TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS hospital_users (
                    username TEXT PRIMARY KEY,
                    hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT' REFERENCES hospitals(id) ON DELETE CASCADE,
                    display_name TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'Dispatcher',
                    password_hash TEXT NOT NULL,
                    assigned_ambulance_id TEXT NOT NULL DEFAULT '',
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS hospital_rules_approvals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    hospital_id TEXT NOT NULL REFERENCES hospitals(id) ON DELETE CASCADE,
                    approved_by TEXT NOT NULL,
                    clinical_reviewer TEXT NOT NULL DEFAULT '',
                    followup_interval_seconds INTEGER NOT NULL DEFAULT 600,
                    rules_version TEXT NOT NULL DEFAULT 'v1',
                    notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS hospital_employees (
                    id TEXT PRIMARY KEY,
                    hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT' REFERENCES hospitals(id) ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    phone_number TEXT NOT NULL,
                    role_title TEXT NOT NULL DEFAULT 'Duty Officer',
                    department TEXT NOT NULL DEFAULT 'Emergency',
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS patients (
                    hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT',
                    phone_number TEXT NOT NULL,
                    name TEXT NOT NULL DEFAULT 'Synthetic Caller',
                    priority_flag INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (hospital_id, phone_number)
                );

                CREATE TABLE IF NOT EXISTS calls (
                    id TEXT PRIMARY KEY,
                    hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT',
                    phone_number TEXT NOT NULL DEFAULT '',
                    start_time TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'CONNECTED',
                    original_transcript TEXT NOT NULL DEFAULT '',
                    english_transcript TEXT NOT NULL DEFAULT '',
                    flags TEXT NOT NULL DEFAULT '[]',
                    detected_language TEXT NOT NULL DEFAULT '',
                    output_wav_path TEXT,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS incidents (
                    id TEXT PRIMARY KEY,
                    hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT',
                    call_id TEXT NOT NULL UNIQUE REFERENCES calls(id) ON DELETE CASCADE,
                    symptoms TEXT NOT NULL DEFAULT '[]',
                    score INTEGER NOT NULL DEFAULT 0,
                    reasons TEXT NOT NULL DEFAULT '[]',
                    red_flag_override INTEGER NOT NULL DEFAULT 0,
                    needs_human_review INTEGER NOT NULL DEFAULT 0,
                    location_text TEXT NOT NULL DEFAULT '',
                    landmark TEXT NOT NULL DEFAULT '',
                    lat REAL,
                    lon REAL,
                    location_source TEXT NOT NULL DEFAULT 'unknown',
                    status TEXT NOT NULL DEFAULT 'TRIAGED',
                    waiting_since TEXT NOT NULL,
                    assigned_ambulance_id TEXT,
                    dispatched_at TEXT,
                    human_overridden INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS ambulances (
                    id TEXT PRIMARY KEY,
                    hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT',
                    unit_name TEXT NOT NULL,
                    vehicle_type TEXT NOT NULL DEFAULT 'ALS',
                    registration_number TEXT NOT NULL DEFAULT '',
                    driver_name TEXT NOT NULL DEFAULT '',
                    driver_phone TEXT NOT NULL DEFAULT '',
                    tracking_token TEXT NOT NULL DEFAULT '',
                    lat REAL NOT NULL,
                    lon REAL NOT NULL,
                    availability INTEGER NOT NULL DEFAULT 1,
                    assigned_incident_id TEXT UNIQUE,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS location_share_tokens (
                    token TEXT PRIMARY KEY,
                    hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT',
                    call_id TEXT NOT NULL REFERENCES calls(id) ON DELETE CASCADE,
                    incident_id TEXT NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
                    phone_number TEXT NOT NULL DEFAULT '',
                    sms_status TEXT NOT NULL DEFAULT 'pending',
                    submitted_at TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT',
                    entity_type TEXT NOT NULL,
                    entity_id TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    action TEXT NOT NULL,
                    previous_value TEXT,
                    new_value TEXT,
                    reason TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS followups (
                    id TEXT PRIMARY KEY,
                    hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT',
                    incident_id TEXT NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
                    call_id TEXT NOT NULL REFERENCES calls(id) ON DELETE CASCADE,
                    phone_number TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    ambulance_arrived INTEGER,
                    more_help_needed INTEGER,
                    caller_response TEXT NOT NULL DEFAULT '',
                    dispatcher_alert_created INTEGER NOT NULL DEFAULT 0,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    scheduled_at TEXT NOT NULL,
                    attempted_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS tracking_tokens (
                    token TEXT PRIMARY KEY,
                    hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT',
                    incident_id TEXT NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
                    call_id TEXT NOT NULL REFERENCES calls(id) ON DELETE CASCADE,
                    expires_at TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sms_messages (
                    id TEXT PRIMARY KEY,
                    hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT',
                    incident_id TEXT REFERENCES incidents(id) ON DELETE SET NULL,
                    call_id TEXT REFERENCES calls(id) ON DELETE SET NULL,
                    to_phone TEXT NOT NULL DEFAULT '',
                    template_key TEXT NOT NULL,
                    dlt_entity_id TEXT NOT NULL DEFAULT '',
                    dlt_template_id TEXT NOT NULL DEFAULT '',
                    sender_id TEXT NOT NULL DEFAULT '',
                    body TEXT NOT NULL DEFAULT '',
                    provider_message_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'queued',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    max_retries INTEGER NOT NULL DEFAULT 2,
                    last_error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    sent_at TEXT,
                    delivered_at TEXT
                );

                CREATE TABLE IF NOT EXISTS voice_callbacks (
                    id TEXT PRIMARY KEY,
                    hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT',
                    incident_id TEXT REFERENCES incidents(id) ON DELETE SET NULL,
                    call_id TEXT REFERENCES calls(id) ON DELETE SET NULL,
                    phone_number TEXT NOT NULL DEFAULT '',
                    purpose TEXT NOT NULL DEFAULT 'confirmation',
                    language_code TEXT NOT NULL DEFAULT 'en-IN',
                    medical_level INTEGER NOT NULL DEFAULT 3,
                    exotel_call_sid TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'QUEUED',
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    max_retries INTEGER NOT NULL DEFAULT 2,
                    dtmf_received TEXT NOT NULL DEFAULT '',
                    unclear_count INTEGER NOT NULL DEFAULT 0,
                    worsening_reported INTEGER NOT NULL DEFAULT 0,
                    transfer_requested INTEGER NOT NULL DEFAULT 0,
                    ambulance_arrived INTEGER,
                    more_help_needed INTEGER,
                    outcome TEXT NOT NULL DEFAULT '',
                    last_transcript TEXT NOT NULL DEFAULT '',
                    bot_script_played TEXT NOT NULL DEFAULT '',
                    last_error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                );

                CREATE TABLE IF NOT EXISTS hospital_webhooks (
                    id TEXT PRIMARY KEY,
                    hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT',
                    name TEXT NOT NULL DEFAULT 'Hospital HMS Webhook',
                    target_url TEXT NOT NULL,
                    signing_secret TEXT NOT NULL DEFAULT '',
                    events_json TEXT NOT NULL DEFAULT '["*"]',
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS webhook_deliveries (
                    id TEXT PRIMARY KEY,
                    hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT',
                    webhook_id TEXT NOT NULL REFERENCES hospital_webhooks(id) ON DELETE CASCADE,
                    event_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    signature TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    http_status INTEGER,
                    last_error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    delivered_at TEXT
                );

                CREATE TABLE IF NOT EXISTS demo_requests (
                    id TEXT PRIMARY KEY,
                    hospital_name TEXT NOT NULL,
                    contact_name TEXT NOT NULL,
                    email TEXT NOT NULL DEFAULT '',
                    phone TEXT NOT NULL DEFAULT '',
                    city TEXT NOT NULL DEFAULT '',
                    fleet_size INTEGER NOT NULL DEFAULT 5,
                    notes TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'new',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS hospital_subscriptions (
                    hospital_id TEXT PRIMARY KEY REFERENCES hospitals(id) ON DELETE CASCADE,
                    plan_tier TEXT NOT NULL DEFAULT 'starter',
                    billing_status TEXT NOT NULL DEFAULT 'trial',
                    monthly_call_quota INTEGER NOT NULL DEFAULT 500,
                    emergency_calls_protected INTEGER NOT NULL DEFAULT 1,
                    handover_agreed INTEGER NOT NULL DEFAULT 0,
                    handover_notes TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS system_backups (
                    id TEXT PRIMARY KEY,
                    hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT',
                    backup_path TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    sha256 TEXT NOT NULL DEFAULT '',
                    tables_summary_json TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'completed',
                    created_by TEXT NOT NULL DEFAULT 'SYSTEM',
                    restored_at TEXT,
                    created_at TEXT NOT NULL
                );
                """
            )
            for alter_sql in (
                "ALTER TABLE incidents ADD COLUMN medical_level INTEGER NOT NULL DEFAULT 3",
                "ALTER TABLE incidents ADD COLUMN confirmation_state TEXT NOT NULL DEFAULT 'PENDING'",
                "ALTER TABLE incidents ADD COLUMN eta_range_text TEXT NOT NULL DEFAULT ''",
                "ALTER TABLE incidents ADD COLUMN escalate_108 INTEGER NOT NULL DEFAULT 0",
                "ALTER TABLE calls ADD COLUMN hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT'",
                "ALTER TABLE incidents ADD COLUMN hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT'",
                "ALTER TABLE ambulances ADD COLUMN hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT'",
                "ALTER TABLE location_share_tokens ADD COLUMN hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT'",
                "ALTER TABLE audit_log ADD COLUMN hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT'",
                "ALTER TABLE followups ADD COLUMN hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT'",
                "ALTER TABLE tracking_tokens ADD COLUMN hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT'",
                "ALTER TABLE sms_messages ADD COLUMN hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT'",
                "ALTER TABLE voice_callbacks ADD COLUMN hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT'",
                "ALTER TABLE hospitals ADD COLUMN phone_mode TEXT NOT NULL DEFAULT 'exotel_number'",
                "ALTER TABLE hospitals ADD COLUMN public_helpline_number TEXT NOT NULL DEFAULT ''",
                "ALTER TABLE hospitals ADD COLUMN exotel_virtual_number TEXT NOT NULL DEFAULT ''",
                "ALTER TABLE hospitals ADD COLUMN sip_pbx_uri TEXT NOT NULL DEFAULT ''",
                "ALTER TABLE hospitals ADD COLUMN fallback_pstn_numbers TEXT NOT NULL DEFAULT ''",
                "ALTER TABLE hospitals ADD COLUMN address TEXT NOT NULL DEFAULT ''",
                "ALTER TABLE hospitals ADD COLUMN lat REAL",
                "ALTER TABLE hospitals ADD COLUMN lon REAL",
                "ALTER TABLE ambulances ADD COLUMN registration_number TEXT NOT NULL DEFAULT ''",
                "ALTER TABLE ambulances ADD COLUMN driver_name TEXT NOT NULL DEFAULT ''",
                "ALTER TABLE ambulances ADD COLUMN driver_phone TEXT NOT NULL DEFAULT ''",
                "ALTER TABLE ambulances ADD COLUMN tracking_token TEXT NOT NULL DEFAULT ''",
            ):
                try:
                    cur.execute(alter_sql)
                except sqlite3.OperationalError:
                    pass

            # Migrate legacy single-tenant `patients` table (if missing hospital_id) to composite PK (hospital_id, phone_number)
            patient_cols = [r["name"] for r in cur.execute("PRAGMA table_info(patients)").fetchall()]
            if "hospital_id" not in patient_cols:
                cur.executescript(
                    """
                    ALTER TABLE patients RENAME TO patients_legacy;
                    CREATE TABLE patients (
                        hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT',
                        phone_number TEXT NOT NULL,
                        name TEXT NOT NULL DEFAULT 'Synthetic Caller',
                        priority_flag INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL,
                        PRIMARY KEY (hospital_id, phone_number)
                    );
                    INSERT INTO patients (hospital_id, phone_number, name, priority_flag, created_at)
                    SELECT 'HOSP-DEFAULT', phone_number, name, priority_flag, created_at FROM patients_legacy;
                    DROP TABLE patients_legacy;
                    """
                )

            now = _utc_now_iso()
            cur.execute(
                """
                INSERT INTO hospitals (id, name, city, created_at, updated_at)
                VALUES (?, 'Triage Central Default Control Room', 'Pune', ?, ?)
                ON CONFLICT(id) DO NOTHING
                """,
                (DEFAULT_HOSPITAL_ID, now, now),
            )
            cur.execute(
                "UPDATE hospitals SET exotel_subdomain = '' WHERE id = ? AND exotel_api_key = '' AND exotel_subdomain = 'api.in.exotel.com'",
                (DEFAULT_HOSPITAL_ID,),
            )
            self._conn.commit()

    def _seed_ambulances(self) -> None:
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            existing = cur.execute("SELECT COUNT(*) FROM ambulances").fetchone()[0]
            if existing == 0:
                for amb_id, name, vtype, lat, lon in DEFAULT_SEED_AMBULANCES:
                    cur.execute(
                        """
                        INSERT INTO ambulances (id, hospital_id, unit_name, vehicle_type, lat, lon, availability, assigned_incident_id, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, 1, NULL, ?)
                        """,
                        (amb_id, DEFAULT_HOSPITAL_ID, name, vtype, lat, lon, now),
                    )
                self._conn.commit()

    def _log_audit_locked(
        self,
        cur: sqlite3.Cursor,
        *,
        hospital_id: str = DEFAULT_HOSPITAL_ID,
        entity_type: str,
        entity_id: str,
        actor: str,
        action: str,
        previous_value: Any = None,
        new_value: Any = None,
        reason: str = "",
    ) -> None:
        cur.execute(
            """
            INSERT INTO audit_log (hospital_id, entity_type, entity_id, actor, action, previous_value, new_value, reason, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                hospital_id or DEFAULT_HOSPITAL_ID,
                entity_type,
                entity_id,
                actor,
                action,
                json.dumps(previous_value) if previous_value is not None else None,
                json.dumps(new_value) if new_value is not None else None,
                reason,
                _utc_now_iso(),
            ),
        )

    # -----------------------------------------------------------------
    # Phase 11: Multi-Hospital Tenants, Staff, Fleet & Rules Approvals
    # -----------------------------------------------------------------
    def _ensure_hospital_locked(self, cur: sqlite3.Cursor, hospital_id: str) -> str:
        hid = (hospital_id or DEFAULT_HOSPITAL_ID).strip() or DEFAULT_HOSPITAL_ID
        row = cur.execute("SELECT id FROM hospitals WHERE id = ?", (hid,)).fetchone()
        if row is None:
            now = _utc_now_iso()
            cur.execute(
                "INSERT INTO hospitals (id, name, city, created_at, updated_at) VALUES (?, ?, 'Pune', ?, ?)",
                (hid, hid, now, now),
            )
        return hid

    def create_hospital(
        self,
        *,
        hospital_id: str | None = None,
        name: str,
        city: str = "Pune",
        address: str = "",
        lat: float | None = None,
        lon: float | None = None,
        phone_numbers: list[str] | None = None,
        exotel_account_sid: str = "",
        exotel_api_key: str = "",
        exotel_api_token: str = "",
        exotel_subdomain: str = "",
        exotel_caller_id: str = "",
        exotel_sender_id: str = "",
        exotel_flow_id: str = "",
        human_agent_numbers: str = "",
        phone_mode: str = "exotel_number",
        public_helpline_number: str = "",
        exotel_virtual_number: str = "",
        sip_pbx_uri: str = "",
        fallback_pstn_numbers: str = "",
        sarvam_api_key: str = "",
        gemini_api_key: str = "",
        rules_config: dict[str, Any] | None = None,
        actor: str = "SYSTEM",
    ) -> dict[str, Any]:
        """Register a new hospital tenant with isolated config, numbers, phone mode, keys, and rules."""
        cleaned_name = name.strip()
        if not cleaned_name:
            raise ValueError("Hospital name is required")
        cleaned_mode = (phone_mode or "exotel_number").strip()
        if cleaned_mode not in ("call_forwarding", "sip_pbx", "exotel_number"):
            raise ValueError("phone_mode must be 'call_forwarding', 'sip_pbx', or 'exotel_number'")
        hid = (hospital_id or f"HOSP-{uuid.uuid4().hex[:8].upper()}").strip()
        nums = [str(n).strip() for n in (phone_numbers or []) if str(n).strip()]
        for extra_num in (exotel_caller_id, public_helpline_number, exotel_virtual_number):
            cleaned_extra = str(extra_num or "").strip()
            if cleaned_extra and cleaned_extra not in nums:
                nums.append(cleaned_extra)
        eff_fallback = fallback_pstn_numbers.strip() or human_agent_numbers.strip()
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            if cur.execute("SELECT id FROM hospitals WHERE id = ?", (hid,)).fetchone() is not None:
                raise ValueError(f"Hospital {hid} already exists")
            cur.execute(
                """
                INSERT INTO hospitals (
                    id, name, city, address, lat, lon, phone_numbers, exotel_account_sid, exotel_api_key,
                    exotel_api_token, exotel_subdomain, exotel_caller_id, exotel_sender_id,
                    exotel_flow_id, human_agent_numbers, phone_mode, public_helpline_number,
                    exotel_virtual_number, sip_pbx_uri, fallback_pstn_numbers,
                    sarvam_api_key, gemini_api_key,
                    rules_approved, rules_approved_by, rules_approved_at, rules_config,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, '', NULL, ?, ?, ?)
                """,
                (
                    hid,
                    cleaned_name,
                    city.strip() or "Pune",
                    address.strip(),
                    float(lat) if lat is not None else None,
                    float(lon) if lon is not None else None,
                    json.dumps(nums),
                    exotel_account_sid.strip(),
                    exotel_api_key.strip(),
                    exotel_api_token.strip(),
                    exotel_subdomain.strip(),
                    exotel_caller_id.strip(),
                    exotel_sender_id.strip(),
                    exotel_flow_id.strip(),
                    human_agent_numbers.strip(),
                    cleaned_mode,
                    public_helpline_number.strip(),
                    exotel_virtual_number.strip(),
                    sip_pbx_uri.strip(),
                    eff_fallback,
                    sarvam_api_key.strip(),
                    gemini_api_key.strip(),
                    json.dumps(rules_config or {}),
                    now,
                    now,
                ),
            )
            self._log_audit_locked(
                cur,
                hospital_id=hid,
                entity_type="hospital",
                entity_id=hid,
                actor=actor,
                action="HOSPITAL_CREATED",
                new_value={"hospital_id": hid, "name": cleaned_name, "phone_mode": cleaned_mode, "phone_numbers": nums},
                reason="Onboarded hospital tenant",
            )
            self._conn.commit()
            row = cur.execute("SELECT * FROM hospitals WHERE id = ?", (hid,)).fetchone()
            return self._row_to_hospital(row, include_secrets=True)

    def get_hospital(self, hospital_id: str, *, include_secrets: bool = False) -> dict[str, Any] | None:
        """Fetch a hospital tenant configuration."""
        with self._lock:
            row = self._conn.execute("SELECT * FROM hospitals WHERE id = ?", (hospital_id,)).fetchone()
        return self._row_to_hospital(row, include_secrets=include_secrets) if row is not None else None

    def list_hospitals(self) -> list[dict[str, Any]]:
        """List all registered hospital tenants (masked secrets)."""
        with self._lock:
            rows = self._conn.execute("SELECT * FROM hospitals ORDER BY created_at ASC").fetchall()
        return [self._row_to_hospital(r, include_secrets=False) for r in rows]

    def update_hospital(
        self,
        hospital_id: str,
        *,
        actor: str = "HOSPITAL_ADMIN",
        **fields: Any,
    ) -> dict[str, Any]:
        """Update a hospital's phone numbers, keys, agent numbers, or rules config."""
        allowed = {
            "name",
            "city",
            "address",
            "lat",
            "lon",
            "phone_numbers",
            "exotel_account_sid",
            "exotel_api_key",
            "exotel_api_token",
            "exotel_subdomain",
            "exotel_caller_id",
            "exotel_sender_id",
            "exotel_flow_id",
            "human_agent_numbers",
            "phone_mode",
            "public_helpline_number",
            "exotel_virtual_number",
            "sip_pbx_uri",
            "fallback_pstn_numbers",
            "sarvam_api_key",
            "gemini_api_key",
            "rules_config",
        }
        if fields.get("phone_mode") is not None and str(fields["phone_mode"]).strip() not in ("call_forwarding", "sip_pbx", "exotel_number"):
            raise ValueError("phone_mode must be 'call_forwarding', 'sip_pbx', or 'exotel_number'")
        updates: dict[str, Any] = {}
        for k, v in fields.items():
            if k not in allowed or v is None:
                continue
            if k == "phone_numbers":
                updates[k] = json.dumps([str(n).strip() for n in v if str(n).strip()])
            elif k == "rules_config":
                updates[k] = json.dumps(v if isinstance(v, dict) else {})
            elif k in ("lat", "lon"):
                updates[k] = float(v) if str(v).strip() != "" else None
            else:
                updates[k] = str(v).strip()

        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            existing = cur.execute("SELECT * FROM hospitals WHERE id = ?", (hospital_id,)).fetchone()
            if existing is None:
                raise NotFoundError(f"Hospital {hospital_id} not found")
            if updates:
                updates["updated_at"] = now
                set_clause = ", ".join(f"{col} = ?" for col in updates)
                cur.execute(
                    f"UPDATE hospitals SET {set_clause} WHERE id = ?",
                    (*updates.values(), hospital_id),
                )
                self._log_audit_locked(
                    cur,
                    hospital_id=hospital_id,
                    entity_type="hospital",
                    entity_id=hospital_id,
                    actor=actor,
                    action="HOSPITAL_SETTINGS_UPDATED",
                    new_value={"updated_fields": sorted(updates.keys())},
                    reason="Updated hospital configuration",
                )
                self._conn.commit()
            row = cur.execute("SELECT * FROM hospitals WHERE id = ?", (hospital_id,)).fetchone()
            return self._row_to_hospital(row, include_secrets=True)

    def resolve_hospital_id_for_number(self, dialled_number: str) -> str:
        """Resolve which hospital owns an incoming ExoPhone, forwarded helpline, or SIP URI."""
        raw_input = (dialled_number or "").strip()
        target = _normalize_phone_digits(raw_input)
        if not target and not raw_input:
            return DEFAULT_HOSPITAL_ID
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, phone_numbers, exotel_caller_id, exotel_virtual_number, public_helpline_number, sip_pbx_uri
                FROM hospitals
                """
            ).fetchall()
        for r in rows:
            sip_val = str(r["sip_pbx_uri"] or "").strip()
            if raw_input and sip_val and raw_input.lower() == sip_val.lower():
                return str(r["id"])
            nums = json.loads(r["phone_numbers"] or "[]")
            for extra in (r["exotel_caller_id"], r["exotel_virtual_number"], r["public_helpline_number"]):
                if extra:
                    nums.append(extra)
            for candidate in nums:
                if target and _normalize_phone_digits(str(candidate)) == target:
                    return str(r["id"])
        return DEFAULT_HOSPITAL_ID

    def create_hospital_user(
        self,
        *,
        hospital_id: str,
        username: str,
        password: str,
        display_name: str,
        role: str,
        assigned_ambulance_id: str = "",
        actor: str = "HOSPITAL_ADMIN",
    ) -> dict[str, Any]:
        """Create an Admin, Dispatcher, AmbulanceCrew, or ReadOnly user scoped to a hospital."""
        uname = username.strip()
        if not uname or not password:
            raise ValueError("username and password are required")
        if role not in ("Admin", "Supervisor", "Dispatcher", "AmbulanceCrew", "ReadOnly"):
            raise ValueError(f"Unsupported role: {role}")
        now = _utc_now_iso()
        pw_hash = hash_password(password)
        with self._lock:
            cur = self._conn.cursor()
            if cur.execute("SELECT id FROM hospitals WHERE id = ?", (hospital_id,)).fetchone() is None:
                raise NotFoundError(f"Hospital {hospital_id} not found")
            if cur.execute("SELECT username FROM hospital_users WHERE username = ?", (uname,)).fetchone() is not None:
                raise ValueError(f"Username {uname} already exists")
            cur.execute(
                """
                INSERT INTO hospital_users (
                    username, hospital_id, display_name, role, password_hash, assigned_ambulance_id, active, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (uname, hospital_id, display_name.strip() or uname, role, pw_hash, assigned_ambulance_id.strip(), now),
            )
            self._log_audit_locked(
                cur,
                hospital_id=hospital_id,
                entity_type="hospital_user",
                entity_id=uname,
                actor=actor,
                action="STAFF_USER_CREATED",
                new_value={"username": uname, "role": role, "assigned_ambulance_id": assigned_ambulance_id},
                reason=f"Created {role} account for {hospital_id}",
            )
            self._conn.commit()
            row = cur.execute("SELECT * FROM hospital_users WHERE username = ?", (uname,)).fetchone()
            return self._row_to_hospital_user(row)

    def authenticate_hospital_user(self, username: str, password: str) -> dict[str, Any] | None:
        """Verify username + password against per-hospital staff accounts."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM hospital_users WHERE username = ? AND active = 1",
                (username.strip(),),
            ).fetchone()
        if row is None or not verify_password(password, row["password_hash"]):
            return None
        return self._row_to_hospital_user(row)

    def list_hospital_users(self, hospital_id: str) -> list[dict[str, Any]]:
        """List staff accounts belonging exclusively to `hospital_id`."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM hospital_users WHERE hospital_id = ? ORDER BY created_at ASC",
                (hospital_id,),
            ).fetchall()
        return [self._row_to_hospital_user(r) for r in rows]

    def record_rules_approval(
        self,
        *,
        hospital_id: str,
        approved_by: str,
        clinical_reviewer: str = "",
        followup_interval_seconds: int = 600,
        rules_version: str = "v1",
        notes: str = "",
    ) -> dict[str, Any]:
        """Record clinician/admin approval of triage & callback rules for a hospital."""
        if not approved_by.strip():
            raise ValueError("approved_by is required")
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            if cur.execute("SELECT id FROM hospitals WHERE id = ?", (hospital_id,)).fetchone() is None:
                raise NotFoundError(f"Hospital {hospital_id} not found")
            cur.execute(
                """
                INSERT INTO hospital_rules_approvals (
                    hospital_id, approved_by, clinical_reviewer, followup_interval_seconds, rules_version, notes, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    hospital_id,
                    approved_by.strip(),
                    clinical_reviewer.strip() or approved_by.strip(),
                    max(60, int(followup_interval_seconds)),
                    rules_version.strip() or "v1",
                    notes.strip(),
                    now,
                ),
            )
            approval_id = cur.lastrowid
            cur.execute(
                """
                UPDATE hospitals
                SET rules_approved = 1, rules_approved_by = ?, rules_approved_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (clinical_reviewer.strip() or approved_by.strip(), now, now, hospital_id),
            )
            self._log_audit_locked(
                cur,
                hospital_id=hospital_id,
                entity_type="hospital_rules",
                entity_id=str(approval_id),
                actor=approved_by.strip(),
                action="RULES_APPROVED",
                new_value={"rules_version": rules_version, "clinical_reviewer": clinical_reviewer or approved_by},
                reason=notes or "Hospital clinical rules approved",
            )
            self._conn.commit()
            row = cur.execute("SELECT * FROM hospital_rules_approvals WHERE id = ?", (approval_id,)).fetchone()
            return dict(row) if row is not None else {}

    def list_rules_approvals(self, hospital_id: str) -> list[dict[str, Any]]:
        """List rule approval records for a hospital newest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM hospital_rules_approvals WHERE hospital_id = ? ORDER BY id DESC",
                (hospital_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def add_ambulance(
        self,
        *,
        hospital_id: str = DEFAULT_HOSPITAL_ID,
        ambulance_id: str,
        unit_name: str,
        vehicle_type: str = "ALS",
        registration_number: str = "",
        driver_name: str = "",
        driver_phone: str = "",
        lat: float,
        lon: float,
        actor: str = "HOSPITAL_ADMIN",
    ) -> dict[str, Any]:
        """Add an ambulance unit (with vehicle registration & driver contact) owned by a hospital."""
        amb_id = ambulance_id.strip()
        if not amb_id or not unit_name.strip():
            raise ValueError("ambulance_id and unit_name are required")
        track_tok = f"AMBTRK-{uuid.uuid4().hex[:12]}"
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            hid = self._ensure_hospital_locked(cur, hospital_id)
            if cur.execute("SELECT id FROM ambulances WHERE id = ?", (amb_id,)).fetchone() is not None:
                raise ValueError(f"Ambulance {amb_id} already exists")
            cur.execute(
                """
                INSERT INTO ambulances (
                    id, hospital_id, unit_name, vehicle_type, registration_number,
                    driver_name, driver_phone, tracking_token, lat, lon,
                    availability, assigned_incident_id, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?)
                """,
                (
                    amb_id,
                    hid,
                    unit_name.strip(),
                    vehicle_type.strip() or "ALS",
                    registration_number.strip(),
                    driver_name.strip(),
                    driver_phone.strip(),
                    track_tok,
                    float(lat),
                    float(lon),
                    now,
                ),
            )
            self._log_audit_locked(
                cur,
                hospital_id=hid,
                entity_type="ambulance",
                entity_id=amb_id,
                actor=actor,
                action="AMBULANCE_ADDED",
                new_value={
                    "ambulance_id": amb_id,
                    "unit_name": unit_name,
                    "vehicle_type": vehicle_type,
                    "registration_number": registration_number.strip(),
                    "driver_name": driver_name.strip(),
                    "driver_phone": driver_phone.strip(),
                },
                reason=f"Registered ambulance unit {amb_id} ({registration_number.strip() or vehicle_type}) to {hid}",
            )
            self._conn.commit()
            row = cur.execute("SELECT * FROM ambulances WHERE id = ?", (amb_id,)).fetchone()
            return self._row_to_ambulance(row)

    def get_ambulance(self, ambulance_id: str, *, hospital_id: str = DEFAULT_HOSPITAL_ID) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM ambulances WHERE id = ? AND hospital_id = ?",
                (ambulance_id, hospital_id),
            ).fetchone()
        return self._row_to_ambulance(row) if row is not None else None

    def get_ambulance_by_token(self, token: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM ambulances WHERE tracking_token = ?",
                (token.strip(),),
            ).fetchone()
        return self._row_to_ambulance(row) if row is not None else None

    def update_ambulance_location(
        self,
        ambulance_id: str,
        *,
        lat: float,
        lon: float,
        hospital_id: str = DEFAULT_HOSPITAL_ID,
        actor: str = "GPS_TRACKER",
    ) -> dict[str, Any]:
        """Update an ambulance's live GPS coordinates (strictly within owning hospital)."""
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            existing = cur.execute(
                "SELECT * FROM ambulances WHERE id = ? AND hospital_id = ?",
                (ambulance_id, hospital_id),
            ).fetchone()
            if existing is None:
                raise NotFoundError(f"Ambulance {ambulance_id} not found")
            cur.execute(
                "UPDATE ambulances SET lat = ?, lon = ?, updated_at = ? WHERE id = ? AND hospital_id = ?",
                (float(lat), float(lon), now, ambulance_id, hospital_id),
            )
            self._conn.commit()
            row = cur.execute("SELECT * FROM ambulances WHERE id = ?", (ambulance_id,)).fetchone()
            return self._row_to_ambulance(row)

    def update_ambulance_details(
        self,
        ambulance_id: str,
        *,
        hospital_id: str = DEFAULT_HOSPITAL_ID,
        actor: str = "HOSPITAL_ADMIN",
        **fields: Any,
    ) -> dict[str, Any]:
        """Update ambulance registration plate, driver info, unit name, type, or GPS coordinates."""
        allowed = {"unit_name", "vehicle_type", "registration_number", "driver_name", "driver_phone", "lat", "lon"}
        updates: dict[str, Any] = {}
        for k, v in fields.items():
            if k not in allowed or v is None:
                continue
            if k in ("lat", "lon"):
                updates[k] = float(v)
            else:
                updates[k] = str(v).strip()
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            existing = cur.execute(
                "SELECT * FROM ambulances WHERE id = ? AND hospital_id = ?",
                (ambulance_id, hospital_id),
            ).fetchone()
            if existing is None:
                raise NotFoundError(f"Ambulance {ambulance_id} not found")
            if updates:
                updates["updated_at"] = now
                set_sql = ", ".join(f"{col} = ?" for col in updates)
                cur.execute(
                    f"UPDATE ambulances SET {set_sql} WHERE id = ? AND hospital_id = ?",
                    (*updates.values(), ambulance_id, hospital_id),
                )
                self._log_audit_locked(
                    cur,
                    hospital_id=hospital_id,
                    entity_type="ambulance",
                    entity_id=ambulance_id,
                    actor=actor,
                    action="AMBULANCE_UPDATED",
                    new_value=updates,
                    reason=f"Updated ambulance {ambulance_id} details",
                )
                self._conn.commit()
            row = cur.execute("SELECT * FROM ambulances WHERE id = ?", (ambulance_id,)).fetchone()
            return self._row_to_ambulance(row)

    def create_hospital_employee(
        self,
        *,
        hospital_id: str = DEFAULT_HOSPITAL_ID,
        name: str,
        phone_number: str,
        role_title: str = "Duty Officer",
        department: str = "Emergency",
        active: bool = True,
        actor: str = "HOSPITAL_ADMIN",
    ) -> dict[str, Any]:
        """Register a hospital employee phone target for incoming call forwarding/transfer."""
        emp_name = name.strip()
        emp_phone = phone_number.strip()
        if not emp_name or not emp_phone:
            raise ValueError("Employee name and phone_number are required")
        emp_id = f"EMP-{uuid.uuid4().hex[:8].upper()}"
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            hid = self._ensure_hospital_locked(cur, hospital_id)
            cur.execute(
                """
                INSERT INTO hospital_employees (
                    id, hospital_id, name, phone_number, role_title, department, active, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (emp_id, hid, emp_name, emp_phone, role_title.strip() or "Duty Officer", department.strip() or "Emergency", 1 if active else 0, now, now),
            )
            self._log_audit_locked(
                cur,
                hospital_id=hid,
                entity_type="employee",
                entity_id=emp_id,
                actor=actor,
                action="EMPLOYEE_ADDED",
                new_value={"id": emp_id, "name": emp_name, "phone_number": emp_phone, "role_title": role_title},
                reason=f"Added call-forwarding employee {emp_name} ({emp_phone})",
            )
            self._conn.commit()
            row = cur.execute("SELECT * FROM hospital_employees WHERE id = ?", (emp_id,)).fetchone()
            return self._row_to_hospital_employee(row)

    def list_hospital_employees(
        self,
        *,
        hospital_id: str = DEFAULT_HOSPITAL_ID,
        include_inactive: bool = True,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM hospital_employees WHERE hospital_id = ?"
        if not include_inactive:
            sql += " AND active = 1"
        sql += " ORDER BY created_at ASC"
        with self._lock:
            rows = self._conn.execute(sql, (hospital_id,)).fetchall()
        return [self._row_to_hospital_employee(r) for r in rows]

    def update_hospital_employee(
        self,
        employee_id: str,
        *,
        hospital_id: str = DEFAULT_HOSPITAL_ID,
        active: bool | None = None,
        name: str | None = None,
        phone_number: str | None = None,
        role_title: str | None = None,
        actor: str = "HOSPITAL_ADMIN",
    ) -> dict[str, Any]:
        updates: dict[str, Any] = {}
        if active is not None:
            updates["active"] = 1 if active else 0
        if name is not None and name.strip():
            updates["name"] = name.strip()
        if phone_number is not None and phone_number.strip():
            updates["phone_number"] = phone_number.strip()
        if role_title is not None and role_title.strip():
            updates["role_title"] = role_title.strip()
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            existing = cur.execute(
                "SELECT * FROM hospital_employees WHERE id = ? AND hospital_id = ?",
                (employee_id, hospital_id),
            ).fetchone()
            if existing is None:
                raise NotFoundError(f"Employee {employee_id} not found")
            if updates:
                updates["updated_at"] = now
                set_sql = ", ".join(f"{col} = ?" for col in updates)
                cur.execute(
                    f"UPDATE hospital_employees SET {set_sql} WHERE id = ? AND hospital_id = ?",
                    (*updates.values(), employee_id, hospital_id),
                )
                self._log_audit_locked(
                    cur,
                    hospital_id=hospital_id,
                    entity_type="employee",
                    entity_id=employee_id,
                    actor=actor,
                    action="EMPLOYEE_UPDATED",
                    new_value=updates,
                    reason=f"Updated employee {employee_id}",
                )
                self._conn.commit()
            row = cur.execute("SELECT * FROM hospital_employees WHERE id = ?", (employee_id,)).fetchone()
            return self._row_to_hospital_employee(row)

    def delete_hospital_employee(
        self,
        employee_id: str,
        *,
        hospital_id: str = DEFAULT_HOSPITAL_ID,
        actor: str = "HOSPITAL_ADMIN",
    ) -> bool:
        with self._lock:
            cur = self._conn.cursor()
            res = cur.execute(
                "DELETE FROM hospital_employees WHERE id = ? AND hospital_id = ?",
                (employee_id, hospital_id),
            )
            if res.rowcount > 0:
                self._log_audit_locked(
                    cur,
                    hospital_id=hospital_id,
                    entity_type="employee",
                    entity_id=employee_id,
                    actor=actor,
                    action="EMPLOYEE_DELETED",
                    reason=f"Removed employee {employee_id}",
                )
            self._conn.commit()
            return res.rowcount > 0

    def _row_to_hospital_employee(self, r: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": r["id"],
            "hospital_id": r["hospital_id"],
            "name": r["name"],
            "phone_number": r["phone_number"],
            "role_title": r["role_title"],
            "department": r["department"],
            "active": bool(r["active"]),
            "source": "hospital_directory",
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }

    def get_hospital_database_overview(self, hospital_id: str = DEFAULT_HOSPITAL_ID) -> dict[str, Any]:
        """Return structured tenant-scoped snapshot of all tables for the Hospital Database Explorer."""
        hosp = self.get_hospital(hospital_id, include_secrets=False)
        ambulances = self.list_ambulances(hospital_id=hospital_id)
        employees = self.list_hospital_employees(hospital_id=hospital_id, include_inactive=True)
        staff_users = self.list_hospital_users(hospital_id)
        patients = self.list_patients(hospital_id=hospital_id)
        incidents = self.list_queue(include_dispatched=True, hospital_id=hospital_id)
        audit_logs = self.list_audit_logs(limit=100, hospital_id=hospital_id)
        webhooks = self.list_webhooks(hospital_id=hospital_id, include_secret=False)
        return {
            "hospital_id": hospital_id,
            "hospital": hosp,
            "counts": {
                "ambulances": len(ambulances),
                "employees": len(employees),
                "staff_users": len(staff_users),
                "patients": len(patients),
                "incidents": len(incidents),
                "audit_logs": len(audit_logs),
                "webhooks": len(webhooks),
            },
            "tables": {
                "ambulances": ambulances,
                "employees": employees,
                "staff_users": staff_users,
                "patients": patients,
                "incidents": incidents,
                "audit_logs": audit_logs,
                "webhooks": webhooks,
            },
        }

    def _row_to_hospital(self, r: sqlite3.Row, *, include_secrets: bool = False) -> dict[str, Any]:
        def _mask(val: str) -> str:
            if include_secrets:
                return val
            return ("***" + val[-4:]) if len(val) > 4 else ("***" if val else "")

        return {
            "id": r["id"],
            "hospital_id": r["id"],
            "name": r["name"],
            "city": r["city"],
            "address": r["address"] if "address" in r.keys() else "",
            "lat": r["lat"] if "lat" in r.keys() else None,
            "lon": r["lon"] if "lon" in r.keys() else None,
            "phone_numbers": json.loads(r["phone_numbers"] or "[]"),
            "exotel_account_sid": r["exotel_account_sid"],
            "exotel_api_key": _mask(r["exotel_api_key"]),
            "exotel_api_token": _mask(r["exotel_api_token"]),
            "exotel_subdomain": r["exotel_subdomain"],
            "exotel_caller_id": r["exotel_caller_id"],
            "exotel_sender_id": r["exotel_sender_id"],
            "exotel_flow_id": r["exotel_flow_id"],
            "human_agent_numbers": r["human_agent_numbers"],
            "phone_mode": r["phone_mode"] if "phone_mode" in r.keys() else "exotel_number",
            "public_helpline_number": r["public_helpline_number"] if "public_helpline_number" in r.keys() else "",
            "exotel_virtual_number": r["exotel_virtual_number"] if "exotel_virtual_number" in r.keys() else "",
            "sip_pbx_uri": r["sip_pbx_uri"] if "sip_pbx_uri" in r.keys() else "",
            "fallback_pstn_numbers": r["fallback_pstn_numbers"] if "fallback_pstn_numbers" in r.keys() else "",
            "sarvam_api_key": _mask(r["sarvam_api_key"]),
            "gemini_api_key": _mask(r["gemini_api_key"]),
            "rules_approved": bool(r["rules_approved"]),
            "rules_approved_by": r["rules_approved_by"],
            "rules_approved_at": r["rules_approved_at"],
            "rules_config": json.loads(r["rules_config"] or "{}"),
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }

    def _row_to_hospital_user(self, r: sqlite3.Row) -> dict[str, Any]:
        return {
            "username": r["username"],
            "hospital_id": r["hospital_id"],
            "display_name": r["display_name"],
            "role": r["role"],
            "assigned_ambulance_id": r["assigned_ambulance_id"],
            "active": bool(r["active"]),
            "created_at": r["created_at"],
        }

    def upsert_patient(
        self,
        phone_number: str,
        *,
        name: str = "Synthetic Caller",
        priority_flag: bool = False,
        hospital_id: str = DEFAULT_HOSPITAL_ID,
    ) -> dict[str, Any]:
        """Insert or update a hospital-scoped patient record by (hospital_id, phone_number)."""
        phone = phone_number.strip()
        if not phone:
            raise ValueError("phone_number is required")
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            hid = self._ensure_hospital_locked(cur, hospital_id)
            cur.execute(
                """
                INSERT INTO patients (hospital_id, phone_number, name, priority_flag, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(hospital_id, phone_number) DO UPDATE SET
                    name = excluded.name,
                    priority_flag = excluded.priority_flag
                """,
                (hid, phone, name, 1 if priority_flag else 0, now),
            )
            self._conn.commit()
            row = cur.execute(
                "SELECT * FROM patients WHERE hospital_id = ? AND phone_number = ?",
                (hid, phone),
            ).fetchone()
            return self._row_to_patient(row)

    def import_patients_csv(
        self,
        *,
        hospital_id: str = DEFAULT_HOSPITAL_ID,
        csv_text: str,
        actor: str = "HOSPITAL_ADMIN",
    ) -> dict[str, Any]:
        """Bulk-import registered patients (including VIP priority flags) from CSV scoped strictly to hospital_id."""
        cleaned = (csv_text or "").strip()
        if not cleaned:
            raise ValueError("CSV content cannot be empty")
        reader = csv.reader(io.StringIO(cleaned))
        rows = [row for row in reader if any(cell.strip() for cell in row)]
        if not rows:
            raise ValueError("CSV contains no rows")

        first = [c.strip().lower().replace(" ", "_") for c in rows[0]]
        first_col_digits = "".join(ch for ch in (first[0] if first else "") if ch.isdigit())
        has_header = len(first_col_digits) < 6 and any(
            h in first for h in ("phone_number", "phone", "mobile", "name", "patient_name", "priority", "priority_flag", "vip")
        )
        if has_header:
            phone_idx = next((first.index(k) for k in ("phone_number", "phone", "mobile") if k in first), 0)
            name_idx = next((first.index(k) for k in ("name", "patient_name", "full_name") if k in first), 1)
            prio_idx = next((first.index(k) for k in ("priority_flag", "priority", "vip", "is_vip") if k in first), 2)
            data_rows = rows[1:]
        else:
            phone_idx, name_idx, prio_idx = 0, 1, 2
            data_rows = rows

        imported: list[dict[str, Any]] = []
        errors: list[str] = []
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            hid = self._ensure_hospital_locked(cur, hospital_id)
            for idx, r in enumerate(data_rows, start=2 if has_header else 1):
                raw_phone = r[phone_idx].strip() if phone_idx < len(r) else ""
                digits = "".join(ch for ch in raw_phone if ch.isdigit())
                if len(digits) < 6:
                    errors.append(f"Row {idx}: invalid phone '{raw_phone}'")
                    continue
                pname = (r[name_idx].strip() if name_idx < len(r) else "") or "Registered Patient"
                prio_raw = (r[prio_idx].strip().lower() if prio_idx < len(r) else "")
                is_prio = prio_raw in ("1", "true", "yes", "y", "vip")
                cur.execute(
                    """
                    INSERT INTO patients (hospital_id, phone_number, name, priority_flag, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(hospital_id, phone_number) DO UPDATE SET
                        name = excluded.name,
                        priority_flag = excluded.priority_flag
                    """,
                    (hid, raw_phone, pname, 1 if is_prio else 0, now),
                )
                saved = cur.execute(
                    "SELECT * FROM patients WHERE hospital_id = ? AND phone_number = ?",
                    (hid, raw_phone),
                ).fetchone()
                imported.append(self._row_to_patient(saved))
            self._log_audit_locked(
                cur,
                hospital_id=hid,
                entity_type="patient",
                entity_id=hid,
                actor=actor,
                action="PATIENTS_CSV_IMPORTED",
                new_value={"imported_count": len(imported), "skipped_count": len(errors)},
                reason=f"Imported {len(imported)} registered patients via CSV",
            )
            self._conn.commit()
        return {
            "hospital_id": hid,
            "imported_count": len(imported),
            "skipped_count": len(errors),
            "patients": imported,
            "errors": errors,
        }

    def sync_call_and_incident(
        self,
        *,
        call_id: str,
        phone_number: str,
        start_time: str,
        status: str,
        original_transcript: str,
        english_transcript: str,
        flags: list[str],
        detected_language: str,
        output_wav_path: str | None,
        symptoms: list[str],
        score: int,
        reasons: list[str],
        red_flag_override: bool,
        needs_human_review: bool,
        landmark_hint: str = "",
        priority_customer: bool = False,
        hospital_id: str = DEFAULT_HOSPITAL_ID,
    ) -> dict[str, Any]:
        """Persist or update call, patient, and incident records scoped to a hospital."""
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            hid = self._ensure_hospital_locked(cur, hospital_id)
            if phone_number:
                cur.execute(
                    """
                    INSERT INTO patients (hospital_id, phone_number, name, priority_flag, created_at)
                    VALUES (?, ?, 'Synthetic Caller', ?, ?)
                    ON CONFLICT(hospital_id, phone_number) DO NOTHING
                    """,
                    (hid, phone_number, 1 if priority_customer else 0, now),
                )

            cur.execute(
                """
                INSERT INTO calls (
                    id, hospital_id, phone_number, start_time, status, original_transcript,
                    english_transcript, flags, detected_language, output_wav_path, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    phone_number = CASE WHEN excluded.phone_number != '' THEN excluded.phone_number ELSE calls.phone_number END,
                    status = excluded.status,
                    original_transcript = excluded.original_transcript,
                    english_transcript = excluded.english_transcript,
                    flags = excluded.flags,
                    detected_language = excluded.detected_language,
                    output_wav_path = COALESCE(excluded.output_wav_path, calls.output_wav_path),
                    updated_at = excluded.updated_at
                """,
                (
                    call_id,
                    hid,
                    phone_number,
                    start_time,
                    status,
                    original_transcript,
                    english_transcript,
                    json.dumps(flags),
                    detected_language,
                    output_wav_path,
                    now,
                ),
            )

            existing_inc = cur.execute(
                "SELECT * FROM incidents WHERE call_id = ?", (call_id,)
            ).fetchone()
            if existing_inc is None:
                incident_id = f"INC-{call_id[:12]}"
                cur.execute(
                    """
                    INSERT INTO incidents (
                        id, hospital_id, call_id, symptoms, score, reasons, red_flag_override,
                        needs_human_review, location_text, landmark, lat, lon,
                        location_source, status, waiting_since, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, 'TRIAGED', ?, ?)
                    """,
                    (
                        incident_id,
                        hid,
                        call_id,
                        json.dumps(symptoms),
                        int(score),
                        json.dumps(reasons),
                        1 if red_flag_override else 0,
                        1 if needs_human_review else 0,
                        landmark_hint,
                        landmark_hint,
                        "landmark" if landmark_hint else "unknown",
                        start_time,
                        now,
                    ),
                )
            else:
                incident_id = existing_inc["id"]
                new_score = (
                    existing_inc["score"]
                    if existing_inc["human_overridden"]
                    else max(int(score), int(existing_inc["score"]))
                )
                new_landmark = existing_inc["landmark"] or landmark_hint
                new_loc_text = existing_inc["location_text"] or landmark_hint
                new_source = existing_inc["location_source"]
                if new_source == "unknown" and landmark_hint:
                    new_source = "landmark"

                cur.execute(
                    """
                    UPDATE incidents SET
                        symptoms = ?,
                        score = ?,
                        reasons = ?,
                        red_flag_override = ?,
                        needs_human_review = ?,
                        landmark = ?,
                        location_text = ?,
                        location_source = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        json.dumps(symptoms),
                        new_score,
                        json.dumps(reasons),
                        1 if (red_flag_override or existing_inc["red_flag_override"]) else 0,
                        1 if needs_human_review else 0,
                        new_landmark,
                        new_loc_text,
                        new_source,
                        now,
                        incident_id,
                    ),
                )

            self._conn.commit()
            inc_row = cur.execute("SELECT * FROM incidents WHERE id = ?", (incident_id,)).fetchone()
            return self._row_to_incident(inc_row)

    def create_location_token(
        self,
        *,
        call_id: str,
        sms_status: str = "simulated",
        hospital_id: str = DEFAULT_HOSPITAL_ID,
    ) -> dict[str, Any]:
        """Create a unique location-sharing token for an active or completed call."""
        with self._lock:
            cur = self._conn.cursor()
            call_row = cur.execute(
                "SELECT * FROM calls WHERE id = ? AND hospital_id = ?", (call_id, hospital_id)
            ).fetchone()
            inc_row = cur.execute(
                "SELECT * FROM incidents WHERE call_id = ? AND hospital_id = ?", (call_id, hospital_id)
            ).fetchone()
            if call_row is None or inc_row is None:
                raise NotFoundError(f"Call or incident not found for call_id={call_id}")

            token = uuid.uuid4().hex[:16]
            now = _utc_now_iso()
            cur.execute(
                """
                INSERT INTO location_share_tokens (token, hospital_id, call_id, incident_id, phone_number, sms_status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (token, hospital_id, call_id, inc_row["id"], call_row["phone_number"], sms_status, now),
            )
            self._log_audit_locked(
                cur,
                hospital_id=hospital_id,
                entity_type="incident",
                entity_id=inc_row["id"],
                actor="SYSTEM_SMS",
                action="LOCATION_LINK_CREATED",
                new_value={"token": token, "sms_status": sms_status},
                reason=f"Location link generated for {call_row['phone_number'] or call_id}",
            )
            self._conn.commit()
            return {
                "token": token,
                "hospital_id": hospital_id,
                "call_id": call_id,
                "incident_id": inc_row["id"],
                "phone_number": call_row["phone_number"],
                "sms_status": sms_status,
            }

    def get_location_token(self, token: str) -> dict[str, Any] | None:
        """Retrieve token metadata if valid."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM location_share_tokens WHERE token = ?", (token,)
            ).fetchone()
            return dict(row) if row is not None else None

    def submit_location_by_token(
        self,
        token: str,
        *,
        lat: float,
        lon: float,
        location_text: str = "",
        landmark: str = "",
    ) -> dict[str, Any]:
        """Record caller-shared GPS coordinates from a location-sharing link."""
        with self._lock:
            cur = self._conn.cursor()
            tok = cur.execute(
                "SELECT * FROM location_share_tokens WHERE token = ?", (token,)
            ).fetchone()
            if tok is None:
                raise NotFoundError("Invalid location-share token")
            now = _utc_now_iso()
            cur.execute(
                "UPDATE location_share_tokens SET submitted_at = ? WHERE token = ?",
                (now, token),
            )
        return self.update_incident_location(
            tok["incident_id"],
            lat=lat,
            lon=lon,
            location_text=location_text or f"GPS ({lat:.5f}, {lon:.5f})",
            landmark=landmark,
            location_source="gps_link",
            actor=f"CALLER_LINK:{tok['phone_number'] or tok['call_id']}",
            hospital_id=tok["hospital_id"] if "hospital_id" in tok.keys() else DEFAULT_HOSPITAL_ID,
        )

    def update_incident_location(
        self,
        incident_id: str,
        *,
        lat: float | None = None,
        lon: float | None = None,
        location_text: str = "",
        landmark: str = "",
        location_source: str = "manual",
        actor: str = "DISPATCHER",
        hospital_id: str = DEFAULT_HOSPITAL_ID,
    ) -> dict[str, Any]:
        """Update incident GPS coordinates, landmark, or manual location entry."""
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            inc = cur.execute(
                "SELECT * FROM incidents WHERE id = ? AND hospital_id = ?", (incident_id, hospital_id)
            ).fetchone()
            if inc is None:
                raise NotFoundError(f"Incident {incident_id} not found")

            prev = {
                "lat": inc["lat"],
                "lon": inc["lon"],
                "location_text": inc["location_text"],
                "landmark": inc["landmark"],
                "location_source": inc["location_source"],
            }
            new_lat = lat if lat is not None else inc["lat"]
            new_lon = lon if lon is not None else inc["lon"]
            new_text = location_text or inc["location_text"]
            new_landmark = landmark or inc["landmark"]

            cur.execute(
                """
                UPDATE incidents SET
                    lat = ?,
                    lon = ?,
                    location_text = ?,
                    landmark = ?,
                    location_source = ?,
                    updated_at = ?
                WHERE id = ? AND hospital_id = ?
                """,
                (new_lat, new_lon, new_text, new_landmark, location_source, now, incident_id, hospital_id),
            )
            self._log_audit_locked(
                cur,
                hospital_id=hospital_id,
                entity_type="incident",
                entity_id=incident_id,
                actor=actor,
                action="LOCATION_UPDATED",
                previous_value=prev,
                new_value={
                    "lat": new_lat,
                    "lon": new_lon,
                    "location_text": new_text,
                    "landmark": new_landmark,
                    "location_source": location_source,
                },
                reason=f"Location updated via {location_source}",
            )
            self._conn.commit()
            updated = cur.execute("SELECT * FROM incidents WHERE id = ?", (incident_id,)).fetchone()
            result = self._row_to_incident(updated)

        result["nearest_ambulance"] = self.suggest_nearest_ambulance(
            result.get("lat"), result.get("lon"), hospital_id=hospital_id
        )
        return result

    def suggest_nearest_ambulance(
        self,
        lat: float | None,
        lon: float | None,
        *,
        hospital_id: str = DEFAULT_HOSPITAL_ID,
    ) -> dict[str, Any] | None:
        """Suggest the nearest available ambulance belonging to `hospital_id`."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM ambulances WHERE availability = 1 AND hospital_id = ? ORDER BY id ASC",
                (hospital_id,),
            ).fetchall()
        if not rows:
            return None

        if lat is None or lon is None:
            amb = self._row_to_ambulance(rows[0])
            amb["distance_km"] = None
            amb["eta_minutes"] = None
            return amb

        best: dict[str, Any] | None = None
        best_dist = float("inf")
        for r in rows:
            dist = haversine_km(lat, lon, r["lat"], r["lon"])
            if dist < best_dist:
                best_dist = dist
                best = self._row_to_ambulance(r)
                best["distance_km"] = dist
                best["eta_minutes"] = estimate_eta_minutes(dist)
        return best

    def confirm_dispatch(
        self,
        *,
        incident_id: str,
        ambulance_id: str,
        dispatcher_name: str,
        reason: str = "Dispatcher confirmed ambulance dispatch",
        hospital_id: str = DEFAULT_HOSPITAL_ID,
    ) -> dict[str, Any]:
        """Atomically assign a hospital's available ambulance to its incident; prevents cross-tenant & double assignment."""
        if not dispatcher_name.strip():
            raise ValueError("dispatcher_name is required to confirm dispatch")

        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                inc = cur.execute(
                    "SELECT * FROM incidents WHERE id = ? AND hospital_id = ?", (incident_id, hospital_id)
                ).fetchone()
                if inc is None:
                    raise NotFoundError(f"Incident {incident_id} not found")
                if inc["assigned_ambulance_id"] or inc["status"] == "DISPATCHED":
                    raise IncidentAlreadyDispatchedError(
                        f"Incident {incident_id} is already assigned to {inc['assigned_ambulance_id']}"
                    )

                amb = cur.execute(
                    "SELECT * FROM ambulances WHERE id = ? AND hospital_id = ?", (ambulance_id, hospital_id)
                ).fetchone()
                if amb is None:
                    raise NotFoundError(f"Ambulance {ambulance_id} not found")

                # Atomic conditional update guarantees one ambulance cannot be assigned twice.
                cur.execute(
                    """
                    UPDATE ambulances
                    SET availability = 0, assigned_incident_id = ?, updated_at = ?
                    WHERE id = ? AND hospital_id = ? AND availability = 1 AND assigned_incident_id IS NULL
                    """,
                    (incident_id, now, ambulance_id, hospital_id),
                )
                if cur.rowcount != 1:
                    raise AmbulanceAlreadyAssignedError(
                        f"Ambulance {ambulance_id} is already assigned to another incident"
                    )

                cur.execute(
                    """
                    UPDATE incidents
                    SET status = 'DISPATCHED', assigned_ambulance_id = ?, dispatched_at = ?, updated_at = ?
                    WHERE id = ? AND hospital_id = ?
                    """,
                    (ambulance_id, now, now, incident_id, hospital_id),
                )
                cur.execute(
                    "UPDATE calls SET status = 'DISPATCHED', updated_at = ? WHERE id = ? AND hospital_id = ?",
                    (now, inc["call_id"], hospital_id),
                )
                self._log_audit_locked(
                    cur,
                    hospital_id=hospital_id,
                    entity_type="dispatch",
                    entity_id=incident_id,
                    actor=dispatcher_name,
                    action="DISPATCH_CONFIRMED",
                    previous_value={"status": inc["status"], "ambulance_id": None},
                    new_value={"status": "DISPATCHED", "ambulance_id": ambulance_id},
                    reason=reason,
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

            updated_inc = cur.execute("SELECT * FROM incidents WHERE id = ?", (incident_id,)).fetchone()
            updated_amb = cur.execute("SELECT * FROM ambulances WHERE id = ?", (ambulance_id,)).fetchone()
            return {
                "status": "dispatched",
                "incident": self._row_to_incident(updated_inc),
                "ambulance": self._row_to_ambulance(updated_amb),
            }

    def override_incident_score(
        self,
        *,
        incident_id: str,
        new_score: int,
        dispatcher_name: str,
        reason: str,
        hospital_id: str = DEFAULT_HOSPITAL_ID,
    ) -> dict[str, Any]:
        """Allow a named human dispatcher to override urgency score with mandatory audit reason."""
        if not dispatcher_name.strip():
            raise ValueError("dispatcher_name is required")
        if not reason.strip():
            raise ValueError("reason is required for score override")
        clamped = max(0, min(100, int(new_score)))
        now = _utc_now_iso()

        with self._lock:
            cur = self._conn.cursor()
            inc = cur.execute(
                "SELECT * FROM incidents WHERE id = ? AND hospital_id = ?", (incident_id, hospital_id)
            ).fetchone()
            if inc is None:
                raise NotFoundError(f"Incident {incident_id} not found")
            prev_score = inc["score"]
            reasons = json.loads(inc["reasons"] or "[]")
            reasons.append(f"HUMAN_OVERRIDE ({clamped}) by {dispatcher_name}: {reason}")
            cur.execute(
                """
                UPDATE incidents
                SET score = ?, reasons = ?, human_overridden = 1, updated_at = ?
                WHERE id = ? AND hospital_id = ?
                """,
                (clamped, json.dumps(reasons), now, incident_id, hospital_id),
            )
            self._log_audit_locked(
                cur,
                hospital_id=hospital_id,
                entity_type="incident",
                entity_id=incident_id,
                actor=dispatcher_name,
                action="SCORE_OVERRIDDEN",
                previous_value={"score": prev_score},
                new_value={"score": clamped},
                reason=reason,
            )
            self._conn.commit()
            updated = cur.execute("SELECT * FROM incidents WHERE id = ?", (incident_id,)).fetchone()
            return self._row_to_incident(updated)

    def get_incident(
        self,
        incident_id: str,
        *,
        hospital_id: str = DEFAULT_HOSPITAL_ID,
    ) -> dict[str, Any] | None:
        """Fetch a single hospital-scoped incident enriched with caller/patient metadata and ambulance suggestion."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT i.*, c.phone_number, c.original_transcript, c.english_transcript,
                       c.flags, c.detected_language, c.status AS call_status,
                       c.output_wav_path, c.start_time,
                       COALESCE(p.priority_flag, 0) AS priority_customer,
                       COALESCE(p.name, 'Synthetic Caller') AS patient_name
                FROM incidents i
                JOIN calls c ON c.id = i.call_id
                LEFT JOIN patients p ON p.phone_number = c.phone_number AND p.hospital_id = c.hospital_id
                WHERE (i.id = ? OR i.call_id = ?) AND i.hospital_id = ?
                """,
                (incident_id, incident_id, hospital_id),
            ).fetchone()
        if row is None:
            return None
        item = self._enriched_incident_dict(row)
        nearest = self.suggest_nearest_ambulance(item.get("lat"), item.get("lon"), hospital_id=hospital_id)
        item["nearest_ambulance"] = nearest
        ambs = self.list_ambulances(hospital_id=hospital_id)
        free_count = sum(1 for a in ambs if a["availability"])
        eta_info = estimate_eta_range(
            travel_minutes=nearest.get("eta_minutes") if nearest else None,
            queue_position=1,
            free_ambulances=free_count,
            total_ambulances=len(ambs),
            uncertain_location=(item.get("lat") is None or item.get("lon") is None),
        )
        esc = build_escalation_advice(level=item["medical_level"], free_ambulances=free_count)
        item.update(eta_info)
        item["escalate_108"] = esc["escalate_108"]
        item["escalation_reason"] = esc["reason"]
        return item

    def list_queue(
        self,
        *,
        include_dispatched: bool = False,
        hospital_id: str = DEFAULT_HOSPITAL_ID,
    ) -> list[dict[str, Any]]:
        """Return prioritized incident queue for `hospital_id` ordered by strict spec."""
        with self._lock:
            sql = """
                SELECT i.*, c.phone_number, c.original_transcript, c.english_transcript,
                       c.flags, c.detected_language, c.status AS call_status,
                       c.output_wav_path, c.start_time,
                       COALESCE(p.priority_flag, 0) AS priority_customer,
                       COALESCE(p.name, 'Synthetic Caller') AS patient_name
                FROM incidents i
                JOIN calls c ON c.id = i.call_id
                LEFT JOIN patients p ON p.phone_number = c.phone_number AND p.hospital_id = c.hospital_id
                WHERE i.hospital_id = ?
            """
            if not include_dispatched:
                sql += " AND i.status NOT IN ('DISPATCHED', 'COMPLETED')"
            rows = self._conn.execute(sql, (hospital_id,)).fetchall()

        ambs = self.list_ambulances(hospital_id=hospital_id)
        free_count = sum(1 for a in ambs if a["availability"])
        total_ambs = len(ambs)

        enriched = []
        for r in rows:
            item = self._enriched_incident_dict(r)
            if item["status"] not in ("DISPATCHED", "COMPLETED"):
                item["nearest_ambulance"] = self.suggest_nearest_ambulance(
                    item.get("lat"), item.get("lon"), hospital_id=hospital_id
                )
            else:
                item["nearest_ambulance"] = None
            enriched.append(item)

        ordered = sort_queue_items(enriched)
        waiting_pos = 0
        for item in ordered:
            if item["status"] not in ("DISPATCHED", "COMPLETED"):
                waiting_pos += 1
                nearest = item.get("nearest_ambulance")
                eta_info = estimate_eta_range(
                    travel_minutes=nearest.get("eta_minutes") if nearest else None,
                    queue_position=waiting_pos,
                    free_ambulances=free_count,
                    total_ambulances=total_ambs,
                    uncertain_location=(item.get("lat") is None or item.get("lon") is None),
                )
                esc = build_escalation_advice(level=item["medical_level"], free_ambulances=free_count)
                item.update(eta_info)
                item["queue_rank"] = waiting_pos
                item["escalate_108"] = esc["escalate_108"]
                item["escalation_reason"] = esc["reason"]
            else:
                item["eta_min_minutes"] = None
                item["eta_max_minutes"] = None
                item["eta_range"] = "Dispatched / completed"
                item["escalate_108"] = False
                item["escalation_reason"] = ""
        return ordered

    def release_ambulance(
        self,
        ambulance_id: str,
        *,
        actor: str = "DISPATCHER",
        reason: str = "Trip completed / ambulance returned to available duty",
        hospital_id: str = DEFAULT_HOSPITAL_ID,
    ) -> dict[str, Any]:
        """Mark a hospital's dispatched ambulance available again and complete its active incident."""
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            amb = cur.execute(
                "SELECT * FROM ambulances WHERE id = ? AND hospital_id = ?", (ambulance_id, hospital_id)
            ).fetchone()
            if amb is None:
                raise NotFoundError(f"Ambulance {ambulance_id} not found")
            prev_inc = amb["assigned_incident_id"]
            cur.execute(
                "UPDATE ambulances SET availability = 1, assigned_incident_id = NULL, updated_at = ? WHERE id = ? AND hospital_id = ?",
                (now, ambulance_id, hospital_id),
            )
            if prev_inc:
                cur.execute(
                    "UPDATE incidents SET status = 'COMPLETED', updated_at = ? WHERE id = ? AND hospital_id = ? AND status = 'DISPATCHED'",
                    (now, prev_inc, hospital_id),
                )
            self._log_audit_locked(
                cur,
                hospital_id=hospital_id,
                entity_type="ambulance",
                entity_id=ambulance_id,
                actor=actor,
                action="AMBULANCE_RELEASED",
                previous_value={"availability": bool(amb["availability"]), "assigned_incident_id": prev_inc},
                new_value={"availability": True, "assigned_incident_id": None},
                reason=reason,
            )
            self._conn.commit()
            updated = cur.execute("SELECT * FROM ambulances WHERE id = ?", (ambulance_id,)).fetchone()
            return self._row_to_ambulance(updated)

    def release_all_ambulances(
        self,
        *,
        actor: str = "DISPATCHER",
        reason: str = "Fleet reset: all ambulances marked available",
        hospital_id: str = DEFAULT_HOSPITAL_ID,
    ) -> list[dict[str, Any]]:
        """Free every ambulance in `hospital_id` and transition its DISPATCHED incidents to COMPLETED."""
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                "UPDATE ambulances SET availability = 1, assigned_incident_id = NULL, updated_at = ? WHERE hospital_id = ?",
                (now, hospital_id),
            )
            cur.execute(
                "UPDATE incidents SET status = 'COMPLETED', updated_at = ? WHERE status = 'DISPATCHED' AND hospital_id = ?",
                (now, hospital_id),
            )
            self._log_audit_locked(
                cur,
                hospital_id=hospital_id,
                entity_type="ambulance",
                entity_id="ALL",
                actor=actor,
                action="ALL_AMBULANCES_RELEASED",
                reason=reason,
            )
            self._conn.commit()
        return self.list_ambulances(hospital_id=hospital_id)

    def delete_call(self, call_id: str, *, hospital_id: str = DEFAULT_HOSPITAL_ID) -> bool:
        """Delete a single hospital-owned call/incident and release its ambulance."""
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            inc = cur.execute(
                "SELECT id, assigned_ambulance_id FROM incidents WHERE call_id = ? AND hospital_id = ?",
                (call_id, hospital_id),
            ).fetchone()
            if inc and inc["assigned_ambulance_id"]:
                cur.execute(
                    "UPDATE ambulances SET availability = 1, assigned_incident_id = NULL, updated_at = ? WHERE assigned_incident_id = ? AND hospital_id = ?",
                    (now, inc["id"], hospital_id),
                )
            cur.execute("DELETE FROM calls WHERE id = ? AND hospital_id = ?", (call_id, hospital_id))
            deleted = cur.rowcount > 0
            self._conn.commit()
            return deleted

    def clear_calls(
        self,
        *,
        mode: str = "demo",
        hospital_id: str = DEFAULT_HOSPITAL_ID,
    ) -> dict[str, int]:
        """Remove either demo/synthetic calls or all calls for `hospital_id` cleanly."""
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            if mode == "all":
                cur.execute(
                    "UPDATE ambulances SET availability = 1, assigned_incident_id = NULL, updated_at = ? WHERE hospital_id = ?",
                    (now, hospital_id),
                )
                count = cur.execute("SELECT COUNT(*) FROM calls WHERE hospital_id = ?", (hospital_id,)).fetchone()[0]
                for tbl in (
                    "followups",
                    "tracking_tokens",
                    "sms_messages",
                    "voice_callbacks",
                    "location_share_tokens",
                    "incidents",
                    "calls",
                ):
                    cur.execute(f"DELETE FROM {tbl} WHERE hospital_id = ?", (hospital_id,))
                self._conn.commit()
                return {"deleted_calls": int(count)}

            # Demo/synthetic filter scoped to hospital_id
            demo_rows = cur.execute(
                """
                SELECT c.id AS call_id, i.id AS incident_id
                FROM calls c
                LEFT JOIN incidents i ON i.call_id = c.id
                WHERE c.hospital_id = ?
                  AND (
                    c.id LIKE 'sim-%'
                    OR c.id LIKE 'CA%'
                    OR c.id LIKE 'mic-%'
                    OR c.phone_number LIKE '+919000%'
                  )
                """,
                (hospital_id,),
            ).fetchall()
            demo_cids = [r["call_id"] for r in demo_rows]
            demo_iids = [r["incident_id"] for r in demo_rows if r["incident_id"]]
            for iid in demo_iids:
                cur.execute(
                    "UPDATE ambulances SET availability = 1, assigned_incident_id = NULL, updated_at = ? WHERE assigned_incident_id = ? AND hospital_id = ?",
                    (now, iid, hospital_id),
                )
            for cid in demo_cids:
                cur.execute("DELETE FROM calls WHERE id = ? AND hospital_id = ?", (cid, hospital_id))
            self._conn.commit()
            return {"deleted_calls": len(demo_cids)}

    def clear_audit_logs(self, *, hospital_id: str = DEFAULT_HOSPITAL_ID) -> int:
        """Delete audit_log entries belonging to `hospital_id`."""
        with self._lock:
            cur = self._conn.cursor()
            count = cur.execute("SELECT COUNT(*) FROM audit_log WHERE hospital_id = ?", (hospital_id,)).fetchone()[0]
            cur.execute("DELETE FROM audit_log WHERE hospital_id = ?", (hospital_id,))
            self._conn.commit()
            return int(count)

    def list_ambulances(self, *, hospital_id: str = DEFAULT_HOSPITAL_ID) -> list[dict[str, Any]]:
        """List all ambulances belonging to `hospital_id` with current availability and assignment."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM ambulances WHERE hospital_id = ? ORDER BY id ASC",
                (hospital_id,),
            ).fetchall()
        return [self._row_to_ambulance(r) for r in rows]

    def list_patients(self, *, hospital_id: str = DEFAULT_HOSPITAL_ID) -> list[dict[str, Any]]:
        """List patient / VIP records belonging to `hospital_id`."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM patients WHERE hospital_id = ? ORDER BY created_at DESC",
                (hospital_id,),
            ).fetchall()
        return [self._row_to_patient(r) for r in rows]

    def list_audit_logs(
        self,
        limit: int = 100,
        *,
        hospital_id: str = DEFAULT_HOSPITAL_ID,
    ) -> list[dict[str, Any]]:
        """List immutable audit log entries for `hospital_id` newest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM audit_log WHERE hospital_id = ? ORDER BY id DESC LIMIT ?",
                (hospital_id, limit),
            ).fetchall()
        return [
            {
                "id": r["id"],
                "hospital_id": r["hospital_id"] if "hospital_id" in r.keys() else DEFAULT_HOSPITAL_ID,
                "entity_type": r["entity_type"],
                "entity_id": r["entity_id"],
                "actor": r["actor"],
                "action": r["action"],
                "previous_value": json.loads(r["previous_value"]) if r["previous_value"] else None,
                "new_value": json.loads(r["new_value"]) if r["new_value"] else None,
                "reason": r["reason"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def list_recordings(
        self,
        limit: int = 100,
        *,
        hospital_id: str = DEFAULT_HOSPITAL_ID,
    ) -> list[dict[str, Any]]:
        """List recorded calls from DB belonging to `hospital_id` joined with incident triage scores."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT c.id AS call_id, c.hospital_id, c.phone_number, c.start_time, c.status AS call_status,
                       c.original_transcript, c.english_transcript, c.flags, c.detected_language,
                       c.output_wav_path, c.updated_at,
                       i.id AS incident_id, i.score, i.symptoms, i.status AS incident_status,
                       i.assigned_ambulance_id, i.landmark
                FROM calls c
                LEFT JOIN incidents i ON i.call_id = c.id
                WHERE c.hospital_id = ? AND c.output_wav_path IS NOT NULL AND c.output_wav_path != ''
                ORDER BY c.start_time DESC
                LIMIT ?
                """,
                (hospital_id, limit),
            ).fetchall()
        return [
            {
                "hospital_id": r["hospital_id"] if "hospital_id" in r.keys() else DEFAULT_HOSPITAL_ID,
                "call_id": r["call_id"],
                "incident_id": r["incident_id"],
                "phone_number": r["phone_number"],
                "start_time": r["start_time"],
                "call_status": r["call_status"],
                "incident_status": r["incident_status"],
                "medical_score": r["score"],
                "symptoms": json.loads(r["symptoms"] or "[]"),
                "flags": json.loads(r["flags"] or "[]"),
                "detected_language": r["detected_language"],
                "original_transcript": r["original_transcript"],
                "english_transcript": r["english_transcript"],
                "output_wav_path": r["output_wav_path"],
                "assigned_ambulance_id": r["assigned_ambulance_id"],
                "landmark": r["landmark"] or "",
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]

    def schedule_followup(
        self,
        *,
        incident_id: str,
        scheduled_at: str | None = None,
        actor: str = "SYSTEM_FOLLOWUP",
        hospital_id: str = DEFAULT_HOSPITAL_ID,
    ) -> dict[str, Any]:
        """Schedule a post-dispatch follow-up callback record for a hospital's dispatched incident."""
        now = _utc_now_iso()
        sched = scheduled_at or now
        with self._lock:
            cur = self._conn.cursor()
            row = cur.execute(
                """
                SELECT i.*, c.phone_number
                FROM incidents i
                JOIN calls c ON c.id = i.call_id
                WHERE (i.id = ? OR i.call_id = ?) AND i.hospital_id = ?
                """,
                (incident_id, incident_id, hospital_id),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"Incident {incident_id} not found")

            existing = cur.execute(
                "SELECT * FROM followups WHERE incident_id = ? AND hospital_id = ? AND status = 'PENDING'",
                (row["id"], hospital_id),
            ).fetchone()
            if existing is not None:
                return self._row_to_followup(existing)

            fup_id = f"fup-{uuid.uuid4().hex[:8]}"
            cur.execute(
                """
                INSERT INTO followups (
                    id, hospital_id, incident_id, call_id, phone_number, status,
                    scheduled_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'PENDING', ?, ?, ?)
                """,
                (fup_id, hospital_id, row["id"], row["call_id"], row["phone_number"], sched, now, now),
            )
            self._log_audit_locked(
                cur,
                hospital_id=hospital_id,
                entity_type="followup",
                entity_id=fup_id,
                actor=actor,
                action="FOLLOWUP_SCHEDULED",
                new_value={"incident_id": row["id"], "phone_number": row["phone_number"], "scheduled_at": sched},
                reason="Post-dispatch ambulance arrival check scheduled",
            )
            self._conn.commit()
            created = cur.execute("SELECT * FROM followups WHERE id = ?", (fup_id,)).fetchone()
            return self._row_to_followup(created)

    def get_followup(
        self,
        followup_id: str,
        *,
        hospital_id: str = DEFAULT_HOSPITAL_ID,
    ) -> dict[str, Any] | None:
        """Fetch a follow-up record by ID scoped to `hospital_id`."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM followups WHERE id = ? AND hospital_id = ?", (followup_id, hospital_id)
            ).fetchone()
            return self._row_to_followup(row) if row is not None else None

    def list_followups(
        self,
        incident_id: str | None = None,
        *,
        hospital_id: str = DEFAULT_HOSPITAL_ID,
    ) -> list[dict[str, Any]]:
        """List post-dispatch follow-ups for `hospital_id` newest first."""
        with self._lock:
            if incident_id:
                rows = self._conn.execute(
                    "SELECT * FROM followups WHERE hospital_id = ? AND incident_id = ? ORDER BY created_at DESC",
                    (hospital_id, incident_id),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM followups WHERE hospital_id = ? ORDER BY created_at DESC",
                    (hospital_id,),
                ).fetchall()
        return [self._row_to_followup(r) for r in rows]

    def record_followup_outcome(
        self,
        *,
        followup_id: str,
        status: str,
        ambulance_arrived: bool | None,
        more_help_needed: bool | None,
        caller_response: str,
        dispatcher_alert_created: bool,
        actor: str = "SYSTEM_FOLLOWUP",
        hospital_id: str = DEFAULT_HOSPITAL_ID,
    ) -> dict[str, Any]:
        """Persist follow-up call outcome and audit entry scoped to `hospital_id`."""
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            existing = cur.execute(
                "SELECT * FROM followups WHERE id = ? AND hospital_id = ?", (followup_id, hospital_id)
            ).fetchone()
            if existing is None:
                raise NotFoundError(f"Follow-up {followup_id} not found")

            cur.execute(
                """
                UPDATE followups
                SET status = ?,
                    ambulance_arrived = ?,
                    more_help_needed = ?,
                    caller_response = ?,
                    dispatcher_alert_created = ?,
                    attempt_count = attempt_count + 1,
                    attempted_at = ?,
                    updated_at = ?
                WHERE id = ? AND hospital_id = ?
                """,
                (
                    status,
                    None if ambulance_arrived is None else (1 if ambulance_arrived else 0),
                    None if more_help_needed is None else (1 if more_help_needed else 0),
                    caller_response,
                    1 if dispatcher_alert_created else 0,
                    now,
                    now,
                    followup_id,
                    hospital_id,
                ),
            )
            self._log_audit_locked(
                cur,
                hospital_id=hospital_id,
                entity_type="followup",
                entity_id=followup_id,
                actor=actor,
                action="FOLLOWUP_ALERT_CREATED" if dispatcher_alert_created else "FOLLOWUP_COMPLETED",
                previous_value={"status": existing["status"]},
                new_value={
                    "status": status,
                    "ambulance_arrived": ambulance_arrived,
                    "more_help_needed": more_help_needed,
                    "dispatcher_alert_created": dispatcher_alert_created,
                },
                reason=caller_response or status,
            )
            self._conn.commit()
            updated = cur.execute("SELECT * FROM followups WHERE id = ?", (followup_id,)).fetchone()
            return self._row_to_followup(updated)

    def _row_to_followup(self, r: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": r["id"],
            "hospital_id": r["hospital_id"] if "hospital_id" in r.keys() else DEFAULT_HOSPITAL_ID,
            "incident_id": r["incident_id"],
            "call_id": r["call_id"],
            "phone_number": r["phone_number"],
            "status": r["status"],
            "ambulance_arrived": None if r["ambulance_arrived"] is None else bool(r["ambulance_arrived"]),
            "more_help_needed": None if r["more_help_needed"] is None else bool(r["more_help_needed"]),
            "caller_response": r["caller_response"],
            "dispatcher_alert_created": bool(r["dispatcher_alert_created"]),
            "attempt_count": int(r["attempt_count"]),
            "scheduled_at": r["scheduled_at"],
            "attempted_at": r["attempted_at"],
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }

    def set_confirmation_state(
        self,
        *,
        incident_id: str,
        confirmation_state: str,
        actor: str = "SYSTEM",
        reason: str = "",
        hospital_id: str = DEFAULT_HOSPITAL_ID,
    ) -> dict[str, Any]:
        """Update caller confirmation state scoped to `hospital_id`."""
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            inc = cur.execute(
                "SELECT * FROM incidents WHERE (id = ? OR call_id = ?) AND hospital_id = ?",
                (incident_id, incident_id, hospital_id),
            ).fetchone()
            if inc is None:
                raise NotFoundError(f"Incident {incident_id} not found")
            prev = inc["confirmation_state"] if "confirmation_state" in inc.keys() else "PENDING"
            cur.execute(
                "UPDATE incidents SET confirmation_state = ?, updated_at = ? WHERE id = ?",
                (confirmation_state, now, inc["id"]),
            )
            self._log_audit_locked(
                cur,
                hospital_id=hospital_id,
                entity_type="incident",
                entity_id=inc["id"],
                actor=actor,
                action="CONFIRMATION_STATE_CHANGED",
                previous_value={"confirmation_state": prev},
                new_value={"confirmation_state": confirmation_state},
                reason=reason or confirmation_state,
            )
            self._conn.commit()
        return self.get_incident(inc["id"], hospital_id=hospital_id) or {}

    def create_tracking_token(
        self,
        *,
        incident_id: str,
        ttl_seconds: int = 3600,
        hospital_id: str = DEFAULT_HOSPITAL_ID,
    ) -> dict[str, Any]:
        """Create a private expiring tracking link token for the caller."""
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat()
        expires_at = (now_dt + timedelta(seconds=max(1, int(ttl_seconds)))).isoformat()
        with self._lock:
            cur = self._conn.cursor()
            inc = cur.execute(
                "SELECT * FROM incidents WHERE (id = ? OR call_id = ?) AND hospital_id = ?",
                (incident_id, incident_id, hospital_id),
            ).fetchone()
            if inc is None:
                raise NotFoundError(f"Incident {incident_id} not found")
            token = uuid.uuid4().hex[:20]
            cur.execute(
                "INSERT INTO tracking_tokens (token, hospital_id, incident_id, call_id, expires_at, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (token, hospital_id, inc["id"], inc["call_id"], expires_at, now),
            )
            self._conn.commit()
            return {
                "token": token,
                "hospital_id": hospital_id,
                "incident_id": inc["id"],
                "call_id": inc["call_id"],
                "expires_at": expires_at,
            }

    def get_tracking_view(self, token: str) -> dict[str, Any] | None:
        """Retrieve sanitized live tracking state for a private tracking token."""
        with self._lock:
            row = self._conn.execute("SELECT * FROM tracking_tokens WHERE token = ?", (token,)).fetchone()
        if row is None:
            return None
        now_dt = datetime.now(timezone.utc)
        exp_dt = datetime.fromisoformat(row["expires_at"])
        if exp_dt.tzinfo is None:
            exp_dt = exp_dt.replace(tzinfo=timezone.utc)
        if now_dt > exp_dt:
            return {"expired": True, "expires_at": row["expires_at"]}

        hid = row["hospital_id"] if "hospital_id" in row.keys() else DEFAULT_HOSPITAL_ID
        inc = self.get_incident(row["incident_id"], hospital_id=hid)
        if inc is None:
            return None
        amb = None
        if inc.get("assigned_ambulance_id"):
            amb = next((a for a in self.list_ambulances(hospital_id=hid) if a["id"] == inc["assigned_ambulance_id"]), None)
        return {
            "expired": False,
            "hospital_id": hid,
            "incident_id": inc["incident_id"],
            "status": inc["status"],
            "medical_level": inc["medical_level"],
            "confirmation_state": inc["confirmation_state"],
            "confirmation_rule": inc["confirmation_rule"],
            "eta_range": inc.get("eta_range", ""),
            "assigned_ambulance": amb,
            "landmark": inc.get("landmark") or inc.get("location_text") or "",
            "expires_at": row["expires_at"],
        }

    # -----------------------------------------------------------------
    # Phase 9: SMS Outbox & Delivery Status Tracking
    # -----------------------------------------------------------------
    def create_sms_message(
        self,
        *,
        incident_id: str | None,
        call_id: str | None,
        to_phone: str,
        template_key: str,
        dlt_entity_id: str,
        dlt_template_id: str,
        sender_id: str,
        body: str,
        max_retries: int = 2,
        status: str = "queued",
        actor: str = "SYSTEM",
        hospital_id: str = DEFAULT_HOSPITAL_ID,
    ) -> dict[str, Any]:
        """Persist an outbound SMS job scoped to `hospital_id`."""
        now = _utc_now_iso()
        sms_id = f"SMS-{uuid.uuid4().hex[:12].upper()}"
        with self._lock:
            cur = self._conn.cursor()
            hid = self._ensure_hospital_locked(cur, hospital_id)
            cur.execute(
                """
                INSERT INTO sms_messages (
                    id, hospital_id, incident_id, call_id, to_phone, template_key,
                    dlt_entity_id, dlt_template_id, sender_id, body,
                    provider_message_id, status, attempts, max_retries,
                    last_error, created_at, updated_at, sent_at, delivered_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, 0, ?, '', ?, ?, NULL, NULL)
                """,
                (
                    sms_id,
                    hid,
                    incident_id,
                    call_id,
                    to_phone,
                    template_key,
                    dlt_entity_id,
                    dlt_template_id,
                    sender_id,
                    body,
                    status,
                    max(0, int(max_retries)),
                    now,
                    now,
                ),
            )
            self._log_audit_locked(
                cur,
                hospital_id=hid,
                entity_type="sms",
                entity_id=sms_id,
                actor=actor,
                action="SMS_QUEUED",
                new_value={"template_key": template_key, "to_phone": to_phone, "status": status},
                reason=f"Queued DLT SMS ({template_key})",
            )
            self._conn.commit()
            row = cur.execute("SELECT * FROM sms_messages WHERE id = ?", (sms_id,)).fetchone()
            return self._row_to_sms(row)

    def get_sms_message(
        self,
        sms_id: str,
        *,
        hospital_id: str = DEFAULT_HOSPITAL_ID,
    ) -> dict[str, Any] | None:
        """Retrieve a single SMS message record scoped to `hospital_id`."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sms_messages WHERE id = ? AND hospital_id = ?", (sms_id, hospital_id)
            ).fetchone()
        return self._row_to_sms(row) if row is not None else None

    def list_sms_messages(
        self,
        *,
        incident_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
        hospital_id: str = DEFAULT_HOSPITAL_ID,
    ) -> list[dict[str, Any]]:
        """List SMS outbox entries for `hospital_id` newest first with optional filters."""
        with self._lock:
            clauses: list[str] = ["hospital_id = ?"]
            params: list[Any] = [hospital_id]
            if incident_id:
                clauses.append("incident_id = ?")
                params.append(incident_id)
            if status:
                clauses.append("status = ?")
                params.append(status)
            where = f"WHERE {' AND '.join(clauses)}"
            params.append(int(limit))
            rows = self._conn.execute(
                f"SELECT * FROM sms_messages {where} ORDER BY created_at DESC LIMIT ?",
                tuple(params),
            ).fetchall()
        return [self._row_to_sms(r) for r in rows]

    def update_sms_delivery(
        self,
        sms_id: str,
        *,
        status: str,
        attempts: int | None = None,
        provider_message_id: str | None = None,
        last_error: str | None = None,
        sent_at: str | None = None,
        delivered_at: str | None = None,
        actor: str = "SMS_WORKER",
        reason: str = "",
    ) -> dict[str, Any]:
        """Update SMS delivery state after a send attempt or retry."""
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            existing = cur.execute("SELECT * FROM sms_messages WHERE id = ?", (sms_id,)).fetchone()
            if existing is None:
                raise NotFoundError(f"SMS message {sms_id} not found")
            new_attempts = int(existing["attempts"]) if attempts is None else int(attempts)
            new_pid = existing["provider_message_id"] if provider_message_id is None else provider_message_id
            new_err = existing["last_error"] if last_error is None else last_error
            new_sent = existing["sent_at"] if sent_at is None else sent_at
            new_deliv = existing["delivered_at"] if delivered_at is None else delivered_at
            cur.execute(
                """
                UPDATE sms_messages
                SET status = ?, attempts = ?, provider_message_id = ?, last_error = ?,
                    sent_at = ?, delivered_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (status, new_attempts, new_pid, new_err, new_sent, new_deliv, now, sms_id),
            )
            if status in ("sent", "delivered", "simulated", "failed") or reason:
                self._log_audit_locked(
                    cur,
                    hospital_id=existing["hospital_id"] if "hospital_id" in existing.keys() else DEFAULT_HOSPITAL_ID,
                    entity_type="sms",
                    entity_id=sms_id,
                    actor=actor,
                    action=f"SMS_{status.upper()}",
                    previous_value={"status": existing["status"], "attempts": int(existing["attempts"])},
                    new_value={"status": status, "provider_message_id": new_pid, "error": new_err},
                    reason=reason or new_err or f"SMS status updated to {status}",
                )
            self._conn.commit()
            updated = cur.execute("SELECT * FROM sms_messages WHERE id = ?", (sms_id,)).fetchone()
            return self._row_to_sms(updated)

    def update_sms_by_provider_id(
        self,
        provider_message_id: str,
        *,
        status: str,
        last_error: str = "",
        delivered_at: str | None = None,
        actor: str = "EXOTEL_WEBHOOK",
    ) -> dict[str, Any] | None:
        """Update SMS delivery record from Exotel StatusCallback using provider SID."""
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            existing = cur.execute(
                "SELECT * FROM sms_messages WHERE provider_message_id = ? ORDER BY created_at DESC LIMIT 1",
                (provider_message_id,),
            ).fetchone()
            if existing is None:
                return None
            new_deliv = delivered_at or (now if status == "delivered" else existing["delivered_at"])
            new_err = last_error if last_error else existing["last_error"]
            cur.execute(
                """
                UPDATE sms_messages
                SET status = ?, last_error = ?, delivered_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (status, new_err, new_deliv, now, existing["id"]),
            )
            self._log_audit_locked(
                cur,
                hospital_id=existing["hospital_id"] if "hospital_id" in existing.keys() else DEFAULT_HOSPITAL_ID,
                entity_type="sms",
                entity_id=existing["id"],
                actor=actor,
                action=f"SMS_CALLBACK_{status.upper()}",
                previous_value={"status": existing["status"]},
                new_value={"status": status, "provider_message_id": provider_message_id, "error": new_err},
                reason=new_err or f"Exotel delivery callback: {status}",
            )
            self._conn.commit()
            updated = cur.execute("SELECT * FROM sms_messages WHERE id = ?", (existing["id"],)).fetchone()
            return self._row_to_sms(updated)

    def update_incident_eta_range(self, incident_id: str, eta_range_text: str) -> None:
        """Persist latest computed ETA range string for change detection."""
        now = _utc_now_iso()
        with self._lock:
            self._conn.execute(
                "UPDATE incidents SET eta_range_text = ?, updated_at = ? WHERE id = ?",
                (eta_range_text, now, incident_id),
            )
            self._conn.commit()

    def _row_to_sms(self, r: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": r["id"],
            "hospital_id": r["hospital_id"] if "hospital_id" in r.keys() else DEFAULT_HOSPITAL_ID,
            "incident_id": r["incident_id"],
            "call_id": r["call_id"],
            "to_phone": r["to_phone"],
            "template_key": r["template_key"],
            "dlt_entity_id": r["dlt_entity_id"],
            "dlt_template_id": r["dlt_template_id"],
            "sender_id": r["sender_id"],
            "body": r["body"],
            "provider_message_id": r["provider_message_id"],
            "status": r["status"],
            "attempts": int(r["attempts"]),
            "max_retries": int(r["max_retries"]),
            "last_error": r["last_error"],
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
            "sent_at": r["sent_at"],
            "delivered_at": r["delivered_at"],
        }

    # -----------------------------------------------------------------
    # Phase 10: AI Voice Callbacks & DTMF Confirmation
    # -----------------------------------------------------------------
    def create_voice_callback(
        self,
        *,
        incident_id: str | None,
        call_id: str | None,
        phone_number: str,
        purpose: str = "confirmation",
        language_code: str = "en-IN",
        medical_level: int = 3,
        max_retries: int = 2,
        bot_script_played: str = "",
        actor: str = "SYSTEM",
        hospital_id: str = DEFAULT_HOSPITAL_ID,
    ) -> dict[str, Any]:
        """Create a new AI voice callback tracking record scoped to `hospital_id`."""
        now = _utc_now_iso()
        cb_id = f"CB-{uuid.uuid4().hex[:12].upper()}"
        with self._lock:
            cur = self._conn.cursor()
            hid = self._ensure_hospital_locked(cur, hospital_id)
            cur.execute(
                """
                INSERT INTO voice_callbacks (
                    id, hospital_id, incident_id, call_id, phone_number, purpose, language_code,
                    medical_level, exotel_call_sid, status, attempt_count, max_retries,
                    dtmf_received, unclear_count, worsening_reported, transfer_requested,
                    ambulance_arrived, more_help_needed, outcome, last_transcript,
                    bot_script_played, last_error, created_at, updated_at, completed_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', 'QUEUED', 0, ?, '', 0, 0, 0, NULL, NULL, '', '', ?, '', ?, ?, NULL)
                """,
                (
                    cb_id,
                    hid,
                    incident_id,
                    call_id,
                    phone_number,
                    purpose,
                    language_code or "en-IN",
                    int(medical_level),
                    max(0, int(max_retries)),
                    bot_script_played,
                    now,
                    now,
                ),
            )
            self._log_audit_locked(
                cur,
                hospital_id=hid,
                entity_type="voice_callback",
                entity_id=cb_id,
                actor=actor,
                action="VOICE_CALLBACK_CREATED",
                new_value={"incident_id": incident_id, "purpose": purpose, "phone_number": phone_number},
                reason=f"Initiated AI voice callback ({purpose})",
            )
            self._conn.commit()
            row = cur.execute("SELECT * FROM voice_callbacks WHERE id = ?", (cb_id,)).fetchone()
            return self._row_to_voice_callback(row)

    def get_voice_callback(
        self,
        callback_id: str,
        *,
        hospital_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Fetch a single AI voice callback by ID (optionally scoped to hospital_id)."""
        with self._lock:
            if hospital_id is not None:
                row = self._conn.execute(
                    "SELECT * FROM voice_callbacks WHERE id = ? AND hospital_id = ?",
                    (callback_id, hospital_id),
                ).fetchone()
            else:
                row = self._conn.execute("SELECT * FROM voice_callbacks WHERE id = ?", (callback_id,)).fetchone()
        return self._row_to_voice_callback(row) if row is not None else None

    def get_voice_callback_by_exotel_sid(self, exotel_call_sid: str) -> dict[str, Any] | None:
        """Lookup callback record by Exotel outbound CallSid."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM voice_callbacks WHERE exotel_call_sid = ? ORDER BY created_at DESC LIMIT 1",
                (exotel_call_sid,),
            ).fetchone()
        return self._row_to_voice_callback(row) if row is not None else None

    def list_voice_callbacks(
        self,
        *,
        incident_id: str | None = None,
        limit: int = 100,
        hospital_id: str = DEFAULT_HOSPITAL_ID,
    ) -> list[dict[str, Any]]:
        """List AI voice callbacks for `hospital_id` newest first."""
        with self._lock:
            if incident_id:
                rows = self._conn.execute(
                    "SELECT * FROM voice_callbacks WHERE hospital_id = ? AND incident_id = ? ORDER BY created_at DESC LIMIT ?",
                    (hospital_id, incident_id, int(limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM voice_callbacks WHERE hospital_id = ? ORDER BY created_at DESC LIMIT ?",
                    (hospital_id, int(limit)),
                ).fetchall()
        return [self._row_to_voice_callback(r) for r in rows]

    def update_voice_callback(
        self,
        callback_id: str,
        *,
        actor: str = "VOICE_CALLBACK",
        reason: str = "",
        **fields: Any,
    ) -> dict[str, Any]:
        """Update fields on a voice_callbacks row and optionally log an audit entry."""
        allowed = {
            "exotel_call_sid",
            "status",
            "attempt_count",
            "dtmf_received",
            "unclear_count",
            "worsening_reported",
            "transfer_requested",
            "ambulance_arrived",
            "more_help_needed",
            "outcome",
            "last_transcript",
            "bot_script_played",
            "last_error",
            "completed_at",
        }
        updates: dict[str, Any] = {}
        for k, v in fields.items():
            if k not in allowed:
                continue
            if k in {"worsening_reported", "transfer_requested"}:
                updates[k] = 1 if v else 0
            elif k in {"ambulance_arrived", "more_help_needed"}:
                updates[k] = None if v is None else (1 if v else 0)
            else:
                updates[k] = v

        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            existing = cur.execute("SELECT * FROM voice_callbacks WHERE id = ?", (callback_id,)).fetchone()
            if existing is None:
                raise NotFoundError(f"Voice callback {callback_id} not found")
            if updates:
                updates["updated_at"] = now
                set_clause = ", ".join(f"{col} = ?" for col in updates)
                cur.execute(
                    f"UPDATE voice_callbacks SET {set_clause} WHERE id = ?",
                    (*updates.values(), callback_id),
                )
            if reason or "status" in updates or "outcome" in updates:
                self._log_audit_locked(
                    cur,
                    hospital_id=existing["hospital_id"] if "hospital_id" in existing.keys() else DEFAULT_HOSPITAL_ID,
                    entity_type="voice_callback",
                    entity_id=callback_id,
                    actor=actor,
                    action=f"CALLBACK_{str(updates.get('outcome') or updates.get('status') or 'UPDATED').upper()}",
                    previous_value={"status": existing["status"], "outcome": existing["outcome"]},
                    new_value=updates,
                    reason=reason or str(updates.get("outcome") or updates.get("status") or ""),
                )
            self._conn.commit()
            row = cur.execute("SELECT * FROM voice_callbacks WHERE id = ?", (callback_id,)).fetchone()
            return self._row_to_voice_callback(row)

    def _row_to_voice_callback(self, r: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": r["id"],
            "hospital_id": r["hospital_id"] if "hospital_id" in r.keys() else DEFAULT_HOSPITAL_ID,
            "incident_id": r["incident_id"],
            "call_id": r["call_id"],
            "phone_number": r["phone_number"],
            "purpose": r["purpose"],
            "language_code": r["language_code"],
            "medical_level": int(r["medical_level"]),
            "exotel_call_sid": r["exotel_call_sid"],
            "status": r["status"],
            "attempt_count": int(r["attempt_count"]),
            "max_retries": int(r["max_retries"]),
            "dtmf_received": r["dtmf_received"],
            "unclear_count": int(r["unclear_count"]),
            "worsening_reported": bool(r["worsening_reported"]),
            "transfer_requested": bool(r["transfer_requested"]),
            "ambulance_arrived": None if r["ambulance_arrived"] is None else bool(r["ambulance_arrived"]),
            "more_help_needed": None if r["more_help_needed"] is None else bool(r["more_help_needed"]),
            "outcome": r["outcome"],
            "last_transcript": r["last_transcript"],
            "bot_script_played": r["bot_script_played"],
            "last_error": r["last_error"],
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
            "completed_at": r["completed_at"],
        }

    def _row_to_patient(self, r: sqlite3.Row) -> dict[str, Any]:
        return {
            "hospital_id": r["hospital_id"] if "hospital_id" in r.keys() else DEFAULT_HOSPITAL_ID,
            "phone_number": r["phone_number"],
            "name": r["name"],
            "priority_flag": bool(r["priority_flag"]),
            "created_at": r["created_at"],
        }

    def _row_to_ambulance(self, r: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": r["id"],
            "hospital_id": r["hospital_id"] if "hospital_id" in r.keys() else DEFAULT_HOSPITAL_ID,
            "unit_name": r["unit_name"],
            "vehicle_type": r["vehicle_type"],
            "registration_number": r["registration_number"] if "registration_number" in r.keys() else "",
            "driver_name": r["driver_name"] if "driver_name" in r.keys() else "",
            "driver_phone": r["driver_phone"] if "driver_phone" in r.keys() else "",
            "tracking_token": r["tracking_token"] if "tracking_token" in r.keys() else "",
            "lat": r["lat"],
            "lon": r["lon"],
            "availability": bool(r["availability"]),
            "assigned_incident_id": r["assigned_incident_id"],
            "updated_at": r["updated_at"],
        }

    def _row_to_incident(self, r: sqlite3.Row) -> dict[str, Any]:
        wait_s = round(_parse_dt_seconds_since(r["waiting_since"]), 2)
        med_score = int(r["score"])
        rf = bool(r["red_flag_override"])
        symptoms = json.loads(r["symptoms"] or "[]")
        unclear = bool(r["needs_human_review"])
        computed_level = min(
            classify(symptoms, unclear=unclear),
            score_to_medical_level(med_score, unclear=unclear),
        )
        conf_state = r["confirmation_state"] if "confirmation_state" in r.keys() else "PENDING"
        return {
            "hospital_id": r["hospital_id"] if "hospital_id" in r.keys() else DEFAULT_HOSPITAL_ID,
            "incident_id": r["id"],
            "call_id": r["call_id"],
            "symptoms": symptoms,
            "medical_score": med_score,
            "medical_level": computed_level,
            "urgency_level": score_to_level(med_score),
            "confirmation_rule": confirmation_rule_for_level(computed_level),
            "confirmation_state": conf_state,
            "reasons": json.loads(r["reasons"] or "[]"),
            "red_flag_override": rf,
            "needs_human_review": unclear,
            "location_text": r["location_text"],
            "landmark": r["landmark"],
            "lat": r["lat"],
            "lon": r["lon"],
            "location_source": r["location_source"],
            "status": r["status"],
            "waiting_since": r["waiting_since"],
            "waiting_seconds": wait_s,
            "queue_position_score": compute_queue_position_score(
                medical_score=med_score,
                waiting_seconds=wait_s,
                red_flag_override=rf,
            ),
            "assigned_ambulance_id": r["assigned_ambulance_id"],
            "dispatched_at": r["dispatched_at"],
            "human_overridden": bool(r["human_overridden"]),
        }

    def _enriched_incident_dict(self, r: sqlite3.Row) -> dict[str, Any]:
        item = self._row_to_incident(r)
        item["phone_number"] = r["phone_number"]
        item["patient_name"] = r["patient_name"]
        item["priority_customer"] = bool(r["priority_customer"])
        item["original_transcript"] = r["original_transcript"]
        item["english_transcript"] = r["english_transcript"]
        item["flags"] = json.loads(r["flags"] or "[]")
        item["detected_language"] = r["detected_language"]
        item["call_status"] = r["call_status"]
        item["output_wav_path"] = r["output_wav_path"] if "output_wav_path" in r.keys() else None
        item["start_time"] = r["start_time"] if "start_time" in r.keys() else None
        return item

    # -----------------------------------------------------------------
    # Phase 13: Hospital System Integration (Webhooks + CSV/JSON Sync)
    # -----------------------------------------------------------------
    def create_webhook(
        self,
        *,
        hospital_id: str = DEFAULT_HOSPITAL_ID,
        name: str = "Hospital HMS Webhook",
        target_url: str,
        signing_secret: str = "",
        events: list[str] | None = None,
        active: bool = True,
        actor: str = "HOSPITAL_ADMIN",
    ) -> dict[str, Any]:
        """Register a signed webhook destination for a hospital."""
        url = target_url.strip()
        if not url.startswith(("http://", "https://")):
            raise ValueError("target_url must start with http:// or https://")
        secret = (signing_secret or "").strip() or f"whsec_{uuid.uuid4().hex}"
        ev_list = [str(e).strip() for e in (events or ["*"]) if str(e).strip()] or ["*"]
        wh_id = f"WH-{uuid.uuid4().hex[:10].upper()}"
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            hid = self._ensure_hospital_locked(cur, hospital_id)
            cur.execute(
                """
                INSERT INTO hospital_webhooks (
                    id, hospital_id, name, target_url, signing_secret, events_json, active, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (wh_id, hid, name.strip() or "Hospital HMS Webhook", url, secret, json.dumps(ev_list), 1 if active else 0, now, now),
            )
            self._log_audit_locked(
                cur,
                hospital_id=hid,
                entity_type="webhook",
                entity_id=wh_id,
                actor=actor,
                action="WEBHOOK_CREATED",
                new_value={"id": wh_id, "target_url": url, "events": ev_list},
                reason="Registered hospital integration webhook",
            )
            self._conn.commit()
            row = cur.execute("SELECT * FROM hospital_webhooks WHERE id = ?", (wh_id,)).fetchone()
            return self._row_to_webhook(row, include_secret=True)

    def get_webhook(
        self,
        webhook_id: str,
        *,
        hospital_id: str = DEFAULT_HOSPITAL_ID,
        include_secret: bool = False,
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM hospital_webhooks WHERE id = ? AND hospital_id = ?",
                (webhook_id, hospital_id),
            ).fetchone()
        return self._row_to_webhook(row, include_secret=include_secret) if row is not None else None

    def list_webhooks(
        self,
        *,
        hospital_id: str = DEFAULT_HOSPITAL_ID,
        active_only: bool = False,
        include_secret: bool = False,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM hospital_webhooks WHERE hospital_id = ?"
        params: list[Any] = [hospital_id]
        if active_only:
            sql += " AND active = 1"
        sql += " ORDER BY created_at DESC"
        with self._lock:
            rows = self._conn.execute(sql, tuple(params)).fetchall()
        return [self._row_to_webhook(r, include_secret=include_secret) for r in rows]

    def delete_webhook(
        self,
        webhook_id: str,
        *,
        hospital_id: str = DEFAULT_HOSPITAL_ID,
        actor: str = "HOSPITAL_ADMIN",
    ) -> bool:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("DELETE FROM webhook_deliveries WHERE webhook_id = ? AND hospital_id = ?", (webhook_id, hospital_id))
            res = cur.execute("DELETE FROM hospital_webhooks WHERE id = ? AND hospital_id = ?", (webhook_id, hospital_id))
            if res.rowcount > 0:
                self._log_audit_locked(
                    cur,
                    hospital_id=hospital_id,
                    entity_type="webhook",
                    entity_id=webhook_id,
                    actor=actor,
                    action="WEBHOOK_DELETED",
                    reason="Removed hospital integration webhook",
                )
            self._conn.commit()
            return res.rowcount > 0

    def record_webhook_delivery(
        self,
        *,
        hospital_id: str,
        webhook_id: str,
        event_type: str,
        payload_json: str,
        signature: str,
        status: str = "pending",
        timestamp: str | None = None,
    ) -> dict[str, Any]:
        del_id = f"WHD-{uuid.uuid4().hex[:12].upper()}"
        now = timestamp or _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                """
                INSERT INTO webhook_deliveries (
                    id, hospital_id, webhook_id, event_type, payload_json, signature,
                    status, attempts, http_status, last_error, created_at, updated_at, delivered_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, NULL, '', ?, ?, NULL)
                """,
                (del_id, hospital_id, webhook_id, event_type, payload_json, signature, status, now, now),
            )
            self._conn.commit()
            row = cur.execute("SELECT * FROM webhook_deliveries WHERE id = ?", (del_id,)).fetchone()
            return dict(row)

    def get_webhook_delivery(
        self,
        delivery_id: str,
        *,
        hospital_id: str | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            if hospital_id:
                row = self._conn.execute(
                    "SELECT * FROM webhook_deliveries WHERE id = ? AND hospital_id = ?",
                    (delivery_id, hospital_id),
                ).fetchone()
            else:
                row = self._conn.execute("SELECT * FROM webhook_deliveries WHERE id = ?", (delivery_id,)).fetchone()
        return dict(row) if row is not None else None

    def update_webhook_delivery(
        self,
        delivery_id: str,
        *,
        status: str,
        attempts: int,
        http_status: int | None = None,
        last_error: str = "",
        delivered_at: str | None = None,
    ) -> dict[str, Any]:
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                """
                UPDATE webhook_deliveries
                SET status = ?, attempts = ?, http_status = ?, last_error = ?, updated_at = ?, delivered_at = COALESCE(?, delivered_at)
                WHERE id = ?
                """,
                (status, int(attempts), http_status, last_error, now, delivered_at, delivery_id),
            )
            self._conn.commit()
            row = cur.execute("SELECT * FROM webhook_deliveries WHERE id = ?", (delivery_id,)).fetchone()
            return dict(row)

    def list_webhook_deliveries(
        self,
        *,
        hospital_id: str = DEFAULT_HOSPITAL_ID,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM webhook_deliveries WHERE hospital_id = ? ORDER BY created_at DESC LIMIT ?",
                (hospital_id, int(limit)),
            ).fetchall()
        return [dict(r) for r in rows]

    def _row_to_webhook(self, r: sqlite3.Row, *, include_secret: bool = False) -> dict[str, Any]:
        sec = str(r["signing_secret"] or "")
        masked = ("***" + sec[-4:]) if len(sec) > 4 else ("***" if sec else "")
        return {
            "id": r["id"],
            "hospital_id": r["hospital_id"],
            "name": r["name"],
            "target_url": r["target_url"],
            "signing_secret": sec if include_secret else masked,
            "events": json.loads(r["events_json"] or '["*"]'),
            "active": bool(r["active"]),
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }

    def export_patients_csv(self, *, hospital_id: str = DEFAULT_HOSPITAL_ID) -> str:
        """Export registered patients for a single hospital as CSV."""
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["phone_number", "name", "priority_flag", "created_at"])
        for pt in self.list_patients(hospital_id=hospital_id):
            writer.writerow([
                pt.get("phone_number", ""),
                pt.get("name", ""),
                "true" if pt.get("priority_flag") else "false",
                pt.get("created_at", ""),
            ])
        return buf.getvalue()

    def export_ambulances_csv(self, *, hospital_id: str = DEFAULT_HOSPITAL_ID) -> str:
        """Export ambulance units and live status for a single hospital as CSV."""
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["ambulance_id", "unit_name", "vehicle_type", "lat", "lon", "availability", "assigned_incident_id", "updated_at"])
        for amb in self.list_ambulances(hospital_id=hospital_id):
            writer.writerow([
                amb.get("id", ""),
                amb.get("unit_name", ""),
                amb.get("vehicle_type", ""),
                amb.get("lat", ""),
                amb.get("lon", ""),
                "true" if amb.get("availability") else "false",
                amb.get("assigned_incident_id") or "",
                amb.get("updated_at", ""),
            ])
        return buf.getvalue()

    def export_incidents_csv(self, *, hospital_id: str = DEFAULT_HOSPITAL_ID) -> str:
        """Export prioritized incidents for a single hospital as CSV."""
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["incident_id", "call_id", "phone_number", "urgency_level", "medical_score", "status", "assigned_ambulance_id", "lat", "lon", "landmark", "waiting_since"])
        for inc in self.list_queue(include_dispatched=True, hospital_id=hospital_id):
            writer.writerow([
                inc.get("incident_id", ""),
                inc.get("call_id", ""),
                inc.get("phone_number", ""),
                inc.get("urgency_level", ""),
                inc.get("medical_score", ""),
                inc.get("status", ""),
                inc.get("assigned_ambulance_id") or "",
                inc.get("lat") if inc.get("lat") is not None else "",
                inc.get("lon") if inc.get("lon") is not None else "",
                inc.get("landmark", ""),
                inc.get("waiting_since", ""),
            ])
        return buf.getvalue()

    def sync_patients_batch(
        self,
        *,
        hospital_id: str = DEFAULT_HOSPITAL_ID,
        patients: list[dict[str, Any]],
        actor: str = "INTEGRATION_API",
    ) -> dict[str, Any]:
        """Upsert a batch of hospital software patient records scoped to hospital_id."""
        synced: list[dict[str, Any]] = []
        skipped: int = 0
        for item in patients:
            phone = str((item or {}).get("phone_number") or "").strip()
            digits = "".join(ch for ch in phone if ch.isdigit())
            if len(digits) < 6:
                skipped += 1
                continue
            synced.append(
                self.upsert_patient(
                    phone,
                    hospital_id=hospital_id,
                    name=str(item.get("name") or "Registered Patient").strip(),
                    priority_flag=bool(item.get("priority_flag", False)),
                )
            )
        with self._lock:
            cur = self._conn.cursor()
            self._log_audit_locked(
                cur,
                hospital_id=hospital_id,
                entity_type="patient",
                entity_id=hospital_id,
                actor=actor,
                action="PATIENTS_REST_SYNCED",
                new_value={"synced_count": len(synced), "skipped_count": skipped},
                reason=f"Synced {len(synced)} patients via Integration API",
            )
            self._conn.commit()
        return {"hospital_id": hospital_id, "synced_count": len(synced), "skipped_count": skipped, "patients": synced}

    def sync_ambulances_batch(
        self,
        *,
        hospital_id: str = DEFAULT_HOSPITAL_ID,
        ambulances: list[dict[str, Any]],
        actor: str = "INTEGRATION_API",
    ) -> dict[str, Any]:
        """Upsert/update ambulance status & GPS coordinates from external hospital fleet software."""
        synced: list[dict[str, Any]] = []
        errors: list[str] = []
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            hid = self._ensure_hospital_locked(cur, hospital_id)
            for idx, item in enumerate(ambulances):
                amb_id = str((item or {}).get("ambulance_id") or (item or {}).get("id") or "").strip()
                if not amb_id:
                    errors.append(f"Row {idx}: missing ambulance_id")
                    continue
                existing = cur.execute("SELECT * FROM ambulances WHERE id = ?", (amb_id,)).fetchone()
                if existing is not None and (existing["hospital_id"] or DEFAULT_HOSPITAL_ID) != hid:
                    errors.append(f"Row {idx}: ambulance {amb_id} belongs to another hospital")
                    continue
                if existing is None:
                    if item.get("lat") is None or item.get("lon") is None:
                        errors.append(f"Row {idx}: lat and lon required for new ambulance {amb_id}")
                        continue
                    avail = 1 if item.get("availability", True) else 0
                    cur.execute(
                        """
                        INSERT INTO ambulances (id, hospital_id, unit_name, vehicle_type, lat, lon, availability, assigned_incident_id, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            amb_id,
                            hid,
                            str(item.get("unit_name") or amb_id).strip(),
                            str(item.get("vehicle_type") or "ALS").strip(),
                            float(item["lat"]),
                            float(item["lon"]),
                            avail,
                            item.get("assigned_incident_id") or None,
                            now,
                        ),
                    )
                else:
                    new_name = str(item.get("unit_name") or existing["unit_name"]).strip()
                    new_type = str(item.get("vehicle_type") or existing["vehicle_type"]).strip()
                    new_lat = float(item["lat"]) if item.get("lat") is not None else float(existing["lat"])
                    new_lon = float(item["lon"]) if item.get("lon") is not None else float(existing["lon"])
                    new_avail = (
                        (1 if item["availability"] else 0)
                        if "availability" in item and item["availability"] is not None
                        else int(existing["availability"])
                    )
                    new_assigned = existing["assigned_incident_id"] if new_avail == 0 else None
                    cur.execute(
                        """
                        UPDATE ambulances
                        SET unit_name = ?, vehicle_type = ?, lat = ?, lon = ?, availability = ?, assigned_incident_id = ?, updated_at = ?
                        WHERE id = ? AND hospital_id = ?
                        """,
                        (new_name, new_type, new_lat, new_lon, new_avail, new_assigned, now, amb_id, hid),
                    )
                row = cur.execute("SELECT * FROM ambulances WHERE id = ? AND hospital_id = ?", (amb_id, hid)).fetchone()
                synced.append(self._row_to_ambulance(row))
            self._log_audit_locked(
                cur,
                hospital_id=hid,
                entity_type="ambulance",
                entity_id=hid,
                actor=actor,
                action="AMBULANCES_SYNCED",
                new_value={"synced_count": len(synced), "errors_count": len(errors)},
                reason=f"Synced {len(synced)} ambulances via Integration API",
            )
            self._conn.commit()
        return {"hospital_id": hid, "synced_count": len(synced), "skipped_count": len(errors), "ambulances": synced, "errors": errors}

    def import_ambulances_csv(
        self,
        *,
        hospital_id: str = DEFAULT_HOSPITAL_ID,
        csv_text: str,
        actor: str = "INTEGRATION_API",
    ) -> dict[str, Any]:
        """Parse ambulance CSV (`ambulance_id,unit_name,vehicle_type,lat,lon,availability`) and sync into hospital fleet."""
        cleaned = (csv_text or "").strip()
        if not cleaned:
            raise ValueError("CSV content cannot be empty")
        rows = [r for r in csv.reader(io.StringIO(cleaned)) if any(c.strip() for c in r)]
        if not rows:
            raise ValueError("CSV contains no rows")
        first = [c.strip().lower().replace(" ", "_") for c in rows[0]]
        has_header = any(h in first for h in ("ambulance_id", "id", "unit_name", "lat", "lon"))
        if has_header:
            id_idx = next((first.index(k) for k in ("ambulance_id", "id") if k in first), 0)
            name_idx = next((first.index(k) for k in ("unit_name", "name") if k in first), 1)
            type_idx = next((first.index(k) for k in ("vehicle_type", "type") if k in first), 2)
            lat_idx = next((first.index(k) for k in ("lat", "latitude") if k in first), 3)
            lon_idx = next((first.index(k) for k in ("lon", "lng", "longitude") if k in first), 4)
            avail_idx = next((first.index(k) for k in ("availability", "available") if k in first), 5)
            data_rows = rows[1:]
        else:
            id_idx, name_idx, type_idx, lat_idx, lon_idx, avail_idx = 0, 1, 2, 3, 4, 5
            data_rows = rows

        batch: list[dict[str, Any]] = []
        for r in data_rows:
            amb_id = r[id_idx].strip() if id_idx < len(r) else ""
            raw_lat = r[lat_idx].strip() if lat_idx < len(r) else ""
            raw_lon = r[lon_idx].strip() if lon_idx < len(r) else ""
            raw_avail = r[avail_idx].strip().lower() if avail_idx < len(r) else "true"
            entry: dict[str, Any] = {
                "ambulance_id": amb_id,
                "unit_name": (r[name_idx].strip() if name_idx < len(r) else "") or amb_id,
                "vehicle_type": (r[type_idx].strip() if type_idx < len(r) else "") or "ALS",
                "availability": raw_avail in ("1", "true", "yes", "available", ""),
            }
            if raw_lat and raw_lon:
                entry["lat"] = float(raw_lat)
                entry["lon"] = float(raw_lon)
            batch.append(entry)
        return self.sync_ambulances_batch(hospital_id=hospital_id, ambulances=batch, actor=actor)

    # -----------------------------------------------------------------
    # Phase 14: Demo Leads, Subscriptions, Per-Hospital Usage & Backups
    # -----------------------------------------------------------------
    def create_demo_request(
        self,
        *,
        hospital_name: str,
        contact_name: str,
        email: str = "",
        phone: str = "",
        city: str = "",
        fleet_size: int = 5,
        notes: str = "",
    ) -> dict[str, Any]:
        """Store an inbound product demo request from the public website."""
        hname = hospital_name.strip()
        cname = contact_name.strip()
        if not hname or not cname:
            raise ValueError("hospital_name and contact_name are required")
        if not (email.strip() or phone.strip()):
            raise ValueError("Either email or phone is required")
        req_id = f"DEMO-{uuid.uuid4().hex[:8].upper()}"
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                """
                INSERT INTO demo_requests (
                    id, hospital_name, contact_name, email, phone, city, fleet_size, notes, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'new', ?)
                """,
                (req_id, hname, cname, email.strip(), phone.strip(), city.strip(), int(fleet_size or 5), notes.strip(), now),
            )
            self._conn.commit()
            row = cur.execute("SELECT * FROM demo_requests WHERE id = ?", (req_id,)).fetchone()
            return dict(row)

    def list_demo_requests(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """List submitted product demo requests ordered newest-first."""
        with self._lock:
            rows = self._conn.execute("SELECT * FROM demo_requests ORDER BY created_at DESC LIMIT ?", (int(limit),)).fetchall()
        return [dict(r) for r in rows]

    def get_hospital_subscription(self, hospital_id: str = DEFAULT_HOSPITAL_ID) -> dict[str, Any]:
        """Return hospital subscription & billing status (auto-initializing default protected trial)."""
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            hid = self._ensure_hospital_locked(cur, hospital_id)
            row = cur.execute("SELECT * FROM hospital_subscriptions WHERE hospital_id = ?", (hid,)).fetchone()
            if row is None:
                cur.execute(
                    """
                    INSERT INTO hospital_subscriptions (
                        hospital_id, plan_tier, billing_status, monthly_call_quota,
                        emergency_calls_protected, handover_agreed, handover_notes, updated_at
                    ) VALUES (?, 'starter', 'trial', 500, 1, 0, '', ?)
                    """,
                    (hid, now),
                )
                self._conn.commit()
                row = cur.execute("SELECT * FROM hospital_subscriptions WHERE hospital_id = ?", (hid,)).fetchone()
        return {
            "hospital_id": row["hospital_id"],
            "plan_tier": row["plan_tier"],
            "billing_status": row["billing_status"],
            "monthly_call_quota": int(row["monthly_call_quota"]),
            "emergency_calls_protected": bool(row["emergency_calls_protected"]),
            "handover_agreed": bool(row["handover_agreed"]),
            "handover_notes": row["handover_notes"],
            "updated_at": row["updated_at"],
        }

    def update_hospital_subscription(
        self,
        *,
        hospital_id: str = DEFAULT_HOSPITAL_ID,
        plan_tier: str | None = None,
        billing_status: str | None = None,
        monthly_call_quota: int | None = None,
        handover_agreed: bool | None = None,
        handover_notes: str | None = None,
        actor: str = "BILLING_ADMIN",
    ) -> dict[str, Any]:
        """Update plan or billing state; never disables emergency calls without an agreed handover."""
        valid_tiers = {"starter", "growth", "enterprise"}
        valid_billing = {"trial", "active", "past_due", "grace_period", "handover_agreed"}
        cur_sub = self.get_hospital_subscription(hospital_id)
        next_tier = (plan_tier or cur_sub["plan_tier"]).strip().lower()
        if next_tier not in valid_tiers:
            raise ValueError(f"plan_tier must be one of {', '.join(sorted(valid_tiers))}")
        next_status = (billing_status or cur_sub["billing_status"]).strip().lower()
        if next_status not in valid_billing:
            raise ValueError(f"billing_status must be one of {', '.join(sorted(valid_billing))}")
        next_quota = int(monthly_call_quota) if monthly_call_quota is not None else cur_sub["monthly_call_quota"]
        next_handover = bool(handover_agreed) if handover_agreed is not None else cur_sub["handover_agreed"]
        next_notes = (handover_notes if handover_notes is not None else cur_sub["handover_notes"]).strip()

        if next_status == "handover_agreed" and (not next_handover or not next_notes):
            raise ValueError(
                "Emergency service cutover requires handover_agreed=true and documented handover_notes."
            )
        # Never cut off emergency calls for an unpaid bill without an agreed handover
        protected = 0 if (next_status == "handover_agreed" and next_handover and bool(next_notes)) else 1
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                """
                UPDATE hospital_subscriptions
                SET plan_tier = ?, billing_status = ?, monthly_call_quota = ?,
                    emergency_calls_protected = ?, handover_agreed = ?, handover_notes = ?, updated_at = ?
                WHERE hospital_id = ?
                """,
                (next_tier, next_status, next_quota, protected, 1 if next_handover else 0, next_notes, now, hospital_id),
            )
            self._log_audit_locked(
                cur,
                hospital_id=hospital_id,
                entity_type="subscription",
                entity_id=hospital_id,
                actor=actor,
                action="SUBSCRIPTION_UPDATED",
                previous_value=cur_sub,
                new_value={
                    "plan_tier": next_tier,
                    "billing_status": next_status,
                    "monthly_call_quota": next_quota,
                    "emergency_calls_protected": bool(protected),
                },
                reason="Updated hospital subscription/billing status",
            )
            self._conn.commit()
        return self.get_hospital_subscription(hospital_id)

    def get_hospital_usage(self, hospital_id: str = DEFAULT_HOSPITAL_ID) -> dict[str, Any]:
        """Compute live operational usage metrics strictly scoped to one hospital."""
        sub = self.get_hospital_subscription(hospital_id)
        with self._lock:
            hosp = self._conn.execute("SELECT id, name, city FROM hospitals WHERE id = ?", (hospital_id,)).fetchone()
            calls_count = int(self._conn.execute("SELECT COUNT(*) FROM calls WHERE hospital_id = ?", (hospital_id,)).fetchone()[0])
            incidents_count = int(self._conn.execute("SELECT COUNT(*) FROM incidents WHERE hospital_id = ?", (hospital_id,)).fetchone()[0])
            dispatched_count = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM incidents WHERE hospital_id = ? AND status = 'DISPATCHED'",
                    (hospital_id,),
                ).fetchone()[0]
            )
            sms_count = int(self._conn.execute("SELECT COUNT(*) FROM sms_messages WHERE hospital_id = ?", (hospital_id,)).fetchone()[0])
            cb_count = int(self._conn.execute("SELECT COUNT(*) FROM voice_callbacks WHERE hospital_id = ?", (hospital_id,)).fetchone()[0])
            wh_count = int(self._conn.execute("SELECT COUNT(*) FROM webhook_deliveries WHERE hospital_id = ?", (hospital_id,)).fetchone()[0])
            amb_count = int(self._conn.execute("SELECT COUNT(*) FROM ambulances WHERE hospital_id = ?", (hospital_id,)).fetchone()[0])
            pat_count = int(self._conn.execute("SELECT COUNT(*) FROM patients WHERE hospital_id = ?", (hospital_id,)).fetchone()[0])
            staff_count = int(self._conn.execute("SELECT COUNT(*) FROM hospital_users WHERE hospital_id = ?", (hospital_id,)).fetchone()[0])
        quota = max(1, sub["monthly_call_quota"])
        return {
            "hospital_id": hospital_id,
            "hospital_name": hosp["name"] if hosp else hospital_id,
            "city": hosp["city"] if hosp else "",
            "subscription": sub,
            "emergency_calls_allowed": bool(sub["emergency_calls_protected"] or not sub["handover_agreed"]),
            "usage": {
                "calls_handled": calls_count,
                "incidents_total": incidents_count,
                "dispatched_count": dispatched_count,
                "sms_messages_sent": sms_count,
                "ai_voice_callbacks": cb_count,
                "webhook_deliveries": wh_count,
                "ambulances_registered": amb_count,
                "patients_registered": pat_count,
                "staff_users": staff_count,
                "quota_utilization_pct": round((calls_count / quota) * 100.0, 2),
                "over_quota": calls_count > quota,
            },
        }

    def list_all_hospitals_usage(self) -> list[dict[str, Any]]:
        """List usage summary for all registered hospitals."""
        return [self.get_hospital_usage(h["hospital_id"]) for h in self.list_hospitals()]

    def create_database_backup(
        self,
        *,
        backup_dir: Path,
        hospital_id: str = DEFAULT_HOSPITAL_ID,
        actor: str = "SYSTEM",
    ) -> dict[str, Any]:
        """Create a consistent SQLite hot-backup snapshot with SHA-256 verification."""
        backup_dir.mkdir(parents=True, exist_ok=True)
        bkp_id = f"BKP-{uuid.uuid4().hex[:10].upper()}"
        target_path = (backup_dir / f"{bkp_id}.sqlite3").resolve()
        now = _utc_now_iso()
        with self._lock:
            dst_conn = sqlite3.connect(str(target_path))
            try:
                self._conn.backup(dst_conn)
            finally:
                dst_conn.close()
            raw = target_path.read_bytes()
            digest = hashlib.sha256(raw).hexdigest()
            summary = {
                tbl: int(self._conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])
                for tbl in ("hospitals", "patients", "calls", "incidents", "ambulances", "audit_log")
            }
            cur = self._conn.cursor()
            cur.execute(
                """
                INSERT INTO system_backups (
                    id, hospital_id, backup_path, size_bytes, sha256, tables_summary_json, status, created_by, restored_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'completed', ?, NULL, ?)
                """,
                (bkp_id, hospital_id, str(target_path), len(raw), digest, json.dumps(summary), actor, now),
            )
            self._log_audit_locked(
                cur,
                hospital_id=hospital_id,
                entity_type="backup",
                entity_id=bkp_id,
                actor=actor,
                action="BACKUP_CREATED",
                new_value={"size_bytes": len(raw), "sha256": digest, "tables_summary": summary},
                reason="Created verified SQLite database snapshot",
            )
            self._conn.commit()
            row = cur.execute("SELECT * FROM system_backups WHERE id = ?", (bkp_id,)).fetchone()
            return self._row_to_backup(row)

    def list_backups(self, *, hospital_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        """List recorded database backups."""
        with self._lock:
            if hospital_id:
                rows = self._conn.execute(
                    "SELECT * FROM system_backups WHERE hospital_id = ? ORDER BY created_at DESC LIMIT ?",
                    (hospital_id, int(limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM system_backups ORDER BY created_at DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
        return [self._row_to_backup(r) for r in rows]

    def restore_database_from_backup(
        self,
        backup_id: str,
        *,
        actor: str = "SYSTEM",
    ) -> dict[str, Any]:
        """Verify SHA-256 checksum of backup snapshot and atomically restore SQLite state."""
        now = _utc_now_iso()
        with self._lock:
            row = self._conn.execute("SELECT * FROM system_backups WHERE id = ?", (backup_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"Backup {backup_id} not found")
            bkp_path = Path(str(row["backup_path"]))
            if not bkp_path.is_file():
                raise NotFoundError(f"Backup file missing on disk: {bkp_path}")
            raw = bkp_path.read_bytes()
            actual_sha = hashlib.sha256(raw).hexdigest()
            expected_sha = str(row["sha256"] or "")
            if expected_sha and actual_sha != expected_sha:
                raise ValueError(f"Backup checksum mismatch for {backup_id}")

            src_conn = sqlite3.connect(str(bkp_path))
            try:
                src_conn.backup(self._conn)
            finally:
                src_conn.close()

            cur = self._conn.cursor()
            restored_counts = {
                tbl: int(cur.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])
                for tbl in ("hospitals", "patients", "calls", "incidents", "ambulances", "audit_log")
            }
            cur.execute(
                """
                INSERT INTO system_backups (
                    id, hospital_id, backup_path, size_bytes, sha256, tables_summary_json, status, created_by, restored_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'restored', ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET status = 'restored', restored_at = excluded.restored_at
                """,
                (
                    backup_id,
                    row["hospital_id"],
                    str(bkp_path),
                    len(raw),
                    actual_sha,
                    json.dumps(restored_counts),
                    actor,
                    now,
                    row["created_at"],
                ),
            )
            self._log_audit_locked(
                cur,
                hospital_id=str(row["hospital_id"] or DEFAULT_HOSPITAL_ID),
                entity_type="backup",
                entity_id=backup_id,
                actor=actor,
                action="DATABASE_RESTORED",
                new_value={"backup_id": backup_id, "restored_counts": restored_counts, "sha256": actual_sha},
                reason=f"Restored database from backup {backup_id}",
            )
            self._conn.commit()
            return {
                "status": "restored",
                "backup_id": backup_id,
                "sha256": actual_sha,
                "restored_at": now,
                "restored_counts": restored_counts,
            }

    def _row_to_backup(self, r: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": r["id"],
            "hospital_id": r["hospital_id"],
            "backup_path": r["backup_path"],
            "size_bytes": int(r["size_bytes"] or 0),
            "sha256": r["sha256"],
            "tables_summary": json.loads(r["tables_summary_json"] or "{}"),
            "status": r["status"],
            "created_by": r["created_by"],
            "restored_at": r["restored_at"],
            "created_at": r["created_at"],
        }


class PostgresPostGISRepository:
    """Supabase PostgreSQL + PostGIS repository with spatial nearest-ambulance queries."""

    def __init__(self, database_url: str) -> None:
        import psycopg
        from psycopg.rows import dict_row

        self._psycopg = psycopg
        self._dict_row = dict_row
        self.database_url = database_url
        self._lock = threading.Lock()
        self._conn = psycopg.connect(database_url, row_factory=dict_row)
        self._init_schema()
        self._seed_ambulances()

    def close(self) -> None:
        """Close Postgres connection cleanly."""
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        schema_file = Path(__file__).resolve().parent.parent / "db" / "schema.sql"
        sql = schema_file.read_text(encoding="utf-8")
        with self._lock:
            with self._conn.cursor() as cur:
                cur.execute(sql)
            self._conn.commit()

    def _seed_ambulances(self) -> None:
        with self._lock:
            with self._conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) AS cnt FROM ambulances")
                if cur.fetchone()["cnt"] == 0:
                    for amb_id, name, vtype, lat, lon in DEFAULT_SEED_AMBULANCES:
                        cur.execute(
                            """
                            INSERT INTO ambulances (id, unit_name, vehicle_type, lat, lon, location_geog, availability)
                            VALUES (%s, %s, %s, %s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography, TRUE)
                            """,
                            (amb_id, name, vtype, lat, lon, lon, lat),
                        )
            self._conn.commit()

    def suggest_nearest_ambulance(
        self,
        lat: float | None,
        lon: float | None,
        *,
        hospital_id: str = DEFAULT_HOSPITAL_ID,
    ) -> dict[str, Any] | None:
        """Use PostGIS ST_Distance + RLS tenant variable to suggest nearest available ambulance."""
        with self._lock:
            with self._conn.cursor() as cur:
                cur.execute("SELECT set_config('app.current_hospital_id', %s, true)", (hospital_id,))
                if lat is None or lon is None:
                    cur.execute(
                        "SELECT id, hospital_id, unit_name, vehicle_type, lat, lon, availability, assigned_incident_id, updated_at "
                        "FROM ambulances WHERE availability = TRUE AND hospital_id = %s ORDER BY id ASC LIMIT 1",
                        (hospital_id,),
                    )
                    row = cur.fetchone()
                    self._conn.commit()
                    if not row:
                        return None
                    row["updated_at"] = row["updated_at"].isoformat()
                    row["distance_km"] = None
                    row["eta_minutes"] = None
                    return row

                cur.execute(
                    """
                    SELECT id, hospital_id, unit_name, vehicle_type, lat, lon, availability, assigned_incident_id, updated_at,
                           ROUND((ST_Distance(location_geog, ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography) / 1000.0)::numeric, 3) AS distance_km
                    FROM ambulances
                    WHERE availability = TRUE AND hospital_id = %s
                    ORDER BY location_geog <-> ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography
                    LIMIT 1
                    """,
                    (lon, lat, hospital_id, lon, lat),
                )
                row = cur.fetchone()
                self._conn.commit()
                if not row:
                    return None
                row["distance_km"] = float(row["distance_km"])
                row["eta_minutes"] = estimate_eta_minutes(row["distance_km"])
                row["updated_at"] = row["updated_at"].isoformat()
                return row

    def confirm_dispatch(
        self,
        *,
        incident_id: str,
        ambulance_id: str,
        dispatcher_name: str,
        reason: str = "Dispatcher confirmed ambulance dispatch",
        hospital_id: str = DEFAULT_HOSPITAL_ID,
    ) -> dict[str, Any]:
        """Atomically assign an available ambulance in Postgres with RLS scoping."""
        if not dispatcher_name.strip():
            raise ValueError("dispatcher_name is required")
        with self._lock:
            try:
                with self._conn.cursor() as cur:
                    cur.execute("SELECT set_config('app.current_hospital_id', %s, true)", (hospital_id,))
                    cur.execute("SELECT * FROM incidents WHERE id = %s AND hospital_id = %s FOR UPDATE", (incident_id, hospital_id))
                    inc = cur.fetchone()
                    if inc is None:
                        raise NotFoundError(f"Incident {incident_id} not found")
                    if inc["assigned_ambulance_id"] or inc["status"] == "DISPATCHED":
                        raise IncidentAlreadyDispatchedError(f"Incident {incident_id} already dispatched")

                    cur.execute(
                        """
                        UPDATE ambulances
                        SET availability = FALSE, assigned_incident_id = %s, updated_at = NOW()
                        WHERE id = %s AND hospital_id = %s AND availability = TRUE AND assigned_incident_id IS NULL
                        RETURNING id, hospital_id, unit_name, vehicle_type, lat, lon, availability, assigned_incident_id, updated_at
                        """,
                        (incident_id, ambulance_id, hospital_id),
                    )
                    amb = cur.fetchone()
                    if amb is None:
                        cur.execute("SELECT id FROM ambulances WHERE id = %s AND hospital_id = %s", (ambulance_id, hospital_id))
                        if cur.fetchone() is None:
                            raise NotFoundError(f"Ambulance {ambulance_id} not found")
                        raise AmbulanceAlreadyAssignedError(
                            f"Ambulance {ambulance_id} is already assigned to another incident"
                        )

                    cur.execute(
                        """
                        UPDATE incidents
                        SET status = 'DISPATCHED', assigned_ambulance_id = %s, dispatched_at = NOW(), updated_at = NOW()
                        WHERE id = %s AND hospital_id = %s
                        RETURNING *
                        """,
                        (ambulance_id, incident_id, hospital_id),
                    )
                    updated_inc = cur.fetchone()
                    cur.execute(
                        "UPDATE calls SET status = 'DISPATCHED', updated_at = NOW() WHERE id = %s AND hospital_id = %s",
                        (inc["call_id"], hospital_id),
                    )
                    cur.execute(
                        """
                        INSERT INTO audit_log (hospital_id, entity_type, entity_id, actor, action, previous_value, new_value, reason)
                        VALUES (%s, 'dispatch', %s, %s, 'DISPATCH_CONFIRMED', %s, %s, %s)
                        """,
                        (
                            hospital_id,
                            incident_id,
                            dispatcher_name,
                            json.dumps({"status": inc["status"], "ambulance_id": None}),
                            json.dumps({"status": "DISPATCHED", "ambulance_id": ambulance_id}),
                            reason,
                        ),
                    )
                self._conn.commit()
                amb["updated_at"] = amb["updated_at"].isoformat()
                return {
                    "status": "dispatched",
                    "incident": {"incident_id": updated_inc["id"], "status": updated_inc["status"], "assigned_ambulance_id": updated_inc["assigned_ambulance_id"]},
                    "ambulance": amb,
                }
            except Exception:
                self._conn.rollback()
                raise


def build_repository(database_url: str, sqlite_path: Path) -> SQLiteTriageRepository | PostgresPostGISRepository:
    """Create the configured repository (full-feature SQLite or Postgres+PostGIS when feature-complete)."""
    if database_url.strip():
        try:
            pg = PostgresPostGISRepository(database_url.strip())
            if hasattr(pg, "get_hospital_database_overview") and hasattr(pg, "list_ambulances"):
                return pg
            logger.info(
                "PostgresPostGISRepository initialized schema at DATABASE_URL; using SQLiteTriageRepository at %s for full multi-tenant Hospital Hub parity",
                sqlite_path,
            )
            pg.close()
        except Exception as exc:
            logger.warning(
                "Could not connect to DATABASE_URL (%s); falling back to SQLite at %s",
                exc,
                sqlite_path,
            )
    return SQLiteTriageRepository(db_path=sqlite_path)
