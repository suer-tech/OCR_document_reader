import json
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from zipfile import ZipFile

import httpx
import pymupdf
import pytest
from PIL import Image
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from ocr_platform.observability.langfuse_tracing import PipelineTracer
from ocr_platform.orchestration import router, run_processor
from ocr_platform.services import document_intel_service
from ocr_platform.services import passport_vision_service as vision
from ocr_platform.storage import models


@pytest.fixture
def picture(tmp_path):
    path = tmp_path / "passport.png"
    Image.new("RGB", (80, 120), "white").save(path)
    return path


def passport_values():
    return {
        "passport_series": "0306", "passport_number": "001234", "last_name": "Тестов",
        "first_name": "Иван", "patronymic": "Иванович", "gender": "Мужской",
        "birth_date": "01.02.1990", "birth_place": "г. Тестовый", "issue_date": "03.04.2010",
        "department_code": "001-002", "issued_by": "Тестовым отделом",
        "registration_address": "123456, г. Тестовый, ул. Синтетическая, д. 17А, кв. 999",
        "region": "Тестовая область", "city": "г. Тестовый", "street": "ул. Синтетическая",
        "post_index": None,
    }


def answer(profile, **values):
    return {**dict.fromkeys(profile["fields"]), "raw_text": "ТЕСТОВ 03 06 001234", **values}


@pytest.fixture
def transport(monkeypatch):
    monkeypatch.setattr(vision, "get_settings", lambda: SimpleNamespace(
        router_ai_api_key="test-key", router_ai_base_url="https://router.invalid/api/v1"))
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    client.post = AsyncMock()
    monkeypatch.setattr(vision.httpx, "AsyncClient", MagicMock(return_value=client))

    def respond(data, *, status=200, finish_reason="stop"):
        client.post.return_value = httpx.Response(status, request=httpx.Request("POST", "https://router.invalid"),
            json={"choices": [{"finish_reason": finish_reason,
                               "message": {"content": data if isinstance(data, str) else json.dumps(data)}}]})
    return client, respond


@pytest.mark.asyncio
@pytest.mark.usefixtures("presence_yes")
async def test_direct_image_retries_only_missing_required_fields_bypasses_text_agent(picture, transport, monkeypatch):
    profile = router.load_profile("passport_main")
    client, respond = transport
    respond(answer(profile, passport_series="03 06", passport_number="001234", department_code="001002"))
    from ocr_platform.services import extraction_agent
    old_agent = AsyncMock(side_effect=AssertionError("Text agent must not run"))
    monkeypatch.setattr(extraction_agent, "run_agent_extraction", old_agent)
    fields = await document_intel_service.simple_extract_fields(
        "STALE OCR MUST NOT BE USED", profile, "passport_main", "run", "doc", str(picture))
    assert fields["passport_series"]["value"] == "0306"
    assert fields["passport_number"]["value"] == "001234"
    assert fields["department_code"]["value"] == "001-002"
    assert fields["passport_series"]["confidence"] is None
    assert fields["_raw_text"] == "ТЕСТОВ 03 06 001234"
    old_agent.assert_not_awaited()
    # The mock repeats a full object instead of the requested subset. Preserve
    # the initial fields and stop after the invalid patch and its fallback.
    assert client.post.await_count == 3
    request = client.post.await_args_list[0].kwargs["json"]
    assert client.post.await_args.kwargs["json"]["model"] == "deepseek/deepseek-v4.1-flash-1214"
    assert request["model"] == "google/gemini-3-flash-preview"
    assert request["reasoning_effort"] == "low"
    assert request["temperature"] == 0.0
    content = request["messages"][0]["content"]
    assert len(content) == 2
    assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert "STALE OCR" not in content[0]["text"]


@pytest.mark.asyncio
async def test_all_pdf_pages_go_in_one_request(tmp_path, transport):
    path = tmp_path / "passport.pdf"
    with pymupdf.open() as pdf:
        pdf.new_page(width=100, height=140)
        pdf.new_page(width=100, height=140)
        pdf.save(path)
    client, respond = transport
    profile = router.load_profile("passport_main")
    respond(answer(profile))
    await vision.extract_passport_fields(str(path), profile)
    assert client.post.await_count == 2
    parts = client.post.await_args.kwargs["json"]["messages"][0]["content"]
    assert len([p for p in parts if p["type"] == "image_url"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["not JSON", {"raw_text": "missing fields"}])
async def test_bad_output_requests_manual_review(picture, transport, bad):
    client, respond = transport
    respond(bad)
    fields = await vision.extract_passport_fields(str(picture), router.load_profile("passport_main"))
    assert client.post.await_count == 2
    assert "deepseek/deepseek-v4.1-flash-1214" in next(info["llm_failure"] for info in fields.values() if isinstance(info, dict))


@pytest.mark.asyncio
async def test_truncated_response_requests_manual_review(picture, transport):
    client, respond = transport
    profile = router.load_profile("passport_main")
    respond(answer(profile), finish_reason="length")
    fields = await vision.extract_passport_fields(str(picture), profile)
    assert client.post.await_count == 2
    assert "лимиту токенов" in fields[next(iter(profile["fields"]))]["llm_failure"]


@pytest.mark.parametrize("value", [306, True, {"value": "0306"}])
def test_identifier_must_be_string(value):
    profile = router.load_profile("passport_main")
    with pytest.raises(ValueError, match="must be a string"):
        vision._parse_fields(json.dumps(answer(profile, passport_series=value)), profile)


def test_invalid_digits_not_guessed():
    profile = router.load_profile("passport_main")
    result = vision._parse_fields(json.dumps(answer(profile, passport_series="О306")), profile)
    assert result["passport_series"]["value"] is None


@pytest.mark.parametrize("name,value,expected", [
    ("issued_by", "  Отделом\n УФМС\tРоссии № №2 по\u00a0Башкирской АССР ",
     "ОТДЕЛОМ УФМС РОССИИ №2 ПО БАШКИРСКОЙ АССР"),
    ("birth_place", " г. Орёл\nОрловская\tобл. ", "Г. ОРЁЛ ОРЛОВСКАЯ ОБЛ."),
    ("birth_place", "с. Ивановка , Башкирская АССР", "С. ИВАНОВКА, БАШКИРСКАЯ АССР"),
    ("registration_address", " г. Орёл\nул. Лесная д. 03 к. 2 кв. 01 ",
     "г. Орёл, ул. Лесная, д. 03, к. 2, кв. 01"),
    ("registration_address", "СНТ Берёзка, д. Ивановка, ул. 8 Марта, д. 1/3, литера А, ком. 136, 137",
     "СНТ Берёзка, д. Ивановка, ул. 8 Марта, д. 1/3, литера А, ком. 136, 137"),
    ("registration_address", "123456, г. Тест,, ул. Мира д. 1А стр. 2 помещ. 03",
     "123456, г. Тест, ул. Мира, д. 1А, стр. 2, помещ. 03"),
    ("registration_address", "г. Москва, 4-й проезд, дом 9/2", "г. Москва, 4-й проезд, дом 9/2"),
    ("registration_address", "Московская\nобласть, ул. Лесная\nПоляна, д. 3",
     "Московская область, ул. Лесная Поляна, д. 3"),
    ("birth_place", " \n ", None),
])
def test_passport_presentation_is_conservative_and_idempotent(name, value, expected):
    actual = vision._normalize_passport_value(name, value)
    assert actual == expected
    if actual:
        assert vision._normalize_passport_value(name, actual) == actual


def test_normalization_preserves_schema_raw_text_and_other_fields():
    profile = router.load_profile("passport_main")
    data = answer(profile, last_name="Михалёва", passport_series="0306",
                  issued_by="Отделом\nУФМС", birth_place="г. Орёл\nРСФСР")
    result = vision._parse_fields(json.dumps(data), profile)
    assert set(result) == set(profile["fields"]) | {"_raw_text"}
    assert result["_raw_text"] == data["raw_text"]
    assert result["last_name"]["value"] == "Михалёва"
    assert result["passport_series"]["value"] == "0306"
    assert result["issued_by"]["value"] == "ОТДЕЛОМ УФМС"
    assert result["birth_place"]["value"] == "Г. ОРЁЛ РСФСР"


@pytest.mark.parametrize("name,value,expected", [
    ("last_name", "  МИХАЛЁВА  ", "Михалёва"),
    ("last_name", "САЛТЫКОВ-ЩЕДРИН", "Салтыков-Щедрин"),
    ("first_name", "АННА\t МАРИЯ", "Анна Мария"),
    ("last_name", "Д'АРТАНЬЯН", "Д'Артаньян"),
    ("patronymic", "  ", None),
    ("patronymic", "РАХМАН ОГЛЫ", "Рахман оглы"),
    ("patronymic", "ЛЕЙЛА КЫЗЫ", "Лейла кызы"),
    ("birth_date", "29.02.2000", "29.02.2000"),
    ("birth_date", "29.02.1900", None),
    ("birth_date", "31.04.1980", None),
    ("birth_date", "1.02.1980", None),
    ("issue_date", "15.08.201", None),
    ("issue_date", "2019-08-15", None),
    ("issue_date", " 01.02.2019 ", "01.02.2019"),
    ("gender", "ЖЕН.", "Женский"),
    ("gender", " мужской ", "Мужской"),
    ("gender", "М", "Мужской"),
    ("gender", "не уверен, мужской", None),
    ("gender", "неизвестен", None),
    ("street", " ул.\n8 Марта ", "ул. 8 Марта"),
    ("street", "улица 1905 года", "улица 1905 года"),
    ("street", "4-й проезд", "4-й проезд"),
    ("street", "ул. Декабристов", "ул. Декабристов"),
    ("street", "ул. Мира, д. 03", None),
    ("street", "ул. Мира дом № 3А", None),
    ("street", "ул. Мира, корп. 2", None),
    ("street", "ул. Мира, кв: 3", None),
    ("street", "ул. Мира, кв. 3", None),
    ("street", "ул. Мира, 123456", None),
])
def test_passport_field_formats(name, value, expected):
    assert vision._normalize_passport_value(name, value) == expected


def test_rejected_values_keep_contract_and_raw_text():
    profile = router.load_profile("passport_main")
    data = answer(profile, birth_date="31.02.1980", gender="неизвестно", first_name="НАТАЛЬЯ")
    fields = vision._parse_fields(json.dumps(data), profile)
    assert fields["first_name"]["value"] == "Наталья"
    for name in ["birth_date", "gender"]:
        assert fields[name]["value"] is None
        assert "отклонено проверкой формата" in fields[name]["reasoning"]
        assert set(fields[name]) == {"value", "confidence", "reasoning", "source"}
    assert fields["_raw_text"] == data["raw_text"]
    registration = router.load_profile("passport_registration")
    address = "г. Тест, ул. 8 Марта, д. 3, кв. 4"
    fields = vision._parse_fields(json.dumps(answer(registration, registration_address=address,
                                                  street="ул. 8 Марта, д. 3")), registration)
    assert fields["street"]["value"] is None
    assert fields["registration_address"]["value"] == address


@pytest.mark.asyncio
@pytest.mark.parametrize("profile_id", ["passport_main", "passport_registration"])
@pytest.mark.parametrize("content_type", ["text", "doc", "docx", "image"])
@pytest.mark.usefixtures("presence_yes")
async def test_passport_source_follows_input_on_initial_and_retry(picture, transport, profile_id, content_type):
    profile = router.load_profile(profile_id)
    client, respond = transport
    values = passport_values()
    missing = "registration_address" if profile_id == "passport_registration" else "birth_place"
    initial = {name: values[name] for name in profile["fields"]}
    initial[missing] = None
    respond(answer(profile, **initial))
    first = client.post.return_value
    respond({missing: values[missing], "raw_text": values[missing]})
    client.post.side_effect = [first, client.post.return_value]
    source_text = "Текст исходного документа.\n" * 500 + "Конец документа"
    fields = await document_intel_service.simple_extract_fields(
        source_text, profile, profile_id, "run", "doc", str(picture), content_type=content_type,
    )
    assert client.post.await_count == 2
    assert fields[missing]["empty_field_retries"] == 1
    expected_value = "Г. ТЕСТОВЫЙ" if missing == "birth_place" else values[missing]
    assert fields[missing]["value"] == expected_value
    if content_type != "image":
        assert fields["_raw_text"] == source_text
        for request in client.post.await_args_list:
            parts = request.kwargs["json"]["messages"][0]["content"]
            assert any(source_text in part.get("text", "") for part in parts)
    expected_source = "из изображения паспорта" if content_type == "image" else "из текста документа"
    for name in set(profile["fields"]) - {"post_index"}:
        assert fields[name]["value"] is not None
        assert expected_source in fields[name]["reasoning"]
        assert fields[name]["source"] == "passport_vision"


@pytest.mark.asyncio
@pytest.mark.parametrize("address,expected,lookup_count", [
    ("г. Тест, ул. Тестовая, д. 1", "123456", 1),
    ("654321, г. Тест, ул. Тестовая, д. 1", "654321", 0),
], ids=["directory", "printed"])
async def test_registration_verifies_index_without_another_model_request(
    picture, transport, monkeypatch, address, expected, lookup_count
):
    client, respond = transport
    profile = router.load_profile("passport_registration")
    respond(answer(profile, registration_address=address, post_index="999999"))
    lookup = MagicMock(return_value="Found postal index: 123456")
    monkeypatch.setattr(vision, "search_postal_index_by_address", lookup)
    fields = await vision.extract_passport_fields(str(picture), profile)
    assert fields["post_index"]["value"] == expected
    assert fields["post_index"]["confidence"] == (0.9 if lookup_count else 1.0)
    assert fields["post_index"]["source"] == ("tool_fallback" if lookup_count else "registration_address")
    assert ("DaData" in fields["post_index"]["reasoning"]) == bool(lookup_count)
    assert lookup.call_count == lookup_count
    client.post.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("page_type,profile_id,response_kind", [
    *((page, profile, kind) for kind in ("success", "invalid", "empty", "http_error", "render_error", "text", "docx", "doc")
      for page, profile in ((None, "passport_main"), ("registration", "passport_registration"))),
    ("registration", "passport_registration", "filled"),
])
async def test_worker_routes_passport_input_and_saves_results(
    picture, transport, monkeypatch, page_type, profile_id, response_kind, presence_yes
):
    engine = create_engine("sqlite:///:memory:")
    models.Base.metadata.create_all(engine)

    @contextmanager
    def get_session():
        with Session(engine) as session:
            yield session

    from_text = response_kind in {"text", "docx", "doc"}
    file_type = response_kind if from_text else "image"
    suffix = {"text": ".txt", "docx": ".docx", "doc": ".doc"}.get(file_type)
    input_path = picture.with_suffix(suffix) if suffix else picture
    source_text = "Паспорт РФ. ТЕСТОВ 03 06 001234"
    if file_type == "text":
        input_path.write_text(source_text, encoding="utf-8")
    elif file_type == "docx":
        with ZipFile(input_path, "w") as archive:
            archive.writestr("[Content_Types].xml", "<Types/>")
            archive.writestr("word/document.xml", f'''<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
                <w:body><w:p><w:r><w:t>{source_text}</w:t></w:r></w:p></w:body></w:document>''')
    elif file_type == "doc":
        from ocr_platform.services import doc_service

        content = (Path(__file__).parents[1] / "fixtures" / "legacy_doc" / "russian.doc").read_bytes()
        input_path.write_bytes(content)
        monkeypatch.setattr(doc_service, "extract_doc_text", MagicMock(return_value=source_text))
    with get_session() as session:
        session.add(models.Document(id="doc", source_type="crm", document_type="passport"))
        session.add(models.DocumentFile(document_id="doc", storage_path=str(input_path), file_type=file_type))
        session.add(models.PipelineRun(id="run", document_id="doc", profile_id="passport", status="queued", page_type=page_type,
                                       webhook_url="https://callback.invalid"))
        if not from_text:
            session.add(models.TextVersion(document_id="doc", pipeline_run_id="run", text="STALE OCR MUST NOT BE USED"))
        session.commit()
    monkeypatch.setattr(run_processor.repository, "get_session", get_session)
    # The real context manager used to swallow extraction exceptions; a plain
    # MagicMock here hid the production failure from this integration test.
    tracer = object.__new__(PipelineTracer)
    tracer._enabled = True
    tracer._trace = None
    tracer._client = MagicMock()
    monkeypatch.setattr(run_processor, "get_pipeline_tracer", lambda: tracer)
    webhook = AsyncMock()
    monkeypatch.setattr(run_processor, "_trigger_webhook_safely", webhook)
    monkeypatch.setattr(run_processor, "get_settings", lambda: SimpleNamespace(ocr_engine="router_ai"))
    monkeypatch.setattr(run_processor, "mlflow_run", lambda *args: nullcontext())
    for name in ["mlflow_set_tag","mlflow_log_param","mlflow_log_metric","mlflow_log_text"]:
        monkeypatch.setattr(run_processor, name, MagicMock())
    ocr = (MagicMock(wraps=run_processor.ocr_service.extract_text_at_ingest) if from_text else
           MagicMock(side_effect=AssertionError("Separate OCR must never run")))
    monkeypatch.setattr(run_processor.ocr_service, "extract_text_at_ingest", ocr)
    lookup = MagicMock(return_value="")
    monkeypatch.setattr(vision, "search_postal_index_by_address", lookup)
    profile = router.load_profile(profile_id)
    client, respond = transport
    model_text = "" if response_kind == "empty" else "ТЕСТОВ 03 06 001234"
    expected_text = source_text if from_text else model_text
    respond("broken JSON" if response_kind == "invalid" else answer(profile, raw_text=model_text))
    if response_kind == "filled":
        values = passport_values()
        values["registration_address"] = "Тестовая область, г. Тестовый, ул. Синтетическая, д. 17А"
        respond({"raw_text": model_text, **{k: values[k] for k in profile["fields"] if k != "post_index"}})
    typed_null = response_kind == "success" or from_text
    required = {key for key, spec in profile["fields"].items() if spec["required"]}
    if typed_null:
        first_reply = client.post.return_value
        respond({**dict.fromkeys(required), "raw_text": model_text})
        client.post.side_effect = [first_reply, client.post.return_value]
    if response_kind == "http_error":
        respond({}, status=503)
    if response_kind == "render_error":
        monkeypatch.setattr(vision, "_document_images", MagicMock(side_effect=Image.DecompressionBombError("Oversized passport image")))
    if response_kind == "render_error":
        error_type = Image.DecompressionBombError
        with pytest.raises(error_type) as caught:
            await run_processor._process_pipeline_run_impl("run")
        ocr.assert_not_called()
        assert client.post.await_count == 0
        webhook.assert_awaited_once()
        assert webhook.await_args.args[1]["status"] == "failed"
        with get_session() as session:
            run = session.get(models.PipelineRun, "run")
            assert run.status == "failed"
            assert run.last_error == f"{error_type.__name__}: {caught.value}"
            assert session.scalar(select(models.StructuredVersion)) is None
        engine.dispose()
        return
    await run_processor._process_pipeline_run_impl("run")
    if response_kind == "filled":
        webhook.assert_awaited_once()
        payload = webhook.await_args.args[1]
        assert payload["status"] == "done"
        with get_session() as session:
            score = session.scalar(select(models.QualityScore))
            assert score.semantic_score == pytest.approx(4 / 5)
            assert score.overall_score == pytest.approx(0.8)
        assert payload["human_review_required"] is False
        engine.dispose()
        return
    if from_text:
        ocr.assert_called_once()
        for call in client.post.await_args_list:
            parts = call.kwargs["json"]["messages"][0]["content"]
            assert all(part["type"] == "text" for part in parts)
            assert source_text in parts[-1]["text"]
    else:
        ocr.assert_not_called()
    assert client.post.await_count == 2
    assert all("max_tokens" not in c.kwargs["json"] for c in client.post.await_args_list)
    if typed_null:
        assert presence_yes.call_count == len(required)
        assert client.post.await_args.kwargs["json"]["model"] == profile["models"]["llm_extraction"]["model"]
    else:
        presence_yes.assert_not_called()
        assert client.post.await_args.kwargs["json"]["model"] == "deepseek/deepseek-v4.1-flash-1214"
    if response_kind in {"invalid", "http_error"}:
        expected_text = ""
    lookup.assert_not_called()
    webhook.assert_awaited_once()
    if typed_null:
        assert webhook.await_args.args[1]["human_review_reason"] == "jev_field_requires_review"
    else:
        assert "deepseek/" in webhook.await_args.args[1]["human_review_reason"]
    assert webhook.await_args.args[1]["raw_text"] == expected_text
    assert webhook.await_args.args[1]["status"] == "done"
    assert webhook.await_args.args[1]["validation_status"] == "errors"
    assert webhook.await_args.args[1]["human_review_required"] is True
    assert "_raw_text" not in webhook.await_args.args[1]["fields"]
    with get_session() as session:
        run = session.get(models.PipelineRun, "run")
        assert run.status == "done"
        assert run.profile_id == profile_id
        stored = session.scalar(select(models.TextVersion).where(models.TextVersion.pipeline_run_id == "run"))
        assert stored.text == expected_text
        fields = session.scalar(select(models.StructuredVersion)).data
        assert "_raw_text" not in fields
        first = next(iter(profile["fields"]))
        assert fields[first]["source"] == "passport_vision"
        assert fields[first]["reasoning"] == webhook.await_args.args[1]["fields"][first]["reasoning"]
        if typed_null:
            assert all(fields[key]["empty_field_retries"] == 1 for key in required)
            assert all(fields[key]["presence_check"]["status"] == "present" for key in required)
        else:
            assert set(fields) == {first, "processing_started_at"}
        if from_text:
            assert "изображения" not in fields[first]["reasoning"]
        quality = session.scalar(select(models.QualityScore))
        assert quality.technical_score == (0.8 if expected_text else 0.2)
    engine.dispose()


@pytest.mark.asyncio
async def test_other_profiles_still_use_text_extraction(monkeypatch):
    from ocr_platform.services import extraction_agent
    old_agent = AsyncMock(return_value={"result": {"value": "ok"}})
    monkeypatch.setattr(extraction_agent, "run_agent_extraction", old_agent)
    profile = {"profile_id": "court_decision_ru", "fields": {"result": {}}}
    result = await document_intel_service.simple_extract_fields("original text", profile,
        "court_decision_ru", "run", "doc")
    assert result["result"]["value"] == "ok"
    old_agent.assert_awaited_once()
    assert old_agent.await_args.args[0] == "original text"


@pytest.mark.asyncio
@pytest.mark.parametrize("profile_id", ["passport_main", "passport_registration"])
@pytest.mark.parametrize("mode", ["repair", "backup"])
async def test_passport_recovers_fields_without_changing_source(picture, transport, profile_id, mode):
    profile = router.load_profile(profile_id)
    client, respond = transport
    values = passport_values()
    good = json.dumps(answer(profile, **{k: values[k] for k in profile["fields"]}))
    if mode == "backup":
        respond("broken")
        first = client.post.return_value
        respond(good)
        client.post.side_effect = [first, client.post.return_value]
    else:
        respond(good[:-1] + ",}")
    fields = await vision.extract_passport_fields(str(picture), profile)
    payloads = [call.kwargs["json"] for call in client.post.await_args_list]
    assert [r["model"] for r in payloads] == [profile["models"]["llm_extraction"]["model"]] + (
        ["deepseek/deepseek-v4.1-flash-1214"] if mode == "backup" else [])
    assert payloads[0]["messages"] == payloads[-1]["messages"]
    if profile_id == "passport_main":
        assert fields["passport_number"]["value"] == "001234"
    else:
        assert fields["post_index"]["value"] == "123456"


@pytest.mark.asyncio
async def test_passport_rejects_nul_before_retaining_text(picture, transport):
    profile = router.load_profile("passport_main")
    client, respond = transport
    bad = answer(profile, raw_text="private\x00test")
    respond("\x60\x60\x60json\n" + json.dumps(bad)[:-1] + ",}\n\x60\x60\x60")
    fields = await vision.extract_passport_fields(str(picture), profile)
    assert client.post.await_count == 2
    assert "private" not in repr(fields) and "\x00" not in str(fields.get("_raw_text", ""))
    reason = fields[next(iter(profile["fields"]))]["llm_failure"]
    assert "deepseek/deepseek-v4.1-flash-1214" in reason and "недопустимое число или символ" in reason


@pytest.mark.parametrize("empty", [False, True])
def test_router_ocr_request_limits_and_fallback(picture, monkeypatch, empty):
    from ocr_platform.services import ocr_service

    calls = []
    text = "sample" * 10000

    def respond(self, request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "" if empty else text},
                                                     "finish_reason": "stop", "index": 0}]})

    monkeypatch.setenv("OCR_ROUTER_AI_BASE_URL", "https://router.invalid/v1")
    monkeypatch.setenv("OCR_ROUTER_AI_API_KEY", "synthetic")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    local = MagicMock(return_value="local")
    monkeypatch.setattr(ocr_service, "run_ocr", local)
    result = ocr_service.run_ocr_with_engine(str(picture), "image", {"provider": "router_ai", "model": "test"})
    assert result == (("local", "ocr") if empty else (text, "router_ai"))
    assert local.call_count == int(empty)
    assert len(calls) == 1 and calls[0]["messages"][0]["content"][0]["type"] == "image_url"
    assert {"max_tokens", "max_completion_tokens"}.isdisjoint(calls[0])


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 403])
async def test_passport_filter_error_never_resends_image(picture, transport, status):
    profile = router.load_profile("passport_main")
    client, _ = transport
    client.post.return_value = httpx.Response(
        status, request=httpx.Request("POST", "https://router.invalid"),
        json={"error": {"code": "content_filter", "message": "private"}},
    )
    fields = await vision.extract_passport_fields(str(picture), profile)
    assert client.post.await_count == 1
    reason = fields[next(iter(profile["fields"]))]["llm_failure"]
    assert "отказ" in reason and "private" not in reason and "deepseek/" not in reason


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 403])
@pytest.mark.parametrize("profile_id", ["passport_main", "passport_registration"])
async def test_mixed_error_with_refusal(picture, transport, status, profile_id):
    profile = router.load_profile(profile_id)
    client, _ = transport
    client.post.return_value = httpx.Response(
        status, request=httpx.Request("POST", "https://router.invalid"),
        json={"error": {"code": 403}, "choices": [
            {"finish_reason": "content_filter", "message": {"refusal": "private"}},
        ]},
    )
    fields = await vision.extract_passport_fields(str(picture), profile)
    assert client.post.await_count == 1
    reason = fields[next(iter(profile["fields"]))]["llm_failure"]
    assert "отказ" in reason and "private" not in reason and "deepseek/" not in reason


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["code", "type", "choice"])
async def test_passport_refusal_before_choices(picture, transport, kind):
    profile = router.load_profile("passport_main")
    client, _ = transport
    body = {"code": {"code": "content_filter"}, "type": {"type": "refusal", "choices": []},
            "choice": {"choices": [None, {"message": {"refusal": "private"}}]}}[kind]
    client.post.return_value = httpx.Response(200, request=httpx.Request("POST", "https://router.invalid"), json=body)
    fields = await vision.extract_passport_fields(str(picture), profile)
    assert client.post.await_count == 1
    reason = fields[next(iter(profile["fields"]))]["llm_failure"]
    assert "отказ" in reason and "private" not in reason and "deepseek/" not in reason


@pytest.mark.asyncio
async def test_presence_refusal_blocks_sibling_retry(picture, transport, monkeypatch):
    from ocr_platform.services import field_review

    profile = router.load_profile("passport_main")
    client, respond = transport
    values = {name: passport_values()[name] for name in profile["fields"]}
    values.update(birth_place=None, issued_by=None)
    respond(answer(profile, **values))
    calls = []

    def assess(**request):
        key, = request["decisions_questions"]
        calls.append(key)
        if key == "issued_by":
            request["failure_details"]["code"] = "provider_refusal"
            return None
        return SimpleNamespace(parsed={"answers": {key: {"type": "noul", "noul": .95}}})

    monkeypatch.setattr(field_review, "request_presence", assess)
    result = await document_intel_service.simple_extract_fields(
        "", profile, "passport_main", "run", "doc", str(picture), content_type="image",
    )
    assert sorted(calls) == ["birth_place", "issued_by", "issued_by"]
    assert client.post.await_count == 1
    for name in ("birth_place", "issued_by"):
        assert result[name]["value"] is None and result[name]["validation_issue"]
        assert not result[name].get("empty_field_retries")


@pytest.mark.asyncio
async def test_context_refusal_stops_retry(picture, transport, monkeypatch, presence_yes):
    from ocr_platform.services import field_review

    profile = router.load_profile("passport_main")
    client, respond = transport
    values = {name: passport_values()[name] for name in profile["fields"]}
    values.update(birth_place=None, passport_series="123")
    respond(answer(profile, **values))

    def refuse(**request):
        assert list(request["decisions_questions"]) == ["passport_series"]
        request["failure_details"]["code"] = "provider_refusal"

    monkeypatch.setattr(field_review, "request_decision", refuse)
    result = await document_intel_service.simple_extract_fields(
        "", profile, "passport_main", "run", "doc", str(picture), content_type="image",
    )
    presence_yes.assert_called_once()
    assert client.post.await_count == 1
    assert result["passport_series"]["value"] == "123"
    assert result["birth_place"]["validation_issue"]
    assert result["birth_place"]["presence_check"]["status"] == "blocked"
    assert not result["birth_place"].get("empty_field_retries")
