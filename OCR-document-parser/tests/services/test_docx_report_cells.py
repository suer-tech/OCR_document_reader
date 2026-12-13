"""Verify that DOCX content controls do not hide or duplicate report cells."""

import asyncio
import base64
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock
from zipfile import ZipFile

import pytest
import test_financial_manager_report as report

from ocr_platform.services import financial_manager_report
from ocr_platform.services.docx_service import extract_docx_text
from ocr_platform.services.ocr_service import extract_text_at_ingest

local_api = report.local_api


def docx(body):
    output = BytesIO()
    with ZipFile(output, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr(
            "word/document.xml",
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f"<w:body>{body}</w:body></w:document>",
        )
    return output.getvalue()


def cell(text):
    return f"<w:tc><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:tc>"


def test_wrapped_cells_preserve_order_and_empty_columns():
    content = docx(f"""
        <w:tbl><w:tr>
            {cell("  ")}
            <w:customXml><w:sdt><w:sdtContent>{cell(" Первый ")}</w:sdtContent></w:sdt></w:customXml>
            <w:del>{cell("Удалённый")}</w:del>
            <w:moveFrom>{cell("Перенесённый")}</w:moveFrom>
            <w:ins>{cell("")}{cell("Последний")}</w:ins>
            {cell("")}
        </w:tr></w:tbl>
    """)
    assert extract_docx_text(content, preserve_table_rows=True) == "\tПервый\t\tПоследний\t"
    assert extract_docx_text(content) == "Первый \n\nПоследний"


def test_whitespace_inside_wrapped_cell_does_not_create_new_rows_or_columns():
    content = docx(f"""
        <w:tbl><w:tr>
            <w:customXml><w:tc><w:p><w:r>
                <w:t>Раз&#9;два&#10;три</w:t><w:tab/><w:t>четыре</w:t>
                <w:del><w:t>удалено</w:t></w:del><w:br/><w:t>пять</w:t>
            </w:r></w:p></w:tc></w:customXml>
            {cell("Итог")}
        </w:tr></w:tbl>
    """)
    assert extract_docx_text(content, preserve_table_rows=True) == "Раз два три четыре пять\tИтог"
    assert extract_docx_text(content) == "Раз\tдва\nтри четыре пять\nИтог"


def test_nested_table_cells_are_read_once_inside_the_parent_cell():
    content = docx(f"""
        <w:tbl><w:tr>
            <w:sdt><w:sdtContent><w:tc>
                <w:p><w:r><w:t>Начало</w:t></w:r></w:p>
                <w:tbl>
                    <w:tr>{cell(" Один ")}<w:customXml>{cell("Два")}</w:customXml></w:tr>
                    <w:tr>{cell("")}{cell("Три")}</w:tr>
                </w:tbl>
                <w:p><w:r><w:t>Конец</w:t></w:r></w:p>
            </w:tc></w:sdtContent></w:sdt>
            {cell("Соседняя")}
        </w:tr></w:tbl>
    """)
    assert extract_docx_text(content, preserve_table_rows=True).split("\t") == [
        "Начало [Один | Два] [ | Три] Конец", "Соседняя",
    ]
    assert extract_docx_text(content) == "Начало\n Один \nДва\n\nТри\nКонец\nСоседняя"


@pytest.mark.parametrize("inner", [cell(""), f"<w:tc><w:tbl><w:tr>{cell('')}{cell(' ')}</w:tr></w:tbl></w:tc>"],
                         ids=["empty-cell", "empty-table"])
def test_empty_wrapped_cells_do_not_make_a_readable_document(inner):
    content = docx(f"<w:tbl><w:tr>{cell('')}<w:customXml>{inner}</w:customXml></w:tr></w:tbl>")
    with pytest.raises(ValueError, match="no readable text"):
        extract_docx_text(content, preserve_table_rows=True)


@pytest.mark.parametrize("route", ["upload", "ingest"])
def test_wrapped_payment_reaches_model_get_and_webhook(route, local_api, monkeypatch):
    client, worker, broker, webhook = local_api
    preface = report.REPORT_TEXT.split("\nПлатежи")[0].replace("\n", " ")
    content = docx(f"""
        <w:p><w:r><w:t>{preface}</w:t></w:r></w:p>
        <w:tbl>
            <w:tr>{cell("Погашено")}{cell("Остаток")}</w:tr>
            <w:tr><w:sdt><w:sdtContent>{cell("25 100,00")}</w:sdtContent></w:sdt>{cell("7 608,38")}</w:tr>
        </w:tbl>
    """)
    expected = preface + "\nПогашено\tОстаток\n25 100,00\t7 608,38"
    model = Mock(return_value=SimpleNamespace(parsed=report.model_report(page=1)))
    monkeypatch.setattr(financial_manager_report, "call_llm_json_with_fallback", model)
    monkeypatch.setattr(worker.ocr_service, "extract_text_at_ingest", extract_text_at_ingest)
    meta = dict(source_type="external", document_type="financial_manager_report",
                idempotency_key="wrapped-payment", webhook_url="https://example.invalid/report")
    if route == "upload":
        response = client.post("/documents/upload", data=meta,
                               files={"file": ("report.docx", content, "application/octet-stream")})
    else:
        response = client.post("/documents/ingest", json={
            **meta, "content_type": "docx", "content_base64": base64.b64encode(content).decode(),
        })
    assert response.status_code == 202
    ids = response.json()
    assert broker.call_args.args[0].pipeline_run_id == ids["pipeline_run_id"]
    asyncio.run(worker._process_pipeline_run_impl(ids["pipeline_run_id"]))
    model.assert_called_once()
    assert model.call_args.kwargs["image_parts"] is None
    assert expected in model.call_args.kwargs["user_content"]
    result = client.get(f"/documents/{ids['document_id']}/result")
    assert result.status_code == 200
    webhook.assert_awaited_once()
    for data in (result.json(), webhook.await_args.args[1]):
        assert data["raw_text"] == expected
        assert data["validation_status"] == "ok" and not data["human_review_required"]
        assert data["fields"]["report_text_complete"]["value"] is True
        assert data["fields"]["current_payments"]["value"]["rows"][-1]["paid_amount"] == "25100.00"
