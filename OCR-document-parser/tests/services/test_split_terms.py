"""Synthetic cross-profile checks for spaces inside labels, never inside identities."""
import pytest
from ocr_platform.services import bankruptcy_application_llm as application
from ocr_platform.services import financial_manager_report as report
from ocr_platform.services import rtk3_regex_jev as rtk3
from ocr_platform.services.court_regex_candidates import extract_court_candidates
from ocr_platform.services.court_selective_llm import _source_matches
from ocr_platform.services.passport_vision_service import _normalize_passport_value
from ocr_platform.services.rtk2_contract import guard_contract
from ocr_platform.services.split_terms import repair_terms


def test_preserve_boundaries():
    text = "Заяв\nитель Кре\tдитор Должник и представитель ИНН 001 234 500 000 АО «Два слова»"
    assert repair_terms(text) == text
    assert repair_terms("Кре\u202fди тор: И Н Н") == "Кредитор: ИНН"


@pytest.mark.asyncio
async def test_original_application_header(monkeypatch):
    from test_bankruptcy_application_llm import HEADER, answer, load_profile

    raw = HEADER.replace("Должник", "Долж ник")
    monkeypatch.setattr(application, "_document_images", lambda _: [])
    monkeypatch.setattr(application, "call_llm_json_with_fallback", lambda **kw: answer(kw, header=raw))
    result = await application.extract_fields("", load_profile("bankruptcy_application"), storage_path="test.pdf")
    assert result["_raw_text"] == result["passport_number"]["header_quote"] == raw
    assert result["passport_number"]["value"] == "001234"


@pytest.mark.asyncio
async def test_original_rtk3_citation(monkeypatch):
    from unittest.mock import AsyncMock

    from test_rtk3_regex_jev import load_profile

    text = "Де ло № А42-123-2/2026\nОПРЕДЕЛИЛ:\nВключить треб ование в реестр."
    monkeypatch.setattr(rtk3, "call_llm_json_with_fallback", lambda **kw: None)
    monkeypatch.setattr(rtk3, "_enrich_creditor_inn", AsyncMock(return_value=None))
    result = await rtk3.extract_fields(text, load_profile("rtk3"))
    assert result["document_case_number"]["value"] == "А42-123-2/2026"
    assert result["document_case_number"]["reasoning"] in text


def test_application_header():
    source = "Заяв итель (Долж ник): Примеров. Пас порт: 01 02"
    assert application._validated_header("Заявитель (Должник): Примеров. Паспорт: 01 02", source)
    with pytest.raises(ValueError, match="других лиц"):
        application._validated_header(source + " Кре дитор: Банк", source + " Кре дитор: Банк")
    with pytest.raises(ValueError, match="дословную"):
        application._validated_header(source.replace("01", "02"), source)


def test_rtk2_duty_and_date():
    from test_rtk2_contract import TEXT, fields

    text = TEXT.replace("заявлением", "заяв лением").replace("сентября", "сен тября")
    text = text.replace("Должнику", "Долж нику").replace("представить", "пред ставить").replace("отзыв", "от зыв")
    data = fields()
    data["review_required"]["value"] = False
    result = guard_contract(text, data)
    assert result["creditor_name"]["value"]
    assert result["decision_date"]["value"] == "04.09.2026"
    assert result["creditor_application_date"]["value"] == "28.08.2026"
    assert result["review_required"]["value"] is True
    assert result["hearing_date"]["value"] is None


def test_rtk2_receipt_is_not_filing():
    from test_rtk2_contract import FILING, fields

    text = FILING + " Поступ ило в канцелярию."
    data = fields()
    data["creditor_application_date"]["evidence_quote"] = text
    assert guard_contract(text, data)["creditor_application_date"]["value"] is None


def test_rtk3_owner():
    quote = "Петровой Анны Ивановны (адрес регистрации: г. Омск, И НН: 123456789012)"
    fact = rtk3.Fact(value="123456789012", quote=quote)
    text = "в реестр треб ований кре диторов\n" + quote
    assert rtk3._model_fact("debtor_inn", fact, text, None) == fact.value
    assert rtk3._model_fact("debtor_inn", fact, "Сведения поручителя " + quote, None) is None


def test_court_source_offsets():
    text = "Заяв ление\nДолж ник: Иванов Иван Иванович (И  НН 012345678901).\nРЕШИЛ:\nДолж нику представить от зыв."
    fields = extract_court_candidates(text, ["debtor_inn", "resolutive_part"]).fields
    assert fields["debtor_inn"].value == "012345678901"
    assert "Долж нику" in fields["resolutive_part"].value
    for field in fields.values():
        assert field.quote == text[field.start:field.end]
    assert _source_matches("Должнику представить отзыв.", text)[0][0] == "Долж нику представить от зыв."


def test_report_checks():
    page = report._normalize("Процедура реали зации иму щества. И НН 012345678901")
    assert report._matches_header("procedure_type", "РИ", "реализации имущества", page)
    assert report._matches_header("debtor_inn", "012345678901", "ИНН 012345678901", page)
    assert not report._matches_header("debtor_inn", "112345678901", "ИНН 112345678901", page)
    assert report._money_column("Оценка управ ляющего") == "manager_valuation"


def test_completion_preserves_original():
    from test_procedure_completion import (
        END,
        HEADER,
        MANAGER,
        RELEASE,
        START,
        build,
        evidence,
    )

    order = f"{START}\n{RELEASE}\n{MANAGER}\n{END}".replace("Завершить", "Завер шить").replace("должника", "долж ника")
    data = build(evidence(), f"{HEADER}\nОПРЕДЕЛИЛ:\n{order}")
    assert data["resolutive_part_text"]["value"] == order
    assert data["debt_release_text"]["value"] == RELEASE.replace("должника", "долж ника")
    assert data["debtor_inn"]["value"] == "012345678901"


def test_passport_values():
    assert _normalize_passport_value("birth_date", "01. 02. 19 90") == "01.02.1990"
    assert _normalize_passport_value("issue_date", "31. 02. 2001") is None
    assert _normalize_passport_value("gender", "Ж Е Н.") == "Женский"
    assert _normalize_passport_value("first_name", "Анна Мария") == "Анна Мария"
    assert _normalize_passport_value("street", "Ули ца 8 Марта") == "Улица 8 Марта"
    assert _normalize_passport_value("street", "Улица Мира, квар тира 1") is None
    assert _normalize_passport_value("registration_address", "Го род Омск, Ули ца Мира") == "Город Омск, Улица Мира"
