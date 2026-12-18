from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError

from ocr_platform.orchestration.router import load_profile
from ocr_platform.services import bankruptcy_application_jev as jev
from ocr_platform.services import bankruptcy_application_llm as llm
from ocr_platform.services.document_intel_service import simple_extract_fields
from ocr_platform.services.validation_service import (
    profile_field_issues,
    review_requirement,
)

HEADER = ("Должник: Тестов Иван Иванович, 01.02.1990 г.р., место рождения: г. Тест. "
          "Паспорт: 01 02 001234, выдан МВД по Тестовой области, дата выдачи 03.04.2010, "
          "код подразделения 001-002, адрес регистрации: 123456, Тестовая область, "
          "гор. Тестовый, туп. Промывочный, д. 1, кв. 2.")
TEXT = "Арбитражный суд.\n" + HEADER + "\nАдрес для почтовой корреспонденции: 999999, г. Чужой.\nЗаявление\nТело документа."
NOLABEL_HEADER = HEADER.removeprefix("Должник: ")
NOLABEL_TEXT = TEXT.replace(HEADER, NOLABEL_HEADER)
VALUES = {"passport_series": "0102", "passport_number": "001234", "last_name": "Тестов",
          "first_name": "Иван", "patronymic": "Иванович", "gender": "Мужской",
          "birth_date": "01.02.1990", "birth_place": "Г. ТЕСТ", "issue_date": "03.04.2010",
          "department_code": "001-002", "issued_by": "МВД ПО ТЕСТОВОЙ ОБЛАСТИ",
          "registration_address": "123456, Тестовая область, гор. Тестовый, туп. Промывочный, д. 1, кв. 2",
          "post_index": "123456", "region": "Тестовая область", "city": "гор. Тестовый",
          "street": "туп. Промывочный"}


def answer(call, *, values=None, header=HEADER, kind="russian"):
    values = {**VALUES, **(values or {})}
    result = {}
    for name in properties(call):
        if name == "debtor_header":
            result[name] = header
        elif name == "passport_kind":
            result[name] = {"value": kind, "evidence": header}
        else:
            result[name] = {"value": values[name], "confidence": 0.93, "evidence": header if values[name] else "",
                            "reasoning": "По исходной шапке."}
    return SimpleNamespace(parsed=result, winner_model="google/gemini-4-argon")


def properties(call):
    return set(call["response_schema"]["json_schema"]["schema"]["properties"])


def jev_reply(call, probability):
    return SimpleNamespace(parsed={"answers": {
        key: {"type": "noul", "noul": probability} for key in call["decisions_questions"]
    }}, winner_model="typesafe/jev-1.14")


@pytest.mark.parametrize("confidence", [-0.01, 1.01, float("inf"), float("nan"), True, "0.95", None])
def test_confidence_rejects_invalid_model_scores(confidence):
    with pytest.raises(ValidationError):
        llm.FieldEvidence(value="Тест", confidence=confidence, evidence="Тест", reasoning="Цитата.")


def test_confidence_is_required_in_model_response():
    with pytest.raises(ValidationError):
        llm.FieldEvidence(value=None, evidence="", reasoning="Отсутствует.")


@pytest.mark.asyncio
async def test_per_field_scores_including_zero_and_confirmed_absence_do_not_trigger_retries(monkeypatch):
    calls = []
    scores = {name: i / (len(VALUES)-1) for i, name in enumerate(VALUES)}
    scores["post_index"] = 1.0
    def provider(**kwargs):
        calls.append(kwargs)
        result = answer(kwargs, values={"post_index": None})
        for name, score in scores.items():
            result.parsed[name]["confidence"] = score
        return result
    monkeypatch.setattr(llm, "call_llm_json_with_fallback", provider)
    fields = await llm.extract_fields(TEXT, load_profile("bankruptcy_application"))
    assert len(calls) == 1
    assert {n: f["confidence"] for n, f in fields.items()} == scores
    assert fields["passport_series"]["confidence"] == 0
    assert fields["post_index"]["value"] is None and fields["post_index"]["confidence"] == 1
    assert all(f["model_confidence"] == scores[n] for n, f in fields.items())


@pytest.mark.asyncio
async def test_header_quote_accepts_space_in_place_of_hyphenated_line_break(monkeypatch):
    source_header = HEADER.replace("Тестовая область,", "Тестовая область, р-\nн. Тестовый,")
    quote = source_header.replace("\n", " ")
    calls = []
    def provider(**kwargs):
        calls.append(kwargs)
        return answer(kwargs, header=quote, values={"registration_address": VALUES["registration_address"].replace(
            "Тестовая область,", "Тестовая область, р-н. Тестовый,")})
    monkeypatch.setattr(llm, "call_llm_json_with_fallback", provider)
    fields = await llm.extract_fields(TEXT.replace(HEADER, source_header), load_profile("bankruptcy_application"))
    assert len(calls) == 1
    assert fields["last_name"]["value"] == "Тестов"
    assert "р-н. Тестовый" in fields["registration_address"]["value"]
    with pytest.raises(ValueError):
        llm._validated_header(quote.replace("Тестов Иван", "Чужой Иван"), source_header)


@pytest.mark.asyncio
@pytest.mark.parametrize("case,printed,proposed,accepted", [
    ("line", "Свердлов-\nской области, р-н Тестовый", "Свердловской области, р-н Тестовый", True),
    ("crlf", "Екатерин- \r\n  бург", "Екатеринбург", True),
    ("compound", "Санкт-\nПетербург", "СанктПетербург", False),
    ("ambiguous", "Ханты-\nМансийского округа", "ХантыМансийского округа", False),
    ("space", "Свердлов- ской области", "Свердловской области", False),
    ("inline", "Свердлов-ской области", "Свердловской области", False),
    ("body", "Свердлов-ской области", "Свердловской области", False),
    ("changed", "Свердлов-\nской области", "Свердловская область", False),
    ("unknown", "Вымышленно-\nтестоград", "Вымышленнотестоград", False),
    ("vision", "Екатерин-\nбург", "Екатеринбург", False),
    ("retry", "Екатерин-\nбург", "Екатеринбург", True),
    ("two", "Екатерин-\nбург Свердлов-\nской области", "Екатеринбург Свердловской области", True),
    ("abbreviation", "Тестовый р-\nн", "Тестовый рн", False),
    ("duplicate", "Екатерин-\nбург", "Екатеринбург", False),
    ("retained", "Санкт-\nПетербург", "Санкт-Петербург", True),
], ids=["line", "crlf", "compound", "ambiguous", "space", "inline", "body", "changed",
        "unknown", "vision", "retry", "two", "abbreviation", "duplicate", "retained"])
async def test_birth_place_line_wrap(monkeypatch, case, printed, proposed, accepted):
    source = HEADER.replace("г. Тест.", printed + ".")
    if case == "duplicate":
        source += " место рождения: Екатерин-бург."
    quote = " ".join(source.split())
    evidence = "место рождения: " + " ".join(printed.split())
    text = source + "\nЗаявление"
    if case == "body":
        text += "\n" + source.replace("Свердлов-ской", "Свердлов-\nской")
    if case == "vision":
        text = ""
        monkeypatch.setattr(llm, "_document_images", lambda _: ["synthetic"])
    calls = []

    def provider(**kw):
        calls.append(properties(kw))
        value = "Другой город" if case == "retry" and len(calls) == 1 else proposed
        reply = answer(kw, header=quote, values={"birth_place": value})
        reply.parsed["birth_place"]["evidence"] = evidence
        return reply

    monkeypatch.setattr(llm, "call_llm_json_with_fallback", provider)
    fields = await llm.extract_fields(text, load_profile("bankruptcy_application"), storage_path="test.pdf")
    place = fields["birth_place"]
    assert place["value"] == (proposed.upper() if accepted else None)
    assert place["evidence"] == evidence
    assert place["confidence"] == (0.93 if accepted else None)
    assert bool(place.get("validation_issue")) is not accepted
    assert fields["passport_number"]["value"] == "001234"
    retries = 0 if accepted else 3
    if case == "retry":
        retries = 1
    assert calls[1:] == [{"birth_place"}] * retries
    assert review_requirement(1, profile_field_issues(fields, "bankruptcy_application"))[0] is not accepted


@pytest.mark.asyncio
async def test_dispatch_uses_only_argon_and_never_local_parser(monkeypatch):
    from ocr_platform.services import bankruptcy_application
    monkeypatch.setattr(bankruptcy_application, "extract_fields", lambda *a: pytest.fail("Local fallback forbidden"))
    calls = []
    def provider(**kwargs):
        calls.append(kwargs)
        return answer(kwargs)
    monkeypatch.setattr(llm, "call_llm_json_with_fallback", provider)
    fields = await simple_extract_fields(TEXT, load_profile("bankruptcy_application"), "bankruptcy_application", "run", "doc")
    assert len(calls) == 1 and calls[0]["models"] == ["google/gemini-4-argon"]
    assert calls[0]["document_id"] == "doc" and calls[0]["pipeline_run_id"] == "run"
    assert {name: info["value"] for name, info in fields.items()} == VALUES
    assert all(info["source"] == "bankruptcy_llm" and info["confidence"] == 0.93 for info in fields.values())
    assert fields["passport_number"]["passport_kind"] == "russian"


@pytest.mark.asyncio
async def test_only_required_empty_fields_get_three_retries(monkeypatch):
    calls = []
    def provider(**kwargs):
        calls.append(kwargs)
        return answer(kwargs, values={"issue_date": None, "patronymic": None, "post_index": None})
    monkeypatch.setattr(llm, "call_llm_json_with_fallback", provider)
    text = TEXT + "\n" + "Приложение.\n" * 1000 + "Конец документа"
    fields = await llm.extract_fields(text, load_profile("bankruptcy_application"))
    assert len(calls) == 4
    assert all(properties(call) == {"issue_date"} for call in calls[1:])
    assert all(call["user_content"] == text for call in calls)
    assert fields["issue_date"]["value"] is None and fields["issue_date"]["empty_field_retries"] == 3
    assert "empty_field_retries" not in fields["patronymic"]
    assert fields["passport_number"]["value"] == "001234"
    assert review_requirement(1.0, profile_field_issues(fields, "bankruptcy_application"))[0]


@pytest.mark.asyncio
async def test_retry_fills_only_missing_and_keeps_previous_values(monkeypatch):
    calls = []
    def provider(**kwargs):
        calls.append(kwargs)
        result = answer(kwargs, values={"issue_date": None} if len(calls) == 1 else {})
        for name in properties(kwargs) & VALUES.keys():
            result.parsed[name]["confidence"] = 0.24 if len(calls) == 1 else 0.87
        return result
    monkeypatch.setattr(llm, "call_llm_json_with_fallback", provider)
    fields = await llm.extract_fields(TEXT, load_profile("bankruptcy_application"))
    assert len(calls) == 2 and properties(calls[1]) == {"issue_date"}
    assert fields["issue_date"]["value"] == "03.04.2010"
    assert fields["passport_number"]["value"] == "001234"
    assert fields["passport_number"]["confidence"] == 0.24
    assert fields["issue_date"]["confidence"] == fields["issue_date"]["model_confidence"] == 0.87


@pytest.mark.asyncio
async def test_foreign_number_and_null_series_do_not_cause_retries(monkeypatch):
    header = HEADER.replace("Паспорт: 01 02 001234", "Иностранный паспорт: AB-0123456789")
    text = TEXT.replace(HEADER, header)
    calls = []
    def provider(**kwargs):
        calls.append(kwargs)
        return answer(kwargs, header=header, kind="foreign",
                      values={"passport_series": None, "passport_number": "AB-0123456789", "department_code": None})
    monkeypatch.setattr(llm, "call_llm_json_with_fallback", provider)
    fields = await llm.extract_fields(text, load_profile("bankruptcy_application"))
    assert len(calls) == 1
    assert fields["passport_series"]["value"] is None
    assert fields["passport_number"]["value"] == "AB-0123456789"
    assert profile_field_issues(fields, "bankruptcy_application") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["empty", "fabricated_date"])
async def test_bad_model_output_is_reviewed_without_local_fallback(monkeypatch, failure):
    from ocr_platform.services import bankruptcy_application
    monkeypatch.setattr(bankruptcy_application, "extract_fields", lambda *a: pytest.fail("Local fallback forbidden"))
    calls = []
    def provider(**kwargs):
        calls.append(kwargs)
        if failure == "empty":
            return None
        return answer(kwargs, values={"issue_date": "03.04.2011"})
    monkeypatch.setattr(llm, "call_llm_json_with_fallback", provider)
    fields = await llm.extract_fields(TEXT, load_profile("bankruptcy_application"))
    assert len(calls) == 4
    assert fields["issue_date"]["value"] is None
    assert review_requirement(1.0, profile_field_issues(fields, "bankruptcy_application"))[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["", "ФИО: "], ids=["plain", "name_label"])
async def test_header_without_label_is_accepted_from_literal_source_without_jev(monkeypatch, prefix):
    argon, verifications = [], []

    def argon_provider(**kwargs):
        argon.append(kwargs)
        return answer(kwargs, header=NOLABEL_HEADER)

    def jev_provider(**kwargs):
        verifications.append(kwargs)
        return jev_reply(kwargs, 0.99)

    monkeypatch.setattr(llm, "call_llm_json_with_fallback", argon_provider)
    monkeypatch.setattr(jev, "call_llm_json_with_fallback", jev_provider)
    text = NOLABEL_TEXT.replace(NOLABEL_HEADER, prefix + NOLABEL_HEADER)
    fields = await llm.extract_fields(text, load_profile("bankruptcy_application"))
    assert len(argon) == 1 and not verifications
    assert {name: info["value"] for name, info in fields.items()} == VALUES
    assert not any(info.get("validation_issue") for info in fields.values())
    assert fields["passport_number"]["header_quote"] == NOLABEL_HEADER
    assert profile_field_issues(fields, "bankruptcy_application") == []


@pytest.mark.parametrize("quote,source,code", [
    ("Тестов Иван Иванович, 01.02.1990 г.р.", "Другой текст", "header_quote"),
    ("Тестов Иван Иванович", "Заявление\nТестов Иван Иванович", "header_body"),
    ("Тестов Иван Иванович. Кредитор: ООО Чужой", "Тестов Иван Иванович. Кредитор: ООО Чужой", "header_other_party"),
    ("Тестов Иван Иванович. Адрес для почтовой корреспонденции: г. Чужой",
     "Тестов Иван Иванович. Адрес для почтовой корреспонденции: г. Чужой", "header_other_party"),
    ("Тестов Иван Иванович. Фактическое проживание: г. Чужой",
     "Тестов Иван Иванович. Фактическое проживание: г. Чужой", "header_other_party"),
])
def test_header_rejection_reasons_are_preserved(quote, source, code):
    with pytest.raises(llm.HeaderRejected) as error:
        llm._validated_header(quote, source)
    assert error.value.code == code
    assert isinstance(error.value, ValueError)


def test_header_quote_rejects_fabricated_label_and_accepts_literal_unlabelled_block():
    with pytest.raises(llm.HeaderRejected, match="дословную"):
        llm._validated_header("Должник: " + NOLABEL_HEADER, NOLABEL_TEXT)
    assert llm._validated_header(NOLABEL_HEADER, NOLABEL_TEXT) == NOLABEL_HEADER


@pytest.mark.asyncio
@pytest.mark.parametrize("with_label", [False, True])
@pytest.mark.parametrize("mode", ["confirmed", "rejected", "other_party", "changed_number"])
async def test_court_address_before_debtor(monkeypatch, mode, with_label):
    prelude = "Арбитражный суд Республики Тест\n123456, г. Тест, Тестовая улица, 10 а\n"
    if mode == "other_party":
        prelude += "Кредитор: "
    source = prelude + NOLABEL_HEADER + "\nЗаявление"
    quote = NOLABEL_HEADER.replace("001234", "009999") if mode == "changed_number" else NOLABEL_HEADER
    if with_label:
        quote = "Должник: " + quote
    gateway = MagicMock(side_effect=lambda **kw: jev_reply(kw, 0.1 if mode == "rejected" else 0.99))
    monkeypatch.setattr(jev, "call_llm_json_with_fallback", gateway)
    monkeypatch.setattr(llm, "call_llm_json_with_fallback", lambda **kw: answer(
        kw, header=quote, values={"passport_number": "009999"} if mode == "changed_number" else None,
    ))
    fields = await llm.extract_fields(source, load_profile("bankruptcy_application"))
    gateway.assert_called_once()
    issues = profile_field_issues(fields, "bankruptcy_application")
    assert review_requirement(1, issues)[0] == (mode != "confirmed")
    if mode in {"confirmed", "rejected"}:
        assert fields["passport_number"]["value"] == "001234"
        assert fields["last_name"]["value"] == "Тестов"
    else:
        assert fields["passport_number"]["value"] is None
        assert fields["last_name"]["value"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("probability,accepted", [(0.6, True), (0.599, False)])
async def test_rejected_header_is_checked_by_jev_with_candidate_and_source(monkeypatch, probability, accepted):
    profile = load_profile("bankruptcy_application")
    assert profile["models"]["verification"] == {
        "provider": "router_ai", "model": "typesafe/jev-1.14", "timeout_seconds": 40.0, "threshold": 0.6,
    }
    argon, verifications = [], []

    def argon_provider(**kwargs):
        argon.append(kwargs)
        # The model added a label absent from the source, so the local quote
        # check rejects the header and JEV receives the same candidate.
        return answer(kwargs, header=HEADER)

    def jev_provider(**kwargs):
        verifications.append(kwargs)
        return jev_reply(kwargs, probability)

    monkeypatch.setattr(llm, "call_llm_json_with_fallback", argon_provider)
    monkeypatch.setattr(jev, "call_llm_json_with_fallback", jev_provider)
    fields = await llm.extract_fields(NOLABEL_TEXT, profile, document_id="doc", pipeline_run_id="run")
    assert len(argon) == 1 and len(verifications) == 1
    call = verifications[0]
    assert call["request_type"] == "decisions" and call["profile_id"] == "bankruptcy_application"
    assert call["models"] == ["typesafe/jev-1.14"] and call["timeout_seconds"] == 40.0
    assert call["document_id"] == "doc" and call["pipeline_run_id"] == "run"
    state = call["decisions_state"]
    assert state["document"] == NOLABEL_TEXT
    candidate = state["fields"]["debtor_candidate"]
    assert candidate["quote"] == HEADER
    assert candidate["value"] == VALUES
    question = call["decisions_questions"]["debtor_candidate"]
    assert question["type"] == "noul"
    assert "Правильно ли выбран должник в этом документе?" in question["instructions"]
    assert call["response_schema"] == call["decisions_questions"]
    assert {name: info["value"] for name, info in fields.items()} == VALUES
    verdict = fields["passport_number"]["identity_verification"]
    assert verdict["accepted"] is accepted and verdict["probability"] == probability
    assert verdict["threshold"] == 0.6 and verdict["status"] == ("accepted" if accepted else "rejected")
    if accepted:
        assert not any(info.get("validation_issue") for info in fields.values())
        assert profile_field_issues(fields, "bankruptcy_application") == []
    else:
        assert len(argon) == 1
        assert verdict["message"] == jev.IDENTITY_REVIEW
        assert all(info["value"] is not None for info in fields.values())
        assert [(issue.field_name, issue.code) for issue in profile_field_issues(fields, "bankruptcy_application")] == [
            ("debtor_header", "bankruptcy_application_requires_review"),
        ]
        assert review_requirement(1.0, profile_field_issues(fields, "bankruptcy_application")) == (
            True, "bankruptcy_application_requires_review",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["none", "timeout"])
async def test_unavailable_jev_keeps_values_and_stops_retries(monkeypatch, failure):
    argon, verifications = [], []

    def argon_provider(**kwargs):
        argon.append(kwargs)
        return answer(kwargs, header=HEADER)

    def jev_provider(**kwargs):
        verifications.append(kwargs)
        if failure == "timeout":
            raise TimeoutError

    monkeypatch.setattr(llm, "call_llm_json_with_fallback", argon_provider)
    monkeypatch.setattr(jev, "call_llm_json_with_fallback", jev_provider)
    fields = await llm.extract_fields(NOLABEL_TEXT, load_profile("bankruptcy_application"))
    assert len(argon) == 1 and len(verifications) == 1
    assert {name: info["value"] for name, info in fields.items()} == VALUES
    verdict = fields["passport_number"]["identity_verification"]
    assert verdict["status"] == "unavailable" and verdict["accepted"] is False
    assert verdict["probability"] is None
    assert verdict["message"] == jev.UNAVAILABLE_REVIEW
    assert [issue.field_name for issue in profile_field_issues(fields, "bankruptcy_application")] == ["debtor_header"]
    assert review_requirement(1.0, profile_field_issues(fields, "bankruptcy_application")) == (
        True, "bankruptcy_application_requires_review",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["issue_date", "passport_number"])
async def test_jev_accepted_header_continues_only_missing_required_retries(monkeypatch, missing):
    argon, verifications = [], []

    def argon_provider(**kwargs):
        argon.append(kwargs)
        if len(argon) == 1:
            return answer(kwargs, values={missing: None})
        return answer(kwargs)

    def jev_provider(**kwargs):
        verifications.append(kwargs)
        return jev_reply(kwargs, 0.9)

    monkeypatch.setattr(llm, "call_llm_json_with_fallback", argon_provider)
    monkeypatch.setattr(jev, "call_llm_json_with_fallback", jev_provider)
    fields = await llm.extract_fields(NOLABEL_TEXT, load_profile("bankruptcy_application"))
    assert len(argon) == 2 and len(verifications) == 1
    assert properties(argon[1]) == {missing}
    assert argon[1]["user_content"] == NOLABEL_TEXT
    assert {name: info["value"] for name, info in fields.items()} == VALUES
    assert fields[missing]["empty_field_retries"] == 1
    assert fields["passport_number"]["identity_verification"] == {
        "status": "accepted", "accepted": True, "probability": 0.9,
        "threshold": 0.6, "model": "typesafe/jev-1.14",
    }
    assert profile_field_issues(fields, "bankruptcy_application") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["rejected", "unavailable"])
async def test_jev_on_retry_without_passport_number_keeps_both_review_reasons(monkeypatch, status):
    argon, verifications = [], []

    def argon_provider(**kwargs):
        argon.append(kwargs)
        return answer(kwargs, header="" if len(argon) == 1 else HEADER, values={"passport_number": None})

    def jev_provider(**kwargs):
        verifications.append(kwargs)
        if status == "unavailable":
            raise TimeoutError
        return jev_reply(kwargs, 0.1)

    monkeypatch.setattr(llm, "call_llm_json_with_fallback", argon_provider)
    monkeypatch.setattr(jev, "call_llm_json_with_fallback", jev_provider)
    fields = await llm.extract_fields(NOLABEL_TEXT, load_profile("bankruptcy_application"))
    assert len(argon) == 2 and len(verifications) == 1
    assert fields["last_name"]["value"] == VALUES["last_name"]
    assert fields["passport_number"]["value"] is None
    verdict = fields["passport_number"]["identity_verification"]
    assert verdict["status"] == status and verdict["accepted"] is False
    issues = profile_field_issues(fields, "bankruptcy_application")
    assert sorted(issue.field_name for issue in issues) == ["debtor_header", "passport_number"]
    assert next(issue.message for issue in issues if issue.field_name == "debtor_header") == verdict["message"]
    assert review_requirement(1.0, issues) == (True, "bankruptcy_application_requires_review")


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["header_quote", "header_body", "header_other_party"])
async def test_each_local_header_rejection_goes_to_jev(monkeypatch, code):
    argon, verifications = [], []
    source = TEXT
    header = HEADER

    def argon_provider(**kwargs):
        argon.append(kwargs)
        if code == "header_quote":
            return answer(kwargs, header=HEADER.replace("Тестов Иван", "Чужой Иван"))
        if code == "header_body":
            return answer(kwargs, header="Тело документа.")
        return answer(kwargs, header=HEADER + " Кредитор: ООО Чужой")

    def jev_provider(**kwargs):
        verifications.append(kwargs)
        return jev_reply(kwargs, 0.1)

    monkeypatch.setattr(llm, "call_llm_json_with_fallback", argon_provider)
    monkeypatch.setattr(jev, "call_llm_json_with_fallback", jev_provider)
    if code == "header_other_party":
        header = HEADER + " Кредитор: ООО Чужой"
        source = TEXT.replace(HEADER, header)
    fields = await llm.extract_fields(source, load_profile("bankruptcy_application"))
    assert len(argon) == 1 and len(verifications) == 1
    assert fields["passport_number"]["identity_verification"]["status"] == "rejected"
    verdicts = [info["identity_verification"] for info in fields.values() if info.get("identity_verification")]
    assert len(verdicts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("responses", "status"), [
    ((0.599,), "rejected"),
    ((0.6,), "accepted"),
    (("refusal", 0.9), "accepted"),
    (("timeout", 0.1), "rejected"),
    (("timeout", 0.6), "accepted"),
    (("timeout", "timeout"), "unavailable"),
    (("refusal", "refusal"), "unavailable"),
    (("refusal", "timeout"), "unavailable"),
    ((0.0,), "rejected"),
], ids=["negative", "threshold", "refusal-success", "timeout-negative", "timeout-success",
        "two-timeouts", "two-refusals", "refusal-timeout", "zero"])
async def test_jev_retries_only_technical_failures(monkeypatch, responses, status):
    import json

    import httpx

    from ocr_platform.services import llm_gateway

    argon, requests = [], []

    def argon_provider(**kwargs):
        argon.append(kwargs)
        return answer(kwargs)

    def handle_request(self, request):
        requests.append((str(request.url), json.loads(request.content)))
        reply = responses[len(requests) - 1]
        if reply == "timeout":
            raise httpx.ReadTimeout("synthetic", request=request)
        if reply == "refusal":
            return httpx.Response(200, json={"refusal": "synthetic"})
        return httpx.Response(200, json={"answers": {"debtor_candidate": {"type": "noul", "noul": reply}}})

    monkeypatch.setattr(llm, "call_llm_json_with_fallback", argon_provider)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle_request)
    monkeypatch.setattr(llm_gateway, "_resolve_provider_credentials", lambda *_: ("test", "https://router.invalid/v1"))
    monkeypatch.setattr(llm_gateway, "_log_llm_call_to_mlflow", lambda **kwargs: None)
    fields = await llm.extract_fields(NOLABEL_TEXT, load_profile("bankruptcy_application"))
    assert len(argon) == 1
    assert len(requests) == len(responses)
    assert requests[0][0] == "https://router.invalid/v1/decisions"
    assert requests[0][1]["model"] == "typesafe/jev-1.14"
    assert all(request == requests[0] for request in requests)
    assert {name: info["value"] for name, info in fields.items()} == VALUES
    verdict = fields["passport_number"]["identity_verification"]
    assert verdict["status"] == status
    assert verdict["probability"] == (None if status == "unavailable" else responses[-1])
    issues = profile_field_issues(fields, "bankruptcy_application")
    expected = [] if status == "accepted" else ["debtor_header"]
    # An exhausted provider refusal also stops recovery for the whole document.
    if status == "unavailable" and "refusal" in responses:
        expected.append("passport_number")
        assert any(issue.code == "llm_extraction_failed" for issue in issues)
    assert sorted(issue.field_name for issue in issues) == expected
    assert review_requirement(1.0, issues)[0] is (status != "accepted")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["creditor", "fake_number", "fake_label_creditor", "body",
                                 "spouse", "representative", "cross_title", "fake_spouse", "cell", "split_role",
                                 "numbered_creditor", "fake_numbered_creditor", "claimant",
                                 "agent_info", "creditor_info", "joint_title", "unmarked", "applicant",
                                 "nested_applicant", "nested_debtor", "debtor_cell", "applicant_cell",
                                 "slash", "dash", "comma", "same_party", "slash_fake",
                                 "proxy", "proxy_cell", "proxy_label", "unknown_role",
                                 "role_before_name", "role_in_quote", "role_cell",
                                 "court_role_cell", "court_role_name"])
async def test_identity_verdict_cannot_override_document(monkeypatch, mode):
    source = "Должник: Другое лицо\nКредитор № 1: " + NOLABEL_HEADER + "\nЗаявление"
    header = NOLABEL_HEADER if mode == "creditor" else HEADER
    values = {}
    if mode in {"numbered_creditor", "fake_numbered_creditor"}:
        source = source.replace("Кредитор № 1:", "Кредитор1:")
        header = NOLABEL_HEADER if mode == "numbered_creditor" else HEADER
    if mode in {"claimant", "joint_title", "unmarked", "applicant"}:
        role = {"claimant": "Взыскатель: ", "joint_title": "Кредитор-заявитель: ",
                "applicant": "Заявитель: ", "unmarked": ""}[mode]
        source = role + NOLABEL_HEADER + "\nДолжник: Другое лицо\nЗаявление"
        header = NOLABEL_HEADER
    if mode in {"slash", "dash", "comma", "same_party", "slash_fake"}:
        separator = {"dash": "-", "comma": ", ", "same_party": " он же "}.get(mode, "/")
        source = "Кредитор" + separator + "заявитель: " + NOLABEL_HEADER + "\nЗаявление"
        header = HEADER if mode == "slash_fake" else NOLABEL_HEADER
    if mode in {"proxy", "proxy_cell", "proxy_label", "unknown_role"}:
        role = "Доверенное лицо должника" if mode != "unknown_role" else "Иной участник дела"
        source = role + ("\n" if mode == "proxy_cell" else ": ") + NOLABEL_HEADER + "\nЗаявление"
        header = HEADER if mode == "proxy_label" else NOLABEL_HEADER
    if mode in {"role_before_name", "role_in_quote", "role_cell"}:
        label = {"role_before_name": "Иной участник дела: ФИО: ", "role_in_quote": "Иной участник дела: ",
                 "role_cell": "Иной участник дела\n"}[mode]
        source = label + NOLABEL_HEADER + "\nЗаявление"
        header = label + NOLABEL_HEADER if mode == "role_in_quote" else NOLABEL_HEADER
    if mode in {"court_role_cell", "court_role_name"}:
        label = "ФИО: " if mode == "court_role_name" else ""
        source = "Арбитражный суд.\nИной участник дела\n" + label + NOLABEL_HEADER + "\nЗаявление"
        header = NOLABEL_HEADER
    if mode in {"agent_info", "creditor_info"}:
        role = "представителе должника" if mode == "agent_info" else "кредиторе"
        source = "Должник: Другое лицо\nСведения о " + role + ": " + NOLABEL_HEADER + "\nЗаявление"
        header = NOLABEL_HEADER
    if mode == "fake_number":
        source = TEXT
        header = HEADER.replace("001234", "009999")
        values["passport_number"] = "009999"
    if mode == "body":
        source = "Заявление\n" + HEADER
    if mode in {"spouse", "representative", "fake_spouse"}:
        role = "Представитель должника" if mode == "representative" else "Супруга должника"
        source = "Должник: Другое лицо\n" + role + ": " + NOLABEL_HEADER + "\nЗаявление"
        header = HEADER if mode == "fake_spouse" else NOLABEL_HEADER
    if mode in {"cell", "split_role"}:
        header = (": " if mode == "split_role" else "\n") + NOLABEL_HEADER
        source = "Должник: Другое лицо\nПредставитель должника" + header + "\nЗаявление"
    if mode in {"debtor_cell", "applicant_cell"}:
        role = "Должник" if mode == "debtor_cell" else "Заявитель"
        header = NOLABEL_HEADER
        source = header + "\n" + role + "\nДругое лицо\nЗаявление"
    if mode in {"nested_applicant", "nested_debtor"}:
        role = "Заявитель" if mode == "nested_applicant" else "Должник"
        header = "Другое лицо\n" + role + ": " + NOLABEL_HEADER
        source = "Должник: " + header + "\nЗаявление"
    if mode == "cross_title":
        header = "Другое лицо\nЗаявление\n" + NOLABEL_HEADER
        source = "Должник: " + header
    calls = []

    def extract(**kw):
        calls.append(kw)
        return answer(kw, header=header, values=values)

    monkeypatch.setattr(llm, "call_llm_json_with_fallback", extract)
    monkeypatch.setattr(jev, "call_llm_json_with_fallback", lambda **kw: jev_reply(kw, .99))
    result = await llm.extract_fields(source, load_profile("bankruptcy_application"))
    assert len(calls) == 1
    assert result["passport_number"]["value"] is None and result["last_name"]["value"] is None
    assert result["passport_number"]["identity_verification"]["accepted"]
    assert review_requirement(1, profile_field_issues(result, "bankruptcy_application"))[0]


@pytest.mark.asyncio
async def test_jev_uses_native_decisions_request_and_probability(monkeypatch):
    from ocr_platform.services import llm_gateway

    posted = []

    class Client:
        def __init__(self, timeout):
            assert timeout == 40.0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, json, headers):
            posted.append((url, json))
            return SimpleNamespace(
                raise_for_status=lambda: None,
                json=lambda **kwargs: {"answers": {
                    "debtor_candidate": {"type": "noul", "noul": 0.77},
                }, "usage": {"input_tokens": 11, "output_tokens": 2}},
            )

    monkeypatch.setattr(llm_gateway.httpx, "Client", Client)
    monkeypatch.setattr(llm_gateway, "_resolve_provider_credentials", lambda *_: ("test", "https://router.invalid/v1"))
    monkeypatch.setattr(llm_gateway, "_log_llm_call_to_mlflow", lambda **kwargs: None)
    monkeypatch.setattr(llm_gateway.timeline, "active", lambda: False)
    verdict = await jev.verify_debtor(
        NOLABEL_HEADER, {"last_name": "Тестов"}, load_profile("bankruptcy_application")["models"]["verification"],
        document=NOLABEL_TEXT,
    )
    assert verdict["accepted"] is True and verdict["probability"] == 0.77
    assert "message" not in verdict
    url, body = posted[0]
    assert url == "https://router.invalid/v1/decisions"
    assert body["model"] == "typesafe/jev-1.14"
    assert body["state"] == {"document": NOLABEL_TEXT, "fields": {
        "debtor_candidate": {"quote": NOLABEL_HEADER, "value": {"last_name": "Тестов"}},
    }}
    assert set(body["questions"]) == {"debtor_candidate"}


@pytest.mark.parametrize("case", ["mail", "ambiguous", "second", "mixed_role"])
def test_registration_label_boundaries(case):
    labels = {
        "mail": "Адрес для корреспонденции: Зарегистрирован по адресу:",
        "ambiguous": "Адрес регистрации: (адрес для корреспонденции):",
        "second": "Адрес регистрации: (адрес для корреспонденции): Зарегистрирован по адресу: "
                  "г. Первый. Адрес для корреспонденции:",
        "mixed_role": "Адрес регистрации: (адрес для корреспонденции): Зарегистрирована по адресу:",
    }
    header = HEADER.replace("адрес регистрации:", labels[case])
    prefix = "Кредитор / Заявитель / " if case == "mixed_role" else ""
    with pytest.raises(llm.HeaderRejected) as rejected:
        llm._validated_header(header, prefix + header + "\nЗаявление")
    assert rejected.value.code == "header_other_party"


@pytest.mark.asyncio
async def test_optional_address_from_correspondence_is_rejected_without_retry(monkeypatch):
    calls = []
    def provider(**kwargs):
        calls.append(kwargs)
        response = answer(kwargs)
        response.parsed["post_index"] = {"value": "999999", "evidence": "Адрес для почтовой корреспонденции: 999999, г. Чужой.",
                                         "confidence": 0.99, "reasoning": "Ошибочная роль адреса."}
        return response
    monkeypatch.setattr(llm, "call_llm_json_with_fallback", provider)
    fields = await llm.extract_fields(TEXT, load_profile("bankruptcy_application"))
    assert len(calls) == 1 and fields["post_index"]["value"] is None
    assert fields["post_index"]["validation_issue"]
    assert fields["post_index"]["confidence"] is None
    assert fields["post_index"]["model_confidence"] == 0.99


@pytest.mark.asyncio
async def test_retry_cannot_rewrite_filled_fields(monkeypatch):
    calls = []
    def provider(**kwargs):
        calls.append(kwargs)
        response = answer(kwargs, values={"issue_date": None} if len(calls) == 1 else {})
        if len(calls) > 1:
            response.parsed["passport_number"] = deepcopy(response.parsed["issue_date"])
        return response
    monkeypatch.setattr(llm, "call_llm_json_with_fallback", provider)
    fields = await llm.extract_fields(TEXT, load_profile("bankruptcy_application"))
    assert len(calls) == 4
    assert fields["passport_number"]["value"] == "001234"
    assert fields["issue_date"]["value"] is None


@pytest.mark.asyncio
async def test_vision_retries_keep_original_images_and_only_required_fields(monkeypatch):
    images = [{"type": "image_url", "image_url": {"url": "data:image/png;base64,test"}}]
    render_calls = []
    def render(path):
        render_calls.append(path)
        return images
    monkeypatch.setattr(llm, "_document_images", render)
    calls = []
    def provider(**kwargs):
        calls.append(kwargs)
        return answer(kwargs, values={"issue_date": None, "post_index": None})
    monkeypatch.setattr(llm, "call_llm_json_with_fallback", provider)
    fields = await llm.extract_fields("", load_profile("bankruptcy_application"), storage_path="scan.pdf")
    assert render_calls == ["scan.pdf"]
    assert len(calls) == 4 and all(c["image_parts"] is images for c in calls)
    assert all(properties(c) == {"issue_date"} for c in calls[1:])
    assert fields["passport_number"]["value"] == "001234"
    assert fields["passport_number"]["input_mode"] == "vision"
    assert fields["passport_number"]["validation_issue"]
    assert fields["_raw_text"] == HEADER
    assert "empty_field_retries" not in fields["post_index"]


@pytest.mark.asyncio
async def test_text_mode_never_renders_or_attaches_images(monkeypatch):
    monkeypatch.setattr(llm, "_document_images", lambda *a: pytest.fail("Native text must not be rendered"))
    def provider(**kwargs):
        assert kwargs["image_parts"] is None
        return answer(kwargs)
    monkeypatch.setattr(llm, "call_llm_json_with_fallback", provider)
    fields = await llm.extract_fields(TEXT, load_profile("bankruptcy_application"), storage_path="source.pdf")
    assert fields["passport_number"]["input_mode"] == "text" and "_raw_text" not in fields


@pytest.mark.asyncio
@pytest.mark.parametrize("printed,number", [
    ("01 02 001234", "020012"), ("01 02 001234", "123456"),
    ("01 02 № 001 234", "123456"), ("01020012345", "001234"),
], ids=["020012", "123456", "spaced", "overlong"])
async def test_identity_verdict_does_not_confirm_unrelated_digits(monkeypatch, printed, number):
    header = HEADER.replace("01 02 001234", printed)

    def extract(**kw):
        return answer(kw, header=header, values={"passport_number": number})

    gateway = MagicMock(side_effect=extract)
    monkeypatch.setattr(llm, "call_llm_json_with_fallback", gateway)
    monkeypatch.setattr(jev, "call_llm_json_with_fallback", lambda **kw: jev_reply(kw, .99))
    result = await llm.extract_fields(NOLABEL_TEXT.replace("01 02 001234", printed), load_profile("bankruptcy_application"))
    assert gateway.call_count == 4
    assert result["passport_number"]["value"] is None
    assert result["passport_number"]["identity_verification"]["accepted"]
    assert review_requirement(1, profile_field_issues(result, "bankruptcy_application"))[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("printed", [
    "Паспорт: 01 02 № 001 234", "Паспортные данные: 01 02 001234",
    "Паспорт гражданина Российской Федерации серия: 0102, номер: 001234",
    "Паспорт: 01 02 № 001 234 03.04.2010 г.",
    "Серия паспорта: 01 02, номер паспорта: 001234",
    "Серия паспорта РФ: 0102; номер паспорта РФ: 001234",
], ids=["grouped", "details", "long_label", "next_date", "separate", "separate_rf"])
async def test_explicit_debtor_after_creditor_with_grouped_digits(monkeypatch, printed):
    header = ("Заявитель (должник): " + NOLABEL_HEADER).replace("Паспорт: 01 02 001234", printed)
    source = "Кредитор: ООО Тест\n" + header + "\nЗаявление"
    gateway = MagicMock(side_effect=lambda **kw: answer(kw, header=header))
    monkeypatch.setattr(llm, "call_llm_json_with_fallback", gateway)
    monkeypatch.setattr(jev, "call_llm_json_with_fallback", lambda **kw: pytest.fail("unexpected JEV"))
    result = await llm.extract_fields(source, load_profile("bankruptcy_application"))
    gateway.assert_called_once()
    assert {key: result[key]["value"] for key in VALUES} == VALUES
    assert not profile_field_issues(result, "bankruptcy_application")


@pytest.mark.asyncio
async def test_surname_beginning_with_role_is_not_a_party_label(monkeypatch):
    header = HEADER.replace("Тестов Иван", "Супругов Иван")
    gateway = MagicMock(side_effect=lambda **kw: answer(kw, header=header, values={"last_name": "Супругов"}))
    monkeypatch.setattr(llm, "call_llm_json_with_fallback", gateway)
    monkeypatch.setattr(jev, "call_llm_json_with_fallback", lambda **kw: pytest.fail("unexpected JEV"))
    result = await llm.extract_fields(TEXT.replace(HEADER, header), load_profile("bankruptcy_application"))
    gateway.assert_called_once()
    assert result["last_name"]["value"] == "Супругов"
    assert result["passport_number"]["value"] == "001234"
    assert not profile_field_issues(result, "bankruptcy_application")
