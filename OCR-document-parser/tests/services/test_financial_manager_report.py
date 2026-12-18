"""Offline contract and worker tests for financial-manager report extraction."""

import asyncio
import base64
from contextlib import nullcontext
from io import BytesIO
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zipfile import ZipFile

import pymupdf
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from ocr_platform.orchestration.router import load_profile
from ocr_platform.services import financial_manager_report as service
from ocr_platform.services.financial_manager_report_schema import FinancialManagerReport
from ocr_platform.services.ocr_service import extract_text_at_ingest

MODEL = load_profile(service.PROFILE_ID)["models"]["llm_extraction"]["model"]
REPORT_HEADER = ("Дело А01-42/2026 Должник Тестов Тест Тестович Реализация имущества "
                 "Дата отчёта 19.11.2026 Опись имущества должника проведена 26.08.2026")
INVENTORY_AMOUNTS = "Имущество 300 000,00 290 000,00"
REGISTER_AMOUNTS = "Реестр 54000,00 45000,00\n1977,00 0,00"
OTHER_AMOUNTS = ("Продажи 273113,00 270000,00\nТребования 11905,45 50,00\n20,00 18,00 56065,00\n"
                 "Итого 54000,00 45000,00 0,00\nПлатежи 25100,00 7608,38")
REPORT_TEXT = "\n".join((REPORT_HEADER, INVENTORY_AMOUNTS, REGISTER_AMOUNTS, OTHER_AMOUNTS))


def requested_fields(request):
    return set(json.loads(request["system_prompt"].rsplit("\nJSON Schema ответа:\n", 1)[1])["properties"])


def mandatory_fields(profile):
    return {key for key, spec in profile["fields"].items() if spec["required"] and key != "report_text_complete"}


def src(page, quote, *, table=None, row=None, column=None):
    return dict(page=page, quote=quote, table=table, row=row, column=column)


def fact(value=None, source=None, reason=None):
    return dict(value=value, source=source, reason=reason if value is not None else reason or "not_stated")


def cell(value, quote, page, table, row, column):
    return fact(value, src(page, quote, table=table, row=row, column=column))


def section(rows, page, name):
    return dict(status="listed", source=src(page, name, table=name), rows=rows)


def model_report(*, procedure="РИ", page=2):
    prop = "Сведения о составе и стоимости имущества должника"
    sales = "Сведения о ходе реализации имущества должника"
    claims = "Сведения о размере требований кредиторов, включённых в реестр"
    expenses = "Сведения о наличии и исполнении требований по текущим платежам"
    property_rows = [
        dict(name=cell("Квартира", "Квартира", 1, prop, "1", "Имущество"),
             manager_valuation=fact(), appraiser_valuation=fact(), sole_home=fact(),
             secured_by_pledge=cell(True, "ипотекой", 1, prop, "1", "Исключается"),
             pledgee=fact(), pledge_details=fact("ипотека", src(1, "ипотекой")),
             exclusion_text=cell("Суд утвердил мировое соглашение.", "Суд утвердил мировое соглашение.",
                                 1, prop, "1", "Основания исключения"),
             exclusion_basis=fact("Определение суда", src(1, "Определение суда"))),
        dict(name=cell("Автомобиль", "Автомобиль", 1, prop, "2", "Имущество"),
             manager_valuation=cell("300000.00", "300 000,00", 1, prop, "2", "Оценка управляющего"),
             appraiser_valuation=cell("290000.00", "290 000,00", 1, prop, "2", "Оценка оценщика"),
             sole_home=fact(reason="not_applicable"), secured_by_pledge=fact(),
             pledgee=fact(), pledge_details=fact(), exclusion_text=fact(), exclusion_basis=fact()),
    ]
    returns = "Торги не состоялись. Имущество возвращено должнику."
    sales_rows = [
        dict(name=cell("Автомобиль", "Автомобиль", page, sales, "1", "Имущество"),
             sale_method=fact("Торги", src(page, "Торги")), sale_result=fact("Реализовано", src(page, "Реализовано")),
             contract_price=cell("273113.00", "273 113,00", page, sales, "1", "Стоимость имущества по договору"),
             paid_amount=cell("270000.00", "270 000,00", page, sales, "1", "Оплачено"),
             unsold_return_text=fact(reason="not_applicable")),
        dict(name=fact("Доля", src(page, "Доля")), sale_method=fact(), sale_result=fact(returns, src(page, returns)),
             contract_price=fact(), paid_amount=fact(), unsold_return_text=fact(returns, src(page, returns))),
    ]

    def claim(kind, name, category, outside, amount, paid, caption, row_page):
        quote = amount.replace(".", ",")
        return dict(
            row_kind=kind, source=src(row_page, caption, table=claims, row=caption),
            queue=fact("Третья очередь", src(1, "Третья очередь")),
            queue_part=fact("Часть 1", src(1, "Часть 1")) if category == "secured" else fact(),
            creditor_name=fact(name, src(row_page, name)) if name else fact(reason="not_applicable"),
            claim_type=fact(caption, src(row_page, caption)), claim_category=fact(category, src(row_page, caption)),
            secured_by_pledge=fact(True, src(1, "Обязательства с залогом")) if category == "secured" else fact(),
            outside_register=fact(outside, src(row_page, caption)) if outside is not None else fact(reason="not_applicable"),
            included_amount=cell(amount, quote, row_page, claims, caption, "Сумма включённых требований"),
            paid_amount=cell(paid, paid.replace(".", ","), row_page, claims, caption, "Сумма погашённых требований"),
        )

    register = [
        claim("detail", "Котов", "secured", False, "54000.00", "45000.00", "Обязательства с залогом", 1),
        claim("detail", "Тарасенко", "principal", False, "1977.00", "0.00", "Основной долг", 1),
        claim("detail", "Тарасенко", "other", True, "11905.45", "0.00", "За реестром", page),
        claim("detail", "Кредитор А", "sanctions", False, "50.00", "0.00", "Санкции", page),
        claim("detail", "Кредитор Б", "salary_or_severance", False, "20.00", "0.00", "Выходное пособие", page),
        claim("detail", "Кредитор В", "procedure_interest", False, "18.00", "0.00", "Проценты в процедуре", page),
        claim("subtotal", None, "secured", False, "54000.00", "45000.00", "Всего по части 1", page),
        claim("total", None, "other", None, "56065.00", "45000.00", "Итого", page),
    ]

    def expense(kind, label, category, paid, balance):
        return dict(
            row_kind=kind, source=src(page, label, table=expenses, row=label),
            queue=fact("Первая очередь", src(1, "Первая очередь")), name=fact(label, src(page, label)),
            expense_category=fact(category, src(page, label)) if category else fact(reason="not_applicable"),
            obligation_amount=fact(reason="not_stated"),
            paid_amount=cell(paid, paid.replace(".", ","), page, expenses, label, "Сумма погашения"),
            unpaid_balance=cell(balance, balance.replace(".", ","), page, expenses, label, "Непогашенный остаток"),
        )

    return dict(
        case_number=fact("А01-42/2026", src(1, "Дело А01-42/2026")),
        debtor_full_name=fact("Тестов Тест Тестович", src(1, "Должник Тестов Тест Тестович")),
        debtor_inn=fact(), procedure_type=fact(procedure, src(1, "Реализация имущества" if procedure == "РИ"
                                                             else "Реструктуризация долгов")),
        report_date=fact("2026-11-19", src(1, "Дата отчёта 19.11.2026")),
        inventory_date=fact("2026-08-26", src(1, "Опись имущества должника проведена 26.08.2026")),
        property_inventory=section(property_rows, 1, prop), property_sales=section(sales_rows, 1, sales),
        creditor_register=section(register, 1, claims),
        current_payments=section([
            expense("detail", "Вознаграждение управляющего", "manager_remuneration", "25100.00", "0.00"),
            expense("detail", "Услуги оценщика", "engaged_services", "0.00", "7608.38"),
            expense("total", "Итого", None, "25100.00", "7608.38"),
        ], 1, expenses),
    )


def pdf_bytes(page_modes):
    with pymupdf.open() as doc:
        for number, mode in enumerate(page_modes, 1):
            page = doc.new_page(width=220, height=300)
            if mode == "native":
                page.insert_text((20, 30), f"NATIVE PAGE {number}")
                text = (REPORT_HEADER + " ИНН должника 012345678901" if number == 1 else "Продаж не было")
                amounts = (INVENTORY_AMOUNTS + "\n" + REGISTER_AMOUNTS + "\n" if number == 1 else "") + OTHER_AMOUNTS
                page.insert_text((10, 168), amounts, fontname="china-s", fontsize=6)
                page.insert_textbox(pymupdf.Rect(10, 45, 210, 290), text, fontsize=8, fontname="china-s")
            elif mode == "numbered_scan":
                with pymupdf.open() as image_doc:
                    table = image_doc.new_page(width=220, height=35)
                    table.insert_text((8, 15), "SCANNED PAGE 2")
                    table.insert_text((8, 30), "273113,00     270000,00")
                    page.insert_image(pymupdf.Rect(0, 0, 220, 35), pixmap=table.get_pixmap())
                page.insert_text((100, 292), str(number))
            elif mode != "blank":
                with pymupdf.open() as image_doc:
                    src_page = image_doc.new_page(width=220, height=300)
                    src_page.insert_text((20, 30), f"SCANNED PAGE {number}")
                    image_rect = pymupdf.Rect(0, 0, 220, 120) if mode == "mixed_layer" else page.rect
                    page.insert_image(image_rect, pixmap=src_page.get_pixmap(), keep_proportion=False)
                if mode == "mixed_layer":
                    page.insert_text((20, 270), "Searchable caption on a raster page")
        return doc.tobytes()


@pytest.fixture
def local_api(monkeypatch, tmp_path):
    from ocr_platform.orchestration import run_processor as worker
    from ocr_platform.storage import file_storage, models, repository

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    models.Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(repository, "get_session", sessions)
    monkeypatch.setattr(repository, "init_db", lambda: None)
    monkeypatch.setattr(file_storage, "_ensure_storage_dir", lambda: tmp_path)
    from ocr_platform.api import main

    broker = Mock()
    monkeypatch.setattr(main, "publish_ingest_job", broker)
    tracer = Mock(span=Mock(side_effect=lambda *args, **kwargs: nullcontext()))
    monkeypatch.setattr(worker, "get_pipeline_tracer", lambda: tracer)
    monkeypatch.setattr(worker, "mlflow_run", lambda *args: nullcontext())
    for name in ("mlflow_set_tag", "mlflow_log_param", "mlflow_log_metric", "mlflow_log_text"):
        monkeypatch.setattr(worker, name, Mock())
    webhook = AsyncMock()
    monkeypatch.setattr(worker, "_trigger_webhook_safely", webhook)
    monkeypatch.setattr(worker.ocr_service, "extract_text_at_ingest", Mock(side_effect=AssertionError("Generic OCR")))
    with TestClient(main.create_app()) as client:
        yield client, worker, broker, webhook
    engine.dispose()


@pytest.mark.parametrize(("kind", "modes", "procedure", "scanned"), [
    pytest.param("upload", ["native", "native"], "РИ", [], id="native-ri"),
    pytest.param("ingest", ["scan", "scan"], "РД", [1, 2], id="scans-rd"),
    pytest.param("upload", ["native", "mixed_layer"], "РИ", [2], id="mixed-ri"),
    pytest.param("upload", ["native", "numbered_scan"], "РИ", [2], id="numbered-scan"),
])
def test_report_pdf_through_api_worker_and_webhook(local_api, monkeypatch, kind, modes, procedure, scanned):
    client, worker, broker, webhook = local_api
    calls = []

    def gateway(**kwargs):
        calls.append(kwargs)
        assert kwargs["models"] == [MODEL] and kwargs["provider"] == "router_ai"
        assert kwargs["response_schema"] == {"type": "json_object"}
        assert "JSON Schema ответа:" in kwargs["system_prompt"]
        images = kwargs["image_parts"] or []
        assert all(part["image_url"]["url"].startswith("data:image/jpeg;base64,") for part in images)
        transcription = [
            {"page": number, "status": "readable", "text": f"SCANNED PAGE {number}\n" + (
                REPORT_TEXT.replace("Реализация имущества", "Реструктуризация долгов") if number == 1 else OTHER_AMOUNTS)}
            for number in scanned
        ]
        if kwargs["task_name"].endswith("_transcription"):
            assert scanned == [2] and len(images) == 1
            assert kwargs["user_content"].endswith(": 2.")
            return SimpleNamespace(parsed={"pages": transcription})
        if len(scanned) == len(modes):
            assert len(images) == 2
            assert {"pages", "property_inventory"} <= requested_fields(kwargs)
            return SimpleNamespace(parsed={**model_report(procedure=procedure), "pages": transcription})
        assert not images
        text = kwargs["user_content"]
        second = "SCANNED PAGE 2" if scanned else "NATIVE PAGE 2"
        assert text.index("[Страница 1]\nNATIVE PAGE 1") < text.index("[Страница 2]\n" + second)
        return SimpleNamespace(parsed=model_report(procedure=procedure))

    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    content = pdf_bytes(modes)
    meta = dict(source_type="external", document_type=service.PROFILE_ID, idempotency_key=kind,
                webhook_url="https://example.invalid/hook")
    if kind == "upload":
        response = client.post("/documents/upload", data=meta, files={"file": ("report.pdf", content, "application/pdf")})
    else:
        response = client.post("/documents/ingest", json={**meta, "content_type": "pdf",
                               "content_base64": base64.b64encode(content).decode()})
    assert response.status_code == 202, response.text
    run = response.json()["pipeline_run_id"]
    doc = response.json()["document_id"]
    assert broker.call_args.args[0].pipeline_run_id == run
    asyncio.run(worker._process_pipeline_run_impl(run))
    assert client.get(f"/pipeline-runs/{run}").json()["status"] == "done"
    response = client.get(f"/documents/{doc}/result")
    assert response.status_code == 200
    result = response.json()
    assert result["fields"] == webhook.await_args.args[1]["fields"]
    assert result["raw_text"] == webhook.await_args.args[1]["raw_text"]
    for n in (1, 2):
        assert f"[Страница {n}]\n{'SCANNED' if n in scanned else 'NATIVE'} PAGE {n}" in result["raw_text"]
    assert result["raw_text"].index("[Страница 1]") < result["raw_text"].index("[Страница 2]")
    tasks = ["financial_manager_report_fields"]
    if scanned == [2]:
        tasks.insert(0, "financial_manager_report_transcription")
    assert [call["task_name"] for call in calls] == tasks
    fields = result["fields"]
    assert fields["case_number"]["evidence"]["page"] == 1
    assert fields["debtor_full_name"]["value"] == "Тестов Тест Тестович"
    assert fields["debtor_inn"]["value"] is None and "evidence" not in fields["debtor_inn"]
    assert fields["procedure_type"]["value"] == procedure
    assert fields["report_date"]["value"] == "2026-11-19"
    assert fields["inventory_date"]["value"] == "2026-08-26"
    assert fields["report_text_complete"]["value"] is True
    assert result["validation_status"] == "ok"
    assert result["human_review_required"] is False
    inventory = fields["property_inventory"]["value"]["rows"]
    assert inventory[0]["name"] == "Квартира" and "мировое" in inventory[0]["exclusion_text"]
    assert inventory[0]["sole_home"] is None and inventory[0]["secured_by_pledge"] is True
    assert inventory[1]["manager_valuation"] == "300000.00" and inventory[1]["appraiser_valuation"] == "290000.00"
    sales = fields["property_sales"]["value"]["rows"]
    assert sales[0]["contract_price"] == "273113.00" and sales[0]["paid_amount"] == "270000.00"
    assert sales[0]["sources"]["contract_price"]["column"] == "Стоимость имущества по договору"
    assert "возвращено должнику" in sales[1]["unsold_return_text"]
    rows = fields["creditor_register"]["value"]["rows"]
    assert rows[0]["claim_category"] == "secured" and rows[0]["paid_amount"] == "45000.00"
    assert rows[0]["secured_by_pledge"] is True
    assert [(r["included_amount"], r["outside_register"]) for r in rows if r["creditor_name"] == "Тарасенко"] == [
        ("1977.00", False), ("11905.45", True),
    ]
    assert rows[2]["sources"]["included_amount"]["page"] == 2 and rows[2]["sources"]["queue"]["page"] == 1
    assert {r["claim_category"] for r in rows if r["row_kind"] == "detail"} == {
        "secured", "principal", "sanctions", "salary_or_severance", "procedure_interest", "other",
    }
    assert [r["row_kind"] for r in rows[-2:]] == ["subtotal", "total"]
    payments = fields["current_payments"]["value"]["rows"]
    assert [r["expense_category"] for r in payments] == ["manager_remuneration", "engaged_services", None]
    assert payments[-1]["paid_amount"] == "25100.00" and payments[-1]["unpaid_balance"] == "7608.38"
    assert payments[-1]["obligation_amount"] is None and "32708.38" not in str(payments)
    assert payments[1]["paid_amount"] == "0.00"


@pytest.mark.parametrize("kind", ["upload", "ingest"])
@pytest.mark.parametrize("content_type", ["docx", "doc", "text", "image"])
def test_report_accepts_supported_formats_through_api_worker_and_webhook(local_api, monkeypatch, kind, content_type):
    client, worker, broker, webhook = local_api
    text = "Отчёт финансового управляющего. " + REPORT_TEXT.replace("\n", " ")
    if content_type == "docx":
        title = text
        text = title + "\nПогашено\tОстаток\n25 100,00\t7 608,38"
        output = BytesIO()
        with ZipFile(output, "w") as archive:
            archive.writestr("[Content_Types].xml", "<Types/>")
            archive.writestr("word/document.xml", f'''<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
                <w:body><w:p><w:r><w:t>{title}</w:t></w:r></w:p>
                <w:tbl><w:tr><w:tc><w:p><w:r><w:t>Погашено</w:t></w:r></w:p></w:tc>
                <w:tc><w:p><w:r><w:t>Остаток</w:t></w:r></w:p></w:tc></w:tr>
                <w:tr><w:tc><w:p><w:r><w:t>25 100,00</w:t></w:r></w:p></w:tc>
                <w:tc><w:p><w:r><w:t>7 608,38</w:t></w:r></w:p></w:tc></w:tr></w:tbl>
                </w:body></w:document>''')
        filename, content = "report.docx", output.getvalue()
    elif content_type == "doc":
        from ocr_platform.services import doc_service

        content = (Path(__file__).parents[1] / "fixtures" / "legacy_doc" / "russian.doc").read_bytes()
        filename = "report.doc"
        reader = Mock(return_value=text)
        monkeypatch.setattr(doc_service, "extract_doc_text", reader)
    elif content_type == "image":
        output = BytesIO()
        Image.new("RGB", (100, 80), "white").save(output, format="PNG")
        filename, content = "report.png", output.getvalue()
    else:
        filename, content = "report.txt", text.encode()

    def gateway(**kwargs):
        assert kwargs["task_name"] == "financial_manager_report_fields"
        if content_type == "image":
            assert len(kwargs["image_parts"]) == 1
            return SimpleNamespace(parsed={**model_report(page=1),
                                           "pages": [{"page": 1, "text": text, "status": "readable"}]})
        else:
            assert kwargs["image_parts"] is None and text in kwargs["user_content"]
        return SimpleNamespace(parsed=model_report(page=1))

    llm = Mock(side_effect=gateway)
    monkeypatch.setattr(service, "call_llm_json_with_fallback", llm)
    if content_type != "image":
        monkeypatch.setattr(worker.ocr_service, "extract_text_at_ingest", extract_text_at_ingest)
    meta = dict(source_type="external", document_type=service.PROFILE_ID, idempotency_key="supported-format",
                webhook_url="https://example.invalid/hook")
    if kind == "upload":
        reply = client.post("/documents/upload", data=meta, files={"file": (filename, content, "application/octet-stream")})
    else:
        reply = client.post("/documents/ingest", json={**meta, "content_type": content_type,
                            "content_base64": base64.b64encode(content).decode()})
    assert reply.status_code == 202, reply.text
    ids = reply.json()
    assert broker.call_args.args[0].pipeline_run_id == ids["pipeline_run_id"]
    asyncio.run(worker._process_pipeline_run_impl(ids["pipeline_run_id"]))
    result = client.get(f"/documents/{ids['document_id']}/result").json()
    assert result["fields"]["case_number"]["evidence"]["page"] == 1
    assert result["fields"]["current_payments"]["value"]["rows"][-1]["unpaid_balance"] == "7608.38"
    assert result["validation_status"] == "ok" and result["human_review_required"] is False
    assert result["fields"]["report_text_complete"]["value"] is True
    assert result["fields"] == webhook.await_args.args[1]["fields"]
    assert result["raw_text"] == ("[Страница 1]\n" + text if content_type == "image" else text)
    assert llm.call_count == 1
    if content_type == "doc":
        assert [call.args[0] for call in reader.call_args_list] == [content, content]


@pytest.mark.parametrize("kind", ["upload", "ingest"])
def test_report_rejects_invalid_docx_before_queue(local_api, kind):
    client, _, broker, _ = local_api
    meta = dict(source_type="external", document_type=service.PROFILE_ID, idempotency_key="wrong")
    if kind == "upload":
        reply = client.post("/documents/upload", data=meta, files={"file": ("report.docx", b"not Word", "application/octet-stream")})
    else:
        reply = client.post("/documents/ingest", json={**meta, "content_type": "docx",
                            "content_base64": base64.b64encode(b"not Word").decode()})
    assert reply.status_code == 400
    broker.assert_not_called()


@pytest.mark.parametrize(("status", "quote", "expected"), [
    ("none_declared", "Имущество не выявлено", "none_declared"),
    ("none_declared", None, "partial"),
    ("none_declared", "—", "partial"),
    ("not_found", None, "not_found"),
    ("unreadable", "Сведения об имуществе", "unreadable"),
])
def test_inventory_status_distinguishes_absence_from_unreadable(status, quote, expected):
    document = model_report()
    document["property_inventory"] = dict(status=status, source=src(1, quote) if quote else None, rows=[])
    report = FinancialManagerReport.model_validate(document)
    fields = service.build_fields(report, 2, load_profile(service.PROFILE_ID))
    assert fields["property_inventory"]["value"]["status"] == expected
    assert ("validation_issue" in fields["property_inventory"]) == (expected != "none_declared")


def test_invalid_source_amount_and_unreadable_cells_are_not_zero():
    document = model_report()
    payment = document["current_payments"]["rows"][-1]
    payment["unpaid_balance"] = fact(source=src(2, "…"), reason="unreadable")
    payment["paid_amount"]["source"]["quote"] = "7 608,38"
    document["property_sales"]["rows"][0]["contract_price"]["source"]["page"] = 3
    document["debtor_inn"] = fact("012345678901", src(1, "ИНН управляющего 012345678902"))
    fields = service.build_fields(FinancialManagerReport.model_validate(document), 2, load_profile(service.PROFILE_ID))
    pay = fields["current_payments"]["value"]
    assert pay["rows"][-1]["null_reasons"] == {
        "expense_category": "not_applicable", "obligation_amount": "not_stated",
        "paid_amount": "unsupported_source", "unpaid_balance": "unreadable",
    }
    assert pay["rows"][-1]["unpaid_balance"] is None and pay["rows"][-1]["paid_amount"] is None
    assert pay["rows"][1]["paid_amount"] == "0.00"
    assert pay["status"] == "partial"
    assert fields["property_sales"]["value"]["rows"][0]["contract_price"] is None
    assert fields["debtor_inn"]["value"] is None


def payment_with_wrong_amounts():
    document = model_report()
    payment = document["current_payments"]["rows"][-1]
    payment["paid_amount"]["source"]["quote"] = "7 608,38"
    payment["unpaid_balance"].update(value=None, reason="unreadable")
    payment["unpaid_balance"]["source"]["quote"] = "…"
    return document


def test_uncertain_money_is_recovered_through_api_without_replacing_other_cells(local_api, monkeypatch, field_judge):
    client, worker, _, webhook = local_api
    field_judge.score = .95
    document = payment_with_wrong_amounts()
    table = document["current_payments"]["source"]["table"]
    calls = []

    def gateway(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return SimpleNamespace(parsed=document)
        assert kwargs["task_name"] == "financial_manager_report_money_retry"
        _, targets_json, text = kwargs["user_content"].split("\n", 2)
        assert "NATIVE PAGE 1" in text and "[Страница 2]" in text
        assert kwargs["image_parts"] is None
        targets = json.loads(targets_json)
        assert {(target["section"], target["field"]) for target in targets} == {
            ("current_payments", "unpaid_balance"),
        }
        answers = {
            "paid_amount": cell("25100.00", "25 100,00", 2, table, "Итого", "Сумма погашения"),
            "unpaid_balance": cell("7608.38", "7 608,38", 2, table, "Итого", "Непогашенный остаток"),
        }
        return SimpleNamespace(parsed={"cells": [
            {"target_id": target["target_id"], "fact": answers[target["field"]]} for target in targets
        ] + [{"target_id": 999, "fact": answers["paid_amount"]}]})

    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    response = client.post("/documents/upload", data={
        "source_type": "external", "document_type": service.PROFILE_ID, "idempotency_key": "money-retry",
        "webhook_url": "https://example.invalid/hook",
    }, files={"file": ("report.pdf", pdf_bytes(["native", "native"]), "application/pdf")})
    assert response.status_code == 202
    asyncio.run(worker._process_pipeline_run_impl(response.json()["pipeline_run_id"]))
    result = client.get(f"/documents/{response.json()['document_id']}/result").json()
    assert len(calls) == 2
    assert all(call["models"] == [MODEL] and call["provider"] == "router_ai" for call in calls)
    assert result["fields"] == webhook.await_args.args[1]["fields"]
    assert result["human_review_required"] is False
    payments = result["fields"]["current_payments"]["value"]
    assert payments["status"] == "listed"
    first, second, total = payments["rows"]
    assert first["unpaid_balance"] == second["paid_amount"] == "0.00"
    assert total["paid_amount"] == "25100.00" and total["unpaid_balance"] == "7608.38"
    field_judge.assert_called_once()
    assert field_judge.call_args.kwargs["decisions_state"]["fields"] == {
        "paid_amount": {"row": "current_payments/rows/2", "value": "25100.00", "quote": "7 608,38"}
    }
    assert total["sources"]["paid_amount"]["quote"] == "7 608,38"
    assert total["null_reasons"] == {"expense_category": "not_applicable", "obligation_amount": "not_stated"}


@pytest.mark.parametrize("failure", ["wrong_column", "another_page", "duplicated", "unreadable", "invalid_schema", "gateway"])
def test_money_retry_keeps_original_reasons_when_still_unconfirmed(tmp_path, monkeypatch, failure):
    path = tmp_path / "report.pdf"
    path.write_bytes(pdf_bytes(["native", "native"]))
    document = payment_with_wrong_amounts()
    table = document["current_payments"]["source"]["table"]
    wrong = cell("7608.38", "7 608,38", 2, table, "Итого", "Непогашенный остаток")

    def gateway(**kwargs):
        if kwargs["task_name"].endswith("_fields"):
            return SimpleNamespace(parsed=document)
        targets = json.loads(kwargs["user_content"].splitlines()[1])
        target_ids = {target["field"]: target["target_id"] for target in targets}
        first = {"target_id": target_ids["paid_amount"], "fact": wrong}
        second = {"target_id": target_ids["unpaid_balance"], "fact": wrong}
        if failure == "gateway":
            return None
        if failure == "invalid_schema":
            return SimpleNamespace(parsed={"cells": "invalid"})
        if failure == "another_page":
            second["fact"] = cell("7608.38", "7 608,38", 1, table, "Итого", "Непогашенный остаток")
        elif failure == "duplicated":
            return SimpleNamespace(parsed={"cells": [first, second, second]})
        elif failure == "unreadable":
            second["fact"] = fact(reason="unreadable")
        else:
            second["fact"] = cell("7608.38", "7 608,38", 2, table, "Итого", "Сумма погашения")
        return SimpleNamespace(parsed={"cells": [first, second]})

    mock = Mock(side_effect=gateway)
    monkeypatch.setattr(service, "call_llm_json_with_fallback", mock)
    profile = load_profile(service.PROFILE_ID)
    fields = asyncio.run(service.extract_fields(str(path), profile))
    assert mock.call_count == 2
    assert fields["current_payments"]["value"]["status"] == "partial"
    row = fields["current_payments"]["value"]["rows"][-1]
    assert row["paid_amount"] is None and row["unpaid_balance"] is None
    assert row["null_reasons"]["paid_amount"] == "unsupported_source"
    assert row["null_reasons"]["unpaid_balance"] == "unreadable"
    assert [issue.field_name for issue in service.field_issues(fields, profile)] == ["current_payments"]


def test_money_retry_uses_context_from_the_same_row_in_all_report_sections(tmp_path, monkeypatch):
    path = tmp_path / "report.pdf"
    path.write_bytes(pdf_bytes(["native", "native"]))
    document = model_report()
    missing_by_section = {
        "property_inventory": (1, {"manager_valuation": "300000.00", "appraiser_valuation": "290000.00"}),
        "property_sales": (0, {"contract_price": "273113.00", "paid_amount": "270000.00"}),
        "creditor_register": (0, {"included_amount": "54000.00", "paid_amount": "45000.00"}),
        "current_payments": (0, {"obligation_amount": "25100.00"}),
    }
    expected = {}
    for section, (index, amounts) in missing_by_section.items():
        row = document[section]["rows"][index]
        for field, amount in amounts.items():
            source = row[field]["source"] or dict(row["source"], column="Размер обязательства")
            expected[section, field] = fact(amount, dict(source, quote=amount.replace(".", ",")))
            row[field] = fact(reason="ambiguous")

    def gateway(**kwargs):
        if kwargs["task_name"].endswith("_fields"):
            return SimpleNamespace(parsed=document)
        targets = json.loads(kwargs["user_content"].splitlines()[1])
        assert {(target["section"], target["field"]) for target in targets} == set(expected)
        assert kwargs["image_parts"] is None
        assert "NATIVE PAGE 1" in kwargs["user_content"] and "NATIVE PAGE 2" in kwargs["user_content"]
        answers = []
        for target in targets:
            result = expected[target["section"], target["field"]]
            assert result["source"]["page"] in target["pages"]
            answers.append({"target_id": target["target_id"], "fact": result})
        return SimpleNamespace(parsed={"cells": answers})

    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    profile = load_profile(service.PROFILE_ID)
    fields = asyncio.run(service.extract_fields(str(path), profile))
    for section, (index, amounts) in missing_by_section.items():
        table = fields[section]["value"]
        assert table["status"] == "listed"
        for field, amount in amounts.items():
            assert table["rows"][index][field] == amount


def test_money_without_a_row_anchor_remains_for_review_without_sending_other_pages(tmp_path, monkeypatch):
    path = tmp_path / "report.pdf"
    path.write_bytes(pdf_bytes(["native", "native"]))
    document = model_report()
    item = document["property_inventory"]["rows"][1]
    item["name"] = fact()
    item["manager_valuation"] = fact(reason="unreadable")
    item["appraiser_valuation"] = fact()
    mock = Mock(return_value=SimpleNamespace(parsed=document))
    monkeypatch.setattr(service, "call_llm_json_with_fallback", mock)
    profile = load_profile(service.PROFILE_ID)
    fields = asyncio.run(service.extract_fields(str(path), profile))
    mock.assert_called_once()
    table = fields["property_inventory"]["value"]
    assert table["status"] == "partial"
    assert table["rows"][1]["manager_valuation"] is None
    assert table["rows"][1]["null_reasons"]["manager_valuation"] == "unreadable"


def test_transcription_failure_does_not_drop_text_page_or_structured_data(tmp_path, monkeypatch):
    path = tmp_path / "report.pdf"
    path.write_bytes(pdf_bytes(["native", "scan", "scan"]))
    calls = []

    def gateway(**kwargs):
        calls.append(kwargs["task_name"])
        if kwargs["task_name"].endswith("_fields"):
            return SimpleNamespace(parsed=model_report())
        if calls.count("financial_manager_report_transcription") == 1:
            return SimpleNamespace(parsed={"pages": [{"page": 2, "text": "PART", "status": "partial"}]})
        return SimpleNamespace(parsed={"pages": [
            {"page": 3, "text": None, "status": "unreadable"}, {"page": 2, "text": "PART", "status": "partial"},
        ]})

    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    profile = load_profile(service.PROFILE_ID)
    fields = asyncio.run(service.extract_fields(str(path), profile))
    assert calls.count("financial_manager_report_transcription") == 2
    assert "NATIVE PAGE 1" in fields["_raw_text"] and "[Страница 2]\nPART" in fields["_raw_text"]
    assert "[Страница 3]\n[Текст страницы не получен]" in fields["_raw_text"]
    assert fields["case_number"]["value"] == "А01-42/2026"
    assert fields["report_text_complete"]["value"] is False
    assert [e.field_name for e in service.field_issues(fields, profile)] == ["report_text_complete"]


def test_gateway_failure_leaves_fields_unknown_but_returns_native_text(tmp_path, monkeypatch):
    path = tmp_path / "report.pdf"
    path.write_bytes(pdf_bytes(["native"]))
    gateway = Mock(return_value=None)
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    profile = load_profile(service.PROFILE_ID)
    fields = asyncio.run(service.extract_fields(str(path), profile))
    assert fields["case_number"]["value"] is None and fields["creditor_register"]["value"] is None
    assert fields["report_text_complete"]["value"] is True and "NATIVE PAGE 1" in fields["_raw_text"]
    assert service.field_issues(fields, profile)
    assert gateway.call_count == 3
    assert [call.kwargs["task_name"] for call in gateway.call_args_list] == [
        "financial_manager_report_fields", "financial_manager_report_required_retry", "financial_manager_report_required_retry",
    ]


@pytest.mark.parametrize("initial", ["no_response", "empty_object", "non_object"])
def test_gateway_recovers_required_fields_after_empty_response(tmp_path, monkeypatch, initial):
    path = tmp_path / "report.pdf"
    path.write_bytes(pdf_bytes(["native", "native"]))
    empty = {"no_response": None, "empty_object": SimpleNamespace(parsed={}), "non_object": SimpleNamespace(parsed=[])}
    gateway = Mock(side_effect=[empty[initial], SimpleNamespace(parsed=model_report())])
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    profile = load_profile(service.PROFILE_ID)
    fields = asyncio.run(service.extract_fields(str(path), profile))
    assert gateway.call_count == 2
    assert [call.kwargs["task_name"] for call in gateway.call_args_list] == [
        "financial_manager_report_fields", "financial_manager_report_required_retry",
    ]
    assert requested_fields(gateway.call_args.kwargs) == mandatory_fields(profile)
    assert all(call.kwargs["models"] == [MODEL] for call in gateway.call_args_list)
    assert fields["case_number"]["value"] == "А01-42/2026"
    assert fields["current_payments"]["value"]["status"] == "listed"
    assert not service.field_issues(fields, profile)


@pytest.mark.usefixtures("presence_yes")
def test_missing_required_values_recovered_selectively_through_api(local_api, monkeypatch):
    client, worker, _, webhook = local_api
    full = model_report()
    original = model_report()
    original.pop("case_number")
    original.pop("debtor_inn")
    original.pop("inventory_date")
    original["procedure_type"] = fact()
    original["report_date"] = fact("11.19.2026", src(1, "Дата отчёта 19.11.2026"))
    original["property_inventory"] = dict(status="not_found", source=None, rows=[])
    original["creditor_register"] = dict(status="unreadable", source=None, rows=[])
    original["property_sales"] = dict(status="none_declared", source=src(2, "Продаж не было"), rows=[])
    missing = {"case_number", "procedure_type", "report_date", "property_inventory", "creditor_register"}
    calls = []

    def gateway(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return SimpleNamespace(parsed=original)
        if kwargs["task_name"] == "financial_manager_report_case_retry":
            assert requested_fields(kwargs) == {"case_number"} and not kwargs["image_parts"]
            assert kwargs["models"] == ["deepseek/deepseek-v4.1-flash-1214"]
            return SimpleNamespace(parsed={"case_number": full["case_number"]})
        assert kwargs["task_name"] == "financial_manager_report_required_retry"
        schema = json.loads(kwargs["system_prompt"].rsplit("\nJSON Schema ответа:\n", 1)[1])
        assert set(schema["properties"]) == missing - {"case_number"}
        assert kwargs["models"] == [MODEL] and kwargs["provider"] == "router_ai"
        assert not kwargs["image_parts"] and "NATIVE PAGE 2" in kwargs["user_content"]
        return SimpleNamespace(parsed={
            **{key: full[key] for key in missing},
            "debtor_full_name": fact("Другое имя", src(1, "Другое имя")),
        })

    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    response = client.post("/documents/upload", data={
        "source_type": "external", "document_type": service.PROFILE_ID, "idempotency_key": "required-retry",
        "webhook_url": "https://example.invalid/hook",
    }, files={"file": ("report.pdf", pdf_bytes(["native", "native"]), "application/pdf")})
    assert response.status_code == 202
    asyncio.run(worker._process_pipeline_run_impl(response.json()["pipeline_run_id"]))
    result = client.get(f"/documents/{response.json()['document_id']}/result").json()
    assert len(calls) == 3
    assert result["fields"] == webhook.await_args.args[1]["fields"]
    assert result["human_review_required"] is False
    fields = result["fields"]
    assert fields["case_number"]["value"] == "А01-42/2026"
    assert fields["procedure_type"]["value"] == "РИ"
    assert fields["report_date"]["value"] == "2026-11-19"
    assert fields["property_inventory"]["value"]["status"] == "listed"
    assert fields["creditor_register"]["value"]["status"] == "listed"
    assert fields["property_sales"]["value"]["status"] == "none_declared"
    assert fields["debtor_full_name"]["value"] == full["debtor_full_name"]["value"]
    assert fields["debtor_inn"]["value"] is None


@pytest.mark.parametrize("returned", ["complete", "partial", "gateway", "unsupported"])
def test_selective_required_retry_reports_remaining_gaps(tmp_path, monkeypatch, returned):
    path = tmp_path / "report.pdf"
    path.write_bytes(pdf_bytes(["native", "native"]))
    original = model_report()
    original["debtor_full_name"] = fact(reason="unreadable")
    original.pop("current_payments")
    original["property_sales"] = dict(status="partial", source=None, rows=[])
    if returned == "complete":
        complete = model_report()
        reply = SimpleNamespace(parsed={
            name: complete[name] for name in ("debtor_full_name", "property_sales", "current_payments")
        })
    elif returned == "partial":
        reply = SimpleNamespace(parsed={"property_sales": model_report()["property_sales"]})
    elif returned == "unsupported":
        reply = SimpleNamespace(parsed={"debtor_full_name": fact("Тестов", src(3, "Тестов"))})
    else:
        reply = None
    gateway = Mock(side_effect=[SimpleNamespace(parsed=original), reply, None])
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    profile = load_profile(service.PROFILE_ID)
    fields = asyncio.run(service.extract_fields(str(path), profile))
    assert gateway.call_count == (2 if returned == "complete" else 3)
    assert requested_fields(gateway.call_args_list[1].kwargs) == {"debtor_full_name", "property_sales", "current_payments"}
    assert fields["case_number"]["value"] == "А01-42/2026"
    if returned == "complete":
        assert fields["debtor_full_name"]["value"] == "Тестов Тест Тестович"
        assert fields["current_payments"]["value"]["status"] == "listed"
        assert not service.field_issues(fields, profile)
        return
    assert fields["debtor_full_name"]["value"] is None
    assert fields["debtor_full_name"]["reasoning"] == "Фрагмент или ячейка не читается."
    assert fields["current_payments"]["value"] is None
    expected = {"debtor_full_name", "current_payments"}
    if returned != "partial":
        expected.add("property_sales")
    assert requested_fields(gateway.call_args.kwargs) == expected
    assert {issue.field_name for issue in service.field_issues(fields, profile)} == expected
    assert "NATIVE PAGE 1" in fields["_raw_text"]


def test_blank_page_and_printed_inn_are_preserved(tmp_path, monkeypatch):
    path = tmp_path / "report.pdf"
    path.write_bytes(pdf_bytes(["native", "blank"]))
    document = model_report()
    document["debtor_inn"] = fact("012345678901", src(1, "ИНН должника 012345678901"))
    gateway = Mock(side_effect=[SimpleNamespace(parsed={
        "pages": [{"page": 2, "text": "", "status": "blank"}],
    }), SimpleNamespace(parsed=document)])
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    fields = asyncio.run(service.extract_fields(str(path), load_profile(service.PROFILE_ID)))
    assert fields["report_text_complete"]["value"] is True
    assert fields["_raw_text"].endswith("[Страница 2]\n")
    assert fields["debtor_inn"]["value"] == "012345678901"
    assert fields["debtor_inn"]["evidence"]["page"] == 1


def test_pdf_with_no_readable_pages_is_rejected_before_the_model(tmp_path, monkeypatch):
    path = tmp_path / "protected.pdf"
    with pymupdf.open() as pdf:
        pdf.new_page()
        pdf.save(path, encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw="private", user_pw="private")
    gateway = Mock()
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    with pytest.raises(ValueError, match="доступный для чтения PDF"):
        asyncio.run(service.extract_fields(str(path), load_profile(service.PROFILE_ID)))
    gateway.assert_not_called()


def test_malformed_extraction_response_exhausts_targeted_retries(tmp_path, monkeypatch):
    path = tmp_path / "report.pdf"
    path.write_bytes(pdf_bytes(["native"]))
    gateway = Mock(return_value=SimpleNamespace(parsed={"report_date": "19.11.2026"}))
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    fields = asyncio.run(service.extract_fields(str(path), load_profile(service.PROFILE_ID)))
    assert gateway.call_count == 3
    assert all(call.kwargs["models"] == [MODEL] for call in gateway.call_args_list)
    assert fields["case_number"]["value"] is None and fields["case_number"]["validation_issue"]
    assert fields["report_text_complete"]["value"] is True


def test_profile_with_an_invalid_model_is_rejected_before_processing(monkeypatch):
    profile = dict(load_profile(service.PROFILE_ID), models={"llm_extraction": {
        "provider": "router_ai", "model": " ",
    }})
    gateway = Mock()
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    with pytest.raises(ValueError, match="models.llm_extraction.model"):
        asyncio.run(service.extract_fields("unused.pdf", profile))
    gateway.assert_not_called()


def test_report_uses_configured_model_for_extraction_and_transcription(tmp_path, monkeypatch):
    path = tmp_path / "report.pdf"
    path.write_bytes(pdf_bytes(["native", "scan"]))
    model = "vendor/report-vision"
    profile = dict(load_profile(service.PROFILE_ID), models={"llm_extraction": {
        "provider": "router_ai", "model": model,
    }})
    gateway = Mock(side_effect=[
        SimpleNamespace(parsed={"pages": [{"page": 2, "text": "SCANNED PAGE 2\n" + OTHER_AMOUNTS, "status": "readable"}]}),
        SimpleNamespace(parsed=model_report()),
    ])
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    fields = asyncio.run(service.extract_fields(str(path), profile))
    assert [call.kwargs["models"] for call in gateway.call_args_list] == [[model], [model]]
    assert fields["report_text_complete"]["value"] is True
    assert fields["debtor_full_name"]["value"]


def test_missing_required_value_and_table_source_remain_visible_to_review():
    document = model_report()
    document["report_date"] = fact()
    sale = document["property_sales"]["rows"][0]
    sale["name"]["source"] = src(2, None, table="Реализация имущества")
    sale["contract_price"]["source"]["quote"] = "273.113,00 руб."
    profile = load_profile(service.PROFILE_ID)
    fields = service.build_fields(FinancialManagerReport.model_validate(document), 2, profile)
    date = fields["report_date"]
    assert date["value"] is None and date["validation_issue"] == "В отчёте не указано."
    item = fields["property_sales"]["value"]["rows"][0]
    assert item["name"] is None and item["null_reasons"]["name"] == "unsupported_source"
    assert item["contract_price"] == "273113.00"

    # Older or repaired stored results may lack the explicit per-field issue.
    date.pop("validation_issue")
    issues = {issue.field_name: issue.message for issue in service.field_issues(fields, profile)}
    assert issues["report_date"] == "В отчёте не указано."


def test_transcription_gateway_failure_keeps_failed_page_marker(tmp_path, monkeypatch):
    path = tmp_path / "report.pdf"
    path.write_bytes(pdf_bytes(["native", "scan"]))
    gateway = Mock(side_effect=[None, None, SimpleNamespace(parsed=model_report())])
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    fields = asyncio.run(service.extract_fields(str(path), load_profile(service.PROFILE_ID)))
    assert gateway.call_count == 3
    assert fields["report_text_complete"]["value"] is False
    assert fields["_raw_text"].endswith("[Страница 2]\n[Текст страницы не получен]")
    assert fields["creditor_register"]["value"]["status"] == "listed"


def test_transcription_recovers_page_after_empty_response(tmp_path, monkeypatch):
    path = tmp_path / "report.pdf"
    path.write_bytes(pdf_bytes(["native", "scan"]))
    gateway = Mock(side_effect=[
        None,
        SimpleNamespace(parsed={"pages": [{"page": 2, "text": "SCANNED PAGE 2\n" + OTHER_AMOUNTS, "status": "readable"}]}),
        SimpleNamespace(parsed=model_report()),
    ])
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    profile = load_profile(service.PROFILE_ID)
    fields = asyncio.run(service.extract_fields(str(path), profile))
    assert [call.kwargs["task_name"] for call in gateway.call_args_list] == [
        "financial_manager_report_transcription", "financial_manager_report_transcription",
        "financial_manager_report_fields",
    ]
    assert len(gateway.call_args_list[1].kwargs["image_parts"]) == 1
    assert gateway.call_args.kwargs["image_parts"] is None
    assert "[Страница 2]\nSCANNED PAGE 2" in fields["_raw_text"]
    assert fields["report_text_complete"]["value"] is True
    assert not service.field_issues(fields, profile)


@pytest.mark.parametrize("bad_source", ["contradiction", "fabricated", "partial_number", "wrong_page", "no_quote", "malformed"])
def test_case_number_requires_value_quote_and_matching_page(local_api, monkeypatch, bad_source, field_judge):
    client, worker, _, webhook = local_api
    document = model_report()
    number = document["case_number"]
    number["value"] = "А02-99/2025"
    if bad_source == "fabricated":
        number["source"]["quote"] = "Дело А02-99/2025"
    elif bad_source == "partial_number":
        number["value"] = "А01-42/20"
    elif bad_source == "malformed":
        number.update(value="42", source=src(1, "Дело А01-42/2026"))
    elif bad_source == "wrong_page":
        number.update(value="А01-42/2026", source=src(2, "Дело А01-42/2026"))
    elif bad_source == "no_quote":
        number["source"] = src(1, None, table="Дела", row="1")
    gateway = Mock(return_value=SimpleNamespace(parsed=document))
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    response = client.post("/documents/upload", data={
        "source_type": "external", "document_type": service.PROFILE_ID, "idempotency_key": "source",
        "webhook_url": "https://example.invalid/hook",
    }, files={"file": ("report.pdf", pdf_bytes(["native", "native"]), "application/pdf")})
    assert response.status_code == 202
    asyncio.run(worker._process_pipeline_run_impl(response.json()["pipeline_run_id"]))
    result = client.get(f"/documents/{response.json()['document_id']}/result").json()
    gateway.assert_called_once()
    field_judge.assert_called_once()
    assert field_judge.call_args.kwargs["decisions_state"]["fields"]["case_number"]["value"] == number["value"]
    for payload in (result, webhook.await_args.args[1]):
        assert payload["validation_status"] == "errors" and payload["human_review_required"]
        assert payload["human_review_reason"] == "jev_field_requires_review"
        assert payload["fields"]["case_number"]["value"] == number["value"]
        assert payload["fields"]["report_date"]["value"] == "2026-11-19"
        assert [issue["field_name"] for issue in payload["validation_issues"]] == ["case_number"]
    assert result["validation_issues"] == webhook.await_args.args[1]["validation_issues"]


@pytest.mark.parametrize("field", sorted(mandatory_fields(load_profile(service.PROFILE_ID))))
@pytest.mark.parametrize("recovered_at", [1, 2, None])
def test_retry_budget_and_selective_recovery(monkeypatch, field, recovered_at):
    complete = model_report(page=1)
    original = {key: value for key, value in complete.items() if key != field}
    calls = []

    def gateway(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return SimpleNamespace(parsed=original)
        assert requested_fields(kwargs) == {field}
        assert REPORT_HEADER in kwargs["user_content"] and not kwargs["image_parts"]
        if len(calls) - 1 == recovered_at:
            return SimpleNamespace(parsed={**dict.fromkeys(original), field: complete[field]})
        return None

    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    profile = load_profile(service.PROFILE_ID)
    result = asyncio.run(service.extract_fields("report.txt", profile, source_text=REPORT_TEXT))
    assert len(calls) == 1 + (recovered_at or 2)
    assert [i.field_name for i in service.field_issues(result, profile)] == ([] if recovered_at else [field])
    expected = service.build_fields(FinancialManagerReport.model_validate(complete), 1, profile)
    for name in mandatory_fields(profile):
        if name == field and not recovered_at:
            assert result[name]["value"] is None
        else:
            assert result[name] == expected[name]


def test_retry_narrows_and_keeps_recovered_sources(monkeypatch):
    complete = model_report(page=1)
    original = dict(complete, case_number=fact("А99-1/2025", src(1, "Дело А01-42/2026")), report_date=fact())
    gateway = Mock(side_effect=[
        SimpleNamespace(parsed=original),
        SimpleNamespace(parsed={"report_date": complete["report_date"]}),
        SimpleNamespace(parsed={"case_number": fact("A01-42/2026", src(1, "Дело А01-42/2026")),
                                "report_date": fact()}),
    ])
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    profile = load_profile(service.PROFILE_ID)
    fields = asyncio.run(service.extract_fields("report.txt", profile, source_text=REPORT_TEXT))
    assert [requested_fields(c.kwargs) for c in gateway.call_args_list[1:]] == [
        {"report_date"}, {"case_number"},
    ]
    assert fields["case_number"]["value"] == "A01-42/2026"
    assert fields["report_date"]["evidence"]["quote"] == "Дата отчёта 19.11.2026"
    assert not service.field_issues(fields, profile)


@pytest.mark.parametrize("name,wrong", [
    ("report_date", "2025-11-19"), ("debtor_full_name", "Другой Должник"), ("procedure_type", "РД"),
    ("report_date", "invented_quote"),
])
def test_header_value_must_match_its_quote(monkeypatch, name, wrong):
    original = model_report(page=1)
    if wrong == "invented_quote":
        original[name]["source"]["quote"] = "Документ выдан 19.11.2026"
    else:
        original[name]["value"] = wrong
    gateway = Mock(side_effect=[SimpleNamespace(parsed=original), SimpleNamespace(parsed=model_report(page=1))])
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    fields = asyncio.run(service.extract_fields("report.txt", load_profile(service.PROFILE_ID), source_text=REPORT_HEADER))
    assert gateway.call_count == 2 and requested_fields(gateway.call_args.kwargs) == {name}
    assert fields[name]["value"] == model_report()[name]["value"]


@pytest.mark.parametrize("bad", ["wrong_column", "wrong_row", "conflict", "no_anchor", "unknown_column"])
def test_retry_never_moves_money_to_another_object_or_column(monkeypatch, bad):
    report = model_report(page=1)
    car = report["property_inventory"]["rows"][1]
    answer = car["manager_valuation"]
    if bad == "wrong_column":
        answer = car["appraiser_valuation"]
    elif bad == "wrong_row":
        answer["source"]["row"] = "1"
    elif bad == "unknown_column":
        answer["source"]["column"] = "Столбец 9"
    elif bad == "no_anchor":
        car["name"] = fact()
        car["appraiser_valuation"] = fact()
    car["manager_valuation"] = fact(reason="ambiguous")
    if bad == "conflict":
        answer["source"]["row"] = "1"
        car["manager_valuation"]["source"] = dict(answer["source"])
    replies = []
    def gateway(**request):
        replies.append(request)
        if request["task_name"].endswith("_fields"):
            return SimpleNamespace(parsed=report)
        return SimpleNamespace(parsed={"cells": [{"target_id": 1, "fact": answer}]})
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    fields = asyncio.run(service.extract_fields(
        "report.txt", load_profile(service.PROFILE_ID), source_text=REPORT_HEADER + "\n300 000,00\t290 000,00"))
    table = fields["property_inventory"]
    assert table["value"]["rows"][1]["manager_valuation"] is None
    assert table["value"]["status"] == "partial" and table["validation_issue"]
    if bad == "no_anchor":
        assert len(replies) == 1


@pytest.mark.parametrize("kind", ["missing", "malformed", "duplicate", "foreign", "failed", "partial"])
def test_transcription_retries_only_unread_pages_and_keeps_good_ones(tmp_path, monkeypatch, kind):
    path = tmp_path / "report.pdf"
    path.write_bytes(pdf_bytes(["native", "scan", "scan"]))
    good = {"page": 2, "status": "readable", "text": "READ PAGE 2"}
    third = {"page": 3, "status": "readable", "text": "READ PAGE 3"}
    extra = {
        "missing": [], "malformed": [dict(third, status="invalid")], "duplicate": [third, third],
        "foreign": [dict(third, page=1)], "failed": [], "partial": [dict(third, status="partial")],
    }
    complete = kind not in {"failed", "partial"}
    gateway = Mock(side_effect=[
        SimpleNamespace(parsed={"pages": [good, *extra[kind]]}),
        SimpleNamespace(parsed={"pages": [third]}) if complete else None,
        SimpleNamespace(parsed=model_report()),
    ])
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    fields = asyncio.run(service.extract_fields(str(path), load_profile(service.PROFILE_ID)))
    first, retry, extract = [c.kwargs for c in gateway.call_args_list]
    assert len(first["image_parts"]) == 2 and retry["image_parts"] == [first["image_parts"][1]]
    assert retry["user_content"].endswith(": 3.") and extract["image_parts"] is None
    assert "READ PAGE 2" in extract["user_content"] and "READ PAGE 2" in fields["_raw_text"]
    assert fields["report_text_complete"]["value"] is complete
    if not complete:
        assert fields["report_text_complete"]["validation_issue"].endswith(": 3.")
    if kind == "partial" or complete:
        assert "READ PAGE 3" in fields["_raw_text"]


def test_scan_retains_fields_when_page_reply_is_incomplete(tmp_path, monkeypatch):
    path = tmp_path / "scan.pdf"
    path.write_bytes(pdf_bytes(["scan", "scan"]))
    first = {"page": 1, "status": "readable", "text": REPORT_TEXT}
    gateway = Mock(side_effect=[SimpleNamespace(parsed={**model_report(), "pages": [first]}), None])
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    fields = asyncio.run(service.extract_fields(str(path), load_profile(service.PROFILE_ID)))
    primary, retry = [c.kwargs for c in gateway.call_args_list]
    assert {"case_number", "pages"} <= requested_fields(primary)
    assert requested_fields(retry) == {"pages"} and retry["user_content"].endswith(": 2.")
    assert fields["case_number"]["value"] == "А01-42/2026"
    assert REPORT_HEADER in fields["_raw_text"] and fields["report_text_complete"]["value"] is False
    assert fields["report_text_complete"]["validation_issue"].endswith(": 2.")


@pytest.mark.parametrize("recovery", ["first", "second", "exhausted"])
def test_empty_scan_shares_two_retries_for_text_and_required_fields(tmp_path, monkeypatch, recovery):
    path = tmp_path / "scan.pdf"
    path.write_bytes(pdf_bytes(["scan"]))
    profile = load_profile(service.PROFILE_ID)
    good = SimpleNamespace(parsed={**model_report(page=1), "pages": [
        {"page": 1, "status": "readable", "text": REPORT_TEXT},
    ]})
    gateway = Mock(side_effect=[None, good if recovery == "first" else None, good if recovery == "second" else None])
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    fields = asyncio.run(service.extract_fields(str(path), profile))
    assert gateway.call_count == (2 if recovery == "first" else 3)
    for call in gateway.call_args_list[1:]:
        assert requested_fields(call.kwargs) == mandatory_fields(profile) | {"pages"}
        assert len(call.kwargs["image_parts"]) == 1
    assert fields["report_text_complete"]["value"] is (recovery != "exhausted")
    assert fields["case_number"]["value"] == (None if recovery == "exhausted" else "А01-42/2026")
    assert bool(service.field_issues(fields, profile)) is (recovery == "exhausted")


def test_partially_searchable_page_survives_failed_transcription(tmp_path, monkeypatch):
    path = tmp_path / "mixed.pdf"
    path.write_bytes(pdf_bytes(["native", "mixed_layer"]))
    gateway = Mock(side_effect=[None, None, SimpleNamespace(parsed=model_report())])
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    fields = asyncio.run(service.extract_fields(str(path), load_profile(service.PROFILE_ID)))
    assert "Searchable caption" in fields["_raw_text"] and "Searchable caption" in gateway.call_args.kwargs["user_content"]
    assert fields["report_text_complete"]["validation_issue"].endswith(": 2.")


@pytest.mark.parametrize("bad", ["primary_column", "unprinted_amount", "number_fragment"])
def test_contradictory_column_or_invented_retry_quote_is_unconfirmed(monkeypatch, bad):
    report = model_report(page=1)
    car = report["property_inventory"]["rows"][1]
    answer = car["manager_valuation"]
    car["manager_valuation"] = car["appraiser_valuation"] if bad == "primary_column" else fact(reason="ambiguous")
    text = REPORT_HEADER + "\n290 000,00" + ("\n1300 000,00" if bad == "number_fragment" else "")
    gateway = Mock(side_effect=[SimpleNamespace(parsed=report), SimpleNamespace(parsed={
        "cells": [{"target_id": 1, "fact": answer}],
    })])
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    fields = asyncio.run(service.extract_fields("report.txt", load_profile(service.PROFILE_ID), source_text=text))
    table = fields["property_inventory"]
    assert table["value"]["rows"][1]["manager_valuation"] is None
    assert table["value"]["rows"][1]["appraiser_valuation"] == "290000.00"
    assert table["value"]["status"] == "partial" and table["validation_issue"]


def test_case_number_is_checked_at_the_exact_quote(monkeypatch):
    report = model_report(page=1)
    gateway = Mock(return_value=SimpleNamespace(parsed=report))
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    text = REPORT_HEADER.replace("42/2026", "42/2026-1") + "\nСсылка на А01-42/2026"
    fields = asyncio.run(service.extract_fields("report.txt", load_profile(service.PROFILE_ID), source_text=text))
    assert fields["case_number"]["value"] is None and fields["case_number"]["validation_issue"]
    assert gateway.call_count == 3


@pytest.mark.parametrize("reason", ["ambiguous_row", "invalid_page"])
def test_money_target_requires_consistent_row_and_page(monkeypatch, reason):
    report = model_report(page=1)
    car = report["property_inventory"]["rows"][1]
    if reason == "ambiguous_row":
        car["appraiser_valuation"]["source"]["row"] = "1"
        car["manager_valuation"] = fact(reason="ambiguous")
        path, options = "report.txt", {"source_text": REPORT_HEADER}
    else:
        car["manager_valuation"].update(value=None, reason="ambiguous")
        car["manager_valuation"]["source"]["page"] = 2
        path, options = "report.pdf", {}
        monkeypatch.setattr(service, "read_pdf", lambda _: [
            service.ReportPage(1, REPORT_HEADER, None), service.ReportPage(2, "300 000,00", None)])
    gateway = Mock(return_value=SimpleNamespace(parsed=report))
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    fields = asyncio.run(service.extract_fields(path, load_profile(service.PROFILE_ID), **options))
    assert gateway.call_count == 1
    assert fields["property_inventory"]["value"]["rows"][1]["manager_valuation"] is None
    assert fields["property_inventory"]["value"]["status"] == "partial"


@pytest.mark.parametrize("mode", ["partial", "recovered"])
def test_mixed_layer_preserves_partial_text_and_recovers_if_possible(tmp_path, monkeypatch, mode):
    path = tmp_path / "report.pdf"
    path.write_bytes(pdf_bytes(["native", "mixed_layer"]))
    part = {"page": 2, "text": "CHUNK", "status": "partial"}
    retry = dict(part, text="CHUNK complete", status="readable") if mode == "recovered" else dict(part, text="", status="blank")
    gateway = Mock(side_effect=[
        SimpleNamespace(parsed={"pages": [part]}), SimpleNamespace(parsed={"pages": [retry]}),
        SimpleNamespace(parsed=model_report()),
    ])
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    fields = asyncio.run(service.extract_fields(str(path), load_profile(service.PROFILE_ID)))
    assert fields["report_text_complete"]["value"] is (mode == "recovered")
    assert fields["_raw_text"].count("CHUNK") == 1
    assert ("CHUNK complete" if mode == "recovered" else "Searchable caption") in fields["_raw_text"]


def test_empty_input_and_absent_historical_report(monkeypatch):
    gateway = Mock()
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    profile = load_profile(service.PROFILE_ID)
    with pytest.raises(ValueError, match="читаемого текста"):
        asyncio.run(service.extract_fields("file.txt", profile, source_text="  "))
    gateway.assert_not_called()
    fields = service.build_fields(None, 1, profile)
    for name in mandatory_fields(profile):
        assert fields[name]["value"] is None and fields[name]["validation_issue"]


@pytest.mark.parametrize("printed", [
    "1 300 000,00", "1\u00a0300 000,00", "1\u202f300 000,00", "-300 000,00", "− 300 000,00", "300 000,001",
], ids=["grouped", "nbsp", "narrow", "negative", "minus", "more_digits"])
def test_money_retry_requires_an_entire_signed_token(monkeypatch, printed):
    report = model_report(page=1)
    car = report["property_inventory"]["rows"][1]
    answer = car["manager_valuation"]
    car["manager_valuation"] = fact(reason="unreadable")
    gateway = Mock(side_effect=[SimpleNamespace(parsed=report), SimpleNamespace(parsed={
        "cells": [{"target_id": 1, "fact": answer}],
    })])
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    profile = load_profile(service.PROFILE_ID)
    text = "\n".join((REPORT_HEADER, REGISTER_AMOUNTS, OTHER_AMOUNTS, "290 000,00", printed))
    fields = asyncio.run(service.extract_fields("report.txt", profile, source_text=text))
    assert gateway.call_count == 2
    table = fields["property_inventory"]["value"]
    assert table["rows"][1]["manager_valuation"] is None
    assert table["status"] == "partial"
    assert [issue.field_name for issue in service.field_issues(fields, profile)] == ["property_inventory"]


@pytest.mark.parametrize("axis", ["table", "row"])
def test_primary_money_cannot_conflict_with_its_object(monkeypatch, axis):
    report = model_report(page=1)
    car = report["property_inventory"]["rows"][1]
    car["manager_valuation"]["source"][axis] = "1" if axis == "row" else "Продажи"
    gateway = Mock(return_value=SimpleNamespace(parsed=report))
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    fields = asyncio.run(service.extract_fields(
        "report.txt", load_profile(service.PROFILE_ID), source_text=REPORT_HEADER + "\n1\t300 000,00\t290 000,00"))
    table = fields["property_inventory"]["value"]
    assert table["rows"][1]["manager_valuation"] is None
    assert table["rows"][1]["appraiser_valuation"] == "290000.00"
    assert table["status"] == "partial" and fields["property_inventory"]["validation_issue"]


@pytest.mark.parametrize("printed", ["1\t300 000,00", "1\n300 000,00", "2\t−300 000,00"])
def test_retry_preserves_cell_boundaries_and_sign(monkeypatch, printed):
    report = model_report(page=1)
    car = report["property_inventory"]["rows"][1]
    answer = car["manager_valuation"]
    if "−" in printed:
        answer["value"] = "-300000.00"
        answer["source"]["quote"] = "−300 000,00"
    car["manager_valuation"] = fact(reason="ambiguous")
    gateway = Mock(side_effect=[SimpleNamespace(parsed=report), SimpleNamespace(parsed={
        "cells": [{"target_id": 1, "fact": answer}],
    })])
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    fields = asyncio.run(service.extract_fields(
        "report.txt", load_profile(service.PROFILE_ID), source_text=REPORT_HEADER + "\n290 000,00\n" + printed))
    assert gateway.call_count == 2
    table = fields["property_inventory"]["value"]
    assert table["status"] == "listed" and table["rows"][1]["manager_valuation"] == answer["value"]


@pytest.mark.parametrize("reply", ["OTHER FRAGMENT", "RECOVERED " + REPORT_TEXT, "OTHER [неразборчиво]"],
                         ids=["conflict", "recovered", "partial"])
def test_scan_does_not_overwrite_partial_evidence(tmp_path, monkeypatch, reply):
    path = tmp_path / "scan.pdf"
    path.write_bytes(pdf_bytes(["scan"]))
    header = {"page": 1, "status": "partial", "text": REPORT_HEADER + " [неразборчиво]"}
    recovered = REPORT_HEADER in reply
    retry = dict(header, status="partial" if "неразборчиво" in reply else "readable", text=reply)
    gateway = Mock(side_effect=[
        SimpleNamespace(parsed={**model_report(page=1), "pages": [header]}),
        SimpleNamespace(parsed={"pages": [retry]}),
    ])
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    profile = load_profile(service.PROFILE_ID)
    fields = asyncio.run(service.extract_fields(str(path), profile))
    assert gateway.call_count == 2 and requested_fields(gateway.call_args.kwargs) == {"pages"}
    assert fields["_raw_text"].count(REPORT_HEADER) == 1
    assert "OTHER" not in fields["_raw_text"]
    assert fields["case_number"]["value"] == "А01-42/2026"
    assert fields["case_number"]["evidence"]["quote"] == "Дело А01-42/2026"
    assert fields["report_text_complete"]["value"] is recovered
    expected = [] if recovered else ["report_text_complete"]
    assert [issue.field_name for issue in service.field_issues(fields, profile)] == expected


@pytest.mark.parametrize("recovered", [True, False])
def test_report_date_cannot_begin_inside_another_day(monkeypatch, recovered):
    document = model_report(page=1)
    document["report_date"] = fact("2026-11-09", src(1, "9.11.2026"))
    gateway = Mock(side_effect=[
        SimpleNamespace(parsed=document), SimpleNamespace(parsed=model_report(page=1)) if recovered else None, None,
    ])
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    fields = asyncio.run(service.extract_fields("report.txt", load_profile(service.PROFILE_ID), source_text=REPORT_HEADER))
    assert gateway.call_count == (2 if recovered else 3)
    assert requested_fields(gateway.call_args.kwargs) == {"report_date"}
    assert fields["report_date"]["value"] == ("2026-11-19" if recovered else None)
    assert ("validation_issue" in fields["report_date"]) is not recovered


@pytest.mark.parametrize("name", ["property_inventory", "property_sales", "creditor_register", "current_payments"])
def test_a_heading_is_not_evidence_for_no_rows(monkeypatch, name):
    report = model_report(page=1)
    source = report[name]["source"]
    report[name] = dict(status="none_declared", source=source, rows=[])
    gateway = Mock(return_value=SimpleNamespace(parsed=report))
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    profile = load_profile(service.PROFILE_ID)
    text = REPORT_TEXT + "\n" + source["quote"] + "\nИтого\t75 000,00"
    fields = asyncio.run(service.extract_fields("report.txt", profile, source_text=text))
    assert [requested_fields(call.kwargs) for call in gateway.call_args_list[1:]] == [{name}] * 2
    assert fields[name]["value"]["status"] == "partial"
    assert [issue.field_name for issue in service.field_issues(fields, profile)] == [name]


@pytest.mark.parametrize("stage", ["first", "retry"])
@pytest.mark.parametrize("problem", [
    "missing_column", "unknown_column", "adjacent", "absent_column", "empty", "wrong_object",
    "amounts_only", "amounts_only_valid", "spaces", "pipes", "pledge", "mixed", "gap",
    "correct", "equal", "reordered",
])
def test_valuation_must_come_from_printed_row_and_column(monkeypatch, stage, problem):
    report = model_report(page=1)
    car = report["property_inventory"]["rows"][1]
    manager = car["manager_valuation"]
    if problem not in {"correct", "reordered", "amounts_only_valid"}:
        manager["value"] = "290000.00"
        manager["source"]["quote"] = "290 000,00"
    if problem == "missing_column":
        manager["source"]["column"] = None
    if problem == "unknown_column":
        manager["source"]["column"] = "Столбец 9"
    if stage == "retry":
        car["manager_valuation"] = fact(reason="ambiguous")
    header = "№\tИмущество\tОценка управляющего\tОценка оценщика"
    price = {"empty": "—", "equal": "290 000,00"}.get(problem, "300 000,00")
    row = f"2\tАвтомобиль\t{price}\t290 000,00"
    if problem == "gap":
        header += "\n\n  "
    if problem in {"spaces", "pipes"}:
        row = row.replace("300 000,00", "300  000,00")
        if problem == "pipes":
            row, header = row.replace("\t", " | "), header.replace("\t", " | ")
    if problem == "pledge":
        header += "\tДоговор залога"
        row += "\t№ 7"
    if problem == "mixed":
        header += "\tСумма включённых требований"
        row += "\t140 000,00"
    if problem == "wrong_object":
        row = "1\tКвартира\t290 000,00\t—\n" + row
    if problem == "adjacent":
        header = "Имущество\tОценка управляющего\tОценка оценщика"
        row = row.replace("2\t", "2 ")
    if problem in {"amounts_only", "amounts_only_valid"}:
        header = "Оценка управляющего\tОценка оценщика"
        row = "300 000,00\t290 000,00"
    if problem == "absent_column":
        header = "№\tИмущество\tОценка оценщика"
        row = "2\tАвтомобиль\t290 000,00"
    if problem == "reordered":
        header = "Имущество\tОценка оценщика\tОценка управляющего"
        row = "Автомобиль\t290 000,00\t300 000,00"
    text = REPORT_HEADER + "\n" + header + "\n" + row
    gateway = Mock(side_effect=[SimpleNamespace(parsed=report), SimpleNamespace(parsed={
        "cells": [{"target_id": 1, "fact": manager}],
    })])
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    profile = load_profile(service.PROFILE_ID)
    fields = asyncio.run(service.extract_fields("report.txt", profile, source_text=text))
    table = fields["property_inventory"]["value"]
    result = table["rows"][1]
    assert result["appraiser_valuation"] == "290000.00"
    if stage == "retry":
        assert gateway.call_count == 2
    if problem in {"correct", "equal", "reordered", "amounts_only_valid"}:
        assert result["manager_valuation"] == manager["value"]
        assert table["status"] == "listed" and not fields["property_inventory"].get("validation_issue")
    else:
        assert result["manager_valuation"] is None
        assert result["null_reasons"]["manager_valuation"] in {"unsupported_source", "ambiguous"}
        assert table["status"] == "partial" and fields["property_inventory"]["validation_issue"]


@pytest.mark.parametrize("line", [
    "1\tКвартира\t300 000,00\t290 000,00",
    "2\tКвартира\t300 000,00\t290 000,00",
    "3\tАвтомобиль\t300 000,00\t290 000,00",
], ids=["unrelated", "name", "number"])
def test_valuation_rejects_another_object_even_when_prices_are_printed(monkeypatch, line):
    report = model_report(page=1)
    gateway = Mock(return_value=SimpleNamespace(parsed=report))
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    text = (REPORT_HEADER + "\nСведения\tОценки\n№\tИмущество\tОценка управляющего\tОценка оценщика\n" + line)
    profile = load_profile(service.PROFILE_ID)
    fields = asyncio.run(service.extract_fields("report.txt", profile, source_text=text))
    table = fields["property_inventory"]["value"]
    assert table["rows"][1]["manager_valuation"] is table["rows"][1]["appraiser_valuation"] is None
    assert table["status"] == "partial" and fields["property_inventory"]["validation_issue"]


@pytest.mark.parametrize("swapped", [True, False])
def test_printed_sales_row_preserves_the_contract_and_payment_columns(monkeypatch, swapped):
    report = model_report(page=1)
    if swapped:
        sale = report["property_sales"]["rows"][0]
        sale["contract_price"].update(value="270000.00")
        sale["contract_price"]["source"]["quote"] = "270 000,00"
    gateway = Mock(return_value=SimpleNamespace(parsed=report))
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    text = (REPORT_TEXT + "\n№\tИмущество\tСтоимость имущества по договору\tОплачено\n"
            "1\tАвтомобиль\t273 113,00\t270 000,00")
    profile = load_profile(service.PROFILE_ID)
    fields = asyncio.run(service.extract_fields("report.txt", profile, source_text=text))
    table = fields["property_sales"]["value"]
    assert table["rows"][0]["contract_price"] == (None if swapped else "273113.00")
    assert table["rows"][0]["paid_amount"] == "270000.00"
    assert table["status"] == ("partial" if swapped else "listed")
    assert [issue.field_name for issue in service.field_issues(fields, profile)] == (["property_sales"] if swapped else [])


@pytest.mark.parametrize(("name", "quote"), [
    ("property_inventory", "Имущество не выявлено."),
    ("property_sales", "Продаж нет."),
    ("creditor_register", "Требования кредиторов отсутствуют."),
    ("current_payments", "Текущих платежей нет."),
], ids=["inventory", "sales", "register", "payments"])
@pytest.mark.parametrize("matched", [False, True])
def test_empty_declaration_is_bound_to_the_right_section(monkeypatch, name, quote, matched):
    report = model_report(page=1)
    if not matched:
        quote = "Имущество не выявлено." if name == "property_sales" else "Продаж нет."
    report[name] = dict(status="none_declared", source=src(1, quote), rows=[])
    gateway = Mock(return_value=SimpleNamespace(parsed=report))
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    profile = load_profile(service.PROFILE_ID)
    fields = asyncio.run(service.extract_fields("report.txt", profile, source_text=REPORT_TEXT + "\n" + quote))
    assert [requested_fields(call.kwargs) for call in gateway.call_args_list[1:]] == ([] if matched else [{name}] * 2)
    assert fields[name]["value"]["status"] == ("none_declared" if matched else "partial")
    assert [issue.field_name for issue in service.field_issues(fields, profile)] == ([] if matched else [name])


def test_register_preserves_distinct_claims_of_the_same_creditor(monkeypatch):
    report = model_report(page=1)
    register = report["creditor_register"]
    register["rows"] = register["rows"][1:3]
    gateway = Mock(return_value=SimpleNamespace(parsed=report))
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    text = (REPORT_TEXT + "\nКредитор\tВид требования\tСумма включённых требований\tСумма погашённых требований\n"
            "Тарасенко\tОсновной долг\t1977,00\t0,00\nТарасенко\tЗа реестром\t11905,45\t0,00")
    profile = load_profile(service.PROFILE_ID)
    fields = asyncio.run(service.extract_fields("report.txt", profile, source_text=text))
    table = fields["creditor_register"]["value"]
    assert table["status"] == "listed" and not service.field_issues(fields, profile)
    assert [(r["included_amount"], r["paid_amount"], r["outside_register"]) for r in table["rows"]] == [
        ("1977.00", "0.00", False), ("11905.45", "0.00", True),
    ]


def test_sales_with_identical_names_are_separated_by_row_number(monkeypatch):
    report = model_report(page=1)
    sales = report["property_sales"]
    table = sales["source"]["table"]
    sales["rows"][1].update(
        name=cell("Автомобиль", "Автомобиль", 1, table, "2", "Имущество"),
        contract_price=cell("500000.00", "500 000,00", 1, table, "2", "Стоимость имущества по договору"),
        paid_amount=cell("400000.00", "400 000,00", 1, table, "2", "Оплачено"),
    )
    gateway = Mock(return_value=SimpleNamespace(parsed=report))
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    text = (REPORT_TEXT + "\n№\tИмущество\tСтоимость имущества по договору\tОплачено\n"
            "1\tАвтомобиль\t273 113,00\t270 000,00\n2\tАвтомобиль\t500 000,00\t400 000,00")
    profile = load_profile(service.PROFILE_ID)
    fields = asyncio.run(service.extract_fields("report.txt", profile, source_text=text))
    result = fields["property_sales"]["value"]
    assert result["status"] == "listed" and not service.field_issues(fields, profile)
    assert [(r["contract_price"], r["paid_amount"]) for r in result["rows"]] == [
        ("273113.00", "270000.00"), ("500000.00", "400000.00"),
    ]


@pytest.mark.parametrize("wrong", ["adjacent", "unknown"])
def test_correct_retry_can_replace_a_rejected_column(monkeypatch, wrong):
    report = model_report(page=1)
    car = report["property_inventory"]["rows"][1]
    answer = car["manager_valuation"]
    car["manager_valuation"] = dict(car["appraiser_valuation"])
    if wrong == "unknown":
        car["manager_valuation"]["source"] = dict(answer["source"], column="Колонка 5")
    text = REPORT_TEXT.replace(INVENTORY_AMOUNTS, (
        "№\tИмущество\tОценка управляющего\tОценка оценщика\n2\tАвтомобиль\t300  000,00\t290 000,00"
    ))
    gateway = Mock(side_effect=[SimpleNamespace(parsed=report), SimpleNamespace(parsed={
        "cells": [{"target_id": 1, "fact": answer}],
    })])
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    profile = load_profile(service.PROFILE_ID)
    fields = asyncio.run(service.extract_fields("report.txt", profile, source_text=text))
    assert gateway.call_count == 2 and gateway.call_args.kwargs["task_name"].endswith("_money_retry")
    table = fields["property_inventory"]["value"]
    result = table["rows"][1]
    assert result["manager_valuation"] == "300000.00" and result["appraiser_valuation"] == "290000.00"
    assert result["sources"]["manager_valuation"] == answer["source"]
    assert table["status"] == "listed" and not service.field_issues(fields, profile)


@pytest.mark.parametrize(("mode", "section_name"), [
    *((mode, section) for mode in ("recovered", "exhausted", "partial")
      for section in ("property_inventory", "property_sales", "creditor_register", "current_payments")),
    ("unprinted", "property_inventory"),
])
def test_empty_row_is_not_a_confirmed_section(local_api, monkeypatch, section_name, mode, field_judge):
    client, worker, _, webhook = local_api
    document = model_report()
    original = document.pop(section_name)
    empty = {k: fact() if isinstance(v, dict) and "value" in v else v for k, v in original["rows"][0].items()}
    if mode == "unprinted":
        template = original["rows"][1]["manager_valuation"]["source"]
        empty["manager_valuation"] = fact("999999.00", dict(template, quote="999 999,00"))

    incomplete = dict(status="listed", source=None, rows=[empty])
    if mode == "partial":
        incomplete["rows"].insert(0, original["rows"][0])
    if mode not in {"recovered", "unprinted"}:
        document[section_name] = incomplete
    gateway = Mock(side_effect=[
        SimpleNamespace(parsed=document),
        SimpleNamespace(parsed={section_name: incomplete}),
        SimpleNamespace(parsed={section_name: original if mode == "recovered" else incomplete}),
    ])
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    response = client.post("/documents/upload", data={
        "source_type": "external", "document_type": service.PROFILE_ID, "idempotency_key": "empty-row",
        "webhook_url": "https://example.invalid/hook",
    }, files={"file": ("report.pdf", pdf_bytes(["native", "native"]), "application/pdf")})
    assert response.status_code == 202
    asyncio.run(worker._process_pipeline_run_impl(response.json()["pipeline_run_id"]))
    result = client.get(f"/documents/{response.json()['document_id']}/result").json()
    if mode == "unprinted":
        assert gateway.call_count == 2
        field_judge.assert_called_once()
        for data in (result, webhook.await_args.args[1]):
            assert data["fields"][section_name]["value"]["rows"][0]["manager_valuation"] == "999999.00"
            assert data["human_review_required"]
            assert [i["field_name"] for i in data["validation_issues"]] == [section_name + "/rows/0/manager_valuation"]
        return
    assert [requested_fields(call.kwargs) for call in gateway.call_args_list[1:]] == (
        [] if mode == "partial" else [{section_name}] * 2
    )
    webhook.assert_awaited_once()
    for payload in (result, webhook.await_args.args[1]):
        assert payload["fields"]["case_number"]["value"] == "А01-42/2026"
        assert payload["fields"]["report_date"]["value"] == "2026-11-19"
        table = payload["fields"][section_name]["value"]
        assert table["status"] == ("listed" if mode == "recovered" else "partial")
        if mode != "exhausted":
            key = "name" if "name" in empty else "creditor_name"
            assert table["rows"][0][key] == original["rows"][0][key]["value"]
        if mode == "recovered":
            assert payload["validation_status"] == "ok" and not payload["human_review_required"]
            assert len(table["rows"]) == len(original["rows"])
        else:
            assert payload["validation_status"] == "errors" and payload["human_review_required"]
            assert payload["human_review_reason"] == service.REVIEW_CODE
            assert [i["field_name"] for i in payload["validation_issues"]] == [section_name]
    assert result["validation_issues"] == webhook.await_args.args[1]["validation_issues"]


@pytest.mark.parametrize("recovered", [True, False])
def test_scan_rechecks_required_fields_after_page_repair(local_api, monkeypatch, recovered, field_judge):
    client, worker, _, webhook = local_api
    partial = REPORT_TEXT.replace("42/2026", "42/2026 [неразборчиво]")
    repaired = REPORT_TEXT.replace("42/2026", "42/2026-1")
    field_judge.score = .8 if recovered else .1
    gateway = Mock(side_effect=[
        SimpleNamespace(parsed={**model_report(page=1), "pages": [{"page": 1, "status": "partial", "text": partial}]}),
        SimpleNamespace(parsed={"pages": [{"page": 1, "status": "readable", "text": repaired}]}),
    ])
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    response = client.post("/documents/upload", data={
        "source_type": "external", "document_type": service.PROFILE_ID, "idempotency_key": "repair-case",
        "webhook_url": "https://example.invalid/hook",
    }, files={"file": ("report.pdf", pdf_bytes(["scan"]), "application/pdf")})
    assert response.status_code == 202
    asyncio.run(worker._process_pipeline_run_impl(response.json()["pipeline_run_id"]))
    result = client.get(f"/documents/{response.json()['document_id']}/result").json()
    assert [requested_fields(call.kwargs) for call in gateway.call_args_list[1:]] == [{"pages"}]
    field_judge.assert_called_once()
    assert repaired in field_judge.call_args.kwargs["decisions_state"]["document"]
    webhook.assert_awaited_once()
    for payload in (result, webhook.await_args.args[1]):
        fields = payload["fields"]
        assert repaired in payload["raw_text"] and fields["report_text_complete"]["value"] is True
        assert fields["report_date"]["value"] == "2026-11-19"
        assert fields["case_number"]["value"] == "А01-42/2026"
        assert payload["human_review_required"] is not recovered
        if recovered:
            assert not payload["validation_issues"]
        else:
            assert [i["field_name"] for i in payload["validation_issues"]] == ["case_number"]
            assert payload["human_review_reason"] == "jev_field_requires_review"
    assert result["validation_issues"] == webhook.await_args.args[1]["validation_issues"]


def test_numbered_scan_transcription_failure_is_visible(local_api, monkeypatch):
    client, worker, _, webhook = local_api
    gateway = Mock(side_effect=[None, None, SimpleNamespace(parsed=model_report())])
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    response = client.post("/documents/upload", data={
        "source_type": "external", "document_type": service.PROFILE_ID, "idempotency_key": "numbered-scan",
        "webhook_url": "https://example.invalid/hook",
    }, files={"file": ("report.pdf", pdf_bytes(["native", "numbered_scan"]), "application/pdf")})
    assert response.status_code == 202
    asyncio.run(worker._process_pipeline_run_impl(response.json()["pipeline_run_id"]))
    result = client.get(f"/documents/{response.json()['document_id']}/result").json()
    assert [requested_fields(call.kwargs) for call in gateway.call_args_list[:2]] == [{"pages"}] * 2
    assert gateway.call_count == 3 and gateway.call_args.kwargs["image_parts"] is None
    webhook.assert_awaited_once()
    for payload in (result, webhook.await_args.args[1]):
        complete = payload["fields"]["report_text_complete"]
        assert complete["value"] is False
        assert payload["human_review_required"] and payload["human_review_reason"] == service.REVIEW_CODE
        assert [i["field_name"] for i in payload["validation_issues"]] == ["report_text_complete"]
        assert "NATIVE PAGE 1" in payload["raw_text"] and "[Страница 2]\n2\n" in payload["raw_text"]
    assert result["validation_issues"] == webhook.await_args.args[1]["validation_issues"]


@pytest.mark.parametrize("confirmation", ["matches", "mismatch", "corrected", "unreadable"])
def test_scan_retains_proposed_value_until_its_page_arrives(tmp_path, monkeypatch, confirmation):
    path = tmp_path / "scan.pdf"
    path.write_bytes(pdf_bytes(["scan"]))
    report = model_report(page=1)
    number = report.pop("case_number")
    if confirmation in {"mismatch", "corrected"}:
        number = fact("А01-85/2026", src(1, "Дело А01-85/2026"))
    final = {"pages": [{"page": 1, "status": "readable", "text": REPORT_TEXT}]}
    if confirmation == "corrected":
        final["case_number"] = model_report(page=1)["case_number"]
    gateway = Mock(side_effect=[
        SimpleNamespace(parsed=report),
        SimpleNamespace(parsed={"case_number": number}),
        SimpleNamespace(parsed=final) if confirmation != "unreadable" else None,
    ])
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    profile = load_profile(service.PROFILE_ID)
    fields = asyncio.run(service.extract_fields(str(path), profile))
    assert gateway.call_count == 3
    assert all({"case_number", "pages"} <= requested_fields(call.kwargs) for call in gateway.call_args_list[1:])
    assert fields["report_text_complete"]["value"] is (confirmation != "unreadable")
    if confirmation in {"matches", "corrected"}:
        assert fields["case_number"]["value"] == "А01-42/2026"
        assert fields["case_number"]["evidence"]["quote"] == "Дело А01-42/2026"
        assert fields["report_date"]["value"] == "2026-11-19"
        assert not service.field_issues(fields, profile)
    else:
        assert fields["case_number"]["value"] is None
        assert "case_number" in {i.field_name for i in service.field_issues(fields, profile)}


@pytest.mark.parametrize(("name", "quote"), [
    ("current_payments", "Текущие платежи погашены, задолженности нет."),
    ("current_payments", "Текущие платежи погашены и задолженности нет."),
    ("property_sales", "Продажи имущества проведены, претензий нет."),
    ("property_inventory", "Имущество есть, залог отсутствует."),
    ("creditor_register", "Требования кредиторов удовлетворены, остатка нет."),
], ids=["balance", "conjunction", "sales", "pledge", "register"])
def test_negation_of_another_fact_does_not_make_section_empty(monkeypatch, name, quote):
    report = model_report(page=1)
    report[name] = dict(status="none_declared", source=src(1, quote), rows=[])
    gateway = Mock(return_value=SimpleNamespace(parsed=report))
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    profile = load_profile(service.PROFILE_ID)
    fields = asyncio.run(service.extract_fields("report.txt", profile, source_text=REPORT_TEXT + "\n" + quote))
    assert [requested_fields(call.kwargs) for call in gateway.call_args_list[1:]] == [{name}] * 2
    assert fields[name]["value"]["status"] == "partial"
    assert [issue.field_name for issue in service.field_issues(fields, profile)] == [name]


@pytest.mark.parametrize(("name", "sentence", "quote"), [
    ("property_inventory", "Имущество должника — автомобиль. Заложенное имущество отсутствует.",
     "имущество отсутствует."),
    ("current_payments", "Оплачена почта. Непогашенные текущие платежи отсутствуют.",
     "текущие платежи отсутствуют."),
    ("property_sales", "Продаж нет за июнь, за май продано имущество.", "Продаж нет"),
    ("creditor_register", "Прочие требования кредиторов отсутствуют.", "требования кредиторов отсутствуют."),
    ("property_inventory", "Имущество должника — автомобиль. Заложенное\nимущество отсутствует.",
     "имущество отсутствует."),
    ("current_payments", "Оплачена почта. Непогашенные\r\nтекущие платежи отсутствуют.",
     "текущие платежи отсутствуют."),
    ("property_sales", "Продаж нет\nза июнь, за май продано имущество.", "Продаж нет"),
    ("property_sales", "В мае 2026\nпродаж нет. В апреле продан автомобиль.", "продаж нет."),
], ids=["pledged", "unpaid", "month", "other", "wrap-pledge", "wrap-unpaid", "wrap-month", "wrap-year"])
def test_empty_declaration_cannot_drop_qualifiers(monkeypatch, name, sentence, quote):
    report = model_report(page=1)
    report[name] = dict(status="none_declared", source=src(1, quote), rows=[])
    gateway = Mock(return_value=SimpleNamespace(parsed=report))
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    profile = load_profile(service.PROFILE_ID)
    fields = asyncio.run(service.extract_fields("report.txt", profile, source_text=REPORT_TEXT + "\n" + sentence))
    assert [requested_fields(call.kwargs) for call in gateway.call_args_list[1:]] == [{name}] * 2
    assert fields[name]["value"]["status"] == "partial"
    assert [issue.field_name for issue in service.field_issues(fields, profile)] == [name]


@pytest.mark.parametrize(("printed", "accepted"), [
    ("А01-42/2026 — Должник", True),
    ("А01-42/2026 - Должник", True),
    ("А 01 - 42 / 2026 – Должник", True),
    ("А01-42/2026 - 1 Должник", False),
    ("А01-42/2026/1 Должник", False),
], ids=["dash", "hyphen", "spaced", "numeric-suffix", "slash-suffix"])
def test_case_number_separator_between_fields(monkeypatch, printed, accepted):
    gateway = Mock(return_value=SimpleNamespace(parsed=model_report(page=1)))
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    text = REPORT_TEXT.replace("А01-42/2026 Должник", printed)
    fields = asyncio.run(service.extract_fields("report.txt", load_profile(service.PROFILE_ID), source_text=text))
    assert fields["case_number"]["value"] == ("А01-42/2026" if accepted else None)
    assert [requested_fields(call.kwargs) for call in gateway.call_args_list[1:]] == (
        [] if accepted else [{"case_number"}] * 2
    )
    assert ("validation_issue" in fields["case_number"]) is not accepted
    if accepted:
        assert fields["case_number"]["evidence"]["quote"] == "Дело А01-42/2026"


def test_bad_case_does_not_block_independent_retry(monkeypatch):
    from ocr_platform.services.model_json import current_recovery

    full = model_report(page=1)
    original = {k: v for k, v in full.items() if k not in {"case_number", "report_date"}}
    attempts = []

    def gateway(**kwargs):
        if not attempts:
            attempts.append("primary")
            return SimpleNamespace(parsed=original)
        assert not current_recovery.get().blocked
        name, = requested_fields(kwargs)
        attempts.append(name)
        if name == "case_number":
            assert kwargs["validate_reply"] is None and not kwargs.get("image_parts")
            return None
        return SimpleNamespace(parsed={name: full[name] if attempts.count(name) == 2 else fact()})

    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    fields = asyncio.run(service.extract_fields("report.txt", load_profile(service.PROFILE_ID), source_text=REPORT_TEXT))
    assert attempts == ["primary", "report_date", "case_number", "report_date", "case_number"]
    assert fields["report_date"]["value"] == "2026-11-19"
    assert fields["case_number"]["value"] is None and fields["case_number"]["validation_issue"]


@pytest.mark.parametrize("foreign_page", [1, 2])
def test_foreign_case_in_report(monkeypatch, foreign_page):
    original = model_report(page=1)
    original.pop("case_number")
    foreign = "По решению суда по делу А02-2/2024"
    source = REPORT_TEXT + ("\n" if foreign_page == 1 else "\f") + foreign
    answer = {"case_number": fact("А02-2/2024", src(foreign_page, foreign))}
    gateway = Mock(side_effect=[SimpleNamespace(parsed=item) for item in (original, answer, answer)])
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    fields = asyncio.run(service.extract_fields("report.txt", load_profile(service.PROFILE_ID), source_text=source))
    assert fields["case_number"]["value"] is None and fields["case_number"]["validation_issue"]
    assert fields["report_date"]["value"] == "2026-11-19"
    assert gateway.call_count == 3


def test_report_case_after_judge(monkeypatch):
    original = model_report(page=1)
    reply = {"case_number": original.pop("case_number")}
    text = "Отчёт финансового управляющего\nСудья Тестов И.И.\n" + REPORT_TEXT
    gateway = Mock(side_effect=[SimpleNamespace(parsed=item) for item in (original, reply)])
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    fields = asyncio.run(service.extract_fields("report.txt", load_profile(service.PROFILE_ID), source_text=text))
    assert fields["case_number"]["value"] == "А01-42/2026"
    assert gateway.call_count == 2


def test_report_case_after_cover(monkeypatch):
    original = json.loads(json.dumps(model_report(page=1)).replace('"page": 1', '"page": 2'))
    original.pop("case_number")
    original_case = fact("А01-42/2026", src(2, "Дело А01-42/2026"))
    pages = [service.ReportPage(1, "Сопроводительный лист", None), service.ReportPage(2, REPORT_TEXT, None)]
    monkeypatch.setattr(service, "read_pdf", lambda path: pages)
    gateway = Mock(side_effect=[SimpleNamespace(parsed=original), SimpleNamespace(parsed={"case_number": original_case})])
    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    fields = asyncio.run(service.extract_fields("report.pdf", load_profile(service.PROFILE_ID)))
    assert fields["case_number"]["value"] == "А01-42/2026" and fields["case_number"]["evidence"]["page"] == 2
    assert service._numbered_text(pages) in gateway.call_args.kwargs["user_content"]
    gateway.call_args.kwargs["check_case"]({"case_number": original_case})
    with pytest.raises(ValueError, match="unsupported case"):
        gateway.call_args.kwargs["check_case"]({"case_number": fact("А01-42/2026", src(1, "Дело А01-42/2026"))})
