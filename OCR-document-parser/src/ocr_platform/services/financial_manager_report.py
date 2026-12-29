"""Read report tables with Argon and preserve page-level evidence and raw text."""

from __future__ import annotations

import asyncio
import base64
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
import json
import re

import pymupdf
from pydantic import BaseModel, TypeAdapter, ValidationError, create_model

from ocr_platform.services import field_review
from ocr_platform.services import ambiguity_jev as jev
from ocr_platform.services.split_terms import contains_literal, literal_pattern, repair_dates, repair_terms
from ocr_platform.services.ocr_service import damaged_pdf_layer
from ocr_platform.api.schemas import ValidationIssue
from ocr_platform.config.financial_manager_report_profile import PROFILE_ID, extraction_config
from ocr_platform.observability import schema_checks
from ocr_platform.observability.logging import get_logger
from ocr_platform.services.financial_manager_report_prompts import (
    EXTRACT_REPORT, RETRY_MONEY, RETRY_REQUIRED, TRANSCRIBE_PAGES,
)
from ocr_platform.services.financial_manager_report_schema import (
    Fact, FinancialManagerReport, Money, MoneyRetry, PageText, ReportModel, ScannedReport, Section, Source, Transcription,
)
from ocr_platform.services.model_json import LlmResponseFailure, current_recovery, recover_fields, validate_fields_reply
from ocr_platform.services.llm_gateway import call_llm_json_with_fallback

REVIEW_CODE = "financial_manager_report_requires_review"
MAX_REQUIRED_RETRIES = 2
RASTER_PAGE_FRACTION = 0.15
UNCERTAIN_REASONS = {"unreadable", "ambiguous", "unsupported_source"}
CELL_LABELS = ("table", "row", "column")
MISSING_REASONS = {
    "not_stated": "В отчёте не указано.",
    "unreadable": "Фрагмент или ячейка не читается.",
    "ambiguous": "Значение или его принадлежность неоднозначны.",
    "not_applicable": "Поле не применимо к этой строке.",
    "unsupported_source": "Не подтверждён источник или значение ячейки.",
}

logger = get_logger(__name__)


@dataclass
class ReportPage:
    number: int
    native_text: str | None
    image: dict | None


@dataclass
class MoneyRetryTarget:
    row: BaseModel
    field: str
    pages: set[int]
    labels: dict
    context: dict


def read_pdf(storage_path: str) -> list[ReportPage]:
    pages = []
    with pymupdf.open(storage_path) as pdf:
        if not pdf.is_pdf or pdf.needs_pass or not len(pdf):
            raise ValueError("Для отчёта нужен доступный для чтения PDF с минимум одной страницей.")
        for number, page in enumerate(pdf, 1):
            text = page.get_text(sort=True).strip()
            if damaged_pdf_layer(text):
                text = ""
            # A scanned table may coexist with a small searchable header on the same page.
            raster_area = sum((pymupdf.Rect(item["bbox"]) & page.rect).get_area()
                              for item in page.get_image_info())
            # A page number alone is not a text layer for a raster table.
            has_text = bool(text) and (not raster_area or any(c.isalpha() for c in text))
            if has_text and raster_area < RASTER_PAGE_FRACTION * page.rect.get_area():
                pages.append(ReportPage(number, text, None))
                continue
            scale = min(3.0, 2400 / max(page.rect.width, page.rect.height))
            pixels = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
            encoded = base64.b64encode(pixels.tobytes("jpeg", jpg_quality=90)).decode("ascii")
            pages.append(ReportPage(number, text or None, {
                "type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + encoded, "detail": "high"},
            }))
    return pages


def _parse_report_fields(schema: type[BaseModel], payload: dict) -> dict:
    """One malformed field must not discard other confirmed values."""
    fields = {}
    for name, spec in schema.model_fields.items():
        if name in payload:
            try:
                fields[name] = TypeAdapter(spec.rebuild_annotation()).validate_python(payload[name])
            except ValidationError as exc:
                schema_checks.rejected(exc, name)
                continue
    return fields


def _numbered_text(pages: list[ReportPage]) -> str:
    return "\n\f\n".join(f"[Страница {page.number}]\n{page.native_text}" for page in pages)


async def _ask(schema, prompt, pages, config, *, task, document_id, pipeline_run_id, targets=None,
               transcript_pages=None, accepted_cells=None, case_failure=None, case_page=None) -> dict:
    numbers = ", ".join(str(page.number) for page in pages)
    images = [page.image for page in pages if page.image is not None]
    if images:
        user_content = f"Номера страниц в порядке изображений: {numbers}."
    else:
        user_content = "Текст исходного документа. Используй указанные физические номера страниц."
    if targets:
        user_content += "\n" + json.dumps(targets, ensure_ascii=False, separators=(",", ":"))
    if not images:
        user_content += "\n\n" + _numbered_text(pages)
    # Argon rejects nested JSON schemas in response_format. Check the contract locally.
    system_prompt = prompt + "\nJSON Schema ответа:\n" + json.dumps(
        schema.model_json_schema(), ensure_ascii=False, separators=(",", ":"),
    )
    def validate_response(data, fallback):
        if "pages" in schema.model_fields:
            # A useful page can end validation early. Inspect supplied fields
            # independently while the telemetry context is still active.
            _parse_report_fields(schema, data)
            # One bad record must not invalidate readable siblings. Use the same
            # page identity and duplicate checks as the downstream merge.
            # A field retry sees the whole scan for context, but only missing
            # pages are eligible for the transcript merge.
            expected = pages if transcript_pages is None else transcript_pages
            transcripts = _valid_transcripts(data, {page.number for page in expected})
            for page in expected:
                item = transcripts.get(page.number)
                if not item:
                    continue
                text = (item.text or "").strip()
                if item.status in {"readable", "partial"} and text:
                    return
                if item.status == "blank" and not page.native_text and not text:
                    return
            data = {k: v for k, v in data.items() if k != "pages"}
        validate_fields_reply(data, schema, partial=True, allow_absent=task.endswith("_retry") and not fallback)
        if accepted_cells is not None:
            cells = MoneyRetry.model_validate(data).cells
            if (fallback or any(cell.fact.value is not None for cell in cells)) and not accepted_cells(cells):
                raise LlmResponseFailure("invalid_schema")

    def check_case(payload):
        from ocr_platform.services.case_lookup import court_case_supported

        case = schema.model_validate(payload).case_number
        if field_review.current.get() or case is None or case.value is None:
            return
        if (not case_page or not case.source or case.source.page != case_page.number or not case.source.quote
                or not _header_fact("case_number", case, len(pages), {case_page.number: case_page.native_text})[0]
                or not court_case_supported(case.value, case.source.quote, case_page.native_text, PROFILE_ID)):
            raise ValueError("unsupported case")

    case_retry = task == "financial_manager_report_case_retry"
    recovery = current_recovery.get()
    if case_retry and recovery and recovery.blocked:
        return {}
    failure = case_failure if case_failure is not None else {}
    response = await asyncio.to_thread(
        call_llm_json_with_fallback, provider=config["provider"], models=[config["model"]],
        task_name=task, request_type=task, profile_id=PROFILE_ID, document_id=document_id,
        pipeline_run_id=pipeline_run_id, temperature=0.0,
        timeout_seconds=float(config.get("timeout_seconds", 180)),
        reasoning_effort=config.get("reasoning_effort", "low"),
        system_prompt=system_prompt, user_content=user_content, image_parts=images or None,
        # A malformed case reply must not block independent page/field retries.
        validate_reply=None if case_retry else validate_response, failure_details=failure,
        validation_schema=schema.model_json_schema,
        check_case=check_case if case_retry else None,
        response_schema={"type": "json_object"},
    )
    if response is not None and isinstance(response.parsed, dict):
        return response.parsed
    if case_retry and recovery and failure.get("terminal"):
        from ocr_platform.services.model_json import describe_error

        recovery.stop([f"{config['model']}: {describe_error(failure)}"], terminal=True)
    logger.warning("financial_manager_report_invalid_model_response", task=task,
                   document_id=document_id, pipeline_run_id=pipeline_run_id)
    return {}


def _source(source: Source | None, page_count: int) -> dict | None:
    if not source or source.page > page_count:
        return None
    result = source.model_dump(exclude_none=True)
    for key in ("table", "row", "column", "quote"):
        value = result.get(key, "").strip()
        if value:
            result[key] = value
        else:
            result.pop(key, None)
    if not result.get("quote") and not (result.get("table") and (result.get("row") or result.get("column"))):
        return None
    return result


_RUBLES = r"(?:руб(?:лей|ля|ль)?\.?|₽)"
_KOPECKS = r"коп(?:еек|ейки|ейка)?\.?"


def _quoted_money(quote: str, value: str) -> bool:
    number = re.sub(r"\s+", "", quote).replace("−", "-")
    if parts := re.fullmatch(rf"(-?\d+(?:\.\d{{3}})*){_RUBLES}(\d{{1,2}}){_KOPECKS}", number, re.IGNORECASE):
        number = parts[1] + "," + parts[2].zfill(2)
    number = re.sub(rf"{_RUBLES}$", "", number, flags=re.IGNORECASE)
    if re.fullmatch(r"-?[0-9]{1,3}(?:\.[0-9]{3})+(?:,[0-9]{1,2})?", number):
        number = number.replace(".", "")
    # A single decimal separator in the cell may be either a comma or a dot.
    number = number.replace(",", ".")
    return bool(re.fullmatch(r"-?[0-9]+(?:\.[0-9]{1,2})?", number)
                and Decimal(number) == Decimal(value))


def _fact(fact: Fact, page_count: int, field: str | None = None) -> tuple[object, dict | None, str | None]:
    source = _source(fact.source, page_count)
    value = fact.value.strip() if isinstance(fact.value, str) else fact.value
    if value is None or value == "":
        return None, source, fact.reason or "not_stated"
    if not source:
        return None, source, "unsupported_source"
    if isinstance(fact, Fact[Money]):
        if not _quoted_money(source.get("quote", ""), value):
            return None, source, "unsupported_source"
        if field and (not all(key in source for key in CELL_LABELS) or _money_column(source["column"]) != field):
            return None, source, "unsupported_source"
    return value, source, None


def _normalize(text: str, *, page: bool = False) -> str:
    text = re.sub(r"[‐‑‒–—−]", "-", text.casefold().replace("ё", "е"))
    text = repair_terms(text)
    return text if page else " ".join(text.split())


def _case_text(text: str) -> str:
    text = re.sub(r"\b[aа]\s*(?=\d)", "а", text)
    text = re.sub(r"(?<=\d)[ \t]+(?=\(\d+(?:-\d+)*\))", "", text)
    return re.sub(r"(?<=\d)\s*([/-])\s*(?=\d)", r"\1", text)


def _contains_quote(page: str, quote: str) -> bool:
    # A model may start its quote inside a date, an INN or a name.
    left = r"(?<!\w)" if quote[0].isalnum() else ""
    right = r"(?!\w)" if quote[-1].isalnum() else ""
    return bool(re.search(left + literal_pattern(quote) + right, page))


def _matches_header(name: str, value: str, quote: str, page: str | None) -> bool:
    """Check both links: the value belongs to the quote, the quote to its cited page."""
    quote = _normalize(quote)
    value = _normalize(value)
    if not quote:
        return False
    if name == "case_number":
        value, quote = _case_text(value), _case_text(quote)
        if page is not None:
            page = _case_text(page)
        # A partial year or a fragment of a dispute number is not a match.
        if not re.fullmatch(r"а\d{1,3}-\d+(?:-\d+)?/(?:\d{2}|\d{4})(?:ут|[бф]|тр\.?\d+)?"
                            r"(?:[-/][\w.]+)*(?:\(\d+(?:-\d+)*\))?", value):
            return False
        end = r"(?![\w/-]|\(\d)"
        match = re.search(rf"(?<![\w/-]){literal_pattern(value)}{end}", quote)
        if not match or page is None:
            return bool(match)
        # Bind the boundary check to the cited occurrence, even if the same number recurs.
        left = r"(?<![\w/-])" if match.start() == 0 else ""
        right = end if match.end() == len(quote) else ""
        return bool(re.search(left + literal_pattern(quote) + right, page))
    if page is not None and not _contains_quote(page, quote):
        return False
    if name == "debtor_inn":
        if re.fullmatch(r"[\d\s-]+", quote):
            return value == re.sub(r"\D", "", quote)
        # A date or OGRN may share the line. Never concatenate their digits with an INN.
        markers = list(re.finditer(r"\b(?:инн|идентификационный номер налогоплательщика)(?=\b|\d)", quote))
        if len(markers) != 1:
            return False
        prefix, suffix = quote[:markers[0].start()], quote[markers[0].end():]
        # A focused quote can start right at the INN label. Recover the
        # owner from that same line, not from another row on the page.
        if page is not None:
            occurrences = list(re.finditer(literal_pattern(quote), page))
            if len(occurrences) == 1:
                prefix = page[:occurrences[0].start()].rpartition("\n")[2] + prefix
        if (re.search(r"\b(?:кредитор|управляющ|представител)\w*[^;\n]*$", prefix)
                and not re.search(r"\bдолжник\w*[^;\n]*$", prefix)
                and not re.match(r"\s+должника\b", suffix)):
            return False
        if len(re.findall(r"(?<!\d)\d{10}(?:\d\d)?(?!\d)", suffix)) > 1:
            return False
        digits = r"[ -]*".join(value)
        return bool(re.match(rf"(?:\s+должника)?\s*[:№-]?\s*{digits}(?!\w)", suffix))
    if name == "procedure_type":
        return [key for key, pattern in _PROCEDURES.items() if re.search(pattern, quote)] == [value]
    if name in {"report_date", "inventory_date"}:
        year, month, day = value.split("-")
        months = ("января февраля марта апреля мая июня июля августа сентября октября ноября декабря").split()
        date = rf"0?{int(day)}[./-]0?{int(month)}[./-]{year}"
        written = rf'0?{int(day)}[»"]?\s+{months[int(month) - 1]}\s+{year}'
        return bool(re.search(rf"(?<!\d)(?:{literal_pattern(value)}|{date}|{written})(?!\d)", repair_dates(quote)))
    return _contains_quote(quote, value)


def _header_fact(name: str, node: Fact, page_count: int, texts: dict[int, str] | None):
    value, evidence, reason = _fact(node, page_count)
    if value is not None:
        page = _normalize(texts.get(evidence["page"], ""), page=True) if texts is not None else None
        if not _matches_header(name, value, evidence.get("quote", ""), page):
            return None, evidence, "unsupported_source"
    return value, evidence, reason


# A target_id identifies the request, not the column the model actually read.
MONEY_COLUMNS = {
    "manager_valuation": r"\b(?:управляющ(?!ему\b)\w*|(?:оценка|стоимость по оценке) фу\b)",
    "appraiser_valuation": r"\b(?:оценщик(?!у\b)\w*|независимая оценка\b)",
    "contract_price": r"\b(?:договор\w*|цена (?:реализации|продажи)\b)",
    "paid_amount": r"\b(?:оплачен\w*|оплат\w*|погаш\w*|уплачен\w*|фактически поступило\b)",
    "included_amount": (r"\b(?:включ\w*|признанн\w*|требовани\w* (?:кредиторов )?(?:по |в |согласно )?реестр\w*)"
                        r"|^(?:размер|сумма) (?:требований(?: кредиторов)?|по реестру)(?:,? \(?руб\.?\)?)?$"),
    "obligation_amount": r"\b(?:размер|сумма)\s+(?:(?:текущ\w+\s+)?обязательств\w*|текущ\w+ платеж\w*)",
    "unpaid_balance": r"\b(?:непогаш\w*|остат\w*|неоплачен\w*|осталось (?:погасить|оплатить)\b)",
}


def _money_column(column: str) -> str | None:
    label = _normalize(column)
    matches = {key for key, pattern in MONEY_COLUMNS.items() if re.search(pattern, label)}
    # A pledge agreement or contract number is not a monetary column.
    if "contract_price" in matches and not re.search(r"\b(?:стоимост|цен|сумм)\w*", label):
        matches.remove("contract_price")
    return matches.pop() if len(matches) == 1 else None


def _row_money_evidence(row: BaseModel, page_count: int) -> tuple[dict, list[dict], list[tuple[str, dict]]]:
    anchor_fields = {"name", "creditor_name", "claim_type"}
    context_fields = anchor_fields | {"queue", "queue_part", "outside_register"}
    context, anchors, uncertain_cells = {}, [], []
    for field, fact in row:
        if isinstance(fact, Fact[Money]):
            value, source, reason = _fact(fact, page_count, field)
            if reason in UNCERTAIN_REASONS and not (field_review.current.get() and fact.value is not None):
                uncertain_cells.append((field, source or {}))
            elif value is not None:
                anchors.append(source)
        elif field in context_fields and isinstance(fact, Fact):
            value, source, _ = _fact(fact, page_count)
            if value is not None:
                context[field] = value
                if field in anchor_fields:
                    anchors.append(source)
    return context, anchors, uncertain_cells


def _money_retry_targets(report: FinancialManagerReport, page_count: int) -> list[MoneyRetryTarget]:
    targets = []
    for section_name, section in report:
        if not isinstance(section, Section):
            continue
        section_source = _source(section.source, page_count) or {}
        for row_index, row in enumerate(section.rows, 1):
            row_source = _source(getattr(row, "source", None), page_count)
            context, anchors, money_cells = _row_money_evidence(row, page_count)
            if row_source:
                context["row_source"] = row_source
                anchors.append(row_source)
            if not money_cells or not anchors:
                continue
            context.update(section=section_name, row_index=row_index)
            if hasattr(row, "row_kind"):
                context["row_kind"] = row.row_kind
            # A guessed cell cannot overrule the row's own label or its neighbouring cells.
            tables = {_normalize(s["table"]) for s in [section_source, *anchors] if "table" in s}
            rows = {_normalize(s["row"]) for s in anchors if "row" in s}
            if len(tables) != 1 or len(rows) != 1:
                continue
            location = {"table": tables.pop(), "row": rows.pop()}
            for field, cell_source in money_cells:
                if any(key in cell_source and _normalize(cell_source[key]) != label for key, label in location.items()):
                    continue
                labels = dict(location)
                # A rejected column label must not veto a correction from the right cell.
                if "column" in cell_source and _money_column(cell_source["column"]) == field:
                    labels["column"] = _normalize(cell_source["column"])
                pages = {anchor["page"] for anchor in anchors}
                if cell_source:
                    pages.intersection_update({cell_source["page"]})
                if pages:
                    targets.append(MoneyRetryTarget(row, field, pages, labels, context))
    return targets


# Scan complete numbers in reading order. Removing all whitespace would join
# adjacent cells, and a substring search would drop a leading sign or thousands.
_PRINTED_MONEY = re.compile(
    r"(?<![\d.,])(?P<number>[+-]? *(?:[0-9]{1,3}(?:[ .][0-9]{3})+|[0-9]+)(?:[.,][0-9]{1,2})?)"
    rf"(?!\d|[.,]\d)(?: *{_RUBLES}(?P<kopecks> *\d{{1,2}} *{_KOPECKS})?)?"
)


def _printed_amounts(text: str) -> set[str]:
    text = re.sub(r"[^\S\t\r\n\f]+", " ", text.casefold())
    text = re.sub(r"[‐‑‒–—−]", "-", text)
    return {
        token.replace(" ", "")
        for match in _PRINTED_MONEY.finditer(text)
        for token in ((match.group(),) if match["kopecks"] else (match.group(), match["number"]))
    }


@dataclass
class _PrintedRow:
    fields: frozenset[str]
    labels: set[str]
    anchors: dict[str, str]
    amounts: dict[str, list[str]]
    heading: str
    line: str

    @property
    def fragment(self) -> str:
        # Keep a single reference to a potentially long table heading per row.
        if len(self.heading) + len(self.line) + 1 > jev.MAX_QUOTE:
            return ""
        return self.heading + "\n" + self.line


class PageAmounts:
    """Check literal amounts and use visible headers when the text preserves columns."""

    def __init__(self, text: str):
        self.tokens = _printed_amounts(text)
        self.rows: list[_PrintedRow] = []
        columns = {}
        width = 0
        for line in text.splitlines():
            if not line.strip():
                continue
            # DOCX and Markdown separators take precedence over spacing inside a cell.
            if "\t" in line:
                parts = line.split("\t")
            elif "|" in line:
                parts = line.split("|")
            else:
                parts = re.split(r" {2,}", line)
            cells = [_normalize(c) for c in parts]
            if len(cells) < 2:
                columns = {}
                continue
            if not any(re.match(r"[-+]?\d", c) for c in cells):
                header = {i: key for i, c in enumerate(cells) if (key := _money_column(c))}
                if header:
                    columns, width = header, len(cells)
                    heading = line
                    fields = frozenset(columns.values())
                    # paid_amount is shared by several sections. The other headers identify them.
                    fields = fields - {"paid_amount"} or fields
                    # A creditor may have several distinct claims and vice versa.
                    anchors = {i: key for i, c in enumerate(cells) for key, pattern in (
                        ("creditor_name", r"(?:наименование\s+)?кредитора?"),
                        ("claim_type", r"(?:вид|тип|характер)\s+требовани\w+"),
                    ) if re.fullmatch(pattern, c)}
                    continue
            if not columns or len(cells) != width:
                continue
            labels = {c for i, c in enumerate(cells) if c and i not in columns}
            for label in tuple(labels):
                # "2 Автомобиль" may occupy one cell or two.
                if match := re.fullmatch(r"№?\s*(\d+)[.)]?\s+(.+)", label):
                    labels.update(match.groups())
            amounts: dict[str, list[str]] = {}
            for i, field in columns.items():
                amounts.setdefault(field, []).append(cells[i])
                # Only a column-delimited cell can corroborate an irregular
                # digit split. Never concatenate adjacent page amounts.
                self.tokens.update(_printed_amounts(cells[i].replace(" ", "")))
            self.rows.append(_PrintedRow(fields, labels, {k: cells[i] for i, k in anchors.items()},
                                         amounts, heading, line))

    def confirms(self, row: BaseModel, field: str, source: dict, value: str) -> bool:
        def matches_label(label: str, proposed: str) -> bool:
            return label == proposed or bool(re.fullmatch(literal_pattern(proposed), label))

        if _normalize(source["quote"]).replace(" ", "") not in self.tokens:
            return False
        row_label = _normalize(source["row"])
        names = {key: _normalize(fact.value) for key in ("name", "creditor_name", "claim_type")
                 if (fact := getattr(row, key, None)) and fact.value}
        name = names.get("name")
        identities = {row_label, *names.values()}
        matches = []
        relevant_table = False
        for printed in self.rows:
            # A column from another section cannot cancel usable evidence for this one.
            if printed.fields.isdisjoint(type(row).model_fields):
                continue
            labels = printed.labels
            if not labels:
                # A row with no identifier still binds a printed number to its column.
                roles = {key for key, cells in printed.amounts.items()
                         if any(_quoted_money(cell, value) for cell in cells)}
                if roles:
                    relevant_table = True
                    if field in roles:
                        matches.append(value)
                continue
            relevant_table = True
            if not any(matches_label(label, candidate) for label in labels for candidate in identities):
                continue
            numbers = {s for s in labels if s.isdigit()}
            if numbers and row_label.isdigit() and row_label not in numbers:
                continue
            if name and labels - numbers and not any(matches_label(label, name) for label in labels):
                continue
            if any(not matches_label(text, names[k]) for k, text in printed.anchors.items() if k in names):
                continue
            matches.extend(printed.amounts.get(field, ()))
        # In a matching table a missing column cannot be supplied by another cell.
        return not relevant_table or bool(matches) and all(_quoted_money(cell, value) for cell in matches)


_PROCEDURES = {"ри": r"\b(?:ри|реализаци\w*\s+имуществ\w*)\b",
               "рд": r"\b(?:рд|реструктуризаци\w*\s+долг\w*)\b"}


def _header_option(name, value, quote):
    if name == "procedure_type":
        options = {k: m[0] for k, pattern in _PROCEDURES.items() if (m := re.search(pattern, quote, re.IGNORECASE))}
        return options.get(value.lower()) if len(options) > 1 else None
    if name == "debtor_inn":
        inns = set(re.findall(r"(?<!\d)\d{10}(?:\d\d)?(?!\d)", quote))
        return value if value in inns and len(inns) > 1 else None
    return None


def _cell_option(section, row, field, fact, source, page):
    quote = source.get("quote", "")
    if (not quote or not page or not all(source.get(key) for key in CELL_LABELS)
            or _money_column(source["column"]) != field or _quoted_money(quote, fact.value)):
        return None
    amounts = [m[0].strip() for m in _PRINTED_MONEY.finditer(quote)]
    matches = [a for a in amounts if _quoted_money(a, fact.value)]
    if not matches or not any(not _quoted_money(a, fact.value) for a in amounts):
        return None
    # Equal amounts can occur in two columns. Bind the literal to the requested column.
    if not page.confirms(row, field, {**source, "quote": matches[0]}, fact.value):
        return None
    # Require the actual header and row, never assemble a table from model-supplied labels.
    spans = [r for r in page.rows if field in r.amounts and _normalize(source["row"]) in r.labels
             and contains_literal(_normalize(r.fragment, page=True), _normalize(quote))
             and any(_quoted_money(v, fact.value) for v in r.amounts[field])]
    if len(spans) == 1:
        column = spans[0].amounts[field]
        if len(column) == 1:
            for cell in matches:
                if _normalize(cell) == column[0]:
                    return jev.Candidate(f"{section}.{field}", fact.value, spans[0].fragment, source["row"]), cell
    return None


async def _verify_report(nodes, texts, printed, config, cache):
    if field_review.current.get():
        return
    pending = []
    for name, node in nodes:
        if isinstance(node, Fact) and node.value and node.source and node.source.quote:
            quote = node.source.quote
            span = _header_option(name, node.value, quote)
            page = texts.get(node.source.page)
            if span and page and _contains_quote(_normalize(page), _normalize(quote)):
                pending.append((node, jev.Candidate(name, node.value, quote), span))
        elif isinstance(node, Section):
            for row in node.rows:
                for field, fact in row:
                    if not isinstance(fact, Fact[Money]) or fact.value is None:
                        continue
                    source = _source(fact.source, len(texts)) or {}
                    option = _cell_option(name, row, field, fact, source, printed.get(source.get("page")))
                    if option:
                        pending.append((fact, *option))
    await _resolve_pending(pending, config, cache)


async def _resolve_pending(pending, config, cache):
    unseen = list(dict.fromkeys(item for _, item, _ in pending if item not in cache))
    candidates = {f"fact_{i}": item for i, item in enumerate(unseen)}
    accepted = await jev.verify(PROFILE_ID, config, candidates)
    cache.update({item: key in accepted for key, item in candidates.items()})
    for fact, item, span in pending:
        if cache[item]:
            fact.source = fact.source.model_copy(update={"quote": span})


async def _retry_money(report: FinancialManagerReport, pages: list[ReportPage], config: dict,
                       printed: dict[int, PageAmounts], *, verification=None, cache=None, **context) -> None:
    pending = _money_retry_targets(report, len(pages))
    if not pending:
        return
    targets = dict(enumerate(pending, 1))

    def option(target, fact):
        source = _source(fact.source, len(pages)) or {}
        if (fact.value is None or source.get("page") not in target.pages
                or any(_normalize(source.get(k, "")) != label for k, label in target.labels.items())):
            return None
        return _cell_option(target.context["section"], target.row, target.field, fact,
                            source, printed.get(source["page"]))

    def accepted_cells(cells, *, preview=False):
        # Use the same targets, evidence and column checks before accepting a
        # model reply and before applying it. Validation must not mutate rows.
        accepted = []
        counts = Counter(cell.target_id for cell in cells)
        for cell in cells:
            target = targets.get(cell.target_id)
            if target is None or counts[cell.target_id] != 1:
                continue
            if preview and field_review.current.get() and cell.fact.value is not None:
                accepted.append((target, cell))
                continue
            if preview and verification and option(target, cell.fact):
                accepted.append((target, cell))
                continue
            value, source, _ = _fact(cell.fact, len(pages))
            if (value is None or source["page"] not in target.pages
                    or not all(key in source for key in CELL_LABELS)
                    or _money_column(source["column"]) != target.field
                    or source["page"] not in printed
                    or not printed[source["page"]].confirms(target.row, target.field, source, value)
                    or any(_normalize(source[key]) != label for key, label in target.labels.items())):
                path = f"{target.context['section']}/rows/{target.context['row_index'] - 1}/{target.field}"
                if preview or not field_review.reject(
                    path, cell.fact.value, cell.fact.source.quote if cell.fact.source else "",
                    "Источник суммы не соответствует запрошенной ячейке.",
                ):
                    continue
            accepted.append((target, cell))
        return accepted

    # Text reports keep all pages. For image-only reports retain the targeted image request.
    inputs = pages
    if any(page.image is not None for page in pages):
        requested_pages = set().union(*(target.pages for target in pending))
        inputs = [page for page in pages if page.number in requested_pages]
    response = await _ask(
        MoneyRetry, RETRY_MONEY, inputs, config,
        task="financial_manager_report_money_retry", accepted_cells=lambda cells: accepted_cells(cells, preview=True), **context,
        targets=[
            {"target_id": target_id, "field": target.field, "pages": sorted(target.pages),
             "location": target.labels, **target.context}
            for target_id, target in targets.items()
        ],
    )
    try:
        response = MoneyRetry.model_validate(response)
    except ValidationError:
        return
    if verification and not field_review.current.get():
        disputed = [(cell.fact, *candidate) for target, cell in accepted_cells(response.cells, preview=True)
                    if (candidate := option(target, cell.fact))]
        await _resolve_pending(disputed, verification, cache if cache is not None else {})
    for target, cell in accepted_cells(response.cells):
        setattr(target.row, target.field, cell.fact)


def _row(row: BaseModel, page_count: int, section_source: dict | None,
         printed: dict[int, PageAmounts] | None) -> tuple[dict, bool]:
    values, sources, reasons = {}, {}, {}
    uncertain = False
    # Prefer the row's own source. Property and sales rows identify the object by name.
    anchor = getattr(row, "source", None) or getattr(getattr(row, "name", None), "source", None)
    location = _source(anchor, page_count) or {}
    table = location.get("table") or (section_source or {}).get("table")
    for key, fact in row:
        if isinstance(fact, Fact):
            value, source, reason = _fact(fact, page_count, key)
            if value is not None and isinstance(fact, Fact[Money]):
                for axis, label in (("table", table), ("row", location.get("row"))):
                    if label and axis in source and _normalize(source[axis]) != _normalize(label):
                        value, reason = None, "unsupported_source"
                        break
                page = (printed or {}).get(source["page"])
                if value is not None and page and not page.confirms(row, key, source, value):
                    value, reason = None, "unsupported_source"
            values[key] = value
            if source:
                sources[key] = source
            if reason:
                reasons[key] = reason
                uncertain |= reason in UNCERTAIN_REASONS
        elif isinstance(fact, Source):
            values[key] = _source(fact, page_count)
            uncertain |= values[key] is None
        else:
            values[key] = fact
    values["sources"] = sources
    values["null_reasons"] = reasons
    return values, uncertain


_ABSENCE = (
    r"(?:нет|отсутству(?:ет|ют)|не (?:имеется|имеются|имеет|было|выявлен\w*|обнаружен\w*|"
    r"установлен\w*|проводил\w*|осуществлял\w*|поступал\w*|предъявлял\w*|зарегистрирован\w*))"
)
_DECLARATION_SUBJECTS = {
    "property_inventory": r"(?:имуществ\w*|актив\w*|объект\w*|конкурсн\w* масс\w*)(?: должника)?",
    "property_sales": (r"(?:продаж\w*|реализаци\w*|торг(?:и|ов|ах)|реализован\w*)"
                       r"(?: (?:по продаже |по реализации )?имуществ\w*(?: должника)?)?"),
    "creditor_register": r"(?:реестр\w* )?(?:требовани\w*(?: кредитор\w*)?|кредитор\w*|реестр\w*)",
    "current_payments": r"текущ\w* (?:платеж\w*|обязательств\w*|расход\w*|требовани\w*)",
}


_REPORT_PERIOD = (
    r"(?:за отчетный период|в отчетном периоде|(?:по состоянию )?на "
    r"(?:дату (?:составления )?отчета|\d{1,2}[./-]\d{1,2}[./-]\d{4}(?: года)?))"
)
_CLAUSE_BREAK = r"[!?;]|\.(?!\d)"


def _declared_empty(name: str, quote: str, page: str | None) -> bool:
    # Only an explicit declaration counts. "Payments settled, no balance" reports payments.
    subject = _DECLARATION_SUBJECTS[name]
    separator = r"(?: +| *[:-] *)"
    separator = rf"(?: {_REPORT_PERIOD})?{separator}"
    core = rf"(?:{subject}{separator}{_ABSENCE}|{_ABSENCE}{separator}{subject})"
    declaration = rf"(?:{_REPORT_PERIOD}[:,]? )?{core}(?: {_REPORT_PERIOD})?"
    for clause in re.split(_CLAUSE_BREAK, quote):
        if re.fullmatch(declaration, clause.strip()):
            # Keep wrapped qualifiers with the sentence. A preceding numeric table row may end at a newline.
            return page is None or (_contains_quote(_normalize(page), quote) and any(
                _normalize(part) == clause.strip()
                for part in re.split(_CLAUSE_BREAK + r"|\r?\n[ \t]*\r?\n|(?<=\d[.,]\d\d)[ \t]*[\r\n]+", page)
            ))
    return False


def _page_amounts(pages: list[ReportPage], incomplete: list[ReportPage]) -> dict[int, PageAmounts]:
    unread = {p.number for p in incomplete}
    return {p.number: PageAmounts(p.native_text) for p in pages if p.number not in unread}


def _row_has_value(row: BaseModel, values: dict) -> bool:
    # Metadata such as row_kind or a table heading is not a reported value.
    return any(isinstance(fact, Fact) and values[field] is not None
               for field, fact in row)


def _section(name: str, section: Section, page_count: int, texts: dict[int, str] | None = None,
             printed: dict[int, PageAmounts] | None = None) -> tuple[dict, str | None]:
    status, source, rows, uncertain = section.status, _source(section.source, page_count), [], False
    for index, row in enumerate(section.rows):
        result, row_uncertain = _row(row, page_count, source, printed)
        if field_review.current.get():
            for key, cell in row:
                if not isinstance(cell, Fact) or result[key] is not None:
                    continue
                reason = result["null_reasons"].get(key)
                quote = cell.source.quote if cell.source else ""
                if field_review.reject(f"{name}/rows/{index}/{key}", cell.value, quote,
                                       MISSING_REASONS.get(reason) or "Не подтверждён источник ячейки."):
                    result[key] = cell.value
                    result["null_reasons"].pop(key, None)
            row_uncertain = any(r in UNCERTAIN_REASONS for r in result["null_reasons"].values()) or any(
                isinstance(cell, Source) and result[key] is None for key, cell in row
            )
        rows.append(result)
        uncertain |= row_uncertain or not _row_has_value(row, result)
    quote = _normalize(source.get("quote", "")) if source else ""
    page = texts.get((source or {}).get("page"), "") if texts is not None else None
    conflict = (status == "none_declared" and (rows or not _declared_empty(name, quote, page))
                or status in {"unreadable", "not_found"} and rows)
    if conflict and field_review.reject(
        f"{name}/status", status, section.source.quote if section.source else "",
        "Статус раздела противоречит строкам или не подтверждён цитатой.",
    ):
        issue = "В разделе остались неоднозначные или нечитаемые ячейки." if uncertain else None
        return {"status": status, "source": source, "rows": rows}, issue
    if conflict or status == "listed" and (not rows or uncertain):
        status = "partial"
    issue = {
        "partial": "Раздел прочитан частично или содержит неподтверждённые ячейки.",
        "unreadable": "Раздел найден, но не читается.",
        "not_found": "Раздел не найден в исходном отчёте.",
    }.get(status)
    return {"status": status, "source": source, "rows": rows}, issue


def _has_required_value(name: str, node: object, texts: dict[int, str], printed: dict[int, PageAmounts]) -> bool:
    if field_review.current.get():
        if isinstance(node, Fact) and node.value is not None and node.value != "":
            return True
        if isinstance(node, Section) and node.status == "none_declared" and not node.rows:
            return True
        if isinstance(node, Section) and any(
            isinstance(cell, Fact) and cell.value is not None for row in node.rows for _, cell in row
        ):
            return True
    if isinstance(node, Fact):
        return _header_fact(name, node, len(texts), texts)[0] is not None
    if isinstance(node, Section):
        if node.rows:
            # Keep partial evidence for cell-level corrections, but retry a table of placeholders.
            source = _source(node.source, len(texts))
            return any(_row_has_value(row, _row(row, len(texts), source, printed)[0]) for row in node.rows)
        return _section(name, node, len(texts), texts)[0]["status"] == "none_declared"
    return False


def _missing_fields(report: FinancialManagerReport, profile: dict, texts: dict[int, str],
                    printed: dict[int, PageAmounts]) -> dict:
    return {
        name: (spec.rebuild_annotation(), ...)
        for name, spec in FinancialManagerReport.model_fields.items()
        if profile["fields"][name].get("required")
        and not _has_required_value(name, getattr(report, name, None), texts, printed)
    }


def build_fields(report: FinancialManagerReport | None, page_count: int, profile: dict, *,
                 texts: dict[int, str] | None = None, printed: dict[int, PageAmounts] | None = None) -> dict:
    fields = {}
    for name, cfg in profile["fields"].items():
        if name == "report_text_complete":
            continue
        node = getattr(report, name, None)
        evidence, issue = None, None
        if isinstance(node, Fact):
            value, evidence, reason = _header_fact(name, node, page_count, texts)
            reasoning = MISSING_REASONS.get(reason) if reason else evidence.get("quote")
            if value is None and (cfg.get("required") or reason in UNCERTAIN_REASONS):
                issue = reasoning
            if value is None and field_review.reject(name, node.value, node.source.quote if node.source else "",
                                                     reasoning or "Поле отчёта не подтверждено источником."):
                value, issue = node.value, None
        elif isinstance(node, Section):
            value, issue = _section(name, node, page_count, texts, printed)
            reasoning = issue
        elif report is None:
            value = None
            reasoning = issue = "Argon не вернул пригодный структурированный результат."
        else:
            value = None
            reasoning = issue = "Argon не вернул значение поля." if cfg.get("required") else None
        fields[name] = {
            "value": value, "source": "document" if evidence or isinstance(node, Section) else None,
            "extraction_method": "llm", "reasoning": reasoning,
        }
        if evidence:
            fields[name]["evidence"] = evidence
        if issue:
            fields[name]["validation_issue"] = issue
    return fields


def _page_text(page: ReportPage, parsed: PageText | None) -> tuple[str, bool]:
    if page.image is None:
        return page.native_text, True
    if not page.native_text and parsed and parsed.status == "blank" and not (parsed.text or "").strip():
        return "", True
    if parsed and parsed.status in {"readable", "partial"} and (parsed.text or "").strip():
        text = parsed.text
        if page.native_text and _normalize(page.native_text) not in _normalize(text):
            text += "\n" + page.native_text
        if parsed.status == "readable":
            return text, True
        return text + "\n[Страница прочитана частично]", False
    if page.native_text:
        return page.native_text + "\n[Страница прочитана частично]", False
    return "[Текст страницы не получен]", False


def _read_report_pages(storage_path: str, content_type: str, source_text: str | None) -> list[ReportPage]:
    if source_text is not None:
        if not source_text.strip():
            raise ValueError("В документе отчёта нет читаемого текста.")
        return [ReportPage(1, source_text, None)]
    if content_type == "image":
        from ocr_platform.services.passport_vision_service import _document_images

        return [ReportPage(number, None, part) for number, part in enumerate(_document_images(storage_path), 1)]
    return read_pdf(storage_path)


def _valid_transcripts(payload: dict, expected: set[int]) -> dict[int, PageText]:
    items = payload.get("pages")
    if not isinstance(items, list):
        return {}
    # Do not let an omitted, duplicate or invalid ID discard other pages in the batch.
    records = [item for item in items if isinstance(item, dict) and type(item.get("page")) is int]
    counts = Counter(item["page"] for item in records)
    parsed = {}
    for item in records:
        number = item["page"]
        if number in expected and counts[number] == 1:
            try:
                parsed[number] = PageText.model_validate(item)
            except ValidationError:
                continue
    return parsed


def _merge_transcripts(parsed: dict[int, PageText], pages: list[ReportPage], payload: dict) -> None:
    for number, item in _valid_transcripts(payload, {p.number for p in pages}).items():
        previous = parsed.get(number)
        if previous and previous.status == "partial" and (previous.text or "").strip():
            if item.status not in {"readable", "partial"} or not (item.text or "").strip():
                continue
            # A different fragment marked readable cannot invalidate earlier literal evidence.
            fragments = _normalize(previous.text).split("[неразборчиво]")
            reread = _normalize(item.text)
            if any(part.strip() not in reread for part in fragments):
                continue
        parsed[number] = item


def _assemble(pages: list[ReportPage], parsed: dict[int, PageText]) -> tuple[list[ReportPage], list[ReportPage]]:
    text_pages, incomplete = [], []
    for page in pages:
        text, complete = _page_text(page, parsed.get(page.number))
        text_pages.append(ReportPage(page.number, text, None))
        if not complete:
            incomplete.append(page)
    return text_pages, incomplete


async def _extract_report(pages: list[ReportPage], profile: dict, config: dict, **context):
    scans = [page for page in pages if page.image is not None]
    scanned = len(scans) == len(pages)
    parsed: dict[int, PageText] = {}
    if scanned:
        primary = await _ask(ScannedReport, EXTRACT_REPORT + "\n" + TRANSCRIBE_PAGES, scans, config,
                             task="financial_manager_report_fields", **context)
        _merge_transcripts(parsed, scans, primary)
    else:
        missing = scans
        for _ in range(2):
            if not missing:
                break
            payload = await _ask(Transcription, TRANSCRIBE_PAGES, missing, config,
                                 task="financial_manager_report_transcription", **context)
            _merge_transcripts(parsed, missing, payload)
            _, missing = _assemble(missing, parsed)
        text_pages, _ = _assemble(pages, parsed)
        recovery = current_recovery.get()
        if recovery and not recovery.terminal:
            # A failed scan transcription still leaves independent native text.
            # Keep its diagnostic and allow the separate text extraction stage.
            recovery.blocked = False
        primary = await _ask(FinancialManagerReport, EXTRACT_REPORT, text_pages, config,
                             task="financial_manager_report_fields", **context)

    report = FinancialManagerReport.model_construct(**_parse_report_fields(FinancialManagerReport, primary))
    text_pages, incomplete = _assemble(pages, parsed)
    texts = {p.number: p.native_text for p in text_pages}
    # Missing transcripts cannot disprove a structured field, but still require manual review.
    printed = _page_amounts(text_pages, incomplete)
    inputs = scans if scanned else text_pages
    remaining = MAX_REQUIRED_RETRIES
    case_failure = {}
    # In a scan a field and the page that proves it can arrive on separate attempts.
    proposals: dict[str, list[object]] = {}
    verification = profile.get("models", {}).get("verification", {})
    cache = {}
    await _verify_report(report, texts, printed, verification, cache)
    while remaining:
        pending = _missing_fields(report, profile, texts, printed)
        if field_review.current.get():
            nulls = {name for name in pending if isinstance(getattr(report, name, None), Fact)
                     and getattr(report, name).value is None}
            # Never certify absence from unread pages. Recover the transcription first.
            retry = set() if incomplete else await field_review.retryable(nulls, document=_numbered_text(text_pages))
            for name in nulls - retry:
                del pending[name]
        # A scan can need both text and fields. Share one budget and request only missing page IDs.
        missing = incomplete if scanned else []
        if not pending and not missing:
            break
        # Recover an entire missing response or an unread scan with the original
        # multimodal contract. A selective case lookup only receives page text.
        separate_case = bool(report.model_fields_set) and not missing and "case_number" in pending
        remaining -= 1
        if not pending:
            payload = await _ask(Transcription, TRANSCRIBE_PAGES, missing, config,
                                 task="financial_manager_report_transcription", **context)
        else:
            prompt = EXTRACT_REPORT + RETRY_REQUIRED
            if missing:
                pending["pages"] = (list[PageText], ...)
                ids = ", ".join(str(p.number) for p in missing)
                prompt += TRANSCRIBE_PAGES + f"\nВ массив pages включи только страницы с номерами {ids}."
            payload = {}
            others = {name: v for name, v in pending.items() if not separate_case or name != "case_number"}
            if others:
                schema = create_model("MissingRequiredReportFields", __base__=ReportModel, **others)
                payload = await _ask(schema, prompt, inputs, config, transcript_pages=missing,
                                     task="financial_manager_report_required_retry", **context)
                if separate_case:
                    payload = {k: v for k, v in payload.items() if k != "case_number"}
        if missing:
            _merge_transcripts(parsed, missing, payload)
            text_pages, incomplete = _assemble(pages, parsed)
            texts = {p.number: p.native_text for p in text_pages}
            printed = _page_amounts(text_pages, incomplete)
        # Re-read pages can both confirm old fields and expose clipped values.
        # Keep their original sources when confirmed and retry newly missing fields.
        if missing:
            await _verify_report(report, texts, printed, verification, cache)
        still_missing = _missing_fields(report, profile, texts, printed)
        if not pending and not still_missing:
            break
        if separate_case and not case_failure and "case_number" in still_missing and any(t.strip() for t in texts.values()):
            from ocr_platform.services.case_lookup import (
                CASE_MODEL,
                case_header,
                court_case_supported,
                has_case_candidate,
            )

            # A cover sheet or an unreadable page may precede the report.
            headings = (ReportPage(p.number, case_header(p.native_text, PROFILE_ID), None)
                        for p in text_pages if p.native_text.strip())
            first = next((p for p in headings if has_case_candidate(p.native_text)), None)
            if first is None:
                page = next(p for p in text_pages if p.native_text.strip())
                first = ReportPage(page.number, case_header(page.native_text, PROFILE_ID), None)
            case_schema = create_model("MissingCaseNumber", __base__=ReportModel, case_number=pending["case_number"])
            # Keep all pages for context. Only the report header can support its case number.
            case_prompt = EXTRACT_REPORT + RETRY_REQUIRED + (
                f"\nИщи номер дела в шапке отчёта на странице {first.number}. "
                "Не используй номера других дел из приложений."
            )
            answer = await _ask(case_schema, case_prompt, text_pages,
                                {**config, "model": CASE_MODEL}, task="financial_manager_report_case_retry",
                                case_failure=case_failure, case_page=first, **context)
            case = _parse_report_fields(case_schema, answer).get("case_number")
            if case and case.value:
                quote = case.source.quote if case.source else ""
                supported = (case.source and case.source.page == first.number and quote
                             and court_case_supported(case.value, quote, first.native_text, PROFILE_ID))
                if supported or field_review.reject("case_number", case.value, quote,
                                                    "Номер дела не подтверждён в шапке отчёта."):
                    payload["case_number"] = answer["case_number"]
        for name in still_missing:
            if name in pending and name in payload:
                proposed = _parse_report_fields(FinancialManagerReport, {name: payload[name]})
                proposals.setdefault(name, []).extend(proposed.values())
            for node in proposals.get(name, ()):
                await _verify_report([(name, node)], texts, printed, verification, cache)
                if _has_required_value(name, node, texts, printed):
                    setattr(report, name, node)
                    break
    if remaining:
        await _retry_money(report, inputs, config, printed, verification=verification, cache=cache, **context)
    return build_fields(report, len(pages), profile, texts=texts, printed=printed), text_pages, incomplete


@recover_fields
async def extract_fields(
    storage_path: str, profile: dict, *, document_id=None, pipeline_run_id=None,
    source_text: str | None = None, content_type: str = "pdf",
) -> dict:
    config = extraction_config(profile)
    pages = await asyncio.to_thread(_read_report_pages, storage_path, content_type, source_text)
    fields, text_pages, incomplete = await _extract_report(
        pages, profile, config, document_id=document_id, pipeline_run_id=pipeline_run_id,
    )
    fields["report_text_complete"] = {"value": not incomplete, "source": "document"}
    if incomplete:
        page_list = ", ".join(str(page.number) for page in incomplete)
        issue = f"Полный текст не получен для страниц: {page_list}."
        fields["report_text_complete"].update(reasoning=issue, validation_issue=issue)
    fields["_raw_text"] = source_text if source_text is not None else _numbered_text(text_pages)
    return fields


def field_issues(fields: dict, profile: dict) -> list[ValidationIssue]:
    issues = []
    for name, cfg in profile["fields"].items():
        info = fields.get(name) or {}
        issue = info.get("validation_issue")
        if not issue and (cfg.get("required") and info.get("value") is None
                          or name == "report_text_complete" and info.get("value") is False):
            issue = info.get("reasoning") or "Не получен обязательный результат."
        if issue:
            issues.append(ValidationIssue(code=REVIEW_CODE, field_name=name, severity="error", message=issue))
    return issues
