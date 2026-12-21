import copy
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from ocr_platform.orchestration.router import load_profile
from ocr_platform.services import rtk3_evidence as service
from ocr_platform.services.validation_service import (
    profile_field_issues,
    review_requirement,
    validate_fields,
)


@pytest.fixture(autouse=True)
def synthetic_rtk3_credentials(monkeypatch):
    monkeypatch.setattr(service, "get_settings", lambda: SimpleNamespace(
        router_ai_api_key="offline-test-key", router_ai_base_url="https://router.invalid/v1"))


def fact(value, quote):
    return {"value": value, "quote": quote}


@pytest.mark.parametrize("value,quote", [
    (None, "100 руб."), ("100", " "), ("100 руб", "100 рублей 99 коп."), ("100", "100 (сто) рублей 99 коп."),
], ids=["missing", "blank-quote", "short-unit", "spelled-out"])
def test_amount_needs_a_complete_monetary_expression(value, quote):
    assert not service.amount_supported(value, quote)


def fixture(components=None, total="227 065,76", duty="8 177"):
    components = components or [
        ("principal", "174 991,84", "174 991,84 руб. основного долга"),
        ("interest", "38 853,34", "38 853,34 руб. просроченных процентов"),
        ("sanction", "13 220,58", "13 220,58 руб. неустойки"),
    ]
    if duty:
        components = [*components, ("duty", duty, f"{duty} руб. государственной пошлины")]
    quotes = [c[2] for c in components]
    decision = f"Включить в третью очередь требования в размере {total} руб.: " + "; ".join(quotes)
    header = "Дело № А15-4245-1/2026. Определение 02 октября 2026 года."
    debtor = "должника гражданина Тестова (ИНН 012345678901)"
    creditor = "кредитора ООО «Тест» (ИНН 1234567890)"
    publication = "Дата публикации в КАД: 05.10.2026"
    grounds = "задолженность по кредитному договору"
    text = "\n".join([header, debtor, creditor, publication, grounds, decision])
    payload = {
        "document_case_number": fact("А15-4245-1/2026", header),
        "debtor_inn": fact("012345678901", debtor),
        "creditor": fact("ООО «Тест»", creditor),
        "creditor_inn": fact("1234567890", creditor),
        "inclusion_date": fact("02.10.2026", header),
        "kad_publication_date": fact("05.10.2026", publication),
        "grounds": fact("Кредитный договор", grounds),
        "claims_complete": True, "uncertainty": "",
        "claims": [{
            "priority_queue": fact("3 очередь", "третью очередь"),
            "decision_quote": decision,
            "breakdown_quote": "",
            "components": [{"kind": kind, "amount": amount, "quote": quote} for kind, amount, quote in components],
            "components_complete": True, "included_total": fact(total, decision),
            "total_scope": "without_duty", "pledge_resolution": "no", "pledge_quote": "",
            "is_salary_or_severance": False, "salary_quote": decision, "uncertainty": "",
        }],
    }
    return payload, text


def build(payload, text):
    return service.build_fields(service.DocumentEvidence.model_validate(payload), text, load_profile("rtk3"))


def schema_properties(call):
    return set(call["response_schema"]["json_schema"]["schema"]["properties"])


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, {"bad": "schema"}])
async def test_rtk3_failed_response_has_three_retries_without_optional_fields(monkeypatch, failure):
    calls = []
    def provider(**kwargs):
        calls.append(kwargs)
        return None if failure is None else SimpleNamespace(parsed=failure)
    monkeypatch.setattr(service, "call_llm_json_with_fallback", provider)
    fields = await service.extract_rtk3("synthetic", load_profile("rtk3"))
    assert len(calls) == 4
    assert all(call["models"] == ["google/gemini-4-argon"] for call in calls)
    assert all("grounds" not in schema_properties(call) for call in calls[1:])
    assert all(info["value"] is None for info in fields.values())
    assert fields["creditor"]["empty_field_retries"] == 3
    assert "empty_field_retries" not in fields["grounds"]


@pytest.mark.asyncio
async def test_rtk3_optional_null_does_not_trigger_retries(monkeypatch):
    payload, text = fixture()
    payload["grounds"] = fact(None, "")
    gateway = MagicMock(return_value=SimpleNamespace(parsed=payload))
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    fields = await service.extract_rtk3(text, load_profile("rtk3"))
    gateway.assert_called_once()
    assert fields["grounds"]["value"] is None
    assert fields["grounds_ocr"]["value"] is None
    assert fields["secured_by_pledge"]["value"] is False


@pytest.mark.asyncio
async def test_rtk3_retries_only_missing_creditor_and_preserves_money(monkeypatch):
    payload, text = fixture()
    first = copy.deepcopy(payload)
    first["creditor"] = fact(None, "")
    calls = []
    def provider(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(parsed=first if len(calls) == 1 else {
            "creditor": payload["creditor"], "creditor_inn": payload["creditor_inn"]})
    monkeypatch.setattr(service, "call_llm_json_with_fallback", provider)
    fields = await service.extract_rtk3(text, load_profile("rtk3"))
    assert len(calls) == 2
    assert schema_properties(calls[1]) == {"creditor", "creditor_inn"}
    expected = build(payload, text)
    assert fields["creditor"]["value"] == expected["creditor"]["value"]
    assert fields["claims"] == expected["claims"]
    assert fields["total_claimed_amount"] == expected["total_claimed_amount"]


@pytest.mark.asyncio
async def test_rtk3_publication_stays_null_without_retries(monkeypatch):
    payload, text = fixture()
    text = text.replace("Дата публикации в КАД: 05.10.2026", "")
    payload["kad_publication_date"] = fact(None, "")
    initial = build(payload, text)
    calls = []
    def provider(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(parsed=payload if len(calls) == 1 else {
            "kad_publication_date": fact("05.10.2026", "Дата публикации в КАД: 05.10.2026")})
    monkeypatch.setattr(service, "call_llm_json_with_fallback", provider)
    fields = await service.extract_rtk3(text, load_profile("rtk3"))
    assert len(calls) == 1
    assert fields["kad_publication_date"]["value"] is None
    assert fields["claims"] == initial["claims"]
    assert fields["secured_by_pledge"] == initial["secured_by_pledge"]
    assert validate_fields(fields, "rtk3", load_profile("rtk3")) == ("ok", [])
    assert not review_requirement(1.0, profile_field_issues(fields, "rtk3"))[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True])
async def test_rtk3_recovers_missing_claims_without_changing_known_cells(monkeypatch, partial):
    payload, text = fixture()
    initial = copy.deepcopy(payload)
    if partial:
        initial["claims"][0]["components_complete"] = False
    else:
        initial.update(claims=[], claims_complete=False, uncertainty="Требования не прочитаны.")
    patch = {name: payload[name] for name in ["claims", "claims_complete", "uncertainty"]}
    calls = []
    def provider(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(parsed=initial if len(calls) == 1 else patch)
    monkeypatch.setattr(service, "call_llm_json_with_fallback", provider)
    fields = await service.extract_rtk3(text, load_profile("rtk3"))
    assert len(calls) == 2
    assert schema_properties(calls[1]) == {"claims", "claims_complete", "uncertainty"}
    assert fields["claims"]["value"] == build(payload, text)["claims"]["value"]
    assert fields["claims"]["value"][0]["is_salary_or_severance"] is False
    assert fields["total_claimed_amount"]["value"] == "227065.76"
    assert profile_field_issues(fields, "rtk3") == []


@pytest.mark.asyncio
async def test_rtk3_conflicting_retry_cannot_replace_existing_money(monkeypatch):
    payload, text = fixture()
    initial = copy.deepcopy(payload)
    initial["claims"][0]["pledge_resolution"] = "unknown"
    initial["claims"][0]["uncertainty"] = "Не установлен залог."
    patch = {name: copy.deepcopy(payload[name]) for name in ["claims", "claims_complete", "uncertainty"]}
    patch["claims"][0]["components"][0]["amount"] = "1.00"  # Does not match the evidence.
    calls = []
    def provider(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(parsed=initial if len(calls) == 1 else patch)
    monkeypatch.setattr(service, "call_llm_json_with_fallback", provider)
    fields = await service.extract_rtk3(text, load_profile("rtk3"))
    assert len(calls) == 4
    original = build(initial, text)
    assert fields["claims"]["value"] == original["claims"]["value"]
    assert fields["total_claimed_amount"] == original["total_claimed_amount"]
    assert fields["pledge_resolution"]["value"] is None


@pytest.mark.asyncio
async def test_legacy_publication_saves_null_without_retries(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from ocr_platform.orchestration import run_processor as worker
    from ocr_platform.storage import models, repository
    original_load_profile = worker.router.load_profile
    def legacy_profile(profile_id):
        profile = copy.deepcopy(original_load_profile(profile_id))
        if profile_id == "rtk3":
            profile["extraction_mode"] = "evidence_components"
        return profile
    # This test mocks the evidence_components gateway, not the JEV route.
    monkeypatch.setattr(worker.router, "load_profile", legacy_profile)
    payload, text = fixture()
    text = text.replace("Дата публикации в КАД: 05.10.2026", "")
    payload["kad_publication_date"] = fact(None, "")
    calls = []
    def gateway(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(parsed=payload if len(calls) == 1 else {"kad_publication_date": fact(None, "")})
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    models.Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(repository, "get_session", sessions)
    monkeypatch.setattr(repository, "init_db", lambda: None)
    monkeypatch.setattr(worker, "get_pipeline_tracer", MagicMock())
    monkeypatch.setattr(worker, "mlflow_run", lambda *a, **k: nullcontext())
    for name in ["mlflow_set_tag", "mlflow_log_metric", "mlflow_log_param", "mlflow_log_text"]:
        monkeypatch.setattr(worker, name, MagicMock())
    webhook = AsyncMock()
    monkeypatch.setattr(worker, "_trigger_webhook_safely", webhook)
    path = tmp_path / "ruling.txt"
    path.write_text(text, encoding="utf-8")
    with sessions() as session:
        session.add(models.Document(id="retry-doc", source_type="external", document_type="rtk3"))
        session.add(models.DocumentFile(document_id="retry-doc", file_type="text", storage_path=str(path)))
        session.add(models.PipelineRun(id="retry-run", document_id="retry-doc", profile_id="rtk3", status="queued",
                                       webhook_url="https://callback.invalid"))
        session.commit()
    try:
        await worker._process_pipeline_run_impl("retry-run")
        assert len(calls) == 1
        webhook.assert_awaited_once()
        sent = webhook.await_args.args[1]
        assert sent["status"] == "done"
        assert sent["validation_status"] == "ok"
        assert sent["validation_issues"] == []
        with sessions() as session:
            assert session.get(models.PipelineRun, "retry-run").status == "done"
            assert session.query(models.StructuredVersion).count() == 1
            stored = session.query(models.StructuredVersion).one().data
            assert stored["kad_publication_date"]["value"] is None
            assert "empty_field_retries" not in stored["kad_publication_date"]
            assert "external_data_required" not in stored["kad_publication_date"]
            assert stored["total_claimed_amount"]["value"] == "227065.76"
            assert stored["secured_by_pledge"]["value"] is False
    finally:
        engine.dispose()


def test_1843_interest_and_duty_follow_confirmed_emu_semantics():
    payload, text = fixture()
    fields = build(payload, text)
    assert fields["claims"]["value"] == [{
        "priority_queue": "3 очередь", "principal_debt": "213845.18", "financial_sanctions": "13220.58",
        "contract_number": None, "pledge_resolution": "no", "secured_by_pledge": False,
        "pau_only_amount": "8177.00", "claimed_amount": "227065.76", "total_amount": "235242.76",
        "is_salary_or_severance": False,
    }]
    assert fields["total_claimed_amount"]["value"] == "227065.76"
    assert fields["debtor_inn"]["value"] == "012345678901"
    assert fields["case_number"]["value"] == "А15-4245/2026"
    assert fields["document_case_number"]["value"] == "А15-4245-1/2026"
    assert validate_fields(fields, "rtk3", load_profile("rtk3")) == ("ok", [])
    assert review_requirement(0.99, profile_field_issues(fields, "rtk3")) == (False, None)
    assert not {"efrsb_total_amount", "pau_total_amount", "amount_mismatch_confirmed"} & fields.keys()


@pytest.mark.parametrize("value,expected", [
    ("1 000 руб. 50 коп.", "1000.50"), ("1000 рублей 5 копеек", "1000.05"),
    ("2\u00a0298,2", "2298.20"), ("46 705,66", "46705.66"), ("0", "0.00"),
    ("-1", None), (True, None), ("NaN", None), ("29.74543", None), ("дело № 123", None),
])
def test_exact_money_no_rounding_or_lost_thousands(value, expected):
    actual = service.money(value)
    assert (format(actual, ".2f") if actual is not None else None) == expected


@pytest.mark.parametrize("literal", ["1 000,123,руб.", "1 000,12,,руб.", "1 000,1,руб.",
                                     "3 122,63..", "3 122,630.", "3 12,63.", "3.12.63."])
def test_rtk3_rejects_ambiguous_punctuation_and_fractional_digits(literal):
    assert service.rtk3_money(literal) is None


def test_sanction_amount_with_sentence_period():
    assert str(service.rtk3_money("3 122,63.")) == "3122.63"


def test_full_argon_ledger_accepts_literal_comma_before_rubles():
    payload, text = fixture()
    claim = payload["claims"][0]
    printed = "227 065,76,руб."
    text = text.replace("227 065,76 руб.", printed)
    claim["decision_quote"] = claim["decision_quote"].replace("227 065,76 руб.", printed)
    claim["included_total"] = fact(printed, printed)
    claim["salary_quote"] = claim["decision_quote"]
    fields = build(payload, text)
    assert fields["total_claimed_amount"]["value"] == "227065.76"
    assert fields["claims"]["value"][0]["total_amount"] == "235242.76"
    assert validate_fields(fields, "rtk3", load_profile("rtk3")) == ("ok", [])


def test_1863_all_penalties_are_added_not_just_first():
    payload, text = fixture([
        ("principal", "898864,61", "898864,61 руб. основной долг"),
        ("interest", "116819,53", "116819,53 руб. просроченные проценты"),
        ("sanction", "6294,38", "6294,38 руб. неустойка за основной долг"),
        ("sanction", "9082,78", "9082,78 руб. неустойка за проценты"),
    ], total="1031061,3", duty="27 966")
    row = build(payload, text)["claims"]["value"][0]
    assert row["principal_debt"] == "1015684.14"
    assert row["financial_sanctions"] == "15377.16"
    assert row["claimed_amount"] == "1031061.30"
    assert row["total_amount"] == "1059027.30"


@pytest.mark.parametrize("bad_kind", ["missing", "fabricated", "duplicate", "wrong_total", "wrong_role", "refund"])
def test_ambiguous_or_unsupported_components_are_held_for_review(bad_kind):
    payload, text = fixture()
    claim = payload["claims"][0]
    if bad_kind == "missing":
        claim["components"].pop(1)
    elif bad_kind == "fabricated":
        claim["components"][0]["amount"] = "999999.99"
    elif bad_kind == "duplicate":
        claim["components"].append(copy.deepcopy(claim["components"][0]))
    elif bad_kind == "wrong_total":
        claim["included_total"] = fact("999999.99", claim["decision_quote"])
    elif bad_kind == "wrong_role":
        claim["components"][2]["kind"] = "interest"
    else:
        old = claim["components"][-1]["quote"]
        quote = "Вернуть " + old
        text = text.replace(old, quote)
        claim["decision_quote"] = claim["decision_quote"].replace(old, quote)
        claim["included_total"]["quote"] = claim["decision_quote"]
        claim["components"][-1]["quote"] = quote
    fields = build(payload, text)
    row, = fields["claims"]["value"]
    if bad_kind in {"refund", "wrong_total"}:
        assert row["principal_debt"] == "213845.18"
        assert row["financial_sanctions"] == "13220.58"
        assert row["total_amount"] is None
        assert fields["total_claimed_amount"]["value"] == ("227065.76" if bad_kind == "refund" else None)
    else:
        assert fields["total_claimed_amount"]["value"] is None
        assert row["principal_debt"] is None
    assert review_requirement(0.99, profile_field_issues(fields, "rtk3"))[0]


def test_inn_is_bound_to_one_subject_and_never_padded():
    payload, text = fixture()
    payload["debtor_inn"] = fact("1234567890", payload["creditor_inn"]["quote"])
    fields = build(payload, text)
    assert fields["debtor_inn"]["value"] is None
    payload, text = fixture()
    shared = payload["debtor_inn"]["quote"] + " и " + payload["creditor_inn"]["quote"]
    payload["debtor_inn"]["quote"] = shared
    fields = build(payload, text + "\n" + shared)
    assert fields["debtor_inn"]["value"] is None


def test_rewritten_creditor_quote_recovers_only_with_same_admitted_party():
    payload, text = fixture()
    claim = payload["claims"][0]
    claim["decision_quote"] += " Требование кредитора ООО «Тест»."
    claim["included_total"]["quote"] = claim["decision_quote"]
    text += " Требование кредитора ООО «Тест»."
    payload["creditor"] = fact("ООО Тест", "кредитор ООО Тест — ИНН 1234567890")
    fields = build(payload, text)
    assert fields["creditor"]["value"] == "ООО «Тест»"
    assert fields["creditor_inn"]["value"] == "1234567890"
    assert "ИНН 1234567890" in fields["creditor"]["reasoning"]
    payload["creditor"] = fact("ООО Другой", "кредитор ООО Другой — ИНН 1111111111")
    text += " ООО «Другой» (ИНН 1111111111)."
    assert build(payload, text)["creditor"]["value"] is None


def test_act_date_uses_current_heading_and_kad_is_always_null():
    payload, text = fixture()
    text += " Заседание назначено на 09.10.2026."
    payload["inclusion_date"] = fact("09.10.2026", "Заседание назначено на 09.10.2026.")
    payload["kad_publication_date"] = payload["inclusion_date"].copy()
    fields = build(payload, text)
    assert fields["inclusion_date"]["value"] == "02.10.2026"
    assert fields["kad_publication_date"]["value"] is None


def test_name_quote_accepts_immediately_adjacent_debtor_role_and_ignores_snils():
    payload, text = fixture()
    quote = "гражданина Тестова (ИНН 012345678901)"
    payload["debtor_inn"] = fact("012345678901", quote)
    assert build(payload, text)["debtor_inn"]["value"] == "012345678901"
    # The first occurrence may lack a role; the operative repetition has it.
    quote = "Тестова (ИНН 012345678901)"
    text = quote + "\n" + text + "\nдолжника — " + quote
    payload["debtor_inn"] = fact("012345678901", quote)
    assert build(payload, text)["debtor_inn"]["value"] == "012345678901"
    payload, text = fixture()
    quote = "Тестова (ИНН 012345678901), СНИЛС 12345678901"
    text += "\nдолжника " + quote
    payload["debtor_inn"] = fact("012345678901", quote)
    assert build(payload, text)["debtor_inn"]["value"] == "012345678901"


@pytest.mark.parametrize("unknown_pledge", [False, True])
def test_standalone_verified_duty_is_attached_only_to_single_related_claim(unknown_pledge):
    payload, text = fixture(duty="")
    if unknown_pledge:
        payload["claims"][0].update(pledge_resolution="unknown", pledge_quote="")
    decision = "Учесть 8 177 руб. государственной пошлины отдельно."
    duty = copy.deepcopy(payload["claims"][0])
    duty.update(priority_queue=fact("Иное", "отдельно"), decision_quote=decision,
                components=[{"kind": "duty", "amount": "8 177", "quote": "8 177 руб. государственной пошлины"}],
                included_total=fact("8 177", decision), total_scope="with_duty")
    payload["claims"].append(duty)
    fields = build(payload, text + "\n" + decision)
    assert len(fields["claims"]["value"]) == 1
    assert fields["claims"]["value"][0]["pau_only_amount"] == "8177.00"
    assert fields["claims"]["value"][0]["total_amount"] == "235242.76"
    assert fields["total_claimed_amount"]["value"] == "227065.76"
    if unknown_pledge:
        assert fields["pledge_resolution"]["value"] is None
        assert review_requirement(1.0, profile_field_issues(fields, "rtk3"))[0]


def test_standalone_fee_does_not_cancel_secured_principal_status():
    payload, text = fixture(duty="")
    claim = payload["claims"][0]
    pledge = "как обеспеченное залогом транспортного средства"
    claim["decision_quote"] += "; " + pledge
    claim["included_total"]["quote"] = claim["decision_quote"]
    claim.update(pledge_resolution="yes", pledge_quote=pledge)
    text = text[:text.index("Включить")] + claim["decision_quote"]
    decision = "Учесть 86046 руб. государственной пошлины отдельно."
    duty = copy.deepcopy(claim)
    duty.update(priority_queue=fact("Иное", "отдельно"), decision_quote=decision,
                components=[{"kind": "duty", "amount": "86046", "quote": "86046 руб."}],
                included_total=fact("86046", decision), total_scope="with_duty",
                pledge_resolution="no", pledge_quote="")
    payload["claims"].append(duty)
    fields = build(payload, text + "\n" + decision)
    assert len(fields["claims"]["value"]) == 1
    assert fields["claims"]["value"][0]["pau_only_amount"] == "86046.00"
    assert fields["secured_by_pledge"]["value"] is True


def test_omitted_fee_requires_literal_award_and_same_named_creditor():
    payload, text = fixture(duty="")
    quote = ("Взыскать с должника в пользу ООО «Тест» расходы по оплате государственной пошлины "
             "в размере 11 932 руб. и признать данные расходы обоснованными в порядке пункта 3 статьи 137.")
    assert service.separately_awarded_fees(quote)[0][0] == service.money("11932")
    unrelated = quote.replace("и признать данные расходы обоснованными", "Включить другое требование")
    assert service.separately_awarded_fees(unrelated) == []
    result = build(payload, text + "\n" + quote)
    assert result["claims"]["value"][0]["pau_only_amount"] == "11932.00"
    other = build(payload, text + "\n" + quote.replace("«Тест»", "«Другой»"))
    assert other["claims"]["value"][0]["pau_only_amount"] == "0.00"


def test_advisory_uncertainty_keeps_proven_amounts_but_requires_review():
    payload, text = fixture()
    payload["claims"][0]["uncertainty"] = "Пошлина учитывается отдельно от суммы ЕФРСБ."
    fields = build(payload, text)
    assert fields["total_claimed_amount"]["value"] == "227065.76"
    assert fields["claims"]["value"][0]["total_amount"] == "235242.76"
    assert review_requirement(0.99, profile_field_issues(fields, "rtk3"))[0]


def test_model_omitted_printed_total_keeps_supported_components_with_review():
    payload, text = fixture()
    payload["claims"][0]["included_total"] = fact(None, "")
    result = build(payload, text)
    assert result["claims"]["value"][0]["principal_debt"] == "213845.18"
    assert result["total_claimed_amount"]["value"] == "227065.76"
    assert "не сверенные" in result["claims"]["validation_issue"]
    assert review_requirement(0.99, profile_field_issues(result, "rtk3"))[0]


@pytest.mark.parametrize("wrong_link", [False, True])
def test_2332_earlier_breakdown_must_match_admitted_total(wrong_link):
    payload, text = fixture([
        ("principal", "450 848,07", "450 848,07 руб. – просроченный основной долг"),
        ("interest", "50 468,36", "50 468,36 руб. – просроченные проценты"),
        ("sanction", "4 068,70", "4 068,70 руб. - неустойка"),
    ], total="505 385,13", duty="11 932")
    claim = payload["claims"][0]
    body_total = "505 385,13" if not wrong_link else "1 001 008,01"
    body = f"По договору №1427470 задолженность {body_total} рублей: " + "; ".join(
        c["quote"] for c in claim["components"] if c["kind"] != "duty")
    decision = ("Включить в третью очередь требования в размере 505 385,13 руб. "
                "Взыскать 11 932 руб. государственной пошлины.")
    excluded = ("Производство по заявлению о включении задолженности по договору №347971 "
                "в сумме 1 001 008,01 руб. и признании требования обеспеченным залогом прекратить.")
    claim.update(decision_quote=decision, breakdown_quote=body,
                 included_total=fact("505 385,13", decision))
    text = text[:text.index("Включить")] + body + "\n" + decision + "\n" + excluded
    result = build(payload, text)
    row = result["claims"]["value"][0]
    if wrong_link:
        assert row["principal_debt"] is None
        assert review_requirement(0.99, profile_field_issues(result, "rtk3"))[0]
    else:
        assert row["principal_debt"] == "501316.43"
        assert row["financial_sanctions"] == "4068.70"
        assert row["total_amount"] == "517317.13"
        assert result["secured_by_pledge"]["value"] is False


def test_2064_current_fee_is_excluded_not_added_twice():
    payload, text = fixture([
        ("principal", "14 995,38", "14 995,38 руб. основной долг"),
        ("interest", "5 137,18", "5 137,18 руб. проценты"),
        ("sanction", "312,17", "312,17 руб. неустойка"),
    ], total="20 444,73", duty="")
    claim = payload["claims"][0]
    claim["decision_quote"] = claim["decision_quote"].replace("в третью очередь", "за реестром")
    claim["priority_queue"] = fact("За реестром", "за реестром")
    claim["included_total"] = fact("20 444,73", claim["decision_quote"])
    text = text[:text.index("Включить")] + claim["decision_quote"]
    excluded = ("Прекратить производство по заявлению в части включения "
                "2000 рублей государственной пошлины (является текущим платежом).")
    text += "\n" + excluded
    row = build(payload, text)["claims"]["value"][0]
    assert row["principal_debt"] == "20132.56"
    assert row["claimed_amount"] == "20444.73"
    assert row["pau_only_amount"] == "0.00"
    claim["components"].append({"kind": "duty", "amount": "2000",
                                "quote": "2000 рублей государственной пошлины"})
    # Even if the model includes the excluded paragraph in its decision excerpt,
    # literal support must not make that current fee an admitted component.
    claim["decision_quote"] += "\n" + excluded
    claim["included_total"]["quote"] = claim["decision_quote"]
    assert build(payload, text)["claims"]["value"][0]["total_amount"] is None


def test_prior_awarded_cost_is_in_admitted_principal_once():
    payload, text = fixture([
        ("principal", "4500", "4500 руб. основного долга"),
        ("interest", "6470,89", "6470,89 руб. процентов"),
        ("sanction", "279,11", "279,11 руб. неустойки"),
        ("prior_cost", "225", "225 руб. государственной пошлины"),
    ], total="11475", duty="")
    suffix = " Требование установлено судебным приказом от 01.02.2025."
    text += suffix
    claim = payload["claims"][0]
    claim["decision_quote"] += suffix
    claim["included_total"]["quote"] += suffix
    row = build(payload, text)["claims"]["value"][0]
    assert row["principal_debt"] == "11195.89"
    assert row["financial_sanctions"] == "279.11"
    assert row["pau_only_amount"] == "0.00"
    assert row["total_amount"] == "11475.00"


def test_dismissed_mortgage_does_not_cancel_included_vehicle_pledge():
    payload, text = fixture()
    excluded = "Прекратить производство по ипотечному требованию в размере 5768697,95 руб."
    pledge = "как требования, обеспеченные залогом транспортного средства"
    claim = payload["claims"][0]
    claim["decision_quote"] += "; " + pledge
    claim["included_total"]["quote"] = claim["decision_quote"]
    claim.update(pledge_resolution="yes", pledge_quote=pledge)
    text = text[:text.index("Включить")] + excluded + "\n" + claim["decision_quote"]
    result = build(payload, text)
    assert result["secured_by_pledge"]["value"] is True
    assert result["total_claimed_amount"]["value"] == "227065.76"


@pytest.mark.parametrize("resolution,wording,valid", [
    ("yes", "как обеспеченные залогом", True),
    ("yes", "как необеспеченные залогом", False),
    ("no", "как не обеспеченные залогом", True),
    ("separated", "вопрос о залоге рассмотреть отдельно", True),
    ("unknown", "", False),
])
def test_final_pledge_status_not_just_word_pledge(resolution, wording, valid):
    payload, text = fixture()
    claim = payload["claims"][0]
    suffix = "; " + wording
    text += suffix
    claim["decision_quote"] += suffix
    claim["included_total"]["quote"] += suffix
    claim.update(pledge_resolution=resolution, pledge_quote=wording)
    result = build(payload, text)
    if valid:
        assert profile_field_issues(result, "rtk3") == []
        assert result["secured_by_pledge"]["value"] is (resolution == "yes")
    else:
        assert review_requirement(0.99, profile_field_issues(result, "rtk3"))[0]


@pytest.mark.parametrize("resolution,wording", [
    ("unknown", ""),
    ("yes", "как не обеспеченные залогом"),
    ("separated", "как обеспеченные залогом"),
    ("no", "как обеспеченные залогом"),
    ("yes", "Цитата о залоге отсутствует в документе"),
])
def test_uncertain_pledge_preserves_independently_verified_money(resolution, wording):
    payload, text = fixture()
    claim = payload["claims"][0]
    if not wording.startswith("Цитата"):
        suffix = "; " + wording
        text += suffix
        claim["decision_quote"] += suffix
        claim["included_total"]["quote"] += suffix
    claim.update(pledge_resolution=resolution, pledge_quote=wording)
    fields = build(payload, text)
    assert fields["total_claimed_amount"]["value"] == "227065.76"
    assert fields["claims"]["value"][0] == {
        "priority_queue": "3 очередь", "principal_debt": "213845.18", "financial_sanctions": "13220.58",
        "contract_number": None, "pledge_resolution": None, "secured_by_pledge": None,
        "pau_only_amount": "8177.00", "claimed_amount": "227065.76", "total_amount": "235242.76",
        "is_salary_or_severance": False,
    }
    assert fields["pledge_resolution"]["value"] is None
    assert fields["secured_by_pledge"]["value"] is None
    issues = profile_field_issues(fields, "rtk3")
    assert review_requirement(1.0, issues) == (True, "rtk3_requires_review")
    assert not any(i.field_name == "total_claimed_amount" for i in issues)


@pytest.mark.parametrize("bad_kind", ["components_incomplete", "claims_incomplete", "wrong_total",
                                      "fabricated_component", "duplicate", "invalid_quote", "queue"])
def test_unknown_pledge_does_not_relax_money_or_completeness_guards(bad_kind):
    payload, text = fixture()
    claim = payload["claims"][0]
    claim.update(pledge_resolution="unknown", pledge_quote="")
    if bad_kind == "components_incomplete":
        claim["components_complete"] = False
    elif bad_kind == "claims_incomplete":
        payload["claims_complete"] = False
    elif bad_kind == "wrong_total":
        claim["included_total"]["value"] = "1.00"
    elif bad_kind == "fabricated_component":
        claim["components"][0]["amount"] = "1.00"
    elif bad_kind == "duplicate":
        claim["components"].append(copy.deepcopy(claim["components"][0]))
    elif bad_kind == "invalid_quote":
        claim["decision_quote"] = "Включить несуществующее требование."
    else:
        claim["priority_queue"] = fact("Иное", "Несуществующая очередь")
    fields = build(payload, text)
    assert fields["total_claimed_amount"]["value"] is None
    if bad_kind == "wrong_total":
        row, = fields["claims"]["value"]
        assert row["principal_debt"] == "213845.18" and row["financial_sanctions"] == "13220.58"
        assert row["claimed_amount"] is row["total_amount"] is None
    elif bad_kind != "claims_incomplete":
        assert fields["claims"]["value"][0]["principal_debt"] is None
    assert review_requirement(1.0, profile_field_issues(fields, "rtk3"))[0]


@pytest.mark.parametrize("invalid_second", [False, True])
def test_unknown_pledge_keeps_each_proven_row_but_not_an_incomplete_global_total(invalid_second):
    payload, text = fixture()
    payload["claims"][0].update(pledge_resolution="unknown", pledge_quote="")
    decision = "Включить во вторую очередь требование 200 руб. основного долга."
    second = copy.deepcopy(payload["claims"][0])
    second.update(priority_queue=fact("2 очередь", "вторую очередь"), decision_quote=decision,
                  components=[{"kind": "principal", "amount": "200", "quote": "200 руб. основного долга"}],
                  included_total=fact("200", decision), components_complete=not invalid_second,
                  pledge_resolution="no", pledge_quote="")
    payload["claims"].append(second)
    fields = build(payload, text + "\n" + decision)
    assert fields["claims"]["value"][0]["claimed_amount"] == "227065.76"
    assert fields["total_claimed_amount"]["value"] == (None if invalid_second else "227265.76")
    assert fields["claims"]["value"][1]["claimed_amount"] == (None if invalid_second else "200.00")
    assert fields["secured_by_pledge"]["value"] is None
    assert review_requirement(1.0, profile_field_issues(fields, "rtk3"))[0]


def test_kad_is_null_without_an_external_data_issue():
    payload, text = fixture()
    payload["kad_publication_date"] = payload["inclusion_date"].copy()
    text = text.replace("Дата публикации в КАД: 05.10.2026", "Электронная подпись: 05.10.2026")
    fields = build(payload, text)
    assert fields["kad_publication_date"]["value"] is None
    assert not review_requirement(0.99, profile_field_issues(fields, "rtk3"))[0]
    assert profile_field_issues(fields, "rtk3") == []


@pytest.mark.parametrize("value,document,main", [
    ("A 15 - 1277 - 1 / 26", "А15-1277-1/2026", "А15-1277/2026"),
    ("А56-21012/2026/тр.2", "А56-21012/2026/тр.2", "А56-21012/2026"),
    ("А63 – 26875/2025", "А63-26875/2025", "А63-26875/2025"),
])
def test_dispute_suffixes_are_not_lost(value, document, main):
    assert service.normalize_case(value) == (document, main)


@pytest.mark.parametrize("number,main", [
    ("А40-39320/2026-66-110", "А40-39320/2026"),
    ("А32-76906/2025-69/461-Б-2УТ", "А32-76906/2025"),
    ("А40-11404/26-78-36 Ф", "А40-11404/2026"),
])
def test_source_heading_recovers_extended_index_without_llm_quote(number, main):
    payload, text = fixture()
    payload["document_case_number"] = fact(None, "")
    text = text.replace("А15-4245-1/2026", number)
    fields = build(payload, text)
    assert fields["case_number"]["value"] == main
    assert fields["document_case_number"]["value"] == service.normalize_case(number)[0]


def test_two_different_heading_cases_are_not_selected_arbitrarily():
    assert service.source_case("Дело №А40-1/2026\nДело №А40-2/2026\nСуд в составе судьи") == (None, None, "")


def test_heading_suffix_does_not_take_first_letter_from_prose():
    assert service.source_case("Дело №А40-1/2026 Финансовый управляющий Тестов")[0] == "А40-1/2026"


@pytest.mark.parametrize("operative", [True, False])
def test_list_item_inherits_command_only_in_current_order(operative):
    payload, text = fixture([("principal", "57465,82", "57465,82 руб. основного долга")], "57465,82", duty="")
    claim = payload["claims"][0]
    item = "- во вторую очередь задолженность в размере 57465,82 руб. основного долга."
    claim.update(decision_quote=item, priority_queue=fact("2 очередь", "во вторую очередь"),
                 included_total=fact("57465,82", item))
    text = text[:text.index("Включить")] + ("ОПРЕДЕЛИЛ: " if operative else "Кредитор просил: ")
    text += "Признать обоснованными требования, в том числе:\n" + item
    row = build(payload, text)["claims"]["value"][0]
    assert row["principal_debt"] == ("57465.82" if operative else None)


def test_explicit_old_order_fee_overrides_model_duty_label():
    payload, text = fixture([
        ("principal", "20631", "20631 руб. основного долга"),
        ("duty", "2000", "2000 руб. расходов по уплате государственной пошлины по судебному приказу №2-10/2026"),
    ], total="22631", duty="")
    payload["claims"][0]["total_scope"] = "with_duty"
    result = build(payload, text)
    row = result["claims"]["value"][0]
    assert row["principal_debt"] == "22631.00"
    assert row["pau_only_amount"] == "0.00"
    assert result["total_claimed_amount"]["value"] == "22631.00"
    assert payload["claims"][0]["components"][1]["kind"] == "duty"  # input unchanged


def test_old_fee_origin_cannot_reclassify_current_fee_from_a_wide_quote():
    quote = "2000 руб. пошлины по судебному приказу; взыскать 5000 руб. государственной пошлины."
    assert not service.previous_cost(quote)
    assert service.previous_cost("2000 руб. пошлины\nпо судебному приказу №2-10/2026")


@pytest.mark.asyncio
async def test_absent_tax_ids_request_external_data_without_repeating_the_model(monkeypatch):
    payload, text = fixture()
    text = text.replace(" (ИНН 012345678901)", "").replace(" (ИНН 1234567890)", "")
    payload["debtor_inn"] = fact(None, "")
    payload["creditor_inn"] = fact(None, "")
    payload["creditor"] = fact("ООО «Тест»", "кредитора ООО «Тест»")
    gateway = MagicMock(return_value=SimpleNamespace(parsed=payload))
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    fields = await service.extract_rtk3(text, load_profile("rtk3"))
    gateway.assert_called_once()
    status, issues = validate_fields(fields, "rtk3", load_profile("rtk3"))
    assert status == "warnings"
    assert fields["debtor_inn"]["value"] is None
    assert all(i.code == "rtk3_external_data_required" for i in issues)
    assert review_requirement(1.0, issues) == (True, "rtk3_external_data_required")
    # Missing enrichment must not hide a higher-priority monetary error.
    fields["claims"]["value"][0]["total_amount"] = "1.00"
    status, issues = validate_fields(fields, "rtk3", load_profile("rtk3"))
    assert status == "errors"
    assert review_requirement(1.0, issues) == (True, "rtk3_requires_review")


def test_separate_fee_award_with_vzyskat_is_attached_to_one_claim():
    payload, text = fixture(duty="")
    decision = "Взыскать 5798 руб. государственной пошлины в порядке пункта 3 статьи 137."
    fee = copy.deepcopy(payload["claims"][0])
    fee.update(decision_quote=decision, priority_queue=fact("Иное", "пункта 3 статьи 137"),
               components=[dict(kind="duty", amount="5798", quote="5798 руб. государственной пошлины")],
               included_total=fact("5798", decision), total_scope="with_duty")
    payload["claims"].append(fee)
    rows = build(payload, text+"\n"+decision)["claims"]["value"]
    assert len(rows) == 1
    assert rows[0]["pau_only_amount"] == "5798.00"


def test_same_queue_contracts_keep_their_own_validated_amounts():
    payload, text = fixture(duty="")
    second, _ = fixture([("principal", "123", "123 руб. основного долга")], "123", duty="")
    payload["claims"].extend(second["claims"])
    text += "\n" + second["claims"][0]["decision_quote"]
    rows = build(payload, text)["claims"]["value"]
    assert [row["claimed_amount"] for row in rows] == ["227065.76", "123.00"]
    assert build(payload, text)["total_claimed_amount"]["value"] == "227188.76"
    payload["claims"][1]["components"][0]["amount"] = "124"
    result = build(payload, text)
    assert [row["claimed_amount"] for row in result["claims"]["value"]] == ["227065.76", None]
    assert result["total_claimed_amount"]["value"] is None


def test_evidence_keeps_conflicting_pledges_on_separate_contracts():
    payload, text = fixture(duty="")
    lines = []
    claims = []
    for number, amount, pledge, wording in (
        ("A-1", "100", "yes", "как обеспеченные залогом"),
        ("A-2", "200", "no", "как не обеспеченные залогом"),
    ):
        component = f"{amount} руб. основного долга"
        line = f"Включить в третью очередь требования по кредитному договору № {number} в размере {component}, {wording}."
        claim = copy.deepcopy(payload["claims"][0])
        claim.update(
            decision_quote=line, components=[{"kind": "principal", "amount": amount, "quote": component}],
            included_total=fact(amount, line), pledge_resolution=pledge, pledge_quote=wording, salary_quote=line,
        )
        lines.append(line)
        claims.append(claim)
    payload["claims"] = claims
    text = text[:text.index("Включить")] + "ОПРЕДЕЛИЛ:\n" + "\n".join(lines)
    result = build(payload, text)
    assert [(row["contract_number"], row["pledge_resolution"]) for row in result["claims"]["value"]] == [
        ("A-1", "yes"), ("A-2", "no"),
    ]
    assert result["total_claimed_amount"]["value"] == "300.00"
    assert result["pledge_resolution"]["value"] is None
    assert result["secured_by_pledge"]["value"] is None
    assert profile_field_issues(result, "rtk3") == []


def test_separate_sanctions_accounting_is_not_outside_register():
    payload, text = fixture()
    quote = "Учесть отдельно после погашения основного долга и процентов"
    text += " " + quote
    claim = payload["claims"][0]
    claim["decision_quote"] += " " + quote
    claim["priority_queue"] = fact("За реестром", quote)
    result = build(payload, text)
    assert result["total_claimed_amount"]["value"] is None
    assert "не подтверждает" in result["claims"]["reasoning"]


def test_two_queues_stay_separate_and_order_does_not_change_totals():
    payload, text = fixture()
    second, extra = fixture([("principal", "100", "100 руб. основного долга")], "100", duty="")
    claim = second["claims"][0]
    claim["priority_queue"] = fact("2 очередь", "вторую очередь")
    claim["decision_quote"] = claim["decision_quote"].replace("третью", "вторую")
    claim["salary_quote"] = claim["decision_quote"]
    claim["included_total"]["quote"] = claim["decision_quote"]
    payload["claims"].append(claim)
    text += "\n" + claim["decision_quote"]
    result = build(payload, text)
    assert [r["priority_queue"] for r in result["claims"]["value"]] == ["3 очередь", "2 очередь"]
    assert result["total_claimed_amount"]["value"] == "227165.76"
    assert profile_field_issues(result, "rtk3") == []
    payload["claims"].reverse()
    assert build(payload, text)["total_claimed_amount"] == result["total_claimed_amount"]


def test_legacy_arithmetic_error_forces_review_without_mutation():
    old = {"claims": {"value": [{"principal_debt": 147496.3, "financial_sanctions": 46.71,
                                "total_amount": 194201.96}]}}
    snapshot = copy.deepcopy(old)
    issues = profile_field_issues(old, "rtk3")
    assert review_requirement(0.99, issues)[0]
    assert old == snapshot


@pytest.mark.asyncio
async def test_legacy_dispatch_uses_profile_model_and_one_gateway_call(monkeypatch):
    payload, text = fixture()
    gateway = MagicMock(return_value=SimpleNamespace(parsed=payload))
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    monkeypatch.setattr(service, "get_settings", lambda: SimpleNamespace(
        router_ai_api_key="test-router-key", router_ai_base_url="https://router.invalid/v1"))
    from ocr_platform.services.document_intel_service import simple_extract_fields
    profile = copy.deepcopy(load_profile("rtk3"))
    profile["extraction_mode"] = "evidence_components"
    profile["models"]["llm_extraction"]["model"] = "google/gemini-4-argon"
    fields = await simple_extract_fields(text, profile, "rtk3", "run", "doc")
    assert fields["total_claimed_amount"]["value"] == "227065.76"
    gateway.assert_called_once()
    assert gateway.call_args.kwargs["models"] == ["google/gemini-4-argon"]
    assert gateway.call_args.kwargs["user_content"] == text
    assert gateway.call_args.kwargs["api_key"] == "test-router-key"
    assert gateway.call_args.kwargs["base_url"] == "https://router.invalid/v1"


@pytest.mark.asyncio
async def test_schema_failure_is_reviewable_not_individual_guessing(monkeypatch):
    monkeypatch.setattr(service, "call_llm_json_with_fallback", MagicMock(return_value=SimpleNamespace(parsed={"bad": True})))
    fields = await service.extract_rtk3("document", load_profile("rtk3"))
    assert all(info["value"] is None for info in fields.values())
    assert review_requirement(1.0, profile_field_issues(fields, "rtk3"))[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_kad", [False, True])
@pytest.mark.parametrize("unknown_pledge", [False, True])
async def test_v2_worker_storage_webhook_and_get_share_validation(monkeypatch, tmp_path, missing_kad, unknown_pledge):
    from unittest.mock import AsyncMock

    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from ocr_platform.orchestration import run_processor as worker
    from ocr_platform.storage import models, repository

    payload, text = fixture()
    if unknown_pledge:
        payload["claims"][0].update(pledge_resolution="unknown", pledge_quote="")
    if missing_kad:
        payload["kad_publication_date"] = fact(None, "")
        text = text.replace("Дата публикации в КАД: 05.10.2026", "")
    original = build(payload, text)
    for optional in ("grounds", "grounds_ocr"):
        original[optional]["value"] = None
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    models.Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(repository, "get_session", sessions)
    monkeypatch.setattr(repository, "init_db", lambda: None)
    monkeypatch.setattr(worker, "get_pipeline_tracer", MagicMock())
    monkeypatch.setattr(worker, "mlflow_run", lambda *a, **kw: nullcontext())
    for name in ["mlflow_set_tag", "mlflow_log_metric", "mlflow_log_param", "mlflow_log_text"]:
        monkeypatch.setattr(worker, name, MagicMock())
    monkeypatch.setattr(worker.document_intel_service, "simple_extract_fields",
                        AsyncMock(return_value=copy.deepcopy(original)))
    webhook = AsyncMock()
    monkeypatch.setattr(worker, "_trigger_webhook_safely", webhook)
    path = tmp_path / "ruling.txt"
    path.write_text(text, encoding="utf-8")
    with sessions() as session:
        session.add(models.Document(id="doc-v2", source_type="external", document_type="rtk3"))
        session.add(models.DocumentFile(document_id="doc-v2", storage_path=str(path), file_type="text"))
        session.add(models.PipelineRun(id="run-v2", document_id="doc-v2", profile_id="rtk3", status="queued",
                                       webhook_url="https://callback.invalid"))
        session.commit()
    try:
        await worker._process_pipeline_run_impl("run-v2")
        sent = webhook.await_args.args[1]
        if not unknown_pledge:
            assert sent["fields"]["secured_by_pledge"]["value"] is False
            assert sent["semantic_confidence_score"] == 1.0
            assert sent["overall_quality_score"] == 0.9
        with sessions() as session:
            score = session.query(models.QualityScore).one()
            assert score.overall_score == sent["overall_quality_score"]
            score.overall_score = 0.746
            session.commit()
        from ocr_platform.api.main import app
        with TestClient(app) as client:
            response = client.get("/documents/doc-v2/result")
        assert response.status_code == 200
        returned = response.json()
        for key in ["overall_quality_score", "validation_status", "validation_issues",
                    "human_review_required", "human_review_reason"]:
            assert sent[key] == returned[key]
        assert returned["human_review_required"] is unknown_pledge
        assert returned["validation_status"] == ("errors" if unknown_pledge else "ok")
        if unknown_pledge:
            assert returned["fields"]["secured_by_pledge"]["value"] is None
            assert returned["fields"]["total_claimed_amount"]["value"] == "227065.76"
        assert returned["fields"]["claims"]["value"][0]["total_amount"] == "235242.76"
        assert returned["fields"]["debtor_inn"]["value"] == "012345678901"
        with sessions() as session:
            assert session.query(models.QualityScore).one().overall_score == 0.746
            assert session.query(models.StructuredVersion).one().data == {
                **original, "processing_started_at": sent["fields"]["processing_started_at"]["value"]}
    finally:
        engine.dispose()
