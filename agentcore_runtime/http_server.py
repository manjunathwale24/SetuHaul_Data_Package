"""Bedrock AgentCore Runtime HTTP server (GET /ping + POST /invocations on port 8080)."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import signal
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ai.hybrid_model_router import classify_with_gemini_decision1, generate_dispatcher_reply, load_runtime_secrets  # noqa: E402
from ai.nvidia_nim_agents import classify_with_nvidia_agent  # noqa: E402
from api.yard_operations_service import YardOperationsService  # noqa: E402
from db.adapter import resolve_database_target  # noqa: E402
from observability.langfuse_and_cloudwatch import flush_langfuse  # noqa: E402


def build_agentcore_service() -> YardOperationsService:
    os.environ.setdefault("SETUHAUL_STRUCTURED_LOGS", "true")
    os.environ.setdefault("USE_BEDROCK", "true")
    load_runtime_secrets()
    agent = classify_with_gemini_decision1 if os.environ.get("GEMINI_API_KEY") else (
        classify_with_nvidia_agent if os.environ.get("NVIDIA_API_KEY") else None
    )
    return YardOperationsService(resolve_database_target(), agent=agent)


def process_invocation(service: YardOperationsService, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Handle AgentCore Runtime /invocations requests."""
    mode = str(body.get("mode") or "message").lower()
    if mode == "message":
        return service.handle_chat_message(body)
    if mode == "proactive_ping":
        return service.proactive_ping(body)
    if mode == "reason":
        prompt = str(body.get("prompt") or "").strip()
        if not prompt:
            return 400, {"error": "prompt is required"}
        reply = generate_dispatcher_reply(
            "You are SetuHaul's Operations Assistant. Be concise and factual.",
            prompt,
            max_tokens=512,
        )
        return 200, {"reply": reply}
    return 400, {"error": f"unsupported mode '{mode}'"}


def make_agentcore_handler(service: YardOperationsService) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path.split("?")[0] == "/ping":
                data = json.dumps({"status": "Healthy"}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            self.send_error(404, "Not found")

        def do_POST(self) -> None:  # noqa: N802
            if self.path.split("?")[0] != "/invocations":
                self.send_error(404, "Not found")
                return
            try:
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                body = json.loads(raw or b"{}")
                status, payload = process_invocation(service, body)
            except Exception as exc:
                status, payload = 500, {"error": f"{type(exc).__name__}: {exc}"}
            finally:
                flush_langfuse()
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, fmt: str, *args: Any) -> None:
            pass

    return Handler


def main() -> int:
    port = int(os.environ.get("PORT", "8080"))
    svc = build_agentcore_service()
    server = ThreadingHTTPServer(("0.0.0.0", port), make_agentcore_handler(svc))

    def _shutdown(signum, frame):  # noqa: ARG001
        server.shutdown()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    try:
        server.serve_forever()
    finally:
        flush_langfuse()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
