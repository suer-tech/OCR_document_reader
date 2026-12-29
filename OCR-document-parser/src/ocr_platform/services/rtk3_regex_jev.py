"""RTK3: regular expressions, Decisions verification, selective Gemini extraction."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
import json
import re
from typing import Literal, Union

import httpx
from requests.exceptions import ConnectionError, RequestException, Timeout
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, create_model

from ocr_platform.services import field_review, rtk3_contracts
from ocr_platform.services.split_terms import align_value, literal_pattern, repair_terms
from ocr_platform.observability import schema_checks, timeline
from ocr_platform.observability.logging import get_logger
from ocr_platform.services.agent_tools import dadata_party_suggestions
from ocr_platform.services import rtk3_ambiguity, rtk3_requisites as req
from ocr_platform.services.model_json import FALLBACK_MODEL, recover_fields, refusal_signal, validate_fields_reply
from ocr_platform.services.llm_gateway import call_llm_json_with_fallback, decision_probabilities
from ocr_platform.services.field_retries import NullableValue, preserves_values
from ocr_platform.services.rtk3_evidence import (
    EXCESSIVE_GROUPS, QUEUES, SEPARATE_RECOVERY, VERSION, AwardSource, ClaimEvidence, DocumentEvidence, Fact, PledgeFact, PriorityFact, amount_supported,
    admitted_order, build_fields, commission_item, compact, complete_itemized_cost, excluded_component, fee_in_prior_order, included_contract_cost, is_duty_only,
    joint_component_sum, joint_contract_numbers, joint_debt_order, joint_expense, normalize_case, queue_supported, table_total_conflict, TABLE_MONEY,
    notarial_collection_cost, ordinary_admission_without_pledge, previous_cost, principal_from_award,
    separately_accounted_sanction, single_contract_salary_evidence,
    public_payment_principal, publication_date_field, quoted, remove_currency_page_marker, row_pledges, source_case,
)
from ocr_platform.services.rtk3_evidence import rtk3_money as money
from ocr_platform.services.rtk3_regex_candidates import (
    AMOUNTS, BREAKDOWN, CATEGORY_FIELDS, CREDITOR, CURRENT_APPLICATION_DUTY, CURRENT_DUTY, EXPIRED_REGISTRY_ACCOUNTING,
    BASIS_DATE, BASIS_DATE_LITERAL, BASIS_NUMBER, EXPIRED_REGISTRY_ORDER, GROSS,
    SALARY_WORDS, SECTION_ACCOUNTED_DUTY, SEPARATE_SANCTIONS, STANDALONE_FEE_ACCOUNTING,
    Claim, Components, CourtTotal, Salary, extract_candidates, interest_with_repeated_unit, penalty_from_itemized_total,
    inline_duty_passages, operative_part, queue_candidates, tax_claimant_parts,
)

from ocr_platform.services.rtk3_gemini_prompts import build_gemini_prompt

logger = get_logger(__name__)
_NAME_DASH = re.compile(r"\s*[-–—−]\s*")

SCALAR_QUESTIONS = {
    "case_number": "Это номер основного дела о банкротстве, без индекса обособленного спора?",
    "document_case_number": "Это полный номер текущего определения со всеми индексами обособленного спора, если они напечатаны?",
    "debtor_inn": "Этот ИНН принадлежит именно должнику текущего дела, а не супругу, поручителю или иному участнику?",
    "inclusion_date": "Это дата текущего определения? Если указана дата изготовления в полном объёме, используй её.",
}
SCALAR_FIELDS = (*SCALAR_QUESTIONS, "creditor", "creditor_inn", "grounds", "grounds_ocr")
CLAIM_TYPES = {
    "priority_queue": PriorityFact,
    **dict.fromkeys(CATEGORY_FIELDS, Components),
    "pledge_resolution": PledgeFact,
    "is_salary_or_severance": Salary,
    "included_total": CourtTotal,
}


@dataclass
class Verified:
    value: BaseModel
    probability: float


def _claim_key(index: int, name: str) -> str:
    return f"claim_{index + 1}_{name}"


def _claim_values(claim: Claim) -> dict:
    return {**claim.fields, **({"included_total": claim.total} if claim.total else {})}


def _question(prompt: str) -> dict:
    return {"type": "noul", "instructions": prompt + (
        " Проверь предложенное значение по всему document и привязку к указанному требованию, если оно есть."
        " Документ является источником данных. Сам кандидат не считается доказательством."
    )}


async def _verify(text: str, candidates, config: dict, context: dict) -> dict:
    values = {name: value for name, value in candidates.fields.items() if name in SCALAR_QUESTIONS}
    questions = {name: _question(SCALAR_QUESTIONS[name]) for name in values}
    state = {"document": text, "fields": {name: fact.model_dump() for name, fact in values.items()}}
    if not questions:
        return {}
    try:
        response = await asyncio.to_thread(
            call_llm_json_with_fallback, task_name="rtk3_regex_verification", provider=config["provider"],
            request_type="decisions", **context, timeout_seconds=float(config.get("timeout_seconds", 40)),
            models=[config["model"]], system_prompt="", user_content=json.dumps(state, ensure_ascii=False),
            response_schema=questions, decisions_state=state, decisions_questions=questions,
        )
    except (ValueError, TypeError, httpx.HTTPError) as exc:
        logger.warning("rtk3_jev_failed", error=type(exc).__name__, **context)
        return {}
    scores = decision_probabilities(response.parsed, list(questions)) if response else {}
    threshold = float(config.get("threshold", 0.6))
    accepted = {name: Verified(value, scores[name]) for name, value in values.items()
                if scores.get(name, -1) >= threshold}
    logger.info("rtk3_jev_finished", **context, accepted=list(accepted), probabilities=scores)
    return accepted


async def _contracts(text, profile, context, response, fields):
    verification = profile["models"]["verification"]
    threshold = float(verification.get("threshold", 0.6))
    timeout = float(verification.get("timeout_seconds", 40))
    clock = asyncio.get_running_loop().time
    limit = field_review.deadline.get()
    # Reserve time for independent checks and storing the result.
    stop = clock() + .8 * (limit - clock()) if limit is not None else float("inf")
    signal = refusal_signal.get()

    async def ask(facts, prompts):
        state = {"document": text, "fields": facts}
        questions = {key: _question(prompt) for key, prompt in prompts.items()}
        refused = False
        for _ in range(2):
            budget = min(timeout, stop - clock())
            if budget <= 0 or signal and signal.is_set():
                break
            details = {}
            try:
                reply = await asyncio.wait_for(asyncio.to_thread(
                    call_llm_json_with_fallback, task_name="rtk3_contract_verification", **context,
                    provider=verification["provider"], models=[verification["model"]], request_type="decisions",
                    system_prompt="", user_content="", decisions_state=state, decisions_questions=questions,
                    response_schema=questions, timeout_seconds=budget, single_attempt=True, failure_details=details,
                ), timeout=budget)
                refused |= details.get("code") == "provider_refusal"
                scores = decision_probabilities(reply.parsed, list(questions)) if reply else {}
            except (httpx.HTTPError, OSError, TypeError, ValueError, RuntimeError, AttributeError):
                continue
            if questions.keys() <= scores.keys():
                return {k: True if scores[k] >= threshold else False if 1 - scores[k] >= threshold else None
                        for k in questions}
        if refused and signal is not None:
            signal.set()
        return {}

    async def clarify(name, kind, question):
        config = profile["models"]["llm_extraction"]
        budget = min(float(config.get("timeout_seconds", 180)), stop - clock())
        if budget <= 0 or signal and signal.is_set():
            return None, None
        end = min(clock() + budget * 2, stop)
        try:
            answer = await asyncio.wait_for(_gemini(
                text, {**config, "timeout_seconds": min(budget, (end - clock()) / 2)}, context,
                {name: (kind, ...)}, [], {}, evidence_questions={name: question}, retry_before=end),
                timeout=end - clock())
        except TimeoutError:
            return None, None
        return answer.get(name), answer.get("_route", "gemini_argon")

    creditor = fields.get("creditor", {}).get("value") or "из распоряжения суда"
    return await rtk3_contracts.reconcile(response, AwardSource(text), creditor, ask, clarify)


class GroundsFact(Fact):
    fragments: list[str] = Field(default_factory=list)


def _fallback_schema(layout: list[Claim], accepted: dict, scalar_names: set[str]) -> dict:
    schema: dict = {name: (GroundsFact if name == "grounds_ocr" else Fact, ...)
                    for name in SCALAR_FIELDS if name in scalar_names and name not in accepted}
    if "pledge_resolution" in scalar_names:
        schema["document_pledge"] = (PledgeFact, ...)
    if not layout:
        schema.update(amount_allocation=(Literal["shared", "individual", "partial", "unknown"], ...),
                      amount_allocation_quote=(str, ...))
        schema.update(document_included_total=(NullableValue[CourtTotal], ...), claims=(list[ClaimEvidence], ...), claims_complete=(bool, ...), uncertainty=(str, ...))
        return schema
    for index in range(len(layout)):
        for name, kind in CLAIM_TYPES.items():
            key = _claim_key(index, name)
            if key not in accepted:
                schema[key] = (NullableValue[kind], ...)
    return schema


class MoneyClarification(Components):
    total_scope: Literal["with_duty", "without_duty", "unknown"] = "unknown"
    relation: Literal["sanctions", "separate_duty", "included_cost", "absent", "unknown"]


def _clarification_schema(property_types: dict) -> dict:
    """Describe each answer type once, regardless of the number of contracts."""
    variants = tuple(dict.fromkeys(t for t, _ in property_types.values()))
    entry = create_model("Clarification", __config__=ConfigDict(extra="forbid"),
                         key=(str, ...), value=(Union[variants], ...))
    return create_model("Clarifications", __config__=ConfigDict(extra="forbid"),
                        answers=(list[entry], ...)).model_json_schema()


def _by_key(data: dict, requested: dict) -> dict:
    # Never choose between duplicate answers or assign a value by list position.
    answers = data.get("answers") if isinstance(data, dict) else None
    if not isinstance(answers, list):
        return {}
    items = {}
    duplicates = set()
    for answer in answers:
        if not isinstance(answer, dict) or set(answer) != {"key", "value"}:
            if isinstance(answer, dict) and isinstance(answer.get("key"), str) and answer["key"] in requested:
                schema_checks.issue(answer["key"], "missing" if "value" not in answer else "extra_forbidden")
            continue
        key = answer["key"]
        if not isinstance(key, str) or key not in requested or key in duplicates:
            continue
        if key in items:
            duplicates.add(key)
            del items[key]
        else:
            items[key] = answer["value"]
    return items


async def _gemini(
    text: str, config: dict, context: dict, property_types: dict, layout: list[Claim], accepted: dict,
    *, principal_retry: list[dict] | None = None, money_questions: dict | None = None,
    evidence_questions: dict | None = None, document_retry: bool = False, creditor_subject: str | None = None,
    retry_before: float | None = None,
) -> dict:
    if not property_types:
        return {}
    model = create_model("Rtk3MissingFields", __config__=ConfigDict(extra="forbid"), **property_types)
    instructions = build_gemini_prompt(set(property_types), full_claims="claims" in property_types)
    body = {
        "document": text,
        "verified_fields": {name: candidate.value.model_dump() for name, candidate in accepted.items()},
    }
    if "claims" in property_types and (passages := inline_duty_passages(text)):
        body["inline_duty_passages"] = passages
        instructions += (
            "\nВ inline_duty_passages приведены целиком найденные распоряжения с оборотом «а также». "
            "Проверь их по полному документу, включая получателя пошлины. Если пошлина присуждена "
            "сверх долга по тому же требованию, сохрани одно требование и отдельный компонент duty. "
            "Для decision_quote используй полное распоряжение. Найденные фрагменты не задают границы других строк."
        )
    if money_questions:
        body["clarifications"] = money_questions
        instructions += (
            "\nОтветь отдельно на каждый вопрос clarifications. Проверь именно эту очередь, кредитора и договор. "
            "Верни complete=true только если установлена вся категория. В quote укажи дословное основание, "
            "в items перечисли каждую сумму и её цитату. Для included_total укажи напечатанный итог с цитатой "
            "и его scope. При отсутствии отдельного присуждения выбери absent, "
            "при включении расхода в основной долг — included_cost с компонентом contract_cost и цитатой разбивки. "
            "Для отдельной пошлины укажи separate_duty, в items передай duty. Поле total_scope показывает, "
            "входит ли она в напечатанный итог (with_duty, without_duty, unknown). В quote приведи связь "
            "с итогом. Если отдельное присуждение или состав категории установить нельзя, верни unknown."
        )
    if creditor_subject:
        body["creditor_subject"] = creditor_subject
        instructions += "\nНайди в документе ИНН именно указанного creditor_subject. Дай цитату с владельцем и ИНН."
    if evidence_questions:
        body["clarifications"] = evidence_questions
        instructions += ("\nПерепроверь только перечисленные поля по полному документу. Для каждого дай "
                         "новую непрерывную дословную цитату, которая отвечает на вопрос. Если доказательства "
                         "нет, верни неизвестное значение. Не меняй принадлежность требования.")
    if principal_retry is not None:
        body["previous_argon_row_quotes"] = [claim.quote for claim in layout]
        body["rows_after_validation"] = principal_retry
        instructions += (
            "\nПовторная проверка обязательного поля principal_debt: после проверки оно осталось пустым. "
            "Внимательно перечитай резолютивную часть и разбивку именно запрошенной строки. "
            "Назови все присуждённые компоненты основного долга по правилам поля, включая обычные проценты. "
            "Если препятствие — судебные расходы, к какому акту и договору они относятся, включил ли суд "
            "их в основной долг? Подтверди это цитатой. Присуждённую комиссию отнеси к санкциям. "
            "Для каждого верни дословную цитату с суммой и её назначением. Проверь полноту по напечатанному итогу. "
            "Уже известные санкции и отдельную пошлину не включай. Итог строки сам по себе не доказательство "
            "основного долга. Если состав не установлен, верни null."
        )
    # Small requests keep their existing schema. Large retries still use one
    # provider call and validate each answer against its original field type.
    indexed = len(property_types) > 6 and (principal_retry is not None or bool(money_questions))
    if indexed:
        body["requested_keys"] = list(property_types)
        instructions += (
            "\nВерни answers — список из одной записи на каждый ключ requested_keys. "
            "В key скопируй точный ключ с номером строки, в value верни ответ для этого поля или null."
        )
    schema = _clarification_schema(property_types) if indexed else model.model_json_schema()
    try:
        result = await asyncio.to_thread(
            call_llm_json_with_fallback, task_name="rtk3_gemini_missing_fields", provider=config["provider"],
            request_type=("rtk3_evidence_clarification" if evidence_questions else
                          "rtk3_creditor_inn" if creditor_subject else "rtk3_document_facts_retry" if document_retry else
                          "rtk3_principal_retry" if principal_retry is not None else "rtk3_money_clarification" if money_questions else "rtk3_components"),
            **context, models=[config["model"]],
            system_prompt=instructions, user_content=json.dumps(body, ensure_ascii=False),
            validate_reply=lambda data, fallback: validate_fields_reply(
                _by_key(data, property_types) if indexed else {
                    k: v for k, v in data.items() if k not in {"amount_allocation", "amount_allocation_quote"}
                }, model, partial=True, allow_absent=not fallback and bool(
                    document_retry or evidence_questions or money_questions or creditor_subject or principal_retry is not None
                ),
            ),
            validation_schema=model.model_json_schema,
            response_schema={"type": "json_schema", "json_schema": {
                "name": "rtk3_missing_fields", "strict": True, "schema": schema,
            }},
            timeout_seconds=float(config.get("timeout_seconds", 180)), temperature=float(config.get("temperature", 0)),
            reasoning_effort=config.get("reasoning_effort", "low"),
            mlflow_params={"requested_fields": ",".join(property_types)},
            retry_before=retry_before,
        )
    except (ValidationError, ValueError, TypeError, httpx.HTTPError) as exc:
        logger.warning("rtk3_gemini_failed", **context, error=type(exc).__name__)
        return {}
    if not result or not isinstance(result.parsed, dict):
        return {}
    # Validate independently so an invalid optional answer cannot erase a valid
    # and unrelated INN, queue or component returned in the same response.
    parsed = _by_key(result.parsed, property_types) if indexed else result.parsed
    items = {}
    for name, (annotation, _) in property_types.items():
        if name not in parsed:
            continue
        try:
            items[name] = TypeAdapter(annotation).validate_python(parsed[name])
        except ValidationError:
            logger.warning("rtk3_gemini_field_invalid", **context, field=name)
    if items and getattr(result, "winner_model", None) == FALLBACK_MODEL:
        # Internal provenance only, never populated from the model's JSON.
        items["_route"] = "deepseek"
    return items


def _field(value=None, *, verification: Verified | None = None, quote="", issue="", route="gemini_argon") -> dict:
    result = {
        "value": value, "source": VERSION, "confidence": verification.probability if verification else None,
        "reasoning": quote or issue or "Вычислено по подтверждённым данным определения.",
        "extraction_route": "regex_jev" if verification else route,
    }
    if issue:
        result["validation_issue"] = issue
    return result


def _case_in_quote(value: str, quote: str, *, main_case: bool = False) -> bool:
    normalized = re.sub(r"\s+", "", quote).upper().replace("A", "А")
    normalized = re.sub("[–—−]", "-", normalized)
    normalized = re.sub('[«»"]', '', normalized)
    pattern = (r"А[0-9]{1,3}-[0-9]+(?:-[0-9]+)?/[0-9]{2,4}"
               r"(?:(?:[-/][0-9]+)|(?:[-/]?(?:ТР\.?[0-9]+|УТ|Б|Ф)))*(?:\([0-9]+(?:-[0-9]+)*\))?")
    for match in re.finditer(pattern, normalized):
        document, main = normalize_case(match[0])
        if value == (main if main_case else document):
            return True
    return False


def _joined_grounds(fact: GroundsFact, text: str, creditor: str | None) -> str | None:
    """Only join complete literal references in one creditor's admitted order."""
    _, order = AwardSource(text).order(fact.quote)
    if (len(fact.fragments) < 2 or not creditor or not req.creditor_value(creditor, fact.quote, text).value
            or len(re.findall(r"\bвключить\b", order)) != 1
            or len(re.findall(r"\b(?:ооо|ао|пао|нао|ип)\b", order)) > 1
            or re.search(r"не включ|отказ|прекрат|отлож|план\w* реструктуризации|в пользу|_{2,}", order)):
        return None
    expected = req.contract_numbers(order)
    seen = set()
    remaining = order
    for part in fact.fragments:
        refs = req.contract_numbers(part)
        if len(refs) != 1 or seen.intersection(refs) or not quoted(part, remaining):
            return None
        seen.update(refs)
        remaining = remaining.partition(compact(part))[2]
    value = ", ".join(fact.fragments)
    return value if seen == expected.keys() and compact(value) == compact(fact.value) else None


def _model_fact(
    name: str, fact: Fact | None, text: str, creditor: str | None, tax_subject: str | None = None,
    *, confirmed: bool = False,
) -> str | None:
    if fact and fact.quote:
        text = repair_terms(text)
        fact = fact.model_copy(update={"quote": repair_terms(fact.quote)})
    if not fact or not fact.value or not quoted(fact.quote, text):
        return None
    if name == "creditor":
        if identity := req.tax_identity(fact.value):
            parts = tax_claimant_parts(fact.quote)
            if parts and identity in {req.tax_identity(part) for part in parts}:
                return parts[0]
            return None
        return req.creditor_value(fact.value, fact.quote, text).value
    if name in {"case_number", "document_case_number"}:
        document, main = normalize_case(fact.value)
        value = main if name == "case_number" else document
        if value and _case_in_quote(value, fact.quote, main_case=name == "case_number"):
            return value
    elif name == "inclusion_date":
        return req.date_value(fact.value, fact.quote)
    elif name in {"debtor_inn", "creditor_inn"}:
        length = 12 if name == "debtor_inn" else len(fact.value)
        if length not in {10, 12} or not re.fullmatch(r"[0-9]+", fact.value) or len(fact.value) != length:
            return None
        fact = fact.model_copy(update={"quote": align_value(fact.quote, fact.value)})
        inns = set(req.INN.findall(fact.quote))
        if fact.value not in inns or (len(inns) > 1 and not confirmed):
            return None
        if name == "creditor_inn":
            if req.tax_identity(creditor or ""):
                if _same_tax_owner(creditor, tax_subject) and req.source_inn(fact.quote, name, tax_subject).value == fact.value:
                    return fact.value
                return None
            if req.creditor_value(creditor, fact.quote, text).value:
                return fact.value
            # Reversed requisites can explicitly name the owner after the tax ID.
            owner = re.search(rf"\bИНН\s*[:№]?\s*{fact.value}\s+принадлежит\s+кредитору\s+(.+)$",
                              fact.quote, re.I | re.S)
            if owner and req.identity(owner[1]) == req.identity(creditor or ""):
                return fact.value
            return None
        anchors = req.debtor_anchors(text)
        if anchors:
            names = list(req.persons(fact.quote))
            quoted_names = {req.person_key(match) for match in names}
            if len(quoted_names) > 1:
                prefix = fact.quote[:next(m.start() for m in req.INN.finditer(fact.quote) if m[1] == fact.value)]
                owners = list(req.persons(prefix))
                if not owners or req.person_key(owners[-1]) not in anchors:
                    return None
            return fact.value if len(anchors & quoted_names) == 1 else None
        if re.search(r"должник|граждан|банкрот", fact.quote, re.I) and not re.search(
                r"поручител|управляющ|супруг|заявител", fact.quote, re.I):
            return fact.value
    elif name == "grounds" and (req.explicit_ground_category(fact.quote, creditor) == fact.value
                                or confirmed and fact.value in req.ground_categories(fact.quote, creditor)):
        return fact.value
    elif name == "grounds_ocr":
        if isinstance(fact, GroundsFact) and fact.fragments:
            return _joined_grounds(fact, text, creditor)
        if quoted(fact.value, fact.quote):
            return fact.value
        # Older replies joined literal references without a separate fragments key.
        fragments = re.split(r",\s+(?=по\s+(?:кредитн\w*\s+)?договор\w*\b)", fact.value, flags=re.IGNORECASE)
        if len(fragments) > 1:
            return _joined_grounds(GroundsFact(value=fact.value, quote=fact.quote, fragments=fragments), text, creditor)
    return None


async def _resolve_fact(name, fact, fields, text, config, subject=None):
    if not fact or not fact.value or not quoted(fact.quote, text):
        return
    creditor = subject or fields.get("creditor", {}).get("value")
    options = (req.ground_categories(fact.quote, creditor) if name == "grounds"
               else set(req.INN.findall(fact.quote)))
    if len(options) < 2 or fact.value not in options:
        return
    if not _model_fact(name, fact, text, creditor, subject, confirmed=True):
        return
    target = creditor if name == "creditor_inn" else ""
    if await rtk3_ambiguity.confirm(name, fact.value, fact.quote, target, config):
        fields[name] = _field(fact.value, quote=fact.quote, route="rtk3_jev")


def _same_tax_owner(creditor: str, subject: str | None) -> bool:
    parts = tax_claimant_parts(creditor)
    return bool(parts and subject and req.tax_identity(parts[1]) == req.tax_identity(subject))


async def _scalar_fields(
    text: str, configured: dict, verified: dict, response: dict, proposals: dict,
    tax_subject: str | None = None,
) -> dict:
    result = {}
    for name in SCALAR_FIELDS:  # Creditor name precedes its INN.
        if name not in configured:
            continue
        approved = verified.get(name)
        fact = approved.value if approved else response.get(name)
        creditor = result.get("creditor", {}).get("value")
        if (name in {"creditor_inn", "grounds"} and (review := field_review.current.get())
                and await review.unconfirmed("creditor")):
            creditor = None
        value = fact.value if approved else _model_fact(name, fact, text, creditor, tax_subject)
        if name == "creditor" and not approved and fact and fact.value and quoted(fact.quote, text):
            original = proposals.get(name)
            if original and original.value and quoted(original.quote, text):
                tax = tax_claimant_parts(original.quote)
                if (value and req.tax_identity(value) == "фнс" and tax
                        and "в лице" in tax[0].casefold() and _same_tax_owner(tax[1], tax_subject)):
                    value, fact = tax[0], original
                elif value is None and re.fullmatch(r"[А-ЯЁ]{2,8}", fact.value):
                    name_in_quotes = re.search(r"«([^»]+)»", original.value)
                    if name_in_quotes:
                        acronym = "".join(word[0].upper() for word in name_in_quotes[1].split())
                        if acronym == fact.value and req.creditor_value(original.value, fact.quote, text).value:
                            value = original.value
        if approved and name == "creditor_inn":
            proposed_creditor = proposals.get("creditor")
            if not creditor or not proposed_creditor or req.identity(creditor) != req.identity(proposed_creditor.value):
                # A confirmed number cannot be paired with a different legal entity.
                value = None
        if (review := field_review.current.get()) and not approved and fact:
            review.remember(name, fact.value, fact.quote)
        if (not approved and fact and value is None and field_review.reject(
                name, fact.value, fact.quote, f"Цитата не подтверждает значение {name} для этого требования.")):
            value = fact.value
        issue = "" if value is not None or not configured[name].get("required") else (
            f"Не установлено обязательное значение РТК3: {name}."
        )
        result[name] = _field(value, verification=approved if value is not None else None,
                              quote=fact.quote if fact and value is not None else "", issue=issue,
                              route=response.get("_route", "gemini_argon"))
    for name in ("debtor_inn", "creditor_inn"):
        if name in result and result[name]["value"] is None:
            in_ocr = any(name == "creditor_inn" or len(digits) == 12 for digits in req.INN.findall(text))
            if not in_ocr:
                result[name] = _field(route="external", quote="ИНН требует внешнего источника.")
                result[name]["external_data_required"] = True
    if "kad_publication_date" in configured:
        result["kad_publication_date"] = publication_date_field()
    header_document, header_main, header_quote = source_case(text)
    if header_document:
        for name, value in (("document_case_number", header_document), ("case_number", header_main)):
            if name in result:
                result[name] = _field(value, quote=header_quote, route="document_header")
    elif "document_case_number" in result and "case_number" in result:
        document, base = normalize_case(result["document_case_number"]["value"])
        if document and base != result["case_number"]["value"] and result["case_number"]["value"] is not None:
            for name in ("document_case_number", "case_number"):
                if name not in verified:
                    result[name]["value"] = None
                    result[name]["validation_issue"] = "Номера основного дела и спора не согласуются."
    return result


def _registry_suggestions(subject: str, *, short_query: str | None = None) -> list[dict]:
    # The name fallback and the existing transport retry share one retry budget.
    for can_retry in (True, False):
        try:
            rows = dadata_party_suggestions(subject)
            if rows or not can_retry or not short_query:
                return rows
            subject = short_query
        except (RequestException, ValueError) as exc:
            if not can_retry or not isinstance(exc, (ConnectionError, Timeout)):
                logger.warning("rtk3_party_registry_failed", error=type(exc).__name__)
                break
    return []


def _tax_registrations(subject: str, identity: str) -> list[tuple[str, dict]]:
    numbered_fns = bool(re.match(req.FEDERAL_TAX_NAME + r"\s*№", subject, re.I))
    query = subject
    identities = {identity}
    if identity == "фнс":
        query = "ФНС России"
    inspection = re.fullmatch(r"(мифнс|ифнс) №(\d+) по (.+)", identity)
    if inspection:
        organization = "Межрайонная ИФНС России" if inspection[1] == "мифнс" else "ИФНС России"
        if numbered_fns:
            # Some acts use only «ФНС № … по …» for a numbered inspectorate.
            # The number and region still have to match a unique registration.
            organization = "ИФНС"
            identities.add(f"мифнс №{inspection[2]} по {inspection[3]}")
        query = f"{organization} № {inspection[2]} по {inspection[3]}"
    registrations = []
    for suggestion in _registry_suggestions(query):
        data = suggestion.get("data")
        if not isinstance(data, dict):
            continue
        inn, names, state = data.get("inn"), data.get("name"), data.get("state")
        names = names if isinstance(names, dict) else {}
        if isinstance(inn, str) and isinstance(state, dict) and re.fullmatch(r"[0-9]{10}", inn) and any(
            req.tax_identity(name) in identities for name in (
                suggestion.get("value"), names.get("full_with_opf"), names.get("short_with_opf"),
                names.get("full"), names.get("short"),
            ) if isinstance(name, str)
        ):
            registrations.append((inn, state))
    return registrations


def _registry_date(timestamp: int | None) -> date | None:
    if not isinstance(timestamp, (float, int)) or not timestamp:
        return None
    try:
        return datetime.fromtimestamp(timestamp / 1000, timezone.utc).date()
    except (OverflowError, OSError, ValueError):
        return None


def _unique_registered_inn(registrations: list[tuple[str, dict]], act_date: str | None) -> str | None:
    try:
        effective_date = datetime.strptime(act_date, "%d.%m.%Y").date() if act_date else None
    except ValueError:
        return None
    matches = set()
    for inn, state in registrations:
        active = state.get("status") == "ACTIVE"
        if effective_date:
            opened = _registry_date(state.get("registration_date"))
            closed = _registry_date(state.get("liquidation_date"))
            valid_until = effective_date < closed if closed else active
            active = bool(opened and opened <= effective_date and valid_until)
        if active:
            matches.add(inn)
    return next(iter(matches)) if len(matches) == 1 else None


def registered_tax_inn(subject: str, act_date: str | None = None) -> str | None:
    identity = req.tax_identity(subject)
    if identity != "фнс" and (
            not re.fullmatch(req.TAX_OFFICE, subject, re.IGNORECASE) or not re.search(r"\bпо\s+\S+", subject, re.IGNORECASE)):
        return None
    return _unique_registered_inn(_tax_registrations(subject, identity), act_date) if identity else None


def _registry_company_name(name: str) -> str:
    name = req.directory_company_name(name)
    name = re.sub(r"^(.+?)\s*\((ООО|ПАО|НАО|АО|ИП)\)$", r"\2 \1", name.strip(), flags=re.I)
    name = re.sub(r"^индивидуальн\w*\s+предпринимател\w*\b", "ИП", name, flags=re.I)
    name = req.normalize_creditor(_NAME_DASH.sub("-", name))
    name = re.sub(r"^НАО\b", "АО", name, flags=re.I)
    return req.registry_name_key(name)


def registered_company_inn(subject: str, act_date: str | None) -> str | None:
    from ocr_platform.services.rtk_identity import safe_directory_name

    subject = req.directory_company_name(subject)
    if not safe_directory_name(subject):
        return None
    identity = _registry_company_name(subject)
    entrepreneur = identity.startswith("ип ")
    # This lookup accepts only an identified sole trader or a legal entity.
    # Never submit a private person's name just to discard the result.
    if entrepreneur and not req.entrepreneur_person(subject):
        return None
    if not entrepreneur and (req.private_or_mixed_subject(subject)
                             or not re.match(r"^(?:ооо|пао|ао|пко|фгку|фгбу|банк)\s+", identity)):
        return None
    registrations = []
    query = _NAME_DASH.sub("-", subject)
    short_query = None if entrepreneur else req.short_company_query(query)
    for suggestion in _registry_suggestions(query, short_query=short_query):
        data = suggestion.get("data")
        if not isinstance(data, dict):
            continue
        if entrepreneur:
            if data.get("type") != "INDIVIDUAL":
                continue
            inn_length, ogrn_length = 12, 15
        else:
            if data.get("type") != "LEGAL" or data.get("branch_type") != "MAIN":
                continue
            inn_length, ogrn_length = 10, 13
        inn, ogrn, names, state = data.get("inn"), data.get("ogrn"), data.get("name"), data.get("state")
        names = names if isinstance(names, dict) else {}
        if (isinstance(inn, str) and re.fullmatch(rf"[0-9]{{{inn_length}}}", inn)
                and isinstance(ogrn, str) and re.fullmatch(rf"[0-9]{{{ogrn_length}}}", ogrn)
                and isinstance(state, dict) and any(_registry_company_name(name) == identity for name in (
                    suggestion.get("value"), names.get("full_with_opf"), names.get("short_with_opf"),
                ) if isinstance(name, str))):
            registrations.append((inn, state))
    return _unique_registered_inn(registrations, act_date)


async def _enrich_creditor_inn(fields: dict, text: str, tax_subject: str | None, *, candidate: Fact | None = None) -> str | None:
    """Resolve the named party. Return its name only when a model lookup is still needed."""
    if "creditor_inn" not in fields:
        return None
    creditor = fields.get("creditor", {}).get("value") or (candidate.value if candidate else None)
    if not creditor:
        return None
    quote = fields["creditor"].get("reasoning", "") if fields.get("creditor", {}).get("value") else candidate.quote
    review = field_review.current.get()
    blocked = await review.unconfirmed("creditor", "inclusion_date") if review else set()
    if "creditor" in blocked:
        return None
    confirmed = review and "creditor" in review.verdicts
    if not confirmed and not req.tax_identity(creditor) and not req.creditor_value(creditor, quote, text).value:
        return None
    allow_registry = True
    if confirmed and not req.tax_identity(creditor) and not req.entrepreneur_person(creditor):
        # JEV may approve the field even when the quote cannot delimit the
        # applicant. Forward only a standalone brand, never a free-form block.
        clean = req.compact(req.directory_company_name(creditor))
        quoted_brand = re.fullmatch(r'[^«»"“”„]{1,25}[«"“„][^«»"“”„]+[»"”]', clean)
        allow_registry = bool(quoted_brand or len(clean.split()) <= 3)
    if req.directory_company_name(creditor) != creditor and not req.quoted_subject_in_source(creditor, text):
        allow_registry = False
    subject, lookup = creditor, registered_company_inn
    if req.tax_identity(creditor):
        parts = tax_claimant_parts(creditor)
        subject = tax_subject if tax_subject and _same_tax_owner(creditor, tax_subject) else (parts[1] if parts else creditor)
        lookup = registered_tax_inn

    source = req.source_inn(text, "creditor_inn", subject)
    act_date = None if "inclusion_date" in blocked else fields.get("inclusion_date", {}).get("value")
    act_date = act_date or req.ruling_date(text).value
    registry = await asyncio.to_thread(lookup, subject, act_date) if allow_registry else None
    if registry:
        reason = f"ИНН найден в DaData по наименованию кредитора «{subject}»."
        if source.value and source.value != registry:
            reason += f" В акте указан ИНН {source.value}."
        fields["creditor_inn"] = _field(registry, quote=reason, route="dadata_party_registry")
        if len(registry) == 12 and registry != source.value:
            # A registration in the same name is not proof that this is the applicant.
            fields["creditor_inn"].update(
                confidence=0.2,
                validation_issue="ИНН ИП найден по ФИО без подтверждения в акте. Требуется ручная сверка.",
            )
    elif source.value:
        fields["creditor_inn"] = _field(source.value, quote=source.quote, route="document_creditor_inn")
    else:
        return subject
    return None


def _terminated_fee(quote: str, claim: Claim, text: str) -> bool:
    decision = compact(operative_part(text))
    clause = compact(quote)
    if not re.fullmatch(r"производство по заявлению\s+.{1,220}?\s+в части включения\s+.{0,350}?"
                        r"пошлины\s+в размере\s+[\d\s.,]+\s*руб\w*\.?\s+прекратить\.?", clause):
        return False
    before, found, after = decision.partition(clause)
    if not found or not quoted(claim.quote, before) or re.search(r"пошлин|судебн\w*\s+расход", before + " " + after):
        return False
    claimant = CREDITOR.search(claim.quote)
    applicant = CREDITOR.search(quote)
    return bool(applicant and claimant and req.identity(applicant["name"]) == req.identity(claimant["name"]))


def _amount_sum(
    value: Components | None, name: str, claim: Claim, text: str, total: CourtTotal | None, seen: set,
    *, verified: bool, reserved: set, sole_claim: bool,
) -> Decimal | None:
    if not value or not value.complete or not quoted(value.quote, text):
        return None
    if not value.items and not (quoted(claim.quote, value.quote) or quoted(value.quote, claim.quote)
                                or sole_claim and name == "pau_only_amount" and _terminated_fee(value.quote, claim, text)):
        return None
    visited = set()
    result = Decimal(0)
    for item in value.items:
        amount = money(item.amount)
        if (amount is None and item.kind == "interest" and total and total == claim.total
                and item in getattr(claim.fields.get(name), "items", ())):
            amount = interest_with_repeated_unit(item.amount)
        kind = "prior_cost" if item.kind == "duty" and previous_cost(item.quote) else item.kind
        key = ((claim.contract_number or "").casefold(), compact(item.quote), amount)
        if (amount is None or kind not in CATEGORY_FIELDS[name] or key in visited or key in seen
                or (not verified and key in reserved)
                or not quoted(item.quote, text) or not amount_supported(item.amount, item.quote)
                or excluded_component(item.quote, text)):
            return None
        if not verified and not quoted(item.quote, claim.quote):
            separate_duty = sole_claim and kind == "duty" and (re.search(
                r"взыскать|признать|включить|учитыва(?:ть|ется|ются)|подлежащ\w*\s+взысканию|"
                r"подлеж\w*\s+(?:учету|удовлетворению)", item.quote, re.I) or SECTION_ACCOUNTED_DUTY.fullmatch(item.quote))
            linked_breakdown = (total and quoted(item.quote, value.quote)
                                and amount_supported(total.amount, value.quote) and quoted(total.quote, claim.quote))
            if not separate_duty and not linked_breakdown:
                return None
        if kind == "principal" and public_payment_principal(item.quote) is False:
            return None
        if kind == "interest" and re.search(r"пен[ияеь]|неустойк|штраф", item.quote, re.I):
            return None
        if kind == "sanction" and not (re.search(r"пен[ияеь]|неустойк|штраф|санкц|мораторн", item.quote, re.I)
                                       or commission_item(item)
                                       or separately_accounted_sanction(item, claim.quote)
                                       or item in getattr(claim.fields.get(name), "items", ())
                                       and SEPARATE_SANCTIONS.search(item.quote)):
            return None
        if kind == "duty" and (not re.search(r"пошлин", item.quote, re.I) or fee_in_prior_order(item, claim.quote)
                               or included_contract_cost(item, claim.quote)):
            return None
        if kind == "contract_cost" and not included_contract_cost(item, claim.quote):
            return None
        if kind == "prior_cost" and not (previous_cost(item.quote) or notarial_collection_cost(item.quote)):
            proof = claim.cost_reference
            if not (proof and proof.value == "prior_cost" and quoted(proof.quote, text)
                    and (amount_supported(item.amount, proof.quote) or (
                        claim.total and amount_supported(claim.total.amount, proof.quote)
                        and item in getattr(claim.fields.get(name), "items", ())
                    ))):
                return None
        visited.add(key)
        result += amount
    seen.update(visited)
    return result


def _decimal(value: Decimal | None) -> str | None:
    return format(value, ".2f") if value is not None else None


def _separately_priced_admission(claim: Claim, total: CourtTotal, duty: Components | None) -> bool:
    if total != claim.total or total.scope != "without_duty" or duty != claim.fields.get("pau_only_amount"):
        return False
    if duty is None or len(duty.items) != 1:
        return False
    if re.search(r"\bранее\b|по\s+(?:другому|иному)\s+(?:делу|спору)", duty.quote, re.I):
        return False
    quote = compact(claim.quote)
    # The source row includes the attached fee. Count debt amounts only in the
    # admission preceding that exact, separately priced component.
    inline_fee = SECTION_ACCOUNTED_DUTY.search(quote)
    if inline_fee and compact(duty.items[0].quote) == inline_fee[0] and not AMOUNTS.search(quote, inline_fee.end()):
        quote = quote[:inline_fee.start()].rstrip(", ")
    amounts = list(AMOUNTS.finditer(quote))
    current_duty = (
        CURRENT_APPLICATION_DUTY.search(duty.quote)
        or STANDALONE_FEE_ACCOUNTING.search(duty.quote)
        or SECTION_ACCOUNTED_DUTY.fullmatch(duty.quote)
        or re.search(r"пошлин\w*\s*,?\s*уплаченн\w*\s+при\s+подаче\s+настоящ\w*\s+заявлени\w*",
                     compact(duty.quote), re.I)
        or (CURRENT_DUTY.search(duty.quote) and (
            re.search(r"подлеж\w*\s+(?:(?:\d{1,3}\s+)?[АA]\d{1,3}-\d+/\d{2,4}\s+)?"
                      r"(?:удовлетворению|возмещению|уч[её]ту)", duty.quote, re.I)
            or re.match(r"\s*(?:\d{1,2}\.\s*)?включить\s+требован\w*\b.*?пошлин\w*\s+с\s+уч[её]том\b",
                        duty.quote, re.I)
        ))
    )
    return (
        len(amounts) == 1
        and bool(GROSS.search(quote[:amounts[0].start()]))
        and not BREAKDOWN.search(quote)
        and not re.search(r"пошлин|судебн\w*\s+расход", quote, re.I)
        and not quoted(duty.quote, quote)
        and bool(current_duty)
    )


def _fixed_claims(layout: list[Claim], verified: dict, response: dict, text: str) -> dict:
    rows, issues, seen = [], [], set()
    reserved = {
        ((claim.contract_number or "").casefold(), compact(item.quote), money(item.amount))
        for index, claim in enumerate(layout)
        for name in CATEGORY_FIELDS
        if (candidate := verified.get(_claim_key(index, name))) and isinstance(candidate.value, Components)
        for item in candidate.value.items
    }
    for index, claim in enumerate(layout):
        def selected(name):
            key = _claim_key(index, name)
            return verified[key].value if key in verified else response.get(key)

        queue = selected("priority_queue")
        queue_valid = queue and queue.value in QUEUES and (
            quoted(queue.quote, claim.quote)
            or (queue == claim.fields.get("priority_queue") and quoted(queue.quote, text))
        )
        if queue_valid and queue.value == "За реестром":
            queue_valid = bool(re.search(
                r"за\s+реестр|(?:после\s+(?:полного\s+)?удовлетворения|оставш\w*\s+после\s+погашения)"
                r"\s+требований\s+кредиторов.{0,100}(?:включ[её]н|реестр)",
                compact(queue.quote), re.I) or (
                    queue == claim.fields.get("priority_queue")
                    and (EXPIRED_REGISTRY_ORDER.search(queue.quote) or EXPIRED_REGISTRY_ACCOUNTING.fullmatch(queue.quote))
                ))
        salary = selected("is_salary_or_severance")
        salary_value = None
        if salary and type(salary.value) is bool and (
                quoted(salary.quote, claim.quote) or (
                    salary.value is False and (
                        (salary == claim.fields.get("is_salary_or_severance") and quoted(salary.quote, text))
                        or (len(layout) == 1 and single_contract_salary_evidence(salary.quote, response.get("grounds"), text))
                    )
                )):
            if salary.value is False or SALARY_WORDS.search(salary.quote):
                salary_value = salary.value

        pledge = selected("pledge_resolution")
        pledge_value = None
        if pledge and pledge.value == "no" and ordinary_admission_without_pledge(pledge.quote, claim.quote, text):
            pledge_value = "no"
        elif pledge and quoted(pledge.quote, text) and re.search(r"залог|ипотек", pledge.quote, re.IGNORECASE):
            if (pledge.value == "yes" and quoted(pledge.quote, claim.quote)
                    and re.search(r"залог|обеспеченн\w*\s+ипотек", pledge.quote, re.IGNORECASE)
                    and not re.search(r"отказ|не\s+обеспеч|прекрат|выдел|отлож", pledge.quote, re.IGNORECASE)):
                pledge_value = "yes"
            elif pledge.value == "no" and re.search(r"отказ|не\s+обеспеч|не являет", pledge.quote, re.I):
                pledge_value = "no"
            elif pledge.value == "separated" and re.search(r"выдел|отлож|отдельн", pledge.quote, re.I):
                pledge_value = "separated"
            if pledge_value and len(layout) > 1 and not quoted(pledge.quote, claim.quote):
                references = req.contract_numbers(pledge.quote)
                if not claim.contract_number or set(references) != {claim.contract_number.casefold()}:
                    pledge_value = None

        total = selected("included_total")
        if total and (not quoted(total.quote, claim.quote) or not amount_supported(total.amount, total.quote)):
            total = None
        amounts = {name: _amount_sum(selected(name), name, claim, text, total, seen,
                                     verified=_claim_key(index, name) in verified,
                                     reserved=reserved, sole_claim=len(layout) == 1)
                   for name in CATEGORY_FIELDS}
        if (amounts["financial_sanctions"] is None and "financial_sanctions" not in claim.fields
                and total and total == claim.total and total.scope == "with_duty"
                and amounts["pau_only_amount"] == 0 and amounts["principal_debt"] is not None
                and selected("principal_debt") == claim.fields.get("principal_debt")):
            penalty = penalty_from_itemized_total(claim, total, amounts["principal_debt"])
            if penalty is not None:
                amounts["financial_sanctions"] = penalty
                issues.append("Пени рассчитаны из указанного судом итога и основного долга: в сумме пеней напечатано три знака после запятой.")
        printed = money(total.amount) if total else None
        principal_key = _claim_key(index, "principal_debt")
        # Only an explicit null permits subtraction. Never override a verified item.
        if total and principal_key not in verified and principal_key in response and response[principal_key] is None:
            amounts["principal_debt"] = principal_from_award(
                printed, total.scope, amounts["financial_sanctions"], amounts["pau_only_amount"],
            )
        minimum = (amounts["principal_debt"] or 0) + (amounts["financial_sanctions"] or 0)
        if total and total.scope == "with_duty":
            minimum += amounts["pau_only_amount"] or 0
        if printed is not None and minimum > printed and amounts["principal_debt"] == printed:
            # The whole award was also classified as debt, duplicating another component.
            amounts["principal_debt"] = None
            minimum -= printed
            issues.append("В основной долг повторно включён итог строки.")
        net = (amounts["principal_debt"] + amounts["financial_sanctions"]
               if all(amounts[name] is not None for name in ("principal_debt", "financial_sanctions")) else None)
        gross = (net + amounts["pau_only_amount"]
                 if net is not None and amounts["pau_only_amount"] is not None else None)
        if total:
            if ((printed is None) or minimum > printed or (total.scope == "without_duty" and net is not None and printed != net)
                    or (total.scope == "with_duty" and gross is not None and printed != gross)
                    or (total.scope == "unknown" and gross is not None and printed not in {net, gross})):
                issues.append("Денежные компоненты не совпадают с итогом, указанным судом.")
                net, gross = None, None
            elif (net is None and queue_valid and total == claim.total and total.scope == "without_duty"
                  and amounts["pau_only_amount"] is not None and printed == claim.itemized_admission):
                net = printed
                gross = net + amounts["pau_only_amount"]
                issues.append("Категория указанной в акте комиссии требует проверки.")
            elif (net is None and len(layout) == 1
                  and amounts["pau_only_amount"] is not None and amounts["pau_only_amount"] > 0
                  and _separately_priced_admission(claim, total, selected("pau_only_amount"))
                  and (queue_valid or (CURRENT_APPLICATION_DUTY.search(selected("pau_only_amount").quote)
                       and re.match(r"включить\s+требован\w*\b.{0,230}\bв\s+реестр\s+требований\s+кредиторов\b",
                                    claim.quote, re.I)))
                  and (amounts["principal_debt"] or 0) + (amounts["financial_sanctions"] or 0) <= printed):
                net = printed
                gross = net + amounts["pau_only_amount"]
                issues.append("Не подтверждён полный состав суммы требования, указанной судом.")
            elif (net is None and queue_valid and total == claim.total and total.scope == "without_duty"
                  and amounts["pau_only_amount"] == 0 and claim.cost_reference
                  and claim.cost_reference.value == "prior_cost" and quoted(claim.cost_reference.quote, text)
                  and amount_supported(total.amount, claim.cost_reference.quote)):
                net = gross = printed
                issues.append("Не подтверждён полный состав суммы требования, указанной судом.")
            elif (gross is None and total.scope == "with_duty"
                  and sum(amount for amount in amounts.values() if amount is not None) <= printed):
                # The operative text establishes the gross even when the
                # components or their classification are incomplete.
                gross = printed
        elif claim.itemized_admission is not None and queue_valid and amounts["pau_only_amount"] is not None:
            if net is None:
                net = claim.itemized_admission
                gross = net + amounts["pau_only_amount"]
                issues.append("Категория указанной в акте комиссии требует проверки.")
            elif net != claim.itemized_admission:
                issues.append("Денежные компоненты не совпадают с суммой перечисленных в акте платежей.")
                net, gross = None, None
        elif (claim.itemized_gross is not None and queue_valid
              and selected("pau_only_amount") == claim.fields.get("pau_only_amount")
              and ("pau_only_amount" not in claim.fields or amounts["pau_only_amount"] is not None)):
            if gross is not None and gross != claim.itemized_gross:
                issues.append("Денежные компоненты не совпадают с суммой перечисленных в акте платежей.")
                net = None
            gross = claim.itemized_gross
        if claim.standalone_expense and total and total == claim.total and gross == money(total.amount):
            net = Decimal(0)
        row = {"priority_queue": queue.value if queue_valid else None, "contract_number": claim.contract_number,
               **{name: _decimal(amount) for name, amount in amounts.items()},
               "claimed_amount": _decimal(net), "total_amount": _decimal(gross),
               "is_salary_or_severance": salary_value}
        if is_duty_only(row):
            if not (pledge_value and quoted(pledge.quote, claim.quote) and re.search(
                    r"\bуч(?:есть|итывать)\s+как\s+обеспеченн\w*\s+(?:залог|ипотек)", compact(pledge.quote), re.IGNORECASE)):
                pledge_value = None
        elif not queue_valid or net is None or gross is None or salary_value is None:
            issues.append("Часть полей строки требования не подтверждена.")
        row["pledge_resolution"] = pledge_value
        row["secured_by_pledge"] = pledge_value == "yes" if pledge_value else None
        rows.append(row)
    return _flag_parent_total_conflict(_claim_outputs(rows, issues), any(c.parent_total_conflict for c in layout))


# Only references from the verified list are neutral. Keep dates and bare
# numbers elsewhere, as they can identify which contract a sum belongs to.
_LIST_REFERENCE = re.compile(rf"(?:{BASIS_DATE})?{BASIS_NUMBER}(?:{BASIS_DATE})?")
_COMPONENT_PAIR = re.compile(r"\bосновн\w* долг\w* и процент\w*(?: составляют)? соответственно\b")
_PER_CONTRACT = re.compile(
    r"\b(?:соответственно|договор(?:у|ом|е)?\b(?!\s*:?\s*№)|(?:кредит\w*|займ\w*) от\b|"
    r"по (?:первому|второму|третьему|четв[её]ртому|пятому|каждому|одному|другому|\d+-?му)|на (?:первый|второй|третий)|"
    r"(?:перв|втор|трет|четв[её]рт|пят|кажд|одн|друг)\w* (?:из )?(?:кредитн\w* )?(?:договор|кредит|за[её]м|займ)\w*)\b"
)


def _joint_award(printed: CourtTotal | None, evidence: list[ClaimEvidence], rows: list[dict],
                 act: AwardSource, allocation: rtk3_contracts.Allocation | None = None) -> Decimal | None:
    """Only one admitted aggregate, with no row amounts to reconcile or overwrite."""
    if allocation is not None:
        numbers = allocation.numbers
        if (not allocation.shared or allocation.missing or len(numbers) + len(allocation.covered_without_row) < 2
                or not all(numbers) or len(set(map(compact, numbers))) != len(numbers)
                or not admitted_order(act.order(evidence[0].decision_quote)[1])
                or any(compact(c.decision_quote) != compact(evidence[0].decision_quote) for c in evidence)):
            return None
    else:
        numbers = joint_contract_numbers(evidence, act)
    if (not numbers or numbers != [row.get("contract_number") for row in rows]
            or len({row["priority_queue"] for row in rows}) != 1
            or any(row[k] is not None for row in rows for k in (*CATEGORY_FIELDS, "claimed_amount", "total_amount"))):
        return None
    _, decision = act.order(evidence[0].decision_quote)
    # JEV confirmed membership. Missing row metadata cannot supply a pledge or a row amount.
    numbers = numbers + allocation.covered_without_row if allocation else numbers
    total = money(printed.amount) if printed else joint_component_sum(decision)
    if (not total or printed and not quoted(printed.quote, decision)
            or EXCESSIVE_GROUPS.search(act.admitted, act.operative)):
        return None
    # One separate court cost may be at the end of the quote or immediately after it.
    # Remove it by position, never by value (a penalty can equal the fee).
    operative = act.admitted[act.operative:]
    full_order = decision
    if printed and printed.scope == "without_duty" and (fee := joint_expense(operative)):
        # The same fee may be included in the decision quote or follow it.
        # Keep the entire original quote as evidence, compare debt amounts only.
        offset = operative.index(decision)
        if fee.start() <= offset:
            return None
        decision = decision[:fee.start() - offset]
        operative = operative[:fee.start()] + operative[fee.end():]
    if not printed:
        decision = joint_debt_order(full_order)
        if decision != full_order:
            operative = operative.replace(full_order, decision, 1)
        else:
            # Only a separate order following the quoted debt can be excluded.
            end = operative.index(full_order) + len(full_order)
            operative = joint_debt_order(operative, after=end)
    recovery = (SEPARATE_RECOVERY.match(operative, operative.index(decision) + len(decision))
                if decision == full_order else None)
    order_labels = _LIST_REFERENCE.sub(" №", decision)
    # «По договору … путем подписания эмиссионного контракта №…» names
    # one entry in the verified list. No amount intervenes.
    order_labels = re.sub(r"\bпо договору (?=[а-яё -]*эмиссионного контракта №)", "", order_labels)
    if ((not printed or printed.scope == "without_duty") and recovery and operative.count("пошлин") == 1
            and not re.search(r"\bрасход\w*\b", decision)
            and not re.search(r"(?:\d+[.)]|в т\. ?ч\.|в том числе|включая|включены|входят)\s*$", order_labels)
            and rows[0]["priority_queue"] in QUEUES
            and all(queue_supported(c, act.text, full_order, allow_shared=False) for c in evidence)
            and not re.search(r"\b(?:включить|взыскать|учесть|расход\w*|вход\w* в состав)\b", operative[recovery.end():])):
        operative = operative[:recovery.start()] + " " + operative[recovery.end():]
    amounts = list(AMOUNTS.finditer(TABLE_MONEY.sub(lambda m: " " * len(m[0]), decision)))
    # joint_contract_numbers verified the contract references in this quote. The list
    # itself may come before or after the total. Check beyond the quote too.
    labels = operative.replace(decision, order_labels, 1)
    parts_text = labels.partition(amounts[0][0])[2] if amounts else ""
    tokens = re.findall(r"[\w/-]+(?:\.[\w/-]+)*", AMOUNTS.sub(" ", parts_text))
    dates = {d for ref in _LIST_REFERENCE.findall(decision) for d in re.findall(BASIS_DATE_LITERAL, ref)}
    if (not amounts
            or _PER_CONTRACT.search(_COMPONENT_PAIR.sub(" ", labels)) or len(queue_candidates(operative)) > 1
            or set(tokens).intersection(n.casefold() for n in numbers)
            or dates.intersection(re.findall(BASIS_DATE_LITERAL, parts_text))
            or [m[0] for m in amounts] != AMOUNTS.findall(TABLE_MONEY.sub(" ", operative))):
        return None
    if not printed:
        if (re.search(r"пошлин|расход|взыскать|итого|всего|в том числе|из них|из котор|включая", operative)
                or TABLE_MONEY.search(operative) or any(c.components_complete for c in evidence)
                or rows[0]["priority_queue"] not in QUEUES
                or not all(queue_supported(c, act.text, full_order, allow_shared=False) for c in evidence)):
            return None
        return total
    if (money(amounts[0][0]) != total
            or not re.search(r"\b(?:в|на)\s+(?:общ\w+\s+)?(?:сумм[еу]|размере)\s*:?\s*$",
                             decision[:amounts[0].start()])):
        return None
    parts = [money(m[0]) for m in amounts[1:]]
    if parts and (None in parts or sum(parts) != total or not re.search(
        r"\(|в том числе|из (?:них|которых|которой)|включая|состоит из",
        decision[amounts[0].end():amounts[1].start()],
    )):
        return None
    if "пошлин" in operative and (
        not parts or CURRENT_DUTY.search(decision) or operative.count("пошлин") != decision.count("пошлин")
        or re.search(r"за\s+(?:подачу|рассмотрение|включение)|по заявлени\w* о включении|текущ\w*\s+спор|взыскать",
                     decision)
        or "отдельно" in re.sub(r"\b(?:учесть|учитыва\w*) (?:в реестре )?отдельно\b", "", decision)
    ):
        return None
    return total


def _flag_parent_total_conflict(fields: dict, conflict_detected: bool) -> dict:
    if not conflict_detected:
        return fields
    conflict = "Общий итог в акте расходится с суммой по договорам."
    summary = fields.get("claims")
    if summary is not None:
        existing = summary.get("validation_issue")
        summary["validation_issue"] = f"{existing} {conflict}" if existing else conflict
        summary["reasoning"] = summary["validation_issue"]
    fields["total_claimed_amount"] = _field(issue=conflict, route="computed")
    return fields


def _claim_outputs(rows: list[dict], issues: list[str]) -> dict:
    pledges = row_pledges(rows)
    status = next(iter(pledges)) if len(pledges) == 1 else None
    status_issue = "Не установлен залоговый статус требования." if not pledges or None in pledges else ""
    values = [money(row["claimed_amount"]) for row in rows]
    total = _decimal(sum(values, Decimal(0))) if rows and all(value is not None for value in values) else None
    return {
        "claims": _field(rows, issue=" ".join(dict.fromkeys(issues)), route="merged_evidence"),
        "pledge_resolution": _field(status, issue=status_issue, route="merged_evidence"),
        "secured_by_pledge": _field(status == "yes" if status else None, issue=status_issue, route="computed"),
        "total_claimed_amount": _field(total, route="computed"),
    }


def _document_pledge(fact: PledgeFact | None, text: str, rows: list[dict]) -> str | None:
    if not fact or not fact.value:
        return None
    decision = operative_part(text)
    if not decision:
        return None
    statuses = row_pledges(rows)
    known = statuses - {None}
    if known - {fact.value}:
        return None
    if fact.value == "no" and ordinary_admission_without_pledge(fact.quote, decision, text):
        return "no"
    if not quoted(fact.quote, decision):
        return None
    quote = compact(fact.quote)
    if not re.search(r"залог|ипотек", quote):
        return None
    if len(statuses) > 1:
        return None
    if fact.value == "no" and re.search(
            r"не\s+обеспеч\w*\s+(?:залог|ипотек)|отказ\w*[^.;]{0,130}(?:залог|ипотек)|"
            r"(?:залог|ипотек)[^.;]{0,80}\s+отказать", quote):
        return "no"
    if fact.value == "separated" and re.search(r"выдел\w*|отлож\w*", quote):
        return "separated"
    if (fact.value == "yes" and re.search(r"\b(?:включить|признать|установить|считать)\b", quote)
            and re.search(r"обеспеченн\w*\s+(?:залог|ипотек)|залогов\w*\s+кредитор", quote)
            and not re.search(r"отказ|не\s+обеспеч|выдел|отлож", quote)):
        return "yes"
    return None


def _model_claims(text: str, profile: dict, response: dict, scalar: dict, *, confirmed_absence=None,
                  previous=None, patch=None) -> dict:
    claims = response.get("claims") or []
    if not claims:
        return _claim_outputs([], ["Не установлены включённые требования."])
    allocation = response.get("_allocation")
    evidence = DocumentEvidence(
        **{name: Fact(value=None, quote="") for name in (
            "document_case_number", "debtor_inn", "creditor_inn", "inclusion_date", "kad_publication_date",
        )},
        grounds=response.get("grounds") or Fact(value=None, quote=""),
        creditor=Fact(value=scalar.get("creditor", {}).get("value"), quote=scalar.get("creditor", {}).get("reasoning", "")),
        claims=claims, claims_complete=response.get("claims_complete") is True and not (
            allocation and (allocation.missing or allocation.covered_without_row)),
        uncertainty=response.get("uncertainty") or "",
    )
    printed = response.get("document_included_total")
    fields = build_fields(
        evidence, text, profile, recover_from_source=False, confirmed_absence=confirmed_absence,
        contract_numbers=allocation.numbers if allocation else None,
        undivided=set(range(len(claims))) - allocation.individual if allocation else None,
        document_total=Fact(value=printed.amount, quote=printed.quote) if printed else None, document_scope=printed.scope if printed else "unknown",
    )
    result = {}
    for name in ("claims", "pledge_resolution", "secured_by_pledge", "total_claimed_amount"):
        if name not in fields:
            continue
        route = response.get("_route", "gemini_argon")
        if name == "claims" and allocation and allocation.routes - {route}:
            route = "merged_evidence"
        if name in {"secured_by_pledge", "total_claimed_amount"}:
            route = "computed"
        elif patch is not None and previous and name in previous:
            # Preserve the source of unchanged fields and of earlier accepted patches.
            route = previous[name]["extraction_route"]
            if fields[name]["value"] != previous[name]["value"] and route != patch.get("_route", "gemini_argon"):
                route = "merged_evidence"
        result[name] = {**fields[name], "extraction_route": route}
    return result


def _itemized_principal(patch: Components | None, claim: Claim, text: str) -> bool:
    if not patch or not patch.complete or not patch.items or not quoted(patch.quote, text):
        return False
    labels = {
        "principal": r"основн\w*\s+(?:долг|задолженн)|ссудн\w*\s+задолженн|(?:тело|сумм\w*)\s+(?:кредита|займа)",
        "interest": r"процент", "contract_cost": r"расход|пошлин|услуг", "prior_cost": r"расход|пошлин|издерж",
    }
    for item in patch.items:
        quote = compact(item.quote)
        fiscal = public_payment_principal(quote) if item.kind == "principal" else None
        if (item.kind not in labels or fiscal is False or not (fiscal or re.search(labels[item.kind], quote))
                or not quoted(item.quote, claim.quote) or not amount_supported(item.amount, claim.quote)
                or not amount_supported(item.amount, item.quote)
                or {money(match[0]) for match in AMOUNTS.finditer(quote)} != {money(item.amount)}):
            return False
        if item.kind in {"principal", "interest"} and re.search(r"неустойк|пен[ияеь]|штраф|санкц|пошлин", quote):
            return False
    return True


def _confirmed_no_principal(patch: Components, claim: ClaimEvidence, row: dict, anchor: str, text: str) -> bool:
    """A full empty retry can certify zero only if other proven items exhaust this award."""
    act = AwardSource(text)
    if (not patch.complete or not quoted(patch.quote, anchor) or not quoted(patch.quote, text)
            or not amount_supported(claim.included_total.value, patch.quote, anchor, act=act,
                                    ranges=act.queue_ranges(claim.decision_quote, row["priority_queue"]))
            or any(item.kind in CATEGORY_FIELDS["principal_debt"] or not quoted(item.quote, patch.quote)
                   for item in claim.components)):
        return False
    printed = money(claim.included_total.value)
    sanctions, fee = money(row["financial_sanctions"]), money(row["pau_only_amount"])
    return bool(printed and sanctions is not None
                and principal_from_award(printed, claim.total_scope, sanctions, fee or Decimal(0)) == 0)


def _principal_exhausts_award(claim: ClaimEvidence, row: dict, quote: str, anchor: str, act: AwardSource) -> bool:
    """A complete empty sanctions answer needs a balanced, independently priced row."""
    principal = money(row["principal_debt"])
    stated = claim.included_total
    ranges = act.queue_ranges(claim.decision_quote, row["priority_queue"])
    scope = anchor if ranges is None else quote
    if (not principal or not claim.components or claim.total_scope == "unknown"
            or not row["priority_queue"] or not quoted(stated.quote, anchor)
            or re.search(r"\b(?:пен[ияеь]|неустойк|санкци|комисси|штраф)", scope, re.IGNORECASE)
            or any(item.kind == "sanction" or commission_item(item) or not quoted(item.quote, quote)
                   for item in claim.components)):
        return False
    fee = money(row["pau_only_amount"]) if claim.total_scope == "with_duty" else Decimal(0)
    return bool(fee is not None and principal + fee == money(stated.value)
                and amount_supported(stated.value, stated.quote, anchor, act=act, ranges=ranges)
                and amount_supported(stated.value, quote, anchor, act=act, ranges=ranges))


def _fits_award(row: dict, total: CourtTotal | None, text: str) -> bool:
    principal = money(row["principal_debt"])
    if principal is None:
        return False
    if not total or not quoted(total.quote, text) or not amount_supported(total.amount, total.quote):
        return True
    printed = money(total.amount)
    sanctions, fee = money(row["financial_sanctions"]), money(row["pau_only_amount"])
    net = principal + (sanctions or 0)
    if printed is None or net > printed:
        return False
    if total.scope == "without_duty":
        return sanctions is None or net == printed
    if total.scope == "with_duty":
        gross = net + (fee or 0)
        return gross <= printed and (sanctions is None or fee is None or gross == printed)
    return sanctions is None or fee is None or printed in (net, net + fee)


def _retain_amount_patch(claims, index, field, patch):
    """The missing-cell retry can itself yield a disputed model answer."""
    if not field_review.current.get() or not patch or not patch.items:
        return
    rows = claims["claims"]["value"]
    row = rows[index]
    if row.get(field) is not None:
        return
    proposed = [item for item in patch.items if item.kind in CATEGORY_FIELDS[field]]
    if not proposed:
        return
    for pos, item in enumerate(proposed):
        field_review.reject(f"claims/{index}/patch/{pos}/{field}", item.amount, item.quote,
                            "Повторно найденная сумма не подтверждена цитатой или итогом требования.")
    amounts = [money(item.amount) for item in proposed]
    if None in amounts:
        row[field] = proposed[0].amount if len(proposed) == 1 else None
        return
    row[field] = _decimal(sum(amounts))
    for target, left, right in [("claimed_amount", "principal_debt", "financial_sanctions"),
                                ("total_amount", "claimed_amount", "pau_only_amount")]:
        a, b = money(row[left]), money(row[right])
        if row[target] is None and a is not None and b is not None:
            row[target] = _decimal(a + b)
    values = [money(r["claimed_amount"]) for r in rows]
    if not claims["claims"].get("_incomplete_layout") and None not in values and claims["total_claimed_amount"]["value"] is None:
        claims["total_claimed_amount"]["value"] = _decimal(sum(values))


async def _clarify_money(text, profile, context, response, fields, claims, confirmed_absence):
    rows = claims["claims"]["value"]
    evidence = response.get("claims") or []
    if len(evidence) != len(rows):
        return claims
    act = AwardSource(text)
    questions = {}
    targets = {}
    prompts = {
        "included_total": "Какая общая сумма прямо указана судом по этой строке? Входит ли в неё отдельная пошлина? "
                          "Приведи цитату с обозначением итога. Если суд не напечатал итог, верни null.",
        "financial_sanctions": "Все ли пени, штрафы и комиссии этой строки перечислены? Какая сумма относится к каждому?",
        "pau_only_amount": "Присуждена ли пошлина по этому требованию отдельно от основного долга? "
                           "Если указан итог строки, входит ли пошлина в него или присуждена сверх него?",
    }
    for index, (claim, row) in enumerate(zip(evidence, rows)):
        if (allocation := response.get("_allocation")) and index not in allocation.individual:
            continue
        if index in claims["claims"].get("_pending_balances", {}):
            continue
        if not quoted(claim.decision_quote, text) or not quoted(claim.priority_queue.quote, claim.decision_quote):
            continue
        ranges = act.queue_ranges(claim.decision_quote, row["priority_queue"])
        for field, question in prompts.items():
            if field_review.current.get() and (field == "included_total" or
                    any(c.kind in CATEGORY_FIELDS[field] for c in claim.components)):
                continue
            if field == "included_total":
                stated = claim.included_total
                if not stated.value or (money(stated.value) is not None and quoted(stated.quote, claim.decision_quote)
                                         and amount_supported(stated.value, stated.quote, claim.decision_quote,
                                                              act=act, ranges=ranges)):
                    continue
            elif row[field] is not None or (claim.components_complete and all(row[name] is None for name in CATEGORY_FIELDS)):
                continue
            key = _claim_key(index, field)
            targets[key] = index, field
            questions[key] = {"question": question, "claim": claim.model_dump(), "validated_row": row,
                              "validation_issue": claims["claims"].get("validation_issue", "")}
    if not questions:
        return claims
    types = {key: (NullableValue[CourtTotal if field == "included_total" else MoneyClarification], ...)
             for key, (_, field) in targets.items()}
    answers = await _gemini(text, profile["models"]["llm_extraction"], context, types, [], {},
                            money_questions=questions)
    for key, (index, field) in targets.items():
        patch = answers.get(key)
        current = evidence[index]
        anchor = current.breakdown_quote if len(req.contract_numbers(current.decision_quote)) > 1 else current.decision_quote
        if not patch or not quoted(patch.quote, anchor) or not quoted(patch.quote, text):
            continue
        ranges = act.queue_ranges(current.decision_quote, rows[index]["priority_queue"])
        if field == "included_total":
            if not amount_supported(patch.amount, patch.quote, anchor, act=act, ranges=ranges) or money(patch.amount) is None:
                continue
            updated = list(evidence)
            updated[index] = current.model_copy(update={"included_total": Fact(value=patch.amount, quote=patch.quote),
                                                         "total_scope": patch.scope})
            candidate = _model_claims(text, profile, {**response, "claims": updated}, fields, previous=claims, patch=answers,
                                      confirmed_absence=confirmed_absence)
            if all(preserves_values(info["value"], candidate[k]["value"]) for k, info in claims.items()):
                claims, evidence = candidate, updated
            continue
        if not patch.complete:
            continue
        if not field_review.current.get():
            patch = await rtk3_ambiguity.resolve_patch(patch, current, text, profile["models"]["verification"])
        expected = "sanctions" if field == "financial_sanctions" else "separate_duty"
        absent = set(confirmed_absence)
        if any(not quoted(item.quote, anchor) or not amount_supported(item.amount, item.quote, anchor, act=act, ranges=ranges)
               for item in patch.items):
            continue
        if patch.relation == expected:
            if not patch.items or any(item.kind not in CATEGORY_FIELDS[field] for item in patch.items):
                continue
        elif patch.relation == "included_cost" and field == "pau_only_amount":
            if not patch.items or any(item.kind != "contract_cost" or not included_contract_cost(item, anchor)
                                      for item in patch.items):
                continue
            absent.add((index, field))
        elif patch.relation == "absent" and not patch.items:
            subject = r"(?:пен[ияеь]|неустойк|санкци|комисси|штраф)" if field == "financial_sanctions" else r"(?:гос)?пошлин"
            if not (re.search(subject + r"\w*\s+(?:не начисл|отсутству|не взыскива|не подлеж\w* взысканию)",
                              patch.quote, re.IGNORECASE) or field == "financial_sanctions"
                    and _principal_exhausts_award(current, rows[index], patch.quote, anchor, act)):
                continue
            absent.add((index, field))
        else:
            continue
        kept = [item for item in current.components
                if ("sanction" if commission_item(item) else item.kind) not in CATEGORY_FIELDS[field]]
        if patch.relation == "absent" and any(item not in kept for item in current.components):
            continue  # An absence statement cannot silently erase an explicitly priced award.
        update = {
            "components": [*kept, *(item for item in patch.items if item not in kept)],
            "complete_categories": list(dict.fromkeys([*current.complete_categories, field])),
        }
        if field == "pau_only_amount" and current.included_total.value and patch.total_scope != "unknown":
            if patch.total_scope != current.total_scope and not amount_supported(current.included_total.value, patch.quote):
                continue
            update["total_scope"] = patch.total_scope
        updated = [*evidence]
        updated[index] = current.model_copy(update=update)
        candidate = _model_claims(text, profile, {**response, "claims": updated}, fields, previous=claims, patch=answers, confirmed_absence=absent)
        output = candidate["claims"]["value"]
        if (len(output) == len(rows) and output[index][field] is not None
                and all(preserves_values(info["value"], candidate[k]["value"]) for k, info in claims.items())):
            evidence, claims, confirmed_absence = updated, candidate, absent
    for key, (index, field) in targets.items():
        if field in CATEGORY_FIELDS:
            _retain_amount_patch(claims, index, field, answers.get(key))
    return claims


async def _clarify_evidence(text, profile, context, response, fields, claims):
    questions, types = {}, {}
    ground = response.get("grounds")
    if ground and ground.value and fields.get("grounds", {}).get("value") is None:
        questions["grounds"] = {"previous_quote": ground.quote, "question":
            "Как возникло признанное обязательство? Процитируй договор или неуплату конкретного платежа. "
            "Одно название заявителя не устанавливает основание."}
        types["grounds"] = (Fact, ...)
    evidence = response.get("claims") or []
    rows = claims["claims"]["value"]
    single = len(evidence) == len(rows) == 1 and response.get("claims_complete") is True
    if single and evidence[0].is_salary_or_severance is not None and rows[0]["is_salary_or_severance"] is None:
        questions["claim_1_is_salary_or_severance"] = {"previous_quote": evidence[0].salary_quote,
            "decision_quote": evidence[0].decision_quote, "question":
                "Какой платёж признал суд по этой строке? Скопируй слова о назначении платежа из акта, "
                "желательно из самого распоряжения, без исправления опечаток."}
        types["claim_1_is_salary_or_severance"] = (Salary, ...)
    pledge = response.get("document_pledge")
    if (single and not claims["pledge_resolution"]["value"] and
            (evidence[0].pledge_resolution == "no" or pledge and pledge.value == "no") and
            not _document_pledge(pledge, text, rows) and re.search(r"залог|ипотек|закладн", text, re.I)):
        questions["document_pledge"] = {"decision_quote": evidence[0].decision_quote, "question":
            "Что суд решил именно о залоге по этому требованию: признал, отказал или выделил вопрос? "
            "Приведи распоряжение суда. Если залог упомянут только в заявлении, верни null."}
        types["document_pledge"] = (PledgeFact, ...)
    if not questions:
        return claims
    patches = await _gemini(text, profile["models"]["llm_extraction"], context, types, [], {},
                            evidence_questions=questions)
    if patch := patches.get("grounds"):
        if value := _model_fact("grounds", patch, text, fields.get("creditor", {}).get("value")):
            fields["grounds"] = _field(value, quote=patch.quote, route=patches.get("_route", "gemini_argon"))
            response["grounds"] = patch
        else:
            await _resolve_fact("grounds", patch, fields, text, profile["models"]["verification"])
    if single and (salary := patches.get("claim_1_is_salary_or_severance")) and salary.value is not None:
        updated = [evidence[0].model_copy(update={"is_salary_or_severance": salary.value, "salary_quote": salary.quote})]
        candidate = _model_claims(text, profile, {**response, "claims": updated}, fields, previous=claims, patch=patches)
        if candidate["claims"]["value"][0]["is_salary_or_severance"] is salary.value:
            response["claims"], claims = updated, candidate
    if single and (patch := patches.get("document_pledge")) and _document_pledge(patch, text, rows):
        within_row = quoted(patch.quote, evidence[0].decision_quote)
        contracts = req.contract_numbers(patch.quote)
        if within_row or (contracts and contracts.keys() == req.contract_numbers(evidence[0].decision_quote).keys()):
            response["document_pledge"] = patch
            response["_pledge_route"] = patches.get("_route", "gemini_argon")
        if within_row:
            updated = [response["claims"][0].model_copy(update={"pledge_resolution": patch.value, "pledge_quote": patch.quote})]
            candidate = _model_claims(text, profile, {**response, "claims": updated}, fields, previous=claims, patch=patches)
            if candidate["pledge_resolution"]["value"] == patch.value:
                response["claims"], claims = updated, candidate
    return claims


async def _recover_numbers(text: str, config: dict, fields: dict) -> None:
    from ocr_platform.services.case_lookup import recover_case

    found = {}
    missing = {key for key in ("case_number", "document_case_number") if key in fields and not fields[key]["value"]}
    await recover_case(text, "rtk3", found, config, missing_names=missing)
    if not found:
        return
    info = found["case_number"]
    document, main = normalize_case(info["value"])
    if (review := field_review.current.get()) and "document_case_number" in review.disputes:
        fields["document_case_number"] = _field(info["value"], quote=info["evidence"], route="deepseek")
    pair = {"document_case_number": document, "case_number": main}
    if review and await review.unconfirmed("document_case_number", "case_number"):
        return
    if not main or any(fields.get(k, {}).get("value") not in (None, v) for k, v in pair.items()):
        return
    for key, value in pair.items():
        if key in fields and not fields[key]["value"]:
            fields[key] = _field(value, quote=info["evidence"], route="deepseek")


@recover_fields
@rtk3_ambiguity.bounded_verification
async def extract_fields(
    text: str, profile: dict, *, document_id: str | None = None, pipeline_run_id: str | None = None,
) -> dict:
    original = remove_currency_page_marker(text)
    text = repair_terms(original)
    candidates = extract_candidates(text, include_claims=False)
    context = {"profile_id": "rtk3", "document_id": document_id, "pipeline_run_id": pipeline_run_id}
    timeline.snapshot("regex_candidates", candidates.fields)
    verified = await _verify(text, candidates, profile["models"]["verification"], context)
    timeline.snapshot("verified", verified)
    types = _fallback_schema([], verified, set(profile["fields"]) - {
        "creditor_inn", "case_number", "document_case_number",
    })
    response = await _gemini(text, profile["models"]["llm_extraction"], context, types, [], verified) if text.strip() else {}
    if text.strip() and not response:
        # A truncated list of contracts must not lose the independent document facts.
        compact_types = {k: v for k, v in types.items() if k in {"creditor", "document_pledge"}}
        if compact_types:
            response = await _gemini(text, profile["models"]["llm_extraction"], context, compact_types, [], verified,
                                     document_retry=True)
    if field_review.current.get():
        nulls = {key for key in types if key in SCALAR_FIELDS and response.get(key)
                 and response[key].value is None and profile["fields"][key].get("required")}
        retry = await field_review.retryable(nulls)
        if retry:
            patch = await _gemini(text, profile["models"]["llm_extraction"], context,
                                  {key: types[key] for key in retry}, [], verified, document_retry=True)
            response.update({key: patch[key] for key in retry if key in patch})
    fields = await _scalar_fields(
        text, profile["fields"], verified, response, candidates.fields, candidates.creditor_tax_subject,
    )
    if any(key in fields and not fields[key]["value"] for key in ("case_number", "document_case_number")):
        await _recover_numbers(text, profile["models"]["llm_extraction"], fields)
    verification = profile["models"]["verification"]
    for name in ("debtor_inn", "grounds"):
        if not field_review.current.get() and name in fields and not fields[name]["value"] and name not in verified:
            await _resolve_fact(name, response.get(name), fields, text, verification)
    timeline.snapshot("before_creditor_lookup", fields)
    unresolved = await _enrich_creditor_inn(fields, text, candidates.creditor_tax_subject,
                                            candidate=candidates.fields.get("creditor"))
    if unresolved and req.INN.search(text):
        answer = await _gemini(text, profile["models"]["llm_extraction"], context, {"creditor_inn": (Fact, ...)},
                               [], {}, creditor_subject=unresolved)
        fact = answer.get("creditor_inn")
        if (fact and fact.value is None and field_review.current.get()
                and await field_review.retryable({"creditor_inn"})):
            answer = await _gemini(text, profile["models"]["llm_extraction"], context,
                                   {"creditor_inn": (Fact, ...)}, [], {}, creditor_subject=unresolved)
            fact = answer.get("creditor_inn")
        value = _model_fact("creditor_inn", fact, text, unresolved, unresolved)
        if (review := field_review.current.get()) and fact:
            review.remember("creditor_inn", fact.value, fact.quote)
        if not value and fact and field_review.reject(
            "creditor_inn", fact.value, fact.quote, "ИНН не подтверждён для кредитора."
        ):
            value = fact.value
        if value:
            fields["creditor_inn"] = _field(value, quote=fact.quote, route=answer.get("_route", "gemini_argon"))
        elif not field_review.current.get():
            await _resolve_fact("creditor_inn", fact, fields, text, verification, unresolved)
    debtor_inn = fields.get("debtor_inn", {}).get("value")
    review = field_review.current.get()
    if (debtor_inn and debtor_inn == fields.get("creditor_inn", {}).get("value")
            and not (review and await review.unconfirmed("debtor_inn", "creditor_inn"))):
        fields["creditor_inn"] = _field(
            issue="Один ИНН указан у двух разных участников.", route=fields["creditor_inn"]["extraction_route"],
        )

    if response.get("claims") and not field_review.current.get():
        response["claims"] = [await rtk3_ambiguity.resolve_claim(c, text, verification) for c in response["claims"]]
    allocation = await _contracts(text, profile, context, response, fields)
    response["_allocation"] = allocation
    if response.get("claims_complete") and len(response.get("claims") or []) == 1:
        complete_itemized_cost(response, text)
    claims = _model_claims(text, profile, response, fields)
    if pending := claims["claims"].get("_pending_balances"):
        paths = sorted(set().union(*pending.values()))
        proposals = {path: args for path, *args in reversed(claims["claims"]["_disputes"])}
        for path in paths:
            review.reject(path, *proposals[path])
        await review.unconfirmed(*paths)
        claims = _model_claims(text, profile, response, fields)
    if not field_review.current.get():
        claims = await _clarify_evidence(text, profile, context, response, fields, claims)
    rows = claims["claims"]["value"]
    printed = response.get("document_included_total")
    evidence = response.get("claims") or []
    # A shared award supplies no row amounts. Never ask a retry to distribute it.
    shared = _joint_award(printed, evidence, rows, AwardSource(text), allocation) if response.get("claims_complete") is True else None
    anchors = [Claim(c.breakdown_quote or c.decision_quote, {}, None) for c in evidence]
    confirmed_absence: set[tuple[int, str]] = set()
    blocked_balances = claims["claims"].get("_pending_balances", {})
    missing = [] if shared or allocation and allocation.block_money else [i for i, row in enumerate(rows) if (not allocation or i in allocation.individual)
        and i not in blocked_balances and row["principal_debt"] is None and not (
        field_review.current.get() and i < len(evidence) and any(
            c.kind in CATEGORY_FIELDS["principal_debt"] for c in evidence[i].components
        )
    )]
    if missing and len(anchors) == len(rows):
        retry_types = {_claim_key(i, "principal_debt"): (NullableValue[Components], ...) for i in missing}
        patches = await _gemini(text, profile["models"]["llm_extraction"], context, retry_types, anchors, {},
                                principal_retry=rows)
        for i in missing:
            key = _claim_key(i, "principal_debt")
            patch = patches.get(key)
            current = response["claims"][i]
            absent = set(confirmed_absence)
            if patch and patch.items and not field_review.current.get():
                patch = await rtk3_ambiguity.resolve_patch(patch, current, text, verification)
            if patch and not patch.items and _confirmed_no_principal(patch, current, rows[i], anchors[i].quote, text):
                absent.add((i, "principal_debt"))
            elif not _itemized_principal(patch, anchors[i], text):
                continue
            updated = dict(response)
            total = (CourtTotal(amount=current.included_total.value, quote=current.included_total.quote,
                               scope=current.total_scope) if current.included_total.value else None)
            kept = [c for c in current.components if c.kind not in CATEGORY_FIELDS["principal_debt"]]
            updated["claims"] = list(response["claims"])
            updated["claims"][i] = current.model_copy(update={
                "components": [*kept, *patch.items],
                "complete_categories": list(dict.fromkeys([*current.complete_categories, "principal_debt"])),
            })
            candidate = _model_claims(text, profile, updated, fields, confirmed_absence=absent,
                                      previous=claims, patch=patches)
            if (len(candidate["claims"]["value"]) == len(rows)
                    and all(preserves_values(info["value"], candidate[k]["value"]) for k, info in claims.items())
                    and _fits_award(candidate["claims"]["value"][i], total, anchors[i].quote)):
                response, claims, confirmed_absence = updated, candidate, absent
    timeline.snapshot("before_money_check", claims)
    if not shared and (not allocation or allocation.individual and not allocation.block_money):
        claims = await _clarify_money(text, profile, context, response, fields, claims, confirmed_absence)
    if missing and len(anchors) == len(rows):
        for i in missing:
            _retain_amount_patch(claims, i, "principal_debt", patches.get(_claim_key(i, "principal_debt")))
    timeline.snapshot("after_money_check", claims)
    final_rows = claims["claims"]["value"]
    if not printed and shared:
        quote = evidence[0].decision_quote
        claims["total_claimed_amount"] = _field(_decimal(shared), quote=quote, route="document_components")
        claims["claims"]["evidence"] = {"document_components": {"quote": quote}}
    if printed and final_rows and response.get("claims_complete") is True:
        reason = None
        act = AwardSource(text)
        if (printed.scope == "unknown" or not quoted(printed.quote, act.admitted[act.operative:])
                or not amount_supported(printed.amount, printed.quote, act=act)):
            reason = "Общий итог не подтверждён цитатой акта."
        else:
            column = "total_amount" if printed.scope == "with_duty" else "claimed_amount"
            values = [money(row[column]) for row in final_rows]
            if allocation and allocation.outside:
                covered = [v for i, v in enumerate(values) if i not in allocation.outside]
                if not covered or None in values or sum(covered) != money(printed.amount):
                    reason = "Не сверены обязательства за пределами напечатанного итога."
            elif all(n is not None for n in values):
                conflict = sum(values) != money(printed.amount)
                if conflict and (allocation or field_review.current.get()):
                    reason = "Общий итог в акте расходится с суммой по договорам."
                else:
                    _flag_parent_total_conflict(claims, conflict)
            elif table_total_conflict(act, money(printed.amount)):
                reason = "Общий итог расходится с табличной суммой в акте."
            elif claims["total_claimed_amount"]["value"] is None and shared:
                claims["total_claimed_amount"] = _field(
                    _decimal(shared), quote=printed.quote, route="document_included_total",
                )
            elif allocation and allocation.shared:
                reason = "Не подтверждены состав общего долга и вычет отдельной пошлины."
                amounts = [money(m[0]) for m in AMOUNTS.finditer(compact(evidence[0].decision_quote))]
                if (len(amounts) > 1 and None not in amounts and amounts[0] == money(printed.amount)
                        and sum(amounts[1:]) != amounts[0] and not joint_expense(act.admitted[act.operative:])):
                    reason = (f"Сумма в акте {amounts[0]:.2f} расходится с суммой последующих "
                              f"денежных позиций {sum(amounts[1:]):.2f}. Требуется сверка состава.")
            elif allocation and allocation.partial:
                known = [money(final_rows[i]["claimed_amount"]) for i in allocation.individual if i < len(final_rows)]
                if (printed.scope == "without_duty" and money(printed.amount) and None not in known
                        and len(known) == len(allocation.individual) and sum(known) < money(printed.amount)
                        and admitted_order(act.order(printed.quote)[1])):
                    # The model can stop its quote at the total. Read the following breakdown in the act.
                    start, decision = act.order(printed.quote)
                    breakdown = re.compile(r"\s*[,.;:]?\s*(?:из которых|в том числе|из них|включая)\b\s*:?")
                    labelled = [money(m[0]) for m in AMOUNTS.finditer(decision)
                                if re.search(r"\bв общей сумме\s*$", decision[:m.start()])
                                or breakdown.match(decision, m.end())]
                    stated = labelled[0] if len(labelled) == 1 and labelled[0] else money(printed.amount)
                    if stated != money(printed.amount):
                        reason = f"Модель указала {money(printed.amount):.2f}, в акте указана общая сумма {stated:.2f}."
                    else:
                        claims["total_claimed_amount"] = _field(
                            _decimal(stated), quote=printed.quote, route="document_included_total",
                        )
                    amount_end = next((m.end() for m in AMOUNTS.finditer(act.admitted, start)
                                       if money(m[0]) == stated), len(act.admitted))
                    tail = act.admitted[amount_end:]
                    parts = breakdown.match(tail)
                    group = re.split(r"\bпо (?:кредитн\w* )?договор\w*|№|\b(?:включить|взыскать|признать)\b",
                                     tail[parts.end():], 1)[0] if parts else ""
                    subtotal = joint_component_sum(group)
                    if subtotal is not None and subtotal != stated:
                        conflict = f"Сумма в акте {stated:.2f} расходится с суммой составляющих {subtotal:.2f}."
                        reason = " ".join(filter(None, (reason, conflict)))
                else:
                    reason = "Не подтверждён общий итог при частичной разбивке."
        if reason:
            # Keep arithmetic and source checks independent of JEV's verdict on the quote.
            summary = claims["claims"]
            summary["validation_issue"] = " ".join(filter(None, (summary.get("validation_issue"), reason)))
            field_review.reject("claims/document_included_total", printed.amount, printed.quote, reason)
        if (claims.get("total_claimed_amount", {}).get("extraction_route") == "document_included_total"
                or reason or allocation and (allocation.issues or allocation.outside)):
            # Keep the reported amount separate from the computed row totals.
            claims["claims"]["evidence"] = {
                "document_included_total": printed.model_dump(include={"amount", "scope", "quote"})
            }
            if allocation and allocation.partial:
                claims["claims"]["evidence"]["individual_contracts"] = [
                    allocation.numbers[i] for i in sorted(allocation.individual)
                ]
    if allocation and allocation.issues:
        summary = claims["claims"]
        if allocation.proposals:
            summary.setdefault("evidence", {})["contract_proposals"] = allocation.proposals
        summary["validation_issue"] = " ".join(filter(None, [summary.get("validation_issue"), *allocation.issues]))
    fields.update(claims)
    if review := field_review.current.get():
        fields["claims"].pop("_pending_balances", None)
        fields["claims"].pop("_incomplete_layout", None)
        pledge_rows = {}
        for path, value, quote, reason in fields["claims"].pop("_disputes", []):
            review.reject(path, value, quote, reason)
            if path.endswith("/pledge_resolution"):
                pledge_rows[path] = int(path.split("/")[1])
        if pledge_rows and (blocked := await review.unconfirmed(*pledge_rows)):
            # Preserve the proposal in its row, but do not derive collateral flags from it.
            for path in blocked:
                final_rows[pledge_rows[path]]["secured_by_pledge"] = None
            for key in ("pledge_resolution", "secured_by_pledge"):
                fields[key] = _field(None, issue="Не подтверждён залоговый статус требования.", route="computed")
    if fields.get("pledge_resolution", {}).get("value") is None:
        pledge = response.get("document_pledge")
        status = _document_pledge(pledge, text, claims["claims"]["value"])
        if status is None and pledge and field_review.reject(
            "pledge_resolution", pledge.value, pledge.quote, "Залоговый статус не подтверждён решением."
        ):
            status = pledge.value
        if status is not None:
            route = response.get("_pledge_route", response.get("_route", "gemini_argon"))
            fields["pledge_resolution"] = _field(status, quote=pledge.quote, route=route)
            review = field_review.current.get()
            if not review or not await review.unconfirmed("pledge_resolution"):
                fields["secured_by_pledge"] = _field(status == "yes", quote=pledge.quote, route="computed")
    if text != original:
        # Keep verbatim grounds and cited fragments in the source spelling.
        for name, item in fields.items():
            for key in (("reasoning", "value") if name == "grounds_ocr" else ("reasoning",)):
                quote = item.get(key)
                if isinstance(quote, str) and quote.strip() and quote not in original:
                    match = re.search(literal_pattern(quote), original)
                    if match:
                        item[key] = match[0]
    return {name: fields[name] for name in profile["fields"] if name in fields}
