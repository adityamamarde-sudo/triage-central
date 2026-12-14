# Triage Central (v2)

Prototype hospital emergency helpline system built phase-by-phase per the Triage Central Build Specification.

> **Prototype Safety Notice:** Use synthetic test calls and made-up patient data only. Keep all secrets in `.env`, never in code.

## Current Status

- **Phase 1: Simulated call** — Complete (`FastAPI` WebSocket server + Exotel AgentStream WAV streamer + tests).
- **Phase 2: Live transcription** — Complete (`Sarvam` Realtime STT `saaras:v4` + English translation via `POST /translate` + live transcript watcher + tests).
- **Phase 3: Many calls at once** — Complete (canonical `call_id` sessions, call reconnect resumption, Sarvam WebSocket reconnects & error fallback, concurrency limiter, and 10-call concurrency simulator + tests).
- **Phase 4: Real phone number** — Complete (Exotel dynamic stream URL & Connect Applet endpoints, optional 320-byte-aligned outbound greeting + `mark`, DTMF/API human transfer, `/calls/live` endpoint, and ngrok guide).
- **Phase 5: Filtering and scoring** — Complete (7 non-rejecting filtering layers, 0–100 urgency scorer with negation handling, red-flag override, raise-only Gemini LLM advisor, live incremental updates as the caller speaks, and 34-transcript test suite).
- **Phase 6: Location, queue and dispatch** — Complete (Supabase Postgres+PostGIS schema + local SQLite fallback, caller SMS location-sharing link + mobile GPS page, manual/landmark entry, priority queue separating wait time from medical score, nearest free ambulance suggestion, atomic double-dispatch lock, and audit log).
- **Phase 7: Dashboard** — Complete (React + Vite + Leaflet emergency dispatch console: dispatcher login, live calls monitor, side-by-side original & translated transcripts, WAV playback, 7-layer filtering flags, priority queue, interactive Leaflet map with click-to-pin coordinates, location SMS sharing, nearest ambulance dispatch confirmation, score/status overrides, VIP registry, and audit log).
- **Phase 8: Follow-up and hardening** — Complete (post-dispatch automated arrival/help-needed follow-up callbacks with automatic no-answer dispatcher alerts, RBAC access control across Dispatcher/Supervisor/ReadOnly roles, real-time WebSocket live audio listen-in & transcribing, full `.wav` recordings archive + browser microphone recorder, all 3 Safety Rule 4 failure tests, and 50-call concurrent load test).
- **Classifier, Priority Queue, ETA & Tracking** — Complete (`Levels 1–4` urgency classifier, strict queue key `(level, not registered, waiting_since)`, arrival ETA ranges, `108` escalation alerts when 0 free units, human-confirmed cancellation, and private expiring `/track/{token}` pages).
- **Phase 9: Exotel DLT SMS & Background Queue** — Complete (Exotel SMS API with DLT `EntityId` / `SenderId` / `TemplateId` across `dispatched`, `waiting`, `estimate_changed`, and `tracking_link` templates; non-blocking background `asyncio` queue with delivery status tracking, automatic retries, failed-delivery alerts, `/sms/status-callback` webhook, and local mock sender while DLT approval is pending).
- **Phase 10: AI Voice Callback** — Complete (Exotel outbound `Calls/connect` to Voicebot flow + bidirectional `WS /ws/exotel/callback`, Sarvam TTS + STT in caller's language, fixed non-diagnostic DB status/ETA script, DTMF keypress rules `0`/`1`/`2`/wrong-key/silence per Level 1–4 table, worsening symptom & twice-unclear auto-transfer to human, and `StatusCallback` + Call Details API retries & dispatcher alerts).

## Prerequisites

- Python 3.11+
- Node.js 20+ (for building the React + Leaflet frontend)
- Install Python dependencies:
  ```bash
  cd v2
  pip install -r requirements.txt
  ```
- Build the React + Leaflet Dashboard:
  ```bash
  cd v2/frontend
  npm install
  npm run build
  ```

## Configuration

Copy `.env.example` to `.env` before running and set your keys/numbers:
```bash
cd v2
cp .env.example .env
```
Key settings in `v2/.env`:
```env
SARVAM_API_KEY=your_sarvam_api_subscription_key_here
DATABASE_URL=                                  # Optional: Supabase Postgres+PostGIS URL (blank = local SQLite)
EXOTEL_ACCOUNT_SID=
EXOTEL_API_KEY=
EXOTEL_API_TOKEN=
EXOTEL_SUBDOMAIN=api.in.exotel.com
EXOTEL_CALLER_ID=
EXOTEL_SENDER_ID=                              # 6-char DLT Header / Sender ID
EXOTEL_FLOW_ID=                                # Exotel Voicebot callback App/Flow ID (uses wss://<PUBLIC_HOST>/ws/exotel/callback)
DLT_ENTITY_ID=
DLT_TEMPLATE_DISPATCHED_ID=
DLT_TEMPLATE_WAITING_ID=
DLT_TEMPLATE_ESTIMATE_CHANGED_ID=
DLT_TEMPLATE_TRACKING_ID=
PUBLIC_BASE_URL=https://your-host.ngrok-free.dev
HUMAN_AGENT_NUMBERS=+919000000999
EXOTEL_ENABLE_GREETING=false
GEMINI_API_KEY=                                # Optional: Gemini API key for raise-only LLM check
DISPATCHER_USERNAME=dispatcher                 # Phase 7 Dashboard login
DISPATCHER_PASSWORD=triage112-demo             # Phase 7 Dashboard password
AUTH_SECRET=change-this-secret-before-pilot    # HMAC session signing secret
```

If connecting to **Supabase**, run [v2/db/schema.sql](file:///d:/HA_Urgency_Call_Classifier/v2/db/schema.sql) in the Supabase SQL Editor and set `DATABASE_URL` in `v2/.env`.

## Run Steps (Phases 1–10)

1. **Build the frontend once** (or after UI edits):
   ```bash
   cd v2/frontend
   npm run build
   ```
2. **Start the FastAPI server:**
   ```bash
   cd v2
   uvicorn app.main:app --host 0.0.0.0 --port 8000
   ```
3. **Open the Dispatch Dashboard:**
   - Dashboard UI: `http://localhost:8000/` (sign in with `DISPATCHER_USERNAME` / `DISPATCHER_PASSWORD` from `.env`)
   - API docs / health: `http://localhost:8000/docs`, `http://localhost:8000/health`

## Running Tests

```bash
cd v2
pytest -v
```
