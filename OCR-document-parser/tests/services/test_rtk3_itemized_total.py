"""RTK-3 arithmetic must not depend on the presence of a redundant total."""
from types import SimpleNamespace

import pytest
from test_bankruptcy_application_llm import jev_reply
from test_rtk2_contract import worker_result
from test_rtk3_regex_jev import ACT, CREDITOR, MODEL_CLAIM, ORDER

from ocr_platform.services import field_review
from ocr_platform.services import rtk3_regex_jev as service

pytestmark = pytest.mark.asyncio

PARTS = "100,11 руб. основного долга, 9,22 руб. процентов и 8,33 руб. пеней"
HEADER = ACT.split(ORDER)[0]


def itemized(number="1406", printed=None, duty=False):
    heading = ORDER.split("108 руб.")[0].replace("1406", number)
    order = heading + (f"{printed}, в том числе " if printed else "") + PARTS
    components = [
        {"kind": "principal", "amount": "100,11 руб.", "quote": "100,11 руб. основного долга"},
        {"kind": "interest", "amount": "9,22 руб.", "quote": "9,22 руб. процентов"},
        {"kind": "sanction", "amount": "8,33 руб.", "quote": "8,33 руб. пеней"},
    ]
    if duty:
        fee = "5 руб. госпошлины за рассмотрение настоящего заявления"
        order += " и " + fee
        components.append({"kind": "duty", "amount": "5 руб.", "quote": fee})
    return {
        **MODEL_CLAIM, "decision_quote": order, "components": components,
        "included_total": {"value": printed, "quote": printed or ""},
        "total_scope": ("with_duty" if duty else "without_duty") if printed else "unknown",
        "pledge_resolution": "no", "pledge_quote": order, "salary_quote": order,
    }


async def process(monkeypatch, tmp_path, rows, *, extra="", parent=None, complete=True):
    calls = []

    def gateway(**kwargs):
        kind = kwargs["request_type"]
        calls.append(kind)
        if kind == "decisions":
            return jev_reply(kwargs, 1)
        if kind == "rtk3_components":
            return SimpleNamespace(parsed={
                "claims": rows, "claims_complete": complete, "uncertainty": "",
                "document_included_total": parent, "creditor": CREDITOR,
            })
        return None

    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    monkeypatch.setattr(service, "registered_company_inn", lambda *a: None)
    monkeypatch.setattr(service, "dadata_party_suggestions", lambda *_: [])
    monkeypatch.setattr(field_review, "request_decision", lambda **kw: jev_reply(kw, 1))
    text = HEADER + "\n".join(row["decision_quote"] for row in rows) + extra + "\nОпределение может быть обжаловано."
    returned, sent, stored = await worker_result(monkeypatch, tmp_path, text, "rtk3")
    assert calls.count("rtk3_components") == 1
    for name in ("claims", "total_claimed_amount"):
        assert stored[name]["value"] == sent["fields"][name]["value"] == returned["fields"][name]["value"]
    return returned


@pytest.mark.parametrize("printed,duty", [
    (None, False), (None, True), ("117,66 руб.", False), ("122,66 руб.", True),
], ids=["computed", "computed-duty", "printed", "printed-duty"])
async def test_itemized_worker(monkeypatch, tmp_path, printed, duty):
    result = await process(monkeypatch, tmp_path, [itemized(printed=printed, duty=duty)])
    fields = result["fields"]
    row, = fields["claims"]["value"]
    assert row["principal_debt"] == "109.33"
    assert row["financial_sanctions"] == "8.33"
    assert row["pau_only_amount"] == ("5.00" if duty else "0.00")
    assert row["total_amount"] == ("122.66" if duty else "117.66")
    assert row["claimed_amount"] == fields["total_claimed_amount"]["value"] == "117.66"
    assert result["validation_issues"] == []
    assert result["validation_status"] == "ok" and not result["human_review_required"]


async def test_local_principal_total(monkeypatch, tmp_path):
    row = itemized(printed="117,66 руб.")
    principal = "основной долг (всего 100,11 руб.)"
    for key in ("decision_quote", "pledge_quote", "salary_quote"):
        row[key] = row[key].replace("100,11 руб. основного долга", principal)
    row["components"][0]["quote"] = principal
    result = await process(monkeypatch, tmp_path, [row])
    assert result["fields"]["claims"]["value"][0]["principal_debt"] == "109.33"
    assert result["fields"]["total_claimed_amount"]["value"] == "117.66"
    assert not result["validation_issues"] and not result["human_review_required"]


async def test_omitted_local_subtotal(monkeypatch, tmp_path):
    row = itemized()
    for key in ("decision_quote", "pledge_quote", "salary_quote"):
        row[key] = row[key].replace("9,22 руб. процентов", "проценты (всего 9,22 руб.)")
    del row["components"][1]
    result = await process(monkeypatch, tmp_path, [row])
    assert result["human_review_required"] and result["validation_status"] == "errors"
    assert any(i["field_name"].startswith("claims") for i in result["validation_issues"])


async def test_rate_in_parentheses(monkeypatch, tmp_path):
    row = itemized()
    interest = "проценты 9,22 руб. (12% годовых)"
    for key in ("decision_quote", "pledge_quote", "salary_quote"):
        row[key] = row[key].replace("9,22 руб. процентов", interest)
    row["components"][1]["quote"] = interest
    result = await process(monkeypatch, tmp_path, [row])
    assert result["fields"]["claims"]["value"][0]["principal_debt"] == "109.33"
    assert result["fields"]["total_claimed_amount"]["value"] == "117.66"
    assert not result["validation_issues"] and not result["human_review_required"]


@pytest.mark.parametrize("label,review", [
    ("Итого (руб.): 117,67.", True), ("Итого, руб. 117,66", False), ("Всего: 117,65", True),
    ("Итого (руб.): 118", True), ("Итого: 117,66 руб.", False), ("Итого: 117,67 руб.", True),
    ("Всего 1 договор.", False),
    ("Штраф (руб.): 50,00.", True), ("Пени, руб. 50", True),
], ids=["cent", "match", "bare", "whole", "unit-match", "unit-cent", "count", "fine", "penalty"])
async def test_tabular_total(monkeypatch, tmp_path, label, review):
    result = await process(monkeypatch, tmp_path, [itemized()], extra=" " + label)
    assert result["fields"]["total_claimed_amount"]["value"] == "117.66"
    assert result["human_review_required"] is review
    assert bool(result["validation_issues"]) is review


@pytest.mark.parametrize("extra,review", [("", False), (" Итого (руб.): 235,33", True)], ids=["local", "conflict"])
async def test_row_subtotals(monkeypatch, tmp_path, extra, review):
    rows = [itemized(n, "117,66 руб.") for n in ("1406", "1407")]
    for row in rows:
        for key in ("decision_quote", "pledge_quote", "salary_quote"):
            row[key] = row[key].replace("117,66 руб.", "Итого 117,66 руб.")
    result = await process(monkeypatch, tmp_path, rows, extra=extra)
    assert result["fields"]["total_claimed_amount"]["value"] == "235.32"
    assert result["human_review_required"] is review
    assert bool(result["validation_issues"]) is review


@pytest.mark.parametrize("scope,printed,table,review", [
    ("without_duty", "117,66 руб.", "117,66", False),
    ("without_duty", "117,66 руб.", "117,67", True),
    ("with_duty", "122,66 руб.", "122,66", False),
    ("with_duty", "122,66 руб.", "122,65", True),
], ids=["net", "net-cent", "gross", "gross-cent"])
async def test_tabular_scope(monkeypatch, tmp_path, scope, printed, table, review):
    row = itemized(printed=printed, duty=True)
    row["total_scope"] = scope
    result = await process(monkeypatch, tmp_path, [row], extra=f" Общая сумма требований (руб.): {table}.")
    assert result["fields"]["total_claimed_amount"]["value"] == "117.66"
    assert result["fields"]["claims"]["value"][0]["total_amount"] == "122.66"
    assert result["human_review_required"] is review


@pytest.mark.parametrize("case", [
    "total-as-component", "total-colon", "total-after", "oversize",
    "row-cent", "omitted", "truncated", "partial", "list", "uncertain", "duplicate", "salary", "remainder",
    "wrong-quote", "wrong-scope",
])
async def test_require_review(monkeypatch, tmp_path, case):
    claim = itemized(printed="117,67 руб." if case in {"row-cent", "remainder"} else None)
    extra = ""
    if case in {"total-as-component", "total-colon"}:
        claim = itemized(printed="117,66 руб.")
        claim.update(included_total={"value": None, "quote": ""}, total_scope="unknown")
        claim["components"].insert(0, {"kind": "principal", "amount": "117,66 руб.",
                                       "quote": claim["decision_quote"].split(", в том числе")[0]})
        if case == "total-colon":
            for key in ("decision_quote", "pledge_quote", "salary_quote"):
                claim[key] = claim[key].replace(", в том числе ", ": ")
    if case == "oversize":
        extra = " " + "123 " * 12
    if case == "total-after":
        summary = "Итого сумма задолженности 117,66 руб."
        claim["decision_quote"] += ". " + summary
        claim["components"].append({"kind": "principal", "amount": "117,66 руб.", "quote": summary})
    if case == "wrong-quote":
        claim = itemized(printed="117,66 руб.")
        claim["included_total"]["quote"] = "Иная цитата"
    if case == "wrong-scope":
        claim = itemized(printed="122,66 руб.", duty=True)
        claim["total_scope"] = "without_duty"
    if case == "omitted":
        claim["components"].pop()
    if case == "truncated":
        extra = " Всего включить 120 руб."
    if case == "partial":
        claim["components_complete"] = False
    if case == "uncertain":
        claim["uncertainty"] = "Спорный состав долга."
    if case == "duplicate":
        claim["components"].append(claim["components"][0])
    if case == "salary":
        claim["is_salary_or_severance"] = None
    if case == "remainder":
        claim.update(principal_by_remainder=True, components=claim["components"][-1:])
    result = await process(monkeypatch, tmp_path, [claim], extra=extra, complete=case != "list")
    assert result["human_review_required"] and result["validation_status"] == "errors"
    assert any(i["field_name"].startswith("claims") for i in result["validation_issues"])
    if case == "row-cent":
        assert result["fields"]["claims"]["value"][0]["claimed_amount"] == "117.66"
    if case in {"total-as-component", "total-after", "total-colon"}:
        assert result["fields"]["total_claimed_amount"]["value"] != "235.32"
    if case == "duplicate":
        assert result["fields"]["claims"]["value"][0]["claimed_amount"] == "117.66"
        assert result["fields"]["total_claimed_amount"]["value"] == "117.66"
    if case == "list":
        assert result["fields"]["total_claimed_amount"]["value"] is None


@pytest.mark.parametrize("case", ["missing-principal", "bad-amount", "wrong-kind"])
async def test_unverified_component(case):
    from ocr_platform.orchestration.router import load_profile
    from ocr_platform.services.rtk3_evidence import DocumentEvidence, Fact, build_fields

    profile = load_profile("rtk3")
    row = itemized(printed="117,66 руб.")
    if case == "missing-principal":
        row["components"] = row["components"][-1:]
    elif case == "bad-amount":
        row["components"][0]["amount"] = "неразборчиво"
    else:
        row["components"][0]["kind"] = "interest"
    evidence = DocumentEvidence(
        **{name: Fact(value=None, quote="") for name in (
            "document_case_number", "debtor_inn", "creditor_inn", "inclusion_date", "kad_publication_date",
            "grounds", "creditor",
        )}, claims=[row], claims_complete=True, uncertainty="",
    )
    text = HEADER + row["decision_quote"]
    review = field_review.Review(text, profile, "rtk3", "run", "doc") if case != "wrong-kind" else None
    token = field_review.current.set(review)
    try:
        result = build_fields(evidence, text, profile, recover_from_source=False)
    finally:
        field_review.current.reset(token)
    values, = result["claims"]["value"]
    assert values["principal_debt"] == ("неразборчиво" if case == "bad-amount" else None)
    assert values["claimed_amount"] is result["total_claimed_amount"]["value"] is None


async def test_ruble_symbol_conflict(monkeypatch, tmp_path):
    result = await process(monkeypatch, tmp_path, [itemized()], extra=" Всего включить 120 ₽.")
    assert result["human_review_required"]
    assert any("не сверенные" in issue["message"] for issue in result["validation_issues"])


async def test_unreported_parent_total(monkeypatch, tmp_path):
    rows = [itemized(n, "117,66 руб.") for n in ("1406", "1407")]
    result = await process(monkeypatch, tmp_path, rows, extra=" Общая сумма требований 235,33 руб.")
    assert result["human_review_required"]
    assert any("не сверенные" in issue["message"] for issue in result["validation_issues"])


async def test_single_document_total(monkeypatch, tmp_path):
    quote = "Общая сумма требований 117,67 руб."
    parent = {"amount": "117,67 руб.", "quote": quote, "scope": "without_duty"}
    result = await process(monkeypatch, tmp_path, [itemized()], extra=" " + quote, parent=parent)
    assert result["human_review_required"]
    assert any("расходится" in issue["message"] for issue in result["validation_issues"])


@pytest.mark.parametrize("printed", [None, "235,32 руб.", "235,33 руб."], ids=["none", "matches", "cent"])
async def test_document_total(monkeypatch, tmp_path, printed):
    rows = [itemized(), itemized("1407")]
    extra = f" Общая сумма требований {printed}" if printed else ""
    parent = {"amount": printed, "quote": extra.strip(), "scope": "without_duty"} if printed else None
    result = await process(monkeypatch, tmp_path, rows, extra=extra, parent=parent)
    assert result["fields"]["total_claimed_amount"]["value"] == "235.32"
    if printed == "235,33 руб.":
        assert result["human_review_required"]
        assert any("расходится" in i["message"] for i in result["validation_issues"])
    else:
        assert result["validation_issues"] == []
        assert not result["human_review_required"]
