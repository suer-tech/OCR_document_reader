"""Only an empty name search can broaden the query, never the identity check."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from requests.exceptions import ReadTimeout
from test_rtk2_contract import worker_result
from test_rtk_identity import response

from ocr_platform.config import settings
from ocr_platform.orchestration.router import load_profile
from ocr_platform.services import agent_tools, extraction_agent, rtk_identity
from ocr_platform.services import rtk3_regex_jev as rtk3
from ocr_platform.services.document_intel_service import simple_extract_fields
from ocr_platform.services.rtk3_requisites import short_company_query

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
