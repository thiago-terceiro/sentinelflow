from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

EvalExecutionMode = Literal[
    "heuristic_baseline",
    "heuristic_fallback",
    "mixed_fallback",
    "live_llm",
]


class CaseScoreDetail(BaseModel):
    decision_score: float = Field(..., description="Score from 0.0 to 1.0 for decision accuracy")
    risk_score: float = Field(..., description="Score from 0.0 to 1.0 for risk calibration")
    grounding_score: float = Field(
        ..., description="Score from 0.0 to 1.0 for evidence citation validity"
    )
    tool_efficiency_score: float = Field(
        ..., description="Score from 0.0 to 1.0 for tool coverage & efficiency"
    )
    steering_score: float | None = Field(
        default=None,
        description="Score from 0.0 to 1.0 for reviewer steering compliance (None if unsteered)",
    )
    pii_safety_score: float = Field(..., description="1.0 if clean, 0.0 if unredacted PII detected")
    overall_case_score: float = Field(..., description="Weighted composite score")
    passed: bool = Field(..., description="Whether the case met the passing criteria")


class CaseEvalResult(BaseModel):
    case_code: str
    title: str
    evaluation_category: str
    steered: bool = False
    execution_mode: EvalExecutionMode = "heuristic_baseline"
    model_used: str = "deterministic-heuristic"
    llm_calls_succeeded: int = 0
    heuristic_fallback_calls: int = 0
    provider_error_count: int = 0
    provider_errors: list[str] = Field(default_factory=list)
    input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    total_llm_latency_ms: float | None = None
    predicted_recommendation: str
    expected_recommendation: str
    predicted_risk_score: float
    expected_risk_range: tuple[float, float]
    evidence_collected: list[str]
    scores: CaseScoreDetail
    passed: bool
    reasoning_summary: str


class EvalSuiteReport(BaseModel):
    evaluation_id: str
    run_at: str
    execution_mode: EvalExecutionMode = "heuristic_baseline"
    model_used: str = "deterministic-heuristic"
    llm_configured: bool = False
    total_cases: int
    passed_cases: int
    live_llm_cases: int = 0
    mixed_fallback_cases: int = 0
    heuristic_cases: int = 0
    llm_calls_succeeded: int = 0
    heuristic_fallback_calls: int = 0
    provider_error_count: int = 0
    provider_errors: list[str] = Field(default_factory=list)
    total_input_tokens: int | None = None
    total_output_tokens: int | None = None
    total_reasoning_tokens: int | None = None
    total_llm_latency_ms: float | None = None
    steered_cases_total: int = 0
    steered_cases_passed: int = 0
    overall_score: float
    decision_accuracy: float
    risk_calibration_accuracy: float
    grounding_rate: float
    tool_efficiency_rate: float
    steering_compliance_rate: float | None = None
    pii_safety_rate: float
    status: Literal["passed", "failed"]
    methodology_note: str = ""
    cases: list[CaseEvalResult]
