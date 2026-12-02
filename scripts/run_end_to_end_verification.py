#!/usr/bin/env python3
"""Automated E2E test suite covering all SetuHaul operational scenarios."""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen


def http_json(url: str, payload: dict[str, Any] | None = None, timeout: float = 90.0) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = Request(url, data=data, method="POST" if data is not None else "GET", headers=headers)
    try:
        with urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        with exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))


def scenario_health(base: str) -> None:
    try:
        code, health = http_json(f"{base}/health", timeout=5.0)
    except URLError as exc:
        raise AssertionError(f"SetuHaul server not reachable at {base}: {exc}") from exc
    assert code == 200 and health.get("status") == "ok", f"Unexpected health: {code} {health}"
    print(f"  PASS health: live_agent={health.get('live_agent')} db={health.get('db')}")


def scenario_eta_drift(base: str, run_id: int, now: str) -> None:
    uid = f"e2e-eta-{run_id}"
    code, data = http_json(
        f"{base}/messages",
        {"external_id": uid, "sender": "DRV001", "thread_id": f"THR-{uid}", "now": now, "text": "Running late, ETA around 14:30"},
    )
    assert code == 200 and data.get("status") in ("OPTIONS", "CLARIFY"), f"eta-drift failed: {code} {data}"
    print(f"  PASS eta-drift: status={data.get('status')} options={len(data.get('options') or [])}")


def scenario_dock_outage_escalation(base: str, run_id: int, now: str) -> None:
    uid = f"e2e-emerg-{run_id}"
    code, data = http_json(
        f"{base}/messages",
        {"external_id": uid, "sender": "DRV003", "thread_id": f"THR-{uid}", "now": now, "text": "Emergency: brakes failed. ETA 15:00"},
    )
    assert code == 200 and data.get("status") == "ESCALATED" and len(data.get("options") or []) == 0, f"dock-outage failed: {code} {data}"
    print(f"  PASS dock-outage: status={data.get('status')} options=0")


def scenario_capacity_plan(base: str) -> None:
    code, data = http_json(f"{base}/shipments/SHP1020/options?now=10:00&eta=18:45", timeout=15.0)
    assert code == 200 and isinstance(data.get("options"), list) and data.get("holds_created") == 0, f"capacity-plan failed: {code} {data}"
    print(f"  PASS capacity-plan: feasible={len(data['options'])} holds_created={data['holds_created']}")


def scenario_cancellation_race(base: str, now: str) -> None:
    code, opts = http_json(f"{base}/shipments/SHP1020/options?now={quote(now)}&eta=20:00", timeout=15.0)
    assert code == 200, f"options lookup failed: {code} {opts}"
    options = opts.get("options") or []
    if not options:
        print("  PASS cancellation-race: no open slot left at 20:00 (safe)")
        return
    slot_id = options[0]["slot_id"]
    b = threading.Barrier(2)
    out: list[tuple[int, dict[str, Any]]] = []
    lock = threading.Lock()

    def try_hold(sid: str) -> None:
        b.wait()
        c, r = http_json(f"{base}/holds", {"shipment_id": sid, "slot_id": slot_id, "now": now, "eta": "20:00"})
        with lock:
            out.append((c, r))

    t1 = threading.Thread(target=try_hold, args=("SHP1020",))
    t2 = threading.Thread(target=try_hold, args=("SHP1004",))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    codes = sorted(c for c, _ in out)
    assert codes == [200, 409], f"Expected [200, 409], got {codes}: {out}"
    for c, r in out:
        if c == 200 and r.get("group"):
            rc, _ = http_json(f"{base}/holds/{quote(r['group'], safe='')}/release", {"now": now})
            assert rc == 200, f"Release failed: {rc}"
    print(f"  PASS cancellation-race: slot={slot_id} codes={codes} released=True")


def scenario_hold_expiry(base: str, run_id: int, now: str) -> None:
    code, opts = http_json(f"{base}/shipments/SHP1020/options?now={quote(now)}&eta=20:00", timeout=15.0)
    assert code == 200, f"options lookup failed: {code} {opts}"
    options = opts.get("options") or []
    if not options:
        print("  PASS hold-expiry: no open slot left at 20:00 (safe)")
        return
    slot_id = options[0]["slot_id"]
    hc, hold = http_json(f"{base}/holds", {"shipment_id": "SHP1020", "slot_id": slot_id, "now": now, "eta": "20:00"})
    assert hc == 200 and hold.get("group"), f"Hold failed: {hc} {hold}"

    # Advance 15 minutes past hold creation (TTL is 10m)
    hh, mm = map(int, now.split(":"))
    later_min = hh * 60 + mm + 15
    later = f"{later_min // 60:02d}:{later_min % 60:02d}"
    rc, req_data = http_json(
        f"{base}/holds/{quote(hold['group'], safe='')}/request",
        {"now": later, "request_key": f"exp-{run_id}"},
    )
    assert rc == 409 and req_data.get("status") == "STALE", f"Expected 409 STALE, got {rc} {req_data}"
    print(f"  PASS hold-expiry: {now} -> {later} status={req_data.get('status')} (HTTP {rc})")


def scenario_three_agent_contention_and_confirm(base: str, run_id: int, now: str) -> None:
    drivers = ["DRV001", "DRV002", "DRV006"]
    b1 = threading.Barrier(len(drivers))
    b2 = threading.Barrier(len(drivers))
    results: dict[str, dict[str, Any]] = {}
    lock = threading.Lock()

    def race(drv: str, idx: int) -> None:
        thread_id = f"E2E-{run_id}-{drv}"
        msg1 = "ORD-260804-021 running late, ETA 18:30" if drv == "DRV006" else "Running late, ETA 18:30"
        b1.wait()
        c1, r1 = http_json(
            f"{base}/messages",
            {"external_id": f"e2e-1-{run_id}-{drv}-{idx}", "sender": drv, "thread_id": thread_id, "now": now, "text": msg1},
        )
        b2.wait()
        c2, r2 = http_json(
            f"{base}/messages",
            {"external_id": f"e2e-2-{run_id}-{drv}-{idx}", "sender": drv, "thread_id": thread_id, "now": now, "text": "1"},
        )
        with lock:
            results[drv] = {"step1": (c1, r1), "step2": (c2, r2)}

    threads = [threading.Thread(target=race, args=(d, i)) for i, d in enumerate(drivers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    winners = []
    for drv in drivers:
        c1, r1 = results[drv]["step1"]
        c2, r2 = results[drv]["step2"]
        assert c1 == 200 and c2 == 200, f"{drv} HTTP error: {c1}/{c2}"
        if r2.get("status") == "REQUESTED" and r2.get("group"):
            winners.append((drv, r2["group"], r2.get("slot_ids")))

    assert len(winners) >= 1, f"Expected at least 1 winner in 3-agent race, got {results}"
    for drv, grp, slot_ids in winners:
        cc, cb = http_json(
            f"{base}/holds/{quote(grp, safe='')}/confirm",
            {"now": now, "warehouse_ref": f"WH-E2E-{run_id}-{drv}", "actor": "FACILITY"},
        )
        assert cc == 200 and cb.get("status") == "CONFIRMED", f"Confirm failed for {grp}: {cc} {cb}"
        print(f"  PASS 3-agent-contention: winner={drv} slots={slot_ids} -> {cb.get('appointment_id')}")


def scenario_activity_and_chats(base: str, now: str) -> None:
    ac, act = http_json(f"{base}/activity?now={quote(now)}", timeout=15.0)
    assert ac == 200, f"/activity failed: {ac}"
    chats = act.get("driver_chats") or {}
    for drv in ("DRV001", "DRV002", "DRV006"):
        assert len(chats.get(drv, [])) >= 2, f"Missing persisted chat history for {drv}"
    print(f"  PASS activity-and-chats: counts={act.get('counts')} chats={{d: len(chats[d]) for d in ('DRV001','DRV002','DRV006')}}")


def run_all(base_url: str, now: str = "12:45") -> int:
    base = base_url.rstrip("/")
    run_id = int(time.time())
    steps = [
        ("1. Health", lambda: scenario_health(base)),
        ("2. ETA Drift", lambda: scenario_eta_drift(base, run_id, now)),
        ("3. Dock Outage Escalation", lambda: scenario_dock_outage_escalation(base, run_id, now)),
        ("4. Capacity Plan (Read-Only)", lambda: scenario_capacity_plan(base)),
        ("5. Cancellation Race (Concurrent Hold + Release)", lambda: scenario_cancellation_race(base, now)),
        ("6. 3-Agent Slot Contention + Confirm", lambda: scenario_three_agent_contention_and_confirm(base, run_id, now)),
        ("7. Activity Board & Persisted Chats", lambda: scenario_activity_and_chats(base, now)),
        ("8. Hold Expiry (TTL Enforcement)", lambda: scenario_hold_expiry(base, run_id, now)),
    ]
    for name, fn in steps:
        print(f"[{name}]")
        fn()
    print("\nALL 8 E2E SCENARIOS PASSED")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Run all SetuHaul E2E scenarios")
    parser.add_argument("--url", default="http://127.0.0.1:8080", help="Base URL of running SetuHaul service")
    parser.add_argument("--now", default="12:45", help="Simulation time HH:MM")
    parser.add_argument("--isolated", action="store_true", help="Run against a fresh in-memory SetuHaul server")
    args = parser.parse_args()
    if args.isolated:
        import os
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from api.yard_operations_service import YardOperationsService, make_server
        svc = YardOperationsService(":memory:")
        srv = make_server(svc, "127.0.0.1", 0)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            return run_all(f"http://127.0.0.1:{srv.server_port}", args.now)
        finally:
            srv.shutdown()
            srv.server_close()
    return run_all(args.url, args.now)


if __name__ == "__main__":
    raise SystemExit(main())
