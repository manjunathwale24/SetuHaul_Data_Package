"""Tests for AWS Lambda API Gateway v2 handler, AgentCore Gateway/Runtime, Ergo fallback, and telemetry."""

import json
import os
import unittest
from unittest.mock import patch

from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from agentcore_runtime.http_server import process_invocation
from ai.hybrid_model_router import generate_dispatcher_reply
import api.aws_lambda_handler as aws_lambda_handler
from api.yard_operations_service import ApiError, YardOperationsService
import observability.langfuse_and_cloudwatch as telemetry
from observability.langfuse_and_cloudwatch import (
    emit_emf,
    flush_langfuse,
    get_langfuse_client,
    langfuse_mask,
    record_decision_trace,
    redact_pii,
    trace_context,
)


class LambdaAndAgentCoreTests(unittest.TestCase):
    def setUp(self):
        self.svc = YardOperationsService(":memory:")
        aws_lambda_handler._SERVICE_INSTANCE = self.svc
        telemetry._LANGFUSE_CLIENT = None

    def tearDown(self):
        aws_lambda_handler._SERVICE_INSTANCE = None
        telemetry._LANGFUSE_CLIENT = None

    def _apigw_event(self, method: str, path: str, body=None, token=None, qs: str = ""):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return {
            "rawPath": path,
            "rawQueryString": qs,
            "requestContext": {"requestId": "req-123", "http": {"method": method}},
            "headers": headers,
            "body": json.dumps(body) if body is not None else "",
            "isBase64Encoded": False,
        }

    def test_apigw_driver_and_manager_isolation(self):
        # Health check under /api prefix
        resp = aws_lambda_handler.lambda_handler(self._apigw_event("GET", "/api/health"))
        self.assertEqual(resp["statusCode"], 200)
        self.assertEqual(json.loads(resp["body"])["status"], "ok")

        # Driver login -> /api/driver/me works -> /api/activity blocked (403)
        dl = aws_lambda_handler.lambda_handler(self._apigw_event("POST", "/api/driver/login", {"driver_id": "DRV001"}))
        self.assertEqual(dl["statusCode"], 200)
        drv_tok = json.loads(dl["body"])["token"]

        me = aws_lambda_handler.lambda_handler(self._apigw_event("GET", "/api/driver/me", token=drv_tok, qs="now=10:30"))
        self.assertEqual(me["statusCode"], 200)

        blocked = aws_lambda_handler.lambda_handler(self._apigw_event("GET", "/api/activity", token=drv_tok, qs="now=10:30"))
        self.assertEqual(blocked["statusCode"], 403)

    def test_agentcore_gateway_tools_and_runtime_invocation(self):
        res = aws_lambda_handler.lambda_handler({
            "tool": "check_feasible_slots",
            "arguments": {"shipment_id": "SHP1020", "now": "10:00", "eta": "18:45"},
        })
        self.assertEqual(res["status"], 200)
        self.assertIn("options", res["result"])

        status, body = process_invocation(self.svc, {
            "mode": "message",
            "external_id": "ac-1",
            "sender": "DRV001",
            "thread_id": "AC-THR-1",
            "now": "10:15",
            "text": "ETA 14:30",
        })
        self.assertEqual(status, 200)
        self.assertIn(body["status"], ("OPTIONS", "CLARIFY"))

    def test_pii_redaction_and_emf_shape(self):
        masked = redact_pii({
            "authorization": "Bearer secret-tok-123",
            "checkin_code": "4829",
            "phone": "+91-9876543210",
            "note": "PIN 4829 and Bearer abc.def",
            "facility_id": "FAC-JAI-01",
        })
        self.assertEqual(masked["authorization"], "[REDACTED]")
        self.assertEqual(masked["checkin_code"], "[REDACTED]")
        self.assertEqual(masked["phone"], "[REDACTED]")
        self.assertNotIn("4829", masked["note"])
        self.assertNotIn("abc.def", masked["note"])
        self.assertEqual(masked["facility_id"], "FAC-JAI-01")

        emf = emit_emf({"HoldConflicts": (1, "Count")}, dimensions={"Route": "/holds"})
        self.assertEqual(emf["HoldConflicts"], 1)
        self.assertEqual(emf["_aws"]["CloudWatchMetrics"][0]["Namespace"], "SetuHaul/Operations")

    def test_hybrid_ergo_bedrock_and_nvidia_local_fallback(self):
        with patch.dict(os.environ, {"NVIDIA_API_KEY": "nv-test", "USE_BEDROCK": "false"}, clear=False):
            with patch("ai.hybrid_model_router.generate_text_with_nvidia", return_value="Bay D1 is ready at 14:30.") as m_nv:
                out = generate_dispatcher_reply("sys", "usr")
                self.assertEqual(out, "Bay D1 is ready at 14:30.")
                m_nv.assert_called_once()

        with patch.dict(os.environ, {"USE_BEDROCK": "true", "BEDROCK_MODEL_ID": "global.amazon.ergo-1.0"}, clear=False):
            with patch("ai.hybrid_model_router.invoke_amazon_ergo_bedrock", return_value="Your bay D2 slot is confirmed for 15:00.") as m_br:
                out = generate_dispatcher_reply("sys", "usr")
                self.assertIn("D2", out)
                m_br.assert_called_once()

    def test_langfuse_v5_otel_spans_masking_and_scores(self):
        from langfuse import Langfuse

        exporter = InMemorySpanExporter()
        created_scores = []

        def _fake_langfuse(**kwargs):
            kwargs["span_exporter"] = exporter
            client = Langfuse(**kwargs)
            client.create_score = lambda **s: created_scores.append(s)  # type: ignore[method-assign]
            return client

        with patch.dict(os.environ, {
            "LANGFUSE_PUBLIC_KEY": "pk-lf-test-123",
            "LANGFUSE_SECRET_KEY": "sk-lf-secret-456",
            "LANGFUSE_HOST": "https://cloud.langfuse.com",
            "SETUHAUL_ENV": "staging",
        }, clear=False):
            with patch("langfuse.Langfuse", side_effect=_fake_langfuse):
                lf = get_langfuse_client()
                self.assertIsNotNone(lf)
                self.assertEqual(os.environ["LANGFUSE_BASE_URL"], "https://cloud.langfuse.com")

                with trace_context(
                    "handle-driver-message",
                    as_type="agent",
                    user_id="DRV001",
                    session_id="thread-SHP1017",
                    tags=["role:driver", "facility:FAC-JAI-01"],
                    input_data={"text": "ETA 14:30 pin 9182", "authorization": "Bearer abc.123"},
                ):
                    record_decision_trace(
                        name="classify-triage-decision",
                        model="gemini-decision-1",
                        input_payload={"text": "ETA 14:30", "checkin_code": "9182"},
                        output_payload={"action": "PROPOSE"},
                        latency_ms=650.0,
                        usage_details={"input": 120, "output": 45},
                        scores={"confidence": 0.94, "p_safety": 0.01},
                    )
                flush_langfuse()

        spans = exporter.get_finished_spans()
        names = [s.name for s in spans]
        self.assertIn("handle-driver-message", names)
        self.assertIn("classify-triage-decision", names)

        root_span = next(s for s in spans if s.name == "handle-driver-message")
        root_attrs = dict(root_span.attributes)
        gen_attrs = dict(next(s for s in spans if s.name == "classify-triage-decision").attributes)
        self.assertEqual(root_attrs.get("langfuse.observation.type"), "agent")
        self.assertEqual(root_attrs.get("user.id"), "DRV001")
        self.assertEqual(root_attrs.get("session.id"), "thread-SHP1017")
        self.assertEqual(tuple(root_attrs.get("langfuse.trace.tags") or ()), ("role:driver", "facility:FAC-JAI-01"))
        self.assertEqual(root_attrs.get("langfuse.environment"), "staging")
        self.assertEqual(gen_attrs.get("langfuse.observation.type"), "generation")
        self.assertEqual(gen_attrs.get("langfuse.observation.model.name"), "gemini-decision-1")

        # Verify PII masking across root input, generation input, and langfuse_mask
        all_attrs_dump = json.dumps([dict(s.attributes) for s in spans])
        self.assertNotIn("9182", all_attrs_dump)
        self.assertNotIn("abc.123", all_attrs_dump)
        masked_direct = langfuse_mask(data={"phone": "+919876543210", "pin": "4321"})
        self.assertEqual(masked_direct["phone"], "[REDACTED]")
        self.assertEqual(masked_direct["pin"], "[REDACTED]")

        score_names = [s["name"] for s in created_scores]
        self.assertEqual(score_names, ["confidence", "p_safety"])

    def test_post_message_emits_nested_langfuse_spans_and_propagates_api_error(self):
        from langfuse import Langfuse

        exporter = InMemorySpanExporter()
        created_scores = []

        def _fake_langfuse(**kwargs):
            kwargs["span_exporter"] = exporter
            client = Langfuse(**kwargs)
            client.create_score = lambda **s: created_scores.append(s)  # type: ignore[method-assign]
            return client

        with patch.dict(os.environ, {
            "LANGFUSE_PUBLIC_KEY": "pk-lf-test-789",
            "LANGFUSE_SECRET_KEY": "sk-lf-secret-789",
            "LANGFUSE_BASE_URL": "https://cloud.langfuse.com",
        }, clear=False):
            with patch("langfuse.Langfuse", side_effect=_fake_langfuse):
                self.svc.agent = lambda prompt: None
                with patch(
                    "api.yard_operations_service.generate_dispatcher_reply",
                    return_value="Hi driver, please reply 1 to select option 1 today.",
                ):
                    status, body = self.svc.handle_chat_message({
                        "external_id": "msg-trace-1",
                        "sender": "DRV001",
                        "text": "ETA 11:30 for SHP1017, pin 5511",
                        "now": "10:30",
                    })
                self.assertEqual(status, 200)
                self.assertIn("reply", body)

                # Verify caller ApiError inside trace_context still raises cleanly
                with self.assertRaises(ApiError):
                    with trace_context("error-check", as_type="agent", user_id="DRV001", session_id="s1"):
                        raise ApiError(404, "missing shipment")

                flush_langfuse()

        spans = exporter.get_finished_spans()
        obs_types = {s.name: dict(s.attributes).get("langfuse.observation.type") for s in spans}
        self.assertEqual(obs_types.get("handle-driver-message"), "agent")
        self.assertEqual(obs_types.get("triage-message"), "agent")
        self.assertEqual(obs_types.get("validate-triage-guardrails"), "guardrail")
        self.assertEqual(obs_types.get("check-feasible-slots"), "tool")
        self.assertEqual(obs_types.get("validate-reply-hallucinations"), "guardrail")
        all_attrs_dump = json.dumps([dict(s.attributes) for s in spans])
        self.assertNotIn("5511", all_attrs_dump)


if __name__ == "__main__":
    unittest.main()
