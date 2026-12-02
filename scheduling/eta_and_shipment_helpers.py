"""ETA confidence derivation, clock normalization, and shipment card builders."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from scheduling.dock_slot_engine import format_minutes_as_hhmm

if TYPE_CHECKING:
    from scheduling.dock_slot_engine import DockSlotEngine

HANDOFF_FIELDS = (
    "case_id",
    "shipment_id",
    "driver_id",
    "facility_id",
    "reason",
    "constraints",
    "options_checked",
    "blocking_rules",
    "recommended_actions",
    "deadline",
    "owner",
    "channel",
    "delivery_status",
)


def normalize_clock_minutes(
    hours: int,
    minutes: int,
    ampm: str | None = None,
    *,
    force_pm: bool = False,
) -> int | None:
    """Convert parsed (hour, minute, am/pm) into minutes since midnight using warehouse heuristics."""
    if not (0 <= hours <= 23 and 0 <= minutes <= 59):
        return None
    if ampm:
        if not (1 <= hours <= 12):
            return None
        tag = ampm.lower()
        if tag == "pm" and hours < 12:
            hours += 12
        elif tag == "am" and hours == 12:
            hours = 0
    elif force_pm and hours < 12:
        hours += 12
    elif hours < 7:
        hours += 12
    return hours * 60 + minutes


def revise_eta_from_message(
    text: str,
    sent_at: int,
    history: list[tuple[int, str]],
) -> dict[str, Any]:
    """Derive planning ETA and confidence (HIGH / MEDIUM / LOW / NONE) from free-text driver updates."""
    del sent_at  # kept in signature for caller symmetry
    rng = re.search(r"between\s+\d{1,2}[:.]\d{2}\s+and\s+\d{1,2}[:.]\d{2}", text, re.I)
    relative = re.search(r"late by\s+(one|an|\d+)\s*(hour|hr|minutes?|min)", text, re.I)
    hedged = bool(re.search(r"\b(around|about|approx|maybe+\w*|roughly|lagbhag)\b|\b\d{1,2}\s*ish\b", text, re.I))

    valid_clocks: list[int] = []
    if not rng:
        for h_s, m_s, ampm in re.findall(
            r"\b(\d{1,2})[:.](\d{2})(?:\s*(am|pm))?\b(?!\s*(?:tons?|kgs?|mt|kms?|rs|inr|rupees?|%|liters?|litres?)\b)",
            text,
            re.I,
        ):
            eta_m = normalize_clock_minutes(int(h_s), int(m_s), ampm)
            if eta_m is not None:
                valid_clocks.append(eta_m)

        if not valid_clocks:
            for h_s, m_s in re.findall(
                r"\b(?:eta+|at|by|reach(?:ing)?|around)\s*(\d{2})(\d{2})(?:\s*hrs?)?\b", text, re.I
            ):
                eta_m = normalize_clock_minutes(int(h_s), int(m_s))
                if eta_m is not None:
                    valid_clocks.append(eta_m)
        if not valid_clocks:
            evening_hint = bool(re.search(r"\b(?:sham|shaam|evening|night|raat)\b", text, re.I))
            for h_s, tag in re.findall(r"\b(\d{1,2})\s*(am|pm|baje|ish)\b", text, re.I):
                t_low = tag.lower()
                ampm = t_low if t_low in ("am", "pm") else None
                eta_m = normalize_clock_minutes(int(h_s), 0, ampm, force_pm=(evening_hint and t_low == "baje"))
                if eta_m is not None:
                    valid_clocks.append(eta_m)

    if valid_clocks and not rng:
        eta = valid_clocks[-1]
        if hedged:
            return {
                "eta": eta,
                "confidence": "MEDIUM",
                "planning_eta": eta + 15,
                "rule": f"hedged clock time ('around {format_minutes_as_hhmm(eta)}') -> MEDIUM, +15 min buffer",
            }
        if history and abs(eta - history[-1][0]) > 30:
            return {
                "eta": eta,
                "confidence": "MEDIUM",
                "planning_eta": eta + 15,
                "rule": (
                    f"clock time {format_minutes_as_hhmm(eta)} moved "
                    f"{abs(eta - history[-1][0])} min since last report -> MEDIUM, +15 min buffer"
                ),
            }
        return {
            "eta": eta,
            "confidence": "HIGH",
            "planning_eta": eta,
            "rule": f"explicit clock time {format_minutes_as_hhmm(eta)}, consistent with history -> HIGH, no buffer",
        }
    if relative or rng:
        return {
            "eta": None,
            "confidence": "LOW",
            "planning_eta": None,
            "rule": "relative delay or range: ambiguous base time -> LOW, ask before any slot search",
        }
    return {"eta": None, "confidence": "NONE", "planning_eta": None, "rule": "no time stated -> ask"}


def build_shipment_card(engine: DockSlotEngine, shipment_id: str, **extra: Any) -> dict[str, Any]:
    """Assemble a concise shipment context dictionary for triage and dispatch planning."""
    s = engine.get_shipment(shipment_id)
    card = {
        "shipment_id": shipment_id,
        "order_reference": s["order_reference"],
        "driver_id": s["driver_id"],
        "load_weight_kg": s["load_weight_kg"],
        "required_dock_type": s["required_dock_type"],
        "temperature_control_required": bool(s["temperature_control_required"]),
        "priority": s["priority_code"],
        "expected_unload_min": s["expected_unload_min"],
        "status": s["current_status"],
    }
    apt = engine.db.execute(
        "SELECT a.appointment_id, a.appointment_status, sl.slot_id, d.dock_code, substr(sl.slot_start_ts,12,5) AS start"
        " FROM appointments a JOIN appointment_slots sl USING(slot_id) JOIN docks d USING(dock_id)"
        " WHERE a.shipment_id=? AND a.is_current=1",
        (shipment_id,),
    ).fetchone()
    card["current_appointment"] = dict(apt) if apt else None
    card.update(extra)
    return card
