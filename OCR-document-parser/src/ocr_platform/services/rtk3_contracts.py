"""Reconcile numbered obligations before asking for any per-contract money."""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, ConfigDict

from ocr_platform.services.field_review import UNAVAILABLE
from ocr_platform.services.rtk3_ambiguity import MAX_DECISIONS
from ocr_platform.services.rtk3_evidence import (
    AwardSource,
    ClaimEvidence,
    Component,
    Contract,
    Fact,
    ObligationEvidence,
    admitted_order,
    amount_supported,
    compact,
    quoted,
)
from ocr_platform.services.rtk3_regex_candidates import (
    BASIS_DATE,
    BASIS_DATE_LITERAL,
    BASIS_LIST_SEPARATOR,
)

# Only extend a number across spaces up to a literal «от <date>». A new N starts another reference.
_NUMBER = re.compile(
    rf"(?:№|(?<!\w)N|#)\s*([\w/-]+(?:\.[\w/-]+)*(?:(?:\s+(?!N\b)[a-zа-яё])?(?:\s+\d+)+(?={BASIS_DATE}))?)",
    re.IGNORECASE,
)
_NAME = re.compile(
    r"\b(?:(?:кредитн\w* )?договор\w*(?: (?:о выпуске и обслуживании кредитн\w* карт\w*|(?:микро)?займ\w*))?"
    r"|эмиссионн\w+ контр?акт\w*|соглашени\w* о кредитовании)\s*:?\s*", re.IGNORECASE)
_REF = re.compile(rf"(?:от\s+({BASIS_DATE_LITERAL})\s*)?{_NUMBER.pattern}(?:\s+(?:от\s+)?({BASIS_DATE_LITERAL}))?", re.IGNORECASE)


def references(act: AwardSource) -> dict[str, list[Contract]]:
    """Keep each heading until the end of its literal enumeration, even across a clipped LLM quote."""
    source = act.admitted_literal[act.operative:]
    found = defaultdict(list)
    for heading in _NAME.finditer(source):
        start = heading.end()
        while ref := _REF.match(source, start):
            number = ref[2]
            found[compact(number)].append(Contract(name=heading[0].rstrip(" :"), number=number,
                                                   date=ref[1] or ref[3], quote=ref[0]))
            separator = BASIS_LIST_SEPARATOR.match(source, ref.end())
            if not separator:
                break
            start = separator.end()
    return found


class Link(BaseModel):
    model_config = ConfigDict(extra="forbid")
    included: bool | None
    in_total: bool | None
    quote: str


class RowMoney(BaseModel):
    model_config = ConfigDict(extra="forbid")
    number: str
    quote: str
    included_total: Fact
    total_scope: Literal["with_duty", "without_duty", "unknown"]
    components: list[Component]
    components_complete: bool


@dataclass
class Allocation:
    numbers: list[str]
    routes: set[str] = field(default_factory=set)
    proposals: list[dict] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    outside: set[int] = field(default_factory=set)
    individual: set[int] = field(default_factory=set)
    shared: bool = False
    partial: bool = False
    missing: bool = False
    covered_without_row: list[str] = field(default_factory=list)
    block_money: bool = False


def _literal(ref: Contract, decision: str) -> bool:
    return (quoted(ref.quote, decision) and quoted(ref.name, decision)
            and _NUMBER.findall(compact(ref.quote)) == [compact(ref.number)]
            and (not ref.date or quoted(ref.date, ref.quote)))


def _matches(ref: Contract, candidates: list[Contract], decision: str) -> bool:
    return (len(candidates) == 1 and _literal(ref, decision)
            and compact(ref.name) == compact(candidates[0].name)
            and (not ref.date or compact(ref.date) == compact(candidates[0].date or "")))


async def _check(ref, creditor, printed, act, ask, clarify):
    # Only the Decisions state carries source data. The question schema may be logged.
    questions = {"included": "Постановил ли суд включить в реестр требование кредитора fields.creditor "
                             "по обязательству fields.contract с указанным наименованием, номером и датой, если она есть?"}
    state = {"contract": ref.model_dump(), "creditor": creditor}
    if printed:
        state["amount"] = printed.amount
        questions["in_total"] = ("Входит ли долг по fields.contract в общую сумму fields.amount, "
                                 "которую суд признал подлежащей включению в реестр в пользу fields.creditor?")
    answers = await ask(state, questions)
    if not answers:
        return None, None, UNAVAILABLE
    included = answers["included"]
    covered = answers.get("in_total", included)
    if included is None or covered is None or (not included and covered):
        question = " ".join(questions.values()) + " Дай цитату распоряжения с номером"
        question += " и суммой." if printed else ". Без общего итога in_total=null."
        link, _ = await clarify("link", Link, {"fields": state, "question": question})
        if (not link or not admitted_order(act.order(link.quote)[1])
                or compact(ref.number) not in _NUMBER.findall(compact(link.quote))
                or printed and not amount_supported(printed.amount, link.quote)):
            return None, None, "Нет подтверждающей цитаты распоряжения."
        included, covered = link.included, link.in_total if printed else link.included
        if included is None or covered is None or (not included and covered):
            return None, None, "Противоречие в принадлежности требования."
    return included, covered, ""


def _linked(claim: ClaimEvidence, number: str, act: AwardSource, contract_keys: set[str]) -> bool:
    local = claim.breakdown_quote or claim.decision_quote
    # A clipped item can omit the shared contract heading and still include other numbered documents.
    contracts = [key for key in _NUMBER.findall(compact(local)) if key in contract_keys]
    return bool(contracts == [compact(number)] and quoted(local, act.text)
                and (claim.components or claim.included_total.value)
                and all(quoted(c.quote, local) and amount_supported(c.amount, c.quote) for c in claim.components)
                and (not claim.included_total.value or amount_supported(claim.included_total.value, local)))


async def _missing_amounts(result, claims, missing, act, clarify, contract_keys):
    requested = {compact(result.numbers[i]): i for i in missing}
    patches, route = await clarify("amounts", list[RowMoney], {
        "numbers": [result.numbers[i] for i in missing],
        "question": "Верни только прямо отнесённые к этим номерам суммы, назначение каждого платежа "
                    "и цитату с номером. Не распределяй общий долг. Пропусти номера без отдельных сумм.",
    })
    if patches is None:
        result.issues.append("Не получен ответ на уточнение индивидуальных сумм.")
        return
    for patch in patches:
        i = requested.get(compact(patch.number))
        if i is None or i in result.individual:
            continue
        old = claims[i]
        updated = old.model_copy(update={
            "breakdown_quote": patch.quote, "components": patch.components,
            "components_complete": patch.components_complete, "included_total": patch.included_total,
            "total_scope": patch.total_scope,
        })
        if (_linked(updated, result.numbers[i], act, contract_keys) and all(c in patch.components for c in old.components)
                and (not old.included_total.value or old.included_total == patch.included_total)):
            claims[i] = updated
            result.routes.add(route)
            result.individual.add(i)


async def _allocation(result, response, act, ask, clarify, contract_keys):
    claims = response["claims"]
    mode = response.get("amount_allocation")
    missing = []
    for i, row in enumerate(claims):
        if _linked(row, result.numbers[i], act, contract_keys):
            result.individual.add(i)
        else:
            missing.append(i)
    has_money = any(c.components or c.included_total.value for c in claims)
    if (result.outside or mode not in {"shared", "individual", "partial"}
            or not quoted(response.get("amount_allocation_quote") or "", act.admitted[act.operative:])
            or mode == "shared" and has_money or mode in {"individual", "partial"} and missing):
        targets = missing or range(len(claims))
        answers = await ask({"numbers": [result.numbers[i] for i in targets]}, {
            "common": "Указал ли суд общую сумму или общий состав долга без полного распределения между договорами?",
            "individual": "Есть ли суммы, прямо отнесённые к конкретным договорам из списка numbers?",
        })
        if not answers or None in answers.values() or not any(answers.values()):
            result.issues.append(UNAVAILABLE if not answers else "Не подтверждено распределение долга по договорам.")
            result.block_money = True
            result.partial = bool(result.individual and missing)
            # The independent arithmetic proof may still preserve the amount for review.
            result.shared = not has_money and not result.outside
            return
        if not answers["individual"]:
            if mode == "individual" and missing and result.individual:
                result.issues.append("Модель указала полную разбивку, но JEV не подтвердил суммы остальных договоров.")
            mode = "partial" if missing and result.individual and answers["common"] else "shared"
        else:
            if missing:
                await _missing_amounts(result, claims, missing, act, clarify, contract_keys)
                if not result.individual.intersection(missing) and not result.issues:
                    result.issues.append("JEV указал на разбивку, но цитаты с недостающими суммами не получены.")
            mode = "partial" if answers["common"] else "individual"
    if mode == "shared":
        result.individual.clear()
        if has_money or result.outside:
            result.issues.append("Общий долг противоречит отдельным суммам или охвату итога.")
        else:
            result.shared = True
    elif mode == "partial" and 0 < len(result.individual) < len(claims):
        result.partial = True
    elif len(result.individual) != len(claims):
        result.issues.append("Не подтверждена привязка индивидуальных сумм к договорам.")


async def reconcile(response, act: AwardSource, creditor: str, ask, clarify) -> Allocation | None:
    claims = response.get("claims") or []
    if not claims:
        return None
    found = references(act)
    refs = []
    for row in claims:
        ref = row.contract
        # A local excerpt may still identify a row when the nested object was omitted.
        if not ref:
            numbers = _NUMBER.findall(row.breakdown_quote or row.decision_quote)
            if len(numbers) == 1 and (options := found.get(compact(numbers[0]))):
                ref = options[0].model_copy(update={"number": numbers[0]})
        refs.append(ref)
    if (not any(refs) and len(found) > 1 and len(claims) > 1
            and not any(c.components or c.included_total.value for c in claims)):
        # A shared excerpt does not bind the anonymous rows to the numbers in reading order.
        result = Allocation([""] * len(claims), missing=True, block_money=True)
        result.issues.append("Строки требований не сопоставлены с номерами договоров.")
        if response.get("amount_allocation") not in {"shared", "individual", "partial"}:
            answers = await ask({"numbers": [items[0].number for items in found.values()]}, {
                "common": "Указал ли суд общий долг без полной разбивки по договорам?",
                "individual": "Есть ли суммы, прямо отнесённые к конкретным договорам из списка numbers?",
            })
            if not answers:
                result.issues.append(UNAVAILABLE)
            elif answers["individual"]:
                result.issues.append("Индивидуальные суммы не привязаны к строкам.")
        return result
    if not any(refs) or (len(claims) == 1 and len(found) <= 1 and not claims[0].contract):
        return None
    result = Allocation([r.number if r else "" for r in refs])
    counts = Counter(compact(n) for n in result.numbers)
    disputed = {}
    for i, ref in enumerate(refs):
        if not ref:
            result.issues.append(f"Строка {i + 1}. Не подтверждён номер обязательства.")
            continue
        key = compact(ref.number)
        decision = act.order(claims[i].decision_quote)[1]
        if counts[key] != 1 or not _matches(ref, found.get(key, []), decision):
            disputed[key] = (i, ref)
    for key, candidates in found.items():
        if key not in counts:
            disputed[key] = (None, candidates[0])

    printed = response.get("document_included_total")
    stopped = ""
    for position, (key, (index, ref)) in enumerate(disputed.items()):
        if position >= MAX_DECISIONS or stopped:
            included, covered, reason = None, None, stopped or "Достигнут лимит проверок спорных договоров."
        else:
            included, covered, reason = await _check(ref, creditor, printed, act, ask, clarify)
            if reason == UNAVAILABLE:
                stopped = "Проверка остановлена из-за недоступности JEV."
        if counts[key] > 1:
            reason = "Дублирующиеся строки обязательства."
        if reason or not included:
            if reason or index is not None:
                result.missing |= index is None
                result.proposals.append(ref.model_dump())
                result.issues.append(f"№ {ref.number}. " + (reason or "JEV не подтвердил включение требования."))
            continue
        if index is None:
            row, route = await clarify("missing_contract", ObligationEvidence, {
                "contract": ref.model_dump(), "creditor": creditor,
                "question": "Верни только пропущенную строку по этому обязательству с реквизитами, очередью, "
                            "залогом и цитатой решения. Не переноси общие суммы в строку.",
            })
            if (not row or not row.contract or compact(row.contract.number) != key
                    or not _literal(row.contract, act.order(row.decision_quote)[1])
                    or not admitted_order(act.order(row.decision_quote)[1])):
                result.issues.append(f"№ {ref.number}. Не подтверждена пропущенная строка.")
                result.proposals.append(ref.model_dump())
                if covered:
                    result.covered_without_row.append(ref.number)
                else:
                    result.missing = True
                continue
            index = len(claims)
            result.routes.add(route)
            claims.append(ClaimEvidence(**row.model_dump(), breakdown_quote=row.contract.quote, components=[],
                                        included_total=Fact(value=None, quote=""), total_scope="unknown",
                                        components_complete=False))
            result.numbers.append(row.contract.number)
        if not covered:
            result.outside.add(index)
    if len(claims) > 1 or result.outside or len(found) > 1:
        await _allocation(result, response, act, ask, clarify, found.keys() | counts.keys())
    else:
        result.individual.add(0)
    return result
