"""Database repository for calls, incidents, patients, ambulances, and audit logs.

Supports Supabase PostgreSQL + PostGIS when DATABASE_URL is configured, and falls
back cleanly to local SQLite with atomic transactions for prototype/test execution.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import sqlite3
import threading
from typing import Any
import uuid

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

                CREATE TABLE IF NOT EXISTS patients (
                    phone_number TEXT PRIMARY KEY,
                    name TEXT NOT NULL DEFAULT 'Synthetic Caller',
                    priority_flag INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS calls (
                    id TEXT PRIMARY KEY,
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
                    unit_name TEXT NOT NULL,
                    vehicle_type TEXT NOT NULL DEFAULT 'ALS',
                    lat REAL NOT NULL,
                    lon REAL NOT NULL,
                    availability INTEGER NOT NULL DEFAULT 1,
                    assigned_incident_id TEXT UNIQUE,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS location_share_tokens (
                    token TEXT PRIMARY KEY,
                    call_id TEXT NOT NULL REFERENCES calls(id) ON DELETE CASCADE,
                    incident_id TEXT NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
                    phone_number TEXT NOT NULL DEFAULT '',
                    sms_status TEXT NOT NULL DEFAULT 'pending',
                    submitted_at TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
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
                    incident_id TEXT NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
                    call_id TEXT NOT NULL REFERENCES calls(id) ON DELETE CASCADE,
                    expires_at TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sms_messages (
                    id TEXT PRIMARY KEY,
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
                """
            )
            for alter_sql in (
                "ALTER TABLE incidents ADD COLUMN medical_level INTEGER NOT NULL DEFAULT 3",
                "ALTER TABLE incidents ADD COLUMN confirmation_state TEXT NOT NULL DEFAULT 'PENDING'",
                "ALTER TABLE incidents ADD COLUMN eta_range_text TEXT NOT NULL DEFAULT ''",
                "ALTER TABLE incidents ADD COLUMN escalate_108 INTEGER NOT NULL DEFAULT 0",
            ):
                try:
                    cur.execute(alter_sql)
                except sqlite3.OperationalError:
                    pass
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
                        INSERT INTO ambulances (id, unit_name, vehicle_type, lat, lon, availability, assigned_incident_id, updated_at)
                        VALUES (?, ?, ?, ?, ?, 1, NULL, ?)
                        """,
                        (amb_id, name, vtype, lat, lon, now),
                    )
                self._conn.commit()

    def _log_audit_locked(
        self,
        cur: sqlite3.Cursor,
        *,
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
            INSERT INTO audit_log (entity_type, entity_id, actor, action, previous_value, new_value, reason, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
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

    def upsert_patient(
        self,
        phone_number: str,
        *,
        name: str = "Synthetic Caller",
        priority_flag: bool = False,
    ) -> dict[str, Any]:
        """Insert or update a synthetic patient record by phone_number."""
        phone = phone_number.strip()
        if not phone:
            raise ValueError("phone_number is required")
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                """
                INSERT INTO patients (phone_number, name, priority_flag, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(phone_number) DO UPDATE SET
                    name = excluded.name,
                    priority_flag = excluded.priority_flag
                """,
                (phone, name, 1 if priority_flag else 0, now),
            )
            self._conn.commit()
            row = cur.execute("SELECT * FROM patients WHERE phone_number = ?", (phone,)).fetchone()
            return self._row_to_patient(row)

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
    ) -> dict[str, Any]:
        """Persist or update call, patient, and incident records from live stream state."""
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            if phone_number:
                cur.execute(
                    """
                    INSERT INTO patients (phone_number, name, priority_flag, created_at)
                    VALUES (?, 'Synthetic Caller', ?, ?)
                    ON CONFLICT(phone_number) DO NOTHING
                    """,
                    (phone_number, 1 if priority_customer else 0, now),
                )

            cur.execute(
                """
                INSERT INTO calls (
                    id, phone_number, start_time, status, original_transcript,
                    english_transcript, flags, detected_language, output_wav_path, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                        id, call_id, symptoms, score, reasons, red_flag_override,
                        needs_human_review, location_text, landmark, lat, lon,
                        location_source, status, waiting_since, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, 'TRIAGED', ?, ?)
                    """,
                    (
                        incident_id,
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
    ) -> dict[str, Any]:
        """Create a unique location-sharing token for an active or completed call."""
        with self._lock:
            cur = self._conn.cursor()
            call_row = cur.execute("SELECT * FROM calls WHERE id = ?", (call_id,)).fetchone()
            inc_row = cur.execute("SELECT * FROM incidents WHERE call_id = ?", (call_id,)).fetchone()
            if call_row is None or inc_row is None:
                raise NotFoundError(f"Call or incident not found for call_id={call_id}")

            token = uuid.uuid4().hex[:16]
            now = _utc_now_iso()
            cur.execute(
                """
                INSERT INTO location_share_tokens (token, call_id, incident_id, phone_number, sms_status, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (token, call_id, inc_row["id"], call_row["phone_number"], sms_status, now),
            )
            self._log_audit_locked(
                cur,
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
    ) -> dict[str, Any]:
        """Update incident GPS coordinates, landmark, or manual location entry."""
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            inc = cur.execute("SELECT * FROM incidents WHERE id = ?", (incident_id,)).fetchone()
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
                WHERE id = ?
                """,
                (new_lat, new_lon, new_text, new_landmark, location_source, now, incident_id),
            )
            self._log_audit_locked(
                cur,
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
            result.get("lat"), result.get("lon")
        )
        return result

    def suggest_nearest_ambulance(
        self,
        lat: float | None,
        lon: float | None,
    ) -> dict[str, Any] | None:
        """Suggest the nearest available ambulance to the incident coordinates."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM ambulances WHERE availability = 1 ORDER BY id ASC"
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
    ) -> dict[str, Any]:
        """Atomically assign an available ambulance to an incident; prevents double assignment."""
        if not dispatcher_name.strip():
            raise ValueError("dispatcher_name is required to confirm dispatch")

        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                inc = cur.execute(
                    "SELECT * FROM incidents WHERE id = ?", (incident_id,)
                ).fetchone()
                if inc is None:
                    raise NotFoundError(f"Incident {incident_id} not found")
                if inc["assigned_ambulance_id"] or inc["status"] == "DISPATCHED":
                    raise IncidentAlreadyDispatchedError(
                        f"Incident {incident_id} is already assigned to {inc['assigned_ambulance_id']}"
                    )

                amb = cur.execute(
                    "SELECT * FROM ambulances WHERE id = ?", (ambulance_id,)
                ).fetchone()
                if amb is None:
                    raise NotFoundError(f"Ambulance {ambulance_id} not found")

                # Atomic conditional update guarantees one ambulance cannot be assigned twice.
                cur.execute(
                    """
                    UPDATE ambulances
                    SET availability = 0, assigned_incident_id = ?, updated_at = ?
                    WHERE id = ? AND availability = 1 AND assigned_incident_id IS NULL
                    """,
                    (incident_id, now, ambulance_id),
                )
                if cur.rowcount != 1:
                    raise AmbulanceAlreadyAssignedError(
                        f"Ambulance {ambulance_id} is already assigned to another incident"
                    )

                cur.execute(
                    """
                    UPDATE incidents
                    SET status = 'DISPATCHED', assigned_ambulance_id = ?, dispatched_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (ambulance_id, now, now, incident_id),
                )
                cur.execute(
                    "UPDATE calls SET status = 'DISPATCHED', updated_at = ? WHERE id = ?",
                    (now, inc["call_id"]),
                )
                self._log_audit_locked(
                    cur,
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
            inc = cur.execute("SELECT * FROM incidents WHERE id = ?", (incident_id,)).fetchone()
            if inc is None:
                raise NotFoundError(f"Incident {incident_id} not found")
            prev_score = inc["score"]
            reasons = json.loads(inc["reasons"] or "[]")
            reasons.append(f"HUMAN_OVERRIDE ({clamped}) by {dispatcher_name}: {reason}")
            cur.execute(
                """
                UPDATE incidents
                SET score = ?, reasons = ?, human_overridden = 1, updated_at = ?
                WHERE id = ?
                """,
                (clamped, json.dumps(reasons), now, incident_id),
            )
            self._log_audit_locked(
                cur,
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

    def get_incident(self, incident_id: str) -> dict[str, Any] | None:
        """Fetch a single incident enriched with caller/patient metadata and ambulance suggestion."""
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
                LEFT JOIN patients p ON p.phone_number = c.phone_number
                WHERE i.id = ? OR i.call_id = ?
                """,
                (incident_id, incident_id),
            ).fetchone()
        if row is None:
            return None
        item = self._enriched_incident_dict(row)
        nearest = self.suggest_nearest_ambulance(item.get("lat"), item.get("lon"))
        item["nearest_ambulance"] = nearest
        ambs = self.list_ambulances()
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

    def list_queue(self, *, include_dispatched: bool = False) -> list[dict[str, Any]]:
        """Return prioritized incident queue ordered by strict spec (level, registered, created_at)."""
        with self._lock:
            sql = """
                SELECT i.*, c.phone_number, c.original_transcript, c.english_transcript,
                       c.flags, c.detected_language, c.status AS call_status,
                       c.output_wav_path, c.start_time,
                       COALESCE(p.priority_flag, 0) AS priority_customer,
                       COALESCE(p.name, 'Synthetic Caller') AS patient_name
                FROM incidents i
                JOIN calls c ON c.id = i.call_id
                LEFT JOIN patients p ON p.phone_number = c.phone_number
            """
            if not include_dispatched:
                sql += " WHERE i.status NOT IN ('DISPATCHED', 'COMPLETED')"
            rows = self._conn.execute(sql).fetchall()

        ambs = self.list_ambulances()
        free_count = sum(1 for a in ambs if a["availability"])
        total_ambs = len(ambs)

        enriched = []
        for r in rows:
            item = self._enriched_incident_dict(r)
            if item["status"] not in ("DISPATCHED", "COMPLETED"):
                item["nearest_ambulance"] = self.suggest_nearest_ambulance(
                    item.get("lat"), item.get("lon")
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
    ) -> dict[str, Any]:
        """Mark a dispatched ambulance available again and complete its active incident."""
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            amb = cur.execute("SELECT * FROM ambulances WHERE id = ?", (ambulance_id,)).fetchone()
            if amb is None:
                raise NotFoundError(f"Ambulance {ambulance_id} not found")
            prev_inc = amb["assigned_incident_id"]
            cur.execute(
                "UPDATE ambulances SET availability = 1, assigned_incident_id = NULL, updated_at = ? WHERE id = ?",
                (now, ambulance_id),
            )
            if prev_inc:
                cur.execute(
                    "UPDATE incidents SET status = 'COMPLETED', updated_at = ? WHERE id = ? AND status = 'DISPATCHED'",
                    (now, prev_inc),
                )
            self._log_audit_locked(
                cur,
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
    ) -> list[dict[str, Any]]:
        """Free every ambulance and transition any DISPATCHED incidents to COMPLETED."""
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("UPDATE ambulances SET availability = 1, assigned_incident_id = NULL, updated_at = ?", (now,))
            cur.execute("UPDATE incidents SET status = 'COMPLETED', updated_at = ? WHERE status = 'DISPATCHED'", (now,))
            self._log_audit_locked(
                cur,
                entity_type="ambulance",
                entity_id="ALL",
                actor=actor,
                action="ALL_AMBULANCES_RELEASED",
                reason=reason,
            )
            self._conn.commit()
        return self.list_ambulances()

    def delete_call(self, call_id: str) -> bool:
        """Delete a single call/incident and release any ambulance assigned to it."""
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            inc = cur.execute("SELECT id, assigned_ambulance_id FROM incidents WHERE call_id = ?", (call_id,)).fetchone()
            if inc and inc["assigned_ambulance_id"]:
                cur.execute(
                    "UPDATE ambulances SET availability = 1, assigned_incident_id = NULL, updated_at = ? WHERE assigned_incident_id = ?",
                    (now, inc["id"]),
                )
            cur.execute("DELETE FROM calls WHERE id = ?", (call_id,))
            deleted = cur.rowcount > 0
            self._conn.commit()
            return deleted

    def clear_calls(self, *, mode: str = "demo") -> dict[str, int]:
        """Remove either demo/synthetic calls or all calls from DB cleanly."""
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            if mode == "all":
                cur.execute("UPDATE ambulances SET availability = 1, assigned_incident_id = NULL, updated_at = ?", (now,))
                count = cur.execute("SELECT COUNT(*) FROM calls").fetchone()[0]
                cur.execute("DELETE FROM followups")
                cur.execute("DELETE FROM tracking_tokens")
                cur.execute("DELETE FROM sms_messages")
                cur.execute("DELETE FROM voice_callbacks")
                cur.execute("DELETE FROM location_share_tokens")
                cur.execute("DELETE FROM incidents")
                cur.execute("DELETE FROM calls")
                self._conn.commit()
                return {"deleted_calls": int(count)}

            # Demo/synthetic filter: sim-*, CA*, mic-*, or +919000*
            demo_rows = cur.execute(
                """
                SELECT c.id AS call_id, i.id AS incident_id
                FROM calls c
                LEFT JOIN incidents i ON i.call_id = c.id
                WHERE c.id LIKE 'sim-%'
                   OR c.id LIKE 'CA%'
                   OR c.id LIKE 'mic-%'
                   OR c.phone_number LIKE '+919000%'
                """
            ).fetchall()
            demo_cids = [r["call_id"] for r in demo_rows]
            demo_iids = [r["incident_id"] for r in demo_rows if r["incident_id"]]
            for iid in demo_iids:
                cur.execute(
                    "UPDATE ambulances SET availability = 1, assigned_incident_id = NULL, updated_at = ? WHERE assigned_incident_id = ?",
                    (now, iid),
                )
            for cid in demo_cids:
                cur.execute("DELETE FROM calls WHERE id = ?", (cid,))
            self._conn.commit()
            return {"deleted_calls": len(demo_cids)}

    def clear_audit_logs(self) -> int:
        """Delete all entries from the audit_log table."""
        with self._lock:
            cur = self._conn.cursor()
            count = cur.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
            cur.execute("DELETE FROM audit_log")
            self._conn.commit()
            return int(count)

    def list_ambulances(self) -> list[dict[str, Any]]:
        """List all ambulances with current availability and assignment."""
        with self._lock:
            rows = self._conn.execute("SELECT * FROM ambulances ORDER BY id ASC").fetchall()
        return [self._row_to_ambulance(r) for r in rows]

    def list_patients(self) -> list[dict[str, Any]]:
        """List synthetic patient records."""
        with self._lock:
            rows = self._conn.execute("SELECT * FROM patients ORDER BY created_at DESC").fetchall()
        return [self._row_to_patient(r) for r in rows]

    def list_audit_logs(self, limit: int = 100) -> list[dict[str, Any]]:
        """List immutable audit log entries newest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [
            {
                "id": r["id"],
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

    def list_recordings(self, limit: int = 100) -> list[dict[str, Any]]:
        """List recorded calls from DB joined with incident triage scores."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT c.id AS call_id, c.phone_number, c.start_time, c.status AS call_status,
                       c.original_transcript, c.english_transcript, c.flags, c.detected_language,
                       c.output_wav_path, c.updated_at,
                       i.id AS incident_id, i.score, i.symptoms, i.status AS incident_status,
                       i.assigned_ambulance_id, i.landmark
                FROM calls c
                LEFT JOIN incidents i ON i.call_id = c.id
                WHERE c.output_wav_path IS NOT NULL AND c.output_wav_path != ''
                ORDER BY c.start_time DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            {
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
    ) -> dict[str, Any]:
        """Schedule a post-dispatch follow-up callback record for a dispatched incident."""
        now = _utc_now_iso()
        sched = scheduled_at or now
        with self._lock:
            cur = self._conn.cursor()
            row = cur.execute(
                """
                SELECT i.*, c.phone_number
                FROM incidents i
                JOIN calls c ON c.id = i.call_id
                WHERE i.id = ? OR i.call_id = ?
                """,
                (incident_id, incident_id),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"Incident {incident_id} not found")

            existing = cur.execute(
                "SELECT * FROM followups WHERE incident_id = ? AND status = 'PENDING'",
                (row["id"],),
            ).fetchone()
            if existing is not None:
                return self._row_to_followup(existing)

            fup_id = f"fup-{uuid.uuid4().hex[:8]}"
            cur.execute(
                """
                INSERT INTO followups (
                    id, incident_id, call_id, phone_number, status,
                    scheduled_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'PENDING', ?, ?, ?)
                """,
                (fup_id, row["id"], row["call_id"], row["phone_number"], sched, now, now),
            )
            self._log_audit_locked(
                cur,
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

    def get_followup(self, followup_id: str) -> dict[str, Any] | None:
        """Fetch a follow-up record by ID."""
        with self._lock:
            row = self._conn.execute("SELECT * FROM followups WHERE id = ?", (followup_id,)).fetchone()
            return self._row_to_followup(row) if row is not None else None

    def list_followups(self, incident_id: str | None = None) -> list[dict[str, Any]]:
        """List post-dispatch follow-ups newest first."""
        with self._lock:
            if incident_id:
                rows = self._conn.execute(
                    "SELECT * FROM followups WHERE incident_id = ? ORDER BY created_at DESC",
                    (incident_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM followups ORDER BY created_at DESC"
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
    ) -> dict[str, Any]:
        """Persist follow-up call outcome and audit entry."""
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            existing = cur.execute("SELECT * FROM followups WHERE id = ?", (followup_id,)).fetchone()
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
                WHERE id = ?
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
                ),
            )
            self._log_audit_locked(
                cur,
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
    ) -> dict[str, Any]:
        """Update caller confirmation state (e.g. CONFIRMED, CANCEL_REQUESTED_HUMAN_CONFIRM)."""
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            inc = cur.execute("SELECT * FROM incidents WHERE id = ? OR call_id = ?", (incident_id, incident_id)).fetchone()
            if inc is None:
                raise NotFoundError(f"Incident {incident_id} not found")
            prev = inc["confirmation_state"] if "confirmation_state" in inc.keys() else "PENDING"
            cur.execute(
                "UPDATE incidents SET confirmation_state = ?, updated_at = ? WHERE id = ?",
                (confirmation_state, now, inc["id"]),
            )
            self._log_audit_locked(
                cur,
                entity_type="incident",
                entity_id=inc["id"],
                actor=actor,
                action="CONFIRMATION_STATE_CHANGED",
                previous_value={"confirmation_state": prev},
                new_value={"confirmation_state": confirmation_state},
                reason=reason or confirmation_state,
            )
            self._conn.commit()
        return self.get_incident(inc["id"]) or {}

    def create_tracking_token(
        self,
        *,
        incident_id: str,
        ttl_seconds: int = 3600,
    ) -> dict[str, Any]:
        """Create a private expiring tracking link token for the caller."""
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat()
        expires_at = (now_dt + timedelta(seconds=max(1, int(ttl_seconds)))).isoformat()
        with self._lock:
            cur = self._conn.cursor()
            inc = cur.execute("SELECT * FROM incidents WHERE id = ? OR call_id = ?", (incident_id, incident_id)).fetchone()
            if inc is None:
                raise NotFoundError(f"Incident {incident_id} not found")
            token = uuid.uuid4().hex[:20]
            cur.execute(
                "INSERT INTO tracking_tokens (token, incident_id, call_id, expires_at, created_at) VALUES (?, ?, ?, ?, ?)",
                (token, inc["id"], inc["call_id"], expires_at, now),
            )
            self._conn.commit()
            return {
                "token": token,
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

        inc = self.get_incident(row["incident_id"])
        if inc is None:
            return None
        amb = None
        if inc.get("assigned_ambulance_id"):
            amb = next((a for a in self.list_ambulances() if a["id"] == inc["assigned_ambulance_id"]), None)
        return {
            "expired": False,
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
    ) -> dict[str, Any]:
        """Persist an outbound SMS job in queued state before background sending."""
        now = _utc_now_iso()
        sms_id = f"SMS-{uuid.uuid4().hex[:12].upper()}"
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                """
                INSERT INTO sms_messages (
                    id, incident_id, call_id, to_phone, template_key,
                    dlt_entity_id, dlt_template_id, sender_id, body,
                    provider_message_id, status, attempts, max_retries,
                    last_error, created_at, updated_at, sent_at, delivered_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, 0, ?, '', ?, ?, NULL, NULL)
                """,
                (
                    sms_id,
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

    def get_sms_message(self, sms_id: str) -> dict[str, Any] | None:
        """Retrieve a single SMS message record by ID."""
        with self._lock:
            row = self._conn.execute("SELECT * FROM sms_messages WHERE id = ?", (sms_id,)).fetchone()
        return self._row_to_sms(row) if row is not None else None

    def list_sms_messages(
        self,
        *,
        incident_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List SMS outbox entries newest first with optional filters."""
        with self._lock:
            clauses: list[str] = []
            params: list[Any] = []
            if incident_id:
                clauses.append("incident_id = ?")
                params.append(incident_id)
            if status:
                clauses.append("status = ?")
                params.append(status)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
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
    ) -> dict[str, Any]:
        """Create a new AI voice callback tracking record."""
        now = _utc_now_iso()
        cb_id = f"CB-{uuid.uuid4().hex[:12].upper()}"
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                """
                INSERT INTO voice_callbacks (
                    id, incident_id, call_id, phone_number, purpose, language_code,
                    medical_level, exotel_call_sid, status, attempt_count, max_retries,
                    dtmf_received, unclear_count, worsening_reported, transfer_requested,
                    ambulance_arrived, more_help_needed, outcome, last_transcript,
                    bot_script_played, last_error, created_at, updated_at, completed_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, '', 'QUEUED', 0, ?, '', 0, 0, 0, NULL, NULL, '', '', ?, '', ?, ?, NULL)
                """,
                (
                    cb_id,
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

    def get_voice_callback(self, callback_id: str) -> dict[str, Any] | None:
        """Fetch a single AI voice callback by ID."""
        with self._lock:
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
    ) -> list[dict[str, Any]]:
        """List AI voice callbacks newest first."""
        with self._lock:
            if incident_id:
                rows = self._conn.execute(
                    "SELECT * FROM voice_callbacks WHERE incident_id = ? ORDER BY created_at DESC LIMIT ?",
                    (incident_id, int(limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM voice_callbacks ORDER BY created_at DESC LIMIT ?",
                    (int(limit),),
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
            "phone_number": r["phone_number"],
            "name": r["name"],
            "priority_flag": bool(r["priority_flag"]),
            "created_at": r["created_at"],
        }

    def _row_to_ambulance(self, r: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": r["id"],
            "unit_name": r["unit_name"],
            "vehicle_type": r["vehicle_type"],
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

    def suggest_nearest_ambulance(self, lat: float | None, lon: float | None) -> dict[str, Any] | None:
        """Use PostGIS ST_Distance to suggest the nearest available ambulance."""
        with self._lock:
            with self._conn.cursor() as cur:
                if lat is None or lon is None:
                    cur.execute(
                        "SELECT id, unit_name, vehicle_type, lat, lon, availability, assigned_incident_id, updated_at "
                        "FROM ambulances WHERE availability = TRUE ORDER BY id ASC LIMIT 1"
                    )
                    row = cur.fetchone()
                    if not row:
                        return None
                    row["updated_at"] = row["updated_at"].isoformat()
                    row["distance_km"] = None
                    row["eta_minutes"] = None
                    return row

                cur.execute(
                    """
                    SELECT id, unit_name, vehicle_type, lat, lon, availability, assigned_incident_id, updated_at,
                           ROUND((ST_Distance(location_geog, ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography) / 1000.0)::numeric, 3) AS distance_km
                    FROM ambulances
                    WHERE availability = TRUE
                    ORDER BY location_geog <-> ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography
                    LIMIT 1
                    """,
                    (lon, lat, lon, lat),
                )
                row = cur.fetchone()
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
    ) -> dict[str, Any]:
        """Atomically assign an available ambulance in Postgres; prevents double assignment."""
        if not dispatcher_name.strip():
            raise ValueError("dispatcher_name is required")
        with self._lock:
            try:
                with self._conn.cursor() as cur:
                    cur.execute("SELECT * FROM incidents WHERE id = %s FOR UPDATE", (incident_id,))
                    inc = cur.fetchone()
                    if inc is None:
                        raise NotFoundError(f"Incident {incident_id} not found")
                    if inc["assigned_ambulance_id"] or inc["status"] == "DISPATCHED":
                        raise IncidentAlreadyDispatchedError(f"Incident {incident_id} already dispatched")

                    cur.execute(
                        """
                        UPDATE ambulances
                        SET availability = FALSE, assigned_incident_id = %s, updated_at = NOW()
                        WHERE id = %s AND availability = TRUE AND assigned_incident_id IS NULL
                        RETURNING id, unit_name, vehicle_type, lat, lon, availability, assigned_incident_id, updated_at
                        """,
                        (incident_id, ambulance_id),
                    )
                    amb = cur.fetchone()
                    if amb is None:
                        cur.execute("SELECT id FROM ambulances WHERE id = %s", (ambulance_id,))
                        if cur.fetchone() is None:
                            raise NotFoundError(f"Ambulance {ambulance_id} not found")
                        raise AmbulanceAlreadyAssignedError(
                            f"Ambulance {ambulance_id} is already assigned to another incident"
                        )

                    cur.execute(
                        """
                        UPDATE incidents
                        SET status = 'DISPATCHED', assigned_ambulance_id = %s, dispatched_at = NOW(), updated_at = NOW()
                        WHERE id = %s
                        RETURNING *
                        """,
                        (ambulance_id, incident_id),
                    )
                    updated_inc = cur.fetchone()
                    cur.execute(
                        "UPDATE calls SET status = 'DISPATCHED', updated_at = NOW() WHERE id = %s",
                        (inc["call_id"],),
                    )
                    cur.execute(
                        """
                        INSERT INTO audit_log (entity_type, entity_id, actor, action, previous_value, new_value, reason)
                        VALUES ('dispatch', %s, %s, 'DISPATCH_CONFIRMED', %s, %s, %s)
                        """,
                        (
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
    """Create the configured repository (Supabase Postgres+PostGIS if URL set, else SQLite)."""
    if database_url.strip():
        try:
            return PostgresPostGISRepository(database_url.strip())
        except Exception as exc:
            logger.warning(
                "Could not connect to DATABASE_URL (%s); falling back to SQLite at %s",
                exc,
                sqlite_path,
            )
    return SQLiteTriageRepository(db_path=sqlite_path)
