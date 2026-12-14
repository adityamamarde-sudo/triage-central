# SafeLine 112: System Architecture

## 1. Architectural Philosophy
SafeLine 112 is an AI-assisted emergency call triage, operator support, and hospital-coordination prototype. The core architectural directive is:
> **Emergency calls must never fail silently. The system may flag, rank, and recommend, but authorized humans retain ultimate decision authority over clinical urgency and ambulance dispatch.**

```mermaid
flowchart TD
    subgraph Intake ["Layer 1: Intake & Telemetry"]
        A1[Caller Audio / Form Ingestion] --> A2[Capture Call ID, Timestamp, Masked Number, Location Provenance]
    end

    subgraph JunkFilter ["Layer 2: Smart Junk & Silence Filter"]
        A2 --> B1{Silence / Prank Check}
        B1 -- Flagged --> B2[Held in Review Hopper<br/>*Never Auto-Deleted*]
        B1 -- Clean --> C1[Proceed to ASR]
    end

    subgraph STT ["Layer 3: Multilingual Speech-to-Text"]
        C1 --> C2[Indic Code-Mixed Normalization<br/>Hindi + Marathi + English]
    end

    subgraph Scorer ["Layer 4: Explainable Urgency Scorer"]
        C2 --> D1[Keyword Rules & Hardcoded Safety Floors<br/>Scale 1.0 - 5.0]
    end

    subgraph Confidence ["Layer 5: Confidence Check & Fallback"]
        D1 --> E1{Low SNR / Ambiguity / Short?}
        E1 -- Yes --> E2[Doubt Goes UP<br/>Escalate to Level 3.5+ for Operator]
        E1 -- No --> F1[Pass Calculated Urgency]
    end

    subgraph Queue ["Layer 6: Dynamic Dispatch Priority Queue"]
        E2 --> F1
        B2 -. Quick Review .-> F1
        F1 --> G1["Dynamic Ranking: Urgency x (1 + alpha x Wait_Time)"]
    end

    subgraph Audit ["Layer 7: Callback & Tamper-Evident Audit"]
        G1 --> H1[Operator Review & Human Dispatch Authorization]
        H1 --> H2[Append-Only Audit Log]
        H1 -. Abrupt Disconnect .-> H3[Automated Callback Task Queue]
    end
```

---

## 2. The 7 Functional Layers

### Layer 1: Intake & Telemetry
- **Purpose:** Ingests raw call events, generates unique incident identifier (`112-XXXXXXXX`), timestamps in UTC/IST, records caller number in masked format (`+91-98XXX-XXXXX`), and records location string with explicit provenance (`CALLER_REPORTED`, `DEVICE_GPS`, `CELL_ESTIMATE`, `OPERATOR_CONFIRMED`, `UNKNOWN`).
- **Guarantee:** Never invents GPS coordinates; provenance is always explicit.

### Layer 2: Smart Junk & Silence Filter
- **Purpose:** Screens for continuous silence (> 4.0s), absent speech, repeated prank call histories (>= 3 recorded occurrences), or explicit wrong-number phrases.
- **Safety Invariant:** Flagged calls are moved to a dedicated **Review Hopper**. They are **never silently discarded, muted, or auto-deleted**.

### Layer 3: Multilingual Indic Speech-to-Text
- **Purpose:** Transcribes and normalizes Hindi, Marathi, English, and code-mixed dialects (*"Bhaiya accident zala ahe"*).
- **Architecture:** Provider interface (`TranscriptionProvider`) with replaceable adapters. Prototype uses typed/pasted text and simulated acoustic metrics before local ASR (e.g. `faster-whisper`) integration.

### Layer 4: Explainable Urgency Scorer
- **Purpose:** Computes a clinical urgency indicator from 1.0 (Non-emergency) to 5.0 (Critical).
- **Explainability:** Returns exact matched token triggers (e.g. `[UNCONSCIOUS: +3.0]`, `[ACCIDENT: +2.0]`) and enforces non-negotiable safety floor rules (unconscious, not breathing, cardiac collapse, or cylinder blast force urgency >= 4.0).
- **Boundaries:** Labeled as *advisory suggestion*, never a definitive clinical diagnosis.

### Layer 5: Confidence Check & Human Fallback
- **Purpose:** Evaluates transcript length, acoustic signal-to-noise ratio, and semantic ambiguity.
- **Rule ("Doubt Goes Up, Not Down"):** If confidence is low or input is fragmented (< 3 words), urgency is escalated to 3.5+ and flagged with `NEEDS_HUMAN_REVIEW`. Ambiguity never lowers call priority.

### Layer 6: Dynamic Dispatch Priority Queue
- **Purpose:** Prevents arrival-order starvation.
- **Formula:**
  $$\text{Priority Score} = \text{Urgency} \times (1 + \alpha \times \text{Wait Seconds}) \times \text{Boost}$$
  where $\alpha = 0.05$ and $\text{Boost} = 1.2$ for human-review flagged calls.
- **Control:** The queue orders operator attention. Dispatch remains a 100% human-authorized action.

### Layer 7: Callback & Tamper-Evident Audit
- **Purpose:** Tracks dropped calls with automated SIP redial simulation.
- **Audit:** Records every state transition, actor ID, timestamp, and rationale in an append-only audit trail (`audit_log`).
- **Human Authority:** Only a named human operator can downgrade urgency or close a call.

---

## 3. Technology Stack Baseline
- **Language / Runtime:** Python 3.11+
- **HTTP / REST Layer:** Standard Library `http.server.ThreadingHTTPServer` with versioned REST routing (`/api/v1`)
- **Database:** SQLite with WAL mode, foreign keys, and versioned schema migrations (`schema_migrations`, Migrations 001–006)
- **Frontend Console:** Vanilla HTML5 / CSS3 / JavaScript SPA (CAD console, 7-layer inspector, audit dashboard, hospital network coordinator, benchmark monitor)
- **Reporting Engine:** ReportLab PDF generator (`build_full_report_pdf.py`) and Matplotlib architectural visualizers (`generate_diagrams.py`)
- **Containerization:** Multi-stage `Dockerfile` and `docker-compose.yml` with health checks and persistent volume mounts.

---

## 4. Hybrid AI Assistant Protocol Layer (Phase 5)
- **Mandatory Disclosure Greeting:** The autonomous AI agent always identifies itself as an artificial intelligence assistant (*"You are speaking with the SafeLine AI Emergency Intake Assistant..."*) and immediately inquires about life-threat emergency status.
- **4-Question Structured Protocol:** Sequentially elicits Incident Type -> Location Details -> Casualties / Patient Status -> Immediate Hazards.
- **Immediate Handover Triggers:** Instantly interrupts AI intake and patches caller through to human operator if:
  1. Caller explicitly requests a human (*"operator se baat karao"*, *"give me a human"*).
  2. Acute life-safety indicators are detected (*"unconscious"*, *"chest pain"*, *"not breathing"*).
  3. Acoustic confidence drops below threshold (<0.65) or caller is gasping.
- **Context-Preserving Handover Package:** Packages transcript turns, extracted entities, urgency score, and recommended EMS response for the human operator with zero repeated questions.

---

## 5. Hospital Network & Pre-Arrival Coordination Layer (Phase 6)
- **Hospital Registry (`hospitals` table):** Tracks Pune regional trauma centers (Sassoon Level 1 Trauma Center, KEM Hospital, Ruby Hall Clinic, Deenanath Mangeshkar Hospital) with total/available beds, ICU beds, burn units, on-site ambulances, and operational status (`ACCEPTING`, `BUSY`, `DIVERTING`, `FULL`).
- **Operational Advisory Invariant:** Hospital availability data is an operational advisory aid, never a contractual guarantee of admission. Divert status generates an advisory warning (`DIVERT_WARNING`) without blocking emergency triage or dispatch.
- **Role-Based Access Control (RBAC):** Server-side enforcement matrix with 4 distinct roles:
  - `OPERATOR`: Intake, triage evaluation, transcript correction.
  - `DISPATCHER`: Ambulance dispatch, priority override, trauma pre-arrival alert issuance.
  - `SUPERVISOR`: Capacity updates, incident closure authorization, audit reviews.
  - `ADMIN`: Full system administration, hospital profile updates, benchmark execution.
- **Strict Data Provenance Separation Invariant:** Pre-arrival trauma alerts strictly isolate three independent data fields:
  1. `caller_reported`: Raw verbal statements and location provenance.
  2. `ai_extracted`: Algorithmic urgency score, reason codes, and extracted symptoms.
  3. `human_verified`: Authorizing dispatcher persona, assigned ambulance unit, verified ETA, and clinical instructions.

---

## 6. System Evaluation, Benchmark Engine & Deployment (Phase 7)
- **Automated Benchmark Harness (`services/evaluation.py`):** Runs 7 empirical regional language test suites (English, Code-Mixed Marathi+Hindi, Hindi, Marathi, Hindi Negation, Marathi Negation, Acoustic Gasping).
- **Core Non-Negotiable Targets:**
  - Under-Triage Rate: **Strictly 0.0%** (zero critical life-safety incidents misclassified as low urgency).
  - Triage Rule Latency: **< 100 ms** (measured at 0.05ms - 0.50ms).
  - Unresolved Calls: **Strictly 0** (every call is explicitly resolved or tracked in active queue).
  - Speech Word Error Rate: Measured across Indic code-mixed corpora.
- **Containerized Orchestration:** `Dockerfile` based on `python:3.11-slim` with healthcheck probing `http://localhost:8080/health`, structured logging, and persistent storage for `safeline112.db` and audio `.wav` recordings.


