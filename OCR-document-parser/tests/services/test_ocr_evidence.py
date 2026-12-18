"""Model-proposed spelling must be grounded in the same source fragment."""
import re
from unittest.mock import MagicMock

import pytest
from test_bankruptcy_application_llm import HEADER, VALUES, answer

from ocr_platform.orchestration.router import load_profile
from ocr_platform.services import bankruptcy_application_llm as app
from ocr_platform.services import financial_manager_report as report
from ocr_platform.services import rtk3_regex_jev as rtk3
from ocr_platform.services.case_lookup import court_case_supported
from ocr_platform.services.court_selective_llm import _field_output
from ocr_platform.services.rtk2_contract import guard_contract
from ocr_platform.services.rtk3_evidence import AwardSource, amount_supported
from ocr_platform.services.rtk_identity import _records
from ocr_platform.services.split_terms import literal_pattern
from ocr_platform.services.validation_service import (
    profile_field_issues,
    review_requirement,
)


async def extract(monkeypatch, source, quote, values, evidence=None):
    def provider(**kw):
        response = answer(kw, header=quote, values=values)
        if evidence:
            for name, item in response.parsed.items():
                if name != "debtor_header" and item["value"]:
                    item["evidence"] = evidence
        return response

    mock = MagicMock(side_effect=provider)
    monkeypatch.setattr(app, "call_llm_json_with_fallback", mock)
    monkeypatch.setattr(app.jev, "verify_debtor", MagicMock(side_effect=AssertionError))
    fields = await app.extract_fields(source + "\nЗаявление", load_profile("bankruptcy_application"))
    issues = profile_field_issues(fields, "bankruptcy_application")
    return fields, mock.call_count, review_requirement(1, issues)[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(("printed", "expected"), [
    ("Петрова Ивана Ивановича", "Петров Иван Иванович"),
    ("Петровой Анне Ивановне", "Петрова Анна Ивановна"),
    ("Петрову Анну Ивановну", "Петрова Анна Ивановна"),
    ("Петровым Иваном Ивановичем", "Петров Иван Иванович"),
    ("Петрове Иване Ивановиче", "Петров Иван Иванович"),
    ("Петрова Анна Тестовевны", "Петрова Анна Тестовевна"),
    ("Петровой Александры Ильиничны", "Петрова Александра Ильинична"),
    ("Иванова Александра Игоревича", "Иванов Александр Игоревич"),
], ids=["gen", "dat", "acc", "ins", "prep", "rare", "female", "male"])
async def test_declension(monkeypatch, printed, expected):
    header = HEADER.replace("Тестов Иван Иванович", printed)
    if printed.startswith("Иванова"):
        header = header.removeprefix("Должник: ")
    values = dict(zip(("last_name", "first_name", "patronymic"), expected.split(), strict=True))
    values["gender"] = "Женский" if expected.endswith("а") else "Мужской"
    fields, calls, review = await extract(monkeypatch, header, header, values)
    assert calls == 1 and not review
    for key, value in values.items():
        assert fields[key]["value"] == value and fields[key]["confidence"] == .93
        assert fields[key]["evidence"] == header


@pytest.mark.asyncio
@pytest.mark.parametrize(("printed", "name", "proposal"), [
    ("Петрова Александра", "last_name", "Петров"),
    ("Тестов Иван Иванович", "patronymic", "Ивановна"),
    ("Тестов Иван Иванович", "patronymic", "Ивановиг"),
    ("Тестов Пётр Иванович", "first_name", "Иван"),
    ("Тестов Пётр Иванович", "first_name", "Петр"),
    ("Тестов И. Иванович", "first_name", "Иван"),
    ("Тестов Иван Иванович", "patronymic", "Петрович"),
], ids=["ambiguous", "gender", "typo", "substring", "yo", "initial", "foreign"])
async def test_reject_name(monkeypatch, printed, name, proposal):
    header = HEADER.replace("Тестов Иван Иванович", printed)
    values = {"last_name": printed.split()[0], "first_name": printed.split()[1],
              "patronymic": None if len(printed.split()) == 2 else "Иванович", name: proposal}
    fields, calls, review = await extract(monkeypatch, header, header, values)
    assert review and fields[name]["value"] is None
    assert calls == (1 if name == "patronymic" else 4)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["clean", "raw", "field", "header"])
async def test_application_spaces(monkeypatch, mode):
    raw = HEADER
    for word in ("Тестов", "Иван", "Иванович", "1990", "Тест.", "001234", "МВД", "2010",
                 "002", "123456", "область", "Промывочный", "02 "):
        raw = raw.replace(word, word[:1] + "\u202f" + word[1:])
    quote = raw if mode in {"raw", "header"} else HEADER
    evidence = raw if mode == "field" else HEADER if mode == "header" else None
    fields, calls, review = await extract(monkeypatch, raw, quote, {}, evidence)
    assert calls == 1 and not review
    assert {k: v["value"] for k, v in fields.items()} == VALUES


@pytest.mark.asyncio
async def test_combined_gaps(monkeypatch):
    quote = HEADER.replace("Иван Иванович", "Ивана Ивановича").replace("г. Тест.", "г. Екатерин-бург.")
    raw = quote.replace("Иван", "И ван").replace("Екатерин-бург", "Ека терин-\nбург")
    fields, calls, review = await extract(monkeypatch, raw, quote, {"birth_place": "Г. ЕКАТЕРИНБУРГ"})
    assert fields["patronymic"]["value"] == "Иванович"
    assert fields["birth_place"]["value"] == "Г. ЕКАТЕРИНБУРГ"
    assert calls == 1 and not review


def test_boundaries():
    for source in ("Ро\nстов", "Ро\tстов", "Ро-стов", "Ро.стов", "РоСтов", "Растов"):
        assert not re.search(literal_pattern("Ростов"), source)
    assert not re.search(literal_pattern("123456"), "123\t456")
    assert not re.search(literal_pattern("Два слова"), "Дваслова")
    assert not re.search(literal_pattern("а.б"), "аxб")
    with pytest.raises(app.HeaderRejected):
        app._validated_header("Должник: Петров Кредитор: Урал", "Должник: Пет ров Кредитор: Урал")


def test_court_span():
    quote = "место рождения: Екатеринбург"
    source = "Суд. место рождения: Екате рин бург. Адрес."
    raw = {"value": "Екатеринбург", "confidence": .9, "evidence": quote, "reasoning": "Город", "ambiguous": False}
    field = _field_output("debtor_birth_place", raw, source)
    assert field["value"] == "Екатеринбург"
    assert field["evidence"] == source[field["evidence_start"]:field["evidence_end"]] == source[5:-8]
    with pytest.raises(ValueError, match="цитатой"):
        _field_output("debtor_birth_place", raw, source.replace("рин", "рён"))


def test_report_header():
    for key, value, printed in [
        ("debtor_full_name", "Иванов Иван", "Ива нов Иван"), ("debtor_inn", "123456789012", "12345 6789012"),
        ("case_number", "А12-345/2026", "А12-3 45/2026"), ("report_date", "2026-03-21", "21.03.20 26"),
    ]:
        page = report._normalize(printed)
        assert report._matches_header(key, value, printed.replace(" ", "", 1), page)
        assert report._matches_header(key, value, printed, page)
        assert not report._matches_header(key, value, printed, "нет данных")


def test_report_cell():
    from test_financial_manager_report import model_report

    from ocr_platform.services.financial_manager_report_schema import PropertyRow

    row = PropertyRow.model_validate(model_report()["property_inventory"]["rows"][1])
    source = {"row": "2", "quote": "300000,00"}
    page = report.PageAmounts("№\tИмущество\tОценка управляющего\tОценка оценщика\n"
                              "2\tАвто мобиль\t3000 00,00\t290 000,00")
    assert page.confirms(row, "manager_valuation", source, "300000.00")
    assert not page.confirms(row, "appraiser_valuation", source, "300000.00")
    assert not page.confirms(row, "manager_valuation", {**source, "row": "3"}, "300000.00")


def test_order():
    from test_procedure_completion import END, MANAGER, RELEASE, START, build, evidence
    from test_procedure_completion import HEADER as TITLE

    release = RELEASE.replace("дальнейшего", "даль нейшего")
    order = f"{START}\n{release}\n{MANAGER}\n{END}".replace("Тестова", "Тес това")
    data = build(evidence(), f"{TITLE}\nОПРЕДЕЛИЛ:\n{order}")
    assert data["resolutive_part_text"]["value"] == order
    assert data["debt_release_text"]["value"] == release


def test_rtk_owner():
    text = "Кредитор: ООО «Ро машка» ИНН 1234567890\nДолжник: ООО «Ромашка» ИНН 5555555555"
    records = _records(text, "ооо ромашка")
    assert len(records) == 1 and "1234567890" in records[0] and "5555555555" not in records[0]
    assert not _records(text, "ооо ромашки")


def test_rtk2():
    from test_rtk2_contract import FILING, TEXT, fields

    raw = TEXT.replace("Стандарт", "Стан дарт").replace("2026 Акц", "20 26 Акц")
    for quote in (FILING, FILING.replace("Стандарт", "Стан дарт").replace("2026", "20 26")):
        data = fields()
        for key in ("creditor_name", "creditor_application_date"):
            data[key]["evidence_quote"] = quote
        result = guard_contract(raw, data)
        assert result["creditor_name"]["value"] == fields()["creditor_name"]["value"]
        assert result["creditor_application_date"]["value"] == "28.08.2026"
    assert guard_contract(raw.replace("Стан", "Сто"), fields())["creditor_name"]["value"] is None


def test_rtk3():
    name = "ООО «Ромашка»"
    quote = f"Кредитор {name} ИНН 1234567890"
    raw = quote.replace("Ромашка", "Ромаш ка").replace("12345", "123 45")
    for citation in (quote, raw):
        for key, value in [("creditor", name), ("creditor_inn", "1234567890")]:
            fact = rtk3.Fact(value=value, quote=citation)
            assert rtk3._model_fact(key, fact, raw, name) == value
            assert rtk3._model_fact(key, fact, raw.replace("Ромаш", "Ромош"), name) is None
    decision = f"Включить требование {name} на сумму 12345 руб."
    act = AwardSource("ОПРЕДЕЛИЛ: " + decision.replace("Ромашка", "Рома шка").replace("12345", "12 345"))
    assert act.order(decision)[0] >= 0
    assert amount_supported("12345", "12345 руб.", decision, act=act)
    assert not amount_supported("2345", "2345 руб.", decision, act=act)


@pytest.mark.parametrize("profile", ["rtk", "rtk2", "rtk3", "court_decision_ru"])
def test_case(profile):
    value = "А12-12345/2026"
    raw = "Дело № А12-12 345/20 26"
    for quote in (raw, "Дело № " + value):
        assert court_case_supported(value, quote, raw, profile)
        assert not court_case_supported(value, quote, raw + " А12-999/2026", profile)
        assert not court_case_supported(value, quote, "По решению суда " + raw, profile)
