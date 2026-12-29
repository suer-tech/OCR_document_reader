"""Current-claim evidence and public delivery checks without external providers."""
import copy
import json
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from ocr_platform.orchestration.router import load_profile
from ocr_platform.services import extraction_agent
from ocr_platform.services.rtk2_contract import case_field, guard_contract
from ocr_platform.services.validation_service import profile_field_issues, review_requirement

HEADER = "Арбитражный суд\nОпределение\nг. Ижевск Дело № А71- 8761/2026 Т/2\n04 сентября 2026 года\nСудья рассмотрев заявление\n"
FILING = "28.08.2026 Акционерное общество «Банк Русский Стандарт» обратилось в суд с заявлением о включении требований."
DUTY = "Должнику и финансовому управляющему представить в суд до 20.11.2026 отзыв на заявление, кредитору — результаты исполнительного производства (при наличии)."
TEXT = HEADER + "01 июня 2026 года должник обратился с заявлением о банкротстве. " + FILING + "\nОПРЕДЕЛИЛ:\n1. " + DUTY + "\n2. Требование будет рассмотрено без проведения судебного заседания не позднее 22.12.2026."


def fields():
    return {
        "case_number": {"value": None}, "decision_date": {"value": "17.08.2026"},
        "creditor_name": {"value": "Акционерное общество «Банк Русский Стандарт»", "evidence_quote": FILING},
        "creditor_application_date": {"value": "28.08.2026", "evidence_quote": FILING},
        "hearing_date": {"value": "22.12.2026"}, "review_required": {"value": True},
        "debtor_full_name": {"value": "Иванов Иван Иванович"},
        "procedure_type": {"value": "реализация имущества"},
        "financial_manager_full_name": {"value": "Петров Пётр Петрович"},
    }


def test_required_fields_match_profile_and_false_is_a_filled_value():
    from ocr_platform.services.rtk2_contract import REQUIRED_FIELDS
    from ocr_platform.services.quality_service import compute_quality_scores

    profile = load_profile("rtk2")
    assert set(REQUIRED_FIELDS) == {name for name, info in profile["fields"].items() if info.get("required")}
    assert compute_quality_scores("text", {"review_required": {"value": False}})[1] == 1.0


def test_customer_example_and_legacy_fields_preserved():
    before = fields()
    result = guard_contract(TEXT, copy.deepcopy(before))
    assert result["case_number"]["value"] == "А71-8761/2026"
    assert result["decision_date"]["value"] == "04.09.2026"
    assert result["creditor_name"]["value"] == before["creditor_name"]["value"]
    assert result["creditor_application_date"]["value"] == "28.08.2026"
    assert result["hearing_date"]["value"] is None
    assert result["review_required"]["value"] is True
    assert "20.11.2026 отзыв" in result["review_required"]["reasoning"]
    for name in ["debtor_full_name", "procedure_type", "financial_manager_full_name"]:
        assert result[name] == before[name]
    assert profile_field_issues(result, "rtk2") == []


@pytest.mark.parametrize("number", ["А71- 8761/2026 Т/2", "A71 — 8761/26 Т/3", "А71-8761/2026-12 «Б»"])
def test_main_case_has_no_dispute_suffix(number):
    assert case_field(f"Определение\nДело № {number}\nСудья рассмотрев заявление") ["value"] == "А71-8761/2026"


@pytest.mark.parametrize("number", ["А71-8761-6/2026", "A71 – 8761 – 12/26", "А71-8761-3/2026-2"])
def test_dispute_before_year_keeps_main_case(number):
    assert case_field(f"Дело № {number}\nСудья")["value"] == "А71-8761/2026"


def test_header_disputes_must_belong_to_one_case():
    header = "Дело № А71-8761-6/2026\nДело № А71-8761-9/2026"
    assert case_field(header)["value"] == "А71-8761/2026"
    assert case_field(header + "\nДело № А71-8762/2026")["value"] is None


def test_header_case_not_body_reference_or_enforcement_document():
    text = "Определение\nСудья рассмотрев заявление. Дело № А99-999/2025. Исполнительный лист № 2-1008/2022."
    assert case_field(text)["value"] is None
    assert case_field(HEADER + text)["value"] == "А71-8761/2026"


def test_conflicting_header_numbers_require_review_instead_of_first_match():
    assert case_field("Дело № А71-8761/2026\nДело № А99-999/2025\nСудья") ["value"] is None


@pytest.mark.parametrize("ruling,expected", [
    ("Назначить судебное заседание на 15.12.2026.", "15.12.2026"),
    ("Рассмотрение требования назначить на «15» декабря 2026 года.", "15.12.2026"),
    ("Судебное заседание назначено на 15.12.2026.", "15.12.2026"),
    ("Назначить заявление к рассмотрению в судебном заседании на 15.12.2026.", "15.12.2026"),
    ("Судебное заседание будет назначено дополнительно.", None),
    ("Назначить судебное заседание на следующую неделю, представить сведения о задолженности по состоянию на 01.02.2027.", None),
    ("Назначить судебное заседание по требованию кредитора на 15.12.2026, к заседанию управляющему представить пояснения по отчёту.", "15.12.2026"),
    ("Назначить судебное заседание по жалобе на 15.12.2026, к заседанию представить пояснения по требованию.", None),
    ("Назначить судебное заседание по требованию кредитора на 15.12.2026, к заседанию управляющему представить отчёт.", "15.12.2026"),
    ("Требование рассмотреть без проведения судебного заседания. Назначить судебное заседание на 15.01.2027 по жалобе. Назначить судебное заседание на 16.01.2027 по отчёту управляющего.", None),
    ("Требование рассмотреть без проведения судебного заседания. Назначить судебное заседание по жалобе на действия управляющего на 15.01.2027.", None),
    ("Назначить судебное заседание на 15.01.2027 по жалобе на действия управляющего.", None),
    ("Представить отзыв до 20.11.2026. Рассмотреть не позднее 22.12.2026.", None),
    ("Рассмотреть без судебного заседания не позднее 22.12.2026.", None),
    ("Назначить судебное заседание на 31.11.2026.", None),
])
def test_hearing_only_when_explicit_and_valid(ruling, expected):
    text = HEADER + "Ранее судебное заседание назначено на 10.10.2026.\nОПРЕДЕЛИЛ:\n" + ruling
    assert guard_contract(text, {"hearing_date": {"value": "04.10.2026"}})["hearing_date"]["value"] == expected


@pytest.mark.parametrize("ruling,expected", [
    ("Финансовому управляющему предоставить письменный отзыв.", True),
    ("Обязать должника направить возражения относительно требования кредитора.", False),
    ("Должник обязан представить отзыв.", True),
    ("Лица, участвующие в деле, вправе представить возражения.", False),
    ("Финансовый управляющий вправе представить возражения.", False),
    ("Заявления, ходатайства, отзывы и иные документы могут быть представлены через сайт суда.", False),
    ("Кредитору представить отзыв на апелляционную жалобу.", False),
    ("Должнику представить отзыв на апелляционную жалобу.", False),
    ("Должник не обязан представить отзыв.", False),
    pytest.param("Предложить финансовому управляющему представить отзыв.", True, id="direct"),
    ("Предложить арбитражному управляющему направить письменный отзыв на заявление.", True),
    ("Предложить должнику и финансовому управляющему представить отзыв на требование.", True),
    pytest.param("Предложить должнику представить отзыв при наличии возражений.", True, id="conditional"),
    ("При необходимости предложить должнику представить отзыв.", True),
    pytest.param("Предложить представить: должнику — отзыв (при его наличии).", True, id="conditional-list"),
    ("Предложить представить: должнику — отзыв при несогласии с требованиями.", True),
    pytest.param("Предложить кредитору представить отзыв на возражения должника.", False, id="creditor"),
    ("Предложить представить: кредитору — отзыв; должнику — справку.", True),
    pytest.param("Предложить должнику представить отзыв на апелляционную жалобу.", False, id="appeal"),
    ("Должнику при необходимости представить отзыв.", True),
    ("Финансовому управляющему представить пояснения.", False),
    ("Должнику представить возражения на отчёт управляющего.", False),
    pytest.param("Обязать кредитора вручить копию должнику и представить возражения (при наличии) по требованию.",
                 False, id="copy-only"),
    pytest.param("Должнику явиться в заседание, кредитору представить возражения (при наличии) по требованию.",
                 False, id="hearing-only"),
    pytest.param("Обязать кредитора направить копию заявления должнику и представить возражения (при наличии) "
                 "по требованию.", False, id="copy-recipient"),
    pytest.param("Обязать представителя должника представить возражения (при наличии) по требованию.",
                 False, id="representative"),
    pytest.param("Должнику представить документы, заявителю представить возражения (при наличии) по требованию.",
                 False, id="different-recipient"),
    pytest.param("Должнику представить возражения (при наличии) по иному требованию.", False, id="other-claim"),
    pytest.param("Обязать должника представить возражения (при наличии).", False, id="if-any-order"),
    pytest.param("При необходимости должнику представить возражения (при наличии).", False, id="if-any-condition"),
    pytest.param("Должнику представить возражения (при наличии).", False, id="if-any"),
    pytest.param("Предложить арбитражному управляющему представить возражения (при наличии) по требованию.",
                 False, id="if-any-propose"),
    pytest.param("Должник вправе представить возражения (при наличии) относительно требований кредитора.",
                 False, id="if-any-right"),
    pytest.param("Кредитору представить возражения (при наличии) на заявление должника.",
                 False, id="if-any-creditor"),
    pytest.param("Должнику представить возражения (при наличии) на отчёт управляющего.",
                 False, id="if-any-report"),
])
def test_review_requires_current_duty_not_keyword(ruling, expected):
    text = HEADER + "Ранее должнику представить отзыв.\nОПРЕДЕЛИЛ:\n" + ruling
    result = guard_contract(text, {"review_required": {"value": True}})
    assert result["review_required"]["value"] is expected
    assert ruling.split(";")[0] in result["review_required"]["reasoning"]
    if expected is None:
        assert review_requirement(1.0, profile_field_issues(result, "rtk2")) == (True, "rtk2_requires_review")


def test_explanations_substituting_for_review_have_grounded_semantic_evidence():
    quote = "Финансовому управляющему представить пояснения по требованию кредитора вместо отзыва."
    result = guard_contract("ОПРЕДЕЛИЛ:\n" + quote, {"review_required": {"value": True, "evidence_quote": quote}})
    assert result["review_required"]["value"] is True


@pytest.mark.parametrize("date,quote", [
    ("01.06.2026", "01 июня 2026 года должник обратился с заявлением о банкротстве."),
    ("20.08.2026", "Сообщение опубликовано в ЕФРСБ 20.08.2026."),
    ("04.09.2026", FILING),
    ("28.08.2026", "28.08.2026 ООО «Другой кредитор» обратилось с заявлением."),
    ("28.08.2026", "Придуманная цитата"),
])
def test_filing_date_cannot_be_borrowed_from_other_actor_or_event(date, quote):
    data = fields()
    data["creditor_application_date"] = {"value": date, "evidence_quote": quote}
    result = guard_contract(TEXT + quote, data)
    assert result["creditor_application_date"]["value"] is None
    assert review_requirement(1.0, profile_field_issues(result, "rtk2"))[0]


def test_missing_application_date_is_null_and_reviewable():
    data = fields()
    data["creditor_application_date"] = {"value": None}
    result = guard_contract(TEXT, data)
    assert result["creditor_application_date"]["value"] is None
    assert any(i.field_name == "creditor_application_date" for i in profile_field_issues(result, "rtk2"))


@pytest.mark.parametrize("value", ["29.07.2026", None])
@pytest.mark.parametrize("statement", [
    "рассмотрев заявление Акционерного общества «Банк Русский Стандарт» о включении требований (вх. № 69040 от 29.07.2026)",
    "29.07.2026 поступило заявление Акционерного общества «Банк Русский Стандарт» о включении требований.",
    "29.07.2026 зарегистрировано заявление Акционерного общества «Банк Русский Стандарт» о включении требований.",
])
def test_incoming_does_not_override_explicit_filing(statement, value):
    data = fields()
    data["creditor_application_date"] = {"value": value, "evidence_quote": statement}
    result = guard_contract(TEXT + statement, data)
    assert result["creditor_application_date"]["value"] is None
    assert "входящая" in result["creditor_application_date"]["reasoning"].lower()
    assert review_requirement(1.0, profile_field_issues(result, "rtk2")) == (True, "rtk2_requires_review")


@pytest.mark.parametrize("header_text", [
    "Определение\nСудья рассмотрев заявление. Определением от 01.06.2026...",
    "Определение\n31.11.2026\nСудья рассмотрев заявление...",
    "Определение\n04.09.2026\n05.09.2026\nСудья рассмотрев заявление...",
])
def test_missing_invalid_or_ambiguous_header_date_is_not_taken_from_body(header_text):
    result = guard_contract(header_text, {"decision_date": {"value": "01.06.2026"}})
    assert result["decision_date"]["value"] is None
    assert result["decision_date"].get("validation_issue")


@pytest.mark.parametrize("office, accepted", [
    ("Межрайонной инспекции Федеральной налоговой службы № 7 по Омской области", True),
    ("Межрайонной ИФНС России №7 по Омской области", True),
    ("Межрайонной инспекции Федеральной налоговой службы № 17 по Омской области", False),
    ("Межрайонной инспекции Федеральной налоговой службы № 7 по Томской области", False),
    ("МИФНС №7 по Томской области и МИФНС №17 по Омской области", False),
])
def test_tax_office_requires_same_number_and_region_in_claim_quote(office, accepted):
    name = "Межрайонная инспекция Федеральной налоговой службы № 7 по Омской области"
    quote = f"Поступило заявление {office} о включении требования."
    data = {"creditor_name": {"value": name, "evidence_quote": quote}}
    result = guard_contract(HEADER + quote, data)
    assert result["creditor_name"]["value"] == (name if accepted else None)


def test_creditor_without_verbatim_evidence_is_not_accepted():
    data = fields()
    data["creditor_name"]["evidence_quote"] = "Акционерное общество «Банк Русский Стандарт» якобы подало требование."
    result = guard_contract(TEXT, data)
    assert result["creditor_name"]["value"] is None
    assert result["creditor_application_date"]["value"] is None


def test_federal_tax_name_in_claim_and_filing_quotes():
    # Anonymized excerpts from the same ruling. The filing omits «России».
    name = "Федеральная налоговая служба России"
    claim = ("с заявлением Федеральной налоговой службы России (ИНН …, ОГРН …, …) "
             "о включении требования в реестр требований кредиторов")
    filing = ("01.02.2026 Федеральная налоговая служба обратилась в арбитражный суд … с заявлением "
              "о включении в реестр требований кредиторов должника требования в сумме 102 рубля 02 копейки.")
    data = {
        "creditor_name": {"value": name, "evidence_quote": claim},
        "creditor_application_date": {"value": "01.02.2026", "evidence_quote": filing},
    }
    pending = {}
    guard_contract(f"{claim}\n{filing}", data, pending_dates=pending)
    assert data["creditor_name"]["value"] == name
    assert data["creditor_application_date"]["value"] == "01.02.2026"
    assert not pending
    assert all("validation_issue" not in info for info in data.values())


def test_grounded_creditor_does_not_retain_unsupported_succession_in_reasoning():
    data = fields()
    data["creditor_name"]["reasoning"] = "Другой банк — первоначальный кредитор, требования переданы заявителю."
    result = guard_contract(TEXT, data)
    assert result["creditor_name"]["value"] == data["creditor_name"]["value"]
    assert result["creditor_name"]["reasoning"] == f"Наименование по тексту рассматриваемого требования. Цитата: «{FILING}»."
    assert "первоначальный" not in result["creditor_name"]["reasoning"]


@pytest.mark.asyncio
async def test_combined_extraction_requests_new_fields_and_guards_stale_remote_prompts(monkeypatch):
    profile = load_profile("rtk2")
    data = {}
    for name, value in fields().items():
        if name == "case_number":
            continue
        data.update({name: value["value"], name + "_confidence": .95, name + "_reasoning": "Из текста"})
    data.update(creditor_name_quote=FILING, creditor_application_date_quote=FILING,
                review_required_quote=DUTY, has_text_distortions=False, hearing_date_candidates=[])
    validated = extraction_agent.Rtk2Result.model_validate(data)
    run = AsyncMock(return_value=SimpleNamespace(data=validated))
    monkeypatch.setattr(extraction_agent.agent_rtk2_combined, "run", run)
    monkeypatch.setattr(extraction_agent, "get_field_instruction", lambda *a, **kw: "old instruction")
    monkeypatch.setattr(extraction_agent, "_get_lf_client", lambda: None)
    result = await extraction_agent.run_agent_extraction(TEXT, profile["fields"], "rtk2", profile)
    assert set(result) == set(profile["fields"])
    assert result["case_number"]["value"] == "А71-8761/2026"
    assert result["creditor_application_date"]["value"] == "28.08.2026"
    assert run.await_count == 1
    assert "NEVER calculate" in run.call_args.args[0]
    assert "<field>_confidence" in run.call_args.args[0]
    prompt = run.call_args.args[0]
    for key in ("financial_manager_full_name", "creditor_name", "creditor_application_date",
                "hearing_date", "review_required"):
        assert profile["fields"][key]["prompt_instruction"] in prompt
    assert "Полное ФИО имеет приоритет" in prompt
    assert "верни фамилию и инициалы в самом поле" in prompt
    assert "Never expand initials" in prompt.split("RTK2 contract", 1)[1]
    assert "old instruction" in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize(("answer", "expected"), [
    ("Багиева В.А.", "Багиева В.А."), ("null", None), ("", None),
], ids=["initials", "string-null", "empty"])
async def test_individual_manager_fallback(monkeypatch, answer, expected):
    profile = load_profile("rtk2")
    key = "financial_manager_full_name"
    requested = {name: profile["fields"][name] for name in (key, "hearing_date")}
    combined = AsyncMock(side_effect=RuntimeError("combined failed"))
    generic = AsyncMock(side_effect=[
        SimpleNamespace(data=SimpleNamespace(value=answer, confidence=.95, reasoning="Из текста")),
        SimpleNamespace(data=extraction_agent._rtk2_retry_type(["hearing_date"])(
            hearing_date=None, hearing_date_confidence=.95, hearing_date_reasoning="Нет дат",
            hearing_date_candidates=[])),
    ])
    monkeypatch.setattr(extraction_agent.agent_rtk2_combined, "run", combined)
    monkeypatch.setattr(extraction_agent.agent_generic, "run", generic)
    monkeypatch.setattr(extraction_agent, "get_field_instruction", lambda *a, **kw: "old instruction")
    monkeypatch.setattr(extraction_agent, "_get_lf_client", lambda: None)
    text = "Финансовым управляющим утверждена Багиева В.А."
    result = await extraction_agent.run_agent_extraction(text, requested, "rtk2", profile)
    assert combined.await_count == 1 and generic.await_count == 2
    manager_prompt, hearing_prompt = [call.args[0] for call in generic.await_args_list]
    assert "верни фамилию и инициалы в самом поле" in manager_prompt and "old instruction" not in manager_prompt
    assert "old instruction" not in hearing_prompt and "hearing_date_candidates" in hearing_prompt
    assert result[key]["value"] == expected and result[key]["source"] == "llm"
    assert result["hearing_date"]["value"] is None and not result["hearing_date"].get("validation_issue")


@pytest.mark.asyncio
async def test_individual_hearing_fallback(monkeypatch):
    profile = load_profile("rtk2")
    requested = {name: profile["fields"][name] for name in ("procedure_type", "hearing_date")}
    combined = AsyncMock(side_effect=RuntimeError("combined failed"))
    generic = AsyncMock(side_effect=[
        SimpleNamespace(data=SimpleNamespace(value="реализация имущества", confidence=.95, reasoning="Из текста")),
        SimpleNamespace(data=extraction_agent._rtk2_retry_type(["hearing_date"])(
            hearing_date="null", hearing_date_confidence=.95, hearing_date_reasoning="Нет дат",
            hearing_date_candidates=[])),
    ])
    monkeypatch.setattr(extraction_agent.agent_rtk2_combined, "run", combined)
    monkeypatch.setattr(extraction_agent.agent_generic, "run", generic)
    monkeypatch.setattr(extraction_agent.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(extraction_agent, "get_field_instruction", lambda *a, **kw: kw["default"])
    monkeypatch.setattr(extraction_agent, "_get_lf_client", lambda: None)
    # Inspect before the hearing guard can overwrite the placeholder and conceal the defect.
    result = await extraction_agent._run_agent_extraction_impl(TEXT, requested, "rtk2", profile)
    # Both requested fields are optional, so the combined failure goes straight to individual extraction.
    combined.assert_awaited_once()
    assert generic.await_count == 2
    assert result["hearing_date"]["value"] is None and result["hearing_date"]["source"] == "rtk2_individual"
    assert result["procedure_type"]["value"] == "реализация имущества"


def test_hearing_retry_schema_normalizes_placeholder():
    retry = extraction_agent._rtk2_retry_type(["hearing_date"])
    result = retry.model_validate({
        "hearing_date": "null", "hearing_date_confidence": .95,
        "hearing_date_candidates": [],
        "hearing_date_reasoning": "Без проведения судебного заседания.",
    })
    assert result.hearing_date is None
    assert result.hearing_date_confidence == .95
    assert result.hearing_date_reasoning == "Без проведения судебного заседания."


def test_current_schema_requests_only_model_fields():
    schema = extraction_agent.Rtk2Result.model_json_schema()
    path = Path(extraction_agent.__file__).parents[1] / "config/pipelines/schemas/rtk2/Rtk2Result.json"
    assert json.loads(path.read_text(encoding="utf-8")) == schema
    assert "фамилия с инициалами" in schema["properties"]["financial_manager_full_name"]["description"]
    assert not any(key.startswith("case_number") for key in schema["properties"])
    profile = load_profile("rtk2")
    for name in ("decision_date", "debtor_full_name", "procedure_type", "financial_manager_full_name", "hearing_date"):
        instruction = profile["fields"][name]["prompt_instruction"]
        keys = {name, name + "_confidence", name + "_reasoning"}
        if name == "hearing_date":
            keys.add("hearing_date_candidates")
        assert keys <= set(schema["required"])
        assert keys == set(extraction_agent._rtk2_retry_type([name]).model_fields)
        assert "GenericFieldResult" not in instruction and all(key in instruction for key in keys)


@pytest.mark.asyncio
@pytest.mark.parametrize("review", [True, False, None])
async def test_worker_storage_webhook_and_get_share_rtk2_contract(monkeypatch, tmp_path, review):
    original = guard_contract(TEXT, fields())
    original["review_required"] = {"value": review, "confidence": .95,
                                   "reasoning": "Неоднозначно" if review is None else "Цитата из акта"}
    from ocr_platform.services import document_intel_service

    monkeypatch.setattr(document_intel_service, "simple_extract_fields", AsyncMock(return_value=copy.deepcopy(original)))
    returned, sent, stored = await worker_result(monkeypatch, tmp_path, TEXT)
    assert returned["human_review_required"] is (review is None)
    assert returned["validation_status"] == ("errors" if review is None else "ok")
    assert returned["fields"]["review_required"]["value"] is review
    assert set(original) <= set(returned["fields"])
    assert stored == {**original, "processing_started_at": sent["fields"]["processing_started_at"]["value"]}


async def worker_result(monkeypatch, tmp_path, text, profile_id="rtk2", *, auto_pdf=False, cached_pdf=False):
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from ocr_platform.storage import models, repository
    from ocr_platform.orchestration import run_processor as worker

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    models.Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(repository, "get_session", sessions)
    monkeypatch.setattr(repository, "init_db", lambda: None)
    monkeypatch.setattr(worker, "get_pipeline_tracer", MagicMock())
    monkeypatch.setattr(worker, "mlflow_run", lambda *a, **kw: nullcontext())
    for name in ["mlflow_set_tag", "mlflow_log_metric", "mlflow_log_param", "mlflow_log_text"]:
        monkeypatch.setattr(worker, name, MagicMock())
    webhook = AsyncMock()
    monkeypatch.setattr(worker, "_trigger_webhook_safely", webhook)
    path = tmp_path / "ruling.txt"
    path.write_text(text, encoding="utf-8")
    with sessions() as session:
        session.add(models.Document(id="doc-rtk2", source_type="external", document_type=None if auto_pdf else profile_id))
        session.add(models.DocumentFile(document_id="doc-rtk2", storage_path=str(path),
                                        file_type="pdf" if auto_pdf or cached_pdf else "text"))
        session.add(models.PipelineRun(id="run-rtk2", document_id="doc-rtk2", profile_id=profile_id, status="queued",
                                      webhook_url="https://callback.invalid"))
        if cached_pdf:
            session.add(models.TextVersion(document_id="doc-rtk2", pipeline_run_id="run-rtk2", text=text))
        session.commit()
    try:
        await worker._process_pipeline_run_impl("run-rtk2")
        await worker._process_pipeline_run_impl("run-rtk2")
        webhook.assert_awaited_once()
        sent = webhook.await_args.args[1]
        from ocr_platform.api.main import app
        with TestClient(app) as client:
            response = client.get("/documents/doc-rtk2/result")
        assert response.status_code == 200
        returned = response.json()
        for key in ["validation_status", "validation_issues", "human_review_required", "human_review_reason"]:
            assert sent[key] == returned[key]
        with sessions() as session:
            assert session.query(models.PipelineRun).one().status == "done"
            return returned, sent, session.query(models.StructuredVersion).one().data
    finally:
        engine.dispose()
