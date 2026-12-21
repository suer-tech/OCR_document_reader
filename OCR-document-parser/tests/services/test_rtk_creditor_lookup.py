"""Only an empty name search can broaden the query, never the identity check."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from requests.exceptions import ReadTimeout
from test_rtk2_contract import worker_result
from test_rtk_identity import response

from ocr_platform.config import settings
from ocr_platform.orchestration.router import load_profile
from ocr_platform.services import agent_tools, extraction_agent, field_review, rtk_identity
from ocr_platform.services import rtk3_regex_jev as rtk3
from ocr_platform.services.document_intel_service import simple_extract_fields
from ocr_platform.services.rtk3_requisites import directory_company_name, short_company_query

COMPANY = "ООО ПКО «Легал Коллекшн»"
BRAND = "Легал Коллекшн"
FULL = 'ОБЩЕСТВО С ОГРАНИЧЕННОЙ ОТВЕТСТВЕННОСТЬЮ "ПРОФЕССИОНАЛЬНАЯ КОЛЛЕКТОРСКАЯ ОРГАНИЗАЦИЯ "ЛЕГАЛ КОЛЛЕКШН""'
INN = "6316220412"


def entry(name=FULL, inn=INN, branch="MAIN"):
    return {"value": 'ООО "ЛЕГАЛ КОЛЛЕКШН"', "data": {
        "type": "LEGAL", "branch_type": branch, "inn": inn, "ogrn": "1166313083265",
        "name": {"full_with_opf": name},
        "state": {"status": "ACTIVE", "registration_date": 1470000000000},
    }}


@pytest.mark.asyncio
async def test_short_lookup_through_profile(monkeypatch, tmp_path):
    directory = Mock(side_effect=[[], [entry()]])
    monkeypatch.setattr(rtk3, "dadata_party_suggestions", directory)
    quote = f"требование {COMPANY}"
    text = f"Дело № А01-123/2026\nОПРЕДЕЛИЛ: Включить {quote} в третью очередь."

    def gateway(**kwargs):
        if kwargs["request_type"] == "decisions":
            return None
        assert kwargs["request_type"] != "rtk3_creditor_inn"
        return SimpleNamespace(parsed={"creditor": {"value": COMPANY, "quote": quote}})

    monkeypatch.setattr(rtk3, "call_llm_json_with_fallback", gateway)
    returned, sent, fields = await worker_result(monkeypatch, tmp_path, text, "rtk3")
    for result in (returned, sent):
        assert result["fields"]["creditor_inn"]["value"] == INN
        assert result["fields"]["creditor"]["value"] == COMPANY
        assert not any(i["field_name"] == "creditor_inn" for i in result["validation_issues"])
    assert directory.call_args_list == [call(COMPANY), call(BRAND)]
    assert fields["creditor"]["value"] == COMPANY
    assert fields["creditor_inn"]["value"] == INN
    assert fields["creditor_inn"]["extraction_route"] == "dadata_party_registry"
    assert not fields["creditor_inn"].get("external_data_required")
    assert fields["debtor_inn"]["value"] is None


@pytest.mark.parametrize("replies,queries,expected", [
    pytest.param([[entry()]], [COMPANY], INN, id="first-hit"),
    pytest.param([[entry("АО ПКО «Легал Коллекшн»")]], [COMPANY], None, id="nonempty"),
    pytest.param([[], []], [COMPANY, BRAND], None, id="empty"),
    pytest.param([[], [entry("АО ПКО «Легал Коллекшн»")]], [COMPANY, BRAND], None, id="wrong-form"),
    pytest.param([[], [entry(branch="BRANCH")]], [COMPANY, BRAND], None, id="branch"),
    pytest.param([[], [entry(), entry(inn="2222222222")]], [COMPANY, BRAND], None, id="ambiguous"),
    pytest.param([[], ReadTimeout()], [COMPANY, BRAND], None, id="short-timeout"),
    pytest.param([ReadTimeout(), []], [COMPANY, COMPANY], None, id="full-timeout"),
])
def test_short_lookup_limits(monkeypatch, replies, queries, expected):
    directory = Mock(side_effect=replies)
    monkeypatch.setattr(rtk3, "dadata_party_suggestions", directory)
    assert rtk3.registered_company_inn(COMPANY, "16.12.2026") == expected
    assert directory.call_args_list == [call(q) for q in queries]


@pytest.mark.parametrize("status,body", [(503, {}), (200, {"error": "invalid"})], ids=["http", "schema"])
def test_directory_error(monkeypatch, status, body):
    monkeypatch.setattr(settings, "get_settings", lambda: SimpleNamespace(dadata_api_key="test"))
    http = Mock(return_value=SimpleNamespace(status_code=status, json=lambda: body))
    monkeypatch.setattr(agent_tools.trace_http, "lookup", http)
    assert rtk3.registered_company_inn(COMPANY, None) is None
    http.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("matches", [True, False], ids=["match", "other"])
async def test_rtk_short_lookup(monkeypatch, matches):
    directory = Mock(side_effect=[[], [entry()], [entry()]] if matches else [[], [entry("АО ПКО «Легал Коллекшн»")]])
    monkeypatch.setattr(rtk_identity, "dadata_party_suggestions", directory)
    monkeypatch.setattr(extraction_agent.agent_rtk_combined, "run", AsyncMock(return_value=response(COMPANY, None)))
    text = f"Кредитор: {COMPANY}\nДело № А01-123/2026"
    fields = await simple_extract_fields(text, load_profile("rtk"), "rtk", "run", "doc")
    expected = [call(COMPANY, by_inn=False), call(BRAND, by_inn=False)]
    if matches:
        expected.append(call(INN, by_inn=True))
    assert directory.call_args_list == expected
    assert fields["creditor"]["value"] == COMPANY
    assert fields["creditor_inn"]["value"] == (INN if matches else None)
    assert fields["creditor_inn"]["validation_issue"]


@pytest.mark.parametrize("party", ["ИП Иванов Иван Иванович", "ФНС России"], ids=["ip", "tax"])
def test_no_short_person_or_tax_lookup(monkeypatch, party):
    directory = Mock(return_value=[])
    monkeypatch.setattr(rtk3, "dadata_party_suggestions", directory)
    lookup = rtk3.registered_tax_inn if party == "ФНС России" else rtk3.registered_company_inn
    assert lookup(party, None) is None
    directory.assert_called_once_with(party)


@pytest.mark.asyncio
async def test_rtk_directory_timeout(monkeypatch):
    directory = Mock(side_effect=ReadTimeout())
    monkeypatch.setattr(rtk_identity, "dadata_party_suggestions", directory)
    fields = {"creditor": {"value": COMPANY}, "creditor_inn": {"value": None}}
    await rtk_identity.verify_creditor(f"Кредитор: {COMPANY}", fields)
    directory.assert_called_once_with(COMPANY, by_inn=False)
    assert fields["creditor_inn"]["value"] is None
    assert fields["creditor_inn"]["validation_issue"]


def test_short_lookup_http(monkeypatch):
    monkeypatch.setattr(settings, "get_settings", lambda: SimpleNamespace(dadata_api_key="test"))
    http = Mock(side_effect=[
        SimpleNamespace(status_code=200, json=lambda: {"suggestions": []}),
        SimpleNamespace(status_code=200, json=lambda: {"suggestions": [entry()]}),
    ])
    monkeypatch.setattr(agent_tools.trace_http, "lookup", http)
    assert rtk3.registered_company_inn(COMPANY, None) == INN
    assert [request.kwargs["json"] for request in http.call_args_list] == [{"query": COMPANY}, {"query": BRAND}]


@pytest.mark.parametrize("name", [BRAND, "ООО «Иванов Иван Иванович»"], ids=["brand", "person"])
def test_no_short_query(name):
    assert short_company_query(name) is None


SIGNED = "КБ «Северный Маяк» (ООО)"
QUERY = "ООО КБ «Северный Маяк»"


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["rtk", "rtk3"])
async def test_suffix_through_worker(monkeypatch, tmp_path, profile):
    directory = Mock(return_value=[entry(QUERY)])
    if profile == "rtk":
        text = f"Кредитор: {SIGNED}\nОГРН 1166313083265\nДело № А01-123/2026"
        monkeypatch.setattr(rtk_identity, "dadata_party_suggestions", directory)
        monkeypatch.setattr(extraction_agent.agent_rtk_combined, "run", AsyncMock(return_value=response(SIGNED, None)))
    else:
        quote = f"требование {SIGNED}"
        text = f"Дело № А01-123/2026\nОПРЕДЕЛИЛ: Включить {quote} в третью очередь."

        def gateway(**kwargs):
            if kwargs["request_type"] == "decisions":
                return None
            return SimpleNamespace(parsed={"creditor": {"value": SIGNED, "quote": quote}})

        monkeypatch.setattr(rtk3, "call_llm_json_with_fallback", gateway)
        monkeypatch.setattr(rtk3, "dadata_party_suggestions", directory)

    def judge(**kwargs):
        return SimpleNamespace(parsed={"answers": {k: {"type": "noul", "noul": .97}
                                                   for k in kwargs["decisions_questions"]}})

    monkeypatch.setattr(field_review, "request_decision", judge)
    returned, sent, fields = await worker_result(monkeypatch, tmp_path, text, profile)
    expected = [call(QUERY, by_inn=False), call(INN, by_inn=True)] if profile == "rtk" else [call(QUERY)]
    assert directory.call_args_list == expected
    for data in (fields, sent["fields"], returned["fields"]):
        assert data["creditor"]["value"] == SIGNED
        assert data["creditor_inn"]["value"] == INN
    assert not any(i["field_name"] == "creditor_inn" for i in returned["validation_issues"])
    if profile == "rtk":
        assert fields["creditor_inn"]["source"] == "rtk_registry_verified"
    else:
        assert fields["creditor"]["field_verifications"]["creditor"]["accepted"]
        assert fields["creditor_inn"]["extraction_route"] == "dadata_party_registry"


@pytest.mark.parametrize("signed,query", [
    ('"Северный Маяк" ( ао )', 'АО «Северный Маяк»'),
    ("«Северный Маяк» ПАО", "ПАО «Северный Маяк»"),
    ("АКБ „Северный Маяк“ (НАО)", "НАО АКБ «Северный Маяк»"),
    ("КБ «Северный Маяк»(ООО)", QUERY),
], ids=["ao", "pao", "nao", "ooo"])
def test_suffix_spelling(monkeypatch, signed, query):
    directory = Mock(return_value=[entry(query)])
    monkeypatch.setattr(rtk3, "dadata_party_suggestions", directory)
    assert rtk3.registered_company_inn(signed, None) == INN
    directory.assert_called_once_with(query)


@pytest.mark.parametrize("name", [
    SIGNED + " и ООО «Второй»", SIGNED + "\nИНН 1111111111", "« » (АО)",
    "«ООО Маяк» (АО)", "Банк «Маяк» (ИП)", "«Маяк» (АО", "КБ «Маяк» (ПАО) телефон 123456",
], ids=["two", "newline", "empty", "double_form", "person", "broken", "phone"])
def test_no_partial_suffix_rewrite(name):
    assert directory_company_name(name) == name


@pytest.mark.asyncio
async def test_suffix_rejects_joined_organizations(monkeypatch):
    directory = Mock(return_value=[])
    monkeypatch.setattr(rtk_identity, "dadata_party_suggestions", directory)
    fields = {"creditor": {"value": "КБ «Маяк и Банк Восток» (ООО)"}}
    await rtk_identity.verify_creditor("Кредитор: КБ «Маяк» и Банк «Восток» (ООО)", fields)
    assert fields["creditor_inn"]["validation_issue"]
    monkeypatch.setattr(rtk3, "dadata_party_suggestions", directory)
    review = field_review.Review("", load_profile("rtk3"), "rtk3", "run", "doc")
    review.verdicts["creditor"] = {"accepted": True}
    token = field_review.current.set(review)
    try:
        await rtk3._enrich_creditor_inn(fields, "КБ «Маяк» и Банк «Восток» (ООО)", None)
    finally:
        field_review.current.reset(token)
    directory.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["candidate", "printed", "wrong_form", "ambiguous", "reverse_conflict"])
async def test_rtk_suffix_evidence(monkeypatch, mode):
    alias = entry('КБ "СЕВЕРНЫЙ МАЯК" (ООО)')
    wrong = entry("АО КБ «Северный Маяк»")
    first = {"wrong_form": [wrong], "ambiguous": [alias, entry(QUERY, inn="1111111111")]}.get(mode, [alias])
    directory = Mock(side_effect=[first, [wrong if mode == "reverse_conflict" else alias]])
    monkeypatch.setattr(rtk_identity, "dadata_party_suggestions", directory)
    fields = {"creditor": {"value": SIGNED}}
    text = f"Кредитор: {SIGNED}" + (f" ИНН {INN}" if mode == "printed" else "")
    await rtk_identity.verify_creditor(text, fields)
    info = fields["creditor_inn"]
    assert fields["creditor"]["value"] == SIGNED
    if mode == "printed":
        directory.assert_called_once_with(INN, by_inn=True)
        assert info["value"] == INN and info["source"] == "rtk_registry_verified"
    else:
        expected = [call(QUERY, by_inn=False)]
        if mode in {"candidate", "reverse_conflict"}:
            expected.append(call(INN, by_inn=True))
        assert directory.call_args_list == expected
        assert info["value"] == (INN if mode == "candidate" else None)
        assert info["validation_issue"]


@pytest.mark.parametrize("mode", ["short", "wrong_form", "ambiguous", "timeout"])
def test_rtk3_suffix_evidence(monkeypatch, mode):
    replies = {"short": [[], [entry(SIGNED)]], "wrong_form": [[entry("АО КБ «Северный Маяк»")]],
               "ambiguous": [[entry(QUERY), entry(SIGNED, inn="1111111111")]],
               "timeout": [ReadTimeout(), ReadTimeout()]}
    directory = Mock(side_effect=replies[mode])
    monkeypatch.setattr(rtk3, "dadata_party_suggestions", directory)
    assert rtk3.registered_company_inn(SIGNED, None) == (INN if mode == "short" else None)
    expected = [call(QUERY)]
    if mode in {"short", "timeout"}:
        expected.append(call("Северный Маяк" if mode == "short" else QUERY))
    assert directory.call_args_list == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [
    SIGNED + " и ООО «Второй»", "КБ «Иванов Иван Иванович» (ООО)",
    "КБ «Маяк телефон 123456» (ООО)", SIGNED + " в лице представителя",
    "КБ «Маяк моб. 12-345» (ООО)", "КБ «Маяк бульвар Мира 15» (ООО)",
    "КБ «Маяк набережная Мира 15» (ООО)", "КБ «Маяк мобильный 12-345» (ООО)",
    "КБ «Маяк горячая линия 12345» (ООО)", "КБ «Маяк микрорайон Южный 7 корпус 2» (ООО)",
    "КБ «Маяк для связи Telegram example_user» (ООО)", "КБ «Маяк Telegram username» (ООО)",
], ids=["two", "person", "phone", "representative", "mobile", "address", "embankment", "cellular", "hotline", "district", "contact", "messenger"])
async def test_suffix_rejects_mixed_data(monkeypatch, name):
    directory = Mock(return_value=[])
    monkeypatch.setattr(rtk3, "dadata_party_suggestions", directory)
    monkeypatch.setattr(rtk_identity, "dadata_party_suggestions", directory)
    review = field_review.Review(name, load_profile("rtk3"), "rtk3", "run", "doc")
    review.verdicts["creditor"] = {"accepted": True}
    token = field_review.current.set(review)
    try:
        fields = {"creditor": {"value": name}, "creditor_inn": {"value": None}}
        await rtk3._enrich_creditor_inn(fields, name, None)
        assert fields["creditor_inn"]["value"] is None
    finally:
        field_review.current.reset(token)
    await rtk_identity.verify_creditor(f"Кредитор: {name}", fields)
    assert fields["creditor_inn"]["value"] is None and fields["creditor_inn"]["validation_issue"]
    directory.assert_not_called()
