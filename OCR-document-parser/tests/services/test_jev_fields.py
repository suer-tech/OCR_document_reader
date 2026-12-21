import pytest
from test_bankruptcy_application_llm import TEXT, VALUES, answer, jev_reply

from ocr_platform.orchestration.router import load_profile
from ocr_platform.services import bankruptcy_application_llm as llm
from ocr_platform.services import field_review
from ocr_platform.services.document_intel_service import simple_extract_fields
from ocr_platform.services.validation_service import (
    profile_field_issues,
    review_requirement,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("scores", [[None, None], [0.2], [None, 0.6], [True, 0.1], [1]])
async def test_two_disputed_fields(monkeypatch, scores):
    profile = load_profile("bankruptcy_application")
    proposed = dict(VALUES, patronymic="Ивановиг", birth_place="ДРУГОЙ", post_index=None)
    calls, extractions = [], []

    def extract(**kwargs):
        extractions.append(kwargs)
        return answer(kwargs, values=proposed)

    def verify(**kwargs):
        calls.append(kwargs)
        key, = kwargs["decisions_questions"]
        score = 0.9 if key == "patronymic" else scores[sum("birth_place" in c["decisions_questions"] for c in calls)-1]
        if score is None:
            raise TimeoutError
        return jev_reply(kwargs, score)

    monkeypatch.setattr(llm, "call_llm_json_with_fallback", extract)
    monkeypatch.setattr(field_review, "request_decision", verify)
    fields = await simple_extract_fields(TEXT, profile, "bankruptcy_application", "run", "doc")
    assert len(extractions) == 1
    assert {k: v["value"] for k, v in fields.items()} == proposed
    assert len(calls) == 1 + len(scores)
    for call in calls:
        key, = call["decisions_questions"]
        assert key in {"patronymic", "birth_place"}
        state = call["decisions_state"]
        assert list(state["fields"]) == [key]
        node = state["fields"][key]
        assert set(node) == {"value", "quote"}
        assert node["value"] == proposed[key] and node["quote"]
        assert fields[key]["field_verifications"][key]["local_reason"] not in str(call)
        assert call["single_attempt"] is True
    if len(scores) == 2:
        first, second = [c for c in calls if "birth_place" in c["decisions_questions"]]
        assert first == second
    issues = profile_field_issues(fields, "bankruptcy_application", profile)
    manual = scores[-1] is None or scores[-1] < 0.6
    assert [i.field_name for i in issues] == (["birth_place"] if manual else [])
    assert review_requirement(1, issues)[0] == manual
    if scores[-1] is None:
        assert issues[0].message == "JEV недоступен после двух попыток"


@pytest.fixture
def decisions(monkeypatch):
    calls = []

    def judge(**kwargs):
        key, = kwargs["decisions_questions"]
        assert list(kwargs["decisions_state"]["fields"]) == [key]
        node = kwargs["decisions_state"]["fields"][key]
        assert set(node) in ({"value", "quote"}, {"value", "quote", "row"})
        assert kwargs.get("image_parts") is None
        calls.append((key, node))
        return jev_reply(kwargs, 0.9)

    monkeypatch.setattr(field_review, "request_decision", judge)
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize("profile_id,key,value", [
    pytest.param("passport_main", "birth_date", "1.02.1990", id="main"),
    pytest.param("passport_registration", "street", "ул. Тестовая, д. 5", id="registration"),
])
async def test_passport_text_only(monkeypatch, decisions, profile_id, key, value):
    import json
    from unittest.mock import AsyncMock

    import httpx
    from test_passport_vision import answer as passport_answer
    from test_passport_vision import passport_values

    profile = load_profile(profile_id)
    values = {k: v for k, v in passport_values().items() if k in profile["fields"]}
    values[key] = value
    payload = passport_answer(profile, **values)
    provider = AsyncMock(return_value=httpx.Response(200, request=httpx.Request("POST", "https://test.invalid"),
        json={"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(payload)}}]}))
    monkeypatch.setattr(httpx.AsyncClient, "post", provider)
    fields = await simple_extract_fields(payload["raw_text"], profile, profile_id, "run", "doc",
                                         "test.docx", content_type="docx")
    assert fields[key]["value"] == value
    assert decisions == [(key, {"value": value, "quote": payload["raw_text"]})]
    assert provider.await_count == 1
    assert not profile_field_issues(fields, profile_id, profile)


@pytest.mark.asyncio
async def test_rtk_creditor_and_zero(monkeypatch, decisions):
    from unittest.mock import AsyncMock

    from test_rtk_identity import IND, OTHER, PERSON, response

    from ocr_platform.services import extraction_agent, rtk_identity

    payload = response(PERSON, IND)
    payload.data.amounts = [0]
    payload.data.grounds = "неустойка по договору"
    provider = AsyncMock(return_value=payload)
    monkeypatch.setattr(extraction_agent.agent_rtk_combined, "run", provider)
    monkeypatch.setattr(rtk_identity, "dadata_party_suggestions", lambda *a, **k: [])
    text = f"Заявитель (кредитор): {PERSON}\nДолжник: {OTHER}, ИНН {IND}\nДело № А01-123/2026"
    fields = await simple_extract_fields(text, load_profile("rtk"), "rtk", "run", "doc")
    assert fields["creditor"]["value"] == PERSON
    assert fields["creditor_inn"]["value"] == IND
    assert fields["claims_amount"]["value"] == "0.00"
    issues = profile_field_issues(fields, "rtk")
    assert any(i.field_name == "claims_amount" and i.code == "rtk_amount_requires_review" for i in issues)
    assert review_requirement(1, issues)[0] is True
    assert fields["grounds"]["value"] == payload.data.grounds
    assert {key for key, _ in decisions} == {"grounds", "claims_amount", "creditor_inn"}
    assert provider.await_count == 1


@pytest.mark.asyncio
async def test_court_citation(monkeypatch, decisions):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from test_court_selective_llm import field

    from ocr_platform.services import court_selective_llm

    profile = load_profile("court_decision_ru").copy()
    key = "decision_date"
    profile["fields"] = {key: {**profile["fields"][key], "regex_jev_mode": "direct_llm"}}
    payload = {key: field("10.03.2026", evidence="другая цитата")}
    provider = MagicMock(return_value=SimpleNamespace(parsed=payload, winner_model="test"))
    monkeypatch.setattr(court_selective_llm, "call_llm_json_with_fallback", provider)
    fields = await simple_extract_fields("Акт от 10.03.2026", profile, "court_decision_ru", "run", "doc")
    assert fields[key]["value"] == "10.03.2026"
    assert decisions == [(key, {"value": "10.03.2026", "quote": "другая цитата"})]
    provider.assert_called_once()
    assert not profile_field_issues(fields, "court_decision_ru", profile)


@pytest.mark.asyncio
async def test_completion_and_creditor_row(monkeypatch, decisions):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from test_procedure_completion import (
        END,
        HEADER,
        MANAGER,
        RELEASE,
        START,
        evidence,
        fact,
    )

    from ocr_platform.services import procedure_completion

    text = f"{HEADER}\nОПРЕДЕЛИЛ:\n{START}\n{RELEASE}\n{MANAGER}\n{END}"
    key = "document_is_completion_act"
    item = {"creditor_name": None, "creditor_inn": None, "amount": "0.00",
                "restriction_text": RELEASE, "basis_text": RELEASE, "basis_act_date": None}
    payload = evidence(document_is_completion_act=fact(True, "иная цитата", "resolutive_part"),
                       excluded_creditors=fact([item], RELEASE, "resolutive_part"))
    provider = MagicMock(return_value=SimpleNamespace(parsed=payload, winner_model="test"))
    monkeypatch.setattr(procedure_completion, "call_llm_json_with_fallback", provider)
    profile = load_profile("procedure_completion")
    fields = await simple_extract_fields(text, profile, "procedure_completion", "run", "doc")
    provider.assert_called_once()
    assert fields[key]["value"] is True and fields["debt_release_status"]["value"] == "applies"
    assert fields["excluded_creditors"]["value"][0]["amount"] == "0.00"
    assert dict(decisions) == {key: {"value": True, "quote": "иная цитата"},
                               "amount": {"row": "excluded_creditors/0", "value": "0.00", "quote": RELEASE}}


@pytest.mark.asyncio
async def test_claim_components(monkeypatch, decisions):
    from copy import deepcopy
    from types import SimpleNamespace

    from test_rtk3_regex_jev import ACT, MODEL_CLAIM

    from ocr_platform.services import rtk3_regex_jev

    claim = deepcopy(MODEL_CLAIM)
    claim["components"][0]["quote"] = "другая цитата"
    claim["salary_quote"] = "неподтверждённая цитата"
    claim["priority_queue"]["quote"] = "другая очередь"
    calls = []

    def gateway(**kwargs):
        calls.append(kwargs["request_type"])
        if kwargs["request_type"] == "decisions":
            return jev_reply(kwargs, 1)
        return SimpleNamespace(parsed={"claims_complete": True, "uncertainty": "", "claims": [claim]})

    monkeypatch.setattr(rtk3_regex_jev, "call_llm_json_with_fallback", gateway)
    monkeypatch.setattr(rtk3_regex_jev, "registered_company_inn", lambda *a: None)
    fields = await simple_extract_fields(ACT, load_profile("rtk3"), "rtk3", "run", "doc")
    row, = fields["claims"]["value"]
    assert row["priority_queue"] == "3 очередь" and row["is_salary_or_severance"] is False
    assert row["principal_debt"] == "100.00" and row["financial_sanctions"] == "8.00"
    assert fields["total_claimed_amount"]["value"] == "108.00"
    assert {key for key, _ in decisions} == {"principal_debt", "priority_queue", "is_salary_or_severance"}
    assert dict(decisions)["principal_debt"] == {
        "row": "claims/0/components/0", "value": "100 руб.", "quote": "другая цитата"
    }
    assert calls == ["decisions", "rtk3_components"]


@pytest.mark.asyncio
async def test_shared_header_is_checked_per_field(monkeypatch, decisions):
    from test_bankruptcy_application_llm import HEADER

    changed = HEADER.replace("Иванович", "Ивановиг").replace("г. Тест.", "г. Другой.")
    proposed = dict(VALUES, patronymic="Ивановиг", birth_place="Г. ДРУГОЙ", post_index=None)
    monkeypatch.setattr(llm, "call_llm_json_with_fallback", lambda **kw: answer(kw, values=proposed, header=changed))
    profile = load_profile("bankruptcy_application")
    result = await simple_extract_fields(TEXT, profile, "bankruptcy_application", "run", "doc")
    assert {key for key, _ in decisions} == {"patronymic", "birth_place"}
    assert {k: info["value"] for k, info in result.items()} == proposed
    assert not profile_field_issues(result, "bankruptcy_application", profile)


@pytest.mark.asyncio
async def test_independent_reviews_on_two_rows(monkeypatch):
    from ocr_platform.services import document_intel_service

    calls = []

    async def extract(*args, **kwargs):
        rows = [{"paid_amount": "0.00"}, {"paid_amount": "42.00"}]
        for index, row in enumerate(rows):
            assert field_review.reject(f"current_payments/rows/{index}/paid_amount", row["paid_amount"],
                                       "цитата", "ВНУТРЕННЯЯ ПРИЧИНА")
        return {"current_payments": {"value": {"rows": rows}, "validation_issue": "Не видна часть страницы."}}

    def judge(**kwargs):
        assert "ВНУТРЕННЯЯ ПРИЧИНА" not in str(kwargs)
        row = kwargs["decisions_state"]["fields"]["paid_amount"]["row"]
        calls.append(row)
        return jev_reply(kwargs, 1 if row.endswith("/0") else 0)

    monkeypatch.setattr(document_intel_service, "_extract_fields", extract)
    monkeypatch.setattr(field_review, "request_decision", judge)
    profile = {"fields": {"current_payments": {}}, "models": load_profile("financial_manager_report")["models"]}
    fields = await simple_extract_fields("Источник", profile, "financial_manager_report", "run", "doc")
    assert calls == ["current_payments/rows/0", "current_payments/rows/1"]
    issues = profile_field_issues(fields, "financial_manager_report", profile)
    assert [i.field_name for i in issues] == ["current_payments", "current_payments/rows/1/paid_amount"]
    assert fields["current_payments"]["value"]["rows"] == [{"paid_amount": "0.00"}, {"paid_amount": "42.00"}]
    assert field_review.current.get() is None


@pytest.mark.asyncio
async def test_printed_total_keeps_independent_components(monkeypatch, decisions):
    from types import SimpleNamespace

    from test_rtk3_regex_jev import ACT, MODEL_CLAIM

    from ocr_platform.services import rtk3_regex_jev

    claim = {**MODEL_CLAIM, "included_total": {"value": "109 руб.", "quote": "109 руб."}}

    def gateway(**kwargs):
        if kwargs["request_type"] == "decisions":
            return jev_reply(kwargs, 1)
        assert kwargs["request_type"] == "rtk3_components"
        return SimpleNamespace(parsed={"claims_complete": True, "uncertainty": "", "claims": [claim]})

    monkeypatch.setattr(rtk3_regex_jev, "call_llm_json_with_fallback", gateway)
    monkeypatch.setattr(rtk3_regex_jev, "registered_company_inn", lambda *a: None)
    fields = await simple_extract_fields(ACT, load_profile("rtk3"), "rtk3", "run", "doc")
    row, = fields["claims"]["value"]
    assert row["principal_debt"] == "100.00" and row["financial_sanctions"] == "8.00"
    assert row["included_total"] == "109 руб."
    assert decisions == [("included_total", {"value": "109 руб.", "quote": "109 руб.", "row": "claims/0"})]


@pytest.mark.asyncio
async def test_disputed_missing_amount_retry(monkeypatch, decisions):
    from types import SimpleNamespace

    from test_rtk3_regex_jev import ACT, MODEL_CLAIM, ORDER, PENALTY

    from ocr_platform.services import rtk3_regex_jev

    claim = {**MODEL_CLAIM, "components": [PENALTY]}
    patch = {**MODEL_CLAIM["components"][0], "quote": "иная цитата"}

    def gateway(**kwargs):
        if kwargs["request_type"] == "decisions":
            return jev_reply(kwargs, 1)
        if kwargs["request_type"] == "rtk3_principal_retry":
            return SimpleNamespace(parsed={"claim_1_principal_debt": {
                "items": [patch], "complete": True, "quote": ORDER,
            }})
        return SimpleNamespace(parsed={"claims_complete": True, "uncertainty": "", "claims": [claim]})

    monkeypatch.setattr(rtk3_regex_jev, "call_llm_json_with_fallback", gateway)
    monkeypatch.setattr(rtk3_regex_jev, "registered_company_inn", lambda *a: None)
    fields = await simple_extract_fields(ACT, load_profile("rtk3"), "rtk3", "run", "doc")
    row, = fields["claims"]["value"]
    assert row["principal_debt"] == "100.00" and row["financial_sanctions"] == "8.00"
    assert fields["total_claimed_amount"]["value"] == "108.00"
    evidence = field_review.public_evidence("rtk3", "claims", fields["claims"])
    assert evidence["components"] == {"claims/0/patch/0/principal_debt": "100 руб."}
    assert decisions == [("principal_debt", {"value": "100 руб.", "quote": "иная цитата", "row": "claims/0/patch/0"})]


@pytest.mark.asyncio
@pytest.mark.usefixtures("presence_yes")
async def test_untrusted_header_retry(monkeypatch, decisions):
    from test_bankruptcy_application_llm import HEADER

    calls = []

    def extract(**kwargs):
        calls.append(kwargs)
        return answer(kwargs, header=HEADER.replace("01.02.1990", "03.02.1990"),
                      values={"birth_date": None if len(calls) == 1 else "03.02.1990"})

    monkeypatch.setattr(llm, "call_llm_json_with_fallback", extract)
    profile = load_profile("bankruptcy_application")
    fields = await simple_extract_fields(TEXT, profile, "bankruptcy_application", "run", "doc")
    assert fields["birth_date"]["value"] == "03.02.1990"
    assert [key for key, _ in decisions] == ["birth_date"]
    assert calls[1]["user_content"] == TEXT


@pytest.mark.asyncio
async def test_report_empty_status(monkeypatch, decisions):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from test_financial_manager_report import REPORT_TEXT, model_report, src

    from ocr_platform.services import financial_manager_report as report

    data = model_report(page=1)
    data["current_payments"] = {"status": "none_declared", "rows": [], "source": src(1, "иной текст")}
    provider = MagicMock(return_value=SimpleNamespace(parsed=data, winner_model="test"))
    monkeypatch.setattr(report, "call_llm_json_with_fallback", provider)
    pid = "financial_manager_report"
    fields = await simple_extract_fields(REPORT_TEXT, load_profile(pid), pid, "run", "doc", "test.docx", content_type="docx")
    assert fields["current_payments"]["value"]["status"] == "none_declared"
    assert ("status", {"value": "none_declared", "quote": "иной текст", "row": "current_payments"}) in decisions
    provider.assert_called_once()


@pytest.mark.asyncio
async def test_completion_missing_anchor(monkeypatch, decisions):
    from types import SimpleNamespace

    from test_procedure_completion import END, HEADER, MANAGER, RELEASE, START, evidence

    from ocr_platform.services import procedure_completion

    text = f"{HEADER}\nОПРЕДЕЛИЛ:\n{START}\n{RELEASE}\n{MANAGER}\n{END}"
    key = "resolutive_part_text"
    payload = evidence()
    anchors = payload[key]["value"]
    anchors["start_quote"] = "не найдено"
    monkeypatch.setattr(procedure_completion, "call_llm_json_with_fallback",
                        lambda **kw: SimpleNamespace(parsed=payload, winner_model="test"))
    pid = "procedure_completion"
    fields = await simple_extract_fields(text, load_profile(pid), pid, "run", "doc")
    assert fields[key]["value"] is None
    assert fields[key]["field_verifications"][key]["value"] == anchors
    assert any(i.field_name == key for i in profile_field_issues(fields, pid, load_profile(pid)))


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [False, True])
async def test_disputed_document_total(monkeypatch, tmp_path, timeout):
    from types import SimpleNamespace

    from test_rtk2_contract import worker_result
    from test_rtk3_regex_jev import ACT, MODEL_CLAIM, ORDER

    from ocr_platform.services import rtk3_regex_jev

    second = ORDER.replace("1406", "1407")
    claim = {**MODEL_CLAIM, "decision_quote": second, "salary_quote": MODEL_CLAIM["salary_quote"].replace("1406", "1407")}
    total = {"amount": "217 руб.", "scope": "without_duty", "quote": "другая цитата"}
    calls = []

    def gateway(**kwargs):
        if kwargs["request_type"] == "decisions":
            return jev_reply(kwargs, 1)
        return SimpleNamespace(parsed={"claims_complete": True, "uncertainty": "",
                                       "claims": [MODEL_CLAIM, claim], "document_included_total": total})

    def verify(**kwargs):
        calls.append(kwargs)
        if timeout:
            raise TimeoutError
        return jev_reply(kwargs, 0.1)

    monkeypatch.setattr(field_review, "request_decision", verify)
    monkeypatch.setattr(rtk3_regex_jev, "call_llm_json_with_fallback", gateway)
    monkeypatch.setattr(rtk3_regex_jev, "registered_company_inn", lambda *a: None)
    profile = load_profile("rtk3")
    returned, sent, fields = await worker_result(monkeypatch, tmp_path, ACT + "\n" + second, "rtk3")
    for result in (returned, sent):
        assert result["fields"]["claims"]["evidence"]["document_included_total"] == total
        assert result["human_review_required"]
        assert "claims/document_included_total" in {i["field_name"] for i in result["validation_issues"]}
    assert [r["claimed_amount"] for r in fields["claims"]["value"]] == ["108.00", "108.00"]
    assert len(calls) == 1 + timeout and calls[0] == calls[-1]
    assert list(calls[0]["decisions_questions"]) == ["document_included_total"]
    assert fields["claims"]["evidence"]["document_included_total"] == total
    issues = profile_field_issues(fields, "rtk3", profile)
    issue, = [i for i in issues if i.field_name == "claims/document_included_total"]
    assert (issue.message == field_review.UNAVAILABLE) == timeout


@pytest.mark.asyncio
async def test_bounded_review_time(monkeypatch):
    import asyncio
    import time

    calls = []

    def unavailable(**kwargs):
        calls.append(kwargs["timeout_seconds"])
        time.sleep(min(kwargs["timeout_seconds"], 0.1))
        raise TimeoutError

    monkeypatch.setattr(field_review, "request_decision", unavailable)
    review = field_review.Review("текст", {}, "financial_manager_report", "run", "doc")
    for index in range(23):
        review.reject(f"current_payments/rows/{index}/paid_amount", "42", "42", "проверка")
    token = field_review.deadline.set(asyncio.get_running_loop().time() + 2)
    try:
        fields = await asyncio.wait_for(review.finish({"current_payments": {}}), 2)
    finally:
        field_review.deadline.reset(token)
    outcomes = fields["current_payments"]["field_verifications"]
    assert len(calls) == 46 and max(calls) < 1 and len(outcomes) == 23
    assert all(v["message"] == field_review.UNAVAILABLE for v in outcomes.values())


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["none_declared", "not_found", "unreadable", "ambiguous_cell"])
async def test_report_rows_and_status(monkeypatch, decisions, status):
    from types import SimpleNamespace

    from test_financial_manager_report import REPORT_TEXT, fact, model_report

    from ocr_platform.services import financial_manager_report as report

    data = model_report(page=1)
    ambiguous = status == "ambiguous_cell"
    if ambiguous:
        status = "unreadable"
        data["property_inventory"]["rows"][0]["name"] = fact(reason="ambiguous")
    data["property_inventory"]["status"] = status
    monkeypatch.setattr(report, "call_llm_json_with_fallback", lambda **kw: SimpleNamespace(parsed=data))
    pid = "financial_manager_report"
    fields = await simple_extract_fields(REPORT_TEXT, load_profile(pid), pid, "run", "doc", "test.docx", content_type="docx")
    table = fields["property_inventory"]["value"]
    assert table["status"] == status and len(table["rows"]) == 2
    assert [node["value"] for key, node in decisions if key == "status"] == [status]
    assert ("validation_issue" in fields["property_inventory"]) == ambiguous
    issues = profile_field_issues(fields, pid, load_profile(pid))
    assert any(i.field_name == "property_inventory" for i in issues) == ambiguous


@pytest.mark.asyncio
async def test_retry_wrong_page(monkeypatch):
    from types import SimpleNamespace

    from test_financial_manager_report import (
        OTHER_AMOUNTS,
        REPORT_TEXT,
        cell,
        payment_with_wrong_amounts,
    )

    from ocr_platform.services import financial_manager_report as report

    data = payment_with_wrong_amounts()
    table = data["current_payments"]["source"]["table"]
    pages = [report.ReportPage(1, REPORT_TEXT + "\nПрочее 7 608,38", None), report.ReportPage(2, OTHER_AMOUNTS, None)]
    monkeypatch.setattr(report, "_read_report_pages", lambda *a: pages)
    wrong = cell("7608.38", "7 608,38", 1, table, "Итого", "Непогашенный остаток")
    replies = iter([data, {"cells": [{"target_id": 1, "fact": wrong}]}])
    monkeypatch.setattr(report, "call_llm_json_with_fallback", lambda **kw: SimpleNamespace(parsed=next(replies)))
    monkeypatch.setattr(field_review, "request_decision", lambda **kw: jev_reply(kw, 0.1))
    pid = "financial_manager_report"
    fields = await simple_extract_fields("", load_profile(pid), pid, "run", "doc", "test.pdf", content_type="pdf")
    info = fields["current_payments"]
    rows = info["value"]["rows"]
    path = f"current_payments/rows/{len(rows) - 1}/unpaid_balance"
    assert rows[-1]["unpaid_balance"] == "7608.38"
    assert not info["field_verifications"][path]["accepted"]
    assert path in {i.field_name for i in profile_field_issues(fields, pid, load_profile(pid))}


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["extraction", "jev", "recovered"])
async def test_document_refusal_and_signals(monkeypatch, terminal):
    from ocr_platform.services import document_intel_service, model_json

    events, calls = [], []

    async def extract(*args, **kwargs):
        if terminal == "extraction":
            model_json.refusal_signal.get().set()
        for key in ("first", "second"):
            field_review.reject(key, "42", "42", "проверка")
        return {"first": {}, "second": {}}

    def judge(**kwargs):
        calls.append(kwargs)
        if terminal == "jev":
            kwargs["failure_details"]["code"] = "provider_refusal"
            return None
        if len(calls) == 1:
            raise TimeoutError
        return jev_reply(kwargs, 1)

    monkeypatch.setattr(document_intel_service, "_extract_fields", extract)
    monkeypatch.setattr(field_review, "request_decision", judge)
    monkeypatch.setattr(field_review.timeline, "event", lambda *args, **kw: events.append((args, kw)))
    result = await simple_extract_fields("42", {}, "rtk", "run", "doc")
    assert model_json.refusal_signal.get() is None
    assert len(calls) == {"extraction": 0, "jev": 2, "recovered": 3}[terminal]
    second = result["second"]["field_verifications"]["second"]
    assert second["attempts"] == int(terminal == "recovered")
    final = [(args[1], kw["retry"]) for args, kw in events if args[1] != "attempt_failed"]
    assert final == {"extraction": [], "jev": [("gateway_failed", 1)], "recovered": [("recovered", 1)]}[terminal]


@pytest.mark.asyncio
@pytest.mark.parametrize("final", [100, -5])
async def test_rtk_vision_dispute(monkeypatch, decisions, final):
    from unittest.mock import AsyncMock

    from test_rtk_identity import IND, OTHER, PERSON, response

    from ocr_platform.services import extraction_agent, rtk_identity

    initial, corrected = response(PERSON, IND), response(PERSON, IND)
    initial.data.amounts, initial.data.has_text_distortions = [0], True
    corrected.data.amounts = [final]
    text = f"Заявитель (кредитор): {PERSON}\nДолжник: {OTHER}, ИНН {IND}\nДело № А01-123/2026"
    monkeypatch.setattr(extraction_agent.agent_rtk_combined, "run", AsyncMock(side_effect=[initial, corrected]))
    monkeypatch.setattr(extraction_agent, "_correct_text_via_vision", AsyncMock(return_value=text))
    monkeypatch.setattr(rtk_identity, "dadata_party_suggestions", lambda *a, **k: [])
    fields = await simple_extract_fields(text, load_profile("rtk"), "rtk", "run", "doc", "test.pdf")
    assert fields["claims_amount"]["value"] == f"{final}.00"
    assert [node["value"] for key, node in decisions if key == "claims_amount"] == ([] if final > 0 else [[final]])


@pytest.mark.asyncio
@pytest.mark.usefixtures("presence_yes")
@pytest.mark.parametrize("accepted", [False, True])
async def test_passport_terminal_refusal(monkeypatch, field_judge, accepted):
    import json
    from unittest.mock import AsyncMock

    import httpx
    from test_passport_vision import answer as passport_answer
    from test_passport_vision import passport_values

    field_judge.score = .95 if accepted else .1
    profile = load_profile("passport_main")
    values = {k: v for k, v in passport_values().items() if k in profile["fields"]}
    values.update(passport_number="12345", passport_series=None)
    payload = passport_answer(profile, **values)
    request = httpx.Request("POST", "https://test.invalid")
    provider = AsyncMock(side_effect=[
        httpx.Response(200, request=request, json={"choices": [
            {"finish_reason": "stop", "message": {"content": json.dumps(payload)}}]}),
        httpx.Response(200, request=request, json={"choices": [{"finish_reason": "content_filter", "message": {}}]}),
    ])
    monkeypatch.setattr(httpx.AsyncClient, "post", provider)
    fields = await simple_extract_fields(payload["raw_text"], profile, "passport_main", "run", "doc",
                                         "test.docx", content_type="docx")
    assert provider.await_count == 2
    field_judge.assert_called_once()
    prompt = provider.await_args_list[1].kwargs["json"]["messages"][0]["content"][0]["text"]
    assert ('"passport_number": "12345"' in prompt) is accepted
    assert fields["passport_number"]["value"] == "12345"
    verdict = fields["passport_number"]["field_verifications"]["passport_number"]
    assert verdict["attempts"] == 1 and verdict["accepted"] is accepted
    issues = profile_field_issues(fields, "passport_main", profile)
    assert any(i.field_name == "passport_series" for i in issues)
    assert any(i.code == "llm_extraction_failed" for i in issues)
    assert any(i.field_name == "passport_number" and i.code == field_review.REVIEW_CODE for i in issues) is not accepted


@pytest.mark.asyncio
@pytest.mark.parametrize("duplicate,score", [(True, 1), (True, 0.1), (False, 0.1)])
async def test_rtk3_reported_order(monkeypatch, tmp_path, duplicate, score):
    from types import SimpleNamespace

    from test_rtk2_contract import worker_result
    from test_rtk3_regex_jev import ACT, MODEL_CLAIM

    from ocr_platform.services import rtk3_regex_jev as service

    wrong = {**MODEL_CLAIM, "included_total": {"value": "108 руб.", "quote": "иная цитата"}}
    claims = [MODEL_CLAIM, MODEL_CLAIM] if duplicate else [wrong]

    def gateway(**kwargs):
        if kwargs["request_type"] == "decisions":
            return jev_reply(kwargs, 1)
        return SimpleNamespace(parsed={"claims_complete": True, "uncertainty": "", "claims": claims})

    monkeypatch.setattr(field_review, "request_decision", lambda **kw: jev_reply(kw, score))
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    monkeypatch.setattr(service, "registered_company_inn", lambda *a: None)
    returned, sent, stored = await worker_result(monkeypatch, tmp_path, ACT, "rtk3")
    for fields in (returned["fields"], sent["fields"], stored):
        rows = fields["claims"]["value"]
        assert len(rows) == len(claims)
        if duplicate:
            assert fields["total_claimed_amount"]["value"] is None
        else:
            assert rows[0]["included_total"] == "108 руб." and rows[0]["claimed_amount"] == "108.00"
    for payload in (returned, sent):
        assert payload["human_review_required"]
        issues = payload["validation_issues"]
        if duplicate:
            assert any("Повтор требования" in issue["message"] for issue in issues)
        else:
            assert any(issue["field_name"] == "claims/0/included_total" for issue in issues)


@pytest.mark.asyncio
async def test_prior_cost_dispute(monkeypatch, decisions):
    from types import SimpleNamespace

    from test_rtk3_regex_jev import ACT, MODEL_CLAIM, ORDER, PENALTY

    from ocr_platform.services import rtk3_regex_jev as service

    quote = "100 руб. судебных расходов"
    original = "100 руб. основного долга"
    part = {"kind": "prior_cost", "amount": "100 руб.", "quote": quote}
    claim = {**MODEL_CLAIM, "decision_quote": ORDER.replace(original, quote), "components": [part, PENALTY]}

    def gateway(**kwargs):
        if kwargs["request_type"] == "decisions":
            return jev_reply(kwargs, 1)
        return SimpleNamespace(parsed={"claims_complete": True, "uncertainty": "", "claims": [claim]})

    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    monkeypatch.setattr(service, "registered_company_inn", lambda *a: None)
    profile = load_profile("rtk3")
    fields = await simple_extract_fields(ACT.replace(original, quote), profile, "rtk3", "run", "doc")
    assert decisions == [("principal_debt", {"row": "claims/0/components/0", "value": "100 руб.", "quote": quote})]
    assert not any("происхождение" in i.message for i in profile_field_issues(fields, "rtk3", profile))


@pytest.mark.asyncio
async def test_index_does_not_confirm_passport_number(monkeypatch):
    from test_bankruptcy_application_llm import HEADER

    calls = []

    def extract(**kwargs):
        return answer(kwargs, header=HEADER.replace("001234", "123456"), values={"passport_number": "123456"})

    def verify(**kwargs):
        calls.extend(kwargs["decisions_questions"])
        return jev_reply(kwargs, 0.1)

    monkeypatch.setattr(llm, "call_llm_json_with_fallback", extract)
    monkeypatch.setattr(field_review, "request_decision", verify)
    pid = "bankruptcy_application"
    profile = load_profile(pid)
    fields = await simple_extract_fields(TEXT, profile, pid, "run", "doc")
    assert calls == ["passport_number"]
    assert fields["passport_number"]["value"] == "123456"
    assert [i.field_name for i in profile_field_issues(fields, pid, profile)] == ["passport_number"]


@pytest.mark.asyncio
@pytest.mark.parametrize("score", [0.1, 0.9])
async def test_mismatched_registry_source(monkeypatch, score):
    from unittest.mock import AsyncMock

    from test_rtk_identity import IND, PERSON, person, response

    from ocr_platform.services import extraction_agent, rtk_identity

    proposed = "123456789012"
    provider = AsyncMock(return_value=response("ИП " + PERSON, proposed))
    monkeypatch.setattr(extraction_agent.agent_rtk_combined, "run", provider)
    monkeypatch.setattr(rtk_identity, "dadata_party_suggestions", lambda *a, **k: [person()])
    monkeypatch.setattr(field_review, "request_decision", lambda **kw: jev_reply(kw, score))
    text = f"Кредитор: ИП {PERSON} (ИНН {IND})\nДело № А01-123/2026"
    fields = await simple_extract_fields(text, load_profile("rtk"), "rtk", "run", "doc")
    info = fields["creditor_inn"]
    assert info["value"] == proposed
    assert info["source"] == "rtk_combined"
    assert info["field_verifications"]["creditor_inn"]["accepted"] == (score > 0.6)
    assert ("creditor_inn" in {i.field_name for i in profile_field_issues(fields, "rtk")}) == (score < 0.6)
