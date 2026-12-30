"""SentinelPulse Real-Time SMS Fraud & Spam Intelligence Gateway Endpoints."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections.abc import AsyncIterator
from typing import Any, Literal
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import DisputeRecord
from app.db.session import SessionLocal
from app.services.investigations import get_redis_pool
from app.services.trace_safety import (
    pseudonymize_telecom_identifier,
    resolve_telecom_hmac_key_id,
)
from app.telecom.drift_monitor import get_drift_monitor
from app.telecom.onnx_engine import (
    InferenceResult,
    InvalidMLSignalError,
    MLSignalStatus,
    OnnxInferenceEngine,
    compute_composite_score,
    evaluate_heuristics,
    get_inference_engine,
    redact_sms_pii,
    validate_ml_probability,
)
from app.telecom.telecom_metrics import export_prometheus_metrics, get_metrics_tracker
from app.telecom.velocity_store import get_velocity_store

logger = logging.getLogger(__name__)

router = APIRouter(tags=["telecom-intelligence"])
_background_tasks: set[asyncio.Task[Any]] = set()
_escalation_semaphore = asyncio.Semaphore(16)
MAX_TELECOM_SUBSCRIBERS = 250


def _mask_phone(phone: str) -> str:
    """Masks central digits of phone numbers for public dashboard display."""
    cleaned = phone.strip()
    if not cleaned or "***" in cleaned or "[REDACTED" in cleaned:
        return cleaned
    if "@" in cleaned:
        return redact_sms_pii(cleaned)
    if len(cleaned) <= 4:
        return "***"
    if len(cleaned) <= 8:
        return f"{cleaned[:2]}***{cleaned[-2:]}"
    return f"{cleaned[:4]}***{cleaned[-4:]}"


def _bound_redacted_message(redacted: str, max_len: int = 2000) -> tuple[str, bool]:
    """Bounds an already-redacted message to max_len without splitting a [REDACTED_*] token.

    Returns (bounded_text, message_truncated).
    """
    if len(redacted) <= max_len:
        return redacted, False
    clipped = redacted[:max_len]
    last_open = clipped.rfind("[")
    last_close = clipped.rfind("]")
    if last_open > last_close:
        clipped = clipped[:last_open].rstrip()
    return clipped, True


def _derive_telecom_customer_id(sender: str) -> str:
    """Derives a key-version-bound 128-bit (32-hex) HMAC-SHA256 pseudonymous customer_id."""
    key_id = resolve_telecom_hmac_key_id()
    digest = pseudonymize_telecom_identifier(sender, namespace="sender", length=32, key_id=key_id)
    return f"tel_{key_id}_{digest}"


def _assert_finite_json_value(value: Any, field_name: str) -> Any:
    """Rejects NaN/Infinity floats recursively before JSON or DB persistence."""
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        num = float(value)
        if not math.isfinite(num):
            raise ValueError(f"{field_name} contains non-finite numeric value")
        return value
    if isinstance(value, dict):
        return {k: _assert_finite_json_value(v, f"{field_name}.{k}") for k, v in value.items()}
    if isinstance(value, list):
        return [
            _assert_finite_json_value(item, f"{field_name}[{idx}]")
            for idx, item in enumerate(value)
        ]
    return value


def _sanitize_velocity_dict(velocity: dict[str, Any]) -> dict[str, Any]:
    """Redacts sensitive identifiers and rejects non-finite numeric values."""
    sanitized: dict[str, Any] = {}
    for key, val in velocity.items():
        if key in ("sender", "recipient") and isinstance(val, str):
            sanitized[key] = _mask_phone(val)
        elif isinstance(val, str):
            sanitized[key] = redact_sms_pii(val)
        elif isinstance(val, list):
            sanitized[key] = [
                redact_sms_pii(item)
                if isinstance(item, str)
                else _assert_finite_json_value(item, f"velocity.{key}")
                for item in val
            ]
        else:
            sanitized[key] = _assert_finite_json_value(val, f"velocity.{key}")
    return sanitized


# In-memory SSE subscriber queues for the real-time live dashboard
_subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
_subscribers_lock = asyncio.Lock()


async def broadcast_telecom_event(event: dict[str, Any]) -> None:
    """Dispatches a real-time event to all connected dashboard SSE streams."""
    _assert_finite_json_value(event, "sse_event")
    if not _subscribers:
        return
    async with _subscribers_lock:
        active_subs = list(_subscribers)

    for q in active_subs:
        try:
            q.put_nowait(event)
        except asyncio.QueueFull:
            pass


class TelecomClassifyRequest(BaseModel):
    sender: str = Field(
        ...,
        min_length=1,
        max_length=64,
        description="Originating phone number (E.164 format, e.g. +15551234567)",
    )
    recipient: str = Field(
        ...,
        min_length=1,
        max_length=64,
        description="Destination phone number (E.164 format)",
    )
    message: str = Field(
        ...,
        min_length=1,
        max_length=2000,
        description=(
            "Reassembled / provider-aggregated SMS or text classification payload "
            "(application-level Unicode character limit; not a raw GSM-7/UCS-2 PDU segment cap)"
        ),
    )
    ip: str | None = Field(
        default=None,
        max_length=64,
        description="Originating client or carrier gateway IP",
    )
    carrier: str | None = Field(
        default=None,
        max_length=64,
        description="Originating network carrier",
    )
    escalate: bool = Field(
        default=False,
        description="Automatically escalate FLAG/BLOCK verdicts to a SentinelFlow dispute",
    )


class TelecomClassifyResponse(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    verdict: Literal["ALLOW", "BLOCK", "FLAG"]
    fraud_score: float
    latency_ms: float
    signals: list[str]
    velocity: dict[str, Any]
    model_version: str
    escalated_dispute_id: str | None = None
    escalated_dispute_url: str | None = None
    message_truncated: bool = Field(
        default=False,
        description=(
            "True when PII redaction expanded the message past 2000 characters "
            "and trailing redacted text was bounded"
        ),
    )
    ml_signal_status: MLSignalStatus = Field(
        default="valid",
        description="Explicit ML inference signal status: valid, invalid, unavailable, or degraded",
    )
    ml_signal_valid: bool = Field(
        default=True,
        description="True only when ONNX probability is finite, bounded in [0.0, 1.0], and active",
    )


class TelecomEscalateRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    sender: str = Field(..., min_length=1, max_length=64, description="Originating phone number")
    recipient: str = Field(..., min_length=1, max_length=64, description="Destination phone number")
    message: str = Field(
        ...,
        min_length=1,
        max_length=2000,
        description=(
            "Reassembled / provider-aggregated SMS or text classification payload "
            "(application-level Unicode character limit; not a raw GSM-7/UCS-2 PDU segment cap)"
        ),
    )
    carrier: str | None = Field(default=None, max_length=64, description="Network carrier")
    verdict: Literal["ALLOW", "BLOCK", "FLAG"] = Field(..., description="Classification verdict")
    fraud_score: float = Field(..., description="Computed composite fraud score")
    signals: list[str] = Field(default_factory=list, description="Triggered fraud signals")
    velocity: dict[str, Any] = Field(default_factory=dict, description="Velocity signals")
    event_id: str | None = Field(default=None, max_length=64, description="Telecom feed event ID")
    message_truncated: bool = Field(
        default=False,
        description="True if the message was truncated after PII redaction before escalation",
    )


class TelecomEscalateResponse(BaseModel):
    dispute_id: str
    case_code: str
    dispute_url: str
    status: str


class TelecomBatchRequest(BaseModel):
    events: list[TelecomClassifyRequest] = Field(..., min_length=1, max_length=500)


class TelecomBatchResponse(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    total_processed: int
    batch_latency_ms: float
    results: list[TelecomClassifyResponse]


class TelecomHealthResponse(BaseModel):
    """Runtime reliability and telemetry state for the SentinelPulse telecom gateway."""

    model_config = ConfigDict(allow_inf_nan=False)

    status: Literal["healthy", "degraded"]
    model_sha256: str
    model_version: str = "1.0.0"
    velocity_backend: Literal["redis", "local_memory_fallback"]
    velocity_degraded_mode: bool
    circuit_cooldown_seconds: float
    cooldown_remaining_seconds: float
    intra_op_num_threads: int
    inter_op_num_threads: int
    graph_optimization_level: str
    ml_engine_status: Literal["healthy", "unavailable", "degraded"] = "healthy"
    ml_circuit_open: bool = False


async def _create_escalated_dispute(
    session: AsyncSession,
    *,
    dispute_id: str | None = None,
    case_code: str | None = None,
    sender: str,
    recipient: str,
    message: str,
    carrier: str | None,
    verdict: str,
    fraud_score: float,
    signals: list[str],
    velocity: dict[str, Any],
    event_id: str | None = None,
    customer_id: str | None = None,
    message_truncated: bool = False,
) -> DisputeRecord:
    if (
        isinstance(fraud_score, bool)
        or not math.isfinite(float(fraud_score))
        or fraud_score < 0.0
        or fraud_score > 1.0
    ):
        raise ValueError("escalated dispute fraud_score must be finite and within [0.0, 1.0]")
    safe_score = round(float(fraud_score), 4)
    assigned_code = case_code or f"TEL-{uuid4().hex[:8].upper()}"
    assigned_id = dispute_id or str(uuid4())
    masked_sender = _mask_phone(sender)
    masked_recipient = _mask_phone(recipient)
    safe_message, local_truncated = _bound_redacted_message(redact_sms_pii(message))
    effective_truncated = bool(
        message_truncated or local_truncated or get_metrics_tracker().is_event_truncated(event_id)
    )
    safe_carrier = redact_sms_pii(carrier) if carrier else None
    safe_signals = [redact_sms_pii(str(s)) for s in signals]
    safe_velocity = _sanitize_velocity_dict(velocity)
    resolved_customer_id = customer_id or _derive_telecom_customer_id(sender)
    title = f"SMS Anomaly: {masked_sender} -> {masked_recipient} ({verdict})"
    truncation_note = "true (bounded to 2000 chars)" if effective_truncated else "false"
    narrative = (
        f"SentinelPulse Telecom Gateway Anomaly Alert:\n"
        f"Verdict: {verdict}\n"
        f"Fraud Score: {safe_score}\n"
        f"Sender: {masked_sender}\n"
        f"Recipient: {masked_recipient}\n"
        f"Carrier: {safe_carrier or 'Unknown'}\n"
        f"Signals: {', '.join(safe_signals) if safe_signals else 'None'}\n"
        f"Message Content: {safe_message}\n"
        f"Message Truncated After Redaction: {truncation_note}\n"
        f"Velocity Details: {json.dumps(safe_velocity, allow_nan=False)}"
    )
    dispute = DisputeRecord(
        id=assigned_id,
        case_code=assigned_code,
        title=title,
        narrative=narrative,
        customer_id=resolved_customer_id,
        merchant_id=(
            f"carrier_{safe_carrier.lower().replace(' ', '_')}"
            if safe_carrier
            else "carrier_unknown"
        ),
        amount=0.0,
        currency="USD",
        status="open",
        attributes={
            "source": "sentinelpulse",
            "telecom_anomaly": True,
            "verdict": verdict,
            "fraud_score": safe_score,
            "signals": safe_signals,
            "carrier": safe_carrier,
            "velocity": safe_velocity,
            "event_id": event_id,
            "message_truncated": effective_truncated,
            "tags": ["telecom_anomaly", verdict.lower(), "sentinelpulse"],
        },
    )
    session.add(dispute)
    await session.commit()
    await session.refresh(dispute)
    return dispute


async def _persist_escalated_dispute(
    *,
    dispute_id: str,
    case_code: str,
    sender: str,
    recipient: str,
    message: str,
    carrier: str | None,
    verdict: str,
    fraud_score: float,
    signals: list[str],
    velocity: dict[str, Any],
    event_id: str | None = None,
    customer_id: str | None = None,
    message_truncated: bool = False,
) -> None:
    """Background task to commit escalated dispute record with retry resilience."""
    async with _escalation_semaphore:
        for attempt in range(3):
            try:
                async with SessionLocal() as db_session:
                    await _create_escalated_dispute(
                        db_session,
                        dispute_id=dispute_id,
                        case_code=case_code,
                        sender=sender,
                        recipient=recipient,
                        message=message,
                        carrier=carrier,
                        verdict=verdict,
                        fraud_score=fraud_score,
                        signals=signals,
                        velocity=velocity,
                        event_id=event_id,
                        customer_id=customer_id,
                        message_truncated=message_truncated,
                    )
                return
            except Exception as exc:
                if attempt == 2:
                    logger.error(
                        "Failed to persist background escalated dispute %s after 3 attempts: %s",
                        dispute_id,
                        redact_sms_pii(str(exc)),
                    )
                else:
                    await asyncio.sleep(0.05 * (attempt + 1))


async def _drain_background_tasks() -> None:
    if _background_tasks:
        await asyncio.gather(*list(_background_tasks), return_exceptions=True)


def _spawn_escalation_task(
    *,
    dispute_id: str,
    case_code: str,
    sender: str,
    recipient: str,
    message: str,
    carrier: str | None,
    verdict: str,
    fraud_score: float,
    signals: list[str],
    velocity: dict[str, Any],
    event_id: str | None = None,
    background_tasks: BackgroundTasks | None = None,
    message_truncated: bool = False,
) -> asyncio.Task[None]:
    masked_sender = _mask_phone(sender)
    masked_recipient = _mask_phone(recipient)
    safe_message, local_truncated = _bound_redacted_message(redact_sms_pii(message))
    effective_truncated = bool(message_truncated or local_truncated)
    safe_carrier = redact_sms_pii(carrier) if carrier else None
    safe_signals = [redact_sms_pii(str(s)) for s in signals]
    safe_velocity = _sanitize_velocity_dict(velocity)
    customer_id = _derive_telecom_customer_id(sender)

    async def _durable_escalate_wrapper() -> None:
        enqueued_durable = False
        try:
            pool = await get_redis_pool()
            if pool is not None and type(pool).__module__.startswith("arq"):
                payload = {
                    "dispute_id": dispute_id,
                    "case_code": case_code,
                    "sender": masked_sender,
                    "recipient": masked_recipient,
                    "message": safe_message,
                    "carrier": safe_carrier,
                    "verdict": verdict,
                    "fraud_score": fraud_score,
                    "signals": safe_signals,
                    "velocity": safe_velocity,
                    "event_id": event_id,
                    "customer_id": customer_id,
                    "message_truncated": effective_truncated,
                }
                job = await pool.enqueue_job(
                    "persist_escalated_dispute_job",
                    payload,
                    _job_id=f"esc_{dispute_id}",
                )
                if job is not None:
                    enqueued_durable = True
                    logger.info("Enqueued durable arq escalation job: esc_%s", dispute_id)
                    return
        except Exception as exc:
            logger.warning(
                "Redis pool enqueue failed for escalation job esc_%s (%s); "
                "falling back to in-process execution",
                dispute_id,
                redact_sms_pii(str(exc)),
            )

        if not enqueued_durable:
            await _persist_escalated_dispute(
                dispute_id=dispute_id,
                case_code=case_code,
                sender=masked_sender,
                recipient=masked_recipient,
                message=safe_message,
                carrier=safe_carrier,
                verdict=verdict,
                fraud_score=fraud_score,
                signals=safe_signals,
                velocity=safe_velocity,
                event_id=event_id,
                customer_id=customer_id,
                message_truncated=effective_truncated,
            )

    bg_task = asyncio.create_task(_durable_escalate_wrapper())
    _background_tasks.add(bg_task)
    bg_task.add_done_callback(_background_tasks.discard)
    if background_tasks is not None:
        background_tasks.add_task(_drain_background_tasks)
    return bg_task


class _UnavailableInferenceEngine:
    """Stateless degraded-mode adapter used by telecom HTTP routes when ONNX init fails."""

    model_sha256: str = ""
    intra_op_num_threads: int = 1
    inter_op_num_threads: int = 1
    graph_optimization_level: str = "UNAVAILABLE"
    session: Any = None
    _session: Any = None
    _circuit_open: bool = False

    def __init__(self, reason: str = "onnx_init_failed") -> None:
        self._reason = redact_sms_pii(reason)

    def predict(self, text: str) -> InferenceResult:
        t_start = time.perf_counter()
        heuristic_score, base_signals = evaluate_heuristics(text)
        latency_ms = (time.perf_counter() - t_start) * 1000.0
        return OnnxInferenceEngine._build_inference_result(
            heuristic_score=heuristic_score,
            base_signals=base_signals,
            onnx_prob=None,
            ml_signal_status="unavailable",
            ml_error_reason=self._reason,
            latency_ms=latency_ms,
        )

    def predict_batch(self, texts: list[str]) -> list[InferenceResult]:
        return [self.predict(text) for text in texts]


def _resolve_telecom_engine() -> Any:
    """Returns the live ONNX engine or a stateless unavailable adapter if init failed."""
    try:
        return get_inference_engine()
    except Exception as err:
        safe_err = redact_sms_pii(str(err))
        logger.warning("ONNX inference engine unavailable for telecom request: %s", safe_err)
        return _UnavailableInferenceEngine(reason="onnx_init_failed")


async def _process_single_message(
    req: TelecomClassifyRequest,
    event_id: str | None = None,
    background_tasks: BackgroundTasks | None = None,
    precomputed_inference: InferenceResult | None = None,
) -> TelecomClassifyResponse:
    """Executes the dual-layer detection pipeline (velocity counters + ONNX inference)."""
    t_start = time.perf_counter()
    eid = event_id or f"evt_{uuid4().hex[:10]}"

    engine = _resolve_telecom_engine()
    velocity_store = get_velocity_store()
    metrics = get_metrics_tracker()
    drift = get_drift_monitor()

    # 1. Feature Store / Sliding-window velocity lookup across dimensions
    velocity_metrics = await velocity_store.record_and_evaluate(
        sender=req.sender,
        ip=req.ip,
        carrier=req.carrier,
        message=req.message,
    )

    # 2. Heuristic + ONNX Runtime ML classification
    inference_result = (
        precomputed_inference if precomputed_inference is not None else engine.predict(req.message)
    )

    # Validate ML signal integrity at the gateway boundary so invalid or failed ML outputs
    # never silently look like a valid 0.0 benign classification.
    raw_status = getattr(inference_result, "ml_signal_status", "valid")
    ml_error_reason: str | None = getattr(inference_result, "ml_error_reason", None)
    safe_onnx_prob: float | None = None
    effective_ml_status: MLSignalStatus
    if raw_status == "valid":
        try:
            safe_onnx_prob = validate_ml_probability(inference_result.onnx_probability)
            effective_ml_status = "valid"
        except InvalidMLSignalError as err:
            effective_ml_status = "invalid"
            ml_error_reason = redact_sms_pii(str(err))
    elif raw_status == "invalid":
        effective_ml_status = "invalid"
    elif raw_status == "unavailable":
        effective_ml_status = "unavailable"
    elif raw_status == "degraded":
        effective_ml_status = "degraded"
    else:
        effective_ml_status = "invalid"
        ml_error_reason = "unknown_ml_signal_status"

    ml_signal_valid = effective_ml_status == "valid" and safe_onnx_prob is not None

    # 3. Composite score calculation via deterministic piecewise formulation (with degraded floor)
    composite_score = compute_composite_score(
        heuristic_score=inference_result.heuristic_score,
        onnx_probability=safe_onnx_prob,
        velocity_score=velocity_metrics.risk_contribution,
        ml_signal_status=effective_ml_status,
    )

    # Combine signals from both layers without leaving misleading benign ML labels when degraded
    combined_signals = list(dict.fromkeys(inference_result.signals + velocity_metrics.signals))
    if not ml_signal_valid:
        combined_signals = [
            sig
            for sig in combined_signals
            if sig
            not in {
                "ML:BENIGN_CLASSIFICATION",
                "ML:ELEVATED_FRAUD_PROBABILITY",
                "ML:HIGH_FRAUD_PROBABILITY",
            }
        ]
        fallback_signal_tag = {
            "unavailable": "ML:ENGINE_UNAVAILABLE",
            "invalid": "ML:SIGNAL_INVALID",
            "degraded": "ML:DEGRADED_MODE",
        }[effective_ml_status]
        if fallback_signal_tag not in combined_signals:
            combined_signals.append(fallback_signal_tag)

    # 4. Final policy verdict
    if composite_score >= 0.75:
        verdict: Literal["ALLOW", "BLOCK", "FLAG"] = "BLOCK"
    elif composite_score >= 0.40:
        verdict = "FLAG"
    else:
        verdict = "ALLOW"

    # 5. Redact PII & mask phone numbers for telemetry, audit logging, and public live dashboard.
    #    Executed synchronously inside _process_single_message() internal timer (t_start..t_end,
    #    returned as response latency_ms; Boundary A internal processing, excluding HTTP/FastAPI
    #    middleware, Pydantic validation/serialization, and post-t_end JsonFormatter audit logging).
    safe_message, message_truncated = _bound_redacted_message(redact_sms_pii(req.message))
    masked_sender = _mask_phone(req.sender)
    masked_recipient = _mask_phone(req.recipient)
    safe_carrier = redact_sms_pii(velocity_metrics.carrier)
    triggered_rules = [sig for sig in combined_signals if sig.startswith("RULE:")]
    rounded_composite = round(composite_score, 4)
    drift.record_observation(req.message, composite_score)

    t_end = time.perf_counter()
    total_latency_ms = round((t_end - t_start) * 1000.0, 3)

    if not ml_signal_valid:
        logger.warning(
            "telecom_ml_signal_degraded event_id=%s ml_signal_status=%s "
            "reason=%s verdict=%s composite_score=%.4f",
            eid,
            effective_ml_status,
            ml_error_reason or effective_ml_status,
            verdict,
            rounded_composite,
            extra={
                "event": "telecom_ml_signal_degraded",
                "event_id": eid,
                "ml_signal_status": effective_ml_status,
                "ml_error_reason": ml_error_reason or effective_ml_status,
                "verdict": verdict,
                "composite_score": rounded_composite,
            },
        )

    logger.info(
        "telecom_decision_audit event_id=%s verdict=%s composite_score=%.4f",
        eid,
        verdict,
        rounded_composite,
        extra={
            "event": "telecom_decision_audit",
            "event_id": eid,
            "model_sha256": getattr(engine, "model_sha256", ""),
            "onnx_probability": round(safe_onnx_prob, 4) if safe_onnx_prob is not None else None,
            "ml_signal_status": effective_ml_status,
            "ml_signal_valid": ml_signal_valid,
            "ml_error_reason": ml_error_reason,
            "heuristic_score": round(inference_result.heuristic_score, 4),
            "triggered_rules": triggered_rules,
            "velocity_score": round(velocity_metrics.risk_contribution, 4),
            "composite_score": rounded_composite,
            "verdict": verdict,
            "latency_ms": total_latency_ms,
            "redacted_preview": safe_message,
            "message_truncated": message_truncated,
        },
    )

    metrics.record_event(
        event_id=eid,
        sender=masked_sender,
        recipient=masked_recipient,
        message=safe_message,
        verdict=verdict,
        fraud_score=composite_score,
        latency_ms=total_latency_ms,
        signals=combined_signals,
        carrier=safe_carrier,
        onnx_latency_ms=inference_result.latency_ms,
        message_truncated=message_truncated,
        ml_signal_status=effective_ml_status,
    )

    velocity_dict = {
        "velocity_10s": velocity_metrics.velocity_10s,
        "velocity_60s": velocity_metrics.velocity_60s,
        "velocity_1h": velocity_metrics.velocity_1h,
        "carrier": safe_carrier,
        "carrier_risk": velocity_metrics.carrier_risk,
        "ip_count_60s": velocity_metrics.ip_count_60s,
    }

    escalated_dispute_id: str | None = None
    escalated_dispute_url: str | None = None
    if req.escalate and verdict in ("FLAG", "BLOCK"):
        new_dispute_id = str(uuid4())
        new_case_code = f"TEL-{uuid4().hex[:8].upper()}"
        escalated_dispute_id = new_dispute_id
        escalated_dispute_url = f"/disputes/{new_dispute_id}"
        _spawn_escalation_task(
            dispute_id=new_dispute_id,
            case_code=new_case_code,
            sender=req.sender,
            recipient=req.recipient,
            message=req.message,
            carrier=velocity_metrics.carrier,
            verdict=verdict,
            fraud_score=round(composite_score, 4),
            signals=combined_signals,
            velocity=velocity_dict,
            event_id=eid,
            background_tasks=background_tasks,
            message_truncated=message_truncated,
        )

    response_payload = TelecomClassifyResponse(
        verdict=verdict,
        fraud_score=round(composite_score, 4),
        latency_ms=total_latency_ms,
        signals=combined_signals,
        velocity=velocity_dict,
        model_version=inference_result.model_version,
        escalated_dispute_id=escalated_dispute_id,
        escalated_dispute_url=escalated_dispute_url,
        message_truncated=message_truncated,
        ml_signal_status=effective_ml_status,
        ml_signal_valid=ml_signal_valid,
    )

    # 6. Stream live event to connected frontend dashboard (with PII redacted) if subscribers active
    if _subscribers:
        stream_payload = {
            "id": eid,
            "timestamp": time.time(),
            "sender": masked_sender,
            "recipient": masked_recipient,
            "message": safe_message,
            "verdict": verdict,
            "fraud_score": round(composite_score, 4),
            "latency_ms": total_latency_ms,
            "signals": combined_signals,
            "carrier": safe_carrier,
            "velocity": velocity_dict,
            "escalated_dispute_id": escalated_dispute_id,
            "escalated_dispute_url": escalated_dispute_url,
            "message_truncated": message_truncated,
            "ml_signal_status": effective_ml_status,
            "ml_signal_valid": ml_signal_valid,
        }
        await broadcast_telecom_event(stream_payload)

    return response_payload


@router.post("/telecom/classify", response_model=TelecomClassifyResponse)
async def classify_telecom_message(
    request: TelecomClassifyRequest,
    background_tasks: BackgroundTasks,
) -> TelecomClassifyResponse:
    """Synchronous telecom fraud/smishing classification gateway.

    Original route documentation stated an architectural ``<15ms p95`` latency
    target; end-to-end HTTP ``<15ms`` performance is not yet consistently
    demonstrated under caller-observed HTTP timing. Response ``latency_ms``
    measures internal ``_process_single_message()`` execution (including the
    AI-18 ``evaluate_heuristics()`` ``<15ms`` ReDoS guard at 2,000 characters),
    excluding HTTP transport, FastAPI/Pydantic I/O, and live Redis network RTT.
    """
    return await _process_single_message(request, background_tasks=background_tasks)


@router.post("/telecom/escalate", response_model=TelecomEscalateResponse)
async def escalate_telecom_anomaly(request: TelecomEscalateRequest) -> TelecomEscalateResponse:
    """Escalates a telecom anomaly to a SentinelFlow dispute for LangGraph investigation."""
    async with SessionLocal() as session:
        dispute = await _create_escalated_dispute(
            session,
            sender=request.sender,
            recipient=request.recipient,
            message=request.message,
            carrier=request.carrier,
            verdict=request.verdict,
            fraud_score=request.fraud_score,
            signals=request.signals,
            velocity=request.velocity,
            event_id=request.event_id,
            message_truncated=request.message_truncated,
        )
        safe_preview, preview_truncated = _bound_redacted_message(redact_sms_pii(request.message))
        effective_truncated = bool(dispute.attributes.get("message_truncated") or preview_truncated)
        logger.info(
            "telecom_escalation_audit dispute_id=%s case_code=%s verdict=%s",
            dispute.id,
            dispute.case_code,
            request.verdict,
            extra={
                "event": "telecom_escalation_audit",
                "dispute_id": dispute.id,
                "case_code": dispute.case_code,
                "event_id": request.event_id,
                "verdict": request.verdict,
                "fraud_score": round(request.fraud_score, 4),
                "redacted_preview": safe_preview,
                "message_truncated": effective_truncated,
            },
        )
        return TelecomEscalateResponse(
            dispute_id=dispute.id,
            case_code=dispute.case_code,
            dispute_url=f"/disputes/{dispute.id}",
            status=dispute.status,
        )


_WARMUP_EVENTS: tuple[tuple[str, str, str, str, float], ...] = (
    (
        "+14155552601",
        "+14155559801",
        "Verizon Wireless",
        "Carrier security code: 492018. Valid for 5 minutes. Do not share this code.",
        0.05,
    ),
    (
        "+14155552602",
        "+14155559802",
        "AT&T Mobility",
        "Your appointment with Dr. Chen is confirmed for tomorrow at 10:30 AM.",
        0.08,
    ),
    (
        "+14155552603",
        "+14155559803",
        "T-Mobile USA",
        "Your pharmacy order #84920 is ready for pickup at Main St.",
        0.12,
    ),
    (
        "+14155552604",
        "+14155559804",
        "Verizon Wireless",
        "Flight UA492 boarding begins at Gate B14 in 30 minutes. Safe travels!",
        0.04,
    ),
    (
        "+14155552605",
        "+14155559805",
        "AT&T Mobility",
        "Your one-time login passcode is 773910. Never share this code with anyone.",
        0.06,
    ),
    (
        "+14155552606",
        "+14155559806",
        "T-Mobile USA",
        "Reminder: Your monthly utility statement is available in the customer portal.",
        0.14,
    ),
    (
        "+14155552607",
        "+14155559807",
        "Verizon Wireless",
        "Hi Alex, let us meet at the coffee shop on 4th Street around 2:15 PM today.",
        0.09,
    ),
    (
        "+14155552608",
        "+14155559808",
        "AT&T Mobility",
        "Your grocery delivery driver is 5 minutes away with your fresh produce order.",
        0.07,
    ),
    (
        "+14155552609",
        "+14155559809",
        "T-Mobile USA",
        "Direct deposit of $1,840.00 has been posted to your checking account today.",
        0.11,
    ),
    (
        "+14155552610",
        "+14155559810",
        "Verizon Wireless",
        "Security notice: Two-factor authentication code 918273 requested on web login.",
        0.13,
    ),
    (
        "+14155552611",
        "+14155559811",
        "AT&T Mobility",
        "Your library hold for Designing Data-Intensive Applications is ready for pickup.",
        0.05,
    ),
    (
        "+14155552612",
        "+14155559812",
        "T-Mobile USA",
        "Thank you for visiting City Dental Clinic. Your receipt has been emailed to you.",
        0.04,
    ),
    (
        "+14155552613",
        "+14155559813",
        "Verizon Wireless",
        "Your rideshare driver Marcus is arriving now in a silver Toyota Camry.",
        0.08,
    ),
    (
        "+14155552614",
        "+14155559814",
        "AT&T Mobility",
        "Order #39201 has shipped via UPS Ground. Estimated delivery is Thursday.",
        0.06,
    ),
    (
        "+14155552615",
        "+14155559815",
        "T-Mobile USA",
        "Your table for 4 at Bistro Verde is reserved for Friday at 7:00 PM.",
        0.10,
    ),
    (
        "+14155552616",
        "+14155559816",
        "Verizon Wireless",
        "Verification code 661209 for your healthcare patient portal sign-in.",
        0.07,
    ),
    (
        "+14155552617",
        "+14155559817",
        "AT&T Mobility",
        "Friendly reminder: Dental cleaning scheduled for Monday at 9:00 AM.",
        0.09,
    ),
    (
        "+14155552618",
        "+14155559818",
        "T-Mobile USA",
        "Your monthly cloud storage subscription ($2.99) was renewed automatically.",
        0.12,
    ),
    (
        "+14155552619",
        "+14155559819",
        "Verizon Wireless",
        "Gate change notice: Flight DL204 will now depart from Gate C9 at 4:45 PM.",
        0.08,
    ),
    (
        "+14155552620",
        "+14155559820",
        "AT&T Mobility",
        "Hi Mom, just landed safely in Chicago! Will call you once I get to the hotel.",
        0.05,
    ),
    (
        "+14155552621",
        "+14155559821",
        "T-Mobile USA",
        "Your dry cleaning order (4 items) is ready for pickup at Express Cleaners.",
        0.11,
    ),
    (
        "+14155552622",
        "+14155559822",
        "Verizon Wireless",
        "Passcode 309481: Use this code to confirm your wire transfer beneficiary.",
        0.07,
    ),
    (
        "+14155552623",
        "+14155559823",
        "AT&T Mobility",
        "Weather Advisory: Light rain expected in San Francisco this evening.",
        0.09,
    ),
    (
        "+14155552624",
        "+14155559824",
        "T-Mobile USA",
        "Your vehicle service is complete. Total balance due at pickup is $84.50.",
        0.06,
    ),
    (
        "+14155552625",
        "+14155559825",
        "Verizon Wireless",
        "Team lunch moved to 12:30 PM in Conference Room B. See you there!",
        0.08,
    ),
    (
        "+14155552626",
        "+14155559826",
        "AT&T Mobility",
        "Your fitness class reservation at Core Studio starts in 45 minutes.",
        0.10,
    ),
    (
        "+14155552627",
        "+14155559827",
        "T-Mobile USA",
        "Package delivered: Your parcel was left near the front porch at 1:14 PM.",
        0.05,
    ),
    (
        "+14155552628",
        "+14155559828",
        "Verizon Wireless",
        "Auth code: 558291 for workspace SSO login. Expires in 10 minutes.",
        0.07,
    ),
    (
        "+14155552629",
        "+14155559829",
        "AT&T Mobility",
        "School district notice: Early dismissal tomorrow at 1:30 PM for staff training.",
        0.06,
    ),
    (
        "+14155552630",
        "+14155559830",
        "T-Mobile USA",
        "Your pet grooming appointment for Bella is confirmed for Saturday at 11 AM.",
        0.09,
    ),
    (
        "+14155552631",
        "+14155559831",
        "Verizon Wireless",
        "Autopay confirmation: $65.00 wireless plan payment processed successfully.",
        0.08,
    ),
    (
        "+14155552632",
        "+14155559832",
        "AT&T Mobility",
        "Thanks for dining at Harbor Grill! Reply 1-5 to rate your experience tonight.",
        0.04,
    ),
    (
        "+15550001231",
        "+14155559833",
        "TextNow",
        (
            "URGENT: Chase Bank alert. Account suspended! Verify immediately at "
            "http://bit.ly/chase-verify-now to restore access now."
        ),
        0.89,
    ),
    (
        "+14155552634",
        "+14155559834",
        "T-Mobile USA",
        "Your hardware store curbside pickup order #1104 is ready in Spot 3.",
        0.11,
    ),
    (
        "+14155552635",
        "+14155559835",
        "Verizon Wireless",
        "Two-step verification code: 882104. Do not share this code with support.",
        0.06,
    ),
    (
        "+15550001232",
        "+14155559836",
        "Bandwidth.com",
        (
            "USPS Alert: Package 928301 held due to incomplete address. Pay $1.99 "
            "customs fee now at https://usps-redelivery-lookup.example/track"
        ),
        0.58,
    ),
    (
        "+14155552637",
        "+14155559837",
        "AT&T Mobility",
        "Your electric vehicle charging session at Station #14 has completed.",
        0.07,
    ),
    (
        "+14155552638",
        "+14155559838",
        "T-Mobile USA",
        "Ticket confirmation: 2 seats for Symphony Night on Friday, Row G Seats 12-13.",
        0.08,
    ),
    (
        "+15550001234",
        "+14155559839",
        "TextNow",
        (
            "IRS FINAL NOTICE: Federal arrest warrant issued for delinquent taxes. "
            "Call or verify immediately at http://bit.ly/irs-pay"
        ),
        0.93,
    ),
    (
        "+14155552640",
        "+14155559840",
        "Verizon Wireless",
        "Your morning coffee order (#412) is ready at the mobile pickup counter.",
        0.05,
    ),
)

_warmup_seeded: bool = False


def seed_telecom_warmup(force: bool = False) -> None:
    """Pre-warms ONNX/regex paths and records isolated warmup diagnostics (never live metrics)."""
    global _warmup_seeded
    metrics = get_metrics_tracker()
    summary = metrics.get_summary()
    if not force and (_warmup_seeded or summary["warmup_event_count"] > 0):
        _warmup_seeded = True
        return

    engine = get_inference_engine()
    _warmup_seeded = True
    for idx, (sender, recipient, carrier, message, calibrated_score) in enumerate(_WARMUP_EVENTS):
        t0 = time.perf_counter()
        safe_message = redact_sms_pii(message)
        inf_res = engine.predict(message)
        measured_latency_ms = max(0.01, round((time.perf_counter() - t0) * 1000.0, 3))
        score = calibrated_score
        verdict: Literal["ALLOW", "BLOCK", "FLAG"] = (
            "BLOCK" if score >= 0.75 else ("FLAG" if score >= 0.40 else "ALLOW")
        )
        metrics.record_event(
            event_id=f"evt_warmup_{idx + 1:02d}",
            sender=_mask_phone(sender),
            recipient=_mask_phone(recipient),
            message=safe_message,
            verdict=verdict,
            fraud_score=round(score, 4),
            latency_ms=measured_latency_ms,
            signals=inf_res.signals,
            carrier=carrier.lower(),
            onnx_latency_ms=max(0.025, round(inf_res.latency_ms, 3)),
            ml_signal_status=getattr(inf_res, "ml_signal_status", "valid"),
            is_warmup=True,
        )


def _safe_seed_telecom_warmup() -> None:
    """Runs warmup opportunistically on read endpoints without crashing if ONNX is unavailable."""
    try:
        seed_telecom_warmup()
    except Exception as err:
        logger.warning(
            "Skipping telecom warmup because ONNX engine is unavailable: %s",
            redact_sms_pii(str(err)),
        )


@router.post("/telecom/events/batch", response_model=TelecomBatchResponse)
async def batch_classify_telecom_messages(
    request: TelecomBatchRequest,
    background_tasks: BackgroundTasks,
) -> TelecomBatchResponse:
    """High-throughput batch ingestion endpoint using vectorized ONNX CPU inference."""
    t_batch_start = time.perf_counter()

    engine = _resolve_telecom_engine()
    event_messages = [item.message for item in request.events]
    if len(event_messages) >= 16:
        batch_inferences = await asyncio.to_thread(
            engine.predict_batch,
            event_messages,
        )
    else:
        batch_inferences = engine.predict_batch(event_messages)
    sem = asyncio.Semaphore(50)

    async def _bounded_classify(
        item: TelecomClassifyRequest,
        inf_res: InferenceResult,
    ) -> TelecomClassifyResponse:
        async with sem:
            return await _process_single_message(
                item,
                background_tasks=background_tasks,
                precomputed_inference=inf_res,
            )

    results = list(
        await asyncio.gather(
            *[
                _bounded_classify(item, inf_res)
                for item, inf_res in zip(request.events, batch_inferences, strict=False)
            ]
        )
    )

    batch_latency = round((time.perf_counter() - t_batch_start) * 1000.0, 2)
    return TelecomBatchResponse(
        total_processed=len(results),
        batch_latency_ms=batch_latency,
        results=results,
    )


def _resolve_ml_engine_health(
    engine: Any,
) -> tuple[Literal["healthy", "unavailable", "degraded"], bool]:
    """Determines ML engine readiness and circuit-breaker state for health/metrics endpoints."""
    has_session_attrs = hasattr(engine, "_session") or hasattr(engine, "session")
    active_session = (
        getattr(engine, "_session", None)
        if getattr(engine, "_session", None) is not None
        else getattr(engine, "session", None)
    )
    ml_circuit_open = bool(getattr(engine, "_circuit_open", False))
    if has_session_attrs and active_session is None:
        return "unavailable", ml_circuit_open
    if ml_circuit_open:
        return "degraded", True
    return "healthy", False


@router.get("/telecom/health", response_model=TelecomHealthResponse)
async def get_telecom_health() -> TelecomHealthResponse:
    """Returns ONNX session integrity/threading metadata and Redis circuit-breaker telemetry."""
    engine = _resolve_telecom_engine()
    velocity_status = get_velocity_store().get_status()
    velocity_degraded = bool(velocity_status["velocity_degraded_mode"])
    ml_engine_status, ml_circuit_open = _resolve_ml_engine_health(engine)
    degraded = velocity_degraded or ml_engine_status != "healthy"
    return TelecomHealthResponse(
        status="degraded" if degraded else "healthy",
        model_sha256=getattr(engine, "model_sha256", ""),
        model_version="1.0.0",
        velocity_backend=velocity_status["velocity_backend"],
        velocity_degraded_mode=velocity_degraded,
        circuit_cooldown_seconds=float(velocity_status["circuit_cooldown_seconds"]),
        cooldown_remaining_seconds=float(velocity_status["cooldown_remaining_seconds"]),
        intra_op_num_threads=getattr(engine, "intra_op_num_threads", 1),
        inter_op_num_threads=getattr(engine, "inter_op_num_threads", 1),
        graph_optimization_level=str(getattr(engine, "graph_optimization_level", "ORT_ENABLE_ALL")),
        ml_engine_status=ml_engine_status,
        ml_circuit_open=ml_circuit_open,
    )


@router.get("/telecom/metrics/summary")
async def get_telecom_metrics_summary() -> dict[str, Any]:
    """Returns rolling real-time telemetry: throughput (EPS), p50/p95/p99 latency, fraud rates."""
    _safe_seed_telecom_warmup()
    summary = get_metrics_tracker().get_summary()
    engine = _resolve_telecom_engine()
    velocity_status = get_velocity_store().get_status()
    ml_engine_status, ml_circuit_open = _resolve_ml_engine_health(engine)
    summary["model_sha256"] = getattr(engine, "model_sha256", "")
    summary["velocity_backend"] = velocity_status["velocity_backend"]
    summary["velocity_degraded_mode"] = velocity_status["velocity_degraded_mode"]
    summary["ml_engine_status"] = ml_engine_status
    summary["ml_circuit_open"] = ml_circuit_open
    summary["onnx_session"] = {
        "intra_op_num_threads": getattr(engine, "intra_op_num_threads", 1),
        "inter_op_num_threads": getattr(engine, "inter_op_num_threads", 1),
        "graph_optimization_level": str(
            getattr(engine, "graph_optimization_level", "ORT_ENABLE_ALL")
        ),
    }
    return summary


@router.get("/telecom/drift")
async def get_telecom_drift_status() -> dict[str, Any]:
    """Returns Kolmogorov-Smirnov and Population Stability Index (PSI) drift reports."""
    report = await get_drift_monitor().a_evaluate_drift()
    return {
        "status": report.status,
        "ks_statistic": report.ks_statistic,
        "ks_p_value": report.ks_p_value,
        "ks_drift_detected": report.ks_drift_detected,
        "psi_score": report.psi_score,
        "psi_status": report.psi_status,
        "sample_count": report.sample_count,
        "baseline_sample_count": report.baseline_sample_count,
        "mean_live_length": report.mean_live_length,
        "mean_baseline_length": report.mean_baseline_length,
        "recommendation": report.recommendation,
    }


@router.post("/telecom/reset")
async def reset_telecom_telemetry() -> dict[str, Any]:
    """Resets in-memory SentinelPulse telemetry, live feed buffer, and drift observations."""
    global _warmup_seeded
    _warmup_seeded = True
    metrics = get_metrics_tracker()
    drift = get_drift_monitor()
    metrics.reset()
    drift.reset()
    report = await drift.a_evaluate_drift(force=True)
    await broadcast_telecom_event({"type": "reset", "status": "cleared"})
    return {
        "status": "cleared",
        "metrics": metrics.get_summary(),
        "drift": {
            "status": report.status,
            "ks_statistic": report.ks_statistic,
            "ks_p_value": report.ks_p_value,
            "ks_drift_detected": report.ks_drift_detected,
            "psi_score": report.psi_score,
            "psi_status": report.psi_status,
            "sample_count": report.sample_count,
            "baseline_sample_count": report.baseline_sample_count,
            "mean_live_length": report.mean_live_length,
            "mean_baseline_length": report.mean_baseline_length,
            "recommendation": report.recommendation,
        },
    }


@router.get("/telecom/stream")
async def stream_telecom_events() -> StreamingResponse:
    """Server-Sent Events (SSE) feed for real-time dashboard live inspection."""

    async def event_generator() -> AsyncIterator[str]:
        if len(_subscribers) >= MAX_TELECOM_SUBSCRIBERS:
            oldest_queue = next(iter(_subscribers), None)
            if oldest_queue is not None:
                _subscribers.discard(oldest_queue)
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=100)
        async with _subscribers_lock:
            _subscribers.add(queue)

        try:
            # Yield initial connection message
            yield f"event: connected\ndata: {json.dumps({'status': 'listening'})}\n\n"

            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=10.0)
                    if event.get("type") == "reset":
                        yield f"event: reset\ndata: {json.dumps(event, allow_nan=False)}\n\n"
                    else:
                        yield f"event: message\ndata: {json.dumps(event, allow_nan=False)}\n\n"
                except TimeoutError:
                    yield f"event: heartbeat\ndata: {json.dumps({'time': time.time()})}\n\n"
        finally:
            async with _subscribers_lock:
                _subscribers.discard(queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/metrics")
async def get_prometheus_metrics() -> Response:
    """Prometheus telemetry exposition endpoint."""
    content, content_type = export_prometheus_metrics()
    return Response(content=content, media_type=content_type)
