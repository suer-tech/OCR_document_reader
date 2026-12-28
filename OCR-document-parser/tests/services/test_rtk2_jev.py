"""Synthetic RTK2 evidence, with both model transports replaced locally."""
import json
from copy import deepcopy

import httpx
import pytest
from ocr_platform.orchestration.router import load_profile
from ocr_platform.services import ambiguity_jev, document_intel_service, llm_gateway
from ocr_platform.services.validation_service import (
    profile_field_issues,
    review_requirement,
)
from test_profile_recovery import agent_transport, rtk2_answer
from test_rtk2_contract import DUTY, FILING, TEXT, worker_result

F = "creditor_application_date"
D = "decision_date"
H = "hearing_date"
BASIS = FILING[:-1] + " по договорам от 01.02.2022, от 02.03.2023 и от 02.03.2023."
TWO = FILING + " 29.08.2026 тот же кредитор подал второе заявление."
SCHEDULE = ("Назначить судебное заседание по требованию кредитора на 14.10.2026. "
            "Назначить судебное заседание по другому требованию на 19.11.2026.")
MULTI = ("Предыдущий акт от 08.08.2026. " + TEXT.replace(FILING, BASIS).split("2. Требование")[0]
         + "2. " + SCHEDULE)


def decisions(monkeypatch, answers):
    calls = []
    monkeypatch.setattr(llm_gateway, "_log_llm_call_to_mlflow", lambda **kwargs: None)

    def respond(self, request):
        calls.append((request.url.path, json.loads(request.content)))
        if answers == "timeout":
            raise httpx.ReadTimeout("offline")
        both = {key + "_unique": score(.9) for key in answers}
        return httpx.Response(200, json={"answers": {**both, **answers}})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    return calls


def score(value):
    return {"type": "noul", "noul": value}


async def extract(monkeypatch, text, config=None, **changes):
    config = config or load_profile("rtk2")
    calls = agent_transport(monkeypatch, [rtk2_answer(creditor_name_quote=FILING[:-1], **changes)])
    result = await document_intel_service.simple_extract_fields(text, config, "rtk2", "run", "doc")
    assert [call["model"] for call in calls] == ["google/gemini-4-argon"]
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["confirmed", "contract", "two_filings", "timeout", "missing", "invalid", "below"])
async def test_filing_verdict(monkeypatch, mode):
    quote = TWO if mode == "two_filings" else BASIS
    value = "01.02.2022" if mode == "contract" else "28.08.2026"
    answers = {"confirmed": {F: score(.6)}, "timeout": "timeout", "missing": {},
               "invalid": {F: score(True)}, "below": {F: score(.599)}}.get(mode, {F: score(.01)})
    calls = decisions(monkeypatch, answers)
    result = await extract(monkeypatch, TEXT.replace(FILING, quote),
                           creditor_application_date=value, creditor_application_date_quote=quote)
    assert len(calls) == (2 if mode in {"timeout", "missing", "invalid"} else 1)
    path, body = calls[0]
    assert path.endswith("/decisions") and body["model"] == "typesafe/jev-1.14"
    assert body["state"] == {"document": TEXT.replace(FILING, quote), "fields": {F: {"value": value, "quote": quote}}}
    assert list(body["questions"]) == [F]
    instructions = body["questions"][F]["instructions"]
    assert "Только если дата подачи не указана, прими дату поступления" in instructions
    assert "Если заявлений несколько и не указано, какое рассматривается, ответь нет" in instructions
    issues = profile_field_issues(result, "rtk2")
    assert result[D]["value"] == "04.09.2026" and result["review_required"]["value"] is True
    if mode == "confirmed":
        assert result[F]["value"] == value and result[F]["field_verifications"][F]["accepted"]
        assert result[F]["confidence"] == .6 and result[F]["evidence_quote"] == quote
        assert "validation_issue" not in result[F] and not issues
    else:
        assert result[F]["value"] == value and not result[F]["field_verifications"][F]["accepted"]
        assert review_requirement(1, issues) == (True, "jev_field_requires_review")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["all", "partial", "none"])
async def test_independent_decisions(monkeypatch, mode):
    keys = {"all": [F, D, H], "partial": [D], "none": []}[mode]
    calls = decisions(monkeypatch, {key: score(.92) for key in keys})
    result = await extract(monkeypatch, MULTI, creditor_application_date_quote=BASIS,
                           decision_date="04.09.2026", hearing_date="14.10.2026")
    assert len(calls) == 6 - len(keys)
    for _, body in calls:
        key, = body["questions"]
        assert list(body["state"]["fields"]) == [key]
        node = body["state"]["fields"][key]
        assert node["value"] == result[key]["value"]
        assert set(node) == {"value", "quote"}
        assert body["state"]["document"] == MULTI
        assert result[key]["field_verifications"][key]["accepted"] == (key in keys)
    for key in (F, D, H):
        assert sum(key in body["questions"] for _, body in calls) == (1 if key in keys else 2)
    assert {i.field_name for i in profile_field_issues(result, "rtk2")} == {F, D, H} - set(keys)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["single", "repeat", "incoming", "wrong_name", "invented", "outside",
                                  "invalid", "disabled", "no_action", "no_claim", "bad_threshold"])
async def test_filing_verifier_limits(monkeypatch, mode):
    calls = decisions(monkeypatch, {F: score(.1)})
    quote = {
        "single": FILING, "repeat": FILING + " Повтор даты 28 августа 2026 года.",
        "incoming": BASIS + " Зарегистрировано 29.08.2026.",
        "wrong_name": BASIS.replace("Банк Русский Стандарт", "Другой"),
        "no_action": BASIS.replace("обратилось", "намерено обратиться"),
        "no_claim": BASIS.replace("с заявлением о включении требований", "по вопросу"),
    }.get(mode, BASIS)
    config = deepcopy(load_profile("rtk2"))
    if mode == "disabled":
        del config["models"]["verification"]
    if mode == "bad_threshold":
        config["models"]["verification"]["threshold"] = True
    value = {"outside": "11.12.2025", "invalid": "31.02.2026"}.get(mode, "28.08.2026")
    text = TEXT if mode == "invented" else TEXT + " " + quote
    result = await extract(monkeypatch, text, config, creditor_application_date=value,
                           creditor_application_date_quote=quote)
    local = mode in {"single", "repeat"}
    assert len(calls) == int(not local)
    assert result[F]["value"] == value
    if not local:
        assert calls[0][1]["state"]["fields"] == {F: {"value": value, "quote": quote}}
        assert not result[F]["field_verifications"][F]["accepted"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["confirmed", "partial", "conflict", "no_document"])
async def test_hearing_document_context(monkeypatch, mode):
    from types import SimpleNamespace

    from ocr_platform.services.rtk2_jev import verify_fields

    value = "14.10.2026"
    pending = {H: {"value": value, "quote": SCHEDULE}}
    fields = {H: {"value": None, "validation_issue": "Указаны разные даты заседания."}}
    before = deepcopy(fields)
    calls = []

    def judge(**kw):
        calls.append(kw["decisions_state"])
        questions = kw["decisions_questions"]
        assert set(questions) == {H, H + "_unique"}
        assert "общий срок возражений" in questions[H]["instructions"]
        assert "высшего применимого приоритета" in questions[H + "_unique"]["instructions"]
        answers = {H: score(.9)}
        if mode != "partial":
            answers[H + "_unique"] = score(.1 if mode == "conflict" else .9)
        return SimpleNamespace(parsed={"answers": answers})

    monkeypatch.setattr(ambiguity_jev, "call_llm_json_with_fallback", judge)
    document = "" if mode == "no_document" else MULTI
    await verify_fields(fields, pending, load_profile("rtk2")["models"]["verification"], document)
    assert calls == ([{"document": MULTI, "fields": {H: {"value": value}}}] if document else [])
    if mode == "confirmed":
        assert fields[H]["value"] == value and fields[H]["evidence_quote"] == SCHEDULE
        assert fields[H]["source"] == "rtk2_jev" and "validation_issue" not in fields[H]
    else:
        assert fields == before


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["both", "name_only", "rejected", "timeout", "false", "incoming"])
async def test_creditor_before_date_and_independent_review(monkeypatch, mode):
    from types import SimpleNamespace

    from ocr_platform.services.rtk2_jev import verify_fields
    from ocr_platform.services.rtk2_postprocessing import guard_rtk2_results
    from test_rtk2_contract import fields

    result = fields()
    name = result["creditor_name"]["value"]
    duty = "Предложить должнику и финансовому управляющему при необходимости представить отзыв на требование."
    text = TEXT.replace(FILING, FILING.replace("обратилось", "Лист 2 Дело № А71-8761/2026 обратилось")).replace(DUTY, duty)
    if mode == "incoming":
        receipt = "Заявление зарегистрировано 28.08.2026."
        text += " " + receipt
        result[F]["evidence_quote"] = receipt
    review = mode != "false"
    result["review_required"].update(value=review, evidence_quote=duty)
    pending = {}
    guard_rtk2_results(text, result, pending_dates=pending)
    assert result["creditor_name"]["value"] is result[F]["value"] is None
    calls = []

    def judge(**kw):
        state = kw["decisions_state"]
        calls.append(state["fields"])
        assert state["document"] == text and kw["user_content"] == ""
        if len(calls) == 1:
            assert state["fields"] == {"creditor_name": {"value": name}}
        else:
            assert list(state["fields"]) == [F]
            assert state["fields"][F] == {"value": "28.08.2026", "date_words": "28 августа 2026 года", "target": name}
        if mode == "timeout":
            raise TimeoutError
        low = {"rejected": "creditor_name_unique", "name_only": F}.get(mode)
        return SimpleNamespace(parsed={"answers": {k: score(.1 if k == low else .9) for k in kw["decisions_questions"]}})

    monkeypatch.setattr(ambiguity_jev, "call_llm_json_with_fallback", judge)
    await verify_fields(result, pending, load_profile("rtk2")["models"]["verification"], text)
    assert len(calls) == (1 if mode in {"rejected", "timeout", "incoming"} else 2)
    assert result["creditor_name"]["value"] == (None if mode in {"rejected", "timeout"} else name)
    assert result["review_required"]["value"] is True
    assert result[F]["value"] == ("28.08.2026" if mode in {"both", "false"} else None)
    if mode in {"both", "false"}:
        assert result["creditor_name"]["evidence_quote"] == result[F]["evidence_quote"] == ""
        assert not profile_field_issues(result, "rtk2")
    else:
        assert review_requirement(1, profile_field_issues(result, "rtk2"))[0]


OBJECTIONS = "представить возражения (при наличии)"
PARTIES = ("Финансовому управляющему, должнику, другим лицам, участвующим в деле о банкротстве "
           "и в арбитражном процессе по делу о банкротстве должника")
ORDER = f"{PARTIES}, {OBJECTIONS} относительно требований кредитора в течение тридцати дней."


@pytest.mark.asyncio
@pytest.mark.parametrize("order", [
    pytest.param("Должнику, финансовому управляющему, иным лицам, указанным в п. 1 ст. 34 "
                 "Федерального закона от 26.10.2002 № 127-ФЗ «О несостоятельности (банкротстве)» "
                 "(по желанию), в соответствии со ст. 131 АПК РФ обеспечить поступление в канцелярию суда "
                 "мотивированного отзыва по существу предъявленного требования.", id="others"),
    pytest.param(ORDER, id="objections-comma"),
    pytest.param(f"Должнику, кредитору {OBJECTIONS} по требованию.", id="joint-creditor"),
    pytest.param(f"{PARTIES} - представить возражения (при\nналичии) относительно требований кредитора "
                 "в срок, установленный п. 2 ст. 71, п. 3 ст. 100 Закона о банкротстве.", id="objections-dash"),
    pytest.param("Предложить лицам, участвующим в деле, в срок до 14.11.2026 представить: "
                 "заявителю: документы в обоснование требований (при наличии); "
                 "финансовому управляющему и должнику: письменный отзыв на заявление, "
                 "при согласии с требованиями – представить заявление в суд.", id="joint"),
    pytest.param("В целях подготовки к рассмотрению предложить представить в суд: "
                 "заявителю - расчёт, Лист 2 Дело № А71-8761/2026 должнику – отзыв на заявленные требования; "
                 "финансовому управляющему – отзыв на заявленные требования.", id="separate"),
])
async def test_addressed_review_delivery(monkeypatch, tmp_path, order):
    calls = decisions(monkeypatch, "timeout")
    answer = rtk2_answer(creditor_name_quote=FILING[:-1], review_required_quote=order.split("Лист")[0])
    agent = agent_transport(monkeypatch, [answer])
    returned, sent, stored = await worker_result(monkeypatch, tmp_path, TEXT.replace(DUTY, order))
    # The fixture proposes true even for objections alone. On JEV timeout it remains disputed.
    disputed = order in (ORDER, f"Должнику, кредитору {OBJECTIONS} по требованию.") or order.startswith(PARTIES + " - ")
    assert len(agent) == 1 and len(calls) == (2 if disputed else 0)
    assert returned["validation_status"] == ("errors" if disputed else "ok")
    assert [issue["field_name"] for issue in returned["validation_issues"]] == (["review_required"] if disputed else [])
    assert returned["human_review_required"] is disputed
    for data in (returned["fields"], sent["fields"], stored):
        assert data["review_required"]["value"] is True
        assert data[F]["value"] == "28.08.2026"
    assert stored["review_required"]["source"] == "resolutive_part"


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted", [True, False])
async def test_review_question(monkeypatch, accepted):
    order = "Предложить должнику при необходимости представить отзыв на требование."
    text = TEXT.replace(DUTY, order)
    key = "review_required"
    calls = decisions(monkeypatch, {key: score(.9 if accepted else .2)})
    result = await extract(monkeypatch, text, review_required_quote=order)
    assert not calls
    assert result[key]["value"] is True
    assert not review_requirement(1, profile_field_issues(result, "rtk2"))[0]


@pytest.mark.asyncio
async def test_unavailable_verifier(monkeypatch):
    def unavailable(**kwargs):
        raise TimeoutError

    from ocr_platform.services import field_review
    monkeypatch.setattr(field_review, "request_decision", unavailable)
    result = await extract(monkeypatch, TEXT.replace(FILING, BASIS), creditor_application_date_quote=BASIS)
    assert result[F]["value"] == "28.08.2026"
    assert result[F]["field_verifications"][F]["message"] == "JEV недоступен после двух попыток"
    assert review_requirement(1, profile_field_issues(result, "rtk2")) == (True, "jev_field_requires_review")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["no_header", "outside", "no_hearing"])
async def test_local_date_limits(monkeypatch, mode):
    calls = decisions(monkeypatch, {D: score(1), H: score(1), "review_required": score(.1)})
    text = MULTI.replace(BASIS, FILING)
    if mode == "no_header":
        text = "Акт от 08.08.2026 и акт от 04.09.2026. " + FILING
    result = await extract(monkeypatch, text,
                           decision_date="04.09.2026" if mode == "no_header" else "17.08.2026",
                           hearing_date=None if mode == "no_hearing" else "16.12.2026")
    if mode == "no_header":
        lookup = [c for c in calls if c[1]["model"] == "deepseek/deepseek-v4.1-flash-1214"]
        assert len(lookup) == 2 and lookup[0] == lookup[1]
        assert result["case_number"]["value"] is None
    assert result[D]["value"] == ("04.09.2026" if mode == "no_header" else "17.08.2026")
    assert result[H]["value"] == (None if mode == "no_hearing" else "16.12.2026")
    assert [list(c["questions"]) for _, c in calls if "questions" in c] == (
        [[D]] if mode == "no_hearing" else [[D], [H]] + ([["review_required"]] if mode == "no_header" else [])
    )
    assert result[F]["value"] == "28.08.2026"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["confirmed", "rejected", "timeout"])
async def test_delivery(monkeypatch, tmp_path, mode):
    accepted = mode == "confirmed"
    calls = decisions(monkeypatch, "timeout" if mode == "timeout" else {F: score(.94 if accepted else .09)})
    agent = agent_transport(monkeypatch, [rtk2_answer(creditor_name_quote=FILING[:-1],
                                                      creditor_application_date_quote=BASIS)])
    returned, sent, stored = await worker_result(monkeypatch, tmp_path, TEXT.replace(FILING, BASIS))
    assert len(agent) == 1 and len(calls) == (2 if mode == "timeout" else 1)
    assert returned["validation_status"] == ("ok" if accepted else "errors")
    assert returned["human_review_required"] is not accepted
    assert returned["human_review_reason"] == (None if accepted else "jev_field_requires_review")
    for data in (returned["fields"], sent["fields"], stored):
        assert data[F]["value"] == "28.08.2026"
        assert data[D]["value"] == "04.09.2026"
    assert stored[F]["field_verifications"][F]["accepted"] is accepted


@pytest.mark.asyncio
@pytest.mark.parametrize(("answer", "expected"), [
    ("null", None), ("", None), (None, None), ("14.10.2026", "14.10.2026"),
], ids=["string-null", "empty", "absent", "scheduled"])
async def test_hearing_delivery(monkeypatch, tmp_path, answer, expected):
    calls = decisions(monkeypatch, {})
    duty = DUTY.replace(" до 20.11.2026", "")
    agent = agent_transport(monkeypatch, [rtk2_answer(hearing_date=answer, hearing_date_candidates=[],
                                                       review_required_quote=duty)])
    text = TEXT.split("2. Требование")[0].replace(DUTY, duty)
    if expected:
        text += "2. " + SCHEDULE.split(" Назначить")[0]
    returned, sent, stored = await worker_result(monkeypatch, tmp_path, text)
    assert len(agent) == 1 and not calls
    for data in (stored, returned["fields"], sent["fields"]):
        assert data[H]["value"] == expected
        assert data[F]["value"] == "28.08.2026"
    assert not stored[H].get("field_verifications")
    assert returned["validation_status"] == "ok" and not returned["human_review_required"]
    assert not returned["validation_issues"]


@pytest.mark.asyncio
async def test_null_hearing_does_not_mask_filing_dispute(monkeypatch, tmp_path):
    calls = decisions(monkeypatch, {F: score(.09)})
    agent = agent_transport(monkeypatch, [rtk2_answer(
        hearing_date="null", creditor_name_quote=FILING[:-1], creditor_application_date_quote=BASIS,
    )])
    returned, sent, stored = await worker_result(monkeypatch, tmp_path, TEXT.replace(FILING, BASIS))
    assert len(agent) == len(calls) == 1 and list(calls[0][1]["questions"]) == [F]
    for data in (stored, returned["fields"], sent["fields"]):
        assert data[H]["value"] is None
        assert data[F]["value"] == "28.08.2026"
    assert [i["field_name"] for i in returned["validation_issues"]] == [F]
    assert returned["human_review_required"] and returned["validation_status"] == "errors"


@pytest.mark.asyncio
@pytest.mark.parametrize("proposed", [None, "19.11.2026", "14.10.2026"])
async def test_unrelated_hearings(monkeypatch, tmp_path, proposed):
    calls = decisions(monkeypatch, {H: score(.1)})
    ruling = ("Требование рассмотреть без проведения судебного заседания. "
              "Назначить судебное заседание на 15.01.2027 по жалобе. "
              "Назначить судебное заседание на 16.01.2027 по отчёту управляющего.")
    answer = rtk2_answer(creditor_name_quote=FILING[:-1], hearing_date=proposed)
    if proposed is None:
        answer.update(review_required=False, review_required_quote=ruling)
        text = TEXT.split("1. " + DUTY)[0] + ruling
    else:
        text = TEXT.split("2. Требование")[0] + "2. " + SCHEDULE.replace("по требованию кредитора", "по отчёту управляющего")
    agent = agent_transport(monkeypatch, [answer])
    returned, sent, stored = await worker_result(monkeypatch, tmp_path, text)
    disputed = proposed is not None
    assert len(agent) == 1 and len(calls) == int(disputed)
    for data in (returned["fields"], sent["fields"], stored):
        assert data[H]["value"] == proposed
    for public in (returned, sent):
        assert public["human_review_required"] is disputed
        assert public["validation_status"] == ("errors" if disputed else "ok")
        assert {i["field_name"] for i in public["validation_issues"]} == ({H} if disputed else set())


@pytest.mark.asyncio
@pytest.mark.parametrize("second", ["valid", "timeout", "partial", "refusal", "error", "failed", "duplicate"])
async def test_mixed_jev_retry(monkeypatch, second):
    calls = []

    def post(self, request):
        calls.append(json.loads(request.content))
        key, = calls[-1]["questions"]
        if key != F:
            return httpx.Response(200, json={"answers": {key: score(.9 if key == D else 0)}})
        if sum(F in c["questions"] for c in calls) == 1:
            if second == "duplicate":
                data = json.dumps({"answers": {F: score(.99)}})
                return httpx.Response(200, content=data.replace('"noul": 0.99', '"noul": 0, "noul": 0.99'))
            if second in {"error", "failed"}:
                bad = {"answers": {F: score(.99)}}
                bad.update({"error": "failed"} if second == "error" else {"status": "failed"})
                return httpx.Response(200, json=bad)
            return httpx.Response(200, json={"answers": {F: score(True)}})
        if second == "refusal":
            return httpx.Response(200, json={"refusal": "private"})
        if second == "timeout":
            raise httpx.ReadTimeout("offline")
        answers = {} if second == "partial" else {F: score(.95 if second == "valid" else 0)}
        return httpx.Response(200, json={"answers": answers})

    monkeypatch.setattr(llm_gateway, "_log_llm_call_to_mlflow", lambda **kwargs: None)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", post)
    result = await extract(monkeypatch, MULTI, creditor_application_date_quote=BASIS,
                           decision_date="04.09.2026", hearing_date="14.10.2026")
    # A terminal refusal on the retry closes the document before the hearing date.
    assert len(calls) == (3 if second == "refusal" else 4)
    if second == "refusal":
        assert result[H]["field_verifications"][H]["attempts"] == 0
        assert all(H not in call["questions"] for call in calls)
    first, retry = [c for c in calls if F in c["questions"]]
    assert first == retry
    assert result[D]["value"] == "04.09.2026" and result[H]["value"] == "14.10.2026"
    assert result[F]["value"] == "28.08.2026"
    assert {i.field_name for i in profile_field_issues(result, "rtk2")} == (
        {H} if second == "valid" else {H, F}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("independent", [True, False])
@pytest.mark.parametrize("receipt", [
    "Заявление зарегистрировано {date}", "Дата поступления заявления в суд: {date}",
    "Вх. № 123 от {date}", "Поступившее в суд {date}", "{date} г. в суд поступило заявление кредитора",
    "Заявление поступило в суд г. Москвы {date}", "{date}г. в суд поступило заявление кредитора",
    "{date}, заявление поступило в суд",
], ids=["registered", "received", "stamp", "arrived", "year", "city", "compact_year", "comma"])
async def test_missing_quote_does_not_hide_receipt(monkeypatch, independent, receipt):
    calls = decisions(monkeypatch, {F: score(.99 if independent else 0)})
    date = "28.08.2026" if independent else "29.07.2026"
    text = TEXT + " " + receipt.format(date=date) + "."
    result = await extract(monkeypatch, text, creditor_application_date=date, creditor_application_date_quote="")
    assert len(calls) == 1
    assert result["creditor_name"]["value"]
    assert result[F]["value"] == date
    if not independent:
        assert F in {i.field_name for i in profile_field_issues(result, "rtk2")}


@pytest.mark.asyncio
async def test_date_timeout_keeps_confirmed_name(monkeypatch):
    from ocr_platform.services.rtk2_jev import verify_fields
    from test_rtk2_contract import fields

    result = fields()
    pending = {key: {"value": result[key]["value"], "quote": ""} for key in ("creditor_name", F)}
    for key in pending:
        result[key].update(value=None, validation_issue="Rejected")
    result["case_number"]["value"] = "А71-8761/2026"
    calls = []

    def respond(self, request):
        state = json.loads(request.content)["state"]["fields"]
        calls.append(state)
        if F in state:
            raise httpx.ReadTimeout("offline")
        return httpx.Response(200, json={"answers": {"creditor_name": score(.8), "creditor_name_unique": score(.8)}})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    await verify_fields(result, pending, load_profile("rtk2")["models"]["verification"], TEXT)
    assert [list(call) for call in calls] == [["creditor_name"], [F], [F]]
    assert result["creditor_name"]["value"] == pending["creditor_name"]["value"]
    assert result[F]["value"] is None and result[F]["validation_issue"]


@pytest.mark.asyncio
@pytest.mark.parametrize("submitted", [True, False])
@pytest.mark.parametrize("subject", ["заявление", "которое"], ids=["noun", "pronoun"])
async def test_separate_registration_clause(monkeypatch, submitted, subject):
    quote = BASIS[:-1]
    text = TEXT.replace(FILING, quote + f", {subject} зарегистрировано 29.08.2026.")
    calls = decisions(monkeypatch, {F: score(.99 if submitted else 0)})
    date = "28.08.2026" if submitted else "29.08.2026"
    result = await extract(monkeypatch, text, creditor_application_date=date, creditor_application_date_quote=quote)
    assert len(calls) == 1
    assert result[F]["value"] == date
    if not submitted:
        assert F in {i.field_name for i in profile_field_issues(result, "rtk2")}


@pytest.mark.asyncio
async def test_objections_dispute(monkeypatch):
    from ocr_platform.services.ambiguity_questions import QUESTIONS

    key = "review_required"
    text = TEXT.replace(DUTY, ORDER)
    calls = decisions(monkeypatch, {key: score(.1)})
    result = await extract(monkeypatch, text, review_required=False, review_required_quote=ORDER)
    assert not calls
    assert all("Только возражения" in q for q in QUESTIONS["rtk2", key])
    assert result[key]["value"] is False
    assert not profile_field_issues(result, "rtk2")


@pytest.mark.asyncio
async def test_objections_presence(monkeypatch):
    from ocr_platform.services import extraction_agent

    key = "review_required"
    text = TEXT.replace(DUTY, "Обстоятельства дела.\n" * 550 + ORDER)
    cfg = load_profile("rtk2")
    assert "только возражения" in cfg["fields"][key]["prompt_instruction"]
    monkeypatch.setattr(extraction_agent, "get_field_instruction", lambda *a, **kw: "old instruction")
    calls = decisions(monkeypatch, {key: score(.95)})
    outputs = [rtk2_answer(creditor_name_quote=FILING[:-1], review_required=v, review_required_quote=ORDER)
               for v in (None, True)]
    patch = {k: v for k, v in outputs[1].items() if k.startswith(key)}
    outputs[1] = patch
    agent = agent_transport(monkeypatch, outputs)
    result = await document_intel_service.simple_extract_fields(text, cfg, "rtk2", "run", "doc")
    assert set(agent[1]["tools"][0]["function"]["parameters"]["properties"]) == set(patch)
    assert len(calls) == 2
    body = calls[0][1]
    assert body["state"] == {"document": text, "fields": {key: {"value": None}}}
    assert "ответ false однозначен" in body["questions"][key]["instructions"]
    assert len(agent) == 2
    for request in agent:
        assert any(text in message["content"] for message in request["messages"] if message["role"] == "user")
        prompt = json.dumps(request["messages"], ensure_ascii=False)
        assert "Objections alone" in prompt.split("RTK2 contract", 1)[1]
    assert result[key]["value"] is True
    assert result[key]["empty_field_retries"] == 1
    assert not profile_field_issues(result, "rtk2")


@pytest.mark.asyncio
async def test_right_to_object(monkeypatch):
    key = "review_required"
    order = f"Должнику разъясняется право {OBJECTIONS} по требованию кредитора."
    calls = decisions(monkeypatch, {key: score(.1)})
    result = await extract(monkeypatch, TEXT.replace(DUTY, order), review_required=True, review_required_quote=order)
    assert len(calls) == 1 and list(calls[0][1]["questions"]) == [key]
    assert result[key]["value"] is True
    assert [issue.field_name for issue in profile_field_issues(result, "rtk2")] == [key]


MANAGER = "financial_manager_full_name"


@pytest.mark.asyncio
@pytest.mark.parametrize(("answer", "clause", "expected"), [
    ("Багиева В.А.", "Финансовым управляющим утверждена Багиева В.А.", "Багиева В.А."),
    ("Багиева В. А.", "Финансовым управляющим должника утверждена Багиева В. А.", "Багиева В. А."),
    ("Багиева В.А.", "Финансовым управляющим должника утверждена Багиева В. А.", "Багиева В. А."),
    ("Иванову А.С.", "Утвердить финансовым управляющим Иванову А.С.", "Иванову А.С."),
    ("Петров П.П.", "Финансовый управляющий Петров П.П.", "Петров П.П."),
    ("Петров Пётр Петрович",
     "Финансовым управляющим утверждён Петров Пётр Петрович. Финансовый управляющий Петров П.П.",
     "Петров Пётр Петрович"),
    ("Закиров Тимур Назифович",
     "Финансовым управляющим суд утвердил Закирова Тимура Назифовича. Финансовый управляющий Закиров Т.Н.",
     "Закиров Тимур Назифович"),
    ("Закиров Тимур Назифович", "Финансовым управляющим суд утвердил Закирова Тимура Назифовича.",
     "Закиров Тимур Назифович"),
    (None, "", None),
    ("null", "", None),
    ("", "", None),
], ids=["compact", "spaced", "source-spacing", "order", "label", "both", "inflected", "full",
        "absent", "string-null", "empty"])
async def test_manager_delivery(monkeypatch, tmp_path, answer, clause, expected):
    calls = decisions(monkeypatch, {})
    agent = agent_transport(monkeypatch, [rtk2_answer(financial_manager_full_name=answer)])
    text = TEXT.replace(FILING, clause + "\n" + FILING)
    returned, sent, stored = await worker_result(monkeypatch, tmp_path, text)
    assert len(agent) == 1 and not calls
    assert stored[MANAGER]["value"] == expected
    assert sent["fields"][MANAGER]["value"] == returned["fields"][MANAGER]["value"] == expected
    assert not returned["human_review_required"] and returned["validation_status"] == "ok"
    assert stored["creditor_application_date"]["value"] == "28.08.2026"


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["confirmed", "rejected", "timeout"])
async def test_disputed_manager_initials(monkeypatch, tmp_path, decision):
    # The partial-recovery fixture proposes a name with no appointment in TEXT.
    calls = decisions(monkeypatch, "timeout" if decision == "timeout" else {
        MANAGER: score(.9 if decision == "confirmed" else .1),
    })
    agent = agent_transport(monkeypatch, [rtk2_answer(financial_manager_full_name="Иванов И.И.")])
    returned, sent, stored = await worker_result(monkeypatch, tmp_path, TEXT)
    assert len(agent) == 1 and len(calls) == (2 if decision == "timeout" else 1)
    for _, body in calls:
        assert list(body["questions"]) == [MANAGER]
        assert body["state"]["fields"] == {MANAGER: {"value": "Иванов И.И.", "quote": ""}}
    for data in (returned["fields"], sent["fields"], stored):
        assert data[MANAGER]["value"] == "Иванов И.И."
    assert [(i["field_name"], i["code"]) for i in returned["validation_issues"]] == (
        [] if decision == "confirmed" else [(MANAGER, "jev_field_requires_review")]
    )
    assert returned["human_review_required"] is (decision != "confirmed")
    assert returned["validation_status"] == ("ok" if decision == "confirmed" else "errors")


@pytest.mark.asyncio
@pytest.mark.parametrize(("clause", "proposal"), [
    (("Утвердить финансовым управляющим Иванову А.С.\n"
      "Утвердить финансовым управляющим Сидорова Сергея Петровича."), "Иванову А.С."),
    (("Утвердить финансовым управляющим Иванову А.С.\n"
      "Утвердить Багиеву Викторию Александровну финансовым управляющим имуществом должника."), "Иванову А.С."),
    (("Финансовый управляющий Петров П.П.\n"
      "Утвердить Иванову Анну Сергеевну (ИНН 123) финансовым управляющим имуществом Петрова Ивана Сергеевича."),
     "Петров П.П."),
    (("Финансовый управляющий Петров П.П.\n"
      "Утвердить на должность финансового управляющего должника Иванову Анну Сергеевну."), "Петров П.П."),
    ("Утвердить финансовым управляющим Иванову А.С.", "Иванова Анна Сергеевна"),
    ("Финансовый управляющий Петров П.П.", "Петров Пётр Петрович"),
    ("Бывший финансовый управляющий Петров П.П. освобождён от исполнения обязанностей.", "Петров П.П."),
    ("Должник просит утвердить финансовым управляющим Иванову А.С.", "Иванову А.С."),
], ids=["replacement", "reordered", "registration", "position", "expansion", "label-expansion", "former", "request"])
async def test_manager_conflict(monkeypatch, tmp_path, clause, proposal):
    calls = decisions(monkeypatch, {MANAGER: score(.1)})
    text = TEXT.replace(FILING, clause + "\n" + FILING)
    agent = agent_transport(monkeypatch, [rtk2_answer(financial_manager_full_name=proposal)])
    returned, sent, stored = await worker_result(monkeypatch, tmp_path, text)
    assert len(agent) == 1
    assert len(calls) == 1 and list(calls[0][1]["questions"]) == [MANAGER]
    assert calls[0][1]["state"]["fields"] == {MANAGER: {"value": proposal, "quote": ""}}
    for data in (returned["fields"], sent["fields"], stored):
        assert data[MANAGER]["value"] == proposal
    assert [issue["field_name"] for issue in returned["validation_issues"]] == [MANAGER]
    assert returned["human_review_required"] and returned["validation_status"] == "errors"
