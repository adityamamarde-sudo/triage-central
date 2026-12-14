-- Triage Central: Supabase (PostgreSQL + PostGIS) Schema
-- Run this script in Supabase SQL Editor when connecting to a live Postgres+PostGIS database.

CREATE EXTENSION IF NOT EXISTS postgis;

CREATE TABLE IF NOT EXISTS patients (
    phone_number TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT 'Synthetic Caller',
    priority_flag BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS calls (
    id TEXT PRIMARY KEY,
    phone_number TEXT NOT NULL DEFAULT '',
    start_time TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    status TEXT NOT NULL DEFAULT 'CONNECTED',
    original_transcript TEXT NOT NULL DEFAULT '',
    english_transcript TEXT NOT NULL DEFAULT '',
    flags JSONB NOT NULL DEFAULT '[]'::jsonb,
    detected_language TEXT NOT NULL DEFAULT '',
    output_wav_path TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS incidents (
    id TEXT PRIMARY KEY,
    call_id TEXT NOT NULL UNIQUE REFERENCES calls(id) ON DELETE CASCADE,
    symptoms JSONB NOT NULL DEFAULT '[]'::jsonb,
    score INTEGER NOT NULL DEFAULT 0,
    reasons JSONB NOT NULL DEFAULT '[]'::jsonb,
    location_text TEXT NOT NULL DEFAULT '',
    landmark TEXT NOT NULL DEFAULT '',
    lat DOUBLE PRECISION,
    lon DOUBLE PRECISION,
    location_geog GEOGRAPHY(Point, 4326),
    location_source TEXT NOT NULL DEFAULT 'unknown',
    status TEXT NOT NULL DEFAULT 'TRIAGED',
    medical_level INTEGER NOT NULL DEFAULT 3,
    confirmation_state TEXT NOT NULL DEFAULT 'PENDING',
    eta_range_text TEXT NOT NULL DEFAULT '',
    escalate_108 BOOLEAN NOT NULL DEFAULT FALSE,
    waiting_since TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    assigned_ambulance_id TEXT,
    dispatched_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_incidents_location_geog
    ON incidents USING GIST (location_geog);

CREATE TABLE IF NOT EXISTS ambulances (
    id TEXT PRIMARY KEY,
    unit_name TEXT NOT NULL,
    vehicle_type TEXT NOT NULL DEFAULT 'ALS',
    lat DOUBLE PRECISION NOT NULL,
    lon DOUBLE PRECISION NOT NULL,
    location_geog GEOGRAPHY(Point, 4326) NOT NULL,
    availability BOOLEAN NOT NULL DEFAULT TRUE,
    assigned_incident_id TEXT UNIQUE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_ambulances_location_geog
    ON ambulances USING GIST (location_geog);

CREATE TABLE IF NOT EXISTS location_share_tokens (
    token TEXT PRIMARY KEY,
    call_id TEXT NOT NULL REFERENCES calls(id) ON DELETE CASCADE,
    incident_id TEXT NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
    phone_number TEXT NOT NULL DEFAULT '',
    sms_status TEXT NOT NULL DEFAULT 'pending',
    submitted_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS audit_log (
    id BIGSERIAL PRIMARY KEY,
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    previous_value JSONB,
    new_value JSONB,
    reason TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS followups (
    id TEXT PRIMARY KEY,
    incident_id TEXT NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
    call_id TEXT NOT NULL REFERENCES calls(id) ON DELETE CASCADE,
    phone_number TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'PENDING',
    ambulance_arrived BOOLEAN,
    more_help_needed BOOLEAN,
    caller_response TEXT NOT NULL DEFAULT '',
    dispatcher_alert_created BOOLEAN NOT NULL DEFAULT FALSE,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    scheduled_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    attempted_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS tracking_tokens (
    token TEXT PRIMARY KEY,
    incident_id TEXT NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
    call_id TEXT NOT NULL REFERENCES calls(id) ON DELETE CASCADE,
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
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
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    sent_at TIMESTAMPTZ,
    delivered_at TIMESTAMPTZ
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
    worsening_reported BOOLEAN NOT NULL DEFAULT FALSE,
    transfer_requested BOOLEAN NOT NULL DEFAULT FALSE,
    ambulance_arrived BOOLEAN,
    more_help_needed BOOLEAN,
    outcome TEXT NOT NULL DEFAULT '',
    last_transcript TEXT NOT NULL DEFAULT '',
    bot_script_played TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    completed_at TIMESTAMPTZ
);
