"""An explicit required null is a different question from a disputed value."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from test_rtk2_contract import DUTY, FILING, TEXT, fields, worker_result

from ocr_platform.orchestration.router import load_profile
from ocr_platform.services import extraction_agent, field_review
from ocr_platform.services.document_intel_service import simple_extract_fields
from ocr_platform.services.quality_service import compute_quality_scores
from ocr_platform.services.validation_service import profile_field_issues, review_requirement, validate_fields

DATE = "creditor_application_date"
PROC = "procedure_type"


@pytest.fixture(params=[None, "null", ""], ids=["absent", "string-null", "empty"])
def missing(request):
    return request.param


def reply(**changes):
    data = {}
    for key, info in fields().items():
        data.update({key: info["value"], key + "_confidence": .95, key + "_reasoning": "Из текста"})
    data.update(creditor_name_quote=FILING, creditor_application_date_quote=FILING,
                review_required_quote=DUTY, has_text_distortions=False, decision_date="04.09.2026",
                hearing_date=None, hearing_date_candidates=[])
    data.update(changes)
    return SimpleNamespace(data=extraction_agent.Rtk2Result.model_validate(data))


def score(key, value):
    return SimpleNamespace(parsed={"answers": {key: {"type": "noul", "noul": value}}})


def test_rtk2_required_retry_values(missing):
    profile = load_profile("rtk2")
    keys = [name for name, spec in profile["fields"].items()
            if spec["required"] and name in extraction_agent.Rtk2Result.model_fields]
    original = reply().data.model_dump()
    for key in keys:
        retry = extraction_agent._rtk2_retry_type([key])
        payload = {name: original[name] for name in retry.model_fields}
        payload[key] = missing
        assert retry.model_validate(payload).model_dump() == {**payload, key: None}
    assert reply(review_required=False).data.review_required is False


@pytest.mark.parametrize("partial", [True, False], ids=["partial", "full"])
def test_empty_finding_in_model_reply(partial, missing):
    from ocr_platform.services import model_json
    from ocr_platform.services.rtk3_evidence import Fact
    from pydantic import create_model

    schema = create_model("Debtor", debtor_inn=(Fact, ...))
    payload = {"debtor_inn": {"value": missing, "quote": ""}}
    with pytest.raises(model_json.LlmResponseFailure, match="empty_fields"):
        model_json.validate_fields_reply(payload, schema, partial=partial)
    model_json.validate_fields_reply(payload, schema, partial=partial, allow_absent=True)
    assert payload["debtor_inn"]["value"] == missing


def setup_agent(monkeypatch, *responses):
    agent = AsyncMock(side_effect=responses)
    monkeypatch.setattr(extraction_agent.agent_rtk2_combined, "run", agent)
    monkeypatch.setattr(extraction_agent, "get_field_instruction", lambda *a, **kw: "instruction")
    monkeypatch.setattr(extraction_agent, "_get_lf_client", lambda: None)
    return agent


@pytest.mark.asyncio
async def test_optional_procedure_worker(monkeypatch, tmp_path, missing):
    agent = setup_agent(monkeypatch, reply(procedure_type=missing))
    judge = Mock()
    monkeypatch.setattr(field_review, "request_presence", judge)
    returned, sent, stored = await worker_result(monkeypatch, tmp_path, TEXT)
    agent.assert_awaited_once()
    judge.assert_not_called()
    assert stored[PROC]["value"] is None
    assert not stored[PROC].get("empty_field_retries")
    for result in (returned, sent):
        assert result["fields"][PROC]["value"] is None
        assert result["validation_status"] == "ok"
        assert not result["validation_issues"]
        assert result["human_review_required"] is False


@pytest.mark.asyncio
async def test_presence_worker(monkeypatch, tmp_path, missing):
    text = TEXT.replace("28.08.2026 ", "") + " Введена реализация имущества."
    agent = setup_agent(monkeypatch, reply(creditor_application_date=missing, procedure_type=missing,
                                         creditor_name_quote=FILING[11:]),
                        reply(creditor_name="Другой", debtor_full_name="Другой"))
    def assess(**request):
        key, = request["decisions_questions"]
        return score(key, {DATE: .1, PROC: .95}[key])

    judge = Mock(side_effect=assess)
    monkeypatch.setattr(field_review, "request_presence", judge)
    returned, sent, stored = await worker_result(monkeypatch, tmp_path, text)
    judge.assert_called_once()
    kw = judge.call_args.kwargs
    assert kw["single_attempt"] is True
    assert kw["decisions_state"] == {"document": text, "fields": {DATE: {"value": None}}}
    assert list(kw["decisions_questions"]) == [DATE]
    agent.assert_awaited_once()
    assert stored[DATE]["presence_check"]["status"] == "absent"
    assert not stored[DATE].get("empty_field_retries")
    assert not stored[PROC].get("presence_check")
    assert not stored[PROC].get("empty_field_retries")
    for result in (returned, sent):
        assert result["fields"][DATE]["value"] is None
        assert result["fields"][PROC]["value"] is None
        assert result["fields"]["debtor_full_name"]["value"] == "Иванов Иван Иванович"
        assert result["validation_status"] == "errors"
        assert result["human_review_required"] is True
        assert result["human_review_reason"] == field_review.REVIEW_CODE
        issue, = result["validation_issues"]
        assert issue["field_name"] == DATE and issue["code"] == field_review.REVIEW_CODE
        assert "отсутствие" in issue["message"] and "сверка" in issue["message"]


@pytest.mark.asyncio
async def test_processing_date_requires_review(monkeypatch, tmp_path, field_judge):
    stamp = ("Акционерное общество «Банк Русский Стандарт» подало заявление "
             "№ 123 от 27.08.2026, обработано судом 29.08.2026.")
    text = TEXT.replace(FILING, stamp) + " Введена реализация имущества."
    proposal = "29.08.2026"
    setup_agent(monkeypatch, reply(creditor_application_date=proposal,
                                   creditor_application_date_quote=stamp, creditor_name_quote=stamp))
    field_judge.score = .1
    returned, sent, stored = await worker_result(monkeypatch, tmp_path, text)
    field_judge.assert_called_once()
    assert field_judge.call_args.kwargs["decisions_state"]["fields"] == {DATE: {"value": proposal, "quote": stamp}}
    assert stored[DATE]["value"] == proposal and not stored[DATE]["field_verifications"][DATE]["accepted"]
    for result in (returned, sent):
        assert result["fields"][DATE]["value"] == proposal
        assert result["human_review_required"] and result["validation_status"] == "errors"
        assert [issue["field_name"] for issue in result["validation_issues"]] == [DATE]


@pytest.mark.asyncio
@pytest.mark.parametrize("probability", [.51, .55, .61, .48, .47, .29])
async def test_receipt_only_requires_review(monkeypatch, tmp_path, probability):
    receipt = ("28.08.2026 в суд поступило заявление кредитора Акционерное общество «Банк Русский Стандарт» "
               "№ 123 от 27.08.2026, обработано судом 29.08.2026.")
    text = TEXT.replace(FILING, receipt) + " Введена реализация имущества."
    missing = reply(creditor_application_date=None, creditor_application_date_quote="", creditor_name_quote=receipt)
    agent = setup_agent(monkeypatch, missing, missing)
    judge = Mock(return_value=score(DATE, probability))
    monkeypatch.setattr(field_review, "request_presence", judge)
    returned, sent, stored = await worker_result(monkeypatch, tmp_path, text)
    expected = "present" if probability == .61 else "absent" if probability == .29 else "uncertain"
    assert stored[DATE]["presence_check"]["status"] == expected
    question = judge.call_args.kwargs["decisions_questions"][DATE]["instructions"]
    assert "только поступление в суд, данные есть" in question and "обработка судом" in question
    assert judge.call_count == 1 and agent.await_count == 1 + int(expected == "present")
    for result in (returned, sent):
        assert result["fields"][DATE]["value"] is None
        assert result["human_review_required"] is True
        assert result["human_review_reason"] == field_review.REVIEW_CODE
        assert result["validation_status"] == "errors"
        assert [(i["field_name"], i["code"]) for i in result["validation_issues"]] == [(DATE, field_review.REVIEW_CODE)]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["null", "unavailable", "second", "uncertain", "invalid", "error"])
async def test_unresolved(monkeypatch, mode, missing):
    first = reply(creditor_application_date=missing)
    second = reply(creditor_application_date="23.08.2026") if mode == "invalid" else first
    agent = setup_agent(monkeypatch, first, TimeoutError() if mode == "error" else second)
    scores = {"second": [TimeoutError(), score(DATE, .01)], "unavailable": [None, score(DATE, True)],
              "uncertain": [score(DATE, .5)]}.get(mode, [score(DATE, 1)])
    judge = Mock(side_effect=scores)
    verify = Mock(return_value=score(DATE, .1))
    monkeypatch.setattr(field_review, "request_presence", judge)
    monkeypatch.setattr(field_review, "request_decision", verify)
    profile = load_profile("rtk2")
    result = await simple_extract_fields(TEXT, profile, "rtk2", "run", "doc")
    assert judge.call_count == len(scores)
    assert agent.await_count == (2 if mode in {"null", "invalid", "error"} else 1)
    assert verify.call_count == int(mode == "invalid")
    assert result[DATE]["value"] == ("23.08.2026" if mode == "invalid" else None)
    issues = validate_fields(result, "rtk2", profile)[1]
    assert [i.field_name for i in issues] == [DATE]
    assert review_requirement(.99, issues)[0] is True
    if mode == "unavailable":
        assert issues[0].message == field_review.UNAVAILABLE


PROFILES = [
    "rtk", "rtk2", "rtk3", "court_decision_ru", "bankruptcy_application", "passport_main",
    "passport_registration", "procedure_completion", "financial_manager_report",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("profile_id", PROFILES)
@pytest.mark.parametrize("status", ["absent", "uncertain", "present"])
async def test_profile_fields(monkeypatch, profile_id, status):
    present = status == "present"
    profile = load_profile(profile_id)
    required = {key for key, spec in profile["fields"].items() if spec["required"]}
    review = field_review.Review(TEXT, profile, profile_id, "run", "doc")

    def decide(**kw):
        key, = kw["decisions_questions"]
        assert kw["decisions_state"] == {"document": TEXT, "fields": {key: {"value": None}}}
        return score(key, {"absent": .0, "uncertain": .5, "present": 1.0}[status])

    judge = Mock(side_effect=decide)
    monkeypatch.setattr(field_review, "request_presence", judge)
    retry = await review.select_retry(set(profile["fields"]), None)
    assert retry == (required if present else set())
    assert not await review.select_retry(required, None)
    assert judge.call_count == len(required)
    assert set(review.presence) == required
    result = await review.finish({name: {"value": None} for name in required})
    issues = validate_fields(result, profile_id, profile)[1]
    for checks in (issues, profile_field_issues(result, profile_id)):
        affected = [i.field_name for i in checks if i.code == field_review.REVIEW_CODE and i.severity == "error"]
        assert sorted(affected) == sorted(required)
        assert review_requirement(1.0, checks)[0] is True
    for key in required:
        assert result[key]["presence_check"]["status"] == status
        assert result[key]["value"] is None and result[key]["validation_issue"]
        assert field_review.confirmed_absent(result[key]) is (status == "absent")


@pytest.mark.parametrize("option", ["required_fields", "required_value_fields", None])
def test_stored_absence_is_not_a_filled_value(option):
    stored = fields()
    stored["case_number"]["value"] = "А71-8761/2026"
    stored[DATE] = {"value": None, "presence_check": {"status": "absent"}}
    checks = profile_field_issues(stored, "rtk2")
    assert [(i.field_name, i.code) for i in checks] == [(DATE, field_review.REVIEW_CODE)]
    assert review_requirement(1.0, checks) == (True, field_review.REVIEW_CODE)
    options = {option: {DATE}} if option else {}
    assert compute_quality_scores(TEXT, {DATE: stored[DATE]}, **options)[1] == 0


@pytest.mark.asyncio
async def test_optional_null_and_confirmed_filing(monkeypatch):
    agent = setup_agent(monkeypatch, reply(financial_manager_full_name=None))
    judge = Mock()
    monkeypatch.setattr(field_review, "request_presence", judge)
    profile = load_profile("rtk2")
    result = await simple_extract_fields(TEXT, profile, "rtk2", "run", "doc")
    assert result[DATE]["value"] == "28.08.2026"
    assert result["financial_manager_full_name"]["value"] is None
    assert not result[DATE].get("presence_check")
    judge.assert_not_called()
    agent.assert_awaited_once()
    status, issues = validate_fields(result, "rtk2", profile)
    assert status == "ok" and not issues
    assert review_requirement(.99, issues) == (False, None)


@pytest.mark.asyncio
async def test_no_source(monkeypatch):
    judge = Mock()
    monkeypatch.setattr(field_review, "request_presence", judge)
    review = field_review.Review("", load_profile("rtk2"), "rtk2", "run", "doc")
    assert not await review.select_retry({DATE}, None)
    judge.assert_not_called()
    result = await review.finish({DATE: {"value": None}})
    assert result[DATE]["presence_check"]["status"] == "no_text"
    assert result[DATE]["validation_issue"]


@pytest.mark.asyncio
async def test_retry_rejection_confirmed(monkeypatch):
    agent = setup_agent(monkeypatch, reply(creditor_application_date=None), reply(creditor_application_date="23.08.2026"))
    judge = Mock(return_value=score(DATE, 1))
    verify = Mock(return_value=score(DATE, 1))
    monkeypatch.setattr(field_review, "request_presence", judge)
    monkeypatch.setattr(field_review, "request_decision", verify)
    profile = load_profile("rtk2")
    result = await simple_extract_fields(TEXT, profile, "rtk2", "run", "doc")
    assert judge.call_count == verify.call_count == 1
    assert agent.await_count == 2
    assert result[DATE]["value"] == "23.08.2026"
    assert not validate_fields(result, "rtk2", profile)[1]


@pytest.fixture
def no_data(monkeypatch):
    def decide(**kw):
        key, = kw["decisions_questions"]
        assert kw["decisions_state"]["document"].strip()
        assert "image_parts" not in kw
        return score(key, 0)
    judge = Mock(side_effect=decide)
    monkeypatch.setattr(field_review, "request_presence", judge)
    return judge


@pytest.mark.asyncio
@pytest.mark.parametrize("profile_id,key", [("passport_main", "birth_place"),
                                            ("passport_registration", "registration_address")])
async def test_passport_presence(monkeypatch, no_data, profile_id, key, missing):
    import json

    import httpx
    from test_field_retries import passport_answer

    profile = load_profile(profile_id)
    answer = passport_answer(profile, **{key: missing})
    provider = AsyncMock(return_value=httpx.Response(200, request=httpx.Request("POST", "https://test.invalid"),
        json={"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(answer)}}]}))
    monkeypatch.setattr(httpx.AsyncClient, "post", provider)
    result = await simple_extract_fields(TEXT, profile, profile_id, "run", "doc", "test.txt", content_type="text")
    assert no_data.call_count == provider.await_count == 1
    assert no_data.call_args.kwargs["decisions_state"]["document"] == TEXT
    assert field_review.confirmed_absent(result[key])


@pytest.mark.asyncio
async def test_rtk_presence(monkeypatch, no_data, missing):
    from test_rtk_identity import BANK, response

    from ocr_platform.services import rtk_identity

    data = response(BANK, None)
    data.data = extraction_agent.RtkCombinedResult.model_validate({**vars(data.data), "grounds": missing})
    provider = AsyncMock(return_value=data)
    monkeypatch.setattr(extraction_agent.agent_rtk_combined, "run", provider)
    monkeypatch.setattr(rtk_identity, "dadata_party_suggestions", lambda *a, **k: [])
    text = f"Кредитор: {BANK}\nДело № А01-123/2026"
    result = await simple_extract_fields(text, load_profile("rtk"), "rtk", "run", "doc")
    assert field_review.confirmed_absent(result["grounds"])
    assert no_data.call_count == provider.await_count == 1
    assert result["claims_amount"]["value"] == "500.00"


@pytest.mark.asyncio
async def test_rtk3_presence(monkeypatch, no_data, missing):
    from ocr_platform.services import rtk3_regex_jev as service

    def request(**kw):
        if kw["request_type"] == "decisions":
            return None
        payload = {"debtor_inn": {"value": missing, "quote": ""},
                   "creditor": {"value": "Банк Русский Стандарт", "quote": FILING}}
        kw["validate_reply"](payload, False)
        return SimpleNamespace(parsed=payload, winner_model="test")

    gateway = Mock(side_effect=request)
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    result = await simple_extract_fields(TEXT, load_profile("rtk3"), "rtk3", "run", "doc")
    assert field_review.confirmed_absent(result["debtor_inn"])
    assert no_data.call_count == 1
    assert not result["debtor_inn"].get("external_data_required")
    assert sum(c.kwargs["request_type"] == "rtk3_components" for c in gateway.call_args_list) == 1


@pytest.mark.asyncio
async def test_court_presence(monkeypatch, no_data, missing):
    from test_court_selective_llm import field

    from ocr_platform.services import court_selective_llm

    profile = load_profile("court_decision_ru").copy()
    key = "decision_date"
    profile["fields"] = {key: {**profile["fields"][key], "regex_jev_mode": "direct_llm"}}
    provider = Mock(return_value=SimpleNamespace(parsed={key: field(missing, evidence="")}, winner_model="test"))
    monkeypatch.setattr(court_selective_llm, "call_llm_json_with_fallback", provider)
    result = await simple_extract_fields(TEXT, profile, "court_decision_ru", "run", "doc")
    assert no_data.call_count == provider.call_count == 1
    assert field_review.confirmed_absent(result[key])


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["financial_manager_full_name", "procedure_end_date_is_calculated"])
async def test_court_optional_placeholder(monkeypatch, missing, key):
    from ocr_platform.services import court_selective_llm
    from test_court_calculated_flag import CASES, HEADER
    from test_court_selective_llm import field

    profile = load_profile("court_decision_ru").copy()
    profile["fields"] = {key: profile["fields"][key]}
    text = HEADER + CASES[2][0]
    provider = Mock(return_value=SimpleNamespace(parsed={key: field(missing, evidence="")}, winner_model="test"))
    monkeypatch.setattr(court_selective_llm, "call_llm_json_with_fallback", provider)
    judge = Mock(return_value=None)
    monkeypatch.setattr(field_review, "request_presence", judge)
    monkeypatch.setattr(field_review, "request_decision", judge)
    result = await simple_extract_fields(text, profile, "court_decision_ru", "run", "doc")
    assert provider.call_count == 1
    judge.assert_not_called()
    assert result[key]["value"] is None
    assert not result[key].get("validation_issue")


@pytest.mark.asyncio
async def test_application_presence(monkeypatch, no_data, missing):
    from test_bankruptcy_application_llm import TEXT as application
    from test_bankruptcy_application_llm import answer

    from ocr_platform.services import bankruptcy_application_llm

    key = "birth_place"
    provider = Mock(side_effect=lambda **kw: answer(kw, values={key: missing}))
    monkeypatch.setattr(bankruptcy_application_llm, "call_llm_json_with_fallback", provider)
    pid = "bankruptcy_application"
    result = await simple_extract_fields(application, load_profile(pid), pid, "run", "doc")
    assert no_data.call_count == provider.call_count == 1
    assert no_data.call_args.kwargs["decisions_state"]["document"] == application
    assert field_review.confirmed_absent(result[key])


def test_excluded_creditor_nulls_preserve_restriction(missing):
    from ocr_platform.services import procedure_completion as completion

    text = "Не применять освобождение к требованиям публичного акционерного общества «Сбербанк России» по акту от 19 ноября 2024 года."
    names = ("creditor_name", "creditor_inn", "amount", "basis_act_date")
    item = completion.ExcludedCreditor(**dict.fromkeys(names, missing), restriction_text=text, basis_text=text)
    expected = dict.fromkeys(names) | {"restriction_text": text, "basis_text": text}
    assert item.model_dump() == expected
    pid = "procedure_completion"
    review = field_review.Review(text, load_profile(pid), pid, "run", "doc")
    token = field_review.current.set(review)
    try:
        output = {}
        completion._excluded_creditors([item], text, output)
        assert output["value"] == [expected]
        assert not review.disputes
    finally:
        field_review.current.reset(token)


@pytest.mark.asyncio
async def test_completion_presence(monkeypatch, no_data, missing):
    import test_procedure_completion as sample

    from ocr_platform.services import procedure_completion

    text = f"{sample.HEADER}\nОПРЕДЕЛИЛ:\n{sample.START}\n{sample.RELEASE}\n{sample.MANAGER}\n{sample.END}"
    payload = sample.evidence(judicial_act_date=sample.fact(),
                              document_is_completion_act=sample.fact(True, "ОПРЕДЕЛИЛ: " + sample.START, "resolutive_part"))
    payload["judicial_act_date"]["value"] = missing
    provider = Mock(return_value=SimpleNamespace(parsed=payload, winner_model="test"))
    monkeypatch.setattr(procedure_completion, "call_llm_json_with_fallback", provider)
    pid = "procedure_completion"
    result = await simple_extract_fields(text, load_profile(pid), pid, "run", "doc")
    assert no_data.call_count == provider.call_count == 1
    assert field_review.confirmed_absent(result["judicial_act_date"])


@pytest.mark.asyncio
async def test_report_presence(monkeypatch, no_data, field_judge, missing):
    from test_financial_manager_report import REPORT_TEXT, fact, model_report

    from ocr_platform.services import financial_manager_report

    data = model_report(page=1)
    data["report_date"] = fact()
    data["report_date"]["value"] = missing
    provider = Mock(return_value=SimpleNamespace(parsed=data, winner_model="test"))
    monkeypatch.setattr(financial_manager_report, "call_llm_json_with_fallback", provider)
    pid = "financial_manager_report"
    result = await simple_extract_fields(REPORT_TEXT, load_profile(pid), pid, "run", "doc", "test.docx", content_type="docx")
    assert field_review.confirmed_absent(result["report_date"])
    assert no_data.call_count == 1
    assert not any(c.kwargs["task_name"] == "financial_manager_report_required_retry" for c in provider.call_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("present", [True, False], ids=["present", "absent"])
async def test_only_missing_case(monkeypatch, present, missing):
    from ocr_platform.services import case_lookup, rtk3_regex_jev

    number = "А01-123/2026"
    text = "Дело № " + number + "-2"
    profile = load_profile("rtk3")
    result = {"case_number": {"value": number}, "document_case_number": {"value": None}}
    judge = Mock(return_value=score("document_case_number", float(present)))
    gateway = Mock(side_effect=[SimpleNamespace(parsed={"case_number": missing, "quote": None}),
                                SimpleNamespace(parsed={"case_number": number + "-2", "quote": text})])
    monkeypatch.setattr(field_review, "request_presence", judge)
    monkeypatch.setattr(case_lookup, "call_llm_json_with_fallback", gateway)
    review = field_review.Review(text, profile, "rtk3", "run", "doc")
    token = field_review.current.set(review)
    try:
        await rtk3_regex_jev._recover_numbers(text, profile["models"]["llm_extraction"], result)
        result = await review.finish(result)
    finally:
        field_review.current.reset(token)
    assert list(judge.call_args.kwargs["decisions_questions"]) == ["document_case_number"]
    assert judge.call_count == 1 and gateway.call_count == 1 + int(present)
    assert result["case_number"] == {"value": number}
    assert result["document_case_number"]["value"] == (number + "-2" if present else None)


def test_required_inventory_matches_yaml():
    from pathlib import Path

    import yaml

    root = Path(__file__).resolve().parents[2]
    wiki = (root.parent / "docs/wiki/REQUIRED_FIELDS.md").read_text(encoding="utf-8")
    for path in (root / "src/ocr_platform/config/pipelines/profiles").glob("*.yaml"):
        fields = yaml.safe_load(path.read_text(encoding="utf-8"))["fields"]
        names = {name for name, cfg in fields.items() if cfg.get("required")}
        section = wiki.split("## `" + path.stem + "` (" + str(len(names)) + ")", 1)[1].split("\n## ", 1)[0]
        assert {line.split("`")[1] for line in section.splitlines() if line.startswith("- `")} == names


@pytest.mark.asyncio
@pytest.mark.parametrize("disputed", [False, True], ids=["clear", "dispute"])
async def test_main_number_retry_budget(monkeypatch, presence_yes, field_judge, disputed):
    import asyncio

    from ocr_platform.services import case_lookup, rtk3_regex_jev

    base = "А01-123/2026"
    full = base + "-2"
    text = "Дело № " + full
    profile = load_profile("rtk3")
    result = {"case_number": {"value": None}, "document_case_number": {"value": full}}
    gateway = Mock(side_effect=[SimpleNamespace(parsed={"case_number": None, "quote": None}),
                                SimpleNamespace(parsed={"case_number": full, "quote": "Ошибка" if disputed else text})])
    field_judge.score = .95
    monkeypatch.setattr(case_lookup, "call_llm_json_with_fallback", gateway)
    review = field_review.Review(text, profile, "rtk3", "run", "doc")
    token = field_review.current.set(review)
    limit = field_review.deadline.set(asyncio.get_running_loop().time() + 10)
    try:
        await rtk3_regex_jev._recover_numbers(text, profile["models"]["llm_extraction"], result)
        result = await review.finish(result)
    finally:
        field_review.deadline.reset(limit)
        field_review.current.reset(token)
    assert list(presence_yes.call_args.kwargs["decisions_questions"]) == ["case_number"]
    # Subtracting two monotonic clock readings can round the 30% budget up.
    assert 0 < presence_yes.call_args.kwargs["timeout_seconds"] <= 3 + 1e-9
    assert result["case_number"]["value"] == base
    assert result["document_case_number"] == {"value": full}
    assert presence_yes.call_count == 1 and gateway.call_count == 2
    assert field_judge.call_count == int(disputed)
    if disputed:
        verdict = result["case_number"]["field_verifications"]["case_number"]
        assert verdict["value"] == full and verdict["accepted"]


@pytest.mark.asyncio
@pytest.mark.parametrize("count,amounts", [
    (1, []), (None, [500]), (1, None), (None, None), ("null", "null"),
], ids=["empty", "no-count", "no-list", "null", "string-null"])
async def test_rtk_amount_components(monkeypatch, no_data, count, amounts):
    from test_rtk_identity import BANK, response

    from ocr_platform.services import rtk_identity

    data = response(BANK, None)
    data.data = extraction_agent.RtkCombinedResult.model_validate({
        **vars(data.data), "commitments_count": count, "amounts": amounts, "document_total_quote": "null",
    })
    assert data.data.document_total_quote is None
    retry = AsyncMock(return_value=SimpleNamespace(data=SimpleNamespace(
        commitments_count=None, amounts=None, confidence=0, reasoning="Не установлено",
    )))
    monkeypatch.setattr(extraction_agent.agent_claims_amount, "run", retry)
    monkeypatch.setattr(extraction_agent.agent_rtk_combined, "run", AsyncMock(return_value=data))
    monkeypatch.setattr(rtk_identity, "dadata_party_suggestions", lambda *a, **k: [])
    text = f"Кредитор: {BANK}\nДело № А01-123/2026"
    profile = load_profile("rtk")
    result = await simple_extract_fields(text, profile, "rtk", "run", "doc")
    assert result["claims_amount"]["value"] is None
    if amounts in (None, "null") and count in (None, "null"):
        retry.assert_not_called()
        assert field_review.confirmed_absent(result["claims_amount"])
        assert no_data.call_count == 1
    else:
        no_data.assert_not_called()
        retry.assert_awaited_once()
        assert any(i.field_name == "claims_amount" and i.code == field_review.REVIEW_CODE
                   for i in validate_fields(result, "rtk", profile)[1])


@pytest.mark.asyncio
async def test_rtk3_present_retry(monkeypatch, presence_yes, field_judge):
    import json

    from ocr_platform.services import rtk3_regex_jev as service

    text = TEXT + "\n" + "Приложение.\n" * 1050 + "Конец документа"

    def request(**kw):
        if kw["request_type"] == "rtk3_document_facts_retry":
            assert kw["mlflow_params"]["requested_fields"] == "debtor_inn"
            data = {"debtor_inn": {"value": "500100732259", "quote": "ИНН 500100732259"}}
        elif kw["request_type"] == "rtk3_components":
            data = {"debtor_inn": {"value": None, "quote": ""},
                    "creditor": {"value": "Банк Русский Стандарт", "quote": FILING}}
        else:
            return None
        assert json.loads(kw["user_content"])["document"] == text
        kw["validate_reply"](data, False)
        return SimpleNamespace(parsed=data, winner_model="test")

    gateway = Mock(side_effect=request)
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    monkeypatch.setattr(service, "dadata_party_suggestions", lambda *a, **k: [])
    result = await simple_extract_fields(text, load_profile("rtk3"), "rtk3", "run", "doc")
    assert presence_yes.call_count == 1
    assert sum(c.kwargs["request_type"] == "rtk3_document_facts_retry" for c in gateway.call_args_list) == 1
    assert result["debtor_inn"]["empty_field_retries"] == 1
    assert result["debtor_inn"]["value"] == "500100732259"
    assert not result["debtor_inn"]["field_verifications"]["debtor_inn"]["accepted"]
