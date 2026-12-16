"""Instrument only the OCR clients. Never inspect auth headers, cookies or URL arguments."""
from __future__ import annotations

import json
import math
from contextlib import contextmanager
from time import perf_counter

from ocr_platform.config.settings import get_settings
from ocr_platform.observability import timeline
from ocr_platform.storage.trace_store import failure


def _payload(data):
    if isinstance(data, (str, bytes)):
        try:
            return json.loads(data)
        except ValueError:
            return data.decode(errors="replace") if isinstance(data, bytes) else data
    return data


def _metrics(body, model: str | None) -> dict:
    usage = body.get("usage") if isinstance(body, dict) else None
    if not isinstance(usage, dict):
        return {}
    result = {}
    for key, first, second in (("tokens_in", "prompt_tokens", "input_tokens"),
                                ("tokens_out", "completion_tokens", "output_tokens")):
        number = usage.get(first, usage.get(second))
        if type(number) is int and 0 <= number < 2**40:
            result[key] = number
    try:
        rates = json.loads(get_settings().trace_prices_json or "{}").get(model)
        if rates and len(result) == 2:
            cost = (result["tokens_in"] * float(rates["input"]) +
                    result["tokens_out"] * float(rates["output"])) / 1_000_000
            if math.isfinite(cost) and cost >= 0:
                result["cost_usd"] = cost
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        pass
    return result


def embedded_failure(body):
    """Check provider envelopes, never parse model-generated content as transport errors."""
    if not isinstance(body, dict):
        return None
    error = body.get("error")
    if not error:
        choices = body.get("choices")
        for choice in choices if isinstance(choices, list) else ():
            if not isinstance(choice, dict):
                continue
            error = choice.get("error")
            if error or choice.get("finish_reason") == "error" or choice.get("native_finish_reason") == "error":
                error = error or True
                break
    if not error and body.get("type") != "error" and body.get("status") not in ("failed", "error"):
        return None
    details = error if isinstance(error, dict) else body
    code = details.get("code")
    if isinstance(code, str) and code.isascii() and code.isdigit() and len(code) <= 9:
        code = int(code)
    message = details.get("message") or (error if isinstance(error, str) else "")
    unavailable = isinstance(message, str) and "no longer available to new users" in message.lower()
    return {"provider_code": code, "failure_kind": "model_unavailable" if unavailable else "provider_error"}


@contextmanager
def exchange(service: str, request_body, *, targeted=False):
    if not timeline.active():
        yield []
        return
    with timeline.stage("external_call"):
        model = None
        try:
            data = _payload(request_body())
            model = data.get("model") if isinstance(data, dict) else None
            timeline.event("request", private={"service": service, "body": data})
        except Exception as exc:
            failure("request", exc)
            timeline.event("request", "missing")
        result = []
        started = perf_counter()
        try:
            yield result
        except BaseException as exc:
            timeline.event("response", "error", private={"error": type(exc).__name__},
                           http_ms=round((perf_counter() - started) * 1000, 2))
            raise
        try:
            response = result[0]
            status = response.status_code
            body = _payload(response.content)
            failure_info = None
            if service in ("ocr", "agent", "correction", "llm_gateway", "passport_vision") and status == 200:
                failure_info = embedded_failure(body)
            # For targeted refusals the gateway emits a single final quality
            # signal with the retry count. Keep both rejected HTTP trace events.
            separate_alert = failure_info
            if targeted and failure_info and isinstance(body, dict):
                from ocr_platform.services.model_json import refused_envelope

                if refused_envelope(body):
                    separate_alert = None
            timeline.event("response", "ok" if 200 <= status < 300 and not failure_info else "rejected",
                           model=model, service=service, **(separate_alert or {}),
                           private={"body": body, "service": service}, http_status=status,
                           http_ms=round((perf_counter() - started) * 1000, 2), **_metrics(body, model))
        except Exception as exc:
            failure("response", exc)
            timeline.event("response", "missing")


def instrument(client, service: str, *, asynchronous: bool = False, targeted=False):
    """Wrap send on this instance so SDK retries are visible, including timeouts."""
    if not timeline.active() or not hasattr(client, "send"):
        return client
    send = client.send

    def sync_send(request, *args, **kwargs):
        with exchange(service, lambda: request.content, targeted=targeted) as result:
            response = send(request, *args, **kwargs)
            result.append(response)
            return response

    async def async_send(request, *args, **kwargs):
        with exchange(service, lambda: request.content) as result:
            response = await send(request, *args, **kwargs)
            result.append(response)
            return response

    client.send = async_send if asynchronous else sync_send
    return client


def lookup(method, url, **kwargs):
    service = "dadata" if url.startswith("https://suggestions.dadata.ru/") else "web_search"
    with exchange(service, lambda: kwargs.get("json", kwargs.get("data"))) as result:
        response = method(url, **kwargs)
        result.append(response)
        return response
