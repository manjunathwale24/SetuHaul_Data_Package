import unittest
from unittest.mock import patch

from telegram_bot import TelegramBridge


class TelegramBridgeTests(unittest.TestCase):
    def test_start_and_switch_driver_commands(self) -> None:
        bridge = TelegramBridge(bot_token="fake-token")
        start_reply = bridge.handle_update(
            {"update_id": 1, "message": {"chat": {"id": 42}, "text": "/start"}}
        )
        self.assertIn("DRV006", start_reply)

        switch_reply = bridge.handle_update(
            {"update_id": 2, "message": {"chat": {"id": 42}, "text": "/as drv012"}}
        )
        self.assertIn("DRV012", switch_reply)
        self.assertEqual(bridge.chat_drivers["42"], "DRV012")

    def test_forwards_message_and_formats_options(self) -> None:
        bridge = TelegramBridge(bot_token="fake-token", sim_now="12:45")
        captured: dict = {}

        def fake_post(payload: dict) -> tuple[int, dict]:
            captured.update(payload)
            return 200, {
                "status": "OPTIONS",
                "shipment_id": "SHP1012",
                "options": [
                    {"slot_id": "SLOT-JAI-008", "dock": "D1", "start": "15:00", "end": "16:00"},
                ],
            }

        with patch.object(bridge, "_post_setuhaul", side_effect=fake_post):
            reply = bridge.handle_update(
                {
                    "update_id": 99,
                    "message": {"chat": {"id": 777}, "text": "DRV012: Arriving at 14:30"},
                }
            )

        self.assertEqual(captured["external_id"], "tg-99")
        self.assertEqual(captured["sender"], "DRV012")
        self.assertEqual(captured["thread_id"], "tg-777")
        self.assertEqual(captured["now"], "12:45")
        self.assertEqual(captured["text"], "Arriving at 14:30")
        self.assertIn("[OPTIONS] Shipment: SHP1012", reply)
        self.assertIn("1. D1 · 15:00–16:00 (SLOT-JAI-008)", reply)

    def test_handles_telegram_channel_post(self) -> None:
        bridge = TelegramBridge(bot_token="fake-token", sim_now="12:45")
        captured: dict = {}

        def fake_post(payload: dict) -> tuple[int, dict]:
            captured.update(payload)
            return 200, {"status": "ESCALATED", "shipment_id": "SHP1003", "options": [], "reply": "Stop."}

        with patch.object(bridge, "_post_setuhaul", side_effect=fake_post):
            reply = bridge.handle_update(
                {
                    "update_id": 105,
                    "channel_post": {"chat": {"id": -100123456}, "text": "DRV003: Emergency brakes failed"},
                }
            )

        self.assertEqual(captured["sender"], "DRV003")
        self.assertEqual(captured["thread_id"], "tg--100123456")
        self.assertIn("[ESCALATED] Shipment: SHP1003", reply)


if __name__ == "__main__":
    unittest.main()
