import pytest

from ocr_platform.orchestration.router import load_profile
from ocr_platform.services import field_review
from ocr_platform.services import rtk3_regex_jev as service


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["accepted", "rejected", "unavailable", "deduction"])
async def test_remainder_waits_for_disputed_input(monkeypatch, tmp_path, case):
    from types import SimpleNamespace

    from test_bankruptcy_application_llm import jev_reply
    from test_rtk2_contract import worker_result
    from test_rtk3_regex_jev import ACT, MODEL_CLAIM, ORDER, PENALTY

    disputed = "financial_sanctions" if case == "deduction" else "included_total"
    penalty = {**PENALTY, "quote": "иная цитата"} if case == "deduction" else PENALTY
    total = {"value": "108 руб.", "quote": ORDER if case == "deduction" else "иная цитата"}
    if case in {"rejected", "unavailable"}:
        total = {"value": "999 руб.", "quote": "изначально заявлено 999 руб."}
    row = {**MODEL_CLAIM, "components": [penalty], "included_total": total}
    calls = []

    def gateway(**kwargs):
        if kwargs["request_type"] == "decisions":
            return jev_reply(kwargs, 1)
        assert kwargs["request_type"] == "rtk3_components"
        return SimpleNamespace(parsed={"claims_complete": True, "uncertainty": "", "claims": [row]})

    def judge(**kwargs):
        key, = kwargs["decisions_questions"]
        calls.append(key)
        if case == "unavailable":
            return None
        return jev_reply(kwargs, 1 if case == "accepted" else 0.1)

    monkeypatch.setattr(field_review, "request_decision", judge)
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    monkeypatch.setattr(service, "registered_company_inn", lambda *a: None)
    returned, sent, stored = await worker_result(monkeypatch, tmp_path, ACT, "rtk3")
    assert calls == [disputed] * (2 if case == "unavailable" else 1)
    for fields in (returned["fields"], sent["fields"], stored):
        result, = fields["claims"]["value"]
        assert result["financial_sanctions"] == "8.00"
        if case != "deduction":
            assert result["included_total"] == total["value"]
        assert result["principal_debt"] == ("100.00" if case == "accepted" else None)
        assert result["claimed_amount"] == result["total_amount"] == fields["total_claimed_amount"]["value"] == (
            "108.00" if case == "accepted" else None)
    for payload in (returned, sent):
        assert any(issue["field_name"].endswith("/" + disputed) for issue in payload["validation_issues"]) == (case != "accepted")
        if case != "accepted":
            assert payload["human_review_required"]


@pytest.mark.asyncio
async def test_unconfirmed_separate_duty_preserves_net(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from test_bankruptcy_application_llm import jev_reply
    from test_rtk2_contract import worker_result
    from test_rtk3_regex_jev import ACT, MODEL_CLAIM, ORDER

    debt = "Включить в третью очередь требование в размере 199 013,60 руб., из них 505,04 руб. неустойки."
    fee = "Взыскать в пользу кредитора 7 475 руб."
    order = debt + " " + fee
    evidence = {**MODEL_CLAIM, "decision_quote": order, "salary_quote": debt,
                "included_total": {"value": "199 013,60 руб.", "quote": debt}, "components": [
                    {"kind": "sanction", "amount": "505,04 руб.", "quote": "505,04 руб. неустойки"},
                    {"kind": "duty", "amount": "7 475 руб.", "quote": fee},
                ]}
    calls = []

    def judge(**kwargs):
        calls.extend(kwargs["decisions_questions"])
        return jev_reply(kwargs, 0.1)

    def gateway(**kwargs):
        if kwargs["request_type"] == "decisions":
            return jev_reply(kwargs, 1)
        assert kwargs["request_type"] == "rtk3_components"
        return SimpleNamespace(parsed={"claims_complete": True, "uncertainty": "", "claims": [evidence]})

    monkeypatch.setattr(field_review, "request_decision", judge)
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    monkeypatch.setattr(service, "registered_company_inn", lambda *a: None)
    returned, sent, stored = await worker_result(monkeypatch, tmp_path, ACT.replace(ORDER, order), "rtk3")
    assert calls == ["pau_only_amount"]
    for fields in (returned["fields"], sent["fields"], stored):
        row, = fields["claims"]["value"]
        assert row["principal_debt"] == "198508.56" and row["financial_sanctions"] == "505.04"
        assert row["claimed_amount"] == fields["total_claimed_amount"]["value"] == "199013.60"
        assert row["pau_only_amount"] == "7475.00" and row["total_amount"] is None
    assert returned["human_review_required"] and sent["human_review_required"]


@pytest.mark.asyncio
@pytest.mark.parametrize("amount,label", [
    ("8 руб.", "пеней"), ("5 руб.", "– комиссии"), ("5 руб.", "госпошлины за рассмотрение настоящего заявления"),
    ("108 руб.", "в том числе 100 руб. основного долга и 8 руб. пеней"),
    ("100 руб.", "Пошлина за рассмотрение настоящего спора составляет 5 руб."),
    ("108 руб.", "иная цитата"),
    ("108 руб.", "до разбивки"),
    ("108 руб.", "внутри разбивки"),
    ("108 руб.", "после союза"),
    ("108 руб.", "внутри наименования"),
    ("108 руб.", "перед названием пеней"),
    ("8 руб.", "перед названием пеней"),
    ("113 руб.", "перед штрафом"),
    ("120 руб.", "полный перечень"),
    ("120 руб.", "перед дефисом"),
], ids=["penalty", "commission", "current-duty", "full-quote", "fee-first", "confirmed-total", "clipped-order",
        "clipped-last-item", "clipped-after-and", "clipped-word", "clipped-label", "sole-clipped-label",
        "clipped-fine", "qualified-penalty", "clipped-list"])
async def test_missing_sanction_is_not_a_confirmed_zero(monkeypatch, tmp_path, amount, label):
    from types import SimpleNamespace

    from test_bankruptcy_application_llm import jev_reply
    from test_rtk2_contract import worker_result
    from test_rtk3_regex_jev import ACT, MODEL_CLAIM, ORDER

    order = ORDER.split("108 руб.")[0] + f"{amount} {label}."
    if amount == "108 руб.":
        order = ORDER
    if amount == "100 руб.":
        order = ORDER.split("108 руб.")[0] + amount + " " + label
    if amount == "120 руб.":
        order = ORDER.split("108 руб.")[0] + (
            "120 руб., в том числе: - основной долг – 100 руб.; - пени за просрочку возврата кредита, "
            "начисленные на сумму невозвращенного в срок кредита – 20 руб."
        )
    quote = order if amount in {"108 руб.", "100 руб.", "120 руб."} else f"{amount} {label}"
    evidence = {**MODEL_CLAIM, "decision_quote": order, "components": [],
                "total_scope": "with_duty" if "пошлин" in label.lower() else "without_duty",
                "included_total": {"value": amount, "quote": label if label == "иная цитата" else quote}}
    if label == "до разбивки":
        evidence["decision_quote"] = order.split(",\nв том числе")[0]
        evidence["included_total"]["quote"] = amount
    if label in {"внутри разбивки", "после союза"}:
        evidence["decision_quote"] = order.split(" и 8 руб." if label == "внутри разбивки" else " 8 руб.")[0]
        evidence["included_total"]["quote"] = "в размере 108 руб."
    if label == "перед дефисом":
        evidence["decision_quote"] = order.split("; - пени")[0]
        evidence["included_total"]["quote"] = "в размере 120 руб."
    if label == "внутри наименования":
        evidence["decision_quote"] = order.split(" долга и 8 руб.")[0]
        evidence["included_total"]["quote"] = "в размере 108 руб."
    if label == "перед названием пеней":
        if amount == "8 руб.":
            order = ORDER.split("108 руб.")[0] + "8 руб. пеней."
        evidence["decision_quote"] = order.removesuffix(" пеней.")
        evidence["included_total"]["quote"] = "в размере " + amount
    if label == "перед штрафом":
        order = ORDER.replace("108 руб.", amount).replace("8 руб. пеней.", "8 руб. пеней, 5 руб. – штраф.")
        evidence["decision_quote"] = order.split(", 5 руб.")[0]
        evidence["included_total"]["quote"] = "в размере 113 руб."
        evidence["components"] = [MODEL_CLAIM["components"][1]]
    calls = []

    def gateway(**kwargs):
        kind = kwargs["request_type"]
        calls.append(kind)
        if kind == "decisions":
            return jev_reply(kwargs, 1)
        if kind == "rtk3_components":
            return SimpleNamespace(parsed={"claims_complete": True, "uncertainty": "", "claims": [evidence]})
        return SimpleNamespace(parsed={"claim_1_principal_debt": None})

    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    monkeypatch.setattr(service, "registered_company_inn", lambda *a: None)
    monkeypatch.setattr(field_review, "request_decision", lambda **kw: jev_reply(kw, 1))
    returned, sent, stored = await worker_result(monkeypatch, tmp_path, ACT.replace(ORDER, order), "rtk3")
    assert calls.count("rtk3_principal_retry") == 1
    for fields in (returned["fields"], sent["fields"], stored):
        row, = fields["claims"]["value"]
        if label == "иная цитата":
            assert row["included_total"] == amount
        assert row["principal_debt"] is row["claimed_amount"] is None
        assert row["financial_sanctions"] == ("8.00" if label == "перед штрафом" else None)
        assert row["pau_only_amount"] is None
        assert row["total_amount"] is fields["total_claimed_amount"]["value"] is None
    assert returned["human_review_required"] and sent["human_review_required"]


@pytest.mark.asyncio
async def test_nested_order_does_not_repeat_the_first_penalty(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from test_bankruptcy_application_llm import jev_reply
    from test_rtk2_contract import worker_result
    from test_rtk3_regex_jev import ACT, MODEL_CLAIM, ORDER

    heading = ORDER.split("108 руб.")[0]
    parts = [
        ("66 338,77 руб.", ("11 395,53 руб. основного долга, 52 566,85 руб. процентов, "
                            "755,39 руб. пеней и 1 621 руб. расходов"), "755,39 руб."),
        ("172 169,08 руб.", "170 838,78 руб. основного долга и 1 330,30 руб. пеней", "1 330,30 руб."),
    ]
    evidence = []
    order = heading
    for amount, details, penalty in parts:
        fragment = f"{amount}, из них {details}"
        order += fragment + "; "
        evidence.append({**MODEL_CLAIM, "decision_quote": order.strip(), "breakdown_quote": fragment,
                         "included_total": {"value": amount, "quote": fragment},
                         "components": [{"kind": "sanction", "amount": penalty, "quote": penalty + " пеней"}]})
    calls = []

    def gateway(**kwargs):
        calls.append(kwargs["request_type"])
        if kwargs["request_type"] == "decisions":
            return jev_reply(kwargs, 1)
        return SimpleNamespace(parsed={"claims_complete": True, "uncertainty": "", "claims": evidence})

    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    monkeypatch.setattr(service, "registered_company_inn", lambda *a: None)
    monkeypatch.setattr(field_review, "request_decision", lambda **kw: jev_reply(kw, 1))
    returned, sent, stored = await worker_result(monkeypatch, tmp_path, ACT.replace(ORDER, order), "rtk3")
    assert "rtk3_principal_retry" not in calls
    for fields in (returned["fields"], sent["fields"], stored):
        first, second = fields["claims"]["value"]
        assert (first["principal_debt"], first["financial_sanctions"], first["claimed_amount"]) == (
            "65583.38", "755.39", "66338.77")
        assert (second["principal_debt"], second["financial_sanctions"], second["claimed_amount"]) == (
            "170838.78", "1330.30", "172169.08")


@pytest.mark.parametrize("mode", ["fixed", "full"])
@pytest.mark.parametrize("kind", ["complete", "cropped", "mortgage", "denied", "no_model_answer"])
def test_argon_no_pledge_for_complete_ordinary_admission(mode, kind):
    order = "Включить требование банка в третью очередь в размере 100 руб."
    if kind == "denied":
        order = "Признать требование банка в размере 100 руб. необоснованным."
    text = "ОПРЕДЕЛИЛ:\n" + order
    if kind == "mortgage":
        text += " Вопрос об ипотеке рассмотреть отдельно."
    if kind != "cropped":
        text += " Определение может быть обжаловано."
    resolution = None if kind == "no_model_answer" else "no"
    if mode == "fixed":
        response = {"claim_1_pledge_resolution": service.PledgeFact(value=resolution, quote=order)}
        result = service._fixed_claims([service.Claim(order, {}, None)], {}, response, text)
    else:
        claim = service.ClaimEvidence.model_validate({
            "decision_quote": order, "priority_queue": {"value": "3 очередь", "quote": "третью очередь"},
            "breakdown_quote": "", "components_complete": True, "components": [],
            "included_total": {"value": "100 руб.", "quote": order}, "total_scope": "without_duty",
            "is_salary_or_severance": None, "salary_quote": "", "pledge_resolution": resolution or "unknown",
            "pledge_quote": order if resolution else "", "uncertainty": "",
        })
        result = service._model_claims(text, load_profile("rtk3"), {"claims": [claim], "claims_complete": True}, {})
    status = "no" if kind == "complete" else None
    row, = result["claims"]["value"]
    assert row["pledge_resolution"] == result["pledge_resolution"]["value"] == status
    assert row["secured_by_pledge"] is result["secured_by_pledge"]["value"] is (False if status else None)


@pytest.mark.parametrize("mode", ["fixed", "full"])
@pytest.mark.parametrize("case", ["separate", "kopecks", "duty", "wrong_amount", "queue_only"])
def test_priced_separate_accounting_of_third_priority_sanction(mode, case):
    balance = "90 руб. – требования кредиторов третьей очереди."
    clause = "10 руб. требования кредиторов третьей очереди"
    if case != "queue_only":
        clause += (", учитывающиеся отдельно в реестре требований кредиторов и подлежащие удовлетворению "
                   "после погашения основной суммы задолженности и причитающихся процентов")
    order = "Включить требования в третью очередь в сумме 100 руб. " + balance + " " + clause
    if case == "kopecks":
        clause = clause.replace("10 руб.", "10 руб. 00 коп.").replace(" и причитающихся процентов", ".")
        order = "Включить требования в третью очередь в сумме 100 руб. " + balance + " " + clause
    if case == "duty":
        order += " Так учитываются расходы по госпошлине."
    item = {"kind": "sanction", "amount": "90 руб." if case == "wrong_amount" else "10 руб.",
            "quote": balance + " " + clause if case == "wrong_amount" else clause}
    if case == "kopecks":
        item["amount"] = "10 руб. 00 коп."
    if mode == "fixed":
        reply = {"claim_1_principal_debt": None, "claim_1_included_total": service.CourtTotal(
            amount="100 руб.", quote=order, scope="with_duty"),
            "claim_1_pau_only_amount": service.Components(items=[], complete=True, quote=order),
            "claim_1_financial_sanctions": service.Components(items=[item], complete=True, quote=order)}
        result = service._fixed_claims([service.Claim(order, {}, None)], {}, reply, order)
    else:
        claim = service.ClaimEvidence.model_validate({
            "decision_quote": order, "priority_queue": {"value": "3 очередь", "quote": "третью очередь"},
            "breakdown_quote": "", "components_complete": True, "components": [item],
            "included_total": {"value": "100 руб.", "quote": order}, "total_scope": "with_duty",
            "is_salary_or_severance": None, "salary_quote": "", "pledge_resolution": "unknown",
            "pledge_quote": "", "uncertainty": "",
        })
        result = service._model_claims(order, load_profile("rtk3"), {"claims": [claim], "claims_complete": True}, {})
    row, = result["claims"]["value"]
    amounts = row["principal_debt"], row["financial_sanctions"], result["total_claimed_amount"]["value"]
    assert amounts == (("90.00", "10.00", "100.00") if case in {"separate", "kopecks"} else (None, None, None))


@pytest.mark.parametrize("mode", ["fixed", "full"])
@pytest.mark.parametrize("scope,penalty,fee,expected", [
    ("without_duty", 0, 0, ("100.00", "100.00", "100.00")),
    ("without_duty", 8, 5, ("92.00", "100.00", "105.00")),
    ("with_duty", 8, 5, ("87.00", "95.00", "100.00")),
    ("unknown", 8, 5, (None, None, None)),
    ("with_duty", 99, 5, (None, None, None)),
])
def test_confirmed_award_balance(mode, scope, penalty, fee, expected):
    order = "Включить в третью очередь требование кредитора в размере 100 руб."
    if penalty:
        order += f", в том числе {penalty} руб. неустойки."
    if fee:
        order += f" Пошлина за рассмотрение настоящего спора составляет {fee} руб."
    components = []
    if penalty:
        components.append({"kind": "sanction", "amount": f"{penalty} руб.", "quote": f"{penalty} руб. неустойки"})
    if fee:
        components.append({"kind": "duty", "amount": f"{fee} руб.", "quote": f"Пошлина за рассмотрение настоящего спора составляет {fee} руб."})
    if mode == "fixed":
        claim = service.Claim(order, {}, None)
        reply = {"claim_1_principal_debt": None, "claim_1_included_total": service.CourtTotal(
            amount="100 руб.", quote=order, scope=scope)}
        for field, kind in (("financial_sanctions", "sanction"), ("pau_only_amount", "duty")):
            reply["claim_1_" + field] = service.Components(
                complete=True, items=[c for c in components if c["kind"] == kind], quote=order)
        result = service._fixed_claims([claim], {}, reply, order)
    else:
        evidence = service.ClaimEvidence.model_validate({
            "decision_quote": order, "priority_queue": {"value": "3 очередь", "quote": "третью очередь"},
            "breakdown_quote": "", "components_complete": True, "components": components,
            "included_total": {"value": "100 руб.", "quote": order},
            "total_scope": scope, "is_salary_or_severance": None, "salary_quote": "",
            "pledge_resolution": "unknown", "pledge_quote": "", "uncertainty": "",
        })
        result = service._model_claims(order, load_profile("rtk3"), {"claims": [evidence], "claims_complete": True}, {})
    row, = result["claims"]["value"]
    assert (row["principal_debt"], row["claimed_amount"], row["total_amount"]) == expected
    assert result["total_claimed_amount"]["value"] == expected[1]
    if expected[0] is not None:
        assert (row["financial_sanctions"], row["pau_only_amount"]) == (f"{penalty}.00", f"{fee}.00")


@pytest.mark.parametrize("field", ["principal_debt", "financial_sanctions", "pau_only_amount", "included_total"])
def test_partial_answer_cannot_authorize_a_balance(field):
    order = "Включить требование в третью очередь в размере 100 руб."
    confirmed_zero = service.Components(complete=True, items=[], quote=order)
    reply = {
        "claim_1_principal_debt": None, "claim_1_pau_only_amount": confirmed_zero,
        "claim_1_financial_sanctions": confirmed_zero, "claim_1_included_total": service.CourtTotal(
            amount="100 руб.", quote=order, scope="without_duty"),
    }
    del reply["claim_1_" + field]
    fields = service._fixed_claims([service.Claim(order, {}, None)], {}, reply, order)
    row, = fields["claims"]["value"]
    assert row["principal_debt"] is row["claimed_amount"] is fields["total_claimed_amount"]["value"] is None


@pytest.mark.parametrize("complete,printed", [(False, "100 руб."), (True, "90 руб."), (True, None)])
def test_unconfirmed_full_award_keeps_debt_unknown(complete, printed):
    order = "Включить в третью очередь требование в размере 100 руб."
    row = service.ClaimEvidence.model_validate({
        "decision_quote": order, "priority_queue": {"value": "3 очередь", "quote": "третью очередь"},
        "breakdown_quote": "", "components_complete": complete, "components": [],
        "included_total": {"value": printed, "quote": order}, "total_scope": "without_duty",
        "is_salary_or_severance": None, "salary_quote": "", "pledge_resolution": "unknown",
        "pledge_quote": "", "uncertainty": "",
    })
    fields = service._model_claims(order, load_profile("rtk3"), {"claims": [row], "claims_complete": True}, {})
    assert fields["claims"]["value"][0]["principal_debt"] is fields["total_claimed_amount"]["value"] is None


@pytest.mark.parametrize("mode", ["fixed", "full"])
def test_embedded_fee_requires_evidence_of_a_current_award(mode):
    order = "Включить в третью очередь требование в размере 100 руб., из которых 95 руб. долга и 5 руб. расходов по госпошлине."
    fee = {"kind": "duty", "amount": "5 руб.", "quote": "5 руб. расходов по госпошлине"}
    if mode == "fixed":
        result = service._fixed_claims([service.Claim(order, {}, None)], {}, {
            "claim_1_pau_only_amount": service.Components(items=[fee], complete=True, quote=order),
        }, order)
    else:
        claim = service.ClaimEvidence.model_validate({
            "decision_quote": order, "priority_queue": {"value": "3 очередь", "quote": "третью очередь"},
            "breakdown_quote": "", "components_complete": True, "components": [fee],
            "included_total": {"value": "100 руб.", "quote": order}, "total_scope": "with_duty",
            "is_salary_or_severance": None, "salary_quote": "", "pledge_resolution": "unknown",
            "pledge_quote": "", "uncertainty": "",
        })
        result = service._model_claims(order, load_profile("rtk3"), {"claims": [claim], "claims_complete": True}, {})
    assert result["claims"]["value"][0]["pau_only_amount"] is None
