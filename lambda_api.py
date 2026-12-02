"""AWS Lambda entrypoint for API Gateway HTTP API v2 and Bedrock AgentCore Gateway tools."""

from __future__ import annotations

import base64
import json
import os
from typing import Any
from urllib.parse import parse_qs

from db.adapter import resolve_database_target
from decision_agent import ask_decision1_agent, load_secret_env
from nvidia_agents import ask_agent
from observability.telemetry import emit_emf, flush_langfuse
from service import Service, dispatch_api_request

_SERVICE: Service | None = None


def get_service() -> Service:
    """Lazy-initialize and reuse Service across warm Lambda invocations."""
    global _SERVICE
    if _SERVICE is None:
        os.environ.setdefault("SETUHAUL_STRUCTURED_LOGS", "true")
        load_secret_env()
        agent = None
        if os.environ.get("GEMINI_API_KEY"):
            agent = ask_decision1_agent
        elif os.environ.get("NVIDIA_API_KEY"):
            agent = ask_agent
        _SERVICE = Service(resolve_database_target(), agent=agent)
    return _SERVICE


def _handle_gateway_tool(svc: Service, event: dict[str, Any]) -> dict[str, Any]:
    """Execute deterministic SetuHaul tool actions invoked via Bedrock AgentCore Gateway."""
    tool = str(event.get("tool") or event.get("toolName") or "").strip()
    args = event.get("arguments") if isinstance(event.get("arguments"), dict) else event

    if tool == "get_facility_activity":
        status, body = svc.activity(
            {"now": str(args.get("now") or "10:30"), "facility_id": str(args.get("facility_id") or "FAC-JAI-01")}
        )
    elif tool == "check_feasible_slots":
        sid = str(args.get("shipment_id") or "").strip()
        if not sid:
            return {"status": 400, "error": "shipment_id is required"}
        status, body = svc.get_options(sid, {"now": str(args.get("now") or "10:30"), "eta": str(args.get("eta") or "")})
    elif tool == "create_hold":
        status, body = svc.post_hold(dict(args))
    elif tool == "confirm_hold":
        gk = str(args.get("group_key") or "").strip()
        if not gk:
            return {"status": 400, "error": "group_key is required"}
        status, body = svc.confirm_hold(gk, dict(args))
    elif tool == "resolve_escalation":
        cid = str(args.get("case_id") or "").strip()
        if not cid:
            return {"status": 400, "error": "case_id is required"}
        status, body = svc.resolve_escalation(cid, dict(args))
    elif tool == "proactive_ping":
        status, body = svc.proactive_ping(dict(args))
    else:
        return {"status": 400, "error": f"unsupported tool '{tool}'"}

    return {"status": status, "result": body}


def handler(event: dict[str, Any], context: Any = None) -> dict[str, Any]:
    """Unified AWS Lambda handler for HTTP API v2 (CloudFront/APIGW) and AgentCore Gateway."""
    try:
        svc = get_service()
        # Bedrock AgentCore Gateway MCP tool invocation
        if "tool" in event or "toolName" in event:
            return _handle_gateway_tool(svc, event)

        # API Gateway HTTP API v2 / Lambda Function URL
        req_ctx = event.get("requestContext") or {}
        http_ctx = req_ctx.get("http") or {}
        method = (http_ctx.get("method") or event.get("httpMethod") or "GET").upper()
        raw_path = event.get("rawPath") or event.get("path") or "/"
        raw_qs = event.get("rawQueryString") or ""
        query = {k: v[-1] for k, v in parse_qs(raw_qs).items()} if raw_qs else {}
        if not query and isinstance(event.get("queryStringParameters"), dict):
            query = {k: str(v) for k, v in event["queryStringParameters"].items() if v is not None}

        headers = {str(k).lower(): str(v) for k, v in (event.get("headers") or {}).items()}
        auth_header = headers.get("authorization", "")

        body_str = event.get("body") or ""
        if event.get("isBase64Encoded") and isinstance(body_str, str):
            raw_body = base64.b64decode(body_str)
        else:
            raw_body = body_str.encode("utf-8") if isinstance(body_str, str) else b""

        request_id = getattr(context, "aws_request_id", None) or req_ctx.get("requestId")
        status, payload = dispatch_api_request(
            svc,
            method,
            raw_path,
            query,
            raw_body,
            auth_header,
            request_id=request_id,
        )
        return {
            "statusCode": status,
            "headers": {
                "Content-Type": "application/json",
                "Cache-Control": "no-store",
            },
            "body": json.dumps(payload),
        }
    except Exception as exc:
        emit_emf({"LambdaUnhandledErrors": (1, "Count")}, properties={"error": str(exc)})
        return {
            "statusCode": 500,
            "headers": {"Content-Type": "application/json"},
            "body": json.dumps({"error": f"{type(exc).__name__}: {exc}"}),
        }
    finally:
        # Mandatory in AWS Lambda so buffered OTel spans reach Langfuse before freeze
        flush_langfuse()
