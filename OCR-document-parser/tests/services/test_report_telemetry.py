"""Exercise the gateway's actual Langfuse decorator with offline telemetry and HTTP clients."""

import asyncio
from importlib import import_module
import json
from unittest.mock import MagicMock

import httpx
import pytest

from ocr_platform.orchestration.router import load_profile
from ocr_platform.services import financial_manager_report as report
from ocr_platform.services import llm_gateway as gateway


CONFIG = load_profile(report.PROFILE_ID)["models"]["llm_extraction"]
TASK = "financial_manager_report_fields"
MARKER = "private-document-marker"
ANSWER = {"case_number": {"value": f"answer-{MARKER}"}}


@pytest.fixture
def telemetry(monkeypatch):
    events = MagicMock()
    for name in (
        "mlflow_run", "mlflow_set_tag", "mlflow_log_param", "mlflow_log_metric", "mlflow_log_text",
        "logger", "inc_llm_attempt", "inc_llm_call", "observe_llm_call_latency", "observe_llm_token_usage",
    ):
        monkeypatch.setattr(gateway, name, getattr(events, name))
    events.observe_llm_token_usage.return_value = 15
    monkeypatch.setattr(import_module("langfuse._client.observe"), "get_client", events.get_client)
    monkeypatch.setattr(gateway, "_get_langfuse_client", events.get_client)
    return events


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(gateway, "_resolve_provider_credentials", lambda *_: ("key", "https://example.invalid"))
    http = MagicMock()
    monkeypatch.setattr(gateway.httpx, "Client", http)
    http.return_value.__enter__.return_value.post.return_value = httpx.Response(
        200, request=httpx.Request("POST", "https://example.invalid/chat/completions"),
        json={
            "choices": [{"message": {"content": json.dumps(ANSWER)}}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 3},
        },
    )
    return http


def _call(profile_id=report.PROFILE_ID, **kwargs):
    return gateway.call_llm_json_with_fallback(
        task_name=TASK, provider=CONFIG["provider"], request_type=TASK, profile_id=profile_id,
        models=[CONFIG["model"]], timeout_seconds=5, system_prompt=f"prompt-{MARKER}",
        user_content=f"document-{MARKER}", response_schema={"type": "json_object"},
        mlflow_tags={"note": MARKER}, mlflow_params={"extra": MARKER}, **kwargs,
    )


def _assert_private(telemetry):
    observation = telemetry.get_client.return_value.start_as_current_observation
    observation.assert_called_once()
    assert observation.call_args.kwargs["as_type"] == "generation"
    assert observation.call_args.kwargs["input"] is None
    generation = observation.return_value.__enter__.return_value
    assert all("output" not in call.kwargs for call in generation.update.call_args_list)
    generation.end.assert_called_once()
    telemetry.mlflow_log_text.assert_not_called()
    assert MARKER not in repr(telemetry.mock_calls)


@pytest.mark.parametrize("scan", [False, True], ids=["text", "image"])
def test_report_keeps_metrics_without_capturing_content(telemetry, client, scan):
    image = {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{MARKER}"}}
    page = report.ReportPage(1, None, image) if scan else report.ReportPage(1, MARKER, None)
    result = asyncio.run(report._ask(
        report.ScannedReport if scan else report.FinancialManagerReport, report.EXTRACT_REPORT,
        [page], CONFIG, task=TASK, document_id="doc", pipeline_run_id="run",
    ))

    assert result == ANSWER
    post = client.return_value.__enter__.return_value.post
    post.assert_called_once()
    payload = post.call_args.kwargs["json"]
    assert payload["model"] == CONFIG["model"]
    assert MARKER in str(payload["messages"][1]["content"])
    telemetry.mlflow_set_tag.assert_any_call("profile_id", report.PROFILE_ID)
    telemetry.mlflow_log_metric.assert_any_call("llm_success", 1.0)
    telemetry.mlflow_log_metric.assert_any_call("llm_total_tokens", 15)
    telemetry.get_client.return_value.update_current_generation.assert_called_once_with(
        model=CONFIG["model"], usage_details={"input": 12, "output": 3}, model_parameters={"temperature": 0.0},
    )
    _assert_private(telemetry)


def test_report_missing_credentials_does_not_store_prompt(telemetry, client, monkeypatch):
    monkeypatch.setattr(gateway, "_resolve_provider_credentials", lambda *_: (None, None))
    assert _call() is None
    client.assert_not_called()
    telemetry.inc_llm_call.assert_called_once_with(task_name=TASK, provider=CONFIG["provider"], status="skipped")
    telemetry.mlflow_log_metric.assert_any_call("llm_attempt_count", 0)
    _assert_private(telemetry)


def test_report_http_error_keeps_only_error_code(telemetry, client):
    client.return_value.__enter__.return_value.post.side_effect = httpx.ReadTimeout(MARKER)
    failure = {}
    assert _call(failure_details=failure) is None
    assert failure == {"code": "ReadTimeout", "model": CONFIG["model"], "terminal": False}
    assert telemetry.logger.warning.call_args.kwargs["error"] == "ReadTimeout"
    telemetry.mlflow_log_metric.assert_any_call("llm_failed_attempt_count", 1)
    telemetry.mlflow_log_metric.assert_any_call("llm_success", 0.0)
    _assert_private(telemetry)


def test_report_unexpected_error_is_sanitized_before_langfuse(telemetry, client):
    client.side_effect = RuntimeError(MARKER)
    with pytest.raises(RuntimeError) as failure:
        _call()
    assert MARKER not in str(failure.value)
    observation = telemetry.get_client.return_value.start_as_current_observation
    assert observation.return_value.__enter__.return_value.update.call_args.kwargs["level"] == "ERROR"
    _assert_private(telemetry)


def test_other_profile_keeps_prompt_response_and_diagnostics(telemetry, client):
    result = _call(profile_id="court_decision_ru")
    assert result.parsed == ANSWER
    observation = telemetry.get_client.return_value.start_as_current_observation
    assert observation.call_args.kwargs["input"]["kwargs"]["user_content"] == f"document-{MARKER}"
    observation.return_value.__enter__.return_value.update.assert_called_once_with(output=result)
    telemetry.mlflow_set_tag.assert_any_call("note", MARKER)
    telemetry.mlflow_log_param.assert_any_call("extra", MARKER)
    artifacts = {path: text for (text, path), _ in telemetry.mlflow_log_text.call_args_list}
    assert artifacts["prompts/user_prompt.txt"] == f"document-{MARKER}"
    assert MARKER in artifacts["responses/llm_responses.json"]

    client.return_value.__enter__.return_value.post.side_effect = httpx.ReadTimeout(MARKER)
    assert _call(profile_id="court_decision_ru") is None
    assert telemetry.logger.warning.call_args.kwargs["error"] == MARKER


@pytest.mark.parametrize("profile", ["rtk2", "procedure_completion", "bankruptcy_application"])
@pytest.mark.parametrize("timeout", [False, True])
def test_jev_document_is_private(telemetry, client, profile, timeout):
    post = client.return_value.__enter__.return_value.post
    if timeout:
        post.side_effect = httpx.ReadTimeout(MARKER)
    else:
        post.return_value = httpx.Response(
            200, request=httpx.Request("POST", "https://example.invalid/decisions"),
            json={"answers": {"key": {"type": "noul", "noul": .9}}},
        )
    result = gateway.call_llm_json_with_fallback(
        task_name="verify", provider=CONFIG["provider"], request_type="decisions", profile_id=profile,
        models=["typesafe/jev-1.14"], timeout_seconds=5, system_prompt="", user_content="", response_schema={},
        decisions_state={"document": MARKER, "fields": {"key": {"value": True}}},
        decisions_questions={"key": {"type": "noul", "instructions": "Confirm?"}},
    )
    assert (result is None) is timeout
    assert post.call_count == (2 if timeout else 1)
    assert all(call.kwargs["json"]["state"]["document"] == MARKER for call in post.call_args_list)
    _assert_private(telemetry)


@pytest.mark.parametrize("kind", [
    "document_type_detection", "bankruptcy_header_fields", "procedure_completion_fields", "case_number_lookup", "court_selective_llm",
])
def test_document_payload_private(telemetry, client, kind):
    text = "x" * 11000 + MARKER
    answer = gateway.call_llm_json_with_fallback(
        task_name=kind,
        provider=CONFIG["provider"], profile_id="all",
        request_type="field_extraction" if kind in {"case_number_lookup", "court_selective_llm"} else kind,
        models=[CONFIG["model"]], timeout_seconds=5, system_prompt="test",
        user_content=text, response_schema={"type": "json_object"},
    )
    assert answer.parsed == ANSWER
    payload = client.return_value.__enter__.return_value.post.call_args.kwargs["json"]
    assert text in str(payload)
    _assert_private(telemetry)
