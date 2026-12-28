"""Scoped local tracing. Only bounded technical attributes leave the encrypted archive."""
from __future__ import annotations

import dataclasses
import hashlib
import json
import re
import socket
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime
from time import perf_counter
from uuid import uuid4

from ocr_platform.config.settings import get_settings
from ocr_platform.observability.logging import get_logger
from ocr_platform.observability.quality_signals import Diagnostics, category, model_id
from ocr_platform.storage import trace_store

log = get_logger(__name__)


@dataclass(frozen=True)
class Context:
    run: str
    attempt: int
    delivery: str
    document: str | None = None
    parent: str | None = None
    step: str = "processing"
    diagnostics: Diagnostics = dataclasses.field(default_factory=Diagnostics, compare=False)


_current: ContextVar[Context | None] = ContextVar("ocr_run_context", default=None)
_SECRET = re.compile(r"(?i)authorization|api[-_]?key|secret|password|access[-_]?token|cookie|credential|headers")
_BEARER = re.compile(r"(?i)(?:bearer\s+|sk-(?:proj-)?|ghp_|github_pat_)[a-z0-9._+/-]{6,}")
_IMAGE = re.compile(r"data:(?:image/[a-zA-Z0-9.+_-]{1,64}|application/pdf);base64,[a-zA-Z0-9+/=\r\n]+")
_PUBLIC = {"duration_ms", "wait_ms", "http_status", "tokens_in", "tokens_out", "cost_usd",
           "count", "retry", "status_code", "success", "active", "http_ms"}


_STEPS = {
    "processing", "text_extraction", "document_classification", "pipeline_engine",
    "entity_extraction", "validation", "quality_scoring", "save_result", "webhook",
    "directory_search", "external_call", "ack", "error_ack", "nack_requeue",
}
# Human-readable API reasons can include exception or document text. Never publish them.
_REVIEW_CODES = {
    "low_quality_or_missing_fields", "court_field_requires_review", "jev_field_requires_review",
    "rtk_identity_requires_review", "rtk_amount_requires_review", "required_field_retry_exhausted",
    "bankruptcy_application_requires_review", "passport_requires_review", "rtk2_requires_review",
    "rtk3_requires_review", "financial_manager_report_requires_review", "rtk3_external_data_required",
    "missing_required_field", "claimed_amount_by_queue_not_determined", "claimed_amount_total_mismatch",
}
_RESULT_NUMBERS = {
    "fields_total", "fields_filled", "field_fill_rate", "validation_errors",
    "validation_warnings", "technical", "semantic", "overall",
}


# Legacy agent messages include dynamic provider URLs, field values and exceptions.
# Only constant categories leave the processor. Unknown messages retain stage and level.
_OPERATIONS = {
    "Resolved LLM provider:": "provider_resolved",
    "Set active temperature=": "agent_settings",
    "Executing combined ": "combined_extraction",
    "Combined ": "combined_failure",
    "Extracting field ": "field_extraction",
    "Field ": "field_already_populated",
    "LLM ": "model_diagnostic",
    "Pausing for ": "retry_wait",
    "OpenCodeCLI": "cli_diagnostic",
    "Failed to extract ": "field_failure",
    "Failed to parse ": "parse_failure",
    "Grounds ": "grounds_check",
    "Creditor extraction ": "creditor_retry",
    "Forced ": "fallback_failure",
    "Fallback ": "fallback_empty",
    "Successfully found ": "fallback_success",
}


def _operation(message: object, method: str) -> str:
    if isinstance(message, str):
        for prefix, operation in _OPERATIONS.items():
            if message.startswith(prefix):
                return operation
    return {"info": "progress", "debug": "debug", "warning": "warning",
            "error": "failure", "exception": "failure", "critical": "failure"}.get(method, "other")


def public_log(_logger, _method, data: dict) -> dict:
    """Limit structured logs from processing to bounded operational attributes."""
    if not active():
        return data
    context = _current.get()
    result = {"pipeline_run_id": context.run, "document_id": context.document}
    for key in ("event", "level", "step", "status", "event_id", "error_type", "current_step",
                "profile_id", "text_source", "task_name", "provider", "request_type"):
        value = data.get(key)
        if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}", value):
            result[key] = value
    if isinstance(data.get("error_code"), str):
        result["error_code"] = category(data["error_code"])
    if "event" not in result:
        result["event"] = "pipeline_diagnostic"
        result["step"] = context.step
        result["category"] = _operation(data.get("event"), _method)
    for key, value in data.items():
        if isinstance(value, (int, float)) and (key in _PUBLIC or key in {
            "attempt", "steps_total", "steps_executed", "elapsed_seconds", "total_latency_ms",
            "attempt_latency_ms", "text_length", "prompt_tokens", "completion_tokens", "total_tokens",
            "attempts_count", "fields_count", "max_retries", "retry_count", "timeout",
        }):
            result[key] = value
    return result


def active() -> bool:
    if _current.get() is None:
        return False
    try:
        return bool(getattr(get_settings(), "trace_dir", ""))
    except Exception:
        return False


def _clean(item):
    if isinstance(item, dict):
        return {str(k): _clean(v) for k, v in item.items() if not _SECRET.search(str(k))}
    if isinstance(item, (list, tuple)):
        return [_clean(v) for v in item]
    if isinstance(item, str):
        item = re.sub(r"(?i)https?://\S+", "[external URL omitted]", item)
        item = _IMAGE.sub(lambda m: "[source-image sha256=" + hashlib.sha256(m[0].encode()).hexdigest() + "]", item)
        return _BEARER.sub("[redacted]", item)
    if dataclasses.is_dataclass(item) and not isinstance(item, type):
        return _clean(dataclasses.asdict(item))
    if hasattr(item, "model_dump"):
        return _clean(item.model_dump(mode="json"))
    if item is None or isinstance(item, (int, float, bool)):
        return item
    return _clean(str(item))


@contextmanager
def scope(run: str, attempt: int = 0, document: str | None = None, *, inherit: bool = False):
    parent = _current.get()
    if inherit and parent and parent.run == run:
        yield
        return
    token = _current.set(Context(run, attempt, uuid4().hex, document) if trace_store.valid_run(run) else None)
    try:
        yield
    finally:
        _current.reset(token)


def bind(document: str) -> None:
    context = _current.get()
    if context:
        _current.set(replace(context, document=document))


def rejection(reason, *, field_name=None):
    context = _current.get()
    if context and reason in {"header_quote", "header_label", "header_other_party", "header_body",
                              "passport_kind", "field_evidence", "identity_check", "schema_guard"}:
        context.diagnostics.reasons.add(reason)
        if field_name in context.diagnostics.configured:
            context.diagnostics.candidates.add(field_name)


def vision_error(exc, reply):
    if reply is not None and getattr(reply, "error", None):
        return "provider_error"
    if reply is not None and not getattr(reply, "choices", None):
        return "empty_choices"
    return type(exc).__name__


def model_outcome(stage, failures, model, *, error=None, exhausted=False, review=True):
    """Only fixed service names, model identifiers and normalized categories are public."""
    if error is not None:
        failures.append((model_id(model), category(error)))
        status = "vision_failed" if stage in ("ocr", "correction") else "attempt_failed"
    elif not failures:
        return
    else:
        status = "recovered"
        if exhausted:
            status = "exhausted" if review else "gateway_failed"
    event("quality_signal", status, service=stage, model=model_id(model),
          primary=failures[0][0], codes=[failures[0][1], failures[-1][1]],
          retry=len(failures) - int(exhausted or error is not None))


def event(name: str, status: str = "ok", *, private=None, span_id=None, **metrics):
    context = _current.get()
    if not context:
        return
    try:
        if not active():
            return
        event_id = uuid4().hex
        payload = {
            "event_id": event_id, "delivery": context.delivery, "attempt": context.attempt,
            "parent": context.parent, "span": span_id, "worker": socket.gethostname(),
            "revision": get_settings().trace_revision,
        }
        payload.update({k: v for k, v in metrics.items() if k in _PUBLIC and isinstance(v, (int, float))})
        if name == "fields" and isinstance(metrics.get("review_required"), bool):
            payload["human_review_required"] = metrics["review_required"]
        if name == "pipeline_result":
            payload.update({k: v for k, v in metrics.items() if k in _RESULT_NUMBERS and type(v) in (int, float)})
            required = metrics.get("human_review_required") is True
            reason = metrics.get("human_review_reason")
            code = reason if reason in _REVIEW_CODES else "validation_message"
            payload["human_review_required"] = required
            payload["human_review_reason"] = code if required else None
        if name == "response" and metrics.get("failure_kind") in ("model_unavailable", "provider_error"):
            model = metrics.get("model")
            if isinstance(model, str) and re.fullmatch(r"[a-zA-Z0-9._:/-]{1,140}", model):
                payload["model"] = model
            if metrics.get("service") in ("ocr", "agent", "correction", "llm_gateway", "passport_vision"):
                payload["service"] = metrics["service"]
            payload["failure_kind"] = metrics["failure_kind"]
            code = metrics.get("provider_code")
            if type(code) is int or (isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,48}", code)):
                payload["provider_code"] = code
        if name == "quality_signal":
            if status in {"exhausted", "gateway_failed", "recovered"}:
                context.diagnostics.has_model_incident = True
            for key in ("service", "model", "primary", "codes", "names", "before", "after", "review"):
                if metrics.get(key) is not None:
                    payload[key] = metrics[key]
        if name == "json_repair" and isinstance(private, dict):
            payload["model"] = model_id(private.get("model"))
        record = dict(pipeline_run_id=context.run, step_name=name, status=status,
                      created_at=datetime.utcnow().isoformat(), payload=payload)
        data = None
        if private is not None:
            try:
                data = json.dumps(_clean(private), ensure_ascii=False, allow_nan=False).encode()
            except Exception as exc:
                payload["artifact"] = "lost"
                trace_store.failure("encode", exc, context.run)
        trace_store.append(record, data)
        if name in {"profile", "model_parsed", "fields", "extraction_review"} and isinstance(private, dict):
            signal = context.diagnostics.observe(name, private)
            if signal:
                event("quality_signal", signal.pop("outcome"), **signal)
            if name == "fields" and private.get("reason") == "committed":
                summary = context.diagnostics.result_summary(private["fields"], metrics.get("review_required"))
                if summary:
                    event("quality_signal", "result_summary", **summary)
        log.info("trace_event", pipeline_run_id=context.run, document_id=context.document,
                 step=name, status=status, attempt=context.attempt, event_id=event_id)
    except Exception as exc:
        trace_store.failure("append", exc, context.run)


@contextmanager
def stage(name: str, **params):
    context = _current.get()
    if context is None or not active():
        yield
        return
    span_id = uuid4().hex
    event(name, "started", span_id=span_id, **params)
    token = _current.set(replace(context, parent=span_id, step=name if name in _STEPS else "processing"))
    started = perf_counter()
    status = "ok"
    details = None
    try:
        yield
    except BaseException as exc:
        status = "error" if isinstance(exc, Exception) else "interrupted"
        details = {"error": type(exc).__name__}
        raise
    finally:
        document = _current.get().document
        _current.reset(token)
        if document:
            bind(document)
        event(name, status, span_id=span_id, duration_ms=round((perf_counter() - started) * 1000, 2),
              private=details)


def snapshot(reason: str, fields: dict, *, review_required: bool | None = None) -> None:
    if active():
        event("fields", private={"reason": reason, "fields": fields},
              review_required=review_required if reason == "committed" else None)
