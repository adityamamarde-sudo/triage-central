# SafeLine 112: Architectural Decision Records (ADR)

## ADR-001: Preservation of Working Prototype and Modular Evolution
- **Context:** The repository contained a working prototype (`server.py`, `triage_engine.py`, `index.html`) using standard Python `http.server.ThreadingHTTPServer` and vanilla frontend JavaScript.
- **Decision:** Rather than forcing a rewrite with heavy external frameworks (which could introduce runtime dependency failures on the Windows platform), we modularized the foundation into clean packages (`core/`, `db/`, `sample_data/`, `tests/`, `docs/`) while preserving the existing working server and UI.
- **Consequences:** Zero breakage of existing interactive CAD console functionality, instant start-up time, and minimal external dependency friction.

## ADR-002: Dual Routing for API Versioning (`/api/v1` and `/api`)
- **Context:** Blueprint specifies versioned endpoints prefixed with `/api/v1`, whereas the interactive web CAD console currently uses `/api/calls`, `/api/audit`, etc.
- **Decision:** Implement `/api/v1` as the primary standard REST route and provide transparent aliases for `/api/...`.
- **Consequences:** Fully satisfies the API versioning mandate while guaranteeing 100% backward compatibility for all existing browser interactions.

## ADR-003: SQLite WAL Mode and Explicit Migration Tracking
- **Context:** High-concurrency operations in the CAD dispatcher (background telephony monitor + user requests) could lead to database locking with standard SQLite.
- **Decision:** Initialize SQLite with `PRAGMA journal_mode = WAL;` (Write-Ahead Logging) and track migrations using an explicit `schema_migrations` table.
- **Consequences:** Eliminates database lock contention between background redial monitoring and incoming HTTP requests, and ensures schema evolution is auditable and repeatable.

## ADR-004: Strict Synthetic Data Isolation
- **Context:** Emergency response software deals with sensitive life-safety scenarios.
- **Decision:** Mandate that all demo data resides in `sample_data/synthetic_calls.json` with synthetic phone numbers (`+91-98...`) and simulated coordinates.
- **Consequences:** Completely prevents accidental disclosure of real patient information, emergency recordings, or PII.

## ADR-005: 4-Tier Server-Side RBAC Enforcement Matrix (Phase 6)
- **Context:** In emergency command centers, distinct roles (call takers, dispatchers, supervisors, hospital liaisons) possess different clinical authorities. Client-side UI toggles alone are insufficient for life-critical safety.
- **Decision:** Implement server-side role validation via `check_permission()` in `core/states.py` supporting `OPERATOR`, `DISPATCHER`, `SUPERVISOR`, and `ADMIN`. Reject unauthorized actions with HTTP 403.
- **Consequences:** Guarantees that operators cannot unilaterally dispatch units or close calls, and hospital capacities can only be modified by supervisors or admins.

## ADR-006: Strict Pre-Arrival Data Provenance Separation (Phase 6)
- **Context:** When dispatching pre-arrival trauma notifications to hospital emergency departments, mixing caller unverified claims with AI algorithmic scores or verified dispatcher findings creates severe clinical liability.
- **Decision:** Structure every pre-arrival notification payload into three isolated, tamper-proof provenance blocks: `caller_reported`, `ai_extracted`, and `human_verified`.
- **Consequences:** Receiving trauma surgical teams clearly distinguish caller statements from algorithmically matched tokens and clinically verified dispatcher determinations.

## ADR-007: Operational Advisory Nature of Hospital Availability (Phase 6)
- **Context:** Hospitals frequently flag `DIVERTING` status due to internal resource constraints. If an emergency dispatch system blindly honors divert status, critical patients nearby may suffer preventable mortality.
- **Decision:** Treat hospital availability as operational advisory data rather than a contractual admission guarantee. Divert status generates a visible warning (`DIVERT_WARNING`) to the human dispatcher while preserving their override ability to route Level 5 trauma.
- **Consequences:** Clinical urgency always supersedes hospital commercial status or arbitrary lockout.


