from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from ocr_platform.orchestration.router import load_profile
from ocr_platform.services import case_lookup as lookup
from ocr_platform.services import document_intel_service, extraction_agent
from ocr_platform.services.validation_service import review_requirement, validate_fields


@pytest.mark.parametrize("heading", [
    "Дело № А01-123/2026", "Дело номер: А01-123/2026", "Номер дела: А01-123/2026",
    "Де ло: номер A01 – 123 / 26", "По делу А01-123/2026\nДело № А01-123/2026",
    "Дело N А01-123/2026\nПрошу\nДело № А02-22/2024",
], ids=["sign", "word", "reverse", "spaces", "repeat", "history"])
def test_rtk_labels(heading):
    pattern = load_profile("rtk")["fields"]["case_number"]["regex_pattern"]
    assert lookup.rtk_case_field(heading, pattern)["value"] == "А01-123/2026"


@pytest.mark.parametrize("text", [
    "Дело № А01-123/20267", "Дело № А01-123/202", "Дело № А01-123/2026 и дело № А02-2/2026",
    "Дело номер А01-1/2026 и А02-2/2026\nЗАЯВЛЕНИЕ",
    "Дело номер А01-123/2026 и А02124/2026\nЗАЯВЛЕНИЕ",
    "Дело номер А02124/2026 и А01-123/2026\nЗАЯВЛЕНИЕ",
    "По решению суда по делу № А01-123/2026", "Прошу\nДело № А01-123/2026",
])
def test_bad_heading(text):
    pattern = load_profile("rtk")["fields"]["case_number"]["regex_pattern"]
    assert lookup.rtk_case_field(text, pattern)["value"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["rtk", "rtk2"])
@pytest.mark.parametrize("mode", [
    "found", "missing", "ambiguous", "invented", "bad_quote", "too_long", "reference",
    "no_reply", "timeout", "malformed", "null", "empty", "substring", "conflict",
])
async def test_lookup(monkeypatch, profile, mode, field_judge):
    raw = "A01 – 123 / 26-2"
    quote = "Банкротство: " + raw
    text = quote
    if mode == "found":
        text = "Дело № А01-123/2026"
    if mode == "ambiguous":
        text += "\nРегистрация А02-888/2025"
    if mode == "reference":
        text = "По решению суда " + quote
    if mode == "empty":
        text = ""
    if mode == "too_long":
        text = quote = quote + " " * 241
    if mode == "substring":
        text += "9"
    if mode == "conflict":
        text = quote = quote + " А01-555/2026"
    data = {"case_number": raw, "quote": quote}
    if mode == "invented":
        data["case_number"] = "А01-124/2026"
    if mode == "bad_quote":
        data["quote"] = "Не в тексте"
    if mode == "null":
        data = {"case_number": None, "quote": None}
    if mode == "malformed":
        data["creditor"] = "unexpected"
    gateway = MagicMock(return_value=None if mode == "no_reply" else SimpleNamespace(parsed=data))
    if mode == "timeout":
        gateway.side_effect = TimeoutError()
    monkeypatch.setattr(lookup, "call_llm_json_with_fallback", gateway)
    config = load_profile(profile).copy()
    config["fields"] = {"case_number": config["fields"]["case_number"]}
    result = await document_intel_service.simple_extract_fields(text, config, profile, "run", "doc")
    case = result["case_number"]
    if mode in {"found", "empty"}:
        gateway.assert_not_called()
    else:
        gateway.assert_called_once()
        args = gateway.call_args.kwargs
        assert args["models"] == ["deepseek/deepseek-v4.1-flash-1214"]
        assert args["profile_id"] == profile and args["user_content"] == text
        assert args["response_schema"] == {"type": "json_object"}
        assert "case_number" in args["system_prompt"]
    if mode == "found":
        assert case["value"] == "А01-123/2026" and case["source"] in {"regex", "header"}
    elif mode == "missing":
        assert case["value"] == ("А01-123/2026-2" if profile == "rtk" else "А01-123/2026")
        assert case["source"] == "case_number_llm"
    else:
        rejected = mode in {"ambiguous", "invented", "bad_quote", "too_long", "reference", "substring", "conflict"}
        assert case["value"] == (data["case_number"] if rejected else None)
        assert field_judge.call_count == int(rejected)
        status, issues = validate_fields(result, profile, config)
        assert status == "errors" and review_requirement(1, issues)[0]
        assert sum(issue.field_name == "case_number" for issue in issues) == 1


@pytest.mark.asyncio
async def test_keep_fields(monkeypatch):
    cfg = load_profile("rtk")
    original = {"value": "100.00", "confidence": 1.0}
    result = {"claims_amount": original, "case_number": {"value": None}}
    monkeypatch.setattr(extraction_agent, "_run_agent_extraction_impl", AsyncMock(return_value=result))
    gateway = MagicMock(return_value=None)
    monkeypatch.setattr(lookup, "call_llm_json_with_fallback", gateway)
    subset = {k: cfg["fields"][k] for k in result}
    out = await extraction_agent.run_agent_extraction("Шапка", subset, "rtk", cfg)
    assert out["claims_amount"] == original and gateway.call_count == 1


@pytest.mark.parametrize("name", ["grounds", "claims_amount", "creditor"])
def test_single_issue(name):
    config = load_profile("rtk")
    fields = {k: {"value": "ok"} for k in config["fields"]}
    fields.update(case_number={"value": None}, creditor_inn={"value": None})
    fields[name] = {"value": None, "empty_field_retries": 3}
    status, issues = validate_fields(fields, "rtk", config)
    assert status == "errors" and review_requirement(1, issues) == (True, "required_field_retry_exhausted")
    assert sorted((x.field_name, x.code) for x in issues) == sorted([
        (name, "required_field_retry_exhausted"), ("case_number", "missing_required_field"),
    ])


@pytest.mark.asyncio
async def test_rtk3_request(monkeypatch):
    from ocr_platform.services import rtk3_regex_jev as service

    quote = "Банкротство А01-123/2026-2"
    text = "Судья: Тестов И.И.\n" + quote + "\nРассмотрев заявление"
    gateway = MagicMock(return_value=SimpleNamespace(parsed={"case_number": "А01-123/2026-2", "quote": quote}))
    monkeypatch.setattr(lookup, "call_llm_json_with_fallback", gateway)
    gemini = AsyncMock(return_value={"claims": []})
    monkeypatch.setattr(service, "_gemini", gemini)
    monkeypatch.setattr(service, "_verify", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "_enrich_creditor_inn", AsyncMock(return_value=None))
    fields = await service.extract_fields(text, load_profile("rtk3"))
    assert {"case_number", "document_case_number"}.isdisjoint(gemini.await_args_list[0].args[3])
    assert gateway.call_args.kwargs["models"] == ["deepseek/deepseek-v4.1-flash-1214"]
    assert gateway.call_args.kwargs["user_content"] == text
    assert fields["case_number"]["extraction_route"] == "deepseek"
    assert fields["case_number"]["value"] == "А01-123/2026"
    assert fields["document_case_number"]["value"] == "А01-123/2026-2"


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["«Ф»", "-ТР.1", "-УТ", "-1-2Ф", "/12", " - 2", " / 12", "‑2"])
@pytest.mark.parametrize("truncated", [True, False])
async def test_rtk3_suffix(monkeypatch, suffix, truncated):
    from ocr_platform.services.rtk3_regex_jev import _recover_numbers

    base = "А01-123/2026"
    text = "Банкротство " + base + suffix
    gateway = MagicMock(return_value=SimpleNamespace(parsed={
        "case_number": base if truncated else base + suffix, "quote": text,
    }))
    monkeypatch.setattr(lookup, "call_llm_json_with_fallback", gateway)
    fields = {k: {"value": None} for k in ("case_number", "document_case_number")}
    await _recover_numbers(text, {"provider": "router_ai"}, fields)
    assert fields["case_number"]["value"] == (None if truncated else base)
    assert fields["document_case_number"]["value"] == (None if truncated else base + suffix.strip("«»").replace(" ", "").replace("‑", "-"))


@pytest.mark.asyncio
@pytest.mark.parametrize("valid", [False, True])
async def test_court_evidence(monkeypatch, valid):
    from ocr_platform.services import court_regex_jev, court_selective_llm

    cfg = load_profile("court_decision_ru").copy()
    cfg["fields"] = {"case_number": cfg["fields"]["case_number"]}
    text = "Арбитражный суд\nБанкротство А01-123/2026"
    reply = {"value": "А01-123/2026" if valid else "А01-888/2026", "evidence": text if valid else "Арбитражный суд",
             "reasoning": "Проверка", "confidence": .95, "ambiguous": False}
    gateway = MagicMock(return_value=SimpleNamespace(parsed={"case_number": reply}, winner_model=lookup.CASE_MODEL))
    monkeypatch.setattr(court_selective_llm, "call_llm_json_with_fallback", gateway)
    monkeypatch.setattr(court_selective_llm, "get_field_instruction", lambda *a, **k: k["default"])
    monkeypatch.setattr(court_regex_jev, "extract_court_candidates",
                        lambda *a, **k: SimpleNamespace(fields={}, problems={}))
    text += "\nРассмотрев заявление\n" + "Описание дела.\n" * 900 + "Подпись судьи"
    fields = await court_regex_jev.extract_court_regex_jev(text, cfg, document_id="d", pipeline_run_id="r")
    assert all(c.kwargs["user_content"] == text for c in gateway.call_args_list)
    assert gateway.call_count and all(c.kwargs["models"] == [lookup.CASE_MODEL] for c in gateway.call_args_list)
    assert fields["case_number"]["value"] == ("А01-123/2026" if valid else None)
    status, issues = validate_fields(fields, "court_decision_ru", cfg)
    assert (status, len(issues)) == (("ok", 0) if valid else ("errors", 1))


def test_jev_review_visible():
    from ocr_platform.services.validation_service import profile_field_issues

    fields = {name: {"value": None, "validation_issue": "Проверить срок", "extraction_method": "court_ambiguity_jev"}
              for name in ("early_report_required", "early_report_deadline")}
    issues = profile_field_issues(fields, "court_decision_ru")
    assert len(issues) == 2 and review_requirement(1, issues)[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [False, True])
async def test_jev_budget(monkeypatch, timeout):
    from ocr_platform.services import ambiguity_jev, rtk3_ambiguity

    cfg = load_profile("rtk3")["models"]["verification"]
    answers = {k: {"type": "noul", "noul": .99} for k in ("principal_debt", "principal_debt_unique")}
    gateway = MagicMock(return_value=SimpleNamespace(parsed={"answers": answers}))
    if timeout:
        gateway.side_effect = TimeoutError()
    monkeypatch.setattr(ambiguity_jev, "call_llm_json_with_fallback", gateway)

    @rtk3_ambiguity.bounded_verification
    async def run():
        return [await rtk3_ambiguity.confirm("principal_debt", str(n), "Суммы", "1", cfg)
                for n in [0, *range(12)]]

    for count in (1, 2):
        result = await run()
        assert sum(result) == (0 if timeout else 9)
        assert gateway.call_count == count * (1 if timeout else 8)


@pytest.mark.asyncio
async def test_private_context(monkeypatch):
    from ocr_platform.services import ambiguity_jev, rtk_identity

    gateway = AsyncMock()
    monkeypatch.setattr(ambiguity_jev, "verify", gateway)
    text = "инн 1234567890, тел. 0000000, исправленный инн 1234567891"
    assert not await rtk_identity._resolve_inn("Пример", [text], {"1234567890", "1234567891"},
                                              "1234567890", False, {})
    name = "ООО «Север»"
    bank = "Кредитор: ООО «Север» (обслуживающий банк ООО «Юг» ИНН 1234567890, исправленный ИНН 1234567891)"
    registry = MagicMock(return_value=[])
    monkeypatch.setattr(rtk_identity, "_registry", registry)
    fields = {"creditor": {"value": name}, "creditor_inn": {"value": "1234567891"}}
    await rtk_identity.verify_creditor(bank, fields, verification=load_profile("rtk")["models"]["verification"])
    assert fields["creditor_inn"]["value"] is None and fields["creditor_inn"]["validation_issue"]
    registry.assert_not_called()
    gateway.assert_not_awaited()


@pytest.mark.parametrize("number", ["А01-123/26Ф", "А01-123/26/2", "А01-123/2026/12"])
def test_short_year(number):
    text = "Банкротство " + number
    answer = lookup.CaseReply(case_number=number, quote=text)
    assert lookup._confirmed(answer, text, "rtk2") == "А01-123/2026"


@pytest.mark.parametrize("profile,name", [("rtk2", "decision_date"), ("rtk3", "debtor_inn")])
def test_one_specific_issue(profile, name):
    from ocr_platform.services.rtk3_evidence import VERSION

    fields = {name: {"value": None, "validation_issue": "Проверить реквизит", "source": VERSION}}
    status, issues = validate_fields(fields, profile, load_profile(profile))
    assert status == "errors"
    assert [issue.message for issue in issues if issue.field_name == name] == ["Проверить реквизит"]
    assert any(issue.field_name == "case_number" for issue in issues)


@pytest.mark.asyncio
@pytest.mark.parametrize("heading", [
    "По решению суда по делу №\n", "По решению суда по\nделу № ",
    "По решению суда от 01.01.2025\nпо делу номер ",
])
async def test_wrapped_reference(monkeypatch, heading, field_judge):
    config = load_profile("rtk").copy()
    config["fields"] = {"case_number": config["fields"]["case_number"]}
    raw = "А01-123/2026"
    gateway = MagicMock(return_value=SimpleNamespace(parsed={"case_number": raw, "quote": raw}))
    monkeypatch.setattr(lookup, "call_llm_json_with_fallback", gateway)
    result = await document_intel_service.simple_extract_fields(heading + raw, config, "rtk", "run", "doc")
    gateway.assert_called_once()
    field_judge.assert_called_once()
    assert result["case_number"]["value"] == raw
    status, issues = validate_fields(result, "rtk", config)
    assert status == "errors" and review_requirement(1, issues)[0]


@pytest.mark.asyncio
async def test_no_header(monkeypatch):
    gateway = MagicMock()
    monkeypatch.setattr(lookup, "call_llm_json_with_fallback", gateway)
    fields = {}
    await lookup.recover_case("Прошу\nДело № А02-22/2024", "rtk", fields, {"provider": "router_ai"})
    gateway.assert_not_called()
    assert fields == {}


def test_truncated_year():
    pattern = load_profile("rtk")["fields"]["case_number"]["regex_pattern"]
    text = "Дело № А01-123/20".rjust(10000) + "26"
    assert lookup.rtk_case_field(text, pattern)["value"] is None
    assert lookup.rtk_case_field(text.lstrip(), pattern)["value"] == "А01-123/2026"


def test_full_case_index():
    pattern = load_profile("rtk")["fields"]["case_number"]["regex_pattern"]
    standalone = "Договор № 123 от 10.02.2025\nДело № А01-123/2026"
    assert lookup.rtk_case_field(standalone, pattern)["value"] == "А01-123/2026"
    assert lookup.rtk_case_field("Дело номер А01-1/2026 и А01-1/2026", pattern)["value"] == "А01-1/2026"
    for label in ("Кредитор: ООО «Договор»", "Документ: кредитный договор"):
        assert lookup.rtk_case_field(label + "\nДело № А01-123/2026", pattern)["value"] == "А01-123/2026"
    for raw in ("А01-123/2026/12", "А01-123/26/12", "А01-123/2026 / 12"):
        text = "Дело № " + raw
        full = "А01-123/2026/12"
        assert lookup.rtk_case_field(text, pattern)["value"] == full
        assert lookup._confirmed(lookup.CaseReply(case_number=raw, quote=text), text, "rtk") == full
        invented = lookup.CaseReply(case_number=full + "34", quote=text)
        assert lookup._confirmed(invented, text, "rtk") is None
        invented = lookup.CaseReply(case_number="А01-123/2026/2012", quote=text)
        assert lookup._confirmed(invented, text, "rtk") is None


def test_rtk3_year_check():
    raw = "А01-123/99"
    for answer in (raw, "А01-123/2099"):
        reply = lookup.CaseReply(case_number=answer, quote=raw)
        assert lookup._confirmed(reply, raw, "rtk3") is None


@pytest.mark.parametrize("tail", [
    " — 15.12.2026", " - 1200,00 руб.", " — 100 руб.", " — 15 декабря 2026 года", " — 100 тыс. руб.",
    " - 15/12/2026", " - 15-12-2026", " - 1/2/26", " - 2026-2-1",
    " - 2 стр.", " - 2 тома", " - 2 документа", " - 3 л.", " – 3 приложения",
    " — 3 очередь", " — 2 экземпляра", " - 3 очередь", " - 2 экземпляра",
    " — 100 (сто) рублей", " — 12 ч. 30 мин.", " - 100 (сто) рублей", " - 12 ч. 30 мин.",
    "г.", "года", " - 100руб.", " — 100₽", " — 100\u00a0руб.", " — 100%", " — 500 р.", " — 2026-12-15", " — 500 RUB",
])
def test_case_followed_by_date_or_amount(tail):
    number = "А01-123/2026"
    text = "Дело № " + number + tail
    pattern = load_profile("rtk")["fields"]["case_number"]["regex_pattern"]
    assert lookup.rtk_case_field(text, pattern)["value"] == number
    assert lookup._confirmed(lookup.CaseReply(case_number=number, quote=text), text, "rtk") == number


@pytest.mark.asyncio
async def test_inline_attachment(monkeypatch):
    pattern = load_profile("rtk")["fields"]["case_number"]["regex_pattern"]
    text = "В суд. Прошу включить требования. Приложение: копия судебного акта по делу номер А01-1/2026"
    assert lookup.rtk_case_field(text, pattern)["value"] is None
    gateway = MagicMock(return_value=SimpleNamespace(parsed={"case_number": "А01-1/2026", "quote": "А01-1/2026"}))
    monkeypatch.setattr(lookup, "call_llm_json_with_fallback", gateway)
    fields = {}
    await lookup.recover_case(text, "rtk", fields, {"provider": "router_ai"})
    assert gateway.call_args.kwargs["user_content"] == text
    assert not fields


@pytest.mark.asyncio
async def test_rtk_title(monkeypatch):
    pattern = load_profile("rtk")["fields"]["case_number"]["regex_pattern"]
    text = "В суд\nКредитор: Тест\nЗАЯВЛЕНИЕ\nВ отдельном исковом производстве № А01-1/2026."
    assert lookup.rtk_case_field(text, pattern)["value"] is None
    gateway = MagicMock(return_value=None)
    monkeypatch.setattr(lookup, "call_llm_json_with_fallback", gateway)
    await lookup.recover_case(text, "rtk", {}, {"provider": "router_ai"})
    assert gateway.call_args.kwargs["user_content"] == text
    for label in ("Дело №", "Номер дела:", "Дело номер:", "По делу №", "По делу номер:", "Делу N\n"):
        standalone = "В суд\nЗАЯВЛЕНИЕ\n" + label + " А02-2/2026\nПрошу включить требования"
        assert lookup.rtk_case_field(standalone, pattern)["value"] == "А02-2/2026"
    legacy = "ЗАЯВЛЕНИЕ\nДело № А01123/2026"
    assert lookup.rtk_case_field(legacy, pattern)["value"] == "А01123/2026"
    conflict = legacy + "\nДело № А02-2/2026"
    assert lookup.rtk_case_field(conflict, pattern)["value"] is None
    reply = lookup.CaseReply(case_number="А02-2/2026", quote="Дело № А02-2/2026")
    assert lookup._confirmed(reply, lookup.case_header(conflict, "rtk"), "rtk") is None
    row = "В суд\nЗАЯВЛЕНИЕ\nКредитор: ООО «Тест»\nДело № А01-123/2026, судья Петров П.П."
    assert lookup.rtk_case_field(row + "\nПрошу включить требования", pattern)["value"] == "А01-123/2026"
    assert lookup.rtk_case_field(row + " и дело № А02-2/2026", pattern)["value"] is None
    ref = "В суд\nЗАЯВЛЕНИЕ\nПо решению суда от 01.01.2025\nпо делу номер А01-123/2025"
    assert lookup.rtk_case_field(ref, pattern)["value"] is None
    assert lookup.rtk_case_field(text + "\nДело № А02-2/2026", pattern)["value"] == "А02-2/2026"
    gateway.reset_mock()
    config = load_profile("rtk").copy()
    config["fields"] = {"case_number": config["fields"]["case_number"]}
    inline = "В суд\nЗАЯВЛЕНИЕ о включении требований по делу № А01-123/2026\nПрошу включить требования"
    contract = inline.replace(" по делу", " по кредитному договору в реестр по делу")
    for title in (inline, contract, inline.replace(" о включении", "\nо включении"), inline.replace(" № ", " №\n")):
        result = await document_intel_service.simple_extract_fields(title, config, "rtk", "run", "doc")
        assert result["case_number"]["value"] == "А01-123/2026"
    gateway.assert_not_called()
