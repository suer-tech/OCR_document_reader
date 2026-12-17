"""Only synthetic evidence, with Decisions stubbed at the gateway."""
from types import SimpleNamespace

import pytest
from ocr_platform.services import ambiguity_jev as jev
from ocr_platform.services import rtk3_ambiguity, rtk3_regex_jev
from ocr_platform.services.rtk3_evidence import (
    ClaimEvidence,
    Component,
    Fact,
    PriorityFact,
)

CONFIG = {"provider": "router_ai", "model": "typesafe/jev-1.14", "threshold": .6, "timeout_seconds": 40}


SINGLE_FIELDS = {
    ("procedure_completion", "excluded_creditors[].amount"),
    ("financial_manager_report", "procedure_type"),
    ("financial_manager_report", "property_inventory.manager_valuation"),
    ("financial_manager_report", "property_inventory.appraiser_valuation"),
    ("financial_manager_report", "property_sales.contract_price"),
    ("financial_manager_report", "property_sales.paid_amount"),
    ("financial_manager_report", "creditor_register.included_amount"),
    ("financial_manager_report", "creditor_register.paid_amount"),
    ("financial_manager_report", "current_payments.obligation_amount"),
    ("financial_manager_report", "current_payments.paid_amount"),
    ("financial_manager_report", "current_payments.unpaid_balance"),
}


@pytest.fixture
def decisions(monkeypatch):
    seen = []
    def answer(**kw):
        fields = kw["decisions_state"]["fields"]
        questions = kw["decisions_questions"]
        assert set(fields) <= questions.keys() <= set(fields) | {k + "_unique" for k in fields}
        assert kw["request_type"] == "decisions" and kw["models"] == [CONFIG["model"]]
        seen.extend(fields)
        return SimpleNamespace(parsed={"answers": {
            k: {"type": "noul", "noul": .6} for k in questions
        }})
    monkeypatch.setattr(jev, "call_llm_json_with_fallback", answer)
    return seen


@pytest.mark.asyncio
@pytest.mark.parametrize("profile,field", sorted(jev.QUESTIONS))
async def test_required_questions(monkeypatch, profile, field):
    value = {"procedure_type": "РИ", "creditor_application_date": "01.03.2026",
             "early_report_required": False, "document_is_completion_act": True,
             "review_required": False}.get(field, "10")
    item = jev.Candidate(field, value, "Синтетическая запись 10 и 20", "Лот")
    single = (profile, field) in SINGLE_FIELDS
    answers = {}

    def answer(**kw):
        questions = kw["decisions_questions"]
        assert set(questions) == ({"a"} if single else {"a", "a_unique"})
        assert kw["response_schema"] == questions
        assert all("?" in q["instructions"] and "{" not in q["instructions"] for q in questions.values())
        if not single:
            assert questions["a"] != questions["a_unique"]
        return SimpleNamespace(parsed={"answers": answers})

    monkeypatch.setattr(jev, "call_llm_json_with_fallback", answer)
    opts = {"document": "Синтетический документ"} if (profile, field) in jev.DOCUMENT_FIELDS else {}
    assert await jev.verify(profile, CONFIG, {"a": item}, **opts) == {}
    answers["a"] = {"type": "noul", "noul": .6}
    assert await jev.verify(profile, CONFIG, {"a": item}, **opts) == ({"a": .6} if single else {})
    for a, b in [(.99, .59), (.59, .99), (.6, .9), (.9, True), (True, .95)]:
        answers.update(a={"type": "noul", "noul": a}, a_unique={"type": "noul", "noul": b})
        score = a if single else min(a, b)
        valid = not isinstance(a, bool) and (single or not isinstance(b, bool))
        expected = {"a": score} if valid and score >= .6 else {}
        assert await jev.verify(profile, CONFIG, {"a": item}, **opts) == expected


@pytest.mark.asyncio
async def test_mixed_report_questions(monkeypatch):
    candidates = {
        "fact_0": jev.Candidate("procedure_type", "РД", "Отчёт о реструктуризации долгов. План реализации имущества."),
        "fact_1": jev.Candidate("debtor_inn", "000000000011", "Должник 000000000011, управляющий 000000000022"),
    }
    answers = {k: {"type": "noul", "noul": .91} for k in candidates}

    def answer(**kw):
        questions = kw["decisions_questions"]
        assert set(questions) == {"fact_0", "fact_1", "fact_1_unique"}
        assert "реструктуризации долгов" in questions["fact_0"]["instructions"]
        assert "fields.fact_1" in questions["fact_1_unique"]["instructions"]
        return SimpleNamespace(parsed={"answers": answers})

    monkeypatch.setattr(jev, "call_llm_json_with_fallback", answer)
    assert await jev.verify("financial_manager_report", CONFIG, candidates) == {"fact_0": .91}
    answers["fact_1_unique"] = {"type": "noul", "noul": .7}
    assert await jev.verify("financial_manager_report", CONFIG, candidates) == {"fact_0": .91, "fact_1": .7}


@pytest.mark.asyncio
async def test_rtk3_facts(decisions):
    fields = {"creditor": {"value": "ООО «Маяк»"}}
    quote = "Должник ИНН 012345678901, ИНН 0123456789 принадлежит кредитору ООО «Маяк»"
    for name, value, fragment in [
        ("debtor_inn", "012345678901", quote), ("creditor_inn", "0123456789", quote),
        ("grounds", "Кредитный договор", "Кредитный договор и налоговая задолженность"),
    ]:
        fact = Fact(value=value, quote=fragment)
        await rtk3_regex_jev._resolve_fact(name, fact, fields, fragment, CONFIG)
        assert fields[name]["value"] == value
    assert decisions == ["debtor_inn", "creditor_inn", "grounds"]


@pytest.mark.asyncio
async def test_rtk3_claim(decisions):
    parts = ["100 руб. основной долг", "20 руб. комиссия", "30 руб. госпошлина"]
    amounts = ", ".join(parts)
    first = "Договор № 71 в третью очередь с залогом на 150 руб., " + amounts
    second = "договор № 72 во вторую очередь без залога на 200 руб."
    text = first + "; " + second
    components = [Component(kind=k, amount=v, quote=amounts) for k, v in zip(
        ["principal", "sanction", "duty"], ["100 руб.", "20 руб.", "30 руб."])]
    claim = ClaimEvidence(priority_queue=PriorityFact(value="3 очередь", quote=text), decision_quote=text,
                          breakdown_quote="", components=components, components_complete=True,
                          included_total=Fact(value="150 руб.", quote=first), total_scope="with_duty",
                          pledge_resolution="yes", pledge_quote=text, is_salary_or_severance=False,
                          salary_quote="", uncertainty="")
    result = await rtk3_ambiguity.resolve_claim(claim, text, CONFIG)
    assert result.breakdown_quote == result.pledge_quote == first
    assert result.priority_queue.quote in first
    assert [c.quote for c in result.components] == parts
    assert set(decisions) == {"contract_number", "priority_queue", "pledge_resolution",
                              "principal_debt", "financial_sanctions", "pau_only_amount"}
    assert await rtk3_ambiguity.resolve_claim(claim, "Другой текст", CONFIG) == claim



@pytest.mark.asyncio
async def test_exclusion(decisions):
    from ocr_platform.services import procedure_completion as completion
    quote = "Не освобождать перед ООО «Маяк» на 100 руб., погашено 20 руб."
    item = completion.ExcludedCreditor(creditor_name="ООО «Маяк»", creditor_inn=None, amount="100",
                                       restriction_text=quote, basis_text=quote, basis_act_date=None)
    data = {"excluded_creditors": {"value": [item.model_dump()]}}
    result = {}
    completion._excluded_creditors([item], quote, result)
    assert result["value"][0]["amount"] is None
    await completion._verify_amounts(data, {"excluded_creditors": result}, CONFIG)
    assert result["value"][0]["amount"] == "100.00"
    assert decisions == ["row_0"]
    result["value"][0]["amount"] = None
    data["excluded_creditors"]["value"][0]["amount"] = "999"
    await completion._verify_amounts(data, {"excluded_creditors": result}, CONFIG)
    assert result["value"][0]["amount"] is None and decisions == ["row_0"]


@pytest.mark.asyncio
async def test_report(decisions):
    from ocr_platform.services import financial_manager_report as fm
    from ocr_platform.services.financial_manager_report_schema import (
        CurrentPaymentRow,
        PropertyRow,
        RegisterRow,
        SaleRow,
    )
    def source(quote, table=None, column=None):
        return fm.Source(page=1, table=table, row=table, column=column, quote=quote)
    heading = "Отчет о реализации имущества после реструктуризации долгов"
    inns = "ИНН должника 012345678901, ИНН управляющего 123456789012"
    nodes = [("procedure_type", fm.Fact(value="РИ", source=source(heading), reason=None)),
             ("debtor_inn", fm.Fact(value="012345678901", source=source(inns), reason=None))]
    text = heading + "\n" + inns
    for table, cls, columns in [
        ("property_inventory", PropertyRow, ["Оценка управляющего", "Оценка оценщика"]),
        ("property_sales", SaleRow, ["Цена по договору", "Оплачено"]),
        ("creditor_register", RegisterRow, ["Сумма требований кредиторов согласно реестру", "Погашено"]),
        ("current_payments", CurrentPaymentRow, ["Размер обязательства", "Погашено", "Остаток"]),
    ]:
        values = [f"{10 * (i + 1)}.00" for i in range(len(columns))]
        if table == "current_payments":
            values = ["30.00", "0.00", "30.00"]
        line = table + " | " + " | ".join(values)
        text += "\nОбъект | " + " | ".join(columns) + "\n" + line
        cells = {fm._money_column(col): fm.Fact[fm.Money](value=v, source=source(line, table, col), reason=None)
                 for col, v in zip(columns, values)}
        row = cls.model_construct(**cells)
        nodes.append((table, fm.Section.model_construct(rows=[row], source=None, status="listed")))
    pages = {1: fm.PageAmounts(text)}
    cache = {}
    await fm._verify_report(nodes, {1: text}, pages, CONFIG, cache)
    await fm._verify_report(nodes, {1: text}, pages, CONFIG, cache)
    assert len(decisions) == len(cache) == 11
    for name, field in nodes[:2]:
        assert fm._header_fact(name, field, 1, {1: text})[0] == field.value
    for name, section in nodes[2:]:
        result, uncertain = fm._row(section.rows[0], 1, None, pages)
        assert not uncertain
        for key, fact in section.rows[0]:
            assert result[key] == fact.value


@pytest.mark.asyncio
async def test_registry_still_required(decisions, monkeypatch):
    from ocr_platform.services import rtk_identity as rid
    name = "Примерова Инна Петровна"
    number = "500100732259"
    text = f"Заявитель: {name}, ИНН 123456789012, исправленный ИНН {number}"
    results = []
    monkeypatch.setattr(rid, "_registry", lambda *args: results)
    for expected in [None, number]:
        fields = {"creditor": {"value": name}, "creditor_inn": {"value": number}}
        await rid.verify_creditor(text, fields, verification=CONFIG)
        assert fields["creditor_inn"]["value"] == expected
        results.append({"value": "ИП " + name, "data": {"type": "INDIVIDUAL", "inn": number,
                                                       "ogrn": "123456789012345"}})
    assert decisions == ["creditor_inn", "creditor_inn"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["only", "both", "partial", "none"])
async def test_two_case_numbers(mode, monkeypatch):
    from ocr_platform.services.rtk2_contract import case_field
    from ocr_platform.services.rtk2_jev import verify_fields
    text = "Дело № А71-123/2026. Ссылка на дело № А71-345/2026. Судья"
    fields = {"case_number": case_field(text)}
    assert fields["case_number"]["value"] is None
    def answer(**kw):
        assert len(kw["decisions_questions"]) == 4
        return SimpleNamespace(parsed={"answers": {
            k: {"type": "noul", "noul": .9 if mode == "both" or mode != "none" and "case_0" in k else .1}
            for k in kw["decisions_questions"] if mode != "partial" or k != "case_1_unique"
        }})
    monkeypatch.setattr(jev, "call_llm_json_with_fallback", answer)
    await verify_fields(fields, {}, CONFIG, text)
    assert fields["case_number"]["value"] == ("А71-123/2026" if mode == "only" else None)


@pytest.mark.asyncio
async def test_court_dates(decisions):
    from ocr_platform.services import court_regex_jev as court
    from ocr_platform.services import court_selective_llm as selective
    header = "РЕШЕНИЕ\nРезолютивная часть объявлена 01.10.2026\nРезолютивная часть оглашена 02.10.2026"
    orders = ("РЕШИЛ: Финансовому управляющему до 22.03.2027 представить отчет; "
              "финансовому управляющему до 23.03.2027 представить отчет.")
    raw = {"value": "01.10.2026", "evidence": header, "confidence": .8, "ambiguous": False, "reasoning": "Объявление"}
    checked = await selective._checked_output("resolutive_part_date", raw, header, CONFIG, {})
    assert checked["value"] == raw["value"]
    deadline = "early_report_deadline"
    flag = "early_report_required"
    raw.update(value="22.03.2027", deadline_basis="explicit_date", evidence=orders)
    fields = {deadline: await selective._checked_output(deadline, raw, orders, CONFIG, {}), flag: {"value": True}}
    await court._verify_report_flag(fields, orders, CONFIG)
    court._validate_relationships(fields, orders)
    assert fields[deadline]["value"] == raw["value"] and fields[flag]["value"] is True
    assert decisions == ["resolutive_part_date", deadline, flag]
    with pytest.raises(ValueError):
        await selective._checked_output(deadline, dict(raw, evidence="представить отчет"), orders, CONFIG, {})
    fields[deadline] = {"value": None}
    court._validate_relationships(fields, orders)
    assert fields[deadline]["validation_issue"] and fields[flag]["value"] is True
    with pytest.raises(ValueError):
        await selective._checked_output(deadline, dict(raw, value="24.03.2027"), orders, CONFIG, {})
    assert len(decisions) == 3


@pytest.mark.asyncio
async def test_money_retry(decisions, monkeypatch):
    from ocr_platform.services import financial_manager_report as fm
    from ocr_platform.services.financial_manager_report_schema import PropertyRow

    row_text = "Лот | 10.00 | 20.00"
    text = "Объект | Оценка управляющего | Оценка оценщика\n" + row_text
    source = fm.Source(page=1, table="Опись", row="Лот", column="Оценка управляющего", quote=row_text)
    row = PropertyRow.model_construct(
        name=fm.Fact(value="Лот", source=source, reason=None),
        manager_valuation=fm.Fact[fm.Money](value=None, source=source, reason="ambiguous"),
    )
    section = fm.Section.model_construct(rows=[row], source=source, status="listed")
    report = fm.FinancialManagerReport.model_construct(property_inventory=section)

    async def retry(*args, **kwargs):
        return {"cells": [{"target_id": 1, "fact": {"value": "10.00", "source": source.model_dump(),
                                                   "reason": None}}]}

    monkeypatch.setattr(fm, "_ask", retry)
    await fm._retry_money(report, [fm.ReportPage(1, text, None)], {}, {1: fm.PageAmounts(text)}, verification=CONFIG)
    assert row.manager_valuation.value == "10.00"
    assert row.manager_valuation.source.quote == "10.00"
    assert decisions == ["fact_0"]


@pytest.mark.asyncio
async def test_refused_component(monkeypatch):
    quote = "100 руб. основной долг, 20 руб. неустойка"
    item = Component(kind="principal", amount="100 руб.", quote=quote)
    monkeypatch.setattr(jev, "call_llm_json_with_fallback", lambda **kwargs: None)
    rejected = await rtk3_ambiguity._component(item, "", quote, CONFIG)
    assert not rejected.quote
    assert await rtk3_ambiguity._component(item, "", "Другой текст", CONFIG) == item


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["wrong_column", "duplicate_column", "wrong_row"])
async def test_cell_guard_before_jev(decisions, reason):
    from ocr_platform.services import financial_manager_report as fm
    from ocr_platform.services.financial_manager_report_schema import PropertyRow

    first = "Оценка управляющего"
    second = first if reason == "duplicate_column" else "Оценка оценщика"
    line = "Лот | 10.00 | 20.00"
    text = f"Объект | {first} | {second}\n{line}"
    source = fm.Source(page=1, table="Опись", row="Другой лот" if reason == "wrong_row" else "Лот",
                       column=first, quote=line)
    value = "20.00" if reason == "wrong_column" else "10.00"
    fact = fm.Fact[fm.Money](value=value, source=source, reason=None)
    row = PropertyRow.model_construct(manager_valuation=fact)
    section = fm.Section.model_construct(rows=[row], source=source, status="listed")
    printed = {1: fm.PageAmounts(text)}
    await fm._verify_report([("property_inventory", section)], {1: text}, printed, CONFIG, {})
    assert not decisions
    result, uncertain = fm._row(row, 1, None, printed)
    assert uncertain and result["manager_valuation"] is None
    assert fact.source.quote == line


@pytest.mark.asyncio
async def test_single_question_timeout(monkeypatch):
    def timeout(**kw):
        assert set(kw["decisions_questions"]) == {"row_0"}
        raise TimeoutError

    monkeypatch.setattr(jev, "call_llm_json_with_fallback", timeout)
    item = jev.Candidate("excluded_creditors[].amount", "10.00", "Обязательство 10 руб., оплачено 5 руб.", "Лот")
    assert await jev.verify("procedure_completion", CONFIG, {"row_0": item}) == {}


@pytest.mark.asyncio
async def test_long_list(decisions):
    candidates = {f"row_{i}": jev.Candidate("excluded_creditors[].amount", str(i), "Расчёт", "Организация")
                  for i in range(120)}
    accepted = await jev.verify("procedure_completion", CONFIG, candidates)
    assert len(decisions) == len(accepted) == 48
    assert "row_48" not in accepted


def test_shared_table_heading():
    from ocr_platform.services.financial_manager_report import PageAmounts

    heading = "Объект " + "X" * jev.MAX_QUOTE + " | Оценка управляющего | Оценка оценщика"
    table = PageAmounts(heading + "\nЛот | 10.00 | 20.00\nСтол | 30.00 | 40.00")
    first, second = table.rows
    assert first.heading is second.heading and first.fragment == second.fragment == ""
    assert first.amounts["manager_valuation"] == ["10.00"]
    assert second.amounts["appraiser_valuation"] == ["40.00"]
