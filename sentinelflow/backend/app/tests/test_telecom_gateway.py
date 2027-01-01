"""Comprehensive unit and integration tests for SentinelPulse Telecom Intelligence Gateway."""

from __future__ import annotations

import asyncio
import math
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import MagicMock

import httpx
import numpy as np
import pytest
from app.db.models import Base
from app.main import app
from app.telecom.drift_monitor import calculate_psi, get_drift_monitor
from app.telecom.onnx_engine import (
    HEURISTIC_RULES,
    OnnxInferenceEngine,
    compute_composite_score,
    evaluate_heuristics,
    get_inference_engine,
)
from app.telecom.velocity_store import RedisVelocityStore, get_velocity_store
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool


def test_onnx_inference_engine_benign_and_fraud() -> None:
    """Verifies ONNX model CPU inference, latency bounds, and verdict assignments."""
    engine = get_inference_engine()

    # 1. Benign transactional 2FA SMS
    legit_msg = "Your Google verification code is 849201. Do not share this code."
    res_legit = engine.predict(legit_msg)

    assert res_legit.verdict == "ALLOW"
    assert 0.0 <= res_legit.fraud_score < 0.40
    assert res_legit.latency_ms < 15.0  # Must meet <15ms SLA
    assert "ML:BENIGN_CLASSIFICATION" in res_legit.signals
    assert res_legit.model_version == "1.0.0"

    # 2. Urgent smishing phishing SMS
    fraud_msg = (
        "URGENT: Chase Bank alert. Account suspended! Verify immediately: "
        "http://bit.ly/chase-verify-now"
    )
    res_fraud = engine.predict(fraud_msg)

    assert res_fraud.verdict == "BLOCK"
    assert res_fraud.fraud_score >= 0.75
    assert res_fraud.latency_ms < 15.0
    assert "RULE:HIGH_RISK_SHORTLINK" in res_fraud.signals
    assert "RULE:URGENT_ACCOUNT_LOCKOUT" in res_fraud.signals
    assert "ML:HIGH_FRAUD_PROBABILITY" in res_fraud.signals


def test_regex_heuristic_rules() -> None:
    """Verifies fast-path regex rules trigger with appropriate minimum risk scores."""
    engine = get_inference_engine()

    # Delivery scam (compound indicator: carrier/package + fee/customs)
    score_deliv, sigs_deliv = engine.evaluate_heuristics(
        "USPS Alert: Package 928301 held. Pay customs fee now."
    )
    assert "RULE:DELIVERY_FEE_SCAM" in sigs_deliv
    assert score_deliv >= 0.60

    # Tax arrest threat
    score_tax, sigs_tax = engine.evaluate_heuristics(
        "IRS FINAL NOTICE: Arrest warrant issued for delinquent taxes."
    )
    assert "RULE:TAX_ARREST_THREAT" in sigs_tax
    assert score_tax >= 0.80

    # Crypto giveaway
    score_crypto, sigs_crypto = engine.evaluate_heuristics(
        "Exclusive signal: Earn guaranteed return of 300% on free bitcoin!"
    )
    assert "RULE:CRYPTO_OR_GIVEAWAY_PROMISE" in sigs_crypto
    assert score_crypto >= 0.70

    # Single benign signals: Standalone URL (low/moderate weight 0.20–0.40, no short-circuit)
    score_url, sigs_url = engine.evaluate_heuristics(
        "Please review our updated privacy policy at https://company.com/privacy-policy"
    )
    assert "RULE:STANDALONE_URL" in sigs_url
    assert 0.20 <= score_url <= 0.40
    assert "HEURISTIC:COMPOUND_SIGNALS" not in sigs_url
    assert score_url < 0.85

    # Single benign signals: Benign package / delivery update (0.20–0.40, no short-circuit)
    score_pkg, sigs_pkg = engine.evaluate_heuristics(
        "Your package is out for delivery with UPS Ground and will arrive by 5 PM."
    )
    assert "RULE:GENERIC_DELIVERY_KEYWORD" in sigs_pkg
    assert 0.20 <= score_pkg <= 0.40
    assert "HEURISTIC:COMPOUND_SIGNALS" not in sigs_pkg
    assert score_pkg < 0.85

    # Compound smishing escalation: High-risk tax threat + shortlink triggers >= 0.85
    score_compound, sigs_compound = engine.evaluate_heuristics(
        "IRS FINAL NOTICE: Arrest warrant issued. Pay taxes immediately: http://bit.ly/irs-pay"
    )
    assert "RULE:TAX_ARREST_THREAT" in sigs_compound
    assert "RULE:HIGH_RISK_SHORTLINK" in sigs_compound
    assert "HEURISTIC:COMPOUND_SIGNALS" in sigs_compound
    assert score_compound >= 0.85


@pytest.mark.asyncio
async def test_evaluation_live_runtime_scoring_parity() -> None:
    """Verifies 100% numerical scoring parity between evaluation scripts and live runtime.

    Tests ambiguous compound smishing messages to confirm that:
    1. evaluate_model.compute_heuristic_score(msg)
    2. onnx_engine.evaluate_heuristics(msg)[0]
    3. engine.predict(msg).heuristic_score and fraud_score
    4. live POST /v1/classify endpoint
    produce identical numerical outputs without drift.
    """
    from app.telecom.evaluate_model import compute_heuristic_score as eval_heuristic_fn

    engine = get_inference_engine()

    test_messages = [
        # Compound delivery fee scam + shortlink
        "USPS: Package 928301 delivery exception. Unpaid customs fee of $2.40: http://bit.ly/usps-fee",
        # Urgent account lockout + suspicious TLD
        "URGENT: Your Bank account has been locked. Verify identity immediately: http://bank-secure.xyz",
        # Explicit standalone override block rule (RULE:TAX_ARREST_THREAT = 0.80)
        "IRS FINAL NOTICE: Arrest warrant issued for delinquent taxes. Call immediately.",
        # Benign transactional update (no compound escalation)
        "Your package is out for delivery with UPS Ground and will arrive by 5 PM.",
        # Standalone shortlink with conversational text
        "Hey! Check out these photos from our trip: http://bit.ly/vacation-pics-2026",
    ]

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        for idx, msg in enumerate(test_messages):
            # 1. Evaluation script heuristic calculation
            eval_h = eval_heuristic_fn(msg)

            # 2. Engine heuristic evaluation
            engine_h, engine_sigs = engine.evaluate_heuristics(msg)
            assert abs(eval_h - engine_h) < 1e-6, (
                f"Heuristic mismatch for msg {idx}: eval={eval_h}, engine={engine_h}"
            )

            # 3. Engine synchronous inference
            engine_res = engine.predict(msg)
            assert abs(engine_res.heuristic_score - engine_h) < 1e-6

            # 4. Live runtime API invocation (using unique sender per request to ensure V=0.0)
            payload = {
                "sender": f"+1555888{idx:04d}",
                "recipient": "+14155551234",
                "message": msg,
                "carrier": "Verizon Wireless",
                "ip": f"198.51.100.{100 + idx}",
            }
            resp = await client.post("/v1/classify", json=payload)
            assert resp.status_code == 200
            data = resp.json()

            # Verify identical verdict and composite fraud score (under V=0.0)
            assert data["verdict"] == engine_res.verdict
            assert abs(data["fraud_score"] - engine_res.fraud_score) < 1e-4, (
                f"Composite score parity failure for msg {idx}: "
                f"api={data['fraud_score']}, engine={engine_res.fraud_score}"
            )


@pytest.mark.asyncio
async def test_velocity_store_sliding_window_and_carrier() -> None:
    """Verifies sliding-window burst tracking and carrier reputation scoring."""
    store = get_velocity_store()
    test_sender = "+15559990001"

    # Execute 6 rapid requests from the same sender
    last_res = None
    for _ in range(6):
        last_res = await store.record_and_evaluate(
            sender=test_sender,
            carrier="TextNow",
            ip="192.0.2.1",
        )

    assert last_res is not None
    assert last_res.velocity_10s >= 5
    assert "VELOCITY:BURST_10S" in last_res.signals
    assert "CARRIER:HIGH_RISK_VOIP" in last_res.signals
    assert last_res.carrier == "textnow"
    assert last_res.carrier_risk == 0.65
    assert last_res.risk_contribution >= 0.50


@pytest.mark.asyncio
async def test_api_classify_endpoint() -> None:
    """Tests POST /v1/classify and /api/v1/telecom/classify contracts and SLAs."""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1. Normal traffic
        normal_payload = {
            "sender": "+14155552671",
            "recipient": "+14155559876",
            "message": "Your prescription is ready for pickup at Walgreens Pharmacy.",
            "carrier": "Verizon Wireless",
            "ip": "198.51.100.10",
        }
        resp = await client.post("/v1/classify", json=normal_payload)
        assert resp.status_code == 200
        data = resp.json()
        assert data["verdict"] == "ALLOW"
        assert data["fraud_score"] < 0.40
        assert data["latency_ms"] < 25.0  # SLA < 25ms
        assert "velocity" in data
        assert data["velocity"]["velocity_10s"] >= 1
        assert data["model_version"] == "1.0.0"

        # 2. High-risk smishing attack
        fraud_payload = {
            "sender": "+15550001234",
            "recipient": "+14155559876",
            "message": (
                "URGENT: Your bank account is locked! Verify at http://bit.ly/chase-verify-now"
            ),
            "carrier": "TextNow",
            "ip": "203.0.113.5",
        }
        resp_fraud = await client.post("/api/v1/telecom/classify", json=fraud_payload)
        assert resp_fraud.status_code == 200
        data_fraud = resp_fraud.json()
        assert data_fraud["verdict"] == "BLOCK"
        assert data_fraud["fraud_score"] >= 0.75
        assert len(data_fraud["signals"]) > 0


@pytest.mark.asyncio
async def test_api_batch_endpoint() -> None:
    """Tests POST /v1/events/batch high-throughput ingestion endpoint."""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        events = [
            {
                "sender": f"+1555000{i:04d}",
                "recipient": "+14155550000",
                "message": f"Carrier verification security code: {1000 + i}. Valid 5 mins.",
                "carrier": "T-Mobile USA",
            }
            for i in range(10)
        ]
        resp = await client.post("/v1/events/batch", json={"events": events})
        assert resp.status_code == 200
        data = resp.json()
        assert data["total_processed"] == 10
        assert len(data["results"]) == 10
        assert data["batch_latency_ms"] < 100.0


@pytest.mark.asyncio
async def test_telecom_metrics_and_prometheus() -> None:
    """Tests GET /metrics and GET /api/v1/telecom/metrics/summary telemetry."""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # Verify Prometheus exposition endpoint
        prom_resp = await client.get("/metrics")
        assert prom_resp.status_code == 200
        body = prom_resp.text
        assert "telecom_requests_total" in body
        assert "telecom_latency_seconds" in body
        assert "telecom_drift_psi" in body
        assert "telecom_drift_ks_pvalue" in body
        assert "telecom_drift_status" in body

        # Verify JSON summary endpoint
        summary_resp = await client.get("/api/v1/telecom/metrics/summary")
        assert summary_resp.status_code == 200
        summary = summary_resp.json()
        assert "total_requests" in summary
        assert "throughput_eps" in summary
        assert "verdicts" in summary
        assert "latency" in summary
        assert "p50_ms" in summary["latency"]
        assert "p95_ms" in summary["latency"]
        assert "p99_ms" in summary["latency"]


def test_mlops_data_drift_monitor() -> None:
    """Tests Kolmogorov-Smirnov test and Population Stability Index (PSI) calculation."""
    monitor = get_drift_monitor()

    # Calculate PSI on identical distributions
    import numpy as np

    arr1 = np.array([0.1, 0.2, 0.3, 0.8, 0.9])
    psi_identical = calculate_psi(arr1, arr1)
    assert psi_identical == 0.0

    # Evaluate monitor with sample observations
    for _ in range(20):
        monitor.record_observation(
            message="Your verification code is 492018. It expires in 5 minutes.",
            fraud_score=0.15,
        )

    report = monitor.evaluate_drift()
    assert report.sample_count >= 20
    assert report.status in {"HEALTHY", "MODERATE_DRIFT", "CRITICAL_DRIFT"}
    assert report.ks_p_value >= 0.0
    assert report.psi_score >= 0.0


@pytest.fixture
async def telecom_db_session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    test_engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(test_engine, expire_on_commit=False, class_=AsyncSession)
    try:
        yield factory
    finally:
        async with test_engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        await test_engine.dispose()


@pytest.mark.asyncio
async def test_escalate_telecom_anomaly_creates_dispute(
    monkeypatch: Any,
    telecom_db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Verifies that escalating a flagged SMS creates a DisputeRecord with anomaly metadata."""
    monkeypatch.setattr("app.api.telecom.SessionLocal", telecom_db_session_factory)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        payload = {
            "sender": "+15559998877",
            "recipient": "+14155551234",
            "message": "URGENT: Your bank account is locked! Click http://scam.link to verify.",
            "carrier": "Bandwidth.com",
            "verdict": "BLOCK",
            "fraud_score": 0.95,
            "signals": ["RULE:HIGH_RISK_SHORTLINK", "ML:HIGH_FRAUD_PROBABILITY"],
            "velocity": {"velocity_10s": 15},
            "event_id": "evt_test_esc_1",
        }
        res = await client.post("/api/v1/telecom/escalate", json=payload)
        assert res.status_code == 200
        data = res.json()
        assert "dispute_id" in data
        assert data["case_code"].startswith("TEL-")
        assert data["dispute_url"] == f"/disputes/{data['dispute_id']}"
        assert data["status"] == "open"


@pytest.mark.asyncio
async def test_classify_with_auto_escalate(
    monkeypatch: Any,
    telecom_db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Verifies that setting escalate=True auto-creates a DisputeRecord on BLOCK or FLAG."""
    monkeypatch.setattr("app.api.telecom.SessionLocal", telecom_db_session_factory)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        payload = {
            "sender": "+15551112233",
            "recipient": "+14155554321",
            "message": (
                "URGENT: Chase Bank alert. Account suspended! Verify immediately: "
                "http://bit.ly/chase-verify-now"
            ),
            "carrier": "TextNow",
            "escalate": True,
        }
        res = await client.post("/api/v1/telecom/classify", json=payload)
        assert res.status_code == 200
        data = res.json()
        assert data["verdict"] == "BLOCK"
        assert data["escalated_dispute_id"] is not None
        assert data["escalated_dispute_url"] == f"/disputes/{data['escalated_dispute_id']}"


def test_onnx_predict_proba_batch_vectorized() -> None:
    """Verifies vectorized batch probability inference returns calibrated probabilities."""
    engine = get_inference_engine()
    probs = engine.predict_proba_batch(
        [
            "Your verification code is 492018. Do not share this code.",
            "URGENT: Chase Bank alert. Account suspended! Verify at http://bit.ly/chase-verify",
        ]
    )
    assert len(probs) == 2
    assert 0.0 <= probs[0] <= 1.0
    assert 0.0 <= probs[1] <= 1.0
    assert engine.predict_proba_batch([]) == []


@pytest.mark.asyncio
async def test_telecom_warmup_realistic_ratio_and_reset_endpoint() -> None:
    """Verifies warmup stays isolated in warmup diagnostics and reset clears state cleanly."""
    from app.api.telecom import seed_telecom_warmup
    from app.telecom.telecom_metrics import get_metrics_tracker

    get_metrics_tracker().reset()
    get_drift_monitor().reset()
    seed_telecom_warmup(force=True)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        summary_resp = await client.get("/api/v1/telecom/metrics/summary")
        assert summary_resp.status_code == 200
        summary = summary_resp.json()
        assert summary["total_requests"] == 0
        assert summary["live_event_count"] == 0
        assert summary["warmup_event_count"] == 40
        assert summary["throughput_eps"] == 0.0
        assert summary["fraud_rate_pct"] == 0.0
        assert summary["verdicts"] == {"allow": 0, "flag": 0, "block": 0}
        assert summary["ml_signal_counts"] == {
            "valid": 0,
            "invalid": 0,
            "unavailable": 0,
            "degraded": 0,
        }
        assert summary["latency"] == {
            "p50_ms": 0.0,
            "p90_ms": 0.0,
            "p95_ms": 0.0,
            "p99_ms": 0.0,
            "avg_ms": 0.0,
        }
        assert summary["recent_feed"] == []
        assert summary["warmup"]["completed"] is True
        assert summary["warmup"]["event_count"] == 40
        assert summary["warmup"]["verdicts"] == {"allow": 37, "flag": 1, "block": 2}
        assert summary["warmup"]["latency"]["p50_ms"] > 0.0

        drift_resp = await client.get("/api/v1/telecom/drift")
        assert drift_resp.status_code == 200
        drift = drift_resp.json()
        assert drift["status"] == "HEALTHY"
        assert drift["psi_status"] == "STABLE"
        assert drift["sample_count"] == 0
        assert drift["baseline_sample_count"] == 40
        assert drift["mean_baseline_length"] == 75.0
        assert drift["psi_score"] == 0.0

        reset_resp = await client.post("/api/v1/telecom/reset")
        assert reset_resp.status_code == 200
        reset_data = reset_resp.json()
        assert reset_data["status"] == "cleared"
        assert reset_data["metrics"]["total_requests"] == 0
        assert reset_data["metrics"]["warmup_event_count"] == 0
        assert reset_data["metrics"]["warmup"]["completed"] is False
        assert reset_data["metrics"]["recent_feed"] == []

        # Subsequent summary poll must NOT re-seed warmup events after reset
        after_resp = await client.get("/api/v1/telecom/metrics/summary")
        assert after_resp.status_code == 200
        after_data = after_resp.json()
        assert after_data["total_requests"] == 0
        assert after_data["warmup_event_count"] == 0
        assert after_data["recent_feed"] == []

        # Restore warmup state for any subsequent tests
        seed_telecom_warmup(force=True)


def _prom_sample_value(metric: Any, sample_name: str, **labels: str) -> float:
    for family in metric.collect():
        for sample in family.samples:
            if sample.name == sample_name and all(
                sample.labels.get(k) == v for k, v in labels.items()
            ):
                return float(sample.value)
    return 0.0


@pytest.mark.asyncio
async def test_warmup_does_not_contaminate_live_metrics_percentiles_prometheus_or_drift(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Proves warmup never alters live p50/p95/p99, counts, Prometheus metrics, or drift stats."""
    from app.api import telecom as telecom_api
    from app.telecom.telecom_metrics import (
        TELECOM_LATENCY_SECONDS,
        TELECOM_ML_SIGNAL_EVENTS_TOTAL,
        TELECOM_ONNX_INFERENCE_SECONDS,
        TELECOM_REQUESTS_TOTAL,
        TELECOM_WARMUP_EVENTS_TOTAL,
        get_metrics_tracker,
    )

    tracker = get_metrics_tracker()
    drift = get_drift_monitor()

    try:
        # 1. Verify exact latency percentiles (p50/p90/p95/p99/avg) and counts match with vs without warmup
        known_events = [
            ("evt_real_1", "ALLOW", 0.05, 10.0),
            ("evt_real_2", "ALLOW", 0.08, 12.0),
            ("evt_real_3", "ALLOW", 0.11, 14.0),
            ("evt_real_4", "FLAG", 0.52, 18.0),
            ("evt_real_5", "BLOCK", 0.91, 25.0),
        ]

        tracker.reset()
        drift.reset()
        for eid, verdict, score, lat in known_events:
            tracker.record_event(
                event_id=eid,
                sender="+1415***0001",
                recipient="+1415***9999",
                message="Sample message",
                verdict=verdict,
                fraud_score=score,
                latency_ms=lat,
                signals=["ML:BENIGN_CLASSIFICATION"],
                carrier="verizon wireless",
                onnx_latency_ms=0.05,
                is_warmup=False,
            )
        summary_without_warmup = tracker.get_summary()

        tracker.reset()
        drift.reset()
        prom_before = {
            "allow": _prom_sample_value(
                TELECOM_REQUESTS_TOTAL, "telecom_requests_total", verdict="ALLOW"
            ),
            "flag": _prom_sample_value(
                TELECOM_REQUESTS_TOTAL, "telecom_requests_total", verdict="FLAG"
            ),
            "block": _prom_sample_value(
                TELECOM_REQUESTS_TOTAL, "telecom_requests_total", verdict="BLOCK"
            ),
            "ml_valid": _prom_sample_value(
                TELECOM_ML_SIGNAL_EVENTS_TOTAL,
                "telecom_ml_signal_events_total",
                status="valid",
            ),
            "lat_count": _prom_sample_value(
                TELECOM_LATENCY_SECONDS, "telecom_latency_seconds_count"
            ),
            "lat_sum": _prom_sample_value(TELECOM_LATENCY_SECONDS, "telecom_latency_seconds_sum"),
            "onnx_count": _prom_sample_value(
                TELECOM_ONNX_INFERENCE_SECONDS, "telecom_onnx_inference_seconds_count"
            ),
            "warmup_total": _prom_sample_value(
                TELECOM_WARMUP_EVENTS_TOTAL, "telecom_warmup_events_total"
            ),
        }

        telecom_api.seed_telecom_warmup(force=True)

        assert (
            _prom_sample_value(TELECOM_WARMUP_EVENTS_TOTAL, "telecom_warmup_events_total")
            == prom_before["warmup_total"] + 40
        )
        assert (
            _prom_sample_value(TELECOM_REQUESTS_TOTAL, "telecom_requests_total", verdict="ALLOW")
            == prom_before["allow"]
        )
        assert (
            _prom_sample_value(TELECOM_REQUESTS_TOTAL, "telecom_requests_total", verdict="FLAG")
            == prom_before["flag"]
        )
        assert (
            _prom_sample_value(TELECOM_REQUESTS_TOTAL, "telecom_requests_total", verdict="BLOCK")
            == prom_before["block"]
        )
        assert (
            _prom_sample_value(
                TELECOM_ML_SIGNAL_EVENTS_TOTAL,
                "telecom_ml_signal_events_total",
                status="valid",
            )
            == prom_before["ml_valid"]
        )
        assert (
            _prom_sample_value(TELECOM_LATENCY_SECONDS, "telecom_latency_seconds_count")
            == prom_before["lat_count"]
        )
        assert (
            _prom_sample_value(TELECOM_LATENCY_SECONDS, "telecom_latency_seconds_sum")
            == prom_before["lat_sum"]
        )
        assert (
            _prom_sample_value(
                TELECOM_ONNX_INFERENCE_SECONDS, "telecom_onnx_inference_seconds_count"
            )
            == prom_before["onnx_count"]
        )
        assert drift.evaluate_drift(force=True).sample_count == 0

        for eid, verdict, score, lat in known_events:
            tracker.record_event(
                event_id=eid,
                sender="+1415***0001",
                recipient="+1415***9999",
                message="Sample message",
                verdict=verdict,
                fraud_score=score,
                latency_ms=lat,
                signals=["ML:BENIGN_CLASSIFICATION"],
                carrier="verizon wireless",
                onnx_latency_ms=0.05,
                is_warmup=False,
            )
        summary_with_warmup = tracker.get_summary()

        assert (
            summary_with_warmup["total_requests"] == summary_without_warmup["total_requests"] == 5
        )
        assert summary_with_warmup["live_event_count"] == 5
        assert summary_with_warmup["warmup_event_count"] == 40
        assert summary_with_warmup["verdicts"] == summary_without_warmup["verdicts"]
        assert summary_with_warmup["fraud_rate_pct"] == summary_without_warmup["fraud_rate_pct"]
        assert summary_with_warmup["ml_signal_counts"] == summary_without_warmup["ml_signal_counts"]
        assert summary_with_warmup["latency"] == summary_without_warmup["latency"]
        assert [ev["id"] for ev in summary_with_warmup["recent_feed"]] == [
            ev["id"] for ev in summary_without_warmup["recent_feed"]
        ]

        # 2. Verify live HTTP /v1/classify throughput, counts, and drift match with vs without warmup
        stub_metrics = MagicMock(
            velocity_10s=1,
            velocity_60s=1,
            velocity_1h=1,
            carrier="verizon wireless",
            carrier_risk=0.05,
            ip_count_60s=1,
            signals=[],
            risk_contribution=0.0,
        )
        stub_store = MagicMock()

        async def _fake_vel(*_args: Any, **_kwargs: Any) -> Any:
            return stub_metrics

        stub_store.record_and_evaluate = _fake_vel
        stub_store.get_status.return_value = {
            "velocity_backend": "redis",
            "velocity_degraded_mode": False,
            "circuit_cooldown_seconds": 30.0,
            "cooldown_remaining_seconds": 0.0,
        }
        monkeypatch.setattr("app.api.telecom.get_velocity_store", lambda: stub_store)

        live_requests = [
            {
                "sender": "+14155552671",
                "recipient": "+14155559801",
                "carrier": "Verizon Wireless",
                "message": "Your verification code is 492018.",
            },
            {
                "sender": "+15550001234",
                "recipient": "+14155559802",
                "carrier": "TextNow",
                "message": "URGENT: Account suspended! Verify immediately at http://bit.ly/fix-now",
            },
        ]

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            await client.post("/api/v1/telecom/reset")
            for payload in live_requests:
                assert (await client.post("/v1/classify", json=payload)).status_code == 200
            http_sum_no_warmup = (await client.get("/api/v1/telecom/metrics/summary")).json()
            http_drift_no_warmup = (await client.get("/api/v1/telecom/drift")).json()

            tracker.reset()
            drift.reset()
            telecom_api.seed_telecom_warmup(force=True)
            for payload in live_requests:
                assert (await client.post("/v1/classify", json=payload)).status_code == 200
            http_sum_with_warmup = (await client.get("/api/v1/telecom/metrics/summary")).json()
            http_drift_with_warmup = (await client.get("/api/v1/telecom/drift")).json()

        assert http_sum_with_warmup["total_requests"] == http_sum_no_warmup["total_requests"] == 2
        assert http_sum_with_warmup["verdicts"] == http_sum_no_warmup["verdicts"]
        assert http_sum_with_warmup["fraud_rate_pct"] == http_sum_no_warmup["fraud_rate_pct"]
        assert http_sum_with_warmup["ml_signal_counts"] == http_sum_no_warmup["ml_signal_counts"]
        assert http_sum_with_warmup["warmup_event_count"] == 40
        assert http_sum_no_warmup["warmup_event_count"] == 0
        assert http_drift_with_warmup == http_drift_no_warmup
        assert http_drift_with_warmup["sample_count"] == 2
    finally:
        tracker.reset()
        drift.reset()
        telecom_api._warmup_seeded = False
        telecom_api.seed_telecom_warmup(force=True)


def test_composite_scoring_math_and_benign_suppression() -> None:
    """Verifies continuous gated composite scoring prevents false-positive FLAG inflation."""
    # 1. Single benign URL indicator (0.25) + low calibrated ML (0.12) + normal velocity (0.0)
    # Gated blend suppresses benign heuristic (alpha == 0), strictly yielding ALLOW (< 0.40)
    score_url_suppressed = compute_composite_score(
        heuristic_score=0.25,
        onnx_probability=0.12,
        velocity_score=0.0,
    )
    assert score_url_suppressed < 0.40
    assert score_url_suppressed == 0.12

    # 2. Benign delivery keyword (0.20) + low calibrated ML (0.08) + normal velocity (0.0)
    score_deliv_suppressed = compute_composite_score(
        heuristic_score=0.20,
        onnx_probability=0.08,
        velocity_score=0.0,
    )
    assert score_deliv_suppressed < 0.40
    assert score_deliv_suppressed == 0.08

    # 3. High-risk single rule (e.g. TAX_ARREST_THREAT = 0.80) cannot be diluted -> BLOCK (1.0)
    score_tax_override = compute_composite_score(
        heuristic_score=0.80,
        onnx_probability=0.10,
        velocity_score=0.0,
    )
    assert score_tax_override >= 0.75
    assert score_tax_override == 1.0

    # 4. Compound heuristic rule (>= 0.85) -> BLOCK (1.0)
    score_compound = compute_composite_score(
        heuristic_score=0.85,
        onnx_probability=0.05,
        velocity_score=0.0,
    )
    assert score_compound >= 0.75
    assert score_compound == 1.0

    # 5. Normal content (0.15) with active bot flood velocity (0.80) -> BLOCK
    score_velocity_block = compute_composite_score(
        heuristic_score=0.0,
        onnx_probability=0.15,
        velocity_score=0.80,
    )
    assert score_velocity_block >= 0.75
    assert score_velocity_block == 0.83

    # 6. Moderate content (0.35) with moderate burst velocity (0.50) -> FLAG (0.40 - 0.75)
    score_moderate_flag = compute_composite_score(
        heuristic_score=0.35,
        onnx_probability=0.35,
        velocity_score=0.50,
    )
    assert 0.40 <= score_moderate_flag < 0.75


def test_composite_scoring_monotonic_non_decreasing_property() -> None:
    """Property test: Verifies compute_composite_score is monotonic non-decreasing
    and bounded on [0, 1]^3.
    """
    grid = [i / 50.0 for i in range(51)]

    # 1. Monotonicity in P: for all P1 <= P2, S(P1, H, V) <= S(P2, H, V)
    for h in [0.0, 0.20, 0.25, 0.30, 0.40, 0.55, 0.65, 0.70, 0.75, 0.80, 0.90]:
        for v in [0.0, 0.20, 0.50, 0.80, 1.0]:
            prev_s = -1.0
            for p in grid:
                s = compute_composite_score(h, p, v)
                assert s >= prev_s - 1e-9, f"Non-monotonic in P at h={h}, p={p}, v={v}"
                assert 0.0 <= s <= 1.0, f"Score out of bounds: {s} at h={h}, p={p}, v={v}"
                prev_s = s

    # 2. Monotonicity in H: for all H1 <= H2, S(P, H1, V) <= S(P, H2, V)
    for p in [0.0, 0.10, 0.20, 0.29, 0.30, 0.50, 0.75, 1.0]:
        for v in [0.0, 0.20, 0.50, 0.80, 1.0]:
            prev_s = -1.0
            for h in grid:
                s = compute_composite_score(h, p, v)
                assert s >= prev_s - 1e-9, f"Non-monotonic in H at p={p}, h={h}, v={v}"
                assert 0.0 <= s <= 1.0, f"Score out of bounds: {s} at p={p}, h={h}, v={v}"
                prev_s = s

    # 3. Monotonicity in V: for all V1 <= V2, S(P, H, V1) <= S(P, H, V2)
    for p in [0.0, 0.20, 0.50, 0.80, 1.0]:
        for h in [0.0, 0.25, 0.55, 0.75, 0.80]:
            prev_s = -1.0
            for v in grid:
                s = compute_composite_score(h, p, v)
                assert s >= prev_s - 1e-9, f"Non-monotonic in V at p={p}, h={h}, v={v}"
                assert 0.0 <= s <= 1.0, f"Score out of bounds: {s} at p={p}, h={h}, v={v}"
                prev_s = s

    # 4. Benign boundary: H <= 0.25, P < 0.30, V == 0.0 -> strictly < 0.40 (ALLOW)
    for h in [0.0, 0.10, 0.20, 0.25]:
        for p in [0.0, 0.05, 0.10, 0.15, 0.20, 0.25, 0.29]:
            assert compute_composite_score(h, p, 0.0) < 0.40

    # 5. Boundary behavior at H >= 0.80 forces immediate BLOCK (S = 1.0)
    for p in [0.0, 0.20, 0.50, 0.90, 1.0]:
        for v in [0.0, 0.30, 0.70, 1.0]:
            assert compute_composite_score(0.80, p, v) == 1.0
            assert compute_composite_score(0.95, p, v) == 1.0


def test_single_rule_heuristic_short_circuit_invariant() -> None:
    """Verifies that RULE:TAX_ARREST_THREAT (0.80) is the only single rule reaching H >= 0.80."""
    high_rules = [(name, weight) for name, _, weight in HEURISTIC_RULES if weight >= 0.80]
    # Exactly one single rule should reach 0.80 independently
    assert len(high_rules) == 1
    assert high_rules[0][0] == "RULE:TAX_ARREST_THREAT"
    assert high_rules[0][1] == 0.80

    # All other rules must be strictly < 0.80
    lower_rules = [
        (name, weight) for name, _, weight in HEURISTIC_RULES if name != "RULE:TAX_ARREST_THREAT"
    ]
    for name, weight in lower_rules:
        assert weight <= 0.75, f"Rule {name} has weight {weight} >= 0.80"


def test_template_family_group_leakage_prevention() -> None:
    """Verifies that template-family grouping strictly prevents cross-fold leakage."""
    from app.telecom.train_onnx_model import build_augmented_dataset
    from sklearn.model_selection import StratifiedGroupKFold

    # 1. Synthetic test: create template variants and verify split prevents family leakage
    toy_texts = [
        "Variant A1 of template Alpha",
        "Variant A2 of template Alpha",
        "Variant B1 of template Beta",
        "Variant B2 of template Beta",
        "Variant G1 of template Gamma",
        "Variant G2 of template Gamma",
        "Variant D1 of template Delta",
        "Variant D2 of template Delta",
    ]
    toy_labels = [0, 0, 1, 1, 0, 0, 1, 1]
    toy_groups = [
        "group_alpha",
        "group_alpha",
        "group_beta",
        "group_beta",
        "group_gamma",
        "group_gamma",
        "group_delta",
        "group_delta",
    ]

    sgkf = StratifiedGroupKFold(n_splits=2, shuffle=True, random_state=42)
    for tr_idx, v_idx in sgkf.split(toy_texts, toy_labels, groups=toy_groups):
        tr_g = {toy_groups[i] for i in tr_idx}
        v_g = {toy_groups[i] for i in v_idx}
        assert tr_g.isdisjoint(v_g), "Synthetic template variant leaked between train and val"

    # 2. Production dataset test: verify actual dataset split without singleton inflation (SF-008)
    from collections import Counter

    texts, labels, groups = build_augmented_dataset()
    assert len(texts) == len(labels) == len(groups)
    assert len(set(groups)) >= 40
    assert min(Counter(groups).values()) >= 2

    sgkf_prod = StratifiedGroupKFold(n_splits=5, shuffle=True, random_state=42)
    train_idx, val_idx = next(sgkf_prod.split(texts, labels, groups=groups))
    groups_train = {groups[i] for i in train_idx}
    groups_val = {groups[i] for i in val_idx}
    assert groups_train.isdisjoint(groups_val), "Production template family leakage detected"


def test_production_runtime_vs_evaluation_scoring_parity() -> None:
    """Verifies scoring parity between production runtime inference and evaluation scoring."""
    engine = get_inference_engine()

    test_messages = [
        "Your Google verification code is 849201. Do not share this code.",
        "URGENT: Chase Bank alert. Account suspended! Verify at http://bit.ly/chase-verify-now",
        "USPS Alert: Package 928301 held. Pay customs fee now.",
        "IRS FINAL NOTICE: Arrest warrant issued for delinquent taxes.",
        "Please review our updated privacy policy at https://company.com/privacy-policy",
        "Your package is out for delivery with UPS Ground and will arrive by 5 PM.",
        "Dinner was delicious, thanks for having us over!",
        "You have (1) pending package awaiting clearance. Confirm: http://dhl-clearance.net",
    ]

    for msg in test_messages:
        # Production runtime scoring (content-only, velocity=0)
        prod_res = engine.predict(msg)

        # Evaluation scoring path (strictly validated probability)
        from app.telecom.onnx_engine import validate_ml_probability

        eval_h, eval_signals = evaluate_heuristics(msg)
        eval_p = validate_ml_probability(engine.predict_proba_batch([msg])[0])
        eval_composite = compute_composite_score(
            heuristic_score=eval_h,
            onnx_probability=eval_p,
            velocity_score=0.0,
        )

        # Both paths must match to numerical precision
        assert abs(prod_res.fraud_score - eval_composite) < 1e-6, (
            f"Composite mismatch on '{msg}': prod={prod_res.fraud_score}, eval={eval_composite}"
        )
        assert abs(prod_res.heuristic_score - eval_h) < 1e-6, (
            f"Heuristic mismatch on '{msg}': prod={prod_res.heuristic_score}, eval={eval_h}"
        )


def test_calibrated_classifier_cv_platt_parity() -> None:
    """Verifies Platt sigmoid calibration parity between scikit-learn
    and the exported ONNX model.
    """
    from pathlib import Path

    from app.telecom.train_onnx_model import build_augmented_dataset
    from sklearn.calibration import CalibratedClassifierCV
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import Pipeline

    engine = get_inference_engine()
    model_path = Path("app/telecom/models/sms_fraud_model.onnx")
    if not model_path.exists():
        model_path = Path("sentinelflow/backend/app/telecom/models/sms_fraud_model.onnx")

    assert model_path.exists(), "Exported ONNX model artifact must exist"

    sample_texts = [
        "Your security code is 849201. Do not share.",
        "URGENT: Chase Bank alert. Account suspended! Verify at http://bit.ly/chase",
        "Hey! Are you still free for lunch today?",
        "Toll violation notice: Pay $4.50 now to avoid suspension: http://toll-pay.xyz",
        "Bitstamp: Withdrawal of 2.50 ETH completed to wallet address 0x71C... TxId available in account history.",
    ]

    # ONNX probabilities
    onnx_probs = engine.predict_proba_batch(sample_texts)
    for p in onnx_probs:
        assert 0.0 <= p <= 1.0, f"ONNX probability {p} outside [0, 1]"

    # Quick scikit-learn reference pipeline matching GroupKFold(5) production calibration
    from app.telecom.train_onnx_model import (
        _create_tfidf_vectorizer,
        build_production_calibration_splits,
    )

    texts, labels, groups = build_augmented_dataset()
    prod_splits = build_production_calibration_splits(texts, labels, groups, n_splits=5)
    base_clf = LogisticRegression(C=1.5, class_weight="balanced", max_iter=1000, random_state=42)
    calibrated_clf = CalibratedClassifierCV(
        base_clf,
        method="sigmoid",
        cv=prod_splits,
        ensemble="auto",
    )
    pipe = Pipeline(
        [
            ("tfidf", _create_tfidf_vectorizer()),
            ("clf", calibrated_clf),
        ]
    )
    pipe.fit(texts, labels)
    sk_probs = pipe.predict_proba(sample_texts)[:, 1].tolist()

    for p_onnx, p_sk in zip(onnx_probs, sk_probs, strict=True):
        assert abs(p_onnx - p_sk) < 1e-5, f"Calibration parity drift: ONNX={p_onnx}, Sklearn={p_sk}"


def test_onnx_sklearn_full_benchmark_parity() -> None:
    """Verifies ONNX Runtime vs scikit-learn probability parity across all 400 benchmark samples."""
    import json
    from pathlib import Path

    from app.telecom.evaluate_model import get_held_out_evaluation_set
    from app.telecom.train_onnx_model import (
        _create_tfidf_vectorizer,
        build_augmented_dataset,
        build_production_calibration_splits,
    )
    from sklearn.calibration import CalibratedClassifierCV
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import Pipeline

    engine = get_inference_engine()
    benchmark_texts, _ = get_held_out_evaluation_set()
    assert len(benchmark_texts) == 400

    # Fit production-equivalent scikit-learn reference pipeline (GroupKFold(5))
    texts, labels, groups = build_augmented_dataset()
    prod_splits = build_production_calibration_splits(texts, labels, groups, n_splits=5)
    calibrated_clf = CalibratedClassifierCV(
        estimator=LogisticRegression(
            C=1.5, class_weight="balanced", max_iter=1000, random_state=42
        ),
        method="sigmoid",
        cv=prod_splits,
        ensemble="auto",
    )
    pipe = Pipeline(
        [
            ("tfidf", _create_tfidf_vectorizer()),
            ("clf", calibrated_clf),
        ]
    )
    pipe.fit(texts, labels)

    sk_probs = pipe.predict_proba(benchmark_texts)[:, 1]
    onnx_probs = np.array(engine.predict_proba_batch(benchmark_texts))

    abs_diffs = np.abs(sk_probs - onnx_probs)
    max_diff = float(np.max(abs_diffs))
    mean_diff = float(np.mean(abs_diffs))
    large_diff_count = int(np.sum(abs_diffs > 1e-5))

    assert max_diff < 1e-5, f"Maximum ONNX/Sklearn probability divergence exceeded 1e-5: {max_diff}"
    assert mean_diff < 1e-6, f"Mean ONNX/Sklearn probability divergence exceeded 1e-6: {mean_diff}"
    assert large_diff_count == 0, f"Found {large_diff_count} samples with divergence > 1e-5"

    # Decision parity: 100% agreement (400/400) across all thresholds (0.40, 0.50, 0.75)
    sk_decision = sk_probs >= 0.50
    onnx_decision = onnx_probs >= 0.50
    assert np.array_equal(sk_decision, onnx_decision), "Decision disparity at binary threshold 0.50"

    sk_tier2 = sk_probs >= 0.75
    onnx_tier2 = onnx_probs >= 0.75
    assert np.array_equal(sk_tier2, onnx_tier2), "Decision disparity at Tier 2 threshold 0.75"

    tier1_crossings = int(np.sum((sk_probs >= 0.40) != (onnx_probs >= 0.40)))
    assert tier1_crossings == 0, (
        f"Unexpected decision disparity at Tier 1 (0.40): {tier1_crossings} samples"
    )

    # Verify canonical 400-row sample-level artifact exists and has 100% verdict parity
    pred_path = Path("app/telecom/benchmark_predictions_400.json")
    if not pred_path.exists():
        pred_path = Path("sentinelflow/backend/app/telecom/benchmark_predictions_400.json")
    assert pred_path.exists(), (
        "Canonical 400-row benchmark_predictions_400.json artifact must exist"
    )
    rows = json.loads(pred_path.read_text(encoding="utf-8"))
    assert len(rows) == 400
    assert all(r["verdict_match"] is True for r in rows), (
        "Every sample in benchmark_predictions_400.json must match verdicts"
    )
    assert max(r["prob_abs_diff"] for r in rows) < 1e-5


def test_template_family_grouping_under_and_over_grouping() -> None:
    """Verifies template family extractor prevents both under-grouping and over-grouping."""
    from app.telecom.train_onnx_model import extract_template_family_id

    # 1. Under-grouping prevention: Templates that differ only by brand/entity name MUST share group
    chase_alert = "URGENT: Chase security alert! Unusual sign-in detected. Confirm identity: http://verify.info"
    wells_alert = "URGENT: Wells Fargo security alert! Unusual sign-in detected. Confirm identity: http://verify.info"
    citi_alert = "URGENT: Citibank security alert! Unusual sign-in detected. Confirm identity: http://verify.info"

    fam_chase = extract_template_family_id(chase_alert, 1)
    fam_wells = extract_template_family_id(wells_alert, 1)
    fam_citi = extract_template_family_id(citi_alert, 1)

    assert fam_chase == fam_wells == fam_citi, (
        f"Under-grouping detected: Different family IDs for identical brand templates: "
        f"{fam_chase} vs {fam_wells} vs {fam_citi}"
    )

    # 2. Over-grouping prevention: Structurally distinct templates MUST remain in distinct families
    msg_2fa = "Your verification code is 849201. It expires in 5 minutes."
    msg_statement = "Your checking account monthly statement is ready to view."
    msg_arrest = "IRS FINAL NOTICE: You owe delinquent taxes. Arrest warrant issued."
    msg_flight = "Flight confirmation #4020. Check-in opens 24 hours prior."

    fams = {
        extract_template_family_id(msg_2fa, 0),
        extract_template_family_id(msg_statement, 0),
        extract_template_family_id(msg_arrest, 1),
        extract_template_family_id(msg_flight, 0),
    }
    assert len(fams) == 4, (
        f"Over-grouping detected: distinct messages merged into {len(fams)} families"
    )


def test_template_family_grouping_cross_validation_disjointness() -> None:
    """Verifies that all 5 cross-validation folds have strictly zero template family leakage."""
    from app.telecom.train_onnx_model import build_augmented_dataset
    from sklearn.model_selection import StratifiedGroupKFold

    texts, labels, template_family_ids = build_augmented_dataset()
    sgkf = StratifiedGroupKFold(n_splits=5, shuffle=True, random_state=42)

    for fold, (train_idx, val_idx) in enumerate(
        sgkf.split(texts, labels, groups=template_family_ids)
    ):
        train_groups = {template_family_ids[i] for i in train_idx}
        val_groups = {template_family_ids[i] for i in val_idx}

        overlap = train_groups.intersection(val_groups)
        assert len(overlap) == 0, (
            f"Fold {fold} has {len(overlap)} overlapping template families: {overlap}"
        )

        y_train = [labels[i] for i in train_idx]
        y_val = [labels[i] for i in val_idx]
        assert y_train.count(0) > 0 and y_train.count(1) > 0, (
            f"Fold {fold} train split has empty class"
        )
        assert y_val.count(0) > 0 and y_val.count(1) > 0, f"Fold {fold} val split has empty class"


def test_family_impersonation_rule_precision_and_alternative_channels() -> None:
    """Verifies refined RULE:FAMILY_IMPERSONATION_MESSAGING_LURE precision and coverage."""
    engine = get_inference_engine()

    # 1. Legitimate phone repair notifications MUST NOT trigger either family-impersonation rule and MUST be ALLOW
    legit_repairs = [
        "Hi John, your broken phone screen is repaired and ready for pickup. Message us on WhatsApp for questions.",
        "Repair quote: Your cracked screen repair is completed at the service center. Technician note on WhatsApp.",
        "Your mobile device repair is ready for pickup at our Main Street counter.",
    ]
    for msg in legit_repairs:
        score, signals = engine.evaluate_heuristics(msg)
        assert "RULE:FAMILY_IMPERSONATION_MESSAGING_LURE" not in signals, (
            f"False positive rule trigger on repair message: {msg}"
        )
        assert "RULE:FAMILY_IMPERSONATION_AMBIGUOUS_P2P" not in signals, (
            f"False positive ambiguous trigger on repair message: {msg}"
        )
        res = engine.predict(msg)
        assert res.verdict == "ALLOW", f"Repair message not ALLOW: {msg} -> {res.verdict}"

    # 2. Casual conversations about broken phones MUST NOT trigger either family-impersonation rule
    casual_chats = [
        "Hey, my phone broke so I'm using an old one, text me on WhatsApp",
        "Can you pick up my repaired phone from the shop?",
    ]
    for msg in casual_chats:
        score, signals = engine.evaluate_heuristics(msg)
        assert "RULE:FAMILY_IMPERSONATION_MESSAGING_LURE" not in signals, (
            f"False positive rule trigger on casual chat: {msg}"
        )
        assert "RULE:FAMILY_IMPERSONATION_AMBIGUOUS_P2P" not in signals, (
            f"False positive ambiguous trigger on casual chat: {msg}"
        )

    # 3. Adversarial smishing family lures (WhatsApp redirection) MUST trigger
    smish_whatsapp = (
        "Hey mom my phone screen just cracked completely, borrowing friend's phone. "
        "Text my temporary WhatsApp: wa.me/19175552000"
    )
    score, signals = engine.evaluate_heuristics(smish_whatsapp)
    assert "RULE:FAMILY_IMPERSONATION_MESSAGING_LURE" in signals
    assert score >= 0.65

    # 4. Alternative payment channel smishing lures (Zelle, Venmo) MUST trigger
    smish_venmo = "Hi dad, dropped my phone in water, using temporary number. Please send $350 via Venmo for emergency rent."
    score_v, signals_v = engine.evaluate_heuristics(smish_venmo)
    assert "RULE:FAMILY_IMPERSONATION_MESSAGING_LURE" in signals_v
    assert score_v >= 0.65

    smish_zelle = "Hey mum, broke my phone and lost my SIM. Need to pay an urgent bill, can you transfer $450 to my Zelle?"
    score_z, signals_z = engine.evaluate_heuristics(smish_zelle)
    assert "RULE:FAMILY_IMPERSONATION_MESSAGING_LURE" in signals_z
    assert score_z >= 0.65


def test_legitimate_bank_fraud_alerts_allow_verdict() -> None:
    """Verifies that legitimate two-way interactive bank fraud verification alerts pass with ALLOW."""
    engine = get_inference_engine()

    benign_bank_alerts = [
        "Chase Fraud Alert: Did you attempt $35.50 at Chevron? Reply YES or NO. Msg&data rates apply.",
        "Wells Fargo Fraud Alert: Did you attempt $89.20 at Target? Reply YES or NO.",
        "Citi Security Alert: Unusual charge of $120.00 at Walmart. Text 1 if authorized, 2 if not.",
        "Bank of America Alert: Did you authorize $45.00 transaction at Shell? Reply Y or N. FreeMsg.",
    ]
    for msg in benign_bank_alerts:
        res = engine.predict(msg)
        assert res.verdict == "ALLOW", (
            f"Legitimate bank alert received {res.verdict} (fraud_score={res.fraud_score}): {msg}"
        )
        assert res.fraud_score < 0.40


def test_mathematical_monotonicity_and_h065_derivation() -> None:
    """Verifies composite scoring mathematical invariants and H=0.65 escalation threshold."""
    # 1. H=0.65 with P=0.0 MUST NOT trigger Tier 1 (0.40)
    score_p0 = compute_composite_score(
        heuristic_score=0.65, onnx_probability=0.0, velocity_score=0.0
    )
    assert score_p0 == 0.3325, f"Expected exactly 0.3325, got {score_p0}"
    assert score_p0 < 0.40, "H=0.65 alone must NOT escalate to Tier 1 without baseline ML suspicion"

    # 2. P required to reach 0.40 with H=0.65 is ~0.1012
    score_p_just_below = compute_composite_score(
        heuristic_score=0.65, onnx_probability=0.10, velocity_score=0.0
    )
    assert score_p_just_below < 0.40

    score_p_reaches_tier1 = compute_composite_score(
        heuristic_score=0.65, onnx_probability=0.1012, velocity_score=0.0
    )
    assert score_p_reaches_tier1 >= 0.40

    # 3. Authoritative override H >= 0.80 forces S=1.0 regardless of P
    assert (
        compute_composite_score(heuristic_score=0.80, onnx_probability=0.0, velocity_score=0.0)
        == 1.0
    )
    assert (
        compute_composite_score(heuristic_score=0.85, onnx_probability=0.0, velocity_score=0.0)
        == 1.0
    )


@pytest.mark.asyncio
async def test_multi_dimensional_velocity_tracking() -> None:
    """Verifies velocity tracking across domain/prefix dimensions for SIM-farm detection."""
    store = RedisVelocityStore(redis_url="redis://127.0.0.1:59999/9")  # In-memory mode
    phishing_domain = "chase-update-account.xyz"

    # Distributed SIM-farm: rotating sender numbers, but reusing same phishing domain
    last_res = None
    for i in range(10):
        sender_rotated = f"+1555000{i:04d}"
        msg = f"Alert: Verify account immediately at http://{phishing_domain}/login"
        last_res = await store.record_and_evaluate(
            sender=sender_rotated,
            message=msg,
        )

    assert last_res is not None
    assert last_res.domain_count_60s >= 8
    assert "VELOCITY:DOMAIN_BURST_60S" in last_res.signals
    assert last_res.risk_contribution >= 0.30
    assert last_res.url_domain == phishing_domain


@pytest.mark.asyncio
async def test_chaos_redis_connection_refused_fallback() -> None:
    """Failure Mode 1: Verifies immediate fail-open to in-memory deque on Redis refusal."""
    dead_store = RedisVelocityStore(redis_url="redis://127.0.0.1:59999/9")

    # First call encounters connection error and immediately fails open
    res1 = await dead_store.record_and_evaluate(
        sender="+15551110001",
        ip="192.0.2.10",
    )
    assert res1.velocity_10s == 1
    assert dead_store._use_in_memory_fallback is True

    # Second call continues in-memory without attempting failed network socket
    res2 = await dead_store.record_and_evaluate(
        sender="+15551110001",
        ip="192.0.2.10",
    )
    assert res2.velocity_10s == 2


@pytest.mark.asyncio
async def test_chaos_redis_socket_timeout_circuit_breaker() -> None:
    """Failure Mode 2: Verifies that elevated latency/timeout triggers the 30s circuit breaker."""
    store = RedisVelocityStore(redis_url="redis://127.0.0.1:59999/9")

    # Mock client pipeline to raise a socket TimeoutError
    mock_client = MagicMock()
    mock_pipeline = MagicMock()

    async def raise_timeout(*args: Any, **kwargs: Any) -> Any:
        raise TimeoutError("Simulated Redis socket timeout exceeding 15ms SLA budget")

    mock_pipeline.__aenter__.return_value = mock_pipeline
    mock_pipeline.__aexit__.side_effect = raise_timeout
    mock_client.pipeline.return_value = mock_pipeline

    store._client = mock_client
    store._use_in_memory_fallback = False

    res = await store.record_and_evaluate(sender="+15552220002")
    assert res.velocity_10s == 1
    # Circuit breaker must be active
    assert store._use_in_memory_fallback is True


@pytest.mark.asyncio
async def test_chaos_redis_circuit_breaker_automatic_recovery() -> None:
    """Failure Mode 3: Verifies automatic recovery after circuit breaker window expires."""
    store = RedisVelocityStore(redis_url="redis://127.0.0.1:59999/9")
    store._circuit_cooldown_seconds = 0.05  # Short 50ms cooldown for fast test

    # Trip circuit breaker
    store._use_in_memory_fallback = True
    assert store._use_in_memory_fallback is True

    # Wait for cooldown to elapse
    await asyncio.sleep(0.06)

    # Circuit breaker has healed and will attempt normal path
    assert store._use_in_memory_fallback is False


def test_chaos_onnx_inference_failure_fallback_to_heuristics() -> None:
    """Failure Mode 4: Verifies ONNX session failure gracefully falls back to heuristic engine."""
    engine = OnnxInferenceEngine()

    # Mock session.run to simulate C++ runtime exception
    mock_session = MagicMock()
    mock_session.run.side_effect = RuntimeError("Simulated AVX-512 ONNX CPU fault")
    engine._session = mock_session
    engine.session = mock_session

    fraud_text = "IRS FINAL NOTICE: Delinquent tax payment due. Arrest warrant issued!"
    res = engine.predict(fraud_text)

    assert "ENGINE:ONNX_FALLBACK" in res.signals
    assert "RULE:TAX_ARREST_THREAT" in res.signals
    assert res.verdict == "BLOCK"
    assert res.fraud_score >= 0.75


@pytest.mark.asyncio
async def test_chaos_multi_worker_degraded_counter_isolation() -> None:
    """Failure Mode 5: Verifies documented multi-worker degraded counter isolation trade-off."""
    # Worker 1 and Worker 2 run in isolated fallback mode (simulating separate Uvicorn processes)
    worker_1 = RedisVelocityStore(redis_url="redis://127.0.0.1:59999/9")
    worker_2 = RedisVelocityStore(redis_url="redis://127.0.0.1:59999/9")
    target_sender = "+15558889999"

    # Round-robin: 3 requests to worker 1, 3 requests to worker 2 (6 total)
    for _ in range(3):
        await worker_1.record_and_evaluate(sender=target_sender)
        await worker_2.record_and_evaluate(sender=target_sender)

    # Documented trade-off: each worker maintains independent in-memory state
    res_w1 = await worker_1.record_and_evaluate(sender=target_sender)
    res_w2 = await worker_2.record_and_evaluate(sender=target_sender)

    # Each worker has recorded 4 events locally (not 8)
    assert res_w1.velocity_10s == 4
    assert res_w2.velocity_10s == 4


def test_onnx_patch_adversarial_edge_cases_and_idempotency() -> None:
    """Verifies patch_skl2onnx_tfidf_bugs across 12 adversarial input categories and idempotency."""
    import onnx
    import onnxruntime as ort
    from app.telecom.evaluate_model import _compute_verdict
    from app.telecom.onnx_engine import compute_composite_score, evaluate_heuristics
    from app.telecom.train_onnx_model import (
        _create_tfidf_vectorizer,
        build_augmented_dataset,
        patch_skl2onnx_tfidf_bugs,
    )
    from onnx import TensorProto, helper
    from skl2onnx import to_onnx
    from skl2onnx.common.data_types import StringTensorType
    from sklearn.calibration import CalibratedClassifierCV
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import Pipeline

    texts, labels, _ = build_augmented_dataset()
    pipe = Pipeline(
        [
            ("tfidf", _create_tfidf_vectorizer()),
            (
                "clf",
                CalibratedClassifierCV(
                    estimator=LogisticRegression(
                        C=1.5, class_weight="balanced", max_iter=1000, random_state=42
                    ),
                    method="sigmoid",
                    cv=5,
                ),
            ),
        ]
    )
    pipe.fit(texts, labels)
    tfidf_step = pipe.named_steps["tfidf"]

    raw_onnx = to_onnx(pipe, initial_types=[("text", StringTensorType([None, 1]))], target_opset=14)
    patched_once = patch_skl2onnx_tfidf_bugs(raw_onnx, tfidf_step)
    bytes_once = patched_once.SerializeToString()

    # 1. Verify second call on already-patched model is strictly idempotent
    patched_twice = patch_skl2onnx_tfidf_bugs(patched_once, tfidf_step)
    bytes_twice = patched_twice.SerializeToString()
    assert bytes_once == bytes_twice, (
        "patch_skl2onnx_tfidf_bugs must be byte-for-byte idempotent on second call"
    )

    # 2. Verify structural pre-condition checks raise RuntimeError on invalid graphs
    empty_model = onnx.ModelProto()
    with pytest.raises(RuntimeError, match="TfIdfVectorizer"):
        patch_skl2onnx_tfidf_bugs(empty_model, tfidf_step)

    corrupted_model = onnx.ModelProto()
    corrupted_model.CopyFrom(
        to_onnx(pipe, initial_types=[("text", StringTensorType([None, 1]))], target_opset=14)
    )
    kept_nodes = [n for n in corrupted_model.graph.node if n.op_type != "Log"]
    del corrupted_model.graph.node[:]
    corrupted_model.graph.node.extend(kept_nodes)
    with pytest.raises(RuntimeError, match="sublinear_tf"):
        patch_skl2onnx_tfidf_bugs(corrupted_model, tfidf_step)

    # 3. Evaluate all 12 adversarial input categories against Scikit-Learn and ONNX Runtime
    adversarial_cases = [
        ("1_empty", ""),
        ("2_whitespace_punct", "   ... !!! ??? ---   "),
        ("3_pure_oov", "xyzzyx plugh ZQJX qwertyuiop"),
        ("4_single_char", "a b c 1 2 3 x y z"),
        ("5_emojis_unicode", "🚨🔥💸 Пожалуйста подтвердите 銀行"),
        ("6_homoglyphs_bigram", "РayРal: confirm аccount on windows"),
        ("7_high_tf_unigram", "urgent " * 50),
        ("8_high_tf_dead_bigram", "on windows " * 25),
        ("9_dense_bigrams", "tap to approve login attempt from firefox on windows"),
        ("10_long_10k", "account update verify login " * 400),
        ("11_control_chars", "urgent\n\ton\twindows\r\nverify\x0bcode"),
        ("12_decimals_currency", "$0.00 $1,234.56 2.50 ETH 99.9% #10000"),
    ]
    assert len(adversarial_cases) == 12

    def _build_session_with_tfidf_output(serialized_bytes: bytes) -> ort.InferenceSession:
        proto = onnx.load_from_string(serialized_bytes)
        proto.graph.output.append(
            helper.make_tensor_value_info("tfidftr_norm", TensorProto.FLOAT, [None, None])
        )
        return ort.InferenceSession(proto.SerializeToString(), providers=["CPUExecutionProvider"])

    sess_once = _build_session_with_tfidf_output(bytes_once)
    sess_twice = _build_session_with_tfidf_output(bytes_twice)
    in_name = sess_once.get_inputs()[0].name

    for case_name, text in adversarial_cases:
        sk_vec = tfidf_step.transform([text]).toarray()[0].astype(np.float64)
        sk_prob = float(pipe.predict_proba([text])[0, 1])

        in_tensor = np.array([[text]], dtype=object)
        outs_once = sess_once.run(None, {in_name: in_tensor})
        outs_twice = sess_twice.run(None, {in_name: in_tensor})

        ox_prob_1 = float(outs_once[1][0][1])
        ox_vec_1 = outs_once[2][0].astype(np.float64)
        ox_prob_2 = float(outs_twice[1][0][1])
        ox_vec_2 = outs_twice[2][0].astype(np.float64)

        assert not np.isnan(ox_vec_1).any() and not np.isinf(ox_vec_1).any(), (
            f"NaN/Inf in vector for {case_name}"
        )
        assert not np.isnan(ox_prob_1) and not np.isinf(ox_prob_1), (
            f"NaN/Inf in prob for {case_name}"
        )

        # Idempotency: exact 0.0 difference between 1x and 2x patched models
        assert ox_prob_1 == ox_prob_2, f"Idempotency prob mismatch on {case_name}"
        assert np.array_equal(ox_vec_1, ox_vec_2), f"Idempotency vector mismatch on {case_name}"

        # Parity with Scikit-Learn
        vec_max_diff = float(np.max(np.abs(sk_vec - ox_vec_1)))
        prob_diff = abs(sk_prob - ox_prob_1)
        assert vec_max_diff < 1e-6, f"TF-IDF vector diff {vec_max_diff} >= 1e-6 on {case_name}"
        assert prob_diff < 1e-5, f"Probability diff {prob_diff} >= 1e-5 on {case_name}"

        h_score, _ = evaluate_heuristics(text)
        sk_comp = compute_composite_score(
            heuristic_score=h_score, onnx_probability=sk_prob, velocity_score=0.0
        )
        ox_comp = compute_composite_score(
            heuristic_score=h_score, onnx_probability=ox_prob_1, velocity_score=0.0
        )
        assert abs(sk_comp - ox_comp) < 1e-5, f"Composite score diff on {case_name}"
        assert _compute_verdict(sk_comp) == _compute_verdict(ox_comp), (
            f"Verdict mismatch on {case_name}"
        )


@pytest.mark.parametrize(
    (
        "case_id",
        "heuristic_score",
        "onnx_probability",
        "velocity_score",
        "expected_score",
        "expected_verdict",
    ),
    [
        # Category 1: Exact 4-decimal rounding & operational tier threshold boundaries
        ("round_t1_below_039994", 0.0, 0.39994, 0.0, 0.3999, "ALLOW"),
        ("round_t1_above_039996", 0.0, 0.39996, 0.0, 0.4000, "FLAG"),
        ("round_t2_below_074994", 0.0, 0.74994, 0.0, 0.7499, "FLAG"),
        ("round_t2_above_074996", 0.0, 0.74996, 0.0, 0.7500, "BLOCK"),
        ("exact_tier1_04000", 0.0, 0.4000, 0.0, 0.4000, "FLAG"),
        ("exact_tier2_07500", 0.0, 0.7500, 0.0, 0.7500, "BLOCK"),
        # Category 2: Gate alpha(P, H) dead-zone, partial region, and saturation boundaries
        ("gate_dead_zone_h_edge", 0.30, 0.0, 0.0, 0.0000, "ALLOW"),
        ("gate_dead_zone_corner", 0.30, 0.15, 0.0, 0.1500, "ALLOW"),
        ("gate_dead_zone_interior", 0.25, 0.12, 0.0, 0.1200, "ALLOW"),
        ("gate_partial_alpha_p_050", 0.20, 0.275, 0.0, 0.3004, "ALLOW"),
        ("gate_partial_alpha_h_050", 0.425, 0.0, 0.0, 0.0931, "ALLOW"),
        ("gate_saturated_by_p", 0.20, 0.40, 0.0, 0.4420, "FLAG"),
        ("gate_saturated_by_h", 0.55, 0.0, 0.0, 0.2675, "ALLOW"),
        # Category 3: Orthogonal signal extremes
        ("orthogonal_zero_all", 0.0, 0.0, 0.0, 0.0000, "ALLOW"),
        ("orthogonal_high_ml_zero_h", 0.0, 0.85, 0.0, 0.8500, "BLOCK"),
        ("orthogonal_h065_p0_allow", 0.65, 0.0, 0.0, 0.3325, "ALLOW"),
        ("orthogonal_h065_p_below_tier1", 0.65, 0.1010, 0.0, 0.3999, "ALLOW"),
        ("orthogonal_h065_p_crosses_tier1", 0.65, 0.1012, 0.0, 0.4001, "FLAG"),
        ("orthogonal_h065_p_below_tier2", 0.65, 0.6253, 0.0, 0.7499, "FLAG"),
        ("orthogonal_h065_p_crosses_tier2", 0.65, 0.6255, 0.0, 0.7500, "BLOCK"),
        # Category 4: Authoritative high-risk override boundary (H >= 0.80)
        ("override_just_below_07999", 0.7999, 0.0, 0.0, 0.4299, "FLAG"),
        ("override_exact_08000", 0.8000, 0.0, 0.0, 1.0000, "BLOCK"),
        ("override_compound_09500", 0.9500, 0.0, 0.0, 1.0000, "BLOCK"),
        # Category 6a: Velocity probabilistic union S_content + V * (1 - S_content)
        ("velocity_union_zero", 0.0, 0.20, 0.0, 0.2000, "ALLOW"),
        ("velocity_union_025_crosses_flag", 0.0, 0.20, 0.25, 0.4000, "FLAG"),
        ("velocity_union_050_mid", 0.0, 0.20, 0.50, 0.6000, "FLAG"),
        ("velocity_union_100_max", 0.0, 0.20, 1.00, 1.0000, "BLOCK"),
        ("velocity_union_blended_content", 0.20, 0.50, 0.25, 0.6512, "FLAG"),
        # Category 7: Defensive clamping on heuristic/velocity bounds (with valid P)
        ("clamp_nan_mixed_h", float("nan"), 0.50, 0.0, 0.5000, "FLAG"),
        ("clamp_pos_inf_h", float("inf"), 0.0, 0.0, 1.0000, "BLOCK"),
        ("clamp_pos_inf_v", 0.0, 0.20, float("inf"), 1.0000, "BLOCK"),
    ],
)
def test_composite_scoring_decision_matrix(
    case_id: str,
    heuristic_score: float,
    onnx_probability: float,
    velocity_score: float,
    expected_score: float,
    expected_verdict: str,
) -> None:
    """Locks down every boundary, gate region, override, and defensive clamp of composite scoring."""
    from app.telecom.evaluate_model import _compute_verdict

    score = compute_composite_score(
        heuristic_score=heuristic_score,
        onnx_probability=onnx_probability,
        velocity_score=velocity_score,
    )

    assert not math.isnan(score) and not math.isinf(score), (
        f"{case_id} yielded non-finite score {score}"
    )
    assert 0.0 <= score <= 1.0, f"{case_id} score {score} outside [0.0, 1.0]"
    assert score == expected_score, f"{case_id}: expected {expected_score}, got {score}"

    eval_verdict = _compute_verdict(score)
    gateway_verdict = "BLOCK" if score >= 0.75 else ("FLAG" if score >= 0.40 else "ALLOW")
    assert eval_verdict == gateway_verdict == expected_verdict, (
        f"{case_id}: verdict mismatch eval={eval_verdict}, gateway={gateway_verdict}, expected={expected_verdict}"
    )


@pytest.mark.parametrize(
    ("case_id", "message", "expected_score", "expected_rules", "expect_compound"),
    [
        (
            "no_rules_matched",
            "Hey Alex, picking up coffee on 4th Street at 2 PM.",
            0.0,
            [],
            False,
        ),
        (
            "single_low_risk_rule_no_boost",
            "Your UPS package is out for delivery today.",
            0.20,
            ["RULE:GENERIC_DELIVERY_KEYWORD"],
            False,
        ),
        (
            "single_high_risk_rule_no_boost",
            "IRS FINAL NOTICE: Arrest warrant issued for delinquent taxes.",
            0.80,
            ["RULE:TAX_ARREST_THREAT"],
            False,
        ),
        (
            "two_low_risk_rules_below_050_no_boost",
            "Your UPS package shipped. View invoice status at https://www.example.com/order123",
            0.25,
            ["RULE:STANDALONE_URL", "RULE:GENERIC_DELIVERY_KEYWORD"],
            False,
        ),
        (
            "two_rules_with_high_risk_applies_012_boost",
            "Verify your FedEx parcel unpaid fee here: http://bit.ly/fedex-123",
            0.77,
            ["RULE:HIGH_RISK_SHORTLINK", "RULE:DELIVERY_FEE_SCAM"],
            True,
        ),
        (
            "multi_rule_with_tax_threat_caps_cleanly",
            "IRS FINAL NOTICE: Arrest warrant pending. Resolve immediately at http://irs-settle.xyz",
            0.92,
            ["RULE:SUSPICIOUS_TLD", "RULE:TAX_ARREST_THREAT", "RULE:STANDALONE_URL"],
            True,
        ),
    ],
)
def test_evaluate_heuristics_compound_escalation_matrix(
    case_id: str,
    message: str,
    expected_score: float,
    expected_rules: list[str],
    expect_compound: bool,
) -> None:
    """Verifies Category 5 heuristic rule combinations and +0.12 compound escalation conditions."""
    score, signals = evaluate_heuristics(message)

    assert round(score, 4) == expected_score, f"{case_id}: expected {expected_score}, got {score}"
    for expected_rule in expected_rules:
        assert expected_rule in signals, (
            f"{case_id}: missing expected rule {expected_rule} in {signals}"
        )

    has_compound = "HEURISTIC:COMPOUND_SIGNALS" in signals
    assert has_compound is expect_compound, (
        f"{case_id}: expected compound={expect_compound}, got signals={signals}"
    )


@pytest.mark.asyncio
async def test_api_classify_threshold_rounding_and_redis_outage_degraded_matrix(
    monkeypatch: Any,
) -> None:
    """Verifies /v1/classify 4-decimal rounding boundary parity and Redis outage fallback."""
    from app.telecom.evaluate_model import _compute_verdict
    from app.telecom.onnx_engine import InferenceResult

    class _BoundaryMockEngine:
        def __init__(self, heuristic_score: float, onnx_probability: float) -> None:
            self._h = heuristic_score
            self._p = onnx_probability

        def predict(self, _text: str) -> InferenceResult:
            return InferenceResult(
                verdict=_compute_verdict(compute_composite_score(self._h, self._p, 0.0)),
                fraud_score=compute_composite_score(self._h, self._p, 0.0),
                latency_ms=0.1,
                signals=["ML:TEST_STUB"],
                model_version="1.0.0",
                onnx_probability=self._p,
                heuristic_score=self._h,
            )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1. Verify /v1/classify applies exact 4-decimal rounding at 0.40 and 0.75 boundaries
        boundary_cases = [
            (0.20, 0.249925, 0.3999, "ALLOW"),  # 0.20 + 0.249925 * 0.80 = 0.39994 -> 0.3999
            (0.20, 0.249950, 0.4000, "FLAG"),  # 0.20 + 0.249950 * 0.80 = 0.39996 -> 0.4000
            (0.60, 0.374850, 0.7499, "FLAG"),  # 0.60 + 0.374850 * 0.40 = 0.74994 -> 0.7499
            (0.60, 0.374900, 0.7500, "BLOCK"),  # 0.60 + 0.374900 * 0.40 = 0.74996 -> 0.7500
        ]

        for idx, (p_val, v_contrib, exp_score, exp_verdict) in enumerate(boundary_cases):
            boundary_store = MagicMock()
            boundary_metrics = MagicMock(
                velocity_10s=1,
                velocity_60s=1,
                velocity_1h=1,
                carrier="unknown",
                carrier_risk=0.20,
                ip_count_60s=1,
                signals=["VELOCITY:TEST_STUB"],
                risk_contribution=v_contrib,
            )

            async def _fake_record(
                *_args: Any, _res: Any = boundary_metrics, **_kwargs: Any
            ) -> Any:
                return _res

            boundary_store.record_and_evaluate = _fake_record
            monkeypatch.setattr("app.api.telecom.get_velocity_store", lambda s=boundary_store: s)
            monkeypatch.setattr(
                "app.api.telecom.get_inference_engine",
                lambda p=p_val: _BoundaryMockEngine(0.0, p),
            )

            resp = await client.post(
                "/v1/classify",
                json={
                    "sender": f"+1555333{idx:04d}",
                    "recipient": "+15559990000",
                    "message": "Boundary verification message",
                },
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["fraud_score"] == exp_score
            assert data["verdict"] == exp_verdict
            assert data["verdict"] == _compute_verdict(data["fraud_score"])

        # 2. Verify end-to-end /v1/classify under unreachable Redis (circuit breaker fail-open)
        dead_redis_store = RedisVelocityStore(redis_url="redis://127.0.0.1:59999/9")
        try:
            real_engine = get_inference_engine()
            monkeypatch.setattr("app.api.telecom.get_velocity_store", lambda: dead_redis_store)
            monkeypatch.setattr("app.api.telecom.get_inference_engine", lambda: real_engine)

            neutral_msg = "Your library hold for Clean Architecture is ready for pickup."
            inf_res = real_engine.predict(neutral_msg)

            last_data: dict[str, Any] = {}
            for req_num in range(1, 6):
                resp = await client.post(
                    "/v1/classify",
                    json={
                        "sender": "+15557770001",
                        "recipient": "+14155551234",
                        "message": neutral_msg,
                        "carrier": "TextNow",
                        "ip": "198.51.100.77",
                    },
                )
                assert resp.status_code == 200
                last_data = resp.json()
                assert dead_redis_store._use_in_memory_fallback is True
                assert last_data["velocity"]["velocity_10s"] == req_num

            # Request 5 reaches v10s=5 (+0.35 VELOCITY:BURST_10S) + TextNow (+0.26 CARRIER:HIGH_RISK_VOIP) = 0.61
            expected_fallback_v = 0.61
            expected_fallback_score = compute_composite_score(
                heuristic_score=inf_res.heuristic_score,
                onnx_probability=inf_res.onnx_probability,
                velocity_score=expected_fallback_v,
            )
            assert "VELOCITY:BURST_10S" in last_data["signals"]
            assert "CARRIER:HIGH_RISK_VOIP" in last_data["signals"]
            assert last_data["fraud_score"] == expected_fallback_score
            assert last_data["verdict"] == _compute_verdict(expected_fallback_score)
        finally:
            await dead_redis_store.close()


def test_tax_arrest_threat_contrastive_precision() -> None:
    """Verifies SF-005 contrastive precision on legal/tax/process text without breaking extortion recall."""
    import time

    from app.telecom.evaluate_model import get_held_out_samples_with_metadata

    engine = get_inference_engine()

    # 1. Benign conversational/professional legal & tax texts (including Sample 184) -> ALLOW (S < 0.40, H = 0.0)
    benign_legal_and_tax = [
        "Process server showed up at the neighbors house looking for the previous tenant.",
        "Hi Jordan, our attorney confirmed the court date is scheduled for Thursday at 10:00 AM in Room 4B.",
        "CPA Office: Your 2025 IRS tax return draft is ready for review. Please reply when convenient to discuss.",
        "Municipal Clerk: Your jury duty service reminder for Monday at 8:30 AM has been postponed to next week.",
        "Did you hear the landlord handed the previous tenant a formal eviction notice on apartment 3B yesterday?",
        "Did you read that news article about the magistrate quashing an old bench warrant from the zoning case?",
        "Hey honey, did you remember to file our state tax extension with the CPA before midnight?",
    ]
    for msg in benign_legal_and_tax:
        h_score, h_signals = evaluate_heuristics(msg)
        assert h_score == 0.0, f"Benign legal/tax msg falsely matched heuristics {h_signals}: {msg}"
        assert "RULE:TAX_ARREST_THREAT" not in h_signals

        res = engine.predict(msg)
        assert res.verdict == "ALLOW", (
            f"Expected ALLOW, got {res.verdict} (S={res.fraud_score}): {msg}"
        )
        assert res.fraud_score < 0.40
        assert res.heuristic_score == 0.0

    # 2. True legal/tax extortion smishing lures -> BLOCK (S >= 0.75) with RULE:TAX_ARREST_THREAT
    coercive_extortion_scams = [
        "IRS FINAL NOTICE: Federal arrest warrant issued for delinquent taxes. Call 1-800-555-0199 immediately to avoid arrest.",
        "Magistrate Court Notice: Process server dispatched to your address unless $480 fine is paid today via https://court-fee.xyz/pay",
        "County Magistrate Alert: Process server en route for failure to appear. Call 888-555-0142 within 2 hours to settle court fine.",
        "US Customs Enforcement: Seizure warrant issued under Case #88412 for detained parcel. Pay $320 federal penalty immediately at http://customs-duty.top",
        "Sheriff Warrant Division Badge #4412: Bench warrant pending for citation #9011. Call 1-877-555-0166 within 2 hours to avoid detention.",
        "Urgent Legal Notice: Police arrest warrant pending for unpaid federal tax penalty under Case #55219. Settle balance now at https://tax-resolve.info",
        "IRS FINAL NOTICE: Federal arrest warrant issued for unpaid tax penalty under Case #31022 unless settled immediately.",
    ]
    for msg in coercive_extortion_scams:
        res = engine.predict(msg)
        assert "RULE:TAX_ARREST_THREAT" in res.signals, (
            f"Expected RULE:TAX_ARREST_THREAT on extortion: {msg}"
        )
        assert res.verdict == "BLOCK", (
            f"Expected BLOCK, got {res.verdict} (S={res.fraud_score}): {msg}"
        )
        assert res.fraud_score >= 0.75

    # 3. All 30 smish_legal_extortion benchmark samples (indices 260..289) -> 100% BLOCK recall
    samples = get_held_out_samples_with_metadata()
    assert samples[184]["text"] == benign_legal_and_tax[0]
    legal_extortion_samples = samples[260:290]
    assert len(legal_extortion_samples) == 30
    assert all(s["category_id"] == "smish_legal_extortion" for s in legal_extortion_samples)

    for idx, sample in enumerate(legal_extortion_samples, start=260):
        res = engine.predict(sample["text"])
        assert res.verdict == "BLOCK", (
            f"Benchmark smish_legal_extortion sample {idx} dropped from BLOCK to {res.verdict} (S={res.fraud_score})"
        )
        assert res.fraud_score >= 0.75

    # 4. Worst-case 1600-char latency guard (verifying anchored O(N) scan stays << 15ms SLA)
    long_benign = (
        "Lawyer confirmed court date scheduled with attorney and IRS refund check. " * 22
    )[:1600]
    t0 = time.perf_counter()
    for _ in range(100):
        h_long, _ = evaluate_heuristics(long_benign)
        assert h_long == 0.0
    per_call_ms = ((time.perf_counter() - t0) * 1000.0) / 100.0
    assert per_call_ms < 2.0, (
        f"Heuristic scan latency regression on 1600-char input: {per_call_ms:.3f}ms"
    )


def test_otp_2fa_benign_vs_phishing_contrastive() -> None:
    """Verifies SF-006 URL-free 2FA/OTP precision (0 Tier-2 blocks) vs link/callback 2FA phishing."""
    from app.telecom.evaluate_model import get_held_out_samples_with_metadata

    engine = get_inference_engine()
    samples = get_held_out_samples_with_metadata()

    # 1. Sample 93 + contrastive URL-free A2P 2FA/OTP messages -> ALLOW (S < 0.40, H = 0.0)
    benign_otp_messages = [
        samples[93]["text"],  # Twitter/X: Confirmation code 918203 to verify phone number.
        "Cloudflare: Confirmation code 481920 to verify phone number.",
        "Linear: Enter passcode 739201 to verify your email address.",
        "Notion Verify: Tap to approve login attempt from Chrome browser on macOS.",
        "Vercel security alert: New browser login from Seattle, WA. Ignore if this was you.",
        "Figma security PIN: 618294 for account recovery or to reset password.",
        "DigitalOcean Security: One-time passcode 904182 for authentication and workspace access.",
        "Slack: 6-digit confirmation code 519204 to verify your workspace sign-in.",
    ]
    for msg in benign_otp_messages:
        res = engine.predict(msg)
        assert res.verdict == "ALLOW", (
            f"Expected ALLOW on benign OTP message, got {res.verdict} (S={res.fraud_score}): {msg}"
        )
        assert res.fraud_score < 0.40
        assert res.heuristic_score == 0.0

    # 2. All 25 benchmark benign_2fa_auth_codes samples (indices 75..99) must have 0 Tier-2 BLOCKs
    otp_benchmark = samples[75:100]
    assert len(otp_benchmark) == 25
    assert all(s["category_id"] == "benign_2fa_auth_codes" for s in otp_benchmark)
    tier2_otp_blocks = [
        (idx, engine.predict(sample["text"]))
        for idx, sample in enumerate(otp_benchmark, start=75)
        if engine.predict(sample["text"]).verdict == "BLOCK"
    ]
    assert tier2_otp_blocks == [], f"Unexpected Tier-2 OTP blocks: {tier2_otp_blocks}"

    # 3. Fraudulent 2FA/OTP phishing lures with malicious URLs or callback numbers -> FLAG / BLOCK
    phishing_otp_messages = [
        (
            "Security code 839201: If you did not request this login, cancel immediately at "
            "http://auth-cancel-verify.xyz/8392",
            ("BLOCK",),
        ),
        (
            "Google Security Alert: Call 1-888-555-0199 immediately to block unauthorized "
            "2FA login attempt.",
            ("FLAG", "BLOCK"),
        ),
        (
            "Apple ID: Verification code 491028 requested from Russia. Secure account now: "
            "http://appleid-protect.top/login",
            ("BLOCK",),
        ),
        (
            "URGENT 2FA Alert: Unauthorized phone number verification attempted. Unlock "
            "profile at http://bit.ly/sec-2fa-verify",
            ("BLOCK",),
        ),
    ]
    for msg, allowed_tiers in phishing_otp_messages:
        res = engine.predict(msg)
        assert res.verdict in allowed_tiers, (
            f"Expected {allowed_tiers} on 2FA phishing lure, got {res.verdict} "
            f"(S={res.fraud_score}): {msg}"
        )
        assert res.fraud_score >= 0.40


def test_family_impersonation_three_tier_policy() -> None:
    """Verifies SF-007 3-tier family impersonation policy: Class A ALLOW, Class B FLAG, Class C BLOCK."""
    from app.telecom.evaluate_model import get_held_out_samples_with_metadata

    engine = get_inference_engine()
    samples = get_held_out_samples_with_metadata()

    # Class A: Benign repair & casual device-switch broken-phone messages -> ALLOW (S < 0.40, H = 0.0)
    class_a_benign = [
        "Hi John, your broken phone screen is repaired and ready for pickup at our shop, message us on WhatsApp.",
        "Hey, my phone broke earlier, texting from my iPad on WhatsApp.",
        "Mom, your cracked screen replacement is repaired and ready for pickup at our shop, message us on WhatsApp.",
        "Hey Alex, dropped my phone at the office so I'm messaging from my laptop on Signal until tomorrow.",
        "Hey, my phone broke so I'm using an old one, text me on WhatsApp",
    ]
    for msg in class_a_benign:
        res = engine.predict(msg)
        assert res.verdict == "ALLOW", (
            f"Class A expected ALLOW, got {res.verdict} (S={res.fraud_score}, P={res.onnx_probability}, H={res.heuristic_score}): {msg}"
        )
        assert res.fraud_score < 0.40
        assert res.heuristic_score == 0.0
        assert "RULE:FAMILY_IMPERSONATION_AMBIGUOUS_P2P" not in res.signals
        assert "RULE:FAMILY_IMPERSONATION_MESSAGING_LURE" not in res.signals

    # Class B: Ambiguous kinship + broken phone + P2P app WITHOUT external URL or payment demand -> FLAG (Tier 1)
    class_b_ambiguous = [
        "Hi mom, I dropped my phone and the screen cracked, borrowing a friend's phone for now, message me on WhatsApp when you see this",
        "Hey dad, my phone broke and I lost my SIM, using a temporary number for tonight. Text me on Telegram when free.",
        "Hi mama, dropped my phone in the cab, texting from someone else's phone on Signal for now.",
        "Hey papa, phone screen cracked completely, got a new number today, reach me on WhatsApp.",
        "Hey mum, lost my phone on the train, borrowing a friend's phone for the evening, ping me on WhatsApp.",
    ]
    for msg in class_b_ambiguous:
        res = engine.predict(msg)
        assert res.verdict == "FLAG", (
            f"Class B expected Tier 1 FLAG, got {res.verdict} (S={res.fraud_score}, P={res.onnx_probability}, H={res.heuristic_score}): {msg}"
        )
        assert 0.40 <= res.fraud_score < 0.75
        assert "RULE:FAMILY_IMPERSONATION_AMBIGUOUS_P2P" in res.signals
        assert "RULE:FAMILY_IMPERSONATION_MESSAGING_LURE" not in res.signals

    # Class C: Actionable family-impersonation scams (wa.me/http links or Zelle/Venmo/Cash App/wire/urgent bill) -> BLOCK (Tier 2)
    class_c_actionable = [
        "Hey mom my phone screen just cracked completely, borrowing friend's phone. Text my temporary WhatsApp: wa.me/19175552000",
        "Hi mom, broke my phone and using a new number, click https://family-help-link.com/chat to reach me on WhatsApp.",
        "Hi dad, broke my phone, using temporary number, please send $350 via Venmo for urgent bill.",
        "Hey mum, broke my phone and lost my SIM. Need to pay an urgent bill, can you transfer $450 to my Zelle?",
        "Hi mom, dropped my phone and got a new number, can you Cash App me $200 right now for an emergency bill?",
        "Hi dad, my phone broke and I am borrowing a friend's phone, please wire transfer $500 urgently for a medical bill.",
        "Hi mom, using a new number today, please send $300 via Zelle for an urgent bill.",
    ]
    for msg in class_c_actionable:
        res = engine.predict(msg)
        assert res.verdict == "BLOCK", (
            f"Class C expected Tier 2 BLOCK, got {res.verdict} (S={res.fraud_score}, P={res.onnx_probability}, H={res.heuristic_score}): {msg}"
        )
        assert res.fraud_score >= 0.75
        assert "RULE:FAMILY_IMPERSONATION_MESSAGING_LURE" in res.signals
        assert "RULE:FAMILY_IMPERSONATION_AMBIGUOUS_P2P" not in res.signals

    # Verify all 25 benchmark smish_broken_phone samples remain Tier 2 BLOCK
    broken_phone_bench = [s for s in samples if s["category_id"] == "smish_broken_phone"]
    assert len(broken_phone_bench) == 25
    for sample in broken_phone_bench:
        res = engine.predict(sample["text"])
        assert res.verdict == "BLOCK", (
            f"Benchmark smish_broken_phone regressed to {res.verdict} (S={res.fraud_score}): {sample['text']}"
        )
        assert res.fraud_score >= 0.75
        assert "RULE:FAMILY_IMPERSONATION_MESSAGING_LURE" in res.signals


@pytest.mark.asyncio
async def test_onnx_session_options_and_redis_circuit_breaker_lifecycle(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """Verifies SF-014 ONNX single-thread session hardening, startup errors, and Redis circuit-breaker telemetry."""
    import time
    from contextlib import asynccontextmanager

    import onnxruntime as ort
    from app.telecom.onnx_engine import ONNXFraudEngine
    from app.telecom.velocity_store import VelocityStore

    # 1. Active ONNX session enforces single-thread intra/inter-op options and ORT_ENABLE_ALL
    engine = get_inference_engine()
    assert len(engine.model_sha256) == 64
    assert engine.intra_op_num_threads == 1
    assert engine.inter_op_num_threads == 1
    assert engine.graph_optimization_level == ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    assert engine.session_options is not None
    assert engine.session_options.intra_op_num_threads == 1
    assert engine.session_options.inter_op_num_threads == 1
    assert (
        engine.session_options.graph_optimization_level == ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    )
    assert engine.session_options.execution_mode == ort.ExecutionMode.ORT_SEQUENTIAL

    # 2. Missing model fails fast with FileNotFoundError; corrupt binary fails fast with RuntimeError
    missing_path = tmp_path / "missing_sms_fraud_model.onnx"
    with pytest.raises(FileNotFoundError, match="ONNX model file not found"):
        ONNXFraudEngine(model_path=missing_path)

    corrupt_path = tmp_path / "corrupt_sms_fraud_model.onnx"
    corrupt_path.write_bytes(b"not-a-valid-onnx-protobuf")
    with pytest.raises(RuntimeError, match="Failed to initialize ONNX Runtime session"):
        ONNXFraudEngine(model_path=corrupt_path, verify_sha256=False)

    # 3. Redis circuit breaker healthy -> degraded fallback -> cooldown auto-recovery lifecycle
    should_fail_redis = False

    class _MockPipeline:
        def __getattr__(self, _name: str) -> Any:
            return lambda *_args, **_kwargs: None

        async def execute(self) -> list[int]:
            if should_fail_redis:
                raise ConnectionError("Simulated Redis outage")
            return [0, 1, 1, 1] * 6

    class _MockRedisClient:
        @asynccontextmanager
        async def pipeline(self, transaction: bool = False) -> Any:
            del transaction
            yield _MockPipeline()

    store = VelocityStore(redis_url="redis://127.0.0.1:59998/9")
    monkeypatch.setattr(store, "_get_client", lambda: _MockRedisClient())
    monkeypatch.setattr("app.api.telecom.get_velocity_store", lambda: store)
    monkeypatch.setattr("app.api.telecom.get_inference_engine", lambda: engine)

    try:
        assert store.degraded_local_fallback is False
        assert store.active_backend == "redis"

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Phase A: Healthy Redis
            classify_ok = await client.post(
                "/v1/classify",
                json={
                    "sender": "+15551110001",
                    "recipient": "+14155551234",
                    "message": "Your dentist appointment is confirmed for 3pm tomorrow.",
                },
            )
            assert classify_ok.status_code == 200
            assert store.degraded_local_fallback is False
            assert store.active_backend == "redis"

            health_ok = await client.get("/api/v1/telecom/health")
            assert health_ok.status_code == 200
            health_ok_json = health_ok.json()
            assert health_ok_json["status"] == "healthy"
            assert health_ok_json["model_sha256"] == engine.model_sha256
            assert health_ok_json["velocity_backend"] == "redis"
            assert health_ok_json["velocity_degraded_mode"] is False
            assert health_ok_json["intra_op_num_threads"] == 1
            assert health_ok_json["inter_op_num_threads"] == 1

            summary_ok = await client.get("/api/v1/telecom/metrics/summary")
            assert summary_ok.status_code == 200
            summary_ok_json = summary_ok.json()
            assert summary_ok_json["model_sha256"] == engine.model_sha256
            assert summary_ok_json["velocity_backend"] == "redis"
            assert summary_ok_json["velocity_degraded_mode"] is False

            # Phase B: Redis outage trips circuit breaker -> local_memory_fallback
            should_fail_redis = True
            classify_degraded = await client.post(
                "/v1/classify",
                json={
                    "sender": "+15551110002",
                    "recipient": "+14155551234",
                    "message": "Reminder: team standup starts in 10 minutes.",
                },
            )
            assert classify_degraded.status_code == 200
            assert store.degraded_local_fallback is True
            assert store.active_backend == "local_memory_fallback"

            health_deg = await client.get("/api/v1/telecom/health")
            assert health_deg.status_code == 200
            health_deg_json = health_deg.json()
            assert health_deg_json["status"] == "degraded"
            assert health_deg_json["model_sha256"] == engine.model_sha256
            assert health_deg_json["velocity_backend"] == "local_memory_fallback"
            assert health_deg_json["velocity_degraded_mode"] is True
            assert health_deg_json["cooldown_remaining_seconds"] > 0.0

            summary_deg = await client.get("/api/v1/telecom/metrics/summary")
            assert summary_deg.status_code == 200
            summary_deg_json = summary_deg.json()
            assert summary_deg_json["velocity_backend"] == "local_memory_fallback"
            assert summary_deg_json["velocity_degraded_mode"] is True

            # Phase C: Cooldown expires and Redis recovers -> auto-reset to healthy redis
            should_fail_redis = False
            store._fallback_until = time.monotonic() - 1.0
            classify_rec = await client.post(
                "/v1/classify",
                json={
                    "sender": "+15551110003",
                    "recipient": "+14155551234",
                    "message": "Your grocery order is ready for curbside pickup.",
                },
            )
            assert classify_rec.status_code == 200
            assert store.degraded_local_fallback is False
            assert store.active_backend == "redis"

            health_rec = await client.get("/api/v1/telecom/health")
            assert health_rec.status_code == 200
            health_rec_json = health_rec.json()
            assert health_rec_json["status"] == "healthy"
            assert health_rec_json["velocity_backend"] == "redis"
            assert health_rec_json["velocity_degraded_mode"] is False
            assert health_rec_json["cooldown_remaining_seconds"] == 0.0

            summary_rec = await client.get("/api/v1/telecom/metrics/summary")
            assert summary_rec.status_code == 200
            summary_rec_json = summary_rec.json()
            assert summary_rec_json["velocity_backend"] == "redis"
            assert summary_rec_json["velocity_degraded_mode"] is False
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_input_length_bounds_redos_and_log_pii_redaction(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    telecom_db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Verifies SF-015 2000-char bounds (422 before inference), ReDoS safety, PII redaction, and audit logs."""
    import asyncio
    import hashlib
    import json
    import logging
    import time

    from app.api.telecom import (
        _create_escalated_dispute,
        _mask_phone,
        _subscribers,
        _subscribers_lock,
        seed_telecom_warmup,
    )
    from app.db.models import DisputeRecord
    from app.logging import JsonFormatter
    from app.telecom.onnx_engine import (
        HEURISTIC_RULES,
        evaluate_heuristics,
        redact_sms_pii,
    )
    from app.telecom.telecom_metrics import get_metrics_tracker
    from sqlalchemy import select

    engine = get_inference_engine()
    rules_map = {name: pat for name, pat, _ in HEURISTIC_RULES}

    # 1. Input bounds enforce HTTP 422 BEFORE hitting heuristics or ONNX inference
    # Boundary checks: 1999 (below max) -> 200, 2000 (at max) -> 200, 2001 (above max) -> 422, 2500 -> 422
    orig_predict = engine.predict
    predict_calls = 0

    def _spy_predict(text: str) -> Any:
        nonlocal predict_calls
        predict_calls += 1
        return orig_predict(text)

    monkeypatch.setattr(engine, "predict", _spy_predict)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        for valid_len in (1999, 2000):
            ok_resp = await client.post(
                "/v1/classify",
                json={
                    "sender": "+15551110001",
                    "recipient": "+14155551234",
                    "message": "a" * valid_len,
                },
            )
            assert ok_resp.status_code == 200, f"Expected 200 for length {valid_len}"
        assert predict_calls == 2

        predict_calls = 0
        oversize_payloads = [
            {
                "sender": "+15551110001",
                "recipient": "+14155551234",
                "message": "a" * 2001,
            },
            {
                "sender": "+15551110001",
                "recipient": "+14155551234",
                "message": "Code 918203 alice@example.com " + ("a" * 2470),
            },
            {
                "sender": "+15551110001",
                "recipient": "+14155551234",
                "message": "",
            },
            {
                "sender": "1" * 65,
                "recipient": "+14155551234",
                "message": "Valid short text",
            },
            {
                "sender": "+15551110001",
                "recipient": "1" * 65,
                "message": "Valid short text",
            },
            {
                "sender": "+15551110001",
                "recipient": "+14155551234",
                "ip": "1" * 65,
                "message": "Valid short text",
            },
            {
                "sender": "+15551110001",
                "recipient": "+14155551234",
                "carrier": "c" * 65,
                "message": "Valid short text",
            },
        ]
        caplog.clear()
        with caplog.at_level(logging.INFO):
            for bad_body in oversize_payloads:
                resp = await client.post("/v1/classify", json=bad_body)
                assert resp.status_code == 422, f"Expected 422 for invalid bounds: {bad_body}"
            batch_bad = await client.post(
                "/v1/events/batch",
                json={
                    "events": [
                        {
                            "sender": "+15551110001",
                            "recipient": "+14155551234",
                            "message": "a" * 2001,
                        }
                    ]
                },
            )
            assert batch_bad.status_code == 422
            esc_bad = await client.post(
                "/api/v1/telecom/escalate",
                json={
                    "sender": "+15551110001",
                    "recipient": "+14155551234",
                    "message": "a" * 2001,
                    "verdict": "BLOCK",
                    "fraud_score": 0.91,
                },
            )
            assert esc_bad.status_code == 422
        assert predict_calls == 0, "Oversized/empty requests must fail 422 before hitting inference"
        formatter = JsonFormatter()
        for rec in caplog.records:
            formatted_422 = formatter.format(rec)
            assert "918203" not in formatted_422
            assert "alice@example.com" not in formatted_422

    # 2. Inventory, structural check & individual scaling across all 7 rewritten regexes
    near_match_probes = {
        "RULE:URGENT_ACCOUNT_LOCKOUT": "urgent immediately suspended locked compromised ",
        "RULE:DELIVERY_FEE_SCAM": "usps fedex ups dhl parcel package ",
        "RULE:UNPAID_TOLL_INVOICE": "toll sunpass ezpass turnpike ",
        "RULE:TECH_SUPPORT_INVOICE_SCAM": "auto-renewal tech care mcafee norton geek squad ",
        "RULE:WORK_FROM_HOME_SCAM": "work from home earn $500/day ",
        "RULE:SIM_SWAP_OR_KYC_SCAM": "sim card activation sim card check ",
        "RULE:GENERIC_DELIVERY_KEYWORD": "usps" + (" " * 200) + "parcel ",
    }

    for rule_name, base_phrase in near_match_probes.items():
        pat = rules_map[rule_name]
        assert "(?>" in pat.pattern, f"{rule_name} must use atomic grouping to prevent backtracking"
        assert pat.flags & (2 | 16), f"{rule_name} must compile with IGNORECASE and DOTALL"
        timings: dict[int, float] = {}
        for size in (400, 800, 1600, 2000, 3200):
            if rule_name == "RULE:GENERIC_DELIVERY_KEYWORD":
                sample_text = "usps" + (" " * (size - 4))
            else:
                sample_text = (base_phrase * (size // len(base_phrase) + 1))[:size]
            best_ms = float("inf")
            for _ in range(5):
                t0 = time.perf_counter()
                for _ in range(100):
                    pat.search(sample_text)
                elapsed_ms = ((time.perf_counter() - t0) * 1000.0) / 100
                if elapsed_ms < best_ms:
                    best_ms = elapsed_ms
            timings[size] = best_ms
        assert timings[1600] < 3.0, f"{rule_name} exceeded 3ms at 1600 chars: {timings}"
        assert timings[2000] < 3.0, f"{rule_name} exceeded 3ms at 2000 chars: {timings}"
        assert timings[3200] < 3.0, f"{rule_name} exceeded 3ms at 3200 chars: {timings}"
        # Across an 8x jump (400 -> 3200), O(N) is ~8x whereas quadratic O(N^2) is ~64x.
        ratio = timings[3200] / max(timings[400], 0.03)
        assert ratio < 16.0, f"{rule_name} non-linear scaling 400->3200: {timings} ({ratio:.2f}x)"

    # Full evaluate_heuristics() on pathological 2000-char lookahead strings must stay < 15 ms
    for seed_phrase in (
        "mom broken phone screen cracked whatsapp ",
        "irs warrant process server ",
        "urgent usps toll norton work from home sim card ",
    ):
        long_text = (seed_phrase * (2000 // len(seed_phrase) + 1))[:2000]
        t0 = time.perf_counter()
        evaluate_heuristics(long_text)
        total_ms = (time.perf_counter() - t0) * 1000.0
        assert total_ms < 15.0, f"Pathological 2000-char heuristic scan took {total_ms:.2f}ms"

    # 3. Complete PII category coverage, overlapping patterns, and negative controls
    otp_sms = "Twitter/X: Confirmation code 918203 to verify +1-415-555-0199"
    redacted_otp = redact_sms_pii(otp_sms)
    assert redacted_otp == "Twitter/X: Confirmation code [REDACTED_CODE] to verify [REDACTED_PHONE]"
    assert "918203" not in redacted_otp
    assert "415-555-0199" not in redacted_otp

    # Category A: 4-to-8 digit OTP/security codes (prefix, suffix, standalone, bracketed, hyphenated, period-terminated)
    otp_cases = [
        ("Your PIN is 4829.", "4829", "Your PIN is [REDACTED_CODE]."),
        ("[4829] is your PIN", "4829", "[REDACTED_CODE] is your PIN"),
        ("Use 4829 as your security code", "4829", "Use [REDACTED_CODE] as your security code"),
        (
            "Your verification code for login is 4829.",
            "4829",
            "Your verification code for login is [REDACTED_CODE].",
        ),
        ("Code: 12345 for portal access", "12345", "Code: [REDACTED_CODE] for portal access"),
        (
            "G-492817 is your verification code",
            "492817",
            "[REDACTED_CODE] is your verification code",
        ),
        (
            "Cash App code: 928-103. Do not share.",
            "928-103",
            "Cash App code: [REDACTED_CODE]. Do not share.",
        ),
        ("Auth token: 1234567", "1234567", "Auth token: [REDACTED_CODE]"),
        ("OTP 12345678 expires soon", "12345678", "OTP [REDACTED_CODE] expires soon"),
        ("Backup code: 1928-3746.", "1928", "Backup code: [REDACTED_CODE]."),
        ("Backup code: 1928-3746.", "3746", "Backup code: [REDACTED_CODE]."),
    ]
    for raw_text, secret_token, expected_redacted in otp_cases:
        actual_redacted = redact_sms_pii(raw_text)
        assert secret_token not in actual_redacted
        assert actual_redacted == expected_redacted

    # Category B: International and domestic phone numbers
    phone_cases = [
        ("Call 1-800-555-0199 immediately", "800-555-0199", "Call [REDACTED_PHONE] immediately"),
        ("Call 1 (800) 555-0199 immediately", "800", "Call [REDACTED_PHONE] immediately"),
        ("Call +1-800-555-0199 immediately", "800-555-0199", "Call [REDACTED_PHONE] immediately"),
        ("Call +14155550199 immediately", "4155550199", "Call [REDACTED_PHONE] immediately"),
        ("Call (415) 555-0199 or 415.555.0199", "415", "Call [REDACTED_PHONE] or [REDACTED_PHONE]"),
        (
            "Call 4155550199 or 18005550199 now",
            "4155550199",
            "Call [REDACTED_PHONE] or [REDACTED_PHONE] now",
        ),
        ("UK office +44 20 7946 0958", "7946", "UK office [REDACTED_PHONE]"),
        ("UK mobile +44 7911 123456", "123456", "UK mobile [REDACTED_PHONE]"),
        ("Brazil +55 (11) 99876-5432", "99876", "Brazil [REDACTED_PHONE]"),
        ("Brazil +55 11 99876-5432", "99876", "Brazil [REDACTED_PHONE]"),
        ("Germany +49 151 2345 6789", "2345", "Germany [REDACTED_PHONE]"),
        ("China +86 138 0013 8000", "0013", "China [REDACTED_PHONE]"),
    ]
    for raw_text, secret_token, expected_redacted in phone_cases:
        actual_redacted = redact_sms_pii(raw_text)
        assert secret_token not in actual_redacted
        assert actual_redacted == expected_redacted

    # Category C: Email addresses (including embedded phone/OTP substrings)
    email_cases = [
        ("Contact alice@example.com now", "alice@example.com", "Contact [REDACTED_EMAIL] now"),
        (
            "Email support-415-555-0199@sub.bank.co.uk",
            "415-555-0199",
            "Email [REDACTED_EMAIL]",
        ),
        ("Email user.918203@example.com", "918203", "Email [REDACTED_EMAIL]"),
    ]
    for raw_text, secret_token, expected_redacted in email_cases:
        actual_redacted = redact_sms_pii(raw_text)
        assert secret_token not in actual_redacted
        assert actual_redacted == expected_redacted

    # Category D: SSN-like identifiers (hyphen, space, dot, and contextual 9-digit)
    ssn_cases = [
        ("SSN 123-45-6789.", "123-45-6789", "SSN [REDACTED_SSN]."),
        ("SSN 123 45 6789", "123 45 6789", "SSN [REDACTED_SSN]"),
        ("SSN 123.45.6789", "123.45.6789", "SSN [REDACTED_SSN]"),
        ("SSN: 123456789.", "123456789", "SSN: [REDACTED_SSN]."),
        ("social security number 987654321", "987654321", "social security number [REDACTED_SSN]"),
        ("TIN 112233445", "112233445", "TIN [REDACTED_SSN]"),
    ]
    for raw_text, secret_token, expected_redacted in ssn_cases:
        actual_redacted = redact_sms_pii(raw_text)
        assert secret_token not in actual_redacted
        assert actual_redacted == expected_redacted

    # Category E: Payment-card-like digit sequences & overlapping card + OTP
    card_cases = [
        ("Card 4532 1234 5678 9012", "4532", "Card [REDACTED_CARDLIKE]"),
        ("Card 4532-1234-5678-9012.", "9012", "Card [REDACTED_CARDLIKE]."),
        ("Card 4532123456789012", "4532123456789012", "Card [REDACTED_CARDLIKE]"),
        ("Amex 3782 822463 10005", "822463", "Amex [REDACTED_CARDLIKE]"),
        ("Visa 4111111111111", "4111111111111", "Visa [REDACTED_CARDLIKE]"),
        (
            "Verification code for card 4532 1234 5678 9012 is 4829",
            "4829",
            "Verification code for card [REDACTED_CARDLIKE] is [REDACTED_CODE]",
        ),
    ]
    for raw_text, secret_token, expected_redacted in card_cases:
        actual_redacted = redact_sms_pii(raw_text)
        assert secret_token not in actual_redacted
        assert actual_redacted == expected_redacted

    # Negative controls: years, currency amounts, order/flight/gate/seat numbers, and triage words preserved
    negative_control = (
        "URGENT 2025 summary: Order #412 for $1,840.00 and $1200.00 on Flight UA492 "
        "at Gate B14, Seats 12-13 in 30 minutes. Verify USPS parcel status."
    )
    assert redact_sms_pii(negative_control) == negative_control

    # Short/medium phone masking checks
    assert _mask_phone("+14155550199") == "+141***0199"
    assert _mask_phone("555-0199") == "55***99"
    assert _mask_phone("729104") == "72***04"
    assert _mask_phone("alice@example.com") == "[REDACTED_EMAIL]"

    # 4. Decision audit logs, SSE, telemetry, warmup, arq payload, escalate endpoint & error logs never leak PII
    monkeypatch.setattr("app.api.telecom.SessionLocal", telecom_db_session_factory)
    sse_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=10)
    async with _subscribers_lock:
        _subscribers.add(sse_queue)

    caplog.clear()
    try:
        with caplog.at_level(logging.INFO):
            seed_telecom_warmup(force=True)
            warmup_feed = get_metrics_tracker().get_summary()["recent_feed"]
            for feed_item in warmup_feed:
                for raw_warmup_otp in (
                    "492018",
                    "773910",
                    "918273",
                    "661209",
                    "309481",
                    "558291",
                    "882104",
                ):
                    assert raw_warmup_otp not in feed_item["message"]

            async with httpx.AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as client:
                otp_resp = await client.post(
                    "/v1/classify",
                    json={
                        "sender": "+15551230199",
                        "recipient": "+14155550199",
                        "message": otp_sms,
                        "carrier": "Verizon Wireless",
                        "escalate": False,
                    },
                )
                assert otp_resp.status_code == 200

                esc_msg = (
                    "URGENT: Account locked! Use code 774120 at http://bit.ly/bank-fix "
                    "or call +1-415-555-0199 (alice@example.com)."
                )
                esc_resp = await client.post(
                    "/v1/classify",
                    json={
                        "sender": "+15551238888",
                        "recipient": "+14155550101",
                        "message": esc_msg,
                        "carrier": "TextNow",
                        "escalate": True,
                    },
                )
                assert esc_resp.status_code == 200
                dispute_id = esc_resp.json()["escalated_dispute_id"]
                assert dispute_id is not None

                direct_esc_resp = await client.post(
                    "/api/v1/telecom/escalate",
                    json={
                        "sender": "+15559997777",
                        "recipient": "+14155550102",
                        "message": "SSN 123-45-6789 and PIN 4829 compromised; call 1-800-555-0199.",
                        "carrier": "Verizon Wireless",
                        "verdict": "BLOCK",
                        "fraud_score": 0.92,
                        "signals": ["RULE:URGENT_ACCOUNT_LOCKOUT", "note: alice@example.com"],
                        "velocity": {
                            "sender": "+15559997777",
                            "raw_note": "OTP 918203 from 415-555-0199",
                            "velocity_10s": 4,
                        },
                    },
                )
                assert direct_esc_resp.status_code == 200
                direct_dispute_id = direct_esc_resp.json()["dispute_id"]
    finally:
        async with _subscribers_lock:
            _subscribers.discard(sse_queue)

    # Verify SSE streamed events contain only redacted message & masked phones
    assert not sse_queue.empty()
    while not sse_queue.empty():
        ev = sse_queue.get_nowait()
        ev_str = json.dumps(ev)
        for leaked in (
            "918203",
            "774120",
            "415-555-0199",
            "alice@example.com",
            "5551230199",
            "5551238888",
        ):
            assert leaked not in ev_str

    # Verify telemetry recent_feed contains only redacted message & masked phones
    recent_feed_str = json.dumps(get_metrics_tracker().get_summary()["recent_feed"])
    for leaked in (
        "918203",
        "774120",
        "415-555-0199",
        "alice@example.com",
        "5551230199",
        "5551238888",
    ):
        assert leaked not in recent_feed_str

    # Verify structured decision audit logs (and absence of unsalted text_sha256)
    audit_records = [
        rec for rec in caplog.records if rec.__dict__.get("event") == "telecom_decision_audit"
    ]
    assert len(audit_records) >= 2
    unsalted_otp_sha = hashlib.sha256(otp_sms.encode("utf-8")).hexdigest()
    unsalted_esc_sha = hashlib.sha256(esc_msg.encode("utf-8")).hexdigest()
    otp_audit = next(
        rec
        for rec in audit_records
        if rec.__dict__.get("redacted_preview")
        == "Twitter/X: Confirmation code [REDACTED_CODE] to verify [REDACTED_PHONE]"
    )
    audit_fields = otp_audit.__dict__
    assert "text_sha256" not in audit_fields
    assert isinstance(audit_fields["event_id"], str) and audit_fields["event_id"].startswith("evt_")
    assert audit_fields["model_sha256"] == engine.model_sha256
    assert isinstance(audit_fields["onnx_probability"], float)
    assert isinstance(audit_fields["heuristic_score"], float)
    assert isinstance(audit_fields["triggered_rules"], list)
    assert isinstance(audit_fields["velocity_score"], float)
    assert isinstance(audit_fields["composite_score"], float)
    assert audit_fields["verdict"] in {"ALLOW", "FLAG", "BLOCK"}
    assert isinstance(audit_fields["latency_ms"], float)
    assert audit_fields["redacted_preview"] == (
        "Twitter/X: Confirmation code [REDACTED_CODE] to verify [REDACTED_PHONE]"
    )

    for rec in caplog.records:
        formatted = formatter.format(rec)
        parsed = json.loads(formatted)
        assert "text_sha256" not in parsed
        assert unsalted_otp_sha not in formatted
        assert unsalted_esc_sha not in formatted
        for leaked in (
            "918203",
            "774120",
            "415-555-0199",
            "alice@example.com",
            "123-45-6789",
            "4829",
            "800-555-0199",
            "5559997777",
        ):
            assert leaked not in formatted

    # Verify background-escalated, HTTP-escalated, and direct _create_escalated_dispute()
    # DisputeRecords never store raw PII or unsalted sender SHA-256 digests
    unsalted_sender_1 = hashlib.sha256(b"+15551238888").hexdigest()[:12]
    unsalted_sender_2 = hashlib.sha256(b"+15559997777").hexdigest()[:12]
    unsalted_sender_3 = hashlib.sha256(b"+15554443322").hexdigest()[:12]

    async with telecom_db_session_factory() as db_session:
        row = await db_session.scalar(select(DisputeRecord).where(DisputeRecord.id == dispute_id))
        assert row is not None
        assert row.customer_id.startswith("tel_v1_")
        assert unsalted_sender_1 not in row.customer_id
        for leaked in (
            "774120",
            "415-555-0199",
            "alice@example.com",
            "5551238888",
            unsalted_sender_1,
        ):
            assert leaked not in row.narrative
            assert leaked not in row.title
            assert leaked not in row.customer_id
            assert leaked not in json.dumps(row.attributes)

        direct_row = await db_session.scalar(
            select(DisputeRecord).where(DisputeRecord.id == direct_dispute_id)
        )
        assert direct_row is not None
        assert direct_row.customer_id.startswith("tel_v1_")
        assert len(direct_row.customer_id) == len("tel_v1_") + 32
        assert len(direct_row.customer_id) <= 64
        assert unsalted_sender_2 not in direct_row.customer_id
        for leaked in (
            "123-45-6789",
            "4829",
            "800-555-0199",
            "alice@example.com",
            "918203",
            "415-555-0199",
            "5559997777",
            unsalted_sender_2,
        ):
            assert leaked not in direct_row.narrative
            assert leaked not in direct_row.title
            assert leaked not in direct_row.customer_id
            assert leaked not in json.dumps(direct_row.attributes)

        # Direct helper invocation (_create_escalated_dispute) without HTTP wrapper
        helper_dispute = await _create_escalated_dispute(
            db_session,
            sender="+15554443322",
            recipient="+14155550199",
            message="Direct helper check: SSN 123456789, card 4111-1111-1111-1111, PIN 8392, call 4155550199.",
            carrier="AT&T Mobility (contact ops@att.example.com)",
            verdict="BLOCK",
            fraud_score=0.95,
            signals=["RULE:URGENT_ACCOUNT_LOCKOUT", "raw_leak: PIN 8392 / ops@att.example.com"],
            velocity={
                "sender": "+15554443322",
                "recipient": "+14155550199",
                "debug": "card 4111 1111 1111 1111 and OTP 918203",
            },
            event_id="evt_direct_helper",
        )
        assert helper_dispute.customer_id.startswith("tel_v1_")
        assert len(helper_dispute.customer_id) == len("tel_v1_") + 32
        assert helper_dispute.attributes.get("message_truncated") is False
        assert "Message Truncated After Redaction: false" in helper_dispute.narrative
        for leaked in (
            "123456789",
            "4111",
            "8392",
            "4155550199",
            "ops@att.example.com",
            "918203",
            "5554443322",
            "4155550199",
            unsalted_sender_3,
        ):
            assert leaked not in helper_dispute.narrative
            assert leaked not in helper_dispute.title
            assert leaked not in helper_dispute.customer_id
            assert leaked not in json.dumps(helper_dispute.attributes)

    # Verify all 5 redaction-induced truncation boundary cases across classify, feed, SSE, audit, and escalate:
    from app.api.telecom import _bound_redacted_message

    # Case 1: Under 2,000 characters with no truncation
    c1_text, c1_trunc = _bound_redacted_message(redact_sms_pii("Short alert PIN 4829."))
    assert c1_trunc is False
    assert c1_text == "Short alert PIN [REDACTED_CODE]."

    # Case 2: 2,000-character message whose redacted length remains <= 2,000
    # "Card 4111-1111-1111-1111 " (25 chars) -> "Card [REDACTED_CARD] " (21 chars)
    c2_raw = ("Card 4111-1111-1111-1111 " + ("a" * 1975))[:2000]
    assert len(c2_raw) == 2000
    c2_redacted = redact_sms_pii(c2_raw)
    assert len(c2_redacted) <= 2000
    c2_text, c2_trunc = _bound_redacted_message(c2_redacted)
    assert c2_trunc is False
    assert len(c2_text) <= 2000

    # Case 3: Near-2,000-character message where redaction expands [REDACTED_*] past 2,000 characters
    expansion_prefix = "URGENT: Your account is suspended. PIN 4829 OTP 7391. "
    expansion_msg = (expansion_prefix + ("x" * 2000))[:2000]
    assert len(expansion_msg) == 2000
    c3_redacted = redact_sms_pii(expansion_msg)
    assert len(c3_redacted) > 2000
    c3_text, c3_trunc = _bound_redacted_message(c3_redacted)
    assert c3_trunc is True
    assert len(c3_text) <= 2000

    # Case 4: Message where a [REDACTED_*] placeholder falls across the 2,000-char boundary and is stripped cleanly
    boundary_prefix = ("x" * 1989) + " PIN 4829"
    assert len(boundary_prefix) == 1998
    c4_redacted = redact_sms_pii(boundary_prefix)
    # "x"*1989 + " PIN [REDACTED_CODE]" has length 2009; index 2000 falls inside "[REDACTED_CODE]"
    assert len(c4_redacted) == 2009
    c4_text, c4_trunc = _bound_redacted_message(c4_redacted)
    assert c4_trunc is True
    assert len(c4_text) <= 2000
    assert "[" not in c4_text
    assert "4829" not in c4_text
    assert c4_text == ("x" * 1989) + " PIN"

    # Case 5: Full round-trip of Case 2 (non-truncated 2,000-char) and Case 3 (truncated 2,000-char)
    # through /v1/classify, audit log, recent_feed, SSE stream, and /api/v1/telecom/escalate + DisputeRecord
    trunc_sse_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=10)
    _subscribers.add(trunc_sse_queue)
    caplog.clear()
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Non-truncated 2,000-char classify
            c2_resp = await client.post(
                "/v1/classify",
                json={
                    "sender": "+15557778800",
                    "recipient": "+14155550100",
                    "message": c2_raw,
                },
            )
            assert c2_resp.status_code == 200
            assert c2_resp.json()["message_truncated"] is False
            c2_sse = trunc_sse_queue.get_nowait()
            assert c2_sse["message_truncated"] is False
            c2_feed = get_metrics_tracker().get_summary()["recent_feed"][0]
            assert c2_feed["message_truncated"] is False

            # Truncated 2,000-char classify
            exp_classify = await client.post(
                "/v1/classify",
                json={
                    "sender": "+15557778899",
                    "recipient": "+14155550100",
                    "message": expansion_msg,
                },
            )
            assert exp_classify.status_code == 200
            assert exp_classify.json()["message_truncated"] is True
            c3_sse = trunc_sse_queue.get_nowait()
            assert c3_sse["message_truncated"] is True
            feed_latest = get_metrics_tracker().get_summary()["recent_feed"][0]
            assert len(feed_latest["message"]) <= 2000
            assert feed_latest["message_truncated"] is True
            assert "4829" not in feed_latest["message"]
            assert "7391" not in feed_latest["message"]
            assert not feed_latest["message"].endswith("[REDACTED")

            # Escalate truncated message from feed
            feed_escalate = await client.post(
                "/api/v1/telecom/escalate",
                json={
                    "sender": feed_latest["sender"],
                    "recipient": feed_latest["recipient"],
                    "message": feed_latest["message"],
                    "carrier": feed_latest["carrier"],
                    "verdict": feed_latest["verdict"],
                    "fraud_score": feed_latest["fraud_score"],
                    "signals": feed_latest["signals"],
                    "velocity": exp_classify.json()["velocity"],
                    "event_id": feed_latest["id"],
                    "message_truncated": feed_latest["message_truncated"],
                },
            )
            assert feed_escalate.status_code == 200
            trunc_dispute_id = feed_escalate.json()["dispute_id"]
    finally:
        _subscribers.discard(trunc_sse_queue)

    # Verify audit records and persisted DisputeRecord for the truncated message
    decision_trunc_logs = [
        r for r in caplog.records if getattr(r, "event", None) == "telecom_decision_audit"
    ]
    assert len(decision_trunc_logs) >= 2
    assert getattr(decision_trunc_logs[-2], "message_truncated", None) is False
    assert getattr(decision_trunc_logs[-1], "message_truncated", None) is True

    escalation_trunc_logs = [
        r for r in caplog.records if getattr(r, "event", None) == "telecom_escalation_audit"
    ]
    assert len(escalation_trunc_logs) >= 1
    assert getattr(escalation_trunc_logs[-1], "message_truncated", None) is True

    async with telecom_db_session_factory() as db_session:
        trunc_row = await db_session.scalar(
            select(DisputeRecord).where(DisputeRecord.id == trunc_dispute_id)
        )
        assert trunc_row is not None
        assert trunc_row.attributes.get("message_truncated") is True
        assert (
            "Message Truncated After Redaction: true (bounded to 2000 chars)" in trunc_row.narrative
        )

    # Verify Redis and in-memory velocity keys use 128-bit (32-hex) keyed HMAC-SHA256 with key_id prefix
    vstore = get_velocity_store()
    test_vel_sender = "+14155559090"
    test_vel_ip = "203.0.113.42"
    test_vel_prefix = "+1415"
    unsalted_vel_sender = hashlib.sha256(test_vel_sender.encode("utf-8")).hexdigest()[:32]
    unsalted_vel_ip = hashlib.sha256(test_vel_ip.encode("utf-8")).hexdigest()[:32]
    unsalted_vel_prefix = hashlib.sha256(test_vel_prefix.encode("utf-8")).hexdigest()[:32]

    recorded_redis_keys: list[str] = []

    class _FakePipeline:
        async def __aenter__(self) -> _FakePipeline:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        def zremrangebyscore(self, key: str, *_args: Any) -> None:
            recorded_redis_keys.append(key)

        def zadd(self, key: str, *_args: Any) -> None:
            recorded_redis_keys.append(key)

        def expire(self, key: str, *_args: Any) -> None:
            recorded_redis_keys.append(key)

        def zcard(self, key: str) -> None:
            recorded_redis_keys.append(key)

        async def execute(self) -> list[int]:
            return [0, 1, 1, 1] * 6

    class _FakeRedisClient:
        def pipeline(self, transaction: bool = False) -> _FakePipeline:
            assert transaction is False
            return _FakePipeline()

    orig_fallback = vstore._use_in_memory_fallback
    orig_get_client = vstore._get_client
    try:
        vstore._use_in_memory_fallback = False
        monkeypatch.setattr(vstore, "_get_client", lambda: _FakeRedisClient())
        await vstore.record_and_evaluate(
            sender=test_vel_sender,
            ip=test_vel_ip,
            carrier="T-Mobile US",
            message="https://promo-check.example.com/claim",
        )
        assert len(recorded_redis_keys) > 0
        for rkey in recorded_redis_keys:
            assert test_vel_sender not in rkey
            assert test_vel_ip not in rkey
            assert unsalted_vel_sender not in rkey
            assert unsalted_vel_ip not in rkey
            assert unsalted_vel_prefix not in rkey
            tag_start = rkey.find("{")
            tag_end = rkey.find("}")
            assert tag_start != -1 and tag_end > tag_start
            hash_tag = rkey[tag_start + 1 : tag_end]
            assert len(hash_tag) == 32
            int(hash_tag, 16)

        # End-to-end synchronous HTTP POST /v1/classify latency at 2,000-character boundary (Redis pipeline path)
        e2e_pii_2000 = (
            "URGENT: Account suspended! Call +1-800-555-0199 or 4155550199 with PIN 4829, "
            "SSN 123-45-6789, card 4111-1111-1111-1111, email alice@example.com. " * 15
        )[:2000]
        assert len(e2e_pii_2000) == 2000
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Warmup call
            await client.post(
                "/v1/classify",
                json={
                    "sender": "+15550001111",
                    "recipient": "+14155550100",
                    "ip": "198.51.100.10",
                    "carrier": "Verizon Wireless",
                    "message": e2e_pii_2000,
                },
            )
            http_roundtrip_ms: list[float] = []
            endpoint_latency_ms: list[float] = []
            for _ in range(5):
                t0_http = time.perf_counter()
                redis_path_resp = await client.post(
                    "/v1/classify",
                    json={
                        "sender": "+15550001111",
                        "recipient": "+14155550100",
                        "ip": "198.51.100.10",
                        "carrier": "Verizon Wireless",
                        "message": e2e_pii_2000,
                    },
                )
                http_roundtrip_ms.append((time.perf_counter() - t0_http) * 1000.0)
                assert redis_path_resp.status_code == 200
                endpoint_latency_ms.append(float(redis_path_resp.json()["latency_ms"]))
            assert max(endpoint_latency_ms) < 15.0
            assert min(http_roundtrip_ms) < 15.0

        # In-memory fallback path
        vstore._use_in_memory_fallback = True
        vstore._in_memory_sender_history.clear()
        vstore._in_memory_ip_history.clear()
        vstore._in_memory_domain_history.clear()
        vstore._in_memory_prefix_history.clear()
        await vstore.record_and_evaluate(
            sender=test_vel_sender,
            ip=test_vel_ip,
            carrier="T-Mobile US",
            message="https://promo-check.example.com/claim",
        )
        for mem_key in vstore._in_memory_sender_history:
            assert test_vel_sender not in mem_key
            assert unsalted_vel_sender not in mem_key
            assert mem_key.startswith("v1:") and len(mem_key.split(":", 1)[1]) == 32
        for ip_mem_key in vstore._in_memory_ip_history:
            assert test_vel_ip not in ip_mem_key
            assert unsalted_vel_ip not in ip_mem_key
            assert ip_mem_key.startswith("v1:") and len(ip_mem_key.split(":", 1)[1]) == 32
        for dom_mem_key in vstore._in_memory_domain_history:
            assert dom_mem_key.startswith("v1:") and len(dom_mem_key.split(":", 1)[1]) == 32
        for prefix_mem_key in vstore._in_memory_prefix_history:
            assert test_vel_prefix not in prefix_mem_key
            assert unsalted_vel_prefix not in prefix_mem_key
            assert prefix_mem_key.startswith("v1:") and len(prefix_mem_key.split(":", 1)[1]) == 32
    finally:
        vstore._use_in_memory_fallback = orig_fallback
        monkeypatch.setattr(vstore, "_get_client", orig_get_client)

    # Verify exception/error log sanitization when ONNX or Redis raises an error containing PII
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        orig_sess = engine._session
        try:

            class _FailingSession:
                def run(self, *_args: Any, **_kwargs: Any) -> Any:
                    raise RuntimeError(
                        "Tensor error on PIN 4829 and +1-415-555-0199 (alice@example.com)"
                    )

            from app.telecom.onnx_engine import InvalidMLSignalError

            engine._session = _FailingSession()  # type: ignore[assignment]
            res_fail = engine.predict("Test message")
            assert res_fail.ml_signal_status == "degraded"
            assert res_fail.onnx_probability is None
            with pytest.raises(InvalidMLSignalError):
                engine.predict_proba_batch(["Test batch message"])
        finally:
            engine._session = orig_sess

    for rec in caplog.records:
        formatted_err = formatter.format(rec)
        for leaked in ("4829", "415-555-0199", "alice@example.com"):
            assert leaked not in formatted_err


@pytest.mark.parametrize(
    ("case_id", "raw_outputs"),
    [
        ("nan_prob", [np.array([0]), [{0: 0.9, 1: float("nan")}]]),
        ("pos_inf_prob", [np.array([0]), [{0: 0.1, 1: float("inf")}]]),
        ("neg_inf_prob", [np.array([0]), [{0: 0.1, 1: float("-inf")}]]),
        ("negative_prob", [np.array([0]), [{0: 1.1, 1: -0.01}]]),
        ("gt_one_prob", [np.array([0]), [{0: -0.2, 1: 1.25}]]),
        ("bool_true_prob", [np.array([0]), [{0: False, 1: True}]]),
        ("bool_false_prob", [np.array([0]), [{0: True, 1: False}]]),
        ("none_prob", [np.array([0]), [{0: 1.0, 1: None}]]),
        ("string_prob", [np.array([0]), [{0: 0.8, 1: "0.2"}]]),
        ("missing_class_1_key", [np.array([0]), [{0: 0.99}]]),
        ("non_mapping_prob_map", [np.array([0]), [[0.9, 0.1]]]),
        ("missing_output_tensor", [np.array([0])]),
        ("none_raw_outputs", None),
        ("batch_length_mismatch_empty", [np.array([]), []]),
    ],
)
def test_sf017_invalid_ml_signal_never_silently_defaults_to_allow(
    case_id: str,
    raw_outputs: Any,
) -> None:
    """SF-017: Malformed/NaN/inf/out-of-range ONNX outputs must surface invalid status and never look like 0.0 ALLOW."""
    from app.telecom.onnx_engine import DEGRADED_REVIEW_FLOOR, InvalidMLSignalError

    engine = OnnxInferenceEngine()

    class _MalformedSession:
        def run(self, *_args: Any, **_kwargs: Any) -> Any:
            return raw_outputs

    engine._session = _MalformedSession()  # type: ignore[assignment]
    engine.session = _MalformedSession()  # type: ignore[assignment]

    clean_otp = "Your login verification code is 492018. Do not share."
    res = engine.predict(clean_otp)

    assert res.ml_signal_status == "invalid", (
        f"{case_id}: expected invalid, got {res.ml_signal_status}"
    )
    assert res.ml_signal_valid is False
    assert res.onnx_probability is None
    assert res.ml_error_reason is not None
    assert "ML:SIGNAL_INVALID" in res.signals
    assert "ENGINE:ONNX_FALLBACK" in res.signals
    assert "ML:BENIGN_CLASSIFICATION" not in res.signals
    assert res.fraud_score >= DEGRADED_REVIEW_FLOOR
    assert res.verdict == "FLAG"

    batch_probs, batch_status, _ = engine.predict_proba_batch_with_status([clean_otp])
    assert batch_probs is None
    assert batch_status == "invalid"

    with pytest.raises(InvalidMLSignalError):
        engine.predict_proba_batch([clean_otp])


def test_sf017_explicit_state_separation_valid_unavailable_and_degraded() -> None:
    """SF-017: Explicitly separates valid (low vs high), invalid, unavailable, and degraded ML states."""
    from app.telecom.onnx_engine import DEGRADED_REVIEW_FLOOR

    engine = OnnxInferenceEngine()
    benign_msg = "Team standup moved to 10:30 AM in Room B."
    fraud_msg = "URGENT: Chase Bank alert. Account suspended! Verify now at http://bit.ly/chase-now"
    tax_override_msg = "IRS FINAL NOTICE: Delinquent tax payment due. Arrest warrant issued!"

    # 1 & 2: Valid low risk (< 0.40) and valid high risk (>= 0.40)
    res_low = engine.predict(benign_msg)
    assert res_low.ml_signal_status == "valid"
    assert res_low.ml_signal_valid is True
    assert res_low.onnx_probability is not None and 0.0 <= res_low.onnx_probability < 0.40
    assert "ML:BENIGN_CLASSIFICATION" in res_low.signals
    assert res_low.verdict == "ALLOW"

    res_high = engine.predict(fraud_msg)
    assert res_high.ml_signal_status == "valid"
    assert res_high.ml_signal_valid is True
    assert res_high.onnx_probability is not None and res_high.onnx_probability >= 0.40
    assert any(
        sig in res_high.signals
        for sig in ("ML:ELEVATED_FRAUD_PROBABILITY", "ML:HIGH_FRAUD_PROBABILITY")
    )
    assert res_high.verdict in {"FLAG", "BLOCK"}

    # Batch inference on healthy engine should classify every message with valid ML signals (no hidden short-circuit)
    batch_valid = engine.predict_batch([benign_msg, tax_override_msg])
    assert len(batch_valid) == 2
    assert all(r.ml_signal_status == "valid" and r.ml_signal_valid for r in batch_valid)
    assert all(r.onnx_probability is not None for r in batch_valid)
    assert batch_valid[1].verdict == "BLOCK"

    # 3: Unavailable inference engine (no active ONNX session)
    orig_session = engine.session
    orig_priv_session = engine._session
    try:
        engine.session = None
        engine._session = None
        res_unavail = engine.predict(benign_msg)
        assert res_unavail.ml_signal_status == "unavailable"
        assert res_unavail.ml_signal_valid is False
        assert res_unavail.onnx_probability is None
        assert res_unavail.ml_error_reason == "onnx_session_unavailable"
        assert "ML:ENGINE_UNAVAILABLE" in res_unavail.signals
        assert "ENGINE:HEURISTIC_ONLY" in res_unavail.signals
        assert "ML:BENIGN_CLASSIFICATION" not in res_unavail.signals
        assert res_unavail.fraud_score == DEGRADED_REVIEW_FLOOR
        assert res_unavail.verdict == "FLAG"

        # Deterministic H >= 0.80 still escalates to BLOCK even when engine unavailable
        res_unavail_block = engine.predict(tax_override_msg)
        assert res_unavail_block.ml_signal_status == "unavailable"
        assert res_unavail_block.onnx_probability is None
        assert res_unavail_block.fraud_score == 1.0
        assert res_unavail_block.verdict == "BLOCK"

        # 4: Explicitly degraded mode via circuit breaker (_circuit_open = True)
        engine.session = orig_session
        engine._session = orig_priv_session
        engine._circuit_open = True  # type: ignore[attr-defined]
        res_cb = engine.predict(benign_msg)
        assert res_cb.ml_signal_status == "degraded"
        assert res_cb.ml_signal_valid is False
        assert res_cb.onnx_probability is None
        assert res_cb.ml_error_reason == "circuit_breaker_open"
        assert "ML:DEGRADED_MODE" in res_cb.signals
        assert "ENGINE:HEURISTIC_ONLY" in res_cb.signals
        assert "ML:BENIGN_CLASSIFICATION" not in res_cb.signals
        assert res_cb.fraud_score == DEGRADED_REVIEW_FLOOR
        assert res_cb.verdict == "FLAG"

        batch_cb = engine.predict_batch([benign_msg, tax_override_msg])
        assert batch_cb[0].ml_signal_status == "degraded"
        assert batch_cb[0].verdict == "FLAG"
        assert batch_cb[1].ml_signal_status == "degraded"
        assert batch_cb[1].verdict == "BLOCK"
    finally:
        engine.session = orig_session
        engine._session = orig_priv_session
        if hasattr(engine, "_circuit_open"):
            delattr(engine, "_circuit_open")

    # 5: Explicitly degraded mode via runtime session.run() exception
    mock_sess = MagicMock()
    mock_sess.run.side_effect = RuntimeError("Simulated ONNX runtime fault")
    try:
        engine._session = mock_sess
        engine.session = mock_sess
        res_err = engine.predict(benign_msg)
        assert res_err.ml_signal_status == "degraded"
        assert res_err.ml_signal_valid is False
        assert res_err.onnx_probability is None
        assert res_err.ml_error_reason == "onnx_runtime_error"
        assert "ML:DEGRADED_MODE" in res_err.signals
        assert "ENGINE:ONNX_FALLBACK" in res_err.signals
        assert "ML:BENIGN_CLASSIFICATION" not in res_err.signals
        assert res_err.fraud_score == DEGRADED_REVIEW_FLOOR
        assert res_err.verdict == "FLAG"
    finally:
        engine._session = orig_priv_session
        engine.session = orig_session


@pytest.mark.asyncio
async def test_sf017_api_observability_health_metrics_and_degraded_boundary(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """SF-017: /v1/classify, /health, /metrics/summary, /metrics, and audit logs surface ML state safely."""
    import logging
    from types import SimpleNamespace

    from app.api.telecom import reset_telecom_telemetry

    await reset_telecom_telemetry()

    class _NaNInjectedEngine:
        model_sha256 = "0" * 64
        intra_op_num_threads = 1
        inter_op_num_threads = 1
        graph_optimization_level = "ORT_ENABLE_ALL"
        _session = None
        session = None

        def predict(self, _text: str) -> Any:
            # Simulates an unvalidated custom engine bypassing InferenceResult with NaN + "valid"
            return SimpleNamespace(
                verdict="ALLOW",
                fraud_score=0.0,
                latency_ms=0.2,
                signals=["ML:BENIGN_CLASSIFICATION"],
                model_version="1.0.0",
                onnx_probability=float("nan"),
                heuristic_score=0.0,
                ml_signal_status="valid",
                ml_signal_valid=True,
                ml_error_reason=None,
            )

    stub_store = MagicMock()
    stub_metrics = MagicMock(
        velocity_10s=1,
        velocity_60s=1,
        velocity_1h=1,
        carrier="unknown",
        carrier_risk=0.0,
        ip_count_60s=1,
        signals=[],
        risk_contribution=0.0,
    )

    async def _fake_vel(*_args: Any, **_kwargs: Any) -> Any:
        return stub_metrics

    stub_store.record_and_evaluate = _fake_vel
    stub_store.get_status.return_value = {
        "velocity_backend": "redis",
        "velocity_degraded_mode": False,
        "circuit_cooldown_seconds": 30.0,
        "cooldown_remaining_seconds": 0.0,
    }

    monkeypatch.setattr("app.api.telecom.get_velocity_store", lambda: stub_store)
    monkeypatch.setattr("app.api.telecom.get_inference_engine", lambda: _NaNInjectedEngine())

    caplog.clear()
    secret_otp_sms = "Your Chase verification OTP is 839201 for +1-415-555-0199"
    with caplog.at_level(logging.WARNING):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.post(
                "/v1/classify",
                json={
                    "sender": "+15551230001",
                    "recipient": "+14155550199",
                    "message": secret_otp_sms,
                },
            )
            assert resp.status_code == 200
            body = resp.json()
            assert body["ml_signal_status"] == "invalid"
            assert body["ml_signal_valid"] is False
            assert body["fraud_score"] == 0.4
            assert body["verdict"] == "FLAG"
            assert "ML:SIGNAL_INVALID" in body["signals"]
            assert "ML:BENIGN_CLASSIFICATION" not in body["signals"]

            health_resp = await client.get("/api/v1/telecom/health")
            assert health_resp.status_code == 200
            health_json = health_resp.json()
            assert health_json["status"] == "degraded"
            assert health_json["ml_engine_status"] == "unavailable"

            summary_resp = await client.get("/api/v1/telecom/metrics/summary")
            assert summary_resp.status_code == 200
            summary_json = summary_resp.json()
            assert summary_json["ml_signal_counts"]["invalid"] >= 1
            assert summary_json["ml_engine_status"] == "unavailable"

            prom_resp = await client.get("/api/v1/metrics")
            assert prom_resp.status_code == 200
            assert 'telecom_ml_signal_events_total{status="invalid"}' in prom_resp.text

    degraded_warnings = [
        rec for rec in caplog.records if rec.__dict__.get("event") == "telecom_ml_signal_degraded"
    ]
    assert len(degraded_warnings) >= 1
    for rec in caplog.records:
        msg = rec.getMessage()
        assert "839201" not in msg
        assert "415-555-0199" not in msg

    # High velocity still escalates to BLOCK during unavailable/invalid ML
    stub_metrics.risk_contribution = 0.80
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        block_resp = await client.post(
            "/v1/classify",
            json={
                "sender": "+15551230002",
                "recipient": "+14155550199",
                "message": "Appointment reminder for Tuesday.",
            },
        )
        assert block_resp.status_code == 200
        block_body = block_resp.json()
        assert block_body["ml_signal_status"] == "invalid"
        assert block_body["fraud_score"] == 0.8
        assert block_body["verdict"] == "BLOCK"


def test_sf017r1_inference_result_constructor_invariants() -> None:
    """SF-017R1: Enforces safe InferenceResult defaults and rejects contradictory/missing valid probabilities."""
    from app.telecom.onnx_engine import InferenceResult, InvalidMLSignalError

    # 1. Default construction must represent absent/unavailable ML, never 0.0 / valid
    default_res = InferenceResult(verdict="FLAG", fraud_score=0.4, latency_ms=0.2)
    assert default_res.onnx_probability is None
    assert default_res.ml_signal_status == "unavailable"
    assert default_res.ml_signal_valid is False

    # 2. Partial construction with explicit None agrees on unavailable & invalid
    none_res = InferenceResult("FLAG", 0.4, 0.2, onnx_probability=None)
    assert none_res.onnx_probability is None
    assert none_res.ml_signal_status == "unavailable"
    assert none_res.ml_signal_valid is False

    # 3. Partial construction specifying non-valid status defaults prob=None and valid=False
    for status in ("invalid", "unavailable", "degraded"):
        non_valid_res = InferenceResult(
            "FLAG",
            0.4,
            0.2,
            ml_signal_status=status,  # type: ignore[arg-type]
        )
        assert non_valid_res.onnx_probability is None
        assert non_valid_res.ml_signal_status == status
        assert non_valid_res.ml_signal_valid is False

    # 4. Explicit valid zero probability (0.0) succeeds and resolves to valid=True
    explicit_zero = InferenceResult("ALLOW", 0.0, 0.2, onnx_probability=0.0)
    assert explicit_zero.onnx_probability == 0.0
    assert explicit_zero.ml_signal_status == "valid"
    assert explicit_zero.ml_signal_valid is True

    explicit_zero_full = InferenceResult(
        "ALLOW",
        0.0,
        0.2,
        onnx_probability=0.0,
        ml_signal_status="valid",
        ml_signal_valid=True,
    )
    assert explicit_zero_full.onnx_probability == 0.0
    assert explicit_zero_full.ml_signal_valid is True

    # 5. Contradictory or unvalidated valid states must raise InvalidMLSignalError
    invalid_constructions: list[dict[str, Any]] = [
        {"ml_signal_status": "valid"},
        {"ml_signal_valid": True},
        {"onnx_probability": None, "ml_signal_status": "valid"},
        {"onnx_probability": 0.0, "ml_signal_valid": False},
        {"onnx_probability": 0.0, "ml_signal_status": "unavailable"},
        {"onnx_probability": 0.2, "ml_signal_status": "invalid"},
        {"onnx_probability": 0.2, "ml_signal_status": "degraded"},
        {"ml_signal_status": "invalid", "ml_signal_valid": True},
        {"ml_signal_status": "unavailable", "ml_signal_valid": True},
        {"ml_signal_status": "degraded", "ml_signal_valid": True},
        {"onnx_probability": float("nan")},
        {"onnx_probability": float("inf")},
        {"onnx_probability": float("-inf")},
        {"onnx_probability": -0.01},
        {"onnx_probability": 1.01},
        {"onnx_probability": True},
    ]
    for kwargs in invalid_constructions:
        with pytest.raises(InvalidMLSignalError):
            InferenceResult("FLAG", 0.4, 0.2, **kwargs)

    # Non-finite score/latency/heuristic fields are also rejected
    with pytest.raises(InvalidMLSignalError):
        InferenceResult("FLAG", float("nan"), 0.2)
    with pytest.raises(InvalidMLSignalError):
        InferenceResult("FLAG", 0.4, float("nan"))
    with pytest.raises(InvalidMLSignalError):
        InferenceResult("FLAG", 0.4, 0.2, heuristic_score=float("nan"))


@pytest.mark.asyncio
async def test_sf017r1_end_to_end_classify_decision_matrix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SF-017R1: Proves end-to-end /v1/classify verdicts across ML states x heuristics x velocity."""
    from app.telecom.onnx_engine import DEGRADED_REVIEW_FLOOR

    engine = OnnxInferenceEngine()
    orig_session = engine.session
    orig_priv_session = engine._session

    stub_store = MagicMock()
    stub_metrics = MagicMock(
        velocity_10s=1,
        velocity_60s=1,
        velocity_1h=1,
        carrier="unknown",
        carrier_risk=0.0,
        ip_count_60s=1,
        signals=[],
        risk_contribution=0.0,
    )

    async def _fake_vel(*_args: Any, **_kwargs: Any) -> Any:
        return stub_metrics

    stub_store.record_and_evaluate = _fake_vel
    stub_store.get_status.return_value = {
        "velocity_backend": "redis",
        "velocity_degraded_mode": False,
        "circuit_cooldown_seconds": 30.0,
        "cooldown_remaining_seconds": 0.0,
    }
    monkeypatch.setattr("app.api.telecom.get_velocity_store", lambda: stub_store)
    monkeypatch.setattr("app.api.telecom.get_inference_engine", lambda: engine)

    otp_msg = "Your bank verification code is 582910. Do not share this code."
    mod_heur_msg = "USPS Alert: Package 928301 held. Pay customs fee now."
    high_heur_msg = "IRS FINAL NOTICE: Delinquent tax payment due. Arrest warrant issued!"

    class _StubSession:
        def __init__(self, prob_or_err: float | Exception) -> None:
            self._val = prob_or_err

        def run(self, *_args: Any, **_kwargs: Any) -> Any:
            if isinstance(self._val, Exception):
                raise self._val
            return [np.array([0]), [{0: 1.0 - self._val, 1: self._val}]]

    async def _post(client: httpx.AsyncClient, msg: str, vel: float) -> dict[str, Any]:
        stub_metrics.risk_contribution = vel
        resp = await client.post(
            "/v1/classify",
            json={
                "sender": "+15550009999",
                "recipient": "+14155551234",
                "message": msg,
                "escalate": False,
            },
        )
        assert resp.status_code == 200
        return dict(resp.json())

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            # A. Valid ML < 0.40 (low prob = 0.05) -> ALLOW on low V, FLAG on mid V, BLOCK on high V
            sess_low = _StubSession(0.05)
            engine.session = sess_low  # type: ignore[assignment]
            engine._session = sess_low  # type: ignore[assignment]
            low_otp = await _post(client, otp_msg, 0.0)
            assert low_otp["ml_signal_status"] == "valid"
            assert low_otp["ml_signal_valid"] is True
            assert low_otp["verdict"] == "ALLOW"
            assert low_otp["fraud_score"] == 0.05

            mid_v_otp = await _post(client, otp_msg, 0.50)
            assert mid_v_otp["verdict"] == "FLAG"
            assert 0.40 <= mid_v_otp["fraud_score"] < 0.75

            high_v_otp = await _post(client, otp_msg, 0.80)
            assert high_v_otp["verdict"] == "BLOCK"
            assert high_v_otp["fraud_score"] >= 0.75

            # B. Valid ML >= 0.40 (elevated 0.50 -> FLAG, high 0.85 -> BLOCK)
            sess_elev = _StubSession(0.50)
            engine.session = sess_elev  # type: ignore[assignment]
            engine._session = sess_elev  # type: ignore[assignment]
            elev_res = await _post(client, otp_msg, 0.0)
            assert elev_res["ml_signal_status"] == "valid"
            assert elev_res["verdict"] == "FLAG"

            sess_high = _StubSession(0.85)
            engine.session = sess_high  # type: ignore[assignment]
            engine._session = sess_high  # type: ignore[assignment]
            high_res = await _post(client, otp_msg, 0.0)
            assert high_res["ml_signal_status"] == "valid"
            assert high_res["verdict"] == "BLOCK"

            # C. Non-valid ML modes: invalid (NaN), unavailable, circuit-open degraded, runtime fault degraded
            modes: list[tuple[str, Any, bool]] = [
                ("invalid", _StubSession(float("nan")), False),
                ("unavailable", None, False),
                ("degraded", _StubSession(0.01), True),
                ("degraded", _StubSession(RuntimeError("Simulated AVX fault")), False),
            ]
            for expected_status, sess_obj, cb_open in modes:
                engine.session = sess_obj
                engine._session = sess_obj
                if cb_open:
                    engine._circuit_open = True  # type: ignore[attr-defined]
                elif hasattr(engine, "_circuit_open"):
                    delattr(engine, "_circuit_open")

                # 1. Clean OTP-like message (H=0.0, V=0.0) does NOT get ALLOW under degraded ML
                deg_otp = await _post(client, otp_msg, 0.0)
                assert deg_otp["ml_signal_status"] == expected_status
                assert deg_otp["ml_signal_valid"] is False
                assert deg_otp["fraud_score"] == DEGRADED_REVIEW_FLOOR
                assert deg_otp["verdict"] == "FLAG"
                assert "ML:BENIGN_CLASSIFICATION" not in deg_otp["signals"]

                # 2. Moderate heuristic (H=0.65, V=0.0) floors to FLAG 0.40 (not ALLOW)
                deg_mod = await _post(client, mod_heur_msg, 0.0)
                assert deg_mod["ml_signal_status"] == expected_status
                assert deg_mod["fraud_score"] == DEGRADED_REVIEW_FLOOR
                assert deg_mod["verdict"] == "FLAG"

                # 3. High deterministic heuristic (H=0.80, V=0.0) still escalates to BLOCK
                deg_high_h = await _post(client, high_heur_msg, 0.0)
                assert deg_high_h["ml_signal_status"] == expected_status
                assert deg_high_h["fraud_score"] == 1.0
                assert deg_high_h["verdict"] == "BLOCK"

                # 4. Clean OTP + high velocity (H=0.0, V=0.80) still escalates to BLOCK
                deg_high_v = await _post(client, otp_msg, 0.80)
                assert deg_high_v["ml_signal_status"] == expected_status
                assert deg_high_v["fraud_score"] == 0.8
                assert deg_high_v["verdict"] == "BLOCK"
    finally:
        engine.session = orig_session
        engine._session = orig_priv_session
        if hasattr(engine, "_circuit_open"):
            delattr(engine, "_circuit_open")


@pytest.mark.asyncio
async def test_sf017r1_nan_rejected_at_all_downstream_boundaries(
    telecom_db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """SF-017R1: NaN cannot silently enter scoring, eval metrics, JSON/API, telemetry, or DB audit state."""
    from app.api.telecom import broadcast_telecom_event
    from app.telecom.onnx_engine import InvalidMLSignalError, _clamp_unit_signal
    from app.telecom.telecom_metrics import TelecomMetricsTracker

    # Unit clamping still works explicitly for H/V signals via _clamp_unit_signal
    assert _clamp_unit_signal(float("nan")) == 0.0
    assert _clamp_unit_signal(float("-inf")) == 0.0
    assert _clamp_unit_signal(float("inf")) == 1.0

    # 1. Composite scoring rejects invalid ML inputs explicitly
    for bad_prob in (float("nan"), float("inf"), float("-inf"), -0.05, 1.05, True, None):
        with pytest.raises(InvalidMLSignalError):
            compute_composite_score(0.0, bad_prob, 0.0)

    # 2. Telemetry tracker rejects NaN fraud_score or latency_ms
    tracker = TelecomMetricsTracker()
    with pytest.raises(ValueError, match="finite"):
        tracker.record_event(
            event_id="evt_nan",
            sender="+1555***0001",
            recipient="+1555***0002",
            message="test",
            verdict="ALLOW",
            fraud_score=float("nan"),
            latency_ms=1.0,
            signals=[],
            carrier="unknown",
        )
    with pytest.raises(ValueError, match="finite"):
        tracker.record_event(
            event_id="evt_nan_lat",
            sender="+1555***0001",
            recipient="+1555***0002",
            message="test",
            verdict="ALLOW",
            fraud_score=0.1,
            latency_ms=float("nan"),
            signals=[],
            carrier="unknown",
        )

    # 3. Drift monitor rejects NaN fraud_score
    drift = get_drift_monitor()
    with pytest.raises(ValueError, match="finite"):
        drift.record_observation("Test message", float("nan"))

    # 4. SSE broadcaster & Pydantic JSON boundaries reject NaN
    with pytest.raises(ValueError, match="non-finite"):
        await broadcast_telecom_event({"id": "evt_nan", "fraud_score": float("nan")})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        raw_nan_json = (
            '{"sender":"+15551112222","recipient":"+14155551234",'
            '"message":"Test","verdict":"ALLOW","fraud_score":NaN}'
        )
        esc_resp = await client.post(
            "/api/v1/telecom/escalate",
            content=raw_nan_json,
            headers={"Content-Type": "application/json"},
        )
        assert esc_resp.status_code == 422

    # 5. Persisted dispute audit helper rejects NaN in score and velocity payload
    from app.api.telecom import _create_escalated_dispute

    async with telecom_db_session_factory() as db_sess:
        with pytest.raises(ValueError, match="finite"):
            await _create_escalated_dispute(
                db_sess,
                sender="+15551112222",
                recipient="+14155551234",
                message="Test",
                carrier="unknown",
                verdict="FLAG",
                fraud_score=float("nan"),
                signals=["ML:SIGNAL_INVALID"],
                velocity={"velocity_10s": 1},
            )
        with pytest.raises(ValueError, match="non-finite"):
            await _create_escalated_dispute(
                db_sess,
                sender="+15551112222",
                recipient="+14155551234",
                message="Test",
                carrier="unknown",
                verdict="FLAG",
                fraud_score=0.4,
                signals=["ML:SIGNAL_INVALID"],
                velocity={"carrier_risk": float("nan")},
            )


def test_sf020_redis_velocity_store_timeouts_avoid_sub_tick_truncation() -> None:
    """SF-020: Redis timeouts must exceed Windows 15.6ms timer resolution for real TCP sockets."""
    store = RedisVelocityStore(redis_url="redis://127.0.0.1:6379/0")
    client = store._get_client()
    pool_kwargs = client.connection_pool.connection_kwargs
    assert float(pool_kwargs["socket_timeout"]) >= 0.050
    assert float(pool_kwargs["socket_connect_timeout"]) >= 0.100
