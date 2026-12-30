from __future__ import annotations

import json
from collections.abc import Awaitable, Callable

from app.graph.prompts import evidence_synthesis, final_recommendation, investigator_system
from app.schemas.investigation import (
    ComplianceFinding,
    InvestigationHypothesis,
    InvestigationReport,
    Recommendation,
    RiskAssessment,
)
from app.services.model_gateway import LLMCallResult, ModelGateway, reset_last_llm_failure
from app.services.trace_safety import sanitize_structured_payload, sha256_text, wrap_untrusted_xml
from pydantic import BaseModel

PROMPT_TEMPLATE_ID = "synthesis_recommendation"
PROMPT_TEMPLATE_VERSION = "2026-09-02"
PROMPT_TEMPLATE_SHA256 = sha256_text(
    f"{investigator_system}\n{evidence_synthesis}\n{final_recommendation}"
)


class SynthesisOutput(BaseModel):
    conclusion: str
    recommendation: Recommendation
    confidence: float


class SynthesizerAgent:
    def __init__(self, gateway: ModelGateway) -> None:
        self.gateway = gateway

    async def build_report(
        self,
        *,
        hypotheses: list[InvestigationHypothesis],
        risk: RiskAssessment,
        compliance: list[ComplianceFinding],
        evidence_ids: list[str],
        unresolved_questions: list[str],
        on_delta: Callable[[str], Awaitable[None]] | None = None,
    ) -> tuple[InvestigationReport, LLMCallResult[SynthesisOutput] | None]:
        serialized_hypotheses = [item.model_dump(mode="json") for item in hypotheses]
        safe_hyps, _ = sanitize_structured_payload(serialized_hypotheses, context="external_llm")
        sanitized_hyps = json.dumps(safe_hyps, indent=2, default=str)
        safe_questions, _ = sanitize_structured_payload(
            unresolved_questions, context="external_llm"
        )
        sanitized_questions = json.dumps(safe_questions, default=str)
        safe_risk, _ = sanitize_structured_payload(
            risk.model_dump(mode="json"), context="external_llm"
        )
        sanitized_risk = json.dumps(safe_risk, indent=2, default=str)
        safe_compliance, _ = sanitize_structured_payload(
            [item.model_dump(mode="json") for item in compliance],
            context="external_llm",
        )
        sanitized_compliance = json.dumps(safe_compliance, default=str)
        prompt = (
            f"Hypotheses ({len(hypotheses)}):\n"
            f"{wrap_untrusted_xml('untrusted_hypotheses_payload', sanitized_hyps)}\n"
            f"Available Evidence IDs: {json.dumps(evidence_ids)}\n"
            "Unresolved Questions:\n"
            f"{wrap_untrusted_xml('untrusted_unresolved_questions', sanitized_questions)}\n"
            "Risk Assessment:\n"
            f"{wrap_untrusted_xml('untrusted_risk_assessment', sanitized_risk)}\n"
            "Compliance Findings:\n"
            f"{wrap_untrusted_xml('untrusted_compliance_findings', sanitized_compliance)}"
        )
        reset_last_llm_failure()
        llm_result = await self.gateway.generate_structured(
            system_prompt=investigator_system,
            user_prompt=f"{evidence_synthesis}\n{final_recommendation}\n\n{prompt}",
            schema=SynthesisOutput,
            prompt_template_id=PROMPT_TEMPLATE_ID,
            prompt_template_version=PROMPT_TEMPLATE_VERSION,
            prompt_template_sha256=PROMPT_TEMPLATE_SHA256,
            on_delta=on_delta,
        )
        llm_meta: LLMCallResult[SynthesisOutput] | None = None
        if llm_result is None:
            recommendation: Recommendation
            if risk.score >= 0.65 or risk.threshold_triggered:
                recommendation = "deny"
            elif risk.score >= 0.40:
                recommendation = "escalate"
            else:
                recommendation = "approve"
            if unresolved_questions:
                recommendation = "escalate" if recommendation == "approve" else recommendation
            conclusion = (
                "Evidence supports approval."
                if recommendation == "approve"
                else (
                    "Evidence indicates elevated risk requiring denial."
                    if recommendation == "deny"
                    else "Evidence requires further escalation and scrutiny."
                )
            )
            confidence = min(0.92, max(0.35, risk.score))
            if on_delta is not None:
                await on_delta(
                    f"Synthesized deterministic heuristic recommendation: {recommendation.upper()} "
                    f"({int(confidence * 100)}% confidence)"
                )
            llm_meta = None
        else:
            recommendation = llm_result.value.recommendation
            conclusion = llm_result.value.conclusion
            confidence = llm_result.value.confidence
            llm_meta = llm_result
        return InvestigationReport(
            conclusion=conclusion,
            recommendation=recommendation,
            confidence=confidence,
            hypotheses=hypotheses,
            risk_factors=risk.factors,
            evidence_ids=evidence_ids,
            unresolved_questions=unresolved_questions,
            compliance_findings=[item.rule_id for item in compliance if not item.passed],
        ), llm_meta
