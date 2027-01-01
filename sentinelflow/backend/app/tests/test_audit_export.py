"""Unit tests for Continuous Learning Flywheel (DPO / SFT Dataset Exporter)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import httpx
import pytest
from app.api.deps import get_db_session
from app.db.models import AuditRecord, Base, DisputeRecord, InvestigationRecord
from app.main import app
from app.services.tuning_export import export_tuning_dataset, serialize_samples_to_jsonl
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool


@pytest.fixture
async def test_db_session_factory():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )

    @event.listens_for(engine.sync_engine, "connect")
    def set_sqlite_pragma(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    try:
        yield session_factory
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        await engine.dispose()


@pytest.fixture
async def test_session(test_db_session_factory) -> AsyncIterator[AsyncSession]:
    async with test_db_session_factory() as session:
        yield session


@pytest.fixture
async def test_client(test_db_session_factory) -> AsyncIterator[httpx.AsyncClient]:
    async def override_get_db_session() -> AsyncIterator[AsyncSession]:
        async with test_db_session_factory() as session:
            yield session

    app.dependency_overrides[get_db_session] = override_get_db_session
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            yield client
    finally:
        app.dependency_overrides.pop(get_db_session, None)


@pytest.mark.asyncio
async def test_tuning_dataset_export_service(test_session: AsyncSession) -> None:
    """Tests programmatic export of DPO pairs from audit records."""
    # Seed test dispute and investigation
    dsp = DisputeRecord(
        id=f"dsp_test_{uuid4().hex[:8]}",
        case_code=f"CASE-{uuid4().hex[:4]}",
        title="Unauthorized card charge",
        amount=199.99,
        currency="USD",
        customer_id="cust_8201",
        merchant_id="merch_4920",
        narrative="Customer noticed unverified subscription fee.",
        attributes={"tags": ["subscription", "chargeback"]},
    )
    test_session.add(dsp)
    await test_session.flush()

    inv = InvestigationRecord(
        id=f"inv_test_{uuid4().hex[:8]}",
        dispute_id=dsp.id,
        thread_id=f"th_{uuid4().hex[:8]}",
        status="completed",
        created_by="system",
    )
    test_session.add(inv)
    await test_session.flush()

    # Seed audit records: synthesis + canonical auditor correction
    rec_synthesis_id = str(uuid4())
    rec_synthesis = AuditRecord(
        id=rec_synthesis_id,
        investigation_id=inv.id,
        dispute_id=dsp.id,
        actor_id="system",
        actor_role="agent",
        event_name="investigation.synthesis",
        payload={"recommendation": "deny", "confidence": 0.88},
        sequence_no=1,
    )
    rec_correction = AuditRecord(
        id=str(uuid4()),
        investigation_id=inv.id,
        dispute_id=dsp.id,
        actor_id="auditor_jane",
        actor_role="auditor",
        event_name="investigation.audit_correction",
        payload={
            "supersedes_event_id": rec_synthesis_id,
            "reason_code": "CUSTOMER_CANCELLATION_VERIFIED",
            "note": "Customer proved timely subscription cancellation via portal receipt.",
        },
        sequence_no=2,
    )
    test_session.add_all([rec_synthesis, rec_correction])
    await test_session.commit()

    # 1. Test DPO export
    dpo_samples = await export_tuning_dataset(test_session, export_type="dpo", limit=10)
    target = next((s for s in dpo_samples if s.investigation_id == inv.id), None)
    assert target is not None
    assert target.export_type == "dpo"
    assert "Disputed Amount: $199.99 USD" in target.prompt
    assert "[REDACTED_CUSTOMER_ID]" in target.prompt
    assert "cust_8201" not in target.prompt
    assert target.chosen.startswith("Recommendation: AUDITOR_OVERRIDE")
    assert "Recommendation: DENY\n" not in target.chosen
    assert "CUSTOMER_CANCELLATION_VERIFIED" in target.chosen
    assert target.rejected is not None
    assert target.rejected.startswith("Recommendation: DENY\n")
    assert "Confidence Score: 0.88" in target.rejected
    assert target.metadata["has_human_correction"] is True
    assert target.metadata["preference_source"] == "auditor_correction"

    # 2. Test SFT export
    sft_samples = await export_tuning_dataset(test_session, export_type="sft", limit=10)
    sft_target = next((s for s in sft_samples if s.investigation_id == inv.id), None)
    assert sft_target is not None
    assert sft_target.export_type == "sft"
    assert sft_target.rejected is None

    # 3. Test JSONL serialization
    jsonl = serialize_samples_to_jsonl([target])
    assert jsonl.endswith("\n")
    parsed = json.loads(jsonl.strip())
    assert parsed["id"] == target.id
    assert parsed["prompt"] == target.prompt


@pytest.mark.asyncio
async def test_tuning_export_endpoint_rbac_and_formats(test_client: httpx.AsyncClient) -> None:
    """Verifies RBAC access controls and JSONL / JSON download formats on endpoint."""
    # 1. Unauthorized access (investigator role lacks export permissions)
    unauth_resp = await test_client.get(
        "/api/v1/audit/export/tuning",
        headers={"Authorization": "Bearer dev-investigator"},
    )
    assert unauth_resp.status_code == 403

    # 2. Auditor access (default JSONL format)
    auth_resp = await test_client.get(
        "/api/v1/audit/export/tuning?export_type=dpo&format=jsonl",
        headers={"Authorization": "Bearer dev-auditor"},
    )
    assert auth_resp.status_code == 200
    assert auth_resp.headers["content-type"].startswith("application/x-ndjson")
    assert (
        "attachment; filename=sentinelflow_dpo_dataset.jsonl"
        in auth_resp.headers["content-disposition"]
    )

    # 3. Auditor access (JSON format)
    json_resp = await test_client.get(
        "/api/v1/audit/export/tuning?export_type=sft&format=json",
        headers={"Authorization": "Bearer dev-auditor"},
    )
    assert json_resp.status_code == 200
    assert json_resp.headers["content-type"].startswith("application/json")
    data = json_resp.json()
    assert "total_samples" in data
    assert data["export_type"] == "sft"
    assert isinstance(data["samples"], list)


@pytest.mark.asyncio
async def test_tuning_export_matches_audit_correction_and_approval_recorded_and_redacts_pii(
    test_session: AsyncSession,
) -> None:
    """SF-024.4: Matches investigation.audit_correction + approval_recorded and scrubs raw PII."""
    dsp = DisputeRecord(
        id=f"dsp_pii_{uuid4().hex[:8]}",
        case_code=f"CASE-{uuid4().hex[:4]}",
        title="Charge on card 4532-1234-5678-9012",
        amount=410.50,
        currency="USD",
        customer_id="cust_pii_1",
        merchant_id="merch_pii_1",
        narrative=(
            "Customer email victim@example.com, SSN 123-45-6789, phone +1-415-555-0199, "
            "and card 4532-1234-5678-9012 reported unauthorized charge."
        ),
        attributes={"tags": ["card_present", "pii_check"]},
    )
    test_session.add(dsp)
    await test_session.flush()

    inv = InvestigationRecord(
        id=f"inv_pii_{uuid4().hex[:8]}",
        dispute_id=dsp.id,
        thread_id=f"th_{uuid4().hex[:8]}",
        status="completed",
        created_by="system",
    )
    test_session.add(inv)
    await test_session.flush()

    synth_id = str(uuid4())
    test_session.add_all(
        [
            AuditRecord(
                id=synth_id,
                investigation_id=inv.id,
                dispute_id=dsp.id,
                actor_id="system",
                actor_role="agent",
                event_name="investigation.synthesis",
                payload={"recommendation": "deny", "confidence": 0.91},
                sequence_no=1,
            ),
            AuditRecord(
                id=str(uuid4()),
                investigation_id=inv.id,
                dispute_id=dsp.id,
                actor_id="rev_1",
                actor_role="reviewer",
                event_name="investigation.approval_recorded",
                payload={"decision": "deny", "comment": "Confirmed fraudulent pattern."},
                sequence_no=2,
            ),
            AuditRecord(
                id=str(uuid4()),
                investigation_id=inv.id,
                dispute_id=dsp.id,
                actor_id="aud_1",
                actor_role="auditor",
                event_name="investigation.audit_correction",
                payload={
                    "supersedes_event_id": synth_id,
                    "reason_code": "ISSUER_EVIDENCE_VERIFIED",
                    "note": "Contacted cardholder at backup@example.com; override confirmed.",
                },
                sequence_no=3,
            ),
        ]
    )
    await test_session.commit()

    samples = await export_tuning_dataset(test_session, export_type="dpo", limit=20)
    target = next((s for s in samples if s.investigation_id == inv.id), None)
    assert target is not None
    assert target.metadata["has_human_correction"] is True
    assert target.metadata["has_reviewer_approval"] is True
    assert target.metadata["reviewer_decision"] == "deny"
    assert "ISSUER_EVIDENCE_VERIFIED" in target.chosen
    assert target.rejected is not None
    assert target.rejected.startswith("Recommendation: DENY\n")

    serialized = serialize_samples_to_jsonl([target])
    for raw_pii in (
        "4532-1234-5678-9012",
        "123-45-6789",
        "victim@example.com",
        "+1-415-555-0199",
        "backup@example.com",
        "cust_pii_1",
    ):
        assert raw_pii not in serialized
    assert "[REDACTED_EMAIL]" in target.prompt
    assert "[REDACTED_SSN]" in target.prompt
    assert "[REDACTED_CARDLIKE]" in target.prompt
    assert "[REDACTED_PHONE]" in target.prompt
    assert "[REDACTED_CUSTOMER_ID]" in target.prompt
    assert "[REDACTED_EMAIL]" in target.chosen


async def _seed_case(
    session: AsyncSession,
    *,
    status: str = "completed",
    title: str = "Unauthorized subscription charge",
    narrative: str = "Customer reported unrecognized charge.",
    customer_id: str = "cust_generic_01",
    merchant_id: str = "merch_generic_01",
    tags: list[str] | None = None,
    events: list[tuple[str, str, dict[str, Any]]] | None = None,
) -> tuple[DisputeRecord, InvestigationRecord, dict[int, AuditRecord]]:
    dsp = DisputeRecord(
        id=f"dsp_{uuid4().hex[:10]}",
        case_code=f"CASE-{uuid4().hex[:6]}",
        title=title,
        amount=410.50,
        currency="USD",
        customer_id=customer_id,
        merchant_id=merchant_id,
        narrative=narrative,
        attributes={"tags": tags if tags is not None else ["subscription", "chargeback"]},
    )
    session.add(dsp)
    await session.flush()

    inv = InvestigationRecord(
        id=f"inv_{uuid4().hex[:10]}",
        dispute_id=dsp.id,
        thread_id=f"th_{uuid4().hex[:10]}",
        status=status,
        created_by="system",
    )
    session.add(inv)
    await session.flush()

    created_events: dict[int, AuditRecord] = {}
    for seq, (actor_role, event_name, payload) in enumerate(events or [], start=1):
        rec = AuditRecord(
            id=str(uuid4()),
            investigation_id=inv.id,
            dispute_id=dsp.id,
            actor_id=f"{actor_role}_01",
            actor_role=actor_role,
            event_name=event_name,
            payload=payload,
            sequence_no=seq,
        )
        session.add(rec)
        created_events[seq] = rec

    await session.flush()
    return dsp, inv, created_events


@pytest.mark.asyncio
async def test_tuning_export_e2e_serialized_privacy_scrubs_all_pii_and_preserves_context(
    test_session: AsyncSession,
    test_client: httpx.AsyncClient,
) -> None:
    """End-to-end inspection of serialized HTTP JSONL/JSON exports for zero residual PII."""
    dsp, inv, recs = await _seed_case(
        test_session,
        title="Unauthorized American Express charge for John Smith (account #9876543210)",
        narrative=(
            "Cardholder Maria Rodriguez reported unauthorized charge on ****-****-****-9012 "
            "and 4532.1234.5678.9012 (card ending in 4242, routing 021000021). "
            "Billing address: 742 Evergreen Terrace, Springfield, IL 62704; "
            "mailing P.O. Box 90210. DOB: 04/15/1985, SSN 123-45-6789, "
            "IBAN DE89 3704 0044 0532 0130 00, Phone: 4155550199, "
            "email maria.rodriguez@example.com. Account has an 8-year tenure."
        ),
        customer_id="cust_maria_rodriguez_01",
        merchant_id="merch_acme_subscriptions",
        tags=["subscription", "chargeback", "John Smith"],
        events=[
            (
                "agent",
                "investigation.synthesis",
                {
                    "recommendation": "approve",
                    "confidence": 0.92,
                    "output_redacted": (
                        "Spoke with Alice Johnson and David O'Connor at "
                        "maria.rodriguez@example.com regarding account #9876543210."
                    ),
                },
            ),
            (
                "reviewer",
                "investigation.approval_recorded",
                {
                    "decision": "deny",
                    "comment": "Contacted Rodriguez on +1-415-555-0199 at 742 Evergreen Terrace, Springfield, IL 62704.",
                    "guidance": "Verify routing 021000021 and card ending in 4242 for David O'Connor.",
                },
            ),
        ],
    )
    corr_rec = AuditRecord(
        id=str(uuid4()),
        investigation_id=inv.id,
        dispute_id=dsp.id,
        actor_id="aud_privacy",
        actor_role="auditor",
        event_name="investigation.audit_correction",
        payload={
            "supersedes_event_id": recs[1].id,
            "reason_code": "ISSUER_EVIDENCE_VERIFIED",
            "corrected_recommendation": "deny",
            "note": (
                "Contacted Maria Rodriguez (backup@example.com, Phone: 4155550199) "
                "at P.O. Box 90210; override confirmed."
            ),
        },
        sequence_no=3,
    )
    test_session.add(corr_rec)
    await test_session.commit()

    jsonl_resp = await test_client.get(
        "/api/v1/audit/export/tuning?export_type=dpo&format=jsonl&limit=50",
        headers={"Authorization": "Bearer dev-auditor"},
    )
    assert jsonl_resp.status_code == 200
    parsed_lines = [json.loads(line) for line in jsonl_resp.text.splitlines() if line.strip()]
    exported = next((row for row in parsed_lines if row["investigation_id"] == inv.id), None)
    assert exported is not None

    json_resp = await test_client.get(
        "/api/v1/audit/export/tuning?export_type=dpo&format=json&limit=50",
        headers={"Authorization": "Bearer dev-auditor"},
    )
    assert json_resp.status_code == 200
    json_payload = json_resp.json()
    exported_json = next(
        (row for row in json_payload["samples"] if row["investigation_id"] == inv.id),
        None,
    )
    assert exported_json is not None

    serialized_single = json.dumps(exported, ensure_ascii=False)
    serialized_json_single = json.dumps(exported_json, ensure_ascii=False)
    sensitive_values = (
        "Maria Rodriguez",
        "Rodriguez",
        "John Smith",
        "Alice Johnson",
        "David O'Connor",
        "maria.rodriguez@example.com",
        "backup@example.com",
        "+1-415-555-0199",
        "4155550199",
        "4532.1234.5678.9012",
        "****-****-****-9012",
        "4242",
        "9876543210",
        "021000021",
        "742 Evergreen Terrace",
        "Springfield, IL 62704",
        "P.O. Box 90210",
        "04/15/1985",
        "123-45-6789",
        "DE89 3704 0044 0532 0130 00",
        "cust_maria_rodriguez_01",
    )
    for corpus in (serialized_single, serialized_json_single):
        for secret in sensitive_values:
            assert secret not in corpus

    for placeholder in (
        "[REDACTED_CUSTOMER_ID]",
        "[REDACTED_NAME]",
        "[REDACTED_EMAIL]",
        "[REDACTED_PHONE]",
        "[REDACTED_CARDLIKE]",
        "[REDACTED_ACCOUNT]",
        "[REDACTED_ADDRESS]",
        "[REDACTED_DOB]",
        "[REDACTED_SSN]",
        "[REDACTED_IBAN]",
    ):
        assert placeholder in serialized_single

    # Useful non-sensitive domain context must remain intact
    for retained in (
        "$410.50 USD",
        "unauthorized",
        "subscription",
        "chargeback",
        "American Express",
        "ISSUER_EVIDENCE_VERIFIED",
        "Account has an 8-year tenure",
    ):
        assert retained in serialized_single


@pytest.mark.asyncio
async def test_tuning_export_preference_pair_semantics_and_ordering(
    test_session: AsyncSession,
) -> None:
    """Verifies chosen/rejected ordering across corrections, reviewer overrides, revisions, and SFT."""
    # 1. Auditor correction overriding an "approve" synthesis (never hardcoded "DENIED")
    dsp_a, inv_a, recs_a = await _seed_case(
        test_session,
        events=[
            ("agent", "investigation.synthesis", {"recommendation": "approve", "confidence": 0.87}),
        ],
    )
    test_session.add(
        AuditRecord(
            id=str(uuid4()),
            investigation_id=inv_a.id,
            dispute_id=dsp_a.id,
            actor_id="aud_1",
            actor_role="auditor",
            event_name="investigation.audit_correction",
            payload={
                "supersedes_event_id": recs_a[1].id,
                "reason_code": "FRIENDLY_FRAUD_PROOF",
                "note": "Merchant supplied signed delivery proof.",
            },
            sequence_no=2,
        )
    )

    # 2. Reviewer override: synthesis "approve" -> reviewer "deny"
    _, inv_rev_deny, _ = await _seed_case(
        test_session,
        events=[
            ("agent", "investigation.synthesis", {"recommendation": "approve", "confidence": 0.78}),
            (
                "reviewer",
                "investigation.approval_recorded",
                {
                    "decision": "deny",
                    "comment": "High-risk velocity anomaly confirmed by reviewer.",
                    "guidance": "Enforce chargeback velocity threshold.",
                },
            ),
        ],
    )

    # 3. Reverse direction reviewer override: synthesis "deny" -> reviewer "approve"
    _, inv_rev_approve, _ = await _seed_case(
        test_session,
        events=[
            ("agent", "investigation.synthesis", {"recommendation": "deny", "confidence": 0.74}),
            (
                "reviewer",
                "investigation.approval_recorded",
                {
                    "decision": "approve",
                    "comment": "Verified cardholder dispute receipts.",
                },
            ),
        ],
    )

    # 4. Multi-iteration request_revision: pre_synth -> request_revision -> post_synth
    _, inv_revision, _ = await _seed_case(
        test_session,
        events=[
            ("agent", "investigation.synthesis", {"recommendation": "approve", "confidence": 0.61}),
            (
                "reviewer",
                "investigation.approval_recorded",
                {
                    "decision": "request_revision",
                    "comment": "Incomplete merchant log analysis.",
                    "guidance": "Cross-check carrier SIM swap telemetry.",
                },
            ),
            ("agent", "investigation.synthesis", {"recommendation": "deny", "confidence": 0.93}),
        ],
    )

    # 5. Confirmed single synthesis (reviewer agrees) -> SFT only, excluded from DPO
    _, inv_confirmed, _ = await _seed_case(
        test_session,
        events=[
            ("agent", "investigation.synthesis", {"recommendation": "deny", "confidence": 0.95}),
            (
                "reviewer",
                "investigation.approval_recorded",
                {"decision": "deny", "comment": "Synthesis confirmed without changes."},
            ),
        ],
    )

    # 6. Single post-revision synthesis (no prior synthesis, e.g. seeded flow) -> SFT only
    _, inv_guided, _ = await _seed_case(
        test_session,
        events=[
            (
                "reviewer",
                "investigation.approval_recorded",
                {
                    "decision": "request_revision",
                    "comment": "Check merchant history.",
                    "guidance": "Inspect merchant chargeback rate.",
                },
            ),
            ("agent", "investigation.synthesis", {"recommendation": "deny", "confidence": 0.94}),
        ],
    )

    await test_session.commit()

    dpo_samples = await export_tuning_dataset(test_session, export_type="dpo", limit=50)
    dpo_by_inv = {s.investigation_id: s for s in dpo_samples}

    # Case 1
    s_corr = dpo_by_inv[inv_a.id]
    assert s_corr.chosen.startswith("Recommendation: AUDITOR_OVERRIDE")
    assert s_corr.rejected is not None
    assert s_corr.rejected.startswith("Recommendation: APPROVE\n")
    assert "Confidence Score: 0.87" in s_corr.rejected
    assert s_corr.metadata["rejected_recommendation"] == "APPROVE"

    # Case 2 (approve -> deny)
    s_rev_deny = dpo_by_inv[inv_rev_deny.id]
    assert s_rev_deny.chosen.startswith("Recommendation: DENY\n")
    assert s_rev_deny.rejected is not None
    assert s_rev_deny.rejected.startswith("Recommendation: APPROVE\n")
    assert s_rev_deny.metadata["preference_source"] == "reviewer_override"

    # Case 3 (deny -> approve)
    s_rev_app = dpo_by_inv[inv_rev_approve.id]
    assert s_rev_app.chosen.startswith("Recommendation: APPROVE\n")
    assert s_rev_app.rejected is not None
    assert s_rev_app.rejected.startswith("Recommendation: DENY\n")

    # Case 4 (pre-revision vs post-revision)
    s_rev = dpo_by_inv[inv_revision.id]
    assert s_rev.chosen.startswith("Recommendation: DENY\n")
    assert "Confidence Score: 0.93" in s_rev.chosen
    assert s_rev.rejected is not None
    assert s_rev.rejected.startswith("Recommendation: APPROVE\n")
    assert "Confidence Score: 0.61" in s_rev.rejected
    assert s_rev.metadata["preference_source"] == "reviewer_revision"

    # Cases 5 & 6 MUST NOT appear in DPO (no real rejected alternative)
    assert inv_confirmed.id not in dpo_by_inv
    assert inv_guided.id not in dpo_by_inv

    sft_samples = await export_tuning_dataset(test_session, export_type="sft", limit=50)
    sft_by_inv = {s.investigation_id: s for s in sft_samples}
    assert inv_confirmed.id in sft_by_inv
    assert sft_by_inv[inv_confirmed.id].rejected is None
    assert (
        sft_by_inv[inv_confirmed.id].metadata["preference_source"] == "reviewer_confirmed_synthesis"
    )
    assert inv_guided.id in sft_by_inv
    assert sft_by_inv[inv_guided.id].rejected is None
    assert sft_by_inv[inv_guided.id].metadata["preference_source"] == "reviewer_guided_synthesis"


@pytest.mark.asyncio
async def test_tuning_export_rejects_incomplete_ambiguous_or_corrupted_records(
    test_session: AsyncSession,
) -> None:
    """Rejects incomplete runs, non-canonical events, bad targets, and cross-dispute mismatches."""
    # Invalid export_type fails explicitly
    with pytest.raises(ValueError, match="export_type must be 'dpo' or 'sft'"):
        await export_tuning_dataset(test_session, export_type="invalid")

    # 1. Incomplete status (awaiting_approval)
    _, inv_awaiting, _ = await _seed_case(
        test_session,
        status="awaiting_approval",
        events=[
            ("agent", "investigation.synthesis", {"recommendation": "approve", "confidence": 0.90}),
            (
                "reviewer",
                "investigation.approval_recorded",
                {"decision": "deny", "comment": "Override"},
            ),
        ],
    )

    # 2. Completed with synthesis only (no human feedback)
    _, inv_no_human, _ = await _seed_case(
        test_session,
        events=[
            ("agent", "investigation.synthesis", {"recommendation": "approve", "confidence": 0.90}),
        ],
    )

    # 3. Only system approval_required pause, no human decision
    _, inv_only_pause, _ = await _seed_case(
        test_session,
        events=[
            ("agent", "investigation.synthesis", {"recommendation": "approve", "confidence": 0.90}),
            ("agent", "investigation.approval_required", {"decision": "deny"}),
        ],
    )

    # 4. Missing valid investigation.synthesis
    dsp_no_synth, inv_no_synth, recs_no_synth = await _seed_case(
        test_session,
        events=[
            ("agent", "investigation.tool_executed", {"tool": "tx_lookup"}),
            (
                "reviewer",
                "investigation.approval_recorded",
                {"decision": "deny", "comment": "Deny"},
            ),
        ],
    )
    test_session.add(
        AuditRecord(
            id=str(uuid4()),
            investigation_id=inv_no_synth.id,
            dispute_id=dsp_no_synth.id,
            actor_id="aud_1",
            actor_role="auditor",
            event_name="investigation.audit_correction",
            payload={
                "supersedes_event_id": recs_no_synth[1].id,
                "reason_code": "BAD_TOOL",
                "note": "No synthesis present.",
            },
            sequence_no=3,
        )
    )

    # 5. Audit correction targeting a non-verdict event (investigation.tool_executed)
    dsp_bad_target, inv_bad_target, recs_bad_target = await _seed_case(
        test_session,
        events=[
            ("agent", "investigation.tool_executed", {"tool": "tx_lookup"}),
            ("agent", "investigation.synthesis", {"recommendation": "deny", "confidence": 0.85}),
        ],
    )
    test_session.add(
        AuditRecord(
            id=str(uuid4()),
            investigation_id=inv_bad_target.id,
            dispute_id=dsp_bad_target.id,
            actor_id="aud_1",
            actor_role="auditor",
            event_name="investigation.audit_correction",
            payload={
                "supersedes_event_id": recs_bad_target[1].id,
                "reason_code": "TOOL_TYPO",
                "note": "Fixed tool output formatting only.",
            },
            sequence_no=3,
        )
    )

    # 6. Foreign supersedes_event_id pointing to another investigation's event
    _, inv_foreign_corr, _ = await _seed_case(
        test_session,
        events=[
            ("agent", "investigation.synthesis", {"recommendation": "approve", "confidence": 0.89}),
        ],
    )
    test_session.add(
        AuditRecord(
            id=str(uuid4()),
            investigation_id=inv_foreign_corr.id,
            dispute_id=inv_foreign_corr.dispute_id,
            actor_id="aud_1",
            actor_role="auditor",
            event_name="investigation.audit_correction",
            payload={
                "supersedes_event_id": recs_bad_target[2].id,
                "reason_code": "CROSS_INV",
                "note": "Foreign ID should be rejected.",
            },
            sequence_no=2,
        )
    )

    # 7. Non-canonical legacy event names must be ignored
    _, inv_legacy_names, _ = await _seed_case(
        test_session,
        events=[
            ("agent", "investigation.synthesis", {"recommendation": "approve", "confidence": 0.89}),
            (
                "reviewer",
                "investigation.approval_decision",
                {"decision": "deny", "comment": "Legacy"},
            ),
            (
                "auditor",
                "investigation.correction_recorded",
                {"reason_code": "LEGACY", "note": "Legacy event name."},
            ),
        ],
    )

    # 8. Cross-dispute audit corruption (audit record references a different dispute_id)
    _, inv_mismatch, _ = await _seed_case(
        test_session,
        events=[
            ("agent", "investigation.synthesis", {"recommendation": "approve", "confidence": 0.90}),
        ],
    )
    test_session.add(
        AuditRecord(
            id=str(uuid4()),
            investigation_id=inv_mismatch.id,
            dispute_id=dsp_bad_target.id,
            actor_id="reviewer_1",
            actor_role="reviewer",
            event_name="investigation.approval_recorded",
            payload={"decision": "deny", "comment": "Wrong dispute context"},
            sequence_no=2,
        )
    )

    await test_session.commit()

    excluded_ids = {
        inv_awaiting.id,
        inv_no_human.id,
        inv_only_pause.id,
        inv_no_synth.id,
        inv_bad_target.id,
        inv_foreign_corr.id,
        inv_legacy_names.id,
        inv_mismatch.id,
    }
    for mode in ("dpo", "sft"):
        exported_ids = {
            s.investigation_id
            for s in await export_tuning_dataset(test_session, export_type=mode, limit=100)
        }
        assert exported_ids.isdisjoint(excluded_ids)
