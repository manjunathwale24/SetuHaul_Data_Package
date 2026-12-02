"""Conversational driver-exception service with dock-slot hold, confirm and release.

A stdlib JSON API around one DockSlotEngine. The clock is simulated: every request carries
"now" as HH:MM on the 4 Aug 2026 snapshot day. Messages only ever produce options,
clarification questions or escalations; slot state changes only through the explicit
/holds and /appointments endpoints, each re-checked by the deterministic engine and
written to service_audit_log.

Usage:
    python3 -m api.yard_operations_service --port 8080 [--db path] [--live]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from ai.hybrid_model_router import (
    classify_with_gemini_decision1,
    generate_dispatcher_reply,
    load_runtime_secrets,
)
from ai.message_routing_graph import build_message_routing_graph
from ai.nvidia_nim_agents import (
    AgentRole,
    NVIDIAClientError,
    classify_with_nvidia_agent,
    load_nvidia_api_env,
)
from ai.safety_and_hallucination_guards import (
    enforce_agent_guardrails,
    parse_clock_to_minutes,
)
from api.training_roleplay_agents import (
    TRAINING_ROLEPLAY_PROFILES,
    generate_training_reply,
)
from db.adapter import DB_OPERATIONAL_ERRORS, is_postgres_dsn, resolve_database_target
from observability.langfuse_and_cloudwatch import (
    emit_emf,
    flush_langfuse,
    get_langchain_callbacks,
    log_http_access,
    observe_step,
    score_current_trace,
    trace_context,
)
from scheduling.dock_slot_engine import (
    HOLD_TTL_MIN,
    HOLDS_SCHEMA,
    DockSlotEngine,
    SlotFeasibilityResult,
    format_minutes_as_hhmm,
    format_minutes_as_iso,
)
from scheduling.eta_and_shipment_helpers import (
    HANDOFF_FIELDS,
    build_shipment_card,
    normalize_clock_minutes,
    revise_eta_from_message,
)


AgentFn = Callable[[AgentRole, dict[str, Any]], dict[str, Any]]
MAX_OPTIONS = 3
INACTIVE_SHIPMENTS = ("COMPLETED", "CANCELLED")
TRAINING_FACILITY_ID = "FAC-JAI-01"

# ---------------------------------------------------------------------------
# Live event bus — every agent decision, sandbox tick, and system event is
# published here so any number of UI clients can stream it in real time via SSE.
# ---------------------------------------------------------------------------
class EventBus:
    def __init__(self, capacity: int = 2000) -> None:
        self.capacity = capacity
        self.events: deque[dict[str, Any]] = deque(maxlen=capacity)
        self.subscribers: list[Any] = []
        self.lock = threading.RLock()

    def publish(self, event: dict[str, Any]) -> None:
        event["id"] = str(uuid.uuid4())
        event["ts"] = time.time()
        with self.lock:
            self.events.append(event)
            subs = list(self.subscribers)
        for q in subs:
            try:
                q.append(event)
            except Exception:
                pass

    def subscribe(self) -> Any:
        q: deque = deque(maxlen=500)
        with self.lock:
            self.subscribers.append(q)
            for e in self.events:
                q.append(e)
        return q

    def unsubscribe(self, q: Any) -> None:
        with self.lock:
            if q in self.subscribers:
                self.subscribers.remove(q)

    def history(self, limit: int = 100) -> list[dict[str, Any]]:
        with self.lock:
            return list(self.events)[-limit:]


EVENT_BUS = EventBus()


def _agent_event(
    sender: str,
    agent: str,
    decision: dict[str, Any],
    source: str,
    shipment_id: str | None = None,
    status: str | None = None,
    reply: str | None = None,
    violations: list[str] | None = None,
    message_text: str | None = None,
    thread: str | None = None,
    sim_time: str | None = None,
) -> dict[str, Any]:
    return {
        "type": "agent_decision",
        "time": sim_time or format_minutes_as_hhmm(0),
        "sender": sender,
        "agent": agent,
        "role": agent,
        "source": source,
        "decision": decision or {},
        "violations": violations or [],
        "shipment_id": shipment_id,
        "status": status,
        "reply": reply,
        "message_text": message_text,
        "thread": thread,
    }


SERVICE_SCHEMA = """
CREATE TABLE IF NOT EXISTS service_audit_log (
    audit_id INTEGER PRIMARY KEY,
    sim_ts TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS service_messages (
    external_id TEXT PRIMARY KEY,
    thread_key TEXT NOT NULL,
    sender TEXT NOT NULL,
    received_min INTEGER NOT NULL,
    response TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS service_threads (
    thread_key TEXT PRIMARY KEY,
    sender TEXT NOT NULL,
    shipment_id TEXT,
    awaiting TEXT,
    pending_text TEXT,
    not_before INTEGER,
    finish_by INTEGER,
    offered_options TEXT,
    updated_min INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS service_etas (
    eta_id INTEGER PRIMARY KEY,
    shipment_id TEXT NOT NULL REFERENCES shipments(shipment_id),
    reported_min INTEGER NOT NULL,
    eta_min INTEGER NOT NULL,
    planning_eta_min INTEGER NOT NULL,
    confidence TEXT NOT NULL,
    source TEXT NOT NULL,
    external_id TEXT,
    not_before INTEGER,
    finish_by INTEGER
);
CREATE TABLE IF NOT EXISTS service_holds (
    group_key TEXT PRIMARY KEY,
    shipment_id TEXT NOT NULL REFERENCES shipments(shipment_id),
    eta_min INTEGER NOT NULL,
    created_min INTEGER NOT NULL,
    not_before INTEGER,
    finish_by INTEGER,
    eta_id INTEGER
);
CREATE TABLE IF NOT EXISTS service_escalations (
    case_id TEXT PRIMARY KEY,
    shipment_id TEXT NOT NULL REFERENCES shipments(shipment_id),
    created_min INTEGER NOT NULL,
    record TEXT NOT NULL
);
"""

_TIME_TAIL = r"(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm)?\b"
_NOT_BEFORE = re.compile(r"\bafter\s+" + _TIME_TAIL, re.I)
_FINISH_BY = re.compile(r"\b(?:leave|done|finish(?:ed)?|out|go)\s+(?:by|before)\s+" + _TIME_TAIL, re.I)
_SHIPMENT_ID = re.compile(r"\bSHP\d{4}\b")


class ApiError(Exception):
    def __init__(self, http_status: int, error: str, **extra: Any):
        super().__init__(error)
        self.http_status, self.body = http_status, {"error": error, **extra}


def _clock(h: str, m: str | None, ampm: str | None) -> int | None:
    return normalize_clock_minutes(int(h), int(m or 0), ampm)


def extract_time_window_constraints(text: str) -> tuple[int | None, int | None, str]:
    """(not_before, finish_by, text without those phrases) so revise_eta only sees the arrival time."""
    not_before = finish_by = None
    if m := _FINISH_BY.search(text):
        parsed = _clock(*m.groups())
        if parsed is not None:
            finish_by = parsed
            text = text[:m.start()] + text[m.end():]
    if m := _NOT_BEFORE.search(text):
        parsed = _clock(*m.groups())
        if parsed is not None:
            not_before = parsed
            text = text[:m.start()] + text[m.end():]
    return not_before, finish_by, text


def parse_simulation_clock(value: Any) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"\d{1,2}:\d{2}", value):
        raise ApiError(400, "now must be HH:MM")
    minutes = parse_clock_to_minutes(value)
    if not 0 <= minutes < 24 * 60:
        raise ApiError(400, "now must be HH:MM")
    return minutes


def format_slot_option(i: int, c: SlotFeasibilityResult, eta: int) -> dict[str, Any]:
    return {"option": i + 1, "slot_id": c.slot_ids[0], "slot_ids": c.slot_ids, "dock": c.dock,
            "start": format_minutes_as_hhmm(c.start), "unload_ends": format_minutes_as_hhmm(c.end), "minutes_after_eta": c.start - eta}


class DeterministicAgent:
    """Stand-in agent that mirrors what triage / dispatch / assessment decide
    without calling the LLM. Used when no NVIDIA_API_KEY is configured so the
    live UI always shows agent activity."""

    def __call__(self, role: AgentRole, scenario: dict[str, Any]) -> dict[str, Any]:
        feasi = (scenario.get("deterministic_feasibility") or {}).get("feasible_ids") or []
        extracted = scenario.get("extracted") or {}
        shipment = scenario.get("shipment") or {}
        load = scenario.get("load") or {}
        new_order = scenario.get("new_order") or {}

        if role == AgentRole.TRIAGE:
            claimed = extracted.get("claimed_eta")
            has_shipment = bool(scenario.get("shipment_id") or shipment.get("id") or extracted.get("shipment_id"))
            has_eta = bool(claimed)
            if not has_shipment:
                action, ask, reason = "CLARIFY", "DRIVER", "shipment not identified"
            elif not has_eta:
                action, ask, reason = "CLARIFY", "DRIVER", "clock-time ETA missing"
            else:
                action, ask, reason = "PROPOSE", "NONE", "shipment and clock-time ETA known"
            return {
                "verification": "UNVERIFIED", "action": action, "ask_whom": ask,
                "selected_id": None, "state_change_allowed": False,
                "extracted": {"report_type": "ETA_UPDATE", "shipment_id": extracted.get("shipment_id"),
                              "claimed_eta": claimed, "dock_code": extracted.get("dock_code"),
                              "confirms_claim": None},
                "evidence": [f"{format_minutes_as_hhmm(scenario.get('now', 0))} driver message", str(scenario.get("message", {}).get("text", ""))[:80]],
                "question": None if action == "PROPOSE" else "Which shipment and what time will you reach the gate?",
                "reason": reason,
            }

        if role in (AgentRole.DISPATCH, AgentRole.ASSESSMENT):
            if not feasi:
                return {
                    "verification": "NOT_APPLICABLE", "action": "NO_FEASIBLE_OPTION",
                    "ask_whom": "COORDINATOR", "selected_id": None,
                    "state_change_allowed": False, "extracted": None, "evidence": [],
                    "question": None,
                    "reason": "no feasible slot passed deterministic checks",
                }
            pick = feasi[0]
            return {
                "verification": "NOT_APPLICABLE", "action": "PROPOSE",
                "ask_whom": "NONE", "selected_id": pick,
                "state_change_allowed": False,
                "extracted": {"report_type": "OTHER", "shipment_id": shipment.get("id") or new_order.get("shipment_id"),
                              "claimed_eta": None, "dock_code": None, "confirms_claim": None},
                "evidence": [f"feasible_ids={feasi}", f"picked={pick}"],
                "question": None,
                "reason": f"selected earliest feasible option {pick}",
            }

        return {
            "verification": "NOT_APPLICABLE", "action": "NO_ACTION",
            "ask_whom": "NONE", "selected_id": None, "state_change_allowed": False,
            "extracted": None, "evidence": [], "question": None,
            "reason": "unsupported role in stand-in",
        }


class YardOperationsService:
    def __init__(self, db_path: str = ":memory:", *, agent: AgentFn | None = None):
        self.db_path = db_path
        self.engine = DockSlotEngine(db_path, seed=not self._is_seeded(db_path))
        self.db = self.engine.db
        self.db.executescript(HOLDS_SCHEMA + SERVICE_SCHEMA)
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS service_sessions (
                token TEXT PRIMARY KEY,
                role TEXT NOT NULL,
                actor TEXT NOT NULL,
                driver_id TEXT,
                facility_id TEXT,
                created_ts TEXT NOT NULL
            )"""
        )
        self._ensure_column("service_threads", "offered_options", "TEXT")
        self._ensure_column("service_threads", "closed", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column("service_threads", "closed_at", "TEXT")
        self._ensure_column("service_holds", "not_before", "INTEGER")
        self._ensure_column("service_holds", "finish_by", "INTEGER")
        self._ensure_column("service_holds", "eta_id", "INTEGER")
        self.db.execute(
            "UPDATE service_holds SET eta_id=COALESCE((SELECT MAX(eta_id) FROM service_etas"
            " WHERE service_etas.shipment_id=service_holds.shipment_id"
            " AND service_etas.reported_min<=service_holds.created_min),0)"
            " WHERE eta_id IS NULL")
        self.agent = agent
        self._det_agent = DeterministicAgent()
        self.lock = threading.RLock()
        self.message_graph = build_message_routing_graph(
            self._process_message,
            lambda body: self._process_message(body, force_emergency=True),
            self._is_driver,
        )

    def _ensure_column(self, table: str, column: str, declaration: str) -> None:
        columns = {row["name"] for row in self.db.execute(f"PRAGMA table_info({table})")}
        if column not in columns:
            self.db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")

    def _is_driver(self, sender: str) -> bool:
        return self.db.execute("SELECT 1 FROM drivers WHERE driver_id=?", (sender,)).fetchone() is not None

    @staticmethod
    def _is_seeded(db_path: str) -> bool:
        if is_postgres_dsn(db_path):
            return True  # SlotEngine runs idempotent seed_postgres_if_empty()
        if db_path == ":memory:" or not Path(db_path).exists():
            return False
        with sqlite3.connect(db_path) as probe:
            return probe.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shipments'").fetchone() is not None

    # ----- helpers --------------------------------------------------------
    def audit(self, now: int, actor: str, action: str, payload: dict[str, Any]) -> None:
        self.db.execute(
            "INSERT INTO service_audit_log(sim_ts, recorded_at, actor, action, payload) VALUES (?,?,?,?,?)",
            (format_minutes_as_iso(now), datetime.now(timezone.utc).isoformat(timespec="seconds"), actor, action,
             json.dumps(payload, sort_keys=True)))

    def expire_stale_holds(self, now: int) -> None:
        expired = self.engine.expire_stale_holds(now)
        if expired:
            self.audit(now, "SYSTEM", "HOLDS_EXPIRED", {"rows": expired})

    def get_shipment(self, sid: str) -> dict[str, Any]:
        try:
            return self.engine.get_shipment(sid)
        except KeyError:
            raise ApiError(404, f"unknown shipment {sid}") from None

    def get_latest_eta(self, sid: str) -> dict[str, Any]:
        row = self.db.execute(
            "SELECT * FROM service_etas WHERE shipment_id=? ORDER BY eta_id DESC LIMIT 1",
            (sid,)).fetchone()
        if row:
            return {"eta": row["eta_min"], "planning_eta": row["planning_eta_min"], "confidence": row["confidence"],
                    "not_before": row["not_before"], "finish_by": row["finish_by"], "source": row["source"]}
        row = self.db.execute("SELECT * FROM v_latest_eta WHERE shipment_id=?", (sid,)).fetchone()
        eta = parse_clock_to_minutes(row["effective_eta_ts"])
        return {"eta": eta, "planning_eta": eta, "confidence": row["eta_confidence"], "not_before": None,
                "finish_by": None, "source": row["eta_source"]}

    def get_latest_eta_id(self, sid: str) -> int:
        row = self.db.execute("SELECT MAX(eta_id) AS eta_id FROM service_etas WHERE shipment_id=?", (sid,)).fetchone()
        return row["eta_id"] or 0

    def find_feasible_options(self, sid: str, eta: int, now: int, *, not_before: int | None = None,
                finish_by: int | None = None) -> tuple[list[SlotFeasibilityResult], list[dict[str, Any]]]:
        checks = self.engine.evaluate_slot_feasibility(sid, eta, now=now, not_before=not_before, finish_by=finish_by)
        feasible = [c for c in checks if c.feasible][:MAX_OPTIONS]
        return checks, [format_slot_option(i, c, eta) for i, c in enumerate(feasible)]

    def create_or_update_escalation(self, sid: str, eta: dict[str, Any], checks: list[SlotFeasibilityResult], now: int,
                   reason: str) -> dict[str, Any]:
        shp = self.get_shipment(sid)
        later = [c for c in checks if c.start >= eta["planning_eta"]] or checks
        same_type = {d["dock_code"] for d in self.engine.list_docks() if d["dock_type"] == shp["required_dock_type"]}
        relevant = [c for c in later if c.dock in same_type] or later
        blocking = list(dict.fromkeys(r for c in relevant for r in c.reasons))[:8]
        actions = [f"Approve exception for {c.dock} {format_minutes_as_hhmm(c.start)} (only blocked by {c.reasons[0].split()[0]})"
                   for c in relevant if len(c.reasons) == 1 and c.reasons[0].startswith("RULE005")][:1]
        actions += ["Hold the truck safely until the next open compatible slot (coordinator decides)",
                    "Divert to another facility only with customer approval",
                    "Call the driver with the decision; do not let them queue at the gate meanwhile"]
        contact = self.db.execute(
            "SELECT * FROM facility_contacts WHERE facility_id=? AND active_flag=1 AND email IS NOT NULL AND email<>''"
            " ORDER BY CASE contact_role WHEN 'SHIFT_MANAGER' THEN 0 WHEN 'WAREHOUSE_COORDINATOR' THEN 1 ELSE 2 END"
            " LIMIT 1", (shp["destination_facility_id"],)).fetchone()
        deadline = max(now + 15, min(now + 30, eta["planning_eta"] - 30))
        record = {
            "case_id": f"ESC-{sid}-{format_minutes_as_hhmm(now).replace(':', '')}", "shipment_id": sid,
            "driver_id": shp["driver_id"], "facility_id": shp["destination_facility_id"], "reason": reason,
            "constraints": {"eta": format_minutes_as_hhmm(eta["eta"]), "planning_eta": format_minutes_as_hhmm(eta["planning_eta"]),
                            "eta_confidence": eta["confidence"], "weight_kg": shp["load_weight_kg"],
                            "required_dock_type": shp["required_dock_type"],
                            "temperature_control": bool(shp["temperature_control_required"]),
                            "unload_min": shp["expected_unload_min"],
                            "not_before": format_minutes_as_hhmm(eta["not_before"]) if eta.get("not_before") is not None else None,
                            "finish_by": format_minutes_as_hhmm(eta["finish_by"]) if eta.get("finish_by") is not None else None},
            "options_checked": len(checks), "blocking_rules": blocking, "recommended_actions": actions,
            "deadline": format_minutes_as_hhmm(deadline),
            "owner": f"{contact['contact_name']} ({contact['contact_role']})" if contact else "Shift coordinator",
            "channel": f"PHONE {contact['phone']}" if contact else "Coordinator queue",
            "delivery_status": "QUEUED",
        }
        record["missing_fields"] = [f for f in HANDOFF_FIELDS if record.get(f) in (None, "", [])]
        return record

    def run_triage_with_guardrails(self, payload: dict[str, Any], deterministic: dict[str, Any], *, driver: bool) -> dict[str, Any]:
        """Advisory triage. The live agent only annotates; deterministic rules decide the outcome."""
        with observe_step(
            "triage-message",
            as_type="agent",
            input_data={"driver": driver, "message": payload.get("message") or payload.get("report")},
        ) as obs:
            source, raw, error = "deterministic", deterministic, None
            if self.agent is not None:
                try:
                    raw, source = self.agent(AgentRole.TRIAGE, payload), "agent"
                except Exception as exc:
                    error = f"{type(exc).__name__}: {exc}"
            with observe_step(
                "validate-triage-guardrails",
                as_type="guardrail",
                input_data=raw,
                metadata={"driver": driver},
            ) as guard_obs:
                guarded, violations = enforce_agent_guardrails(raw, None, payload)
                if driver and guarded.get("verification") == "VERIFIED":
                    violations.append("driver report cannot be VERIFIED without independent confirmation")
                    guarded["verification"] = "UNVERIFIED"
                if guard_obs is not None:
                    guard_obs.update(output={"passed": not violations, "violations": violations})
                score_current_trace("guard_violations", float(len(violations)))
            out = {"source": source, "answer": guarded, "violations": violations, "agent_error": error}
            if obs is not None:
                obs.update(output={"source": source, "action": guarded.get("action"), "verification": guarded.get("verification")})
            return out

    def _run_agent(self, role: AgentRole, scenario: dict[str, Any]) -> dict[str, Any]:
        """Run one agent role (live LLM if configured, else deterministic stand-in).
        Returns a guarded, structured decision with role and source."""
        with observe_step(
            f"evaluate-{role.value.replace('_', '-')}",
            as_type="agent",
            input_data={"role": role.value, "feasible_ids": (scenario.get("deterministic_feasibility") or {}).get("feasible_ids")},
        ) as obs:
            source, raw, error = "deterministic", None, None
            if self.agent is not None:
                try:
                    raw, source = self.agent(role, scenario), "agent"
                except Exception as exc:
                    error = f"{type(exc).__name__}: {exc}"
            if raw is None:
                raw = self._det_agent(role, scenario)
            with observe_step(
                "validate-agent-guardrails",
                as_type="guardrail",
                input_data=raw,
                metadata={"role": role.value},
            ) as guard_obs:
                guarded, violations = enforce_agent_guardrails(raw, None, scenario)
                if guard_obs is not None:
                    guard_obs.update(output={"passed": not violations, "violations": violations})
            out = {"role": role.value, "source": source, "decision": guarded,
                   "violations": violations, "agent_error": error}
            if obs is not None:
                obs.update(output={"source": source, "selected_id": guarded.get("selected_id"), "action": guarded.get("action")})
            return out

    @staticmethod
    def _check_reply_hallucinations(text: str, facts: dict[str, Any]) -> str | None:
        if not text or len(text.split()) < 7:
            return "too_short"
        facts_str = json.dumps(facts)
        if re.search(r"\b(?:unload_ends|REQUESTED|OPTIONS|ESCALATED|CLARIFY)\b", text):
            return "internal_code"
        if facts.get("options") and not re.search(r"(?<!D)\b1\b(?!\s*:)", text):
            return "missing_option_1"
        if not facts.get("options") and not facts.get("held_bay") and re.search(r"\b(?:bay|option)\s*[1-9]\b", text, re.I):
            return "hallucinated_bay"
        for tm in re.findall(r"\b\d{1,2}:\d{2}\b", text):
            if tm not in facts_str:
                return "hallucinated_time"
        return None

    def _humanize_reply(self, driver_text: str, facts: dict[str, Any], fallback_reply: str) -> str:
        """Use the live LLM to craft a natural human reply grounded in exact deterministic facts."""
        if self.agent is None:
            return fallback_reply
        system = (
            "You are a friendly, natural warehouse dispatcher texting a truck driver on WhatsApp. "
            "Reply in 1-2 short, warm, human sentences using ONLY the exact bay names, times, "
            "and options in the facts JSON. Never mention any bay number, slot, option, or clock time "
            "that does not appear verbatim in the facts JSON. "
            "Never use internal system codes like REQUESTED, OPTIONS, ESCALATED, or CLARIFY."
        )
        try:
            text = generate_dispatcher_reply(
                system,
                json.dumps({"driver_message": driver_text, "facts": facts}),
                temperature=0.2,
                max_tokens=512,
                timeout=12.0,
            )
            with observe_step(
                "validate-reply-hallucinations",
                as_type="guardrail",
                input_data={"candidate_reply": text, "facts": facts},
            ) as guard_obs:
                reason = self._check_reply_hallucinations(text, facts)
                if guard_obs is not None:
                    guard_obs.update(output={"passed": reason is None, "reason": reason})
            if reason is not None:
                emit_emf({"HumanizerFallbacks": (1, "Count")}, properties={"reason": reason})
                score_current_trace("humanizer_fallback", 1.0, comment=reason)
                return fallback_reply
            score_current_trace("humanizer_fallback", 0.0)
            return text
        except Exception:
            emit_emf({"HumanizerFallbacks": (1, "Count")}, properties={"reason": "exception"})
            score_current_trace("humanizer_fallback", 1.0, comment="exception")
            return fallback_reply

    def _log_chat(self, driver_id: str | None, who: str, now: int, text: str, meta: str) -> None:
        if not driver_id:
            return
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS service_chat_log ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, driver_id TEXT NOT NULL, "
            "who TEXT NOT NULL, msg_time TEXT NOT NULL, text TEXT NOT NULL, meta TEXT NOT NULL)"
        )
        self.db.execute(
            "INSERT INTO service_chat_log(driver_id, who, msg_time, text, meta) VALUES (?,?,?,?,?)",
            (driver_id, who, format_minutes_as_hhmm(now), text, meta),
        )

    def _slot_label(self, slot_id: str) -> str:
        row = self.db.execute(
            "SELECT d.dock_code, sl.slot_start_ts FROM appointment_slots sl JOIN docks d USING(dock_id) WHERE sl.slot_id=?",
            (slot_id,),
        ).fetchone()
        return f"Bay {row['dock_code']} at {row['slot_start_ts'][11:16]}" if row else slot_id

    # ----- messages -------------------------------------------------------
    def handle_chat_message(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        for key in ("external_id", "sender", "text"):
            if not isinstance(body.get(key), str) or not body[key].strip():
                raise ApiError(400, f"{key} is required")
        sender = body["sender"].strip()
        text = body["text"].strip()
        thread_key = str(body.get("thread_id") or f"DIRECT-{sender}")
        is_driver = self._is_driver(sender)
        trace_name = "handle-driver-message" if is_driver else "handle-facility-message"
        with self.lock:
            self._auto_confirm = bool(body.get("auto_confirm"))
            with trace_context(
                trace_name,
                as_type="agent",
                user_id=sender,
                session_id=thread_key,
                tags=["langgraph", "driver" if is_driver else "facility"],
                input_data={"role": "user", "content": text},
                metadata={"external_id": body["external_id"], "now": body.get("now")},
            ) as root_obs:
                try:
                    callbacks = get_langchain_callbacks()
                    cfg = {"callbacks": callbacks} if callbacks else None
                    result = self.message_graph.invoke({"body": body}, config=cfg)
                    resp = result["response"]
                    if root_obs is not None:
                        root_obs.update(
                            output={"role": "assistant", "content": resp.get("reply") or resp.get("question") or resp.get("status")},
                            metadata={
                                "status": resp.get("status"),
                                "shipment_id": resp.get("shipment_id"),
                                "duplicate": resp.get("duplicate"),
                            },
                        )
                    return 200, resp
                finally:
                    self._auto_confirm = False

    def _process_message(self, body: dict[str, Any], *, force_emergency: bool = False) -> dict[str, Any]:
        now = parse_simulation_clock(body.get("now"))
        ext, sender, text = body["external_id"], body["sender"].strip(), body["text"].strip()
        thread_id = body.get("thread_id")
        prior = self.db.execute("SELECT response FROM service_messages WHERE external_id=?", (ext,)).fetchone()
        if prior:
            return {**json.loads(prior["response"]), "duplicate": True}
        self.expire_stale_holds(now)
        is_driver = self._is_driver(sender)
        contact = self.db.execute("SELECT * FROM facility_contacts WHERE contact_id=?", (sender,)).fetchone()
        if not is_driver and contact is None and not sender.startswith("FAC-"):
            raise ApiError(400, f"unknown sender {sender}")
        thread_key = thread_id or f"DIRECT-{sender}"
        state = self.db.execute("SELECT * FROM service_threads WHERE thread_key=?", (thread_key,)).fetchone()
        state = dict(state) if state and state["sender"] == sender else {}
        if is_driver:
            response = self._driver_message(
                now, ext, sender, thread_id, text, state, emergency=force_emergency)
        else:
            response = self._facility_message(now, ext, sender, thread_id, text, contact)
        response.update({"external_id": ext, "thread_id": thread_key, "duplicate": False, "holds_created": 0})
        self.db.execute("INSERT INTO service_messages VALUES (?,?,?,?,?)",
                        (ext, thread_key, sender, now, json.dumps(response)))
        if is_driver:
            self._log_chat(sender, "driver", now, text, "Driver")
            reply_txt = response.get("reply") or response.get("question") or response.get("error") or response.get("status")
            if reply_txt:
                self._log_chat(sender, "bot", now, str(reply_txt), f"Assistant ({response.get('status', 'OK')})")
            if response.get("shipment_id"):
                self._activate_shipment(response["shipment_id"], now)
        self.audit(now, sender, "MESSAGE_PROCESSED",
                   {"external_id": ext, "thread": thread_key, "status": response["status"],
                    "shipment_id": response.get("shipment_id")})
        EVENT_BUS.publish({"type": "board_updated", "shipment_id": response.get("shipment_id"),
                           "status": response.get("status")})
        return response

    def _activate_shipment(self, sid: str, now: int) -> None:
        self.db.execute(
            "UPDATE shipments SET current_status='IN_TRANSIT', updated_at=? WHERE shipment_id=? AND current_status='PLANNED'",
            (format_minutes_as_iso(now), sid),
        )

    def _resolve_shipment_for_message(self, sender: str, thread_id: str | None, text: str,
              state: dict[str, Any]) -> tuple[str | None, str, list[dict[str, Any]]]:
        cands = [dict(r) for r in self.db.execute(
            f"SELECT shipment_id, order_reference, current_status FROM shipments WHERE driver_id=? AND current_status"
            f" NOT IN ({','.join('?' * len(INACTIVE_SHIPMENTS))}) ORDER BY original_eta_ts",
            (sender, *INACTIVE_SHIPMENTS))]
        ids = {c["shipment_id"] for c in cands}
        named = [c["shipment_id"] for c in cands if c["shipment_id"] in _SHIPMENT_ID.findall(text)
                 or c["order_reference"] in text
                 or re.search(rf"(?<![\d:]){c['order_reference'][-3:]}(?![\d:])", text)]
        if len(named) == 1:
            return named[0], "named in message", cands
        if state.get("shipment_id") in ids:
            return state["shipment_id"], "earlier in this thread", cands
        if thread_id:
            row = self.db.execute("SELECT driver_id, shipment_id FROM chat_threads WHERE thread_id=?",
                                  (thread_id,)).fetchone()
            if row and row["driver_id"] == sender and row["shipment_id"] in ids:
                return row["shipment_id"], f"chat thread {thread_id}", cands
        if len(cands) == 1:
            return cands[0]["shipment_id"], "driver's only active shipment", cands
        return None, "ambiguous" if cands else "no active shipment", cands

    def _save_thread(self, key: str, sender: str, now: int, **fields: Any) -> None:
        self.db.execute(
            "INSERT INTO service_threads(thread_key, sender, shipment_id, awaiting, pending_text, not_before, finish_by,"
            " offered_options, updated_min)"
            " VALUES (:k,:s,:shipment_id,:awaiting,:pending_text,:not_before,:finish_by,:offered_options,:now)"
            " ON CONFLICT(thread_key) DO UPDATE SET shipment_id=:shipment_id, awaiting=:awaiting,"
            " pending_text=:pending_text, not_before=:not_before, finish_by=:finish_by,"
            " offered_options=:offered_options, updated_min=:now",
            {"k": key, "s": sender, "now": now, "shipment_id": None, "awaiting": None, "pending_text": None,
             "not_before": None, "finish_by": None, "offered_options": None, **fields})

    def _driver_message(self, now: int, ext: str, sender: str, thread_id: str | None, text: str,
                        state: dict[str, Any], *, emergency: bool = False) -> dict[str, Any]:
        thread_key = thread_id or f"DIRECT-{sender}"
        sid, linked_by, cands = self._resolve_shipment_for_message(sender, thread_id, text, state)
        message = {"thread_id": thread_key, "sender": sender, "text": text, "sent_at": format_minutes_as_hhmm(now),
                   "external_id": ext}
        nb, fb, eta_text = extract_time_window_constraints(text)
        not_before = nb if nb is not None else state.get("not_before")
        finish_by = fb if fb is not None else state.get("finish_by")
        pending = " ".join(filter(None, [state.get("pending_text"), text]))

        if emergency:
            return self._safety_escalation(now, sender, thread_key, sid, text, cands, linked_by)

        if sid is None:
            cards = [build_shipment_card(self.engine, c["shipment_id"]) for c in cands]
            if cands:
                listing = " or ".join(
                    f"{c['order_reference']}" + (f" (slot {c['current_appointment']['start']})"
                                                 if c["current_appointment"] else "") for c in cards)
                question = f"You have {len(cands)} loads today: {listing}. Which one is this message about?"
                ask = "DRIVER"
            else:
                question, ask = "No active shipment is linked to you; a coordinator will contact you.", "COORDINATOR"
            triage = self.run_triage_with_guardrails({"message": message, "candidate_shipments": cards, "independent_confirmation": []},
                                 self._answer("CLARIFY", ask, "UNVERIFIED", question, "shipment not identified"),
                                 driver=True)
            self._save_thread(thread_key, sender, now, awaiting="shipment", pending_text=pending,
                              not_before=not_before, finish_by=finish_by)
            return {"status": "CLARIFY", "shipment_id": None, "linked_by": linked_by, "missing": ["shipment_id"],
                    "question": question, "ask_whom": ask, "reply": question, "options": [], "escalation": None,
                    "candidates": [c["shipment_id"] for c in cands], "triage": triage}

        if not state.get("offered_options"):
            pin_match = re.search(r"\b(\d{4})\b", text)
            if pin_match and not re.search(r"\b(?:eta|at|around|by)\b", text, re.I):
                apt_row = self.db.execute(
                    "SELECT appointment_id, lifecycle_stage FROM appointments"
                    " WHERE shipment_id=? AND is_current=1 ORDER BY appointment_id DESC LIMIT 1",
                    (sid,),
                ).fetchone()
                if apt_row and apt_row["lifecycle_stage"] == "ASSIGNED":
                    ok, _, msg = self.engine.checkin_appointment(apt_row["appointment_id"], pin_match.group(1), now=now)
                    if ok:
                        EVENT_BUS.publish({"type": "board_updated", "appointment_id": apt_row["appointment_id"], "stage": "CHECKED_IN"})
                        return {"status": "CHECKED_IN", "stage": "CHECKED_IN", "shipment_id": sid,
                                "appointment_id": apt_row["appointment_id"], "reply": msg,
                                "options": [], "escalation": None}

        selected = self._select_offered_option(
            now, ext, sender, thread_key, sid, text, state, not_before, finish_by)
        if selected is not None:
            return selected

        prev = self.get_latest_eta(sid)
        history = [(prev["eta"], prev["confidence"])]
        revised = revise_eta_from_message(eta_text, now, history)
        if revised["planning_eta"] is None and state.get("pending_text"):
            revised = revise_eta_from_message(extract_time_window_constraints(state["pending_text"])[2], now, history)
        card = build_shipment_card(self.engine, sid)
        if revised["planning_eta"] is None and re.search(
            r"\b(?:arrived\s+early|at\s+(?:the\s+)?gate|gate\s+pe|reached\s+gate|i\s+am\s+here|already\s+here)\b",
            text, re.I,
        ):
            revised = {"eta": now, "confidence": "HIGH", "planning_eta": now, "rule": "driver already at gate -> immediate ETA"}
        if revised["planning_eta"] is None:
            cant_make_it = bool(re.search(
                r"\b(?:won'?t\s+(?:be\s+able\s+to\s+)?make\s+it|can'?t\s+make\s+it|cannot\s+make\s+it|unable\s+to\s+(?:reach|make|come)|not\s+coming)\b",
                text, re.I,
            ))
            if cant_make_it:
                reply = "Understood — thanks for letting us know. Should I cancel your slot or move you to a later time? Reply with a new ETA or 'cancel'."
            else:
                reply = "Got it, thanks for the heads-up. Roughly what time do you expect to reach the gate, and do you have a time you must leave by?"
            triage = self.run_triage_with_guardrails({"message": message, "linked": card, "independent_confirmation": []},
                                 self._answer("CLARIFY", "DRIVER", "UNVERIFIED", reply, revised["rule"]),
                                 driver=True)
            self._save_thread(thread_key, sender, now, shipment_id=sid, awaiting="eta", pending_text=None,
                              not_before=not_before, finish_by=finish_by)
            return {"status": "CLARIFY", "shipment_id": sid, "linked_by": linked_by, "missing": ["eta"],
                    "eta": revised, "question": reply, "ask_whom": "DRIVER", "reply": reply, "options": [],
                    "escalation": None, "triage": triage}

        if finish_by is not None and finish_by <= revised["planning_eta"]:
            question = (f"Your leave-by time ({format_minutes_as_hhmm(finish_by)}) is before your arrival ETA "
                        f"({format_minutes_as_hhmm(revised['planning_eta'])}). What time will you arrive, and by when must you leave?")
            triage = self.run_triage_with_guardrails({"message": message, "linked": card, "independent_confirmation": []},
                                 self._answer("CLARIFY", "DRIVER", "UNVERIFIED", question, "finish_by before eta"),
                                 driver=True)
            self._save_thread(thread_key, sender, now, shipment_id=sid, awaiting="eta")
            return {"status": "CLARIFY", "shipment_id": sid, "linked_by": linked_by,
                    "missing": ["eta", "finish_by"], "eta": revised, "question": question,
                    "ask_whom": "DRIVER", "reply": question, "options": [], "escalation": None, "triage": triage}

        self.db.execute(
            "INSERT INTO service_etas(shipment_id, reported_min, eta_min, planning_eta_min, confidence, source,"
            " external_id, not_before, finish_by) VALUES (?,?,?,?,?,?,?,?,?)",
            (sid, now, revised["eta"], revised["planning_eta"], revised["confidence"], "DRIVER_CHAT", ext,
             not_before, finish_by))
        self.audit(now, sender, "ETA_REVISED", {"shipment_id": sid, "external_id": ext, **revised,
                                                "not_before": not_before, "finish_by": finish_by})
        self._save_thread(thread_key, sender, now, shipment_id=sid, not_before=not_before, finish_by=finish_by)
        eta = {**revised, "not_before": not_before, "finish_by": finish_by}
        payload = {"message": message, "linked": {**card, "planning_eta": format_minutes_as_hhmm(revised["planning_eta"])},
                   "eta_rule": revised["rule"], "independent_confirmation": []}
        result = self._plan_slot_options_and_hold(now, sid, eta, linked_by, payload, actor=sender, persist=True)
        result["eta"] = revised
        return result

    def _safety_escalation(self, now: int, sender: str, thread_key: str, sid: str | None, text: str,
                           candidates: list[dict[str, Any]], linked_by: str) -> dict[str, Any]:
        record: dict[str, Any]
        if sid:
            eta = self.get_latest_eta(sid)
            checks = self.engine.evaluate_slot_feasibility(
                sid, eta["planning_eta"], now=now, not_before=eta.get("not_before"),
                finish_by=eta.get("finish_by"))
            record = self.create_or_update_escalation(sid, eta, checks, now, f"Potential driver safety emergency: {text[:160]}")
            self.db.execute("INSERT OR REPLACE INTO service_escalations VALUES (?,?,?,?)",
                            (record["case_id"], sid, now, json.dumps(record)))
            self.audit(now, sender, "SAFETY_ESCALATED",
                       {"case_id": record["case_id"], "shipment_id": sid, "reason": record["reason"]})
        else:
            case_id = f"SAFETY-{sender}-{now}"
            cand_ids = [item["shipment_id"] for item in candidates]
            record = {"case_id": case_id, "shipment_id": cand_ids[0] if cand_ids else None,
                      "driver_id": sender, "reason": f"Potential driver safety emergency: {text[:160]}",
                      "candidates": cand_ids, "owner": "SetuHaul coordinator",
                      "channel": "DISPATCH", "delivery_status": "QUEUED"}
            self.db.execute("INSERT OR REPLACE INTO service_escalations VALUES (?,?,?,?)",
                            (case_id, cand_ids[0] if cand_ids else "", now, json.dumps(record)))
            self.audit(now, sender, "SAFETY_ESCALATED", {"case_id": case_id, "reason": record["reason"]})

        self._save_thread(thread_key, sender, now, shipment_id=sid)
        reply = ("Safety concern recorded for escalation. Move to a safe location if you can and contact local "
                 "emergency services and SetuHaul dispatch immediately. Do not proceed to the dock.")
        payload = {"message": {"sender": sender, "text": text, "sent_at": format_minutes_as_hhmm(now)},
                   "linked": build_shipment_card(self.engine, sid) if sid else None,
                   "independent_confirmation": []}
        triage = self.run_triage_with_guardrails(
            payload, self._answer("ESCALATE", "COORDINATOR", "UNVERIFIED", None, "driver safety emergency"),
            driver=True)
        return {"status": "ESCALATED", "shipment_id": sid, "linked_by": linked_by, "options": [],
                "question": None, "reply": reply, "escalation": record, "triage": triage}

    def _select_offered_option(self, now: int, ext: str, sender: str, thread_key: str, sid: str, text: str,
                               state: dict[str, Any], not_before: int | None,
                               finish_by: int | None) -> dict[str, Any] | None:
        offered = state.get("offered_options")
        if not offered:
            return None
        options = json.loads(offered)
        if revise_eta_from_message(extract_time_window_constraints(text)[2], now, [])["planning_eta"] is not None:
            return None

        if re.search(r"\b(?:cancel|nahi|chhod|never\s*mind|skip|drop\s*it|no\s+thanks)\b", text, re.I):
            self._save_thread(thread_key, sender, now, shipment_id=sid, not_before=not_before,
                              finish_by=finish_by, offered_options=None, awaiting=None)
            reply = "Okay, cancelled those options; your current slot stays safe. Tell me your new ETA anytime."
            return {"status": "CLARIFY", "shipment_id": sid, "options": [], "question": reply,
                    "reply": reply, "ask_whom": "DRIVER", "escalation": None}

        # Extract candidate selection: explicit numbers (not inside dock codes like D2), ordinals, or dock code
        cleaned_no_dock = re.sub(r"\bD[1-9]\b", "", text, flags=re.I)
        nums = [int(n) for n in re.findall(r"\b(\d+)\b", cleaned_no_dock)]
        ordinals = [
            (r"\b(?:1st|first|pehla)\b", 1),
            (r"\b(?:2nd|second|doosra|dusra)\b", 2),
            (r"\b(?:3rd|third|teesra|tisra)\b", 3),
        ]
        ord_picks = [val for pat, val in ordinals if re.search(pat, text, re.I)]
        dock_hits = [i + 1 for i, o in enumerate(options)
                     if re.search(rf"\b{re.escape(o['dock'])}\b", text, re.I)]
        accepts = bool(re.fullmatch(r"\s*(?:yes|yeah|yep|okay|ok|haan|please)\s*[.!]?\s*", text, re.I))

        choice: int | None = None
        if len(nums) == 1 and not ord_picks and not dock_hits:
            choice = nums[0]
        elif len(ord_picks) == 1 and not nums and not dock_hits:
            choice = ord_picks[0]
        elif len(dock_hits) == 1 and not nums and not ord_picks:
            choice = dock_hits[0]
        elif accepts and len(options) == 1:
            choice = 1
        else:
            question = f"Which option should I hold? Please reply with just a number from 1 to {len(options)}."
            self._save_thread(thread_key, sender, now, shipment_id=sid, not_before=not_before,
                              finish_by=finish_by, offered_options=offered, awaiting="option")
            return {"status": "CLARIFY", "shipment_id": sid, "options": options, "question": question,
                    "reply": question, "ask_whom": "DRIVER", "escalation": None}

        if choice < 1 or choice > len(options):
            question = f"That option wasn't offered. Please choose a number from 1 to {len(options)}."
            self._save_thread(thread_key, sender, now, shipment_id=sid, not_before=not_before,
                              finish_by=finish_by, offered_options=offered, awaiting="option")
            return {"status": "CLARIFY", "shipment_id": sid, "options": options, "question": question,
                    "reply": question, "ask_whom": "DRIVER", "escalation": None}

        eta = self.get_latest_eta(sid)
        if not_before is not None:
            eta["not_before"] = not_before
        if finish_by is not None:
            eta["finish_by"] = finish_by
        checks, fresh_options = self.find_feasible_options(
            sid, eta["planning_eta"], now, not_before=eta.get("not_before"), finish_by=eta.get("finish_by"))
        slot_id = options[choice - 1]["slot_id"]
        current = next((check for check in checks if check.slot_ids[0] == slot_id and check.feasible), None)
        if current is None:
            refreshed = self._plan_slot_options_and_hold(
                now, sid, eta, "previously offered option", {"message": {"thread_id": thread_key,
                "sender": sender, "text": text}, "linked": build_shipment_card(self.engine, sid),
                "independent_confirmation": []}, actor=sender, persist=True)
            refreshed["reply"] = "That option is no longer available. " + refreshed["reply"]
            return refreshed

        with observe_step(
            "hold-dock-slot",
            as_type="tool",
            input_data={"shipment_id": sid, "slot_ids": current.slot_ids, "eta": format_minutes_as_hhmm(eta["planning_eta"])},
        ) as hold_obs:
            ok, group = self.engine.create_slot_hold(
                sid, current, eta["planning_eta"], now=now,
                not_before=eta.get("not_before"), finish_by=eta.get("finish_by"))
            if hold_obs is not None:
                hold_obs.update(output={"ok": ok, "group_or_reason": group})
        if not ok:
            refreshed = self._plan_slot_options_and_hold(
                now, sid, eta, "previously offered option", {"message": {"thread_id": thread_key,
                "sender": sender, "text": text}, "linked": build_shipment_card(self.engine, sid),
                "independent_confirmation": []}, actor=sender, persist=True)
            refreshed["reply"] = "Someone just grabbed that bay! " + refreshed["reply"]
            return refreshed

        self.db.execute(
            "INSERT INTO service_holds(group_key, shipment_id, eta_min, created_min, not_before, finish_by, eta_id)"
            " VALUES (?,?,?,?,?,?,?)",
            (group, sid, eta["planning_eta"], now, eta.get("not_before"), eta.get("finish_by"),
             self.get_latest_eta_id(sid)))
        self.audit(now, sender, "HOLD_CREATED",
                   {"group": group, "shipment_id": sid, "slot_ids": current.slot_ids, "source": "driver option"})
        status, detail = self.engine.request_slot_hold_confirmation(sid, group, now=now, request_key=f"driver-message:{ext}")
        if status != "REQUESTED":
            raise ApiError(409, f"could not request selected option: {detail}", status=status)
        self.audit(now, sender, "HOLD_REQUESTED",
                   {"group": group, "shipment_id": sid, "request_key": f"driver-message:{ext}"})
        self._save_thread(thread_key, sender, now, shipment_id=sid, not_before=eta.get("not_before"),
                          finish_by=eta.get("finish_by"))
        if getattr(self, "_auto_confirm", False):
            c_ok, c_detail = self.engine.confirm_slot_hold(
                sid, group, eta["planning_eta"], now=now, warehouse_ref=f"auto-confirm:{ext}"
            )
            if not c_ok:
                raise ApiError(409, f"could not auto-confirm: {c_detail}", status=c_ok)
            apt = self.db.execute(
                "SELECT appointment_id, checkin_code FROM appointments WHERE shipment_id=? AND is_current=1",
                (sid,),
            ).fetchone()
            apt_id = apt["appointment_id"] if apt else None
            pin = apt["checkin_code"] if apt else None
            reply = f"Confirmed! Bay {current.dock} at {format_minutes_as_hhmm(current.start)} is assigned to you. Check-in PIN: {pin}."
            return {"status": "CONFIRMED", "stage": "ASSIGNED", "shipment_id": sid,
                    "appointment_id": apt_id, "checkin_code": pin, "dock": current.dock,
                    "slot_ids": current.slot_ids, "start": format_minutes_as_hhmm(current.start), "reply": reply,
                    "options": [], "escalation": None}
        reply = self._humanize_reply(
            text,
            {"status": "REQUESTED", "shipment_id": sid, "held_bay": current.dock,
             "start": format_minutes_as_hhmm(current.start), "unload_ends": format_minutes_as_hhmm(current.end),
             "note": "Held for warehouse approval; not confirmed until warehouse accepts."},
            f"Got it — I've held Bay {current.dock} at {format_minutes_as_hhmm(current.start)} for you and sent it to the "
            "warehouse for approval. Hang tight, it's not confirmed until they accept.",
        )
        return {"status": "REQUESTED", "shipment_id": sid, "group": group, "slot_ids": current.slot_ids,
                "dock": current.dock, "start": format_minutes_as_hhmm(current.start), "unload_ends": format_minutes_as_hhmm(current.end),
                "options": fresh_options, "question": None, "reply": reply, "escalation": None}

    def _plan_slot_options_and_hold(self, now: int, sid: str, eta: dict[str, Any], linked_by: str, payload: dict[str, Any], *,
              actor: str, persist: bool) -> dict[str, Any]:
        with observe_step(
            "check-feasible-slots",
            as_type="tool",
            input_data={"shipment_id": sid, "planning_eta": format_minutes_as_hhmm(eta["planning_eta"]), "now": format_minutes_as_hhmm(now)},
        ) as check_obs:
            checks, opts = self.find_feasible_options(sid, eta["planning_eta"], now, not_before=eta.get("not_before"),
                                        finish_by=eta.get("finish_by"))
            if check_obs is not None:
                check_obs.update(output={"feasible_count": len(opts), "slot_ids": [o["slot_id"] for o in opts]})
        feasible_ids = [o["slot_id"] for o in opts]
        shp = self.engine.get_shipment(sid)

        dispatch_scenario = {
            "now": format_minutes_as_hhmm(now),
            "reason": f"driver-declared ETA {format_minutes_as_hhmm(eta['planning_eta'])}",
            "shipment": {"id": sid, "priority": shp.get("priority_code"),
                         "required_dock_type": shp.get("required_dock_type"),
                         "load_weight_kg": shp.get("load_weight_kg"),
                         "temperature_control_required": bool(shp.get("temperature_control_required")),
                         "expected_unload_min": shp.get("expected_unload_min")},
            "slots": [{"id": o["slot_id"], "dock": o["dock"],
                       "start": o["start"], "end": o["unload_ends"]} for o in opts],
            "deterministic_feasibility": {
                "feasible_ids": feasible_ids,
                "note": "Only these dock IDs passed capacity, weight, type, refrigeration and availability checks.",
            },
        }
        dispatch_decision = self._run_agent(AgentRole.DISPATCH, dispatch_scenario)
        EVENT_BUS.publish(_agent_event(
            sender=actor, agent="dispatch", decision=dispatch_decision["decision"],
            source=dispatch_decision["source"], shipment_id=sid, status="DISPATCH",
            reply=None, violations=dispatch_decision["violations"],
            message_text=(payload.get("message") or {}).get("text"), thread=None,
            sim_time=format_minutes_as_hhmm(now)))

        assessment_scenario = {
            "now": format_minutes_as_hhmm(now),
            "new_order": {"shipment_id": sid, "order_reference": shp.get("order_reference"),
                          "priority": shp.get("priority_code"), "eta": format_minutes_as_hhmm(eta["planning_eta"])},
            "load": {"weight_kg": shp.get("load_weight_kg"),
                     "required_dock_type": shp.get("required_dock_type"),
                     "temperature_control_required": bool(shp.get("temperature_control_required"))},
            "options": opts,
            "deterministic_feasibility": {
                "feasible_ids": feasible_ids,
                "note": "Only these dock IDs passed capacity, weight, type, refrigeration and availability checks.",
            },
        }
        assessment_decision = self._run_agent(AgentRole.ASSESSMENT, assessment_scenario)

        EVENT_BUS.publish(_agent_event(
            sender=actor, agent="assessment", decision=assessment_decision["decision"],
            source=assessment_decision["source"], shipment_id=sid, status="ASSESSMENT",
            reply=None, violations=assessment_decision["violations"],
            message_text=(payload.get("message") or {}).get("text"), thread=None,
            sim_time=format_minutes_as_hhmm(now)))

        if opts:
            driver_msg = str((payload.get("message") or {}).get("text") or "")
            fallback = ("Here are the open bays I can get you into: " + "; ".join(
                f"{o['option']}) Bay {o['dock']} at {o['start']} (done by {o['unload_ends']})" for o in opts)
                + f". Just reply with the option number and I'll hold it for {HOLD_TTL_MIN} minutes while I check "
                  "with the warehouse — your current slot stays safe until then.")
            reply = self._humanize_reply(
                driver_msg,
                {"status": "OPTIONS", "shipment_id": sid, "hold_minutes": HOLD_TTL_MIN,
                 "options": [{"option": o["option"], "bay": o["dock"], "start": o["start"], "done_by": o["unload_ends"]} for o in opts],
                 "note": "Options only, not booked yet; current slot stays safe until they pick an option."},
                fallback,
            )
            if persist:
                message = payload.get("message", {})
                self._save_thread(
                    message.get("thread_id", f"DIRECT-{actor}"), message.get("sender", actor), now,
                    shipment_id=sid, not_before=eta.get("not_before"), finish_by=eta.get("finish_by"),
                    offered_options=json.dumps(opts))
            triage = self.run_triage_with_guardrails(payload, self._answer("PROPOSE", "NONE", "UNVERIFIED", None,
                                                       "shipment and clock-time ETA known"), driver=True)
            triage_decision = {"role": "triage", "source": triage["source"], "decision": triage["answer"],
                               "violations": triage["violations"], "agent_error": triage["agent_error"]}
            EVENT_BUS.publish(_agent_event(
                sender=actor, agent="triage", decision=triage_decision["decision"],
                source=triage_decision["source"], shipment_id=sid, status="OPTIONS",
                reply=reply, violations=triage_decision["violations"],
                message_text=(payload.get("message") or {}).get("text"), thread=None,
                sim_time=format_minutes_as_hhmm(now)))
            agent_decisions = [triage_decision, dispatch_decision, assessment_decision]
            return {"status": "OPTIONS", "shipment_id": sid, "linked_by": linked_by, "options": opts,
                    "options_checked": len(checks), "question": None, "reply": reply, "escalation": None,
                    "triage": triage, "agent_decisions": agent_decisions}
        record = self.create_or_update_escalation(sid, eta, checks, now,
                                 f"No feasible slot for planning ETA {format_minutes_as_hhmm(eta['planning_eta'])}")
        if persist:
            message = payload.get("message", {})
            self._save_thread(message.get("thread_id", f"DIRECT-{actor}"), message.get("sender", actor), now,
                              shipment_id=sid, not_before=eta.get("not_before"), finish_by=eta.get("finish_by"))
            self.db.execute("INSERT OR IGNORE INTO service_escalations VALUES (?,?,?,?)",
                            (record["case_id"], sid, now, json.dumps(record)))
            self.audit(now, actor, "ESCALATED", {"case_id": record["case_id"], "shipment_id": sid,
                                                 "owner": record["owner"], "channel": record["channel"]})
        reply = (f"I don't see an open bay around {format_minutes_as_hhmm(eta['planning_eta'])}, so I've flagged "
                 f"{record['owner'].split(' (')[0]} to help sort this out. Please check in with dispatch "
                 f"before {record['deadline']} and hold off coming to the gate until they confirm.")
        triage = self.run_triage_with_guardrails(payload, self._answer("ESCALATE", "COORDINATOR", "UNVERIFIED", None,
                                                   "no feasible slot"), driver=True)
        triage_decision = {"role": "triage", "source": triage["source"], "decision": triage["answer"],
                           "violations": triage["violations"], "agent_error": triage["agent_error"]}
        EVENT_BUS.publish(_agent_event(
            sender=actor, agent="triage", decision=triage_decision["decision"],
            source=triage_decision["source"], shipment_id=sid, status="ESCALATED",
            reply=reply, violations=triage_decision["violations"],
            message_text=(payload.get("message") or {}).get("text"), thread=None,
            sim_time=format_minutes_as_hhmm(now)))
        agent_decisions = [triage_decision, dispatch_decision, assessment_decision]
        return {"status": "ESCALATED", "shipment_id": sid, "linked_by": linked_by, "options": [],
                "options_checked": len(checks), "question": None, "reply": reply, "escalation": record,
                "triage": triage, "agent_decisions": agent_decisions}

    def _facility_message(self, now: int, ext: str, sender: str, thread_id: str | None, text: str,
                          contact: sqlite3.Row | None) -> dict[str, Any]:
        facility = contact["facility_id"] if contact else sender
        ids = [r["shipment_id"] for r in self.db.execute(
            "SELECT shipment_id, order_reference FROM shipments WHERE destination_facility_id=?", (facility,))
            if r["shipment_id"] in text or r["order_reference"] in text]
        sid = ids[0] if len(ids) == 1 else None
        payload = {"message": {"source": "FACILITY", "id": ext, "sender": sender, "text": text},
                   "linked": build_shipment_card(self.engine, sid) if sid else None,
                   "independent_confirmation": [f"facility message {ext}"]}
        triage = self.run_triage_with_guardrails(payload, self._answer(
            "NO_ACTION", "COORDINATOR" if sid else "NONE", "VERIFIED", None,
            "facility report recorded; coordinator applies any booking or dock change"), driver=False)
        return {"status": "ACKNOWLEDGED", "shipment_id": sid, "linked_by": "named in facility message" if sid else None,
                "options": [], "question": None, "escalation": None,
                "reply": "Recorded. A coordinator will apply any booking or dock change after review.",
                "triage": triage}

    @staticmethod
    def _answer(action: str, ask: str, verification: str, question: str | None, reason: str) -> dict[str, Any]:
        return {"verification": verification, "action": action, "ask_whom": ask, "selected_id": None,
                "state_change_allowed": False, "extracted": None, "evidence": [], "question": question,
                "reason": reason}

    # ----- options, holds and appointments --------------------------------
    def get_options(self, sid: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        now = parse_simulation_clock(query.get("now"))
        with self.lock:
            self.get_shipment(sid)
            self.expire_stale_holds(now)
            eta = self.get_latest_eta(sid)
            if query.get("eta"):
                eta.update(eta=parse_simulation_clock(query["eta"]), planning_eta=parse_simulation_clock(query["eta"]), confidence="REQUESTED")
            for key in ("not_before", "finish_by"):
                if query.get(key):
                    eta[key] = parse_simulation_clock(query[key])
            payload = {"linked": build_shipment_card(self.engine, sid)}
            result = self._plan_slot_options_and_hold(now, sid, eta, "shipment id", payload, actor="API", persist=False)
            result.pop("triage")
            result["planning_eta"] = format_minutes_as_hhmm(eta["planning_eta"])
            result["holds_created"] = 0
            return 200, result

    def _held_slots(self, sid: str) -> list[str]:
        return [r["group_key"] for r in self.db.execute(
            "SELECT DISTINCT group_key FROM slot_holds WHERE shipment_id=? AND state='HELD'", (sid,))]

    def post_hold(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        now = parse_simulation_clock(body.get("now"))
        sid, slot_id = body.get("shipment_id"), body.get("slot_id")
        if not isinstance(sid, str) or not isinstance(slot_id, str):
            raise ApiError(400, "shipment_id and slot_id are required")
        actor = body.get("actor", "DRIVER")
        with self.lock:
            self.get_shipment(sid)
            self.expire_stale_holds(now)
            eta = self.get_latest_eta(sid)
            if body.get("eta"):
                eta.update(planning_eta=parse_simulation_clock(body["eta"]), not_before=None, finish_by=None)
            planning = eta["planning_eta"]
            checks = self.engine.evaluate_slot_feasibility(sid, planning, now=now, not_before=eta.get("not_before"),
                                       finish_by=eta.get("finish_by"))
            option = next((c for c in checks if c.slot_ids[0] == slot_id), None)
            reasons = option.reasons if option else [f"{slot_id} is not a slot start for {sid}"]
            if option is None or not option.feasible:
                self.audit(now, actor, "HOLD_REJECTED", {"shipment_id": sid, "slot_id": slot_id, "reasons": reasons})
                raise ApiError(409, "slot not available", status="REJECTED", reasons=reasons)
            replaced = self._held_slots(sid)
            ok, detail = self.engine.create_slot_hold(
                sid, option, planning, now=now, not_before=eta.get("not_before"), finish_by=eta.get("finish_by"))
            if not ok:
                self.audit(now, actor, "HOLD_REJECTED", {"shipment_id": sid, "slot_id": slot_id, "reasons": [detail]})
                raise ApiError(409, "slot not available", status="REJECTED", reasons=[detail])
            self.db.execute(
                "INSERT OR REPLACE INTO service_holds(group_key, shipment_id, eta_min, created_min,"
                " not_before, finish_by, eta_id) VALUES (?,?,?,?,?,?,?)",
                (detail, sid, planning, now, eta.get("not_before"), eta.get("finish_by"), self.get_latest_eta_id(sid)))
            self.audit(now, actor, "HOLD_CREATED", {"group": detail, "shipment_id": sid, "slot_ids": option.slot_ids,
                                                    "expires": format_minutes_as_hhmm(now + HOLD_TTL_MIN), "replaced": replaced})
            self._activate_shipment(sid, now)
            EVENT_BUS.publish({"type": "board_updated", "shipment_id": sid, "group": detail})
            return 200, {"status": "HELD", "group": detail, "shipment_id": sid, "slot_ids": option.slot_ids,
                         "dock": option.dock, "start": format_minutes_as_hhmm(option.start), "unload_ends": format_minutes_as_hhmm(option.end),
                         "expires_at": format_minutes_as_hhmm(now + HOLD_TTL_MIN), "released_previous_holds": replaced,
                         "reply": f"I'm holding {option.dock} {format_minutes_as_hhmm(option.start)} for {HOLD_TTL_MIN} minutes. "
                                  "It is not confirmed until the warehouse accepts."}

    def _group(self, group: str) -> list[sqlite3.Row]:
        rows = self.db.execute("SELECT * FROM slot_holds WHERE group_key=? ORDER BY hold_id", (group,)).fetchall()
        if not rows:
            raise ApiError(404, f"unknown hold {group}")
        return rows

    def request_hold(self, group: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        now = parse_simulation_clock(body.get("now"))
        key = body.get("request_key")
        if not isinstance(key, str) or not key:
            raise ApiError(400, "request_key is required")
        with self.lock:
            self.expire_stale_holds(now)
            sid = self._group(group)[0]["shipment_id"]
            status, detail = self.engine.request_slot_hold_confirmation(sid, group, now=now, request_key=key)
            if status == "DUPLICATE":
                return 200, {"status": status, "group": group, "detail": detail}
            if status == "KEY_REUSED":
                raise ApiError(409, detail, status=status)
            self.audit(now, body.get("actor", "DRIVER"), f"HOLD_{status}",
                       {"group": group, "shipment_id": sid, "request_key": key, "detail": detail})
            if status == "STALE":
                raise ApiError(409, "hold is no longer valid", status=status, detail=detail,
                               next_step=f"GET /shipments/{sid}/options for fresh options")
            EVENT_BUS.publish({"type": "board_updated", "shipment_id": sid, "group": group})
            return 200, {"status": status, "group": group, "shipment_id": sid,
                         "reply": "Requested from the warehouse; not confirmed until they accept."}

    def confirm_hold(self, group: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        now = parse_simulation_clock(body.get("now"))
        ref = body.get("warehouse_ref")
        if not isinstance(ref, str) or not ref:
            raise ApiError(400, "warehouse_ref is required")
        actor = body.get("actor", "FACILITY")
        with self.lock:
            self.expire_stale_holds(now)
            rows = self._group(group)
            sid, first = rows[0]["shipment_id"], rows[0]["slot_id"]
            if all(r["state"] == "CONFIRMED" for r in rows):
                apt = self.db.execute("SELECT appointment_id FROM appointments WHERE shipment_id=? AND slot_id=?"
                                      " AND is_current=1", (sid, first)).fetchone()
                return 200, {"status": "ALREADY_CONFIRMED", "group": group,
                             "appointment_id": apt["appointment_id"] if apt else None}
            meta = self.db.execute("SELECT * FROM service_holds WHERE group_key=?", (group,)).fetchone()
            latest = self.db.execute(
                "SELECT planning_eta_min, not_before, finish_by FROM service_etas"
                " WHERE shipment_id=? AND eta_id>? ORDER BY eta_id DESC LIMIT 1",
                (sid, meta["eta_id"] if meta else 0)).fetchone()
            current_eta = self.get_latest_eta(sid)
            if latest:
                eta = latest["planning_eta_min"]
                not_before, finish_by = latest["not_before"], latest["finish_by"]
            elif meta:
                eta = meta["eta_min"]
                not_before, finish_by = meta["not_before"], meta["finish_by"]
            else:
                eta = current_eta["planning_eta"]
                not_before, finish_by = current_eta.get("not_before"), current_eta.get("finish_by")
            old = self.db.execute("SELECT appointment_id, slot_id FROM appointments WHERE shipment_id=? AND is_current=1",
                                  (sid,)).fetchone()
            ok, detail = self.engine.confirm_slot_hold(
                sid, group, eta, now=now, warehouse_ref=ref, not_before=not_before, finish_by=finish_by)
            driver_id = self.get_shipment(sid).get("driver_id")
            slot_desc = self._slot_label(first)
            if not ok:
                self.audit(now, actor, "CONFIRM_REJECTED", {"group": group, "shipment_id": sid, "reason": detail})
                self._log_chat(
                    driver_id, "bot", now,
                    f"Warehouse couldn't approve {slot_desc} for {sid} ({detail}). Reply with your ETA for fresh options.",
                    f"Warehouse ({actor})",
                )
                raise ApiError(409, "confirmation rejected after re-check", status="REJECTED", reasons=[detail])
            if old:
                self.engine.release_confirmed_holds(sid, old["slot_id"])
            self.audit(now, actor, "APPOINTMENT_CONFIRMED",
                       {"group": group, "shipment_id": sid, "appointment_id": detail, "warehouse_ref": ref,
                        "replaced_appointment_id": old["appointment_id"] if old else None})
            self._log_chat(
                driver_id, "bot", now,
                f"Approved! Your booking for {sid} is confirmed at {slot_desc} (Ref: {ref}).",
                f"Warehouse ({actor})",
            )
            EVENT_BUS.publish({"type": "board_updated", "shipment_id": sid, "group": group, "appointment_id": detail})
            return 200, {"status": "CONFIRMED", "group": group, "shipment_id": sid, "appointment_id": detail,
                         "replaced_appointment_id": old["appointment_id"] if old else None,
                         "reply": f"Confirmed, warehouse ref {ref}."}

    def release_hold(self, group: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        now = parse_simulation_clock(body.get("now"))
        actor = body.get("actor", "DRIVER")
        with self.lock:
            self.expire_stale_holds(now)
            rows = self._group(group)
            sid, first = rows[0]["shipment_id"], rows[0]["slot_id"]
            changed = self.engine.release_hold_group(group, now)
            if changed:
                self.audit(now, actor, "HOLD_RELEASED",
                           {"group": group, "shipment_id": sid, "rows": changed})
                driver_id = self.get_shipment(sid).get("driver_id")
                slot_desc = self._slot_label(first)
                if actor == "DRIVER":
                    msg = f"Hold released for {slot_desc} ({sid}). Tell me your new ETA whenever ready."
                else:
                    msg = f"Rejected by warehouse: hold for {slot_desc} ({sid}) was released. Reply with your ETA for other open bays."
                self._log_chat(driver_id, "bot", now, msg, f"Warehouse ({actor})")
                EVENT_BUS.publish({"type": "board_updated", "shipment_id": sid, "group": group})
                return 200, {"status": "RELEASED", "group": group}
            state = self._group(group)[0]["state"]
            if state == "CONFIRMED":
                raise ApiError(409, "hold is confirmed; release the appointment instead", status=state)
            return 200, {"status": "ALREADY_RELEASED", "group": group, "state": state}

    def release_appointment(self, apt_id: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        now = parse_simulation_clock(body.get("now"))
        reason = body.get("reason")
        if not isinstance(reason, str) or not reason:
            raise ApiError(400, "reason is required")
        with self.lock:
            self.expire_stale_holds(now)
            row = self.db.execute("SELECT * FROM appointments WHERE appointment_id=?", (apt_id,)).fetchone()
            if row is None:
                raise ApiError(404, f"unknown appointment {apt_id}")
            if not self.engine.cancel_appointment(apt_id, now=now, reason=reason):
                return 200, {"status": "ALREADY_RELEASED", "appointment_id": apt_id,
                             "appointment_status": row["appointment_status"]}
            freed = self.engine.release_confirmed_holds(row["shipment_id"], row["slot_id"])
            self.audit(now, body.get("actor", "COORDINATOR"), "APPOINTMENT_RELEASED",
                       {"appointment_id": apt_id, "shipment_id": row["shipment_id"], "slot_id": row["slot_id"],
                        "reason": reason, "holds_freed": freed})
            EVENT_BUS.publish({"type": "board_updated", "shipment_id": row["shipment_id"], "appointment_id": apt_id})
            return 200, {"status": "RELEASED", "appointment_id": apt_id, "slot_id": row["slot_id"]}

    def resolve_escalation(self, case_id: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        now = parse_simulation_clock(body.get("now"))
        action = str(body.get("action") or "advise").lower()
        actor = str(body.get("actor") or "Anita Joshi").strip() or "Anita Joshi"
        with self.lock:
            self.expire_stale_holds(now)
            row = self.db.execute("SELECT * FROM service_escalations WHERE case_id=?", (case_id,)).fetchone()
            if row is None:
                raise ApiError(404, f"unknown escalation {case_id}")
            rec = json.loads(row["record"])
            sid = rec.get("shipment_id") or ((rec.get("candidates") or [None])[0])
            driver_id = rec.get("driver_id") or (self.get_shipment(sid).get("driver_id") if sid else None)

            if action in {"approve_exception", "approve"}:
                if not sid:
                    raise ApiError(400, "escalation has no linked shipment for slot assignment")
                eta_str = ((rec.get("constraints") or {}).get("planning_eta"))
                eta_min = parse_clock_to_minutes(eta_str) if eta_str else self.get_latest_eta(sid)["planning_eta"]
                slot_id = body.get("slot_id")
                if not slot_id:
                    checks = self.engine.evaluate_slot_feasibility(sid, eta_min, now=now, allow_rule005=True)
                    pick = next((c for c in checks if c.feasible), None)
                    if pick is None:
                        raise ApiError(409, "no compatible slot available even with RULE005 override")
                    slot_id = pick.slot_ids[0]
                ref = str(body.get("warehouse_ref") or f"EXC-{case_id[-6:]}").strip() or f"EXC-{case_id[-6:]}"
                ok, detail = self.engine.assign_coordinator_override(sid, slot_id, eta_min, now=now, warehouse_ref=ref)
                if not ok:
                    raise ApiError(409, f"exception approval rejected: {detail}")
                slot_desc = self._slot_label(slot_id)
                rec["delivery_status"] = "RESOLVED"
                rec["resolution"] = {"action": "approve_exception", "slot_id": slot_id, "appointment_id": detail,
                                     "warehouse_ref": ref, "actor": actor, "resolved_at": format_minutes_as_hhmm(now)}
                self.db.execute("UPDATE service_escalations SET record=? WHERE case_id=?",
                                (json.dumps(rec), case_id))
                self.audit(now, actor, "ESCALATION_APPROVED",
                           {"case_id": case_id, "shipment_id": sid, "slot_id": slot_id, "appointment_id": detail,
                            "warehouse_ref": ref})
                self._log_chat(
                    driver_id, "bot", now,
                    f"Exception approved by {actor}! Your booking for {sid} is confirmed at {slot_desc} (Ref: {ref}).",
                    f"Coordinator ({actor})",
                )
                EVENT_BUS.publish({"type": "board_updated", "shipment_id": sid, "appointment_id": detail})
                return 200, {"status": "RESOLVED", "case_id": case_id, "appointment_id": detail,
                             "slot_id": slot_id, "warehouse_ref": ref}

            default_note = (
                "Escalation rejected by Shift Manager. Dispatch declined the request; hold in safe area."
                if action == "reject"
                else "Dispatch reviewed your case. Hold in safe area until confirmed."
            )
            note = str(body.get("note") or default_note).strip()
            rec["delivery_status"] = "RESOLVED"
            rec["resolution"] = {"action": action.upper(), "note": note, "actor": actor, "resolved_at": format_minutes_as_hhmm(now)}
            self.db.execute("UPDATE service_escalations SET record=? WHERE case_id=?", (json.dumps(rec), case_id))
            self.audit(now, actor, "ESCALATION_REJECTED" if action == "reject" else "ESCALATION_RESOLVED",
                       {"case_id": case_id, "shipment_id": sid, "note": note})
            self._log_chat(driver_id, "bot", now, f"Dispatch update ({actor}): {note}", f"Coordinator ({actor})")
            EVENT_BUS.publish({"type": "board_updated", "shipment_id": sid, "case_id": case_id})
            return 200, {"status": "RESOLVED", "action": action.upper(), "case_id": case_id, "note": note}

    def board(self, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        now = parse_simulation_clock(query.get("now"))
        with self.lock:
            self.expire_stale_holds(now)
            return 200, {"now": format_minutes_as_hhmm(now), "board": self.engine.get_slot_board(now)}

    def integrity(self) -> tuple[int, dict[str, Any]]:
        with self.lock:
            conflicts = self.engine.find_schedule_conflicts()
            blocking = {key: value for key, value in conflicts.items()
                        if key != "preexisting_appointment_overlaps"}
            conflict_count = sum(len(v) if isinstance(v, list) else (1 if v else 0) for v in blocking.values())
            emit_emf({"IntegrityConflicts": (conflict_count, "Count")})
            return 200, {"ok": not any(blocking.values()), "conflicts": conflicts}

    def audit_log(self, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        limit = int(query.get("limit", "200"))
        with self.lock:
            rows = [dict(r) for r in self.db.execute(
                "SELECT * FROM service_audit_log ORDER BY audit_id DESC LIMIT ?", (limit,))]
        for r in rows:
            r["payload"] = json.loads(r["payload"])
        return 200, {"entries": rows[::-1]}

    def health(self) -> tuple[int, dict[str, Any]]:
        return 200, {"status": "ok", "db": self.db_path, "live_agent": self.agent is not None}

    def deployment_status(self) -> tuple[int, dict[str, Any]]:
        health = self.health()[1]
        return 200, {
            "health": "HEALTHY" if health["status"] == "ok" else "UNHEALTHY",
            "runtime": "Kubernetes" if os.environ.get("KUBERNETES_SERVICE_HOST") else "Local",
            "pod_name": os.environ.get("POD_NAME"),
            "namespace": os.environ.get("POD_NAMESPACE"),
            "target_cluster": os.environ.get("EKS_CLUSTER_NAME"),
            "database_mode": "File-backed SQLite" if health["db"] != ":memory:" else "In-memory SQLite",
            "live_agent": health["live_agent"],
            "rollout_status": "NOT_OBSERVED",
            "cluster_api_status": "NOT_CONNECTED",
        }

    def get_facility_activity(self, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        now = parse_simulation_clock(query.get("now", "10:30"))
        fac = query.get("facility_id") or query.get("facility") or TRAINING_FACILITY_ID
        with self.lock:
            board = self.engine.get_slot_board(now, facility_id=fac)
            docks = []
            for dock in self.engine.list_docks(fac):
                slots = [slot for slot in self.engine.list_slots(fac) if slot["dock_id"] == dock["dock_id"]]
                events = self.engine.list_dock_events(dock["dock_id"])
                docks.append({
                    "dock": dock["dock_code"],
                    "type": dock["dock_type"],
                    "slots": [
                        (lambda st, sid, s_end: {
                            "slot_id": slot["slot_id"],
                            "start": parse_clock_to_minutes(slot["slot_start_ts"]),
                            "end": s_end,
                            "state": "FREE" if (s_end <= now and st in ("BOOKED", "WIP")) else st,
                            "shipment_id": None if (s_end <= now and st in ("BOOKED", "WIP")) else (sid or None),
                            "departed_shipment_id": sid if (s_end <= now and st in ("BOOKED", "WIP") and sid) else None,
                        })(
                            board[slot["slot_id"]][0].rstrip("!"),
                            board[slot["slot_id"]][1],
                            parse_clock_to_minutes(slot["slot_end_ts"]),
                        )
                        for slot in slots
                    ],
                    "events": [{
                        "type": event["event_type"],
                        "start": event["event_start_ts"][11:16],
                        "end": event["event_end_ts"][11:16] if event["event_end_ts"] else None,
                        "reason": event["reason"],
                    } for event in events],
                })

            shipments = []
            for row in self.db.execute(
                """SELECT s.shipment_id, s.order_reference, s.driver_id, s.current_status, s.priority_code,
                          s.destination_facility_id, s.required_dock_type, s.temperature_control_required,
                          s.expected_unload_min, a.appointment_id, a.appointment_status, a.lifecycle_stage, a.slot_id,
                          d.dock_code, sl.slot_start_ts, sl.slot_end_ts
                   FROM shipments s
                   LEFT JOIN appointments a ON a.shipment_id=s.shipment_id AND a.is_current=1
                     AND a.appointment_status IN ('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS')
                   LEFT JOIN appointment_slots sl ON sl.slot_id=a.slot_id
                   LEFT JOIN docks d ON d.dock_id=sl.dock_id
                   WHERE s.destination_facility_id=? AND s.current_status NOT IN ('PLANNED','COMPLETED','CANCELLED')
                   ORDER BY CASE s.priority_code WHEN 'CRITICAL' THEN 0 WHEN 'HIGH' THEN 1 ELSE 2 END,
                            s.shipment_id""", (fac,)
            ):
                shipment = dict(row)
                eta = self.get_latest_eta(shipment["shipment_id"])
                shipment["eta"] = format_minutes_as_hhmm(eta["planning_eta"])
                shipment["eta_confidence"] = eta["confidence"]
                shipment["slot_start"] = (
                    shipment["slot_start_ts"][11:16] if shipment["slot_start_ts"] else None)
                shipment["slot_end"] = (
                    shipment["slot_end_ts"][11:16] if shipment["slot_end_ts"] else None)
                shipment.pop("slot_start_ts", None)
                shipment.pop("slot_end_ts", None)
                shipments.append(shipment)

            holds = [dict(row) for row in self.db.execute(
                """SELECT h.group_key, h.shipment_id, h.state, h.created_min, h.expires_min,
                          s.driver_id, s.priority_code, GROUP_CONCAT(h.slot_id) AS slot_ids
                   FROM slot_holds h JOIN shipments s USING (shipment_id)
                   WHERE h.state IN ('HELD','REQUESTED') AND s.destination_facility_id=?
                   GROUP BY h.group_key ORDER BY h.created_min DESC""", (fac,))]
            hold_by_shp: dict[str, dict[str, Any]] = {}
            for hold in holds:
                hold["created_at"] = format_minutes_as_hhmm(hold.pop("created_min"))
                hold["expires_at"] = format_minutes_as_hhmm(hold.pop("expires_min")) if hold["expires_min"] is not None else None
                hold["slot_ids"] = (hold["slot_ids"] or "").split(",")
                slot_row = self.db.execute(
                    "SELECT d.dock_code, sl.slot_start_ts, sl.slot_end_ts"
                    " FROM appointment_slots sl JOIN docks d USING (dock_id) WHERE sl.slot_id=?",
                    (hold["slot_ids"][0],),
                ).fetchone() if hold["slot_ids"] else None
                if slot_row:
                    hold["dock_code"] = slot_row["dock_code"]
                    hold["slot_start"] = slot_row["slot_start_ts"][11:16]
                    hold["slot_end"] = slot_row["slot_end_ts"][11:16]
                hold_by_shp.setdefault(hold["shipment_id"], hold)
            for shipment in shipments:
                if not shipment.get("appointment_id") and shipment["shipment_id"] in hold_by_shp:
                    h = hold_by_shp[shipment["shipment_id"]]
                    shipment["hold_group"] = h["group_key"]
                    shipment["dock_code"] = h.get("dock_code")
                    shipment["slot_start"] = h.get("slot_start")
                    shipment["slot_end"] = h.get("slot_end")
                    shipment["lifecycle_stage"] = f"HOLD_{h['state']}"

            activities = []
            for row in self.db.execute(
                "SELECT audit_id, sim_ts, actor, action, payload FROM service_audit_log"
                " ORDER BY audit_id DESC LIMIT 20"):
                item = dict(row)
                item["time"] = item.pop("sim_ts")
                item["payload"] = json.loads(item["payload"])
                activities.append(item)
            for row in self.db.execute(
                """SELECT m.chat_message_id, m.message_ts, m.sender_type, m.sender_reference,
                          m.parsed_intent, m.message_text, t.shipment_id
                   FROM chat_messages m JOIN chat_threads t USING (thread_id)
                   WHERE m.is_duplicate=0 AND substr(m.message_ts, 12, 5)<=?
                   ORDER BY m.message_ts DESC LIMIT 20""", (format_minutes_as_hhmm(now),)):
                activities.append({
                    "audit_id": f"seed-{row['chat_message_id']}",
                    "time": row["message_ts"][11:16],
                    "actor": row["sender_reference"] or row["sender_type"],
                    "action": row["parsed_intent"] or row["sender_type"],
                    "source": "seed transcript",
                    "payload": {"shipment_id": row["shipment_id"], "summary": row["message_text"]},
                })
            activities.sort(key=lambda item: (item["time"], str(item["audit_id"])), reverse=True)

            counts = {
                "inbound": len(shipments),
                "in_transit": sum(item["current_status"] == "IN_TRANSIT" for item in shipments),
                "at_gate": sum(item["current_status"] in {"AT_GATE", "WAITING", "IN_DOCK"} for item in shipments),
                "booked": sum(item["appointment_status"] in {"CONFIRMED", "IN_PROGRESS"} for item in shipments),
                "pending": sum(item["appointment_status"] == "PENDING_CONFIRMATION" for item in shipments) + len(holds),
                "alerts": sum(item["priority_code"] == "CRITICAL" for item in shipments)
                    + sum(item["state"] == "BLOCKED" for dock in docks for item in dock["slots"])
                    + self.db.execute(
                        "SELECT COUNT(*) FROM service_escalations WHERE json_extract(record,'$.delivery_status')!='RESOLVED'"
                    ).fetchone()[0],
            }
            driver_chats: dict[str, list[dict[str, str]]] = {d: [] for d in ("DRV001", "DRV002", "DRV003", "DRV006")}
            for row in self.db.execute(
                """SELECT t.driver_id, m.sender_type, m.message_ts, m.message_text
                   FROM chat_messages m JOIN chat_threads t USING (thread_id)
                   WHERE t.driver_id IN ('DRV001', 'DRV002', 'DRV003', 'DRV006') AND m.is_duplicate=0
                   ORDER BY m.message_ts ASC"""
            ):
                driver_chats[row["driver_id"]].append({
                    "who": "driver" if row["sender_type"] == "DRIVER" else "bot",
                    "time": row["message_ts"][11:16],
                    "text": row["message_text"],
                    "meta": "Driver" if row["sender_type"] == "DRIVER" else "Assistant",
                })
            has_chat_log = self.db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='service_chat_log'"
            ).fetchone()
            if has_chat_log:
                for row in self.db.execute(
                    """SELECT driver_id, who, msg_time, text, meta FROM service_chat_log
                       WHERE driver_id IN ('DRV001', 'DRV002', 'DRV003', 'DRV006')
                       ORDER BY id ASC"""
                ):
                    driver_chats[row["driver_id"]].append({
                        "who": row["who"],
                        "time": row["msg_time"],
                        "text": re.sub(r"Check-in PIN:\s*\d{4}", "Check-in PIN: ****", row["text"]),
                        "meta": row["meta"],
                    })

            escalations = []
            for row in self.db.execute(
                "SELECT case_id, shipment_id, created_min, record FROM service_escalations ORDER BY rowid DESC LIMIT 30"
            ):
                rec = json.loads(row["record"])
                if rec.get("delivery_status") == "RESOLVED":
                    continue
                override_options = []
                sid = rec.get("shipment_id") or ((rec.get("candidates") or [None])[0])
                if sid:
                    rec["shipment_id"] = sid
                    if not rec.get("driver_id"):
                        shp_row = self.get_shipment(sid)
                        if shp_row:
                            rec["driver_id"] = shp_row.get("driver_id")
                    eta_str = (rec.get("constraints") or {}).get("planning_eta")
                    eta_min = max(now, parse_clock_to_minutes(eta_str) if eta_str else self.get_latest_eta(sid)["planning_eta"])
                    override_options = [
                        {"slot_id": c.slot_ids[0], "dock": c.dock, "start": format_minutes_as_hhmm(c.start), "unload_ends": format_minutes_as_hhmm(c.end)}
                        for c in self.engine.evaluate_slot_feasibility(sid, eta_min, now=now, allow_rule005=True) if c.feasible
                    ][:3]
                rec["override_options"] = override_options
                escalations.append(rec)

            threads = [
                {**dict(r), "closed": bool(r["closed"])}
                for r in self.db.execute(
                    "SELECT thread_key, sender AS driver_id, shipment_id, closed, closed_at"
                    " FROM service_threads ORDER BY rowid DESC"
                )
            ]

            return 200, {
                "now": format_minutes_as_hhmm(now),
                "facility": fac,
                "threads": threads,
                "mode": "LIVE",
                "counts": counts,
                "docks": docks,
                "shipments": shipments,
                "holds": holds,
                "escalations": escalations,
                "activity": activities,
                "driver_chats": driver_chats,
                "training_agents": TRAINING_ROLEPLAY_PROFILES,
            }

    def agent_events(self, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        """Stream recent agent decisions from the live event bus.
        Reads from EVENT_BUS (which has normal + timelapse + sandbox events)
        so the dashboard sees real-time agent decisions even when nothing
        is written to service_messages yet."""
        limit = int(query.get("limit", "100"))
        # Read from the live event bus backlog (most recent first)
        bus_events = EVENT_BUS.history(limit * 3)  # grab extra to filter
        events = []
        for ev in reversed(bus_events):  # newest first
            if ev.get("type") != "agent_decision":
                continue
            decision = ev.get("decision") or {}
            events.append({
                "time": ev.get("time", format_minutes_as_hhmm(0)),
                "received_min": ev.get("ts", 0),
                "sender": ev.get("sender", "SYSTEM"),
                "thread": ev.get("thread", ""),
                "external_id": ev.get("id", ""),
                "status": ev.get("status", ""),
                "shipment_id": ev.get("shipment_id"),
                "reply": ev.get("reply"),
                "question": decision.get("question"),
                "options": decision.get("selected_id") and [{"slot_id": decision.get("selected_id"), "dock": decision.get("dock_code")}] or [],
                "escalation": None,
                "duplicate": False,
                "agent": ev.get("agent", "triage"),
                "source": ev.get("source", "deterministic"),
                "decision": decision,
                "violations": ev.get("violations", []),
                "agent_error": ev.get("agent_error"),
            })
            if len(events) >= limit:
                break
        events.sort(key=lambda e: e.get("received_min", 0), reverse=True)
        return 200, {"events": events}

    # ----- live streaming --------------------------------------------------
    def stream_events(self, handler: BaseHTTPRequestHandler) -> None:
        """Server-Sent Events stream of every agent decision + sandbox tick."""
        q = EVENT_BUS.subscribe()
        q_lock = threading.Lock()
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.send_header("Cache-Control", "no-cache, no-transform")
        handler.send_header("Connection", "keep-alive")
        handler.send_header("X-Accel-Buffering", "no")
        handler.end_headers()

        def write(event: dict[str, Any]) -> None:
            data = json.dumps(event, default=str, separators=(",", ":"))
            handler.wfile.write(f"data: {data}\n\n".encode())
            handler.wfile.flush()

        try:
            backlog = EVENT_BUS.history(50)
            for e in backlog:
                write(e)
            while True:
                with q_lock:
                    event = q.popleft() if q else None
                if event is None:
                    time.sleep(0.25)
                    continue
                write(event)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            EVENT_BUS.unsubscribe(q)

    # ----- UAT dock mock/update & clean wipe --------------------------------
    def update_dock_state(self, dock_code: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        now = parse_simulation_clock(body.get("now") or "12:00")
        action = str(body.get("action") or "open").strip().lower()
        actor = str(body.get("actor") or "UAT-Tester").strip() or "UAT-Tester"
        code = dock_code.strip().upper()
        with self.lock:
            dock = self.db.execute(
                "SELECT * FROM docks WHERE facility_id=? AND dock_code=?",
                (TRAINING_FACILITY_ID, code),
            ).fetchone()
            if dock is None:
                raise ApiError(404, f"unknown dock {code}")
            dock_id = dock["dock_id"]

            if action == "open":
                self.db.execute("DELETE FROM dock_status_events WHERE dock_id=?", (dock_id,))
                self.db.execute(
                    "UPDATE appointment_slots SET slot_status='OPEN', block_reason=NULL WHERE dock_id=?",
                    (dock_id,),
                )
                self.db.execute("UPDATE docks SET dock_status='ACTIVE' WHERE dock_id=?", (dock_id,))
                if body.get("clear_bookings", True):
                    slot_ids = [r["slot_id"] for r in self.db.execute(
                        "SELECT slot_id FROM appointment_slots WHERE dock_id=?", (dock_id,))]
                    if slot_ids:
                        ph = ",".join("?" * len(slot_ids))
                        self.db.execute(
                            f"UPDATE appointments SET appointment_status='CANCELLED', is_current=0,"
                            f" cancelled_at=?, cancellation_reason='Cleared via UAT dock reset', updated_at=?"
                            f" WHERE slot_id IN ({ph}) AND is_current=1",
                            (format_minutes_as_iso(now), format_minutes_as_iso(now), *slot_ids),
                        )
                        self.db.execute(
                            f"UPDATE slot_holds SET state='RELEASED' WHERE slot_id IN ({ph})"
                            f" AND state IN ('HELD','REQUESTED','CONFIRMED')",
                            tuple(slot_ids),
                        )
                self.audit(now, actor, "DOCK_OPENED", {"dock": code})
                EVENT_BUS.publish({"type": "board_updated", "dock": code, "action": "open"})
                return 200, {"status": "OPEN", "dock": code}

            if action in {"outage", "maintenance", "overrun"}:
                start_m = parse_simulation_clock(body.get("start") or format_minutes_as_hhmm(now))
                end_m = parse_simulation_clock(body["end"]) if body.get("end") else min(start_m + 60, 23 * 60 + 59)
                if end_m <= start_m:
                    raise ApiError(400, "end time must be after start time")
                reason = str(body.get("reason") or f"UAT mock {action} on {code}").strip()
                ev_type = "MAINTENANCE" if action == "maintenance" else "BREAKDOWN"
                ev_id = f"UAT-EVT-{code}-{uuid.uuid4().hex[:6]}"
                self.db.execute(
                    "INSERT INTO dock_status_events(dock_event_id, dock_id, event_type, event_start_ts,"
                    " event_end_ts, reason, created_at) VALUES (?,?,?,?,?,?,?)",
                    (ev_id, dock_id, ev_type, format_minutes_as_iso(start_m), format_minutes_as_iso(end_m), reason, format_minutes_as_iso(now)),
                )
                self.audit(now, actor, f"DOCK_{action.upper()}",
                           {"dock": code, "event_id": ev_id, "start": format_minutes_as_hhmm(start_m), "end": format_minutes_as_hhmm(end_m), "reason": reason})
                EVENT_BUS.publish({"type": "board_updated", "dock": code, "action": action})
                return 200, {"status": ev_type, "dock": code, "event_id": ev_id,
                             "start": format_minutes_as_hhmm(start_m), "end": format_minutes_as_hhmm(end_m), "reason": reason}

            if action == "book":
                sid = str(body.get("shipment_id") or "SHP1017").strip().upper()
                self.get_shipment(sid)
                start_m = parse_simulation_clock(body.get("start") or format_minutes_as_hhmm(now))
                slot = self.db.execute(
                    "SELECT slot_id, slot_start_ts, slot_end_ts FROM appointment_slots"
                    " WHERE dock_id=? AND to_minutes(slot_end_ts) > ? ORDER BY slot_start_ts LIMIT 1",
                    (dock_id, start_m),
                ).fetchone()
                if slot is None:
                    raise ApiError(404, f"no slot found on {code} after {format_minutes_as_hhmm(start_m)}")
                ref = str(body.get("warehouse_ref") or f"MOCK-{code}").strip()
                apt_id = self.engine._replace_active_appointment(
                    sid, slot["slot_id"], now=now, warehouse_ref=ref,
                    source="MANUAL_OVERRIDE", cancel_reason="Replaced by UAT dock mock booking",
                )
                self._activate_shipment(sid, now)
                self.audit(now, actor, "DOCK_MOCK_BOOKED",
                           {"dock": code, "shipment_id": sid, "slot_id": slot["slot_id"], "appointment_id": apt_id})
                EVENT_BUS.publish({"type": "board_updated", "dock": code, "shipment_id": sid, "appointment_id": apt_id})
                return 200, {"status": "BOOKED", "dock": code, "shipment_id": sid,
                             "slot_id": slot["slot_id"], "appointment_id": apt_id, "warehouse_ref": ref}

            raise ApiError(400, f"unsupported dock action {action}")

    def wipe_uat(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Clear all operational bookings, holds, outages, chats, and escalations so every slot is open."""
        now = parse_simulation_clock(body.get("now") or "12:00")
        with self.lock:
            self.db.execute("PRAGMA foreign_keys = OFF")
            try:
                for tbl in (
                    "slot_holds", "appointments", "dock_status_events",
                    "service_messages", "service_threads", "service_etas",
                    "service_holds", "service_escalations", "service_audit_log",
                    "processed_messages", "chat_messages", "eta_updates",
                    "driver_exceptions", "facility_checkins", "operational_messages",
                ):
                    if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tbl,)).fetchone():
                        self.db.execute(f"DELETE FROM {tbl}")
                if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='service_chat_log'").fetchone():
                    self.db.execute("DELETE FROM service_chat_log")
                self.db.execute("UPDATE appointment_slots SET slot_status='OPEN', block_reason=NULL")
                self.db.execute("UPDATE docks SET dock_status='ACTIVE'")
                self.db.execute(
                    "UPDATE shipments SET current_status='PLANNED', latest_eta_ts=NULL, updated_at=?"
                    " WHERE current_status NOT IN ('COMPLETED','CANCELLED')",
                    (format_minutes_as_iso(now),),
                )
            finally:
                self.db.execute("PRAGMA foreign_keys = ON")
            self.db.commit()
            with EVENT_BUS.lock:
                EVENT_BUS.events.clear()
            EVENT_BUS.publish({"type": "board_updated", "wiped": True})
            return 200, {"status": "WIPED", "open_slots": self.db.execute(
                "SELECT COUNT(*) FROM appointment_slots WHERE facility_id=? AND slot_status='OPEN'",
                (TRAINING_FACILITY_ID,),
            ).fetchone()[0]}

    def _create_session(self, role: str, actor: str, driver_id: str | None = None,
                        facility_id: str | None = None) -> str:
        import secrets
        token = secrets.token_urlsafe(24)
        with self.lock:
            self.db.execute(
                "INSERT INTO service_sessions (token, role, actor, driver_id, facility_id, created_ts)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (token, role, actor, driver_id, facility_id, format_minutes_as_iso(parse_simulation_clock("10:30"))),
            )
            self.db.commit()
        return token

    def get_session(self, token: str | None) -> dict[str, Any] | None:
        if not token:
            return None
        with self.lock:
            row = self.db.execute(
                "SELECT token, role, actor, driver_id, facility_id FROM service_sessions WHERE token=?",
                (token,),
            ).fetchone()
            return dict(row) if row else None

    def driver_login(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        driver_id = str(body.get("driver_id") or "").strip().upper()
        if not driver_id:
            raise ApiError(400, "driver_id is required")
        with self.lock:
            row = self.db.execute(
                "SELECT driver_id, driver_name FROM drivers WHERE driver_id=?",
                (driver_id,),
            ).fetchone()
            if not row:
                raise ApiError(404, f"driver {driver_id} not found")
        token = self._create_session("DRIVER", row["driver_name"] or driver_id, driver_id=driver_id)
        return 200, {"token": token, "role": "DRIVER", "driver_id": driver_id, "name": row["driver_name"]}

    def manager_login(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        facility_id = str(body.get("facility_id") or TRAINING_FACILITY_ID).strip()
        actor = str(body.get("actor") or "Shift Manager").strip()
        with self.lock:
            row = self.db.execute(
                "SELECT facility_id, facility_name FROM facilities WHERE facility_id=?",
                (facility_id,),
            ).fetchone()
            if not row:
                raise ApiError(404, f"facility {facility_id} not found")
        token = self._create_session("MANAGER", actor, facility_id=facility_id)
        return 200, {"token": token, "role": "MANAGER", "actor": actor, "facility_id": facility_id}

    def driver_me(self, session: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        if not session or session.get("role") != "DRIVER":
            raise ApiError(403, "driver session required")
        driver_id = session["driver_id"]
        with self.lock:
            shp = self.db.execute(
                """SELECT shipment_id, order_reference, current_status, destination_facility_id,
                          priority_code, required_dock_type
                   FROM shipments WHERE driver_id=? AND current_status NOT IN ('CANCELLED')
                   ORDER BY updated_at DESC LIMIT 1""",
                (driver_id,),
            ).fetchone()
            apt = None
            if shp:
                apt_row = self.db.execute(
                    """SELECT a.appointment_id, a.appointment_status, a.lifecycle_stage, a.checkin_code,
                              d.dock_code, sl.slot_start_ts, sl.slot_end_ts
                       FROM appointments a
                       JOIN appointment_slots sl ON sl.slot_id=a.slot_id
                       JOIN docks d ON d.dock_id=sl.dock_id
                       WHERE a.shipment_id=? AND a.is_current=1
                       ORDER BY a.appointment_id DESC LIMIT 1""",
                    (shp["shipment_id"],),
                ).fetchone()
                if apt_row:
                    apt = dict(apt_row)
                    apt["slot_start"] = apt["slot_start_ts"][11:16]
                    apt["slot_end"] = apt["slot_end_ts"][11:16]
            chats = []
            if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='service_chat_log'").fetchone():
                for r in self.db.execute(
                    "SELECT who, msg_time, text, meta FROM service_chat_log WHERE driver_id=? ORDER BY id ASC",
                    (driver_id,),
                ):
                    chats.append({"who": r["who"], "time": r["msg_time"], "text": r["text"], "meta": r["meta"]})
        return 200, {
            "driver_id": driver_id,
            "name": session["actor"],
            "shipment": dict(shp) if shp else None,
            "appointment": apt,
            "active_trip": apt,
            "chats": chats,
        }

    def appointment_checkin(self, apt_id: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        now = parse_simulation_clock(body.get("now") or "10:30")
        code = str(body.get("code") or "").strip()
        with self.lock:
            ok, http_status, msg = self.engine.checkin_appointment(apt_id, code, now=now)
            if not ok:
                raise ApiError(http_status, msg)
            EVENT_BUS.publish({"type": "board_updated", "appointment_id": apt_id, "stage": "CHECKED_IN"})
            return 200, {"status": "CHECKED_IN", "stage": "CHECKED_IN", "appointment_id": apt_id, "message": msg}

    def appointment_start_loading(self, apt_id: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        now = parse_simulation_clock(body.get("now") or "10:30")
        with self.lock:
            ok, http_status, msg = self.engine.start_loading(apt_id, now=now)
            if not ok:
                raise ApiError(http_status, msg)
            EVENT_BUS.publish({"type": "board_updated", "appointment_id": apt_id, "stage": "LOADING"})
            return 200, {"status": "LOADING", "stage": "LOADING", "appointment_id": apt_id, "message": msg}

    def appointment_release_bay(self, apt_id: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        now = parse_simulation_clock(body.get("now") or "10:30")
        with self.lock:
            ok, http_status, msg = self.engine.release_bay(apt_id, now=now)
            if not ok:
                raise ApiError(http_status, msg)
            EVENT_BUS.publish({"type": "board_updated", "appointment_id": apt_id, "stage": "READY_CHECKOUT"})
            return 200, {"status": "READY_CHECKOUT", "stage": "READY_CHECKOUT", "appointment_id": apt_id, "message": msg}

    def appointment_checkout(self, apt_id: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        now = parse_simulation_clock(body.get("now") or "10:30")
        force = bool(body.get("force"))
        with self.lock:
            details = self.engine.get_appointment_details(apt_id)
            ok, http_status, msg = self.engine.checkout_appointment(apt_id, now=now, force=force)
            if not ok:
                raise ApiError(http_status, msg)
            if details:
                self.db.execute(
                    "UPDATE service_threads SET closed=1, closed_at=? WHERE shipment_id=?",
                    (format_minutes_as_iso(now), details["shipment_id"]),
                )
                self.db.commit()
            EVENT_BUS.publish({"type": "board_updated", "appointment_id": apt_id, "stage": "DEPARTED"})
            return 200, {"status": "DEPARTED", "stage": "DEPARTED", "appointment_id": apt_id,
                         "thread_closed": True, "message": msg}

    def appointment_no_show(self, apt_id: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        now = parse_simulation_clock(body.get("now") or "10:30")
        with self.lock:
            ok, http_status, msg = self.engine.mark_no_show(apt_id, now=now)
            if not ok:
                raise ApiError(http_status, msg)
            EVENT_BUS.publish({"type": "board_updated", "appointment_id": apt_id, "stage": "NO_SHOW"})
            return 200, {"status": "NO_SHOW", "stage": "NO_SHOW", "appointment_id": apt_id, "message": msg}

    def thread_close(self, thread_key: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        now = parse_simulation_clock(body.get("now") or "10:30")
        with self.lock:
            self.db.execute(
                "UPDATE service_threads SET closed=1, closed_at=? WHERE thread_key=?",
                (format_minutes_as_iso(now), thread_key),
            )
            self.db.commit()
        return 200, {"status": "CLOSED", "thread_key": thread_key}

    def thread_reopen(self, thread_key: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        with self.lock:
            self.db.execute(
                "UPDATE service_threads SET closed=0, closed_at=NULL WHERE thread_key=?",
                (thread_key,),
            )
            self.db.commit()
        return 200, {"status": "ACTIVE", "thread_key": thread_key}

    def proactive_ping(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Proactively ping IN_TRANSIT drivers within 60 min of ETA (no GPS)."""
        now = parse_simulation_clock(body.get("now") or "10:30")
        pinged = []
        with self.lock:
            rows = self.db.execute(
                "SELECT shipment_id, driver_id FROM shipments WHERE current_status='IN_TRANSIT'"
            ).fetchall()
            for r in rows:
                eta = self.get_latest_eta(r["shipment_id"])["planning_eta"]
                if 0 < eta - now <= 60:
                    msg = f"Proactive check-in ({format_minutes_as_hhmm(now)}): where are you now? Reply with your current location or updated ETA."
                    self._log_chat(r["driver_id"], "bot", now, msg, "Assistant")
                    pinged.append({"driver_id": r["driver_id"], "shipment_id": r["shipment_id"], "eta": format_minutes_as_hhmm(eta)})
            self.db.commit()
        return 200, {"pinged": pinged, "count": len(pinged)}

    def calendar(self, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        """3-month shipment & dock utilization calendar."""
        from datetime import date, timedelta
        fac = query.get("facility_id") or TRAINING_FACILITY_ID
        months = max(1, min(3, int(query.get("months") or 3)))
        start = date.today().replace(day=1)
        days_count = months * 30
        with self.lock:
            total_slots = self.db.execute(
                "SELECT COUNT(*) FROM appointment_slots WHERE facility_id=?", (fac,)
            ).fetchone()[0]
            booked_by_day = {
                r["d"]: r["c"]
                for r in self.db.execute(
                    "SELECT substr(slot_start_ts,1,10) AS d, COUNT(*) AS c"
                    " FROM appointment_slots WHERE facility_id=? AND slot_status='BOOKED' GROUP BY d",
                    (fac,),
                )
            }
            shp_by_day = {
                r["d"]: r["c"]
                for r in self.db.execute(
                    "SELECT substr(latest_eta_ts,1,10) AS d, COUNT(*) AS c"
                    " FROM shipments WHERE destination_facility_id=? AND latest_eta_ts IS NOT NULL GROUP BY d",
                    (fac,),
                )
            }
        days = []
        today_str = date.today().isoformat()
        with self.lock:
            active_shp = self.db.execute(
                "SELECT COUNT(*) FROM shipments WHERE destination_facility_id=? AND current_status NOT IN ('COMPLETED','CANCELLED')",
                (fac,),
            ).fetchone()[0]
            active_booked = self.db.execute(
                "SELECT COUNT(*) FROM appointment_slots WHERE facility_id=? AND slot_status='BOOKED'",
                (fac,),
            ).fetchone()[0] + self.db.execute(
                "SELECT COUNT(DISTINCT h.slot_id) FROM slot_holds h"
                " JOIN appointment_slots sl USING (slot_id)"
                " WHERE sl.facility_id=? AND h.state IN ('HELD','REQUESTED')",
                (fac,),
            ).fetchone()[0]
        for i in range(days_count):
            d = (start + timedelta(days=i)).isoformat()
            shipments = active_shp if d == today_str else shp_by_day.get(d, 0)
            booked = active_booked if d == today_str else booked_by_day.get(d, 0)
            days.append({"date": d, "shipments": shipments, "booked_slots": booked, "total_slots": total_slots})
        return 200, {"facility": fac, "months": months, "days": days}

    def list_facilities(self) -> tuple[int, dict[str, Any]]:
        with self.lock:
            rows = []
            for f in self.db.execute("SELECT facility_id, facility_name, city, state, timezone FROM facilities"):
                d = dict(f)
                d["docks"] = self.db.execute(
                    "SELECT COUNT(*) FROM docks WHERE facility_id=?", (f["facility_id"],)
                ).fetchone()[0]
                d["open_slots"] = self.db.execute(
                    "SELECT COUNT(*) FROM appointment_slots WHERE facility_id=? AND slot_status='OPEN'",
                    (f["facility_id"],),
                ).fetchone()[0]
                rows.append(d)
        return 200, {"facilities": rows}

    def onboard_facility(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        fid = str(body.get("facility_id") or "").strip().upper()
        name = str(body.get("facility_name") or "").strip()
        city = str(body.get("city") or "Jaipur").strip()
        state_name = str(body.get("state") or body.get("state_name") or "Rajasthan").strip()
        docks_spec = body.get("docks") or []
        contacts = body.get("contacts") or []
        if not fid or not name or not docks_spec or not contacts:
            raise ApiError(400, "facility_id, facility_name, docks, and contacts are required")
        with self.lock:
            if self.db.execute("SELECT 1 FROM facilities WHERE facility_id=?", (fid,)).fetchone():
                raise ApiError(409, f"facility {fid} already exists")
            open_time = str(body.get("open_time") or "06:00").strip()
            close_time = str(body.get("close_time") or "22:00").strip()
            self.db.execute(
                "INSERT INTO facilities (facility_id, facility_name, city, state, timezone, open_time, close_time)"
                " VALUES (?, ?, ?, ?, 'Asia/Kolkata', ?, ?)",
                (fid, name, city, state_name, open_time, close_time),
            )
            self.db.execute(
                "INSERT INTO facility_rules (facility_id, rule_type, rule_value, description)"
                " VALUES (?, 'HOLD_TTL_MIN', '15', 'Default hold TTL')",
                (fid,),
            )
            slots_created = 0
            for idx, dspec in enumerate(docks_spec, 1):
                dcode = str(dspec.get("dock_code") or f"D{idx}").strip().upper()
                dtype = str(dspec.get("dock_type") or "AMBIENT").strip().upper()
                dock_id = f"{fid}-{dcode}"
                max_w = int(dspec.get("max_vehicle_weight_kg") or 18000)
                self.db.execute(
                    "INSERT INTO docks (dock_id, facility_id, dock_code, dock_type, dock_status, max_vehicle_weight_kg)"
                    " VALUES (?, ?, ?, ?, 'ACTIVE', ?)",
                    (dock_id, fid, dcode, dtype, max_w),
                )
                start_h = int(open_time.split(":")[0])
                end_h = int(close_time.split(":")[0])
                for hour in range(start_h, end_h):
                    slot_id = f"SL-{fid}-{dcode}-{hour:02d}"
                    self.db.execute(
                        "INSERT INTO appointment_slots (slot_id, facility_id, dock_id, slot_start_ts, slot_end_ts, slot_status, created_at)"
                        " VALUES (?, ?, ?, ?, ?, 'OPEN', ?)",
                        (slot_id, fid, dock_id, f"2026-04-02T{hour:02d}:00:00", f"2026-04-02T{hour+1:02d}:00:00", format_minutes_as_iso(parse_simulation_clock("06:00"))),
                    )
                    slots_created += 1
            self.db.commit()
        return 201, {"status": "ONBOARDED", "facility_id": fid, "docks": len(docks_spec), "slots_created": slots_created}

    def training_agent(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        role = body.get("role")
        agent_id = body.get("agent_id")
        if agent_id is None:
            agent_id = (
                {"driver": "driver_01", "facility": "facility"}.get(role, role)
                if isinstance(role, str) else role
            )
        message = body.get("message")
        if not isinstance(agent_id, str) or agent_id not in TRAINING_ROLEPLAY_PROFILES:
            raise ApiError(400, "agent_id must identify one of the four drivers or the facility agent")
        profile = TRAINING_ROLEPLAY_PROFILES[agent_id]
        if role is not None and (
            not isinstance(role, str) or role not in {"driver", "facility"} or role != profile["role"]
        ):
            raise ApiError(400, "role must match the selected training agent")
        if not isinstance(message, str) or not message.strip():
            raise ApiError(400, "message is required")
        try:
            return 200, generate_training_reply(agent_id, message)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc


# ---------------------------------------------------------------------------
# HTTP layer
# ---------------------------------------------------------------------------
ROUTES = [
    ("POST", re.compile(r"/messages"), lambda s, m, b, q: s.handle_chat_message(b)),
    ("POST", re.compile(r"/training/agent"), lambda s, m, b, q: s.training_agent(b)),
    ("POST", re.compile(r"/holds"), lambda s, m, b, q: s.post_hold(b)),
    ("POST", re.compile(r"/holds/([^/]+)/request"), lambda s, m, b, q: s.request_hold(m[0], b)),
    ("POST", re.compile(r"/holds/([^/]+)/confirm"), lambda s, m, b, q: s.confirm_hold(m[0], b)),
    ("POST", re.compile(r"/holds/([^/]+)/release"), lambda s, m, b, q: s.release_hold(m[0], b)),
    ("POST", re.compile(r"/escalations/([^/]+)/resolve"), lambda s, m, b, q: s.resolve_escalation(m[0], b)),
    ("POST", re.compile(r"/appointments/([^/]+)/release"), lambda s, m, b, q: s.release_appointment(m[0], b)),
    ("GET", re.compile(r"/shipments/([^/]+)/options"), lambda s, m, b, q: s.get_options(m[0], q)),
    ("GET", re.compile(r"/board"), lambda s, m, b, q: s.board(q)),
    ("GET", re.compile(r"/health"), lambda s, m, b, q: s.health()),
    ("GET", re.compile(r"/deployment/status"), lambda s, m, b, q: s.deployment_status()),
    ("GET", re.compile(r"/integrity"), lambda s, m, b, q: s.integrity()),
    ("GET", re.compile(r"/activity"), lambda s, m, b, q: s.get_facility_activity(q)),
    ("GET", re.compile(r"/agent-events"), lambda s, m, b, q: s.agent_events(q)),
    ("GET", re.compile(r"/audit"), lambda s, m, b, q: s.audit_log(q)),
    ("POST", re.compile(r"/docks/([^/]+)/state"), lambda s, m, b, q: s.update_dock_state(m[0], b)),
    ("POST", re.compile(r"/uat/wipe"), lambda s, m, b, q: s.wipe_uat(b)),
    ("POST", re.compile(r"/driver/login"), lambda s, m, b, q: s.driver_login(b)),
    ("POST", re.compile(r"/manager/login"), lambda s, m, b, q: s.manager_login(b)),
    ("POST", re.compile(r"/appointments/([^/]+)/checkin"), lambda s, m, b, q: s.appointment_checkin(m[0], b)),
    ("POST", re.compile(r"/appointments/([^/]+)/start-loading"), lambda s, m, b, q: s.appointment_start_loading(m[0], b)),
    ("POST", re.compile(r"/appointments/([^/]+)/release-bay"), lambda s, m, b, q: s.appointment_release_bay(m[0], b)),
    ("POST", re.compile(r"/appointments/([^/]+)/checkout"), lambda s, m, b, q: s.appointment_checkout(m[0], b)),
    ("POST", re.compile(r"/appointments/([^/]+)/no-show"), lambda s, m, b, q: s.appointment_no_show(m[0], b)),
    ("POST", re.compile(r"/threads/([^/]+)/close"), lambda s, m, b, q: s.thread_close(m[0], b)),
    ("POST", re.compile(r"/threads/([^/]+)/reopen"), lambda s, m, b, q: s.thread_reopen(m[0], b)),
    ("GET", re.compile(r"/facilities"), lambda s, m, b, q: s.list_facilities()),
    ("GET", re.compile(r"/calendar"), lambda s, m, b, q: s.calendar(q)),
    ("POST", re.compile(r"/facilities/onboard"), lambda s, m, b, q: s.onboard_facility(b)),
    ("POST", re.compile(r"/proactive/ping"), lambda s, m, b, q: s.proactive_ping(b)),
    ("GET", re.compile(r"/stream"), lambda s, m, b, q: s.stream_events(s)),
]


def dispatch_api_request(
    service: YardOperationsService,
    method: str,
    raw_path: str,
    query: dict[str, str] | None = None,
    raw_body: bytes | dict[str, Any] = b"",
    auth_header: str = "",
    *,
    request_id: str | None = None,
) -> tuple[int, dict[str, Any]]:
    """Shared HTTP + AWS Lambda request dispatcher with Bearer RBAC and CloudWatch EMF logging."""
    t0 = time.perf_counter()
    path = raw_path.rstrip("/") or "/"
    if path.startswith("/api/"):
        path = path[4:]
    elif path == "/api":
        path = "/"
    q = dict(query or {})
    role: str | None = None
    facility_id: str | None = None
    try:
        token = auth_header[7:].strip() if auth_header.startswith("Bearer ") else None
        session = service.get_session(token)
        if session:
            role = session["role"]
            facility_id = session.get("facility_id")
        if path == "/driver/me":
            if method != "GET":
                raise ApiError(405, "method not allowed")
            status, payload = service.driver_me(session)
        else:
            if session:
                if role == "DRIVER" and (
                    path.startswith(("/activity", "/docks", "/escalations", "/uat", "/facilities", "/threads"))
                    or re.match(r"^/appointments/[^/]+/(start-loading|release-bay|no-show)$", path)
                ):
                    raise ApiError(403, "driver cannot access manager endpoint")
                if role == "MANAGER" and (
                    path == "/driver/me"
                    or re.match(r"^/appointments/[^/]+/checkin$", path)
                ):
                    raise ApiError(403, "manager cannot access driver endpoint")
                if role == "MANAGER" and path == "/activity" and "facility_id" not in q and "facility" not in q and facility_id:
                    q["facility_id"] = facility_id
            body: dict[str, Any] = {}
            if method == "POST":
                if isinstance(raw_body, dict):
                    body = raw_body
                else:
                    body = json.loads(raw_body or b"{}")
                    if not isinstance(body, dict):
                        raise ApiError(400, "body must be a JSON object")
            for verb, pattern, handler in ROUTES:
                match = pattern.fullmatch(path)
                if verb == method and match:
                    status, payload = handler(service, [unquote(g) for g in match.groups()], body, q)
                    break
            else:
                raise ApiError(404, f"no route {method} {raw_path}")
    except ApiError as exc:
        status, payload = exc.http_status, exc.body
    except json.JSONDecodeError:
        status, payload = 400, {"error": "invalid JSON"}
    except DB_OPERATIONAL_ERRORS as exc:
        status, payload = 503, {"error": str(exc)}
    except ValueError as exc:
        status, payload = 400, {"error": str(exc)}
    except Exception as exc:  # never drop the connection without a JSON answer
        status, payload = 500, {"error": f"{type(exc).__name__}: {exc}"}
    finally:
        with service.lock:
            if service.db.in_transaction:
                service.db.execute("ROLLBACK")
    log_http_access(
        method,
        path,
        status,
        (time.perf_counter() - t0) * 1000.0,
        role=role,
        facility_id=facility_id,
        request_id=request_id,
    )
    return status, payload


def make_handler(service: YardOperationsService) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "SetuHaulService/1.0"

        def _serve_html(self, filename: str) -> None:
            page = (PROJECT_ROOT / "legacy" / "html" / filename).read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(page)

        def _serve_dashboard(self) -> None:
            self._serve_html("dashboard.html")

        def _serve_deployment_dashboard(self) -> None:
            self._serve_html("deployment_dashboard.html")

        def _dispatch(self, method: str) -> None:
            url = urlparse(self.path)
            query = {k: v[-1] for k, v in parse_qs(url.query).items()}
            raw_body = b""
            if method == "POST":
                raw_body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            status, payload = dispatch_api_request(
                service,
                method,
                url.path,
                query,
                raw_body,
                self.headers.get("Authorization") or "",
            )
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            dist_dir = PROJECT_ROOT / "setu-ui" / "dist" / "setu-ui" / "browser"
            if dist_dir.exists():
                rel = path.lstrip("/")
                asset = dist_dir / rel if rel else dist_dir / "index.html"
                if asset.is_file():
                    ctype = "text/html"
                    if asset.suffix == ".js":
                        ctype = "application/javascript"
                    elif asset.suffix == ".css":
                        ctype = "text/css"
                    elif asset.suffix == ".ico":
                        ctype = "image/x-icon"
                    data = asset.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if path in {"/", "/dashboard", "/uat", "/onboard", "/driver"}:
                    data = (dist_dir / "index.html").read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
            if path in {"/", "/dashboard"}:
                try:
                    self._serve_dashboard()
                except OSError:
                    self.send_error(500, "dashboard asset unavailable")
                return
            if path == "/deployment":
                try:
                    self._serve_html("deployment_dashboard.html")
                except OSError:
                    self.send_error(500, "deployment dashboard asset unavailable")
                return
            if path == "/uat":
                try:
                    self._serve_html("uat.html")
                except OSError:
                    self.send_error(500, "uat asset unavailable")
                return
            if path == "/stream":
                try:
                    service.stream_events(self)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return
            self._dispatch("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch("POST")

        def log_message(self, fmt: str, *args: Any) -> None:
            pass

    return Handler


def make_server(service: YardOperationsService, host: str = "127.0.0.1", port: int = 8080) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), make_handler(service))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--db", default=":memory:", help="SQLite file (seeded if new); default in-memory seed")
    parser.add_argument("--live", action="store_true", help="use the NVIDIA triage agent when NVIDIA_API_KEY is set")
    args = parser.parse_args()
    load_runtime_secrets()
    agent = None
    if args.live:
        load_nvidia_api_env()
        if os.environ.get("USE_DECISION1", "").lower() == "true" or (
            os.environ.get("GEMINI_API_KEY") and not os.environ.get("NVIDIA_API_KEY")
        ):
            agent = classify_with_gemini_decision1
        elif os.environ.get("NVIDIA_API_KEY"):
            agent = classify_with_nvidia_agent
        else:
            print("--live ignored: neither GEMINI_API_KEY nor NVIDIA_API_KEY is set; using deterministic triage")
    db_target = resolve_database_target(args.db)
    server = make_server(YardOperationsService(db_target, agent=agent), args.host, args.port)
    safe_target = "postgresql://***" if is_postgres_dsn(db_target) else db_target
    print(f"SetuHaul service on http://{args.host}:{server.server_port} (db={safe_target}, live={agent is not None})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        flush_langfuse()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
