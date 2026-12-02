# SetuHaul — Yard & Dock Operations Platform

Enterprise dock scheduling, driver triage, and yard operations app combining a Python/SQLite backend (`service.py`, `slot_engine.py`) with a white neumorphic Angular SPA (`setu-ui/`).

## Documentation & Tracking Files
- [spec.html](file:///Users/manjunath/setu/SetuHaul_Data_Package/spec.html) — Functional & API specification (portals, lifecycle, endpoints)
- [decion.html](file:///Users/manjunath/setu/SetuHaul_Data_Package/decion.html) — Living log of product, architecture, UI, and LLM safety decisions
- [progress.tml](file:///Users/manjunath/setu/SetuHaul_Data_Package/progress.tml) — Current project milestones, verified checks, and git status

## Architecture & Key Modules
- **Backend Server** (`service.py`): HTTP APIs, Bearer token role isolation (`DRIVER` vs `MANAGER`), multi-warehouse onboarding (`/facilities/onboard`), proactive no-GPS ETA pings (`/proactive/ping`), calendar API (`/calendar`), hallucination-guarded WhatsApp-style replies (`_humanize_reply`), and Angular static SPA serving.
- **Deterministic Slot Engine** (`slot_engine.py`): Bay allocation, TTL slot holds, truck lifecycle transitions (`ASSIGNED` -> `CHECKED_IN` -> `LOADING` -> `READY_CHECKOUT` -> `DEPARTED` / `NO_SHOW`), early-arrival bay auto-reassignment, and facility-scoped rules.
- **Angular Frontend** (`setu-ui/`):
  - **Manager Portal** (`/`, `/dashboard`, `/uat`, `/onboard`): Live Operations (`OperationsComponent`), UAT harness (`UatComponent`), and Warehouse Onboarding (`OnboardComponent`).
  - **Driver Portal** (`/driver`): Isolated Driver Sign In, bay assignment, private 4-digit check-in PIN, and dispatch chat (`DriverPortalComponent`).
- **Tests**:
  - `tests/test_enterprise_lifecycle.py` — Enterprise role isolation, full bay lifecycle, escalation reject/driver notification, multi-warehouse onboarding.
  - `scripts/run_e2e.py --isolated` — 8-scenario end-to-end backend suite.

## Quick Start
```bash
# Build frontend
cd SetuHaul_Data_Package/setu-ui && npm run build

# Start live server
cd SetuHaul_Data_Package && .venv/bin/python service.py --live --port 8080 --db setuhaul_freight_operations.db

# Run E2E verification
cd SetuHaul_Data_Package && .venv/bin/python scripts/run_e2e.py --isolated
```
