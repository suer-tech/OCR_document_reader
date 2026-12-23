"""Reconcile the requested RTK amount independently of the model's arithmetic."""
from collections import Counter
from decimal import Decimal
import re
from typing import ClassVar

from pydantic import BaseModel, Field

from ocr_platform.services import field_review
from ocr_platform.services.field_retries import NullableValue
from ocr_platform.services.rtk3_evidence import AMOUNT, EXCESSIVE_GROUPS, TABLE_MONEY, compact, component_subtotal, money


class AmountEvidence(BaseModel):
    # A completeness flag alone is not a finding for model_json recovery.
    local_only_fields: ClassVar = {"components_complete"}
    commitments_count: NullableValue[int] = Field(gt=0, description="Количество обязательств или null")
    amounts: NullableValue[list[float]] = Field(description="Непересекающиеся составляющие без общего итога или null")
    components_complete: NullableValue[bool] = Field(default=None, description="Подтверждена вся разбивка требования")
    document_total: NullableValue[float] = Field(default=None, allow_inf_nan=False,
                                         description="Прямо указанный общий итог заявления, иначе null")
    document_total_quote: NullableValue[str] = Field(default=None, description="Цитата с общим итогом требования")


_REQUEST = re.compile(r"(?=\b(?:прошу|просим|просит(?=\s*:)|просит\s+суд|просят\s+суд)\b)")
_END = re.compile(r"\bприложени[ея]\s*:")
# Currency-bearing expressions and decimal cells in a ruble breakdown.
_TOKEN = re.compile(AMOUNT + r"|(?<![\w.,])(?:\d{1,3}(?: \d{3})+|\d+)[.,]\d{2}(?!\d|[.,]\d|\s*%)", re.I)
_TOTAL = re.compile(
    r"\b(?:итог(?:о|ов\w*)?|всего|общ\w*\s+(?:сумм\w*|размер\w*)|(?:сумм\w*|размер\w*)\s+требований)\b"
    r"(?:\s+(?:сумм\w*|размер\w*|задолженност\w*|долга|заявленн\w*|требовани\w*|кредитора|составля\w*|равн\w*|по|всех|всем|договорам|обязательствам|к|включению|в|реестр)){0,7}\s*[:=–—-]?\s*$"
)
_BREAKDOWN = re.compile(r"^[\s,;:(.–—-]*(?:в том числе|в\s*т\.?\s*ч|из (?:них|которых|которой|расч[её]та)|включая|состоит из|а именно|в составе)\b")
_EXCLUDED = re.compile(
    r"\b(?:(?:уплачен[оаы]?|оплачен[оаы]?|погашен[оаы]?|перечислено|ранее внесено)"
    r"(?:\s+ранее)?(?:\s+в (?:сумме|размере))?|например|для примера|пример расч[её]та)"
    r"\s*[:—–,-]?\s*$"
)
_RESTATEMENT = re.compile(r"\b(?:то есть|т\.?\s*е\.|та же сумма|что составляет)\s*[:—–-]?\s*$")


def _normalize(text):
    return TABLE_MONEY.sub(_table_cell, compact(text).replace("₽", " руб."))


def _has_breakdown(after):
    return (_BREAKDOWN.match(after)
            or (re.match(r"^\s*\.?\s*[(:]", after) and _TOKEN.search(after.partition(")")[0])))


_CONTRACT = re.compile(r"\b(?:по\s+)?(?:кредитному\s+)?(?:договору|кредиту|соглашению)\s*№\s*[\w/-]+")
_QUEUE = re.compile(
    r"\b(в первую|во вторую|в третью) очередь(?: реестра требований кредиторов)?"
    r"(?: задолженность(?: в бюджет и внебюджетные фонды| по обязательным платежам)?)?"
    r"(?: в (?:размере|сумме))?\s*[:–—-]?\s*(?=\d)"
)
_PAYMENT_DETAILS = re.compile(
    r"\b(?:реквизиты для оп[лн]аты:\s*банк получателя:|данные для оформления платежных документов\b)"
)


def _contract_amounts(request):
    """Keep one verified subtotal per contract. Never add its breakdown a second time."""
    headings = list(_CONTRACT.finditer(_JOINT.sub(lambda m: " " * len(m[0]), request)))
    roles = {}
    if len(headings) < 2:
        return roles
    ends = [h.start() for h in headings[1:]] + [len(request)]
    before = _first_component(request, headings[0].start())
    for start, heading, end in zip([before or 0] + [h.end() for h in headings[:-1]], headings, ends):
        if before is not None and _TOKEN.search(request, start, heading.start()):
            preceding = list(_TOKEN.finditer(request, start, heading.start()))
            if _has_breakdown(request[heading.end():end]):
                return None
            roles.update((part.start(), "subtotal") for part in preceding)
            continue
        before = None  # Amounts following this heading cannot also precede the next one.
        tokens = list(_TOKEN.finditer(request, heading.end(), end))
        if not tokens:
            return None
        first = tokens[0]
        after = request[first.end():min(end, first.end() + 300)]
        if not _has_breakdown(after):
            clause = request[heading.end():first.start()]
            if not _TOTAL.search(clause) or not re.search(r"[.;]\s+", clause):
                roles[first.start()] = "subtotal"
            continue
        details = []
        for token in tokens[1:]:
            if _TOTAL.search(request[max(first.end(), token.start() - 100):token.start()]):
                break
            details.append(money(token[0]))
            roles[token.start()] = "detail"
        if not details or None in details or sum(details) != money(first[0]):
            return None
        roles[first.start()] = "subtotal"
    return roles


def _source(text):
    """Only monetary occurrences in the request can support a component."""
    body = _END.split(_normalize(text), maxsplit=1)[0]
    sections = _REQUEST.split(body, maxsplit=1)
    request = re.sub(r"\bвзыскать\b.*?(?=\b(?:включить|установить|признать|итого|общая сумма требований)\b|$)", " ", sections[-1])
    values = Counter()
    totals, subtotals = Counter(), Counter()
    queue_breakdowns = []
    details = None
    # Avoid repeatedly scanning suffixes of an unbounded run of digit groups.
    # Such a run exceeds the supported monetary precision.
    if EXCESSIVE_GROUPS.search(body):
        return request, Counter({None: 1}), totals, subtotals, queue_breakdowns
    # A sole queue may simply repeat the total for the whole petition.
    queues = {m.end(): m[1] for m in _QUEUE.finditer(request)}
    multiple_queues = len(set(queues.values())) > 1
    if multiple_queues and (footer := _PAYMENT_DETAILS.search(request, max(queues))):
        request = request[:footer.start()]
    roles = _contract_amounts(request)
    if roles is None:
        return request, None, totals, subtotals, queue_breakdowns
    previous = None
    for match in _TOKEN.finditer(_mask_numbers(request)):
        amount = money(match[0])
        before = request[max(0, match.start() - 100):match.start()]
        if roles.get(match.start()) == "detail" or _EXCLUDED.search(before):
            continue
        # Equal instalments are distinct unless the text explicitly repeats the last value.
        if amount is not None and amount == previous and _RESTATEMENT.search(before):
            continue
        previous = amount
        values[amount] += 1
        after = request[match.end():match.end() + 300]
        # A queue can be a leaf or introduce its own breakdown. Only the
        # leaves belong in the comparison with the model's non-overlapping list.
        if multiple_queues and match.start() in queues:
            subtotals[amount] += 1
            details = None
            if _has_breakdown(after):
                details = []
                queue_breakdowns.append((amount, details))
            continue
        if match.start() in roles:
            subtotals[amount] += 1
            continue
        if (_TOTAL.search(before) and not component_subtotal(before)) or _has_breakdown(after):
            totals[amount] += 1
            details = None
        elif details is not None:
            details.append(amount)
    # A summary sometimes precedes ПРОШУ. Do not mix in historical payments
    # or the balance of a different contract from the narrative.
    if len(sections) > 1:
        prefix = sections[0]
        found_summary = False
        for match in _TOKEN.finditer(_mask_numbers(prefix)):
            before = prefix[max(0, match.start() - 100):match.start()]
            if re.search(r"\b(?:общ\w+ )?(?:сумм\w+|размер\w*) (?:заявленн\w+ )?требований\b[^.;\d]{0,60}$", before) and _TOTAL.search(before):
                amount = money(match[0])
                totals[amount] += 1
                values[amount] += 1
                found_summary = True
        if found_summary:
            request = body
    return request, values, totals, subtotals, queue_breakdowns


def _reconcile(info, data, text, parts):
    request, values, totals, subtotals, queue_breakdowns = _source(text)
    declared = getattr(data, "document_total", None)
    complete = getattr(data, "components_complete", None)
    quote = getattr(data, "document_total_quote", None)
    printed = money(declared)
    if values is None:
        return "Общий итог не подтверждён. Сверьте подытоги по договорам или соглашениям с их составляющими."
    if None in values:
        return "Не удалось однозначно прочесть денежную сумму заявления. Состав требования не подтверждён."
    if ((declared is not None and (printed is None or printed <= 0 or values[printed] <= subtotals[printed]))
            or ((declared is not None or totals) and _unconfirmed_joint_total(request, data.commitments_count, parts, totals))):
        return "Общий итог не подтверждён суммой в заявлении."
    if quote and (not printed or _normalize(quote) not in request
                  or not any(money(m[0]) == printed for m in _TOKEN.finditer(_mask_numbers(_normalize(quote))))):
        return "Цитата не подтверждает общий итог заявления."
    if len(totals) > 1 or (totals and printed is not None and printed not in totals):
        return "В заявлении обнаружены противоречивые итоги."
    if totals:
        printed = next(iter(totals))
        values.subtract(totals)
    elif printed is not None:
        values[printed] -= 1
    values.subtract(subtotal for subtotal, _ in queue_breakdowns)

    # A lone total without a breakdown remains a document value. Do not
    # compare it to itself or multiply it by the number of contracts.
    if printed is not None:
        info["document_total"] = format(printed, ".2f")
        if not parts or (parts == [printed] and not values[printed]):
            info["value"] = info["document_total"]
            if +values or (parts and complete is False):
                return "В заявлении есть разбивка, но состав требования не подтверждён."
            return None
        if printed in parts and parts.count(printed) > values[printed]:
            # Some replies include the grand total in the items as well.
            parts.remove(printed)
            info["value"] = format(sum(parts), ".2f")

    # A quoted sole amount in the request can also be the grand total without
    # an explicit "итого" label. A quote of one of several components cannot.
    discrepancy = ""
    if complete is False and declared is not None and (totals or (quote and not +values)):
        info["value"] = info["document_total"]
        calculated = sum(parts)
        if calculated <= 0:
            return "Неполная разбивка содержит неположительную сумму. Сохранён итог заявления."
        discrepancy = (f"Неполная разбивка. Итог заявления {printed:.2f} руб., "
                       f"сумма составляющих {calculated:.2f} руб., разница {abs(printed - calculated):.2f} руб.")
    if any(not details or sum(details) != subtotal for subtotal, details in queue_breakdowns):
        return ("Подытог очереди не совпадает с её составляющими. " + discrepancy).strip()
    if discrepancy:
        return discrepancy
    if complete is False or len(parts) < data.commitments_count or 0 < subtotals.total() < data.commitments_count:
        return "Не подтверждён полный состав требований по обязательствам."
    if any(n < 0 for n in parts) or sum(parts) <= 0:
        return "Состав требования содержит недопустимые суммы."
    if printed is not None and sum(parts) != printed:
        return f"Расчёт по составляющим {info['value']} руб. не совпадает с итогом заявления {printed:.2f} руб."
    # A printed zero expense can be omitted from the model's list without
    # changing the debt. Every non-zero component still has to match.
    values.pop(Decimal(0), None)
    if Counter(n for n in parts if n) != +values:
        return "Составляющие не совпадают с суммами заявления. Проверьте пропуски и повторы."
    return None


def claims_amount(data, text, source, *, combined=False):
    """Shared by the normal and tax agents, individual extraction and retries."""
    info = {
        "source": source, "value": None,
        "confidence": data.claims_amount_confidence if combined else data.confidence,
        "reasoning": data.claims_amount_reasoning if combined else data.reasoning,
    }
    amounts = data.amounts
    declared = getattr(data, "document_total", None)
    if data.commitments_count is None or (not amounts and declared is None):
        if amounts is not None or data.commitments_count is not None or declared is not None:
            info["incomplete_components"] = True
        return info
    parts = [Decimal(str(n)) for n in amounts or []]
    if any(not n.is_finite() or n.as_tuple().exponent < -2 or n.adjusted() > 20 for n in parts):
        info["incomplete_components"] = True
        return info
    if parts:
        total = sum(parts)
        if total <= 0 and not field_review.reject("claims_amount", amounts, "", "Неположительная сумма требований."):
            info["incomplete_components"] = True
            return info
        info["value"] = format(total, ".2f")
    if issue := _reconcile(info, data, text, parts):
        info["amount_issue"] = issue
        if info["value"] is None:
            info["incomplete_components"] = True
    return info


# A single amount explicitly attributed to a list belongs to the whole list.
_REF = r"№\s*[\w/-]+(?:\s+от\s+\d{1,2}[./-]\d{1,2}[./-]\d{2,4})?"
_JOINT = re.compile(
    rf"\b(?:договору|договорам|кредиту|кредитам|соглашению|соглашениям)\s*{_REF}"
    rf"(?:\s*(?:,|и)\s*(?:(?:по\s+)?(?:кредитному\s+)?(?:договору|кредиту|соглашению)\s*)?{_REF})+"
    r"\s+(?:в|на)\s+(?:общ\w+\s+)?(?:сумм[еу]|размере)\s*:?\s*(?=\d)"
)


def _mask_numbers(text):
    """Keep offsets while excluding contract numbers and legal citations."""
    return re.sub(r"№\s*[\w/-]+(?:\.[\w/-]+)*|\bст\.\s*\d+\.\d+\b",
                  lambda match: "_" * len(match[0]), text, flags=re.IGNORECASE)


def _table_cell(match):
    """Carry the unit from a total column into the amount token."""
    value = match["amount"]
    label = match["label"] or ""
    return label + " " + value + (" руб." if value[-1].isdigit() else "")


def _unconfirmed_joint_total(request, count, parts, totals):
    """The amount of a named subset cannot stand for a larger list of obligations."""
    joint = _JOINT.search(request) or _AFTER_TOTAL.search(request)
    if not joint:
        return count > 1 and len(parts) < count and (not totals or (not parts and bool(_CONTRACT_WORD.search(request))))
    refs = re.findall(r"№\s*([\w/-]+)", joint[0])
    without_case = re.sub(r"\bдел[оаеу]\s*№\s*[аa]\d+[-–]\d+/\d+", "", request)
    return len(set(refs)) != count or len(refs) != count or set(refs) != set(re.findall(r"№\s*([\w/-]+)", without_case))


_CONTRACT_WORD = re.compile(r"\b(?:договор\w*|кредит\w*|соглашени\w*)\s*№")
_AFTER_TOTAL = re.compile(
    rf"\b(?:руб(?:лей|ля|ль)?\.?|р\.)\s+по\s+(?:кредитным\s+)?(?:договорам|кредитам|соглашениям)\s*{_REF}"
    rf"(?:\s*(?:,|и)\s*{_REF})+"
)


def _first_component(request, end):
    """Find a leading contract amount even when a grand total precedes the list."""
    return next((
        m.start() for m in _TOKEN.finditer(_mask_numbers(request[:end]))
        if not _TOTAL.search(request[max(0, m.start() - 100):m.start()])
        and not _has_breakdown(request[m.end():m.end() + 300])
    ), None)
