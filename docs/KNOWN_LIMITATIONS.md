# SafeLine 112: Known Limitations & Production Readiness

SafeLine 112 (TriageCentral) is a complete 7-Phase working prototype for emergency triage, operator CAD console, carrier integration, and hospital coordination. The system's known operational boundaries, regulatory boundaries, and production deployment considerations are cataloged below:

---

## 1. Telephony Carrier Ingestion & Live Mobile Lines

1. **Carrier Telephony Integration:**
   - *Active Capabilities:* Provides full E.164 webhook ingestion (`POST /api/v1/telephony/inbound` and `POST /api/v1/telephony/real-call/{phone}`) supporting Twilio Voice Webhooks and MacroDroid Android automation webhooks.
   - *Monitored User SIMs:* Successfully monitors physical user Jio SIM lines (`9359107858` and `9395107858`), tracking real caller numbers, duration, and audio recordings.
   - *Carrier Trial Limitation:* Twilio Trial accounts restrict purchasing Indian local PSTN numbers without formal enterprise TRAI KYC compliance profiles (`Regulatory Compliance Profile`). To bridge physical cellular calls without regulatory delays, MacroDroid Android phone webhook integration was implemented and verified.

2. **Acoustic Audio & Microphone Ingestion:**
   - *Capabilities:* Native browser microphone recording via Web Audio API (`Speak Call (Mic)`), generating real 16-bit PCM WAV audio streams and transcribing in real-time. Also features automated synthetic dual-tone modulated WAV generation (`rec_*.wav`) with full HTTP 206 Range streaming support.

---

## 2. Clinical & Operational Boundaries

1. **Advisory Triage Guidance:**
   - Urgency scores (1.0 to 5.0) and priority rankings are clinical advisory recommendations designed to order dispatcher cognitive attention. The system does not issue automated clinical diagnoses, nor does it replace trained medical dispatch judgment.

2. **Hospital Availability as Operational Advisory:**
   - Hospital bed counts, ICU bay status, and burn unit capacity retrieved from the regional trauma network are operational advisory data. In emergency medical dispatch, clinical urgency strictly overrides commercial arrangements or hospital divert flags. When an ER is flagged as `DIVERTING`, the system issues an advisory warning to dispatchers (`DIVERT_WARNING`) while preserving the clinical ability to route critical Level 5 trauma.

3. **Simulated ER Pre-Arrival Auto-Acknowledgment:**
   - Pre-arrival trauma alerts (`PAN-XXXXXXXX-XXXXXX`) simulate emergency room electronic intake receipt and acknowledgment. In municipal production rollouts, this endpoint connects to hospital HL7/FHIR emergency department interfaces.

---

## 3. Deployment & Scalability

1. **Database Storage:**
   - The prototype uses SQLite with Write-Ahead Logging (WAL) and foreign keys enabled. For high-volume municipal deployments handling millions of concurrent calls, the persistence layer can be migrated to PostgreSQL using the existing modular SQL abstraction.
2. **Containerization:**
   - Full multi-stage `Dockerfile` and `docker-compose.yml` are provided, mounting persistent volumes for SQLite databases and audio recordings, with integrated automated healthchecks.


