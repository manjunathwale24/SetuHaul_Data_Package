"""CloudWatch EMF metrics, structured JSON logging, and Langfuse v5 OpenTelemetry tracing."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
import json
import os
import re
import sys
import time
from typing import Any, Iterator

CLOUDWATCH_NAMESPACE = os.environ.get("CW_METRIC_NAMESPACE", "SetuHaul/Operations")
SERVICE_NAME = os.environ.get("SETUHAUL_SERVICE_NAME", "setuhaul-api")

_SENSITIVE_KEY_PARTS = (
    "token",
    "authorization",
    "secret",
    "password",
    "api_key",
    "apikey",
    "checkin_code",
    "pin",
    "phone",
    "email",
    "licence",
)
_PIN_IN_TEXT = re.compile(r"\b(?:pin|code)\s*[:=#]?\s*\d{4}\b", re.I)
_BEARER_IN_TEXT = re.compile(r"Bearer\s+[A-Za-z0-9._\-]+", re.I)
_PHONE_IN_TEXT = re.compile(r"(?:\+91[-\s]?)?\b[6-9]\d{9}\b")

_LANGFUSE_CLIENT: Any = None


def redact_pii(value: Any) -> Any:
    """Recursively mask credentials, tokens, PINs, and contact PII before telemetry export."""
    if value is None:
        return None
    if isinstance(value, str):
        masked = _BEARER_IN_TEXT.sub("Bearer [REDACTED]", value)
        masked = _PIN_IN_TEXT.sub("PIN [REDACTED]", masked)
        return _PHONE_IN_TEXT.sub("[PHONE_REDACTED]", masked)
    if isinstance(value, list):
        return [redact_pii(item) for item in value]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            kl = str(k).lower()
            if any(part in kl for part in _SENSITIVE_KEY_PARTS):
                out[k] = "[REDACTED]"
            else:
                out[k] = redact_pii(v)
        return out
    return value


def langfuse_mask(*, data: Any, **kwargs: Any) -> Any:  # noqa: ARG001
    """Langfuse MaskFunction callback masking PII/secrets on every OTel span."""
    return redact_pii(data)


def emit_emf(
    metrics: dict[str, tuple[float | int, str]],
    *,
    dimensions: dict[str, str] | None = None,
    properties: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Emit an AWS CloudWatch Embedded Metric Format (EMF) JSON log line to stdout."""
    dims = {"Service": SERVICE_NAME, **(dimensions or {})}
    payload: dict[str, Any] = {
        "_aws": {
            "Timestamp": int(time.time() * 1000),
            "CloudWatchMetrics": [
                {
                    "Namespace": CLOUDWATCH_NAMESPACE,
                    "Dimensions": [list(dims.keys())],
                    "Metrics": [{"Name": name, "Unit": unit} for name, (_, unit) in metrics.items()],
                }
            ],
        },
        **dims,
        **{name: val for name, (val, _) in metrics.items()},
    }
    if properties:
        payload.update(redact_pii(properties))
    if os.environ.get("SETUHAUL_STRUCTURED_LOGS", "false").lower() == "true":
        print(json.dumps(payload, default=str), file=sys.stdout, flush=True)
    return payload


def log_http_access(
    method: str,
    path: str,
    status: int,
    latency_ms: float,
    *,
    role: str | None = None,
    facility_id: str | None = None,
    request_id: str | None = None,
) -> None:
    """Emit structured HTTP request log + CloudWatch EMF latency/status metrics."""
    metrics: dict[str, tuple[float | int, str]] = {
        "RequestCount": (1, "Count"),
        "RequestLatencyMs": (round(latency_ms, 2), "Milliseconds"),
    }
    if 400 <= status < 500:
        metrics["Http4xx"] = (1, "Count")
    elif status >= 500:
        metrics["Http5xx"] = (1, "Count")
    if status == 409 and "/holds" in path:
        metrics["HoldConflicts"] = (1, "Count")
    if status == 403 and "/checkin" in path:
        metrics["CheckinPinFailures"] = (1, "Count")

    emit_emf(
        metrics,
        dimensions={"Route": path.split("?")[0] or "/"},
        properties={
            "event": "http_request",
            "method": method,
            "status": status,
            "role": role or "ANON",
            "facility_id": facility_id or "",
            "request_id": request_id or "",
        },
    )


def _sync_langfuse_env() -> bool:
    """Ensure LANGFUSE_BASE_URL and LANGFUSE_HOST are aligned before importing Langfuse."""
    pk = os.environ.get("LANGFUSE_PUBLIC_KEY", "").strip()
    sk = os.environ.get("LANGFUSE_SECRET_KEY", "").strip()
    if not (pk and sk):
        return False
    base = (
        os.environ.get("LANGFUSE_BASE_URL")
        or os.environ.get("LANGFUSE_HOST")
        or "https://cloud.langfuse.com"
    ).strip().rstrip("/")
    os.environ["LANGFUSE_BASE_URL"] = base
    os.environ["LANGFUSE_HOST"] = base
    return True


def get_langfuse_client() -> Any:
    """Lazily initialize Langfuse v5 client AFTER env vars are loaded, with PII masking."""
    global _LANGFUSE_CLIENT
    if not _sync_langfuse_env():
        return None
    if _LANGFUSE_CLIENT is None:
        try:
            from langfuse import Langfuse  # type: ignore

            env_name = (
                os.environ.get("LANGFUSE_TRACING_ENVIRONMENT")
                or os.environ.get("SETUHAUL_ENV")
                or "development"
            )
            _LANGFUSE_CLIENT = Langfuse(
                public_key=os.environ["LANGFUSE_PUBLIC_KEY"],
                secret_key=os.environ["LANGFUSE_SECRET_KEY"],
                base_url=os.environ["LANGFUSE_BASE_URL"],
                environment=env_name,
                mask=langfuse_mask,
            )
        except Exception:
            return None
    return _LANGFUSE_CLIENT


def get_langchain_callbacks() -> list[Any]:
    """Return Langfuse LangGraph CallbackHandler when Langfuse is active."""
    if get_langfuse_client() is None:
        return []
    try:
        from langfuse.langchain import CallbackHandler  # type: ignore

        pk = os.environ.get("LANGFUSE_PUBLIC_KEY")
        return [CallbackHandler(public_key=pk)] if pk else [CallbackHandler()]
    except Exception:
        return []


@contextmanager
def trace_context(
    name: str,
    *,
    as_type: str = "agent",
    user_id: str | None = None,
    session_id: str | None = None,
    tags: list[str] | None = None,
    input_data: Any = None,
    metadata: dict[str, Any] | None = None,
) -> Iterator[Any]:
    """Root Langfuse trace context with propagate_attributes (user_id, session_id, tags, env)."""
    lf = get_langfuse_client()
    if lf is None:
        yield None
        return
    stack = ExitStack()
    obs: Any = None
    try:
        from langfuse import propagate_attributes  # type: ignore

        env_name = (
            os.environ.get("LANGFUSE_TRACING_ENVIRONMENT")
            or os.environ.get("SETUHAUL_ENV")
            or "development"
        )
        stack.enter_context(
            propagate_attributes(
                user_id=user_id,
                session_id=session_id,
                tags=[t for t in (tags or []) if t],
                trace_name=name,
                environment=env_name,
            )
        )
        obs = stack.enter_context(
            lf.start_as_current_observation(
                name=name,
                as_type=as_type,
                input=redact_pii(input_data),
                metadata=redact_pii(metadata or {}),
            )
        )
    except Exception:
        stack.close()
        obs = None
    with stack:
        yield obs


@contextmanager
def observe_step(
    name: str,
    *,
    as_type: str = "span",
    input_data: Any = None,
    metadata: dict[str, Any] | None = None,
    model: str | None = None,
    model_parameters: dict[str, Any] | None = None,
) -> Iterator[Any]:
    """Nested Langfuse observation ('agent', 'tool', 'generation', 'guardrail', 'chain')."""
    lf = get_langfuse_client()
    if lf is None:
        yield None
        return
    stack = ExitStack()
    obs: Any = None
    try:
        kwargs: dict[str, Any] = {
            "name": name,
            "as_type": as_type,
            "input": redact_pii(input_data),
            "metadata": redact_pii(metadata or {}),
        }
        if model is not None:
            kwargs["model"] = model
        if model_parameters is not None:
            kwargs["model_parameters"] = model_parameters
        obs = stack.enter_context(lf.start_as_current_observation(**kwargs))
    except Exception:
        stack.close()
        obs = None
    with stack:
        yield obs


def score_current_trace(
    name: str,
    value: float,
    *,
    comment: str | None = None,
    data_type: str = "NUMERIC",
) -> None:
    """Attach a score to the active Langfuse trace/observation."""
    lf = get_langfuse_client()
    if lf is None:
        return
    try:
        trace_id = lf.get_current_trace_id()
        obs_id = lf.get_current_observation_id()
        if trace_id:
            lf.create_score(
                trace_id=trace_id,
                observation_id=obs_id,
                name=name,
                value=float(value),
                data_type=data_type,
                comment=comment,
            )
    except Exception:
        pass


def record_decision_trace(
    *,
    name: str,
    model: str,
    input_payload: Any,
    output_payload: Any,
    latency_ms: float,
    usage_details: dict[str, int] | None = None,
    model_parameters: dict[str, Any] | None = None,
    scores: dict[str, float] | None = None,
    metadata: dict[str, Any] | None = None,
) -> None:
    """Record a typed 'generation' observation + scores to Langfuse Cloud and CloudWatch EMF."""
    safe_in = redact_pii(input_payload)
    safe_out = redact_pii(output_payload)
    safe_meta = redact_pii(metadata or {})

    emf_metrics: dict[str, tuple[float | int, str]] = {
        "DecisionLatencyMs": (round(latency_ms, 2), "Milliseconds"),
    }
    if scores:
        if "confidence" in scores and scores["confidence"] < 0.80:
            emf_metrics["DecisionConfidenceLow"] = (1, "Count")
        if "p_safety" in scores and scores["p_safety"] >= 0.50:
            emf_metrics["SafetyProbabilityHigh"] = (1, "Count")
        if scores.get("guard_violations", 0) > 0:
            emf_metrics["GuardViolations"] = (int(scores["guard_violations"]), "Count")
    emit_emf(emf_metrics, dimensions={"Model": model}, properties={"event": name, **safe_meta})

    lf = get_langfuse_client()
    if lf is None:
        return
    try:
        kwargs: dict[str, Any] = {
            "as_type": "generation",
            "name": name,
            "model": model,
            "input": safe_in,
            "output": safe_out,
            "metadata": {**safe_meta, "latency_ms": round(latency_ms, 2)},
        }
        if usage_details is not None:
            kwargs["usage_details"] = usage_details
        if model_parameters is not None:
            kwargs["model_parameters"] = model_parameters
        with lf.start_as_current_observation(**kwargs) as gen:
            trace_id = lf.get_current_trace_id()
            obs_id = getattr(gen, "id", None) or lf.get_current_observation_id()
            if trace_id and scores:
                for score_name, score_val in scores.items():
                    lf.create_score(
                        trace_id=trace_id,
                        observation_id=obs_id,
                        name=score_name,
                        value=float(score_val),
                        data_type="NUMERIC",
                    )
    except Exception:
        pass


def flush_langfuse() -> None:
    """Flush buffered OTel spans to Langfuse Cloud (mandatory in scripts and AWS Lambda)."""
    lf = get_langfuse_client()
    if lf is None:
        return
    try:
        lf.flush()
    except Exception:
        pass
