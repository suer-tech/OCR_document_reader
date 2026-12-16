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
from test_rtk2_contract import FILING, TEXT, worker_result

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
    (path, body), = calls
    assert path.endswith("/decisions") and body["model"] == "typesafe/jev-1.14"
    assert body["state"] == {"fields": {F: {"value": value, "quote": quote,
                                          "target": result["creditor_name"]["value"],
                                          "date_words": "1 февраля 2022 года" if mode == "contract" else "28 августа 2026 года"}}}
    assert list(body["questions"]) == [F, F + "_unique"]
    uniqueness = body["questions"][F + "_unique"]["instructions"]
    assert "Даты договоров, поступления в суд и уточнений не считай подачами" in uniqueness
    assert "Если заявлений несколько и не указано, какое рассматривается, ответь нет" in uniqueness
    issues = profile_field_issues(result, "rtk2")
    assert result[D]["value"] == "04.09.2026" and result["review_required"]["value"] is True
    if mode == "confirmed":
        assert result[F]["value"] == value and result[F]["source"] == "rtk2_jev"
        assert result[F]["confidence"] == .6 and result[F]["evidence_quote"] == quote
        assert "validation_issue" not in result[F] and not issues
    else:
        assert result[F]["value"] is None and result[F]["validation_issue"]
        assert review_requirement(1, issues) == (True, "rtk2_requires_review")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["all", "partial", "none"])
async def test_independent_decisions(monkeypatch, mode):
    keys = {"all": [F, D, H], "partial": [D], "none": []}[mode]
    calls = decisions(monkeypatch, {key: score(.92) for key in keys})
    result = await extract(monkeypatch, MULTI, creditor_application_date_quote=BASIS,
                           decision_date="04.09.2026", hearing_date="14.10.2026")
    (_, body), = calls
    assert set(body["questions"]) == {D, H, F, D + "_unique", H + "_unique", F + "_unique"}
    assert len({q["instructions"] for q in body["questions"].values()}) == 6
    submitted = body["state"]["fields"]
    assert submitted[D]["quote"] == MULTI.split("Судья")[0]
    assert submitted[F]["quote"] == BASIS
    assert all(s in submitted[H]["quote"] for s in ("14.10.2026", "19.11.2026"))
    assert "должник" not in json.dumps(submitted, ensure_ascii=False)
    for key in (F, D, H):
        if key in keys:
            assert result[key]["value"] == submitted[key]["value"]
            assert "validation_issue" not in result[key]
        else:
            assert result[key]["value"] is None and result[key]["validation_issue"]
    assert {i.field_name for i in profile_field_issues(result, "rtk2")} == {F, D, H} - set(keys)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["single", "repeat", "incoming", "wrong_name", "invented", "outside",
                                  "invalid", "disabled", "no_action", "no_claim", "bad_threshold"])
async def test_skip_verifier(monkeypatch, mode):
    calls = decisions(monkeypatch, {F: score(1)})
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
    assert not calls
    assert result[F]["value"] == (value if mode in {"single", "repeat"} else None)


@pytest.mark.asyncio
async def test_unavailable_verifier(monkeypatch):
    def unavailable(**kwargs):
        raise TimeoutError

    monkeypatch.setattr(ambiguity_jev, "call_llm_json_with_fallback", unavailable)
    result = await extract(monkeypatch, TEXT.replace(FILING, BASIS), creditor_application_date_quote=BASIS)
    assert result[F]["value"] is None and result[F]["validation_issue"]
    assert review_requirement(1, profile_field_issues(result, "rtk2")) == (True, "rtk2_requires_review")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["no_header", "outside", "no_hearing"])
async def test_local_date_limits(monkeypatch, mode):
    calls = decisions(monkeypatch, {D: score(1), H: score(1)})
    text = MULTI.replace(BASIS, FILING)
    if mode == "no_header":
        text = "Акт от 08.08.2026 и акт от 04.09.2026. " + FILING
    result = await extract(monkeypatch, text,
                           decision_date="04.09.2026" if mode == "no_header" else "17.08.2026",
                           hearing_date=None if mode == "no_hearing" else "16.12.2026")
    assert not calls
    assert result[D]["value"] is None and result[H]["value"] is None
    assert result[F]["value"] == "28.08.2026"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["confirmed", "rejected", "timeout"])
async def test_delivery(monkeypatch, tmp_path, mode):
    accepted = mode == "confirmed"
    calls = decisions(monkeypatch, "timeout" if mode == "timeout" else {F: score(.94 if accepted else .09)})
    agent = agent_transport(monkeypatch, [rtk2_answer(creditor_name_quote=FILING[:-1],
                                                      creditor_application_date_quote=BASIS)])
    returned, sent, stored = await worker_result(monkeypatch, tmp_path, TEXT.replace(FILING, BASIS))
    assert len(agent) == len(calls) == 1
    assert returned["validation_status"] == ("ok" if accepted else "errors")
    assert returned["human_review_required"] is not accepted
    assert returned["human_review_reason"] == (None if accepted else "rtk2_requires_review")
    for data in (returned["fields"], sent["fields"], stored):
        assert data[F]["value"] == ("28.08.2026" if accepted else None)
        assert data[D]["value"] == "04.09.2026"
    assert stored[F]["source"] == ("rtk2_jev" if accepted else "rtk2_evidence_guard")
