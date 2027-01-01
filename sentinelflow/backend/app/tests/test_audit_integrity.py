from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import pytest
from app.db.models import (
    AuditArtifactRecord,
    AuditRecord,
    Base,
    DisputeRecord,
    InvestigationRecord,
)
from app.errors import NotFoundError
from app.security import Principal, Role
from app.services.audit import (
    compute_row_hash,
    create_audit_correction,
    record_audit_event,
    verify_audit_integrity,
)
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool


@dataclass
class FakeSession:
    item: object | None

    async def get(self, _model: object, _item_id: object) -> object | None:
        return self.item


def _audit_row(
    *,
    row_id: str,
    investigation_id: str,
    sequence_no: int,
    prev_hash: str | None,
    actor_id: str,
    actor_role: str,
    event_name: str,
    payload: dict[str, object],
) -> SimpleNamespace:
    row_hash = compute_row_hash(
        investigation_id=investigation_id,
        dispute_id="disp_1",
        sequence_no=sequence_no,
        prev_hash=prev_hash,
        actor_id=actor_id,
        actor_role=actor_role,
        event_name=event_name,
        payload=payload,
    )
    return SimpleNamespace(
        id=row_id,
        investigation_id=investigation_id,
        dispute_id="disp_1",
        sequence_no=sequence_no,
        prev_hash=prev_hash,
        row_hash=row_hash,
        actor_id=actor_id,
        actor_role=actor_role,
        event_name=event_name,
        payload=payload,
    )


async def test_verify_audit_integrity_accepts_valid_chain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row1 = _audit_row(
        row_id="evt_1",
        investigation_id="inv_1",
        sequence_no=1,
        prev_hash=None,
        actor_id="u1",
        actor_role="investigator",
        event_name="investigation.started",
        payload={"status": "pending"},
    )
    row2 = _audit_row(
        row_id="evt_2",
        investigation_id="inv_1",
        sequence_no=2,
        prev_hash=row1.row_hash,
        actor_id="u1",
        actor_role="investigator",
        event_name="investigation.llm_iteration",
        payload={"iteration": 1},
    )

    async def fake_list(_session: AsyncSession, _investigation_id: str) -> list[SimpleNamespace]:
        return [row1, row2]

    monkeypatch.setattr("app.services.audit.list_audit_records", fake_list)

    result = await verify_audit_integrity(cast(AsyncSession, object()), "inv_1")

    assert result.valid is True
    assert result.checked_records == 2
    assert result.issue_code is None


async def test_verify_audit_integrity_detects_sequence_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row1 = _audit_row(
        row_id="evt_1",
        investigation_id="inv_1",
        sequence_no=1,
        prev_hash=None,
        actor_id="u1",
        actor_role="investigator",
        event_name="investigation.started",
        payload={"status": "pending"},
    )
    row3 = _audit_row(
        row_id="evt_3",
        investigation_id="inv_1",
        sequence_no=3,
        prev_hash=row1.row_hash,
        actor_id="u1",
        actor_role="investigator",
        event_name="investigation.finalized",
        payload={"status": "completed"},
    )

    async def fake_list(_session: AsyncSession, _investigation_id: str) -> list[SimpleNamespace]:
        return [row1, row3]

    monkeypatch.setattr("app.services.audit.list_audit_records", fake_list)

    result = await verify_audit_integrity(cast(AsyncSession, object()), "inv_1")

    assert result.valid is False
    assert result.issue_code == "SEQUENCE_GAP"
    assert result.broken_sequence == 2


async def test_verify_audit_integrity_detects_hash_tamper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row1 = _audit_row(
        row_id="evt_1",
        investigation_id="inv_1",
        sequence_no=1,
        prev_hash=None,
        actor_id="u1",
        actor_role="investigator",
        event_name="investigation.started",
        payload={"status": "pending"},
    )
    row2 = _audit_row(
        row_id="evt_2",
        investigation_id="inv_1",
        sequence_no=2,
        prev_hash=row1.row_hash,
        actor_id="u1",
        actor_role="investigator",
        event_name="investigation.llm_iteration",
        payload={"iteration": 1},
    )
    row2.payload = {"iteration": 999}

    async def fake_list(_session: AsyncSession, _investigation_id: str) -> list[SimpleNamespace]:
        return [row1, row2]

    monkeypatch.setattr("app.services.audit.list_audit_records", fake_list)

    result = await verify_audit_integrity(cast(AsyncSession, object()), "inv_1")

    assert result.valid is False
    assert result.issue_code == "ROW_HASH_MISMATCH"
    assert result.broken_sequence == 2


async def test_create_audit_correction_appends_correction_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    superseded = SimpleNamespace(
        id="evt_1",
        investigation_id="inv_1",
        dispute_id="disp_1",
        event_name="investigation.llm_iteration",
    )
    session = FakeSession(item=superseded)
    actor = Principal(user_id="auditor_1", roles={Role.AUDITOR})

    async def fake_record_audit_event(
        session: AsyncSession,
        **kwargs: Any,
    ) -> SimpleNamespace:
        _ = session
        return SimpleNamespace(
            id="evt_2",
            event_name=kwargs["event_name"],
            payload=kwargs["payload"],
            created_at="2026-09-02T00:00:00Z",
        )

    monkeypatch.setattr("app.services.audit.record_audit_event", fake_record_audit_event)

    result = await create_audit_correction(
        cast(AsyncSession, session),
        actor=actor,
        investigation_id="inv_1",
        supersedes_event_id="evt_1",
        reason_code="operator_note",
        note="Evidence source typo corrected.",
    )

    assert result.id == "evt_2"
    assert result.event_name == "investigation.audit_correction"
    assert result.payload["supersedes_event_id"] == "evt_1"


async def test_create_audit_correction_requires_existing_event() -> None:
    session = FakeSession(item=None)
    actor = Principal(user_id="auditor_1", roles={Role.AUDITOR})

    try:
        await create_audit_correction(
            cast(AsyncSession, session),
            actor=actor,
            investigation_id="inv_1",
            supersedes_event_id="missing",
            reason_code="operator_note",
            note="Missing record.",
        )
    except NotFoundError as exc:
        assert exc.code == "AUDIT_EVENT_NOT_FOUND"
    else:
        raise AssertionError("Expected NotFoundError for missing superseded event")


async def test_concurrent_audit_events_maintain_contiguous_chain() -> None:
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

    investigation_id = str(uuid4())
    dispute_id = str(uuid4())

    async with session_factory() as session:
        dispute = DisputeRecord(
            id=dispute_id,
            case_code="DISP-CONC-001",
            title="Concurrent Audit Test",
            narrative="Testing parallel audit appends",
            customer_id="cust_conc",
            merchant_id="merch_conc",
            amount=99.99,
            currency="USD",
            status="open",
            attributes={},
        )
        session.add(dispute)
        inv = InvestigationRecord(
            id=investigation_id,
            dispute_id=dispute_id,
            thread_id="thread_conc",
            status="running",
            created_by="tester",
        )
        session.add(inv)
        await session.commit()

    actor = Principal(user_id="agent-concurrent", roles={Role.INVESTIGATOR})
    num_events = 10

    async def _append_event(index: int) -> None:
        await asyncio.sleep(0.001 * (index % 3))
        async with session_factory() as session:
            await record_audit_event(
                session,
                actor=actor,
                event_name=f"investigation.parallel_step_{index}",
                payload={"step_index": index, "value": f"data_{index}"},
                dispute_id=dispute_id,
                investigation_id=investigation_id,
            )

    tasks = [_append_event(i) for i in range(num_events)]
    await asyncio.gather(*tasks)

    async with session_factory() as session:
        records = (
            (
                await session.execute(
                    select(AuditRecord)
                    .where(AuditRecord.investigation_id == investigation_id)
                    .order_by(AuditRecord.sequence_no.asc())
                )
            )
            .scalars()
            .all()
        )

        assert len(records) == num_events
        sequences = [r.sequence_no for r in records]
        assert sequences == list(range(1, num_events + 1))

        result = await verify_audit_integrity(session, investigation_id)
        assert result.valid is True
        assert result.checked_records == num_events
        assert result.issue_code is None

    await test_engine.dispose()


async def test_create_audit_correction_redacts_pii_and_preserves_chain() -> None:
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
    investigation_id = str(uuid4())
    dispute_id = str(uuid4())

    async with session_factory() as session:
        session.add(
            DisputeRecord(
                id=dispute_id,
                case_code="DISP-PII-001",
                title="Correction PII Scrub Test",
                narrative="Testing write-time audit correction redaction",
                customer_id="cust_pii_corr",
                merchant_id="merch_pii_corr",
                amount=125.00,
                currency="USD",
                status="completed",
                attributes={},
            )
        )
        session.add(
            InvestigationRecord(
                id=investigation_id,
                dispute_id=dispute_id,
                thread_id="thread_pii_corr",
                status="completed",
                created_by="tester",
            )
        )
        await session.commit()

        synth = await record_audit_event(
            session,
            actor=Principal(user_id="agent-1", roles={Role.INVESTIGATOR}),
            event_name="investigation.synthesis",
            payload={"recommendation": "deny", "confidence": 0.90},
            dispute_id=dispute_id,
            investigation_id=investigation_id,
        )
        correction = await create_audit_correction(
            session,
            actor=Principal(user_id="auditor-1", roles={Role.AUDITOR}),
            investigation_id=investigation_id,
            supersedes_event_id=synth.id,
            reason_code="EMAIL_victim@example.com",
            note=(
                "Cardholder Maria Rodriguez contacted David O'Connor at backup@example.com "
                "(+1-415-555-0199 / Phone: 4155550199) regarding $410.50 USD American Express "
                "unauthorized subscription charge on 4532-1234-5678-9012, 4532.1234.5678.9012, "
                "****-****-****-9012, and card ending in 4242 (account #9876543210, "
                "routing 021000021). Address: 742 Evergreen Terrace, Springfield, IL 62704; "
                "P.O. Box 90210; DOB: 04/15/1985. Repeat mention: Rodriguez confirmed. "
                "Account has an 8-year tenure."
            ),
        )
        correction_id = correction.id

        clean_correction = await create_audit_correction(
            session,
            actor=Principal(user_id="auditor-1", roles={Role.AUDITOR}),
            investigation_id=investigation_id,
            supersedes_event_id=synth.id,
            reason_code="MERCHANT_RECEIPT_VERIFIED",
            note="Merchant portal confirmed $410.50 USD subscription cancellation prior to renewal.",
        )
        clean_id = clean_correction.id

    async with session_factory() as verify_session:
        persisted = (
            await verify_session.execute(select(AuditRecord).where(AuditRecord.id == correction_id))
        ).scalar_one()
        serialized_payload = json.dumps(persisted.payload, ensure_ascii=False)

        for secret in (
            "Maria Rodriguez",
            "Rodriguez",
            "David O'Connor",
            "victim@example.com",
            "backup@example.com",
            "+1-415-555-0199",
            "4155550199",
            "742 Evergreen Terrace",
            "Springfield, IL 62704",
            "P.O. Box 90210",
            "04/15/1985",
            "4532-1234-5678-9012",
            "4532.1234.5678.9012",
            "****-****-****-9012",
            "4242",
            "9876543210",
            "021000021",
        ):
            assert secret not in serialized_payload

        for placeholder in (
            "[REDACTED_NAME]",
            "[REDACTED_EMAIL]",
            "[REDACTED_PHONE]",
            "[REDACTED_ADDRESS]",
            "[REDACTED_DOB]",
            "[REDACTED_CARDLIKE]",
            "[REDACTED_ACCOUNT]",
        ):
            assert placeholder in serialized_payload

        for retained in (
            "$410.50 USD",
            "American Express",
            "unauthorized subscription charge",
            "Account has an 8-year tenure",
        ):
            assert retained in str(persisted.payload["note"])
        assert persisted.payload["redaction_applied"] is True

        persisted_clean = (
            await verify_session.execute(select(AuditRecord).where(AuditRecord.id == clean_id))
        ).scalar_one()
        assert persisted_clean.payload["reason_code"] == "MERCHANT_RECEIPT_VERIFIED"
        assert (
            persisted_clean.payload["note"]
            == "Merchant portal confirmed $410.50 USD subscription cancellation prior to renewal."
        )
        assert persisted_clean.payload["redaction_applied"] is False

        integrity = await verify_audit_integrity(verify_session, investigation_id)
        assert integrity.valid is True
        assert integrity.checked_records == 3
        assert integrity.issue_code is None

    await test_engine.dispose()


async def test_create_audit_correction_persisted_payload_scrubs_extended_pii_categories() -> None:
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
    investigation_id = str(uuid4())
    dispute_id = str(uuid4())

    cases: list[tuple[str, str, tuple[str, ...]]] = [
        ("Alice Johnson", "Alice Johnson", ("Alice", "Johnson")),
        ("Audit: Alice Johnson", "Audit note: Alice Johnson", ("Alice", "Johnson")),
        (
            "alice.johnson@example.test",
            "Contact alice.johnson@example.test",
            ("alice.johnson@example.test",),
        ),
        ("+1 202 555 0147", "Phone callback +1 202 555 0147", ("202 555 0147",)),
        (
            "123 Example Street, Springfield",
            "Shipped to 123 Example Street, Springfield 90210",
            ("123 Example Street", "Springfield", "90210"),
        ),
        (
            "ZIP: 90210",
            "Postal code: 90210 on billing profile; standalone follows",
            ("90210",),
        ),
        ("90210", "90210", ("90210",)),
        ("DOB: 04/12/1985", "Verified DOB: 04/12/1985 prior to decision", ("04/12/1985",)),
        (
            "4111-1111-1111-1111",
            "Charged card 4111111111111111 and 4111-1111-1111-1111",
            ("4111-1111-1111-1111", "4111111111111111"),
        ),
        ("**** **** **** 1234", "Masked card **** **** **** 1234 confirmed", ("1234",)),
        ("4111.1111.1111.1111", "Receipt showed 4111.1111.1111.1111", ("4111.1111.1111.1111",)),
        ("Account number: 123456789012", "Account number: 123456789012 checked", ("123456789012",)),
        ("Routing number: 021000021", "Routing number: 021000021 validated", ("021000021",)),
        (
            "Mixed PII escalation",
            (
                "Alice Johnson; alice.johnson@example.test; +1 202 555 0147; "
                "123 Example Street, Springfield, CA 90210; DOB: 04/12/1985; "
                "**** **** **** 1234; 4111.1111.1111.1111; "
                "Account number: 123456789012; Routing number: 021000021."
            ),
            (
                "Alice",
                "Johnson",
                "alice.johnson@example.test",
                "202 555 0147",
                "123 Example Street",
                "Springfield",
                "90210",
                "04/12/1985",
                "1234",
                "4111.1111.1111.1111",
                "123456789012",
                "021000021",
            ),
        ),
    ]

    recorded_ids: list[tuple[str, tuple[str, ...]]] = []

    async with session_factory() as session:
        session.add(
            DisputeRecord(
                id=dispute_id,
                case_code="DISP-PII-002",
                title="Extended Correction Privacy Verification",
                narrative="Testing persisted AuditRecord payload for all synthetic PII categories",
                customer_id="cust_pii_ext",
                merchant_id="merch_pii_ext",
                amount=99.00,
                currency="USD",
                status="completed",
                attributes={},
            )
        )
        session.add(
            InvestigationRecord(
                id=investigation_id,
                dispute_id=dispute_id,
                thread_id="thread_pii_ext",
                status="completed",
                created_by="tester",
            )
        )
        await session.commit()

        synth = await record_audit_event(
            session,
            actor=Principal(user_id="agent-1", roles={Role.INVESTIGATOR}),
            event_name="investigation.synthesis",
            payload={"recommendation": "deny", "confidence": 0.90},
            dispute_id=dispute_id,
            investigation_id=investigation_id,
        )

        for reason_code, note, secrets in cases:
            created = await create_audit_correction(
                session,
                actor=Principal(user_id="auditor-1", roles={Role.AUDITOR}),
                investigation_id=investigation_id,
                supersedes_event_id=synth.id,
                reason_code=reason_code,
                note=note,
            )
            recorded_ids.append((created.id, secrets))

        clean = await create_audit_correction(
            session,
            actor=Principal(user_id="auditor-1", roles={Role.AUDITOR}),
            investigation_id=investigation_id,
            supersedes_event_id=synth.id,
            reason_code="MERCHANT_RECEIPT_VERIFIED",
            note="Merchant portal confirmed $410.50 USD subscription cancellation; error 50012 resolved.",
        )
        clean_id = clean.id

    async with session_factory() as verify_session:
        artifacts = (await verify_session.execute(select(AuditArtifactRecord))).scalars().all()
        assert artifacts == []

        for row_id, secrets in recorded_ids:
            persisted = (
                await verify_session.execute(select(AuditRecord).where(AuditRecord.id == row_id))
            ).scalar_one()
            serialized_payload = json.dumps(persisted.payload, ensure_ascii=False)
            for secret in secrets:
                assert secret not in serialized_payload, (
                    f"{secret!r} leaked in {serialized_payload}"
                )
            assert persisted.payload["redaction_applied"] is True
            assert persisted.row_hash == compute_row_hash(
                investigation_id=persisted.investigation_id,
                dispute_id=persisted.dispute_id,
                sequence_no=persisted.sequence_no,
                prev_hash=persisted.prev_hash,
                actor_id=persisted.actor_id,
                actor_role=persisted.actor_role,
                event_name=persisted.event_name,
                payload=persisted.payload,
            )

        persisted_clean = (
            await verify_session.execute(select(AuditRecord).where(AuditRecord.id == clean_id))
        ).scalar_one()
        assert persisted_clean.payload["reason_code"] == "MERCHANT_RECEIPT_VERIFIED"
        assert (
            persisted_clean.payload["note"]
            == "Merchant portal confirmed $410.50 USD subscription cancellation; error 50012 resolved."
        )
        assert persisted_clean.payload["redaction_applied"] is False

        integrity = await verify_audit_integrity(verify_session, investigation_id)
        assert integrity.valid is True
        assert integrity.checked_records == 1 + len(cases) + 1
        assert integrity.issue_code is None

    await test_engine.dispose()
