-- Triage Central: Supabase (PostgreSQL + PostGIS + Row-Level Security) Schema (Phases 6, 8, 9, 10, 11)
-- Run this script in Supabase SQL Editor when connecting to a live Postgres+PostGIS database.

CREATE EXTENSION IF NOT EXISTS postgis;

CREATE TABLE IF NOT EXISTS hospitals (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    city TEXT NOT NULL DEFAULT 'Pune',
    address TEXT NOT NULL DEFAULT '',
    lat DOUBLE PRECISION,
    lon DOUBLE PRECISION,
    phone_numbers JSONB NOT NULL DEFAULT '[]'::jsonb,
    exotel_account_sid TEXT NOT NULL DEFAULT '',
    exotel_api_key TEXT NOT NULL DEFAULT '',
    exotel_api_token TEXT NOT NULL DEFAULT '',
    exotel_subdomain TEXT NOT NULL DEFAULT 'api.in.exotel.com',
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
    rules_approved BOOLEAN NOT NULL DEFAULT FALSE,
    rules_approved_by TEXT NOT NULL DEFAULT '',
    rules_approved_at TIMESTAMPTZ,
    rules_config JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE hospitals ADD COLUMN IF NOT EXISTS address TEXT NOT NULL DEFAULT '';
ALTER TABLE hospitals ADD COLUMN IF NOT EXISTS lat DOUBLE PRECISION;
ALTER TABLE hospitals ADD COLUMN IF NOT EXISTS lon DOUBLE PRECISION;

INSERT INTO hospitals (id, name, city)
VALUES ('HOSP-DEFAULT', 'Triage Central Default Control Room', 'Pune')
ON CONFLICT (id) DO NOTHING;

CREATE TABLE IF NOT EXISTS hospital_users (
    username TEXT PRIMARY KEY,
    hospital_id TEXT NOT NULL REFERENCES hospitals(id) ON DELETE CASCADE,
    display_name TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'Dispatcher',
    password_hash TEXT NOT NULL,
    assigned_ambulance_id TEXT NOT NULL DEFAULT '',
    active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS hospital_rules_approvals (
    id BIGSERIAL PRIMARY KEY,
    hospital_id TEXT NOT NULL REFERENCES hospitals(id) ON DELETE CASCADE,
    approved_by TEXT NOT NULL,
    clinical_reviewer TEXT NOT NULL DEFAULT '',
    followup_interval_seconds INTEGER NOT NULL DEFAULT 600,
    rules_version TEXT NOT NULL DEFAULT 'v1',
    notes TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS hospital_employees (
    id TEXT PRIMARY KEY,
    hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT' REFERENCES hospitals(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    phone_number TEXT NOT NULL,
    role_title TEXT NOT NULL DEFAULT 'Duty Officer',
    department TEXT NOT NULL DEFAULT 'Emergency',
    active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS patients (
    hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT' REFERENCES hospitals(id) ON DELETE CASCADE,
    phone_number TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT 'Synthetic Caller',
    priority_flag BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (hospital_id, phone_number)
);

CREATE TABLE IF NOT EXISTS calls (
    id TEXT PRIMARY KEY,
    hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT' REFERENCES hospitals(id) ON DELETE CASCADE,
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
    hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT' REFERENCES hospitals(id) ON DELETE CASCADE,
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
    hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT' REFERENCES hospitals(id) ON DELETE CASCADE,
    unit_name TEXT NOT NULL,
    vehicle_type TEXT NOT NULL DEFAULT 'ALS',
    registration_number TEXT NOT NULL DEFAULT '',
    driver_name TEXT NOT NULL DEFAULT '',
    driver_phone TEXT NOT NULL DEFAULT '',
    tracking_token TEXT NOT NULL DEFAULT '',
    lat DOUBLE PRECISION NOT NULL,
    lon DOUBLE PRECISION NOT NULL,
    location_geog GEOGRAPHY(Point, 4326) NOT NULL,
    availability BOOLEAN NOT NULL DEFAULT TRUE,
    assigned_incident_id TEXT UNIQUE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE ambulances ADD COLUMN IF NOT EXISTS registration_number TEXT NOT NULL DEFAULT '';
ALTER TABLE ambulances ADD COLUMN IF NOT EXISTS driver_name TEXT NOT NULL DEFAULT '';
ALTER TABLE ambulances ADD COLUMN IF NOT EXISTS driver_phone TEXT NOT NULL DEFAULT '';
ALTER TABLE ambulances ADD COLUMN IF NOT EXISTS tracking_token TEXT NOT NULL DEFAULT '';

CREATE INDEX IF NOT EXISTS idx_ambulances_location_geog
    ON ambulances USING GIST (location_geog);

CREATE TABLE IF NOT EXISTS location_share_tokens (
    token TEXT PRIMARY KEY,
    hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT' REFERENCES hospitals(id) ON DELETE CASCADE,
    call_id TEXT NOT NULL REFERENCES calls(id) ON DELETE CASCADE,
    incident_id TEXT NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
    phone_number TEXT NOT NULL DEFAULT '',
    sms_status TEXT NOT NULL DEFAULT 'pending',
    submitted_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS audit_log (
    id BIGSERIAL PRIMARY KEY,
    hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT' REFERENCES hospitals(id) ON DELETE CASCADE,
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
    hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT' REFERENCES hospitals(id) ON DELETE CASCADE,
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
    hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT' REFERENCES hospitals(id) ON DELETE CASCADE,
    incident_id TEXT NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
    call_id TEXT NOT NULL REFERENCES calls(id) ON DELETE CASCADE,
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS sms_messages (
    id TEXT PRIMARY KEY,
    hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT' REFERENCES hospitals(id) ON DELETE CASCADE,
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
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS hospital_subscriptions (
    hospital_id TEXT PRIMARY KEY REFERENCES hospitals(id) ON DELETE CASCADE,
    plan_tier TEXT NOT NULL DEFAULT 'starter',
    billing_status TEXT NOT NULL DEFAULT 'trial',
    monthly_call_quota INTEGER NOT NULL DEFAULT 500,
    emergency_calls_protected BOOLEAN NOT NULL DEFAULT TRUE,
    handover_agreed BOOLEAN NOT NULL DEFAULT FALSE,
    handover_notes TEXT NOT NULL DEFAULT '',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

INSERT INTO hospital_subscriptions (hospital_id, plan_tier, billing_status, monthly_call_quota, emergency_calls_protected)
VALUES ('HOSP-DEFAULT', 'starter', 'trial', 500, TRUE)
ON CONFLICT (hospital_id) DO NOTHING;

CREATE TABLE IF NOT EXISTS system_backups (
    id TEXT PRIMARY KEY,
    hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT' REFERENCES hospitals(id) ON DELETE CASCADE,
    backup_path TEXT NOT NULL,
    size_bytes BIGINT NOT NULL DEFAULT 0,
    sha256 TEXT NOT NULL DEFAULT '',
    tables_summary_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    status TEXT NOT NULL DEFAULT 'completed',
    created_by TEXT NOT NULL DEFAULT 'SYSTEM',
    restored_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS voice_callbacks (
    id TEXT PRIMARY KEY,
    hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT' REFERENCES hospitals(id) ON DELETE CASCADE,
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

CREATE TABLE IF NOT EXISTS hospital_webhooks (
    id TEXT PRIMARY KEY,
    hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT' REFERENCES hospitals(id) ON DELETE CASCADE,
    name TEXT NOT NULL DEFAULT 'Hospital HMS Webhook',
    target_url TEXT NOT NULL,
    signing_secret TEXT NOT NULL DEFAULT '',
    events_json JSONB NOT NULL DEFAULT '["*"]'::jsonb,
    active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS webhook_deliveries (
    id TEXT PRIMARY KEY,
    hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT' REFERENCES hospitals(id) ON DELETE CASCADE,
    webhook_id TEXT NOT NULL REFERENCES hospital_webhooks(id) ON DELETE CASCADE,
    event_type TEXT NOT NULL,
    payload_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    signature TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    http_status INTEGER,
    last_error TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    delivered_at TIMESTAMPTZ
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
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS hospital_subscriptions (
    hospital_id TEXT PRIMARY KEY REFERENCES hospitals(id) ON DELETE CASCADE,
    plan_tier TEXT NOT NULL DEFAULT 'starter',
    billing_status TEXT NOT NULL DEFAULT 'trial',
    monthly_call_quota INTEGER NOT NULL DEFAULT 500,
    emergency_calls_protected BOOLEAN NOT NULL DEFAULT TRUE,
    handover_agreed BOOLEAN NOT NULL DEFAULT FALSE,
    handover_notes TEXT NOT NULL DEFAULT '',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

INSERT INTO hospital_subscriptions (hospital_id, plan_tier, billing_status, monthly_call_quota, emergency_calls_protected)
VALUES ('HOSP-DEFAULT', 'starter', 'trial', 500, TRUE)
ON CONFLICT (hospital_id) DO NOTHING;

CREATE TABLE IF NOT EXISTS system_backups (
    id TEXT PRIMARY KEY,
    hospital_id TEXT NOT NULL DEFAULT 'HOSP-DEFAULT' REFERENCES hospitals(id) ON DELETE CASCADE,
    backup_path TEXT NOT NULL,
    size_bytes BIGINT NOT NULL DEFAULT 0,
    sha256 TEXT NOT NULL DEFAULT '',
    tables_summary_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    status TEXT NOT NULL DEFAULT 'completed',
    created_by TEXT NOT NULL DEFAULT 'SYSTEM',
    restored_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Phase 11: Row-Level Security (RLS) per hospital tenant
ALTER TABLE hospitals ENABLE ROW LEVEL SECURITY;
ALTER TABLE hospital_users ENABLE ROW LEVEL SECURITY;
ALTER TABLE hospital_rules_approvals ENABLE ROW LEVEL SECURITY;
ALTER TABLE patients ENABLE ROW LEVEL SECURITY;
ALTER TABLE calls ENABLE ROW LEVEL SECURITY;
ALTER TABLE incidents ENABLE ROW LEVEL SECURITY;
ALTER TABLE ambulances ENABLE ROW LEVEL SECURITY;
ALTER TABLE location_share_tokens ENABLE ROW LEVEL SECURITY;
ALTER TABLE audit_log ENABLE ROW LEVEL SECURITY;
ALTER TABLE followups ENABLE ROW LEVEL SECURITY;
ALTER TABLE tracking_tokens ENABLE ROW LEVEL SECURITY;
ALTER TABLE sms_messages ENABLE ROW LEVEL SECURITY;
ALTER TABLE voice_callbacks ENABLE ROW LEVEL SECURITY;
ALTER TABLE hospital_webhooks ENABLE ROW LEVEL SECURITY;
ALTER TABLE webhook_deliveries ENABLE ROW LEVEL SECURITY;
ALTER TABLE hospital_subscriptions ENABLE ROW LEVEL SECURITY;
ALTER TABLE system_backups ENABLE ROW LEVEL SECURITY;
ALTER TABLE hospital_employees ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS hospital_self_policy ON hospitals;
CREATE POLICY hospital_self_policy ON hospitals
    USING (id = current_setting('app.current_hospital_id', true))
    WITH CHECK (id = current_setting('app.current_hospital_id', true));

DROP POLICY IF EXISTS tenant_isolation_hospital_users ON hospital_users;
CREATE POLICY tenant_isolation_hospital_users ON hospital_users
    USING (hospital_id = current_setting('app.current_hospital_id', true))
    WITH CHECK (hospital_id = current_setting('app.current_hospital_id', true));

DROP POLICY IF EXISTS tenant_isolation_hospital_rules ON hospital_rules_approvals;
CREATE POLICY tenant_isolation_hospital_rules ON hospital_rules_approvals
    USING (hospital_id = current_setting('app.current_hospital_id', true))
    WITH CHECK (hospital_id = current_setting('app.current_hospital_id', true));

DROP POLICY IF EXISTS tenant_isolation_patients ON patients;
CREATE POLICY tenant_isolation_patients ON patients
    USING (hospital_id = current_setting('app.current_hospital_id', true))
    WITH CHECK (hospital_id = current_setting('app.current_hospital_id', true));

DROP POLICY IF EXISTS tenant_isolation_calls ON calls;
CREATE POLICY tenant_isolation_calls ON calls
    USING (hospital_id = current_setting('app.current_hospital_id', true))
    WITH CHECK (hospital_id = current_setting('app.current_hospital_id', true));

DROP POLICY IF EXISTS tenant_isolation_incidents ON incidents;
CREATE POLICY tenant_isolation_incidents ON incidents
    USING (hospital_id = current_setting('app.current_hospital_id', true))
    WITH CHECK (hospital_id = current_setting('app.current_hospital_id', true));

DROP POLICY IF EXISTS tenant_isolation_ambulances ON ambulances;
CREATE POLICY tenant_isolation_ambulances ON ambulances
    USING (hospital_id = current_setting('app.current_hospital_id', true))
    WITH CHECK (hospital_id = current_setting('app.current_hospital_id', true));

DROP POLICY IF EXISTS tenant_isolation_location_tokens ON location_share_tokens;
CREATE POLICY tenant_isolation_location_tokens ON location_share_tokens
    USING (hospital_id = current_setting('app.current_hospital_id', true))
    WITH CHECK (hospital_id = current_setting('app.current_hospital_id', true));

DROP POLICY IF EXISTS tenant_isolation_audit_log ON audit_log;
CREATE POLICY tenant_isolation_audit_log ON audit_log
    USING (hospital_id = current_setting('app.current_hospital_id', true))
    WITH CHECK (hospital_id = current_setting('app.current_hospital_id', true));

DROP POLICY IF EXISTS tenant_isolation_followups ON followups;
CREATE POLICY tenant_isolation_followups ON followups
    USING (hospital_id = current_setting('app.current_hospital_id', true))
    WITH CHECK (hospital_id = current_setting('app.current_hospital_id', true));

DROP POLICY IF EXISTS tenant_isolation_tracking_tokens ON tracking_tokens;
CREATE POLICY tenant_isolation_tracking_tokens ON tracking_tokens
    USING (hospital_id = current_setting('app.current_hospital_id', true))
    WITH CHECK (hospital_id = current_setting('app.current_hospital_id', true));

DROP POLICY IF EXISTS tenant_isolation_sms_messages ON sms_messages;
CREATE POLICY tenant_isolation_sms_messages ON sms_messages
    USING (hospital_id = current_setting('app.current_hospital_id', true))
    WITH CHECK (hospital_id = current_setting('app.current_hospital_id', true));

DROP POLICY IF EXISTS tenant_isolation_voice_callbacks ON voice_callbacks;
CREATE POLICY tenant_isolation_voice_callbacks ON voice_callbacks
    USING (hospital_id = current_setting('app.current_hospital_id', true))
    WITH CHECK (hospital_id = current_setting('app.current_hospital_id', true));

DROP POLICY IF EXISTS tenant_isolation_hospital_webhooks ON hospital_webhooks;
CREATE POLICY tenant_isolation_hospital_webhooks ON hospital_webhooks
    USING (hospital_id = current_setting('app.current_hospital_id', true))
    WITH CHECK (hospital_id = current_setting('app.current_hospital_id', true));

DROP POLICY IF EXISTS tenant_isolation_webhook_deliveries ON webhook_deliveries;
CREATE POLICY tenant_isolation_webhook_deliveries ON webhook_deliveries
    USING (hospital_id = current_setting('app.current_hospital_id', true))
    WITH CHECK (hospital_id = current_setting('app.current_hospital_id', true));

DROP POLICY IF EXISTS tenant_isolation_hospital_subscriptions ON hospital_subscriptions;
CREATE POLICY tenant_isolation_hospital_subscriptions ON hospital_subscriptions
    USING (hospital_id = current_setting('app.current_hospital_id', true))
    WITH CHECK (hospital_id = current_setting('app.current_hospital_id', true));

DROP POLICY IF EXISTS tenant_isolation_system_backups ON system_backups;
CREATE POLICY tenant_isolation_system_backups ON system_backups
    USING (hospital_id = current_setting('app.current_hospital_id', true))
    WITH CHECK (hospital_id = current_setting('app.current_hospital_id', true));

DROP POLICY IF EXISTS tenant_isolation_hospital_employees ON hospital_employees;
CREATE POLICY tenant_isolation_hospital_employees ON hospital_employees
    USING (hospital_id = current_setting('app.current_hospital_id', true))
    WITH CHECK (hospital_id = current_setting('app.current_hospital_id', true));
