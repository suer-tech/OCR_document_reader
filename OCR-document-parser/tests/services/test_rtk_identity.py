from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from ocr_platform.orchestration.router import load_profile
from ocr_platform.services import extraction_agent as agent
from ocr_platform.services import ocr_service
from ocr_platform.services import rtk_identity
from ocr_platform.services.validation_service import profile_field_issues, review_requirement
from ocr_platform.storage import models, repository

PERSON = "Примерова Инна Петровна"
OTHER = "Другая Инна Петровна"
IND = "500100732259"
ORG = "7707083893"
BANK = "ПАО «Тестбанк»"
REG = "1234567890123"


def bank_row(ogrn=REG):
    return {"value": BANK, "data": {"type": "LEGAL", "branch_type": "MAIN", "inn": ORG, "ogrn": ogrn}}


def response(name, inn):
    return SimpleNamespace(data=SimpleNamespace(
        creditor_header=name, creditor_header_confidence=0.82, creditor_header_reasoning="шапка",
        creditor_inn=inn, creditor_inn_confidence=0.95, creditor_inn_reasoning="кандидат",
        commitments_count=1, amounts=[500], claims_amount_confidence=0.91, claims_amount_reasoning="сумма",
        grounds="кредитный договор", grounds_confidence=0.9, grounds_reasoning="договор",
        has_text_distortions=False,
    ))


@pytest.fixture
def offline(monkeypatch):
    from ocr_platform.services import ambiguity_jev
    monkeypatch.setattr(ambiguity_jev, "call_llm_json_with_fallback", lambda **kwargs: None)

    def forbidden(*args, **kwargs):
        pytest.fail("Запрещён неконтролируемый поиск через инструменты модели")

    for name in ("_search_by_inn", "search_creditor_inn"):
        monkeypatch.setattr(agent, name, forbidden)
    for service in (agent.agent_creditor, agent.agent_creditor_inn, agent.company_name_extraction_agent):
        monkeypatch.setattr(service, "run", forbidden)
    monkeypatch.setattr(rtk_identity, "dadata_party_suggestions", MagicMock(return_value=[]))
    run = AsyncMock()
    for service in (agent.agent_rtk_combined, agent.agent_rtk_tax_combined):
        monkeypatch.setattr(service, "run", run)
    return run


async def extract(run, name, inn, body):
    profile = load_profile("rtk")
    run.return_value = response(name, inn)
    # Match the amount returned by response() so these cases isolate the identity decision.
    text = body + "\nДело № А01-123/2026\nПРОШУ включить долг 500 руб."
    return await agent.run_agent_extraction(text, profile["fields"], "rtk", profile)


@pytest.mark.asyncio
async def test_person_name_never_authorizes_inn(offline):
    fields = await extract(offline, PERSON, IND, f"Заявитель (кредитор): {PERSON}\nДолжник: {OTHER}, ИНН {IND}")
    assert fields["creditor"]["value"] == PERSON
    assert fields["creditor"]["confidence"] == 0.82
    assert fields["creditor_inn"]["value"] is None
    assert fields["creditor_inn"]["validation_issue"]
    assert fields["claims_amount"]["value"] == "500.00"
    assert fields["grounds"]["value"] == "кредитный договор"
    assert offline.await_count == 1


def test_corrupt_layer_reaches_ocr(tmp_path, monkeypatch):
    path = tmp_path / "scan.pdf"
    path.touch()
    for reader in ("extract_text_from_pdf", "extract_text_with_pymupdf"):
        monkeypatch.setattr(ocr_service, reader, lambda *_: "Pna3MaH CBeTnaHa 123 " * 80)
    ocr = MagicMock(return_value=(PERSON, "ocr"))
    monkeypatch.setattr(ocr_service, "run_ocr_with_engine", ocr)
    result = ocr_service.extract_text_at_ingest(str(path), "pdf", ocr_config=load_profile("rtk")["models"]["ocr"])
    assert result[:2] == (PERSON, True)
    assert result[-1] == "ocr"
    ocr.assert_called_once()


def person(name=PERSON, inn=IND):
    return {"value": "ИП " + name, "data": {"type": "INDIVIDUAL", "inn": inn, "ogrn": "123456789012345"}}


@pytest.mark.asyncio
@pytest.mark.parametrize("found", [PERSON, OTHER], ids=["namesake", "different"])
async def test_lookup_candidate_needs_review(offline, found):
    lookup = rtk_identity.dadata_party_suggestions
    lookup.return_value = [person(found)]
    fields = await extract(offline, PERSON, None, f"Заявитель: {PERSON}")
    assert [c.args[0] for c in lookup.call_args_list] == [PERSON, IND]
    assert [c.kwargs["by_inn"] for c in lookup.call_args_list] == [False, True]
    assert fields["creditor"]["value"] == PERSON
    value = fields["creditor_inn"]
    assert (value["value"], value["confidence"], value["source"]) == (IND, 0.2, "rtk_unverified")
    assert review_requirement(1.0, profile_field_issues(fields, "rtk")) == (True, "rtk_identity_requires_review")


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["ИНН " + IND, "ОГРНИП 123456789012345"], ids=["printed", "registration"])
async def test_independent_requisite(offline, label):
    lookup = rtk_identity.dadata_party_suggestions
    lookup.return_value = [person()]
    fields = await extract(offline, "ИП " + PERSON, IND, f"Кредитор: ИП {PERSON} ({label})")
    assert fields["creditor_inn"]["value"] == IND
    assert fields["creditor_inn"]["source"] == "rtk_registry_verified"
    assert lookup.call_args.kwargs["by_inn"]
    assert review_requirement(1.0, profile_field_issues(fields, "rtk")) == (False, None)


@pytest.mark.asyncio
async def test_ambiguous_namesake(offline):
    rtk_identity.dadata_party_suggestions.return_value = [person(), person(inn="123456789012")]
    fields = await extract(offline, PERSON, IND, f"Кредитор: {PERSON}")
    assert fields["creditor_inn"]["value"] is None
    assert fields["creditor_inn"]["validation_issue"]


@pytest.mark.asyncio
async def test_unrelated_person_is_not_used(offline):
    fields = await extract(offline, OTHER, IND, f"Кредитор: {PERSON}\nДолжник: {OTHER} ИНН {IND}")
    assert fields["creditor"]["value"] is None
    assert fields["creditor_inn"]["value"] is None
    rtk_identity.dadata_party_suggestions.assert_not_called()


@pytest.mark.asyncio
async def test_tax_lookup(offline):
    tax = "Межрайонная инспекция Федеральной налоговой службы № 9 по Тестовой области"
    lookup = rtk_identity.dadata_party_suggestions
    lookup.return_value = [{"value": tax, "data": {"inn": ORG, "type": "LEGAL", "branch_type": "MAIN"}}]
    fields = await extract(offline, tax, ORG, f"Кредитор: {tax} ИНН {ORG}")
    assert fields["creditor"]["value"] == tax
    assert fields["creditor_inn"]["source"] == "rtk_registry_verified"
    lookup.assert_called_once_with(ORG, by_inn=True)


def test_native_fallback_and_valid_text(tmp_path, monkeypatch):
    path = tmp_path / "source.pdf"
    path.touch()
    monkeypatch.setattr(ocr_service, "extract_text_from_pdf", lambda *_: "(cid:1)" * 80)
    monkeypatch.setattr(ocr_service, "extract_text_with_pymupdf", lambda *_: PERSON)
    assert ocr_service.extract_text_at_ingest(str(path), "pdf") == (PERSON, False, None, "pymupdf")
    assert not ocr_service.damaged_pdf_layer("Заявление в суд " * 80)
    assert not ocr_service.damaged_pdf_layer("This is an agreement with the company. " * 20)


@pytest.mark.asyncio
@pytest.mark.parametrize("cache", ["broken", "digits", "mixed", "missing", "bank", "branch", "short", "no_case"])
@pytest.mark.usefixtures("presence_yes")
async def test_rtk_worker_get_and_webhook(offline, monkeypatch, tmp_path, cache):
    from ocr_platform.api.main import app
    from ocr_platform.orchestration import run_processor as worker

    path = tmp_path / "request.pdf"
    path.touch()
    broken = "Pna3MaH CBeTnaHa 123 " * 80
    cached = {"mixed": "Заявление " * 60 + broken, "digits": "12345"}.get(cache, broken)
    for reader in ("extract_text_from_pdf", "extract_text_with_pymupdf"):
        monkeypatch.setattr(ocr_service, reader, lambda *_: broken)
    corrected = f"Кредитор: {PERSON}\nДолжник: {OTHER}\nДело № А01-123/2026"
    heading = BANK
    if cache in {"bank", "short"}:
        corrected = (f"Кредитор: ПАО «Тест\nбанк»\nпроспект Примерный, д. 20\n"
                     f"ОГРН {REG} БИК 123456789 ИНН {ORG}\nДолжник: {OTHER} ИНН {IND}\n"
                     f"Заявление\n{BANK} просит включить долг.\nДело № А01-123/2026")
        if cache == "short":
            corrected = corrected.replace(f"ИНН {ORG}", "ИНН 123456789") + f"\nРеквизиты для оплаты ИНН {ORG}"
    elif cache == "branch":
        heading = BANK + " в лице регионального банка ПАО «Агент»"
        corrected = f"Кредитор: {heading} ИНН 1234567890\nДолжник: {OTHER}\nДело № А01-123/2026"
    if cache == "no_case":
        from ocr_platform.services import case_lookup

        corrected = corrected.split("Дело")[0]
        lookup = MagicMock(return_value=None)
        monkeypatch.setattr(case_lookup, "call_llm_json_with_fallback", lookup)
    corrected += "\nПРОШУ включить долг 500 руб."
    ocr = MagicMock(return_value=(corrected, "ocr"))
    monkeypatch.setattr(ocr_service, "run_ocr_with_engine", ocr)
    missing = cache == "missing"
    offline.return_value = response(None if missing else PERSON, None)
    recover = AsyncMock(return_value=SimpleNamespace(data=SimpleNamespace(
        creditor_header=None, confidence=0.0, reasoning="нет имени")))
    monkeypatch.setattr(agent.agent_rtk_header, "run", recover)
    rtk_identity.dadata_party_suggestions.return_value = [person(OTHER)]
    if cache in {"bank", "branch", "short"}:
        offline.return_value = response(heading, None)
        rtk_identity.dadata_party_suggestions.return_value = [bank_row()]
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    models.Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(repository, "get_session", sessions)
    monkeypatch.setattr(repository, "init_db", lambda: None)
    monkeypatch.setattr(worker, "get_pipeline_tracer", MagicMock())
    monkeypatch.setattr(worker, "mlflow_run", lambda *a, **kw: nullcontext())
    for name in ["mlflow_set_tag", "mlflow_log_metric", "mlflow_log_param", "mlflow_log_text"]:
        monkeypatch.setattr(worker, name, MagicMock())
    webhook = AsyncMock()
    monkeypatch.setattr(worker, "_trigger_webhook_safely", webhook)
    try:
        with sessions() as session:
            session.add(models.Document(id="doc", source_type="external", document_type="rtk"))
            session.add(models.DocumentFile(document_id="doc", storage_path=str(path), file_type="pdf"))
            session.add(models.PipelineRun(id="run", document_id="doc", profile_id="rtk",
                                           status="queued", webhook_url="https://callback.invalid"))
            session.add(models.TextVersion(document_id="doc", pipeline_run_id="run", text=cached))
            session.commit()
        await worker._process_pipeline_run_impl("run")
        with TestClient(app) as client:
            response_data = client.get("/documents/doc/result")
        assert response_data.status_code == 200
        assert offline.await_args.kwargs["deps"] == corrected
        ocr.assert_called_once()
        api_result = response_data.json()
        sent = webhook.await_args.args[1]
        assert api_result["raw_text"] == sent["raw_text"] == corrected
        assert api_result["validation_issues"] == sent["validation_issues"]
        if cache == "no_case":
            lookup.assert_called_once()
            assert lookup.call_args.kwargs["models"] == ["deepseek/deepseek-v4.1-flash-1214"]
            for payload in (api_result, sent):
                assert payload["validation_status"] == "errors" and payload["human_review_required"]
                assert sum(i["field_name"] == "case_number" for i in payload["validation_issues"]) == 1
            return
        if cache in {"bank", "branch", "short"}:
            for result in (api_result, sent):
                assert result["fields"]["creditor"]["value"] == BANK
                assert result["fields"]["creditor_inn"]["value"] == ORG
                assert result["fields"]["creditor_inn"]["confidence"] == (0.2 if cache == "branch" else 0.95)
                assert result["human_review_required"] is (cache == "branch")
                if cache == "branch":
                    assert result["human_review_reason"] == "rtk_identity_requires_review"
                else:
                    assert not result["validation_issues"]
            assert offline.await_count == 1
            return
        if missing:
            assert recover.await_count == 1
            assert api_result["fields"]["creditor"]["value"] is None
            assert api_result["human_review_required"] and sent["human_review_required"]
            rtk_identity.dadata_party_suggestions.assert_not_called()
            return
        for result in (api_result, sent):
            assert result["fields"]["creditor"]["value"] == PERSON
            assert result["fields"]["creditor_inn"]["value"] == IND
            assert result["fields"]["creditor_inn"]["confidence"] == 0.2
            assert result["human_review_required"] is True
            assert result["human_review_reason"] == "rtk_identity_requires_review"
            assert result["validation_status"] == "errors"
            assert any(issue["code"] == "rtk_identity_requires_review" for issue in result["validation_issues"])
    finally:
        engine.dispose()


@pytest.mark.parametrize("route", ["normal", "direct", "report"])
def test_damage_on_one_page(tmp_path, monkeypatch, route):
    import pymupdf
    from ocr_platform.services.financial_manager_report import read_pdf

    path = tmp_path / "source.pdf"
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "This is a readable document.")
        pdf.new_page().insert_textbox((72, 72, 500, 700), "MocKBa CBeTnaHa Pna3MaH " * 35)
        pdf.save(path)
    if route == "report":
        pages = read_pdf(str(path))
        assert pages[0].native_text and not pages[1].native_text and pages[1].image
        return
    ocr = MagicMock(return_value=(PERSON, "ocr"))
    monkeypatch.setattr(ocr_service, "run_ocr_with_engine", ocr)
    result = ocr_service.extract_text_at_ingest(str(path), "pdf", ocr_config={"direct_vision_fallback": route == "direct"})
    if route == "direct":
        assert result[-1] == "direct_vision"
        ocr.assert_not_called()
    else:
        ocr.assert_called_once()
        assert result[:2] == (PERSON, True)


@pytest.mark.asyncio
async def test_registry_unavailable_preserves_printed_candidate(offline):
    from requests.exceptions import Timeout
    rtk_identity.dadata_party_suggestions.side_effect = Timeout()
    result = await extract(offline, PERSON, IND, f"Кредитор: {PERSON} ИНН {IND}")
    field = result["creditor_inn"]
    assert field["value"] == IND and field["confidence"] == 0.2
    assert field["validation_issue"]


@pytest.mark.asyncio
async def test_debtor_number_rejected_even_if_found_in_search(offline):
    rtk_identity.dadata_party_suggestions.return_value = [person()]
    fields = await extract(offline, PERSON, IND, f"Кредитор: {PERSON}\nДолжник: {OTHER}, ИНН {IND}")
    assert fields["creditor_inn"]["value"] is None
    assert fields["creditor_inn"]["validation_issue"]


@pytest.mark.asyncio
async def test_two_printed_numbers(offline):
    fields = await extract(offline, PERSON, IND, f"Кредитор: {PERSON} ИНН {IND}, ИНН 123456789012")
    assert fields["creditor_inn"]["value"] is None
    assert fields["creditor_inn"]["validation_issue"]
    rtk_identity.dadata_party_suggestions.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("body,accepted", [
    ("ООО Пример ИНН 7707083893", True),
    ("Должник ООО Пример", False),
    ("Кредитор: ООО Пример Банк", False),
    ("Кредитор: ООО «Пример 2»", False),
    ("Кредитор: ООО «Пример.РФ»", False),
    ("Кредитор: ООО «Пример.РФ», ИНН 7707083893", False),
    ("Кредитор: ООО «Пример», РФ, г. Тест, ИНН 7707083893", True),
    ("ООО Пример, ИНН 7707083893 " + "сведения " * 25 + "кредитор", True),
    ("ООО Пример, ИНН 7707083893. Кредитор: ООО Другой", False),
])
async def test_company_boundary(offline, body, accepted):
    fields = await extract(offline, "ООО Пример", ORG, body)
    assert bool(fields["creditor"]["value"]) == accepted
    assert rtk_identity.dadata_party_suggestions.called == accepted
    if not accepted:
        assert fields["creditor_inn"]["value"] is None
        assert review_requirement(1.0, profile_field_issues(fields, "rtk")) == (True, "rtk_identity_requires_review")


@pytest.mark.asyncio
async def test_malformed_registry_and_contradictory_registration(offline):
    lookup = rtk_identity.dadata_party_suggestions
    other = person()
    other["data"]["type"] = "LEGAL"
    lookup.return_value = [{"data": "bad"}, person(inn="short"), other, person()]
    result = await extract(offline, PERSON, None, f"Кредитор: {PERSON} ОГРНИП 123456789012346")
    assert result["creditor_inn"]["confidence"] == 0.2
    assert result["creditor_inn"]["validation_issue"]
    lookup.return_value = [{"value": "ООО Пример", "data": {"type": "LEGAL", "inn": ORG, "branch_type": "BRANCH"}}]
    result = await extract(offline, "ООО Пример", ORG, "Кредитор: ООО Пример ИНН " + ORG)
    assert result["creditor_inn"]["source"] == "rtk_unverified"


def test_directory_methods(monkeypatch):
    from ocr_platform.config import settings
    from ocr_platform.services import agent_tools

    monkeypatch.setattr(settings, "get_settings", lambda: SimpleNamespace(dadata_api_key="synthetic"))
    http = MagicMock(return_value=SimpleNamespace(status_code=200, json=lambda: {"suggestions": [person()]}))
    monkeypatch.setattr(agent_tools.trace_http, "lookup", http)
    for value, by_inn, method in ((PERSON, False, "suggest"), (IND, True, "findById")):
        assert agent_tools.dadata_party_suggestions(value, by_inn=by_inn) == [person()]
        assert http.call_args.args[1].endswith(f"/{method}/party")
        assert http.call_args.kwargs["json"] == {"query": value}


@pytest.mark.asyncio
async def test_unconfirmed_legal_lookup_never_changes_creditor(offline):
    name = "ООО Пример"
    lookup = rtk_identity.dadata_party_suggestions
    data = {"type": "LEGAL", "branch_type": "MAIN", "inn": ORG}
    lookup.side_effect = [[{"value": name, "data": data}], [{"value": "ООО Другое", "data": data}]]
    fields = await extract(offline, name, None, f"Кредитор: {name}")
    assert fields["creditor"]["value"] == name
    assert fields["creditor_inn"]["value"] == ORG
    assert fields["creditor_inn"]["source"] == "rtk_unverified"
    assert fields["creditor_inn"]["confidence"] == 0.2


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [
    "ООО Пример\nПредставитель: Тестов Тест Тестович, паспорт 00 00 000000",
    "ООО Пример паспорт 00 00 000000",
    "ООО «Пример» связной Петров Иван",
    "ООО Пример связной Петров Иван",
    "ООО Пример г. Тест переулок Лесной 15",
    "ООО Пример куратор Петров Иван",
    "ООО Пример юрист Иванов",
    "ИФНС №1 по г. Тест куратор Петров Иван",
    "ООО «Пример» контакт Петров Иван",
    "ООО Пример г. Город проспект Мира 15",
    "ООО Пример адрес г. Город, ул. Сосновая 15",
    "ООО Пример ИНН 7707 083893", "ООО Пример тел. +7 (000) 000-00-00",
    "ООО Пример в лице Петрова Петра Петровича",
])
async def test_no_extra_details_sent(offline, name):
    fields = await extract(offline, name, None, f"Заявитель: {name}")
    rtk_identity.dadata_party_suggestions.assert_not_called()
    assert fields["creditor_inn"]["value"] is None
    assert fields["creditor_inn"]["validation_issue"]


@pytest.mark.asyncio
@pytest.mark.parametrize("other", ["Первоначальный кредитор", "Представитель (кредитор)", "Бывший кредитор",
                                    "Кредитор", "Прежний кредитор"])
async def test_wrong_role(offline, other):
    body = f"Заявитель: ООО Новый ИНН 7730233723\n{other}: ООО Пример ИНН {ORG}"
    result = await extract(offline, "ООО Пример", ORG, body)
    assert result["creditor"]["value"] is None
    assert result["creditor_inn"]["value"] is None
    assert result["creditor"]["validation_issue"]
    rtk_identity.dadata_party_suggestions.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("available", [True, False])
async def test_address_between_name_and_inn(offline, available):
    lookup = rtk_identity.dadata_party_suggestions
    if available:
        lookup.return_value = [{"value": "ООО Пример", "data": {"type": "LEGAL", "branch_type": "MAIN", "inn": ORG}}]
    body = f"Кредитор: ООО Пример, адрес: г. Тест, ИНН {ORG}\nПредставитель: {OTHER}"
    result = await extract(offline, "ООО Пример", ORG, body)
    lookup.assert_called_once_with(ORG, by_inn=True)
    assert result["creditor_inn"]["value"] == ORG
    assert result["creditor_inn"]["confidence"] == (0.95 if available else 0.2)


@pytest.mark.asyncio
async def test_representative_cannot_replace_applicant(offline):
    body = f"Кредитор: ООО Пример\nПредставитель: {OTHER} ИНН {IND}"
    result = await extract(offline, "ООО Пример", None, body)
    assert result["creditor"]["value"] == "ООО Пример"
    assert rtk_identity.dadata_party_suggestions.call_args_list == [
        call("ООО Пример", by_inn=False), call("Пример", by_inn=False),
    ]


@pytest.mark.asyncio
async def test_bad_ogrn_type(offline):
    row = person()
    row["data"]["ogrn"] = []
    rtk_identity.dadata_party_suggestions.return_value = [row]
    body = f"Заявитель: {PERSON} ОГРНИП 123456789012345 ИНН {IND}"
    result = await extract(offline, PERSON, IND, body)
    assert result["creditor_inn"]["value"] == IND
    assert result["creditor_inn"]["confidence"] == 0.2
    assert result["creditor_inn"]["validation_issue"]


@pytest.mark.asyncio
@pytest.mark.parametrize("recover", [True, False])
async def test_header_recovery(offline, monkeypatch, recover):
    reply = SimpleNamespace(creditor_header=PERSON if recover else None, confidence=0.9, reasoning="в шапке")
    header = AsyncMock(return_value=SimpleNamespace(data=reply))
    monkeypatch.setattr(agent.agent_rtk_header, "run", header)
    result = await extract(offline, None, None, f"Заявитель: {PERSON}")
    assert offline.await_count == 1
    assert header.await_count == (1 if recover else 3)
    assert result["creditor"]["empty_field_retries"] == header.await_count
    assert result["creditor"]["value"] == reply.creditor_header
    assert result["claims_amount"]["value"] == "500.00"
    assert result["grounds"]["value"] == "кредитный договор"
    assert result["case_number"]["value"] == "А01-123/2026"
    assert rtk_identity.dadata_party_suggestions.call_count == int(recover)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["ООО Пример", "Межрайонная инспекция Федеральной налоговой службы № 9"])
async def test_combined_timeout(offline, monkeypatch, name):
    offline.side_effect = TimeoutError()
    monkeypatch.setattr(agent.asyncio, "sleep", AsyncMock())
    for service, value in [(agent.agent_rtk_header, {"creditor_header": name}),
                           (agent.agent_claims_amount, {"commitments_count": 1, "amounts": [500]}),
                           (agent.agent_grounds, {"grounds": "кредитный договор"})]:
        data = SimpleNamespace(**value, confidence=0.9, reasoning="в документе")
        monkeypatch.setattr(service, "run", AsyncMock(return_value=SimpleNamespace(data=data)))
    result = await extract(offline, name, None, f"Заявитель: {name}, ИНН {ORG}")
    assert offline.await_count == 3
    assert result["creditor"]["value"] == name
    assert result["claims_amount"]["value"] == "500.00"
    assert result["grounds"]["value"] == "кредитный договор"
    rtk_identity.dadata_party_suggestions.assert_called_once_with(ORG, by_inn=True)
    assert result["creditor_inn"]["confidence"] == 0.2


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["ООО Пример", "Межрайонная инспекция Федеральной налоговой службы № 9"])
async def test_vision_corrected_lookup(offline, monkeypatch, name):
    damaged = response("ООО Другое", None)
    damaged.data.has_text_distortions = True
    offline.side_effect = [damaged, response(name, ORG)]
    corrected = f"Заявитель: {name}, ИНН {ORG}\nДело № А01-123/2026"
    monkeypatch.setattr(agent, "_correct_text_via_vision", AsyncMock(return_value=corrected))
    profile = load_profile("rtk")
    fields = await agent.run_agent_extraction(corrected.replace(name, "ООО Другое"),
                                              profile["fields"], "rtk", profile, storage_path="fake.pdf")
    assert fields["creditor"]["value"] == name
    assert fields["_raw_text"] == corrected
    assert offline.await_count == 2
    rtk_identity.dadata_party_suggestions.assert_called_once_with(ORG, by_inn=True)

@pytest.mark.asyncio
async def test_conflicting_inn_after_kpp(offline):
    name = "ООО Пример"
    rtk_identity.dadata_party_suggestions.return_value = [
        {"value": name, "data": {"type": "LEGAL", "branch_type": "MAIN", "inn": ORG}}
    ]
    text = f"Кредитор: {name} ИНН {ORG} КПП 123456789, ИНН 1234567890"
    fields = await extract(offline, name, ORG, text)
    assert fields["creditor_inn"]["value"] is None
    assert review_requirement(1.0, profile_field_issues(fields, "rtk")) == (True, "rtk_identity_requires_review")
    rtk_identity.dadata_party_suggestions.assert_not_called()


@pytest.mark.asyncio
async def test_two_applicants(offline):
    result = await extract(offline, PERSON, IND, f"Заявитель: {PERSON} ИНН {IND} Заявитель: {OTHER}")
    assert result["creditor"]["value"] is None
    assert result["creditor_inn"]["value"] is None
    rtk_identity.dadata_party_suggestions.assert_not_called()


@pytest.mark.parametrize("reply", ["", TimeoutError()], ids=["empty", "timeout"])
def test_corrupt_layer_ocr_fallback(tmp_path, monkeypatch, reply):
    from ocr_platform.services import router_ai_ocr_service

    path = tmp_path / "source.pdf"
    path.touch()
    for reader in ("extract_text_from_pdf", "extract_text_with_pymupdf"):
        monkeypatch.setattr(ocr_service, reader, lambda *_: "(cid:42)" * 40)
    router = MagicMock(side_effect=[reply])
    local = MagicMock(return_value=PERSON)
    monkeypatch.setattr(router_ai_ocr_service, "run_router_ai_ocr", router)
    monkeypatch.setattr(ocr_service, "run_ocr", local)
    cfg = load_profile("rtk")["models"]["ocr"]
    result = ocr_service.extract_text_at_ingest(str(path), "pdf", ocr_config=cfg)
    router.assert_called_once_with(str(path), cfg)
    local.assert_called_once_with(str(path), "pdf", reason="empty" if reply == "" else "error")
    assert result[:2] == (PERSON, True)
    assert result[-1] == "ocr"


@pytest.mark.asyncio
@pytest.mark.parametrize("separator", [" ", "—", "\n", ": "], ids=["space", "dash", "line", "colon"])
async def test_multiple_claimants_common_prefix(offline, separator):
    name = "ООО Пример"
    body = f"Заявитель: {name} ИНН {ORG} Заявитель{separator}ООО Пример Плюс ИНН 1234567890"
    result = await extract(offline, name, ORG, body)
    assert result["creditor"]["value"] is None
    assert result["creditor_inn"]["value"] is None
    rtk_identity.dadata_party_suggestions.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("available", [True, False])
async def test_birth_before_inn(offline, available):
    lookup = rtk_identity.dadata_party_suggestions
    if available:
        lookup.return_value = [person()]
    body = f"Кредитор: {PERSON}, 01.01.1980 г.р., ИНН {IND}"
    result = await extract(offline, PERSON, IND, body)
    lookup.assert_called_once_with(IND, by_inn=True)
    assert result["creditor_inn"]["value"] == IND
    assert result["creditor_inn"]["confidence"] == (0.95 if available else 0.2)


@pytest.mark.asyncio
async def test_city_before_inn(offline):
    lookup = rtk_identity.dadata_party_suggestions
    result = await extract(offline, "ООО Пример", ORG, f"Кредитор: ООО Пример\nг. Тест, ИНН {ORG}")
    lookup.assert_called_once_with(ORG, by_inn=True)
    assert result["creditor_inn"]["value"] == ORG


@pytest.mark.asyncio
@pytest.mark.parametrize("conjunction", ["или", "и", "ранее указан"])
async def test_conflicting_inn_with_text(offline, conjunction):
    text = f"Кредитор: ООО Пример ИНН {ORG} {conjunction} ИНН 1234567890"
    fields = await extract(offline, "ООО Пример", ORG, text)
    assert fields["creditor_inn"]["value"] is None
    assert review_requirement(1.0, profile_field_issues(fields, "rtk")) == (True, "rtk_identity_requires_review")
    rtk_identity.dadata_party_suggestions.assert_not_called()


@pytest.mark.asyncio
async def test_unrelated_number_after_name(offline):
    fields = await extract(offline, PERSON, IND, f"Заявитель: {PERSON}, ООО Другое ИНН {ORG}")
    assert fields["creditor_inn"]["value"] is None
    rtk_identity.dadata_party_suggestions.assert_called_once_with(PERSON, by_inn=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["АО «ДОМ.РФ»", "ООО «Тест и Партнёры»", "АО Почта Банк", "ООО «Управляющая компания Пример»"])
async def test_company_names_with_address_words(offline, name):
    lookup = rtk_identity.dadata_party_suggestions
    lookup.return_value = [{"value": name, "data": {"type": "LEGAL", "branch_type": "MAIN", "inn": ORG}}]
    result = await extract(offline, name, ORG, f"Кредитор: {name} ИНН {ORG}")
    assert result["creditor"]["value"] == name
    assert result["creditor_inn"]["confidence"] == 0.95
    lookup.assert_called_once_with(ORG, by_inn=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("title", ["", "ЗАЯВЛЕНИЕ"])
async def test_prose_after_header(offline, title):
    lookup = rtk_identity.dadata_party_suggestions
    lookup.return_value = [person()]
    body = f"Кредитор: {PERSON} ИНН {IND}\n{title}\nЗаявитель направил должнику требование. Заявитель просит включить долг."
    result = await extract(offline, PERSON, IND, body)
    assert result["creditor"]["value"] == PERSON
    assert result["creditor_inn"]["confidence"] == 0.95
    lookup.assert_called_once_with(IND, by_inn=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", ["или 7730233723", "/7730233723", ", 7730233723"], ids=["or", "slash", "comma"])
async def test_two_inns_one_label(offline, extra):
    lookup = rtk_identity.dadata_party_suggestions
    name = "ООО Пример"
    lookup.return_value = [{"value": name, "data": {"type": "LEGAL", "branch_type": "MAIN", "inn": ORG}}]
    result = await extract(offline, name, ORG, f"Кредитор: {name} ИНН {ORG} {extra}")
    assert result["creditor_inn"]["value"] is None
    assert review_requirement(1.0, profile_field_issues(result, "rtk")) == (True, "rtk_identity_requires_review")
    lookup.assert_not_called()


@pytest.mark.asyncio
async def test_inn_kpp_one_label(offline):
    lookup = rtk_identity.dadata_party_suggestions
    name = "ООО Пример"
    lookup.return_value = [{"value": name, "data": {"type": "LEGAL", "branch_type": "MAIN", "inn": ORG}}]
    result = await extract(offline, name, ORG, f"Кредитор: {name} ИНН/КПП {ORG}/123456789")
    assert result["creditor_inn"]["confidence"] == 0.95
    lookup.assert_called_once_with(ORG, by_inn=True)


@pytest.mark.asyncio
async def test_tax_name_search(offline):
    name = "ИФНС №1 по г. Тест"
    result = await extract(offline, name, None, f"Кредитор: {name}")
    assert result["creditor"]["value"] == name
    rtk_identity.dadata_party_suggestions.assert_called_once_with(name, by_inn=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["Исполнитель", "Сотрудник", "Связь"])
async def test_company_does_not_span_contacts(offline, role):
    name = f"ООО Пример {role} Иванов"
    result = await extract(offline, name, None, f"Заявитель: ООО Пример\n{role} Иванов")
    rtk_identity.dadata_party_suggestions.assert_not_called()
    assert result["creditor_inn"]["value"] is None
    assert result["creditor_inn"]["validation_issue"]


@pytest.mark.asyncio
@pytest.mark.parametrize("available", [True, False])
async def test_phone_is_not_second_inn(offline, available):
    name = "ООО Пример"
    lookup = rtk_identity.dadata_party_suggestions
    if available:
        lookup.return_value = [{"value": name, "data": {"type": "LEGAL", "branch_type": "MAIN", "inn": ORG}}]
    result = await extract(offline, name, ORG, f"Кредитор: {name} ИНН {ORG}, тел. 9001234567")
    assert result["creditor_inn"]["confidence"] == (0.95 if available else 0.2)
    assert result["creditor_inn"]["value"] == ORG
    lookup.assert_called_once_with(ORG, by_inn=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("gap", ["e-mail: info@example.test", "Россия, г. Тест", "неизвестная подпись"],
                         ids=["mail", "country", "unknown"])
async def test_namesake_cannot_override_printed_inn(offline, gap):
    name = "ООО Пример"
    lookup = rtk_identity.dadata_party_suggestions
    other = "1234567890"
    lookup.return_value = [{"value": name, "data": {"type": "LEGAL", "branch_type": "MAIN", "inn": other}}]
    result = await extract(offline, name, ORG, f"Кредитор: {name}, {gap}, ИНН {ORG}")
    if gap != "неизвестная подпись":
        lookup.assert_called_once_with(ORG, by_inn=True)
        assert result["creditor_inn"]["value"] == ORG
    assert result["creditor_inn"]["confidence"] == 0.2
    assert review_requirement(1.0, profile_field_issues(result, "rtk")) == (True, "rtk_identity_requires_review")


@pytest.mark.asyncio
@pytest.mark.parametrize("separator", ["или", "ОГРНИП"], ids=["single_label", "two_labels"])
async def test_multiple_registrations(offline, separator):
    lookup = rtk_identity.dadata_party_suggestions
    lookup.return_value = [person()]
    body = f"Кредитор: ИП {PERSON} ОГРНИП 123456789012345 {separator} 123456789012346"
    fields = await extract(offline, "ИП " + PERSON, IND, body)
    assert fields["creditor_inn"]["value"] is None
    assert review_requirement(1.0, profile_field_issues(fields, "rtk")) == (True, "rtk_identity_requires_review")
    lookup.assert_not_called()


@pytest.mark.asyncio
async def test_matching_registration_does_not_override_inn(offline):
    name = "ООО Пример"
    lookup = rtk_identity.dadata_party_suggestions
    lookup.return_value = [{"value": name, "data": {"type": "LEGAL", "branch_type": "MAIN",
                                                    "inn": "1234567890", "ogrn": "1234567890123"}}]
    text = f"Кредитор: {name} ОГРН 1234567890123, банковские реквизиты, ИНН {ORG}"
    fields = await extract(offline, name, ORG, text)
    assert fields["creditor_inn"]["confidence"] == 0.2
    assert review_requirement(1.0, profile_field_issues(fields, "rtk")) == (True, "rtk_identity_requires_review")


@pytest.mark.asyncio
@pytest.mark.parametrize("body", ["ИНН 7707 083893", "адрес: " + "город " * 70 + " ИНН 7707083893"],
                         ids=["spaced", "long"])
async def test_company_number_in_header(offline, body):
    name = "ООО Пример"
    lookup = rtk_identity.dadata_party_suggestions
    lookup.return_value = [{"value": name, "data": {"type": "LEGAL", "branch_type": "MAIN", "inn": "1234567890"}}]
    result = await extract(offline, name, ORG, f"Кредитор: {name}, {body}")
    lookup.assert_called_once_with(ORG, by_inn=True)
    assert result["creditor_inn"]["value"] == ORG
    assert result["creditor_inn"]["confidence"] == 0.2
    assert review_requirement(1.0, profile_field_issues(result, "rtk")) == (True, "rtk_identity_requires_review")


@pytest.mark.asyncio
async def test_company_name_only(offline):
    name = "ООО Пример"
    lookup = rtk_identity.dadata_party_suggestions
    lookup.return_value = [{"value": name, "data": {"type": "LEGAL", "branch_type": "MAIN", "inn": ORG}}]
    result = await extract(offline, name, None, f"Кредитор: {name}")
    assert [c.args[0] for c in lookup.call_args_list] == [name, ORG]
    assert result["creditor_inn"]["value"] == ORG
    assert result["creditor_inn"]["confidence"] == 0.2
    assert review_requirement(1.0, profile_field_issues(result, "rtk")) == (True, "rtk_identity_requires_review")


@pytest.mark.asyncio
@pytest.mark.parametrize(("applicant", "other"), [
    ("Заяв итель", "Долж ник"),
    ("Кре\u00a0дитор", "Дол ж н и к"),
    ("Взыс катель", "Ответ чик"),
    ("ИС ТЕЦ", "Предста витель"),
    ("Заяв итель (кре дитор)", "Финансовый управ ляющий"),
], ids=["applicant", "creditor", "claimant", "plaintiff", "combined"])
async def test_split_role_labels(offline, applicant, other):
    name = "ООО Пример"
    lookup = rtk_identity.dadata_party_suggestions
    lookup.return_value = [{"value": name, "data": {"type": "LEGAL", "branch_type": "MAIN", "inn": ORG}}]
    text = (f"В арбитражный суд\n  {applicant}: {name}\nИНН {ORG}\n"
            f"{other}: ООО Другое ИНН 1234567890\nЗаявление\nКредитор: ООО Третье")
    fields = await extract(offline, name, ORG, text)
    lookup.assert_called_once_with(ORG, by_inn=True)
    assert fields["creditor"]["value"] == name
    assert fields["creditor_inn"]["value"] == ORG
    assert fields["creditor_inn"]["source"] == "rtk_registry_verified"
    assert not profile_field_issues(fields, "rtk")
    assert offline.await_count == 1


@pytest.mark.asyncio
async def test_split_case_label(offline):
    body = f"Де ло № А01-123/2026\nКре дитор: ООО Пример И НН {ORG}"
    offline.return_value = response("ООО Пример", ORG)
    profile = load_profile("rtk")
    fields = await agent.run_agent_extraction(body, profile["fields"], "rtk", profile)
    assert fields["case_number"]["value"] == "А01-123/2026"
    rtk_identity.dadata_party_suggestions.assert_called_once_with(ORG, by_inn=True)


@pytest.mark.asyncio
async def test_split_debtor_inn_never_confirms_applicant(offline):
    name = "ООО Пример"
    lookup = rtk_identity.dadata_party_suggestions
    lookup.return_value = [{"value": name, "data": {"type": "LEGAL", "branch_type": "MAIN", "inn": ORG}}]
    fields = await extract(offline, name, ORG, f"В суд\nЗаяв итель: {name}\nДолж ник: ООО Другое ИНН {ORG}")
    assert fields["creditor"]["value"] == name
    assert fields["creditor_inn"]["value"] is None
    assert fields["creditor_inn"]["validation_issue"]
    lookup.assert_any_call(name, by_inn=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["Бывший кре дитор", "Представитель заяв ителя", "Заяв ители"])
async def test_split_role_not_current_applicant(offline, label):
    fields = await extract(offline, "ООО Пример", ORG, f"В суд\n{label}: ООО Пример ИНН {ORG}")
    assert fields["creditor"]["value"] is None
    rtk_identity.dadata_party_suggestions.assert_not_called()


@pytest.mark.asyncio
async def test_spaced_debtor_inn(offline):
    lookup = rtk_identity.dadata_party_suggestions
    name = "ООО Пример"
    lookup.return_value = [{"value": name, "data": {"type": "LEGAL", "branch_type": "MAIN", "inn": ORG}}]
    result = await extract(offline, name, None, f"Кредитор: {name} Должник: ООО Другое ИНН 7707 083893")
    assert result["creditor_inn"]["value"] is None
    assert result["creditor_inn"]["validation_issue"]


@pytest.mark.asyncio
async def test_tax_extra_text(offline):
    name = "ИФНС №1 по г. Тест дополнительный текст"
    result = await extract(offline, name, None, f"Заявитель: {name}")
    rtk_identity.dadata_party_suggestions.assert_not_called()
    assert result["creditor_inn"]["value"] is None
    assert result["creditor_inn"]["validation_issue"]


@pytest.mark.asyncio
async def test_matching_inn_cannot_override_registration(offline):
    name = "ООО Пример"
    lookup = rtk_identity.dadata_party_suggestions
    lookup.return_value = [{"value": name, "data": {"type": "LEGAL", "branch_type": "MAIN",
                                                    "inn": ORG, "ogrn": "1234567890124"}}]
    text = f"Кредитор: {name} ИНН {ORG}, дата регистрации 01.01.2020, ОГРН 1234567890123"
    fields = await extract(offline, name, ORG, text)
    lookup.assert_called_once_with(ORG, by_inn=True)
    assert fields["creditor_inn"]["confidence"] == 0.2
    assert review_requirement(1.0, profile_field_issues(fields, "rtk")) == (True, "rtk_identity_requires_review")


@pytest.mark.asyncio
@pytest.mark.parametrize("literal", [True, False])
async def test_split_person_name(offline, literal):
    printed = PERSON.replace(" ", "\n", 1)
    name = printed if literal else PERSON
    lookup = rtk_identity.dadata_party_suggestions
    lookup.return_value = [person()]
    fields = await extract(offline, name, IND, f"Заявитель: {printed} ИНН {IND}")
    lookup.assert_called_once_with(IND, by_inn=True)
    assert fields["creditor"]["value"] == name
    assert fields["creditor_inn"]["confidence"] == 0.95


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [True, False])
async def test_registration_requires_reverse_lookup(offline, timeout):
    from requests.exceptions import Timeout

    name = "ИП " + PERSON
    lookup = rtk_identity.dadata_party_suggestions
    lookup.side_effect = [[person()], Timeout() if timeout else [person(OTHER)]]
    fields = await extract(offline, name, None, f"Заявитель: {name} ОГРНИП 123456789012345")
    assert [c.args[0] for c in lookup.call_args_list] == [name, IND]
    assert [c.kwargs["by_inn"] for c in lookup.call_args_list] == [False, True]
    assert fields["creditor"]["value"] == name
    f = fields["creditor_inn"]
    assert (f["value"], f["confidence"], f["source"]) == (IND, 0.2, "rtk_unverified")
    assert review_requirement(1.0, profile_field_issues(fields, "rtk")) == (True, "rtk_identity_requires_review")


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["Заявители:", "Кредиторы:", "Заявители (кредиторы):", ""],
                         ids=["applicants", "creditors", "both", "unlabelled"])
async def test_multiple_claimants_under_one_label(offline, role):
    name = "ООО Пример"
    lookup = rtk_identity.dadata_party_suggestions
    lookup.return_value = [{"value": name, "data": {"type": "LEGAL", "branch_type": "MAIN", "inn": ORG}}]
    text = f"{role} ООО Первый ИНН 7730233723, {name} ИНН {ORG}"
    fields = await extract(offline, name, ORG, text)
    assert fields["creditor"]["value"] is None
    assert fields["creditor_inn"]["value"] is None
    assert review_requirement(1.0, profile_field_issues(fields, "rtk")) == (True, "rtk_identity_requires_review")
    lookup.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["Должник (заявитель)", "Должник (кредитор)", "Ответчик (истец)",
                                  "Представитель (заявитель)", "Финансовый управляющий (кредитор)"])
async def test_conflicting_role_never_verified(offline, role):
    name = "ООО Пример"
    lookup = rtk_identity.dadata_party_suggestions
    lookup.return_value = [{"value": name, "data": {"type": "LEGAL", "branch_type": "MAIN", "inn": ORG}}]
    text = f"Кредитор: ООО Первый ИНН 7730233723\n{role}: {name} ИНН {ORG}"
    fields = await extract(offline, name, ORG, text)
    assert fields["creditor"]["value"] is None
    assert fields["creditor_inn"]["value"] is None
    assert review_requirement(1.0, profile_field_issues(fields, "rtk")) == (True, "rtk_identity_requires_review")
    lookup.assert_not_called()


@pytest.mark.asyncio
async def test_split_company_printed_number(offline):
    name = "ООО «Тест\nПлюс»"
    lookup = rtk_identity.dadata_party_suggestions
    lookup.return_value = [{"value": "ООО «Тест Плюс»", "data": {"type": "LEGAL", "branch_type": "MAIN", "inn": ORG}}]
    fields = await extract(offline, name, ORG, f"Заявитель: {name} ИНН {ORG}")
    lookup.assert_called_once_with(ORG, by_inn=True)
    assert fields["creditor"]["value"] == name
    assert fields["creditor_inn"]["confidence"] == 0.95


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["Заёмщик", "Поручитель", "Должница", "Иное лицо", "Финансовый управляющий"])
async def test_other_participant_after_address(offline, role):
    lookup = rtk_identity.dadata_party_suggestions
    body = f"Заявитель: {PERSON}, адрес: г. Тест\n{role}: Другой И. И., ИНН {IND}"
    result = await extract(offline, PERSON, None, body)
    assert result["creditor"]["value"] == PERSON
    assert result["creditor_inn"]["value"] is None
    assert result["creditor_inn"]["validation_issue"]
    lookup.assert_called_once_with(PERSON, by_inn=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("first,second", [("Заявитель", "Кредитор"), ("Кредитор", "Заявитель")])
async def test_same_party_with_conflicting_identifiers(offline, first, second):
    lookup = rtk_identity.dadata_party_suggestions
    name = "ООО Пример"
    lookup.return_value = [{"value": name, "data": {"type": "LEGAL", "branch_type": "MAIN", "inn": ORG}}]
    body = f"{first}: {name} ИНН {ORG}\n{second}: {name} ИНН 7730233723"
    result = await extract(offline, name, ORG, body)
    assert result["creditor_inn"]["value"] is None
    assert review_requirement(1.0, profile_field_issues(result, "rtk")) == (True, "rtk_identity_requires_review")
    lookup.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("separator", ["—", "–", "№", ": №", "‑", "N "])
async def test_identifier_separators(offline, separator):
    lookup = rtk_identity.dadata_party_suggestions
    lookup.return_value = [person()]
    body = f"Кредитор: {PERSON}, ИНН {separator} {IND}"
    fields = await extract(offline, PERSON, IND, body)
    lookup.assert_called_once_with(IND, by_inn=True)
    assert fields["creditor_inn"]["confidence"] == 0.95
    lookup.reset_mock()
    conflict = f"Кредитор: {PERSON}, ИНН {IND}, ИНН {separator} 123456789012"
    fields = await extract(offline, PERSON, IND, conflict)
    lookup.assert_not_called()
    assert fields["creditor_inn"]["value"] is None
    assert review_requirement(1.0, profile_field_issues(fields, "rtk")) == (True, "rtk_identity_requires_review")


@pytest.mark.asyncio
@pytest.mark.parametrize("second", ["и ООО Второй", ", ООО Второй", "и ИП " + PERSON, "и " + PERSON])
async def test_joint_applicants_after_number(offline, second):
    name = "ООО Пример"
    lookup = rtk_identity.dadata_party_suggestions
    lookup.return_value = [{"value": name, "data": {"type": "LEGAL", "branch_type": "MAIN", "inn": ORG}}]
    fields = await extract(offline, name, ORG, f"Заявитель: {name} (ИНН {ORG}) {second}")
    assert fields["creditor"]["value"] is None
    assert fields["creditor_inn"]["value"] is None
    assert review_requirement(1.0, profile_field_issues(fields, "rtk")) == (True, "rtk_identity_requires_review")
    lookup.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("numbers", ["ИНН/КПП 7707083893/123456789 или 7730233723/987654321",
                                     "ИНН 7707083893 (или 7730233723)",
                                     "ИНН 7707083893, КПП 123456789, 7730233723"])
async def test_multiple_pairs_under_single_label(offline, numbers):
    name = "ООО Пример"
    lookup = rtk_identity.dadata_party_suggestions
    lookup.return_value = [{"value": name, "data": {"type": "LEGAL", "branch_type": "MAIN", "inn": ORG}}]
    fields = await extract(offline, name, ORG, f"Заявитель: {name} {numbers}")
    assert fields["creditor_inn"]["value"] is None
    assert review_requirement(1.0, profile_field_issues(fields, "rtk")) == (True, "rtk_identity_requires_review")
    lookup.assert_not_called()


@pytest.mark.asyncio
async def test_multiline_quoted_brand_without_inn(offline):
    name = "ООО «Тест\nПлюс»"
    lookup = rtk_identity.dadata_party_suggestions
    lookup.return_value = [{"value": "ООО «Тест Плюс»", "data": {"type": "LEGAL", "branch_type": "MAIN", "inn": ORG}}]
    fields = await extract(offline, name, None, f"Заявитель: {name}")
    assert [c.args[0] for c in lookup.call_args_list] == ["ООО «Тест Плюс»", ORG]
    assert fields["creditor"]["value"] == name
    assert fields["creditor_inn"]["value"] == ORG
    assert fields["creditor_inn"]["confidence"] == 0.2
    assert review_requirement(1.0, profile_field_issues(fields, "rtk")) == (True, "rtk_identity_requires_review")


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["от ", "ОТ: ", "  От — "], ids=["plain", "colon", "dash"])
async def test_sender_line(offline, prefix):
    name = "ООО Пример"
    lookup = rtk_identity.dadata_party_suggestions
    lookup.return_value = [{"value": name, "data": {"type": "LEGAL", "branch_type": "MAIN", "inn": ORG}}]
    body = f"В Арбитражный суд\n{prefix}{name}, ИНН {ORG}\nДоговор от 01.01.2020"
    fields = await extract(offline, name, ORG, body)
    assert fields["creditor"]["value"] == name
    assert fields["creditor_inn"]["value"] == ORG
    assert fields["creditor_inn"]["source"] == "rtk_registry_verified"
    lookup.assert_called_once_with(ORG, by_inn=True)


@pytest.mark.asyncio
async def test_repeated_same_number(offline):
    lookup = rtk_identity.dadata_party_suggestions
    lookup.return_value = [person()]
    fields = await extract(offline, PERSON, IND, f"Кредитор: {PERSON} ИНН {IND}, {IND}")
    lookup.assert_called_once_with(IND, by_inn=True)
    assert fields["creditor_inn"]["confidence"] == 0.95


@pytest.mark.asyncio
@pytest.mark.parametrize("detail", ["E-mail: info@example.test", "Тел.: +7 (000) 000-00-00", "ОКПО 12345678",
                                    "дата регистрации 01.01.2020"], ids=["mail", "phone", "okpo", "date"])
async def test_contact_line_before_inn(offline, detail):
    name = "ООО «Пример»"
    lookup = rtk_identity.dadata_party_suggestions
    lookup.return_value = [{"value": name, "data": {"type": "LEGAL", "branch_type": "MAIN", "inn": "1234567890"}}]
    text = f"Кредитор: {name}\n{detail}\nИНН {ORG}"
    fields = await extract(offline, name, ORG, text)
    lookup.assert_called_once_with(ORG, by_inn=True)
    assert fields["creditor"]["value"] == name
    assert fields["creditor_inn"]["value"] == ORG
    assert fields["creditor_inn"]["confidence"] == 0.2
    assert review_requirement(1.0, profile_field_issues(fields, "rtk")) == (True, "rtk_identity_requires_review")


@pytest.mark.asyncio
@pytest.mark.parametrize("heading,bic", [
    (BANK, "123456789"),
    ("Публичное акционерное общество «Тест\nбанк»", "12345678"),
    ("ПАО «Tecт\nбанк»", "123456789"),
], ids=["address", "split", "mixed"])
async def test_bank_header(offline, heading, bic):
    lookup = rtk_identity.dadata_party_suggestions
    lookup.return_value = [bank_row()]
    text = (f"Кредитор: {heading}\nпроспект Примерный, д. 15, г. Тест\nТел. 12345\n"
            f"ОГРН {REG} БИК {bic} ИНН {ORG}\nДолжник: {OTHER} ИНН {IND}\nЗаявление\n{BANK} просит включить долг.")
    fields = await extract(offline, BANK, IND, text)
    assert fields["creditor"]["value"] == BANK
    assert fields["creditor_inn"]["value"] == ORG
    assert fields["creditor_inn"]["source"] == "rtk_registry_verified"
    assert fields["claims_amount"]["value"] == "500.00"
    assert fields["grounds"]["value"] == "кредитный договор"
    assert fields["case_number"]["value"] == "А01-123/2026"
    assert not profile_field_issues(fields, "rtk")
    lookup.assert_called_once_with(ORG, by_inn=True)
    assert offline.await_count == 1


@pytest.mark.asyncio
async def test_bank_representative(offline):
    lookup = rtk_identity.dadata_party_suggestions
    lookup.return_value = [bank_row()]
    full = BANK + " в лице регионального банка ПАО «Агент»"
    text = f"Кредитор (заявитель): {full} ИНН 1234567890\nДолжник: {OTHER} ИНН {IND}"
    fields = await extract(offline, full, "1234567890", text)
    assert fields["creditor"]["value"] == BANK
    assert fields["creditor_inn"]["value"] == ORG
    assert fields["creditor_inn"]["source"] == "rtk_unverified"
    assert review_requirement(1, profile_field_issues(fields, "rtk")) == (True, "rtk_identity_requires_review")
    assert [call.args[0] for call in lookup.call_args_list] == [BANK, ORG]


@pytest.mark.asyncio
@pytest.mark.parametrize("heading", [
    "ПАО «Tecт\nбанк»\nпроспект Примерный, д. 15",
    "ПАО «Тестбанк Проспект Севера»",
    "ПАО «Тестбанк» в лице ПАО «Агент» и ООО «Второй»",
    "ПАО «Другой» в лице ПАО «Тестбанк»",
], ids=["uncorroborated", "prefix", "joint", "agent"])
async def test_unsafe_bank_heading(offline, heading):
    name = heading if " и ООО" in heading else BANK
    fields = await extract(offline, name, ORG, f"Кредитор: {heading} ИНН {ORG}")
    assert fields["creditor"]["value"] is None
    assert fields["creditor_inn"]["value"] is None
    rtk_identity.dadata_party_suggestions.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("match", [True, False], ids=["confirmed", "conflict"])
async def test_short_inn_in_header(offline, match):
    lookup = rtk_identity.dadata_party_suggestions
    lookup.return_value = [bank_row() if match else bank_row("1234567890124")]
    body = (f"Заявитель: {BANK}\nпроспект Примерный, дом 15\nОГРН {REG} БИК 123456789 ИНН 123456789\n"
            f"Должник: {OTHER} ИНН {IND}\nЗаявление\nРеквизиты для оплаты ИНН {ORG}")
    fields = await extract(offline, BANK, "1234567890", body)
    assert fields["creditor"]["value"] == BANK
    assert fields["creditor_inn"]["value"] == (ORG if match else None)
    if match:
        assert fields["creditor_inn"]["source"] == "rtk_registry_verified"
        assert fields["creditor_inn"]["confidence"] == 0.95
        assert "validation_issue" not in fields["creditor_inn"]
        assert not profile_field_issues(fields, "rtk")
    else:
        assert fields["creditor_inn"]["validation_issue"]
    assert [call.args[0] for call in lookup.call_args_list] == [BANK, ORG]
    assert [call.kwargs["by_inn"] for call in lookup.call_args_list] == [False, True]


@pytest.mark.asyncio
async def test_address_never_inherits_representative_inn(offline):
    text = (f"Кредитор: {BANK}\nпроспект Примерный, дом 15\n"
            f"Представитель: {OTHER} БИК 123456789 ИНН {IND}")
    fields = await extract(offline, BANK, IND, text)
    assert fields["creditor"]["value"] == BANK
    assert fields["creditor_inn"]["value"] is None
    assert rtk_identity.dadata_party_suggestions.call_args_list == [
        call(BANK, by_inn=False), call("Тестбанк", by_inn=False),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("support,expected", [
    ("Включить в реестр требования ПАО «Мост-Банк»", True),
    ("Должник: ПАО «Мост-Банк»", False),
    ("Включить в реестр требования ПАО «Мост-Банк Плюс»", False),
], ids=["request", "debtor", "longer"])
async def test_hyphenated_bank(offline, support, expected):
    name = "ПАО «Мост-Банк»"
    lookup = rtk_identity.dadata_party_suggestions
    lookup.return_value = [{**bank_row(), "value": name}]
    text = (f"Кредитор: ПАО «MOCT-\nБанк»\nпроспект Примерный, д. 20\n"
            f"ОГРН {REG} БИК 123456789 ИНН {ORG}\nЗаявление\n{support}")
    fields = await extract(offline, name, ORG, text)
    if expected:
        assert fields["creditor"]["value"] == name
        assert fields["creditor_inn"]["source"] == "rtk_registry_verified"
        lookup.assert_called_once_with(ORG, by_inn=True)
    else:
        assert fields["creditor"]["value"] is None
        assert fields["creditor_inn"]["value"] is None
        lookup.assert_not_called()


@pytest.mark.asyncio
async def test_bank_verified_inn_from_incomplete_header(offline):
    lookup = rtk_identity.dadata_party_suggestions
    lookup.return_value = [bank_row()]
    text = f"Кредитор: {BANK} ОГРН {REG} БИК 123456789 ИНН 123456789"
    fields = await extract(offline, BANK, None, text)
    assert fields["creditor_inn"]["source"] == "rtk_registry_verified"
    assert not profile_field_issues(fields, "rtk")
    assert fields["creditor_inn"]["value"] == ORG
    assert lookup.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "no_ogrn", "wrong_name", "wrong_reverse_ogrn", "wrong_reverse_name", "wrong_reverse_inn",
    "branch", "multiple", "multiple_reverse", "timeout", "empty", "two_fragments",
])
async def test_short_inn_requires_unique_identity(offline, case):
    from requests.exceptions import Timeout

    lookup = rtk_identity.dadata_party_suggestions
    first, reverse = [bank_row()], [bank_row()]
    registration = "" if case == "no_ogrn" else f"ОГРН {REG} "
    body = f"Кредитор: {BANK} {registration}ИНН 123456789"
    second = bank_row()
    second["data"]["inn"] = "1234567890"
    if case == "wrong_name":
        first[0]["value"] = "ПАО «Другой»"
    elif case == "wrong_reverse_ogrn":
        reverse = [bank_row("1234567890124")]
    elif case == "wrong_reverse_name":
        reverse[0]["value"] = "ПАО «Другой»"
    elif case == "wrong_reverse_inn":
        reverse = [second]
    elif case == "branch":
        reverse[0]["data"]["branch_type"] = "BRANCH"
    elif case == "multiple":
        first.append(second)
    elif case == "multiple_reverse":
        reverse.append(second)
    elif case == "timeout":
        reverse = Timeout()
    elif case == "empty":
        reverse = []
    elif case == "two_fragments":
        body += ", ИНН 987654321"
    lookup.side_effect = [first, reverse]
    fields = await extract(offline, BANK, ORG, body)
    assert fields["creditor"]["value"] == BANK
    assert fields["creditor_inn"]["value"] is None
    assert fields["creditor_inn"]["validation_issue"]
    assert review_requirement(1, profile_field_issues(fields, "rtk")) == (True, "rtk_identity_requires_review")
    assert lookup.call_count == (1 if case == "multiple" else 2)
