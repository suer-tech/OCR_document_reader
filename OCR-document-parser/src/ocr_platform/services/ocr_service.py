from __future__ import annotations

import re
from pathlib import Path
from time import perf_counter
from typing import Literal

import pdfplumber
import pymupdf
import pytesseract
from pdf2image import convert_from_path
from PIL import Image

# Auto-detect Tesseract executable on Windows
import platform
if platform.system() == "Windows":
    _tesseract_win = Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe")
    if _tesseract_win.exists():
        pytesseract.pytesseract.tesseract_cmd = str(_tesseract_win)

from ocr_platform.observability.logging import get_logger

logger = get_logger(__name__)

# Максимальная длина текста для MLflow-артефакта (чтобы не перегружать хранилище)
OCR_TEXT_ARTIFACT_MAX_LEN = 100_000

# Источник извлечённого текста (для логирования)
TextSource = Literal["pdfplumber", "pymupdf", "ocr", "text", "router_ai", "docx", "doc", "direct_vision"]

ContentType = Literal["pdf", "image", "text", "docx", "doc"]

# Языки для Tesseract (русский + английский для смешанных документов)
TESSERACT_LANG = "rus+eng"


def damaged_pdf_layer(text: str) -> bool:
    """Reject broken font mappings and Latin pseudo-OCR on Russian court pages."""
    # Cached text can contain several pages without page delimiters.
    return _damaged_fragment(text) or any(
        _damaged_fragment(text[start:start + 256]) for start in range(0, len(text) - 128, 128)
    )


def usable_pdf_text(text: str) -> bool:
    return any(char.isalpha() for char in text) and not damaged_pdf_layer(text)


def _damaged_fragment(text: str) -> bool:
    broken = len(re.findall(r"\(cid:\d+\)|[\ufffd\x00\ue000-\uf8ff]", text))
    if broken >= 3 and broken * 50 >= len(text):
        return True
    letters = sum(c.isalpha() for c in text)
    if letters < 30:
        return False
    russian = len(re.findall("[А-Яа-яЁё]", text))
    if russian * 20 >= letters:
        return False
    # Keep ordinary foreign-language attachments. A corrupt Russian scan
    # typically mixes cases and digits inside words or has no readable words.
    words = re.findall(r"[A-Za-z0-9]{3,}", text)
    mixed = sum(bool(re.search(r"[a-z][A-Z]|[a-zA-Z]\d[a-zA-Z]", word)) for word in words)
    return mixed >= max(3, len(words) // 10) or (
        letters >= 80 and sum(len(word) for word in words if word.isalpha()) < letters / 3
    )


def _join_pdf_pages(parts: list[str], separator: str) -> str:
    # Preserve blank leading pages when the profile uses physical page numbers.
    return separator.join(parts).strip(" \r\n\t" if separator == "\f" else None)


def extract_text_from_pdf(file_path: str, *, skip_page_numbers: bool = False, page_separator: str = "\n") -> str:
    """
    Пытается извлечь текст из PDF без OCR.
    Для MVP: простое конкатенирование текста со всех страниц.
    При ошибке (повреждённый PDF, не-PDF с расширением .pdf) возвращает "".
    """
    path = Path(file_path)
    if not path.exists():
        return ""

    try:
        text_parts: list[str] = []
        with pdfplumber.open(path) as pdf:
            for index, page in enumerate(pdf.pages, 1):
                if skip_page_numbers:
                    lines = page.extract_text_lines(return_chars=False)
                    page_text = "\n".join(
                        line["text"] for line in lines if not (
                            line["text"].strip() == str(index)
                            and (line["top"] <= 60 or line["bottom"] >= page.height - 50)
                        )
                    )
                else:
                    page_text = page.extract_text() or ""
                if damaged_pdf_layer(page_text):
                    return ""
                text_parts.append(page_text)
            return _join_pdf_pages(text_parts, page_separator)
    except Exception as exc:
        logger.warning(
            "pdf_text_extraction_failed",
            file_path=file_path,
            error_type=type(exc).__name__,
            error=str(exc),
        )
        return ""


def _restore_pdf_header(page: pymupdf.Page, text: str, title: str) -> str:
    """Some forms write the header table last, after the title and body."""
    if not text.lstrip().casefold().startswith(title.casefold()):
        return text
    blocks = page.get_text("blocks", flags=pymupdf.TEXTFLAGS_TEXT)
    heading_index = next((i for i, block in enumerate(blocks) if block[4].strip()), None)
    if heading_index is None or blocks[heading_index][4].strip().casefold() != title.casefold():
        return text

    # Move only a contiguous suffix entirely above the heading. Sorting by
    # row would interleave labels and multi-line values in adjacent columns.
    _, top, _, bottom = blocks[heading_index][:4]
    split = len(blocks)
    while split > heading_index + 1 and blocks[split - 1][3] <= top:
        split -= 1
    if split == len(blocks) or any(
        b[4].strip() and b[1] < bottom for b in blocks[heading_index + 1:split]
    ):
        return text
    header = "".join(b[4] for b in blocks[split:])
    body = "".join(b[4] for b in blocks[:split])
    return header + body if body + header == text else text


def extract_text_with_pymupdf(file_path: str, *, header_title: str | None = None, page_separator: str = "\n") -> str:
    """
    Извлечение текста через PyMuPDF (fitz).
    Может находить текст в PDF, где pdfplumber не справляется.
    При ошибке возвращает "".
    """
    path = Path(file_path)
    if not path.exists():
        return ""

    try:
        text_parts: list[str] = []
        with pymupdf.open(path) as doc:
            for page in doc:
                page_text = page.get_text() or ""
                if damaged_pdf_layer(page_text):
                    return ""
                if header_title and page.number == 0:
                    page_text = _restore_pdf_header(page, page_text, header_title)
                text_parts.append(page_text)
            return _join_pdf_pages(text_parts, page_separator)
    except Exception as exc:
        logger.warning(
            "pymupdf_text_extraction_failed",
            file_path=file_path,
            error_type=type(exc).__name__,
            error=str(exc),
        )
        return ""


def restore_pdf_boundaries(file_path: str, text: str) -> str:
    """Recover physical pages after auto-detection or reuse of a plain cached text."""
    for reader in (extract_text_from_pdf, extract_text_with_pymupdf):
        paged = reader(file_path, page_separator="\f")
        if paged and paged.replace("\f", "\n").strip() == text.strip():
            return paged
    return text


def _tesseract_start(kind: str, reason: str, pages: int) -> None:
    try:
        from ocr_platform.observability import timeline

        timeline.event("tesseract", f"{kind}_{reason}", count=pages)
    except Exception as exc:  # noqa: BLE001 - telemetry must never interrupt recognition
        logger.warning("tesseract_trace_unavailable", error_type=type(exc).__name__)


def run_ocr(file_path: str, content_type: ContentType, *, reason: str = "direct") -> str:
    """
    OCR для PDF (страницы → изображения → Tesseract) и изображений.
    Вызывается, когда текстовый слой отсутствует или пуст.
    """
    path = Path(file_path)
    if not path.exists():
        logger.warning("ocr_skipped", reason="file_not_found", file_path=file_path)
        return ""

    if content_type == "pdf":
        try:
            import os
            poppler_path = None
            if platform.system() == "Windows":
                user_profile = os.environ.get("USERPROFILE", r"C:\Users\user2")
                candidates = [
                    os.path.join(user_profile, r"poppler\poppler-24.08.0\Library\bin"),
                    r"C:\poppler\poppler-24.08.0\Library\bin",
                    r"C:\Users\user2\poppler\poppler-24.08.0\Library\bin",
                ]
                for c in candidates:
                    if os.path.exists(c):
                        poppler_path = c
                        break
            images = convert_from_path(path, dpi=200, poppler_path=poppler_path)
        except Exception as exc:
            logger.exception(
                "ocr_failed",
                content_type=content_type,
                file_path=file_path,
                stage="pdf2image",
                error_type=type(exc).__name__,
                error=str(exc),
            )
            return ""
        text_parts: list[str] = []
        if images:
            _tesseract_start('pdf', reason, len(images))
        for i, img in enumerate(images):
            try:
                page_text = pytesseract.image_to_string(img, lang=TESSERACT_LANG)
                text_parts.append(page_text or "")
            except Exception as exc:
                logger.warning(
                    "ocr_page_failed",
                    content_type=content_type,
                    file_path=file_path,
                    page_index=i,
                    error_type=type(exc).__name__,
                    error=str(exc),
                )
                text_parts.append("")
        return "\n".join(text_parts).strip()

    if content_type == "image":
        try:
            img = Image.open(path)
            _tesseract_start("image", reason, 1)
            return pytesseract.image_to_string(img, lang=TESSERACT_LANG).strip()
        except Exception as exc:
            logger.exception(
                "ocr_failed",
                content_type=content_type,
                file_path=file_path,
                stage="image_tesseract",
                error_type=type(exc).__name__,
                error=str(exc),
            )
            return ""

    return ""


def run_ocr_with_engine(file_path: str, content_type: ContentType, ocr_config: dict | None = None) -> tuple[str, TextSource]:
    """
    Выполняет OCR с использованием выбранного движка (router_ai или tesseract).
    Применяет цепочки откатов (fallbacks) при возникновении сбоев:
    - router_ai -> tesseract (прямой откат)
    Возвращает (текст, источник_текста).
    """
    from ocr_platform.config.settings import get_settings
    settings = get_settings()
    
    if ocr_config and "provider" in ocr_config:
        engine = ocr_config["provider"].lower()
    else:
        engine = settings.ocr_engine.lower()

    # Ступень 1: RouterAI OCR (API Gemini 2.5)
    reason = "configured"
    if engine == "router_ai":
        try:
            from ocr_platform.services.router_ai_ocr_service import run_router_ai_ocr
            text = run_router_ai_ocr(file_path, ocr_config)
            if text.strip():
                return text, "router_ai"
            reason = "empty"
            logger.warning("router_ai_ocr_returned_empty_text", file_path=file_path)
        except Exception as exc:
            reason = "error"
            logger.warning(
                "router_ai_ocr_failed_falling_back_to_tesseract",
                file_path=file_path,
                error=str(exc),
            )
        # Если свалился router_ai, переходим напрямую к Tesseract
        engine = "tesseract"

    # Ступень 3: Tesseract (легкий локальный OCR)
    return run_ocr(file_path, content_type, reason=reason), "ocr"


def extract_text_at_ingest(
    file_path: str,
    content_type: ContentType,
    *,
    ocr_config: dict | None = None,
    document_id: str | None = None,
    pipeline_run_id: str | None = None,
) -> tuple[str, bool, float | None, TextSource]:
    """
    Единая точка извлечения текста на входе пайплайна.
    Возвращает (текст, ocr_was_used, ocr_latency_ms, text_source).
    PDF: pdfplumber → pymupdf → OCR; профиль может предпочесть PyMuPDF.
    При direct_vision_fallback PDF со сканами и Image возвращают пустой текст
    с маркером direct_vision: оригинал прочитает извлекатель полей без OCR.
    Image: OCR для остальных профилей.
    Text: чтение файла.
    """
    path = Path(file_path)
    if not path.exists():
        return "", False, None, "pdfplumber"

    if content_type == "pdf":
        if (ocr_config or {}).get("direct_vision_fallback"):
            with pymupdf.open(file_path) as pdf:
                # Page numbers alone are not a usable text layer. Mixed PDFs
                # must retain their scanned pages rather than discard them.
                if any(not any(char.isalpha() for char in page.get_text()) for page in pdf):
                    return "", False, None, "direct_vision"
        readers = [("pdfplumber", extract_text_from_pdf), ("pymupdf", extract_text_with_pymupdf)]
        if (ocr_config or {}).get("pdf_text_engine") == "pymupdf":
            # Explicit per-profile choice: some embedded-font PDFs lose word
            # spaces with pdfplumber despite having a readable text layer.
            readers.reverse()
        for index, (reader_source, reader) in enumerate(readers):
            if index:
                logger.info(
                    "text_extraction_step", step=reader_source,
                    reason=readers[index - 1][0] + "_empty",
                    document_id=document_id, pipeline_run_id=pipeline_run_id,
                )
            if (ocr_config or {}).get("preserve_pdf_pages"):
                text = reader(file_path, page_separator="\f")
            elif reader_source == "pdfplumber" and (ocr_config or {}).get("skip_page_numbers"):
                text = reader(file_path, skip_page_numbers=True)
            elif reader_source == "pymupdf" and (ocr_config or {}).get("pdf_header_title"):
                text = reader(file_path, header_title=ocr_config["pdf_header_title"])
            else:
                text = reader(file_path)
            if usable_pdf_text(text):
                logger.info(
                    "text_extraction_source", source=reader_source,
                    document_id=document_id, pipeline_run_id=pipeline_run_id,
                    text_length=len(text),
                )
                return text, False, None, reader_source

        if (ocr_config or {}).get("direct_vision_fallback"):
            return "", False, None, "direct_vision"
        # 3. OCR (с выбором движка и fallback-ом)
        logger.info(
            "text_extraction_step",
            step="ocr",
            reason=readers[-1][0] + "_empty",
            document_id=document_id,
            pipeline_run_id=pipeline_run_id,
        )
        t0 = perf_counter()
        text, text_source = run_ocr_with_engine(file_path, content_type, ocr_config)
        ocr_latency_ms = (perf_counter() - t0) * 1000.0
        logger.info(
            "text_extraction_source",
            source=text_source,
            document_id=document_id,
            pipeline_run_id=pipeline_run_id,
            latency_ms=round(ocr_latency_ms, 2),
            text_length=len(text),
        )
        return text, True, ocr_latency_ms, text_source

    if content_type == "image":
        if (ocr_config or {}).get("direct_vision_fallback"):
            return "", False, None, "direct_vision"
        logger.info(
            "text_extraction_step",
            step="ocr",
            reason="image_content",
            document_id=document_id,
            pipeline_run_id=pipeline_run_id,
        )
        t0 = perf_counter()
        text, text_source = run_ocr_with_engine(file_path, content_type, ocr_config)
        ocr_latency_ms = (perf_counter() - t0) * 1000.0
        logger.info(
            "text_extraction_source",
            source=text_source,
            document_id=document_id,
            pipeline_run_id=pipeline_run_id,
            latency_ms=round(ocr_latency_ms, 2),
            text_length=len(text),
        )
        return text, True, ocr_latency_ms, text_source

    if content_type == "text":
        try:
            return path.read_text(encoding="utf-8", errors="replace").strip(), False, None, "text"
        except Exception as exc:
            logger.warning(
                "text_file_read_failed",
                file_path=file_path,
                error_type=type(exc).__name__,
                error=str(exc),
            )
            return "", False, None, "text"

    if content_type == "doc":
        from ocr_platform.services.doc_service import read_doc_text

        return read_doc_text(file_path), False, None, "doc"

    if content_type == "docx":
        from ocr_platform.services.docx_service import read_docx_text

        preserve_rows = bool((ocr_config or {}).get("preserve_docx_table_rows"))
        return read_docx_text(file_path, preserve_table_rows=preserve_rows), False, None, "docx"

    return "", False, None, "pdfplumber"


def run_ocr_if_needed(file_path: str, content_type: ContentType, existing_text: str | None = None) -> str:
    """
    Возвращает existing_text, если он не пуст. Иначе — OCR.
    Оставлено для обратной совместимости; основной сценарий — extract_text_at_ingest.
    """
    if existing_text and existing_text.strip():
        return existing_text
    return run_ocr(file_path, content_type)

