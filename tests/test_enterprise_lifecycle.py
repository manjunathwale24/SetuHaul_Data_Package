import json
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from api.yard_operations_service import YardOperationsService, make_server


class EnterpriseLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.service = YardOperationsService()
        self.server = make_server(self.service, port=0)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def call(self, method, path, body=None, token=None):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read())
        except HTTPError as exc:
            with exc:
                return exc.code, json.loads(exc.read())

    def login_driver(self, driver_id="DRV001"):
        code, body = self.call("POST", "/driver/login", {"driver_id": driver_id})
        self.assertEqual(code, 200, body)
        self.assertEqual(body["role"], "DRIVER")
        return body["token"]

    def login_manager(self, facility_id="FAC-JAI-01"):
        code, body = self.call("POST", "/manager/login", {"facility_id": facility_id, "actor": "Anita Joshi"})
        self.assertEqual(code, 200, body)
        self.assertEqual(body["role"], "MANAGER")
        return body["token"]

    def _auto_assign_drv001(self, drv_tok):
        c1, opt = self.call("POST", "/messages", {
            "external_id": "ent-1", "sender": "DRV001", "thread_id": "DRV001",
            "now": "10:02", "text": "ETA 14:30",
        }, token=drv_tok)
        self.assertEqual((c1, opt["status"]), (200, "OPTIONS"))
        c2, assigned = self.call("POST", "/messages", {
            "external_id": "ent-2", "sender": "DRV001", "thread_id": "DRV001",
            "now": "10:03", "text": "1", "auto_confirm": True,
        }, token=drv_tok)
        self.assertEqual(c2, 200, assigned)
        self.assertEqual(assigned["status"], "CONFIRMED")
        self.assertEqual(assigned["stage"], "ASSIGNED")
        self.assertRegex(assigned["checkin_code"], r"^\d{4}$")
        return assigned

    def test_role_isolation_between_driver_and_manager_portals(self):
        drv_tok = self.login_driver("DRV001")
        mgr_tok = self.login_manager("FAC-JAI-01")
        assigned = self._auto_assign_drv001(drv_tok)
        apt_id = assigned["appointment_id"]

        # Driver blocked from Manager / UAT / Onboarding / Warehouse-floor APIs
        for method, path, payload in [
            ("GET", "/activity?now=10:05", None),
            ("POST", "/docks/D1/state", {"action": "outage", "now": "10:05"}),
            ("POST", "/uat/wipe", {"now": "10:05"}),
            ("POST", "/facilities/onboard", {"facility_id": "FAC-X"}),
            ("POST", f"/appointments/{apt_id}/start-loading", {"now": "10:05"}),
        ]:
            code, _ = self.call(method, path, payload, token=drv_tok)
            self.assertEqual(code, 403, f"Driver should be blocked from {method} {path}")

        # Manager blocked from Driver-only portal & cannot check in as driver
        code, _ = self.call("GET", "/driver/me?now=10:05", token=mgr_tok)
        self.assertEqual(code, 403)
        code, _ = self.call("POST", f"/appointments/{apt_id}/checkin",
                            {"code": assigned["checkin_code"], "now": "14:40"}, token=mgr_tok)
        self.assertEqual(code, 403)

        # Driver sees private PIN on /driver/me; Manager NEVER sees plaintext PIN on /activity
        c_me, me = self.call("GET", "/driver/me?now=10:05", token=drv_tok)
        self.assertEqual(c_me, 200)
        self.assertEqual(me["active_trip"]["checkin_code"], assigned["checkin_code"])

        c_act, act = self.call("GET", "/activity?now=10:05", token=mgr_tok)
        self.assertEqual(c_act, 200)
        act_dump = json.dumps(act)
        self.assertNotIn(assigned["checkin_code"], act_dump)

    def test_full_happy_path_lifecycle_empties_bay_and_closes_thread(self):
        drv_tok = self.login_driver("DRV001")
        mgr_tok = self.login_manager("FAC-JAI-01")
        assigned = self._auto_assign_drv001(drv_tok)
        apt_id = assigned["appointment_id"]
        pin = assigned["checkin_code"]

        # Wrong PIN rejected
        bad_c, _ = self.call("POST", f"/appointments/{apt_id}/checkin", {"code": "9999", "now": "14:50"}, token=drv_tok)
        self.assertEqual(bad_c, 403)

        # Checkout before release rejected
        pre_out, _ = self.call("POST", f"/appointments/{apt_id}/checkout", {"now": "14:50"}, token=drv_tok)
        self.assertEqual(pre_out, 409)

        # Correct PIN checks driver in at dock
        ci_c, ci = self.call("POST", f"/appointments/{apt_id}/checkin", {"code": pin, "now": "14:50"}, token=drv_tok)
        self.assertEqual((ci_c, ci["stage"]), (200, "CHECKED_IN"))

        # Warehouse starts filling -> finishes & releases bay
        sl_c, sl = self.call("POST", f"/appointments/{apt_id}/start-loading", {"now": "14:55"}, token=mgr_tok)
        self.assertEqual((sl_c, sl["stage"]), (200, "LOADING"))

        rl_c, rl = self.call("POST", f"/appointments/{apt_id}/release-bay", {"now": "15:25"}, token=mgr_tok)
        self.assertEqual((rl_c, rl["stage"]), (200, "READY_CHECKOUT"))

        # Driver checks out -> bay becomes empty & conversation auto-closes
        co_c, co = self.call("POST", f"/appointments/{apt_id}/checkout", {"now": "15:30"}, token=drv_tok)
        self.assertEqual((co_c, co["stage"], co["thread_closed"]), (200, "DEPARTED", True))

        # Bay slot is FREE again & thread appears in closed threads
        _, act = self.call("GET", "/activity?now=15:35", token=mgr_tok)
        dock_slots = [s for d in act["docks"] if d["dock"] == assigned["dock"] for s in d["slots"]
                      if s["slot_id"] == assigned["slot_ids"][0]]
        self.assertEqual(dock_slots[0]["state"], "FREE")
        closed_threads = [t for t in act["threads"] if t["driver_id"] == "DRV001" and t["closed"]]
        self.assertTrue(closed_threads)

        # Manager can reopen & re-close thread if POD follow-up needed
        ro_c, _ = self.call("POST", f"/threads/{closed_threads[0]['thread_key']}/reopen", {"now": "15:36"}, token=mgr_tok)
        self.assertEqual(ro_c, 200)
        cl_c, _ = self.call("POST", f"/threads/{closed_threads[0]['thread_key']}/close", {"now": "15:37"}, token=mgr_tok)
        self.assertEqual(cl_c, 200)

    def test_chat_pin_checkin_and_ghost_truck_guard_and_noshow(self):
        drv_tok = self.login_driver("DRV001")
        mgr_tok = self.login_manager("FAC-JAI-01")
        assigned = self._auto_assign_drv001(drv_tok)
        pin = assigned["checkin_code"]
        apt_id = assigned["appointment_id"]

        # Driver can also check in by typing PIN in chat
        c_chat, r_chat = self.call("POST", "/messages", {
            "external_id": "ent-pin-chat", "sender": "DRV001", "thread_id": "DRV001",
            "now": "14:55", "text": pin,
        }, token=drv_tok)
        self.assertEqual((c_chat, r_chat["status"], r_chat["stage"]), (200, "CHECKED_IN", "CHECKED_IN"))

        # Manager cannot check in via PIN, only force clear ghost truck after release or force checkout
        self.call("POST", f"/appointments/{apt_id}/start-loading", {"now": "14:56"}, token=mgr_tok)
        self.call("POST", f"/appointments/{apt_id}/release-bay", {"now": "15:20"}, token=mgr_tok)
        fc_c, fc = self.call("POST", f"/appointments/{apt_id}/checkout", {"now": "15:35", "force": True}, token=mgr_tok)
        self.assertEqual((fc_c, fc["stage"]), (200, "DEPARTED"))

        # Test No-Show release on a new assignment (use DRV002 since DRV001 completed SHP1017)
        self.call("POST", "/uat/wipe", {"now": "15:40"}, token=mgr_tok)
        drv2_tok = self.login_driver("DRV002")
        self.call("POST", "/messages", {
            "external_id": "ns-1", "sender": "DRV002", "thread_id": "DRV002-ns",
            "now": "15:41", "text": "ETA 16:30",
        }, token=drv2_tok)
        _, a2 = self.call("POST", "/messages", {
            "external_id": "ns-2", "sender": "DRV002", "thread_id": "DRV002-ns",
            "now": "15:42", "text": "1", "auto_confirm": True,
        }, token=drv2_tok)
        ns_c, ns = self.call("POST", f"/appointments/{a2['appointment_id']}/no-show", {"now": "17:45"}, token=mgr_tok)
        self.assertEqual((ns_c, ns["status"]), (200, "NO_SHOW"))

    def test_multi_warehouse_onboarding_and_wipe_preserves_facilities(self):
        mgr_tok = self.login_manager("FAC-JAI-01")

        # Missing Shift Manager contact rejected
        bad_c, _ = self.call("POST", "/facilities/onboard", {
            "facility_id": "FAC-PUN-01",
            "facility_name": "SetuHaul Pune Hub",
            "city": "Pune",
            "state": "Maharashtra",
            "open_time": "08:00",
            "close_time": "20:00",
            "docks": [{"dock_code": "D1", "dock_type": "STANDARD", "max_vehicle_weight_kg": 18000}],
            "contacts": [],
        }, token=mgr_tok)
        self.assertEqual(bad_c, 400)

        # Valid onboard
        ok_c, created = self.call("POST", "/facilities/onboard", {
            "facility_id": "FAC-PUN-01",
            "facility_name": "SetuHaul Pune Hub",
            "city": "Pune",
            "state": "Maharashtra",
            "open_time": "08:00",
            "close_time": "12:00",
            "slot_minutes": 60,
            "last_new_start_time": "11:00",
            "docks": [
                {"dock_code": "D1", "dock_type": "STANDARD", "max_vehicle_weight_kg": 18000, "supports_refrigerated": False},
                {"dock_code": "D2", "dock_type": "REEFER", "max_vehicle_weight_kg": 22000, "supports_refrigerated": True},
            ],
            "contacts": [
                {"contact_role": "SHIFT_MANAGER", "contact_name": "Rohan Kulkarni", "phone": "+91-20-5001900"},
            ],
        }, token=mgr_tok)
        self.assertIn(ok_c, (200, 201), created)
        self.assertEqual(created["slots_created"], 8)  # 4 hours * 2 docks

        # Pune activity isolated from Jaipur
        pune_tok = self.login_manager("FAC-PUN-01")
        c_act, pact = self.call("GET", "/activity?now=09:00", token=pune_tok)
        self.assertEqual((c_act, pact["facility"], len(pact["docks"])), (200, "FAC-PUN-01", 2))

        # Wipe clears runtime ops but keeps onboarded FAC-PUN-01
        self.call("POST", "/uat/wipe", {"now": "09:00"}, token=mgr_tok)
        c_fac, flist = self.call("GET", "/facilities", token=mgr_tok)
        self.assertEqual(c_fac, 200)
        self.assertIn("FAC-PUN-01", {f["facility_id"] for f in flist["facilities"]})

    def test_safety_escalation_shows_driver_and_reject_notifies_driver(self):
        mgr_tok = self.login_manager()
        c_msg, esc_resp = self.call("POST", "/messages", {
            "external_id": "esc-drv3-1",
            "sender": "DRV003",
            "thread_id": "DRV003-t1",
            "now": "10:30",
            "text": "Brake failure near gate, need urgent dock",
        })
        self.assertEqual(c_msg, 200)
        case_id = esc_resp["escalation"]["case_id"]

        # Escalation in /activity must include driver_id (so UI never renders "()") and override options
        c_act, act = self.call("GET", "/activity?now=10:30", token=mgr_tok)
        self.assertEqual(c_act, 200)
        esc = next((e for e in act["escalations"] if e["case_id"] == case_id), None)
        self.assertIsNotNone(esc)
        self.assertEqual(esc.get("driver_id"), "DRV003")
        self.assertTrue(len(esc.get("override_options") or []) > 0, esc)

        # Reject must clear escalation and log rejection to DRV003's chat
        c_rej, rej = self.call("POST", f"/escalations/{case_id}/resolve", {
            "action": "REJECT", "now": "10:35",
        }, token=mgr_tok)
        self.assertEqual((c_rej, rej["status"], rej.get("action")), (200, "RESOLVED", "REJECT"))

        c_act2, act2 = self.call("GET", "/activity?now=10:35", token=mgr_tok)
        self.assertEqual(c_act2, 200)
        self.assertFalse(any(e["case_id"] == case_id for e in act2["escalations"]))
        drv3_msgs = [m["text"] for m in act2["driver_chats"]["DRV003"]]
        self.assertTrue(any("reject" in t.lower() or "declined" in t.lower() for t in drv3_msgs), drv3_msgs)


if __name__ == "__main__":
    unittest.main()
