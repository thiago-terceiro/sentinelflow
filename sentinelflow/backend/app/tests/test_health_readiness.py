from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest
from app.api.health import ready, telemetry_health
from app.errors import AppError
from sqlalchemy.ext.asyncio import AsyncSession


class _SchemaResult:
    def __init__(self, row: dict[str, str | None]) -> None:
        self._row = row

    def mappings(self) -> _SchemaResult:
        return self

    def one(self) -> dict[str, str | None]:
        return self._row


class _FakeSession:
    def __init__(self, schema_row: dict[str, str | None]) -> None:
        self._schema_row = schema_row
        self._calls = 0

    async def execute(self, _query: object) -> object:
        self._calls += 1
        if self._calls == 1:
            return object()
        return _SchemaResult(self._schema_row)


async def test_ready_fails_when_required_schema_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.api.health.get_settings",
        lambda: SimpleNamespace(APP_ENV="development", OPENAI_API_KEY=None),
    )
    session = _FakeSession(
        {
            "disputes": "disputes",
            "investigations": None,
            "audit_records": "audit_records",
        }
    )

    try:
        await ready(cast(AsyncSession, session))
    except AppError as exc:
        assert exc.code == "READINESS_SCHEMA_MISSING"
    else:
        raise AssertionError("Expected readiness to fail with missing schema")


async def test_ready_fails_when_provider_config_missing_in_production(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.api.health.get_settings",
        lambda: SimpleNamespace(APP_ENV="production", OPENAI_API_KEY=None),
    )
    session = _FakeSession(
        {
            "disputes": "disputes",
            "investigations": "investigations",
            "audit_records": "audit_records",
        }
    )

    try:
        await ready(cast(AsyncSession, session))
    except AppError as exc:
        assert exc.code == "READINESS_PROVIDER_NOT_CONFIGURED"
    else:
        raise AssertionError("Expected readiness to fail with missing provider config")


async def test_ready_fails_when_production_checkpointer_validation_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.api.health.get_settings",
        lambda: SimpleNamespace(APP_ENV="production", OPENAI_API_KEY="set"),
    )

    def _fail_checkpointer() -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr("app.api.health.validate_production_checkpointer", _fail_checkpointer)
    session = _FakeSession(
        {
            "disputes": "disputes",
            "investigations": "investigations",
            "audit_records": "audit_records",
        }
    )

    try:
        await ready(cast(AsyncSession, session))
    except AppError as exc:
        assert exc.code == "READINESS_CHECKPOINTER_INVALID"
    else:
        raise AssertionError("Expected readiness to fail when checkpointer validation fails")


async def test_ready_fails_when_queue_unavailable_in_production(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.api.health.get_settings",
        lambda: SimpleNamespace(
            APP_ENV="production",
            OPENAI_API_KEY="set",
            QUEUE_REDIS_URL="redis://localhost:6379/0",
        ),
    )
    monkeypatch.setattr("app.api.health.validate_production_checkpointer", lambda: None)

    async def _fail_redis(_url: str) -> None:
        raise ConnectionError("connection refused")

    monkeypatch.setattr("app.api.health.check_redis_connectivity", _fail_redis)
    session = _FakeSession(
        {
            "disputes": "disputes",
            "investigations": "investigations",
            "audit_records": "audit_records",
        }
    )

    try:
        await ready(cast(AsyncSession, session))
    except AppError as exc:
        assert exc.code == "READINESS_QUEUE_UNAVAILABLE"
    else:
        raise AssertionError("Expected readiness to fail when queue is unavailable")


async def test_ready_succeeds_when_dependencies_are_valid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.api.health.get_settings",
        lambda: SimpleNamespace(
            APP_ENV="production",
            OPENAI_API_KEY="set",
            QUEUE_REDIS_URL="redis://localhost:6379/0",
        ),
    )
    monkeypatch.setattr("app.api.health.validate_production_checkpointer", lambda: None)

    async def _ok_redis(_url: str) -> None:
        return None

    monkeypatch.setattr("app.api.health.check_redis_connectivity", _ok_redis)
    session = _FakeSession(
        {
            "disputes": "disputes",
            "investigations": "investigations",
            "audit_records": "audit_records",
        }
    )

    result = await ready(cast(AsyncSession, session))

    assert result == {"status": "ready"}


async def test_telemetry_health_returns_operator_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.api.health.telemetry_operator_status",
        lambda: {
            "status": "ok",
            "service_name": "sentinelflow-agent-engine",
            "exporter_configured": True,
            "exporter_endpoint": "https://otel.example/v1/traces",
            "headers_configured": True,
            "probe_emitted": True,
            "probe_error": None,
        },
    )

    payload = await telemetry_health()

    assert payload["status"] == "ok"
    assert payload["probe_emitted"] is True


async def test_ready_fails_while_startup_is_in_progress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.api.health.get_settings",
        lambda: SimpleNamespace(APP_ENV="development", OPENAI_API_KEY=None),
    )
    session = _FakeSession(
        {
            "disputes": "disputes",
            "investigations": "investigations",
            "audit_records": "audit_records",
        }
    )
    fake_request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(startup_complete=False))
    )

    try:
        await ready(cast(AsyncSession, session), request=fake_request)  # type: ignore[arg-type]
    except AppError as exc:
        assert exc.code == "READINESS_STARTING"
        assert exc.status_code == 503
    else:
        raise AssertionError("Expected readiness to fail while startup is in progress")


async def test_ready_fails_when_onnx_model_session_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.api.health.get_settings",
        lambda: SimpleNamespace(APP_ENV="development", OPENAI_API_KEY=None),
    )
    monkeypatch.setattr(
        "app.api.health.get_inference_engine",
        lambda: SimpleNamespace(session=None),
    )
    session = _FakeSession(
        {
            "disputes": "disputes",
            "investigations": "investigations",
            "audit_records": "audit_records",
        }
    )

    try:
        await ready(cast(AsyncSession, session))
    except AppError as exc:
        assert exc.code == "READINESS_MODEL_UNAVAILABLE"
        assert exc.status_code == 503
    else:
        raise AssertionError("Expected readiness to fail when ONNX session is unavailable")


async def test_lifespan_cold_boot_missing_onnx_keeps_liveness_and_fails_readiness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx
    from app.api import telecom as telecom_api
    from app.main import app, lifespan

    monkeypatch.setattr(telecom_api, "_warmup_seeded", False)
    telecom_api.get_metrics_tracker().reset()
    telecom_api.get_drift_monitor().reset()

    def _fail_onnx() -> object:
        raise RuntimeError("missing onnx model on cold boot")

    monkeypatch.setattr("app.telecom.onnx_engine.get_inference_engine", _fail_onnx)
    monkeypatch.setattr("app.api.telecom.get_inference_engine", _fail_onnx)
    monkeypatch.setattr("app.api.health.get_inference_engine", _fail_onnx)
    monkeypatch.setattr(
        "app.api.health.get_settings",
        lambda: SimpleNamespace(
            APP_ENV="development", OPENAI_API_KEY=None, MODEL_NAME="gpt-4.1-mini"
        ),
    )
    monkeypatch.setattr(
        "app.main.settings",
        SimpleNamespace(APP_ENV="test"),
    )

    async def _noop_async() -> None:
        return None

    monkeypatch.setattr("app.main._drain_background_tasks", _noop_async)
    monkeypatch.setattr(
        "app.main.get_velocity_store",
        lambda: SimpleNamespace(close=_noop_async),
    )
    monkeypatch.setattr("app.main.close_redis_pool", _noop_async)
    monkeypatch.setattr("app.main.close_checkpointer", _noop_async)
    monkeypatch.setattr("app.main.engine", SimpleNamespace(dispose=_noop_async))

    session = _FakeSession(
        {
            "disputes": "disputes",
            "investigations": "investigations",
            "audit_records": "audit_records",
        }
    )

    async with lifespan(app):
        assert app.state.startup_complete is True
        assert telecom_api.get_metrics_tracker().get_summary()["total_requests"] == 0

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            health_resp = await client.get("/api/v1/health")
            assert health_resp.status_code == 200
            health_data = health_resp.json()
            assert health_data["status"] == "ok"
            assert health_data["execution_mode"] == "heuristic_fallback"

        fake_request = SimpleNamespace(app=app)
        try:
            await ready(cast(AsyncSession, session), request=fake_request)  # type: ignore[arg-type]
        except AppError as exc:
            assert exc.code == "READINESS_MODEL_UNAVAILABLE"
            assert exc.status_code == 503
        else:
            raise AssertionError(
                "Expected readiness to fail with READINESS_MODEL_UNAVAILABLE on missing ONNX model"
            )

    # Restore warmup state cleanly if a working model is present
    monkeypatch.undo()
    telecom_api._warmup_seeded = False
    telecom_api.seed_telecom_warmup(force=True)


async def test_health_whitespace_api_key_reports_heuristic_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api.health import health
    from app.services.model_gateway import reset_gateway_runtime_status

    reset_gateway_runtime_status()
    monkeypatch.setattr(
        "app.api.health.get_settings",
        lambda: SimpleNamespace(
            APP_ENV="development", OPENAI_API_KEY="   ", MODEL_NAME="gpt-4.1-mini"
        ),
    )
    payload = await health()
    assert payload["status"] == "ok"
    assert payload["llm_configured"] is False
    assert payload["llm_verified"] is False
    assert payload["execution_mode"] == "heuristic_fallback"
    assert payload["model_name"] == "deterministic-heuristic"


async def test_health_configured_key_without_live_call_reports_configured_unverified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api.health import health
    from app.services.model_gateway import reset_gateway_runtime_status

    reset_gateway_runtime_status()
    monkeypatch.setattr(
        "app.api.health.get_settings",
        lambda: SimpleNamespace(
            APP_ENV="development",
            OPENAI_API_KEY="sk-configured-unverified-123",
            MODEL_NAME="gpt-4.1-mini",
        ),
    )
    payload = await health()
    assert payload["status"] == "ok"
    assert payload["llm_configured"] is True
    assert payload["llm_verified"] is False
    assert payload["execution_mode"] == "configured_unverified"
    assert payload["configured_model_name"] == "gpt-4.1-mini"
    assert payload["last_provider_error"] is None


async def test_health_provider_failure_reports_heuristic_fallback_with_redacted_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api.health import health
    from app.config import Settings
    from app.services import model_gateway
    from app.services.model_gateway import ModelGateway, reset_gateway_runtime_status
    from pydantic import BaseModel

    class _DummySchema(BaseModel):
        summary: str

    secret_key = "sk-health-fail-98765432101234"

    class _TimeoutStructured:
        async def ainvoke(self, _messages: object) -> object:
            raise TimeoutError(f"gateway timeout with key {secret_key}")

    class _TimeoutChat:
        def __init__(self, **_kwargs: object) -> None:
            pass

        def with_structured_output(self, _schema: object, **_kwargs: object) -> _TimeoutStructured:
            return _TimeoutStructured()

    monkeypatch.setattr(model_gateway, "ChatOpenAI", _TimeoutChat)
    settings = Settings(OPENAI_API_KEY=secret_key, MODEL_NAME="gpt-4.1-mini", MODEL_MAX_RETRIES=0)
    monkeypatch.setattr("app.api.health.get_settings", lambda: settings)
    reset_gateway_runtime_status()
    try:
        gw = ModelGateway(settings)
        result = await gw.generate_structured(
            system_prompt="sys",
            user_prompt="usr",
            schema=_DummySchema,
            prompt_template_id="tpl",
            prompt_template_version="v1",
            prompt_template_sha256="sha",
        )
        assert result is None
        payload = await health()
    finally:
        reset_gateway_runtime_status()

    assert payload["llm_configured"] is True
    assert payload["llm_verified"] is False
    assert payload["execution_mode"] == "heuristic_fallback"
    assert payload["model_name"] == "deterministic-heuristic"
    assert "[REDACTED_API_KEY]" in str(payload["last_provider_error"])
    assert secret_key not in str(payload["last_provider_error"])


async def test_health_live_llm_verified_only_after_success_and_resets_on_key_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api.health import health
    from app.config import Settings
    from app.services import model_gateway
    from app.services.model_gateway import ModelGateway, reset_gateway_runtime_status
    from pydantic import BaseModel

    class _DummySchema(BaseModel):
        summary: str

    class _FakeMsg:
        usage_metadata = {"input_tokens": 12, "output_tokens": 6}
        response_metadata = {"id": "resp_h1", "model_name": "gpt-4.1-mini-verified"}
        content = ""

    class _OkStructured:
        async def ainvoke(self, _messages: object) -> object:
            return {"parsed": _DummySchema(summary="ok"), "raw": _FakeMsg()}

    class _OkChat:
        def __init__(self, **_kwargs: object) -> None:
            pass

        def with_structured_output(self, _schema: object, **_kwargs: object) -> _OkStructured:
            return _OkStructured()

    monkeypatch.setattr(model_gateway, "ChatOpenAI", _OkChat)
    settings_one = Settings(OPENAI_API_KEY="sk-live-key-one-123456", MODEL_NAME="gpt-4.1-mini")
    settings_two = Settings(OPENAI_API_KEY="sk-live-key-two-654321", MODEL_NAME="gpt-4.1-mini")
    reset_gateway_runtime_status()
    try:
        gw = ModelGateway(settings_one)
        result = await gw.generate_structured(
            system_prompt="sys",
            user_prompt="usr",
            schema=_DummySchema,
            prompt_template_id="tpl",
            prompt_template_version="v1",
            prompt_template_sha256="sha",
        )
        assert result is not None

        monkeypatch.setattr("app.api.health.get_settings", lambda: settings_one)
        verified_payload = await health()
        assert verified_payload["llm_configured"] is True
        assert verified_payload["llm_verified"] is True
        assert verified_payload["execution_mode"] == "live_llm"
        assert verified_payload["model_name"] == "gpt-4.1-mini-verified"
        assert verified_payload["last_provider_error"] is None

        monkeypatch.setattr("app.api.health.get_settings", lambda: settings_two)
        rotated_payload = await health()
        assert rotated_payload["llm_configured"] is True
        assert rotated_payload["llm_verified"] is False
        assert rotated_payload["execution_mode"] == "configured_unverified"
    finally:
        reset_gateway_runtime_status()


def _healthy_stub_velocity_store() -> Any:
    metrics_obj = SimpleNamespace(
        velocity_10s=1,
        velocity_60s=1,
        velocity_1h=1,
        carrier="verizon wireless",
        carrier_risk=0.05,
        ip_count_60s=1,
        signals=[],
        risk_contribution=0.0,
    )

    class _StubStore:
        async def record_and_evaluate(self, **_kwargs: object) -> Any:
            return metrics_obj

        def get_status(self) -> dict[str, object]:
            return {
                "velocity_backend": "redis",
                "velocity_degraded_mode": False,
                "circuit_cooldown_seconds": 30.0,
                "cooldown_remaining_seconds": 0.0,
            }

    return _StubStore()


def _patch_lifespan_noop_infra(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _noop_async() -> None:
        return None

    monkeypatch.setattr("app.main.settings", SimpleNamespace(APP_ENV="test"))
    monkeypatch.setattr("app.main._drain_background_tasks", _noop_async)
    monkeypatch.setattr(
        "app.main.get_velocity_store",
        lambda: SimpleNamespace(close=_noop_async),
    )
    monkeypatch.setattr("app.main.close_redis_pool", _noop_async)
    monkeypatch.setattr("app.main.close_checkpointer", _noop_async)
    monkeypatch.setattr("app.main.engine", SimpleNamespace(dispose=_noop_async))


async def test_normal_startup_with_valid_model_serves_health_readiness_and_isolated_warmup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx
    from app.api import telecom as telecom_api
    from app.main import app, lifespan
    from app.telecom import onnx_engine

    _patch_lifespan_noop_infra(monkeypatch)
    monkeypatch.setattr(
        "app.api.health.get_settings",
        lambda: SimpleNamespace(
            APP_ENV="development", OPENAI_API_KEY=None, MODEL_NAME="gpt-4.1-mini"
        ),
    )
    stub_store = _healthy_stub_velocity_store()
    monkeypatch.setattr("app.api.telecom.get_velocity_store", lambda: stub_store)

    orig_engine_instance = onnx_engine._engine_instance
    onnx_engine._engine_instance = None
    monkeypatch.setattr(telecom_api, "_warmup_seeded", False)
    telecom_api.get_metrics_tracker().reset()
    telecom_api.get_drift_monitor().reset()

    session = _FakeSession(
        {
            "disputes": "disputes",
            "investigations": "investigations",
            "audit_records": "audit_records",
        }
    )

    try:
        async with lifespan(app):
            assert app.state.startup_complete is True
            summary = telecom_api.get_metrics_tracker().get_summary()
            assert summary["total_requests"] == 0
            assert summary["live_event_count"] == 0
            assert summary["warmup_event_count"] == 40
            assert summary["warmup"]["completed"] is True

            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as client:
                health_resp = await client.get("/api/v1/health")
                assert health_resp.status_code == 200
                assert health_resp.json()["status"] == "ok"

                ready_res = await ready(
                    cast(AsyncSession, session),
                    request=SimpleNamespace(app=app),  # type: ignore[arg-type]
                )
                assert ready_res == {"status": "ready"}

                tel_health = await client.get("/api/v1/telecom/health")
                assert tel_health.status_code == 200
                tel_health_json = tel_health.json()
                assert tel_health_json["status"] == "healthy"
                assert tel_health_json["ml_engine_status"] == "healthy"
                assert len(tel_health_json["model_sha256"]) == 64

                classify_resp = await client.post(
                    "/v1/classify",
                    json={
                        "sender": "+14155552671",
                        "recipient": "+14155559801",
                        "carrier": "Verizon Wireless",
                        "message": "Your carrier verification code is 492018.",
                    },
                )
                assert classify_resp.status_code == 200
                classify_json = classify_resp.json()
                assert classify_json["ml_signal_valid"] is True
                assert classify_json["ml_signal_status"] == "valid"
    finally:
        if onnx_engine._engine_instance is None and orig_engine_instance is not None:
            onnx_engine._engine_instance = orig_engine_instance
        telecom_api.get_metrics_tracker().reset()
        telecom_api.get_drift_monitor().reset()
        telecom_api._warmup_seeded = False
        telecom_api.seed_telecom_warmup(force=True)


async def test_missing_or_corrupt_model_artifact_and_recovery_lifecycle(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    import httpx
    from app.api import telecom as telecom_api
    from app.main import app, lifespan
    from app.telecom import onnx_engine

    RealOnnxEngine = onnx_engine.OnnxInferenceEngine
    missing_path = tmp_path / "missing_sms_fraud_model.onnx"
    corrupt_path = tmp_path / "corrupt_sms_fraud_model.onnx"
    corrupt_path.write_bytes(b"corrupt-non-protobuf-payload")
    bad_meta_path = tmp_path / "sms_fraud_metadata.json"
    bad_meta_path.write_text('{"model_sha256": "' + ("0" * 64) + '"}', encoding="utf-8")

    # Direct instantiation fails closed on missing or corrupt/tampered model artifacts
    try:
        RealOnnxEngine(model_path=missing_path)
    except FileNotFoundError:
        pass
    else:
        raise AssertionError("Expected FileNotFoundError for missing ONNX model")

    try:
        RealOnnxEngine(model_path=corrupt_path, metadata_path=bad_meta_path)
    except RuntimeError as exc:
        assert "SHA-256 mismatch" in str(exc)
    else:
        raise AssertionError("Expected RuntimeError for SHA-256 mismatch")

    try:
        RealOnnxEngine(model_path=corrupt_path, verify_sha256=False)
    except RuntimeError as exc:
        assert "Failed to initialize ONNX Runtime session" in str(exc)
    else:
        raise AssertionError("Expected RuntimeError for corrupt ONNX binary")

    _patch_lifespan_noop_infra(monkeypatch)
    monkeypatch.setattr(
        "app.api.health.get_settings",
        lambda: SimpleNamespace(
            APP_ENV="development", OPENAI_API_KEY=None, MODEL_NAME="gpt-4.1-mini"
        ),
    )
    stub_store = _healthy_stub_velocity_store()
    monkeypatch.setattr("app.api.telecom.get_velocity_store", lambda: stub_store)

    orig_engine_instance = onnx_engine._engine_instance
    session = _FakeSession(
        {
            "disputes": "disputes",
            "investigations": "investigations",
            "audit_records": "audit_records",
        }
    )

    try:
        # Phase A: Missing model artifact on cold boot
        onnx_engine._engine_instance = None
        monkeypatch.setattr(telecom_api, "_warmup_seeded", False)
        telecom_api.get_metrics_tracker().reset()
        telecom_api.get_drift_monitor().reset()

        with monkeypatch.context() as mp:
            mp.setattr(
                onnx_engine,
                "OnnxInferenceEngine",
                lambda *args, **kwargs: RealOnnxEngine(model_path=missing_path),
            )
            async with lifespan(app):
                assert app.state.startup_complete is True
                assert telecom_api._warmup_seeded is False

                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(
                    transport=transport, base_url="http://testserver"
                ) as client:
                    health_resp = await client.get("/api/v1/health")
                    assert health_resp.status_code == 200
                    assert health_resp.json()["status"] == "ok"

                    try:
                        await ready(
                            cast(AsyncSession, session),
                            request=SimpleNamespace(app=app),  # type: ignore[arg-type]
                        )
                    except AppError as exc:
                        assert exc.code == "READINESS_MODEL_UNAVAILABLE"
                        assert exc.status_code == 503
                    else:
                        raise AssertionError("Expected 503 READINESS_MODEL_UNAVAILABLE")

                    tel_health = await client.get("/api/v1/telecom/health")
                    assert tel_health.status_code == 200
                    th_json = tel_health.json()
                    assert th_json["status"] == "degraded"
                    assert th_json["ml_engine_status"] == "unavailable"
                    assert th_json["model_sha256"] == ""

                    summary_resp = await client.get("/api/v1/telecom/metrics/summary")
                    assert summary_resp.status_code == 200
                    assert summary_resp.json()["ml_engine_status"] == "unavailable"
                    assert summary_resp.json()["warmup_event_count"] == 0

                    drift_resp = await client.get("/api/v1/telecom/drift")
                    assert drift_resp.status_code == 200

                    classify_resp = await client.post(
                        "/v1/classify",
                        json={
                            "sender": "+14155552671",
                            "recipient": "+14155559801",
                            "carrier": "Verizon Wireless",
                            "message": "Your verification code is 492018.",
                        },
                    )
                    assert classify_resp.status_code == 200
                    c_json = classify_resp.json()
                    assert c_json["ml_signal_valid"] is False
                    assert c_json["ml_signal_status"] == "unavailable"
                    assert c_json["verdict"] == "FLAG"
                    assert c_json["fraud_score"] == 0.4
                    assert "ML:ENGINE_UNAVAILABLE" in c_json["signals"]
                    assert "ML:BENIGN_CLASSIFICATION" not in c_json["signals"]

                    batch_resp = await client.post(
                        "/v1/events/batch",
                        json={
                            "events": [
                                {
                                    "sender": "+14155552671",
                                    "recipient": "+14155559801",
                                    "message": "Your appointment is confirmed for tomorrow.",
                                },
                                {
                                    "sender": "+15550001234",
                                    "recipient": "+14155559802",
                                    "message": (
                                        "IRS FINAL NOTICE: Federal arrest warrant issued for "
                                        "delinquent tax debt. Settle immediately within 2 hours."
                                    ),
                                },
                            ]
                        },
                    )
                    assert batch_resp.status_code == 200
                    b_results = batch_resp.json()["results"]
                    assert b_results[0]["ml_signal_status"] == "unavailable"
                    assert b_results[0]["verdict"] == "FLAG"
                    assert b_results[1]["ml_signal_status"] == "unavailable"
                    assert b_results[1]["verdict"] == "BLOCK"
                    assert b_results[1]["fraud_score"] == 1.0

        # Phase B: Corrupt / tampered model artifact fails safely without HTTP 500
        onnx_engine._engine_instance = None
        with monkeypatch.context() as mp:
            mp.setattr(
                onnx_engine,
                "OnnxInferenceEngine",
                lambda *args, **kwargs: RealOnnxEngine(
                    model_path=corrupt_path, metadata_path=bad_meta_path
                ),
            )
            async with lifespan(app):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(
                    transport=transport, base_url="http://testserver"
                ) as client:
                    try:
                        await ready(
                            cast(AsyncSession, session),
                            request=SimpleNamespace(app=app),  # type: ignore[arg-type]
                        )
                    except AppError as exc:
                        assert exc.code == "READINESS_MODEL_UNAVAILABLE"
                        assert exc.status_code == 503
                    else:
                        raise AssertionError("Expected 503 READINESS_MODEL_UNAVAILABLE")

                    corrupt_health = await client.get("/api/v1/telecom/health")
                    assert corrupt_health.status_code == 200
                    assert corrupt_health.json()["status"] == "degraded"
                    assert corrupt_health.json()["ml_engine_status"] == "unavailable"
                    assert corrupt_health.json()["model_sha256"] == ""

                    corrupt_classify = await client.post(
                        "/v1/classify",
                        json={
                            "sender": "+14155552671",
                            "recipient": "+14155559801",
                            "message": "Your verification code is 492018.",
                        },
                    )
                    assert corrupt_classify.status_code == 200
                    assert corrupt_classify.json()["ml_signal_valid"] is False
                    assert corrupt_classify.json()["ml_signal_status"] == "unavailable"
                    assert corrupt_classify.json()["verdict"] == "FLAG"

        # Phase C: Recovery once valid model is available again (no restart required)
        app.state.startup_complete = True
        assert onnx_engine._engine_instance is None
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            recovered_ready = await ready(
                cast(AsyncSession, session),
                request=SimpleNamespace(app=app),  # type: ignore[arg-type]
            )
            assert recovered_ready == {"status": "ready"}

            recovered_health = await client.get("/api/v1/telecom/health")
            assert recovered_health.status_code == 200
            rh_json = recovered_health.json()
            assert rh_json["status"] == "healthy"
            assert rh_json["ml_engine_status"] == "healthy"
            assert len(rh_json["model_sha256"]) == 64

            recovered_classify = await client.post(
                "/v1/classify",
                json={
                    "sender": "+14155552671",
                    "recipient": "+14155559801",
                    "carrier": "Verizon Wireless",
                    "message": "Your verification code is 492018.",
                },
            )
            assert recovered_classify.status_code == 200
            rc_json = recovered_classify.json()
            assert rc_json["ml_signal_valid"] is True
            assert rc_json["ml_signal_status"] == "valid"
            assert rc_json["verdict"] == "ALLOW"

            recovered_summary = await client.get("/api/v1/telecom/metrics/summary")
            assert recovered_summary.status_code == 200
            assert recovered_summary.json()["warmup_event_count"] == 40
            assert recovered_summary.json()["ml_engine_status"] == "healthy"
    finally:
        monkeypatch.undo()
        if onnx_engine._engine_instance is None:
            onnx_engine._engine_instance = orig_engine_instance
        telecom_api.get_metrics_tracker().reset()
        telecom_api.get_drift_monitor().reset()
        telecom_api._warmup_seeded = False
        telecom_api.seed_telecom_warmup(force=True)


async def test_ort_session_initialization_failure_reports_not_ready_and_degrades_safely(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx
    from app.api import telecom as telecom_api
    from app.main import app, lifespan
    from app.telecom import onnx_engine

    _patch_lifespan_noop_infra(monkeypatch)
    monkeypatch.setattr(
        "app.api.health.get_settings",
        lambda: SimpleNamespace(
            APP_ENV="development", OPENAI_API_KEY=None, MODEL_NAME="gpt-4.1-mini"
        ),
    )
    stub_store = _healthy_stub_velocity_store()
    monkeypatch.setattr("app.api.telecom.get_velocity_store", lambda: stub_store)

    orig_engine_instance = onnx_engine._engine_instance
    session = _FakeSession(
        {
            "disputes": "disputes",
            "investigations": "investigations",
            "audit_records": "audit_records",
        }
    )

    def _fail_ort_session(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("Simulated ORT CPU EP initialization failure")

    try:
        onnx_engine._engine_instance = None
        monkeypatch.setattr(telecom_api, "_warmup_seeded", False)
        telecom_api.get_metrics_tracker().reset()
        telecom_api.get_drift_monitor().reset()

        with monkeypatch.context() as mp:
            mp.setattr(onnx_engine.ort, "InferenceSession", _fail_ort_session)
            async with lifespan(app):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(
                    transport=transport, base_url="http://testserver"
                ) as client:
                    health_resp = await client.get("/api/v1/health")
                    assert health_resp.status_code == 200

                    try:
                        await ready(
                            cast(AsyncSession, session),
                            request=SimpleNamespace(app=app),  # type: ignore[arg-type]
                        )
                    except AppError as exc:
                        assert exc.code == "READINESS_MODEL_UNAVAILABLE"
                        assert exc.status_code == 503
                    else:
                        raise AssertionError("Expected 503 READINESS_MODEL_UNAVAILABLE")

                    th_resp = await client.get("/api/v1/telecom/health")
                    assert th_resp.status_code == 200
                    assert th_resp.json()["status"] == "degraded"
                    assert th_resp.json()["ml_engine_status"] == "unavailable"

                    classify_resp = await client.post(
                        "/v1/classify",
                        json={
                            "sender": "+14155552671",
                            "recipient": "+14155559801",
                            "message": "Your appointment is confirmed for 2pm.",
                        },
                    )
                    assert classify_resp.status_code == 200
                    assert classify_resp.json()["ml_signal_valid"] is False
                    assert classify_resp.json()["ml_signal_status"] == "unavailable"
                    assert classify_resp.json()["verdict"] == "FLAG"

        # ORT recovers cleanly when InferenceSession succeeds again
        app.state.startup_complete = True
        assert await ready(
            cast(AsyncSession, session),
            request=SimpleNamespace(app=app),  # type: ignore[arg-type]
        ) == {"status": "ready"}
    finally:
        monkeypatch.undo()
        if onnx_engine._engine_instance is None:
            onnx_engine._engine_instance = orig_engine_instance
        telecom_api.get_metrics_tracker().reset()
        telecom_api.get_drift_monitor().reset()
        telecom_api._warmup_seeded = False
        telecom_api.seed_telecom_warmup(force=True)


async def test_redis_unavailable_with_valid_model_and_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time
    from contextlib import asynccontextmanager

    import httpx
    from app.api import telecom as telecom_api
    from app.main import app as fastapi_app
    from app.telecom.onnx_engine import get_inference_engine
    from app.telecom.velocity_store import VelocityStore

    should_fail_redis = True

    class _MockPipeline:
        def __getattr__(self, _name: str) -> Any:
            return lambda *_args, **_kwargs: None

        async def execute(self) -> list[int]:
            if should_fail_redis:
                raise ConnectionError("Redis unavailable")
            return [0, 1, 1, 1] * 6

    class _MockRedisClient:
        @asynccontextmanager
        async def pipeline(self, transaction: bool = False) -> Any:
            del transaction
            yield _MockPipeline()

    engine = get_inference_engine()
    store = VelocityStore(redis_url="redis://127.0.0.1:59997/9")
    monkeypatch.setattr(store, "_get_client", lambda: _MockRedisClient())
    monkeypatch.setattr("app.api.telecom.get_velocity_store", lambda: store)
    monkeypatch.setattr("app.api.telecom.get_inference_engine", lambda: engine)
    monkeypatch.setattr("app.api.health.get_inference_engine", lambda: engine)

    session = _FakeSession(
        {
            "disputes": "disputes",
            "investigations": "investigations",
            "audit_records": "audit_records",
        }
    )

    try:
        transport = httpx.ASGITransport(app=fastapi_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. Redis down with valid model -> /v1/classify succeeds with valid ML + local fallback
            classify_deg = await client.post(
                "/v1/classify",
                json={
                    "sender": "+14155552671",
                    "recipient": "+14155559801",
                    "carrier": "Verizon Wireless",
                    "message": "Your dentist appointment is tomorrow at 10am.",
                },
            )
            assert classify_deg.status_code == 200
            assert classify_deg.json()["ml_signal_valid"] is True
            assert classify_deg.json()["ml_signal_status"] == "valid"

            th_deg = await client.get("/api/v1/telecom/health")
            assert th_deg.status_code == 200
            assert th_deg.json()["status"] == "degraded"
            assert th_deg.json()["velocity_backend"] == "local_memory_fallback"
            assert th_deg.json()["velocity_degraded_mode"] is True
            assert th_deg.json()["ml_engine_status"] == "healthy"

            # Development readiness remains ready (local fallback), production fails 503
            monkeypatch.setattr(
                "app.api.health.get_settings",
                lambda: SimpleNamespace(APP_ENV="development", OPENAI_API_KEY=None),
            )
            assert await ready(cast(AsyncSession, session)) == {"status": "ready"}

            monkeypatch.setattr(
                "app.api.health.get_settings",
                lambda: SimpleNamespace(
                    APP_ENV="production",
                    OPENAI_API_KEY="set",
                    QUEUE_REDIS_URL="redis://127.0.0.1:59997/9",
                ),
            )
            monkeypatch.setattr("app.api.health.validate_production_checkpointer", lambda: None)

            async def _fail_ping(_url: str) -> None:
                raise ConnectionError("Redis unavailable")

            monkeypatch.setattr("app.api.health.check_redis_connectivity", _fail_ping)
            try:
                await ready(cast(AsyncSession, session))
            except AppError as exc:
                assert exc.code == "READINESS_QUEUE_UNAVAILABLE"
                assert exc.status_code == 503
            else:
                raise AssertionError("Expected 503 READINESS_QUEUE_UNAVAILABLE in production")

            # 2. Redis recovers after circuit cooldown
            should_fail_redis = False
            store._fallback_until = time.monotonic() - 1.0
            classify_rec = await client.post(
                "/v1/classify",
                json={
                    "sender": "+14155552672",
                    "recipient": "+14155559801",
                    "carrier": "Verizon Wireless",
                    "message": "Your pharmacy prescription is ready.",
                },
            )
            assert classify_rec.status_code == 200
            th_rec = await client.get("/api/v1/telecom/health")
            assert th_rec.status_code == 200
            assert th_rec.json()["status"] == "healthy"
            assert th_rec.json()["velocity_backend"] == "redis"
            assert th_rec.json()["velocity_degraded_mode"] is False

            async def _ok_ping(_url: str) -> None:
                return None

            monkeypatch.setattr("app.api.health.check_redis_connectivity", _ok_ping)
            assert await ready(cast(AsyncSession, session)) == {"status": "ready"}
    finally:
        await store.close()
        telecom_api.get_metrics_tracker().reset()
        telecom_api.get_drift_monitor().reset()
        telecom_api._warmup_seeded = False
        telecom_api.seed_telecom_warmup(force=True)


def test_gemini_default_settings_and_openai_backward_compatibility() -> None:
    from app.config import (
        DEFAULT_GEMINI_MODEL_NAME,
        DEFAULT_OPENAI_MODEL_NAME,
        GEMINI_OPENAI_COMPAT_BASE_URL,
        Settings,
    )

    default_cfg = Settings(GEMINI_API_KEY=None, OPENAI_API_KEY=None)
    assert default_cfg.MODEL_PROVIDER == "gemini"
    assert default_cfg.MODEL_NAME == DEFAULT_GEMINI_MODEL_NAME
    assert default_cfg.MODEL_BASE_URL == GEMINI_OPENAI_COMPAT_BASE_URL
    assert default_cfg.resolved_llm_api_key == ""

    compat_cfg = Settings(OPENAI_API_KEY="sk-legacy-openai-key", MODEL_NAME="gpt-4.1-mini")
    assert compat_cfg.MODEL_PROVIDER == "openai_compatible"
    assert compat_cfg.MODEL_NAME == DEFAULT_OPENAI_MODEL_NAME
    assert compat_cfg.MODEL_BASE_URL is None
    assert compat_cfg.resolved_llm_api_key == "sk-legacy-openai-key"

    compat_default_model = Settings(OPENAI_API_KEY="sk-legacy-only-key")
    assert compat_default_model.MODEL_PROVIDER == "openai_compatible"
    assert compat_default_model.MODEL_NAME == DEFAULT_OPENAI_MODEL_NAME


async def test_gemini_gateway_live_transition_and_key_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api.health import health
    from app.config import GEMINI_OPENAI_COMPAT_BASE_URL, Settings
    from app.services import model_gateway
    from app.services.model_gateway import ModelGateway, reset_gateway_runtime_status
    from pydantic import BaseModel

    class _DummySchema(BaseModel):
        summary: str

    captured_init: dict[str, Any] = {}
    gemini_key = "AIzaSySyntheticTestKey1234567890123456"

    class _FakeMsg:
        usage_metadata = {"input_tokens": 10, "output_tokens": 5}
        response_metadata = {"id": "resp_gem_1", "model_name": "gemini-2.5-flash"}
        content = ""

    class _OkStructured:
        async def ainvoke(self, _messages: object) -> object:
            return {"parsed": _DummySchema(summary="ok"), "raw": _FakeMsg()}

    class _OkChat:
        def __init__(self, **kwargs: object) -> None:
            captured_init.update(kwargs)

        def with_structured_output(self, _schema: object, **_kwargs: object) -> _OkStructured:
            return _OkStructured()

    monkeypatch.setattr(model_gateway, "ChatOpenAI", _OkChat)
    settings = Settings(GEMINI_API_KEY=gemini_key, MODEL_MAX_RETRIES=0)
    monkeypatch.setattr("app.api.health.get_settings", lambda: settings)
    reset_gateway_runtime_status()
    try:
        initial = await health()
        assert initial["execution_mode"] == "configured_unverified"
        assert initial["model_provider"] == "gemini"
        assert initial["configured_model_name"] == "gemini-2.5-flash"

        gw = ModelGateway(settings)
        res = await gw.generate_structured(
            system_prompt="sys",
            user_prompt="usr",
            schema=_DummySchema,
            prompt_template_id="tpl",
            prompt_template_version="v1",
            prompt_template_sha256="sha",
        )
        assert res is not None
        assert captured_init["model"] == "gemini-2.5-flash"
        assert captured_init["base_url"] == GEMINI_OPENAI_COMPAT_BASE_URL
        assert captured_init["api_key"].get_secret_value() == gemini_key

        verified = await health()
        assert verified["execution_mode"] == "live_llm"
        assert verified["llm_verified"] is True
        assert verified["model_provider"] == "gemini"
        assert verified["model_name"] == "gemini-2.5-flash"

        class _FailStructured:
            async def ainvoke(self, _messages: object) -> object:
                raise RuntimeError(f"upstream error for {gemini_key}")

        class _FailChat:
            def __init__(self, **_kwargs: object) -> None:
                pass

            def with_structured_output(self, _schema: object, **_kwargs: object) -> _FailStructured:
                return _FailStructured()

        monkeypatch.setattr(model_gateway, "ChatOpenAI", _FailChat)
        failed_res = await gw.generate_structured(
            system_prompt="sys",
            user_prompt="usr",
            schema=_DummySchema,
            prompt_template_id="tpl",
            prompt_template_version="v1",
            prompt_template_sha256="sha",
        )
        assert failed_res is None
        failed_health = await health()
        assert failed_health["execution_mode"] == "heuristic_fallback"
        assert gemini_key not in str(failed_health["last_provider_error"])
        assert "[REDACTED_API_KEY]" in str(failed_health["last_provider_error"])
    finally:
        reset_gateway_runtime_status()


async def test_ready_production_accepts_gemini_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FakeSession(
        {
            "disputes": "disputes",
            "investigations": "investigations",
            "audit_records": "audit_records",
        }
    )
    monkeypatch.setattr("app.api.health.validate_production_checkpointer", lambda: None)

    async def _ok_redis(_url: str) -> None:
        return None

    monkeypatch.setattr("app.api.health.check_redis_connectivity", _ok_redis)
    monkeypatch.setattr(
        "app.api.health.get_settings",
        lambda: SimpleNamespace(
            APP_ENV="production",
            MODEL_PROVIDER="gemini",
            GEMINI_API_KEY="AIzaSySyntheticProdKey1234567890123456",
            OPENAI_API_KEY=None,
            QUEUE_REDIS_URL="redis://localhost:6379/0",
        ),
    )
    assert await ready(cast(AsyncSession, session)) == {"status": "ready"}
    monkeypatch.setattr(
        "app.api.health.get_settings",
        lambda: SimpleNamespace(
            APP_ENV="production",
            MODEL_PROVIDER="gemini",
            GEMINI_API_KEY=None,
            OPENAI_API_KEY=None,
            QUEUE_REDIS_URL="redis://localhost:6379/0",
        ),
    )
    try:
        await ready(cast(AsyncSession, session))
    except AppError as exc:
        assert exc.code == "READINESS_PROVIDER_NOT_CONFIGURED"
    else:
        raise AssertionError("Expected READINESS_PROVIDER_NOT_CONFIGURED when both keys are unset")
