"""Second opinion on locally grounded candidates. Never generate replacement values."""
from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from datetime import date

import httpx
from ocr_platform.observability.logging import get_logger
from ocr_platform.services.ambiguity_questions import NO_REPORT, QUESTIONS
from ocr_platform.services.llm_gateway import (
    call_llm_json_with_fallback,
    decision_probabilities,
)

logger = get_logger(__name__)
MAX_QUOTE = 1600
RTK2_DOCUMENT_FIELDS = frozenset({"creditor_name", "creditor_application_date", "review_required", "hearing_date"})
DOCUMENT_FIELDS = {("rtk2", name) for name in RTK2_DOCUMENT_FIELDS} | {
    ("procedure_completion", "document_is_completion_act"),
}
_MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"]


@dataclass(frozen=True)
class Candidate:
    field: str
    value: str | bool
    quote: str
    target: str = ""


def _prepare(profile: str, item: Candidate):
    match, unique = QUESTIONS[profile, item.field]
    if not isinstance(item.quote, str) or not isinstance(item.target, str):
        return None
    full_text = (profile, item.field) in DOCUMENT_FIELDS
    if not full_text and (len(item.target) > 300 or not item.quote.strip() or len(item.quote) > MAX_QUOTE):
        return None
    if profile == "rtk3" and item.field in {"priority_queue", "principal_debt", "financial_sanctions"} and not item.target:
        match = match.replace("по договору № target", "по текущему требованию")
        unique = unique.replace("договора № target", "текущего требования").replace(
            "по договору № target", "по текущему требованию")
    if "target" in match and not item.target.strip():
        return None
    state = {"value": item.value}
    if not full_text:
        state["quote"] = item.quote
    if item.target:
        state["target"] = item.target
    if item.field == "creditor_application_date":
        day, month, year = map(int, item.value.split("."))
        filing = date(year, month, day)
        state["date_words"] = f"{filing.day} {_MONTHS[filing.month - 1]} {filing.year} года"
        match = match.replace("value (date_words)", f"{state['date_words']} ({filing:%d.%m.%Y})")
    if item.field == "case_number" and re.fullmatch(r"А\d{1,3}-\d+/\d{4}", item.value):
        match = match.replace("ли value", f"ли {item.value}")
    if item.field == "procedure_type":
        topic = {"РИ": "реализации имущества", "РД": "реструктуризации долгов"}[item.value]
        match = match.replace("{процедура}", topic)
    if item.field == "early_report_required" and item.value is False:
        match = NO_REPORT
    return state, match, unique


async def verify(profile: str, config: dict, candidates: dict[str, Candidate], *,
                 require_complete: bool = False, availability: dict | None = None,
                 document: str | None = None) -> dict[str, float]:
    """Require every decision requested for a field, independently of other fields in the batch."""
    threshold = config.get("threshold")
    if (not isinstance(threshold, (float, int)) or isinstance(threshold, bool)
            or not .5 < threshold <= 1 or not config.get("model")):
        return {}
    accepted = {}
    # Six candidates per batch. Do not let a long provider-generated list
    # consume the worker deadline. Unchecked candidates remain unconfirmed.
    keys = list(candidates)[:48]
    for start in range(0, len(keys), 6):
        fields, questions = {}, {}
        for key in keys[start:start + 6]:
            if (profile, candidates[key].field) in DOCUMENT_FIELDS and not (document or "").strip():
                continue
            try:
                prepared = _prepare(profile, candidates[key])
            except (ValueError, KeyError, TypeError):
                continue
            if not prepared:
                continue
            fields[key], match, unique = prepared
            questions[key] = {"type": "noul", "instructions": match.replace("{key}", key)}
            if unique is not None:
                questions[key + "_unique"] = {"type": "noul", "instructions": unique.replace("{key}", key)}
        if not fields:
            continue
        state = {"fields": fields}
        if any((profile, candidates[key].field) in DOCUMENT_FIELDS for key in fields):
            state["document"] = document
        try:
            response = await asyncio.to_thread(
                call_llm_json_with_fallback, task_name=f"{profile}_ambiguity_verification",
                profile_id=profile, provider=config["provider"], request_type="decisions",
                models=[config["model"]], timeout_seconds=float(config["timeout_seconds"]),
                system_prompt="", user_content="" if "document" in state else json.dumps(state, ensure_ascii=False),
                response_schema=questions, decisions_state=state, decisions_questions=questions,
            )
        except (httpx.HTTPError, TimeoutError, ValueError, TypeError, KeyError, RuntimeError) as exc:
            logger.warning("ambiguity_jev_failed", profile=profile, error=type(exc).__name__)
            if availability is not None:
                availability["unavailable"] = True
            break
        if not response or not isinstance(response.parsed, dict):
            if availability is not None:
                availability["unavailable"] = True
            break
        scores = decision_probabilities(response.parsed, list(questions))
        if availability is not None and len(scores) != len(questions):
            availability["unavailable"] = True
        if require_complete and (len(scores) != len(questions) or len(fields) != len(candidates)):
            return {}
        for key in fields:
            score = scores.get(key, 0)
            if key + "_unique" in questions:
                score = min(score, scores.get(key + "_unique", 0))
            if score >= threshold:
                accepted[key] = score
        if len(scores) != len(questions):
            break
    return accepted
