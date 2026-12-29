"""Anonymised shapes from OCR0337 and OCR0303. No provider or real document."""
import asyncio
import json
from typing import Literal

import httpx
import pytest
from pydantic import BaseModel, ConfigDict, ValidationError, create_model

from ocr_platform.observability import schema_checks, timeline
from ocr_platform.services import llm_gateway
from ocr_platform.services import model_json as mj


class Candidate(BaseModel):
    kind: Literal["objections"]
    recipient: str


class Result(BaseModel):
    hearing_date_candidates: list[Candidate]


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    missing_contract: Candidate


@pytest.fixture
def signals(monkeypatch):
    captured = []
    monkeypatch.setattr(timeline, "event", lambda *a, **k: captured.append((a, k)))
    return captured


def test_agent_shape_and_success(signals):
    # A serialized object and a wrong key must not be silently repaired.
    for value, cause in [(['{"type":"objections","recipient":"PRIVATE"}'], "object_expected"),
                         ([{"type": "objections", "recipient": "PRIVATE"}], "missing_key"),
                         ([{"kind": "PRIVATE", "recipient": "PRIVATE"}], "enum"),
                         ([{"kind": "objections", "recipient": 1}], "invalid_type")]:
        with pytest.raises(mj.LlmResponseFailure, match="invalid_schema"):
            mj._agent_result(json.dumps({"hearing_date_candidates": value}), "primary", Result)
        (name, status), payload = signals[-1]
        assert (name, status) == ("quality_signal", "schema_check")
        assert payload["names"] == ["hearing_date_candidates"] and payload["codes"][1:] == [cause]
    good = {"hearing_date_candidates": [{"kind": "objections", "recipient": "PRIVATE"}]}
    assert json.loads(mj._agent_result(json.dumps(good), "backup", Result)) == good
    assert signals[-1][1]["names"] == [] and signals[-1][1]["model"] == "backup"
    assert len({data["codes"][0] for _, data in signals}) == 1
    assert "PRIVATE" not in str(signals)


def test_partial_isolated_and_private(signals):
    contract = {"json_schema": {"schema": Evidence.model_json_schema()}}
    with schema_checks.observe("gateway", "primary", contract):
        with pytest.raises(mj.LlmResponseFailure, match="invalid_schema"):
            mj.validate_fields_reply({"missing_contract": "PRIVATE"}, Evidence, partial=True)
    assert signals[-1][1]["names"] == ["missing_contract"]
    assert signals[-1][1]["codes"][1:] == ["object_expected"]
    with schema_checks.observe("gateway", "primary", contract):
        with pytest.raises(mj.LlmResponseFailure, match="invalid_schema"):
            mj.validate_fields_reply({"PRIVATE": "PRIVATE"}, Evidence)
    assert set(signals[-1][1]["names"]) == {"missing_contract", "other"}
    assert "PRIVATE" not in str(signals)
    with pytest.raises(mj.LlmResponseFailure, match="invalid_schema"):
        mj.validate_fields_reply({"missing_contract": "PRIVATE"}, Evidence)
    assert len(signals) == 2
    with schema_checks.observe("gateway", "primary", contract):
        with pytest.raises(mj.LlmResponseFailure, match="invalid_schema"):
            mj.validate_fields_reply({"PRIVATE": "PRIVATE"}, Evidence, partial=True)
    assert signals[-1][1]["names"] == ["other"] and "PRIVATE" not in str(signals)
    schema_checks.issue(None, "unknown_field")
    assert len(signals) == 3


def test_empty_diagnostics_and_log_failure(signals, monkeypatch):
    contract = {"json_schema": {"schema": Evidence.model_json_schema()}}
    with schema_checks.observe("gateway", "primary", contract):
        schema_checks.rejected(ValidationError.from_exception_data("empty", []))
    assert signals[-1][1]["names"] == []
    monkeypatch.setattr(timeline, "event", lambda *a, **k: 1 / 0)
    good = {"hearing_date_candidates": [{"kind": "objections", "recipient": "role"}]}
    assert json.loads(mj._agent_result(json.dumps(good), "primary", Result)) == good
    with pytest.raises(mj.LlmResponseFailure, match="invalid_schema"):
        mj._agent_result('{"hearing_date_candidates":[5]}', "primary", Result)


def test_gateway_reports_both_attempts_and_keeps_ordinary_incidents(monkeypatch, signals):
    correct = {"missing_contract": {"kind": "objections", "recipient": "PRIVATE"}}
    replies = iter([{"missing_contract": "PRIVATE"}, correct, correct])

    def respond(self, request):
        body = {"choices": [{"message": {"content": json.dumps(next(replies))}, "finish_reason": "stop"}]}
        return httpx.Response(200, json=body)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    monkeypatch.setattr(llm_gateway, "_log_llm_call_to_mlflow", lambda **kw: None)
    monkeypatch.setattr(llm_gateway, "_resolve_provider_credentials", lambda *a: ("test", "https://router.invalid"))
    options = dict(task_name="test", request_type="rtk3_components", provider="router_ai", profile_id="rtk3",
                   models=["google/gemini-4-argon"], system_prompt="", user_content="", timeout_seconds=5,
                   response_schema={"type": "json_schema", "json_schema": {"schema": Evidence.model_json_schema()}},
                   validate_reply=lambda data, fallback: mj.validate_fields_reply(data, Evidence, partial=True))
    token = mj.current_recovery.set(mj.Recovery())
    try:
        assert llm_gateway.call_llm_json_with_fallback(**options).parsed == correct
    finally:
        mj.current_recovery.reset(token)
    assert llm_gateway.call_llm_json_with_fallback(**options).parsed == correct
    public = [(args[1], fields) for args, fields in signals if args[0] == "quality_signal"]
    assert [name for name, _ in public] == ["schema_check", "attempt_failed", "schema_check", "recovered"]
    assert public[0][1]["names"] == ["missing_contract"]
    assert public[2][1]["names"] == [] and public[2][1]["model"] == mj.FALLBACK_MODEL
    assert public[0][1]["codes"][0] == public[2][1]["codes"][0]
    assert "PRIVATE" not in str(public)


@pytest.fixture
def local_gateway(monkeypatch):
    replies = []
    formats = []

    def respond(self, request):
        formats.append(json.loads(request.content)["response_format"])
        message = {"content": json.dumps(replies.pop(0))}
        return httpx.Response(200, json={"choices": [{"message": message, "finish_reason": "stop"}]})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    monkeypatch.setattr(llm_gateway, "_log_llm_call_to_mlflow", lambda **kw: None)
    monkeypatch.setattr(llm_gateway, "_resolve_provider_credentials", lambda *a: ("test", "https://router.invalid"))
    token = mj.current_recovery.set(mj.Recovery())
    try:
        yield {"provider": "router_ai", "model": "google/gemini-4-argon"}, replies, formats
    finally:
        mj.current_recovery.reset(token)


def test_report_local_schema(local_gateway, signals):
    from ocr_platform.services import financial_manager_report as report

    config, replies, formats = local_gateway
    schema = report.FinancialManagerReport
    fact = {"value": "PRIVATE", "reason": None, "source": None}
    for case in ("PRIVATE", fact):
        replies.append({"debtor_full_name": fact, "case_number": case})
        parsed = asyncio.run(report._ask(schema, "", [], config, task="report", document_id=None, pipeline_run_id=None))
        valid = report._parse_report_fields(schema, parsed)
        assert valid["debtor_full_name"].value == "PRIVATE"
        assert ("case_number" in valid) == (case == fact)
    assert formats == [{"type": "json_object"}] * 2
    first, clean = [data for args, data in signals if args == ("quality_signal", "schema_check")]
    assert first["names"] == ["case_number"] and first["codes"][1:] == ["object_expected"]
    assert clean["names"] == [] and clean["codes"] == first["codes"][:1]
    assert "PRIVATE" not in str((first, clean))


def test_scanned_report_mixed_fields_and_pages(local_gateway, signals):
    from ocr_platform.services import financial_manager_report as report

    config, replies, _ = local_gateway
    pages = [report.ReportPage(n, None, None) for n in (1, 2)]
    ready = {"page": 1, "status": "readable", "text": "PRIVATE"}
    replies.append({"pages": [ready, {"page": 2, "status": "bad"}], "case_number": "PRIVATE",
                    "debtor_full_name": {"value": "PRIVATE", "reason": None, "source": None}})
    parsed = asyncio.run(report._ask(report.ScannedReport, "", pages, config, task="report",
                                     document_id=None, pipeline_run_id=None))
    assert report._valid_transcripts(parsed, {1, 2})[1].text == "PRIVATE"
    fields = report._parse_report_fields(report.FinancialManagerReport, parsed)
    assert fields["debtor_full_name"].value == "PRIVATE" and "case_number" not in fields
    check, = [data for args, data in signals if args == ("quality_signal", "schema_check")]
    assert set(zip(check["names"], check["codes"][1:], strict=True)) == {
        ("pages", "enum"), ("pages", "missing_key"), ("case_number", "object_expected"),
    }
    assert "PRIVATE" not in str(check) and not replies


def test_case_retry_shape_and_evidence(local_gateway, signals):
    from ocr_platform.services import financial_manager_report as report

    config, replies, formats = local_gateway
    schema = create_model("MissingCaseNumber", __base__=report.ReportModel, case_number=(report.Fact[str], ...))
    fact = {"value": "PRIVATE", "reason": None, "source": None}
    # First attempt lacks the object. The retry has the right shape but no source.
    replies.extend([{"case_number": "PRIVATE"}, {"case_number": fact}])
    parsed = asyncio.run(report._ask(schema, "", [], config, task="financial_manager_report_case_retry",
                                     document_id=None, pipeline_run_id=None))
    assert parsed == {} and len(formats) == 2 and not replies
    first, second = [data for args, data in signals if args == ("quality_signal", "schema_check")]
    assert first["names"] == ["case_number"] and first["codes"][1:] == ["object_expected"]
    assert second["names"] == [] and second["codes"] == first["codes"][:1]
    assert first["model"] == second["model"] == config["model"]
    assert "PRIVATE" not in str((first, second))
    empty = {"case_number": {"value": None, "source": None, "reason": "not_stated"}}
    replies.append(empty)
    assert asyncio.run(report._ask(schema, "", [], config, task="financial_manager_report_case_retry",
                                   document_id=None, pipeline_run_id=None)) == empty
    assert len(formats) == 3 and not replies
    checks = [data for args, data in signals if args == ("quality_signal", "schema_check")]
    assert len(checks) == 3 and checks[-1]["names"] == []


def test_required_order_is_not_a_new_schema(signals):
    for fields in [("creditor", "debtor_inn"), ("debtor_inn", "creditor"), ("creditor",)]:
        model = create_model("Rtk3MissingFields", **dict.fromkeys(fields, (str, ...)))
        with schema_checks.observe("gateway", "primary", model.model_json_schema):
            pass
    first, reordered, smaller = [data["codes"][0] for _, data in signals]
    assert first == reordered and first != smaller


def test_money_retry_second_validation(local_gateway, signals):
    from ocr_platform.services import financial_manager_report as report

    config, replies, formats = local_gateway
    valid = {"cells": [{"target_id": 1, "fact": {"value": "1.00", "source": None, "reason": None}}]}
    replies.extend([{"cells": [], "PRIVATE": 1}, valid])
    parsed = asyncio.run(report._ask(report.MoneyRetry, "", [], config, task="financial_manager_report_money_retry",
                                     accepted_cells=lambda _: True, document_id=None, pipeline_run_id=None))
    assert parsed == valid and len(formats) == 2 and not replies
    first, second = [data for args, data in signals if args == ("quality_signal", "schema_check")]
    assert first["names"] == ["other"] and first["codes"][1:] == ["invalid_type"]
    assert second["names"] == [] and second["codes"] == first["codes"][:1]
    assert second["model"] == mj.FALLBACK_MODEL and "PRIVATE" not in str((first, second))


def test_case_lookup_contracts(local_gateway, signals):
    from ocr_platform.services import case_lookup, procedure_completion

    config, replies, formats = local_gateway
    text = "Дело № А71-8761/2026"
    replies.extend([{"case_number": ["PRIVATE"], "quote": None}, {"case_number": None, "quote": None}])
    fields = {}
    asyncio.run(case_lookup.recover_case(text, "rtk2", fields, config))
    assert not fields and not replies and len(formats) == 2
    replies.extend([{"case_number_raw": "PRIVATE"}] * 2)
    result = asyncio.run(procedure_completion._retry_case(text, dict(config, timeout_seconds=5), {}, {}, None, None))
    assert result == ({}, {}, False) and len(formats) == 4 and not replies
    checks = [data for args, data in signals if args == ("quality_signal", "schema_check")]
    assert [item["names"] for item in checks] == [["case_number"], [], ["case_number_raw"], ["case_number_raw"]]
    assert checks[0]["codes"][0] != checks[2]["codes"][0] and "PRIVATE" not in str(checks)


def test_indexed_rtk3_fields(local_gateway, signals):
    from ocr_platform.services import rtk3_regex_jev as service

    config, replies, formats = local_gateway
    keys = [f"claim_{i}_financial_sanctions" for i in range(1, 8)]
    types = dict.fromkeys(keys, (service.NullableValue[service.MoneyClarification], ...))
    value = {"items": [], "complete": True, "quote": "PRIVATE", "relation": "absent"}
    for bad in keys[:3]:
        replies.append({"answers": [{"key": k, "value": "PRIVATE" if k == bad else value} for k in keys]})
        result = asyncio.run(service._gemini("text", config, {}, types, [], {}, money_questions=dict.fromkeys(keys)))
        assert set(result) == set(keys) - {bad}
        assert result[keys[-1]].relation == "absent"
    assert all(list(item["json_schema"]["schema"]["properties"]) == ["answers"] for item in formats)
    checks = [data for args, data in signals if args == ("quality_signal", "schema_check")]
    assert [data["names"] for data in checks] == [[key] for key in keys[:3]]
    assert len({data["codes"][0] for data in checks}) == 1
    assert "PRIVATE" not in str(checks)
    answers = [{"key": k, "value": value} for k in keys[1:]]
    replies.append({"answers": [{"key": keys[0]}, {"key": "PRIVATE"}, *answers]})
    result = asyncio.run(service._gemini("text", config, {}, types, [], {}, money_questions=dict.fromkeys(keys)))
    assert set(result) == set(keys[1:])
    check = [data for args, data in signals if args == ("quality_signal", "schema_check")][-1]
    assert check["names"] == [keys[0]] and check["codes"][1:] == ["missing_key"]
    assert "PRIVATE" not in str(check)
    replies.append({"answers": [{"key": keys[0], "value": value, "extra": 1}, *answers]})
    result = asyncio.run(service._gemini("text", config, {}, types, [], {}, money_questions=dict.fromkeys(keys)))
    assert set(result) == set(keys[1:])
    check = [data for args, data in signals if args == ("quality_signal", "schema_check")][-1]
    assert check["names"] == [keys[0]] and check["codes"][1:] == ["invalid_type"]
    assert "extra" not in str(check) and "PRIVATE" not in str(check)
