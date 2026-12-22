"""Anonymized header layouts and output contracts from the December audit."""
import json

from ocr_platform.orchestration.router import load_profile
from ocr_platform.services import case_lookup, passport_vision_service
from ocr_platform.services.rtk2_contract import case_field


def test_repeated_case_under_damaged_ocr_label():
    # OCR rendered the label in Latin characters on two page headers.
    text = "aejioNs A01-11111/2026\nКредитор\n\naejioNs A01-11111/2026\nКредитор"
    pattern = load_profile("rtk")["fields"]["case_number"]["regex_pattern"]
    assert case_lookup.rtk_case_field(text, pattern)["value"] == "А01-11111/2026"


def test_case_quote_with_escaped_ocr_breaks():
    quote = "г. Город\n1 декабря 2026 года\nДело №А01-111/2026"
    text = quote.replace("\n", r"\n")
    answer = case_lookup.CaseReply(case_number="А01-111/2026", quote=quote)
    header = case_lookup.case_header(text, "rtk2")
    assert case_lookup._confirmed(answer, header, "rtk2") == answer.case_number
    assert case_field(text)["value"] == answer.case_number


def test_postal_index_is_not_a_model_field():
    profile = load_profile("passport_registration")
    for from_text in (True, False):
        assert "post_index" not in passport_vision_service._prompt(profile, from_text=from_text)
    data = dict.fromkeys(profile["fields"])
    data.pop("post_index")
    data.update(raw_text="г. Город, ул. Садовая, д. 1", registration_address="г. Город, ул. Садовая, д. 1")
    fields = passport_vision_service._parse_fields(json.dumps(data), profile)
    assert "post_index" not in fields
    assert fields["registration_address"]["value"] == data["registration_address"]
