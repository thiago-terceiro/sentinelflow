from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import jwt
import pytest
from app.api.deps import get_db_session
from app.api.telecom import TelecomClassifyRequest
from app.db.models import AuditRecord, Base, DisputeRecord, InvestigationRecord
from app.main import app
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool


def _repo_sentinelflow_dir() -> Path:
    return Path(__file__).resolve().parents[3]


@pytest.mark.asyncio
async def test_llms_txt_and_full_txt_endpoints() -> None:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1. Test /llms.txt
        res = await client.get("/llms.txt")
        assert res.status_code == 200
        assert "text/markdown" in res.headers.get("content-type", "")
        assert "# SentinelFlow & SentinelPulse" in res.text
        assert "/llms-full.txt" in res.text
        assert "/api/v1/investigations/{investigation_id}/resume" in res.text
        assert "/api/v1/approvals" not in res.text

        # 2. Test /llms-full.txt
        res_full = await client.get("/llms-full.txt")
        assert res_full.status_code == 200
        assert "text/markdown" in res_full.headers.get("content-type", "")
        assert "Full Technical Knowledge Base" in res_full.text
        assert "Dispute Investigation Lifecycle" in res_full.text
        assert "/api/v1/investigations/{investigation_id}/resume" in res_full.text
        assert "/api/v1/disputes/{id}/investigations/{inv_id}/review" not in res_full.text


def test_discovery_mirrors_and_rest_contracts_match_openapi() -> None:
    sf_root = _repo_sentinelflow_dir()
    fe_public = sf_root / "frontend" / "public"
    be_static = sf_root / "backend" / "app" / "static"

    for name in ("llms.txt", "llms-full.txt"):
        assert (fe_public / name).read_bytes() == (be_static / name).read_bytes(), (
            f"Discovery mirror mismatch for {name}"
        )

    llms_text = (fe_public / "llms.txt").read_text(encoding="utf-8")
    llms_full_text = (fe_public / "llms-full.txt").read_text(encoding="utf-8")

    openapi_paths = set(app.openapi()["paths"].keys())
    extra_served_paths = {p for p in (app.docs_url, app.openapi_url) if p}
    all_served_paths = openapi_paths | extra_served_paths

    # Every route path linked in llms.txt markdown links or backtick HTTP methods in llms-full.txt must exist
    md_links = re.findall(r"\]\((/[^)]+)\)", llms_text)
    http_refs = re.findall(r"`(?:GET|POST|PUT|DELETE)\s+(/[^`\s]+)`", llms_full_text)
    for route_path in set(md_links + http_refs):
        normalized = re.sub(r"\{[^}]+\}", "{param}", route_path)
        served_normalized = {re.sub(r"\{[^}]+\}", "{param}", p) for p in all_served_paths}
        assert normalized in served_normalized, (
            f"Documented route missing from FastAPI: {route_path}"
        )

    # Verify documented POST /v1/classify request JSON validates cleanly against TelecomClassifyRequest
    req_match = re.search(r"- Request:\s*`(\{[^`]+\})`", llms_full_text)
    assert req_match is not None, "Missing POST /v1/classify request example in llms-full.txt"
    req_payload = json.loads(req_match.group(1))
    validated = TelecomClassifyRequest.model_validate(req_payload)
    assert validated.sender == req_payload["sender"]
    assert validated.message == req_payload["message"]


@pytest.mark.asyncio
async def test_mcp_manifest_parity_and_tool_execution(monkeypatch: pytest.MonkeyPatch) -> None:
    sf_root = _repo_sentinelflow_dir()
    fe_mcp_json = json.loads(
        (sf_root / "frontend" / "public" / ".well-known" / "mcp.json").read_text(encoding="utf-8")
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        res = await client.get("/.well-known/mcp.json")
        assert res.status_code == 200
        assert res.json() == fe_mcp_json

    submit_spec = fe_mcp_json["capabilities"]["tools"]["submit_review"]
    assert submit_spec["parameters"]["properties"]["decision"]["enum"] == [
        "approve",
        "deny",
        "request_revision",
    ]

    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    async with session_factory() as seed_sess:
        dsp_open = DisputeRecord(
            id="dsp_mcp_open",
            case_code="CASE-MCP-1",
            title="MCP Open Dispute",
            amount=250.0,
            currency="USD",
            status="open",
            customer_id="cust_mcp_1",
            merchant_id="merch_mcp_1",
            narrative="Open claim",
            attributes={},
        )
        dsp_rev = DisputeRecord(
            id="dsp_mcp_rev",
            case_code="CASE-MCP-2",
            title="MCP Under Review Dispute",
            amount=900.0,
            currency="USD",
            status="under_review",
            customer_id="cust_mcp_2",
            merchant_id="merch_mcp_2",
            narrative="Under review claim",
            attributes={},
        )
        inv_wait = InvestigationRecord(
            id="inv_mcp_wait",
            dispute_id="dsp_mcp_rev",
            thread_id="th_mcp_wait",
            status="awaiting_approval",
            risk_assessment={"score": 0.85, "level": "high", "threshold_triggered": True},
            timeline_events=[{"type": "approval_required", "data": {}}],
            created_by="system",
        )
        inv_done = InvestigationRecord(
            id="inv_mcp_done",
            dispute_id="dsp_mcp_open",
            thread_id="th_mcp_done",
            status="completed",
            created_by="system",
        )
        seed_sess.add_all([dsp_open, dsp_rev, inv_wait, inv_done])
        await seed_sess.commit()

    async def override_get_db_session():
        async with session_factory() as s:
            yield s

    scheduled_calls: list[tuple[str, dict[str, Any]]] = []

    async def fake_schedule_resume(inv_id: str, payload: dict[str, Any]) -> bool:
        scheduled_calls.append((inv_id, payload))
        return True

    monkeypatch.setattr("app.api.mcp.schedule_resume", fake_schedule_resume)
    app.dependency_overrides[get_db_session] = override_get_db_session
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            auth_headers = {"Authorization": "Bearer dev-reviewer"}
            # 1. list_disputes with status filter
            list_res = await client.post(
                "/api/v1/mcp/messages",
                headers=auth_headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {"name": "list_disputes", "arguments": {"status": "under_review"}},
                },
            )
            assert list_res.status_code == 200
            rows = json.loads(list_res.json()["result"]["content"][0]["text"])
            assert len(rows) == 1
            assert rows[0]["id"] == "dsp_mcp_rev"
            assert rows[0]["customer_id"] == "cust_mcp_2"

            # 2. submit_review rejects deprecated "reject"
            bad_dec_res = await client.post(
                "/api/v1/mcp/messages",
                headers=auth_headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "tools/call",
                    "params": {
                        "name": "submit_review",
                        "arguments": {
                            "dispute_id": "dsp_mcp_rev",
                            "investigation_id": "inv_mcp_wait",
                            "decision": "reject",
                        },
                    },
                },
            )
            assert "error" in bad_dec_res.json()

            # 3. submit_review rejects non-awaiting_approval investigation
            not_waiting_res = await client.post(
                "/api/v1/mcp/messages",
                headers=auth_headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 12,
                    "method": "tools/call",
                    "params": {
                        "name": "submit_review",
                        "arguments": {
                            "dispute_id": "dsp_mcp_open",
                            "investigation_id": "inv_mcp_done",
                            "decision": "deny",
                        },
                    },
                },
            )
            assert "error" in not_waiting_res.json()
            assert "awaiting approval" in not_waiting_res.json()["error"]["message"].lower()

            # 4. submit_review succeeds with "deny", updates status, writes investigation.approval_recorded
            ok_res = await client.post(
                "/api/v1/mcp/messages",
                headers=auth_headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 13,
                    "method": "tools/call",
                    "params": {
                        "name": "submit_review",
                        "arguments": {
                            "dispute_id": "dsp_mcp_rev",
                            "investigation_id": "inv_mcp_wait",
                            "decision": "deny",
                            "comment": "Deny confirmed smishing dispute",
                        },
                    },
                },
            )
            assert ok_res.status_code == 200
            ok_body = json.loads(ok_res.json()["result"]["content"][0]["text"])
            assert ok_body["decision"] == "deny"
            assert ok_body["scheduled"] is True
            assert scheduled_calls[0][1]["decision"] == "deny"

        async with session_factory() as verify_sess:
            updated_inv = await verify_sess.get(InvestigationRecord, "inv_mcp_wait")
            assert updated_inv is not None
            assert updated_inv.status == "running"
            audit_rows = (
                (
                    await verify_sess.execute(
                        select(AuditRecord).where(AuditRecord.investigation_id == "inv_mcp_wait")
                    )
                )
                .scalars()
                .all()
            )
            approval_audits = [
                r for r in audit_rows if r.event_name == "investigation.approval_recorded"
            ]
            assert len(approval_audits) == 1
            approval_audit = approval_audits[0]
            assert approval_audit.actor_id == "reviewer-001"
            assert approval_audit.actor_role == "reviewer"
            assert approval_audit.payload["user_id"] == "reviewer-001"
            assert approval_audit.payload["role"] == "reviewer"
    finally:
        app.dependency_overrides.pop(get_db_session, None)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        await engine.dispose()
        _ = uuid4  # silence unused if any


@pytest.mark.asyncio
async def test_decoupled_robots_txt() -> None:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        res = await client.get("/robots.txt")
        assert res.status_code == 200
        assert "text/plain" in res.headers.get("content-type", "")
        text = res.text
        # Training bots are blocked
        assert "User-agent: GPTBot\nDisallow: /" in text
        assert "User-agent: ClaudeBot\nDisallow: /" in text
        assert "User-agent: Google-Extended\nDisallow: /" in text
        # Search & citation bots are allowed
        assert "User-agent: OAI-SearchBot\nAllow: /" in text
        assert "User-agent: Claude-SearchBot\nAllow: /" in text
        assert "User-agent: PerplexityBot\nAllow: /" in text
        # Manifest pointers
        assert "LLM: /llms.txt" in text


@pytest.mark.asyncio
async def test_content_negotiation_markdown() -> None:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        # Root endpoint without markdown accept -> JSON
        res_json = await client.get("/")
        assert res_json.status_code == 200
        assert "application/json" in res_json.headers.get("content-type", "")

        # Root endpoint with Accept: text/markdown -> Markdown
        res_md = await client.get("/", headers={"Accept": "text/markdown"})
        assert res_md.status_code == 200
        assert "text/markdown" in res_md.headers.get("content-type", "")
        assert "Accept" in res_md.headers.get("vary", "")
        assert "# SentinelFlow & SentinelPulse" in res_md.text


@pytest.mark.asyncio
async def test_mcp_discovery_manifest() -> None:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        res = await client.get("/.well-known/mcp.json")
        assert res.status_code == 200
        data = res.json()
        assert data["name"] == "sentinelflow-mcp"
        assert data["protocolVersion"] == "2024-11-05"
        assert "tools" in data["capabilities"]
        assert "list_disputes" in data["capabilities"]["tools"]
        assert "classify_telecom" in data["capabilities"]["tools"]


@pytest.mark.asyncio
async def test_mcp_json_rpc_messages() -> None:
    transport = ASGITransport(app=app)
    auth_headers = {"Authorization": "Bearer dev-investigator"}
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1. Initialize
        res_init = await client.post(
            "/api/v1/mcp/messages",
            headers=auth_headers,
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
        assert res_init.status_code == 200
        init_data = res_init.json()
        assert init_data["result"]["protocolVersion"] == "2024-11-05"
        assert init_data["result"]["serverInfo"]["name"] == "sentinelflow-mcp"

        # 2. Tools list
        res_tools = await client.post(
            "/api/v1/mcp/messages",
            headers=auth_headers,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        assert res_tools.status_code == 200
        tools_data = res_tools.json()
        tool_names = [t["name"] for t in tools_data["result"]["tools"]]
        assert "list_disputes" in tool_names
        assert "classify_telecom" in tool_names
        assert "submit_review" in tool_names

        # 3. Ping
        res_ping = await client.post(
            "/api/v1/mcp/messages",
            headers=auth_headers,
            json={"jsonrpc": "2.0", "id": 3, "method": "ping", "params": {}},
        )
        assert res_ping.status_code == 200
        assert res_ping.json()["result"] == {}

        # 4. Tool call: classify_telecom
        res_call = await client.post(
            "/api/v1/mcp/messages",
            headers=auth_headers,
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "classify_telecom",
                    "arguments": {
                        "sender": "+12025550199",
                        "recipient": "+12025550100",
                        "message": "Your one-time security code is 849201",
                    },
                },
            },
        )
        assert res_call.status_code == 200
        call_data = res_call.json()
        assert "content" in call_data["result"]
        content_text = call_data["result"]["content"][0]["text"]
        assert "verdict" in content_text


@pytest.mark.asyncio
async def test_sitemap_xml_endpoint() -> None:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        res = await client.get("/sitemap.xml")
        assert res.status_code == 200
        assert "application/xml" in res.headers.get("content-type", "")
        text = res.text
        assert "<urlset" in text
        assert "https://sentinelflow.dev/disputes" in text
        assert "https://sentinelflow.dev/telecom" in text
        assert "https://sentinelflow.dev/audit" in text
        assert "https://sentinelflow.dev/llms.txt" in text
        assert "https://sentinelflow.dev/api/v1/geo/metadata" in text


@pytest.mark.asyncio
async def test_geo_metadata_endpoint() -> None:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        res = await client.get("/api/v1/geo/metadata")
        assert res.status_code == 200
        assert "application/json" in res.headers.get("content-type", "")
        data = res.json()
        assert data["system"] == "SentinelFlow & SentinelPulse"
        assert "definition_leads" in data
        sf_lead = data["definition_leads"]["sentinelflow"]
        assert "SentinelFlow is an enterprise autonomous" in sf_lead
        sp_lead = data["definition_leads"]["sentinelpulse"]
        assert "SentinelPulse is a high-throughput" in sp_lead

        # Entity anchors
        entity_types = [a["type"] for a in data["entity_anchors"]]
        assert "SoftwareApplication" in entity_types
        assert "Organization" in entity_types
        assert "FAQPage" in entity_types
        assert "HowTo" in entity_types
        assert "WebSite" in entity_types

        # Manifests
        assert data["manifests"]["llms_txt"] == "/llms.txt"
        assert data["manifests"]["sitemap_xml"] == "/sitemap.xml"


@pytest.mark.asyncio
async def test_llms_definition_leads_and_matrix_tables() -> None:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        # Check llms.txt has definition lead and comparison matrix table
        res_txt = await client.get("/llms.txt")
        assert res_txt.status_code == 200
        assert (
            "> SentinelFlow is an enterprise autonomous AI dispute investigation copilot"
            in res_txt.text
        )
        assert "| Capability / Dimension |" in res_txt.text
        assert "| **Primary Architecture** |" in res_txt.text

        # Check llms-full.txt has definition lead, comparison matrix and protocol matrix
        res_full = await client.get("/llms-full.txt")
        assert res_full.status_code == 200
        assert (
            "> SentinelFlow is an enterprise autonomous AI dispute investigation copilot"
            in res_full.text
        )
        assert "| Capability / Dimension |" in res_full.text
        assert "| Layer | Protocol / Format |" in res_full.text


def _build_prod_auth_settings(jwt_secret: str) -> SimpleNamespace:
    return SimpleNamespace(
        APP_ENV="production",
        AUTH_JWT_SECRET=jwt_secret,
        AUTH_ALGORITHM="HS256",
        AUTH_ALLOWED_ALGORITHMS=["RS256", "ES256", "PS256", "HS256"],
        AUTH_AUDIENCE="sentinelflow-api",
        AUTH_ISSUER="sentinelflow-dev",
        AUTH_OIDC_ISSUER=None,
        AUTH_OIDC_DISCOVERY_URL=None,
        AUTH_JWKS_URL=None,
        AUTH_RESOURCE_CLIENT_ID=None,
        AUTH_ROLE_MAP={},
        AUTH_ALLOW_DEV_TOKENS=False,
    )


@pytest.mark.asyncio
async def test_mcp_endpoints_reject_unauthenticated_and_invalid_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        # Discovery manifest remains public
        well_known_res = await client.get("/.well-known/mcp.json")
        assert well_known_res.status_code == 200

        # Unauthenticated SSE endpoints must fail closed with 401
        for sse_path in ("/api/v1/mcp/sse", "/mcp/sse"):
            sse_res = await client.get(sse_path)
            assert sse_res.status_code == 401
            assert sse_res.json()["error"]["code"] == "UNAUTHENTICATED"

        # Unauthenticated JSON-RPC protocol & tool methods must fail closed with 401
        unauth_payloads = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {"jsonrpc": "2.0", "id": 3, "method": "ping", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "list_disputes", "arguments": {}},
            },
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "get_investigation", "arguments": {"dispute_id": "dsp_1"}},
            },
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "submit_review",
                    "arguments": {
                        "dispute_id": "dsp_1",
                        "investigation_id": "inv_1",
                        "decision": "approve",
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {
                    "name": "classify_telecom",
                    "arguments": {"sender": "+12025550199", "message": "Hello"},
                },
            },
        ]
        for msg_path in ("/api/v1/mcp/messages", "/mcp/messages"):
            for payload in unauth_payloads:
                res = await client.post(msg_path, json=payload)
                assert res.status_code == 401
                assert res.json()["error"]["code"] == "UNAUTHENTICATED"

        # Invalid bearer token rejected
        bad_res = await client.post(
            "/api/v1/mcp/messages",
            headers={"Authorization": "Bearer invalid-garbage"},
            json={"jsonrpc": "2.0", "id": 8, "method": "tools/list", "params": {}},
        )
        assert bad_res.status_code == 401
        assert bad_res.json()["error"]["code"] == "UNAUTHENTICATED"

        # Dev token rejected when production auth settings are active
        jwt_secret = "test-secret-32-bytes-minimum-for-hs256"
        with monkeypatch.context() as mp:
            mp.setattr("app.security.get_settings", lambda: _build_prod_auth_settings(jwt_secret))
            prod_dev_res = await client.post(
                "/api/v1/mcp/messages",
                headers={"Authorization": "Bearer dev-reviewer"},
                json={"jsonrpc": "2.0", "id": 9, "method": "initialize", "params": {}},
            )
            assert prod_dev_res.status_code == 401
            assert prod_dev_res.json()["error"]["code"] == "UNAUTHENTICATED"


@pytest.mark.asyncio
async def test_mcp_rbac_enforces_roles_and_prevents_reviewer_escalation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    async with session_factory() as seed_sess:
        dsp_a = DisputeRecord(
            id="dsp_owner_a",
            case_code="CASE-SEC-A",
            title="Security Test Dispute A",
            amount=350.0,
            currency="USD",
            status="under_review",
            customer_id="cust_sec_a",
            merchant_id="merch_sec_a",
            narrative="Claim A",
            attributes={},
        )
        dsp_b = DisputeRecord(
            id="dsp_owner_b",
            case_code="CASE-SEC-B",
            title="Security Test Dispute B",
            amount=750.0,
            currency="USD",
            status="under_review",
            customer_id="cust_sec_b",
            merchant_id="merch_sec_b",
            narrative="Claim B",
            attributes={},
        )
        inv_a = InvestigationRecord(
            id="inv_wait_a",
            dispute_id="dsp_owner_a",
            thread_id="th_wait_a",
            status="awaiting_approval",
            risk_assessment={
                "score": 0.85,
                "level": "high",
                "factors": [],
                "threshold_triggered": True,
                "explanation": "High risk test assessment A",
            },
            timeline_events=[{"type": "approval_required", "data": {}}],
            created_by="system",
        )
        inv_b = InvestigationRecord(
            id="inv_wait_b",
            dispute_id="dsp_owner_b",
            thread_id="th_wait_b",
            status="awaiting_approval",
            risk_assessment={
                "score": 0.90,
                "level": "high",
                "factors": [],
                "threshold_triggered": True,
                "explanation": "High risk test assessment B",
            },
            timeline_events=[{"type": "approval_required", "data": {}}],
            created_by="system",
        )
        seed_sess.add_all([dsp_a, dsp_b, inv_a, inv_b])
        await seed_sess.commit()

    async def override_get_db_session():
        async with session_factory() as s:
            yield s

    scheduled_calls: list[tuple[str, dict[str, Any]]] = []

    async def fake_schedule_resume(inv_id: str, payload: dict[str, Any]) -> bool:
        scheduled_calls.append((inv_id, payload))
        return True

    monkeypatch.setattr("app.api.mcp.schedule_resume", fake_schedule_resume)
    app.dependency_overrides[get_db_session] = override_get_db_session
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            # 1. Role.AUDITOR can read/classify but is FORBIDDEN (403) from submit_review
            auditor_headers = {"Authorization": "Bearer dev-auditor"}
            aud_list = await client.post(
                "/api/v1/mcp/messages",
                headers=auditor_headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "list_disputes", "arguments": {}},
                },
            )
            assert aud_list.status_code == 200
            assert len(json.loads(aud_list.json()["result"]["content"][0]["text"])) == 2

            aud_get = await client.post(
                "/api/v1/mcp/messages",
                headers=auditor_headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "get_investigation",
                        "arguments": {"dispute_id": "dsp_owner_a"},
                    },
                },
            )
            assert aud_get.status_code == 200
            assert json.loads(aud_get.json()["result"]["content"][0]["text"])["id"] == "inv_wait_a"

            aud_tel = await client.post(
                "/api/v1/mcp/messages",
                headers=auditor_headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "classify_telecom",
                        "arguments": {"sender": "+12025550199", "message": "Hello"},
                    },
                },
            )
            assert aud_tel.status_code == 200

            aud_review = await client.post(
                "/api/v1/mcp/messages",
                headers=auditor_headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "submit_review",
                        "arguments": {
                            "dispute_id": "dsp_owner_a",
                            "investigation_id": "inv_wait_a",
                            "decision": "approve",
                        },
                    },
                },
            )
            assert aud_review.status_code == 403
            assert aud_review.json()["error"]["code"] == "FORBIDDEN"
            assert scheduled_calls == []

            async with session_factory() as check_sess:
                unchanged_inv = await check_sess.get(InvestigationRecord, "inv_wait_a")
                assert unchanged_inv is not None
                assert unchanged_inv.status == "awaiting_approval"
                audit_rows = (
                    (
                        await check_sess.execute(
                            select(AuditRecord).where(AuditRecord.investigation_id == "inv_wait_a")
                        )
                    )
                    .scalars()
                    .all()
                )
                assert audit_rows == []

            # 2. Role.INVESTIGATOR records real investigator identity (no Role.REVIEWER elevation)
            inv_review = await client.post(
                "/api/v1/mcp/messages",
                headers={"Authorization": "Bearer dev-investigator"},
                json={
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {
                        "name": "submit_review",
                        "arguments": {
                            "dispute_id": "dsp_owner_a",
                            "investigation_id": "inv_wait_a",
                            "decision": "approve",
                            "comment": "Investigator approval check",
                        },
                    },
                },
            )
            assert inv_review.status_code == 200
            assert "result" in inv_review.json()

            async with session_factory() as check_sess:
                audit_rows = (
                    (
                        await check_sess.execute(
                            select(AuditRecord).where(AuditRecord.investigation_id == "inv_wait_a")
                        )
                    )
                    .scalars()
                    .all()
                )
                assert len(audit_rows) == 1
                assert audit_rows[0].actor_id == "investigator-001"
                assert audit_rows[0].actor_role == "investigator"
                assert audit_rows[0].payload["user_id"] == "investigator-001"
                assert audit_rows[0].payload["role"] == "investigator"

            # 3. Production HS256 JWT enforcement: zero-role token -> 403; reviewer token -> real sub/role
            jwt_secret = "test-secret-32-bytes-minimum-for-hs256"
            no_role_token = jwt.encode(
                {
                    "sub": "noperm-user",
                    "roles": [],
                    "aud": "sentinelflow-api",
                    "iss": "sentinelflow-dev",
                },
                jwt_secret,
                algorithm="HS256",
            )
            reviewer_token = jwt.encode(
                {
                    "sub": "jwt-reviewer-42",
                    "roles": ["reviewer"],
                    "aud": "sentinelflow-api",
                    "iss": "sentinelflow-dev",
                },
                jwt_secret,
                algorithm="HS256",
            )
            with monkeypatch.context() as mp:
                mp.setattr(
                    "app.security.get_settings", lambda: _build_prod_auth_settings(jwt_secret)
                )
                no_role_headers = {"Authorization": f"Bearer {no_role_token}"}

                sse_forbidden = await client.get("/api/v1/mcp/sse", headers=no_role_headers)
                assert sse_forbidden.status_code == 403
                assert sse_forbidden.json()["error"]["code"] == "FORBIDDEN"

                for rpc_body in (
                    {"jsonrpc": "2.0", "id": 6, "method": "initialize", "params": {}},
                    {"jsonrpc": "2.0", "id": 7, "method": "tools/list", "params": {}},
                    {
                        "jsonrpc": "2.0",
                        "id": 8,
                        "method": "tools/call",
                        "params": {"name": "list_disputes", "arguments": {}},
                    },
                    {
                        "jsonrpc": "2.0",
                        "id": 9,
                        "method": "tools/call",
                        "params": {
                            "name": "get_investigation",
                            "arguments": {"dispute_id": "dsp_owner_b"},
                        },
                    },
                    {
                        "jsonrpc": "2.0",
                        "id": 10,
                        "method": "tools/call",
                        "params": {
                            "name": "submit_review",
                            "arguments": {
                                "dispute_id": "dsp_owner_b",
                                "investigation_id": "inv_wait_b",
                                "decision": "deny",
                            },
                        },
                    },
                    {
                        "jsonrpc": "2.0",
                        "id": 11,
                        "method": "tools/call",
                        "params": {
                            "name": "classify_telecom",
                            "arguments": {"sender": "+12025550199", "message": "Hello"},
                        },
                    },
                ):
                    forbidden_res = await client.post(
                        "/api/v1/mcp/messages",
                        headers=no_role_headers,
                        json=rpc_body,
                    )
                    assert forbidden_res.status_code == 403
                    assert forbidden_res.json()["error"]["code"] == "FORBIDDEN"

                jwt_rev_res = await client.post(
                    "/api/v1/mcp/messages",
                    headers={"Authorization": f"Bearer {reviewer_token}"},
                    json={
                        "jsonrpc": "2.0",
                        "id": 12,
                        "method": "tools/call",
                        "params": {
                            "name": "submit_review",
                            "arguments": {
                                "dispute_id": "dsp_owner_b",
                                "investigation_id": "inv_wait_b",
                                "decision": "deny",
                                "comment": "JWT reviewer denial",
                            },
                        },
                    },
                )
                assert jwt_rev_res.status_code == 200
                assert "result" in jwt_rev_res.json()

            async with session_factory() as check_sess:
                jwt_audits = (
                    (
                        await check_sess.execute(
                            select(AuditRecord).where(AuditRecord.investigation_id == "inv_wait_b")
                        )
                    )
                    .scalars()
                    .all()
                )
                assert len(jwt_audits) == 1
                assert jwt_audits[0].actor_id == "jwt-reviewer-42"
                assert jwt_audits[0].actor_role == "reviewer"
                assert jwt_audits[0].payload["user_id"] == "jwt-reviewer-42"
                assert jwt_audits[0].payload["role"] == "reviewer"
    finally:
        app.dependency_overrides.pop(get_db_session, None)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        await engine.dispose()


@pytest.mark.asyncio
async def test_mcp_rejects_missing_empty_malformed_and_cross_dispute_identifiers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    async with session_factory() as seed_sess:
        dsp_a = DisputeRecord(
            id="dsp_a",
            case_code="CASE-ID-A",
            title="Identifier Test A",
            amount=100.0,
            currency="USD",
            status="under_review",
            customer_id="cust_a",
            merchant_id="merch_a",
            narrative="Claim A",
            attributes={},
        )
        dsp_b = DisputeRecord(
            id="dsp_b",
            case_code="CASE-ID-B",
            title="Identifier Test B",
            amount=200.0,
            currency="USD",
            status="under_review",
            customer_id="cust_b",
            merchant_id="merch_b",
            narrative="Claim B",
            attributes={},
        )
        inv_a = InvestigationRecord(
            id="inv_a",
            dispute_id="dsp_a",
            thread_id="th_id_a",
            status="awaiting_approval",
            risk_assessment={
                "score": 0.80,
                "level": "high",
                "factors": [],
                "threshold_triggered": True,
                "explanation": "High risk identifier test A",
            },
            timeline_events=[{"type": "approval_required", "data": {}}],
            created_by="system",
        )
        inv_b = InvestigationRecord(
            id="inv_b",
            dispute_id="dsp_b",
            thread_id="th_id_b",
            status="awaiting_approval",
            risk_assessment={
                "score": 0.80,
                "level": "high",
                "factors": [],
                "threshold_triggered": True,
                "explanation": "High risk identifier test B",
            },
            timeline_events=[{"type": "approval_required", "data": {}}],
            created_by="system",
        )
        seed_sess.add_all([dsp_a, dsp_b, inv_a, inv_b])
        await seed_sess.commit()

    async def override_get_db_session():
        async with session_factory() as s:
            yield s

    scheduled_calls: list[tuple[str, dict[str, Any]]] = []

    async def fake_schedule_resume(inv_id: str, payload: dict[str, Any]) -> bool:
        scheduled_calls.append((inv_id, payload))
        return True

    monkeypatch.setattr("app.api.mcp.schedule_resume", fake_schedule_resume)
    app.dependency_overrides[get_db_session] = override_get_db_session
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            auth_headers = {"Authorization": "Bearer dev-reviewer"}

            # 1. submit_review rejects missing, empty, whitespace, non-string, and mismatched IDs
            bad_review_arguments: list[dict[str, Any]] = [
                {"investigation_id": "inv_a", "decision": "approve"},
                {"dispute_id": "", "investigation_id": "inv_a", "decision": "approve"},
                {"dispute_id": "   ", "investigation_id": "inv_a", "decision": "approve"},
                {"dispute_id": None, "investigation_id": "inv_a", "decision": "approve"},
                {"dispute_id": 12345, "investigation_id": "inv_a", "decision": "approve"},
                {"dispute_id": "dsp_b", "investigation_id": "inv_a", "decision": "approve"},
                {"dispute_id": "dsp_a", "decision": "approve"},
                {"dispute_id": "dsp_a", "investigation_id": "", "decision": "approve"},
                {"dispute_id": "dsp_a", "investigation_id": "   ", "decision": "approve"},
            ]
            for idx, args in enumerate(bad_review_arguments):
                res = await client.post(
                    "/api/v1/mcp/messages",
                    headers=auth_headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": 100 + idx,
                        "method": "tools/call",
                        "params": {"name": "submit_review", "arguments": args},
                    },
                )
                assert res.status_code == 200
                body = res.json()
                assert "error" in body
                assert "result" not in body

            assert scheduled_calls == []
            async with session_factory() as check_sess:
                unchanged = await check_sess.get(InvestigationRecord, "inv_a")
                assert unchanged is not None
                assert unchanged.status == "awaiting_approval"
                audits = (await check_sess.execute(select(AuditRecord))).scalars().all()
                assert audits == []

            # 2. get_investigation rejects missing, empty, whitespace, None, and non-string dispute_id
            bad_get_arguments: list[dict[str, Any]] = [
                {},
                {"dispute_id": ""},
                {"dispute_id": "   "},
                {"dispute_id": None},
                {"dispute_id": 123},
            ]
            for idx, args in enumerate(bad_get_arguments):
                res = await client.post(
                    "/api/v1/mcp/messages",
                    headers=auth_headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": 200 + idx,
                        "method": "tools/call",
                        "params": {"name": "get_investigation", "arguments": args},
                    },
                )
                assert res.status_code == 200
                body = res.json()
                assert "error" in body
                assert "dispute_id" in body["error"]["message"]

            # Valid get_investigation returns inv_a
            ok_get = await client.post(
                "/api/v1/mcp/messages",
                headers=auth_headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 250,
                    "method": "tools/call",
                    "params": {"name": "get_investigation", "arguments": {"dispute_id": "dsp_a"}},
                },
            )
            assert ok_get.status_code == 200
            ok_get_data = json.loads(ok_get.json()["result"]["content"][0]["text"])
            assert ok_get_data["id"] == "inv_a"

            # 3. Malformed JSON-RPC payloads fail cleanly
            non_obj_res = await client.post(
                "/api/v1/mcp/messages",
                headers=auth_headers,
                json=[],
            )
            assert non_obj_res.status_code == 400
            assert non_obj_res.json()["error"]["code"] == -32600

            bad_params_res = await client.post(
                "/api/v1/mcp/messages",
                headers=auth_headers,
                json={"jsonrpc": "2.0", "id": 300, "method": "tools/call", "params": ["bad"]},
            )
            assert bad_params_res.status_code == 200
            assert bad_params_res.json()["error"]["code"] == -32602

            bad_args_res = await client.post(
                "/api/v1/mcp/messages",
                headers=auth_headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 301,
                    "method": "tools/call",
                    "params": {"name": "list_disputes", "arguments": "bad"},
                },
            )
            assert bad_args_res.status_code == 200
            assert bad_args_res.json()["error"]["code"] == -32602
    finally:
        app.dependency_overrides.pop(get_db_session, None)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        await engine.dispose()


@pytest.mark.asyncio
async def test_mcp_submit_review_attributes_effective_authorized_role_for_multi_role_principal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    async with session_factory() as seed_sess:
        dsp_1 = DisputeRecord(
            id="dsp_multi_1",
            case_code="CASE-MULTI-1",
            title="Multi-Role Dispute 1",
            amount=400.0,
            currency="USD",
            status="under_review",
            customer_id="cust_multi_1",
            merchant_id="merch_multi_1",
            narrative="Claim 1",
            attributes={},
        )
        dsp_2 = DisputeRecord(
            id="dsp_multi_2",
            case_code="CASE-MULTI-2",
            title="Multi-Role Dispute 2",
            amount=500.0,
            currency="USD",
            status="under_review",
            customer_id="cust_multi_2",
            merchant_id="merch_multi_2",
            narrative="Claim 2",
            attributes={},
        )
        inv_1 = InvestigationRecord(
            id="inv_multi_1",
            dispute_id="dsp_multi_1",
            thread_id="th_multi_1",
            status="awaiting_approval",
            risk_assessment={
                "score": 0.82,
                "level": "high",
                "factors": [],
                "threshold_triggered": True,
                "explanation": "Multi-role test assessment 1",
            },
            timeline_events=[{"type": "approval_required", "data": {}}],
            created_by="system",
        )
        inv_2 = InvestigationRecord(
            id="inv_multi_2",
            dispute_id="dsp_multi_2",
            thread_id="th_multi_2",
            status="awaiting_approval",
            risk_assessment={
                "score": 0.88,
                "level": "high",
                "factors": [],
                "threshold_triggered": True,
                "explanation": "Multi-role test assessment 2",
            },
            timeline_events=[{"type": "approval_required", "data": {}}],
            created_by="system",
        )
        seed_sess.add_all([dsp_1, dsp_2, inv_1, inv_2])
        await seed_sess.commit()

    async def override_get_db_session():
        async with session_factory() as s:
            yield s

    async def fake_schedule_resume(_inv_id: str, _payload: dict[str, Any]) -> bool:
        return True

    monkeypatch.setattr("app.api.mcp.schedule_resume", fake_schedule_resume)
    app.dependency_overrides[get_db_session] = override_get_db_session
    try:
        jwt_secret = "test-secret-32-bytes-minimum-for-hs256"
        auditor_reviewer_token = jwt.encode(
            {
                "sub": "dual-auditor-reviewer",
                "roles": ["auditor", "reviewer"],
                "aud": "sentinelflow-api",
                "iss": "sentinelflow-dev",
            },
            jwt_secret,
            algorithm="HS256",
        )
        investigator_reviewer_token = jwt.encode(
            {
                "sub": "dual-investigator-reviewer",
                "roles": ["investigator", "reviewer"],
                "aud": "sentinelflow-api",
                "iss": "sentinelflow-dev",
            },
            jwt_secret,
            algorithm="HS256",
        )

        with monkeypatch.context() as mp:
            mp.setattr("app.security.get_settings", lambda: _build_prod_auth_settings(jwt_secret))
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                # 1. {auditor, reviewer}: must record effective authorized role "reviewer", not "auditor"
                res_1 = await client.post(
                    "/api/v1/mcp/messages",
                    headers={"Authorization": f"Bearer {auditor_reviewer_token}"},
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {
                            "name": "submit_review",
                            "arguments": {
                                "dispute_id": "dsp_multi_1",
                                "investigation_id": "inv_multi_1",
                                "decision": "approve",
                                "comment": "Dual role reviewer approval",
                            },
                        },
                    },
                )
                assert res_1.status_code == 200
                assert "result" in res_1.json()

                # 2. {investigator, reviewer}: must record higher-precedence "reviewer", not "investigator"
                res_2 = await client.post(
                    "/api/v1/mcp/messages",
                    headers={"Authorization": f"Bearer {investigator_reviewer_token}"},
                    json={
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "submit_review",
                            "arguments": {
                                "dispute_id": "dsp_multi_2",
                                "investigation_id": "inv_multi_2",
                                "decision": "deny",
                                "comment": "Dual role reviewer denial",
                            },
                        },
                    },
                )
                assert res_2.status_code == 200
                assert "result" in res_2.json()

        async with session_factory() as check_sess:
            audits_1 = (
                (
                    await check_sess.execute(
                        select(AuditRecord).where(AuditRecord.investigation_id == "inv_multi_1")
                    )
                )
                .scalars()
                .all()
            )
            assert len(audits_1) == 1
            assert audits_1[0].actor_id == "dual-auditor-reviewer"
            assert audits_1[0].actor_role == "reviewer"
            assert audits_1[0].payload["user_id"] == "dual-auditor-reviewer"
            assert audits_1[0].payload["role"] == "reviewer"

            audits_2 = (
                (
                    await check_sess.execute(
                        select(AuditRecord).where(AuditRecord.investigation_id == "inv_multi_2")
                    )
                )
                .scalars()
                .all()
            )
            assert len(audits_2) == 1
            assert audits_2[0].actor_id == "dual-investigator-reviewer"
            assert audits_2[0].actor_role == "reviewer"
            assert audits_2[0].payload["user_id"] == "dual-investigator-reviewer"
            assert audits_2[0].payload["role"] == "reviewer"
    finally:
        app.dependency_overrides.pop(get_db_session, None)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        await engine.dispose()
