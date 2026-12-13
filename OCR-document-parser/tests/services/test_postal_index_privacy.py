"""Postal lookup never forwards private unit details or falls back to public search."""

import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests

from ocr_platform.config import settings
from ocr_platform.services import agent_tools, passport_vision_service


BUILDING = "г. Тестовый, ул. Синтетическая, д. 17А"
ADDRESS = BUILDING + ", кв. 999"
URL = "https://suggestions.dadata.ru/suggestions/api/4_1/rs/suggest/address"
MATCH = {
    "region": "Тестовая", "region_type": "Респ",
    "city": "Тестовый", "city_type": "г", "settlement": None,
    "street": "Синтетическая", "street_type": "ул",
    "house": "17А", "house_type": "д", "block": None, "block_type": None,
    "postal_code": "012345",
}


@pytest.fixture
def directory(monkeypatch):
    config = SimpleNamespace(dadata_api_key="test-key")
    monkeypatch.setattr(settings, "get_settings", lambda: config)
    ddg, post, logger = MagicMock(), MagicMock(), MagicMock()
    monkeypatch.setitem(sys.modules, "duckduckgo_search", SimpleNamespace(DDGS=ddg))
    monkeypatch.setattr(agent_tools.requests, "post", post)
    monkeypatch.setattr(agent_tools, "logger", logger)
    post.return_value.status_code = 200
    post.return_value.json.return_value = {"suggestions": [{"data": MATCH.copy()}]}
    yield config, post
    ddg.assert_not_called()
    assert all(call.args[0] == URL for call in post.call_args_list)
    assert "Синтетическая" not in str(logger.mock_calls)
    assert "Иванович" not in str(logger.mock_calls)
    assert "999" not in str(logger.mock_calls)


def verify(address):
    fields = {"registration_address": {"value": address}, "post_index": {"value": "999999"}}
    passport_vision_service._verify_postal_index(fields)
    assert fields["registration_address"]["value"] == address
    return fields["post_index"]


@pytest.mark.parametrize(("building", "suffix"), [
    (BUILDING, ", кв. 999"),
    (BUILDING, " КВАРТИРА №999"),
    (BUILDING, ", 999"),
    (BUILDING + ", корп. 2", ", помещ. 999"),
    (BUILDING + " стр. 3", " комната 999"),
    ("г. Тестовый, ул. 8 Марта, дом 17А", " кв.999"),
    ("Республика Тестовая, г. Тестовый, ул. Синтетическая, д. 17А", ", кв. 999"),
    ("город Тестовый улица Синтетическая дом 17А", ""),
], ids=["flat", "apartment", "unlabelled", "corpus", "structure", "numbered_street", "region", "full_labels"])
def test_lookup_uses_building_only(directory, building, suffix):
    _, post = directory
    data = post.return_value.json.return_value["suggestions"][0]["data"]
    if "корп" in building or "стр." in building:
        data["block"] = building[-1]
        data["block_type"] = "корп" if "корп" in building else "стр"
    if "8 Марта" in building:
        data["street"] = "8 Марта"
    index = verify(building + suffix)
    assert index["value"] == "012345" and index["source"] == "tool_fallback"
    post.assert_called_once()
    assert post.call_args.kwargs["json"] == {"query": building, "count": 2}
    assert post.call_args.kwargs["allow_redirects"] is False
    assert "999" not in str(post.call_args)


@pytest.mark.parametrize("failure", [
    "no_key", "timeout", "http", "invalid_json", "invalid_body", "empty", "no_code",
    "wrong_format", "conflict", "street_only", "wrong_house", "wrong_block", "malformed_block",
])
def test_lookup_fails_closed(directory, failure):
    config, post = directory
    if failure == "no_key":
        config.dadata_api_key = None
    elif failure == "timeout":
        post.side_effect = requests.Timeout(ADDRESS)
    elif failure == "http":
        post.return_value.status_code = 503
    elif failure == "invalid_json":
        post.return_value.json.side_effect = ValueError(ADDRESS)
    else:
        post.return_value.json.return_value = {
            "invalid_body": [],
            "empty": {"suggestions": []},
            "no_code": {"suggestions": [{"data": None}]},
            "wrong_format": {"suggestions": [{"data": {**MATCH, "postal_code": "123456 extra"}}]},
            "conflict": {"suggestions": [{"data": {**MATCH, "postal_code": n}} for n in ("123456", "654321")]},
            "street_only": {"suggestions": [{"data": {**MATCH, "house": None}}]},
            "wrong_house": {"suggestions": [{"data": {**MATCH, "house": "17Б"}}]},
            "wrong_block": {"suggestions": [{"data": {**MATCH, "block": "3"}}]},
            "malformed_block": {"suggestions": [{"data": {**MATCH, "block": []}}]},
        }[failure]
    index = verify(ADDRESS)
    assert index["value"] is None and index["confidence"] == 0.0
    assert "не подтверждён" in index["reasoning"]
    assert post.call_count == (0 if failure == "no_key" else 1)


@pytest.mark.parametrize(("building", "changes"), [
    (BUILDING, {"city": "Другой", "street": "Иная"}),
    (BUILDING, {"city": "Другой"}),
    (BUILDING, {"city": None}),
    (BUILDING, {"city_type_full": "село"}),
    (BUILDING, {"settlement": "Другой", "settlement_type": "п"}),
    (BUILDING, {"street": "Иная"}),
    (BUILDING, {"street": None}),
    (BUILDING, {"street_type": "пер"}),
    (BUILDING, {"street_type": []}),
    (BUILDING, {"house_type": "влд"}),
    ("Республика Тестовая, " + BUILDING, {"region": "Другая"}),
    ("Республика Тестовая, " + BUILDING, {"region": None}),
    ("Тестовая область, " + BUILDING, {"region_type": "край"}),
    (BUILDING + ", корп. 2", {"block": None}),
    (BUILDING + ", корп. 2", {"block": "3", "block_type": "корп"}),
    (BUILDING + ", корп. 2", {"block": "2", "block_type": "стр"}),
    (BUILDING + ", корп. 2", {"block": "2", "block_type": "корп", "block_type_full": "строение"}),
    (BUILDING + ", корп. 2", {"block": "2", "block_type": None}),
], ids=["unrelated", "city", "no_city", "city_type", "other_settlement", "street", "no_street",
        "street_type", "malformed_type", "house_type", "region", "no_region", "region_type",
        "no_block", "block", "block_type", "block_type_full", "no_block_type"])
def test_directory_must_confirm_address(directory, building, changes):
    _, post = directory
    post.return_value.json.return_value["suggestions"][0]["data"].update(changes)
    index = verify(building + ", кв. 999")
    assert index["value"] is None and index["confidence"] == 0.0
    assert "не подтверждён" in index["reasoning"]
    post.assert_called_once()
    assert post.call_args.kwargs["json"]["query"] == building


@pytest.mark.parametrize(("building", "changes"), [
    (BUILDING, {"city": "ТЕСТОВЫЙ", "street": "синтетическая", "house": "17а"}),
    ("Тестовая обл., " + BUILDING, {"region_type": "обл", "region_type_full": "область"}),
    ("дер. Ёлкино, ул. Синтетическая, д. 17А", {"settlement": "Елкино", "settlement_type": "д"}),
    ("с. Тестовое, ул. Синтетическая, д. 17А", {"city": None, "settlement": "Тестовое", "settlement_type": "с"}),
    (BUILDING + ", корпус 2", {"block": "2", "block_type_full": "корпус"}),
], ids=["letter_case", "region", "parent_city", "village", "full_block_type"])
def test_matching_directory_components(directory, building, changes):
    _, post = directory
    post.return_value.json.return_value["suggestions"][0]["data"].update(changes)
    index = verify(building + ", кв. 999")
    assert index["value"] == "012345" and index["confidence"] == 0.9
    post.assert_called_once()
    assert post.call_args.kwargs["json"]["query"] == building


@pytest.mark.parametrize("address", [
    "г. Тестовый, ул. Синтетическая, кв. 999",
    "кв. 999, " + BUILDING,
    "тел. 999-11-22, " + BUILDING,
    "Паспорт 03 06 001234, " + BUILDING,
    "д. 17А, кв. 999",
    "   ",
], ids=["no_building", "unit_first", "phone", "passport", "no_location", "blank"])
def test_incomplete_address_stays_local(directory, address):
    _, post = directory
    assert agent_tools.search_postal_index_by_address(None, address) == "Postal index not found."
    post.assert_not_called()


@pytest.mark.parametrize("address", [
    "Тестов Иван Иванович, " + ADDRESS,
    "г. Тестовый, Тестов Иван Иванович, ул. Синтетическая, д. 17А, кв. 999",
    "г. Тестовый, ул. Синтетическая, Тестов Иван Иванович, д. 17А, кв. 999",
    "г. Тестовый Тестов Иван Иванович ул. Синтетическая д. 17А",
    "г. Тестовый, ул. Синтетическая Тестов Иван Иванович, д. 17А",
    ADDRESS + ", Тестов Иван Иванович",
    "Служебная отметка, " + ADDRESS,
    "г. Тестовый, д. 17А",
    "г. Тестовый, Синтетическая, д. 17А",
    "ул. Синтетическая, д. 17А",
], ids=["name_first", "name_before_street", "name_before_house", "name_in_city", "name_in_street",
        "name_last", "free_text", "no_street", "no_street_label", "no_city"])
def test_unparsed_address_stays_local(directory, address):
    _, post = directory
    index = verify(address)
    post.assert_not_called()
    assert index["value"] is None and index["confidence"] == 0.0
    assert "Иванович" not in index["reasoning"]


@pytest.mark.parametrize("line", [
    "д. 17-999", "д. 17/999", "д. 17кв.999", "д. 17А, к. 999",
    "д. 17А корп. 2-999", "17кв999, д. 17А", "999, д. 17А", "кв.999, д. 17А",
    "квартира девять, д. 17А", "кв-ра 999, д. 17А", "комната 999, д. 17А",
], ids=["hyphen", "slash", "joined", "ambiguous_k", "joined_block", "reversed_joined",
        "unlabelled_first", "abbrev_first", "spelled_out", "hyphenated_unit", "room"])
def test_ambiguous_unit_never_leaves_process(directory, line):
    _, post = directory
    address = f"г. Тестовый, ул. Синтетическая, {line}"
    assert verify(address)["value"] is None
    post.assert_not_called()


@pytest.mark.parametrize("response", ["error 123456", "Found postal index: 123456/654321", None, {"value": "123456"}])
def test_unconfirmed_tool_response_does_not_replace_missing_index(monkeypatch, response):
    lookup = MagicMock(return_value=response)
    monkeypatch.setattr(passport_vision_service, "search_postal_index_by_address", lookup)
    assert verify(ADDRESS)["value"] is None
    lookup.assert_called_once()


def test_unexpected_lookup_failure_does_not_expose_address_to_caller(directory):
    _, post = directory
    post.side_effect = RuntimeError(ADDRESS)
    assert agent_tools.search_postal_index_by_address(None, ADDRESS) == "Postal index not found."
    post.assert_called_once()


def test_exception_in_tool_does_not_discard_address(monkeypatch):
    lookup = MagicMock(side_effect=RuntimeError(ADDRESS))
    monkeypatch.setattr(passport_vision_service, "search_postal_index_by_address", lookup)
    index = verify(ADDRESS)
    assert index["value"] is None
    assert ADDRESS not in index["reasoning"]
    lookup.assert_called_once()


def test_profile_without_post_index_skips_lookup(directory):
    _, post = directory
    fields = {"registration_address": {"value": ADDRESS}}
    passport_vision_service._verify_postal_index(fields)
    assert set(fields) == {"registration_address"}
    post.assert_not_called()
