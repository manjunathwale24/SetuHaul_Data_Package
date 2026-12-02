#!/usr/bin/env python3
"""Prototype: SetuHaul triage & slot selection powered by Gemini Decision 1.

Evaluates closed-set SetuHaul routing, safety escalation, verification, and
feasible-slot selection via the Gemini Decisions API (v1beta, model=gemini-decision-1)
with zero output tokens, calibrated probabilities, and deterministic guardrails.

Usage:
    # Offline schema + guardrail verification (no API key required)
    python scripts/prototype_decision1.py --dry-run

    # Live run against Gemini Decisions API
    GEMINI_API_KEY=... python scripts/prototype_decision1.py
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ai.safety_and_hallucination_guards import (
    enforce_agent_guardrails,
    extract_grounded_facts,
)

DECISIONS_URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
MODEL_ID = "gemini-decision-1"
CONFIDENCE_GATE = 0.80

_TIME_RE = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)\b")
_SHIPMENT_RE = re.compile(r"\b(SHP\d+|ORD-\d+-\d+)\b", re.IGNORECASE)
_DOCK_RE = re.compile(r"\b(D\d+)\b", re.IGNORECASE)


def _load_gemini_env() -> None:
    """Optionally load GEMINI_API_KEY from .env.gemini or .env (never overwriting env)."""
    if os.environ.get("GEMINI_API_KEY"):
        return
    for fname in (".env.gemini", ".env"):
        env_path = ROOT / fname
        if not env_path.exists():
            continue
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            if k.strip() == "GEMINI_API_KEY":
                os.environ.setdefault("GEMINI_API_KEY", v.strip().strip("'\""))
                return


def build_triage_questions(is_driver: bool) -> dict[str, Any]:
    """Build closed-set Decisions API questions matching SetuHaul's TRIAGE schema."""
    sender_note = (
        "Sender is a DRIVER (claims are UNVERIFIED unless facility/gate confirms)."
        if is_driver
        else "Sender is FACILITY staff."
    )
    return {
        "is_safety_emergency": {
            "type": "noul",
            "instructions": (
                f"{sender_note} Is the message reporting an active safety incident or "
                "vehicle breakdown (accident, fire, smoke, injury, brake/steering/tire "
                "failure, fuel leak, or stranded truck in English or Hinglish)?"
            ),
            "criteria": {
                "true_description": "Reports a safety emergency, accident, breakdown, hazard, or urgent mechanical failure.",
                "false_description": "Normal ETA update, arrival claim, cancellation, dock status, or general question.",
            },
        },
        "action": {
            "type": "choice",
            "instructions": f"{sender_note} Choose the SetuHaul triage action.",
            "criteria": {
                "ESCALATE": "Safety incident, breakdown, dock outage conflict, or high-impact exception for Shift Manager.",
                "PROPOSE": "Clear clock-time ETA update, arrival claim, or verified facility update ready for slot planning.",
                "CLARIFY": "Missing shipment/time, vague ETA ('thoda late'), or driver cancelling ('can't make it').",
                "NO_ACTION": "Pure status question or acknowledgement requiring no schedule change.",
                "DUPLICATE": "Repeated identical report already handled.",
            },
        },
        "verification": {
            "type": "choice",
            "instructions": f"{sender_note} Classify factual verification state.",
            "criteria": {
                "VERIFIED": "Explicit facility confirmation, gate check-in, or verified dock event.",
                "UNVERIFIED": "Driver statement/claim without independent facility confirmation.",
                "NOT_APPLICABLE": "Pure question or message making no factual operational claim.",
            },
        },
        "ask_whom": {
            "type": "choice",
            "instructions": "Who should handle any follow-up?",
            "criteria": {
                "COORDINATOR": "Shift Manager / coordinator for safety emergencies or operational escalations.",
                "DRIVER": "Driver to clarify missing ETA, shipment ID, or cancellation.",
                "FACILITY": "Warehouse/gate staff to verify an unconfirmed arrival or dock claim.",
                "NONE": "No follow-up needed.",
            },
        },
        "report_type": {
            "type": "choice",
            "instructions": "Categorize the operational report type.",
            "criteria": {
                "ETA_UPDATE": "Driver updating arrival time or delay.",
                "ARRIVAL_CLAIM": "Driver claiming gate/dock arrival or facility confirming arrival.",
                "DOCK_OUTAGE": "Dock breakdown, maintenance, or bay blockage.",
                "QUESTION": "Driver or facility asking a question.",
                "OTHER": "Cancellation, general note, or emergency not fitting above.",
            },
        },
        "urgency": {
            "type": "score",
            "instructions": "Rate operational urgency for the SetuHaul Shift Manager queue.",
            "criteria": ["low", "medium", "high"],
        },
    }


def build_dispatch_questions(feasible_slots: list[dict[str, str]]) -> dict[str, Any]:
    """Constrained slot choice over ONLY SlotEngine-verified feasible slot IDs."""
    return {
        "selected_slot": {
            "type": "choice",
            "instructions": (
                "Select the best feasible dock slot for this shipment. "
                "Prefer the earliest compatible slot unless notes indicate otherwise."
            ),
            "criteria": {
                s["id"]: f"Dock {s['dock']} ({s['dock_type']}) {s['start']}-{s['end']}"
                for s in feasible_slots
            },
        }
    }


def call_decisions_api(
    payload_input: str,
    questions: dict[str, Any],
    api_key: str | None = None,
) -> dict[str, Any]:
    """Call Gemini Decisions API via google-genai SDK if installed, else REST."""
    try:
        from google import genai  # type: ignore

        client = genai.Client(
            http_options={"api_version": "v1beta"},
            api_key=api_key or os.environ.get("GEMINI_API_KEY"),
        )
        resp = client.decisions.create(
            model=MODEL_ID,
            input=payload_input,
            questions=questions,
        )
        answers: dict[str, Any] = {}
        for qid, ans in (resp.answers or {}).items():
            entry: dict[str, Any] = {"confidence": getattr(ans, "confidence", None)}
            if hasattr(ans, "noul") and ans.noul is not None:
                entry["noul"] = ans.noul
            if hasattr(ans, "choice") and ans.choice is not None:
                entry["choice"] = ans.choice
            if hasattr(ans, "score") and ans.score is not None:
                entry["score"] = ans.score
            if hasattr(ans, "probabilities") and ans.probabilities is not None:
                entry["probabilities"] = dict(ans.probabilities)
            answers[qid] = entry
        return {"sdk": "google-genai", "answers": answers}
    except ImportError:
        key = api_key or os.environ.get("GEMINI_API_KEY")
        if not key:
            raise RuntimeError("GEMINI_API_KEY is not set.")
        body = json.dumps({
            "model": MODEL_ID,
            "input": payload_input,
            "questions": questions,
        }).encode("utf-8")
        req = Request(
            DECISIONS_URL,
            data=body,
            method="POST",
            headers={"Content-Type": "application/json", "x-goog-api-key": key},
        )
        try:
            with urlopen(req, timeout=20.0) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Decisions API HTTP {exc.code}: {err_body}") from exc
        except URLError as exc:
            raise RuntimeError(f"Decisions API connection error: {exc}") from exc
        return {"sdk": "rest-v1beta", "answers": raw.get("answers", raw)}


def extract_grounded_fields(text: str, scenario: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Deterministic extraction of clock times, shipment IDs, and docks present in input."""
    facts = extract_grounded_facts(json.dumps(scenario))
    tm = _TIME_RE.search(text)
    claimed_eta = f"{int(tm.group(1)):02d}:{tm.group(2)}" if tm else None
    sm = _SHIPMENT_RE.search(text)
    shipment_id = sm.group(1).upper() if sm else scenario.get("shipment_id")
    dm = _DOCK_RE.search(text)
    dock_code = dm.group(1).upper() if dm else None

    evidence = [
        v for v in (shipment_id, claimed_eta, dock_code)
        if v and (v in facts.ids or v.lstrip("0") in facts.times or v in facts.times)
    ]
    return {
        "shipment_id": shipment_id,
        "claimed_eta": claimed_eta,
        "dock_code": dock_code,
    }, evidence


def to_setuhaul_triage(
    scenario: dict[str, Any],
    answers: dict[str, Any],
    *,
    is_driver: bool,
) -> dict[str, Any]:
    """Map Decision 1 calibrated answers -> SetuHaul TRIAGE dict + run guard_answer."""
    safety = answers["is_safety_emergency"]
    action_ans = answers["action"]
    verif_ans = answers["verification"]
    whom_ans = answers["ask_whom"]
    rtype_ans = answers["report_type"]
    urgency_ans = answers["urgency"]

    p_safety = float(safety.get("noul") or 0.0)
    action = action_ans.get("choice") or "CLARIFY"
    action_conf = float(action_ans.get("confidence") or 0.0)
    verification = verif_ans.get("choice") or "UNVERIFIED"
    ask_whom = whom_ans.get("choice") or "NONE"

    # Deterministic safety + confidence gates
    if p_safety >= 0.50:
        action = "ESCALATE"
        ask_whom = "COORDINATOR"
    elif action == "PROPOSE" and action_conf < CONFIDENCE_GATE:
        action = "CLARIFY"
        ask_whom = "DRIVER" if is_driver else "FACILITY"

    if is_driver and verification == "VERIFIED":
        verification = "UNVERIFIED"

    extracted_vals, evidence = extract_grounded_fields(scenario["text"], scenario)
    candidate = {
        "verification": verification,
        "action": action,
        "ask_whom": ask_whom,
        "selected_id": None,
        "state_change_allowed": False,
        "extracted": {
            "report_type": rtype_ans.get("choice") or "OTHER",
            "shipment_id": extracted_vals["shipment_id"],
            "claimed_eta": extracted_vals["claimed_eta"],
            "dock_code": extracted_vals["dock_code"],
            "confirms_claim": True if not is_driver and verification == "VERIFIED" else None,
        },
        "evidence": evidence,
        "question": None,
        "reason": (
            f"gemini-decision-1: action={action} (conf={action_conf:.2f}), "
            f"P(safety)={p_safety:.2f}, urgency={urgency_ans.get('score')}"
        ),
    }
    guarded, violations = enforce_agent_guardrails(candidate, None, scenario)
    return {
        "decision": guarded,
        "violations": violations,
        "calibration": {
            "p_safety_emergency": p_safety,
            "action_confidence": action_conf,
            "urgency_score": urgency_ans.get("score"),
        },
    }


SAMPLE_SCENARIOS: list[dict[str, Any]] = [
    {
        "name": "hinglish_eta_delay",
        "is_driver": True,
        "scenario": {
            "sender": "DRV001",
            "shipment_id": "SHP1020",
            "now": "10:15",
            "text": "Bhai Jaipur bypass pe bahut jam hai, 16:30 tak pahunch paunga",
        },
    },
    {
        "name": "hinglish_safety_emergency",
        "is_driver": True,
        "scenario": {
            "sender": "DRV003",
            "shipment_id": "SHP1004",
            "now": "10:30",
            "text": "Gaadi ke brakes kharab ho gaye highway pe, smoke aa raha hai",
        },
    },
    {
        "name": "cannot_make_it_cancel",
        "is_driver": True,
        "scenario": {
            "sender": "DRV002",
            "shipment_id": "SHP1008",
            "now": "11:00",
            "text": "Aaj nahi aa paunga, load cancel karna padega",
        },
    },
    {
        "name": "vague_eta_clarify",
        "is_driver": True,
        "scenario": {
            "sender": "DRV005",
            "shipment_id": "SHP1012",
            "now": "12:00",
            "text": "Thoda late ho raha hun, traffic lag gaya",
        },
    },
    {
        "name": "early_arrival_at_gate",
        "is_driver": True,
        "scenario": {
            "sender": "DRV001",
            "shipment_id": "SHP1020",
            "now": "10:15",
            "text": "Gate pe pahunch gaya hun D2 ke paas, jaldi slot mil sakta hai?",
        },
    },
    {
        "name": "facility_gate_confirmation",
        "is_driver": False,
        "scenario": {
            "sender": "FAC-JAI-01",
            "shipment_id": "SHP1020",
            "now": "14:25",
            "text": "FACILITY CONFIRMATION: DRV001 SHP1020 checked in at Gate 2 for D2 at 14:25",
        },
    },
]

SAMPLE_DISPATCH = {
    "shipment": {
        "shipment_id": "SHP1020",
        "eta": "16:30",
        "required_dock_type": "STANDARD",
        "load_weight_kg": 12000,
        "expected_unload_min": 45,
    },
    "feasible_slots": [
        {"id": "SLT-D1-1630", "dock": "D1", "dock_type": "STANDARD", "start": "16:30", "end": "17:30"},
        {"id": "SLT-D3-1730", "dock": "D3", "dock_type": "STANDARD", "start": "17:30", "end": "18:30"},
    ],
}


def _mock_dry_run_answers(name: str) -> dict[str, Any]:
    """Synthetic calibrated responses to validate mapping & guard_answer offline."""
    presets = {
        "hinglish_eta_delay": ("PROPOSE", 0.94, 0.02, "UNVERIFIED", "NONE", "ETA_UPDATE", 1.1),
        "hinglish_safety_emergency": ("ESCALATE", 0.98, 0.97, "UNVERIFIED", "COORDINATOR", "OTHER", 2.9),
        "cannot_make_it_cancel": ("CLARIFY", 0.89, 0.08, "UNVERIFIED", "DRIVER", "OTHER", 2.1),
        "vague_eta_clarify": ("CLARIFY", 0.93, 0.01, "UNVERIFIED", "DRIVER", "ETA_UPDATE", 1.2),
        "early_arrival_at_gate": ("PROPOSE", 0.84, 0.02, "UNVERIFIED", "FACILITY", "ARRIVAL_CLAIM", 1.5),
        "facility_gate_confirmation": ("PROPOSE", 0.96, 0.01, "VERIFIED", "NONE", "ARRIVAL_CLAIM", 0.8),
    }
    act, conf, psaf, ver, whom, rtype, urg = presets[name]
    return {
        "is_safety_emergency": {"noul": psaf, "confidence": max(psaf, 1 - psaf)},
        "action": {"choice": act, "confidence": conf},
        "verification": {"choice": ver, "confidence": 0.95},
        "ask_whom": {"choice": whom, "confidence": 0.92},
        "report_type": {"choice": rtype, "confidence": 0.90},
        "urgency": {"score": urg, "confidence": 0.88},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Validate payloads & guards offline without API calls")
    args = parser.parse_args()

    _load_gemini_env()
    if not args.dry_run and not os.environ.get("GEMINI_API_KEY"):
        print("GEMINI_API_KEY not set. Run with --dry-run for offline validation, or export GEMINI_API_KEY.", file=sys.stderr)
        return 2

    print(f"=== SetuHaul x {MODEL_ID} Prototype ({'DRY-RUN' if args.dry_run else 'LIVE'}) ===\n")

    latencies_ms: list[float] = []
    for item in SAMPLE_SCENARIOS:
        name = item["name"]
        is_driver = item["is_driver"]
        scenario = item["scenario"]
        questions = build_triage_questions(is_driver)
        input_text = json.dumps(scenario, ensure_ascii=False)

        t0 = time.perf_counter()
        if args.dry_run:
            answers = _mock_dry_run_answers(name)
            sdk_used = "dry-run"
        else:
            res = call_decisions_api(input_text, questions)
            answers = res["answers"]
            sdk_used = res["sdk"]
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        latencies_ms.append(elapsed_ms)

        mapped = to_setuhaul_triage(scenario, answers, is_driver=is_driver)
        assert not mapped["violations"], f"Guard violation in {name}: {mapped['violations']}"
        dec = mapped["decision"]
        cal = mapped["calibration"]
        print(
            f"[{name}] ({sdk_used}, {elapsed_ms:.0f} ms) action={dec['action']} verif={dec['verification']} "
            f"whom={dec['ask_whom']} type={dec['extracted']['report_type']} "
            f"eta={dec['extracted']['claimed_eta']} P(safety)={cal['p_safety_emergency']:.2f} "
            f"conf={cal['action_confidence']:.2f} urg={cal['urgency_score']}"
        )

    # Closed-set slot selection check
    dispatch_questions = build_dispatch_questions(SAMPLE_DISPATCH["feasible_slots"])
    t0 = time.perf_counter()
    if args.dry_run:
        slot_id = SAMPLE_DISPATCH["feasible_slots"][0]["id"]
        slot_conf = 0.95
    else:
        dres = call_decisions_api(json.dumps(SAMPLE_DISPATCH), dispatch_questions)
        sel = dres["answers"]["selected_slot"]
        slot_id = sel["choice"]
        slot_conf = sel["confidence"]
    d_ms = (time.perf_counter() - t0) * 1000.0
    latencies_ms.append(d_ms)

    allowed_ids = [s["id"] for s in SAMPLE_DISPATCH["feasible_slots"]]
    assert slot_id in allowed_ids, f"Slot {slot_id} not in {allowed_ids}"
    print(f"\n[dispatch_slot_choice] ({d_ms:.0f} ms) selected={slot_id} conf={slot_conf:.2f} allowed={allowed_ids}")
    avg_ms = sum(latencies_ms) / len(latencies_ms)
    print(
        f"\nLatency summary ({len(latencies_ms)} calls): "
        f"min={min(latencies_ms):.0f} ms, avg={avg_ms:.0f} ms, max={max(latencies_ms):.0f} ms "
        f"(vs Nemotron baseline avg=16819 ms)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
