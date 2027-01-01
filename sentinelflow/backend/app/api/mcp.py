from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from typing import Any, cast
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import DBSessionDep, PrincipalDep
from app.api.telecom import TelecomClassifyRequest, classify_telecom_message
from app.db.models import DisputeRecord, InvestigationRecord
from app.errors import AppError, AuthorizationError
from app.schemas.approval import ApprovalDecision, ApprovalRecord
from app.security import Principal, Role
from app.services.audit import record_audit_event
from app.services.investigations import schedule_resume, to_run
from app.services.trace_safety import sanitize_for_external_llm

logger = logging.getLogger(__name__)
router = APIRouter(tags=["mcp", "protocols"])

_MCP_ACCESS_ROLES: tuple[Role, ...] = (
    Role.INVESTIGATOR,
    Role.SENIOR_INVESTIGATOR,
    Role.REVIEWER,
    Role.AUDITOR,
    Role.ADMIN,
)
_DISPUTE_READ_ROLES: tuple[Role, ...] = _MCP_ACCESS_ROLES
# Ordered from highest to lowest authority for review decisions;
# Role.AUDITOR is excluded (read/audit separation of duties).
_REVIEW_ROLES: tuple[Role, ...] = (
    Role.ADMIN,
    Role.REVIEWER,
    Role.SENIOR_INVESTIGATOR,
    Role.INVESTIGATOR,
)


def _resolve_effective_role(principal: Principal, allowed_roles: tuple[Role, ...]) -> Role:
    """Authorize principal against allowed_roles and select the effective audit role.

    `allowed_roles` is ordered from highest to lowest authority so multi-role
    principals are attributed to the highest-precedence role that authorized the
    operation rather than an arbitrary alphabetical pick (which would select an
    unauthorized role such as `auditor` over `reviewer`).
    """
    principal.require_any(*allowed_roles)
    for role in allowed_roles:
        if role in principal.roles:
            return role
    raise AuthorizationError()


class _MCPToolInputError(Exception):
    """Validation error with a static, safe message safe to return over JSON-RPC."""

    def __init__(self, public_message: str) -> None:
        super().__init__(public_message)
        self.public_message = public_message


def _require_non_empty_str(args: dict[str, Any], field: str) -> str:
    raw = args.get(field)
    if not isinstance(raw, str) or not raw.strip():
        raise _MCPToolInputError(f"{field} is required and must be a non-empty string.")
    return raw.strip()


MCP_TOOLS_SPEC: list[dict[str, Any]] = [
    {
        "name": "list_disputes",
        "description": (
            "List disputes with optional status filtering, returning status, code, title, "
            "amount, customer/merchant IDs, and timestamp."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "description": (
                        "Optional dispute status filter (e.g. open, under_review, completed)"
                    ),
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of disputes to return",
                    "default": 10,
                },
            },
        },
    },
    {
        "name": "get_investigation",
        "description": "Get latest investigation run, hypotheses, evidence, and risk assessment.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dispute_id": {
                    "type": "string",
                    "description": "The dispute ID (e.g. SF-10001)",
                }
            },
            "required": ["dispute_id"],
        },
    },
    {
        "name": "submit_review",
        "description": "Submit a human review decision (approve, deny, or request_revision).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dispute_id": {"type": "string", "description": "The dispute ID"},
                "investigation_id": {
                    "type": "string",
                    "description": "The active investigation ID",
                },
                "decision": {
                    "type": "string",
                    "enum": ["approve", "deny", "request_revision"],
                    "description": "Review decision",
                },
                "comment": {
                    "type": "string",
                    "description": "Optional reviewer rationale comment",
                },
                "guidance": {
                    "type": "string",
                    "description": "Optional steering instructions for revision",
                },
            },
            "required": ["dispute_id", "investigation_id", "decision"],
        },
    },
    {
        "name": "classify_telecom",
        "description": "Classify an incoming SMS for fraud and pumping attacks via ONNX model.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "sender": {
                    "type": "string",
                    "description": "Originating phone number (E.164 format)",
                },
                "recipient": {
                    "type": "string",
                    "description": "Destination phone number (E.164 format)",
                    "default": "+12025550100",
                },
                "message": {"type": "string", "description": "SMS text content"},
                "ip": {"type": "string", "description": "Optional client IP address"},
                "carrier": {"type": "string", "description": "Optional originating carrier"},
            },
            "required": ["sender", "message"],
        },
    },
]

MCP_WELL_KNOWN_MANIFEST: dict[str, Any] = {
    "name": "sentinelflow-mcp",
    "version": "1.0.0",
    "protocolVersion": "2024-11-05",
    "description": (
        "Remote MCP server for SentinelFlow dispute investigation "
        "and SentinelPulse telecom intelligence"
    ),
    "transports": [{"type": "sse", "url": "/api/v1/mcp/sse"}],
    "capabilities": {
        "tools": {
            t["name"]: {"description": t["description"], "parameters": t["inputSchema"]}
            for t in MCP_TOOLS_SPEC
        }
    },
}

_mcp_sessions: dict[str, asyncio.Queue[str]] = {}


@router.get("/.well-known/mcp.json")
def get_mcp_discovery_manifest() -> JSONResponse:
    """Return public MCP server discovery manifest (2024-11-05 standard)."""
    return JSONResponse(MCP_WELL_KNOWN_MANIFEST)


@router.get("/mcp/sse")
async def mcp_sse_transport(
    request: Request,
    principal: PrincipalDep,
) -> StreamingResponse:
    """Server-Sent Events endpoint establishing an interactive MCP remote session."""
    principal.require_any(*_MCP_ACCESS_ROLES)
    session_id = uuid4().hex
    queue: asyncio.Queue[str] = asyncio.Queue(maxsize=100)
    _mcp_sessions[session_id] = queue

    async def event_generator() -> AsyncGenerator[str, None]:
        # Initial MCP endpoint event instructing the agent where to send JSON-RPC messages
        endpoint_url = f"/api/v1/mcp/messages?session_id={session_id}"
        yield f"event: endpoint\ndata: {endpoint_url}\n\n"
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    data = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield f"event: message\ndata: {data}\n\n"
                except TimeoutError:
                    # Keepalive SSE ping
                    yield ": ping\n\n"
        finally:
            _mcp_sessions.pop(session_id, None)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


async def _execute_mcp_tool(
    name: str,
    args: dict[str, Any],
    session: AsyncSession,
    principal: Principal,
) -> Any:
    """Execute local SentinelFlow & SentinelPulse capabilities for MCP tool call."""
    if name == "list_disputes":
        principal.require_any(*_DISPUTE_READ_ROLES)
        raw_limit = args.get("limit", 10)
        if isinstance(raw_limit, bool) or not isinstance(raw_limit, int):
            raise _MCPToolInputError("limit must be an integer.")
        limit = max(1, min(raw_limit, 100))
        stmt = select(DisputeRecord).order_by(DisputeRecord.created_at.desc()).limit(limit)
        raw_status = args.get("status")
        if isinstance(raw_status, str) and raw_status.strip():
            stmt = stmt.where(DisputeRecord.status == raw_status.strip().lower())
        result = await session.execute(stmt)
        records = result.scalars().all()
        return [
            {
                "id": r.id,
                "case_code": r.case_code,
                "title": r.title,
                "amount": float(r.amount),
                "currency": r.currency,
                "status": r.status,
                "customer_id": r.customer_id,
                "merchant_id": r.merchant_id,
                "created_at": r.created_at.isoformat(),
            }
            for r in records
        ]

    if name == "get_investigation":
        principal.require_any(*_DISPUTE_READ_ROLES)
        dispute_id = _require_non_empty_str(args, "dispute_id")
        result = await session.execute(
            select(InvestigationRecord)
            .where(InvestigationRecord.dispute_id == dispute_id)
            .order_by(InvestigationRecord.created_at.desc())
            .limit(1)
        )
        record = cast(InvestigationRecord | None, result.scalar_one_or_none())
        if not record:
            return {"error": f"No investigation found for dispute {dispute_id}"}
        run = to_run(record)
        return run.model_dump(mode="json")

    if name == "submit_review":
        effective_role = _resolve_effective_role(principal, _REVIEW_ROLES)
        dispute_id = _require_non_empty_str(args, "dispute_id")
        investigation_id = _require_non_empty_str(args, "investigation_id")
        raw_decision = _require_non_empty_str(args, "decision")
        raw_guidance = args.get("guidance")
        guidance = (
            sanitize_for_external_llm(str(raw_guidance).strip())[0]
            if isinstance(raw_guidance, str) and raw_guidance.strip()
            else None
        )
        raw_comment = args.get("comment")
        comment = (
            sanitize_for_external_llm(str(raw_comment).strip())[0]
            if isinstance(raw_comment, str) and raw_comment.strip()
            else (guidance or f"MCP review decision: {raw_decision}")
        )
        approval_input = ApprovalDecision(
            decision=cast(Any, raw_decision),
            comment=comment,
            guidance=guidance,
        )
        record = await session.get(InvestigationRecord, investigation_id)
        if record is None:
            raise _MCPToolInputError("Investigation was not found.")
        if record.dispute_id != dispute_id:
            raise _MCPToolInputError("Investigation does not belong to the specified dispute.")
        if record.status != "awaiting_approval":
            raise _MCPToolInputError("Investigation is not awaiting approval.")
        scheduled = await schedule_resume(record.id, approval_input.model_dump())
        if not scheduled:
            raise _MCPToolInputError("Investigation is already running or could not be scheduled.")
        existing_timeline = getattr(record, "timeline_events", None)
        if isinstance(existing_timeline, list):
            record.timeline_events = [
                ev
                for ev in existing_timeline
                if not (isinstance(ev, dict) and ev.get("type") == "approval_required")
            ]
        record.status = "running"
        await session.commit()
        await session.refresh(record)
        risk_score = 0.0
        if isinstance(record.risk_assessment, dict):
            raw_score = record.risk_assessment.get("score", 0.0)
            if isinstance(raw_score, int | float | str):
                risk_score = float(raw_score)
        approval_record = ApprovalRecord(
            user_id=principal.user_id,
            role=effective_role.value,
            decision=approval_input.decision,
            comment=approval_input.comment,
            guidance=approval_input.guidance,
            timestamp=datetime.now(UTC),
            dispute_id=record.dispute_id,
            investigation_id=record.id,
            risk_score=risk_score,
            recommendation_version="v1",
            checkpoint_id=record.checkpoint_id or record.thread_id,
        )
        await record_audit_event(
            session,
            actor=Principal(user_id=principal.user_id, roles={effective_role}),
            event_name="investigation.approval_recorded",
            payload=approval_record.model_dump(mode="json"),
            dispute_id=record.dispute_id,
            investigation_id=record.id,
        )
        return {
            "status": "review_submitted",
            "scheduled": scheduled,
            "decision": approval_input.decision,
            "investigation_id": record.id,
            "dispute_id": record.dispute_id,
        }

    if name == "classify_telecom":
        principal.require_any(*_MCP_ACCESS_ROLES)
        sender = str(args.get("sender", args.get("sender_phone", "+12025550199"))).strip()
        recipient = str(args.get("recipient", "+12025550100")).strip()
        message = str(args.get("message", args.get("message_body", ""))).strip()
        ip = args.get("ip", args.get("client_ip"))
        carrier = args.get("carrier")
        req = TelecomClassifyRequest(
            sender=sender,
            recipient=recipient,
            message=message,
            ip=str(ip) if ip else None,
            carrier=str(carrier) if carrier else None,
        )
        verdict = await classify_telecom_message(req, BackgroundTasks())
        return verdict.model_dump(mode="json")

    raise _MCPToolInputError("Unknown MCP tool.")


@router.post("/mcp/messages")
async def mcp_messages_transport(
    request: Request,
    session: DBSessionDep,
    principal: PrincipalDep,
    session_id: str = Query(default=""),
) -> JSONResponse:
    """Handle incoming JSON-RPC 2.0 messages from agents over MCP protocol."""
    principal.require_any(*_MCP_ACCESS_ROLES)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(
            {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
            status_code=400,
        )

    if not isinstance(body, dict):
        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request"},
            },
            status_code=400,
        )

    msg_id = body.get("id")
    method = body.get("method")
    raw_params = body.get("params")
    if raw_params is None:
        params: dict[str, Any] = {}
    elif isinstance(raw_params, dict):
        params = raw_params
    else:
        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32602, "message": "Invalid params"},
            }
        )

    if method == "initialize":
        response_payload = {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "sentinelflow-mcp", "version": "1.0.0"},
            },
        }
        return JSONResponse(response_payload)

    if method == "tools/list":
        response_payload = {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {"tools": MCP_TOOLS_SPEC},
        }
        return JSONResponse(response_payload)

    if method == "tools/call":
        raw_tool_name = params.get("name")
        if not isinstance(raw_tool_name, str) or not raw_tool_name.strip():
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32602, "message": "Invalid params: name is required"},
                }
            )
        tool_name = raw_tool_name.strip()
        raw_tool_args = params.get("arguments")
        if raw_tool_args is None:
            tool_args: dict[str, Any] = {}
        elif isinstance(raw_tool_args, dict):
            tool_args = raw_tool_args
        else:
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {
                        "code": -32602,
                        "message": "Invalid params: arguments must be an object",
                    },
                }
            )
        try:
            result_data = await _execute_mcp_tool(tool_name, tool_args, session, principal)
            response_payload = {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(result_data, default=str),
                        }
                    ]
                },
            }
            return JSONResponse(response_payload)
        except AppError:
            raise
        except _MCPToolInputError as exc:
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32000, "message": exc.public_message},
                }
            )
        except ValueError:
            logger.warning("Invalid MCP tool parameters for tool %s", tool_name)
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32000, "message": "Invalid tool parameters."},
                }
            )
        except Exception:
            logger.exception("Unexpected MCP tool execution failure for tool %s", tool_name)
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32000, "message": "Tool execution failed."},
                }
            )

    if method == "ping":
        return JSONResponse({"jsonrpc": "2.0", "id": msg_id, "result": {}})

    return JSONResponse(
        {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }
    )
