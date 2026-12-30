"""Anonymized RTK2 ruling forms. No real documents or external transports."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pymupdf
import pytest
from ocr_platform.orchestration.router import load_profile
from ocr_platform.services import ocr_service
from ocr_platform.services.extraction_agent import ControlDate
from ocr_platform.services.rtk2_contract import case_field, guard_contract, select_control_date
from ocr_platform.services.validation_service import profile_field_issues
from test_profile_recovery import agent_transport, rtk2_answer
from test_rtk2_contract import HEADER, TEXT, worker_result
from test_rtk2_jev import F, H, decisions, extract, score

EVENTS = [
    ControlDate(date="14.10.2026", kind="scheduled", recipient="суд",
                quote="Назначить судебное заседание по требованию кредитора на 14.10.2026."),
    ControlDate(date="04.03.2027", kind="consideration_deadline", recipient="суд",
                quote="Требование будет рассмотрено без проведения судебного заседания не позднее 04.03.2027."),
    ControlDate(date="27.01.2027", kind="consideration_after", recipient="суд",
                quote="Требование будет рассмотрено не ранее 27.01.2027."),
    ControlDate(date="24.12.2026", kind="objections", recipient="участники дела",
                quote="Лицам, участвующим в деле, представить возражения до «24» декабря 2026 года."),
    ControlDate(date="17.12.2026", kind="response", recipient="должник",
                quote="Должнику представить отзыв до 17.12.2026."),
]


@pytest.mark.parametrize("index", range(5), ids=[e.kind for e in EVENTS])
def test_control_priority(index):
    items = list(reversed(EVENTS[index:]))
    info = {"value": None}
    select_control_date(info, items + [items[-1]])
    text = HEADER + "ОПРЕДЕЛИЛ:\f" + " ".join(x.quote for x in items)
    guard_contract(text, {H: info})
    event = EVENTS[index]
    assert info["value"] == event.date and info["control_kind"] == event.kind
    assert info["control_page"] == 2 and info["evidence_quote"] == event.quote
    assert info["source"] == "resolutive_part" and "validation_issue" not in info


@pytest.fixture(params=["incident", "separate_response"])
def enumerated_objections(request):
    from test_rtk2_contract import DUTY

    prefix = TEXT.split("ОПРЕДЕЛИЛ:")[0]
    if request.param == "incident":
        # OCR0337: preserve the role order, inflections and date before the action.
        event = ControlDate(
            date="24.12.2026", kind="objections", page=1,
            recipient="арбитражный управляющий, должник, конкурсный кредитор",
            quote="Предложить арбитражному управляющему, должнику, конкурсному кредитору, при наличии "
                  "мотивированных возражений в отношении требования кредитора в срок до 24.12.2026 "
                  "представить в канцелярию арбитражного суда письменные возражения",
        )
        return prefix + "ОПРЕДЕЛИЛ:\n" + event.quote + " с приложением документов.\fРазъяснения.", event, ""
    duty = DUTY.replace(" до 20.11.2026", "")
    event = ControlDate(
        date="24.12.2026", kind="objections", page=2, recipient="должник и финансовый управляющий",
        quote="Должнику и финансовому управляющему представить возражения относительно требования "
              "кредитора до 24.12.2026.",
    )
    return prefix + "\fОПРЕДЕЛИЛ:\n" + duty + "\n" + event.quote, event, duty


def test_enumerated_objections(enumerated_objections):
    text, event, _ = enumerated_objections
    info = {"value": None}
    select_control_date(info, [event])
    assert info["value"] == event.date and info["control_kind"] == event.kind
    assert info["control_recipient"] == event.recipient and info["control_page"] == event.page
    assert info["evidence_quote"] == event.quote
    guard_contract(text, {H: info})
    assert "validation_issue" not in info, info.get("validation_issue")
    assert info["value"] == event.date and info["source"] == "resolutive_part"
    assert info["control_kind"] == event.kind and info["control_recipient"] == event.recipient
    assert info["control_page"] == event.page and info["evidence_quote"] == event.quote


@pytest.mark.asyncio
async def test_enumerated_objections_delivery(monkeypatch, tmp_path, enumerated_objections):
    text, event, duty = enumerated_objections
    answer = rtk2_answer(
        hearing_date=event.date, hearing_date_candidates=[event.model_dump()],
        review_required=bool(duty), review_required_quote=duty or event.quote,
    )
    extraction = agent_transport(monkeypatch, [answer])
    calls = decisions(monkeypatch, {H: score(.43)})
    returned, sent, stored = await worker_result(monkeypatch, tmp_path, text)
    assert len(extraction) == 1
    _assert_objections_delivery(answer, event, bool(duty), calls, returned, sent, stored)


@pytest.fixture
def court_objections():
    # OCR0366: both reports share the same impersonal court-receipt clause.
    day = "24.12.2026"
    event = ControlDate(
        date=day, kind="objections", page=2, recipient="лица, участвующие в деле (в арбитражный суд)",
        quote="Установить, что возражения относительно требования должны поступить "
              f"непосредственно в арбитражный суд до истечения указанного срока , т.е. до {day} .",
    )
    response = ControlDate(
        date=day, kind="response", page=2, recipient="должник, финансовый управляющий",
        quote=f"Должнику, финансовому управляющему в срок до {day} представить письменный "
              "мотивированный отзыв на требование кредитора.",
    )
    text = (TEXT.split("ОПРЕДЕЛИЛ:")[0] + "\fО П Р Е Д Е Л И Л :\n"
            "Рассмотреть требование по истечении тридцати календарных дней со дня его предъявления.\n"
            + event.quote.replace("поступить ", "поступить\n").replace(f"до {day}", f"до\n{day}")
            + "\n" + response.quote)
    return text, event, response


def test_court_objections(court_objections):
    text, event, response = court_objections
    info = {"value": None}
    select_control_date(info, [event, response])
    expected = {"value": event.date, "control_kind": "objections", "control_page": 2,
                "control_recipient": event.recipient, "evidence_quote": event.quote}
    assert {key: info[key] for key in expected} == expected
    assert not info["control_alternatives"]
    guard_contract(text, {H: info})
    assert "validation_issue" not in info, info.get("validation_issue")
    assert {key: info[key] for key in expected} == expected
    assert info["source"] == "resolutive_part"


@pytest.mark.asyncio
async def test_court_objections_delivery(monkeypatch, tmp_path, court_objections):
    text, event, response = court_objections
    answer = rtk2_answer(
        hearing_date=event.date, hearing_date_candidates=[event.model_dump(), response.model_dump()],
        review_required=True, review_required_quote=response.quote,
    )
    extraction = agent_transport(monkeypatch, [answer])
    calls = decisions(monkeypatch, {H: score(.59)})
    returned, sent, stored = await worker_result(monkeypatch, tmp_path, text)
    assert len(extraction) == 1
    _assert_objections_delivery(answer, event, True, calls, returned, sent, stored)


def _assert_objections_delivery(answer, event, review_required, calls, returned, sent, stored):
    expected = {key: answer[key] for key in load_profile("rtk2")["fields"]}
    expected["case_number"] = "А71-8761/2026"
    assert len(expected) == 9
    for data in (stored, returned["fields"], sent["fields"]):
        assert {key: data[key]["value"] for key in expected} == expected
        assert data["review_required"]["value"] is review_required
    questions = [key for _, body in calls for key in body["questions"]]
    assert H not in questions, (questions, returned["human_review_reason"], returned["validation_issues"])
    assert "validation_issue" not in stored[H] and stored[H]["source"] == "resolutive_part"
    assert stored[H]["control_kind"] == event.kind and stored[H]["control_recipient"] == event.recipient
    assert stored[H]["control_page"] == event.page and stored[H]["evidence_quote"] == event.quote
    for public in (returned, sent):
        assert public["validation_status"] == "ok" and not public["validation_issues"]
        assert public["human_review_required"] is False and not public["human_review_reason"]


@pytest.mark.asyncio
async def test_control_delivery(monkeypatch, tmp_path):
    quote = TEXT.split("2. ")[-1]
    event = dict(date="22.12.2026", kind="consideration_deadline", recipient="суд", quote=quote, page=2)
    calls = decisions(monkeypatch, {})
    agent_transport(monkeypatch, [rtk2_answer(hearing_date_candidates=[event])])
    result, sent, stored = await worker_result(monkeypatch, tmp_path, TEXT.replace("2. ", "\f2. "))
    assert not calls and stored[H]["control_kind"] == event["kind"]
    assert stored[H]["control_page"] == 2 and stored[H]["evidence_quote"] == quote
    for public in (result, sent):
        assert public["fields"][H]["value"] == "22.12.2026"
        assert public["fields"][H]["source"] == "resolutive_part"
        assert public["validation_status"] == "ok" and not public["human_review_required"]
        assert not public["validation_issues"]


@pytest.mark.asyncio
async def test_conflicting_days_need_review(monkeypatch):
    first = EVENTS[0]
    other = first.model_copy(update={"date": "19.11.2026", "quote": first.quote.replace(first.date, "19.11.2026")})
    calls = decisions(monkeypatch, {})
    result = await extract(monkeypatch, TEXT + first.quote + " " + other.quote,
                           hearing_date=first.date, hearing_date_candidates=[first.model_dump(), other.model_dump()])
    assert not calls and result[H]["value"] is None
    assert {i.field_name for i in profile_field_issues(result, "rtk2")} == {H}


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["past", "page", "unlinked", "relative", "conditional", "reply"])
async def test_disputed_control(monkeypatch, mode):
    event = EVENTS[1].model_dump()
    if mode == "past":
        event.update(date="04.03.2026", quote=event["quote"].replace("2027", "2026"))
    if mode == "page":
        event["page"] = 1
    if mode == "relative":
        event.update(kind="objections", recipient="участники дела",
                     quote="Лицам, участвующим в деле, установить срок подачи возражений за пять дней до 04.03.2027.")
    if mode == "conditional":
        event.update(quote="Предельный срок разрешения обособленного спора в случае поступления "
                           "мотивированных возражений 04.03.2027.")
    if mode == "unlinked":
        event.update(quote="Заявителю представить подробный расчет долга до 04.03.2027.")
    if mode == "reply":
        event.update(kind="objections", recipient="участники дела", date="15.01.2027",
                     quote="Лицам, участвующим в деле, представить отзывы на возражения до 15.01.2027.")
    calls = decisions(monkeypatch, {H: score(.1)})
    text = TEXT.split("2. Требование")[0] + "\f2. " + event["quote"]
    result = await extract(monkeypatch, text, hearing_date_candidates=[event])
    assert len(calls) == 1
    assert calls[0][1]["state"]["fields"] == {H: {"value": event["date"], "quote": event["quote"]}}
    assert not result[H]["field_verifications"][H]["accepted"]
    assert result[H]["value"] == event["date"]
    assert {i.field_name for i in profile_field_issues(result, "rtk2")} == {H}


@pytest.mark.parametrize("engine", ["pdfplumber", "pymupdf"])
def test_profile_page_boundaries(tmp_path, engine):
    path = tmp_path / "ruling.pdf"
    with pymupdf.open() as pdf:
        pdf.new_page()
        for word in ["Header", "Deadline"]:
            pdf.new_page().insert_text((50, 80), word)
        pdf.save(path)
    config = dict(load_profile("rtk2")["models"]["ocr"], pdf_text_engine=engine)
    text, ocr, _, source = ocr_service.extract_text_at_ingest(str(path), "pdf", ocr_config=config)
    assert source == engine and not ocr
    assert [page.strip() for page in text.split("\f")] == ["", "Header", "Deadline"]
    plain = ocr_service.extract_text_at_ingest(str(path), "pdf", ocr_config={"pdf_text_engine": engine})
    assert plain[0].split() == ["Header", "Deadline"] and "\f" not in plain[0]


def test_completion_page_numbers_remain_excluded(tmp_path):
    path = tmp_path / "completion.pdf"
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((50, 25), "1")
        page.insert_text((50, 140), "Order")
        pdf.save(path)
    config = load_profile("procedure_completion")["models"]["ocr"]
    text, ocr, _, source = ocr_service.extract_text_at_ingest(str(path), "pdf", ocr_config=config)
    assert source == "pdfplumber" and not ocr and text == "Order"


def test_formtext_header():
    assert case_field(HEADER.replace("/2026", "/ FORMTEXT 2026"))["value"] == "А71-8761/2026"


@pytest.mark.parametrize(("name", "source", "ok"), [
    ("ООО ПКО Тест", "ООО ПКО Тест", True),
    ("Банк ТЕСТ (ПАО)", "Банка ТЕСТ (ПАО)", True),
    ("ООО ПКО «ВЕРНЕМ»", "ООО ПКО «Вернём»", True),
    ("ООО «Профессиональная коллекторская организация Тест»", "ООО ПКО «Тест»", True),
    ("ОО ПКО «Тест»", "ООО ПКО «Тест»", False),
    pytest.param("(требованием) ООО ПКО «Тест»", "(требованием) ООО ПКО «Тест»", False, id="prefix"),
    pytest.param("ООО ПКО «Тест» (юридический адрес", "ООО ПКО «Тест» (юридический адрес)", False, id="address"),
    pytest.param("ООО ПКО «Тест» ИНН 123", "ООО ПКО «Тест» ИНН 123", False, id="inn"),
    ("ООО «Тест»", "АО «Тест»", False),
    ("ООО «Второе»", "ООО «Первое», заинтересованное лицо ООО «Второе»", False),
])
def test_name_boundary(name, source, ok):
    quote = f"Рассмотрев заявление {source} о включении требования."
    data = {"creditor_name": {"value": name, "evidence_quote": quote}}
    guard_contract(quote, data)
    assert data["creditor_name"]["value"] == (name if ok else None)
    assert data["creditor_name"]["evidence_quote"] == quote


@pytest.mark.parametrize("quote", [
    pytest.param("Кредитор 08.11.2026 предъявил требование.", id="alias"),
    pytest.param("Кредитором подано заявление 08.11.2026.", id="submitted"),
    pytest.param("08.11.2026 г. в суд поступило заявление кредитора.", id="received"),
    pytest.param("08.11.2026 г. в суд поступило заявление заявителя.", id="applicant"),
    pytest.param("08.11.2026 через «Мой арбитр» (зарегистрировано судом 09.11.2026) ООО «Тест» подало заявление.",
                 id="stamp"),
])
def test_creditor_action(quote):
    role = "заявитель" if "заявителя" in quote else "кредитор"
    claim = f"Рассмотрев заявление ООО «Тест» (далее — {role})."
    data = {"creditor_name": {"value": "ООО «Тест»", "evidence_quote": claim},
            F: {"value": "08.11.2026", "evidence_quote": quote}}
    guard_contract(claim + " " + quote, data)
    assert data[F]["value"] == "08.11.2026" and data[F]["evidence_quote"] == quote
    assert data["creditor_name"]["value"] == "ООО «Тест»"


@pytest.mark.parametrize("order, expected", [
    pytest.param("Сторонам представить в месячный срок: заявителю – возражения на отзывы (при наличии). "
                 "Финансовому управляющему и должнику - отзыв на заявление, составленный по ст. 131.", True, id="list"),
    pytest.param("Должнику, финансовому управляющему в срок до 17.12.2026 – представить письменный отзыв "
                 "на требование; доказательства погашения долга (при наличии).", True, id="enclosures"),
    pytest.param("Должнику при необходимости ознакомиться с материалами дела; представить письменный отзыв "
                 "на заявление.", True, id="inspection"),
    pytest.param("Обязать должника и финансового управляющего представить копии документов; подготовить и "
                 "направить в суд обоснованный письменный отзыв на заявление. Лица вправе представить отзыв.",
                 True, id="separate"),
    pytest.param("Лица, участвующие в деле о банкротстве должника, вправе представить отзыв, "
                 "а в случае наличия возражений, возражения обосновать.", True, id="right"),
    pytest.param("Должнику, финансовому управляющему и иным лицам (по желанию) "
                 "обеспечить поступление в канцелярию суда мотивированного отзыва.", True, id="others"),
    pytest.param("Должнику и финансовому управляющему (по желанию) обеспечить поступление в суд отзыва.",
                 True, id="optional"),
    pytest.param("Должнику сообщить о наличии (отсутствии) возражений.", False, id="report"),
])
def test_review_scope(order, expected):
    info = {"value": False}
    guard_contract("ОПРЕДЕЛИЛ: " + order, {"review_required": info})
    assert info["value"] is expected
    assert bool(info.get("validation_issue")) == (expected is None)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["deadline", "conflict", "failure"])
async def test_control_fallback(monkeypatch, tmp_path, field_judge, mode):
    from ocr_platform.services import extraction_agent as agent

    profile = load_profile("rtk2")
    answer = rtk2_answer()
    first = EVENTS[1].model_copy(update={"date": "22.12.2026", "quote": TEXT.split("2. ")[-1]})
    text = TEXT + (" " + EVENTS[1].quote if mode == "conflict" else "")
    keys = [k for k, spec in profile["fields"].items() if spec["extraction_method"] == "llm"]
    calls = []

    async def individual(prompt, **kwargs):
        key = keys[len(calls)]
        calls.append((key, prompt))
        if key == H:
            if mode == "failure":
                raise RuntimeError("individual failed")
            return SimpleNamespace(data=kwargs["result_type"](
                hearing_date=None, hearing_date_confidence=.95, hearing_date_reasoning="Срок рассмотрения",
                hearing_date_candidates=[first, EVENTS[1]] if mode == "conflict" else [first]))
        return SimpleNamespace(data=SimpleNamespace(value=answer[key], confidence=.95, reasoning="Из текста"))

    combined = AsyncMock(side_effect=RuntimeError("combined failed"))
    monkeypatch.setattr(agent.agent_rtk2_combined, "run", combined)
    monkeypatch.setattr(agent.agent_generic, "run", individual)
    monkeypatch.setattr(agent.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(agent, "get_field_instruction", lambda *a, **kw: "old instruction")
    monkeypatch.setattr(agent, "_get_lf_client", lambda: None)
    field_judge.score = .95
    returned, sent, stored = await worker_result(monkeypatch, tmp_path, text)
    assert combined.await_count == 3 and [key for key, _ in calls] == keys
    assert all(profile["fields"][key]["prompt_instruction"] in prompt for key, prompt in calls
               if key in {H, F, "creditor_name", "review_required"})
    assert all(H not in call.kwargs["decisions_questions"] for call in field_judge.call_args_list)
    disputed = mode != "deadline"
    assert bool(stored[H].get("validation_issue")) is disputed
    if mode == "deadline":
        assert stored[H]["evidence_quote"] == first.quote and stored[H]["control_kind"] == first.kind
    else:
        assert ("Разные" if mode == "conflict" else "Не удалось") in stored[H]["validation_issue"]
    for data in (returned, sent):
        assert data["fields"][H]["value"] == stored[H]["value"] == (None if disputed else first.date)
        assert data["human_review_required"] is disputed
        assert data["validation_status"] == ("errors" if disputed else "ok")
        assert [issue["field_name"] for issue in data["validation_issues"]] == ([H] if disputed else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["empty", "conflict", "scheduled"])
async def test_control_fallback_transport(monkeypatch, tmp_path, field_judge, mode):
    from ocr_platform.services import extraction_agent as agent

    text = TEXT.split("2. ")[0].replace(" до 20.11.2026", "")
    events = []
    if mode == "conflict":
        text = TEXT + " " + EVENTS[1].quote
        events = [dict(EVENTS[1].model_dump(), date="22.12.2026", quote=TEXT.split("2. ")[-1]),
                  EVENTS[1].model_dump()]
    elif mode == "scheduled":
        quote = "Судебное заседание по требованию кредитора состоится 14.10.2026."
        text += quote
        events = [dict(EVENTS[0].model_dump(), quote=quote)]
    answer = rtk2_answer()
    profile = load_profile("rtk2")
    keys = [k for k, spec in profile["fields"].items() if spec["extraction_method"] == "llm"]
    hearing = dict(hearing_date=EVENTS[0].date if mode == "scheduled" else None,
                   hearing_date_candidates=events, hearing_date_confidence=.95, hearing_date_reasoning="Из текста")
    calls = agent_transport(monkeypatch, [
        hearing if key == H else dict(value=answer[key], confidence=.95, reasoning="Из текста") for key in keys
    ])
    combined = AsyncMock(side_effect=RuntimeError("combined failed"))
    monkeypatch.setattr(agent.agent_rtk2_combined, "run", combined)
    monkeypatch.setattr(agent.asyncio, "sleep", AsyncMock())
    field_judge.score = .95
    returned, sent, stored = await worker_result(monkeypatch, tmp_path, text)
    assert combined.await_count == 3 and len(calls) == len(keys)
    assert not any(info.get("llm_failure") for info in stored.values() if isinstance(info, dict))
    assert stored["review_required"]["value"] is True
    assert bool(stored[H].get("control_conflict")) == (mode == "conflict")
    if mode == "conflict":
        assert all(event["quote"] in stored[H]["evidence_quote"] for event in events)
    if mode == "scheduled":
        assert stored[H]["evidence_quote"] == quote
    for data in (returned, sent):
        assert data["fields"][H]["value"] == stored[H]["value"] == hearing["hearing_date"]
        assert data["human_review_required"] == (mode == "conflict")
        assert data["validation_status"] == ("errors" if mode == "conflict" else "ok")
        assert [issue["field_name"] for issue in data["validation_issues"]] == ([H] if mode == "conflict" else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("recover", [True, False])
async def test_missing_control_list(monkeypatch, tmp_path, recover):
    from test_profile_recovery import BACKUP

    missing = rtk2_answer()
    del missing["hearing_date_candidates"]
    event = dict(date="22.12.2026", kind="consideration_deadline", recipient="суд", quote=TEXT.split("2. ")[-1])
    retry = rtk2_answer(hearing_date_candidates=[event]) if recover else missing
    calls = agent_transport(monkeypatch, [missing, retry])
    returned, sent, stored = await worker_result(monkeypatch, tmp_path, TEXT)
    assert len(calls) == 2 and calls[-1]["model"] == BACKUP
    if recover:
        assert stored[H]["evidence_quote"] == event["quote"]
    else:
        assert any(info.get("llm_failure") for info in stored.values() if isinstance(info, dict))
    for data in (returned, sent):
        assert data["human_review_required"] is not recover
        assert data["validation_status"] == ("ok" if recover else "errors")
        assert data["fields"].get(H, {}).get("value") == (event["date"] if recover else None)


def test_creditor_comparison(monkeypatch):
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    from rtk2_metrics import creditor_matches

    name = "Акционерное общество «Банк Русский Стандарт»"
    assert creditor_matches(name, name) == (True, True)
    assert creditor_matches(name, "Акционерное общество «Банк Русский стандарт»") == (False, True)
    assert creditor_matches(name, "АО «Банк Русский Стандарт»") == (False, False)
    assert creditor_matches(None, name) == (False, False)


RECEIPT = ("29.08.2026 в суд поступило заявление кредитора Акционерное общество «Банк Русский Стандарт» "
           "№ 123 45 67 от 27.08.2026, обработано судом 30.08.2026.")


@pytest.mark.parametrize("quote", [
    pytest.param(RECEIPT, id="application"),
    pytest.param(RECEIPT.replace("обработано судом", "которое зарегистрировано"), id="registration"),
    pytest.param("29.08.2026 (зарегистрировано 30.08.2026) в арбитражный суд поступило требование "
                 "Акционерного общества «Банк Русский Стандарт» о включении в реестр.", id="claim"),
])
def test_receipt_evidence(quote):
    from test_rtk2_contract import FILING, fields

    data = fields()
    data["creditor_name"]["evidence_quote"] = quote
    data[F].update(value="29.08.2026", evidence_quote=quote)
    text = TEXT.replace(FILING, quote)
    if quote == RECEIPT:
        text = text.replace(quote, quote.rstrip(".") + " Судебным приказом от 01.02.2022 взыскан долг.")
        quote = quote.rstrip(".")
        data[F]["evidence_quote"] = data["creditor_name"]["evidence_quote"] = quote
    guard_contract(text, data)
    assert data[F]["value"] == "29.08.2026" and data[F]["evidence_quote"] == quote
    assert "поступления" in data[F]["reasoning"] and not data[F].get("validation_issue")


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["29.08.2026", "11.12.2025"], ids=["receipt", "outside"])
async def test_missing_receipt_evidence(monkeypatch, value):
    from test_rtk2_contract import FILING, fields

    from ocr_platform.services.rtk2_jev import verify_fields
    from ocr_platform.services.rtk2_postprocessing import guard_rtk2_results

    text = TEXT.replace(FILING, RECEIPT)
    data = fields()
    data["creditor_name"]["evidence_quote"] = RECEIPT
    data[F].update(value=value, evidence_quote="")
    pending = {}
    guard_rtk2_results(text, data, pending_dates=pending)
    assert data[F]["value"] is None and data[F]["validation_issue"]
    if value == "11.12.2025":
        assert F not in pending
        return
    assert pending == {F: {"value": value, "quote": ""}}
    calls = decisions(monkeypatch, {F: score(.99)})
    await verify_fields(data, pending, load_profile("rtk2")["models"]["verification"], text)
    assert len(calls) == 1 and set(calls[0][1]["questions"]) == {F, F + "_unique"}
    assert set(calls[0][1]["state"]["fields"]) == {F}
    assert data[F]["value"] == value and data[F]["source"] == "rtk2_jev"
    assert not data[F].get("validation_issue") and not data[F]["evidence_quote"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["receipt", "filing", "lower", "retry", "processing"])
async def test_receipt_delivery(monkeypatch, tmp_path, field_judge, mode):
    from unittest.mock import Mock

    from test_required_presence import reply, setup_agent
    from test_required_presence import score as presence_score
    from test_rtk2_contract import FILING

    from ocr_platform.services import field_review

    both = mode in {"filing", "lower"}
    text = TEXT.replace(FILING, (FILING + " " if both else "") + RECEIPT) + " Введена реализация имущества."
    if mode == "receipt":
        # No full stop between the ruling date, the findings and the first receipt.
        text = text.replace("рассмотрев заявление\n01 июня 2026 года должник обратился с заявлением о банкротстве. ",
                            "установил:\n")
        assert "установил:\n" + RECEIPT in text
    quoted = FILING if mode == "filing" else RECEIPT
    date = {"filing": "28.08.2026", "processing": "30.08.2026"}.get(mode, "29.08.2026")
    proposal = reply(creditor_name_quote=FILING if both else RECEIPT, creditor_application_date=date,
                     creditor_application_date_quote=quoted)
    missing = reply(creditor_application_date=None, creditor_application_date_quote="", creditor_name_quote=RECEIPT)
    agent = setup_agent(monkeypatch, *([missing, proposal] if mode == "retry" else [proposal]))
    presence = Mock(return_value=presence_score(F, .95))
    monkeypatch.setattr(field_review, "request_presence", presence)
    field_judge.score = .1
    returned, sent, stored = await worker_result(monkeypatch, tmp_path, text)
    assert agent.await_count == 1 + int(mode == "retry") and presence.call_count == int(mode == "retry")
    disputed = mode in {"lower", "processing"}
    assert field_judge.call_count == int(disputed)
    if disputed:
        assert list(field_judge.call_args.kwargs["decisions_questions"]) == [F]
        assert "При разных датах выбери подачу" in field_judge.call_args.kwargs["decisions_questions"][F]["instructions"]
    assert stored[F]["value"] == date and stored[F]["evidence_quote"] == quoted
    for public in (returned, sent):
        assert public["fields"][F]["value"] == date
        assert public["human_review_required"] == disputed
        assert public["validation_status"] == ("errors" if disputed else "ok")
        assert [x["field_name"] for x in public["validation_issues"]] == ([F] if disputed else [])


@pytest.mark.asyncio
async def test_claim_date_is_not_filing(monkeypatch):
    stamp = ("Акционерное общество «Банк Русский Стандарт» предъявило заявление № 123 от 20.10.2026 "
             "(зарегистрировано судом 21.10.2026).")
    calls = decisions(monkeypatch, {F: score(.1)})
    response = await extract(monkeypatch, TEXT + stamp, creditor_application_date="20.10.2026",
                             creditor_application_date_quote=stamp)
    assert len(calls) == 1
    assert "реквизит заявления" in calls[0][1]["questions"][F]["instructions"]
    assert response[F]["value"] == "20.10.2026" and not response[F]["field_verifications"][F]["accepted"]
    assert {i.field_name for i in profile_field_issues(response, "rtk2")} == {F}


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["full", "short_first", "full_first"])
async def test_scheduled_with_separate_report(monkeypatch, tmp_path, mode):
    quote = ("Назначить судебное заседание по требованию кредитора на 15.12.2026, "
             "к заседанию управляющему представить отчёт.")
    event = dict(date="15.12.2026", kind="scheduled", recipient="суд", quote=quote)
    calls = decisions(monkeypatch, "timeout")
    short = dict(event, quote=quote.split(",")[0])
    events = {"full": [event], "short_first": [short, event], "full_first": [event, short]}[mode]
    agent_transport(monkeypatch, [rtk2_answer(hearing_date_candidates=events)])
    result, sent, stored = await worker_result(monkeypatch, tmp_path, TEXT + " " + quote)
    assert not calls and stored[H]["evidence_quote"] == (quote if mode == "full" else short["quote"])
    for public in (result, sent):
        assert public["fields"][H]["value"] == event["date"]
        assert public["validation_status"] == "ok" and not public["human_review_required"]


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["accept", "reject", "timeout"])
async def test_decision_before_chronology(monkeypatch, verdict):
    decision = "decision_date"
    event = EVENTS[1].model_dump()
    event.update(date="04.03.2026", quote=event["quote"].replace("2027", "2026"))
    calls = decisions(monkeypatch, {})

    def verify(self, request):
        key, = json.loads(request.content)["questions"]
        calls.append(key)
        quote = json.loads(request.content)["state"]["fields"][key]["quote"]
        if key == H:
            assert quote == event["quote"]
        else:
            assert "08.08.2026" in quote and "04 сентября 2026" in quote
        if len(calls) == 1 or verdict == "timeout":
            raise httpx.ReadTimeout("offline")
        probability = .9 if verdict == "accept" and key == decision else .1
        return httpx.Response(200, json={"answers": {key: score(probability)}})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", verify)
    text = "Акт от 08.08.2026. " + TEXT + " " + event["quote"]
    short = dict(event, quote="не позднее 04.03.2026")
    result = await extract(monkeypatch, text, hearing_date_candidates=[short, event])
    assert result[H]["evidence_quote"] == event["quote"]
    assert "04 сентября 2026" in result[decision]["field_verifications"][decision]["quote"]
    if verdict == "accept":
        assert result[H]["field_verifications"][H]["quote"] == event["quote"]
    assert calls == [decision, decision] + ([H] if verdict == "accept" else [])
    assert result[decision]["value"] == "04.09.2026" and result[H]["value"] == event["date"]
    assert {i.field_name for i in profile_field_issues(result, "rtk2")} == (
        {H} if verdict == "accept" else {decision}
    )


@pytest.mark.parametrize("valid", [True, False], ids=["full_evidence", "unconfirmed"])
def test_duplicate_deadline_evidence(valid):
    event = EVENTS[1]
    short = event.model_copy(update={"quote": "не позднее 04.03.2027"})
    info = {"value": None}
    select_control_date(info, [short, event])
    guard_contract("ОПРЕДЕЛИЛ: " + (event.quote if valid else short.quote), {H: info})
    assert info["value"] == event.date
    assert bool(info.get("validation_issue")) != valid
    assert info["evidence_quote"] == (event.quote if valid else short.quote)


@pytest.mark.asyncio
@pytest.mark.parametrize("cached", [True, False], ids=["cache", "auto"])
async def test_detected_pdf_pages(monkeypatch, tmp_path, cached):
    from ocr_platform.orchestration import router

    full = TEXT.replace("2. ", "\f2. ")
    quote = TEXT.split("2. ")[-1]
    event = dict(date="22.12.2026", kind="consideration_deadline", recipient="суд", quote=quote, page=2)
    calls = decisions(monkeypatch, {})
    agent_transport(monkeypatch, [rtk2_answer(hearing_date_candidates=[event])])
    monkeypatch.setattr(router, "detect_document_type", lambda *a, **kw: SimpleNamespace(
        document_type="rtk2", confidence=1.0, model_name="offline", source="llm"))
    monkeypatch.setattr(ocr_service, "extract_text_from_pdf",
                        lambda path, page_separator="\n": full.replace("\f", page_separator))
    result, sent, stored = await worker_result(monkeypatch, tmp_path, full.replace("\f", "\n"),
                                               auto_pdf=not cached, cached_pdf=cached)
    assert not calls and stored[H]["control_page"] == 2
    for public in (result, sent):
        assert public["fields"][H]["value"] == event["date"]
        assert not public["human_review_required"]


def test_keep_corrected_cache(tmp_path):
    path = tmp_path / "ruling.pdf"
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((50, 80), "Original")
        pdf.save(path)
    assert ocr_service.restore_pdf_boundaries(str(path), TEXT) == TEXT


@pytest.mark.asyncio
async def test_corrected_header_with_absent_filing(monkeypatch):
    from ocr_platform.services import document_intel_service, extraction_agent, llm_gateway

    corrected = "Акт от 08.08.2026. " + TEXT
    monkeypatch.setattr(extraction_agent, "_correct_text_via_vision", AsyncMock(return_value=corrected))
    monkeypatch.setattr(llm_gateway, "_log_llm_call_to_mlflow", lambda **kwargs: None)
    agent_transport(monkeypatch, [rtk2_answer(has_text_distortions=True),
                                  rtk2_answer(creditor_application_date=None, creditor_application_date_quote="")])
    calls = []

    def respond(self, request):
        body = json.loads(request.content)
        key, = body["questions"]
        calls.append(key)
        assert body["state"]["document"] == corrected
        if key == "decision_date":
            assert "08.08.2026" in body["state"]["fields"][key]["quote"]
            if calls.count(key) == 1:
                raise httpx.ReadTimeout("offline")
        return httpx.Response(200, json={"answers": {key: score(.1 if key == F else .9)}})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    result = await document_intel_service.simple_extract_fields(
        "Повреждённая шапка", load_profile("rtk2"), "rtk2", "run", "doc", "sample.pdf", content_type="pdf",
    )
    assert calls == [F, "decision_date", "decision_date"]
    assert result[F]["presence_check"]["status"] == "absent"
    assert result["decision_date"]["field_verifications"]["decision_date"]["accepted"]


@pytest.fixture
def documentary_deadline():
    limit = ControlDate(
        date="04.03.2027", kind="consideration_deadline", recipient="Арбитражный суд", page=2,
        quote="Предельный срок рассмотрения заявления в порядке документарного производства – 04 марта 2027 года.",
    )
    objections = ControlDate(
        date="24.12.2026", kind="objections", recipient="Стороны (лица, участвующие в деле)", page=2,
        quote="Стороны вправе представить возражения в срок до 24 декабря 2026 года.",
    )
    replies = ControlDate(
        date="15.01.2027", kind="response", recipient=objections.recipient, page=2,
        quote="Стороны вправе представить отзывы на возражения в срок до 15 января 2027 года.",
    )
    text = (
        TEXT.split("ОПРЕДЕЛИЛ:")[0] + "ОПРЕДЕЛИЛ:\nРассмотреть спор без проведения судебного заседания.\f"
        + objections.quote + "\n" + replies.quote + "\n" + limit.quote.replace(" –", "\n–")
        + "\nЕсли отзыв на заявление поступил после истечения срока, он возвращается отправителю."
    )
    return text, [limit, objections, replies]


def test_documentary_deadline(documentary_deadline):
    text, candidates = documentary_deadline
    limit = candidates[0]
    info = {"value": None}
    select_control_date(info, candidates)
    assert info["value"] == "04.03.2027" and info["control_kind"] == "consideration_deadline"
    assert info["control_recipient"] == limit.recipient and info["control_page"] == 2
    assert info["evidence_quote"] == limit.quote
    guard_contract(text, {H: info})
    assert "validation_issue" not in info, info.get("validation_issue")
    assert info["value"] == limit.date and info["source"] == "resolutive_part"
    assert info["control_kind"] == limit.kind and info["control_page"] == 2
    assert info["evidence_quote"] == limit.quote


@pytest.mark.asyncio
async def test_documentary_deadline_delivery(monkeypatch, tmp_path, documentary_deadline):
    text, candidates = documentary_deadline
    limit, objections, replies = candidates
    review = "review_required"
    quote = objections.quote + " " + replies.quote
    answer = rtk2_answer(
        hearing_date=limit.date, hearing_date_candidates=[item.model_dump() for item in candidates],
        review_required=False, review_required_quote=quote,
    )
    agent_transport(monkeypatch, [answer])
    calls = decisions(monkeypatch, {H: score(.95), review: score(.55)})
    returned, sent, stored = await worker_result(monkeypatch, tmp_path, text)
    expected = {key: answer[key] for key in load_profile("rtk2")["fields"]}
    expected["case_number"] = "А71-8761/2026"
    assert len(expected) == 9
    for data in (stored, returned["fields"], sent["fields"]):
        assert {key: data[key]["value"] for key in expected} == expected
        assert data[review]["value"] is False
    for public in (returned, sent):
        assert public["human_review_required"] is True
        assert public["human_review_reason"] == "jev_field_requires_review"
        assert [issue["field_name"] for issue in public["validation_issues"]] == [review]
    assert not stored[review]["field_verifications"][review]["accepted"]
    assert calls[-1][1]["state"] == {"document": text, "fields": {review: {"value": False, "quote": quote}}}
    assert [list(body["questions"]) for _, body in calls] == [[review]]
    assert "validation_issue" not in stored[H]
    assert stored[H]["control_kind"] == limit.kind and stored[H]["control_page"] == 2
    assert stored[H]["evidence_quote"] == limit.quote and stored[H]["source"] == "resolutive_part"


def test_explicit_limit_after_objection_replies():
    limit = ControlDate(kind="consideration_deadline", recipient="суд", date="05.02.2027",
                        quote="Предельный срок рассмотрения обособленного спора 05.02.2027.")
    other = ControlDate(kind="objections", recipient="участники", date="15.01.2027",
                        quote="Лицам, участвующим в деле, представить отзывы на возражения до 15.01.2027.")
    info = {"value": other.date}
    select_control_date(info, [other, limit])
    guard_contract("ОПРЕДЕЛИЛ: " + other.quote + " " + limit.quote, {H: info})
    assert info["value"] == limit.date and info["control_kind"] == limit.kind
    assert info["evidence_quote"] == limit.quote and not info.get("validation_issue")


def test_openapi_control_date():
    from ocr_platform.api.main import app

    schema = app.openapi()["components"]["schemas"]["DocumentResultResponse"]
    contract = schema["properties"]["fields"]["description"].split("Контрольная дата рассмотрения текущего требования")[1]
    priorities = ["назначенная дата заседания", "предельная дата рассмотрения", "дата «после»",
                  "общий срок возражений", "срок отзыва финансового управляющего или должника"]
    offsets = [contract.index(label) for label in priorities]
    assert offsets == sorted(offsets)
    assert "null без вычислений" in contract and "null и ручную сверку" in contract
    assert "rtk2_requires_review или jev_field_requires_review" in contract


def test_same_day_in_two_roles():
    objections = EVENTS[3]
    after = ControlDate(kind="consideration_after", recipient="суд", date=objections.date,
                        quote="Требование будет рассмотрено после 24.12.2026.")
    info = {"value": None}
    select_control_date(info, [objections, after])
    guard_contract("ОПРЕДЕЛИЛ: " + objections.quote + " " + after.quote, {H: info})
    assert info["value"] == objections.date and info["control_kind"] == "consideration_after"
    assert info["evidence_quote"] == after.quote and not info.get("validation_issue")
