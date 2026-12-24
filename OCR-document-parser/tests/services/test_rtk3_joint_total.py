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
        row.update(breakdown_quote=ref, components_complete=False,
                   included_total={"value": None, "quote": ""}, total_scope="unknown")
        rows.append(row)
    return {"claims_complete": True, "claims": rows, "uncertainty": "Суммы по договорам не выделены.",
            "amount_allocation": "shared", "amount_allocation_quote": order,
            "document_included_total": {"amount": AMOUNT, "scope": "with_duty", "quote": order}}


def setup_gateway(monkeypatch, data):
    calls = []

    def gateway(**kwargs):
        calls.append(kwargs["request_type"])
        if kwargs["request_type"] == "rtk3_components":
            assert "единую сумму по нескольким договорам" in kwargs["system_prompt"]
            assert "claims_complete=true" in kwargs["system_prompt"]
            assert "Суммы по договорам не выделены." in kwargs["system_prompt"]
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
    assert not any(i["field_name"].startswith("claims") for i in sent["validation_issues"])


@pytest.mark.parametrize("mode", ["shared", "unavailable", "common", "individual"])
async def test_unbound_joint_rows(monkeypatch, tmp_path, mode):
    data = answer()
    for row in data["claims"]:
        row.update(contract=None, breakdown_quote="")
    data["amount_allocation"] = "shared" if mode == "shared" else "unknown"
    calls = setup_gateway(monkeypatch, data)
    gateway = service.call_llm_json_with_fallback
    checks = []

    def respond(**kwargs):
        if kwargs["task_name"] == "rtk3_contract_verification":
            checks.append(kwargs["decisions_state"]["fields"]["numbers"])
            if mode != "unavailable":
                return SimpleNamespace(parsed={"answers": {k: {"type": "noul", "noul": .95 if k == mode else .05}
                                                           for k in kwargs["decisions_questions"]}})
        return gateway(**kwargs)

    monkeypatch.setattr(service, "call_llm_json_with_fallback", respond)
    returned, sent, stored = await worker_result(monkeypatch, tmp_path, "ОПРЕДЕЛИЛ:\n" + ORDER, "rtk3")
    assert checks == [["Т-123", "456"]] * {"shared": 0, "unavailable": 2, "common": 1, "individual": 1}[mode]
    assert "rtk3_principal_retry" not in calls and "rtk3_money_clarification" not in calls
    assert "не сопоставлены" in stored["claims"]["validation_issue"]
    if mode == "individual":
        assert "Индивидуальные суммы" in stored["claims"]["validation_issue"]
    if mode == "unavailable":
        assert "JEV недоступен" in stored["claims"]["validation_issue"]
    for result in (returned, sent):
        assert result["human_review_required"] and any(i["field_name"] == "claims" for i in result["validation_issues"])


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


DEBT = "120 000,00 рублей"
JOINT = (
    f"Включить требование ООО «Пример» по кредитным договорам {', '.join(REFS)} в сумме {DEBT}, "
    "из которых: 100 000 руб. – основной долг, 15 000 руб. – проценты, 5 000 руб. – неустойка "
    "в третью очередь реестра требований кредиторов должника."
)
NOTICE = (" В соответствии с пунктом 3 статьи 137 требования в части неустойки учесть отдельно "
          "в реестре после погашения основной суммы задолженности.")
EXPENSE = ("Судебные расходы по уплате государственной пошлины в размере 5 000 руб., подлежащие "
           "взысканию с должника в пользу ООО «Пример», учитываются в реестре согласно пункту 3 статьи 137.")
RECOVERY = "Взыскать с должника в пользу ООО «Пример» госпошлину в размере 5 000 руб."


def joint_answer(order=JOINT):
    data = answer(order)
    for row in data["claims"]:
        row["priority_queue"]["quote"] = "третью очередь"
    data["document_included_total"].update(amount=DEBT, scope="without_duty", quote=f"в сумме {DEBT}")
    return data


@pytest.mark.parametrize("fee", [
    NOTICE + " " + EXPENSE, " 2. " + RECOVERY,
    " Взыскать с должника в доход федерального бюджета 5 000 руб. государственной пошлины.",
    " Взыскать с должника государственную пошлину в размере 5 000 рублей в доход федерального бюджета.",
    " Взыскать с должника госпошлину в размере 5 000 руб. Определение может быть обжаловано.",
    NOTICE.replace("в части неустойки", "об установлении штрафных санкций").replace(
        "в реестре после", "в реестре требований кредиторов, как подлежащие удовлетворению после").replace(
        "задолженности.", "задолженности и причитающихся процентов.") + " " + EXPENSE.replace(
        "должника", "Тестова Ивана Петровича").replace(
        "ООО «Пример»", "ПАО Пример").replace(
        "согласно пункту 3 статьи 137.", "требований кредиторов применительно к пункту 3 статьи 137 "
        "Федерального закона от 26.10.2002 № 127-ФЗ «О несостоятельности (банкротстве)». "
        "Заявление о составлении мотивированного определения может быть подано в суд."),
], ids=["expenses", "recover", "budget", "recipient_after", "appeal", "named"])
async def test_separate_duty_worker(monkeypatch, tmp_path, fee):
    data = joint_answer()
    calls = setup_gateway(monkeypatch, data)
    text = "ОПРЕДЕЛИЛ:\n" + JOINT + fee
    returned, sent, stored = await worker_result(monkeypatch, tmp_path, text, "rtk3")
    assert calls.count("rtk3_components") == 1
    assert "rtk3_principal_retry" not in calls and "rtk3_money_clarification" not in calls
    for fields in (stored, returned["fields"], sent["fields"]):
        assert fields["total_claimed_amount"]["value"] == "120000.00"
        assert fields["claims"]["evidence"]["document_included_total"] == data["document_included_total"]
        rows = fields["claims"]["value"]
        assert [row["contract_number"] for row in rows] == ["Т-123", "456"]
        for row in rows:
            assert row["priority_queue"] == "3 очередь"
            assert all(row[k] is None for k in ("principal_debt", "financial_sanctions", "pau_only_amount",
                                               "claimed_amount", "total_amount"))
    for result in (returned, sent):
        assert result["human_review_required"] and result["validation_status"] == "errors"
        assert not any(i["field_name"] == "total_claimed_amount" for i in result["validation_issues"])
        assert not any(i["field_name"].startswith("claims") for i in result["validation_issues"])


@pytest.mark.parametrize("mode", [
    "different_award", "unconfirmed_fee", "extra", "two_fees", "mismatch", "with_duty", "prior", "conflict",
    "mixed", "inline", "refund", "other_case_suffix", "prior_short", "mixed_costs", "prior_expense",
    "prior_dot", "included_and_separate", "clipped", "included_suffix", "unknown_queue",
    "semicolon", "next_command", "before_debt", "two_payees", "included_prefix", "command_after_notice",
    "ambiguous_end", "abbreviation", "allocated", "included_expenses",
])
async def test_separate_duty_requires_proof(monkeypatch, mode):
    order = JOINT.replace("15 000 руб.", "15 000,01 руб.") if mode == "mismatch" else JOINT
    if mode == "included_and_separate":
        order = order.replace("неустойка", "госпошлина")
    if mode == "allocated":
        order = (order.split("из которых")[0] + "из которых 100 000 руб. — долг по первому договору, "
                 "20 000 руб. — долг по второму договору в третью очередь реестра требований кредиторов.")
    if mode == "ambiguous_end":
        order += " В указанную сумму требований включены: 1."
    if mode == "included_expenses":
        order += " Указанная сумма уже включает приведённые ниже судебные расходы."
    if mode == "abbreviation":
        order = order[:-1] + ", в т.ч."
    if mode in {"semicolon", "next_command", "included_prefix"}:
        order = order.split(", из которых")[0] + " в третью очередь реестра требований кредиторов."
    data = joint_answer(order)
    if mode == "with_duty":
        data["document_included_total"]["scope"] = "with_duty"
    fee = {
        "different_award": RECOVERY.replace("госпошлину", "долг"),
        "unconfirmed_fee": EXPENSE.split(",")[0] + " по заявлению кредитора.",
        "extra": EXPENSE + " Включить также другое требование в размере 5 000 руб.",
        "two_fees": EXPENSE + " " + RECOVERY,
        "prior": RECOVERY[:-1] + " по судебному приказу.",
        "included_prefix": "В указанную сумму требований включены: 1. " + EXPENSE,
        "included_expenses": RECOVERY,
        "semicolon": RECOVERY.replace("руб.", "рублей; эти расходы включены в указанную выше сумму требований."),
        "next_command": RECOVERY + " Включить указанные расходы в состав приведённой выше суммы требований.",
        "command_after_notice": (RECOVERY + " Определение подлежит немедленному исполнению. "
                                 "Включить указанные расходы в состав приведённой выше суммы требований."),
        "two_payees": RECOVERY.replace("руб.", "рублей в доход федерального бюджета."),
        "prior_dot": RECOVERY + " по судебному приказу.",
        "included_and_separate": RECOVERY,
        "included_suffix": EXPENSE.replace("согласно пункту 3 статьи 137.", "в составе указанной выше суммы долга."),
        "other_case_suffix": RECOVERY + " по иному делу.",
        "prior_short": RECOVERY.replace("руб.", "р.") + " по судебному приказу.",
        "mixed_costs": RECOVERY.replace("госпошлину", "расходы на представителя и госпошлину"),
        "prior_expense": EXPENSE.replace("взысканию", "взысканию по другому делу"),
        "mixed": RECOVERY.replace("госпошлину", "долг и госпошлину"),
        "inline": ", а также госпошлину в размере 5 000 руб.",
        "refund": RECOVERY.replace("Взыскать", "Возвратить"),
        "conflict": EXPENSE + " Итого (руб.): 120000,01.",
    }.get(mode, EXPENSE)
    text = order + " " + fee
    if mode == "before_debt":
        text = "1. " + RECOVERY + " Определение может быть обжаловано. 2. " + order
    if mode == "inline":
        text = order[:-1] + fee
        data = joint_answer(text)
    if mode == "clipped":
        text = order[:-1] + ", включая расходы на уплату госпошлины. " + RECOVERY
        data = joint_answer(order[:-1])
    if mode == "unknown_queue":
        order = order.replace("в третью очередь реестра", "в реестр")
        text = order + " " + RECOVERY
        data = joint_answer(order)
        for row in data["claims"]:
            row["priority_queue"] = {"value": None, "quote": ""}
    setup_gateway(monkeypatch, data)
    fields = await service.extract_fields("ОПРЕДЕЛИЛ:\n" + text, load_profile("rtk3"))
    assert fields["total_claimed_amount"]["value"] is None
    assert review_requirement(1, profile_field_issues(fields, "rtk3"))[0]


async def test_separate_duty_disputed_queue(monkeypatch, tmp_path):
    order = JOINT.replace("в третью очередь реестра", "в реестр")
    setup_gateway(monkeypatch, joint_answer(order))
    text = "ОПРЕДЕЛИЛ:\n" + order + " " + RECOVERY
    returned, sent, stored = await worker_result(monkeypatch, tmp_path, text, "rtk3")
    for fields in (stored, returned["fields"], sent["fields"]):
        assert fields["total_claimed_amount"]["value"] is None
    assert returned["human_review_required"] and sent["validation_status"] == "errors"


@pytest.mark.parametrize("mode", [
    "net", "fee", "uncertain", "remainder", "contradiction", "fee_note",
    "question", "mixed_note", "full_note", "wrong_amount", "wrong_fee", "budget_note",
    "budget_wrong", "direct_fee", "contract_list", "respectively", "ordinal", "ordinal_short", "clipped_split",
    "queues", "one_other", "date_first", "date_first_fee", "bare_refs", "bare_numbers",
    "sum_first", "sum_first_fee", "by_dates", "component_labels", "components_first",
    "contract_dates", "dates_only", "ordinal_credit", "current_application",
])
async def test_confirmed_joint_auto_accept(monkeypatch, tmp_path, mode):
    from test_bankruptcy_application_llm import jev_reply
    from test_rtk3_regex_jev import ACT, CREDITOR
    from test_rtk3_regex_jev import ORDER as SINGLE

    order = (SINGLE.split("по кредитному договору")[0] + "по кредитным договорам "
             + JOINT.split("по кредитным договорам ")[1].split(" в третью очередь")[0] + ".")
    if mode in {"contract_list", "date_first", "date_first_fee"}:
        order = order.replace("по кредитным договорам " + ", ".join(REFS),
                              f"по кредитному договору {REFS[0]} и по кредитному договору {REFS[1]}")
    if mode in {"date_first", "date_first_fee"}:
        refs = ("от 01.01.2020 № Т-123", "от 02.02.2021 № 456")
        order = order.replace(REFS[0], refs[0]).replace(REFS[1], refs[1])
    if mode in {"sum_first", "sum_first_fee"}:
        order = order.split("по кредитным договорам")[0] + f"в сумме {DEBT} по кредитным договорам {', '.join(REFS)}."
    if mode == "component_labels":
        order = order.split("из которых")[0] + "из которых 100 000 руб. и 20 000 руб. — основной долг и проценты соответственно."
    if mode == "components_first":
        order = order.split("из которых")[0] + "из которых основной долг и проценты составляют соответственно 100 000 руб. и 20 000 руб."
    allocations = {
        "respectively": "100 000 руб. и 20 000 руб. — основной долг по указанным договорам соответственно.",
        "ordinal": "100 000 руб. по первому из договоров, 20 000 руб. по второму из договоров.",
        "ordinal_short": "100 000 руб. по первому и 20 000 руб. по второму.",
        "one_other": "100 000 руб. по одному и 20 000 руб. по другому.",
        "bare_refs": ("100 000 руб. — долг по кредиту Т-123 от 01.01.2020, "
                      "20 000 руб. — долг по кредиту 456 от 02.02.2021."),
        "bare_numbers": "100 000 руб. — Т-123, 20 000 руб. — 456.",
        "by_dates": ("100 000 руб. — долг по кредиту от 01.01.2020, "
                     "20 000 руб. — долг по кредиту от 02.02.2021."),
        "contract_dates": "100 000 руб. — договор от 01.01.2020, 20 000 руб. — договор от 02.02.2021.",
        "dates_only": "100 000 руб. — 01.01.2020, 20 000 руб. — 02.02.2021.",
        "ordinal_credit": ("на первый кредитный договор приходится 100 000 руб., "
                           "на второй кредитный договор — 20 000 руб."),
        "current_application": ("100 000 руб. — основной долг, 20 000 руб. — госпошлина "
                                "по заявлению о включении требований в реестр."),
        "queues": "100 000 руб. в третью очередь, 20 000 руб. за реестром.",
    }
    allocations["clipped_split"] = allocations["respectively"]
    if mode in allocations:
        order = order.split("из которых")[0] + "из которых " + allocations[mode]
    if mode == "queues":
        order = order.replace("в третью очередь реестра", "в реестр")
    data = joint_answer(order.split(" соответственно")[0] if mode == "clipped_split" else order)
    if mode == "current_application":
        data["document_included_total"]["scope"] = "with_duty"
    if mode in {"date_first", "date_first_fee"}:
        for row, ref in zip(data["claims"], refs):
            row["breakdown_quote"] = ref
    data["creditor"] = CREDITOR
    data["uncertainty"] = "Единая сумма по двум договорам без разбивки между ними."
    for row in data["claims"]:
        row["uncertainty"] = "Суд включил общую сумму задолженности без разбивки по кредитным договорам."
    if mode == "uncertain":
        data["claims"][0]["uncertainty"] += " Неясно, какой кредитор указан."
    if mode == "contradiction":
        data["uncertainty"] = "Суммы по договорам распределены."
    if mode in {"fee_note", "budget_note", "direct_fee"}:
        data["uncertainty"] += " Государственная пошлина 5 000 руб. учтена отдельно."
    if mode in {"wrong_fee", "budget_wrong"}:
        data["uncertainty"] += " Государственная пошлина 9 000 руб. учтена отдельно."
    if mode == "question":
        data["uncertainty"] += " Государственная пошлина включена?"
    if mode == "mixed_note":
        data["claims"][0]["uncertainty"] = "Суммы по договорам не выделены. Суммы по договорам распределены."
    if mode in {"full_note", "wrong_amount"}:
        data["uncertainty"] = ("Включена единая сумма 120 000,00 руб. по двум кредитным договорам без "
                               "распределения между ними, а также отдельно учтена государственная пошлина "
                               "5 000 руб. без разбивки по договорам.")
        data["claims"][0]["uncertainty"] = ("Суд включил общую сумму задолженности 120 000,00 руб. и "
                                             "государственную пошлину 5 000 руб. по двум кредитным договорам "
                                             "без разбивки между ними.")
    if mode == "wrong_amount":
        data["uncertainty"] = data["uncertainty"].replace("120 000", "125 000")
    if mode == "remainder":
        data["claims_complete"] = False

    calls = []

    def gateway(**kwargs):
        calls.append(kwargs["request_type"])
        if kwargs["request_type"] == "decisions":
            return jev_reply(kwargs, 1)
        if kwargs["request_type"] == "rtk3_components":
            return SimpleNamespace(parsed=data)
        return None

    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    monkeypatch.setattr(service, "registered_company_inn", lambda *a: None)
    monkeypatch.setattr(service, "dadata_party_suggestions", lambda *_: [])
    monkeypatch.setattr(field_review, "request_decision", lambda **kw: jev_reply(kw, 1))
    text = ACT.split(SINGLE)[0] + order
    if mode in {"fee", "fee_note", "question", "mixed_note", "full_note", "wrong_amount", "wrong_fee", "queues"}:
        text += NOTICE + " " + EXPENSE.replace("ООО", "ПАО")
    if mode == "direct_fee":
        text += " Взыскать с должника госпошлину 5 000 руб."
    if mode in {"date_first_fee", "sum_first_fee"}:
        text += " " + RECOVERY.replace("ООО", "ПАО")
    if mode in {"budget_note", "budget_wrong"}:
        text += " Взыскать с должника в доход федерального бюджета 5 000 руб. государственной пошлины."
    text += " Определение может быть обжаловано."
    returned, sent, stored = await worker_result(monkeypatch, tmp_path, text, "rtk3")
    for fields in (stored, returned["fields"], sent["fields"]):
        assert fields["total_claimed_amount"]["value"] == (None if mode == "remainder" or mode in allocations else "120000.00")
        assert [row["claimed_amount"] for row in fields["claims"]["value"]] == [None, None]
    for result in (returned, sent):
        if mode in allocations:
            assert "rtk3_principal_retry" not in calls
            assert "rtk3_money_clarification" not in calls
            assert result["human_review_required"] and result["validation_status"] == "errors"
            assert any(i["field_name"] == "total_claimed_amount" for i in result["validation_issues"])
        elif mode in {"budget_wrong", "uncertain", "remainder", "contradiction", "question", "mixed_note", "wrong_amount", "wrong_fee"}:
            assert result["human_review_required"] and result["validation_status"] == "errors"
            assert any(i["field_name"] == "claims" for i in result["validation_issues"])
            if mode == "remainder":
                errors = {(i["field_name"], i["message"]) for i in result["validation_issues"]}
                assert ("claims/0", "Некорректная или неизвестная сумма: principal_debt.") in errors
                assert ("total_claimed_amount", "Не установлена общая сумма требований без пошлины.") in errors
        else:
            assert not result["validation_issues"], str(result["validation_issues"])
            assert result["validation_status"] == "ok" and not result["human_review_required"]
            assert "rtk3_principal_retry" not in calls and "rtk3_money_clarification" not in calls


@pytest.mark.parametrize("mode", ["missing", "amount", "quote", "duplicate", "queue", "partial", "salary", "pledge"])
async def test_joint_validation_rechecks_stored_fields(monkeypatch, mode):
    setup_gateway(monkeypatch, joint_answer())
    fields = await service.extract_fields("ОПРЕДЕЛИЛ:\n" + JOINT + " " + RECOVERY, load_profile("rtk3"))
    claims = fields["claims"]
    first, second = claims["value"]
    proof = claims["evidence"]["document_included_total"]
    assert not any(i.field_name == "total_claimed_amount" for i in profile_field_issues(fields, "rtk3"))
    if mode == "missing":
        del claims["evidence"]
    elif mode == "amount":
        proof["amount"] = "120 000,01 рублей"
    elif mode == "quote":
        proof["quote"] = fields["total_claimed_amount"]["reasoning"] = "Включить без указания суммы."
    elif mode == "duplicate":
        second["contract_number"] = first["contract_number"]
    elif mode == "queue":
        second["priority_queue"] = "2 очередь"
    elif mode == "partial":
        first["principal_debt"] = "120000.00"
    elif mode == "salary":
        second["is_salary_or_severance"] = None
    elif mode == "pledge":
        second["pledge_resolution"] = None
    issues = profile_field_issues(fields, "rtk3")
    assert review_requirement(1, issues)[0]
    target = {"salary": "claims/1", "pledge": "claims/1/pledge_resolution"}.get(mode, "total_claimed_amount")
    assert any(i.field_name == target for i in issues)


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
    calls = setup_gateway(monkeypatch, data)
    fields = await service.extract_fields(text, load_profile("rtk3"))
    assert fields["total_claimed_amount"]["value"] is None
    if mode == "arithmetic":
        message = fields["claims"]["validation_issue"]
        assert "485650.70" in message and "485650.71" in message
        assert fields["claims"]["evidence"]["document_included_total"] == total
        assert "rtk3_principal_retry" not in calls and "rtk3_money_clarification" not in calls
    if mode == "wrong_list":
        assert "Не подтверждена полнота денежных компонентов." in fields["claims"]["validation_issue"]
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
