# SetuHaul — Yard & Dock Operations Platform

Enterprise dock scheduling, driver triage, and yard operations platform combining a modular Python serverless/HTTP backend with a single-origin Angular SPA ([setu-ui/](file:///Users/manjunath/setu/SetuHaul_Data_Package/setu-ui)).

---

## Coding Rule: Self-Explanatory Folder, File & Function Naming

To keep the codebase readable without tribal knowledge or "vibe-code" ambiguity, **all contributors and coding agents MUST follow these naming & structure rules**:

1. **Domain-Scoped Folders Only (No Root Clutter)**:
   - Place modules in their domain package rather than adding loose files at the repository root:
     - `api/` — HTTP REST routing, RBAC session handling, AWS Lambda entrypoint, and training roleplay endpoints
     - `scheduling/` — Deterministic dock scheduling engine, slot holds/confirmations, and ETA confidence derivation
     - `ai/` — Hybrid model router (`Gemini Decision 1`, `Amazon Ergo` on Bedrock, `NVIDIA NIM` fallback), LangGraph routing, and safety/hallucination guardrails
     - `db/` — Dual SQLite + Aurora Serverless v2 PostgreSQL schema, seed data, and Data API/psycopg adapter
     - `observability/` — Langfuse v5 OpenTelemetry tracing, PII redaction, and CloudWatch EMF metrics
     - `agentcore_runtime/` — Containerized Bedrock AgentCore Runtime HTTP server (`GET /ping`, `POST /invocations`)
     - `infra/` — AWS CDK serverless infrastructure stack (`S3 + CloudFront + WAF -> API Gateway HTTP API -> Lambda + Layer -> Aurora Serverless v2`)
     - `scripts/` — Operational E2E verification, AI prototype checks, and benchmark scripts
     - `tests/` — Active automated test suites matching `<module>` under test
     - `docs/` — Functional API spec, architecture decision log, data dictionary, and ER diagrams
     - `legacy/` — Superseded prototypes, old HTML mockups, and retired K8s/Vercel configs
2. **Self-Describing File Names**:
   - File names must state **what the module does** using clear `snake_case` nouns (for example `dock_slot_engine.py`, `hybrid_model_router.py`, `safety_and_hallucination_guards.py`, `langfuse_and_cloudwatch.py`, `yard_operations_service.py`). Avoid generic names such as `service.py`, `helpers.py`, `utils.py`, `main.py`, or `temp.py`.
3. **Verb-First, Unambiguous Function & Method Names**:
   - Name functions and methods with `<verb>_<object>` so callers understand behavior without reading the implementation (for example `evaluate_slot_feasibility()`, `create_slot_hold()`, `confirm_slot_hold()`, `classify_with_gemini_decision1()`, `generate_dispatcher_reply()`, `enforce_agent_guardrails()`, `format_minutes_as_hhmm()`, `parse_clock_to_minutes()`).
   - Never introduce cryptic shorthand names (`hhmm`, `ts`, `tick`, `check`, `ask`, `run`) for public or cross-module helpers.
4. **Strict Legacy Quarantine**:
   - Active production modules (`api/`, `scheduling/`, `ai/`, `db/`, `observability/`, `agentcore_runtime/`, `infra/`) must **never import from `legacy/`**. When retiring a prototype or experiment, move it to `legacy/` immediately.
5. **Clean Separation of Tests & Entrypoints**:
   - Keep active test filenames aligned to the modules they verify (`tests/test_dock_slot_engine.py`, `tests/test_yard_operations_api.py`, `tests/test_aws_lambda_and_telemetry.py`, `tests/test_nvidia_nim_agents.py`, `tests/test_db_adapter.py`, `tests/test_enterprise_lifecycle.py`), so `python -m unittest discover -s tests` exercises only supported production behavior.

---

## Active Architecture Map

- **API Layer ([api/](file:///Users/manjunath/setu/SetuHaul_Data_Package/api))**:
  - [api/yard_operations_service.py](file:///Users/manjunath/setu/SetuHaul_Data_Package/api/yard_operations_service.py) — `YardOperationsService`, Bearer RBAC, multi-warehouse onboarding, calendar/board APIs, hallucination-checked replies, and Angular SPA fallback serving.
  - [api/aws_lambda_handler.py](file:///Users/manjunath/setu/SetuHaul_Data_Package/api/aws_lambda_handler.py) — `lambda_handler` for API Gateway HTTP API v2 (`/api/*`) and Bedrock AgentCore Gateway MCP tools.
  - [api/training_roleplay_agents.py](file:///Users/manjunath/setu/SetuHaul_Data_Package/api/training_roleplay_agents.py) — Deterministic roleplay simulator for coordinator training (`/training/agent`).
- **Scheduling Engine ([scheduling/](file:///Users/manjunath/setu/SetuHaul_Data_Package/scheduling))**:
  - [scheduling/dock_slot_engine.py](file:///Users/manjunath/setu/SetuHaul_Data_Package/scheduling/dock_slot_engine.py) — `DockSlotEngine`, transactional slot holds/TTL expiry, atomic confirmation & race prevention, gate PIN check-in, loading, release, checkout, and no-show state transitions.
  - [scheduling/eta_and_shipment_helpers.py](file:///Users/manjunath/setu/SetuHaul_Data_Package/scheduling/eta_and_shipment_helpers.py) — `revise_eta_from_message()`, `normalize_clock_minutes()`, `build_shipment_card()`.
- **AI & Guardrails ([ai/](file:///Users/manjunath/setu/SetuHaul_Data_Package/ai))**:
  - [ai/hybrid_model_router.py](file:///Users/manjunath/setu/SetuHaul_Data_Package/ai/hybrid_model_router.py) — `classify_with_gemini_decision1()` (Gemini Decision 1 triage/routing), `invoke_amazon_ergo_bedrock()` (`global.amazon.ergo-1.0` via Bedrock Converse), `generate_dispatcher_reply()` (AWS Bedrock -> local NVIDIA fallback), and `load_runtime_secrets()`.
  - [ai/nvidia_nim_agents.py](file:///Users/manjunath/setu/SetuHaul_Data_Package/ai/nvidia_nim_agents.py) — Local NVIDIA NIM fallback (`classify_with_nvidia_agent()`, `generate_text_with_nvidia()`, `load_nvidia_api_env()`).
  - [ai/safety_and_hallucination_guards.py](file:///Users/manjunath/setu/SetuHaul_Data_Package/ai/safety_and_hallucination_guards.py) — `enforce_agent_guardrails()`, `extract_grounded_facts()`, `find_ungrounded_evidence()`, `extract_feasible_slot_ids()`.
  - [ai/message_routing_graph.py](file:///Users/manjunath/setu/SetuHaul_Data_Package/ai/message_routing_graph.py) — LangGraph `build_message_routing_graph()` separating safety emergencies from standard dispatch flow.
- **Database ([db/](file:///Users/manjunath/setu/SetuHaul_Data_Package/db))**:
  - [db/adapter.py](file:///Users/manjunath/setu/SetuHaul_Data_Package/db/adapter.py) — SQLite + Aurora Serverless v2 PostgreSQL (`psycopg` / RDS Data API) adapter and SQL translator.
  - [db/postgres_schema.sql](file:///Users/manjunath/setu/SetuHaul_Data_Package/db/postgres_schema.sql) & [db/sqlite_schema_and_seed.sql](file:///Users/manjunath/setu/SetuHaul_Data_Package/db/sqlite_schema_and_seed.sql).
- **Observability ([observability/](file:///Users/manjunath/setu/SetuHaul_Data_Package/observability))**:
  - [observability/langfuse_and_cloudwatch.py](file:///Users/manjunath/setu/SetuHaul_Data_Package/observability/langfuse_and_cloudwatch.py) — Langfuse SDK v5 OTel tracing (`trace_context`, `observe_step`, `get_langchain_callbacks`, `flush_langfuse`), PII redaction (`redact_pii`), and CloudWatch EMF metrics (`emit_emf`).
- **Documentation ([docs/](file:///Users/manjunath/setu/SetuHaul_Data_Package/docs))**:
  - [docs/api_specification.html](file:///Users/manjunath/setu/SetuHaul_Data_Package/docs/api_specification.html), [docs/architecture_decisions_log.html](file:///Users/manjunath/setu/SetuHaul_Data_Package/docs/architecture_decisions_log.html), [docs/agent_workflow.md](file:///Users/manjunath/setu/SetuHaul_Data_Package/docs/agent_workflow.md), [docs/database_guide.md](file:///Users/manjunath/setu/SetuHaul_Data_Package/docs/database_guide.md).

---

## Quick Start

```bash
# Build frontend
cd setu-ui && npm run build

# Start live local backend + SPA
.venv/bin/python -m api.yard_operations_service --live --port 8080 --db db/setuhaul_freight_operations.db

# Run full active test suite
.venv/bin/python -m unittest discover -s tests -p "test_*.py" -v

# Run 8-scenario E2E verification
.venv/bin/python scripts/run_end_to_end_verification.py --isolated
```
