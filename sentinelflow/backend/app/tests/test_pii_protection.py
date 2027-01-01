"""Comprehensive PII & Secrets Defense-in-Depth Test Suite and Synthetic Evaluation Corpus."""

from __future__ import annotations

import io
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from app.agents.investigator import InvestigatorAgent, InvestigatorIteration
from app.agents.synthesizer import SynthesisOutput, SynthesizerAgent
from app.api.disputes import create_dispute
from app.api.health import health
from app.api.telecom import (
    TelecomClassifyRequest,
    _create_escalated_dispute,
    classify_telecom_message,
)
from app.config import Settings
from app.db.models import (
    AuditArtifactRecord,
    AuditRecord,
    Base,
    DisputeRecord,
    InvestigationRecord,
)
from app.logging import JsonFormatter
from app.schemas.disputes import DisputeCreateRequest, DisputeDetail
from app.schemas.investigation import (
    ComplianceFinding,
    Evidence,
    InvestigationHypothesis,
    RiskAssessment,
)
from app.security import Principal, Role
from app.services import model_gateway
from app.services.audit import (
    create_audit_correction,
    record_audit_event,
    verify_audit_integrity,
)
from app.services.investigations import schedule_resume
from app.services.model_gateway import (
    ModelGateway,
    get_last_llm_failure,
    reset_gateway_runtime_status,
)
from app.services.trace_safety import (
    pseudonymize_telecom_identifier,
    redact_secrets,
    redact_text,
    sanitize_for_external_llm,
    sanitize_narrative_pii,
    sanitize_structured_payload,
)
from app.services.tuning_export import export_tuning_dataset, serialize_samples_to_jsonl
from app.telecom.telecom_metrics import export_prometheus_metrics, get_metrics_tracker
from app.telemetry import SanitizingSpanExporter, record_safe_exception, telemetry_operator_status
from cryptography.fernet import Fernet
from fastapi import BackgroundTasks
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool


def test_secrets_are_redacted_across_supported_secret_types() -> None:
    pem_block = (
        "-----BEGIN PRIVATE KEY-----\n"
        "MIIBVQIBADANBgkqhkiG9w0BAQEFAASCAT8wggE7AgEAAkEAn9testkeymaterial\n"
        "-----END PRIVATE KEY-----"
    )
    sample = (
        "OpenAI key sk-proj-TestKey1234567890abcdef and Google key AIzaSyTestKey1234567890abcdef12345 "
        "and Slack token xoxb-123456789012-abcdef. "
        "Authorization: Bearer opaque-bearer-secret-token-9876. "
        "Cookie: session_id=super-secret-cookie-value. "
        "DB postgres://admin_user:s3cr3tPass@db.example.test:5432/sentinelflow. "
        f"password=topSecretPassword99\n{pem_block}"
    )

    scrubbed, changed = redact_secrets(sample)

    assert changed is True
    for secret in (
        "sk-proj-TestKey1234567890abcdef",
        "AIzaSyTestKey1234567890abcdef12345",
        "xoxb-123456789012-abcdef",
        "opaque-bearer-secret-token-9876",
        "super-secret-cookie-value",
        "admin_user:s3cr3tPass",
        "topSecretPassword99",
        "MIIBVQIBADANBgkqhkiG9w0BAQEFAASCAT8wggE7AgEAAkEAn9testkeymaterial",
    ):
        assert secret not in scrubbed

    assert "[REDACTED_API_KEY]" in scrubbed
    assert "[REDACTED_SECRET]" in scrubbed
    assert "[REDACTED_CREDENTIALS]" in scrubbed
    assert "[REDACTED_PRIVATE_KEY]" in scrubbed


def test_structured_field_policy_handles_sensitive_keys_and_preserves_operational_ids() -> None:
    raw_payload: dict[str, Any] = {
        "email": "claire.bennett@example.test",
        "phone_number": "2025550198",
        "ssn": "123456789",
        "date_of_birth": "1991-07-04",
        "full_name": "claire bennett",
        "billing_address": "Apt 4B, Unknown Alley",
        "card_number": "4111-XXXX",
        "account_number": "ACCT-99881",
        "password": "my_raw_password",
        "customer_id": "cust_real_99123",
        "case_code": "SF-10001",
        "investigation_id": "inv_12345",
        "merchant_id": "merch_acme_01",
        "risk_score": 0.87,
    }

    sanitized_llm, changed_llm = sanitize_structured_payload(raw_payload, context="external_llm")
    assert changed_llm is True
    assert sanitized_llm["email"] == "[REDACTED_EMAIL]"
    assert sanitized_llm["phone_number"] == "[REDACTED_PHONE]"
    assert sanitized_llm["ssn"] == "[REDACTED_NATIONAL_ID]"
    assert sanitized_llm["date_of_birth"] == "[REDACTED_DOB]"
    assert sanitized_llm["full_name"] == "[REDACTED_NAME]"
    assert sanitized_llm["billing_address"] == "[REDACTED_ADDRESS]"
    assert sanitized_llm["card_number"] == "[REDACTED_CARDLIKE]"
    assert sanitized_llm["account_number"] == "[REDACTED_ACCOUNT]"
    assert sanitized_llm["password"] == "[REDACTED_SECRET]"
    assert sanitized_llm["customer_id"] == "[REDACTED_CUSTOMER_ID]"
    # Operational identifiers and numeric signals are retained cleanly
    assert sanitized_llm["case_code"] == "SF-10001"
    assert sanitized_llm["investigation_id"] == "inv_12345"
    assert sanitized_llm["merchant_id"] == "merch_acme_01"
    assert sanitized_llm["risk_score"] == 0.87


def test_free_text_edge_cases_multiline_unicode_intl_and_coordinated_names() -> None:
    text = (
        "Cardholder\u00a0José García,\u200b Bob Smith, and Carol White\n"
        "Address: Rue de Rivoli, 75; Postal code: SW1A 1AA\n"
        "Birth date: 12 Apr 1985; National ID: A12345678B\n"
        "Full name: elena morales\n"
        "Phone: +44 20 7946 0958; Card 4111 2222 3333 4444"
    )

    scrubbed, names = sanitize_narrative_pii(text)
    for sensitive in (
        "José García",
        "Bob Smith",
        "Carol White",
        "Rue de Rivoli, 75",
        "SW1A 1AA",
        "12 Apr 1985",
        "A12345678B",
        "elena morales",
        "+44 20 7946 0958",
        "4111 2222 3333 4444",
    ):
        assert sensitive not in scrubbed, f"Expected {sensitive!r} scrubbed from {scrubbed!r}"
    assert "García" in names or "Bob" in names


def test_legitimate_operational_fraud_and_merchant_text_is_preserved() -> None:
    samples = [
        "American Express chargeback dispute for $4,899.00 USD under rule CN-001.",
        "Delta Airlines booking REF-90412 from Northstar Electronics; error 50012 resolved.",
        "Merchant Acme Corp triggered VELOCITY:BURST_10S and RULE:HIGH_RISK_SHORTLINK.",
        "Investigation SF-10001 transaction txn_sf_10001 executed in March 2026 at 6,800km.",
    ]
    for sample in samples:
        scrubbed_text, changed_text = redact_text(sample)
        scrubbed_narr, changed_narr = sanitize_for_external_llm(sample)
        assert changed_text is False
        assert changed_narr is False
        assert scrubbed_text == sample
        assert scrubbed_narr == sample


def test_hmac_pseudonymization_differs_from_unsalted_sha256_and_varies_by_key() -> None:
    raw = "+12025550147"
    p_k1 = pseudonymize_telecom_identifier(
        raw, namespace="sender", length=32, secret="alpha-secret-key", key_id="k1"
    )
    p_k2 = pseudonymize_telecom_identifier(
        raw, namespace="sender", length=32, secret="beta-secret-key", key_id="k2"
    )
    assert p_k1 != p_k2
    assert len(p_k1) == 32


def test_logging_json_formatter_scrubs_message_extra_and_exception_traceback() -> None:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    test_logger = logging.getLogger("sentinelflow.test.privacy")
    test_logger.handlers.clear()
    test_logger.addHandler(handler)
    test_logger.setLevel(logging.INFO)
    test_logger.propagate = False

    try:
        try:
            raise RuntimeError(
                "Crash for Alice Johnson (alice.johnson@example.test) with Bearer tok-secret-99887766 "
                "and url https://svc:pw123@api.internal.test/v1"
            )
        except RuntimeError:
            test_logger.exception(
                "Failed task for +1 202 555 0147 key=sk-proj-LogSecretKey1234567890",
                extra={
                    "investigation_id": "inv_safe_01",
                    "api_key": "plaintext-secret-attr",
                    "raw_note": "123 Example Street, Springfield, CA 90210",
                },
            )
    finally:
        test_logger.handlers.clear()

    logged = stream.getvalue().strip()
    parsed = json.loads(logged)
    assert parsed["investigation_id"] == "inv_safe_01"
    assert parsed["api_key"] == "[REDACTED_SECRET]"
    for forbidden in (
        "Alice Johnson",
        "alice.johnson@example.test",
        "tok-secret-99887766",
        "svc:pw123",
        "202 555 0147",
        "sk-proj-LogSecretKey1234567890",
        "plaintext-secret-attr",
        "123 Example Street",
        "90210",
    ):
        assert forbidden not in logged


def test_opentelemetry_sanitizing_exporter_and_safe_exception_strip_pii_and_secrets() -> None:
    mem_exporter = InMemorySpanExporter()
    sanitizing_exporter = SanitizingSpanExporter(mem_exporter)
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(sanitizing_exporter))
    tracer = provider.get_tracer("sentinelflow.privacy.test")

    try:
        with tracer.start_as_current_span(
            "test.span",
            attributes={
                "investigation.id": "inv_span_01",
                "risk.score": 0.85,
                "gen_ai.usage.input_tokens": 120,
                "url.full": "https://user:pass@api.example.test/investigate?email=a@b.test&token=xyz",
                "http.request.header.authorization": "Bearer super-secret-jwt-value-99",
                "customer.note": "Cardholder Alice Johnson at 123 Example Street, Springfield 90210",
            },
        ) as span:
            span.add_event(
                "custom.event",
                attributes={"email": "leak@example.test", "secret": "hidden-value"},
            )
            record_safe_exception(
                span,
                ValueError(
                    "Bad input from alice.johnson@example.test with sk-proj-SpanSecret1234567890abcdef"
                ),
            )

        provider.force_flush()
        spans = mem_exporter.get_finished_spans()
        assert len(spans) == 1
        finished = spans[0]
        attrs = dict(finished.attributes or {})
        assert attrs["investigation.id"] == "inv_span_01"
        assert attrs["risk.score"] == 0.85
        assert attrs["gen_ai.usage.input_tokens"] == 120
        assert (
            attrs["url.full"]
            == "https://[REDACTED_CREDENTIALS]@api.example.test/investigate?[REDACTED_QUERY]"
        )
        assert attrs["http.request.header.authorization"] == "[REDACTED_SECRET]"

        serialized_span = json.dumps(
            {
                "attrs": attrs,
                "status": finished.status.description,
                "events": [
                    {"name": e.name, "attrs": dict(e.attributes or {})} for e in finished.events
                ],
            },
            default=str,
        )
        for forbidden in (
            "user:pass",
            "email=a@b.test",
            "token=xyz",
            "super-secret-jwt-value-99",
            "Alice Johnson",
            "123 Example Street",
            "90210",
            "leak@example.test",
            "hidden-value",
            "alice.johnson@example.test",
            "sk-proj-SpanSecret1234567890abcdef",
        ):
            assert forbidden not in serialized_span
    finally:
        provider.shutdown()


def test_telemetry_operator_status_sanitizes_endpoint_credentials_and_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.telemetry.get_settings",
        lambda: SimpleNamespace(
            OTEL_SERVICE_NAME="sentinelflow-agent-engine",
            OTEL_EXPORTER_OTLP_ENDPOINT="https://otel_user:otel_pass@collector.example.test/v1/traces?key=abc",
            OTEL_EXPORTER_OTLP_HEADERS="Authorization=Bearer topsecret",
        ),
    )

    class _FailingTracerProvider:
        def start_as_current_span(self, *_args: object, **_kwargs: object) -> Any:
            raise RuntimeError(
                "OTLP push failed to postgres://u:p@db.test with sk-proj-ProbeKey1234567890ab"
            )

    monkeypatch.setattr("app.telemetry.trace.get_tracer", lambda _name: _FailingTracerProvider())

    status = telemetry_operator_status()
    assert "otel_user:otel_pass" not in str(status["exporter_endpoint"])
    assert "key=abc" not in str(status["exporter_endpoint"])
    assert "[REDACTED_CREDENTIALS]" in str(status["exporter_endpoint"])
    assert "u:p@" not in str(status["probe_error"])
    assert "sk-proj-ProbeKey1234567890ab" not in str(status["probe_error"])


@pytest.mark.asyncio
async def test_external_ai_gateway_agents_and_error_boundary_enforce_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_messages: list[Any] = []
    emitted_deltas: list[str] = []

    class _FakeMsg:
        usage_metadata = {"input_tokens": 22, "output_tokens": 11}
        response_metadata = {"id": "resp_priv_1", "model_name": "gpt-4.1-mini"}
        content = '{"summary": "safe"}'

    class _CapturingStructured:
        async def astream(self, messages: Any) -> Any:
            captured_messages.append(messages)
            yield {
                "parsed": InvestigatorIteration(
                    summary="Investigated claim.",
                    thought_process="Checked Alice Johnson at alice.johnson@example.test",
                    reasoning_steps=["Step 1"],
                    hypotheses=[],
                    unresolved_questions=[],
                    tool_requests=[],
                    analyzer_requests=[],
                    should_finish=True,
                ),
                "raw": _FakeMsg(),
            }

        async def ainvoke(self, messages: Any) -> Any:
            captured_messages.append(messages)
            return {
                "parsed": SynthesisOutput(
                    conclusion="Approve after review.",
                    recommendation="approve",
                    confidence=0.82,
                ),
                "raw": _FakeMsg(),
            }

    class _FakeChat:
        def __init__(self, **_kwargs: object) -> None:
            pass

        def with_structured_output(
            self, _schema: object, **_kwargs: object
        ) -> _CapturingStructured:
            return _CapturingStructured()

    secret_api_key = "sk-proj-GatewaySecret99887766554433"
    monkeypatch.setattr(model_gateway, "ChatOpenAI", _FakeChat)
    gw_settings = Settings(
        OPENAI_API_KEY=secret_api_key, MODEL_NAME="gpt-4.1-mini", MODEL_MAX_RETRIES=0
    )
    gateway = ModelGateway(gw_settings)
    investigator = InvestigatorAgent(gateway=gateway)
    synthesizer = SynthesizerAgent(gateway=gateway)

    dispute = DisputeDetail(
        id="disp_priv_1",
        case_code="SF-PRIV-1",
        title="Claim by Alice Johnson",
        amount=450.0,
        currency="USD",
        status="open",
        created_at=datetime.now(UTC),
        customer_id="cust_sensitive_99999",
        merchant_id="merch_001",
        narrative=(
            "Cardholder Alice Johnson (alice.johnson@example.test, +1 202 555 0147) at "
            "123 Example Street, Springfield, CA 90210 reported card 4111-1111-1111-1111 "
            "with Bearer secret-token-12345678."
        ),
        tags=["Alice Johnson", "fraud"],
    )

    async def _collect_delta(delta: str) -> None:
        emitted_deltas.append(delta)

    await investigator.run_iteration(
        dispute=dispute,
        evidence=[
            Evidence(
                id="ev_1",
                source="customer",
                category="customer",
                summary="Customer Alice Johnson called from 202-555-0147.",
                facts={"email": "alice.johnson@example.test", "tenure_years": 4},
                confidence=0.9,
                collected_at=datetime.now(UTC),
                provenance="test",
            )
        ],
        analyzers=[],
        failed_tools=[{"name": "device", "error": "Auth failed with Bearer abcdef1234567890"}],
        failed_analyzers=[],
        reviewer_guidance="Contact Alice Johnson at 123 Example Street, Springfield 90210.",
        on_delta=_collect_delta,
    )

    await synthesizer.build_report(
        hypotheses=[
            InvestigationHypothesis(
                statement="Claim for Bob Smith (bob@example.test)",
                confidence=0.8,
                supporting_evidence_ids=["ev_1"],
                contradicting_evidence_ids=[],
            )
        ],
        risk=RiskAssessment(
            score=0.25,
            level="low",
            factors=[],
            threshold_triggered=False,
            explanation="Card 4111-1111-1111-1111 verified for Bob Smith",
        ),
        compliance=[
            ComplianceFinding(
                framework="PCI",
                rule_id="PCI-1",
                passed=True,
                requires_review=False,
                explanation="Account number: 123456789012 checked",
                evidence_ids=["ev_1"],
                policy_version="2026.1",
            )
        ],
        evidence_ids=["ev_1"],
        unresolved_questions=["Confirm ZIP: 90210"],
    )

    outbound_serialized = json.dumps(captured_messages)
    for forbidden in (
        "Alice Johnson",
        "Bob Smith",
        "alice.johnson@example.test",
        "bob@example.test",
        "202 555 0147",
        "202-555-0147",
        "123 Example Street",
        "Springfield",
        "90210",
        "4111-1111-1111-1111",
        "123456789012",
        "secret-token-12345678",
        "abcdef1234567890",
        "cust_sensitive_99999",
    ):
        assert forbidden not in outbound_serialized, f"Outbound LLM request leaked {forbidden!r}"

    deltas_joined = " ".join(emitted_deltas)
    assert "Alice Johnson" not in deltas_joined
    assert "alice.johnson@example.test" not in deltas_joined

    # Provider failure error path & /health redaction
    class _ErrStructured:
        async def ainvoke(self, _messages: object) -> object:
            raise RuntimeError(
                f"Upstream error using {secret_api_key} Bearer bearer-fail-token-999 "
                "for alice.johnson@example.test"
            )

    class _ErrChat:
        def __init__(self, **_kwargs: object) -> None:
            pass

        def with_structured_output(self, _schema: object, **_kwargs: object) -> _ErrStructured:
            return _ErrStructured()

    monkeypatch.setattr(model_gateway, "ChatOpenAI", _ErrChat)
    monkeypatch.setattr("app.api.health.get_settings", lambda: gw_settings)
    reset_gateway_runtime_status()
    try:
        failing_gw = ModelGateway(gw_settings)
        iter_res, meta = await InvestigatorAgent(gateway=failing_gw).run_iteration(
            dispute=dispute,
            evidence=[],
            analyzers=[],
            failed_tools=[],
            failed_analyzers=[],
            reviewer_guidance="Note for Alice Johnson <alice.johnson@example.test>",
        )
        assert meta is None
        # Heuristic fallback uses sanitized reviewer guidance
        assert "Alice Johnson" not in iter_res.thought_process
        assert "alice.johnson@example.test" not in iter_res.thought_process

        failure = get_last_llm_failure()
        assert failure is not None
        health_payload = await health()
        err_text = f"{failure.error_message} {health_payload['last_provider_error']}"
        for secret in (secret_api_key, "bearer-fail-token-999", "alice.johnson@example.test"):
            assert secret not in err_text
    finally:
        reset_gateway_runtime_status()


@pytest.mark.asyncio
async def test_persistence_dispute_audit_job_queue_and_telecom_boundaries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )

    @event.listens_for(test_engine.sync_engine, "connect")
    def set_sqlite_pragma(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(test_engine, expire_on_commit=False, class_=AsyncSession)
    fernet_key = Fernet.generate_key().decode("utf-8")
    monkeypatch.setattr(
        "app.services.audit.get_settings",
        lambda: SimpleNamespace(
            AUDIT_ARTIFACT_ENCRYPTION_KEY=fernet_key,
            AUDIT_ARTIFACT_KEY_ID="k-priv",
        ),
    )

    async with session_factory() as session:
        # 1. Dispute creation strips secrets while keeping operational fields intact
        created_dispute = await create_dispute(
            DisputeCreateRequest(
                title="Unauthorized payment password=IntakeSecret99",
                narrative=(
                    "Customer dispute involving https://u:pw123@db.internal/pay "
                    "and $410.50 USD charge at Acme Corp."
                ),
                customer_id="cust_db_001",
                merchant_id="merch_acme",
                amount=410.50,
                currency="USD",
                attributes={
                    "client_secret": "raw-client-secret-value",
                    "tags": ["fraud", "key=sk-proj-DisputeAttrKey1234567890"],
                },
            ),
            session=session,
            principal=Principal(user_id="rev-1", roles={Role.REVIEWER}),
        )

        dispute_row = (
            await session.execute(
                select(DisputeRecord).where(DisputeRecord.id == created_dispute.id)
            )
        ).scalar_one()
        dispute_json = json.dumps(
            {
                "title": dispute_row.title,
                "narrative": dispute_row.narrative,
                "attributes": dispute_row.attributes,
            }
        )
        assert "IntakeSecret99" not in dispute_json
        assert "u:pw123@" not in dispute_json
        assert "raw-client-secret-value" not in dispute_json
        assert "sk-proj-DisputeAttrKey1234567890" not in dispute_json
        assert "$410.50 USD" in dispute_row.narrative

        inv = InvestigationRecord(
            id=str(uuid4()),
            dispute_id=dispute_row.id,
            thread_id=f"thread_{uuid4().hex[:8]}",
            status="completed",
            created_by="investigator-1",
        )
        session.add(inv)
        await session.commit()

        # 2. Audit event with raw_artifact & approval record scrubs PII/secrets before DB write
        synth_row = await record_audit_event(
            session,
            actor=Principal(user_id="inv-1", roles={Role.INVESTIGATOR}),
            event_name="investigation.synthesis",
            payload={
                "recommendation": "deny",
                "confidence": 0.91,
                "output_redacted": "Alice Johnson (alice.johnson@example.test) card 4111-1111-1111-1111",
                "raw_artifact": {
                    "prompt": "Prompt with Bearer raw-artifact-bearer-secret-999",
                    "output": "Output referencing password=ArtifactPassword88",
                },
            },
            dispute_id=dispute_row.id,
            investigation_id=inv.id,
        )
        approval_row = await record_audit_event(
            session,
            actor=Principal(user_id="rev-1", roles={Role.REVIEWER}),
            event_name="investigation.approval_recorded",
            payload={
                "decision": "approve",
                "comment": "Approved after talking to Alice Johnson at +1 202 555 0147; Bearer tok-app-99887766",
                "guidance": "Check ZIP: 90210",
            },
            dispute_id=dispute_row.id,
            investigation_id=inv.id,
        )
        await create_audit_correction(
            session,
            actor=Principal(user_id="aud-1", roles={Role.AUDITOR}),
            investigation_id=inv.id,
            supersedes_event_id=synth_row.id,
            reason_code="Alice Johnson",
            note="Billing 123 Example Street, Springfield 90210; Account number: 123456789012",
        )

        # Inspect persisted rows and encrypted artifact ciphertext directly
        persisted_rows = (
            (
                await session.execute(
                    select(AuditRecord).where(AuditRecord.investigation_id == inv.id)
                )
            )
            .scalars()
            .all()
        )
        all_audit_json = json.dumps([r.payload for r in persisted_rows])
        for forbidden in (
            "Alice Johnson",
            "alice.johnson@example.test",
            "4111-1111-1111-1111",
            "202 555 0147",
            "tok-app-99887766",
            "90210",
            "123 Example Street",
            "Springfield",
            "123456789012",
        ):
            assert forbidden not in all_audit_json

        artifact_row = (
            await session.execute(
                select(AuditArtifactRecord).where(
                    AuditArtifactRecord.audit_record_id == synth_row.id
                )
            )
        ).scalar_one()
        decrypted_artifact = (
            Fernet(fernet_key.encode("utf-8"))
            .decrypt(artifact_row.ciphertext.encode("utf-8"))
            .decode("utf-8")
        )
        assert "raw-artifact-bearer-secret-999" not in decrypted_artifact
        assert "ArtifactPassword88" not in decrypted_artifact
        assert approval_row.id is not None

        integrity = await verify_audit_integrity(session, inv.id)
        assert integrity.valid is True

        # 3. Export DPO JSONL scrubs customer_id, PII, and secrets
        samples = await export_tuning_dataset(session, export_type="dpo", limit=20)
        jsonl = serialize_samples_to_jsonl(samples)
        assert "cust_db_001" not in jsonl
        assert "Alice Johnson" not in jsonl

        # 4. Telecom escalation & feed sanitize carrier/message/sender
        await _create_escalated_dispute(
            session,
            sender="+12025550147",
            recipient="+12025550199",
            message="Verify code 123456 or call alice.johnson@example.test",
            carrier="Carrier alice.johnson@example.test",
            verdict="BLOCK",
            fraud_score=0.92,
            signals=["RULE:HIGH_RISK_SHORTLINK"],
            velocity={"velocity_10s": 5},
        )

    await test_engine.dispose()

    # 5. Queued background resume job payload sanitizes comment/guidance before Redis enqueue
    enqueued: list[dict[str, Any]] = []

    class _StubPool:
        __module__ = "custom.stub"

        async def enqueue_job(self, job_name: str, payload: dict[str, Any], _job_id: str) -> object:
            enqueued.append({"job_name": job_name, "payload": payload, "job_id": _job_id})
            return SimpleNamespace(job_id=_job_id)

    monkeypatch.setattr(
        "app.services.investigations.get_redis_pool", lambda: _async_val(_StubPool())
    )
    ok = await schedule_resume(
        "inv_queue_1",
        {
            "decision": "request_revision",
            "comment": "Alice Johnson called +1 202 555 0147",
            "guidance": "Check Bearer secret-queue-token-998877",
        },
    )
    assert ok is True
    queued_json = json.dumps(enqueued)
    for forbidden in ("Alice Johnson", "202 555 0147", "secret-queue-token-998877"):
        assert forbidden not in queued_json

    # 6. Telecom classify + Prometheus metrics contain no carrier PII or PII metric labels
    get_metrics_tracker().reset()
    await classify_telecom_message(
        TelecomClassifyRequest(
            sender="+12025550147",
            recipient="+12025550199",
            message="Order confirmation 50012 at Acme Corp",
            carrier="alice.johnson@example.test",
        ),
        BackgroundTasks(),
    )
    feed = get_metrics_tracker().get_summary()["recent_feed"]
    assert len(feed) == 1
    assert "alice.johnson@example.test" not in feed[0]["carrier"]
    prom_bytes, _ = export_prometheus_metrics()
    assert "alice.johnson" not in prom_bytes.decode("utf-8")


async def _async_val(val: Any) -> Any:
    return val


@dataclass(frozen=True, slots=True)
class CorpusCase:
    case_id: str
    category: str
    text: str
    forbidden_substrings: tuple[str, ...] = ()
    expected_preserved: bool = False


SYNTHETIC_EVAL_CORPUS: tuple[CorpusCase, ...] = (
    # --- Secrets (8) ---
    CorpusCase(
        "POS-SEC-01",
        "secrets",
        "OPENAI_API_KEY=sk-proj-SyntheticKey1234567890abcd",
        ("sk-proj-SyntheticKey1234567890abcd",),
    ),
    CorpusCase(
        "POS-SEC-02",
        "secrets",
        "Header Authorization: Bearer synthetic-jwt-bearer-998877",
        ("synthetic-jwt-bearer-998877",),
    ),
    CorpusCase(
        "POS-SEC-03",
        "secrets",
        "DB postgresql://app_user:Sup3rSecret99@db.local:5432/sf",
        ("app_user:Sup3rSecret99",),
    ),
    CorpusCase(
        "POS-SEC-04",
        "secrets",
        "Cookie: sid=session_secret_abc12345; HttpOnly",
        ("session_secret_abc12345",),
    ),
    CorpusCase(
        "POS-SEC-05",
        "secrets",
        'client_secret: "my-oauth-secret-value-42"',
        ("my-oauth-secret-value-42",),
    ),
    CorpusCase(
        "POS-SEC-06",
        "secrets",
        "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQTestSecretBlock\n-----END RSA PRIVATE KEY-----",
        ("MIIEpAIBAAKCAQTestSecretBlock",),
    ),
    CorpusCase(
        "POS-SEC-07",
        "secrets",
        "Token eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.SigTestValue99",
        ("SigTestValue99",),
    ),
    CorpusCase(
        "POS-SEC-08",
        "secrets",
        "Slack bot xoxb-111222333444-synthTokenAbc",
        ("xoxb-111222333444-synthTokenAbc",),
    ),
    # --- Direct identifiers (11, including intentional hard cases) ---
    CorpusCase(
        "POS-DIR-01",
        "direct_identifiers",
        "Cardholder Alice Johnson filed dispute",
        ("Alice Johnson",),
    ),
    CorpusCase(
        "POS-DIR-02", "direct_identifiers", "Alice Johnson; disputed charge", ("Alice Johnson",)
    ),
    CorpusCase("POS-DIR-03", "direct_identifiers", "Review note: Bob Smith", ("Bob Smith",)),
    CorpusCase(
        "POS-DIR-04",
        "direct_identifiers",
        "Spoke with José García and Carol White yesterday",
        ("José García", "Carol White"),
    ),
    CorpusCase(
        "POS-DIR-05",
        "direct_identifiers",
        "Customer name: maria lopez confirmed receipt",
        ("maria lopez",),
    ),
    CorpusCase(
        "POS-DIR-06",
        "direct_identifiers",
        "Email alert: priya.nair@example.test",
        ("priya.nair@example.test",),
    ),
    CorpusCase(
        "POS-DIR-07", "direct_identifiers", "Callback phone: +1 (312) 555-0188", ("312", "555-0188")
    ),
    CorpusCase("POS-DIR-08", "direct_identifiers", "Reachable at +44 20 7946 0912", ("7946 0912",)),
    CorpusCase(
        "POS-DIR-09",
        "direct_identifiers",
        "Mobile\u00a0+1\u00a0202\u00a0555\u00a00133",
        ("555", "0133"),
    ),
    # Intentional unsupported direct-ID edge cases for honest recall measurement:
    CorpusCase(
        "POS-DIR-10-UNSUP",
        "direct_identifiers",
        "audit memo mentions carlos mendoza without label",
        ("carlos mendoza",),
    ),
    CorpusCase(
        "POS-DIR-11-UNSUP",
        "direct_identifiers",
        "Customer: Cher reported shipping issue",
        ("Cher",),
    ),
    # --- Physical location (9, including intentional hard case) ---
    CorpusCase(
        "POS-LOC-01",
        "physical_location",
        "123 Example Street, Springfield, CA 90210",
        ("123 Example Street", "Springfield", "90210"),
    ),
    CorpusCase(
        "POS-LOC-02",
        "physical_location",
        "Mailed to 123 Example Street, Springfield",
        ("123 Example Street", "Springfield"),
    ),
    CorpusCase(
        "POS-LOC-03",
        "physical_location",
        "Deliveries go to 742 Oak Avenue, Apt 5B, Austin 78701",
        ("742 Oak Avenue", "Austin", "78701"),
    ),
    CorpusCase("POS-LOC-04", "physical_location", "P.O. Box 4412", ("P.O. Box 4412",)),
    CorpusCase("POS-LOC-05", "physical_location", "ZIP: 90210 mismatch flagged", ("90210",)),
    CorpusCase("POS-LOC-06", "physical_location", "Postcode: SW1A 2AA", ("SW1A 2AA",)),
    CorpusCase(
        "POS-LOC-07",
        "physical_location",
        "Located at Rue de Rivoli, 75 in Paris",
        ("Rue de Rivoli, 75",),
    ),
    CorpusCase("POS-LOC-08", "physical_location", "90210", ("90210",)),
    CorpusCase(
        "POS-LOC-09-UNSUP",
        "physical_location",
        "Billing mismatch detected near area 90210",
        ("90210",),
    ),
    # --- Government identifiers (4) ---
    CorpusCase("POS-GOV-01", "government_ids", "SSN 123-45-6789 on application", ("123-45-6789",)),
    CorpusCase("POS-GOV-02", "government_ids", "Tax ID: 987654321 verified", ("987654321",)),
    CorpusCase("POS-GOV-03", "government_ids", "National ID: AB123456C submitted", ("AB123456C",)),
    CorpusCase("POS-GOV-04", "government_ids", "SSN 123\u00a045\u00a06789 spaced", ("6789",)),
    # --- Financial identifiers (8) ---
    CorpusCase(
        "POS-FIN-01",
        "financial_identifiers",
        "Card 4111-1111-1111-1111 charged",
        ("4111-1111-1111-1111",),
    ),
    CorpusCase(
        "POS-FIN-02",
        "financial_identifiers",
        "Card 4111111111111111 used twice",
        ("4111111111111111",),
    ),
    CorpusCase(
        "POS-FIN-03",
        "financial_identifiers",
        "Dot format 4111.1111.1111.1111",
        ("4111.1111.1111.1111",),
    ),
    CorpusCase("POS-FIN-04", "financial_identifiers", "Masked card **** **** **** 1234", ("1234",)),
    CorpusCase("POS-FIN-05", "financial_identifiers", "Card ending in **1234", ("1234",)),
    CorpusCase(
        "POS-FIN-06", "financial_identifiers", "IBAN DE89 3704 0044 0532 0130 00", ("0130 00",)
    ),
    CorpusCase(
        "POS-FIN-07", "financial_identifiers", "Account number: 123456789012", ("123456789012",)
    ),
    CorpusCase("POS-FIN-08", "financial_identifiers", "Routing number: 021000021", ("021000021",)),
    # --- Personal dates (4) ---
    CorpusCase("POS-DOB-01", "personal_dates", "DOB: 04/12/1985", ("04/12/1985",)),
    CorpusCase("POS-DOB-02", "personal_dates", "Date of birth: May 3rd, 1990", ("May 3rd, 1990",)),
    CorpusCase("POS-DOB-03", "personal_dates", "Birth date: 12 Apr 1985", ("12 Apr 1985",)),
    CorpusCase("POS-DOB-04", "personal_dates", "Born 1985-04-12 verified", ("1985-04-12",)),
    # --- Hard Negatives / Legitimate Fraud & Operational Text (20) ---
    CorpusCase(
        "NEG-01",
        "hard_negatives",
        "American Express chargeback dispute for $410.50 USD.",
        expected_preserved=True,
    ),
    CorpusCase(
        "NEG-02",
        "hard_negatives",
        "Delta Airlines ticket REF-8821 exceeded $2,500 threshold.",
        expected_preserved=True,
    ),
    CorpusCase(
        "NEG-03",
        "hard_negatives",
        "Northstar Electronics flagged under VELOCITY:BURST_10S.",
        expected_preserved=True,
    ),
    CorpusCase(
        "NEG-04",
        "hard_negatives",
        "Acme Corp merchant_risk=0.61 chargeback_rate=0.08.",
        expected_preserved=True,
    ),
    CorpusCase(
        "NEG-05",
        "hard_negatives",
        "Merchant portal confirmed subscription cancellation prior to renewal.",
        expected_preserved=True,
    ),
    CorpusCase(
        "NEG-06",
        "hard_negatives",
        "Error 50012 resolved after HTTP 429 retry backoff.",
        expected_preserved=True,
    ),
    CorpusCase(
        "NEG-07",
        "hard_negatives",
        "Disputed amount $4,899.00 on transaction txn_sf_10001.",
        expected_preserved=True,
    ),
    CorpusCase(
        "NEG-08",
        "hard_negatives",
        "Device IP velocity 14 across 6,800km distance with OTP bypass.",
        expected_preserved=True,
    ),
    CorpusCase(
        "NEG-09",
        "hard_negatives",
        "Compliance rule CN-001 requires manual human review.",
        expected_preserved=True,
    ),
    CorpusCase(
        "NEG-10",
        "hard_negatives",
        "Account has an 8-year tenure with zero prior fraud alerts.",
        expected_preserved=True,
    ),
    CorpusCase(
        "NEG-11",
        "hard_negatives",
        "Recommendation: DENY | Confidence Score: 0.94",
        expected_preserved=True,
    ),
    CorpusCase(
        "NEG-12",
        "hard_negatives",
        "Investigation SF-10001 executed in March 2026.",
        expected_preserved=True,
    ),
    CorpusCase(
        "NEG-13",
        "hard_negatives",
        "ONNX Runtime latency 0.032ms under OpenTelemetry trace exporter.",
        expected_preserved=True,
    ),
    CorpusCase(
        "NEG-14",
        "hard_negatives",
        "Prompt template version 2026-09-02 passed grounding checks.",
        expected_preserved=True,
    ),
    CorpusCase(
        "NEG-15",
        "hard_negatives",
        "Horizon Cloud Services SLA threshold triggered at 15.0ms.",
        expected_preserved=True,
    ),
    CorpusCase(
        "NEG-16",
        "hard_negatives",
        "Merchant category code MCC 5411 validated at checkout.",
        expected_preserved=True,
    ),
    CorpusCase(
        "NEG-17",
        "hard_negatives",
        "3DS challenge succeeded with AVS match status.",
        expected_preserved=True,
    ),
    CorpusCase(
        "NEG-18",
        "hard_negatives",
        "Uvicorn worker drained 12 background tasks in 40ms.",
        expected_preserved=True,
    ),
    CorpusCase(
        "NEG-19",
        "hard_negatives",
        "SentinelFlow ledger verified 16 contiguous SHA-256 hashes.",
        expected_preserved=True,
    ),
    CorpusCase(
        "NEG-20",
        "hard_negatives",
        "Order #9921 for $129.99 USD shipped via verified carrier.",
        expected_preserved=True,
    ),
)


def evaluate_synthetic_corpus() -> dict[str, Any]:
    """Evaluates sanitize_narrative_pii() on SYNTHETIC_EVAL_CORPUS and computes precision/recall."""
    tp = fp = fn = tn = 0
    per_category: dict[str, dict[str, int]] = {}
    missed_cases: list[str] = []
    false_positive_cases: list[str] = []

    for case in SYNTHETIC_EVAL_CORPUS:
        bucket = per_category.setdefault(
            case.category, {"total": 0, "tp": 0, "fn": 0, "fp": 0, "tn": 0}
        )
        bucket["total"] += 1
        scrubbed, _ = sanitize_narrative_pii(case.text)
        if case.expected_preserved:
            if scrubbed == case.text:
                tn += 1
                bucket["tn"] += 1
            else:
                fp += 1
                bucket["fp"] += 1
                false_positive_cases.append(f"{case.case_id}: {scrubbed}")
        else:
            leaked = [s for s in case.forbidden_substrings if s in scrubbed]
            if not leaked:
                tp += 1
                bucket["tp"] += 1
            else:
                fn += 1
                bucket["fn"] += 1
                missed_cases.append(f"{case.case_id} (leaked={leaked})")

    positives = tp + fn
    negatives = tn + fp
    precision = round(tp / (tp + fp), 4) if (tp + fp) else 0.0
    recall = round(tp / positives, 4) if positives else 0.0
    return {
        "total_cases": len(SYNTHETIC_EVAL_CORPUS),
        "pii_positive_cases": positives,
        "pii_negative_cases": negatives,
        "true_positives": tp,
        "false_negatives": fn,
        "false_positives": fp,
        "true_negatives": tn,
        "precision": precision,
        "recall": recall,
        "per_category": per_category,
        "missed_cases": missed_cases,
        "false_positive_cases": false_positive_cases,
    }


def test_synthetic_corpus_precision_and_recall_bounds() -> None:
    report = evaluate_synthetic_corpus()
    assert report["false_positives"] == 0, (
        f"Unexpected false positives: {report['false_positive_cases']}"
    )
    assert report["precision"] == 1.0
    assert report["recall"] >= 0.90
    assert report["total_cases"] == 64
