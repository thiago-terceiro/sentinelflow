"""Prometheus Telemetry Metrics and Rolling Dashboard Aggregations for SentinelPulse."""

from __future__ import annotations

import collections
import math
import time
from dataclasses import dataclass
from typing import Any

import numpy as np
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest

# Prometheus Metrics
TELECOM_REQUESTS_TOTAL = Counter(
    "telecom_requests_total",
    "Total number of telecom classification requests",
    ["verdict"],
)

TELECOM_WARMUP_EVENTS_TOTAL = Counter(
    "telecom_warmup_events_total",
    "Total synthetic startup warmup evaluations (excluded from live request metrics)",
)

TELECOM_ML_SIGNAL_EVENTS_TOTAL = Counter(
    "telecom_ml_signal_events_total",
    "Total telecom classifications partitioned by ML signal state",
    ["status"],
)

TELECOM_LATENCY_SECONDS = Histogram(
    "telecom_latency_seconds",
    "End-to-end classification latency in seconds",
    buckets=[0.001, 0.002, 0.005, 0.010, 0.015, 0.020, 0.025, 0.050, 0.100, 0.250],
)

TELECOM_ONNX_INFERENCE_SECONDS = Histogram(
    "telecom_onnx_inference_seconds",
    "ONNX Runtime inference latency in seconds",
    buckets=[0.00005, 0.0001, 0.0002, 0.0005, 0.001, 0.002, 0.005, 0.010],
)

TELECOM_CACHE_HITS = Counter(
    "telecom_cache_hits_total",
    "Total cache / reputation hits in velocity store",
)

TELECOM_CACHE_MISSES = Counter(
    "telecom_cache_misses_total",
    "Total cache / reputation misses in velocity store",
)

TELECOM_DRIFT_PSI = Gauge(
    "telecom_drift_psi",
    "Population Stability Index (PSI) of live fraud scores versus baseline",
)

TELECOM_DRIFT_KS_PVALUE = Gauge(
    "telecom_drift_ks_pvalue",
    "Two-sample Kolmogorov-Smirnov p-value comparing live message lengths against baseline",
)

TELECOM_DRIFT_STATUS = Gauge(
    "telecom_drift_status",
    "Categorical MLOps drift status (0=Healthy, 1=Moderate Drift, 2=Critical Drift)",
)


@dataclass
class InspectionEventRecord:
    id: str
    timestamp: float
    sender: str
    recipient: str
    message: str
    verdict: str
    fraud_score: float
    latency_ms: float
    signals: list[str]
    carrier: str
    message_truncated: bool = False
    ml_signal_status: str = "valid"
    is_warmup: bool = False


class TelecomMetricsTracker:
    """Maintains in-memory rolling statistics for the live dashboard and Prometheus telemetry."""

    def __init__(self, max_history: int = 2000) -> None:
        self.max_history = max_history
        self._latencies: collections.deque[float] = collections.deque(maxlen=max_history)
        self._timestamps: collections.deque[float] = collections.deque(maxlen=max_history)
        self._recent_events: collections.deque[InspectionEventRecord] = collections.deque(maxlen=50)
        self._counts: dict[str, int] = {"ALLOW": 0, "BLOCK": 0, "FLAG": 0}
        self._ml_signal_counts: dict[str, int] = {
            "valid": 0,
            "invalid": 0,
            "unavailable": 0,
            "degraded": 0,
        }
        self._total_requests: int = 0
        self._warmup_count: int = 0
        self._warmup_latencies: collections.deque[float] = collections.deque(maxlen=200)
        self._warmup_verdicts: dict[str, int] = {"ALLOW": 0, "BLOCK": 0, "FLAG": 0}
        self._warmup_completed_at: float | None = None

    def reset(self) -> None:
        """Clears rolling telemetry buffers and resets verdict counters."""
        self._latencies.clear()
        self._timestamps.clear()
        self._recent_events.clear()
        self._counts = {"ALLOW": 0, "BLOCK": 0, "FLAG": 0}
        self._ml_signal_counts = {
            "valid": 0,
            "invalid": 0,
            "unavailable": 0,
            "degraded": 0,
        }
        self._total_requests = 0
        self._warmup_count = 0
        self._warmup_latencies.clear()
        self._warmup_verdicts = {"ALLOW": 0, "BLOCK": 0, "FLAG": 0}
        self._warmup_completed_at = None

    def record_event(
        self,
        event_id: str,
        sender: str,
        recipient: str,
        message: str,
        verdict: str,
        fraud_score: float,
        latency_ms: float,
        signals: list[str],
        carrier: str,
        onnx_latency_ms: float = 0.0,
        message_truncated: bool = False,
        ml_signal_status: str = "valid",
        is_warmup: bool = False,
    ) -> None:
        """Records a classification event into Prometheus and local rolling buffers."""
        if (
            isinstance(fraud_score, bool)
            or not math.isfinite(float(fraud_score))
            or fraud_score < 0.0
            or fraud_score > 1.0
        ):
            raise ValueError("telemetry fraud_score must be a finite float in [0.0, 1.0]")
        if isinstance(latency_ms, bool) or not math.isfinite(float(latency_ms)) or latency_ms < 0.0:
            raise ValueError("telemetry latency_ms must be a finite non-negative float")
        if (
            isinstance(onnx_latency_ms, bool)
            or not math.isfinite(float(onnx_latency_ms))
            or onnx_latency_ms < 0.0
        ):
            raise ValueError("telemetry onnx_latency_ms must be a finite non-negative float")

        now = time.time()
        if is_warmup:
            self._warmup_count += 1
            self._warmup_verdicts[verdict] = self._warmup_verdicts.get(verdict, 0) + 1
            self._warmup_latencies.append(latency_ms)
            self._warmup_completed_at = now
            TELECOM_WARMUP_EVENTS_TOTAL.inc()
            return

        self._total_requests += 1
        self._counts[verdict] = self._counts.get(verdict, 0) + 1
        normalized_ml_status = (
            ml_signal_status
            if ml_signal_status in {"valid", "invalid", "unavailable", "degraded"}
            else "invalid"
        )
        self._ml_signal_counts[normalized_ml_status] = (
            self._ml_signal_counts.get(normalized_ml_status, 0) + 1
        )
        self._latencies.append(latency_ms)
        self._timestamps.append(now)

        # Update Prometheus metrics (live traffic only)
        TELECOM_REQUESTS_TOTAL.labels(verdict=verdict).inc()
        TELECOM_ML_SIGNAL_EVENTS_TOTAL.labels(status=normalized_ml_status).inc()
        TELECOM_LATENCY_SECONDS.observe(latency_ms / 1000.0)
        if onnx_latency_ms > 0:
            TELECOM_ONNX_INFERENCE_SECONDS.observe(onnx_latency_ms / 1000.0)

        # Store for rolling dashboard feed (live traffic only)
        self._recent_events.appendleft(
            InspectionEventRecord(
                id=event_id,
                timestamp=now,
                sender=sender,
                recipient=recipient,
                message=message,
                verdict=verdict,
                fraud_score=fraud_score,
                latency_ms=latency_ms,
                signals=signals,
                carrier=carrier,
                message_truncated=message_truncated,
                ml_signal_status=normalized_ml_status,
                is_warmup=False,
            )
        )

    def is_event_truncated(self, event_id: str | None) -> bool:
        """Returns True if a buffered recent event with event_id was truncated after redaction."""
        if not event_id:
            return False
        return any(ev.id == event_id and ev.message_truncated for ev in self._recent_events)

    def get_summary(self) -> dict[str, Any]:
        """Calculates real-time stats: throughput (EPS), p50/p95/p99 latency, fraud rates."""
        now = time.time()

        # Calculate throughput (live events in the last 5 seconds)
        recent_count = sum(1 for ts in self._timestamps if ts >= now - 5.0)
        throughput_eps = round(recent_count / 5.0, 1)

        # Calculate live latency percentiles
        if self._latencies:
            latencies_array = np.array(self._latencies)
            p50 = round(float(np.percentile(latencies_array, 50)), 2)
            p90 = round(float(np.percentile(latencies_array, 90)), 2)
            p95 = round(float(np.percentile(latencies_array, 95)), 2)
            p99 = round(float(np.percentile(latencies_array, 99)), 2)
            avg = round(float(np.mean(latencies_array)), 2)
        else:
            p50 = p90 = p95 = p99 = avg = 0.0

        # Separate warmup latency diagnostics (never blended into live percentiles)
        if self._warmup_latencies:
            warmup_arr = np.array(self._warmup_latencies)
            warmup_p50 = round(float(np.percentile(warmup_arr, 50)), 2)
            warmup_p95 = round(float(np.percentile(warmup_arr, 95)), 2)
            warmup_avg = round(float(np.mean(warmup_arr)), 2)
        else:
            warmup_p50 = warmup_p95 = warmup_avg = 0.0

        total = max(1, self._total_requests)
        blocked = self._counts.get("BLOCK", 0)
        flagged = self._counts.get("FLAG", 0)
        allowed = self._counts.get("ALLOW", 0)

        fraud_rate = round((blocked + flagged) / total * 100.0, 2)

        return {
            "total_requests": self._total_requests,
            "warmup_event_count": self._warmup_count,
            "live_event_count": self._total_requests,
            "throughput_eps": throughput_eps,
            "verdicts": {
                "allow": allowed,
                "flag": flagged,
                "block": blocked,
            },
            "ml_signal_counts": dict(self._ml_signal_counts),
            "fraud_rate_pct": fraud_rate,
            "latency": {
                "p50_ms": p50,
                "p90_ms": p90,
                "p95_ms": p95,
                "p99_ms": p99,
                "avg_ms": avg,
            },
            "warmup": {
                "completed": self._warmup_count > 0,
                "event_count": self._warmup_count,
                "verdicts": {
                    "allow": self._warmup_verdicts.get("ALLOW", 0),
                    "flag": self._warmup_verdicts.get("FLAG", 0),
                    "block": self._warmup_verdicts.get("BLOCK", 0),
                },
                "latency": {
                    "p50_ms": warmup_p50,
                    "p95_ms": warmup_p95,
                    "avg_ms": warmup_avg,
                },
                "completed_at": self._warmup_completed_at,
            },
            "recent_feed": [
                {
                    "id": ev.id,
                    "timestamp": ev.timestamp,
                    "sender": ev.sender,
                    "recipient": ev.recipient,
                    "message": ev.message,
                    "verdict": ev.verdict,
                    "fraud_score": ev.fraud_score,
                    "latency_ms": ev.latency_ms,
                    "signals": ev.signals,
                    "carrier": ev.carrier,
                    "message_truncated": ev.message_truncated,
                    "ml_signal_status": ev.ml_signal_status,
                    "is_warmup": ev.is_warmup,
                }
                for ev in list(self._recent_events)[:30]
            ],
        }


# Global metrics tracker singleton
metrics_tracker = TelecomMetricsTracker()


def get_metrics_tracker() -> TelecomMetricsTracker:
    return metrics_tracker


def export_prometheus_metrics() -> tuple[bytes, str]:
    """Generates Prometheus format bytes and the correct Content-Type."""
    from app.telecom.drift_monitor import get_drift_monitor

    # Automatically refresh drift metrics gauges on each Prometheus scrape
    get_drift_monitor().evaluate_drift()
    return generate_latest(), CONTENT_TYPE_LATEST
