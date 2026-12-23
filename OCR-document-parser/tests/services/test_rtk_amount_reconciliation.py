"""Ordinary RTK and tax petitions, from model transport through GET and webhook."""
import json
from decimal import Decimal
from pathlib import Path

import pytest
from test_profile_recovery import agent_transport
from test_rtk2_contract import worker_result
from test_rtk_identity import BANK, ORG, bank_row, response

from ocr_platform.services import extraction_agent, field_review, rtk_amounts, rtk_identity
from ocr_platform.services.rtk_amounts import claims_amount
from ocr_platform.services.validation_service import profile_field_issues, review_requirement

TAX = "Межрайонная инспекция Федеральной налоговой службы № 9 по Тестовой области"
PARTS = "1 000 руб. 10 коп. основного долга и 20,20 руб. пеней"


async def run(monkeypatch, tmp_path, body, amounts, printed=None, *, tax=False, count=1, complete=True,
              retry=False, quote=None, repeat_partial=False, heading="Ранее уплачено 900 руб.\nПРОСИМ СУД:",
              rejected_parts=None):
    name = TAX if tax else BANK
    text = (f"Кредитор: {name} ИНН {ORG}\nДело № А71-8761/2026\n{heading}\n"
            f"Включить в реестр {body}\nПриложения: копия чека на 50 руб.")
    amounts_data = dict(commitments_count=count, amounts=amounts, document_total=printed,
                        document_total_quote=quote, components_complete=complete)
    initial = vars(response(name, ORG).data)
    if retry:
        replies = [dict(initial, amounts=None),
                   dict(amounts_data, confidence=1, reasoning="По заявлению")]
    else:
        replies = [dict(initial, **amounts_data)]
        if repeat_partial:
            replies.append(dict(amounts_data, confidence=1, reasoning="Та же неполная разбивка"))
    calls = agent_transport(monkeypatch, replies)
    monkeypatch.setattr(rtk_identity, "dadata_party_suggestions", lambda *a, **k: [dict(bank_row(), value=name)])

    def judge(**kw):
        from test_bankruptcy_application_llm import jev_reply
        if "claims_amount" in kw["decisions_questions"]:
            assert rejected_parts is not None
            fields = kw["decisions_state"]["fields"]
            assert list(fields) == ["claims_amount"] and fields["claims_amount"]["value"] == rejected_parts
            return jev_reply(kw, 0)
        return jev_reply(kw, 1)

    monkeypatch.setattr(field_review, "request_decision", judge)
    returned, sent, stored = await worker_result(monkeypatch, tmp_path, text, "rtk")
    assert len(calls) == 1 + int(retry or repeat_partial)
    prompt = "\n".join(message["content"] for message in calls[0]["messages"] if message["role"] == "user")
    assert "только текущего требования" in prompt
    assert "НАИВЫСШИЙ приоритет" not in prompt and "схемы GroundsResult" not in prompt
    for request in calls:
        assert any("document_total" in message["content"] and "components_complete" in message["content"]
                   for message in request["messages"] if message["role"] == "user")
    info = stored["claims_amount"]
    assert info["value"] == sent["fields"]["claims_amount"]["value"] == returned["fields"]["claims_amount"]["value"]
    assert info["source"] == ("llm_claims_amount" if retry else "rtk_tax_combined" if tax else "rtk_combined")
    assert info.get("empty_field_retries", 0) == int(retry or repeat_partial)
    return returned, info


# Only OCR and the saved value were available on 11 December. Do not invent a model reply.
def test_queue_details_end_before_bank_contacts():
    text = ("Задолженность по обязательным платежам в сумме 83825,76 руб.: "
            "- во вторую очередь реестра требований кредиторов задолженность по обязательным "
            "платежам в размере 46050,53 руб. "
            "- в третью очередь реестра требований кредиторов задолженность по обязательным "
            "платежам в размере 37775,23 руб., в том числе: по налогу — 25815,00 руб., "
            "по нени - 11960,23 руб. Реквизиты для опнаты: Банк получателя: … телефон …, 706.39")
    _, values, totals, subtotals, breakdowns = rtk_amounts._source(text)
    assert list(totals.elements()) == [Decimal("83825.76")]
    assert sum(subtotals.elements()) == Decimal("83825.76")
    assert breakdowns == [(Decimal("37775.23"), [Decimal("25815.00"), Decimal("11960.23")])]
    assert Decimal("706.39") not in values


# Anonymized OCR and model replies from 23 December. The table precedes the request.
@pytest.mark.asyncio
async def test_partial_tax_queues_keep_grand_total(monkeypatch, tmp_path):
    quote = "задолженность в общей сумме 142 061,77 руб."
    body = (f"требований кредиторов требования ФНС России, {quote}, в том числе:\n"
            "- во вторую очередь реестра требований кредиторов задолженность в бюджет и "
            "внебюджетные фонды в размере 70 902,95 руб. (основной долг).\n"
            "- в третью очередь реестра требований кредиторов задолженность в бюджет и "
            "внебюджетные фонды в размере 71 158,82 руб., в том числе: основной "
            "долг – 8 674,00 руб., задолженность по пени – 59 234,82 руб.")
    result, info = await run(monkeypatch, tmp_path, body, [70902.95, 8674, 59234.82], 142061.77,
                             quote=quote, tax=True, complete=False,
                             heading="| 1 300,00 | Штрафы |\n| 1 950,00 | Штрафы |\nПРОСИТ:")
    assert info["value"] == info["document_total"] == "142061.77"
    assert result["human_review_required"] and result["validation_status"] == "errors"
    issue, = result["validation_issues"]
    assert issue["field_name"] == "claims_amount" and issue["message"] == info["amount_issue"]
    assert "Подытог очереди" in issue["message"]
    assert all(value in issue["message"] for value in ("142061.77", "138811.77", "3250.00"))


@pytest.mark.asyncio
async def test_complete_tax_queues_count_details_once(monkeypatch, tmp_path):
    quote = "задолженность в общей сумме 101 699,19 руб."
    body = (f"требований кредиторов требования ФНС России, {quote}, в том числе:\n"
            "- во вторую очередь реестра требований кредиторов задолженность в бюджет и "
            "внебюджетные фонды в размере 83990,66 руб. (основной долг).\n"
            "- в третью очередь реестра требований кредиторов задолженность в бюджет и "
            "внебюджетные фонды в размере 17708,53 руб., в том числе: основной долг – 337 руб., "
            "задолженность по пени – 12371,53 руб., задолженность по штрафам – 5000,00 руб.")
    result, info = await run(monkeypatch, tmp_path, body, [83990.66, 337, 12371.53, 5000], 101699.19,
                             quote=quote, tax=True, heading="в размере 84327,66 руб.\nПРОСИТ:")
    assert info["value"] == info["document_total"] == "101699.19"
    assert not result["human_review_required"] and result["validation_issues"] == []


@pytest.mark.asyncio
async def test_only_queue_repeats_petition_total(monkeypatch, tmp_path):
    quote = "задолженность по обязательным платежам в сумме 2056,73 руб."
    body = (f"{quote}: - в третью очередь в размере 2056,73 руб., в том числе: "
            "основной долг (налог) – 1970,00 руб., пени – 86,73 руб.")
    result, info = await run(monkeypatch, tmp_path, body, [1970, 86.73], 2056.73, quote=quote, tax=True)
    assert info["value"] == info["document_total"] == "2056.73"
    assert not result["human_review_required"] and result["validation_issues"] == []


@pytest.mark.asyncio
async def test_partial_contracts_exceed_quoted_request(monkeypatch, tmp_path):
    quote = "требования Товарищества собственников жилья в размере 166 564,53 рублей"
    result, info = await run(monkeypatch, tmp_path, quote, [4958.8, 300, 15548.12, 310.96, 97097.44,
                             1556.46, 46120.47, 791.81], 166564.53, quote=quote, complete=False, count=4)
    assert info["value"] == info["document_total"] == "166564.53"
    assert result["human_review_required"] and "119.53" in info["amount_issue"]


@pytest.mark.asyncio
async def test_rejected_components_preserve_quoted_request(monkeypatch, tmp_path):
    quote = "установленные судебным приказом в размере 933,5 руб."
    result, info = await run(monkeypatch, tmp_path, "требования, " + quote, [-1], 933.5,
                             quote=quote, complete=False, rejected_parts=[-1])
    assert info["value"] == info["document_total"] == "933.50"
    check = info["field_verifications"]["claims_amount"]
    assert check["value"] == [-1] and not check["accepted"]
    assert result["human_review_required"] and "неположительную" in info["amount_issue"]


@pytest.mark.asyncio
@pytest.mark.parametrize("tax", [False, True], ids=["normal", "tax"])
@pytest.mark.parametrize("case", ["computed", "matches", "cent", "missed", "total-only", "retry"])
async def test_worker(monkeypatch, tmp_path, tax, case):
    printed = None if case == "computed" else (1020.30 if case in {"matches", "total-only"} else 1020.31)
    amounts = None if case == "total-only" else [1000.10, 20.20]
    body = PARTS if printed is None else f"требование в размере {printed:.2f} руб."
    if printed and amounts:
        body += ", в том числе " + PARTS
    result, info = await run(monkeypatch, tmp_path, body, amounts, None if case == "missed" else printed,
                             tax=tax, retry=case == "retry", complete=bool(amounts))
    assert info["value"] == "1020.30"
    if case in {"computed", "matches", "total-only"}:
        assert result["validation_issues"] == []
        assert result["validation_status"] == "ok" and not result["human_review_required"]
    else:
        assert result["human_review_required"] and result["validation_status"] == "errors"
        issue, = result["validation_issues"]
        assert issue["field_name"] == "claims_amount"
        assert "1020.30" in issue["message"] and "1020.31" in issue["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["partial", "dropped", "invented", "foreign", "repeat", "contracts"])
async def test_unreliable(monkeypatch, tmp_path, case):
    body = PARTS
    amounts = [1000.1, 20.2]
    if case == "dropped":
        body += " и 4 руб. штрафа"
    if case == "repeat":
        amounts.append(20.2)
    if case == "invented":
        amounts[0] = 1001.1
    result, _ = await run(monkeypatch, tmp_path, body, amounts, 900 if case == "foreign" else None,
                          count=3 if case == "contracts" else 1, complete=case != "partial")
    assert result["human_review_required"]
    assert any(i["field_name"] == "claims_amount" for i in result["validation_issues"])


# Anonymized petition excerpts. Preserve the monetary roles and the model's list of components.
@pytest.mark.parametrize("text,amounts,total", [
    pytest.param(
        "в размере 120 руб. из которых: сумма основного долга 100 руб., "
        "задолженность по процентам 20 руб., судебные расходы в размере 0 руб.",
        [100, 20], 120, id="zero-expense-omitted",
    ),
    pytest.param(
        "п. 2 ст. 213.8, п. 3 ст. 213.27 Федерального закона от 26.10.2002 № 127-ФЗ … "
        "о взыскании задолженности в общей сумме 150 руб., из которых: "
        "- задолженность по просроченному основному долгу – 100 руб. "
        "- задолженность по просроченным процентам – 20 руб. "
        "- задолженность по комиссии за … – 15 руб. "
        "- задолженность по неустойкам (штрафам, пеням) – 10 руб. "
        "- сумма госпошлины – 5 руб.",
        [100, 20, 15, 10, 5], 150, id="legal-citation-is-not-money",
    ),
])
def test_confirmed_petition_breakdown(text, amounts, total):
    data = extraction_agent.ClaimsAmountResult(
        commitments_count=1, amounts=amounts, components_complete=True, document_total=total,
        confidence=1, reasoning="По заявлению",
    )
    info = claims_amount(data, text, "llm_claims_amount")
    assert info["value"] == info["document_total"] == f"{total:.2f}"
    assert "amount_issue" not in info
    assert not profile_field_issues({"claims_amount": info}, "rtk")


def test_agreement_subtotals_are_not_competing_grand_totals():
    text = ("по Соглашению № 1 от 01.02.2020 г. … 100 руб., из которых: "
            "основной долг 90 руб., проценты 11 руб.; "
            "по Соглашению № 2 от 01.03.2020 г. … 50 руб., из которых: "
            "основной долг 45 руб., проценты 5,01 руб. Общая сумма требований 150 руб.")
    data = extraction_agent.ClaimsAmountResult(
        commitments_count=2, amounts=[100, 50], components_complete=True, document_total=150,
        confidence=1, reasoning="По соглашениям",
    )
    info = claims_amount(data, text, "llm_claims_amount")
    assert info["value"] == "150.00"
    assert "подытог" in info["amount_issue"] and "противоречивые итоги" not in info["amount_issue"]
    issues = profile_field_issues({"claims_amount": info}, "rtk")
    assert review_requirement(1, issues) == (True, "rtk_amount_requires_review")


@pytest.mark.asyncio
@pytest.mark.parametrize("tax", [False, True])
async def test_history_only(monkeypatch, tmp_path, tax):
    result, info = await run(monkeypatch, tmp_path, "задолженность.", [900], tax=tax)
    assert info["amount_issue"]
    assert result["human_review_required"] and result["human_review_reason"] == "rtk_amount_requires_review"


@pytest.mark.asyncio
@pytest.mark.parametrize("tax", [False, True])
async def test_quote_includes_request_heading(monkeypatch, tmp_path, tax):
    body = "требование в размере 100 руб."
    quote = "ПРОСИМ СУД:\nВключить в реестр " + body
    result, info = await run(monkeypatch, tmp_path, body, None, 100, tax=tax, complete=False, quote=quote)
    assert info["value"] == info["document_total"] == "100.00"
    assert not result["human_review_required"] and not result["validation_issues"]


@pytest.mark.asyncio
async def test_contract_number_is_not_rubles(monkeypatch, tmp_path):
    body = "100 руб. по договору № 1, 50 руб. по договору № 2"
    result, info = await run(monkeypatch, tmp_path, body, [100, 1.50], count=2)
    assert result["human_review_required"] and info["amount_issue"]


@pytest.mark.asyncio
async def test_parts_before_only_first_contract(monkeypatch, tmp_path):
    body = "100 руб. основного долга и 20 руб. процентов по договору № 1, по договору № 2 сумма не указана."
    result, info = await run(monkeypatch, tmp_path, body, [100, 20], count=2)
    assert info["value"] == "120.00" and info["amount_issue"]
    assert result["human_review_required"] and result["validation_status"] == "errors"


@pytest.mark.asyncio
async def test_parts_after_leading_amount(monkeypatch, tmp_path):
    body = ("100 руб. по договору № 1, в том числе 60 руб. основного долга и 40 руб. процентов. "
            "По договору № 2 сумма не указана.")
    result, info = await run(monkeypatch, tmp_path, body, [100, 60, 40], count=2)
    assert result["human_review_required"] and info["amount_issue"]


@pytest.mark.asyncio
async def test_two_parts_and_grand_total(monkeypatch, tmp_path):
    body = "по договору № 1 долг 100 руб. и проценты 20 руб., по договору № 2 сумма не указана. Итого 120 руб."
    result, info = await run(monkeypatch, tmp_path, body, [100, 20], 120, count=2)
    assert info["value"] == info["document_total"] == "120.00"
    assert info["amount_issue"] and result["human_review_required"]


@pytest.mark.asyncio
@pytest.mark.parametrize("included,total", [(False, 150), (True, 150), (True, 150.01)], ids=["separate", "mixed", "cent"])
async def test_total_and_contract_breakdown(monkeypatch, tmp_path, included, total):
    body = (f"требование в размере {total} руб., в том числе по договору № 1 — 100 руб., "
            "по договору № 2 — 50 руб.")
    parts = [total, 100, 50] if included else [100, 50]
    result, info = await run(monkeypatch, tmp_path, body, parts, None if included else total, count=2)
    assert info["value"] == "150.00" and info["document_total"] == f"{total:.2f}"
    assert result["human_review_required"] is (total != 150)


@pytest.mark.asyncio
async def test_grand_total_before_contracts(monkeypatch, tmp_path):
    body = "общая сумма требований 150 руб., по договору № 1 долг 100 руб., по договору № 2 долг 50 руб."
    result, info = await run(monkeypatch, tmp_path, body, [100, 50], 150, count=2)
    assert info["value"] == info["document_total"] == "150.00"
    assert not result["human_review_required"]


@pytest.mark.asyncio
async def test_subset_without_declared_total(monkeypatch, tmp_path):
    body = "по договорам № 1 и № 2 в общей сумме 100 руб., по договору № 3 сумма не указана."
    result, info = await run(monkeypatch, tmp_path, body, [100], count=3)
    assert result["human_review_required"] and result["validation_status"] == "errors"
    assert info["amount_issue"] and info.get("document_total") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("tax", [False, True])
async def test_joint_with_repeated_numbers(monkeypatch, tmp_path, tax):
    body = ("по договорам № 1 и № 2 в общей сумме 150 руб., в том числе "
            "по договору № 1 — 100 руб., по договору № 2 — 50 руб.")
    result, info = await run(monkeypatch, tmp_path, body, [100, 50], 150, count=2, tax=tax)
    assert info["value"] == info["document_total"] == "150.00"
    assert not result["human_review_required"] and not result["validation_issues"]


@pytest.mark.asyncio
@pytest.mark.parametrize("heading", ["по договорам № 1 и № 2", "по договору № 1 и по договору № 2"], ids=["plural", "single"])
async def test_joint_with_subtotals(monkeypatch, tmp_path, heading):
    body = (heading + " в общей сумме 150 руб., в том числе "
            "по договору № 1 всего 100 руб., по договору № 2 всего 50 руб.")
    result, info = await run(monkeypatch, tmp_path, body, [100, 50], 150, count=2)
    assert info["value"] == info["document_total"] == "150.00"
    assert not result["human_review_required"] and not result["validation_issues"]


@pytest.mark.asyncio
async def test_joint_with_incomplete_rows(monkeypatch, tmp_path):
    body = ("по договорам № 1 и № 2 в общей сумме 150 руб., в том числе "
            "по договору № 1 долг 100 руб. и проценты 50 руб., по договору № 2 сумма не указана.")
    result, info = await run(monkeypatch, tmp_path, body, [100, 50], 150, count=2)
    assert info["value"] == "150.00" and info["amount_issue"]
    assert result["human_review_required"] and result["validation_status"] == "errors"


@pytest.mark.asyncio
async def test_contract_count_is_not_currency(monkeypatch, tmp_path):
    body = "по договору № 1 — 100 руб., по договору № 2 — 50 руб. Всего 2 договора."
    result, info = await run(monkeypatch, tmp_path, body, [100, 50], count=2)
    assert info["value"] == "150.00" and info.get("document_total") is None
    assert not result["human_review_required"] and not result["validation_issues"]


@pytest.mark.asyncio
@pytest.mark.parametrize("tax", [False, True])
@pytest.mark.parametrize("total", [150, 151])
async def test_total_before_leading_parts(monkeypatch, tmp_path, tax, total):
    body = f"требование в размере {total} руб., в том числе 100 руб. по договору № 1 и 50 руб. по договору № 2"
    result, info = await run(monkeypatch, tmp_path, body, [100, 50], total, count=2, tax=tax)
    assert info["value"] == "150.00" and info["document_total"] == f"{total}.00"
    assert result["human_review_required"] is (total != 150)
    assert bool(result["validation_issues"]) is (total != 150)


@pytest.mark.asyncio
@pytest.mark.parametrize("included", [False, True])
async def test_tabular_penalty(monkeypatch, tmp_path, included):
    body = "основной долг 100 руб. Штраф (руб.): 50,00."
    result, info = await run(monkeypatch, tmp_path, body, [100, 50] if included else [100])
    assert info["value"] == ("150.00" if included else "100.00")
    assert result["human_review_required"] is not included
    assert bool(result["validation_issues"]) is not included


@pytest.mark.asyncio
async def test_case_number_is_not_a_contract(monkeypatch, tmp_path):
    body = "по делу № А71-8761/2026 по договорам № 1 и № 2 в общей сумме 100 руб."
    result, info = await run(monkeypatch, tmp_path, body, None, 100, count=2, complete=False, quote=body)
    assert info["value"] == "100.00" and not result["human_review_required"]


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["", " по договорам № 1 и № 2"], ids=["plain", "list"])
async def test_amount_before_list(monkeypatch, tmp_path, suffix):
    body = "требования на общую сумму 100 руб." + suffix
    result, info = await run(monkeypatch, tmp_path, body, None, 100, count=2, complete=False, quote=body)
    assert info["value"] == info["document_total"] == "100.00"
    assert not result["human_review_required"] and not result["validation_issues"]


@pytest.mark.asyncio
@pytest.mark.parametrize("tax", [False, True])
async def test_local_principal_total(monkeypatch, tmp_path, tax):
    body = "основной долг (всего 100 руб.), проценты 20 руб."
    result, info = await run(monkeypatch, tmp_path, body, [100, 20], tax=tax)
    assert info["value"] == "120.00" and info.get("document_total") is None
    assert not result["human_review_required"] and not result["validation_issues"]


@pytest.mark.asyncio
async def test_amount_before_subset(monkeypatch, tmp_path):
    quote = "на общую сумму 100 руб. по договорам № 1 и № 2"
    body = "требования " + quote + ", по договору № 3 сумма не указана."
    result, info = await run(monkeypatch, tmp_path, body, None, 100, count=3, complete=False, quote=quote,
                             repeat_partial=True)
    assert result["human_review_required"] and result["validation_status"] == "errors"
    assert info["value"] is None and info["amount_issue"]


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [2, 3])
async def test_joint_is_only_subset(monkeypatch, tmp_path, count):
    quote = "по договорам № 1 и № 2 в размере 100 руб."
    body = quote + ", по договору № 3 сумма не указана."
    result, info = await run(monkeypatch, tmp_path, body, None, 100, count=count, complete=False, quote=quote,
                             repeat_partial=True)
    assert result["human_review_required"] and result["validation_status"] == "errors"
    assert info["value"] is None and info["amount_issue"]


@pytest.mark.asyncio
async def test_multiple_parts_before_each_contract(monkeypatch, tmp_path):
    body = ("100 руб. основного долга и 20 руб. процентов по договору № 1, "
            "50 руб. основного долга и 5 руб. процентов по договору № 2")
    result, info = await run(monkeypatch, tmp_path, body, [100, 20, 50, 5], count=2)
    assert info["value"] == "175.00"
    assert not result["human_review_required"] and not result["validation_issues"]


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["долг", "в размере"], ids=["debt", "amount"])
async def test_mixed_contract_wording(monkeypatch, tmp_path, label):
    body = f"100 руб. по договору № 1, по договору № 2 {label} 50 руб."
    result, info = await run(monkeypatch, tmp_path, body, [100, 50], count=2)
    assert info["value"] == "150.00" and not result["human_review_required"]
    assert not result["validation_issues"]


@pytest.mark.asyncio
async def test_mixed_contract_order(monkeypatch, tmp_path):
    body = "100 руб. по договору № 1, по договору № 2 — 50 руб."
    result, info = await run(monkeypatch, tmp_path, body, [100, 50], count=2)
    assert info["value"] == "150.00" and not result["human_review_required"]
    assert not result["validation_issues"]


@pytest.mark.asyncio
@pytest.mark.parametrize("total", [120, 121])
async def test_table_integer(monkeypatch, tmp_path, total):
    body = f"долг 100 руб., проценты 20 руб. Итого (руб.): {total}"
    result, info = await run(monkeypatch, tmp_path, body, [100, 20])
    assert info["value"] == "120.00" and info["document_total"] == f"{total}.00"
    assert result["human_review_required"] is (total != 120)


@pytest.mark.asyncio
async def test_amount_before_contract(monkeypatch, tmp_path):
    body = "100 руб. по договору № 1, 50 руб. по договору № 2"
    result, info = await run(monkeypatch, tmp_path, body, [100, 50], count=2)
    assert info["value"] == "150.00" and not result["human_review_required"]
    assert not result["validation_issues"]


@pytest.mark.asyncio
async def test_total_after_incomplete_contract(monkeypatch, tmp_path):
    body = "по договору № 1 — 100 руб., по договору № 2 сумма не указана. Итого 100 руб."
    result, info = await run(monkeypatch, tmp_path, body, [100], 100, count=2, complete=False)
    assert info["value"] == info["document_total"] == "100.00"
    assert result["human_review_required"] and info["amount_issue"]


@pytest.mark.asyncio
@pytest.mark.parametrize("heading", ["по договору № 1 и по договору № 2 в общей сумме",
                                     "по договорам № 1 и № 2 в размере"], ids=["single", "plural"])
async def test_joint_petition_total(monkeypatch, tmp_path, heading):
    body = heading + " 100 руб."
    result, info = await run(monkeypatch, tmp_path, body, None, 100, count=2, complete=False, quote=body)
    assert info["value"] == info["document_total"] == "100.00"
    assert not result["human_review_required"] and not result["validation_issues"]


@pytest.mark.asyncio
async def test_two_parts_of_first_contract(monkeypatch, tmp_path):
    body = "по договору № 1 долг 100 руб. и проценты 20 руб., по договору № 2 сумма не указана."
    result, info = await run(monkeypatch, tmp_path, body, [100, 20], count=2)
    assert info["value"] == "120.00" and info["amount_issue"]
    assert result["human_review_required"] and result["validation_status"] == "errors"


@pytest.mark.asyncio
@pytest.mark.parametrize("with_parts", [False, True])
async def test_unlabelled_contract_is_not_document_total(monkeypatch, tmp_path, with_parts):
    quote = "по договору № 1 — 100 руб."
    result, info = await run(monkeypatch, tmp_path, quote + ", по договору № 2 сумма не указана.",
                             [100] if with_parts else None, 100, count=2, complete=False, quote=quote,
                             repeat_partial=not with_parts)
    assert result["human_review_required"] and result["validation_status"] == "errors"
    assert info["value"] == ("100.00" if with_parts else None)
    assert "не подтверждён" in info["amount_issue"] and info.get("document_total") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("with_parts", [False, True])
async def test_local_amount_is_not_document_total(monkeypatch, tmp_path, with_parts):
    quote = "по договору № 1 всего 100 руб."
    body = quote + ", по договору № 2 сумма не указана."
    result, info = await run(monkeypatch, tmp_path, body, [100] if with_parts else None, 100,
                             count=2, complete=False, quote=quote, repeat_partial=not with_parts)
    assert result["human_review_required"] and result["validation_status"] == "errors"
    assert info["value"] == ("100.00" if with_parts else None)
    assert "не подтверждён" in info["amount_issue"]
    assert info.get("document_total") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("heading", ["сумма требований", "от 01.01.2020 всего"], ids=["local", "dated"])
async def test_partial_contracts(monkeypatch, tmp_path, heading):
    body = f"по договору № 1 {heading} 100 руб., по договору № 2 сумма не указана."
    result, info = await run(monkeypatch, tmp_path, body, [100], count=2, complete=False)
    assert info["value"] == "100.00" and info.get("document_total") is None
    assert info["amount_issue"] and result["human_review_required"]


@pytest.mark.asyncio
@pytest.mark.parametrize("total,complete", [(100, True), (100.01, True), (100, False)],
                         ids=["match", "cent", "incomplete"])
async def test_single_component_with_total(monkeypatch, tmp_path, total, complete):
    body = f"основной долг 100 руб. Итого {total} руб."
    result, info = await run(monkeypatch, tmp_path, body, [100], total, complete=complete)
    assert info["value"] == "100.00" and info["document_total"] == f"{total:.2f}"
    assert result["human_review_required"] is (total != 100 or not complete)
    assert bool(result["validation_issues"]) is result["human_review_required"]


@pytest.mark.asyncio
@pytest.mark.parametrize("body,parts", [
    ("общая сумма основного долга 100 руб. и проценты 100 руб.", [100, 100]),
    ("общая сумма основного долга 100 руб., проценты 70 руб. и пени 30 руб.", [100, 70, 30]),
    ("основной долг 100 руб., всего процентов 70 руб. и пени 30 руб. Итого 200 руб.", [100, 70, 30]),
], ids=["equal", "different", "with-total"])
async def test_component_label(monkeypatch, tmp_path, body, parts):
    result, info = await run(monkeypatch, tmp_path, body, parts)
    assert info["value"] == "200.00"
    assert info.get("document_total") == ("200.00" if "Итого" in body else None)
    assert result["validation_issues"] == [] and not result["human_review_required"]


@pytest.mark.asyncio
@pytest.mark.parametrize("label,total", [("Итог", 120), ("Общий итог", 121), ("Итоговая сумма", 121)],
                         ids=["match", "conflict", "summary"])
async def test_final_label(monkeypatch, tmp_path, label, total):
    body = f"основной долг 100 руб., проценты 20 руб. {label} {total} руб."
    result, info = await run(monkeypatch, tmp_path, body, [100, 20, total])
    assert info["value"] == "120.00" and info["document_total"] == f"{total}.00"
    assert result["human_review_required"] is (total != 120)


@pytest.mark.asyncio
@pytest.mark.parametrize("tax", [False, True])
@pytest.mark.parametrize("mixed", [False, True])
async def test_separate_recovery(monkeypatch, tmp_path, mixed, tax):
    body = "100 руб. основного долга и 20 руб. процентов. Отдельно взыскать 500 руб. расходов на уплату госпошлины."
    result, info = await run(monkeypatch, tmp_path, body, [100, 20, 500] if mixed else [100, 20], tax=tax)
    assert result["human_review_required"] is mixed
    assert bool(info.get("amount_issue")) is mixed
    if not mixed:
        assert info["value"] == "120.00"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["equal", "missing", "parentheses", "itemized", "conflict", "grand", "bad-grand",
                                  "no-amount", "partial", "ambiguous"])
async def test_contract_subtotals(monkeypatch, tmp_path, case):
    body = "по договору № 1 всего 100 руб., по договору № 2 всего 100 руб."
    amounts = [100, 100]
    if case == "missing":
        amounts = [100]
    elif case == "no-amount":
        body = "по договору № 1 сумма не указана, по договору № 2 всего 100 руб."
    elif case == "partial":
        body = "по договору № 1 долг 100 руб., по договору № 2 всего 100 руб."
    elif case == "ambiguous":
        body = "по договору № 1 всего 100 руб., в том числе не указано, по договору № 2 всего 100 руб."
    elif case not in {"equal", "missing"}:
        body = ("по договору № 1 — 100 руб., в том числе 90 руб. долга и 10 руб. процентов, "
                "по договору № 2 — 50 руб., в том числе 45 руб. долга и 5 руб. процентов")
        amounts = [100, 50]
        if case == "parentheses":
            body = body.replace(", в том числе ", " (").replace("процентов", "процентов)")
        if case == "conflict":
            body = body.replace("45 руб.", "45,01 руб.")
        if case in {"grand", "bad-grand"}:
            body += ". Итого " + ("150" if case == "grand" else "150,01") + " руб."
    result, info = await run(monkeypatch, tmp_path, body, amounts, count=2, complete=case != "missing")
    assert info["value"] == f"{sum(amounts):.2f}"
    review = case in {"missing", "conflict", "bad-grand", "no-amount", "ambiguous"}
    assert result["human_review_required"] is review
    assert bool(info.get("amount_issue")) is review
    if case in {"grand", "bad-grand"}:
        assert info["document_total"] == ("150.00" if case == "grand" else "150.01")


@pytest.mark.asyncio
@pytest.mark.parametrize("total", [120, 121])
async def test_colon_breakdown(monkeypatch, tmp_path, total):
    body = f"требование на сумму {total} руб.: 100 руб. основного долга и 20 руб. процентов"
    result, info = await run(monkeypatch, tmp_path, body, [total, 100, 20])
    assert info["value"] == "120.00" and info["document_total"] == f"{total}.00"
    assert result["human_review_required"] is (total != 120)


@pytest.mark.asyncio
@pytest.mark.parametrize("total", [120, 121])
async def test_parentheses(monkeypatch, tmp_path, total):
    body = f"требование в размере {total} руб. (100 руб. основного долга и 20 руб. процентов)"
    result, info = await run(monkeypatch, tmp_path, body, [total, 100, 20])
    assert info["value"] == "120.00" and info["document_total"] == f"{total}.00"
    assert result["human_review_required"] is (total != 120)


@pytest.mark.asyncio
@pytest.mark.parametrize("total,marker,include", [(120, "в т.ч.", True), (121, "в т. ч.", True),
                                                   (121, "в т.ч.", False), (120, "из которой", False),
                                                   (121, "а именно:", True), (120, "из расчёта:", True)],
                         ids=["match", "mismatch", "omitted", "relative", "namely", "based-on"])
async def test_abbreviated_breakdown(monkeypatch, tmp_path, total, marker, include):
    body = f"требование на сумму {total} руб., {marker} 100 руб. основного долга и 20 руб. процентов"
    result, info = await run(monkeypatch, tmp_path, body, [total, 100, 20] if include else [100, 20])
    assert info["value"] == "120.00" and info["document_total"] == f"{total}.00"
    assert result["human_review_required"] is (total != 120)
    if total != 120:
        assert "121.00" in info["amount_issue"]


@pytest.mark.parametrize("text", ["Включить долг в реестр.", "Ранее уплачено 900 руб.",
                                  "Общая сумма требований 910 руб. ПРОШУ включить 900 руб. Итого 900 руб."],
                         ids=["missing", "paid", "conflict"])
def test_missing_source(text):
    data = extraction_agent.ClaimsAmountResult(commitments_count=1, amounts=[900], confidence=1, reasoning="test")
    info = claims_amount(data, text, "llm_claims_amount")
    assert info["amount_issue"]
    assert review_requirement(1, profile_field_issues({"claims_amount": info}, "rtk")) == (
        True, "rtk_amount_requires_review")


def test_excessive_digit_groups():
    text = "123 " * 10000 + "ПРОШУ включить 900 руб."
    data = extraction_agent.ClaimsAmountResult(commitments_count=1, amounts=[900], confidence=1, reasoning="test")
    info = claims_amount(data, text, "llm_claims_amount")
    assert "однозначно прочесть" in info["amount_issue"]
    assert review_requirement(1, profile_field_issues({"claims_amount": info}, "rtk"))[0]


def test_historical_result():
    fields = {"claims_amount": {"value": "100.00", "source": "rtk_combined"}}
    assert review_requirement(1, profile_field_issues(fields, "rtk")) == (False, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("succeeds", [True, False])
async def test_amount_transport_budget(monkeypatch, succeeds):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    data = extraction_agent.ClaimsAmountResult(commitments_count=1, amounts=[500],
                                               components_complete=True, confidence=1, reasoning="test")
    provider = AsyncMock(side_effect=[TimeoutError(), TimeoutError(),
                                      SimpleNamespace(data=data) if succeeds else TimeoutError("timeout")])
    delay = AsyncMock()
    monkeypatch.setattr(extraction_agent.asyncio, "sleep", delay)
    monkeypatch.setattr(extraction_agent.agent_claims_amount, "run", provider)
    result = await extraction_agent._run_agent_extraction_impl(
        "ПРОШУ включить долг 500 руб.", {"claims_amount": {"extraction_method": "llm_claims_amount",
                                                           "required": True}}, profile_id="rtk",
    )
    assert provider.await_count == 3
    delay.assert_awaited_once_with(15)
    assert result["claims_amount"]["value"] == ("500.00" if succeeds else None)
    if not succeeds:
        assert result["claims_amount"]["reasoning"] == "timeout"


def test_ground_instructions_match_individual_and_combined_schemas():
    from ocr_platform.orchestration.router import load_profile

    instruction = load_profile("rtk")["fields"]["grounds"]["prompt_instruction"]
    assert "только текущего требования" in instruction and "GroundsResult" not in instruction
    assert "grounds" in extraction_agent.GroundsResult.model_fields
    assert {"confidence", "reasoning"} <= set(extraction_agent.GroundsResult.model_fields)
    for model in (extraction_agent.RtkCombinedResult, extraction_agent.RtkTaxCombinedResult):
        assert {"grounds", "grounds_confidence", "grounds_reasoning"} <= set(model.model_fields)


@pytest.mark.asyncio
async def test_non_model_method_keeps_retained_fields(monkeypatch):
    from unittest.mock import AsyncMock

    provider = AsyncMock()
    monkeypatch.setattr(extraction_agent.agent_claims_amount, "run", provider)
    retained = {"creditor": {"value": BANK}}
    result = await extraction_agent._run_agent_extraction_impl(
        "Текст", {"claims_amount": {"extraction_method": "disabled"}}, retained_fields=retained,
    )
    assert result == retained
    provider.assert_not_awaited()


def test_doubled_ruble_unit():
    text = "ПРОШУ включить 100 руб. основного долга и 12 руб. 30 руб. — проценты."
    data = extraction_agent.ClaimsAmountResult(
        commitments_count=1, amounts=[100, 12.30], components_complete=True, confidence=1, reasoning="test",
    )
    info = claims_amount(data, text, "llm_claims_amount")
    issues = profile_field_issues({"claims_amount": info}, "rtk")
    assert review_requirement(1, issues) == (True, "rtk_amount_requires_review")
    assert "однозначно прочесть" in issues[0].message


@pytest.mark.parametrize("model", [
    extraction_agent.ClaimsAmountResult, extraction_agent.RtkCombinedResult, extraction_agent.RtkTaxCombinedResult,
])
def test_schema(model):
    schema = Path(extraction_agent.__file__).parents[1] / "config/pipelines/schemas/rtk" / (model.__name__ + ".json")
    assert json.loads(schema.read_bytes()) == model.model_json_schema()


@pytest.mark.parametrize("case", [
    "equal", "mixed", "quote", "bad-quote", "prefix", "conflict", "total-instead", "fraction", "decimal",
    "distinct", "missing-total", "legacy-total", "zero", "invalid",
    "prefix-short", "prefix-register",
])
def test_evidence(case):
    text = "ПРОШУ включить по договору № 1 долг 50 руб., по договору № 2 долг 50 руб."
    amounts = [50, 50]
    total = quote = None
    expected = "100.00"
    if case == "mixed":
        text += " Итого 100 руб."
        amounts.append(100)
        total = 100
    elif case in {"quote", "bad-quote", "missing-total"}:
        text += " Общая сумма требований 100 рублей."
        total = 100
        quote = {"quote": "Общая сумма требований 100 рублей", "bad-quote": "100 руб. пеней",
                 "missing-total": "50 руб."}[case]
    elif case == "prefix":
        text = "Общая сумма требований составляет 100,01 руб. " + text
    elif case == "prefix-short":
        text = "Сумма требований составляет 100,01 руб. " + text
    elif case == "prefix-register":
        text = "Общая сумма требований к включению в реестр: 100,01 руб. " + text
    elif case == "conflict":
        text += " Итого 100 руб. Всего 110 руб."
    elif case == "total-instead":
        text += " Итого 100 руб."
        amounts = [100]
    elif case == "fraction":
        amounts = [50.001, 50]
        expected = None
    elif case == "decimal":
        text = "ПРОШУ включить 0,10 ₽ и 0,20 ₽. Всего 0,30 ₽."
        amounts = [0.1, 0.2]
        expected = "0.30"
    elif case == "distinct":
        text = "ПРОШУ включить 30 руб. по кредиту №1 и 70 руб. по кредиту №2. ИТОГО 100 руб."
        amounts = [30, 70]
    elif case == "legacy-total":
        text = "ПРОШУ включить на общую сумму 100 руб."
        amounts = [100]
    elif case == "zero":
        amounts = [0, 0]
        expected = None
    elif case == "invalid":
        amounts = None
        total = 120
        expected = None
    data = extraction_agent.ClaimsAmountResult(
        commitments_count=2, amounts=amounts, components_complete=True, document_total=total,
        document_total_quote=quote, confidence=1, reasoning="test",
    )
    info = claims_amount(data, text, "llm_claims_amount")
    assert info["value"] == expected
    if expected is None:
        assert info["incomplete_components"]
    fields = {"claims_amount": info}
    issues = profile_field_issues(fields, "rtk")
    bad = case in {"bad-quote", "missing-total", "prefix", "prefix-short", "prefix-register", "conflict", "total-instead", "fraction", "zero", "invalid"}
    assert review_requirement(1, issues)[0] is bad
    if case in {"prefix", "prefix-short", "prefix-register"}:
        assert "100.01" in issues[0].message
    if case == "mixed":
        assert info["document_total"] == "100.00"
