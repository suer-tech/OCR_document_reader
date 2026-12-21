"""A shared award is evidence of the document total, not a per-contract amount."""
from types import SimpleNamespace

import pytest
from test_rtk2_contract import worker_result
from test_rtk3_review_regressions import claim

from ocr_platform.orchestration.router import load_profile
from ocr_platform.services import field_review
from ocr_platform.services import rtk3_regex_jev as service
from ocr_platform.services.validation_service import profile_field_issues, review_requirement

pytestmark = pytest.mark.asyncio

REFS = ("№ Т-123 от 01.01.2020", "№ 456 от 02.02.2021")
AMOUNT = "485 650 руб. 70 коп."
DETAILS = " (437 875,88 руб. долг; 41 798,37 руб. проценты; 5976,45 руб. госпошлина)"
ORDER = (
    f"Признать требование ООО «Пример» по кредитным договорам {', '.join(REFS)} в размере {AMOUNT}{DETAILS} "
    "обоснованным и подлежащим включению в реестр по третьей очереди удовлетворения."
)


def answer(order=ORDER, refs=REFS):
    rows = []
    for ref in refs:
        row = claim(order, None, queue_quote="третьей очереди")
        row.update(breakdown_quote=ref, components_complete=False, principal_by_remainder=False,
                   included_total={"value": None, "quote": ""}, total_scope="unknown")
        rows.append(row)
    return {"claims_complete": True, "claims": rows, "uncertainty": "Суммы по договорам не выделены.",
            "document_included_total": {"amount": AMOUNT, "scope": "with_duty", "quote": order}}


def setup_gateway(monkeypatch, data):
    calls = []

    def gateway(**kwargs):
        calls.append(kwargs["request_type"])
        if kwargs["request_type"] == "rtk3_components":
            assert "единую сумму по нескольким договорам" in kwargs["system_prompt"]
            assert "claims_complete=true" in kwargs["system_prompt"]
            return SimpleNamespace(parsed=data)
        return None

    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    monkeypatch.setattr(service, "dadata_party_suggestions", lambda *_: [])
    monkeypatch.setattr(field_review, "request_decision", lambda **kw: SimpleNamespace(
        parsed={"answers": {k: {"type": "noul", "noul": .95} for k in kw["decisions_questions"]}},
    ))
    return calls


@pytest.mark.parametrize("extra", ["", " Итого (руб.): 485650,70.", " Итого: 485650,70 руб."],
                         ids=["plain", "table", "currency"])
async def test_joint_award_worker(monkeypatch, tmp_path, extra):
    data = answer()
    calls = setup_gateway(monkeypatch, data)
    returned, sent, stored = await worker_result(monkeypatch, tmp_path, "ОПРЕДЕЛИЛ:\n" + ORDER + extra, "rtk3")
    assert calls.count("rtk3_components") == 1
    assert "rtk3_principal_retry" not in calls and "rtk3_money_clarification" not in calls
    for fields in (stored, returned["fields"], sent["fields"]):
        assert fields["total_claimed_amount"]["value"] == "485650.70"
        assert fields["claims"]["evidence"]["document_included_total"] == data["document_included_total"]
        rows = fields["claims"]["value"]
        assert [r["contract_number"] for r in rows] == ["Т-123", "456"]
        for row in rows:
            assert all(row[k] is None for k in ("principal_debt", "financial_sanctions", "pau_only_amount",
                                               "claimed_amount", "total_amount"))
    assert stored["total_claimed_amount"]["extraction_route"] == "document_included_total"
    assert returned["human_review_required"] and returned["validation_status"] == "errors"
    assert not any(i["field_name"] == "total_claimed_amount" for i in returned["validation_issues"])
    assert any(i["field_name"] == "claims" and "распредел" in i["message"] for i in sent["validation_issues"])


@pytest.mark.parametrize("amount", [AMOUNT, "485 650,70 ₽"], ids=["rub", "symbol"])
async def test_shared_sum_without_duty(monkeypatch, amount):
    order = ORDER.replace(DETAILS, "").replace("в размере", "на общую сумму").replace(AMOUNT, amount)
    data = answer(order)
    data["document_included_total"].update(amount=amount, scope="without_duty", quote=f"на общую сумму {amount}")
    setup_gateway(monkeypatch, data)
    fields = await service.extract_fields("ОПРЕДЕЛИЛ:\n" + order, load_profile("rtk3"))
    assert fields["total_claimed_amount"]["value"] == "485650.70"
    assert [r["contract_number"] for r in fields["claims"]["value"]] == ["Т-123", "456"]
    issues = profile_field_issues(fields, "rtk3")
    assert review_requirement(1, issues)[0]
    assert not any(i.field_name == "total_claimed_amount" for i in issues)


async def test_three_contracts_follow_quotes(monkeypatch):
    refs = ("№ Т-123", "№ 456", "№ 789")
    order = ORDER.replace(", ".join(REFS), "№ Т-123, № 456 и № 789")
    data = answer(order, reversed(refs))
    setup_gateway(monkeypatch, data)
    fields = await service.extract_fields("ОПРЕДЕЛИЛ:\n" + order, load_profile("rtk3"))
    assert fields["total_claimed_amount"]["value"] == "485650.70"
    assert [r["contract_number"] for r in fields["claims"]["value"]] == ["789", "456", "Т-123"]


@pytest.mark.parametrize("mode", [
    "incomplete", "unknown", "wrong_quote", "request", "refused", "component", "arithmetic",
    "current_fee", "duplicate", "omitted", "other_order", "row_amount", "missing_total",
    "missing_ref", "wrong_list", "other_quote", "extra_award", "unlabelled", "different_queues", "outside", "oversize",
])
async def test_joint_total_requires_proof(monkeypatch, mode):
    order = {
        "arithmetic": ORDER.replace("5976,45", "5976,46"),
        "current_fee": ORDER.replace("госпошлина", "госпошлина по настоящему заявлению"),
        "omitted": ORDER.replace("в размере", ", № Т-789 в размере"),
        "refused": ORDER.replace("обоснованным и подлежащим", "необоснованным и не подлежащим"),
        "wrong_list": ORDER.replace("договорам", "судебным приказам"),
        "extra_award": ORDER.replace(DETAILS, f". Включить также другое требование в сумме {AMOUNT}"),
        "unlabelled": ORDER.replace("в размере", "вместо"),
    }.get(mode, ORDER)
    data = answer(order)
    total = data["document_included_total"]
    text = "ОПРЕДЕЛИЛ:\n" + order
    if mode == "oversize":
        text += " " + "123 " * 12
    if mode == "incomplete":
        data["claims_complete"] = False
    elif mode == "unknown":
        total["scope"] = "unknown"
    elif mode == "wrong_quote":
        total["quote"] = "Итого присуждено " + AMOUNT
    elif mode == "request":
        text = order + "\nОПРЕДЕЛИЛ:\nВ удовлетворении требования отказать."
    elif mode == "component":
        total["amount"] = "41 798,37 руб."
    elif mode == "duplicate":
        data["claims"][1]["breakdown_quote"] = REFS[0]
    elif mode == "other_order":
        text += " Включить требование на сумму 20 руб. по иному договору."
    elif mode == "outside":
        total["quote"] = "Взыскать отдельно " + AMOUNT
        text += " " + total["quote"]
    elif mode == "row_amount":
        data["claims"][0]["included_total"] = {"value": AMOUNT, "quote": order}
    elif mode == "missing_total":
        data["document_included_total"] = None
    elif mode == "missing_ref":
        data["claims"][1]["breakdown_quote"] = ""
    elif mode == "other_quote":
        total["quote"] = "Первоначально запрошено " + AMOUNT
        text = total["quote"] + "\n" + text
    elif mode == "different_queues":
        data["claims"][1]["priority_queue"] = {"value": "2 очередь", "quote": "второй очереди"}
    setup_gateway(monkeypatch, data)
    fields = await service.extract_fields(text, load_profile("rtk3"))
    assert fields["total_claimed_amount"]["value"] is None
    assert review_requirement(1, profile_field_issues(fields, "rtk3"))[0]


async def test_disputed_joint_table(monkeypatch, tmp_path):
    data = answer()
    setup_gateway(monkeypatch, data)
    text = "ОПРЕДЕЛИЛ:\n" + ORDER + " Итого (руб.): 485650,71."
    returned, sent, stored = await worker_result(monkeypatch, tmp_path, text, "rtk3")
    for fields in (stored, returned["fields"], sent["fields"]):
        assert fields["total_claimed_amount"]["value"] is None
        assert fields["claims"]["evidence"]["document_included_total"] == data["document_included_total"]
    assert returned["human_review_required"] and sent["validation_status"] == "errors"


async def test_joint_list_continues_outside_quote(monkeypatch):
    order = (f"Включить в реестр по третьей очереди требование ООО «Пример» в размере {AMOUNT} "
             f"по кредитным договорам {', '.join(REFS)}")
    setup_gateway(monkeypatch, answer(order))
    text = "ОПРЕДЕЛИЛ:\n" + order + ", № 789 от 03.03.2022."
    fields = await service.extract_fields(text, load_profile("rtk3"))
    assert fields["total_claimed_amount"]["value"] is None
    assert review_requirement(1, profile_field_issues(fields, "rtk3"))[0]


@pytest.mark.parametrize("found", [True, False])
async def test_amount_must_be_in_source(found):
    from ocr_platform.services.rtk3_evidence import AwardSource, _amount_position

    text = "Задолженность 50 руб." if found else "Задолженность 150 руб."
    act = AwardSource(text + "\nОПРЕДЕЛИЛ:\nВключить требование.")
    position = _amount_position("50 руб.", "Задолженность 50 руб.", act=act)
    assert position == (len("задолженность") if found else None)
