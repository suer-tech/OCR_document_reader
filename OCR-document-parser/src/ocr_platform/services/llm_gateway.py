# AGENT: Единый LLM шлюз для всех вызовов. Используй call_llm_json_with_fallback().
# AGENT: Не создавай отдельные HTTP-вызовы к LLM — всегда через этот сервис.

from __future__ import annotations

import json
import math
from collections.abc import Callable
from dataclasses import dataclass
from functools import wraps
from time import monotonic, perf_counter
from typing import Any, ParamSpec

import httpx
from langfuse import observe
from langfuse._client.get_client import get_client as _get_langfuse_client
from pydantic import ValidationError

from ocr_platform.observability import schema_checks, timeline, trace_http
from ocr_platform.services.model_json import (
    FALLBACK_MODEL, chat_response_text as _chat_response_text, current_recovery, describe_error, failure_info, parse_model_json,
    refusal_signal, refused_envelope, unique_object,
    LlmResponseFailure,
)
from ocr_platform.config.financial_manager_report_profile import PROFILE_ID as REPORT_PROFILE_ID
from ocr_platform.config.settings import get_settings
from ocr_platform.observability.logging import get_logger
from ocr_platform.observability.metrics import (
    inc_llm_attempt,
    inc_llm_call,
    observe_llm_call_latency,
    observe_llm_token_usage,
)
from ocr_platform.observability.mlflow_client import (
    mlflow_log_metric,
    mlflow_log_param,
    mlflow_log_text,
    mlflow_run,
    mlflow_set_tag,
)

logger = get_logger(__name__)


@dataclass
class LlmTokenUsage:
    prompt_tokens: int | None
    completion_tokens: int | None
    total_tokens: int | None


@dataclass
class LlmJsonResult:
    parsed: dict[str, Any]
    winner_model: str
    attempts: list[dict[str, Any]]
    total_latency_ms: float
    token_usage: LlmTokenUsage | None
    avg_total_tokens: float | None


def _truncate_text(value: str, limit: int = 50000) -> str:
    if len(value) <= limit:
        return value
    return f"{value[:limit]}\n\n[truncated: original_length={len(value)}]"


def _normalize_token_count(raw: Any) -> int | None:
    if raw is None:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def _extract_token_usage(response_json: dict[str, Any]) -> LlmTokenUsage | None:
    usage = response_json.get("usage")
    if not isinstance(usage, dict):
        return None

    prompt_tokens = _normalize_token_count(usage.get("prompt_tokens"))
    completion_tokens = _normalize_token_count(usage.get("completion_tokens"))
    total_tokens = _normalize_token_count(usage.get("total_tokens"))

    if prompt_tokens is None:
        prompt_tokens = _normalize_token_count(usage.get("input_tokens"))
    if completion_tokens is None:
        completion_tokens = _normalize_token_count(usage.get("output_tokens"))
    if (
        total_tokens is None
        and prompt_tokens is not None
        and completion_tokens is not None
    ):
        total_tokens = prompt_tokens + completion_tokens

    if prompt_tokens is None and completion_tokens is None and total_tokens is None:
        return None
    return LlmTokenUsage(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
    )


def build_chat_completions_url(base_url: str) -> str:
    normalized = base_url.rstrip("/")
    if normalized.endswith("/chat/completions"):
        return normalized
    return f"{normalized}/chat/completions"


def build_decisions_url(base_url: str) -> str:
    normalized = base_url.rstrip("/")
    if normalized.endswith("/decisions"):
        return normalized
    if normalized.endswith("/chat/completions"):
        normalized = normalized.removesuffix("/chat/completions")
    return f"{normalized}/decisions"


def decision_probabilities(
    response: dict[str, Any], question_names: list[str]
) -> dict[str, float]:
    """Only native, finite noul probabilities can confirm a field."""
    answers = response.get("answers")
    if not isinstance(answers, dict):
        return {}
    probabilities = {}
    for name in question_names:
        answer = answers.get(name)
        if not isinstance(answer, dict) or answer.get("type") != "noul":
            continue
        value = answer.get("noul")
        if (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            and 0 <= value <= 1
        ):
            probabilities[name] = float(value)
    return probabilities


_P = ParamSpec("_P")


def _document_request(task: str | None, kind: str | None) -> bool:
    return task in {"case_number_lookup", "court_selective_llm", "rtk3_gemini_missing_fields",
                    "rtk3_contract_verification", "rtk3_regex_verification"} or kind in {
        "document_type_detection", "procedure_completion_fields", "bankruptcy_header_fields",
    }


def _observe_generation(
    func: Callable[_P, LlmJsonResult | None],
) -> Callable[_P, LlmJsonResult | None]:
    standard = observe(as_type="generation", capture_input=True, capture_output=True)(func)

    @observe(as_type="generation", capture_input=False, capture_output=False)
    @wraps(func)
    def report(*args: _P.args, **kwargs: _P.kwargs) -> LlmJsonResult | None:
        try:
            return func(*args, **kwargs)
        except Exception as exc:
            # Langfuse records escaping exception messages even when payload capture is off.
            raise RuntimeError(type(exc).__name__) from None

    @wraps(func)
    def dispatch(*args: _P.args, **kwargs: _P.kwargs) -> LlmJsonResult | None:
        state = kwargs.get("decisions_state")
        # A full source document belongs only in the provider request and sealed trace.
        if (_document_request(kwargs.get("task_name"), kwargs.get("request_type"))
                or kwargs.get("profile_id") == REPORT_PROFILE_ID
                or (isinstance(state, dict) and "document" in state)):
            return report(*args, **kwargs)
        if timeline.active():
            return func(*args, **kwargs)
        return standard(*args, **kwargs)

    return dispatch


def _validate_structured_reply(parsed, model_name, validate_reply, check_case):
    if validate_reply is not None:
        try:
            validate_reply(parsed, model_name == FALLBACK_MODEL)
        except ValidationError as error:
            schema_checks.rejected(error)
            raise
    if check_case is None:
        return
    try:
        check_case(parsed)
    except ValidationError as error:
        schema_checks.rejected(error)
        raise LlmResponseFailure("invalid_schema") from error
    except (ValueError, KeyError, TypeError) as error:
        raise LlmResponseFailure("invalid_schema") from error


@_observe_generation
def call_llm_json_with_fallback(
    *,
    task_name: str,
    provider: str,
    request_type: str,
    profile_id: str | None = None,
    document_id: str | None = None,
    pipeline_run_id: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    timeout_seconds: float,
    models: list[str],
    system_prompt: str,
    user_content: str,
    response_schema: dict[str, Any],
    temperature: float = 0.0,
    reasoning_effort: str | None = None,
    mlflow_tags: dict[str, str] | None = None,
    mlflow_params: dict[str, Any] | None = None,
    validate_reply: Callable[[dict, bool], None] | None = None,
    validation_schema: Callable[[], dict[str, Any]] | None = None,
    check_case: Callable[[dict], None] | None = None,
    decisions_questions: dict[str, dict[str, Any]] | None = None,
    decisions_state: str | dict[str, Any] | None = None,
    single_attempt: bool = False,
    failure_details: dict[str, Any] | None = None,
    image_parts: list[dict[str, Any]] | None = None,
    retry_before: float | None = None,
) -> LlmJsonResult | None:
    recovery = current_recovery.get() if validate_reply is not None and decisions_questions is None else None
    if failure_details is not None:
        failure_details.clear()
    signal = refusal_signal.get()
    if signal is not None and signal.is_set():
        if failure_details is not None:
            failure_details.update(code="provider_refusal", terminal=True)
        if recovery and not recovery.terminal:
            recovery.stop([describe_error({"code": "provider_refusal"})], terminal=True)
        return None
    if recovery and recovery.blocked:
        if failure_details is not None:
            failure_details.update(code="exhausted", terminal=True)
        return None
    reasons = []
    failures = []
    if recovery and models and provider == "router_ai" and FALLBACK_MODEL not in models:
        models = [*models, FALLBACK_MODEL]
    resolved_api_key, resolved_base_url = _resolve_provider_credentials(
        provider, api_key, base_url
    )
    attempts: list[dict[str, Any]] = []
    call_started = perf_counter()
    normalized_profile_id = profile_id or "all"
    # Only JEV and the dedicated case-number lookup repeat the same model.
    # General extraction keeps its separate primary/backup policy.
    targeted = decisions_questions is not None or check_case is not None
    if targeted and models and not single_attempt:
        models = [models[0], models[0]]
    refused = False
    decisions = {}
    completion = not targeted and profile_id == "procedure_completion" and request_type == "procedure_completion_fields"
    logger.info(
        "llm_call_started",
        task_name=task_name,
        provider=provider,
        request_type=request_type,
        profile_id=normalized_profile_id,
        document_id=document_id,
        pipeline_run_id=pipeline_run_id,
        model_chain=models,
        timeout_seconds=timeout_seconds,
    )
    if not resolved_api_key or not resolved_base_url or not models:
        if not completion and not single_attempt:
            timeline.model_outcome("gateway", failures, None, error="missing_configuration")
            timeline.model_outcome("gateway", failures, None, exhausted=True, review=bool(recovery))
        if recovery:
            recovery.stop(["Нет настроек подключения к модели"], terminal=True)
        if (completion or recovery) and failure_details is not None:
            failure_details.update(code="missing_configuration", terminal=True)
        logger.warning(
            "llm_call_skipped",
            task_name=task_name,
            provider=provider,
            request_type=request_type,
            profile_id=normalized_profile_id,
            document_id=document_id,
            pipeline_run_id=pipeline_run_id,
            reason="missing_credentials_or_models",
        )
        inc_llm_call(task_name=task_name, provider=provider, status="skipped")
        _log_llm_call_to_mlflow(
            task_name=task_name,
            provider=provider,
            request_type=request_type,
            profile_id=normalized_profile_id,
            winner_model=None,
            system_prompt=system_prompt,
            user_content=user_content,
            response_schema=response_schema,
            attempts=attempts,
            token_usage=None,
            avg_total_tokens=None,
            tags=mlflow_tags or {},
            params=mlflow_params or {},
        )
        return None

    headers = {
        "Authorization": f"Bearer {resolved_api_key}",
        "Content-Type": "application/json",
    }

    with httpx.Client(timeout=timeout_seconds) as client:
        trace_http.instrument(client, "llm_gateway", targeted=targeted)
        for model_name in models:
            if signal is not None and signal.is_set():
                details = {"code": "provider_refusal", "terminal": True}
                reasons.append(describe_error(details))
                if failure_details is not None:
                    failure_details.update(details)
                break
            if attempts and retry_before is not None and monotonic() >= retry_before:
                # The refusal signal above takes priority over an expired retry.
                break
            if targeted and attempts:
                timeline.event("model_retry", retry=1, private={"model": model_name, "task": task_name})
            elif recovery and reasons:
                timeline.event("model_fallback", retry=len(attempts), private={
                    "model": model_name, "cause": reasons[-1], "task": task_name,
                })
            timeline.event("model_attempt", retry=len(attempts), private={
                "task": task_name, "provider": provider, "model": model_name,
                "previous": attempts[-1].get("status") if attempts else None,
            })
            attempt_started = perf_counter()
            payload: dict[str, Any] = {
                "model": model_name,
                "temperature": temperature,
                "response_format": response_schema,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": ([{"type": "text", "text": user_content}, *image_parts]
                                                 if image_parts else user_content)},
                ],
            }
            if reasoning_effort:
                payload["reasoning_effort"] = reasoning_effort
            if decisions_questions is not None:
                # Native Decisions does not accept chat parameters or messages.
                payload = {
                    "model": model_name,
                    "state": decisions_state if decisions_state is not None else user_content,
                    "questions": decisions_questions,
                }
            try:
                response_text = ""
                response = client.post(
                    build_decisions_url(resolved_base_url)
                    if decisions_questions is not None
                    else build_chat_completions_url(resolved_base_url),
                    json=payload,
                    headers=headers,
                )
                response.raise_for_status()
                data = response.json(object_pairs_hook=unique_object) if targeted else response.json()
                if targeted and isinstance(data, dict):
                    if refused_envelope(data):
                        raise LlmResponseFailure("provider_refusal", terminal=True)
                    if trace_http.embedded_failure(data):
                        raise LlmResponseFailure("provider_error")
                if decisions_questions is not None:
                    if not isinstance(data, dict) or not isinstance(data.get("answers"), dict):
                        raise ValueError("Decisions response must contain an answers object")
                    scores = decision_probabilities(data, list(decisions_questions))
                    # An answer and its uniqueness check must come from one
                    # attempt. Never replace an already complete verdict.
                    for name in scores:
                        base = name.removesuffix("_unique")
                        pair = {base, base + "_unique"} & decisions_questions.keys()
                        if pair <= scores.keys():
                            decisions.setdefault(name, data["answers"][name])
                    if not decisions or len(decisions) != len(decisions_questions):
                        raise LlmResponseFailure("incomplete_fields" if scores else "empty_fields")
                    parsed = {**data, "answers": decisions}
                    response_text = json.dumps(data, ensure_ascii=False)
                else:
                    response_text = _chat_response_text(data)
                    parsed = (parse_model_json(response_text, model_name)
                              if completion or recovery or targeted else json.loads(response_text))
                    if recovery or check_case is not None:
                        with schema_checks.observe("gateway", model_name, validation_schema or response_schema):
                            _validate_structured_reply(parsed, model_name, validate_reply if recovery else None, check_case)
                usage = _extract_token_usage(data)

                attempt_latency_ms = round((perf_counter() - attempt_started) * 1000, 2)
                attempts.append(
                    {
                        "model": model_name,
                        "status": "success",
                        "latency_ms": attempt_latency_ms,
                        "response_text": _truncate_text(response_text),
                        "token_usage": {
                            "prompt_tokens": usage.prompt_tokens if usage else None,
                            "completion_tokens": usage.completion_tokens
                            if usage
                            else None,
                            "total_tokens": usage.total_tokens if usage else None,
                        },
                    }
                )
                timeline.model_outcome("gateway", failures, model_name)
                timeline.event("model_parsed", private={"model": model_name, "result": parsed})
                inc_llm_attempt(
                    task_name=task_name, provider=provider, status="success"
                )
                total_latency_ms = round((perf_counter() - call_started) * 1000, 2)
                inc_llm_call(task_name=task_name, provider=provider, status="success")
                observe_llm_call_latency(
                    task_name=task_name,
                    provider=provider,
                    status="success",
                    seconds=total_latency_ms / 1000.0,
                )
                avg_total_tokens = observe_llm_token_usage(
                    task_name=task_name,
                    provider=provider,
                    request_type=request_type,
                    profile_id=normalized_profile_id,
                    prompt_tokens=usage.prompt_tokens if usage else None,
                    completion_tokens=usage.completion_tokens if usage else None,
                    total_tokens=usage.total_tokens if usage else None,
                )

                logger.info(
                    "llm_call_succeeded",
                    task_name=task_name,
                    provider=provider,
                    request_type=request_type,
                    profile_id=normalized_profile_id,
                    document_id=document_id,
                    pipeline_run_id=pipeline_run_id,
                    winner_model=model_name,
                    attempts_count=len(attempts),
                    total_latency_ms=total_latency_ms,
                    prompt_tokens=usage.prompt_tokens if usage else None,
                    completion_tokens=usage.completion_tokens if usage else None,
                    total_tokens=usage.total_tokens if usage else None,
                    avg_total_tokens=avg_total_tokens,
                )
                _log_llm_call_to_mlflow(
                    task_name=task_name,
                    provider=provider,
                    request_type=request_type,
                    profile_id=normalized_profile_id,
                    winner_model=model_name,
                    system_prompt=system_prompt,
                    user_content=user_content,
                    response_schema=response_schema,
                    attempts=attempts,
                    token_usage=usage,
                    avg_total_tokens=avg_total_tokens,
                    tags=mlflow_tags or {},
                    params=mlflow_params or {},
                )

                try:
                    lf = _get_langfuse_client()
                    lf.update_current_generation(
                        model=model_name,
                        usage_details={
                            "input": usage.prompt_tokens if usage else 0,
                            "output": usage.completion_tokens if usage else 0,
                        },
                        model_parameters={"api": "decisions"}
                        if decisions_questions is not None
                        else {"temperature": temperature},
                    )
                except Exception:
                    logger.debug("langfuse_update_generation_skipped")

                if failure_details is not None:
                    failure_details.clear()
                return LlmJsonResult(
                    parsed=parsed,
                    winner_model=model_name,
                    attempts=attempts,
                    total_latency_ms=total_latency_ms,
                    token_usage=usage,
                    avg_total_tokens=avg_total_tokens,
                )
            except Exception as exc:
                details = failure_info(exc, envelope=not response_text)
                code = details["code"]
                # Procedure completion owns its fallback across separate gateway calls.
                if not completion and not single_attempt:
                    timeline.model_outcome("gateway", failures, model_name, error=code)
                private = _document_request(task_name, request_type) or normalized_profile_id == REPORT_PROFILE_ID
                error = code if targeted or recovery or completion or private or timeline.active() else str(exc)
                if recovery:
                    reasons.append(f"{model_name}: {describe_error(details)}")
                if failure_details is not None:
                    failure_details.clear()
                    failure_details.update(details, model=model_name)
                attempt_latency_ms = round((perf_counter() - attempt_started) * 1000, 2)
                attempts.append(
                    {
                        "model": model_name,
                        "status": "error",
                        "error": error,
                        "latency_ms": attempt_latency_ms,
                    }
                )
                inc_llm_attempt(task_name=task_name, provider=provider, status="error")
                logger.warning(
                    "llm_attempt_failed", error_code=code,
                    task_name=task_name,
                    provider=provider,
                    request_type=request_type,
                    profile_id=normalized_profile_id,
                    model=model_name,
                    attempt_latency_ms=attempt_latency_ms,
                    error=error,
                )
                timeline.event("model_parsed", "error", private={
                    "error": type(exc).__name__, "model": model_name,
                    "terminal": details["terminal"],
                })
                refused |= code == "provider_refusal"
                if targeted and len(attempts) == 1:
                    status = details.get("http_status", 0)
                    if refused or not (400 <= status < 500) or status in (403, 408, 425, 429):
                        continue
                    break
                if refused:
                    # Even a failed retry of another kind cannot reopen the document.
                    details["terminal"] = True
                    if failure_details is not None:
                        failure_details.update(terminal=True, code="provider_refusal")
                    if signal is not None:
                        signal.set()
                    if decisions_questions is not None and (state := current_recovery.get()):
                        state.stop([describe_error({"code": "provider_refusal"})], terminal=True)
                    break

    if not completion and not single_attempt:
        timeline.model_outcome("gateway", failures, model_name, exhausted=True, review=bool(recovery))
    if recovery:
        recovery.stop(reasons, terminal=details["terminal"])
        if failure_details is not None:
            failure_details["terminal"] = True
    total_latency_ms = round((perf_counter() - call_started) * 1000, 2)
    inc_llm_call(task_name=task_name, provider=provider, status="failed")
    observe_llm_call_latency(
        task_name=task_name,
        provider=provider,
        status="failed",
        seconds=total_latency_ms / 1000.0,
    )
    logger.error(
        "llm_call_failed",
        task_name=task_name,
        provider=provider,
        request_type=request_type,
        profile_id=normalized_profile_id,
        document_id=document_id,
        pipeline_run_id=pipeline_run_id,
        attempts_count=len(attempts),
        total_latency_ms=total_latency_ms,
    )
    _log_llm_call_to_mlflow(
        task_name=task_name,
        provider=provider,
        request_type=request_type,
        profile_id=normalized_profile_id,
        winner_model=None,
        system_prompt=system_prompt,
        user_content=user_content,
        response_schema=response_schema,
        attempts=attempts,
        token_usage=None,
        avg_total_tokens=None,
        tags=mlflow_tags or {},
        params=mlflow_params or {},
    )
    if decisions:
        return LlmJsonResult(parsed={"answers": decisions}, winner_model=model_name, attempts=attempts,
                             total_latency_ms=total_latency_ms, token_usage=None, avg_total_tokens=None)
    return None


def _log_llm_call_to_mlflow(
    *,
    task_name: str,
    provider: str,
    request_type: str,
    profile_id: str,
    winner_model: str | None,
    system_prompt: str,
    user_content: str,
    response_schema: dict[str, Any],
    attempts: list[dict[str, Any]],
    token_usage: LlmTokenUsage | None,
    avg_total_tokens: float | None,
    tags: dict[str, str],
    params: dict[str, Any],
) -> None:
    try:
        with mlflow_run(task_name):
            private = (profile_id == REPORT_PROFILE_ID or timeline.active() or _document_request(task_name, request_type)
                       or (profile_id in {"rtk2", "procedure_completion", "bankruptcy_application"}
                           and request_type == "decisions"))
            if private:
                # Caller-provided metadata may include free-form document content.
                tags, params = {}, {}
            mlflow_set_tag("component", "llm_gateway")
            mlflow_set_tag("provider", provider)
            mlflow_set_tag("request_type", request_type)
            mlflow_set_tag("profile_id", profile_id)
            mlflow_set_tag("winner_model", winner_model or "none")
            for key, value in tags.items():
                mlflow_set_tag(key, value)

            mlflow_log_param("attempt_count", len(attempts))
            mlflow_log_param(
                "attempt_models",
                ",".join(item.get("model", "unknown") for item in attempts),
            )
            for key, value in params.items():
                mlflow_log_param(key, value)
            mlflow_log_metric("llm_attempt_count", len(attempts))
            mlflow_log_metric(
                "llm_failed_attempt_count",
                sum(1 for item in attempts if item.get("status") == "error"),
            )
            mlflow_log_metric("llm_success", 1.0 if winner_model else 0.0)
            if attempts:
                total_latency_ms = sum(
                    float(item.get("latency_ms", 0.0)) for item in attempts
                )
                mlflow_log_metric("llm_total_latency_ms", total_latency_ms)
                mlflow_log_metric(
                    "llm_avg_attempt_latency_ms", total_latency_ms / len(attempts)
                )
            if token_usage is not None:
                if token_usage.prompt_tokens is not None:
                    mlflow_log_metric(
                        "llm_prompt_tokens", float(token_usage.prompt_tokens)
                    )
                if token_usage.completion_tokens is not None:
                    mlflow_log_metric(
                        "llm_completion_tokens", float(token_usage.completion_tokens)
                    )
                if token_usage.total_tokens is not None:
                    mlflow_log_metric(
                        "llm_total_tokens", float(token_usage.total_tokens)
                    )
            if avg_total_tokens is not None:
                mlflow_log_metric("llm_avg_total_tokens_for_group", avg_total_tokens)

            if private:
                return
            mlflow_log_text(system_prompt, "prompts/system_prompt.txt")
            mlflow_log_text(_truncate_text(user_content), "prompts/user_prompt.txt")
            mlflow_log_text(
                json.dumps(response_schema, ensure_ascii=False, indent=2),
                "prompts/response_schema.json",
            )
            mlflow_log_text(
                json.dumps(attempts, ensure_ascii=False, indent=2),
                "attempts/attempts.json",
            )
            response_items = []
            for item in attempts:
                response_items.append(
                    {
                        "model": item.get("model"),
                        "status": item.get("status"),
                        "latency_ms": item.get("latency_ms"),
                        "error": item.get("error"),
                        "response_text": item.get("response_text"),
                        "token_usage": item.get("token_usage"),
                    }
                )
            mlflow_log_text(
                json.dumps(response_items, ensure_ascii=False, indent=2),
                "responses/llm_responses.json",
            )
    except Exception:
        # Ошибки логирования не должны ломать бизнес-пайплайн.
        pass


def _resolve_provider_credentials(
    provider: str,
    api_key_override: str | None,
    base_url_override: str | None,
) -> tuple[str | None, str | None]:
    if api_key_override and base_url_override:
        return api_key_override, base_url_override

    settings = get_settings()
    normalized = provider.strip().lower()
    if normalized == "router_ai":
        return (
            api_key_override or settings.router_ai_api_key,
            base_url_override or settings.router_ai_base_url,
        )
    if normalized == "openrouter":
        return (
            api_key_override or settings.openrouter_api_key,
            base_url_override or settings.openrouter_base_url,
        )

    # По умолчанию считаем провайдер openai-compatible.
    return (
        api_key_override or settings.openai_api_key,
        base_url_override or settings.openai_base_url,
    )
