"""Telegram long-polling bot bridge for SetuHaul (/messages)."""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

DEFAULT_DRIVER = "DRV006"


class TelegramBridge:
    """Routes Telegram chat messages to SetuHaul's POST /messages endpoint."""

    def __init__(
        self,
        bot_token: str,
        setuhaul_url: str = "http://127.0.0.1:8080",
        default_driver: str = DEFAULT_DRIVER,
        sim_now: str | None = None,
    ) -> None:
        self.bot_token = bot_token
        self.setuhaul_url = setuhaul_url.rstrip("/")
        self.default_driver = default_driver
        self.sim_now = sim_now
        self.chat_drivers: dict[str, str] = {}

    def _tg_call(self, method: str, payload: dict[str, Any] | None = None, timeout: float = 35.0) -> dict[str, Any]:
        url = f"https://api.telegram.org/bot{self.bot_token}/{method}"
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = Request(url, data=data, method="POST" if data is not None else "GET", headers=headers)
        with urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _post_setuhaul(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        data = json.dumps(payload).encode("utf-8")
        req = Request(
            f"{self.setuhaul_url}/messages",
            data=data,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urlopen(req, timeout=15.0) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            with exc:
                return exc.code, json.loads(exc.read().decode("utf-8"))

    @staticmethod
    def format_setuhaul_reply(status_code: int, body: dict[str, Any]) -> str:
        """Format a SetuHaul /messages JSON response as a readable Telegram message."""
        if status_code >= 400:
            return f"SetuHaul error ({status_code}): {body.get('error', 'request failed')}"

        status = body.get("status", "UNKNOWN")
        shipment = body.get("shipment_id") or "unlinked"
        lines = [f"[{status}] Shipment: {shipment}"]

        if body.get("reply"):
            lines.append(str(body["reply"]))
        if body.get("question"):
            lines.append(str(body["question"]))

        options = body.get("options") or []
        if options:
            lines.append("")
            lines.append("Available dock slots (reply with 1, 2, or 3):")
            for idx, opt in enumerate(options, start=1):
                lines.append(
                    f"{idx}. {opt.get('dock', '?')} · {opt.get('start', '?')}–{opt.get('end', '?')} ({opt.get('slot_id', '')})"
                )

        if status == "REQUESTED" and body.get("group"):
            lines.append(f"Hold group: {body['group']}")

        return "\n".join(lines)

    @staticmethod
    def _extract_message(update: dict[str, Any]) -> dict[str, Any] | None:
        return (
            update.get("message")
            or update.get("edited_message")
            or update.get("channel_post")
            or update.get("edited_channel_post")
        )

    def handle_update(self, update: dict[str, Any]) -> str | None:
        """Process a single Telegram DM, group, or channel update and return the reply text."""
        message = self._extract_message(update)
        if not message or not message.get("text"):
            return None

        chat_id = str(message["chat"]["id"])
        text = message["text"].strip()
        update_id = update.get("update_id", int(time.time() * 1000))

        if text.startswith("/start") or text.startswith("/help"):
            driver = self.chat_drivers.get(chat_id, self.default_driver)
            return (
                f"SetuHaul Bot connected (current driver: {driver}).\n"
                "Commands:\n"
                "• /as DRV001 — switch driver ID\n"
                "• Send any update (e.g. 'Running late, ETA 14:30' or 'option 1')"
            )

        if text.startswith("/as"):
            parts = text.split(maxsplit=1)
            if len(parts) < 2 or not parts[1].strip():
                return "Usage: /as DRV001"
            driver_id = parts[1].strip().upper()
            self.chat_drivers[chat_id] = driver_id
            return f"Switched active driver for this chat to {driver_id}."

        driver_id = self.chat_drivers.get(chat_id, self.default_driver)
        if ":" in text and text.split(":", 1)[0].strip().upper().startswith("DRV"):
            prefix, rest = text.split(":", 1)
            driver_id = prefix.strip().upper()
            text = rest.strip()

        now_str = self.sim_now or datetime.now().strftime("%H:%M")
        code, body = self._post_setuhaul(
            {
                "external_id": f"tg-{update_id}",
                "sender": driver_id,
                "thread_id": f"tg-{chat_id}",
                "now": now_str,
                "text": text,
            }
        )
        return self.format_setuhaul_reply(code, body)

    def send_message(self, chat_id: str, text: str) -> None:
        self._tg_call("sendMessage", {"chat_id": chat_id, "text": text}, timeout=15.0)

    def run_forever(self) -> None:
        offset = 0
        print(f"Telegram bridge polling -> SetuHaul at {self.setuhaul_url} (default driver={self.default_driver})")
        while True:
            try:
                res = self._tg_call("getUpdates", {"offset": offset, "timeout": 25}, timeout=35.0)
                for upd in res.get("result", []):
                    offset = max(offset, upd["update_id"] + 1)
                    reply = self.handle_update(upd)
                    if reply:
                        msg_obj = self._extract_message(upd)
                        if msg_obj:
                            self.send_message(str(msg_obj["chat"]["id"]), reply)
            except (URLError, HTTPError, TimeoutError, json.JSONDecodeError) as exc:
                print(f"[telegram_bot] poll error: {exc}")
                time.sleep(3)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Telegram bot bridge for SetuHaul")
    parser.add_argument("--setuhaul-url", default=os.environ.get("SETUHAUL_URL", "http://127.0.0.1:8080"))
    parser.add_argument("--driver", default=os.environ.get("SETUHAUL_DEFAULT_DRIVER", DEFAULT_DRIVER))
    parser.add_argument("--now", default=os.environ.get("SETUHAUL_SIM_NOW"))
    args = parser.parse_args()

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("TELEGRAM_BOT_TOKEN is not set. Create a bot via @BotFather and export TELEGRAM_BOT_TOKEN.")

    bridge = TelegramBridge(
        bot_token=token,
        setuhaul_url=args.setuhaul_url,
        default_driver=args.driver,
        sim_now=args.now,
    )
    bridge.run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
