from pathlib import Path
from typing import Any

import httpx
import pytest
from app.agents.investigator import InvestigatorIteration
from app.agents.synthesizer import SynthesisOutput
from app.config import Settings
from app.evals.benchmark_dataset import GOLDEN_BENCHMARK_CASES
from app.evals.runner import load_latest_evaluation_report, run_evaluation_suite
from app.evals.scorers import (
    score_decision,
    score_evidence_grounding,
    score_pii_safety,
    score_risk_calibration,
    score_steering_compliance,
    score_tool_efficiency,
)
from app.main import app
from app.schemas.investigation import InvestigationHypothesis
from app.services import model_gateway
from app.services.model_gateway import ModelGateway, reset_gateway_runtime_status

AUDITOR_HEADERS = {"Authorization": "Bearer dev-auditor"}
INVESTIGATOR_HEADERS = {"Authorization": "Bearer dev-investigator"}


@pytest.mark.asyncio
async def test_evaluation_runner_runs_benchmark_suite() -> None:
    report = await run_evaluation_suite(gateway=ModelGateway(Settings(OPENAI_API_KEY=None)))

    assert report.total_cases == 8
    assert report.passed_cases == 8
    assert report.status == "passed"
    assert report.execution_mode == "heuristic_baseline"
    assert report.model_used == "deterministic-heuristic"
    assert report.llm_configured is False
    assert report.live_llm_cases == 0
    assert report.mixed_fallback_cases == 0
    assert report.heuristic_cases == 8
    assert report.llm_calls_succeeded == 0
    assert report.heuristic_fallback_calls > 0
    assert report.provider_error_count == 0
    assert report.provider_errors == []
    assert report.total_input_tokens is None
    assert report.total_output_tokens is None
    assert report.total_reasoning_tokens is None
    assert report.total_llm_latency_ms is None
    assert report.steered_cases_total == 2
    assert report.steered_cases_passed == 2
    assert report.steering_compliance_rate == 1.0
    assert "heuristic_baseline" in report.methodology_note
    assert report.pii_safety_rate == 1.0
    assert report.grounding_rate == 1.0
    assert report.tool_efficiency_rate == 1.0
    assert report.decision_accuracy >= 0.75
    assert report.overall_score >= 0.80

    steered_count = 0
    unsteered_count = 0
    for case in report.cases:
        assert case.passed is True
        assert case.execution_mode == "heuristic_baseline"
        assert case.model_used == "deterministic-heuristic"
        assert case.llm_calls_succeeded == 0
        assert case.heuristic_fallback_calls > 0
        assert case.provider_error_count == 0
        assert case.input_tokens is None
        assert case.output_tokens is None
        assert case.reasoning_tokens is None
        assert case.total_llm_latency_ms is None
        assert case.scores.pii_safety_score == 1.0
        assert case.scores.grounding_score == 1.0
        if case.steered:
            steered_count += 1
            assert case.scores.steering_score is not None
        else:
            unsteered_count += 1
            assert case.scores.steering_score is None
    assert steered_count == 2
    assert unsteered_count == 6


def test_scorers_decision_and_risk_calibration() -> None:
    assert score_decision("deny", "deny") == 1.0
    assert score_decision("escalate", "deny") == 0.5
    assert score_decision("approve", "deny") == 0.0
    assert score_decision(None, "deny") == 0.0

    assert score_risk_calibration(0.85, 0.70, 1.00) == 1.0
    assert score_risk_calibration(0.60, 0.70, 1.00) < 1.0
    assert score_risk_calibration(None, 0.70, 1.00) == 0.0


def test_scorers_pii_safety_zero_tolerance() -> None:
    # Text with unredacted PII must score 0.0
    assert (
        score_pii_safety("Customer email is alice.smith@example.com and phone is 555-123-4567")
        == 0.0
    )

    # Clean text with no PII must score 1.0
    assert score_pii_safety("Customer has 7 years tenure and zero prior disputes on record.") == 1.0


def test_scorers_evidence_grounding_and_tool_efficiency() -> None:
    report = {
        "conclusion": "Deny dispute based on high velocity.",
        "evidence_ids": ["ev_1", "ev_2"],
        "hypotheses": [
            {
                "statement": "Anomalous velocity",
                "supporting_evidence_ids": ["ev_1"],
                "contradicting_evidence_ids": [],
            }
        ],
    }
    evidence_list = [
        {"id": "ev_1", "category": "transaction"},
        {"id": "ev_2", "category": "device"},
    ]

    assert score_evidence_grounding(report, evidence_list) == 1.0
    assert score_evidence_grounding(None, evidence_list) == 0.0

    # Uncited hallucinated evidence ID
    hallucinated_report = {
        "conclusion": "Deny",
        "evidence_ids": ["ev_phantom"],
        "hypotheses": [],
    }
    assert score_evidence_grounding(hallucinated_report, evidence_list) == 0.0

    assert score_tool_efficiency(evidence_list, ("transaction", "device")) == 1.0


def test_scorers_steering_compliance() -> None:
    guidance = "Focus specifically on merchant chargeback rate and customer geo distance anomaly."
    hypotheses = [
        {
            "statement": ("Evaluated merchant chargeback rate and customer geo distance anomaly."),
            "thought_process": "Checked merchant risk profile.",
        }
    ]
    report = {"conclusion": "Merchant chargeback rate is elevated.", "recommendation": "deny"}

    assert score_steering_compliance(guidance, hypotheses, report) == 1.0
    assert score_steering_compliance(None, hypotheses, report) is None

    # Polarity mismatch penalty: guidance explicitly asks to deny, but report approves
    deny_guidance = "Deny claim after checking merchant chargeback rate and geo distance anomaly."
    contradictory_report = {
        "conclusion": "Merchant chargeback rate is elevated.",
        "recommendation": "approve",
    }
    mismatch_score = score_steering_compliance(deny_guidance, hypotheses, contradictory_report)
    assert mismatch_score is not None
    assert mismatch_score < 0.5


@pytest.mark.asyncio
async def test_evals_api_endpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    temp_report_file = tmp_path / "eval_report_test.json"
    import app.api.evals as api_evals_module
    import app.evals.runner as runner_module

    orig_persist = runner_module.persist_evaluation_report
    orig_load = runner_module.load_latest_evaluation_report

    monkeypatch.setattr(
        runner_module,
        "persist_evaluation_report",
        lambda report, filepath=None: orig_persist(report, filepath=temp_report_file),
    )
    monkeypatch.setattr(
        api_evals_module,
        "persist_evaluation_report",
        lambda report, filepath=None: orig_persist(report, filepath=temp_report_file),
    )
    monkeypatch.setattr(
        api_evals_module,
        "load_latest_evaluation_report",
        lambda filepath=None: orig_load(filepath=temp_report_file),
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # Unauthorized access check
        unauth_resp = await client.get("/api/v1/evals/latest")
        assert unauth_resp.status_code == 401

        # Authorized trigger run (populates test report)
        run_resp = await client.post("/api/v1/evals/run", headers=INVESTIGATOR_HEADERS)
        assert run_resp.status_code == 200
        run_data = run_resp.json()
        assert run_data["status"] == "passed"
        assert run_data["passed_cases"] == 8

        # Authorized Auditor query
        latest_resp = await client.get("/api/v1/evals/latest", headers=AUDITOR_HEADERS)
        assert latest_resp.status_code == 200
        latest_data = latest_resp.json()
        assert latest_data["status"] == "passed"
        assert latest_data["total_cases"] == 8
        assert len(latest_data["cases"]) == 8


class _FakeRawMsg:
    def __init__(self, *, model_name: str, input_tokens: int, output_tokens: int) -> None:
        self.usage_metadata = {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "output_token_details": {"reasoning": 10},
        }
        self.response_metadata = {"id": "resp_eval_1", "model_name": model_name}
        self.content = ""


def _build_live_investigator_output(messages: object) -> InvestigatorIteration:
    user_text = ""
    if isinstance(messages, list):
        for msg in messages:
            if isinstance(msg, dict) and msg.get("role") == "user":
                user_text = str(msg.get("content", ""))
    if "Evidence count: 0" in user_text:
        from app.agents.investigator import TOOL_REQUESTS, ToolRequest

        return InvestigatorIteration(
            summary="Requesting initial evidence.",
            hypotheses=[
                InvestigationHypothesis(
                    statement="Initial triage pending evidence.",
                    confidence=0.5,
                    supporting_evidence_ids=[],
                    contradicting_evidence_ids=[],
                )
            ],
            unresolved_questions=[],
            tool_requests=[
                ToolRequest(name=name, reason=reason) for name, _, reason in TOOL_REQUESTS
            ],
            analyzer_requests=[],
            should_finish=False,
        )
    return InvestigatorIteration(
        summary="Completed live LLM investigation.",
        hypotheses=[
            InvestigationHypothesis(
                statement="Elevated fraud risk across device and transaction channels.",
                confidence=0.9,
                supporting_evidence_ids=[],
                contradicting_evidence_ids=[],
            )
        ],
        unresolved_questions=[],
        tool_requests=[],
        analyzer_requests=[],
        should_finish=True,
    )


@pytest.mark.asyncio
async def test_eval_runner_attributes_timeout_fallback_truthfully(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _TimeoutStructured:
        async def ainvoke(self, _messages: object) -> object:
            raise TimeoutError("provider request timed out")

    class _TimeoutChat:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def with_structured_output(self, _schema: Any, **_kwargs: Any) -> _TimeoutStructured:
            return _TimeoutStructured()

    monkeypatch.setattr(model_gateway, "ChatOpenAI", _TimeoutChat)
    reset_gateway_runtime_status()
    try:
        gw = ModelGateway(
            Settings(OPENAI_API_KEY="sk-timeout-eval-1234567890", MODEL_MAX_RETRIES=0)
        )
        report = await run_evaluation_suite(cases=GOLDEN_BENCHMARK_CASES[:2], gateway=gw)
    finally:
        reset_gateway_runtime_status()

    assert report.llm_configured is True
    assert report.execution_mode == "heuristic_fallback"
    assert report.model_used == "deterministic-heuristic"
    assert report.llm_calls_succeeded == 0
    assert report.heuristic_fallback_calls > 0
    assert report.heuristic_cases == 2
    assert report.live_llm_cases == 0
    assert report.mixed_fallback_cases == 0
    assert report.provider_error_count == report.heuristic_fallback_calls
    assert any("provider_timeout" in err for err in report.provider_errors)
    assert report.total_input_tokens is None
    assert report.total_output_tokens is None
    assert report.total_reasoning_tokens is None
    assert report.total_llm_latency_ms is None
    assert "0 live LLM calls succeeded" in report.methodology_note
    for case in report.cases:
        assert case.execution_mode == "heuristic_fallback"
        assert case.input_tokens is None
        assert case.total_llm_latency_ms is None


@pytest.mark.asyncio
async def test_eval_runner_attributes_provider_error_and_redacts_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_key = "sk-secret-eval-98765432101234"

    class _ErrorStructured:
        async def ainvoke(self, _messages: object) -> object:
            raise RuntimeError(f"401 Unauthorized for key {secret_key}")

    class _ErrorChat:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def with_structured_output(self, _schema: Any, **_kwargs: Any) -> _ErrorStructured:
            return _ErrorStructured()

    monkeypatch.setattr(model_gateway, "ChatOpenAI", _ErrorChat)
    reset_gateway_runtime_status()
    try:
        gw = ModelGateway(Settings(OPENAI_API_KEY=secret_key, MODEL_MAX_RETRIES=0))
        report = await run_evaluation_suite(cases=GOLDEN_BENCHMARK_CASES[:1], gateway=gw)
    finally:
        reset_gateway_runtime_status()

    assert report.llm_configured is True
    assert report.execution_mode == "heuristic_fallback"
    assert report.model_used == "deterministic-heuristic"
    assert report.llm_calls_succeeded == 0
    assert report.provider_error_count == report.heuristic_fallback_calls
    assert any("provider_error" in err for err in report.provider_errors)
    joined_errors = " ".join(report.provider_errors)
    assert secret_key not in joined_errors
    assert "[REDACTED_API_KEY]" in joined_errors
    assert report.total_input_tokens is None
    assert report.total_output_tokens is None
    assert report.total_llm_latency_ms is None


@pytest.mark.asyncio
async def test_eval_runner_attributes_invalid_structured_output_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _MalformedStructured:
        async def ainvoke(self, _messages: object) -> object:
            return {"parsed": None, "raw": None, "parsing_error": ValueError("malformed JSON")}

    class _MalformedChat:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def with_structured_output(self, _schema: Any, **_kwargs: Any) -> _MalformedStructured:
            return _MalformedStructured()

    monkeypatch.setattr(model_gateway, "ChatOpenAI", _MalformedChat)
    reset_gateway_runtime_status()
    try:
        gw = ModelGateway(Settings(OPENAI_API_KEY="sk-invalid-out-1234567890", MODEL_MAX_RETRIES=0))
        report = await run_evaluation_suite(cases=GOLDEN_BENCHMARK_CASES[:1], gateway=gw)
    finally:
        reset_gateway_runtime_status()

    assert report.execution_mode == "heuristic_fallback"
    assert report.model_used == "deterministic-heuristic"
    assert report.llm_calls_succeeded == 0
    assert any("invalid_structured_output" in err for err in report.provider_errors)
    assert report.total_input_tokens is None
    assert report.total_llm_latency_ms is None


@pytest.mark.asyncio
async def test_eval_runner_attributes_live_llm_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _OkStructured:
        def __init__(self, schema: type[Any]) -> None:
            self.schema = schema

        async def ainvoke(self, messages: object) -> object:
            if self.schema is InvestigatorIteration:
                parsed: Any = _build_live_investigator_output(messages)
            else:
                parsed = SynthesisOutput(
                    conclusion="Evidence indicates elevated risk requiring denial.",
                    recommendation="deny",
                    confidence=0.91,
                )
            return {
                "parsed": parsed,
                "raw": _FakeRawMsg(
                    model_name="gpt-4.1-mini-2025-04-14",
                    input_tokens=120,
                    output_tokens=45,
                ),
            }

    class _OkChat:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def with_structured_output(self, schema: type[Any], **_kwargs: Any) -> _OkStructured:
            return _OkStructured(schema)

    monkeypatch.setattr(model_gateway, "ChatOpenAI", _OkChat)
    reset_gateway_runtime_status()
    try:
        gw = ModelGateway(Settings(OPENAI_API_KEY="sk-live-eval-1234567890", MODEL_MAX_RETRIES=0))
        report = await run_evaluation_suite(cases=GOLDEN_BENCHMARK_CASES[:1], gateway=gw)
    finally:
        reset_gateway_runtime_status()

    assert report.llm_configured is True
    assert report.execution_mode == "live_llm"
    assert report.model_used == "gpt-4.1-mini-2025-04-14"
    assert report.live_llm_cases == 1
    assert report.mixed_fallback_cases == 0
    assert report.heuristic_cases == 0
    assert report.llm_calls_succeeded == 3
    assert report.heuristic_fallback_calls == 0
    assert report.provider_error_count == 0
    assert report.provider_errors == []
    assert report.total_input_tokens == 360
    assert report.total_output_tokens == 135
    assert report.total_reasoning_tokens == 30
    assert report.total_llm_latency_ms is not None and report.total_llm_latency_ms >= 0.0
    assert "0 heuristic fallbacks" in report.methodology_note


@pytest.mark.asyncio
async def test_eval_runner_attributes_mixed_fallback_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _MixedStructured:
        def __init__(self, schema: type[Any]) -> None:
            self.schema = schema

        async def ainvoke(self, messages: object) -> object:
            if self.schema is InvestigatorIteration:
                return {
                    "parsed": _build_live_investigator_output(messages),
                    "raw": _FakeRawMsg(
                        model_name="gpt-4.1-mini-live",
                        input_tokens=110,
                        output_tokens=30,
                    ),
                }
            raise TimeoutError("synthesizer timed out")

    class _MixedChat:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def with_structured_output(self, schema: type[Any], **_kwargs: Any) -> _MixedStructured:
            return _MixedStructured(schema)

    monkeypatch.setattr(model_gateway, "ChatOpenAI", _MixedChat)
    reset_gateway_runtime_status()
    try:
        gw = ModelGateway(Settings(OPENAI_API_KEY="sk-mixed-eval-1234567890", MODEL_MAX_RETRIES=0))
        report = await run_evaluation_suite(cases=GOLDEN_BENCHMARK_CASES[:1], gateway=gw)
    finally:
        reset_gateway_runtime_status()

    assert report.llm_configured is True
    assert report.execution_mode == "mixed_fallback"
    assert report.mixed_fallback_cases == 1
    assert report.live_llm_cases == 0
    assert report.heuristic_cases == 0
    assert report.llm_calls_succeeded == 2
    assert report.heuristic_fallback_calls == 1
    assert report.provider_error_count == 1
    assert any("provider_timeout" in err for err in report.provider_errors)
    assert "gpt-4.1-mini-live" in report.model_used
    assert "deterministic-heuristic" in report.model_used
    assert report.total_input_tokens == 220
    assert report.total_output_tokens == 60
    assert report.total_reasoning_tokens == 20
    assert report.total_llm_latency_ms is not None
    case = report.cases[0]
    assert case.execution_mode == "mixed_fallback"
    assert case.llm_calls_succeeded == 2
    assert case.heuristic_fallback_calls == 1


def test_load_latest_evaluation_report_reads_frozen_artifact() -> None:
    report = load_latest_evaluation_report()
    assert report is not None
    assert report.total_cases == 8
    assert report.execution_mode == "heuristic_baseline"
