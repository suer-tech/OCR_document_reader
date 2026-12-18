"""RTK registry lookup after a field-scoped creditor verdict."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from test_rtk_identity import ORG, REG, response

from ocr_platform.orchestration.router import load_profile
from ocr_platform.services import extraction_agent, field_review, rtk_identity
from ocr_platform.services.document_intel_service import simple_extract_fields

OFFICE = "ФНС России в лице МИФНС России № 7 по Тестовой области"
QUERY = "Межрайонная ИФНС России № 7 по Тестовой области"
COMPANY = 'ООО "ПКО "Пример"'
CLEAN = "ООО ПКО «Пример»"


def row(name, inn=ORG, ogrn=REG, status="ACTIVE"):
    return {"value": name, "data": {"type": "LEGAL", "branch_type": "MAIN", "inn": inn,
                                    "ogrn": ogrn, "state": {"status": status}}}


async def extract(monkeypatch, name, lookup, *, body="", verdict=.95):
    events = []

    def judge(**kw):
        assert list(kw["decisions_questions"]) == ["creditor"]
        assert kw["decisions_state"]["fields"]["creditor"]["value"] == name
        events.append("decision")
        if verdict is None:
            raise TimeoutError
        return SimpleNamespace(parsed={"answers": {"creditor": {"type": "noul", "noul": verdict}}})

    def registry(query, *, by_inn):
        assert events and verdict == .95
        return lookup(query, by_inn=by_inn)

    monkeypatch.setattr(field_review, "request_decision", judge)
    monkeypatch.setattr(rtk_identity, "dadata_party_suggestions", registry)
    monkeypatch.setattr(extraction_agent.agent_rtk_combined, "run", AsyncMock(return_value=response(name, None)))
    text = (body or f"Заявитель: {name}") + "\nДело № А71-8761/2026\nЗаявление"
    fields = await simple_extract_fields(text, load_profile("rtk"), "rtk", "run", "doc")
    assert len(events) == (2 if verdict is None else 1)
    assert fields["creditor"]["value"] == name
    assert fields["creditor"]["field_verifications"]["creditor"]["accepted"] is (verdict == .95)
    return fields["creditor_inn"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["active", "two_active", "closed", "wrong_region", "wrong_number", "closed_reverse"])
async def test_office(monkeypatch, mode):
    other = row(QUERY, "1234567890", status="LIQUIDATED" if mode == "active" else "ACTIVE")
    rows = {
        "closed_reverse": [row(QUERY)],
        "active": [other, row(QUERY)], "two_active": [other, row(QUERY)],
        "closed": [row(QUERY, status="LIQUIDATED")],
        "wrong_region": [row(QUERY.replace("Тестовой", "Другой"))],
        "wrong_number": [row(QUERY.replace("7", "17"))],
    }[mode]
    reverse = row(QUERY, status="LIQUIDATED" if mode == "closed_reverse" else "ACTIVE")
    lookup = Mock(side_effect=[rows, [reverse]])
    info = await extract(monkeypatch, OFFICE, lookup)
    calls = [call(QUERY, by_inn=False)]
    if mode in {"active", "closed_reverse"}:
        calls.append(call(ORG, by_inn=True))
    assert lookup.call_args_list == calls
    assert info["value"] == (ORG if mode == "active" else None)
    if mode == "active":
        assert info["source"] == "rtk_registry_verified" and not info.get("validation_issue")
        assert "ОГРН" not in info["reasoning"]
    else:
        assert info["validation_issue"]


REGION = "Управление Федеральной налоговой службы по Тестовой области"
SHORT = "УФНС России по Тестовой области"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [
    "confirmed", "two_active", "no_status", "no_region", "wrong_reverse", "inactive_reverse",
    "unavailable", "conflict", "reverse_extra", "branch", "ogrn_change", "unknown_competitor",
])
async def test_local_tax(monkeypatch, mode):
    name = "ИФНС № 7" if mode == "no_region" else REGION
    active = row(name if mode == "no_region" else SHORT)
    old = row(name, "1234567890", status="LIQUIDATED")
    if mode == "two_active":
        old["data"]["state"]["status"] = "ACTIVE"
    if mode == "unknown_competitor":
        del old["data"]["state"]
    if mode == "no_status":
        del active["data"]["state"]
    if mode == "branch":
        active["data"]["branch_type"] = "BRANCH"
    reverse = {
        "confirmed": [row("УМНС", status="LIQUIDATED"), row(name)],
        "wrong_reverse": [row("УФНС России по Другой области")],
        "inactive_reverse": [row(name, status="LIQUIDATED")],
        "unavailable": ValueError(),
        "ogrn_change": [row(name, ogrn="1234567890124")],
        "reverse_extra": [row(name), row(name, "1234567890")],
    }.get(mode, [row(name)])
    lookup = Mock(side_effect=[[active] if mode == "no_region" else [old, active], reverse])
    monkeypatch.setattr(rtk_identity, "dadata_party_suggestions", lookup)
    text = f"Кредитор: {name}" + (" ИНН 1234567890 ИНН 1111111111" if mode == "conflict" else "")
    fields = {"creditor": {"value": name}, "creditor_inn": {"value": None}}
    await rtk_identity.verify_creditor(text, fields)
    info = fields["creditor_inn"]
    if mode == "confirmed":
        assert lookup.call_args_list == [call(name, by_inn=False), call(ORG, by_inn=True)]
        assert info["value"] == ORG and info["source"] == "rtk_registry_verified"
        assert not info.get("validation_issue")
    else:
        assert info["source"] != "rtk_registry_verified" and info["validation_issue"]
        if mode == "conflict":
            lookup.assert_not_called()
        elif mode != "no_region":
            assert info["value"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["letterhead", "address", "wrong_ogrn", "reverse_conflict", "short", "unavailable"])
async def test_nested(monkeypatch, mode):
    text = f'{COMPANY}\n610001, Тестовая обл, г Тест, ул Тестовая, д 5\nОГРН {REG}\nИНН 123456789 / КПП 123456789'
    if mode == "address":
        text = (f"Кредитор: {COMPANY}\n(в порядке правопреемства по договору уступки права требования)\n"
                f"Юридический адрес: 123456, г. Тест, ул. Первая, д. 4; ОГРН {REG}\nДолжник: Тест\n"
                f"Заявление\nНазвание: {COMPANY} ИНН: {ORG}")
    match = [row(COMPANY)]
    conflict = [row(COMPANY, ogrn="1234567890124")]
    replies = {"wrong_ogrn": [conflict], "reverse_conflict": [match, conflict],
               "short": [[], match, match], "unavailable": [ValueError()]}.get(mode, [match, match])
    lookup = Mock(side_effect=replies)
    info = await extract(monkeypatch, COMPANY, lookup, body=text)
    expected = [call(CLEAN, by_inn=False)]
    if mode == "short":
        expected.append(call("Пример", by_inn=False))
    if mode not in {"wrong_ogrn", "unavailable"}:
        expected.append(call(ORG, by_inn=True))
    assert lookup.call_args_list == expected
    if mode in {"letterhead", "address", "short"}:
        assert info["value"] == ORG and info["source"] == "rtk_registry_verified"
        assert not info.get("validation_issue")
    else:
        assert info["value"] is None and info["validation_issue"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name,verdict", [
    (OFFICE, .1), (COMPANY, None), (OFFICE + " Телефон 123456", .95),
    ("ФНС России в лице Иванова Ивана Ивановича", .95),
    ('ООО "ПКО "Пример" и ООО "Другой"', .95), ('ООО "ПКО "Пример" в лице Иванова', .95),
], ids=["negative", "timeout", "contact", "person", "two_companies", "representative"])
async def test_blocked(monkeypatch, name, verdict):
    lookup = Mock(return_value=[])
    info = await extract(monkeypatch, name, lookup, verdict=verdict)
    lookup.assert_not_called()
    assert info["value"] is None and info["validation_issue"]


@pytest.mark.asyncio
@pytest.mark.parametrize("tax", [False, True])
async def test_worker_preserves_creditor(monkeypatch, tmp_path, field_judge, tax):
    from test_rtk2_contract import worker_result

    field_judge.score = .95
    name, query = (OFFICE, QUERY) if tax else (COMPANY, CLEAN)
    lookup = Mock(return_value=[row(query)])
    monkeypatch.setattr(rtk_identity, "dadata_party_suggestions", lookup)
    monkeypatch.setattr(extraction_agent.agent_rtk_combined, "run", AsyncMock(return_value=response(name, None)))
    text = f"Кредитор: {name}" if tax else f"Кредитор: {name}\nОГРН {REG}\nДело № А71-8761/2026\nЗаявление"
    returned, sent, stored = await worker_result(monkeypatch, tmp_path, text, "rtk")
    for result in (returned["fields"], sent["fields"], stored):
        assert result["creditor"]["value"] == name
        assert result["creditor_inn"]["value"] == ORG
        assert not result["creditor_inn"].get("validation_issue")
    for output in (returned, sent):
        assert not any(i["code"] == "rtk_identity_requires_review" for i in output["validation_issues"])
    field_judge.assert_called_once()
    assert lookup.call_args_list == [call(query, by_inn=False), call(ORG, by_inn=True)]


@pytest.mark.asyncio
@pytest.mark.parametrize("heading", [
    f"В Арбитражный суд\n{OFFICE} ИНН 1234567890 ИНН 1111111111",
    "Заявитель: ФНС России в лице Межрайонной ИФНС России № 7 по Тестовой области ИНН 1234567890",
    f"Уполномоченный орган: {QUERY} ОГРН 1111111111111",
    f"Уполномоченный орган: {QUERY} (далее — Инспекция) ИНН 1111111111",
    f"Уполномоченный орган: {QUERY}\nРеквизиты: ИНН 1111111111",
    f"Уполномоченный орган: {QUERY} (далее — Кредитор) ИНН 1111111111",
], ids=["unlabelled", "alias", "ogrn", "inspection", "details", "role"])
async def test_tax_conflict(monkeypatch, tmp_path, field_judge, heading):
    from test_rtk2_contract import worker_result

    field_judge.score = .95
    lookup = Mock(return_value=[row(QUERY)])
    monkeypatch.setattr(rtk_identity, "dadata_party_suggestions", lookup)
    monkeypatch.setattr(extraction_agent.agent_rtk_combined, "run", AsyncMock(return_value=response(OFFICE, None)))
    text = f"{heading}\nДело № А71-8761/2026\nЗаявление"
    returned, sent, stored = await worker_result(monkeypatch, tmp_path, text, "rtk")
    for result in (returned["fields"], sent["fields"], stored):
        assert result["creditor"]["value"] == OFFICE
        assert result["creditor_inn"]["value"] is None
    for output in (returned, sent):
        assert output["human_review_required"]
        assert any(i["code"] == "rtk_identity_requires_review" for i in output["validation_issues"])


@pytest.mark.asyncio
async def test_empty_applicant(monkeypatch):
    registry = Mock(return_value=[])
    monkeypatch.setattr(rtk_identity, "dadata_party_suggestions", registry)
    fields = {"creditor": {"value": None}, "claims_amount": {"value": "123.45"}}
    await rtk_identity.verify_creditor("Заявление", fields)
    registry.assert_not_called()
    assert fields["creditor_inn"]["validation_issue"]
    assert fields["claims_amount"]["value"] == "123.45"


@pytest.mark.asyncio
async def test_nested_conflict(monkeypatch):
    text = f"{COMPANY}\n610001, Тестовая обл, ул Тестовая, д 5\nОГРН {REG}\nИНН 1111111111 / КПП 123456789"
    lookup = Mock(return_value=[row(COMPANY)])
    info = await extract(monkeypatch, COMPANY, lookup, body=text)
    assert info["source"] != "rtk_registry_verified" and info["validation_issue"]


@pytest.mark.asyncio
async def test_multiple_names(monkeypatch):
    name = "ООО Альфа\nАО «Бета»"
    lookup = Mock(return_value=[])
    info = await extract(monkeypatch, name, lookup, body="Кредиторы: " + name)
    lookup.assert_not_called()
    assert info["validation_issue"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["active", "closed", "conflict"])
async def test_named_tax_printed(monkeypatch, mode):
    text = f"Заявитель: {OFFICE} ИНН {ORG}"
    if mode == "conflict":
        text = f"Уполномоченный орган: {QUERY} ИНН 1111111111\n{text}"
    lookup = Mock(return_value=[row(QUERY, status="LIQUIDATED" if mode == "closed" else "ACTIVE")])
    info = await extract(monkeypatch, OFFICE, lookup, body=text)
    lookup.assert_called_once_with(ORG, by_inn=True)
    if mode == "active":
        assert info["value"] == ORG and info["source"] == "rtk_registry_verified"
    else:
        assert info["source"] != "rtk_registry_verified" and info["validation_issue"]
