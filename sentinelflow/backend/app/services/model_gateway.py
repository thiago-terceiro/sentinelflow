from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Literal, Protocol, TypeVar, cast, runtime_checkable

from app.config import (
    DEFAULT_GEMINI_MODEL_NAME,
    DEFAULT_OPENAI_MODEL_NAME,
    GEMINI_OPENAI_COMPAT_BASE_URL,
    Settings,
)
from app.services.trace_safety import sanitize_for_external_llm, sanitize_for_telemetry
from pydantic import BaseModel, SecretStr

try:
    from langchain_openai import ChatOpenAI
except ImportError:  # pragma: no cover
    ChatOpenAI = None  # type: ignore[assignment,misc]

SchemaT = TypeVar("SchemaT", bound=BaseModel)
logger = logging.getLogger("sentinelflow.model_gateway")


def _as_mapping(value: object) -> dict[str, Any]:
    if isinstance(value, dict):
        value_dict = cast(dict[object, object], value)
        return {str(key): item for key, item in value_dict.items()}
    return {}


def _as_int(value: object) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    return 0


def _as_str(value: object, *, default: str) -> str:
    if isinstance(value, str):
        return value
    return default


def _extract_partial_delta_text(partial: object) -> str:
    if isinstance(partial, BaseModel):
        for attr in ("thought_process", "summary", "conclusion"):
            val = getattr(partial, attr, None)
            if isinstance(val, str) and val.strip():
                return val.strip()
        return ""
    if isinstance(partial, dict):
        parsed_obj = partial.get("parsed")
        if parsed_obj is not None:
            inner = _extract_partial_delta_text(parsed_obj)
            if inner:
                return inner
        for key in ("thought_process", "summary", "conclusion"):
            val = partial.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        raw_obj = partial.get("raw")
        content = getattr(raw_obj, "content", None)
        if isinstance(content, str) and content.strip():
            return content.strip()
    return ""


def _coerce_to_schema[SchemaT: BaseModel](
    candidate: object, schema: type[SchemaT]
) -> SchemaT | None:
    if isinstance(candidate, schema):
        return candidate
    if isinstance(candidate, dict):
        try:
            return schema.model_validate(candidate)
        except Exception:
            return None
    return None


class _StructuredInvoker(Protocol):
    async def ainvoke(self, input: object) -> object: ...


@runtime_checkable
class _AIMessageLike(Protocol):
    usage_metadata: object | None
    response_metadata: object | None
    content: object


FallbackReason = Literal[
    "provider_not_configured",
    "provider_timeout",
    "provider_error",
    "invalid_structured_output",
]


@dataclass(frozen=True, slots=True)
class LLMCallFailure:
    reason: FallbackReason
    provider: str
    configured_model: str
    attempts: int
    error_type: str | None = None
    error_message: str | None = None


@dataclass
class LLMCallResult[SchemaT: BaseModel]:
    value: SchemaT
    provider: str
    model_used: str
    deployment_id: str
    response_id: str | None
    prompt_template_id: str
    prompt_template_version: str
    prompt_template_sha256: str
    input_tokens: int
    output_tokens: int
    reasoning_tokens: int
    latency_ms: float
    prompt_text: str
    output_text: str
    reasoning_text: str | None
    attempts: int = 1


_last_llm_failure: ContextVar[LLMCallFailure | None] = ContextVar("_last_llm_failure", default=None)


def reset_last_llm_failure() -> None:
    _last_llm_failure.set(None)


def get_last_llm_failure() -> LLMCallFailure | None:
    return _last_llm_failure.get()


def _sanitize_provider_error(raw_error: str, *, api_key: str | None = None) -> str:
    cleaned = raw_error or ""
    if api_key:
        cleaned = cleaned.replace(api_key, "[REDACTED_API_KEY]")
    redacted, _ = sanitize_for_telemetry(cleaned)
    collapsed = " ".join(redacted.split())
    if len(collapsed) > 240:
        return f"{collapsed[:237]}..."
    return collapsed


def _classify_exception_reason(exc: Exception) -> FallbackReason:
    if (
        isinstance(exc, (TimeoutError, asyncio.TimeoutError))
        or "timeout" in type(exc).__name__.lower()
        or "timed out" in str(exc).lower()
    ):
        return "provider_timeout"
    return "provider_error"


@dataclass(slots=True)
class _GatewayRuntimeState:
    config_fingerprint: str
    verified: bool
    model_used: str | None
    last_error: str | None
    last_fallback_reason: FallbackReason | None


_runtime_gateway_state: _GatewayRuntimeState | None = None


def resolve_llm_provider(settings: Any) -> str:
    raw_provider = getattr(settings, "MODEL_PROVIDER", None)
    if isinstance(raw_provider, str) and raw_provider.strip():
        return raw_provider.strip()
    gemini_key = getattr(settings, "GEMINI_API_KEY", None)
    if isinstance(gemini_key, str) and gemini_key.strip():
        return "gemini"
    openai_key = getattr(settings, "OPENAI_API_KEY", None)
    if isinstance(openai_key, str) and openai_key.strip():
        return "openai_compatible"
    return "gemini"


def resolve_llm_api_key(settings: Any) -> str:
    raw_provider = getattr(settings, "MODEL_PROVIDER", None)
    provider = raw_provider.strip() if isinstance(raw_provider, str) else ""
    gemini_key = getattr(settings, "GEMINI_API_KEY", None)
    openai_key = getattr(settings, "OPENAI_API_KEY", None)
    if provider == "gemini":
        return gemini_key.strip() if isinstance(gemini_key, str) else ""
    if provider == "openai_compatible":
        return openai_key.strip() if isinstance(openai_key, str) else ""
    if isinstance(gemini_key, str) and gemini_key.strip():
        return gemini_key.strip()
    if isinstance(openai_key, str) and openai_key.strip():
        return openai_key.strip()
    return ""


def resolve_llm_base_url(settings: Any) -> str | None:
    raw_base_url = getattr(settings, "MODEL_BASE_URL", None)
    if isinstance(raw_base_url, str) and raw_base_url.strip():
        return raw_base_url.strip()
    if resolve_llm_provider(settings) == "gemini":
        return GEMINI_OPENAI_COMPAT_BASE_URL
    return None


def _resolve_configured_model_name(settings: Any) -> str:
    raw_model = getattr(settings, "MODEL_NAME", None)
    if isinstance(raw_model, str) and raw_model.strip():
        return raw_model.strip()
    return (
        DEFAULT_GEMINI_MODEL_NAME
        if resolve_llm_provider(settings) == "gemini"
        else DEFAULT_OPENAI_MODEL_NAME
    )


@lru_cache(maxsize=32)
def _derive_config_fingerprint(provider: str, model_name: str, base_url: str, api_key: str) -> str:
    material = f"{provider}|{model_name}|{base_url}|{api_key}".encode()
    return hashlib.pbkdf2_hmac(
        "sha256",
        material,
        b"sentinelflow-gateway-config-fp",
        100_000,
    ).hex()


def _config_fingerprint(settings: Any) -> str:
    provider = resolve_llm_provider(settings)
    model_name = _resolve_configured_model_name(settings)
    base_url = resolve_llm_base_url(settings) or ""
    api_key = resolve_llm_api_key(settings)
    return _derive_config_fingerprint(provider, model_name, base_url, api_key)


def reset_gateway_runtime_status() -> None:
    global _runtime_gateway_state
    _runtime_gateway_state = None


def _record_runtime_success(settings: Any, *, model_used: str) -> None:
    global _runtime_gateway_state
    _runtime_gateway_state = _GatewayRuntimeState(
        config_fingerprint=_config_fingerprint(settings),
        verified=True,
        model_used=model_used,
        last_error=None,
        last_fallback_reason=None,
    )


def _record_runtime_failure(settings: Any, *, failure: LLMCallFailure) -> None:
    global _runtime_gateway_state
    _runtime_gateway_state = _GatewayRuntimeState(
        config_fingerprint=_config_fingerprint(settings),
        verified=False,
        model_used=None,
        last_error=failure.error_message or failure.reason,
        last_fallback_reason=failure.reason,
    )


def get_gateway_runtime_status(settings: Any) -> dict[str, object]:
    provider = resolve_llm_provider(settings)
    api_key = resolve_llm_api_key(settings)
    configured_model = _resolve_configured_model_name(settings)
    llm_configured = bool(api_key and ChatOpenAI is not None)
    if not llm_configured:
        return {
            "llm_configured": False,
            "llm_verified": False,
            "execution_mode": "heuristic_fallback",
            "model_provider": provider,
            "model_name": "deterministic-heuristic",
            "configured_model_name": configured_model,
            "last_provider_error": None,
        }
    fingerprint = _config_fingerprint(settings)
    state = _runtime_gateway_state
    if state is None or state.config_fingerprint != fingerprint:
        return {
            "llm_configured": True,
            "llm_verified": False,
            "execution_mode": "configured_unverified",
            "model_provider": provider,
            "model_name": configured_model,
            "configured_model_name": configured_model,
            "last_provider_error": None,
        }
    if state.verified:
        return {
            "llm_configured": True,
            "llm_verified": True,
            "execution_mode": "live_llm",
            "model_provider": provider,
            "model_name": state.model_used or configured_model,
            "configured_model_name": configured_model,
            "last_provider_error": None,
        }
    return {
        "llm_configured": True,
        "llm_verified": False,
        "execution_mode": "heuristic_fallback",
        "model_provider": provider,
        "model_name": "deterministic-heuristic",
        "configured_model_name": configured_model,
        "last_provider_error": state.last_error,
    }


class ModelGateway:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    @property
    def enabled(self) -> bool:
        return bool(resolve_llm_api_key(self.settings) and ChatOpenAI is not None)

    async def generate_structured(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        schema: type[SchemaT],
        prompt_template_id: str,
        prompt_template_version: str,
        prompt_template_sha256: str,
        on_delta: Callable[[str], Awaitable[None]] | None = None,
    ) -> LLMCallResult[SchemaT] | None:
        reset_last_llm_failure()
        chat_openai_cls = ChatOpenAI
        api_key = resolve_llm_api_key(self.settings)
        provider = resolve_llm_provider(self.settings)
        base_url = resolve_llm_base_url(self.settings)
        if not self.enabled or chat_openai_cls is None or not api_key:
            _last_llm_failure.set(
                LLMCallFailure(
                    reason="provider_not_configured",
                    provider=provider,
                    configured_model=self.settings.MODEL_NAME,
                    attempts=0,
                )
            )
            return None
        model = chat_openai_cls(
            model=self.settings.MODEL_NAME,
            api_key=SecretStr(api_key),
            base_url=base_url,
            timeout=self.settings.MODEL_TIMEOUT_SECONDS,
        )
        model_any = cast(Any, model)
        structured = cast(
            _StructuredInvoker,
            model_any.with_structured_output(schema, include_raw=True),
        )
        safe_system_prompt, _ = sanitize_for_external_llm(system_prompt)
        safe_user_prompt, _ = sanitize_for_external_llm(user_prompt)
        messages: list[dict[str, str]] = [
            {"role": "system", "content": safe_system_prompt},
            {"role": "user", "content": safe_user_prompt},
        ]

        attempts = self.settings.MODEL_MAX_RETRIES + 1
        for attempt in range(attempts):
            start = time.monotonic()
            try:
                if on_delta is not None:
                    await on_delta(f"Streaming structured {schema.__name__} completion...")
                raw_result_candidate: object = None
                astream_fn = getattr(structured, "astream", None)
                if on_delta is not None and callable(astream_fn):
                    last_emit = 0.0
                    last_delta_text = ""
                    streamed_raw_msg: _AIMessageLike | None = None
                    streamed_parsed_candidate: object = None
                    stream_iter = cast(Any, astream_fn(messages))
                    if hasattr(stream_iter, "__aiter__"):
                        async for partial in stream_iter:
                            if isinstance(partial, schema):
                                streamed_parsed_candidate = partial
                            elif isinstance(partial, dict):
                                raw_chunk = partial.get("raw")
                                if isinstance(raw_chunk, _AIMessageLike):
                                    streamed_raw_msg = raw_chunk
                                if partial.get("parsed") is not None:
                                    streamed_parsed_candidate = partial.get("parsed")
                                elif (
                                    "parsed" not in partial
                                    and "raw" not in partial
                                    and "parsing_error" not in partial
                                ):
                                    streamed_parsed_candidate = partial
                            delta_text = _extract_partial_delta_text(partial)
                            safe_delta, _ = sanitize_for_telemetry(delta_text)
                            now_ts = time.monotonic()
                            if (
                                safe_delta
                                and safe_delta != last_delta_text
                                and (now_ts - last_emit) >= 0.04
                            ):
                                last_emit = now_ts
                                last_delta_text = safe_delta
                                await on_delta(safe_delta)
                        if last_delta_text:
                            await on_delta(last_delta_text)
                        coerced_stream = _coerce_to_schema(streamed_parsed_candidate, schema)
                        if coerced_stream is not None:
                            raw_result_candidate = {
                                "parsed": coerced_stream,
                                "raw": streamed_raw_msg,
                            }
                if raw_result_candidate is None:
                    raw_result_candidate = await structured.ainvoke(messages)
                if isinstance(raw_result_candidate, schema):
                    raw_result_candidate = {"parsed": raw_result_candidate, "raw": None}
                latency_ms = (time.monotonic() - start) * 1000.0
                if not isinstance(raw_result_candidate, dict):
                    failure = LLMCallFailure(
                        reason="invalid_structured_output",
                        provider=self.settings.MODEL_PROVIDER,
                        configured_model=self.settings.MODEL_NAME,
                        attempts=attempt + 1,
                        error_type="StructuredOutputError",
                        error_message="Provider response did not match required structured schema.",
                    )
                    _last_llm_failure.set(failure)
                    _record_runtime_failure(self.settings, failure=failure)
                    logger.warning(
                        "LLM structured output was invalid; using deterministic fallback.",
                        extra={
                            "event": "llm_call_failed",
                            "fallback_reason": failure.reason,
                            "provider": self.settings.MODEL_PROVIDER,
                            "model": self.settings.MODEL_NAME,
                            "deployment_id": self.settings.MODEL_DEPLOYMENT_ID,
                            "attempts": attempt + 1,
                            "error": failure.error_message,
                        },
                    )
                    return None
                raw_result: dict[str, object] = cast(dict[str, object], raw_result_candidate)

                parsed_candidate = raw_result.get("parsed")
                if (
                    parsed_candidate is None
                    and "parsed" not in raw_result
                    and "raw" not in raw_result
                ):
                    parsed_candidate = raw_result
                parsed = _coerce_to_schema(parsed_candidate, schema)
                if parsed is None:
                    parsing_error = raw_result.get("parsing_error")
                    err_type = (
                        type(parsing_error).__name__
                        if isinstance(parsing_error, Exception)
                        else "StructuredOutputError"
                    )
                    err_msg = (
                        _sanitize_provider_error(str(parsing_error), api_key=api_key)
                        if parsing_error is not None
                        else "Provider response did not match required structured schema."
                    )
                    failure = LLMCallFailure(
                        reason="invalid_structured_output",
                        provider=self.settings.MODEL_PROVIDER,
                        configured_model=self.settings.MODEL_NAME,
                        attempts=attempt + 1,
                        error_type=err_type,
                        error_message=err_msg,
                    )
                    _last_llm_failure.set(failure)
                    _record_runtime_failure(self.settings, failure=failure)
                    logger.warning(
                        "LLM structured output could not be parsed; using deterministic fallback.",
                        extra={
                            "event": "llm_call_failed",
                            "fallback_reason": failure.reason,
                            "provider": self.settings.MODEL_PROVIDER,
                            "model": self.settings.MODEL_NAME,
                            "deployment_id": self.settings.MODEL_DEPLOYMENT_ID,
                            "attempts": attempt + 1,
                            "error": err_msg,
                        },
                    )
                    return None

                ai_msg_candidate = raw_result.get("raw")
                ai_msg = ai_msg_candidate if isinstance(ai_msg_candidate, _AIMessageLike) else None

                usage = _as_mapping(ai_msg.usage_metadata if ai_msg is not None else None)
                token_details = _as_mapping(usage.get("output_token_details"))
                reasoning_tokens = _as_int(token_details.get("reasoning"))

                response_metadata = _as_mapping(
                    ai_msg.response_metadata if ai_msg is not None else None
                )
                response_id = response_metadata.get("id") or usage.get("response_id")
                model_used = _as_str(
                    response_metadata.get("model_name"),
                    default=self.settings.MODEL_NAME,
                )

                content = ai_msg.content if ai_msg is not None else ""
                output_text = content if isinstance(content, str) else str(content)
                if not output_text.strip():
                    output_text = parsed.model_dump_json()
                reasoning_value = response_metadata.get("reasoning")
                reasoning_text = reasoning_value if isinstance(reasoning_value, str) else None

                _record_runtime_success(self.settings, model_used=model_used)
                return LLMCallResult(
                    value=parsed,
                    provider=self.settings.MODEL_PROVIDER,
                    model_used=model_used,
                    deployment_id=self.settings.MODEL_DEPLOYMENT_ID,
                    response_id=str(response_id) if response_id is not None else None,
                    prompt_template_id=prompt_template_id,
                    prompt_template_version=prompt_template_version,
                    prompt_template_sha256=prompt_template_sha256,
                    input_tokens=_as_int(usage.get("input_tokens")),
                    output_tokens=_as_int(usage.get("output_tokens")),
                    reasoning_tokens=reasoning_tokens,
                    latency_ms=round(latency_ms, 1),
                    prompt_text=safe_user_prompt,
                    output_text=output_text,
                    reasoning_text=reasoning_text,
                    attempts=attempt + 1,
                )
            except Exception as exc:
                if attempt == attempts - 1:
                    reason = _classify_exception_reason(exc)
                    sanitized_err = _sanitize_provider_error(str(exc), api_key=api_key)
                    failure = LLMCallFailure(
                        reason=reason,
                        provider=self.settings.MODEL_PROVIDER,
                        configured_model=self.settings.MODEL_NAME,
                        attempts=attempts,
                        error_type=type(exc).__name__,
                        error_message=sanitized_err or type(exc).__name__,
                    )
                    _last_llm_failure.set(failure)
                    _record_runtime_failure(self.settings, failure=failure)
                    logger.warning(
                        "LLM call failed after retries; using deterministic fallback.",
                        extra={
                            "event": "llm_call_failed",
                            "fallback_reason": reason,
                            "provider": self.settings.MODEL_PROVIDER,
                            "model": self.settings.MODEL_NAME,
                            "deployment_id": self.settings.MODEL_DEPLOYMENT_ID,
                            "attempts": attempts,
                            "error": sanitized_err,
                        },
                    )
                    return None
                await asyncio.sleep(self.settings.MODEL_RETRY_BACKOFF_SECONDS * (2**attempt))
        return None

    def metadata(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "provider": resolve_llm_provider(self.settings),
            "model_name": self.settings.MODEL_NAME,
            "deployment_id": self.settings.MODEL_DEPLOYMENT_ID,
            "base_url": resolve_llm_base_url(self.settings),
            "timeout_seconds": self.settings.MODEL_TIMEOUT_SECONDS,
            "max_retries": self.settings.MODEL_MAX_RETRIES,
        }
