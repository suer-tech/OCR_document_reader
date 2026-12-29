"""RTK3 v2: quoted facts -> exact decimal ledger -> EMU-compatible fields.

The confirmed EMU convention is intentional: total_amount includes duty;
claimed_amount and total_claimed_amount contain the included amount without duty.
No case metadata or operator targets are inputs to this module.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
import json
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from itertools import pairwise
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, create_model
import httpx

from ocr_platform.services import field_review
from ocr_platform.config.settings import get_settings
from ocr_platform.services import rtk3_requisites as requisites
from ocr_platform.services.split_terms import contains_literal, literal_pattern
from ocr_platform.services.model_json import recover_fields, validate_fields_reply
from ocr_platform.services.llm_gateway import call_llm_json_with_fallback
from ocr_platform.observability.logging import get_logger
from ocr_platform.services.field_retries import (
    NullableValue,
    MAX_EMPTY_FIELD_RETRIES, empty_value, has_empty_value, merge_missing, preserves_values, required_names,
)
from ocr_platform.services.rtk3_requisites import date_value as date_value
from ocr_platform.services.rtk3_gemini_prompts import SCALAR_RULES, build_gemini_prompt

VERSION = "rtk3_evidence_v2"
logger = get_logger(__name__)
GROUNDS = {"Кредитный договор", "Договор займа", "Налоговая задолженность", "Оплата коммунальных услуг"}
QUEUES = {"1 очередь", "2 очередь", "3 очередь", "4 очередь", "За реестром", "Иное"}
PLEDGE_STATUSES = {"yes", "no", "separated"}
CATEGORY_FIELDS = {
    "principal_debt": {"principal", "interest", "prior_cost", "contract_cost"},
    "financial_sanctions": {"sanction"},
    "pau_only_amount": {"duty"},
}


EXCESSIVE_GROUPS = re.compile(r"\b\d{1,3}(?:[ .]\d{3}){7}")
DUPLICATED_RUBLE_UNIT = r"(?:[0-9]{1,3}(?: [0-9]{3})+|[0-9]+)\s+руб\.\s+[0-9]{2}\s+руб\."
AMOUNT = (
    r"(?<!\w)(?<!\d[,.])(?:"
    rf"{DUPLICATED_RUBLE_UNIT}(?=\s*[-–—]\s*процент\w*\b)|"
    r"[0-9]{1,3}(?:\.[0-9]{3})+(?:, ?[0-9]{1,2})?\s*(?:руб(?:лей|ля|ль)?\b\.?|р\.)|"
    r"(?:(?<=в размере )|(?<=в сумме ))[0-9]{1,3} [0-9]{4}, ?[0-9]{2}\s*(?:руб(?:лей|ля|ль)?\b\.?|р\.)|"
    r"(?<=в размере )\d+(?: \d{3})*[.,]\d{2}(?=,\s*из\s+(?:которых|них)\s*:)|"
    r"(?:[0-9]{1,3}(?: [0-9]{3})+|[0-9]+)"
    r"(?:(?:[.,] ?[0-9]{2}\s*,(?=\s*(?:руб(?:лей|ля|ль)?\b|р\.))|[.,] ?[0-9]{1,2})?"
    r"(?:\s*\([а-яё -]{3,200}\))?\s*(?:руб(?:лей|ля|ль)?\.?\b\.?|р\.|₽)"
    r"(?:\s*[0-9]{1,2}\s*(?:коп(?:еек|ейки|ейка)?\.?\b\.?|к\.))?"
    r"|[.,] ?[0-9]{1,2}(?=\.?\s+(?:[-–—]\s*)?(?:основн\w*\s+долг|процент\w*|неустойк\w*|пени)\b)))"
)
AMOUNTS = re.compile(AMOUNT, re.I)
_TOTAL_LABEL = re.compile(
    r"(?:итог(?:о|оваясумма)?|всего|общ(?:аясумма|ийразмер)|сумматребований)"
    r"(?:сумма|задолженности|долга|требований|составляет|вразмере|всумме|[:=–—-]){0,6}$"
)
_TOTAL_DETAILS = re.compile(
    r"(?:руб(?:лей|ля|ль)?|р|₽)?[.;:–—-]*(?:втомчисле|вт\.?ч\.|изних|изкотор|включая|аименно|состоитиз|[:(]\d{1,20}(?:\.\d{1,3}){0,6}(?:руб|р\.|₽|[-–—]?(?:основн|процент|неустойк|пени)))"
)


def is_duty_only(row: dict) -> bool:
    fee = money(row.get("pau_only_amount"))
    return fee is not None and fee > 0 and money(row.get("claimed_amount")) == 0


def row_pledges(rows: list[dict]) -> set[str | None]:
    return {row.get("pledge_resolution") for row in rows if not is_duty_only(row)}


def publication_date_field() -> dict:
    return {"value": None, "confidence": None, "reasoning": "Поле всегда равно null по правилам РТК-3.",
            "source": VERSION, "extraction_method": "fixed"}


class Fact(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: NullableValue[str]
    quote: str


class PriorityFact(Fact):
    value: NullableValue[Literal["1 очередь", "2 очередь", "3 очередь", "4 очередь", "За реестром", "Иное"]]


class PledgeFact(Fact):
    value: NullableValue[Literal["yes", "no", "separated"]]


class Component(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["principal", "interest", "sanction", "duty", "prior_cost", "contract_cost"]
    amount: str = Field(description="Exact monetary wording from the quote, including any spaces, rubles and kopecks")
    quote: str


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    number: str
    date: NullableValue[str] = None
    quote: str


class ObligationEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    contract: NullableValue[Contract] = None
    priority_queue: PriorityFact
    decision_quote: str = Field(description=(
        "Contiguous operative quote from the court's admission command through this contract's item, "
        "including the shared admission heading when there are several contracts."
    ))
    pledge_resolution: Literal["yes", "no", "separated", "unknown"]
    pledge_quote: str
    is_salary_or_severance: NullableValue[bool] = Field(description="True for explicit salary/severance, false for a confirmed different nature, null if unknown")
    salary_quote: str
    uncertainty: str


class ClaimEvidence(ObligationEvidence):
    breakdown_quote: str = Field(description=(
        "For several contracts under one admission command, required exact quote of this single contract's item "
        "with its number, subtotal and all components. For an undivided award quote only this contract's № and date. "
        "For a separate admission command, an exact earlier breakdown of the same admitted total or empty."
    ))
    components: list[Component]
    components_complete: bool
    complete_categories: list[Literal["principal_debt", "financial_sanctions", "pau_only_amount"]] = Field(default_factory=list)
    included_total: Fact = Field(description="Explicit court total for this claim; not the originally requested sum")
    total_scope: Literal["with_duty", "without_duty", "unknown"]


class DocumentEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document_case_number: Fact
    debtor_inn: Fact
    creditor: Fact
    creditor_inn: Fact
    inclusion_date: Fact
    kad_publication_date: Fact
    grounds: Fact
    claims: list[ClaimEvidence]
    claims_complete: bool
    uncertainty: str


# Compatibility entry point uses the same field rules as regex_jev.
INSTRUCTION = build_gemini_prompt(set(SCALAR_RULES) | {"claims"}, full_claims=True)


def compact(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().casefold()


# Fiscal principal may be itemized by payment type without the words "основной долг".
_PUBLIC_PAYMENT = re.compile(
    r"\b(?:страхов(?:ые|ых|ым|ыми|ый|ого|ому)\s+взнос\w*|недоимк\w*|"
    r"(?:транспортн|земельн|имущественн)\w*\s+налог(?:а|у|ом)?|"
    r"сумм\w*\s+налога|налог(?:а|у|ом)?\s+на\s+(?:имущество|доходы|прибыль|добавленную\s+стоимость))\b", re.I,
)
_PUBLIC_PAYMENT_DEDUCTIONS = re.compile(
    r"\b(?:пен(?:и|я|ей|ям|ями|ях|ю)|штраф\w*|неустойк\w*|санкци\w*|процент\w*|"
    r"(?:гос)?пошлин\w*|судебн\w*\s+расход\w*)\b", re.I,
)


def public_payment_principal(quote: str) -> bool | None:
    """Classify explicit fiscal labels; leave other debt to the existing checks."""
    if _PUBLIC_PAYMENT.search(quote):
        return not _PUBLIC_PAYMENT_DEDUCTIONS.search(quote)
    if re.search(r"\bналог(?:а|у|ом|ов|ам|ами|ах)?\b", quote, re.I) and _PUBLIC_PAYMENT_DEDUCTIONS.search(quote):
        return False
    return None


def remove_currency_page_marker(text: str) -> str:
    """A stand-alone page number can split a decimal amount from its currency."""
    return re.sub(
        r"(?<=\d[.,]\d{2})[ \t]*\r?\n[ \t]*\d{1,2}[ \t]*\r?\n(?=[ \t]*руб(?:лей|ля|ль)?\b)",
        " ", text, flags=re.I,
    )


def quoted(quote: str, text: str) -> bool:
    if not quote.strip():
        return False
    value = compact(quote)
    return contains_literal(text.casefold(), value) or (
        "\n" in text and contains_literal(remove_currency_page_marker(text).casefold(), value))


OPERATIVE = re.compile(r"\bо\s*п\s*р\s*е\s*д\s*[еи]\s*л\s*и\s*л[аи]?\s*(?:[:：]|(?=\r?\n))", re.I)


def ordinary_admission_without_pledge(quote: str, decision: str, text: str) -> bool:
    """Validate Argon's 'no' for an ordinary final admission in a complete ruling."""
    if not quoted(decision, text) or not (quoted(quote, decision) or quoted(decision, quote)):
        return False
    source = compact(text)
    if re.search(r"залог|ипотек|закладн", source):
        return False
    citation = compact(quote)
    if (not re.search(r"\b(?:включить|признать|установить)\b", citation)
            or not re.search(r"требован|задолжен", citation)
            or re.search(r"необоснован|\bне\s+включ|отказат|отложить", citation)):
        return False
    # A cropped operative paragraph cannot establish silence in the rest of the ruling.
    markers = list(OPERATIVE.finditer(text))
    if not markers:
        return False
    order = text[markers[-1].end():].casefold()
    found = re.search(literal_pattern(citation), order)
    if not found:
        return False
    return bool(re.search(r"\b(?:включить|признать|установить)\b.*?(?:\bобжалован\w*\b|\bсудья\b|электронная подпись)",
                          order[found.start():], re.DOTALL))


SEPARATE_SANCTIONS = re.compile(
    r"учитывающ\w*\s+отдельно(?:\s+в\s+реестре\s+требований\s+кредиторов)?\s+и\s+"
    r"подлежащ\w*\s+удовлетворению\s+после\s+погашения\s+основной\s+суммы", re.I,
)


def commission_item(item: Component) -> bool:
    """Only the priced commission itself, never a neighbouring amount in a list."""
    quote = compact(item.quote).strip(" ;,:–—-")
    label = (r"(?:(?:банковск\w*\s+)?комисси(?:я|и|ю|й|е|ям|ями|ях)(?:\s+банка)?|"
             r"комиссионн\w*\s+вознаграждени\w*)(?:\s+за\s+[а-яё -]+)?")
    tokens = list(AMOUNTS.finditer(quote))
    if len(tokens) > 1 or rtk3_money(item.amount) is None:
        return False
    literal = tokens[0][0] if tokens else compact(item.amount)
    if rtk3_money(literal) != rtk3_money(item.amount):
        return False
    value = re.escape(literal)
    return bool(value and re.fullmatch(
        rf"(?:{value}\s*[-–—:]?\s*{label}|{label}\s*(?:в (?:размере|сумме)\s*)?[-–—:]?\s*{value})\.?", quote
    ))


def separately_accounted_sanction(item: Component, decision: str) -> bool:
    """A priced third-priority allocation must carry the separate-payment wording itself."""
    if not quoted(item.quote, decision) or re.search(r"пошлин|судебн\w*\s+расход|издержк", decision, re.I):
        return False
    match = re.search(
        rf"(?P<amount>{AMOUNT})"
        r"\s*[-–—]?\s*требован\w*\s+кредитор\w*\s+третьей\s+очереди\s*,?\s*"
        + SEPARATE_SANCTIONS.pattern + r"\s+(?:долга|задолженности)"
        r"(?:\s+и\s+причитающихся\s+процентов\b|(?=[.;]|$))",
        compact(item.quote),
    )
    amount = rtk3_money(item.amount)
    return bool(match and amount is not None and rtk3_money(match["amount"]) == amount)


def _unmatched_item(claim: ClaimEvidence) -> re.Match | None:
    """Find one printed item left after matching the total and all quoted components."""
    text = compact(claim.decision_quote)
    printed = list(AMOUNTS.finditer(text))
    if (len(printed) != len(claim.components) + 2 or not claim.included_total.value
            or rtk3_money(printed[0][0]) != rtk3_money(claim.included_total.value)
            or not re.match(r"\s*[,;:]?\s*(?:в том числе|из которых)\b", text[printed[0].end():])):
        return None
    items = printed[1:]
    total = [rtk3_money(m[0]) for m in items]
    if None in total or sum(total) != rtk3_money(claim.included_total.value):
        return None
    remaining = list(items)
    for item in claim.components:
        citation = compact(item.quote)
        start = text.find(citation)
        matches = [m for m in remaining if rtk3_money(m[0]) == rtk3_money(item.amount)
                   and start >= 0 and start <= m.start() < start + len(citation)]
        if len(matches) != 1:
            return None
        remaining.remove(matches[0])
    return remaining[0]


def _sanctions_complete_except_cost(claim: ClaimEvidence) -> bool:
    item = _unmatched_item(claim)
    return bool(item and re.match(r"\s*[-–—]\s*судебн\w*\s+расход\w*\s*(?:[.;]|$)",
                                  item.string[item.end():]))


def complete_itemized_cost(response: dict, text: str) -> None:
    """Complete an explicit expense inside one fully reconciled debt list."""
    from ocr_platform.services.rtk3_regex_candidates import CURRENT_DUTY

    claim = response["claims"][0]
    if not claim.components or any(c.kind == "duty" for c in claim.components):
        return
    item = _unmatched_item(claim)
    if not item:
        return
    act = AwardSource(text)
    operative = act.admitted[act.operative:]
    decision = item.string
    if (decision not in operative or not admitted_order(decision) or CURRENT_DUTY.search(operative)
            or AMOUNTS.findall(operative) != AMOUNTS.findall(decision)):
        return
    # A payment-priority instruction does not by itself award a new fee.
    label = r"(?:судебные расходы|расходов по уплате государственной пошлины)"
    before = re.search(rf"{label}\s*$", decision[:item.start()])
    after = re.match(rf"\s*{label}", decision[item.end():])
    if not before and not after:
        return
    start = before.start() if before else item.start()
    end = item.end() + (after.end() if after else 0)
    if not re.fullmatch(r"(?: учесть в реестре отдельно (?:для удовлетворения )?после погашения "
                        r"основной суммы задолженности и причитающихся процентов)?[.;]?", decision[end:]):
        return
    cost = Component(kind="contract_cost", amount=item[0], quote=decision[start:end])
    if not included_contract_cost(cost, decision):
        return
    response["claims"] = [claim.model_copy(update={
        "components": [*claim.components, cost], "components_complete": True,
    })]


def money(value: object) -> Decimal | None:
    """Parse exact rubles; never round, infer missing digits, or accept bool/NaN."""
    if isinstance(value, bool) or value is None:
        return None
    s = re.sub(r"\s+", "", str(value)).casefold().replace("₽", "руб.")
    grouped = re.fullmatch(r"([0-9]{1,3}(?:\.[0-9]{3})+(?:,[0-9]{1,2})?)(?:руб(?:лей|ля|ль)?\.?|р\.)", s)
    if grouped:
        s = grouped[1].replace(".", "")
    s = re.sub(r"(?<=\d)\([а-яё-]{3,200}\)(?=руб)", "", s)
    m = re.fullmatch(r"([0-9]+)(?:руб(?:лей|ля|ль)?\.?|р\.)([0-9]{1,2})(?:коп(?:еек|ейки|ейка)?\.?|к\.)", s)
    if m:
        s = m[1] + "." + m[2].zfill(2)
    else:
        s = re.sub(r"(?:руб(?:лей|ля|ль)?\.?|р\.)$", "", s).replace(",", ".")
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]{1,2})?", s):
        return None
    try:
        return Decimal(s)
    except InvalidOperation:
        return None


def rtk3_money(value: object) -> Decimal | None:
    """Accept printed punctuation following two unambiguous kopeck digits."""
    if isinstance(value, str):
        if re.fullmatch(r"\s*(?:\d{1,3}(?:\s\d{3})+|\d+)[.,]\d{2}\.\s*", value):
            value = value.rstrip()[:-1]
        value = re.sub(r"([.,]\s*[0-9]{2})\s*,(?=\s*(?:руб(?:лей|ля|ль)?\.?|р\.)\s*$)", r"\1", value, flags=re.I)
    return money(value)


_DEBT_LABEL = r"(?:просроченн[а-яё]{0,4})?(?:основн[а-яё]{2,3}(?:долг[ау]?|задолженност[ьи])|процент(?:ы|ов)?)"
_FEE_LABEL = (r"(?:расход[а-яё]{0,3}по(?:уплате|оплате))?(?:гос(?:ударственн[а-яё]{1,3})?)?пошлин[а-яё]{1,2}"
              r"(?:(?:по|за(?:рассмотрение|подачу))(?:настоящ|данн|обособленн)[а-яё]{1,3}"
              r"(?:заявлени|спор|требован)[а-яё]{0,3})?")
_PENALTY_LABEL = (r"(?:пен(?:и|ей|я|ям|ями|ях|ю)|неустойк[иуа]|штраф(?:а|ы|ов)?|санкци[ий]|"
                  r"(?:банковск[а-яё]{0,3})?комисси[а-яё]{1,3}|комиссионн[а-яё]{1,3}вознаграждени[а-яё]{1,2}|"
                  r"мораторн[а-яё]{1,3}процент(?:ы|ов)?)")


def _item_label(source: str, position: int, amount: str, label: str) -> bool:
    """Look on both sides of the actual amount, including beyond a clipped quote."""
    before = source[max(0, position - 80):position]
    end = position + len(_money_text(amount))
    after = source[end:end + 80]
    return bool(re.search(label + r"(?:составля(?:ет|ют)|вразмере|всумме)?[:=—–-]*$", before)
                or re.match(r"(?:руб(?:лей|ля|ль)?|р|₽)?\.?[-–—]?" + label, after))


def _award_conflict(claim, context, act, ranges, position, amounts) -> bool:
    """Verify the role of the proposed total and look for omitted priced deductions."""
    from ocr_platform.services import rtk3_regex_candidates as candidates

    stated = claim.included_total
    deducting = amounts["sanction"] or (claim.total_scope == "with_duty" and amounts["duty"])
    if deducting and position is not None and _item_label(act.admitted_money, position, stated.value, _DEBT_LABEL):
        return True
    citation = compact(stated.quote)
    bare = AMOUNTS.fullmatch(citation) or re.fullmatch(r"[\d\s.,]+", citation)
    # Keep offsets from the original quote, but ignore amounts the court refused.
    source = act.order(context)[1] or compact(context)
    offset = act.money.find(_money_text(context), act.operative_money)
    # Inspect the rest of the same enumeration even if the quote ends inside a component.
    start = act.text.find(compact(context), act.operative)
    end = start + len(source)
    tail = act.admitted[end:end + 500] if start >= 0 else ""
    itemized = position is not None and _TOTAL_DETAILS.match(act.admitted_money, position + len(_money_text(stated.value)))
    continuation = re.split(
        r"\b(?:включить|взыскать|признать|учесть|определение|заявление|производство|требовани[ея]|"
        r"в (?:первую|вторую|третью) очередь|по (?:\w+ ){0,2}(?:договору|контракту)|а также(?= [\d ,.]+руб\w*\.? расходов по оплате))\b|"
        r"(?:^|[;.\s])\s*\d{1,3}\.\d{1,3}\.\s+",
        tail, maxsplit=1,
    )[0]
    # A new total with its own breakdown starts a separate claim.
    following = AMOUNTS.search(continuation)
    next_total = following and _TOTAL_DETAILS.match(_money_text(continuation[following.end():]))
    if _TOTAL_DETAILS.match(_money_text(tail)) or itemized and following and not next_total:
        return True
    extended = source + continuation
    cursor = count = 0
    reported = {(item.kind, rtk3_money(item.amount)) for item in claim.components}
    for match in AMOUNTS.finditer(source):
        offset += len(_money_text(source[cursor:match.start()]))
        cursor = match.start()
        if ranges is not None and not any(lo <= offset < hi for lo, hi in ranges):
            continue
        count += 1
        if bare and count > 1:
            return True
        value = rtk3_money(match[0])
        before = act.admitted_money[max(0, offset - 80):offset] if start >= 0 else _money_text(source[max(0, cursor - 80):cursor])
        after = _money_text(extended[match.end():match.end() + 80])
        sanction = (re.search(_PENALTY_LABEL + r"(?:составля(?:ет|ют)|вразмере|всумме)?[:=—–-]*$", before)
                    or re.match(r"[-–—]?" + _PENALTY_LABEL + r"(?!(?:неначисл|отсутству|невзыскива|неподлеж))", after)
                    or candidates.QUALIFIED_PENALTY.search(source[max(0, cursor - 340):cursor]))
        if sanction and value and value != amounts["sanction"] and ("sanction", value) not in reported:
            return True
        fee = extended[max(0, cursor - 100):match.end() + 100]
        if (value and value != amounts["duty"] and ("duty", value) not in reported
                and candidates.CURRENT_DUTY.search(fee) and _item_label(act.admitted_money, offset, match[0], _FEE_LABEL)):
            return True
    return False


def principal_from_award(printed: Decimal | None, scope: str,
                         sanctions: Decimal | None, current_fee: Decimal | None) -> Decimal | None:
    if printed is None or sanctions is None or current_fee is None or scope not in {"with_duty", "without_duty"}:
        return None
    balance = printed - sanctions
    if scope == "with_duty":
        balance -= current_fee
    return balance if balance >= 0 else None


def _money_text(text: str) -> str:
    return re.sub(r"\s+", "", text).casefold().replace(",", ".")


_CLAUSE_BREAK = re.compile(
    # A refusal limited to the remainder is a separate disposition even
    # without a full stop. Keep the verb with the denied part in either order.
    r"(?i:(?<!\bотказать)\s+(?=(?:отказать\s+)?(?:в\s+(?:остальном|(?:остальной|оставшейся)\s+части)|"
    r"(?:во\s+включении|в\s+(?:удовлетворении|признании))\s+(?:остальн|оставш)\w*)\b))"
    r"|(?<=[;!?])\s+|(?<=\.)\s+(?=(?:\d+[.)]\s*)?(?:[А-ЯЁ]|"
    r"(?:включить|признать|учесть|взыскать|требован\w*|заявлен\w*)\b|"
    r"(?:по|во|в)\s+(?:требованию|включении|удовлетворении|остальной\s+части|части)\b))"
    # "100 руб. в реестр" and "100 руб. по договору" continue the same clause.
    r"|(?<=\.)(?<!(?i:\bруб\.))(?<!(?i:\bкоп\.))(?<!(?i:\b[рк]\.))\s+(?=(?:по|во|в)\b)"
    r"|(?i:(?:(?<=,)|(?<=\b[аи])|(?<=\bно)|(?<=\bтакже))\s+(?=(?:отказать\s+)?(?:во\s+включении|"
    r"в\s+(?:остальной\s+части|части|удовлетворении|признании))\b))"
)
_REFUSAL = re.compile(r"\b(?:отказать|не\s+включать|не\s*обоснованн\w*)\b", re.I)
_REQUEST = re.compile(r"\b(?:в\s+удовлетворении|во\s+включении|в\s+признании)\b", re.I)
_CURRENCY_END = re.compile(r"\b(?:руб|коп|р|к)\.$", re.I)
_ORDER_VERB = re.compile(r"\b(?:включить|признать|учесть|взыскать)\b")


def _admitted_text(text: str) -> str:
    # A refusal can be worded in either order (verb first or last). Keep the
    # original offsets so that a clipped quote still inherits the outcome.
    clauses = _CLAUSE_BREAK.split(re.sub(r"\s+", " ", text).strip())
    request = None
    for i, part in enumerate(clauses):
        if _REQUEST.search(part):
            request = i
        if _REFUSAL.search(part):
            for index in range(request if request is not None else i, i + 1):
                clauses[index] = re.sub(r"\S", "_", clauses[index])
            request = None
        elif not _CURRENCY_END.search(part):
            # A dot in "руб." is not the end of a pending application.
            request = None
    return " ".join(clauses)


def _queue_markers(decision: str) -> list[tuple[re.Match, str]]:
    from ocr_platform.services.rtk3_regex_candidates import QUEUE, queue_candidates

    # Resolve precedence on the entire decision before locating the supporting spans.
    effective = {fact.value for fact in queue_candidates(decision)}
    markers = []
    for match in QUEUE.finditer(decision):
        # "очередь 1 000 руб." is not an ordinal in reverse order.
        if match["reverse"] and AMOUNTS.match(decision, match.start("reverse")):
            continue
        markers.extend((match, fact.value) for fact in queue_candidates(match[0]) if fact.value in effective)
    return markers


class AwardSource:
    """Keep offsets in the original act even for a shorter, model-selected quotation."""

    def __init__(self, text: str):
        text = remove_currency_page_marker(text)
        self.text = compact(text)
        # A quote may include the operative heading, but not a request from the reasons.
        boundary = max((marker.start() for marker in OPERATIVE.finditer(text)), default=0)
        self.operative = len(compact(text[:boundary]))
        self.operative_money = len(_money_text(text[:boundary]))
        self.admitted_literal = _admitted_text(text)
        self.admitted = self.admitted_literal.casefold()
        self.money = _money_text(self.text)
        self.admitted_money = _money_text(self.admitted)
        # A court may repeat the amount in both halves of a single command
        # "признать ... обоснованным и включить ...". Bind both verbs even if
        # the model returned only the second half for one of its rows.
        self.linked_verbs: dict[int, int] = {}
        previous = None
        for verb in _ORDER_VERB.finditer(self.admitted, self.operative):
            if previous and previous[0] == "признать" and verb[0] in {"включить", "учесть"}:
                bridge = self.admitted[previous.end():verb.start()]
                if not re.search(r"[;!?]|\.\s*$|(?<!\bруб)(?<!\bкоп)(?<!\b[рк])\.\s", bridge):
                    self.linked_verbs[verb.start()] = previous.start()
            previous = verb

    def order(self, quote: str) -> tuple[int, str]:
        excerpt = compact(quote)
        start = self.text.find(excerpt, self.operative)
        end = start + len(excerpt)
        # A request copied from the reasons is not an admission. Only a
        # breakdown linked to a confirmed order may precede the marker.
        if not excerpt:
            return -1, ""
        if start < 0:
            match = re.compile(literal_pattern(excerpt)).search(self.text, self.operative)
            if not match:
                return -1, ""
            start, end = match.span()
        decision = self.admitted[start:end]
        command = _ORDER_VERB.search(decision)
        position = start + (command.start() if command else 0)
        return self.linked_verbs.get(position, position), decision

    def has_unaccounted_money(self, seen: set[int], document_total: Fact | None) -> bool:
        """Check the whole disposition, even if the model clipped its last item."""
        if EXCESSIVE_GROUPS.search(self.admitted, self.operative):
            return True
        table_starts = {m.start("amount") for m in TABLE_MONEY.finditer(self.admitted, self.operative)}
        parent = (_amount_position(document_total.value, document_total.quote, act=self)
                  if document_total else None)
        cursor = offset = 0
        for match in AMOUNTS.finditer(self.admitted, self.operative):
            offset += len(_money_text(self.admitted[cursor:match.start()]))
            cursor = match.start()
            if offset != parent and offset not in seen and match.start() not in table_starts:
                return True
        return False

    def queue_ranges(self, quote: str, queue: str | None) -> list[tuple[int, int]] | None:
        """Bind each amount to its own queue when one order covers several."""
        _, decision = self.order(quote)
        markers = _queue_markers(decision)
        if len({value for _, value in markers}) < 2:
            return None
        # Common forms: "во вторую 100, в третью 25" or "100 во вторую, 25 в третью".
        before = AMOUNTS.search(decision[:markers[0][0].start()])
        after = AMOUNTS.search(decision[markers[-1][0].end():])
        # A document total can introduce a prefix list, followed by a repeated
        # queue in the closing registry instruction.
        if before and re.search(r"из них\s*:?\s*[-–—]?\s*для удовлетворения во?\s*$",
                                decision[before.end():markers[0][0].start()]):
            before = None
            after = AMOUNTS.search(decision[markers[0][0].end():])
        if bool(before) == bool(after):
            return []  # No unambiguous allocation.
        start = self.money.find(_money_text(quote), self.operative_money)
        ranges = []
        for i, (marker, value) in enumerate(markers):
            if value != queue:
                continue
            if before:
                left, right = markers[i - 1][0].end() if i else 0, marker.start()
            else:
                left = marker.end()
                right = markers[i + 1][0].start() if i + 1 < len(markers) else len(decision)
            ranges.append((start + len(_money_text(decision[:left])), start + len(_money_text(decision[:right]))))
        return ranges


def _amount_position(value: str | None, quote: str, context: str | None = None, *,
                     act: AwardSource | None = None, ranges: list[tuple[int, int]] | None = None) -> int | None:
    """Return the offset of the complete printed amount in the normalized source."""
    if not value:
        return None
    token, citation = _money_text(value), _money_text(quote)
    if not token or not citation:
        return None
    # Locate the citation within its order first. The model may have clipped
    # both excerpts after "руб.", leaving the kopecks just outside the order.
    passage = _money_text(context) if context is not None else citation
    source = act.money if act else passage
    base = source.find(passage, act.operative_money) if act else 0
    if base < 0:  # A separate, anchored breakdown can precede the order.
        base = source.find(passage)
    if base < 0:
        return None
    currency_ended = re.search(r"[а-яё₽]\.?$", token) is not None
    offset = passage.find(citation)
    while offset >= 0:
        for match in re.finditer(re.escape(token), citation):
            start = base + offset + match.start()
            if act and act.admitted_money[start] == "_":
                continue
            if ranges is not None and not any(left <= start < right for left, right in ranges):
                continue
            if re.search(r"\d\.?$", source[max(0, start - 2):start]):
                continue
            tail = source[base + offset + match.end():]
            if not currency_ended and re.match(r"\.?\d|коп|к\.", tail):
                continue
            if not currency_ended and not re.match(r"(?:\([а-яё-]{3,200}\))?(?:руб|р\.|₽)", tail):
                # Naked contract numbers, rates and dates are not currency.
                if ("." not in token or re.match(r"процент\w*годовых", tail)
                        or not re.match(r"\.?[-–—]?(?:основн\w*долг|процент|неустойк|пени|изних|изкоторых)", tail)):
                    continue
            if re.match(r"(?:\([а-яё-]{3,200}\))?(?:(?:руб)?(?:лей|ля|ль)|руб|р)?\.?\d{1,2}(?:коп|к\.)", tail):
                continue
            return start
        offset = passage.find(citation, offset + len(citation))
    return None


def amount_supported(value: str | None, quote: str, context: str | None = None, *,
                     act: AwardSource | None = None, ranges: list[tuple[int, int]] | None = None) -> bool:
    return _amount_position(value, quote, context, act=act, ranges=ranges) is not None


def single_contract_salary_evidence(quote: str, grounds: Fact | None, text: str) -> bool:
    """Bind an Argon non-wage decision to the sole claim's documented contract."""
    if not grounds or grounds.value not in {"Кредитный договор", "Договор займа"}:
        return False
    if not quoted(quote, text) or not quoted(grounds.quote, text):
        return False
    if requisites.explicit_ground_category(quote) != grounds.value or re.search(
            r"зарплат|заработн\w*\s+плат|выходн\w*\s+пособ|оплат\w*\s+труда", text, re.I):
        return False
    contracts = requisites.contract_numbers(quote)
    if not quoted(quote, grounds.quote):
        if (contracts.keys() != requisites.contract_numbers(grounds.quote).keys()
                or requisites.explicit_ground_category(grounds.quote) != grounds.value):
            return False
        cited, basis = requisites.dates(quote), requisites.dates(grounds.quote)
        if cited and basis and {d for d, _ in cited} != {d for d, _ in basis}:
            return False
    return len(contracts) == 1 and contracts.keys() == requisites.contract_numbers(text).keys()


def nonwage_application(quote: str, order: str, text: str, creditor: str | None) -> bool:
    """Link a literal non-wage basis in the sole applicant's heading to its admission."""
    markers = list(OPERATIVE.finditer(text))
    if len(markers) != 1 or not quoted(order, text[markers[0].end():]):
        return False
    header = text[:markers[0].start()]
    if not quoted(quote, header) or re.search(r"зарплат|заработн\w*\s+плат|выходн\w*\s+пособ|оплат\w*\s+труд", text, re.I):
        return False
    applications = list(re.finditer(r"\bзаявлени[еюя]\s+(.{1,220}?)\s+о\s+включении\b", header, re.I | re.S))
    if len(applications) != 1:
        return False
    applicant = applications[0][1].split("(")[0].strip()
    creditor = creditor or applicant
    if re.search(r"в\s+интересах|от\s+имени|в\s+пользу", applications[0][1], re.I):
        return False
    if requisites.tax_identity(creditor):
        return bool(requisites.tax_identity(applicant) == requisites.tax_identity(creditor)
                    and quoted(applications[0][0], quote) and re.search(r"\bНК\s+РФ\b", quote, re.I))
    if requisites.identity(applicant) != requisites.identity(creditor) or not requisites.creditor_value(creditor, order, text).value:
        return False
    return bool(requisites.explicit_ground_category(quote) in {"Кредитный договор", "Договор займа"}
                and re.search(r"по\s+задолженности\s+по\s+договору\b.{1,100}\bот\s+\d{2}\.\d{2}\.\d{4}", quote, re.I | re.S)
                and not requisites.contract_numbers(text)
                and len(re.findall(r"\bдоговор\w*\b", header, re.I)) == 1
                and quoted(quote, header[applications[0].end():]))


def queue_supported(claim: ClaimEvidence, text: str, decision: str, *, allow_shared: bool) -> bool:
    from ocr_platform.services.rtk3_regex_candidates import operative_part, queue_candidates

    quote = claim.priority_queue.quote
    if quoted(quote, claim.decision_quote):
        # A refusal in the order is masked with underscores. Locate the
        # original quote before applying that mask to the same span.
        original = compact(claim.decision_quote)
        span = re.search(literal_pattern(compact(quote)), original if len(original) == len(decision) else decision)
        if not span:
            return False
        start, quote = span.start(), decision[span.start():span.end()]
        if not quote.strip("_ "):
            return False
        queues = {value for marker, value in _queue_markers(decision)
                  if start <= marker.start() and marker.end() <= start + len(quote)}
        if claim.priority_queue.value == "Иное":
            if re.search(r"\b(?:вне очереди|в (?:ином|особом|другом) порядке|внеочередн\w* порядке)\b", quote):
                return bool(not queue_candidates(quote) and (
                    not queue_candidates(decision) or AMOUNTS.search(quote)
                    and all(quoted(item.quote, quote) for item in claim.components)
                    and (not claim.included_total.value or amount_supported(claim.included_total.value, quote))
                    and (claim.components or claim.included_total.value)))
            return bool(not queue_candidates(decision) and re.search(
                r"\b(?:отдельно|(?:пункт\w*|п\.)\s*3\s*(?:стать\w*|ст\.)\s*137)\b",
                quote, re.I,
            ))
        return queues == {claim.priority_queue.value}
    if (not allow_shared or not quoted(quote, operative_part(text)) or not quoted(claim.decision_quote, quote)
            or not requisites.contract_numbers(claim.decision_quote)
            or len(requisites.contract_numbers(quote)) < 2):
        return False
    quote = _admitted_text(quote).casefold()
    commands = re.findall(r"\b(?:включить|признать|установить|учесть|отказать|отложить|взыскать|выделить)\b", quote, re.I)
    return bool(len(commands) == 1 and commands[0].casefold() == "включить"
                and re.search(r"\b(?:в\s+общем\s+размере|в\s+общей\s+сумме|по\s+обоим\s+договорам)\b", quote, re.I)
                and {fact.value for fact in queue_candidates(quote)} == {claim.priority_queue.value})


def admitted_order(quote: str) -> bool:
    """A refusal can mention inclusion, or even start with «Признать»."""
    decision = compact(quote)
    if re.search(r"\bне\s*(?:обоснован|включ|подлеж\w*\s+(?:включению|удовлетворению))", decision):
        return False
    return bool(re.search(r"\b(?:включить|учесть|включ[её]н(?:[оыа]|н\w*)?|подлеж\w*\s+включению)\b", decision)
                or re.search(r"\bпризнать\b.*\b(?:обоснован|установлен|подлежащ)", decision))


def itemized_debt_excludes_salary(quote: str, components: list[Component]) -> bool:
    """Require affirmative principal and interest evidence within this claim."""
    if re.search(r"заработн|зарплат|выходн\w*\s+пособ|оплат\w*\s+труд|трудов\w*\s+договор|работник",
                 compact(quote), re.I):
        return False
    labels = {"principal": r"\bосновн\w*\s+долг", "interest": r"\bпроцент"}
    supported = {
        item.kind for item in components
        if item.kind in labels and rtk3_money(item.amount) and quoted(item.quote, quote)
        and re.search(labels[item.kind], compact(item.quote), re.I)
    }
    return supported == labels.keys()


def excluded_component(quote: str, text: str) -> bool:
    """Reject facts quoted from an operative exclusion, not all mentions of a sum.

    The same number may legitimately occur in two different obligations. Match
    the component's actual excerpt to the exclusion paragraph, not just its amount.
    """
    source = compact(text)
    stop = (r"(?=\s+(?:включить|признать|взыскать|вернуть|возвратить|"
            r"производство\s+по|прекратить\s+производство|определение\s)|"
            r"(?<=\.)\s+(?:государственная\s+пошлина|судебные\s+расходы)\b|$)")
    starts = (r"(?:прекратить\s+производство|производство\s+по|"
              r"в\s+удовлетворении|вернуть|возвратить)")
    for match in re.finditer(starts + r".{0,2200}?" + stop, source):
        block = match.group(0)
        if (re.search(r"прекрат|отказ|вернуть|возврат", block)
                and compact(quote) in block):
            return True
    # The contractual return of borrowed funds can be the event that triggered
    # a penalty. It is distinct from the court ordering a payment to be refunded.
    decision_words = re.sub(
        r"\bвозврат(?:а|у|ом|е)?\s+(?:кредит\w*|(?:микро)?займ\w*)\b", "", quote, flags=re.I,
    )
    return bool(re.search(r"текущ\w*\s+плат[её]ж|вернуть|возврат|прекрат|отказат",
                          decision_words, re.IGNORECASE))


def separately_awarded_fees(text: str) -> list[tuple[Decimal, str]]:
    """Narrow literal fallback for a standalone fee order under art.137(3).

    Only one monetary amount and one operative command are allowed per excerpt.
    Refunds, current payments and a settlement's future payment terms are excluded.
    This does not interpret old court costs or allocate fees across creditors.
    """
    source = re.sub(r"\s+", " ", text).strip()
    ending = r"(?:пункт[а-яё]*\s*3\s*стать[а-яё]*\s*137|п\.\s*3\s*ст\.\s*137)"
    result = []
    for match in re.finditer(r"(?:взыскать|признать\s+понес[её]нные)\b.{0,1100}?" + ending,
                             source, re.IGNORECASE):
        quote = match.group(0)
        commands = re.sub(r"и\s+признать\s+данные\s+(?:судебные\s+)?расходы", "", quote, flags=re.IGNORECASE)
        if len(re.findall(r"\b(?:взыскать|признать|включить|вернуть|прекратить)\b", commands, re.IGNORECASE)) != 1:
            continue
        if not re.search(r"государственн\w*\s+пошлин|госпошлин", quote, re.IGNORECASE):
            continue
        if excluded_component(quote, text) or re.search(r"план|шести\s+месяц|третьим\s+лицом", quote, re.IGNORECASE):
            continue
        values = re.findall(r"(?<![0-9])([0-9][0-9\s]*(?:[,.][0-9]{1,2})?)\s*руб", quote, re.IGNORECASE)
        if len(values) == 1 and (amount := money(values[0])) is not None:
            result.append((amount, quote))
    return list(dict.fromkeys(result))


def normalize_case(value: str | None) -> tuple[str | None, str | None]:
    if not value:
        return None, None
    value = re.sub(r"\s+", "", value).replace("A", "А").replace("a", "А").replace("а", "А")
    value = re.sub("[–—−]", "-", value)
    value = value.replace('«', '').replace('»', '').replace('"', '')
    m = re.fullmatch(r"А([0-9]{1,3})-([0-9]+)(-[0-9]+)?/([0-9]{4}|[0-9]{2})"
                     r"((?:(?:[-/][0-9]+)|(?:[-/]?(?:тр\.?[0-9]+|УТ|Б|Ф)))*(?:\([0-9]+(?:-[0-9]+)*\))?)",
                     value, re.IGNORECASE)
    if not m:
        return None, None
    year = m[4]
    if len(year) == 2:
        if int(year) > datetime.now().year % 100 + 1:
            return None, None
        year = "20" + year
    main = f"А{m[1]}-{m[2]}/{year}"
    return f"А{m[1]}-{m[2]}{m[3] or ''}/{year}{m[5] or ''}", main


def source_case(text: str) -> tuple[str | None, str | None, str]:
    """Recover an unambiguous heading number, never a cited historical case."""
    heading = re.split(r"\b(?:в\s+составе|рассмотрев|рассмотрел|установил|определил)\b", text, maxsplit=1, flags=re.I)[0][:2000]
    found = {}
    case_label = r"(?:дел[оу]\s*№?\s*|№\s*дела\s*(?:[^\n]{0,80}\n)?[^\n]{0,80}?)"
    # Match only the number, so two labels on a single heading line remain ambiguous.
    token = (r"[АAаa]\s*[0-9]{1,3}\s*[-–—−]\s*[0-9]+(?:\s*-\s*[0-9]+)?\s*/\s*[0-9]{2,4}"
             r"(?:(?:[^\S\n]*[-/][^\S\n]*[0-9]+)|(?:[^\S\n]*[-/]?[^\S\n]*(?:тр\.?[0-9]+|УТ|Б|[«\"]?Ф[»\"]?)(?![а-яё])))*")
    token += r"(?:[^\S\n]*\([0-9]+(?:-[0-9]+)*\))?"
    for match in re.finditer(case_label + f"({token})", heading, re.I):
        document, main = normalize_case(match[1])
        if document:
            found[document] = (main, match[1])
    if len(found) == 1:
        document, (main, quote) = next(iter(found.items()))
        return document, main, quote
    return None, None, ""


def inherited_order(quote: str, text: str) -> bool:
    """A list item may inherit the command preceding its colon, inside the order."""
    source, fragment = compact(text), compact(quote)
    if not fragment:
        return False
    for match in re.finditer(literal_pattern(fragment), source):
        prefix = source[:match.start()]
        markers = list(re.finditer(r"о\s*п\s*р\s*е\s*д\s*е\s*л\s*и\s*л\s*:", prefix))
        if not markers:
            continue
        context = prefix[markers[-1].end():]
        commands = list(re.finditer(r"\b(?:включить|признать|учесть|взыскать|отказать|прекратить|возвратить)\b", context))
        if not commands:
            continue
        tail = context[commands[-1].start():]
        if (commands[-1][0] in {"включить", "признать", "учесть"} and len(tail) <= 1800
                and re.search(r"(?:в\s+том\s+числе|из\s+которых)\s*:", tail)
                and not re.search(r"отказ|прекрат|возврат|текущ\w*\s+плат", tail)):
            return True
    return False


def previous_cost(quote: str) -> bool:
    """Only explicit origin, not merely a historical order somewhere in the act."""
    # A wide excerpt can describe both an old and a new fee. Do not transfer
    # the old origin to whichever amount the model picked from that excerpt.
    amounts = re.findall(r"(?<![0-9])([0-9][0-9\s]*(?:[,.][0-9]{1,2})?)\s*руб", quote, re.I)
    if len(amounts) != 1 or re.search(r"по\s+настоящему\s+заявлению|по\s+текущему\s+спору", quote, re.I):
        return False
    return bool(re.search(
        r"(?:пошлин|расход).{0,120}(?:по\s+судебн\w*\s+приказ|в\s+районн\w*\s+суд|"
        r"по\s+решени\w*\s+.{0,60}суд|взысканн\w*\s+(?:заочн\w*\s+)?решени\w*\s+.{0,60}суд)",
        compact(quote), re.I,
    ))


def notarial_collection_cost(quote: str) -> bool:
    return bool(re.search(r"исполнительн\w*\s+надпис\w*\s+нотариус\w*", compact(quote)))


def fee_in_prior_order(item: Component, decision: str) -> bool:
    """A fee listed under a prior order needs separate evidence of a current award."""
    source, quote = compact(decision), compact(item.quote)
    start = source.find(quote)
    if start < 0:
        return False
    context = source[:start + len(quote)]
    commands = re.split(r"\b(?:включить|признать|взыскать)\b", context)
    return bool(re.search(r"на\s+основании\s+судебн\w*\s+приказ", commands[-1])
                and not re.search(r"настоящ\w*\s+(?:спор|заявлен)|за\s+(?:рассмотрение|подачу)", commands[-1]))


# A fee can have its own disposition immediately after a completed debt
# breakdown. Match the fee subject, amount and predicate together so a
# later award cannot change the treatment of an earlier item of equal value.
_FEE_DISPOSITION = re.compile(
    r"(?<=[.;])\s+(?:\d+[.)]\s*)?(?:(?:судебные\s+)?расходы\s+[^.;]{0,200}?по\s+уплате\s+)?"
    r"(?P<label>государственн\w*\s+пошлин\w*)\s+(?:по\s+настоящему\s+требованию\s+)?"
    rf"в\s+(?:размере|сумме)\s+(?P<amount>{AMOUNT})"
    r"\s*,?\s*(?:признать\s+)?(?:подлежа\w*\s+(?:уч[её]ту|возмещению|взысканию)|учитыва\w*\s+в\s+реестре)",
    re.I,
)


def included_contract_cost(item: Component, breakdown: str) -> bool:
    """An item in the court's breakdown of contractual debt, before any separate award."""
    quote, source = compact(item.quote), compact(breakdown)
    start = source.find(quote)
    if start < 0:
        return False
    # A model may quote the whole list for one item. Bind the amount and
    # its cost label to the same clause, without splitting decimal commas.
    clauses = [part for part in re.split(r"[,;](?!\d)|:(?!\s*\d)", quote)
               if re.search(r"пошлин|судебн\w* расходы|(?:доп\.|дополнительн\w*)\s*услуг", part)
               and amount_supported(item.amount, part)]
    if len(clauses) != 1:
        return False
    start += quote.index(clauses[0])
    before = source[:start]
    heading = list(re.finditer(
        r"(?:по\s+(?:кредитному\s+)?договору|по\s+задолженности|в\s+(?:сумме|размере))\b.{0,180}?"
        r"(?:в\s+том\s+числе|из\s+(?:них|котор(?:ой|ых)))", before))
    if not heading:
        return False
    fee_label = re.search(r"пошлин", clauses[0])
    if fee_label:
        position = start + fee_label.start()
        for award in _FEE_DISPOSITION.finditer(source, heading[-1].end()):
            if not (award.start("label") <= position < award.end("label") and amount_supported(item.amount, award["amount"])):
                continue
            printed = list(AMOUNTS.finditer(heading[-1][0]))
            parts = [rtk3_money(match[0]) for match in AMOUNTS.finditer(source, heading[-1].end(), award.start())]
            if len(printed) == 1 and parts and None not in parts and sum(parts) == rtk3_money(printed[0][0]):
                return False
    commands = r"\b(?:взыскать|признать|включить|возвратить)\b"
    if re.search(commands, before[heading[-1].end():]) or re.match(r"\s*(?:\d+[.)]\s*)?взыскать\b", source[start:]):
        return False
    clause = re.split(commands, source[start:], maxsplit=1)[0]
    return not re.search(r"настоящ\w*\s+(?:дел|спор|заявлен)|текущ\w*\s+спор|"
                         r"(?:за|при)\s+(?:рассмотрени|подач)|за\s+включение|отдельн\w*\s+уч[её]т|"
                         r"(?:учесть|учитыва\w*)\s+отдельно", clause)



def _additional_itemized_duty(breakdown: str, item: Component, debt: list[Decimal], total: Decimal) -> bool:
    """The printed debt list must close before the separately paid fee."""
    from ocr_platform.services.rtk3_regex_candidates import _ADDITIONAL_DUTY

    source = compact(breakdown)
    fee = _ADDITIONAL_DUTY.search(source)
    if not fee or not re.match(r",\s*уплаченн\w*\s+плат[её]жным\s+поручением\s*№\s*\d", source[fee.end():]):
        return False
    # Bind the narrow component quote to this occurrence, not an earlier
    # expense of the same value. Compare in source order, not model order.
    printed = [rtk3_money(m[0]) for m in AMOUNTS.finditer(source, 0, fee.start())]
    return (compact(item.quote) in fee[0] and amount_supported(item.amount, fee[0])
            and printed == [total, *debt] and sum(debt) == total)


def joint_contract_numbers(claims: list[ClaimEvidence], act: AwardSource) -> list[str]:
    """Bind bare № references to a single list, never to another order or a case number."""
    from ocr_platform.services.rtk3_regex_candidates import BASIS_DATE, BASIS_DATE_LITERAL, BASIS_LIST_SEPARATOR

    if len(claims) < 2:
        return []
    _, decision = act.order(claims[0].decision_quote)
    if not admitted_order(decision) or any(
        c.components or c.included_total.value or compact(c.decision_quote) != decision for c in claims
    ):
        return []
    number = r"№\s*([\w/-]+(?:\.[\w/-]+)*)"
    reference = rf"(?:{BASIS_DATE})?\s*{number}(?:\s+(?:от\s+)?{BASIS_DATE_LITERAL})?"
    # The first card agreement may be called «эмиссионный контракт»
    # (also «эмиссионному контакту» in the operative text).
    heading = (r"\b(?:договор\w*(?:\s+о выпуске и обслуживании кредитн\w* карт\w*)?"
               r"|эмиссионн\w+ контр?акт\w*)(?:\s*:)?")
    separator = rf"{BASIS_LIST_SEPARATOR.pattern}(?:(?:по\s+)?(?:кредитн\w*\s+)?{heading})?"
    # Read through the end of the actual list, even when the quote stops at the second contract.
    start = act.admitted.index(decision, act.operative)
    group = re.search(rf"{heading}{reference}(?:{separator}{reference})+", act.admitted[start:], re.I)
    if not group or group.end() > len(decision):
        return []
    listed = re.findall(number, group[0])
    # The same command may cite the bankruptcy statute after the contract list.
    references = re.sub(r"\bзакона(?: от \d{2}\.\d{2}\.\d{4})? № ?127- ?фз\b", "", decision)
    if len(listed) != len(claims) or len(set(listed)) != len(listed) or references.count("№") != len(listed):
        return []
    numbers = []
    for claim in claims:
        refs = re.findall(number, claim.breakdown_quote)
        if len(refs) != 1 or not quoted(claim.breakdown_quote, decision):
            return []
        numbers.append(refs[0])
    return numbers if {n.casefold() for n in numbers} == set(listed) else []


_JOINT_COMPONENT = re.compile(
    rf"(?P<amount>{AMOUNT})\s*(?:[-–—]\s*)?(?:просроченн\w* )?"
    r"(?:(?P<principal>основн\w* долг\w*)|процент\w*(?: на просроченн\w* основн\w* долг\w*)?|"
    r"неустойк\w*(?: за (?:просроченн\w* )?(?:основн\w* долг\w*|процент\w*))?|пен[ияеь]|штраф\w*)\b",
    re.IGNORECASE,
)


def joint_component_sum(quote: str) -> Decimal | None:
    """Require one contiguous list with each price labelled once and no unclassified amount."""
    source = joint_debt_order(compact(quote))
    parts = list(_JOINT_COMPONENT.finditer(source))
    if (len(parts) < 2 or not any(item["principal"] for item in parts)
            or re.search(r"остаток|за вычетом|не установле|не определ|не указан|комисси|расход|пошлин", source)
            or [item["amount"] for item in parts] != AMOUNTS.findall(source)
            or any(not re.fullmatch(r"\s*[,;]?\s*(?:и\s+)?", source[a.end():b.start()])
                   for a, b in pairwise(parts))):
        return None
    amounts = [rtk3_money(item["amount"]) for item in parts]
    return sum(amounts) if all(amounts) else None


_DUTY_LABEL = r"(?:(?:судебные )?расходы по (?:уплате|оплате) )?(?:государственн\w* пошлин\w*|госпошлин\w*)"
_DUTY_PAYER = r"с (?:должника|[а-яё-]+ [а-яё-]+ [а-яё-]+(?= в пользу ))"
_DUTY_PAYEE = (
    r'в (?:доход (?:федерального )?бюджета|пользу (?:кредитора|заявителя|'
    r'(?:ооо|пао|ао|нао|банк) (?:[«"][^»";\d]{1,120}[»"]|[а-яё-]+)))'
)
# A currency abbreviation is not a sentence boundary by itself. Require a
# complete recovery, including its parties, before ignoring that one amount.
_BANKRUPTCY_LAW = (
    r"(?: федерального закона(?: от \d{2}\.\d{2}\.\d{4})?(?: № ?127- ?фз)?"
    r'(?: [«"]о несостоятельности \(банкротстве\)[»"])?)?'
)
_ASSIGNED_DUTY = re.compile(
    rf"(?<=\.) судебные расходы по уплате государственной пошлины в размере {AMOUNT} "
    rf"подлежат отнесению на должника и удовлетворению в порядке, предусмотренном пунктом 3 статьи 137{_BANKRUPTCY_LAW}"
    r"\.?(?=$| заявление о составлении мотивированного определения\b)"
)


def joint_expense(operative: str) -> re.Match | None:
    """A distinct article 137 fee command, never an item in the debt breakdown."""
    commands = list(re.finditer(r"\b(?:взыскать|включить|признать|вернуть|возвратить)\b", operative))
    if not commands:
        return None
    last = commands[-1]
    if last[0] not in {"взыскать", "включить"} or not AMOUNTS.search(operative, 0, last.start()):
        return None
    fee = re.compile(
        r"(?:взыскать|включить)\b.{0,1000}?\bгосударственной пошлины\b.{0,100}?"
        r"(?:ст\.|статьи) 137\b"
    ).match(operative, last.start())
    if fee and len(AMOUNTS.findall(fee[0])) == 1 and not re.search(
        r"неустойк|основн\w+ долг|процент|штраф|отказ|возврат", fee[0]
    ):
        return fee
    return None


def joint_debt_order(order: str, *, after: int = 0) -> str:
    """The model may include the separate article 137 cost order in the same quote."""
    charge = _ASSIGNED_DUTY.search(order, after)
    if charge and order.count("пошлин") == 1:
        return order[:charge.start()] + order[charge.end():]
    return order


SEPARATE_RECOVERY = re.compile(
    r"(?:[.;]|(?<=[.;]))"
    rf"(?: в соответствии с пунктом 3 статьи 137{_BANKRUPTCY_LAW}"
    r" требования (?:в части неустойки|об установлении штрафных санкций) учесть отдельно в реестре"
    r"(?: требований кредиторов, как подлежащие удовлетворению)? после погашения основной суммы"
    r" задолженности(?: и причитающихся процентов)?\.)?"
    r"\s+(?:\d{1,2}[.)] )?"
    rf"(?:(?P<active>взыскать) (?:{_DUTY_PAYER} )?(?P<payee>{_DUTY_PAYEE} )?)?"
    rf"(?:{_DUTY_LABEL} (?:в (?:размере|сумме) )?{AMOUNTS.pattern}|{AMOUNTS.pattern} (?:[-–—] )?{_DUTY_LABEL})"
    rf"(?(active)|,? подлежащ\w* взысканию(?: {_DUTY_PAYER})?)(?(payee)|(?: {_DUTY_PAYEE})?)"
    r"(?:, учитываются в реестре(?: требований кредиторов)? (?:согласно|применительно к) пункту 3 статьи 137"
    rf"{_BANKRUPTCY_LAW})?"
    r"(?=\.?$|(?:\.|(?<=\.)) (?:определение (?:может быть обжаловано|подлежит немедленному исполнению)"
    r"|заявление о составлении мотивированного определения)\b)"
)


# A joint award legitimately lacks a per-contract breakdown. Only a note
# describing that fact alone is informational. Keep all other uncertainties.
_ALLOCATION_NOTE = re.compile(
    r"(?:суммы по договорам не (?:выделены|распределены)|"
    r"(?:(?:включена )?единая сумма|суд включил общую сумму задолженности)"
    rf"(?: (?P<net>{AMOUNT}))?(?: и государственную пошлину (?P<fee>{AMOUNT}))?"
    r"(?: по (?:двум )?(?:кредитным )?договорам)? без (?:разбивки|распределения)"
    r"(?: между ними| по (?:кредитным )?договорам)?)"
    rf"(?:\. государственная пошлина (?P<separate>{AMOUNT}) учтена отдельно|"
    rf", а также отдельно учтена государственная пошлина (?P<expense>{AMOUNT}) без разбивки по договорам)?\.?"
)


def _allocation_note(note: str, total: Fact | None, act: AwardSource, order: str = "") -> bool:
    if total is None:
        note = compact(note)
        if note == "суммы по договорам не выделены.":
            return True
        # With a calculated total the model can describe both missing
        # allocation and missing printed total. Retain any other concern.
        if not joint_component_sum(order):
            return False
        amounts = [money(m[0]) for m in AMOUNTS.finditer(note)]
        if amounts and amounts != [money(m[0]) for m in AMOUNTS.finditer(act.admitted, act.operative)]:
            return False
        summary = re.sub(rf" \({AMOUNT}(?: и {AMOUNT})*\)", "", note)
        summary = re.sub(r" \(№[^()]+\)", lambda m: "" if m[0][2:-1] in order else m[0], summary)
        return bool(re.fullmatch(
            r"суд включил общие суммы (?:задолженности|основного долга, процентов, неустоек)"
            r" и государственной пошлины по \w+ договорам без (?:разбивки|распределения сумм)"
            r" между (?:ними|договорами)(?:; общий итог судом не напечатан| и без указания общего напечатанного итога)\.?",
            summary,
        ))
    # A note about a separately awarded fee is informational only when its
    # amount agrees with the distinct order in the operative part.
    fee_note = re.fullmatch(
        r"суммы по договорам не выделены\. отдельно (?:взыскана|включены) "
        rf"{_DUTY_LABEL} в размере ({AMOUNT}) (?:за счет средств конкурсной массы по всем \w+ договорам )?"
        r"без распределения (?:между ними|по договорам)\.?", compact(note))
    if fee_note:
        fee = joint_expense(act.admitted[act.operative:])
        return bool(fee and money(AMOUNTS.search(fee[0])[0]) == money(fee_note[1]))
    match = _ALLOCATION_NOTE.fullmatch(compact(note))
    if not match or not total or (match["net"] and money(match["net"]) != rtk3_money(total.value)):
        return False
    fees = [match[key] for key in ("fee", "separate", "expense") if match[key]]
    return not fees or (len(fees) == 1
                        and (recovery := SEPARATE_RECOVERY.search(act.admitted, act.operative)) is not None
                        and [money(m[0]) for m in AMOUNTS.finditer(recovery[0])] == [money(fees[0])])


def build_fields(
    evidence: DocumentEvidence, text: str, profile: dict, *, recover_from_source: bool = True,
    confirmed_absence: set[tuple[int, str]] | None = None,
    document_total: Fact | None = None, document_scope: str = "unknown",
    contract_numbers: list[str] | None = None, undivided: set[int] | None = None,
) -> dict:
    fields = {name: {"value": None, "confidence": None, "reasoning": "Не установлено по документу.",
                     "source": VERSION} for name in profile["fields"]}

    def put(name, value, quote="", problem=""):
        if name not in fields:
            return
        fields[name] = {"value": value, "confidence": None,
                        "reasoning": ((problem + (" Основание: " + quote if quote else "")) if problem
                                      else quote or "Вычислено по подтверждённым компонентам определения."),
                        "source": VERSION}
        if problem:
            fields[name]["validation_issue"] = problem

    def fact(name):
        f = getattr(evidence, name)
        return f if f.value and quoted(f.quote, text) else None

    header = fact("document_case_number")
    document, main = normalize_case(header.value if header else None)
    # The normalized header value must correspond to a number in its quote.
    if header:
        candidates = re.findall(r"[АAаa]\s*[0-9]{1,3}\s*[-–—−]\s*[0-9]+(?:\s*-\s*[0-9]+)?\s*/\s*[0-9]{2,4}"
                                r"(?:\s*/\s*тр\.?\s*[0-9]+)?(?:[^\S\n]*\([0-9]+(?:-[0-9]+)*\))?",
                                header.quote, re.IGNORECASE)
        if document not in [normalize_case(c)[0] for c in candidates]:
            document, main = None, None
    recovered_document, recovered_main, recovered_quote = source_case(text) if recover_from_source else (None, None, "")
    if recovered_document:
        document, main = recovered_document, recovered_main
        header = Fact(value=document, quote=recovered_quote)
    put("document_case_number", document, header.quote if header else "")
    put("case_number", main, header.quote if header else "")

    creditor = evidence.creditor
    resolved_creditor = requisites.creditor_value(
        creditor.value, creditor.quote, text)
    if recover_from_source and not resolved_creditor.value and creditor.value:
        # A rewritten model quote is not evidence. Recover a literal company
        # record only when the same legal name also occurs in an admitted order.
        bound = requisites.source_inn(text, "creditor_inn", creditor.value)
        admitted = any(quoted(claim.decision_quote, text) and requisites.creditor_value(
            creditor.value, claim.decision_quote, text).value for claim in evidence.claims)
        if bound.value and admitted:
            resolved_creditor = requisites.creditor_value(creditor.value, bound.quote, text)
    put("creditor", resolved_creditor.value, resolved_creditor.quote, resolved_creditor.problem)

    for name in ["debtor_inn", "creditor_inn"]:
        # Recover from actual labeled records even if the model shortened a
        # quote or selected another spouse's number. Never repair its digits.
        resolved = requisites.source_inn(text, name, resolved_creditor.value) if recover_from_source else None
        if resolved and resolved.value:
            put(name, resolved.value, resolved.quote)
            continue
        f = fact(name)
        value = re.sub(r"\s+", "", f.value) if f else None
        digits = set(re.findall(r"(?<![0-9])(?:[0-9]{12}|[0-9]{10})(?![0-9])", f.quote)) if f else set()
        role = r"должник|граждан|банкрот" if name == "debtor_inn" else r"кредитор|заявител|взыскател|банк|п[ао]о|\bооо\b|\bао\b|\bип\b|ифнс|фнс|инспекци"
        has_role = bool(f and re.search(role, f.quote, re.IGNORECASE))
        if f and not has_role and name == "debtor_inn":
            source = compact(text)
            for occurrence in re.finditer(literal_pattern(compact(f.quote)), source):
                prefix = source[:occurrence.start()][-100:].rstrip()
                if re.search(r"(?:должник[а-яё]*|гражданин[а-яё]*|реестр[а-яё]* требований кредиторов)\s*[-—–,:]?\s*$", prefix):
                    has_role = True
                    break
        conflicting_role = bool(f and re.search(
            r"кредитор|заявител|взыскател|поручител|\bип\b" if name == "debtor_inn" else r"должник|поручител",
            f.quote, re.IGNORECASE))
        # If the act identifies a full debtor name, local role words alone may
        # refer to a different debtor inside a settlement. Require name binding.
        if name == "debtor_inn" and requisites.debtor_anchors(text):
            value = None
        if name == "creditor_inn" and f:
            linked = requisites.creditor_value(resolved_creditor.value, f.quote, text)
            if not linked.value:
                value = None
        if not (value and re.fullmatch(r"[0-9]{12}" if name == "debtor_inn" else r"(?:[0-9]{10}|[0-9]{12})", value)
                and digits == {value} and has_role and not conflicting_role):
            value = None
        put(name, value, f.quote if f else "", "Неоднозначная или неподтверждённая связь ИНН с субъектом." if not value else "")
        available = requisites.INN.findall(text)
        if value is None and not any(len(inn) == 12 if name == "debtor_inn" else True for inn in available):
            fields[name].pop("validation_issue", None)
            fields[name]["external_data_required"] = True
            fields[name]["reasoning"] = "ИНН не найден среди явно обозначенных реквизитов документа; требуется дополнение из проверенного внешнего источника."
    if fields.get("debtor_inn", {}).get("value") and fields["debtor_inn"]["value"] == fields["creditor_inn"]["value"]:
        for name in ["debtor_inn", "creditor_inn"]:
            put(name, None, problem="Один ИНН приписан должнику и кредитору; требуется проверка субъектов.")

    if recover_from_source:
        resolved = requisites.ruling_date(text)
        put("inclusion_date", resolved.value, resolved.quote, resolved.problem)
    if "kad_publication_date" in fields:
        fields["kad_publication_date"] = publication_date_field()
    grounds = fact("grounds")
    category = (grounds.value if grounds and
                requisites.explicit_ground_category(grounds.quote, resolved_creditor.value) == grounds.value else None)
    put("grounds", category, grounds.quote if category else "")
    put("grounds_ocr", grounds.quote if grounds else None, grounds.quote if grounds else "")

    rows, problems, ledger_reasons = [], [], []
    # Trial patches are scored before merge. Only emit disputes from the chosen rows.
    disputes = []
    reviewing = field_review.current.get() is not None and not recover_from_source

    def dispute(key, value, quote, reason):
        if not reviewing or value is None or value == "":
            return False
        disputes.append((f"claims/{len(rows)}/{key}", value, quote, reason))
        return True

    incomplete_layout = False
    act = AwardSource(text)
    joint = joint_contract_numbers(evidence.claims, act) if not recover_from_source and contract_numbers is None else []
    if undivided:
        joint = contract_numbers
    joint_order = compact(evidence.claims[0].decision_quote) if joint else ""
    if not evidence.claims_complete or (evidence.uncertainty and not (
            joint and _allocation_note(evidence.uncertainty, document_total, act, joint_order))):
        problems.append(evidence.uncertainty or "Не подтверждена полнота требований.")
    seen_amounts: set[int] = set()
    row_totals: set[int] = set()
    seen_orders: dict[int, list[tuple[str | None, str | None]]] = {}
    pending_balances = {}
    for claim_index, claim in enumerate(evidence.claims):
        pooled = claim_index in undivided if undivided is not None else bool(joint)
        first_dispute = len(disputes)
        layout_issue = ""
        contracts = requisites.contract_numbers(claim.decision_quote)
        scoped_breakdown = not pooled and len(contracts) > 1
        if scoped_breakdown:
            scoped = requisites.contract_numbers(claim.breakdown_quote)
            if ((not contract_numbers and (len(scoped) != 1 or not scoped.keys() <= contracts.keys()))
                    or not quoted(claim.breakdown_quote, text)
                    or not all(quoted(item.quote, claim.breakdown_quote) for item in claim.components)):
                layout_issue = "Не разделены суммы по разным договорам."
                if not reviewing:
                    problems.append(layout_issue)
                    incomplete_layout = True
                    continue
                scoped = {}
            contracts = scoped
        number = next(iter(contracts.values())) if len(contracts) == 1 else None
        if contract_numbers or joint:
            number = (contract_numbers or joint)[claim_index] or number
        ledger_reasons.append(
            f"{claim.priority_queue.value}: " + "; ".join(
                f"{c.kind} {c.amount}: {c.quote}" for c in claim.components))
        errors = []
        position, decision = act.order(claim.decision_quote)
        if not decision:
            errors.append("Не подтверждён фрагмент окончательного решения.")
        duty_award = (all(c.kind == "duty" for c in claim.components) and bool(claim.components)
                      and re.search(r"взыскать", decision, re.I)
                      and re.search(r"(?:пункт\w*\s*3\s*стать\w*|п\.\s*3\s*ст\.)\s*137", decision, re.I))
        if not (admitted_order(decision)
                or duty_award or inherited_order(claim.decision_quote, text)):
            errors.append("Цитата не содержит команды суда о требовании.")
        queue = claim.priority_queue.value
        queue_issues = errors if recover_from_source else problems
        if queue not in QUEUES or not queue_supported(claim, text, decision, allow_shared=not recover_from_source):
            reason = ("Цитата не подтверждает требование за реестром." if queue == "За реестром"
                      else "Не установлена очередь требования.")
            if not dispute("priority_queue", queue, claim.priority_queue.quote, reason):
                queue_issues.append(reason)
                queue = None
        # Remainder-only claims have no components to deduplicate. A single
        # order can still cover distinct contracts or explicit priority queues.
        prior_claims = seen_orders.setdefault(position, [])
        contract = number.casefold() if number else None
        ranges = act.queue_ranges(claim.decision_quote, queue)
        stated = claim.included_total
        total_context = claim.decision_quote
        if scoped_breakdown and quoted(claim.breakdown_quote, total_context) and quoted(stated.quote, claim.breakdown_quote):
            total_context = claim.breakdown_quote
        total_position = _amount_position(stated.value, stated.quote, total_context, act=act, ranges=ranges)
        if total_position in seen_amounts or any(
                (not contract or not other or contract == other) and (not queue or not priority or queue == priority)
                for other, priority in prior_claims):
            layout_issue = "Повтор требования по тому же распоряжению суда."
            # Confirming a row's fields cannot establish a second award.
            problems.append(layout_issue)
            incomplete_layout = True
            if not reviewing and not (contract_numbers and all(contract_numbers)):
                continue
        if layout_issue:
            errors.append(layout_issue)
            dispute("priority_queue", queue, claim.priority_queue.quote, layout_issue)
            if claim.pledge_resolution != "unknown":
                dispute("pledge_resolution", claim.pledge_resolution, claim.pledge_quote, layout_issue)
            dispute("is_salary_or_severance", claim.is_salary_or_severance, claim.salary_quote, layout_issue)
        prior_claims.append((contract, queue))
        scoped_total = bool(stated.value) and claim.total_scope != "unknown"
        complete = claim.components_complete and (bool(claim.components) or scoped_total)
        if not complete and not pooled:
            problems.append("Не подтверждена полнота денежных компонентов.")
        breakdown = "" if pooled else claim.breakdown_quote
        if (breakdown and not scoped_breakdown and claim.components
                and all(quoted(item.quote, claim.decision_quote) for item in claim.components)
                and (not claim.included_total.value or not amount_supported(claim.included_total.value, breakdown, act=act))):
            breakdown = ""
        if breakdown:
            # Earlier reasons may explain an admitted gross sum, but cannot
            # replace the court's final disposition. Require independent totals
            # in both passages and exact arithmetic below.
            direct_items = (contract_numbers and claim.components and not claim.included_total.value
                            and quoted(breakdown, claim.decision_quote)
                            and all(quoted(item.quote, breakdown) for item in claim.components))
            if (not quoted(breakdown, text) or not direct_items and (
                    not claim.included_total.value or not amount_supported(claim.included_total.value, breakdown, act=act))
                    or excluded_component(breakdown, text)):
                if scoped_breakdown:
                    errors.append("Разбивка не связана с итоговой включённой суммой.")
                else:
                    problems.append("Разбивка не связана с итоговой включённой суммой.")
                    breakdown = ""
            ledger_reasons.append("Разбивка включённого требования: " + breakdown)
        if claim.uncertainty and not (joint and _allocation_note(claim.uncertainty, document_total, act, joint_order)):
            # Preserve independently supported arithmetic while still requiring
            # review of the model's advisory/semantic uncertainty.
            problems.append(claim.uncertainty)
        amounts = {kind: Decimal(0) for kind in ["principal", "interest", "sanction", "duty", "prior_cost", "contract_cost"]}
        supported_kinds = set()
        invalid_categories = set()
        unsupported_amounts = {}
        has_debt_item = False
        entries = []
        disputed_component = False
        for component_index, component in enumerate(claim.components):
            # The model may call an old order's fee 'duty'; its explicitly
            # quoted origin determines the accounting category, not the label.
            if component.kind == "duty" and previous_cost(component.quote):
                component = component.model_copy(update={"kind": "prior_cost"})
                ledger_reasons.append("Расходы по прежнему судебному акту учтены в составе долга, не как пошлина текущего включения: " + component.quote)
            if commission_item(component):
                component = component.model_copy(update={"kind": "sanction"})
            category = next(name for name, kinds in CATEGORY_FIELDS.items() if component.kind in kinds)
            # Even a rejected debt item must not be silently replaced by subtraction.
            has_debt_item |= category == "principal_debt"
            amount = rtk3_money(component.amount)
            context = claim.decision_quote
            if breakdown and (scoped_breakdown or not quoted(component.quote, context)):
                context = breakdown
            origin = _amount_position(component.amount, component.quote, context, act=act, ranges=ranges)
            # Inspect both sides in the original order, even if the quote omitted the total label.
            if origin is not None and len(claim.components) > 1 and (
                (_TOTAL_LABEL.search(act.admitted_money[max(0, origin - 100):origin]) and not component_subtotal(act.admitted_money[max(0, origin - 100):origin]))
                or _TOTAL_DETAILS.match(act.admitted_money, origin + len(_money_text(component.amount)))
            ):
                problems.append("Итог нельзя повторно учитывать как составляющую.")
                continue
            component_errors = list(errors) if reviewing else []
            if amount is None or not quoted(component.quote, context) or origin is None or origin in seen_amounts:
                reason = "Неподтверждённый, повторный или некорректный денежный компонент."
                problems.append(reason)
                if not reviewing:
                    invalid_categories.add(category)
                    continue
                component_errors.append(reason)
            patterns = {"principal": r"долг|задолжен|требован", "interest": r"процент",
                        "sanction": r"неустойк|пен[ияеь]|штраф|санкц|мораторн",
                        "duty": r"(?:гос[–-]?)?пошлин", "prior_cost": r"пошлин|судебн\w*\s+расход|издерж|исполнительн\w*\s+надпис",
                        "contract_cost": r"пошлин|судебн\w*\s+расход|услуг"}
            kind_quote = component.quote
            if component.kind == "duty" and len(claim.components) == 1:
                # A separate fee order may quote only its amount. The exact
                # operative paragraph then supplies the kind, not another claim.
                kind_quote = claim.decision_quote
            if not (re.search(patterns[component.kind], kind_quote, re.IGNORECASE)
                    or component.kind == "principal" and public_payment_principal(kind_quote)
                    or component.kind == "sanction" and (commission_item(component) or separately_accounted_sanction(component, claim.decision_quote))):
                component_errors.append("В цитате не подтверждён вид денежного компонента.")
            if component.kind == "contract_cost" and not included_contract_cost(component, breakdown or claim.decision_quote):
                component_errors.append("Не подтверждено включение расходов в состав задолженности по договору.")
            if component.kind == "interest" and re.search(patterns["sanction"], component.quote, re.IGNORECASE):
                component_errors.append("Неустойка за проценты не является обычными процентами.")
            if component.kind == "duty" and re.search(r"вернуть|возврат|возвращ", component.quote, re.IGNORECASE):
                component_errors.append("Возвращаемая пошлина не является включённым требованием.")
            if component.kind == "duty" and fee_in_prior_order(component, claim.decision_quote):
                component_errors.append("Не установлено, относится ли пошлина по судебному приказу к текущему включению.")
            if component.kind == "duty" and not recover_from_source and included_contract_cost(component, breakdown or claim.decision_quote):
                component_errors.append("Пошлина внутри состава долга ошибочно отнесена к отдельной пошлине.")
            if excluded_component(component.quote, text):
                component_errors.append("Денежный компонент относится к прекращённой, отказанной или возвращаемой части/текущему платежу.")
            if component.kind == "principal" and (re.search(patterns["sanction"], component.quote, re.IGNORECASE)
                    or public_payment_principal(component.quote) is False):
                component_errors.append("Общая сумма с санкциями не является целиком основным долгом.")
            if component.kind == "prior_cost" and not notarial_collection_cost(component.quote) and not re.search(
                    r"судебн\w*\s+приказ|решени|ранее|установлен\w*\s+судебн",
                    claim.decision_quote + " " + breakdown, re.IGNORECASE):
                target = component_errors if reviewing else problems
                target.append("Не подтверждено происхождение ранее присуждённых судебных расходов.")
            if component_errors and dispute(f"components/{component_index}/{category}", component.amount,
                                             component.quote, " ".join(component_errors)):
                disputed_component = True
                if amount is None:
                    unsupported_amounts.setdefault(category, []).append(component.amount)
                    invalid_categories.add(category)
                    continue
            elif component_errors:
                problems.extend(component_errors)
                invalid_categories.add(category)
                continue
            # A verdict can confirm a quotation, not a second occurrence of it.
            if origin in seen_amounts:
                continue
            if origin is not None:
                seen_amounts.add(origin)
            entries.append((origin, component, amount))
        explicit = rtk3_money(stated.value)
        invalid_total = bool(stated.value and (explicit is None or not quoted(stated.quote, claim.decision_quote)
                                               or total_position is None))
        # Only normalize a fully verified individual list. A disputed component
        # may be retained for review, but cannot establish a different scope.
        if (not recover_from_source and complete and breakdown and not errors and not invalid_total
                and claim.total_scope == "with_duty" and total_position is not None
                and quoted(breakdown, claim.decision_quote) and quoted(stated.quote, breakdown)
                and not disputed_component and len(entries) == len(claim.components) > 1
                and all(part.kind != "duty" and quoted(part.quote, breakdown) for _, part, _ in entries)):
            entries.sort(key=lambda entry: entry[0])
            origin, last, amount = entries[-1]
            debt = [value for _, _, value in entries[:-1]]
            if (last.kind == "contract_cost" and not previous_cost(last.quote)
                    and _additional_itemized_duty(breakdown, last, debt, explicit)):
                entries[-1] = (origin, last.model_copy(update={"kind": "duty"}), amount)
                claim = claim.model_copy(update={"total_scope": "without_duty"})
                ledger_reasons.append("Пошлина сверх подтверждённого итога задолженности: " + last.quote)
        for _, component, amount in entries:
            amounts[component.kind] += amount
            supported_kinds.add(component.kind)
        principal = amounts["principal"] + amounts["interest"] + amounts["prior_cost"] + amounts["contract_cost"]
        # A single-component award may use one printed amount for its own
        # component and total, but a second row must have independent evidence.
        if total_position is not None and not invalid_total:
            seen_amounts.add(total_position)
            row_totals.add(total_position)
        if reviewing and errors and stated.value:
            dispute("included_total", stated.value, stated.quote, " ".join(errors))
        if reviewing and (claim.components or stated.value):
            errors.clear()
        # A shared admission quote may include the preceding claim's penalties.
        # Limit the scan only to a validated row excerpt containing its own award.
        award_context = (breakdown if len(evidence.claims) > 1 and breakdown
                         and quoted(breakdown, total_context) and quoted(stated.quote, breakdown)
                         and all(quoted(item.quote, breakdown) for item in claim.components) else total_context)
        by_remainder = (complete and scoped_total and not has_debt_item
                        and not _award_conflict(
                            claim, award_context, act, ranges, total_position, amounts))
        if invalid_total:
            reason = "Явный итог требования не подтверждён окончательным решением."
            if not (reviewing and by_remainder and explicit is not None):
                problems.append(reason)
            if dispute("included_total", stated.value, stated.quote, reason):
                invalid_total = explicit is None
        if by_remainder:
            # Keep proposed values for review, but do not use them in arithmetic
            # until every disputed input to this balance has been confirmed.
            unresolved = [path for path, *_ in disputes[first_dispute:]
                          if (path.endswith("/included_total") or "/components/" in path)
                          and not field_review.current.get().verdicts.get(path, {}).get("accepted")]
            if unresolved:
                pending_balances[claim_index] = unresolved
            # A separately awarded fee affects the gross amount only.
            if invalid_total or invalid_categories or any(
                claim.total_scope == "with_duty" or not path.endswith("/pau_only_amount") for path in unresolved
            ):
                invalid_categories.add("principal_debt")
            elif ((balance := principal_from_award(explicit, claim.total_scope, amounts["sanction"], amounts["duty"])) is None
                  or scoped_breakdown and not quoted(stated.quote, breakdown)):
                invalid_categories.add("principal_debt")
                problems.append("Не подтверждён расчёт основного долга из итога этой строки.")
            else:
                principal = balance
        net = principal + amounts["sanction"]
        total = net + amounts["duty"]
        missing_principal = False
        if stated.value and not invalid_total:
            allowed = {"with_duty": {total}, "without_duty": {net}, "unknown": {net, total}}
            lower_bound = total if claim.total_scope == "with_duty" else net
            if explicit is None or explicit < lower_bound or (complete and not invalid_categories and explicit not in allowed[claim.total_scope]):
                reason = "Компоненты не совпадают с явно указанным судом итогом."
                # A missing principal is not a proposed zero. Retry just that absent component.
                if (reviewing and principal == 0 and not supported_kinds.intersection(CATEGORY_FIELDS["principal_debt"])
                        and explicit is not None and explicit > total and not by_remainder):
                    missing_principal = True
                    # Inconsistent itemization is not evidence of zero deductions.
                    invalid_categories.add("principal_debt")
                else:
                    # A verifier may confirm the quotation, never waive a decimal mismatch.
                    if dispute("included_total", stated.value, stated.quote, reason):
                        problems.append(reason)
                    else:
                        errors.append(reason)
        duty_only = amounts["duty"] > 0 and net == 0
        pledge = claim.pledge_resolution
        pledge_problems = []
        if scoped_breakdown and pledge != "unknown" and not (
                quoted(claim.pledge_quote, claim.breakdown_quote)
                or requisites.contract_numbers(claim.pledge_quote).keys() == contracts.keys()
                or pledge == "no" and evidence.claims_complete and ordinary_admission_without_pledge(
                    claim.pledge_quote, claim.decision_quote, text)):
            pledge_problems.append("Не подтверждена связь залогового решения с конкретным договором.")
        if pledge in {"yes", "separated"} and not quoted(claim.pledge_quote, claim.decision_quote):
            pledge_problems.append("Залоговый статус не подтверждён окончательным решением.")
        if pledge == "yes" and (not re.search(r"залог|обеспеченн\w*\s+ипотек", claim.pledge_quote, re.IGNORECASE)
                                or re.search(r"не\s*обеспеч|отлож|отдельн|выдел|прекрат|отказ", claim.pledge_quote, re.IGNORECASE)):
            pledge_problems.append("Цитата не подтверждает включение именно залогового требования.")
        if pledge == "separated" and not re.search(r"отлож|отдельн|выдел", claim.pledge_quote, re.IGNORECASE):
            pledge_problems.append("Не подтверждено отдельное рассмотрение залога.")
        if pledge == "no" and (not recover_from_source or re.search(r"залог|ипотек", claim.decision_quote, re.IGNORECASE)):
            if not (quoted(claim.pledge_quote, claim.decision_quote)
                    and re.search(r"не\s*обеспеч|не являет|отказ", claim.pledge_quote, re.IGNORECASE)
                    and (recover_from_source or re.search(r"залог|ипотек", claim.pledge_quote, re.IGNORECASE))
                    or evidence.claims_complete and ordinary_admission_without_pledge(
                        claim.pledge_quote, claim.decision_quote, text)):
                pledge_problems.append("Упоминание залога требует проверки связи с включённым требованием.")
        if pledge == "unknown":
            pledge_problems.append("Неоднозначный залоговый статус.")
        if pledge_problems and pledge != "unknown" and dispute(
                "pledge_resolution", pledge, claim.pledge_quote, " ".join(pledge_problems)):
            pledge_problems.clear()
        if pledge_problems:
            # Collateral uncertainty cannot invalidate independently checked
            # arithmetic. It still requires review and must never publish an
            # unsupported yes/no/separated result as if it were established.
            problems.extend(pledge_problems)
            pledge = "unknown"
        if pledge == "unknown" or duty_only:
            pledge = None
        salary = claim.is_salary_or_severance
        salary_supported = quoted(claim.salary_quote, claim.decision_quote) or (
            bool(breakdown) and quoted(claim.salary_quote, breakdown))
        if salary is False and not salary_supported and not recover_from_source and len(evidence.claims) == 1:
            salary_supported = single_contract_salary_evidence(claim.salary_quote, grounds, text) or (
                evidence.claims_complete and nonwage_application(claim.salary_quote, claim.decision_quote, text, creditor.value))
        if salary is not None and (not salary_supported or salary is True and not re.search(
                r"заработн|зарплат|выходн", claim.salary_quote, re.IGNORECASE)):
            salary = None
        if (recover_from_source and salary is None and claim.is_salary_or_severance is not True
                and complete and not errors
                and itemized_debt_excludes_salary(claim.decision_quote + " " + breakdown, claim.components)):
            salary = False
        if salary is None and claim.is_salary_or_severance is not None:
            reason = "Не подтверждён признак зарплаты или выходного пособия."
            if dispute("is_salary_or_severance", claim.is_salary_or_severance, claim.salary_quote, reason):
                salary = claim.is_salary_or_severance
            else:
                problems.append(reason)
        # Unknown salary status must not erase independently supported money.
        # Hold uncertain amounts instead of exporting a partial sum as complete.
        known = set(claim.complete_categories) if not recover_from_source else set()
        if (not complete and not invalid_categories and not errors and "sanction" in supported_kinds
                and not scoped_breakdown and _sanctions_complete_except_cost(claim)):
            known.add("financial_sanctions")

        def fmt(amount, category):
            absent = confirmed_absence and (claim_index, category) in confirmed_absence and amount == 0
            supported = supported_kinds.intersection(CATEGORY_FIELDS[category])
            if errors or category in invalid_categories or (invalid_categories and not supported and not absent):
                return None
            if not complete and not absent and (category not in known or not supported):
                return None
            return format(amount, ".2f")
        principal_value = None if missing_principal else fmt(principal, "principal_debt")
        sanctions_value = fmt(amounts["sanction"], "financial_sanctions")
        duty_value = fmt(amounts["duty"], "pau_only_amount")
        net_value = format(net, ".2f") if principal_value is not None and sanctions_value is not None else None
        total_value = (format(total, ".2f") if net_value is not None and duty_value is not None
                       and claim_index not in pending_balances else None)
        if invalid_total:
            net_value = total_value = None
        if not complete and not errors and not invalid_total and not invalid_categories and not recover_from_source and stated.value and claim.total_scope == "with_duty":
            total_value = format(explicit, ".2f")
        rows.append({"priority_queue": queue,
                     "contract_number": number, "pledge_resolution": pledge,
                     "secured_by_pledge": pledge == "yes" if pledge else None,
                     "principal_debt": principal_value, "financial_sanctions": sanctions_value,
                     "pau_only_amount": duty_value, "claimed_amount": net_value,
                     "total_amount": total_value, "is_salary_or_severance": salary})
        if reviewing and any(path == f"claims/{len(rows) - 1}/included_total" for path, *_ in disputes):
            # Preserve the printed total separately from sums computed from the components.
            rows[-1]["included_total"] = stated.value
        for category, raw_amounts in unsupported_amounts.items():
            rows[-1][category] = raw_amounts[0] if len(raw_amounts) == 1 else raw_amounts
        problems.extend(errors)
    if not rows:
        problems.append("Не установлены включённые требования.")
    elif (evidence.claims_complete and all(c.components_complete for c in evidence.claims)
          and (act.has_unaccounted_money(seen_amounts, document_total) or table_total_conflict(act, _table_amount(rows, evidence.claims, document_scope), row_totals, seen_amounts))):
        problems.append("В решении есть суммы, не сверенные с составом требований или итогом.")
    # A standalone, verified duty row can be attached without guessing when
    # there is exactly one non-duty claim. Never distribute it across queues.
    payers = [r for r in rows if money(r["claimed_amount"]) is not None and money(r["claimed_amount"]) > 0]
    duties = [r for r in rows if money(r["claimed_amount"]) == 0 and money(r["pau_only_amount"]) is not None
              and money(r["pau_only_amount"]) > 0]
    if not disputes and len(payers) == 1 and duties and money(payers[0]["pau_only_amount"]) is not None:
        payer = payers[0]
        extra = sum((money(r["pau_only_amount"]) for r in duties), Decimal(0))
        payer["pau_only_amount"] = format(money(payer["pau_only_amount"]) + extra, ".2f")
        if payer["total_amount"] is not None:
            payer["total_amount"] = format(money(payer["total_amount"]) + extra, ".2f")
        rows = [r for r in rows if r not in duties]
    # Recover a model-omitted standalone fee only with a single admitted row,
    # a literal art.137(3) award and a shared named creditor. No guessed allocation.
    fee_facts = separately_awarded_fees(text) if recover_from_source else []
    if len(rows) == 1 and len(fee_facts) == 1 and money(rows[0]["pau_only_amount"]) == 0:
        amount, quote = fee_facts[0]
        creditor_words = re.findall(r"[а-яёa-z]{4,}", resolved_creditor.value.casefold()) if resolved_creditor.value else []
        ignored = {"общество", "акционерное", "публичное", "ограниченной", "ответственностью", "банк", "россии"}
        if any(word not in ignored and word in compact(quote) for word in creditor_words):
            rows[0]["pau_only_amount"] = format(amount, ".2f")
            rows[0]["total_amount"] = format(money(rows[0]["claimed_amount"]) + amount, ".2f")
            ledger_reasons.append("Отдельно присуждённая пошлина: " + quote)
    pledges = row_pledges(rows)
    if not evidence.claims_complete or incomplete_layout:
        problem = "Общий залоговый статус требует полного списка включённых требований."
        put("pledge_resolution", None, problem=problem)
        put("secured_by_pledge", None, problem=problem)
    elif not pledges or None in pledges:
        put("pledge_resolution", None, problem="Не установлен залоговый статус требования.")
        put("secured_by_pledge", None, problem="Требуется проверка залогового статуса.")
    else:
        pledge = next(iter(pledges)) if len(pledges) == 1 else None
        put("pledge_resolution", pledge)
        put("secured_by_pledge", pledge == "yes" if pledge else None)
    put("claims", rows, quote="\n".join(ledger_reasons), problem="; ".join(dict.fromkeys(problems)))
    if disputes and "claims" in fields:
        fields["claims"]["_disputes"] = disputes
        fields["claims"]["_pending_balances"] = pending_balances
    if reviewing and incomplete_layout:
        fields["claims"]["_incomplete_layout"] = True
    net_values = [money(row["claimed_amount"]) for row in rows]
    put("total_claimed_amount", format(sum(net_values, Decimal(0)), ".2f")
        if rows and evidence.claims_complete and not incomplete_layout and all(v is not None for v in net_values) else None)
    return fields


_FACT_OUTPUTS = {
    "document_case_number": {"document_case_number", "case_number"},
    "debtor_inn": {"debtor_inn"}, "creditor": {"creditor"}, "creditor_inn": {"creditor_inn"},
    "inclusion_date": {"inclusion_date"},
    "grounds": {"grounds", "grounds_ocr"},
}
_CLAIM_OUTPUTS = {"claims", "total_claimed_amount", "pledge_resolution", "secured_by_pledge"}


def _retry_groups(pending: set[str]) -> list[set[str]]:
    groups = [{name} for name, outputs in _FACT_OUTPUTS.items() if pending & outputs]
    if pending & _CLAIM_OUTPUTS:
        # Monetary components, disposition and collateral must still describe
        # the same claims. Never splice amounts from unrelated model answers.
        groups.append({"claims", "claims_complete", "uncertainty"})
    return groups


def _compatible_fields(previous: dict, candidate: dict) -> bool:
    return all(
        preserves_values(info.get("value"), candidate[name].get("value"))
        and not (not empty_value(info.get("value")) and not info.get("validation_issue")
                 and candidate[name].get("validation_issue"))
        for name, info in previous.items()
    )


def _missing_claim_values(name: str, value) -> bool:
    if name == "claims" and isinstance(value, list) and value:
        optional = {"contract_number", "pledge_resolution", "secured_by_pledge"}
        return any(has_empty_value({key: item for key, item in row.items() if key not in optional})
                   for row in value)
    return has_empty_value(value)


@recover_fields
async def extract_rtk3(text: str, profile: dict) -> dict:
    """One extraction and at most three retries of missing/invalid components."""
    config = profile["models"]["llm_extraction"]
    settings = get_settings()
    evidence = None
    fields = {name: {"value": None, "confidence": None, "source": VERSION,
                     "reasoning": "Извлечение не подтверждено; требуется ручная проверка.",
                     **({"validation_issue": "Модель не вернула подтверждённое значение РТК3."}
                        if name in required_names(profile["fields"]) else {})}
              for name in profile["fields"]}
    if "kad_publication_date" in fields:
        fields["kad_publication_date"] = publication_date_field()
    failure_details = {}
    for attempt in range(MAX_EMPTY_FIELD_RETRIES + 1):
        pending = {name for name, info in fields.items()
                   if name in required_names(profile["fields"])
                   and not info.get("external_data_required")
                   and (_missing_claim_values(name, info.get("value")) or info.get("validation_issue"))}
        if evidence and field_review.current.get():
            nulls = {key for name, outputs in _FACT_OUTPUTS.items() if getattr(evidence, name).value is None
                     for key in outputs & required_names(profile["fields"]) if fields[key]["value"] is None}
            pending = (pending - nulls) | await field_review.retryable(nulls)
        if attempt and not pending:
            break
        groups = _retry_groups(pending)
        schema_model = DocumentEvidence
        system = INSTRUCTION
        if attempt:
            names = set().union(*groups)
            schema_model = create_model("Rtk3MissingEvidence", __config__=ConfigDict(extra="forbid"),
                **{name: (DocumentEvidence.model_fields[name].annotation, ...) for name in names})
            known = {name: info["value"] for name, info in fields.items()
                     if not _missing_claim_values(name, info.get("value"))}
            system += (
                "\nThis is a retry of missing/invalid fields only: " + ", ".join(sorted(pending))
                + ". Return only the components in the JSON schema. Re-read the source, never invent "
                "an absent fact to avoid null. All already populated values, including individual "
                "monetary cells and false/zero values, are fixed. Claims must retain their row order, "
                "queues and known amounts. Fixed public values: " + json.dumps(known, ensure_ascii=False)
            )
        if attempt:
            logger.info("rtk3_missing_fields_retry", retry=attempt, requested_fields=sorted(pending))
            for name in pending:
                fields[name]["empty_field_retries"] = attempt
        try:
            result = await asyncio.to_thread(
                call_llm_json_with_fallback,
                task_name=VERSION, provider=config["provider"], request_type="rtk3_components",
                profile_id="rtk3", timeout_seconds=float(config.get("timeout_seconds", 180)),
                api_key=settings.router_ai_api_key if config["provider"] == "router_ai" else None,
                base_url=settings.router_ai_base_url if config["provider"] == "router_ai" else None,
                models=[config["model"]], system_prompt=system, user_content=text,
                validate_reply=lambda data, fallback, contract=schema_model, retry=bool(attempt): validate_fields_reply(
                    data, contract, allow_absent=retry and not fallback,
                ),
                response_schema={"type": "json_schema", "json_schema": {
                    "name": "rtk3_document_evidence", "strict": True, "schema": schema_model.model_json_schema()}},
                temperature=float(config.get("temperature", 0)), reasoning_effort=config.get("reasoning_effort", "low"),
                failure_details=failure_details,
                mlflow_params={"field_retry": attempt, "requested_fields": ",".join(sorted(pending))},
            )
            if result is None:
                if failure_details.get("terminal"):
                    break
                continue
            patch = schema_model.model_validate(result.parsed).model_dump()
            if not attempt:
                evidence = DocumentEvidence.model_validate(patch)
                initial = build_fields(evidence, text, profile)
                if attempt:
                    for info in initial.values():
                        info["empty_field_retries"] = attempt
                fields = initial
                continue
            # Independently merge each requested fact or atomic claims group.
            # A conflicting claims answer must not block a valid missing date.
            for group in groups:
                trial = evidence.model_dump() if evidence is not None else {
                    **{name: {"value": None, "quote": ""} for name in _FACT_OUTPUTS},
                    "kad_publication_date": {"value": None, "quote": ""},
                    "claims": [], "claims_complete": False, "uncertainty": "Не подтверждена полнота требований.",
                }
                trial.update({name: deepcopy(patch[name]) for name in group})
                candidate_evidence = DocumentEvidence.model_validate(trial)
                candidate = build_fields(candidate_evidence, text, profile)
                if not _compatible_fields(fields, candidate):
                    logger.warning("rtk3_retry_conflict_rejected", retry=attempt, components=sorted(group))
                    continue
                evidence = candidate_evidence
                updated = merge_missing(fields, candidate, pending)
                if "claims" in updated:
                    for name in {"pledge_resolution", "secured_by_pledge"} & candidate.keys():
                        fields[name] = candidate[name]
                for name in updated:
                    fields[name]["empty_field_retries"] = attempt
        except (ValidationError, ValueError, TypeError, httpx.HTTPError) as exc:
            logger.warning("rtk3_missing_fields_retry_failed", attempt=attempt, error=type(exc).__name__)
    return fields


TABLE_MONEY = re.compile(
    r"(?:(?P<label>\b(?:итого|всего|общая сумма требований))\s*[,:(]?|[,(](?=\s*(?:руб|₽)))\s*(?P<unit>руб(?:лей)?\.?|₽)?\s*\)?\s*[:=–—-]?\s*"
    rf"(?P<amount>{AMOUNT}|\d+(?: \d{{3}}){{0,6}}(?(unit)(?:[.,]\d{{1,2}})?|[.,]\d{{2}}))(?!\d|[.,]\d| \d{{3}}|\s*%)"
)


def _table_amount(rows, claims, scope):
    """Prefer the document scope. A single award can specify its own duty treatment."""
    if scope == "unknown" and len(claims) == 1:
        scope = claims[0].total_scope
    column = "claimed_amount" if scope == "without_duty" else "total_amount"
    return sum((money(row.get(column)) or Decimal(0) for row in rows), Decimal(0))


def table_total_conflict(act: AwardSource, expected: Decimal, row_totals=(), seen_amounts=()) -> bool:
    """Skip only the exact offsets of subtotals already checked against their own rows."""
    cursor = offset = 0
    for match in TABLE_MONEY.finditer(act.admitted, act.operative):
        offset += len(_money_text(act.admitted[cursor:match.start("amount")]))
        cursor = match.start("amount")
        local = not match["label"] or component_subtotal(act.admitted[max(0, cursor - 100):cursor])
        conflict = offset not in seen_amounts if local else money(match["amount"]) != expected
        if offset not in row_totals and conflict:
            return True
    return False


def component_subtotal(prefix: str) -> bool:
    """A heading attached to a component describes its amount, not the award."""
    return bool(re.search(
        r"(?:основн\w{2,3}долг[ау]?|процент(?:ы|ов)?|неустойк[иа]|пен[ия]|санкци[ий]|госпошлин[аы])"
        r"[(–—:=-]+(?:всего|итого|итог|общаясумма)[(–—:=-]*(?:руб\.?|₽)?[):=-]*$",
        _money_text(prefix),
    ))
