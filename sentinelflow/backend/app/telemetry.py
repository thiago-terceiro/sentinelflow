from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from fastapi import FastAPI
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import (  # pyright: ignore[reportMissingTypeStubs]
    FastAPIInstrumentor,
)
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import Event, ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.trace import Status

from app.config import get_settings
from app.services.trace_safety import (
    sanitize_for_telemetry,
    sanitize_structured_payload,
    sanitize_url_for_telemetry,
)

_HTTP_HEADER_SANITIZE_PATTERNS: list[str] = [
    r"^authorization$",
    r"^proxy-authorization$",
    r"^cookie$",
    r"^set-cookie$",
    r"^x-api-key$",
    r".*secret.*",
    r".*token.*",
]


def sanitize_span_attributes(attributes: Mapping[str, Any] | None) -> dict[str, Any]:
    """Sanitizes OpenTelemetry span/event attributes before export."""
    if not attributes:
        return {}
    sanitized, _ = sanitize_structured_payload(dict(attributes), context="telemetry")
    return sanitized if isinstance(sanitized, dict) else {}


def sanitize_readable_span(span: ReadableSpan) -> ReadableSpan:
    """Returns a copy of a ReadableSpan with attributes, events, and status sanitized."""
    safe_attrs = sanitize_span_attributes(span.attributes)
    safe_events = [
        Event(
            name=ev.name,
            attributes=sanitize_span_attributes(ev.attributes),
            timestamp=ev.timestamp,
        )
        for ev in span.events
    ]
    raw_status = span.status
    if raw_status.description:
        safe_desc, _ = sanitize_for_telemetry(raw_status.description)
        safe_status = Status(raw_status.status_code, safe_desc)
    else:
        safe_status = raw_status
    return ReadableSpan(
        name=span.name,
        context=span.context,
        parent=span.parent,
        resource=span.resource,
        attributes=safe_attrs,
        events=safe_events,
        links=span.links,
        kind=span.kind,
        status=safe_status,
        start_time=span.start_time,
        end_time=span.end_time,
        instrumentation_scope=span.instrumentation_scope,
    )


class SanitizingSpanExporter(SpanExporter):
    """Wraps an OpenTelemetry SpanExporter to strip PII and secrets from spans."""

    def __init__(self, inner: SpanExporter) -> None:
        self._inner = inner

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        return self._inner.export([sanitize_readable_span(span) for span in spans])

    def shutdown(self) -> None:
        self._inner.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._inner.force_flush(timeout_millis)


def record_safe_exception(span: trace.Span, exc: BaseException) -> None:
    """Records a sanitized exception summary on an active span without raw PII/secrets."""
    safe_message, _ = sanitize_for_telemetry(str(exc))
    span.set_status(trace.StatusCode.ERROR, safe_message or type(exc).__name__)
    span.add_event(
        "exception",
        attributes={
            "exception.type": type(exc).__name__,
            "exception.message": safe_message or type(exc).__name__,
        },
    )


def _build_exporter_headers(raw_headers: str | None) -> dict[str, str] | None:
    if not raw_headers:
        return None
    headers: dict[str, str] = {}
    for pair in raw_headers.split(","):
        key, separator, value = pair.partition("=")
        if not separator:
            continue
        normalized_key = key.strip()
        normalized_value = value.strip()
        if normalized_key and normalized_value:
            headers[normalized_key] = normalized_value
    return headers or None


def _configure_trace_provider() -> None:
    if isinstance(trace.get_tracer_provider(), TracerProvider):
        return
    settings = get_settings()
    provider = TracerProvider(
        resource=Resource.create({"service.name": settings.OTEL_SERVICE_NAME}),
    )
    if settings.OTEL_EXPORTER_OTLP_ENDPOINT:
        raw_endpoint = settings.OTEL_EXPORTER_OTLP_ENDPOINT.rstrip("/")
        traces_url = (
            raw_endpoint if raw_endpoint.endswith("/v1/traces") else f"{raw_endpoint}/v1/traces"
        )
        provider.add_span_processor(
            BatchSpanProcessor(
                SanitizingSpanExporter(
                    OTLPSpanExporter(
                        endpoint=traces_url,
                        headers=_build_exporter_headers(settings.OTEL_EXPORTER_OTLP_HEADERS),
                    )
                )
            )
        )
    trace.set_tracer_provider(provider)


def configure_telemetry(app: FastAPI) -> None:
    _configure_trace_provider()
    FastAPIInstrumentor.instrument_app(
        app,
        http_capture_headers_sanitize_fields=_HTTP_HEADER_SANITIZE_PATTERNS,
    )


def configure_worker_telemetry() -> None:
    _configure_trace_provider()


def telemetry_operator_status() -> dict[str, Any]:
    settings = get_settings()
    raw_endpoint = settings.OTEL_EXPORTER_OTLP_ENDPOINT
    exporter_endpoint = sanitize_url_for_telemetry(raw_endpoint) if raw_endpoint else None
    exporter_configured = bool(raw_endpoint)
    headers = _build_exporter_headers(settings.OTEL_EXPORTER_OTLP_HEADERS)

    probe_emitted = False
    probe_error: str | None = None
    try:
        tracer = trace.get_tracer("sentinelflow.telemetry")
        with tracer.start_as_current_span("telemetry.operator_probe"):
            pass
        provider = trace.get_tracer_provider()
        force_flush = getattr(provider, "force_flush", None)
        if callable(force_flush):
            force_flush_result = force_flush(timeout_millis=1500)
            probe_emitted = bool(True if force_flush_result is None else force_flush_result)
        else:
            probe_emitted = True
    except Exception as exc:  # pragma: no cover - defensive status endpoint.
        probe_error, _ = sanitize_for_telemetry(str(exc))

    status = "ok"
    if not exporter_configured:
        status = "warning"
    if not probe_emitted:
        status = "error"

    return {
        "status": status,
        "service_name": settings.OTEL_SERVICE_NAME,
        "exporter_configured": exporter_configured,
        "exporter_endpoint": exporter_endpoint,
        "headers_configured": bool(headers),
        "probe_emitted": probe_emitted,
        "probe_error": probe_error,
    }
