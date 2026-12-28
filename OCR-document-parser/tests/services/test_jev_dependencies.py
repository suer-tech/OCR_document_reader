"""Decisions about a prerequisite must precede consumption of its value."""
import asyncio
from collections import Counter
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from test_required_presence import reply, score, setup_agent
from test_rtk2_contract import TEXT
from test_rtk_identity import BANK, ORG, bank_row, response

from ocr_platform.orchestration.router import load_profile
from ocr_platform.services import (
    document_intel_service,
    extraction_agent,
    field_review,
    rtk3_regex_jev,
    rtk_identity,
)
from ocr_platform.services.document_intel_service import simple_extract_fields


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["rtk", "rtk3"])
@pytest.mark.parametrize("answers", [(.95,), (None, .95), (.1,), (None, None)])
async def test_creditor_dependency(monkeypatch, profile, answers):
    events = []
    attempts = iter(answers)

    def judge(**kw):
        key, = kw["decisions_questions"]
        assert key == "creditor"
        events.append(key)
        value = next(attempts)
        if value is None:
            raise TimeoutError
        return score(key, value)

    def registry(query, **kwargs):
        events.append(query)
        row = bank_row()
        row["data"]["state"] = {"status": "ACTIVE"}
        return [row]

    monkeypatch.setattr(field_review, "request_decision", judge)
    text = f"Дело № А71-8761/2026\nЗаявление\nПросим включить требование {BANK}."
    if profile == "rtk":
        monkeypatch.setattr(rtk_identity, "dadata_party_suggestions", registry)
        monkeypatch.setattr(extraction_agent.agent_rtk_combined, "run", AsyncMock(return_value=response(BANK, None)))
    else:
        def request(**kw):
            if kw["request_type"] == "rtk3_components":
                data = {"creditor": {"value": BANK, "quote": "неполная цитата"}}
                kw["validate_reply"](data, False)
                return SimpleNamespace(parsed=data, winner_model="test")
            return None

        monkeypatch.setattr(rtk3_regex_jev, "dadata_party_suggestions", registry)
        monkeypatch.setattr(rtk3_regex_jev, "call_llm_json_with_fallback", request)
    result = await simple_extract_fields(text, load_profile(profile), profile, "run", "doc")
    accepted = answers[-1] == .95
    assert events == ["creditor"] * len(answers) + (([BANK, ORG] if profile == "rtk" else [BANK]) if accepted else [])
    assert result["creditor"]["value"] == BANK
    decision = result["creditor"]["field_verifications"]["creditor"]
    assert decision["accepted"] is accepted
    assert decision["attempts"] == len(answers)
    assert result["creditor_inn"]["value"] == (ORG if accepted else None)
    if accepted:
        assert "без установленного кредитора" not in result["creditor_inn"].get("reasoning", "")


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", [False, True])
async def test_filing_dependency(monkeypatch, field_judge, retry):
    setup_agent(monkeypatch, reply(creditor_name_quote="оборванная цитата"))
    field_judge.score = .95
    if retry:
        field_judge.side_effect = [TimeoutError(), score("creditor_name", .95)]
    fields = await simple_extract_fields(TEXT, load_profile("rtk2"), "rtk2", "run", "doc")
    assert fields["creditor_application_date"]["value"] == "28.08.2026"
    assert [list(c.kwargs["decisions_questions"]) for c in field_judge.call_args_list] == [
        ["creditor_name"]
    ] * (2 if retry else 1)
    assert fields["creditor_name"]["field_verifications"]["creditor_name"]["accepted"]
    assert "field_verifications" not in fields["creditor_application_date"]


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", [
    "rtk", "rtk2", "rtk3", "court_decision_ru", "bankruptcy_application", "passport_main",
    "passport_registration", "procedure_completion", "financial_manager_report",
])
async def test_wait_for_all_fields(monkeypatch, profile):
    """Exercise the common dispatcher with every configured key and a delayed response."""
    config = load_profile(profile)
    names = list(config["fields"])
    first, second, last = names[0], names[1], names[-1]
    calls = Counter()
    waiting = asyncio.Event()
    release = Event()
    loop = asyncio.get_running_loop()

    def judge(**kw):
        key, = kw["decisions_questions"]
        assert list(kw["decisions_state"]["fields"]) == [key]
        assert "local diagnostic" not in str(kw)
        calls[key] += 1
        if key == first and calls[key] == 1:
            raise TimeoutError
        if key == last:
            loop.call_soon_threadsafe(waiting.set)
            assert release.wait(5)
        return score(key, .1 if key == second else .99)

    async def extract(*args, **kwargs):
        review = field_review.current.get()
        for key in names:
            review.reject(key, "value", "quote", "local diagnostic")
        fixed = await review.confirmed_context({first: "value", second: "value", "valid": True})
        assert fixed == {first: "value", "valid": True}
        assert await review.unconfirmed(first, second) == {second}
        return {key: {"value": "value"} for key in names}

    monkeypatch.setattr(document_intel_service, "_extract_fields", extract)
    monkeypatch.setattr(field_review, "request_decision", judge)
    task = asyncio.create_task(simple_extract_fields("text", config, profile, "run", "doc"))
    try:
        await asyncio.wait_for(waiting.wait(), timeout=5)
        assert not task.done()
    finally:
        release.set()
    fields = await task
    assert calls == Counter([*names, first])
    for key in names:
        decision = fields[key]["field_verifications"][key]
        assert decision["value"] == "value"
        assert decision["accepted"] is (key != second)
        assert decision["attempts"] == (2 if key == first else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("mixed", [False, True])
async def test_rtk_dependent_inn(monkeypatch, field_judge, mixed):
    name = BANK + " и ООО Чужое" if mixed else BANK
    text = f"Дело № А71-8761/2026\nЗаявление\nПросим включить требование {name}."
    wrong = "1234567890"
    monkeypatch.setattr(extraction_agent.agent_rtk_combined, "run", AsyncMock(return_value=response(name, wrong)))
    calls = []

    def registry(query, **kwargs):
        calls.append(query)
        return [bank_row()]

    def judge(**kw):
        key, = kw["decisions_questions"]
        calls.append(key)
        return score(key, .95 if key == "creditor" else .1)

    monkeypatch.setattr(rtk_identity, "dadata_party_suggestions", registry)
    field_judge.side_effect = judge
    result = await simple_extract_fields(text, load_profile("rtk"), "rtk", "run", "doc")
    assert calls == ["creditor", *([] if mixed else [BANK, ORG]), "creditor_inn"]
    assert result["creditor"]["field_verifications"]["creditor"]["accepted"]
    assert result["creditor_inn"]["value"] == wrong
    assert not result["creditor_inn"]["field_verifications"]["creditor_inn"]["accepted"]


@pytest.mark.asyncio
async def test_concurrent_dependencies(field_judge):
    review = field_review.Review("text", {}, "rtk", "run", "doc")
    review.reject("creditor", BANK, "quote", "rejected")
    blocked = await asyncio.gather(review.unconfirmed("creditor"), review.unconfirmed("creditor", "creditor"))
    assert blocked == [{"creditor"}, {"creditor"}]
    fields = await review.finish({"creditor": {}})
    assert fields["creditor"]["value"] == BANK
    field_judge.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted", [False, True])
@pytest.mark.parametrize("retry", [False, True])
async def test_calculated_end_date(monkeypatch, field_judge, accepted, retry, presence_yes):
    from test_procedure_completion import END, HEADER, MANAGER, evidence, fact

    from ocr_platform.services import procedure_completion as service

    introduction = "Ввести процедуру реализации имущества гражданина сроком на шесть месяцев."
    explicit = "Завершить процедуру реструктуризации долгов должника."
    identity = "Должник Тестов Олег Петрович (ИНН 012345678901)."
    text = f"{HEADER}\n{identity}\nРЕШИЛ:\n{explicit}\n{introduction}\n{MANAGER}\n{END}"

    def operative(value):
        return fact(value, introduction, "resolutive_part")

    payload = evidence(
        start=explicit, debtor_inn=fact("012345678901", identity, "header"),
        completion_result=operative(service.TRANSITION),
        completed_procedure_type=operative("restructuring"), next_procedure_type=operative("realization"),
        explicit_completion_quote=explicit, debt_release_status=fact(), debt_release_text=fact(),
        new_procedure_start_date=fact("2026-01-31", "оборванная цитата", "header"),
        new_procedure_duration_months=operative(6),
    )
    field_judge.score = .95 if accepted else .1
    replies = [payload]
    if retry:
        replies.append({"case_number_raw": payload["case_number_raw"]})
        payload["case_number_raw"] = fact()
    gateway = Mock(side_effect=[SimpleNamespace(parsed=item, winner_model="test") for item in replies])
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    result = await simple_extract_fields(text, load_profile(service.PROFILE), service.PROFILE, "run", "doc")
    assert result["case_number"]["value"] == "А12-12345/2025"
    assert gateway.call_count == len(replies)
    assert result["new_procedure_start_date"]["value"] == "2026-01-31"
    assert result["new_procedure_end_date"]["value"] == ("2026-07-31" if accepted else None)
    assert result["new_procedure_end_date_is_calculated"]["value"] is (True if accepted else None)
    field_judge.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted", [False, True])
async def test_court_date_dependency(monkeypatch, field_judge, accepted):
    from test_court_selective_llm import field

    from ocr_platform.services import court_regex_jev, court_selective_llm

    config = load_profile("court_decision_ru").copy()
    act, filing = "decision_date", "application_acceptance_date"
    config["fields"] = {name: config["fields"][name] for name in (act, filing)}
    text = "Заявление принято 15.03.2026. Акт от 10.03.2026."
    data = {act: field("10.03.2026", evidence="ошибка цитаты"), filing: field("15.03.2026", evidence=text)}
    monkeypatch.setattr(court_regex_jev, "extract_court_candidates",
                        lambda *args: SimpleNamespace(fields={}, problems={}))
    monkeypatch.setattr(court_selective_llm, "call_llm_json_with_fallback",
                        lambda **kw: SimpleNamespace(parsed=data, winner_model="test"))
    field_judge.score = .95 if accepted else .1
    fields = await simple_extract_fields(text, config, "court_decision_ru", "run", "doc")
    # Only an established act date can contradict the otherwise valid filing date.
    assert [list(c.kwargs["decisions_questions"]) for c in field_judge.call_args_list] == (
        [[act], [filing]] if accepted else [[act]]
    )
    assert fields[act]["field_verifications"][act]["accepted"] is accepted
    assert fields[filing]["value"] == "15.03.2026"
    assert ("field_verifications" in fields[filing]) is accepted


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted", [False, True])
async def test_address_dependency(monkeypatch, field_judge, accepted):
    from test_bankruptcy_application_llm import TEXT as application
    from test_bankruptcy_application_llm import VALUES, answer

    from ocr_platform.services import bankruptcy_application_llm as service

    def request(**kw):
        payload = answer(kw)
        payload.parsed["registration_address"]["evidence"] = "ошибка цитаты"
        return payload

    field_judge.score = .95 if accepted else .1
    monkeypatch.setattr(service, "call_llm_json_with_fallback", request)
    profile = "bankruptcy_application"
    fields = await simple_extract_fields(application, load_profile(profile), profile, "run", "doc")
    calls = [next(iter(c.kwargs["decisions_questions"])) for c in field_judge.call_args_list]
    assert calls[0] == "registration_address"
    assert set(calls[1:]) == (set() if accepted else {"post_index", "region", "city", "street"})
    assert calls.count("registration_address") == 1
    assert {name: info["value"] for name, info in fields.items()} == VALUES


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", [
    " mail@example.org", " телефон +7 900 000 00 00", " ИНН 1234567890", "\nМенеджер Иван Петров",
], ids=["email", "phone", "inn", "employee"])
async def test_rtk3_private(monkeypatch, field_judge, suffix):
    name = "ООО Пример" + suffix
    field_judge.score = .95

    def request(**kw):
        if kw["request_type"] == "rtk3_components":
            return SimpleNamespace(parsed={"creditor": {"value": name, "quote": "неполная цитата"}}, winner_model="test")
        return None

    registry = Mock(return_value=[])
    monkeypatch.setattr(rtk3_regex_jev, "dadata_party_suggestions", registry)
    monkeypatch.setattr(rtk3_regex_jev, "call_llm_json_with_fallback", request)
    result = await simple_extract_fields("Заявление ООО Пример", load_profile("rtk3"), "rtk3", "run", "doc")
    assert result["creditor"]["value"] == name
    assert result["creditor"]["field_verifications"]["creditor"]["accepted"]
    registry.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted", [False, True])
async def test_rtk3_ground_owner(monkeypatch, field_judge, accepted):
    quote = f"{BANK} основной долг 100 руб., проценты 10 руб."
    field_judge.score = .95 if accepted else .1

    def request(**kw):
        if kw["request_type"] == "rtk3_components":
            payload = {"creditor": {"value": BANK, "quote": "неполная цитата"},
                       "grounds": {"value": "Кредитный договор", "quote": quote}}
            return SimpleNamespace(parsed=payload, winner_model="test")
        return None

    monkeypatch.setattr(rtk3_regex_jev, "dadata_party_suggestions", Mock(return_value=[]))
    monkeypatch.setattr(rtk3_regex_jev, "call_llm_json_with_fallback", request)
    fields = await simple_extract_fields(quote, load_profile("rtk3"), "rtk3", "run", "doc")
    assert fields["grounds"]["value"] == "Кредитный договор"
    assert [list(c.kwargs["decisions_questions"]) for c in field_judge.call_args_list] == (
        [["creditor"]] if accepted else [["creditor"], ["grounds"]]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted", [False, True])
async def test_completion_case_context(monkeypatch, field_judge, presence_yes, accepted):
    from test_procedure_completion import (
        END,
        HEADER,
        HISTORY,
        MANAGER,
        RELEASE,
        START,
        evidence,
        fact,
    )

    from ocr_platform.services import procedure_completion as service

    text = f"{HEADER}\n{HISTORY}\nОПРЕДЕЛИЛ:\n{START}\n{RELEASE}\n{MANAGER}\n{END}"
    first = evidence(case_number_raw=fact("А77-12/2026", "чужая цитата", "header"))
    patch = {"judicial_act_date": first["judicial_act_date"]}
    first["judicial_act_date"] = fact()
    field_judge.score = .95 if accepted else .1
    observed = []

    def request(**kw):
        if observed:
            observed.append((field_judge.call_count, "А77-12/2026" in kw["system_prompt"]))
            return SimpleNamespace(parsed=patch, winner_model="test")
        observed.append("initial")
        return SimpleNamespace(parsed=first, winner_model="test")

    monkeypatch.setattr(service, "call_llm_json_with_fallback", request)
    result = await simple_extract_fields(text, load_profile(service.PROFILE), service.PROFILE, "run", "doc")
    assert observed == ["initial", (1, accepted)]
    assert result["judicial_act_date"]["value"] == "2026-01-31"
    assert result["case_number_raw"]["field_verifications"]["case_number_raw"]["accepted"] is accepted


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted", [False, True])
async def test_pledge_dependency(monkeypatch, field_judge, accepted):
    field_judge.score = .95 if accepted else .1

    def request(**kw):
        if kw["request_type"] == "rtk3_components":
            payload = {"document_pledge": {"value": "yes", "quote": "неполная цитата"}}
            return SimpleNamespace(parsed=payload, winner_model="test")
        return None

    monkeypatch.setattr(rtk3_regex_jev, "call_llm_json_with_fallback", request)
    fields = await simple_extract_fields("Включить требование.", load_profile("rtk3"), "rtk3", "run", "doc")
    assert fields["pledge_resolution"]["field_verifications"]["pledge_resolution"]["accepted"] is accepted
    assert fields["secured_by_pledge"]["value"] is (True if accepted else None)


@pytest.mark.asyncio
async def test_unconfirmed_filing(monkeypatch, field_judge):
    setup_agent(monkeypatch, reply(creditor_name_quote="оборванная цитата"))
    field_judge.score = .1
    fields = await simple_extract_fields(TEXT, load_profile("rtk2"), "rtk2", "run", "doc")
    assert [list(c.kwargs["decisions_questions"]) for c in field_judge.call_args_list] == [
        ["creditor_name"], ["creditor_application_date"]
    ]
    assert fields["creditor_application_date"]["value"] == "28.08.2026"
    assert fields["creditor_name"]["value"] == reply().data.creditor_name
    for key in ("creditor_name", "creditor_application_date"):
        assert fields[key]["field_verifications"][key]["accepted"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback, accepted", [(True, False), (True, True), (False, False)])
async def test_session_dependency(monkeypatch, field_judge, fallback, accepted):
    from test_court_selective_llm import field

    from ocr_platform.services import court_regex_jev, court_selective_llm

    config = load_profile("court_decision_ru").copy()
    end, session = "procedure_end_date", "next_session_date"
    config["fields"] = {name: config["fields"][name] for name in (session, end)}
    text = "Завершить реализацию 10.03.2026. Срок для отчёта 15.03.2026."
    if not fallback:
        text += " Назначить судебное заседание на 15.03.2026."
    date = "10.03.2026" if accepted else "15.03.2026"
    basis = "procedure_end_fallback" if fallback else "explicit_appointment"
    data = {end: field("10.03.2026", evidence="ошибка цитаты"),
            session: dict(field(date, evidence=text), selection_basis=basis)}
    monkeypatch.setattr(court_regex_jev, "extract_court_candidates",
                        lambda *args: SimpleNamespace(fields={}, problems={}))
    monkeypatch.setattr(court_selective_llm, "call_llm_json_with_fallback",
                        lambda **kw: SimpleNamespace(parsed=data, winner_model="test"))
    field_judge.score = .95 if accepted else .1
    fields = await simple_extract_fields(text, config, "court_decision_ru", "run", "doc")
    disputed = fallback and not accepted
    assert [list(c.kwargs["decisions_questions"]) for c in field_judge.call_args_list] == (
        [[end], [session]] if disputed else [[end]]
    )
    assert fields[session]["value"] == date
    assert ("field_verifications" in fields[session]) is disputed
    if disputed:
        assert fields[session]["field_verifications"][session]["accepted"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted", [False, True])
async def test_row_pledge(monkeypatch, field_judge, accepted):
    from test_bankruptcy_application_llm import jev_reply
    from test_rtk3_regex_jev import ACT, MODEL_CLAIM

    claim = dict(MODEL_CLAIM, pledge_resolution="yes", pledge_quote="иная цитата")
    field_judge.score = .95 if accepted else .1

    def request(**kw):
        if kw["request_type"] == "decisions":
            return jev_reply(kw, 1)
        return SimpleNamespace(parsed={"claims_complete": True, "uncertainty": "", "claims": [claim]})

    monkeypatch.setattr(rtk3_regex_jev, "call_llm_json_with_fallback", request)
    monkeypatch.setattr(rtk3_regex_jev, "registered_company_inn", lambda *a: None)
    fields = await simple_extract_fields(ACT, load_profile("rtk3"), "rtk3", "run", "doc")
    row, = fields["claims"]["value"]
    assert fields["claims"]["field_verifications"]["claims/0/pledge_resolution"]["accepted"] is accepted
    assert row["pledge_resolution"] == "yes"
    assert row["secured_by_pledge"] is (True if accepted else None)
    assert fields["pledge_resolution"]["value"] == ("yes" if accepted else None)
    assert fields["secured_by_pledge"]["value"] is (True if accepted else None)
    assert fields["total_claimed_amount"]["value"] == "108.00"
