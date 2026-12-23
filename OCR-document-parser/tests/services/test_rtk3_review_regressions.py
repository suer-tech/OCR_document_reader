"""Проверки активного маршрута РТК-3 на синтетических судебных актах."""

from types import SimpleNamespace

import pytest

from ocr_platform.orchestration.router import load_profile
from ocr_platform.services import rtk3_regex_jev as service
from ocr_platform.services.validation_service import profile_field_issues, review_requirement

pytestmark = pytest.mark.asyncio

ORDER = "Включить в третью очередь требование кредитора в размере 100 руб."
DEBTOR_INN = "123456789012"


def claim(order=ORDER, amount="100 руб.", queue="3 очередь", queue_quote="третью очередь"):
    return {
        "decision_quote": order,
        "priority_queue": {"value": queue, "quote": queue_quote},
        "breakdown_quote": "",
        "components_complete": True,
        "components": [],
        "included_total": {"value": amount, "quote": order},
        "total_scope": "without_duty",
        "is_salary_or_severance": False,
        "salary_quote": order,
        "pledge_resolution": "no",
        "pledge_quote": order,
        "uncertainty": "",
    }


@pytest.fixture
def extract(monkeypatch):
    async def run(order, rows, *, party="ООО «Пример»", registry="1111111111", printed="", principal=None,
                  money_reply=None, model_inn=None, party_quote=None):
        debtor = f"Должник Тестов Иван Петрович (ИНН {DEBTOR_INN})"
        company = party_quote or f"кредитора {party}"
        text = (
            f"Дело № А40-100/2026\n12.10.2026\n{debtor}. {printed}\nЗаявление {company}.\n"
            f"ОПРЕДЕЛИЛ:\n{order} Определение может быть обжаловано."
        )
        calls, queries = [], []

        def gateway(**kwargs):
            kind = kwargs["request_type"]
            calls.append(kind)
            if kind == "rtk3_components":
                return SimpleNamespace(parsed={
                    "claims": rows, "claims_complete": True, "uncertainty": "",
                    "debtor_inn": {"value": DEBTOR_INN, "quote": debtor},
                    "creditor": {"value": party, "quote": company},
                    "inclusion_date": {"value": "12.10.2026", "quote": "12.10.2026"},
                })
            if kind == "rtk3_principal_retry" and principal is not None:
                assert kwargs["mlflow_params"]["requested_fields"] == "claim_1_principal_debt"
                return SimpleNamespace(parsed={"claim_1_principal_debt": principal})
            if kind == "rtk3_money_clarification" and money_reply:
                assert kwargs["mlflow_params"]["requested_fields"] == ",".join(money_reply)
                return SimpleNamespace(parsed=money_reply)
            if kind == "rtk3_creditor_inn" and model_inn:
                return SimpleNamespace(parsed={"creditor_inn": {"value": model_inn, "quote": printed}})
            return None

        def registry_reply(subject):
            queries.append(subject)
            if not registry:
                return []
            if registry == "invalid":
                return [{"value": subject, "data": None}]
            ip = len(registry) == 12
            return [{"value": subject, "data": {
                "inn": registry, "ogrn": "1" * (15 if ip else 13), "type": "INDIVIDUAL" if ip else "LEGAL",
                "branch_type": "MAIN", "state": {"status": "ACTIVE", "registration_date": 1577836800000},
            }}]

        monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
        monkeypatch.setattr(service, "dadata_party_suggestions", registry_reply)
        fields = await service.extract_fields(text, load_profile("rtk3"))
        assert calls[:2] == ["decisions", "rtk3_components"]
        return fields, calls, queries

    return run


def needs_review(fields):
    return review_requirement(1.0, profile_field_issues(fields, "rtk3"))[0]


async def test_confirmed_sole_principal_award(extract):
    order = "Включить в третью очередь требование в сумме 25 647,37 руб. основного долга."
    evidence = claim(order, "25 647,37 руб.")
    evidence["complete_categories"] = ["principal_debt", "financial_sanctions", "pau_only_amount"]
    fields, calls, _ = await extract(order, [evidence])
    row, = fields["claims"]["value"]
    assert row["principal_debt"] == row["claimed_amount"] == fields["total_claimed_amount"]["value"] == "25647.37"
    assert row["financial_sanctions"] == row["pau_only_amount"] == "0.00"
    assert "rtk3_principal_retry" not in calls


async def test_breakdown_repeats_the_entire_principal(extract):
    heading = "Включить в третью очередь требование в размере 10 333,00 руб."
    order = heading + ", из которых 10 333,00 руб. – основной долг."
    evidence = claim(order, "10 333,00 руб.")
    evidence.update(total_scope="with_duty", included_total={"value": "10 333,00 руб.", "quote": heading})
    fields, calls, _ = await extract(order, [evidence])
    row, = fields["claims"]["value"]
    assert row["principal_debt"] == row["claimed_amount"] == fields["total_claimed_amount"]["value"] == "10333.00"
    assert row["financial_sanctions"] == row["pau_only_amount"] == "0.00"
    assert "rtk3_principal_retry" not in calls


async def test_itemized_contract_expenses_preserve_the_award(extract):
    order = ("Включить в третью очередь требование по договору в размере 45 279,6 руб., "
             "из которых 18 850 руб. основной долг, 24 429,60 руб. проценты, 2 000 руб. госпошлины.")
    evidence = claim(order, "45 279,6 руб.")
    evidence.update(total_scope="with_duty", components=[
        {"kind": "principal", "amount": "18 850 руб.", "quote": "18 850 руб. основной долг"},
        {"kind": "interest", "amount": "24 429,60 руб.", "quote": "24 429,60 руб. проценты"},
        {"kind": "contract_cost", "amount": "2 000 руб.", "quote": "2 000 руб. госпошлины"},
    ])
    fields, calls, _ = await extract(order, [evidence])
    row, = fields["claims"]["value"]
    assert row["principal_debt"] == row["claimed_amount"] == row["total_amount"] == "45279.60"
    assert row["financial_sanctions"] == row["pau_only_amount"] == "0.00"
    assert fields["total_claimed_amount"]["value"] == "45279.60"
    assert "rtk3_principal_retry" not in calls and "rtk3_money_clarification" not in calls


@pytest.mark.parametrize("second", [ORDER, ORDER.rstrip(".")], ids=["identical", "punctuation"])
async def test_duplicate_remainder_is_not_counted_twice(extract, second):
    fields, _, _ = await extract(ORDER, [claim(), claim(second)])
    assert fields["total_claimed_amount"]["value"] is None
    assert [row["claimed_amount"] for row in fields["claims"]["value"]] == ["100.00"]
    assert "повтор" in fields["claims"]["validation_issue"].lower()
    assert needs_review(fields)


@pytest.mark.parametrize("order", ["1. " + ORDER, ORDER + " основного долга."], ids=["numbered", "extended"])
async def test_two_excerpts_of_the_same_order_are_not_two_claims(extract, order):
    fields, _, _ = await extract(order, [claim(order), claim()])
    assert [row["claimed_amount"] for row in fields["claims"]["value"]] == ["100.00"]
    assert fields["total_claimed_amount"]["value"] is None
    assert needs_review(fields)


@pytest.mark.parametrize("reverse", [False, True], ids=["full-first", "short-first"])
async def test_missing_contract_number_cannot_make_a_second_award(extract, reverse):
    order = ORDER + " по кредитному договору № 111."
    rows = [claim(order), claim()]
    fields, _, _ = await extract(order, rows[::-1] if reverse else rows)
    assert [row["claimed_amount"] for row in fields["claims"]["value"]] == ["100.00"]
    assert fields["total_claimed_amount"]["value"] is None
    assert needs_review(fields)


@pytest.mark.parametrize("itemized", [False, True], ids=["remainder", "itemized"])
async def test_two_verbs_cannot_reuse_one_printed_award(extract, itemized):
    short = ORDER.lower() + (" основного долга." if itemized else "")
    order = "Признать требование обоснованным и " + short
    rows = [claim(order), claim(short)]
    if itemized:
        for row in rows:
            row.update(components=[
                {"kind": "principal", "amount": "100 руб.", "quote": "100 руб. основного долга"},
            ])
    fields, _, _ = await extract(order, rows)
    assert [row["claimed_amount"] for row in fields["claims"]["value"]] == ["100.00"]
    assert fields["total_claimed_amount"]["value"] is None
    assert needs_review(fields)


@pytest.mark.parametrize("layout", ["nested", "reversed", "separate", "continued"])
async def test_recognition_and_inclusion_of_the_same_debt(extract, layout):
    recognition = "Признать требование кредитора в размере 100 руб. обоснованным"
    connector = ", в связи с чем " if layout == "continued" else " и "
    order = recognition + connector + ORDER.lower()
    rows = [claim(recognition if layout == "separate" else order), claim(ORDER.lower())]
    fields, _, _ = await extract(order, rows[::-1] if layout == "reversed" else rows)
    assert [row["claimed_amount"] for row in fields["claims"]["value"]] == ["100.00"]
    assert fields["total_claimed_amount"]["value"] is None
    assert needs_review(fields)


async def test_unrelated_recognition_and_inclusion_remain_separate(extract):
    first = "Признать требование кредитора в размере 100 руб. в третью очередь обоснованным."
    second = ORDER.replace("кредитора", "другого кредитора")
    fields, _, _ = await extract(first + " " + second, [claim(first), claim(second)])
    assert [row["claimed_amount"] for row in fields["claims"]["value"]] == ["100.00", "100.00"]
    assert fields["total_claimed_amount"]["value"] == "200.00"


async def test_equal_printed_components_in_independent_orders_are_distinct(extract):
    first = ORDER + " основного долга."
    second = first.replace("Включить", "Учесть")
    rows = [claim(first), claim(second)]
    for row in rows:
        row.update(components=[
            {"kind": "principal", "amount": "100 руб.", "quote": "100 руб. основного долга"},
        ])
    fields, _, _ = await extract(first + " " + second, rows)
    assert [row["principal_debt"] for row in fields["claims"]["value"]] == ["100.00", "100.00"]
    assert fields["total_claimed_amount"]["value"] == "200.00"


async def test_equal_totals_for_distinct_contracts(extract):
    orders = [ORDER.replace("в размере", f"по кредитному договору № {number} в размере") for number in ("111", "222")]
    fields, _, _ = await extract(" ".join(orders), [claim(order) for order in orders])
    assert [row["contract_number"] for row in fields["claims"]["value"]] == ["111", "222"]
    assert fields["total_claimed_amount"]["value"] == "200.00"


async def test_two_contracts_in_one_order_are_not_duplicates(extract):
    items = [f"по кредитному договору № {number} в размере 100 руб." for number in ("111", "222")]
    order = "Включить в третью очередь требования " + " и ".join(items)
    rows = []
    for item in items:
        evidence = claim(order)
        evidence.update(breakdown_quote=item, included_total={"value": "100 руб.", "quote": item})
        rows.append(evidence)
    fields, _, _ = await extract(order, rows)
    assert [row["contract_number"] for row in fields["claims"]["value"]] == ["111", "222"]
    assert fields["total_claimed_amount"]["value"] == "200.00"


@pytest.mark.parametrize("itemized", [False, True], ids=["remainder", "itemized"])
async def test_equal_totals_for_distinct_queues(extract, itemized):
    item = "100 руб. основного долга"
    order = f"Включить во вторую очередь {item}, в третью очередь {item}."
    rows = [claim(order, queue="2 очередь", queue_quote="вторую очередь"), claim(order)]
    if itemized:
        for row in rows:
            row.update(components=[{"kind": "principal", "amount": "100 руб.", "quote": item}])
    fields, _, _ = await extract(order, rows)
    assert [row["priority_queue"] for row in fields["claims"]["value"]] == ["2 очередь", "3 очередь"]
    assert fields["total_claimed_amount"]["value"] == "200.00"


@pytest.mark.parametrize("itemized", [False, True], ids=["remainder", "itemized"])
@pytest.mark.parametrize("variant", ["reuse", "swapped", "valid", "postfix"])
async def test_each_queue_requires_its_own_amount(extract, itemized, variant):
    order = ("Включить во вторую очередь 100 руб. основного долга, в третью очередь 25 руб. основного долга."
             if variant != "postfix" else
             "Включить 100 руб. основного долга во вторую очередь, 25 руб. основного долга в третью очередь.")
    rows = []
    amounts = {"reuse": (100, 100), "swapped": (25, 100)}.get(variant, (100, 25))
    for queue, quote, amount in zip(("2 очередь", "3 очередь"), ("вторую очередь", "третью очередь"), amounts):
        token = f"{amount} руб."
        row = claim(order, token, queue, quote)
        if itemized:
            row.update(components=[{"kind": "principal", "amount": token, "quote": token + " основного долга"}])
        rows.append(row)
    fields, _, _ = await extract(order, rows)
    expected = {"reuse": ["100.00", None], "swapped": [None, None]}.get(variant, ["100.00", "25.00"])
    result = fields["claims"]["value"]
    assert [row["principal_debt"] for row in result] == expected
    assert [row["claimed_amount"] for row in result] == expected
    assert fields["total_claimed_amount"]["value"] == ("125.00" if None not in expected else None)
    if None in expected:
        assert needs_review(fields)


async def test_document_total_precedes_queue_breakdown(extract):
    second = "для удовлетворения во вторую очередь – 314 088,31 руб. по основному долгу"
    third = ("для удовлетворения в третью очередь – 92 025,65 руб., в т. ч. "
             "основной долг – 4 259,81 руб., пени – 87 765,84 руб.")
    order = (f"Включить требование в размере 406 113,96 руб., из них: – {second}, – {third}, "
             "в третью очередь реестра требований кредиторов.")
    rows = [claim(order, "314 088,31 руб.", "2 очередь", "вторую очередь"), claim(order, "92 025,65 руб.")]
    for row, fragment in zip(rows, (second, third)):
        row.update(breakdown_quote=fragment, total_scope="with_duty")
        row["included_total"]["quote"] = fragment
    rows[1]["components"] = [{"kind": "sanction", "amount": "87 765,84 руб.", "quote": "пени – 87 765,84 руб."}]
    fields, calls, _ = await extract(order, rows)
    assert [r["principal_debt"] for r in fields["claims"]["value"]] == ["314088.31", "4259.81"]
    assert fields["total_claimed_amount"]["value"] == "406113.96"
    assert "rtk3_principal_retry" not in calls


async def test_queue_amount_retry_remains_bound_to_its_queue(extract):
    order = "Включить во вторую очередь 100 руб., в третью очередь 25 руб."
    rows = [claim(order, queue="2 очередь", queue_quote="вторую очередь"), claim(order)]
    patch = {"claim_2_included_total": {"amount": "25 руб.", "quote": "25 руб.", "scope": "without_duty"}}
    fields, calls, _ = await extract(order, rows, money_reply=patch)
    assert calls.count("rtk3_money_clarification") == 1
    assert [row["claimed_amount"] for row in fields["claims"]["value"]] == ["100.00", "25.00"]
    assert fields["total_claimed_amount"]["value"] == "125.00"


async def test_one_unallocated_amount_is_not_used_for_both_queues(extract):
    order = "Включить во вторую очередь 100 руб., а также в третью очередь."
    rows = [claim(order, queue="2 очередь", queue_quote="вторую очередь"), claim(order)]
    fields, _, _ = await extract(order, rows)
    assert [row["claimed_amount"] for row in fields["claims"]["value"]] == [None, None]
    assert fields["total_claimed_amount"]["value"] is None
    assert needs_review(fields)


@pytest.mark.parametrize("context,value", [
    ("по кредитному договору № 99", "99"), ("по ставке 99 %", "99"),
    ("от 12.09.2025", "12"), ("по договору 99/А", "99"),
    ("по ставке 99,50 процентов годовых", "99,50"),
], ids=["contract", "rate", "date", "identifier", "annual-rate"])
async def test_number_with_no_monetary_context_is_not_currency(extract, context, value):
    order = f"Включить в третью очередь требование {context} в размере 100,99 руб."
    fields, _, _ = await extract(order, [claim(order, value)])
    row, = fields["claims"]["value"]
    assert row["principal_debt"] is row["claimed_amount"] is fields["total_claimed_amount"]["value"] is None
    assert needs_review(fields)


async def test_bare_number_supported_by_printed_currency(extract):
    order = "Включить в третью очередь требование по договору № 99 в размере 99 руб."
    fields, _, _ = await extract(order, [claim(order, "99")])
    assert fields["total_claimed_amount"]["value"] == "99.00"


@pytest.mark.parametrize("printed,amount,short", [
    ("100,99 руб.", "99 руб.", False),
    ("100.99 руб.", "99 руб.", True),
    ("100,99 руб.", "100", False),
    ("100 руб. 99 коп.", "100 руб.", True),
    ("100 руб. 99 коп.", "99", False),
], ids=["fraction", "clipped-fraction", "integer", "clipped-rubles", "kopecks-as-rubles"])
async def test_partial_amount_cannot_be_a_total(extract, printed, amount, short):
    order = ORDER.replace("100 руб.", printed)
    evidence = claim(order, amount)
    if short:
        evidence["included_total"]["quote"] = amount
    fields, _, _ = await extract(order, [evidence])
    row, = fields["claims"]["value"]
    assert row["principal_debt"] is row["claimed_amount"] is row["total_amount"] is None
    assert fields["total_claimed_amount"]["value"] is None
    assert needs_review(fields)


@pytest.mark.parametrize("retry", [False, True], ids=["first", "retry"])
async def test_clipped_decision_must_not_hide_kopecks(extract, retry):
    order = ORDER + " 99 коп. По другому договору взыскать 100 руб."
    patch = {"claim_1_included_total": {"amount": "100 руб.", "quote": "100 руб.", "scope": "without_duty"}}
    fields, calls, _ = await extract(order, [claim()], money_reply=patch if retry else None)
    row, = fields["claims"]["value"]
    assert row["principal_debt"] is row["claimed_amount"] is fields["total_claimed_amount"]["value"] is None
    assert calls.count("rtk3_money_clarification") == 1
    assert needs_review(fields)


async def test_matching_amount_in_reasons_cannot_confirm_a_clipped_operative_order(extract):
    fields, _, _ = await extract(ORDER + " 99 коп.", [claim()], printed="Ранее заявлено требование. " + ORDER)
    row, = fields["claims"]["value"]
    assert row["principal_debt"] is row["claimed_amount"] is fields["total_claimed_amount"]["value"] is None


async def test_clipped_decision_cannot_certify_a_component_on_retry(extract):
    excerpt = "Включить в третью очередь основной долг 100 руб."
    item = {"kind": "principal", "amount": "100 руб.", "quote": "основной долг 100 руб."}
    evidence = claim(excerpt)
    evidence.update(components=[item], included_total={"value": None, "quote": ""})
    patch = {"items": [item], "complete": True, "quote": excerpt}
    fields, calls, _ = await extract(excerpt + " 99 коп.", [evidence], principal=patch)
    row, = fields["claims"]["value"]
    assert row["principal_debt"] is row["claimed_amount"] is fields["total_claimed_amount"]["value"] is None
    assert calls.count("rtk3_principal_retry") == 1


@pytest.mark.parametrize("reply,expected", [("100,99 руб.", "100.99"), ("99 руб.", None)], ids=["full", "partial"])
async def test_retry_cannot_use_clipped_total(extract, reply, expected):
    order = ORDER.replace("100 руб.", "100,99 руб.")
    evidence = claim(order, "99 руб.")
    evidence["included_total"]["quote"] = "99 руб."
    patch = {"claim_1_included_total": {"amount": reply, "quote": reply, "scope": "without_duty"}}
    fields, calls, _ = await extract(order, [evidence], money_reply=patch)
    assert calls.count("rtk3_money_clarification") == 1
    row, = fields["claims"]["value"]
    assert row["principal_debt"] == row["claimed_amount"] == fields["total_claimed_amount"]["value"] == expected


async def test_conflicting_total_retry_preserves_itemized_debt(extract):
    order = ORDER + " основного долга. Взыскать отдельно 5 руб. пошлины."
    evidence = claim(order, "999 руб.")
    evidence.update(components=[
        {"kind": "principal", "amount": "100 руб.", "quote": "100 руб. основного долга"},
    ])
    patch = {"claim_1_included_total": {"amount": "5 руб.", "quote": "5 руб. пошлины", "scope": "without_duty"}}
    fields, calls, _ = await extract(order, [evidence], money_reply=patch)
    assert calls.count("rtk3_money_clarification") == 1
    row, = fields["claims"]["value"]
    assert row["principal_debt"] == "100.00"
    assert fields["total_claimed_amount"]["value"] is None


@pytest.mark.parametrize("amount", ["99 руб.", "8,99 руб."], ids=["clipped", "over-total"])
async def test_sanction_retry_does_not_replace_verified_debt(extract, amount):
    order = ORDER + ", в том числе 100 руб. основного долга и 8,99 руб. пеней."
    evidence = claim(order)
    evidence.update(
        components_complete=False, complete_categories=["principal_debt"],
        components=[{"kind": "principal", "amount": "100 руб.", "quote": "100 руб. основного долга"}],
    )
    patch = {
        "claim_1_financial_sanctions": {
            "items": [{"kind": "sanction", "amount": amount, "quote": amount + " пеней"}],
            "quote": "8,99 руб. пеней", "complete": True, "relation": "sanctions",
        },
        "claim_1_pau_only_amount": None,
    }
    fields, calls, _ = await extract(order, [evidence], money_reply=patch)
    assert calls.count("rtk3_money_clarification") == 1
    row, = fields["claims"]["value"]
    assert row["principal_debt"] == "100.00"
    assert row["financial_sanctions"] is fields["total_claimed_amount"]["value"] is None


@pytest.mark.parametrize("kind,label,field", [
    ("principal", "основного долга", "principal_debt"),
    ("sanction", "пеней", "financial_sanctions"),
    ("duty", "государственной пошлины", "pau_only_amount"),
], ids=["principal", "sanctions", "duty"])
async def test_component_must_not_start_inside_an_amount(extract, kind, label, field):
    order = ORDER.replace("100 руб.", f"100,99 руб. {label}.")
    evidence = claim(order)
    evidence.update(
        included_total={"value": None, "quote": ""},
        components=[{"kind": kind, "amount": "99 руб.", "quote": f"99 руб. {label}"}],
    )
    fields, _, _ = await extract(order, [evidence])
    row, = fields["claims"]["value"]
    assert row[field] is row["total_amount"] is fields["total_claimed_amount"]["value"] is None
    assert needs_review(fields)


@pytest.mark.parametrize("amount,expected", [
    ("100 руб.", "100.00"), ("100,99 руб.", "100.99"), ("100 руб. 99 коп.", "100.99"),
], ids=["integer", "decimal", "kopecks"])
async def test_full_amount_is_supported(extract, amount, expected):
    order = ORDER.replace("100 руб.", amount)
    fields, _, _ = await extract(order, [claim(order, amount)])
    row, = fields["claims"]["value"]
    assert row["principal_debt"] == row["claimed_amount"] == fields["total_claimed_amount"]["value"] == expected
    assert not needs_review(fields)


async def test_queue_must_agree_with_decision(extract):
    fields, _, _ = await extract(ORDER, [claim(queue="1 очередь")])
    row, = fields["claims"]["value"]
    assert row["priority_queue"] is None
    assert row["claimed_amount"] == fields["total_claimed_amount"]["value"] == "100.00"
    assert needs_review(fields)


@pytest.mark.parametrize("prefix,amount", [
    ("третью очередь", "100 руб."), ("третью очередь", "1 000 руб."), ("очередь", "1 000 руб."),
], ids=["clipped", "grouped", "no-ordinal"])
async def test_first_digit_of_amount_cannot_prove_priority(extract, prefix, amount):
    order = f"Включить в {prefix} {amount} основного долга по требованию кредитора."
    fields, _, _ = await extract(order, [claim(order, amount, "1 очередь", "очередь 1")])
    row, = fields["claims"]["value"]
    assert row["priority_queue"] is None
    assert row["claimed_amount"] == fields["total_claimed_amount"]["value"] == (
        "100.00" if amount == "100 руб." else "1000.00"
    )
    assert needs_review(fields)


async def test_reverse_queue_number_still_supported(extract):
    order = "Включить в очередь 1 требование кредитора в размере 100 руб."
    fields, _, _ = await extract(order, [claim(order, queue="1 очередь", queue_quote="очередь 1")])
    row, = fields["claims"]["value"]
    assert row["priority_queue"] == "1 очередь"
    assert fields["total_claimed_amount"]["value"] == "100.00"


@pytest.mark.parametrize("quote", ["требование кредитора", "100 руб."], ids=["party", "money"])
async def test_other_priority_requires_an_explicit_special_order(extract, quote):
    evidence = claim(queue="Иное", queue_quote=quote)
    fields, _, _ = await extract(ORDER, [evidence])
    row, = fields["claims"]["value"]
    assert row["priority_queue"] is None
    assert row["claimed_amount"] == "100.00"
    assert needs_review(fields)


async def test_other_priority_cannot_reuse_same_award(extract):
    evidence = claim(queue="Иное", queue_quote="100 руб.")
    fields, _, _ = await extract(ORDER, [claim(), evidence])
    assert [row["claimed_amount"] for row in fields["claims"]["value"]] == ["100.00"]
    assert fields["total_claimed_amount"]["value"] is None
    assert needs_review(fields)


async def test_queue_cannot_be_taken_from_refused_clause(extract):
    order = ORDER + " Во включении во вторую очередь отказать."
    evidence = claim(order, queue="2 очередь", queue_quote="вторую очередь")
    fields, _, _ = await extract(order, [evidence])
    row, = fields["claims"]["value"]
    assert row["priority_queue"] is None
    assert row["principal_debt"] == fields["total_claimed_amount"]["value"] == "100.00"
    assert needs_review(fields)


@pytest.mark.parametrize("admitted", [False, True], ids=["refused", "admitted"])
async def test_outside_registry_requires_an_admitted_marker(extract, admitted):
    order = ORDER + (" Учесть требование за реестром." if admitted
                     else " В удовлетворении требования об учёте за реестром отказать.")
    if admitted:
        order = order.replace("в третью очередь ", "")
    evidence = claim(order, queue="За реестром", queue_quote=order.split("третью очередь ")[-1])
    evidence["pledge_quote"] = order if admitted else ORDER
    fields, _, _ = await extract(order, [evidence])
    row, = fields["claims"]["value"]
    assert row["priority_queue"] == ("За реестром" if admitted else None)
    assert row["principal_debt"] == fields["total_claimed_amount"]["value"] == "100.00"
    if not admitted:
        assert needs_review(fields)


async def test_broad_queue_quote_keeps_the_admitted_queue_only(extract):
    order = ORDER + " Во включении во вторую очередь отказать."
    fields, _, _ = await extract(order, [claim(order, queue_quote=order)])
    row, = fields["claims"]["value"]
    assert row["priority_queue"] == "3 очередь"
    assert row["principal_debt"] == fields["total_claimed_amount"]["value"] == "100.00"


@pytest.mark.parametrize("party,registry,printed,route", [
    ("ИП Иванов Иван Иванович", DEBTOR_INN, "", "dadata_party_registry"),
    ("ООО «Пример»", None, f"ООО «Пример» (ИНН {DEBTOR_INN}).", "document_creditor_inn"),
    ("ООО «Пример»", None, f"ИНН {DEBTOR_INN} принадлежит кредитору ООО «Пример»", "gemini_argon"),
], ids=["registry", "document", "model"])
async def test_debtor_inn_cannot_be_credited_to_a_different_party(extract, party, registry, printed, route):
    fields, calls, queries = await extract(ORDER, [claim()], party=party, registry=registry, printed=printed,
                                           model_inn=DEBTOR_INN)
    assert fields["debtor_inn"]["value"] == DEBTOR_INN
    assert fields["creditor_inn"]["value"] is None
    assert queries == ([party] if registry else [party, "Пример"])
    assert calls.count("rtk3_creditor_inn") == int(route == "gemini_argon")
    assert fields["creditor_inn"]["extraction_route"] == route
    assert "ИНН" in fields["creditor_inn"]["validation_issue"]
    assert needs_review(fields)


async def test_person_name_is_not_sent_to_company_registry(extract):
    name = "Иванов Иван Иванович"
    fields, _, queries = await extract(ORDER, [claim()], party=name, registry=None)
    assert fields["creditor"]["value"] == name
    assert queries == []


@pytest.mark.parametrize("prefix", ["Банк", "ПКО", "ФГБУ", "ФГКУ"], ids=["bank", "collector", "budget", "state"])
@pytest.mark.parametrize("other", [False, True], ids=["alone", "with-company"])
async def test_registry_prefix_cannot_be_invented_for_a_person(extract, prefix, other):
    name = "Иванов Иван Иванович"
    quote = f"Кредитор {name}" + (" приобрёл право требования у ООО Пример" if other else "")
    fields, _, queries = await extract(ORDER, [claim()], party=f"{prefix} {name}", party_quote=quote)
    assert not any(name in query for query in queries)
    assert fields["creditor"]["value"] is fields["creditor_inn"]["value"] is None


async def test_literally_named_bank_can_be_checked(extract):
    name = "Банк ВТБ"
    fields, _, queries = await extract(ORDER, [claim()], party=name, party_quote="Кредитор Банк ВТБ (ПАО)")
    assert fields["creditor"]["value"] == name
    assert fields["creditor_inn"]["value"] == "1111111111"
    assert queries == [name]


@pytest.mark.parametrize("party", [
    "«Банк Иванов Иван Иванович»", "«ПКО Иванов Иван Иванович»", '"Банк Иванов Иван Иванович"',
], ids=["bank", "collector", "straight-quotes"])
async def test_quotation_marks_cannot_hide_a_false_registry_prefix(extract, party):
    fields, _, queries = await extract(ORDER, [claim()], party=party, party_quote="Кредитор Иванов Иван Иванович")
    assert queries == []
    assert fields["creditor"]["value"] is fields["creditor_inn"]["value"] is None
    assert needs_review(fields)


async def test_quoted_registry_name_is_supported_when_confirmed(extract):
    party = "«ПКО Пример»"
    fields, _, queries = await extract(ORDER, [claim()], party=party, party_quote=f"Кредитор {party}")
    assert queries == [party]
    assert fields["creditor"]["value"] == party
    assert fields["creditor_inn"]["value"] == "1111111111"


async def test_candidate_also_needs_an_explicit_registry_prefix(monkeypatch):
    name = "Иванов Иван Иванович"
    quote = f"Кредитор {name}"
    candidate = service.Fact(value=f"Банк {name}", quote=quote)
    fields = {"creditor": {"value": None}, "creditor_inn": {"value": None}}
    queries = []
    monkeypatch.setattr(service, "dadata_party_suggestions", lambda subject: queries.append(subject) or [])
    assert await service._enrich_creditor_inn(fields, quote, None, candidate=candidate) is None
    assert queries == []
    assert fields["creditor_inn"]["value"] is None


@pytest.mark.parametrize("preceding", [
    "«Пример» (ПАО),", "«Пример» (АО);", "«Пример» (ИП),", "ООО «Пример»,",
], ids=["pao", "ao", "ip", "company"])
async def test_legal_form_cannot_cross_a_party_boundary(extract, preceding):
    name = "Иванов Иван Иванович"
    quote = f"Кредиторы: {preceding} {name}"
    fields, _, queries = await extract(ORDER, [claim()], party=name, party_quote=quote)
    assert fields["creditor"]["value"] == name
    assert fields["creditor_inn"]["value"] is None
    assert queries == []


@pytest.mark.parametrize("prefix", ["нао", "НаО", "ип", "ооо", "ао", "пао"],
                         ids=["nao", "mixed", "ip", "ooo", "ao", "pao"])
async def test_case_of_unconfirmed_form_cannot_authorize_registry_query(extract, prefix):
    name = "Иванов Иван Иванович"
    fields, _, queries = await extract(ORDER, [claim()], party=f"{prefix} {name}", party_quote=f"Кредитор {name}")
    assert fields["creditor"]["value"] is fields["creditor_inn"]["value"] is None
    assert queries == []


@pytest.mark.parametrize("prefix", ["нао", "ООО", "АО", "ПАО", "ИП", "ПКО", "ФГБУ", "ФГКУ", "Банк"],
                         ids=["nao", "ooo", "ao", "pao", "ip", "collector", "budget", "state", "bank"])
async def test_candidate_registry_query_needs_its_own_form_in_the_act(monkeypatch, prefix):
    name = "Иванов Иван Иванович"
    quote = f"Кредитор {name}"
    candidate = service.Fact(value=f"{prefix} {name}", quote=quote)
    fields = {"creditor": {"value": None}, "creditor_inn": {"value": None}}
    queries = []
    monkeypatch.setattr(service, "dadata_party_suggestions", lambda subject: queries.append(subject) or [])
    assert await service._enrich_creditor_inn(fields, quote, None, candidate=candidate) is None
    assert queries == []
    assert fields["creditor_inn"]["value"] is None


async def test_candidate_quote_must_be_in_the_act(monkeypatch):
    company = "ООО «Восточный Кредитный Союз»"
    candidate = service.Fact(value=company, quote=f"Кредитор {company}")
    fields = {"creditor": {"value": None}, "creditor_inn": {"value": None}}
    queries = []
    monkeypatch.setattr(service, "dadata_party_suggestions", lambda subject: queries.append(subject) or [])
    assert await service._enrich_creditor_inn(fields, ORDER, None, candidate=candidate) is None
    assert queries == []


@pytest.mark.parametrize("party,printed,inn", [
    ("ООО «Восточный Кредитный Союз»", "ООО «Восточный Кредитный Союз»", "1111111111"),
    ("НАО «Первая Страховая Компания»", "нао «Первая Страховая Компания»", "1111111111"),
    ("ИП Иванов Иван Иванович", "ип Иванов Иван Иванович", "222222222222"),
    ("ИП Иванов Иван Иванович", "индивидуальный предприниматель Иванов Иван Иванович", "222222222222"),
], ids=["three-words", "lowercase-nao", "ip", "long-ip"])
async def test_explicit_organization_or_entrepreneur_keeps_registry_lookup(extract, party, printed, inn):
    fields, _, queries = await extract(ORDER, [claim()], party=party, party_quote=f"Кредитор {printed}", registry=inn)
    assert fields["creditor"]["value"] == party
    assert fields["creditor_inn"]["value"] == inn
    assert queries == [party]
    if party.startswith("ИП "):
        assert fields["creditor_inn"]["confidence"] == 0.2
        assert fields["creditor_inn"]["validation_issue"]
        assert needs_review(fields)


@pytest.mark.parametrize("party,quote", [
    ("АО «Банк Пример»", "Включить требования Банка «Пример» (АО) в третью очередь в размере 100 руб."),
    ("АО «Банк Пример»", "кредитора Банка «Пример» (АО) о включении требования"),
    ("АО «Пример»", "Включить требования «Пример» (Акционерное общество) в третью очередь."),
    ("ПАО «Банк Пример»", "требования Банка Пример (ПАО) включить в реестр"),
], ids=["decision", "header", "full-name", "unquoted-bank"])
async def test_parenthesized_form_belongs_to_the_preceding_company(extract, party, quote):
    fields, _, queries = await extract(ORDER, [claim()], party=party, party_quote=quote)
    assert fields["creditor"]["value"] == party
    assert fields["creditor_inn"]["value"] == "1111111111"
    assert queries == [party]


async def test_parenthesized_form_cannot_be_borrowed_by_the_next_company(extract):
    quote = "Кредиторы: «Банк Пример» (АО), ООО «Другая компания»"
    fields, _, queries = await extract(ORDER, [claim()], party="АО «Другая компания»", party_quote=quote)
    assert fields["creditor"]["value"] is None
    assert fields["creditor_inn"]["value"] is None
    assert queries == []


@pytest.mark.parametrize("answer", [
    "ООО «Пример», Иванов Иван Иванович",
    "ООО «Пример» в лице Иванова Ивана Ивановича",
    "ооо «пример» в лице иванова ивана ивановича",
    "АО «ПРИМЕР» КРЕДИТОР ИВАНОВ ИВАН ИВАНОВИЧ",
    "ООО «Пример» в лице Петрова Петра Ильича",
    "ООО «Пример», Петров Пётр Ильич",
    "ООО «Пример» Петров П. И.",
    'ООО "Пример" и Петров',
    "ООО Пример в лице П. И. Петрова",
    "ооо пример, петров пётр",
    "Банк Пример; Петров П. И.",
    "ПКО Пример представитель П. И. Петров",
    "ООО Пример и Петров Пётр Ильич",
    "ООО Пример и Петров П.И.",
    "ООО Пример и Иван Иванович Иванов",
    "ООО Пример Иван Иванович Иванов",
    "ООО Пример и Петров Пётр",
    "ООО Пример Петров П.",
    "ООО Пример Петрова Анна Ильинична",
    "АО Пример Петровой Анне Никитичне",
], ids=["list", "representative", "lowercase", "overlap", "ilyich", "second-person", "initials",
        "straight-quotes", "unquoted", "two-words", "semicolon", "agent", "conjunction", "inline-initials",
        "middle-name", "joined-name", "two-names", "single-initial", "ilyinichna", "nikitichne"])
async def test_mixed_company_and_person_is_not_a_registry_subject(extract, answer):
    fields, _, queries = await extract(ORDER, [claim()], party=answer, party_quote=f"Кредиторы: {answer}")
    assert queries == []
    assert fields["creditor"]["value"] is fields["creditor_inn"]["value"] is None
    assert needs_review(fields)


@pytest.mark.parametrize("subject", [
    'АО "Пример" П. Петров', "Банк Пример в лице П. И. Петрова", "ООО Пример, П. Петров",
], ids=["suffix", "bank", "list"])
async def test_registry_rechecks_the_exact_company_query(monkeypatch, subject):
    queries = []
    monkeypatch.setattr(service, "dadata_party_suggestions", lambda value: queries.append(value) or [])
    assert service.registered_company_inn(subject, None) is None
    assert queries == []


@pytest.mark.parametrize("party,printed,inn", [
    ("АО «Пример»", "«Пример» (АО)", "1111111111"),
    ("ИП Петров Пётр Ильич", "ИП Петрова Петра Ильича", "222222222222"),
], ids=["legal-form", "entrepreneur"])
async def test_legal_subject_is_separate_from_additional_people(extract, party, printed, inn):
    quote = f"Кредитор {printed} в лице Петрова П. И."
    fields, _, queries = await extract(ORDER, [claim()], party=party, party_quote=quote, registry=inn)
    assert queries == [party]
    assert fields["creditor"]["value"] == party
    assert fields["creditor_inn"]["value"] == inn


async def test_separate_company_is_supported_next_to_representative(extract):
    party = "ООО «Пример»"
    quote = f"Кредитор {party} в лице Иванова Ивана Ивановича"
    fields, _, queries = await extract(ORDER, [claim()], party=party, party_quote=quote)
    assert queries == [party]
    assert fields["creditor"]["value"] == party
    assert fields["creditor_inn"]["value"] == "1111111111"


@pytest.mark.parametrize("claimed,other", [
    ("Иванов Иван Иванович", "ООО Пример"),
    ("Иванов Иван Иванович", "ИП Петров Пётр Иванович"),
    ("ИП Иванов Иван Иванович", "ИП Петров Пётр Иванович"),
    ("ООО «Иванов Иван Иванович»", "ООО Пример"),
], ids=["other-company", "other-entrepreneur", "invented-ip", "invented-company"])
async def test_person_cannot_inherit_another_creditors_legal_form(extract, claimed, other):
    name = "Иванов Иван Иванович"
    quote = f"Кредитор {name} приобрёл право требования у {other}"
    fields, _, queries = await extract(ORDER, [claim()], party=claimed, party_quote=quote)
    assert not any(name in query for query in queries)
    assert fields["creditor"]["value"] == (name if claimed == name else None)
    assert fields["creditor_inn"]["value"] is None


@pytest.mark.parametrize("name,form,inn", [
    ("Иванов Иван Иванович", "ИП Иванов Иван Иванович", "555555555555"),
    ("Пример", "ООО «Пример»", "1111111111"),
], ids=["entrepreneur", "company"])
async def test_registry_uses_legal_form_bound_to_creditor(extract, name, form, inn):
    quote = f"Кредитор {form} приобрёл право требования у АО «Банк»"
    fields, _, queries = await extract(ORDER, [claim()], party=name, party_quote=quote, registry=inn)
    assert fields["creditor"]["value"] == form
    assert fields["creditor_inn"]["value"] == inn
    assert queries == [form]


@pytest.mark.parametrize("registry", ["1111111111", "invalid"], ids=["legal", "invalid"])
async def test_entrepreneur_rejects_an_unusable_registry_entry(extract, registry):
    name = "ИП Иванов Иван Иванович"
    fields, _, queries = await extract(ORDER, [claim()], party=name, registry=registry)
    assert queries == [name]
    assert fields["creditor_inn"]["value"] is None


@pytest.mark.parametrize("party", [
    "ИП Петров Пётр Петрович в лице Иванова Ивана Ивановича",
    "ИП Иванов Иван Иванович, Петров Пётр Петрович",
    "ИП Иванов Иван Иванович ОГРНИП 123456789012345",
    "ИП Иванов Иван Иванович на основании доверенности от 11.09.2025",
    "ИП Иванов Иван",
], ids=["representative", "list", "registration", "tail", "incomplete"])
async def test_entrepreneur_query_requires_one_complete_name(extract, party):
    printed = party.replace("ИП ", "индивидуальный предприниматель ") if " в лице " in party else party
    fields, _, queries = await extract(ORDER, [claim()], party=party, party_quote=f"Кредитор {printed}",
                                       registry="222222222222")
    assert queries == []
    assert fields["creditor"]["value"] is fields["creditor_inn"]["value"] is None
    assert needs_review(fields)


async def test_entrepreneur_candidate_must_not_send_trailing_requisites(monkeypatch):
    name = "ИП Иванов Иван Иванович (ИНН 222222222222)"
    candidate = service.Fact(value=name, quote=name)
    queries = []
    fields = {"creditor": {"value": None}, "creditor_inn": {"value": None}}
    monkeypatch.setattr(service, "dadata_party_suggestions", lambda subject: queries.append(subject) or [])
    await service._enrich_creditor_inn(fields, name, None, candidate=candidate)
    assert queries == []


async def test_entrepreneur_name_must_not_be_cut_short(extract):
    party = "ИП Иванов Иван Иванович"
    fields, _, queries = await extract(ORDER, [claim()], party=party, party_quote=f"Кредитор {party}-Петрович",
                                       registry="222222222222")
    assert queries == []
    assert fields["creditor"]["value"] is fields["creditor_inn"]["value"] is None


@pytest.mark.parametrize("printed", [
    "индивидуальный предприниматель Петров Пётр Петрович в лице Иванова Ивана Ивановича",
    "индивидуального предпринимателя Петрова Петра Петровича",
], ids=["representative", "declined"])
async def test_entrepreneur_lookup_only_uses_the_named_creditor(extract, printed):
    party = "ИП Петров Пётр Петрович"
    fields, _, queries = await extract(ORDER, [claim()], party=party, party_quote=f"Кредитор {printed}",
                                       registry="222222222222")
    assert queries == [party]
    assert fields["creditor"]["value"] == party
    assert fields["creditor_inn"]["value"] == "222222222222"


@pytest.mark.parametrize("order", [
    "Признать требование банка в размере 100 руб. необоснованным.",
    "Отказать во включении требования банка в третью очередь в размере 100 руб.",
    "Требование банка в размере 100 руб. в третью очередь не включать.",
    "Признать требование банка в размере 100 руб. не подлежащим включению в третью очередь.",
], ids=["unfounded", "refused", "do-not-include", "not-admissible"])
async def test_negative_decision_has_no_amount(extract, order):
    fields, _, _ = await extract(order, [claim(order)])
    assert not any(row["principal_debt"] or row["claimed_amount"] for row in fields["claims"]["value"])
    assert fields["total_claimed_amount"]["value"] is None
    assert needs_review(fields)


async def test_refusal_of_remainder_does_not_cancel_included_amount(extract):
    order = ORDER + " В остальной части отказать."
    fields, _, _ = await extract(order, [claim(order)])
    assert fields["total_claimed_amount"]["value"] == "100.00"


@pytest.mark.parametrize("ending", [
    " и в остальной части отказать.",
    ", отказать в остальной части.",
    " и отказать в оставшейся части требований.",
    ", а в остальном отказать.",
    ", В УДОВЛЕТВОРЕНИИ ОСТАЛЬНОЙ ЧАСТИ ЗАЯВЛЕНИЯ ОТКАЗАТЬ.",
    " основного долга, во включении остальных требований отказать.",
    " основного долга, а отказать во включении остальной части требования.",
    " основного долга и во включении остальных требований отказать.",
    " основного долга и отказать во включении остальных требований.",
    " основного долга во включении остальных требований отказать.",
    " основного долга и в признании требования обеспеченным залогом отказать.",
], ids=["and", "verb-first", "remaining", "otherwise", "upper", "include", "reject-first",
        "and-include", "and-reject", "no-comma", "and-pledge"])
@pytest.mark.parametrize("short", [False, True], ids=["full", "clipped"])
async def test_refusal_of_remainder_in_same_sentence_keeps_award(extract, ending, short):
    order = ORDER + ending
    fields, _, _ = await extract(order, [claim(ORDER if short else order)])
    row, = fields["claims"]["value"]
    assert row["priority_queue"] == "3 очередь"
    assert row["principal_debt"] == row["claimed_amount"] == fields["total_claimed_amount"]["value"] == "100.00"


@pytest.mark.parametrize("short", [False, True], ids=["full", "clipped"])
async def test_request_to_include_inside_a_refusal_is_not_an_order(extract, short):
    order = "В удовлетворении заявления включить в третью очередь требование кредитора в размере 100 руб. отказать."
    fields, _, _ = await extract(order, [claim(ORDER if short else order)])
    row, = fields["claims"]["value"]
    assert row["principal_debt"] is row["claimed_amount"] is fields["total_claimed_amount"]["value"] is None
    assert needs_review(fields)


@pytest.mark.parametrize("continuation", [
    "в реестр требований кредиторов", "по кредитному договору",
    "в части основного долга", "по требованию об уплате неустойки",
], ids=["registry", "contract", "principal", "penalty"])
@pytest.mark.parametrize("short", [False, True], ids=["full", "clipped"])
async def test_currency_abbreviation_does_not_end_a_refusal(extract, continuation, short):
    refused = f"В удовлетворении заявления {ORDER.lower()} {continuation} отказать."
    included = "Включить в третью очередь требование в размере 25 руб."
    rows = [claim(ORDER if short else refused), claim(included, "25 руб.")]
    fields, _, _ = await extract(refused + " " + included, rows)
    assert [row["claimed_amount"] for row in fields["claims"]["value"]] == [None, "25.00"]
    assert fields["total_claimed_amount"]["value"] is None
    assert needs_review(fields)


async def test_uppercase_refusal_still_covers_the_application(extract):
    refused = ("В удовлетворении заявления " + ORDER.lower() + " отказать.").upper()
    fields, _, _ = await extract(refused, [claim()])
    row, = fields["claims"]["value"]
    assert row["principal_debt"] is row["claimed_amount"] is fields["total_claimed_amount"]["value"] is None
    assert needs_review(fields)


@pytest.mark.parametrize("requested", [ORDER, ""], ids=["reasons-only", "invented"])
async def test_no_admission_in_operative_part(extract, requested):
    fields, _, _ = await extract("В удовлетворении заявления отказать.", [claim()], printed=requested)
    row, = fields["claims"]["value"]
    assert row["principal_debt"] is row["claimed_amount"] is fields["total_claimed_amount"]["value"] is None
    assert needs_review(fields)


@pytest.mark.parametrize("variant", ["refused", "component", "retry", "admitted", "refused-penalty", "no-penalty"])
async def test_distinguish_admission_from_refusal_in_a_single_quote(extract, variant):
    refused = "пеней" if variant == "refused-penalty" else "основного долга"
    order = ORDER + f" В удовлетворении требования в размере 25 руб. {refused} отказать."
    if variant == "no-penalty":
        order = ORDER + " Пени не начислялись."
    admitted = variant in {"admitted", "refused-penalty", "no-penalty"}
    evidence = claim(order, "100 руб." if admitted else "25 руб.")
    if variant == "component":
        evidence.update(components=[
            {"kind": "principal", "amount": "25 руб.", "quote": "25 руб. основного долга"},
        ])
    patch = {"claim_1_included_total": {"amount": "25 руб.", "quote": "25 руб.", "scope": "without_duty"}}
    fields, calls, _ = await extract(order, [evidence], money_reply=patch if variant == "retry" else None)
    row, = fields["claims"]["value"]
    expected = "100.00" if admitted else None
    assert row["principal_debt"] == row["claimed_amount"] == fields["total_claimed_amount"]["value"] == expected
    if admitted:
        assert row["financial_sanctions"] == "0.00"
        assert "rtk3_principal_retry" not in calls
    if variant == "retry":
        assert calls.count("rtk3_money_clarification") == 1


@pytest.mark.parametrize("clause", [
    "В части требования в размере 25 руб. отказать.",
    "По требованию о взыскании 25 руб. отказать.",
    "Требование на сумму 25 руб. — отказать.",
], ids=["partial", "separate", "demand"])
@pytest.mark.parametrize("first", [False, True], ids=["after", "before"])
@pytest.mark.parametrize("admitted", [False, True], ids=["refused", "admitted"])
async def test_negative_clause_is_scoped_to_its_own_amount(extract, clause, first, admitted):
    order = f"{clause} {ORDER}" if first else f"{ORDER} {clause}"
    evidence = claim(order, "100 руб." if admitted else "25 руб.")
    evidence["pledge_quote"] = ORDER
    fields, _, _ = await extract(order, [evidence])
    row, = fields["claims"]["value"]
    expected = "100.00" if admitted else None
    assert row["principal_debt"] == row["claimed_amount"] == fields["total_claimed_amount"]["value"] == expected
    if not admitted:
        assert needs_review(fields)


async def test_principal_retry_cannot_exceed_admitted_total(extract):
    order = ORDER + " Из них 110 руб. основного долга."
    evidence = claim(order)
    evidence.update(components_complete=False)
    patch = {
        "items": [{"kind": "principal", "amount": "110 руб.", "quote": "110 руб. основного долга"}],
        "complete": True, "quote": order,
    }
    fields, calls, _ = await extract(order, [evidence], principal=patch)
    assert calls.count("rtk3_principal_retry") == 1
    row, = fields["claims"]["value"]
    assert row["principal_debt"] is fields["total_claimed_amount"]["value"] is None


@pytest.mark.parametrize("answer,complete,amount,expected", [
    ("same", True, "8 руб.", "0.00"),
    ("with-fee-retry", True, "8 руб.", "0.00"),
    ("same", False, "8 руб.", None),
    ("unrelated", True, "8 руб.", None),
    ("missing", True, "8 руб.", None),
    ("same", True, "108 руб.", None),
], ids=["zero", "zero-then-fee", "incomplete", "wrong-row", "missing", "unbalanced"])
async def test_empty_principal_retry_requires_complete_balanced_evidence(extract, answer, complete, amount, expected):
    amount_text = amount if amount == "8 руб." else amount + ", в том числе 8 руб."
    order = f"Включить в третью очередь требование в размере {amount_text} пеней."
    fee = None
    if answer == "with-fee-retry":
        order += " Госпошлина не взыскивается."
        fee = {"claim_1_pau_only_amount": {
            "items": [], "complete": True, "relation": "absent", "quote": "Госпошлина не взыскивается.",
        }}
    evidence = claim(order, amount)
    evidence.update(
        components_complete=False,
        components=[{"kind": "sanction", "amount": "8 руб.", "quote": "8 руб. пеней"}],
        complete_categories=["financial_sanctions"],
    )
    patch = {"items": [], "complete": complete, "quote": ORDER if answer == "unrelated" else order}
    fields, calls, _ = await extract(order, [evidence], principal=None if answer == "missing" else patch, money_reply=fee)
    assert calls.count("rtk3_principal_retry") == 1
    row, = fields["claims"]["value"]
    assert row["financial_sanctions"] == "8.00"
    assert row["principal_debt"] == expected
    net = "8.00" if expected else None
    assert row["claimed_amount"] == fields["total_claimed_amount"]["value"] == net
    if fee:
        assert calls.count("rtk3_money_clarification") == 1
        assert (row["pau_only_amount"], row["total_amount"]) == ("0.00", "8.00")


@pytest.mark.parametrize("generic", [False, True])
async def test_explicit_outside_satisfaction_overrides_generic_queue(extract, generic):
    order = ("Признать обоснованными и подлежащими включению в третью очередь "
             "требования ООО «Тест» в размере 171 291,65 основной долг, отдельно, как подлежащие "
             "удовлетворению за счет имущества должника, оставшегося после удовлетворения требований "
             "кредиторов, включенных в реестр требований кредиторов должника.")
    queue, quote = ("3 очередь", "третью очередь") if generic else ("За реестром", order)
    fields, _, _ = await extract(order, [claim(order, "171 291,65", queue, quote)], party="ООО «Тест»")
    row, = fields["claims"]["value"]
    assert row["priority_queue"] == (None if generic else "За реестром")
    assert row["principal_debt"] == row["claimed_amount"] == "171291.65"
    assert fields["total_claimed_amount"]["value"] == "171291.65"
    if generic:
        assert needs_review(fields)


@pytest.mark.parametrize("short", [False, True], ids=["full", "clipped"])
@pytest.mark.parametrize("refusal", [
    "в признании требования обеспеченным залогом отказать.",
    "а в признании требования обеспеченным залогом отказать.",
    "отказать в признании требования обеспеченным залогом.",
], ids=["pledge", "contrast", "verb-first"])
async def test_refusal_of_security_preserves_the_award(extract, refusal, short):
    order = ORDER + " основного долга, " + refusal
    row = claim(ORDER if short else order)
    row["pledge_quote"] = order
    fields, _, _ = await extract(order, [row])
    accepted, = fields["claims"]["value"]
    assert accepted["priority_queue"] == "3 очередь"
    assert accepted["principal_debt"] == accepted["claimed_amount"] == "100.00"
    assert fields["total_claimed_amount"]["value"] == "100.00"
    # A clipped decision proves the debt but does not contain the separate pledge ruling.
    assert accepted["secured_by_pledge"] is (None if short else False)
    if short:
        assert needs_review(fields)


@pytest.mark.parametrize("heading_only", [True, False], ids=["decision", "all-quotes"])
async def test_order_may_include_the_operative_heading(extract, heading_only):
    quote = "ОПРЕДЕЛИЛ:\n" + ORDER
    row = claim() if heading_only else claim(quote)
    row["decision_quote"] = quote
    fields, _, _ = await extract(ORDER, [row])
    accepted, = fields["claims"]["value"]
    assert accepted["priority_queue"] == "3 очередь"
    assert accepted["principal_debt"] == accepted["claimed_amount"] == "100.00"
    assert fields["total_claimed_amount"]["value"] == "100.00"
