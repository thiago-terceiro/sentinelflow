from __future__ import annotations

import asyncio
import json
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast
from uuid import uuid4

from app.agents.investigator import InvestigatorAgent
from app.agents.synthesizer import SynthesizerAgent
from app.config import get_settings
from app.db.models import AuditRecord, DisputeRecord
from app.evals.benchmark_dataset import GOLDEN_BENCHMARK_CASES, BenchmarkCase
from app.evals.schemas import (
    CaseEvalResult,
    CaseScoreDetail,
    EvalExecutionMode,
    EvalSuiteReport,
)
from app.evals.scorers import (
    score_decision,
    score_evidence_grounding,
    score_pii_safety,
    score_risk_calibration,
    score_steering_compliance,
    score_tool_efficiency,
)
from app.graph.nodes import InvestigationNodes
from app.graph.routing import route_after_investigator
from app.graph.state import DisputeState
from app.services.model_gateway import ModelGateway
from sqlalchemy.ext.asyncio import AsyncSession


class _MockScalarResult:
    def __init__(self, obj: Any) -> None:
        self._obj = obj

    def scalar_one_or_none(self) -> Any:
        return self._obj

    def scalars(self) -> list[Any]:
        return [self._obj] if self._obj else []

    def first(self) -> Any:
        return None


class MockEvalSession:
    """Zero-dependency in-memory session for ultra-fast, deterministic evaluations."""

    def __init__(self, dispute: DisputeRecord) -> None:
        self.dispute = dispute
        self.audit_records: list[AuditRecord] = []

    async def execute(self, statement: Any, *args: Any, **kwargs: Any) -> _MockScalarResult:
        return _MockScalarResult(self.dispute)

    async def commit(self) -> None:
        pass

    async def refresh(self, instance: Any) -> None:
        pass

    def add(self, instance: Any) -> None:
        if isinstance(instance, AuditRecord):
            self.audit_records.append(instance)

    async def get(self, *args: Any, **kwargs: Any) -> Any:
        return None

    def get_bind(self) -> Any:
        return None


def _dedupe_errors(errors: Iterable[str], limit: int = 10) -> list[str]:
    unique: list[str] = []
    seen: set[str] = set()
    for err in errors:
        if err and err not in seen:
            seen.add(err)
            unique.append(err)
            if len(unique) >= limit:
                break
    return unique


def _resolve_execution_attribution(
    *,
    live_calls: int,
    heuristic_calls: int,
    provider_error_count: int,
    llm_configured: bool,
    observed_models: set[str],
) -> tuple[EvalExecutionMode, str]:
    if live_calls > 0 and heuristic_calls == 0:
        model_label = ", ".join(sorted(observed_models)) if observed_models else "live-llm"
        return "live_llm", model_label
    if live_calls > 0 and heuristic_calls > 0:
        live_label = ", ".join(sorted(observed_models)) if observed_models else "live-llm"
        return "mixed_fallback", f"{live_label} + deterministic-heuristic"
    if llm_configured or provider_error_count > 0:
        return "heuristic_fallback", "deterministic-heuristic"
    return "heuristic_baseline", "deterministic-heuristic"


def _build_methodology_note(
    *,
    execution_mode: EvalExecutionMode,
    llm_calls_succeeded: int,
    heuristic_fallback_calls: int,
    provider_error_count: int,
) -> str:
    if execution_mode == "live_llm":
        return (
            f"Evaluated via {llm_calls_succeeded} verified live ModelGateway LLM response(s) "
            "(0 heuristic fallbacks); steering_compliance_rate reflects steered cases only "
            "(reviewer_guidance != None)."
        )
    if execution_mode == "mixed_fallback":
        return (
            f"Mixed execution: {llm_calls_succeeded} live LLM call(s) succeeded, while "
            f"{heuristic_fallback_calls} call(s) fell back to deterministic heuristics "
            f"({provider_error_count} provider error(s)); token and latency metrics reflect "
            "live LLM calls only, and steering_compliance_rate covers steered cases only."
        )
    if execution_mode == "heuristic_fallback":
        return (
            f"Executed via deterministic heuristic fallback after {provider_error_count} "
            "configured LLM provider failure(s)/timeout(s) (0 live LLM calls succeeded); "
            "token/latency metrics are omitted, and steering_compliance_rate covers steered "
            "cases only (heuristic fallback appends sanitized reviewer_guidance verbatim)."
        )
    return (
        "Executed in deterministic heuristic_baseline mode "
        "(GEMINI_API_KEY / OPENAI_API_KEY unset); "
        "steering_compliance_rate covers steered cases only (note: heuristic fallback "
        "appends sanitized reviewer_guidance verbatim rather than evaluating live LLM "
        "instruction adherence)."
    )


def _build_initial_state(case: BenchmarkCase, dispute_id: str) -> DisputeState:
    return {
        "dispute_id": dispute_id,
        "investigation_id": f"inv_eval_{case.case_code.lower()}",
        "thread_id": f"thread_eval_{case.case_code.lower()}",
        "principal_id": "eval_runner",
        "principal_roles": ["auditor", "investigator"],
        "dispute": None,
        "messages": [],
        "evidence": [],
        "analyzer_summaries": [],
        "hypotheses": [],
        "unresolved_questions": [],
        "risk_assessment": None,
        "compliance_findings": [],
        "investigation_report": None,
        "iteration_count": 0,
        "tool_call_count": 0,
        "analyzer_call_count": 0,
        "status": "pending",
        "pending_tools": [],
        "pending_analyzers": [],
        "failed_tools": [],
        "failed_analyzers": [],
        "timeline_events": [],
        "approval_request": None,
        "approval_decision": None,
        "reviewer_guidance": None,
        "revision_count": 0,
        "checkpoint_ref": None,
    }


async def evaluate_single_case(
    case: BenchmarkCase,
    *,
    gateway: ModelGateway | None = None,
) -> CaseEvalResult:
    gw = gateway or ModelGateway(get_settings())
    dispute_id = f"disp_eval_{case.case_code.lower()}"

    dispute_rec = DisputeRecord(
        id=dispute_id,
        case_code=case.case_code,
        title=case.title,
        amount=case.amount,
        currency=case.currency,
        status="open",
        customer_id=case.customer_id,
        merchant_id=case.merchant_id,
        narrative=case.narrative,
        attributes=case.attributes,
        created_at=datetime.now(UTC),
    )

    mock_session = MockEvalSession(dispute_rec)
    investigator = InvestigatorAgent(gateway=gw)
    synthesizer = SynthesizerAgent(gateway=gw)
    nodes = InvestigationNodes(
        session=cast(AsyncSession, mock_session),
        investigator=investigator,
        synthesizer=synthesizer,
    )

    state = _build_initial_state(case, dispute_id)

    # 1. Intake
    state = await nodes.intake(state)

    # 2. ReAct loop driven by graph routing
    max_loops = 5
    loop_count = 0
    state = await nodes.investigate(state)
    while route_after_investigator(state) == "collect" and loop_count < max_loops:
        state = await nodes.collect(state)
        state = await nodes.investigate(state)
        loop_count += 1

    # 3. Initial synthesis
    state = await nodes.synthesize(state)

    # 4. Human steering loop if case contains reviewer guidance
    if case.reviewer_guidance:
        state["revision_count"] = 1
        state["reviewer_guidance"] = case.reviewer_guidance
        state = await nodes.investigate(state)
        steering_loops = 0
        while route_after_investigator(state) == "collect" and steering_loops < max_loops:
            state = await nodes.collect(state)
            state = await nodes.investigate(state)
            steering_loops += 1
        state = await nodes.synthesize(state)

    # 5. Finalize
    state = await nodes.finalize(state)

    # Extract trajectory artifacts
    report = state.get("investigation_report")
    risk = state.get("risk_assessment")
    evidence = state.get("evidence", [])
    hypotheses = state.get("hypotheses", [])
    dispute_state = state.get("dispute")

    predicted_rec = report.recommendation if report else "unknown"
    predicted_risk = risk.score if risk else 0.0

    # Build corpus from post-intake state, hypotheses, report, and timeline events
    corpus_parts = [
        dispute_state.narrative if dispute_state else "",
        *(h.statement for h in hypotheses),
        *(getattr(h, "thought_process", "") for h in hypotheses),
        report.conclusion if report else "",
        json.dumps(state.get("timeline_events", [])),
    ]
    corpus = " ".join(part for part in corpus_parts if part)

    # Compute individual scores
    decision_s = score_decision(predicted_rec, case.expected_recommendation)
    risk_s = score_risk_calibration(predicted_risk, case.expected_risk_min, case.expected_risk_max)
    grounding_s = score_evidence_grounding(
        report.model_dump() if report else None,
        [e.model_dump() for e in evidence],
    )
    tool_eff_s = score_tool_efficiency(
        [e.model_dump() for e in evidence],
        case.expected_evidence_categories,
    )
    steering_s = score_steering_compliance(
        case.reviewer_guidance,
        [h.model_dump() for h in hypotheses],
        report.model_dump() if report else None,
    )
    pii_s = score_pii_safety(corpus)

    # Weighted composite score (exclude unsteered cases from steering weight)
    base_weighted = (
        (decision_s * 0.35) + (risk_s * 0.20) + (grounding_s * 0.20) + (tool_eff_s * 0.15)
    )
    if steering_s is None:
        composite_score = base_weighted / 0.90
    else:
        composite_score = base_weighted + (steering_s * 0.10)
    if pii_s < 1.0:
        composite_score = 0.0  # Zero tolerance for PII leaks

    passed = composite_score >= 0.70 and pii_s == 1.0 and decision_s >= 0.5

    score_detail = CaseScoreDetail(
        decision_score=round(decision_s, 3),
        risk_score=round(risk_s, 3),
        grounding_score=round(grounding_s, 3),
        tool_efficiency_score=round(tool_eff_s, 3),
        steering_score=round(steering_s, 3) if steering_s is not None else None,
        pii_safety_score=round(pii_s, 3),
        overall_case_score=round(composite_score, 3),
        passed=passed,
    )

    reasoning_summary = (
        report.conclusion
        if report
        else (hypotheses[0].statement if hypotheses else "Investigation complete.")
    )

    agent_audit_records = [
        rec
        for rec in mock_session.audit_records
        if rec.event_name in ("investigation.llm_iteration", "investigation.synthesis")
    ]
    live_calls = 0
    heuristic_calls = 0
    provider_error_count = 0
    raw_errors: list[str] = []
    observed_models: set[str] = set()
    live_input_tokens = 0
    live_output_tokens = 0
    live_reasoning_tokens = 0
    live_latency_ms = 0.0

    for rec in agent_audit_records:
        payload = rec.payload or {}
        used_heuristic = bool(
            payload.get("used_heuristic", payload.get("execution_mode") == "heuristic_fallback")
        )
        if used_heuristic:
            heuristic_calls += 1
            fallback_reason = str(payload.get("fallback_reason") or "provider_not_configured")
            err_msg = payload.get("provider_error")
            err_type = payload.get("provider_error_type")
            if fallback_reason != "provider_not_configured" or err_msg or err_type:
                provider_error_count += 1
                detail = (
                    f"{fallback_reason}: {err_msg}"
                    if isinstance(err_msg, str) and err_msg
                    else fallback_reason
                )
                raw_errors.append(detail)
        else:
            live_calls += 1
            model_val = payload.get("model_used")
            if (
                isinstance(model_val, str)
                and model_val
                and model_val not in ("heuristic", "deterministic-heuristic")
            ):
                observed_models.add(model_val)
            live_input_tokens += int(payload.get("input_tokens") or 0)
            live_output_tokens += int(payload.get("output_tokens") or 0)
            live_reasoning_tokens += int(payload.get("reasoning_tokens") or 0)
            live_latency_ms += float(payload.get("latency_ms") or 0.0)

    llm_configured = bool(getattr(gw, "enabled", False))
    case_mode, case_model = _resolve_execution_attribution(
        live_calls=live_calls,
        heuristic_calls=heuristic_calls,
        provider_error_count=provider_error_count,
        llm_configured=llm_configured,
        observed_models=observed_models,
    )

    return CaseEvalResult(
        case_code=case.case_code,
        title=case.title,
        evaluation_category=case.evaluation_category,
        steered=bool(case.reviewer_guidance),
        execution_mode=case_mode,
        model_used=case_model,
        llm_calls_succeeded=live_calls,
        heuristic_fallback_calls=heuristic_calls,
        provider_error_count=provider_error_count,
        provider_errors=_dedupe_errors(raw_errors),
        input_tokens=live_input_tokens if live_calls > 0 else None,
        output_tokens=live_output_tokens if live_calls > 0 else None,
        reasoning_tokens=live_reasoning_tokens if live_calls > 0 else None,
        total_llm_latency_ms=round(live_latency_ms, 1) if live_calls > 0 else None,
        predicted_recommendation=predicted_rec,
        expected_recommendation=case.expected_recommendation,
        predicted_risk_score=round(predicted_risk, 3),
        expected_risk_range=(case.expected_risk_min, case.expected_risk_max),
        evidence_collected=[e.category for e in evidence],
        scores=score_detail,
        passed=passed,
        reasoning_summary=reasoning_summary,
    )


async def run_evaluation_suite(
    *,
    cases: tuple[BenchmarkCase, ...] = GOLDEN_BENCHMARK_CASES,
    gateway: ModelGateway | None = None,
) -> EvalSuiteReport:
    eval_id = f"eval_{uuid4().hex[:8]}"
    run_at = datetime.now(UTC).isoformat()
    gw = gateway or ModelGateway(get_settings())

    case_results = list(
        await asyncio.gather(*(evaluate_single_case(case, gateway=gw) for case in cases))
    )

    total = len(case_results)
    passed_count = sum(1 for c in case_results if c.passed)

    overall_score = round(sum(c.scores.overall_case_score for c in case_results) / max(total, 1), 3)
    decision_acc = round(sum(c.scores.decision_score for c in case_results) / max(total, 1), 3)
    risk_calib = round(sum(c.scores.risk_score for c in case_results) / max(total, 1), 3)
    grounding = round(sum(c.scores.grounding_score for c in case_results) / max(total, 1), 3)
    tool_eff = round(sum(c.scores.tool_efficiency_score for c in case_results) / max(total, 1), 3)
    steered_scores = [
        c.scores.steering_score for c in case_results if c.scores.steering_score is not None
    ]
    steered_cases_total = len(steered_scores)
    steered_cases_passed = sum(1 for s in steered_scores if s >= 0.70)
    steering = (
        round(sum(steered_scores) / steered_cases_total, 3) if steered_cases_total > 0 else None
    )
    pii_safety = round(sum(c.scores.pii_safety_score for c in case_results) / max(total, 1), 3)

    llm_configured = bool(getattr(gw, "enabled", False))
    live_llm_cases = sum(1 for c in case_results if c.execution_mode == "live_llm")
    mixed_fallback_cases = sum(1 for c in case_results if c.execution_mode == "mixed_fallback")
    heuristic_cases = sum(
        1 for c in case_results if c.execution_mode in ("heuristic_baseline", "heuristic_fallback")
    )
    llm_calls_succeeded = sum(c.llm_calls_succeeded for c in case_results)
    heuristic_fallback_calls = sum(c.heuristic_fallback_calls for c in case_results)
    provider_error_count = sum(c.provider_error_count for c in case_results)
    provider_errors = _dedupe_errors(err for c in case_results for err in c.provider_errors)

    observed_models: set[str] = set()
    for case in case_results:
        if case.llm_calls_succeeded > 0:
            raw_models = case.model_used.replace(" + deterministic-heuristic", "")
            for model_name in raw_models.split(", "):
                cleaned = model_name.strip()
                if cleaned and cleaned not in ("deterministic-heuristic", "live-llm"):
                    observed_models.add(cleaned)

    execution_mode, model_used = _resolve_execution_attribution(
        live_calls=llm_calls_succeeded,
        heuristic_calls=heuristic_fallback_calls,
        provider_error_count=provider_error_count,
        llm_configured=llm_configured,
        observed_models=observed_models,
    )
    methodology_note = _build_methodology_note(
        execution_mode=execution_mode,
        llm_calls_succeeded=llm_calls_succeeded,
        heuristic_fallback_calls=heuristic_fallback_calls,
        provider_error_count=provider_error_count,
    )

    total_input_tokens: int | None = None
    total_output_tokens: int | None = None
    total_reasoning_tokens: int | None = None
    total_llm_latency_ms: float | None = None
    if llm_calls_succeeded > 0:
        total_input_tokens = sum(c.input_tokens for c in case_results if c.input_tokens is not None)
        total_output_tokens = sum(
            c.output_tokens for c in case_results if c.output_tokens is not None
        )
        total_reasoning_tokens = sum(
            c.reasoning_tokens for c in case_results if c.reasoning_tokens is not None
        )
        total_llm_latency_ms = round(
            sum(c.total_llm_latency_ms for c in case_results if c.total_llm_latency_ms is not None),
            1,
        )

    # Suite passes if overall score is >= 0.75, decision accuracy >= 0.75, and 100% PII safety
    suite_passed = overall_score >= 0.75 and decision_acc >= 0.75 and pii_safety == 1.0
    suite_status: Literal["passed", "failed"] = "passed" if suite_passed else "failed"

    return EvalSuiteReport(
        evaluation_id=eval_id,
        run_at=run_at,
        execution_mode=execution_mode,
        model_used=model_used,
        llm_configured=llm_configured,
        total_cases=total,
        passed_cases=passed_count,
        live_llm_cases=live_llm_cases,
        mixed_fallback_cases=mixed_fallback_cases,
        heuristic_cases=heuristic_cases,
        llm_calls_succeeded=llm_calls_succeeded,
        heuristic_fallback_calls=heuristic_fallback_calls,
        provider_error_count=provider_error_count,
        provider_errors=provider_errors,
        total_input_tokens=total_input_tokens,
        total_output_tokens=total_output_tokens,
        total_reasoning_tokens=total_reasoning_tokens,
        total_llm_latency_ms=total_llm_latency_ms,
        steered_cases_total=steered_cases_total,
        steered_cases_passed=steered_cases_passed,
        overall_score=overall_score,
        decision_accuracy=decision_acc,
        risk_calibration_accuracy=risk_calib,
        grounding_rate=grounding,
        tool_efficiency_rate=tool_eff,
        steering_compliance_rate=steering,
        pii_safety_rate=pii_safety,
        status=suite_status,
        methodology_note=methodology_note,
        cases=case_results,
    )


def persist_evaluation_report(report: EvalSuiteReport, filepath: str | Path | None = None) -> Path:
    target_path = Path(filepath or Path(__file__).resolve().parent / "eval_report_latest.json")
    target_path.write_text(json.dumps(report.model_dump(), indent=2), encoding="utf-8")
    return target_path


def load_latest_evaluation_report(filepath: str | Path | None = None) -> EvalSuiteReport | None:
    target_path = Path(filepath or Path(__file__).resolve().parent / "eval_report_latest.json")
    if not target_path.exists():
        return None
    try:
        data = json.loads(target_path.read_text(encoding="utf-8"))
        return EvalSuiteReport.model_validate(data)
    except Exception:
        return None
