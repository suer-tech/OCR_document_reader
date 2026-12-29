"""Local JSON recovery and safe diagnostics shared by document extraction adapters."""

from __future__ import annotations

import json
import re
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from threading import Event
from typing import Any

import httpx
from pydantic import TypeAdapter, ValidationError

from ocr_platform.observability import schema_checks, timeline
from ocr_platform.services.field_retries import empty_value

FALLBACK_MODEL = "deepseek/deepseek-v4.1-flash-1214"


class LlmResponseFailure(ValueError):
    """A provider reply is not a field extraction or a finding of absence."""

    def __init__(self, code: str, *, terminal: bool = False):
        super().__init__(code)
        self.code = code
        self.terminal = terminal


def _check_finish(refusal, finish, native) -> None:
    if refusal or _is_refusal(finish) or _is_refusal(native):
        raise LlmResponseFailure("provider_refusal", terminal=True)
    if finish == "length":
        raise LlmResponseFailure("truncated_response")


def _is_refusal(error: Any) -> bool:
    # Only use machine-readable provider codes. Never forward provider messages.
    codes = ("content_filter", "refusal", "content_policy_violation")
    if isinstance(error, dict):
        return error.get("code") in codes or error.get("type") in codes
    return error in codes


def chat_response_text(data: Any) -> str:
    if not isinstance(data, dict):
        raise LlmResponseFailure("invalid_response")
    _check_finish(refused_envelope(data), None, None)
    if data.get("error"):
        raise LlmResponseFailure("provider_error")
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise LlmResponseFailure("empty_choices")
    choice = choices[0]
    message = choice.get("message") or {}
    _check_finish(None, choice.get("finish_reason"), choice.get("native_finish_reason"))

    if not isinstance(message, dict):
        raise LlmResponseFailure("invalid_message")
    content = message.get("content")
    if not isinstance(content, str) or not content.strip():
        raise LlmResponseFailure("empty_content")
    return content


def unique_object(pairs: list[tuple[str, Any]]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise LlmResponseFailure("duplicate_key")
    return obj


def _contains_nul(value: Any) -> bool:
    if isinstance(value, dict):
        return any("\x00" in key or _contains_nul(item) for key, item in value.items())
    if isinstance(value, list):
        return any(_contains_nul(item) for item in value)
    return isinstance(value, str) and "\x00" in value


def parse_model_json(text: str, model: str) -> dict:
    """Only edit separators at parser-reported positions. Never complete values or quotes."""
    fenced = re.fullmatch(r"\s*```(?:json)?\s*(\{.*\})\s*```\s*", text, re.IGNORECASE | re.DOTALL)
    if fenced:
        text = fenced[1]
    edits = []
    while True:
        try:
            parsed = json.loads(text, object_pairs_hook=unique_object)
            break
        except json.JSONDecodeError as exc:
            pos = exc.pos
            left, right = text[:pos].rstrip(), text[pos:]
            edits.append({"line": exc.lineno, "column": exc.colno})
            if len(edits) <= 3:
                if exc.msg == "Expecting ',' delimiter" and re.match(r'"[a-z_][a-z_0-9]*"\s*:', right):
                    text = text[:pos] + "," + right
                    continue
                if right.startswith(("}", "]")) and left.endswith(",") and not left[:-1].rstrip().endswith(("{", "[")):
                    text = left[:-1] + right
                    continue
            timeline.event("json_repair", "error", private={"model": model, "positions": edits})
            raise
    if edits or fenced:
        timeline.event("json_repair", count=len(edits), private={
            "model": model, "positions": edits, "fenced": bool(fenced),
        })
    if not isinstance(parsed, dict):
        raise LlmResponseFailure("not_object")
    # PostgreSQL text and JSONB cannot store decoded NUL characters.
    if _contains_nul(parsed):
        raise LlmResponseFailure("invalid_json_value")
    # Python also accepts NaN, infinity and unpaired surrogates, which cannot
    # safely be written to the result store or emitted by the API.
    try:
        json.dumps(parsed, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except ValueError as exc:
        raise LlmResponseFailure("invalid_json_value") from exc
    return parsed


def describe_error(failure: dict) -> str:
    code = failure.get("code", "unknown")
    if "line" in failure:
        source = "HTTP-ответа" if failure.get("envelope") else "модели"
        problem = {
            "Expecting ',' delimiter": "ожидалась запятая",
            "Expecting ':' delimiter": "ожидалось двоеточие",
            "Unterminated string starting at": "незакрытая строка",
            "Extra data": "лишние данные после ответа",
            "Expecting value": "нет значения",
        }.get(failure.get("syntax"), "ошибка синтаксиса")
        return f"невалидный JSON {source} ({problem}), строка {failure['line']}, столбец {failure['column']}"
    if code == "provider_refusal":
        return "отказ провайдера" + (f" (HTTP {failure['http_status']})" if "http_status" in failure else "")
    if "violations" in failure:
        return f"нарушена схема JSON, ошибок: {failure['violations']}"
    if "http_status" in failure:
        return f"HTTP {failure['http_status']}"
    if "Timeout" in code:
        return f"таймаут ({code})"
    return {
        "truncated_response": "ответ оборван по лимиту токенов",
        "empty_content": "пустой текст ответа",
        "empty_choices": "пустой список ответов",
        "invalid_schema": "ответ не соответствует схеме JSON",
        "missing_result_tool": "нет структурированного результата final_result",
        "empty_fields": "все запрошенные поля пусты",
        "invalid_json_value": "недопустимое число или символ в JSON",
        "duplicate_key": "повторяющийся ключ JSON",
        "not_object": "вместо объекта JSON получен другой тип",
        "missing_configuration": "нет настроек подключения к модели",
        "provider_error": "ошибка провайдера",
    }.get(code, f"ошибка получения ответа ({code})")


def failure_info(exc: Exception, *, envelope: bool = False) -> dict:
    details = {"code": exc.code if isinstance(exc, LlmResponseFailure) else type(exc).__name__,
               "terminal": isinstance(exc, LlmResponseFailure) and exc.terminal}
    if isinstance(exc, LlmResponseFailure) and isinstance(exc.__cause__, ValidationError):
        # Never pass provider-controlled values or extra field names to public errors.
        details["violations"] = exc.__cause__.error_count()
    if isinstance(exc, json.JSONDecodeError):
        details.update(line=exc.lineno, column=exc.colno, envelope=envelope, syntax=exc.msg)
    response = getattr(exc, "response", None)
    if isinstance(response, httpx.Response) and response.is_error:
        details["http_status"] = response.status_code
        try:
            body = response.json()
        except (ValueError, RecursionError, httpx.ResponseNotRead):
            body = None
        if isinstance(body, dict) and refused_envelope(body):
            details.update(code="provider_refusal", terminal=True)
    return details


def refused_envelope(body: dict) -> bool:
    # A generic error must not mask a refusal in the same response, including
    # non-2xx envelopes handled before decoding the normal chat result.
    if (body.get("refusal") or _is_refusal(body) or _is_refusal(body.get("error"))
            or _is_refusal(body.get("finish_reason")) or _is_refusal(body.get("native_finish_reason"))):
        return True
    choices = body.get("choices")
    if not isinstance(choices, list):
        return False
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        message = choice.get("message")
        if (choice.get("refusal") or isinstance(message, dict) and message.get("refusal")
                or _is_refusal(choice.get("finish_reason"))
                or _is_refusal(choice.get("native_finish_reason"))
                or _is_refusal(choice.get("error"))):
            return True
    return False


def _claim_findings(row: dict) -> list:
    """RTK-3: completeness flags, placeholders and explanations are not facts."""
    pledge = row.get("pledge_resolution")
    return [
        row["priority_queue"]["value"], row["included_total"]["value"],
        row.get("is_salary_or_severance"), None if pledge == "unknown" else pledge,
        *(component["amount"] for component in row["components"]),
    ]


def validate_fields_reply(data: dict, schema, *, partial=False, allow_absent=False) -> None:
    """Keep independent valid fields for adapters that merge them individually."""
    if not data:
        raise LlmResponseFailure("empty_fields")
    if not partial:
        try:
            data = schema.model_validate(data).model_dump(exclude_unset=True)
        except ValidationError as exc:
            schema_checks.rejected(exc)
            raise LlmResponseFailure("invalid_schema") from exc
    valid = {}
    for name in data.keys() & schema.model_fields.keys():
        if partial:
            try:
                adapter = TypeAdapter(schema.model_fields[name].rebuild_annotation())
                valid[name] = adapter.dump_python(adapter.validate_python(data[name]), exclude_unset=True)
            except ValidationError as exc:
                schema_checks.rejected(exc, name)
                continue
        else:
            valid[name] = data[name]
    if not valid:
        if not data.keys() & schema.model_fields.keys():
            schema_checks.issue(None, "unknown_field")
        raise LlmResponseFailure("invalid_schema")
    if allow_absent:
        return
    for name, item in valid.items():
        if name in {"debtor_header", "passport_kind", "uncertainty", "claims_complete"}:
            continue
        if isinstance(item, dict) and "value" in item:
            item = item["value"]
        elif name == "claims" and isinstance(item, list):
            item = [_claim_findings(row) for row in item]
        elif name == "cells" and isinstance(item, list):
            item = [cell["fact"]["value"] for cell in item]
        elif isinstance(item, dict) and "amount" in item:
            item = item["amount"]
        elif isinstance(item, dict) and "items" in item and "complete" in item:
            # Empty components can certify absence, but only with a complete
            # statement and a quote. Profile logic verifies the quoted amounts.
            relation = item.get("relation")
            if not item["complete"] or empty_value(item.get("quote")) or relation == "unknown":
                continue
            if not item["items"] and relation in (None, "absent"):
                return
            item = [component["amount"] for component in item["items"]]
        elif isinstance(item, dict) and "rows" in item:
            if item.get("status") == "none_declared" and not item["rows"]:
                source = item.get("source") or {}
                if not empty_value(source.get("quote")):
                    return
            # A row's heading, source and reasons for nulls are not findings.
            item = [cell.get("value") for row in item["rows"] or [] if isinstance(row, dict)
                    for cell in row.values() if isinstance(cell, dict)]
        if not empty_value(item):
            return
    raise LlmResponseFailure("empty_fields")


@dataclass
class Recovery:
    """One extraction, shared with its to_thread calls, isolated from other documents."""
    error: str = ""
    retained: dict = field(default_factory=dict)
    target: str = "extraction_result"
    missing_retry: bool = False
    requested_fields: frozenset[str] = frozenset()
    blocked: bool = False
    terminal: bool = False

    def stop(self, reasons: list[str], *, terminal: bool = False) -> None:
        if terminal and (signal := refusal_signal.get()):
            signal.set()
        self.blocked = True
        self.terminal = self.terminal or terminal
        self.error = (self.error + " " + ". ".join(reasons) + ". Требуется ручная проверка.").strip()
        timeline.event("extraction_review", "error", private={"reason": self.error})

    def finish(self, fields: dict) -> dict:
        if not self.error:
            return fields
        # The worker reads these fields before validation. Keep real data, original
        # text and completeness metadata, without publishing an empty template.
        values = {k: v for k, v in fields.items() if isinstance(v, dict) and k != "report_text_complete"}
        anchor = "passport_number" if "passport_number" in values else next(iter(values), self.target)
        if not any(not empty_value(info.get("value")) for info in values.values()):
            fields = {k: v for k, v in fields.items() if k not in values or k == anchor}
        info = fields.setdefault(anchor, {"value": None, "confidence": None, "source": None})
        info["llm_failure"] = self.error
        if empty_value(info.get("value")):
            info["reasoning"] = self.error
        return fields


class ExtractionStopped(RuntimeError):
    """Stop outer agent retries after exhaustion of the technical fallback."""


current_recovery: ContextVar[Recovery | None] = ContextVar("document_model_recovery", default=None)


# Separate selective calls can have independent recovery budgets, but must
# share a provider refusal across this document, including to_thread calls.
refusal_signal: ContextVar[Event | None] = ContextVar("refusal_signal", default=None)


def refusal_scope(func):
    @wraps(func)
    async def scoped(*args, **kwargs):
        if refusal_signal.get() is not None:
            return await func(*args, **kwargs)
        token = refusal_signal.set(Event())
        try:
            return await func(*args, **kwargs)
        finally:
            refusal_signal.reset(token)
    return scoped


def recover_fields(func):
    @wraps(func)
    async def wrapped(*args, **kwargs):
        state = Recovery()
        token = current_recovery.set(state)
        try:
            try:
                fields = await func(*args, **kwargs)
            except ExtractionStopped:
                if not state.error:
                    raise
                fields = state.retained
            return state.finish(fields)
        finally:
            current_recovery.reset(token)
    return refusal_scope(wrapped)


agent_result_type: ContextVar[Any] = ContextVar("agent_result_type", default=None)


def _agent_result(text: str, model: str, result_type) -> str:
    if not isinstance(text, str) or not text.strip():
        raise LlmResponseFailure("empty_content")
    parsed = parse_model_json(text, model)
    adapter = TypeAdapter(result_type)
    with schema_checks.observe("agent", model, adapter.json_schema):
        try:
            value = adapter.validate_python(parsed)
        except ValidationError as exc:
            schema_checks.rejected(exc)
            raise LlmResponseFailure("invalid_schema") from exc
    # Metadata alone cannot turn a completely empty extraction into a finding.
    data = value.model_dump() if hasattr(value, "model_dump") else dict(parsed)
    if "commitments_count" in data and "amounts" in data:
        # RTK publishes a single sum, never the counter or the components alone.
        count, amounts = data.pop("commitments_count"), data.pop("amounts")
        from math import isfinite

        # The schema can coerce a JSON string to a nonfinite float. A sum of
        # finite inputs can also overflow before it is formatted for storage.
        total = sum(amounts) if count is not None and amounts else 0
        if not isfinite(total) or any(not isfinite(amount) for amount in amounts or []):
            raise LlmResponseFailure("invalid_json_value")
        data["claims_amount"] = total if total > 0 else None
    recovery = current_recovery.get()
    # A combined schema can return old values even when the prompt and the
    # merge request a single field. Only that subset can satisfy the fallback.
    if recovery and recovery.requested_fields:
        data = {k: v for k, v in data.items() if k in recovery.requested_fields}
    candidates = [v for k, v in data.items() if not k.endswith(("_confidence", "_reasoning", "_quote"))
                  and k not in {"reasoning", "confidence", "has_text_distortions"}
                  and k not in getattr(result_type, "local_only_fields", ())]
    if candidates and not (recovery and recovery.missing_retry and model != FALLBACK_MODEL) and all(
        empty_value(v) for v in candidates
    ):
        raise LlmResponseFailure("empty_fields")
    return json.dumps(parsed, ensure_ascii=False)


_SCHEMA_REMINDER = (
    "Строго соблюдай схему параметров final_result. Верни один вызов final_result или один JSON-объект "
    "той же структуры без Markdown и пояснений вне объекта. Включи все обязательные ключи, соблюдай типы. "
    "Не выдумывай отсутствующие сведения. Если схема разрешает отсутствие, используй JSON null, а не строку."
)


async def agent_completion(client, kwargs, recovery: Recovery, result_type, *, accept_json_result=False):
    """Retry only the current structured model turn, never replay a tool execution."""
    from openai import APIError
    from openai.types.chat import ChatCompletion

    reasons = []
    failures = []
    # A content result can only substitute for a single output tool, never an action.
    json_result = accept_json_result and [
        tool["function"]["name"] for tool in kwargs.get("tools") or []
    ] == ["final_result"]
    for model in dict.fromkeys((kwargs["model"], FALLBACK_MODEL)):
        if reasons:
            timeline.event("model_fallback", retry=1, private={"model": model, "cause": reasons[-1]})
        try:
            request = {**kwargs, "model": model}
            if json_result and (reasons or recovery.missing_retry):
                request["messages"] = [*kwargs["messages"], {"role": "user", "content": _SCHEMA_REMINDER}]
            response = await client.chat.completions.create(**request)
            error = getattr(response, "error", None)
            raw = response.model_dump(warnings=False) if isinstance(response, ChatCompletion) else {}
            if refused_envelope(raw):
                raise LlmResponseFailure("provider_refusal", terminal=True)
            choices = getattr(response, "choices", None)
            if not isinstance(choices, list) or not choices:
                raise LlmResponseFailure("empty_choices")
            choice = choices[0]
            message = getattr(choice, "message", None)
            _check_finish(getattr(message, "refusal", None), getattr(choice, "finish_reason", None),
                          getattr(choice, "native_finish_reason", None))
            if error or not isinstance(response, ChatCompletion):
                raise LlmResponseFailure("provider_error")
            if json_result and (getattr(choice, "error", None) or getattr(choice, "native_finish_reason", None) == "error"):
                raise LlmResponseFailure("provider_error")
            # OpenAI's permissive decoder can leave ill-typed lists, timestamps
            # or usage in the SDK object. Validate before handing it to the agent.
            try:
                response = ChatCompletion.model_validate(raw)
                if not 0 <= response.created <= 253402300799:
                    raise LlmResponseFailure("invalid_message")
            except ValidationError as exc:
                raise LlmResponseFailure("invalid_schema") from exc
            message = response.choices[0].message
            if message.tool_calls:
                allowed = [spec["function"]["name"] for spec in (kwargs.get("tools") or [])]
                for tool in message.tool_calls:
                    function = getattr(tool, "function", None)
                    if not function or getattr(function, "name", None) not in allowed:
                        raise LlmResponseFailure("missing_result_tool")
                    if (not isinstance(getattr(tool, "id", None), str) or not tool.id
                            or getattr(tool, "type", None) != "function"
                            or not isinstance(getattr(function, "arguments", None), str)):
                        raise LlmResponseFailure("invalid_message")
                    if function.name == "final_result":
                        if len(message.tool_calls) != 1:
                            raise LlmResponseFailure("invalid_message")
                        function.arguments = _agent_result(function.arguments, model, result_type)
                    else:
                        function.arguments = json.dumps(parse_model_json(function.arguments, model), ensure_ascii=False)
                timeline.model_outcome("agent", failures, model)
                return response
            if not message.content:
                raise LlmResponseFailure("empty_content")
            if json_result:
                # PydanticAI expects a ToolCallPart for structured outputs. Adapt only
                # validated arguments locally, leaving the provider trace untouched.
                from openai.types.chat import ChatCompletionMessageFunctionToolCall

                if message.function_call or choice.finish_reason != "stop":
                    raise LlmResponseFailure("invalid_message")
                arguments = _agent_result(message.content, model, result_type)
                message.tool_calls = [ChatCompletionMessageFunctionToolCall.model_validate({
                    "id": f"call_{response.id}", "type": "function",
                    "function": {"name": "final_result", "arguments": arguments},
                })]
                message.content = None
                response.choices[0].finish_reason = "tool_calls"
            elif kwargs.get("tool_choice") in ("required", "auto"):
                raise LlmResponseFailure("missing_result_tool")
            else:
                message.content = _agent_result(message.content, model, result_type)
            timeline.model_outcome("agent", failures, model)
            return response
        except (ValueError, APIError, httpx.HTTPError, RecursionError) as exc:
            details = failure_info(exc)
            timeline.model_outcome("agent", failures, model, error=details["code"])
            reasons.append(f"{model}: {describe_error(details)}")
            if details["terminal"]:
                break
    timeline.model_outcome("agent", failures, model, exhausted=True)
    recovery.stop(reasons, terminal=details["terminal"])
    raise ExtractionStopped(recovery.error)
