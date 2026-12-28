"""Grounded fields for RTK2 reviews; no network calls or inferred hearing dates."""
from __future__ import annotations

import re
from datetime import datetime

from ocr_platform.services.split_terms import contains_literal, literal_pattern, repair_dates, repair_terms
from ocr_platform.services.court_case_number_format import normalize_court_case_number
from ocr_platform.services.court_decision_legacy_rules import CASE_NUMBER_RE, MONTHS, extract_case_number
from ocr_platform.services.rtk3_requisites import tax_identity, tax_name_matches

REQUIRED_FIELDS = (
    "case_number", "decision_date", "debtor_full_name", "procedure_type",
    "creditor_name", "creditor_application_date", "review_required",
)
_NUMERIC_DATE = r"\d{1,2}(?P<sep>[./-])\d{1,2}(?P=sep)\d{4}"
DATE = re.compile(
    r'(?<![\d/-])(?:' + _NUMERIC_DATE + r'|[«"]?\d{1,2}[»"]?\s+'
    r'(?:' + "|".join(MONTHS) + r')\s+\d{4})(?!\d)', re.I,
)
_BODY = re.compile(r"\b(?:судья|в\s+составе|рассмотрев|рассмотрел|установил[аи]?)\b", re.I)
_OPERATIVE = re.compile(r"\bо\s*п\s*р\s*е\s*д\s*е\s*л\s*и\s*л[аи]?\s*:", re.I)
_SCHEDULE = re.compile(
    r"(?:назначить[^.;]{0,140}?(?:рассмотрение\s+требования|судебное\s+заседание|судебном\s+заседании)|"
    r"(?:судебное\s+заседание|рассмотрение\s+требования)[^.;]{0,120}?"
    r"(?:назначить|назначено|(?<!не )состоится))[^.;]{0,100}?\bна\s*|"
    r"\bсудебное\s+заседание\b[^.;]{0,120}?(?<!не )\bсостоится\s+", re.IGNORECASE,
)
_RECIPIENT = re.compile(r"\b(?:должник[ау]?|(?:финансов\w*|арбитражн\w*)\s+управляющ\w*)\b", re.I)
_SUBMISSION = r"(?:представить|предоставить|направить|подать|обеспечить\s+поступление)"
_SUBMIT = re.compile(rf"\b{_SUBMISSION}\b", re.I)
_REVIEW = re.compile(r"\b(?:отзыв\w*|возражени\w*|пояснени\w*)\b", re.I)
_OPTIONAL = re.compile(r"\b(?:вправе|могут|может|при\s+наличии|при\s+необходимости)\b", re.I)
_OBJECTIONS_IF_ANY = re.compile(r"\b(?:представить|подать)\s+возражения\s*\(\s*при\s+наличии\s*\)", re.IGNORECASE)
_PROPOSE = re.compile(r"\bпредложить\b", re.I)
_CONDITION = re.compile(
    r"\b(?:при\s+(?:условии|(?:их\s+|его\s+)?наличии|необходимости|несогласии)|в\s+случае|если|только\s+при)\b", re.I,
)
_ADDRESSEE = r"(?:должнику|(?:финансовому|арбитражному)\s+управляющему)"
_REVIEW_TARGET = rf"\b{_ADDRESSEE}(?:\s+и\s+{_ADDRESSEE})?"
_REVIEW_NOUN = r"(?:письменный\s+|мотивированный\s+)*отзыв\b"
_DIRECT_REVIEW = re.compile(rf"\s+{_REVIEW_TARGET}\s+{_SUBMISSION}\s+{_REVIEW_NOUN}", re.I)
_LIST_REVIEW = re.compile(rf"{_REVIEW_TARGET}\s*[:–—-]\s*{_REVIEW_NOUN}", re.I)
_NEGATED = re.compile(rf"\bне\s+(?:обязан\w*|требуется|представлять|предоставлять|направлять|подавать|{_SUBMISSION})\b", re.IGNORECASE)
_INCOMING = re.compile(
    r"\b(?:вх\.?|входящ\w*|зарегистрир\w*|регистрац\w*(?!\w|\s+(?:права|по месту|должника|кредитора|транспорта)\b)"
    r"|поступ(?:ил|лен|ивш|ающ|ает)\w*|получен\w*|обработ(?:ан|к)\w*)\b",
    re.I,
)
_FILING_ACTION = re.compile(
    r"\b(?:обратил\w*|предъявил\w*|подал\w*|подан\w*|направил\w*|направлен\w*|отправил\w*|отправлен\w*"
    r"|подача|отправка|дата\s+(?:подачи|отправки))\b", re.IGNORECASE,
)
_CREDITOR_LABEL = re.compile(r"^(?:кредитор|взыскатель)\s*[:–—-]\s*", re.IGNORECASE)
_COPY_TO_PARTY = re.compile(
    r"\bкопи[юия]\s+(?:заявления|требования)\b|\b(?:должнику|управляющему|кредиторам)\b", re.IGNORECASE,
)


def _filing_action(clause: str) -> bool:
    action = _FILING_ACTION.search(clause)
    if not action:
        return False
    if re.match(r"направ|отправ", action[0], re.IGNORECASE):
        return not _COPY_TO_PARTY.search(clause) or bool(re.search(r"\bв\s+(?:арбитражный\s+)?суд\b", clause, re.IGNORECASE))
    return True


def _has_non_receipt_date(text: str, value: str) -> bool:
    # Broken or missing evidence must not hide an incoming stamp. Check
    # individual occurrences, since filing and receipt may share a date.
    # Do not split off a date before a comma. A separately grounded
    # filing passage is handled by _ambiguous_date in guard_contract.
    # Do not detach a date from its predicate at abbreviations such as
    # "вх.", "г." (year/city) or a person's initials.
    boundary = r"(?<!\bвх)(?<!\dг)(?<!\b[а-яёa-z])\.(?=\s|$)|[;!?]"
    for clause in re.split(boundary, text, flags=re.I):
        if not _INCOMING.search(clause) and any(date_value(m[0]) == value for m in DATE.finditer(clause)):
            return True
    return False


# Appended after remotely managed field instructions so stale prompts cannot
# reinstate a calculated hearing date or the old keyword-only review policy.
CONTRACT_INSTRUCTION = """
RTK2 contract (takes precedence over older field instructions):
Use only the requested keys in the active response schema, including the field-specific
<field>_confidence and <field>_reasoning. creditor_name is the fullest name in nominative case
of the creditor whose CURRENT claim is being considered. creditor_application_date
is the filing date of THAT creditor's claim, never the debtor's bankruptcy filing,
publication, current/previous ruling, objection deadline or future review date.
An incoming receipt/registration date ('вх.', 'поступило', 'зарегистрировано')
MUST NOT substitute for a filing date. If only receipt/registration is documented,
return creditor_application_date=null; a human must review it. Quote an explicit
filing statement separately from any receipt/registration statement.
Return null when absent. decision_date is the CURRENT ruling's header date.
For financial_manager_full_name prefer the current manager's full name in the
nominative case anywhere in the document. If only the surname and initials are
given, return the surname and initials exactly as printed in the value itself,
including dots and spacing. Never expand initials. Exclude the judge, debtor,
nominees and former managers. If unidentified, return JSON null, never a string.
For hearing_date list all current-claim control dates with verbatim operative evidence.
Rank scheduled hearing or written consideration first, then latest consideration deadline,
then not-before date, general objections deadline, then debtor/manager response deadline.
No hearing does not exclude a deadline. NEVER calculate a date. A tie between distinct
dates at the best rank requires null. No suitable dates means [] and null.
review_required is true ONLY for a direct court obligation on the debtor or
financial/arbitration manager to submit a review, objections to this claim, or
explanations that replace a review. General rights ('вправе'), service phrases
('отзывы могут быть представлены') and historical obligations are not duties.
An explicit 'предложить' to the debtor or manager to submit a review counts
as true, including a named entry under 'предложить представить:'. Apply each
condition only to the instruction and recipient it qualifies.
An order to the debtor or manager to «представить возражения (при наличии)»
on this claim means review_required=true, even in a list of recipients.
The parenthetical phrase does not make this order ambiguous.
Return false when there is no duty, null when ambiguous. For every non-null
creditor_name and creditor_application_date provide a verbatim evidence quote
in <field>_quote; the filing quote must identify the filing action. When the filing
uses an alias (кредитор, заявитель), link it to the named creditor in creditor_name_quote.
Keep a dated filing distinct from a parenthetical court registration.
A claim number followed by «от» and a date identifies the document, not a filing event.
If only that date, receipt or processing is given, creditor_application_date MUST be null.
For review_required provide review_required_quote from the CURRENT operative part
and quote that phrase in reasoning. Explain ambiguity instead of guessing.
"""


def compact(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def date_value(value: str) -> str | None:
    try:
        if re.fullmatch(_NUMERIC_DATE, value):
            parsed = datetime.strptime(re.sub(r"[/-]", ".", value), "%d.%m.%Y")
        else:
            parts = re.sub(r'[«»"]', "", compact(value)).lower().split()
            parsed = datetime(int(parts[2]), int(MONTHS[parts[1]]), int(parts[0]))
        return parsed.strftime("%d.%m.%Y")
    except (ValueError, KeyError, IndexError, TypeError):
        return None


def header(text: str) -> str:
    text = repair_terms(text[:2000].replace("\\n", "\n"))
    boundary = _BODY.search(text)
    return text[:boundary.start()] if boundary else text


def bounded_header(text: str) -> str:
    return header(text) if _BODY.search(text[:2000]) else ""


def case_candidates(text: str) -> set[str]:
    current_header = header(text)
    current_header = re.sub(
        r"(\bдело\s*[№N]?\s*[АA]\d{1,3}\s*[-–—]\s*\d+/\s*)FORMTEXT\s+(\d{4})(?!\d)",
        lambda m: m[1].rstrip() + m[2], current_header, flags=re.I,
    )
    numbers = [match[1] for match in CASE_NUMBER_RE.finditer(current_header)]
    first = extract_case_number(current_header)
    if first:
        numbers.append(first)
    bases = set()
    for number in numbers:
        # A dispute index can precede the slash as well as follow the year.
        match = re.match(r"(А\d{1,3}-\d+)(?:-\d+)?(/\d{4})(?!\d)", normalize_court_case_number(number))
        if match:
            bases.add(match[1] + match[2])
    return bases


def case_field(text: str) -> dict:
    bases = case_candidates(text)
    value = bases.pop() if len(bases) == 1 else None
    return {
        "value": value, "confidence": 1.0 if value else 0.0,
        "source": "header", "extraction_method": "regex",
        "reasoning": "Основной номер дела из шапки, без номера обособленного спора."
        if value else "Основной номер дела не установлен по шапке документа.",
    }


def _set(info: dict, value, reason: str, source: str, *, issue: str | None = None) -> None:
    info.update(value=value, reasoning=reason, source=source)
    if issue:
        info.update(confidence=0.0, validation_issue=issue)
    else:
        info.pop("validation_issue", None)


def _quote(info: dict, text: str) -> str:
    quote = repair_dates(compact(repair_terms(info.get("evidence_quote") or "")))
    return quote if contains_literal(text, quote) else ""


_LEGAL_FORM = re.compile(
    r"\b(?:(?P<llc>ООО|обществ\w* с ограниченной ответственностью)|"
    r"(?P<public>ПАО|публичн\w* акционерн\w* обществ\w*)|(?P<joint>АО|акционерн\w* обществ\w*))\b", re.I,
)


def _creditor_in_quote(name: str, quote: str) -> bool:
    # Normalize inflected tax-office names only after checking the verbatim quote.
    # Require the number and region together, not a bag of words from different parties.
    if re.search(r"^\s*(?:\(?требованием\)?\s|ОО\s+ПКО\b)|\(\s*юридическ|\b(?:ИНН|ОГРН)\s*\d", name, re.I):
        return False
    quote = re.split(r"\bзаинтересованн\w+ лиц\w*\s*[:–—-]?", quote, maxsplit=1, flags=re.I)[0]
    forms = {m.lastgroup for m in _LEGAL_FORM.finditer(quote)}
    form = _LEGAL_FORM.search(name)
    if form and forms and forms != {form.lastgroup}:
        return False
    if tax_identity(name):
        return tax_name_matches(name, quote)
    name, quote = (side.replace("Ё", "Е").replace("ё", "е") for side in (name, quote))
    if bank := re.fullmatch(r"Банк (\w+) \((ПАО|АО|ООО)\)", compact(name), re.I):
        return bool(re.search(rf"\bБанк[ау]?\s+{bank[1]}\s+\({bank[2]}\)", quote, re.I))
    quoted_name = re.search(r"[«\"]([^»\"]+)[»\"]", name)
    if quoted_name:
        brand = re.sub(r"^профессиональная коллекторская организация\s+", "", compact(quoted_name[1]), flags=re.I)
        if brand != compact(quoted_name[1]) and re.search(r"\bПКО\b", quote, re.I):
            return bool(re.search(rf'\bПКО\s+[«"]{re.escape(brand)}[»"]', quote, re.I))
        return contains_literal(quote.casefold(), compact(quoted_name[1]).casefold())
    common = {"общество", "общества", "акционерное", "публичное", "банк", "пао", "ао", "ооо",
              "ограниченной", "ответственностью", "индивидуальный", "предприниматель"}
    tokens = [word for word in re.findall(r"[а-яёa-z0-9]+", name.lower()) if word not in common]
    if tokens and re.search(r"(?<![\w-])" + re.escape(compact(name)) + r"(?![\w-])", quote, re.IGNORECASE):
        return True
    words = [word for word in tokens if len(word) >= 4 and word.isalpha()]
    return bool(words) and all(contains_literal(quote.lower(), word[:-1]) for word in words)


def _labelled_creditor(text: str, quote: str, name: str) -> bool:
    # A truncated quote must not turn "первоначальный кредитор" into a current role.
    label = _CREDITOR_LABEL.match(quote)
    if not label or not re.search(r"(?:^|[.;])\s*" + literal_pattern(quote) + r"(?![\w-])", text, re.MULTILINE):
        return False
    subject = re.split(
        r";|\b(?:должник|представитель|взыскатель|кредитор)\b", quote[label.end():], maxsplit=1, flags=re.IGNORECASE,
    )[0]
    return _creditor_in_quote(name, subject)


def _ambiguous_date(pending: dict | None, key: str, info: dict, dates: set, quote: str, **context) -> None:
    """Only an existing, grounded candidate can be submitted for a second opinion."""
    raw = info.get("value")
    if pending is None or len(dates) < 2 or not isinstance(raw, str):
        return
    value = date_value(raw)
    if value in dates and DATE.fullmatch(compact(raw)):
        pending[key] = {"value": value, "quote": quote, **context}


def _objections_duty(clause: str, order: re.Match) -> bool | None:
    """Interpret «представить возражения (при наличии)» in the current order."""
    lead, tail = clause[:order.start()], clause[order.end():]
    if re.search(r"\b(?:вправе|могут|может|право|правом|возможность)\b", lead, re.IGNORECASE):
        return False
    # Bind the addressee to this instruction. Earlier actions (e.g. delivery
    # of a copy to the debtor) can name unrelated recipients.
    for action in re.finditer(r"\b[а-яё]+ть(?:ся)?\b", lead, re.IGNORECASE):
        if action[0].lower() not in {"предложить", "обязать"}:
            _, separator, recipients = lead[action.end():].partition(",")
            if not separator:
                return False
            lead = recipients
            break
    party = r"(?:должник|(?:финансов|арбитражн)\w+\s+управляющ)"
    if not re.search(_REVIEW_TARGET, lead, re.IGNORECASE) and not re.search(
        rf"\b(?:обязать\s+{party}(?:а|его)|{party}(?:ий)?\s+обязан)\b", lead, re.IGNORECASE,
    ):
        return False
    # Ignore only the parenthesis attached to the objections.
    if _CONDITION.search(lead) or _CONDITION.search(tail):
        return None
    if re.search(r"\b(?:ин\w{1,3}|друг\w+)\s+требован\w*", tail, re.IGNORECASE):
        return None
    subject = re.match(r"\s*(?:на|по|относительно)\s+", tail, re.IGNORECASE)
    if subject and not re.search(r"\bтребован\w*", tail, re.IGNORECASE):
        return None
    return True


def _addressed_review(clause: str, proposal: re.Match) -> bool:
    """Bind the requested review to its addressee, not another party in the list."""
    lead, colon, items = clause.partition(":")
    if _CONDITION.search(lead) or _OPTIONAL.search(lead):
        return False
    if _DIRECT_REVIEW.match(clause, proposal.end()):
        return not (_CONDITION.search(items) or _OPTIONAL.search(items))
    # A condition on the applicant's preceding documents does not govern
    # a separate instruction to the debtor or manager.
    if not colon or not _SUBMIT.search(lead, proposal.end()):
        return False
    return any(_LIST_REVIEW.search(item) and not (_CONDITION.search(item) or _OPTIONAL.search(item))
               for item in items.split(";"))


# Restrict the match to the review item. Conditions on enclosures or a
# preceding direction to inspect the case do not qualify the review itself.
_REVIEW_ITEM = re.compile(
    rf"(?:{_REVIEW_TARGET}|обязать должника и финансового управляющего)"
    r"(?:, (?:должнику|финансовому управляющему|(?:конкурсным )?кредиторам))*"
    r"(?: и иным заинтересованным в рассмотрении заявления лицам)?"
    r"(?: в срок до \d{2}\.\d{2}\.\d{4})?\s*[:–—-]?\s*"
    r"(?:(?:\d+\s*)?-?\s*(?:при необходимости )?(?:принять меры к )?ознаком\w*[^;]*;\s*-?\s*)?"
    r"(?:заблаговременно )?(?:представить|направить)(?: в суд|: -)?"
    r"(?: (?:письменн\w+|мотивированн\w+|обоснованн\w+,?|документально|подтвержденн\w+))*"
    r" отзывы?(?: \(возражения\))? на (?:заявление|требование)\b"
    r"(?=;|\.|, документы| со ссылками на нормы права, документы| с указанием возражений|"
    r" с полной оценкой| и доказательства)", re.I,
)
_GENERAL_RIGHT = re.compile(
    r"\b(?:лица|лицам), участвующ\w+ в деле[^;]{0,180}\b(?:вправе представить|представить в суд, при наличии)", re.I,
)


def _filing_passage(quote: str) -> str:
    """Keep an independent filing statement when a quote also includes the court's stamp."""
    if not _INCOMING.search(quote):
        return quote
    # The filing and the parenthetical stamp are separate events. Preserve the
    # original verbatim quote in evidence_quote, including the creditor after it.
    quote = re.sub(r"\(\s*зарегистрировано\s+(?:канцелярией\s+)?суд(?:а|ом)\s+[^()]+\)", "", quote, flags=re.I)
    clauses = re.split(
        r";\s*|,\s*(?=(?:(?:заявление|которое)\s+)?(?:поступил|зарегистрир|обработан|вх\.))",
        quote, flags=re.IGNORECASE,
    )
    filings = [clause for clause in clauses if not _INCOMING.search(clause) and _filing_action(clause)]
    return filings[0] if len(filings) == 1 and DATE.search(filings[0]) else quote


def guard_filing(text: str, fields: dict[str, dict], pending_dates: dict | None) -> None:
    creditor = fields.get("creditor_name")
    filing = fields.get("creditor_application_date")
    if filing:
        quote = _filing_passage(_quote(filing, text))
        name = (creditor or {}).get("value")
        # Exclude the date of the numbered document even when the clause
        # mentions a filing verb. Only the date of the action is eligible.
        actions = re.sub(rf"№\s*\S+\s+от\s+{DATE.pattern}", "", quote, flags=re.I)
        dates = {date_value(m[0]) for m in DATE.finditer(actions)} - {None}
        raw_value = filing.get("value")
        value = date_value(raw_value) if isinstance(raw_value, str) else None
        action = _filing_action(quote)
        alias = re.match(rf"(?:{DATE.pattern}\s+(?:года\s+)?)?(?P<party>кредитор|заявитель)\b", quote, re.I)
        # Bind a short reference to the same party in a separate literal passage.
        identity_quote = _quote(creditor or {}, text)
        linked = bool(alias and re.search(
            rf"далее\s*[-–—:]\s*{alias['party']}\b", identity_quote, re.I
        ) and _creditor_in_quote(name or "", identity_quote))
        claim = re.search(r"\b(?:заявлен\w*|требован\w*)\b", quote, re.I)
        if _INCOMING.search(quote):
            _set(filing, None, "Указана входящая дата поступления/регистрации заявления; она не заменяет отдельную дату подачи.",
                 "rtk2_evidence_guard", issue="Входящая дата не подтверждает дату подачи заявления; требуется ручная проверка.")
        elif raw_value is None:
            pass
        elif not value or not name or not (_creditor_in_quote(name, quote) or linked) or not action or not claim:
            _set(filing, None, "Дата не подтверждена цитатой о подаче заявления именно этим кредитором.", "rtk2_evidence_guard",
                 issue="Не подтверждена дата подачи заявления текущим кредитором.")
        elif dates != {value}:
            # Preserve a grounded filing candidate even if a separate receipt
            # clause lies outside the cited passage in the same sentence.
            _ambiguous_date(pending_dates, "creditor_application_date", filing, dates, quote)
            _set(filing, None, "Дата подачи не установлена однозначно по цитате.", "rtk2_evidence_guard",
                 issue="Не подтверждена дата подачи заявления текущим кредитором.")
        else:
            _set(filing, value, f'Дата подачи заявления кредитором. Цитата: «{filing.get("evidence_quote")}».', "rtk2_combined")

        # A footer may break both quotes. Keep the date pending until the
        # creditor is confirmed, but never accept a date absent from the source.
        if (pending_dates is not None and "creditor_application_date" not in pending_dates
                and filing.get("value") is None and value
                and (name or "creditor_name" in pending_dates)
                and DATE.fullmatch(compact(raw_value)) and not _INCOMING.search(quote)
                and _has_non_receipt_date(text, value)):
            pending_dates["creditor_application_date"] = {
                "value": value, "quote": filing.get("evidence_quote") or "",
            }


_CONTROL_RULES = {
    "scheduled": r"(?:назнач\w*[^;]{0,180}\bна|(?<!не )состоится|рассмотр\w*[^;]{0,100}\bна)\s*$",
    "consideration_deadline": r"(?:предельный срок рассмотрения (?:обособленного спора|требования)\s*[:–—-]?|(?:рассмотр\w*|разрешения спора|резолютивной части)[^;]{0,240}(?:\bдо|не позднее))\s*$",
    "consideration_after": r"(?:рассмотр\w*|требован\w*)[^;]{0,270}(?:после|не\s+ранее|начиная\s+с)\s*$",
    "objections": r"(?:до|не\s+позднее|по)\s*$",
    "response": r"(?:до|не\s+позднее|по)\s*$",
}
_PRIORITY = tuple(_CONTROL_RULES)


def select_control_date(info: dict, candidates) -> None:
    """Rank the model's structured evidence before Review remembers the field."""
    if not candidates:
        return
    kind = min((item.kind for item in candidates), key=_PRIORITY.index)
    best = [item for item in candidates if item.kind == kind]
    dates = {date_value(item.date) or item.date for item in best}
    if len(dates) > 1:
        info.update(value=None, confidence=0.0, control_conflict=True, control_kind=kind,
                    reasoning="Разные контрольные даты одного приоритета.",
                    validation_issue="Разные контрольные даты одного приоритета. Требуется сверка.",
                    evidence_quote="\n".join(item.quote for item in best))
        return
    chosen = min(best, key=lambda item: (len(item.quote), item.quote, item.page or 0, item.recipient))
    info.update(value=dates.pop(), evidence_quote=chosen.quote, control_kind=kind,
                control_recipient=chosen.recipient, control_page=chosen.page,
                control_alternatives=[item.model_dump() for item in best if item is not chosen])


def _validate_control(info: dict, operative: str, text: str) -> None:
    kind = info["control_kind"]
    quote = _quote(info, operative)
    pages = [i for i, page in enumerate(text.split("\f"), 1) if quote and contains_literal(page, quote)]
    page = info.get("control_page")
    if page is not None and page not in pages:
        info["validation_issue"] = "Цитата о контрольной дате отсутствует на указанной странице."
        return
    info["control_page"] = page or (pages[0] if len(pages) == 1 and "\f" in text else None)
    value = date_value(info["value"])
    # Do not attach a neighbouring duty or an appeal deadline to this event.
    clauses = re.split(r";\s*|(?<=\.)\s+(?=[А-ЯЁ])|,\s*(?=к (?:судебному )?заседанию)", quote)
    event = next((part for part in clauses if any(
        date_value(m[0]) == value and re.search(_CONTROL_RULES[kind], part[:m.start()], re.I)
        for m in DATE.finditer(part)
    )), "")
    recipient = info["control_recipient"]
    if kind == "objections":
        group = r"\b(?:участник|участвующ|лица(?:м|ми)?\b|кредитор(?:ы|ам|ов)\b)"
        role = (re.search(group, recipient, re.I) and re.search(group, event, re.I)
                and re.search(r"\bвозражени", re.sub(r"\bотзыв\w* на возражени\w*", "", event, flags=re.I), re.I))
    elif kind == "response":
        role = (_RECIPIENT.search(recipient) and re.search(_REVIEW_TARGET, event, re.I)
                and re.search(r"\bотзыв", event, re.I))
    else:
        role = (re.search(r"\bсуд\b", recipient, re.I)
                and re.search(r"\b(?:заседани|требовани|заявлени|спор)", event, re.I)
                and not re.search(r"\b(?:представить|направить|возражени\w*|отзыв\w*)\b", event, re.I))
    excluded = r"\b(?:жалоб\w*|отч[её]т\w*|(?:друг|ин)\w* (?:требован|заявлен)\w*|за \w+ дн\w* до)\b"
    if not value or not role or re.search(excluded, event, re.I):
        info["validation_issue"] = "Цитата не подтверждает контрольную дату по текущему требованию."
        return
    _set(info, value, f"Контрольная дата ({kind}). Цитата: «{quote}».", "resolutive_part")


def check_chronology(fields: dict, decision: str | None) -> None:
    info = fields.get("hearing_date", {})
    value = date_value(str(info.get("value") or ""))
    if value and decision and datetime.strptime(value, "%d.%m.%Y") < datetime.strptime(decision, "%d.%m.%Y"):
        info["validation_issue"] = "Контрольная дата раньше даты определения."


def guard_contract(text: str, fields: dict[str, dict], *, pending_dates: dict | None = None) -> dict[str, dict]:
    """Validate evidence before storage; preserve unrelated legacy fields."""
    text = repair_dates(repair_terms(text.replace("\\n", "\n")))
    if "case_number" in fields:
        fields["case_number"] = case_field(text)

    if "decision_date" in fields:
        heading = header(text)
        dates = {date_value(m[0]) for m in DATE.finditer(heading)} - {None}
        info = fields["decision_date"]
        if len(dates) == 1:
            _set(info, dates.pop(), "Дата текущего определения указана в шапке.", "header")
            info["confidence"] = 1.0
        else:
            # Without a header boundary the fallback window may contain the entire document.
            if _BODY.search(text[:2000]):
                _ambiguous_date(pending_dates, "decision_date", info, dates, heading)
            _set(info, None, "Дата текущего определения не установлена однозначно по шапке.", "header",
                 issue="Неоднозначная или отсутствующая дата текущего определения.")

    creditor = fields.get("creditor_name")
    if creditor and creditor.get("value") is not None:
        quote = _quote(creditor, text)
        name = creditor["value"]
        claim = re.search(r"\b(?:заявлен\w*|требован\w*)\b", quote, re.I)
        if not isinstance(name, str) or not quote or not (
            _creditor_in_quote(name, quote) if claim else _labelled_creditor(text, quote, name)
        ):
            if pending_dates is not None and isinstance(name, str) and name.strip():
                pending_dates["creditor_name"] = {
                    "value": compact(name), "quote": creditor.get("evidence_quote") or "",
                }
            _set(creditor, None, "Нет подтверждённой цитаты о кредиторе текущего требования.", "rtk2_evidence_guard",
                 issue="Не подтверждено наименование кредитора текущего требования.")
        else:
            # The model may infer a succession/assignment between organizations.
            # A grounded name does not establish those additional facts.
            _set(creditor, compact(name), f'Наименование по тексту рассматриваемого требования. Цитата: «{quote}».',
                 "rtk2_combined")

    if "creditor_application_date" in fields:
        guard_filing(text, fields, pending_dates)

    headings = list(_OPERATIVE.finditer(text))
    operative = text[headings[-1].end():] if headings else text
    operative = compact(operative)
    if "hearing_date" in fields:
        dates = set()
        eligible = set()
        appointments = []
        for scheduled in _SCHEDULE.finditer(operative):
            match = DATE.match(operative, scheduled.end())
            if match and date_value(match[0]):
                # The claim can be identified after the date, within the same order.
                tail = re.split(r"[.;](?=\s|$)", operative[match.end():match.end() + 200], maxsplit=1)[0]
                # A direction to submit documents is not the subject of the hearing.
                tail = re.split(r",\s*(?=(?:к\s+заседанию|к\s+судебному\s+заседанию|"
                                rf"[^,;]{{0,80}}\b(?:{_SUBMISSION}|истребовать|обязать)\b))",
                                tail, maxsplit=1, flags=re.IGNORECASE)[0]
                appointment = operative[scheduled.start():match.end()] + tail
                # Preserve all competing dates as context. Excluding one must
                # never promote another appointment to an unambiguous date.
                date = date_value(match[0])
                dates.add(date)
                appointments.append(appointment)
                if re.search(r"\b(?:по|рассмотрени[юея]|рассмотреть)\s+(?:апелляционн\w+\s+)?"
                             r"(?:жалоб\w*|отч[её]т\w*)\b|"
                             r"\b(?:друг\w*|иному|иного|иное)\s+(?:требовани|заявлени|кредитор)\w*\b",
                             appointment, re.IGNORECASE):
                    continue
                eligible.add(date)
        info = fields["hearing_date"]
        alternatives = info.pop("control_alternatives", [])
        if info.get("source") == "llm" and info.get("value") is None:
            # A successful individual extraction carries source=rtk2_individual, even for an empty list.
            _set(info, None, "Ошибка резервного извлечения контрольной даты.", "rtk2_evidence_guard",
                 issue="Не удалось проверить контрольные даты. Требуется сверка.")
        elif info.get("control_conflict"):
            info["value"] = None
        elif len(dates) == 1 and eligible and info.get("control_kind") != "scheduled":
            _set(info, dates.pop(), "Явно назначенная дата заседания в резолютивной части.", "resolutive_part")
            info.update(confidence=1.0, control_kind="scheduled", evidence_quote=appointments[0])
        elif info.get("control_kind") and (not eligible or dates == {date_value(info["value"])}):
            _validate_control(info, operative, text)
            for item in alternatives:
                if not info.get("validation_issue"):
                    break
                other = dict(info, evidence_quote=item["quote"], control_recipient=item["recipient"],
                             control_page=item["page"])
                _validate_control(other, operative, text)
                if not other.get("validation_issue"):
                    info.clear()
                    info.update(other)
        else:
            if date_value(str(info.get("value") or "")) in eligible:
                _ambiguous_date(pending_dates, "hearing_date", info, dates, "\n".join(appointments))
            _set(info, None, "Не подтверждена контрольная дата рассмотрения требования.",
                 "resolutive_part", issue="Указаны разные даты заседания; требуется проверка."
                 if len(dates) > 1 and (eligible or info.get("value") is not None) else None)

    if "review_required" in fields:
        info = fields["review_required"]
        # Keep dates, initials and decimal numbers intact when splitting orders.
        clauses = re.split(r"(?<=[.;])\s+(?=[А-ЯЁ])|(?:^|\s)\d+[.)]\s+(?=[А-ЯЁ])", operative)
        duties, ambiguous, service = [], [], []
        for clause in clauses:
            # A conditional request to the creditor in the same numbered item
            # must not make the preceding unconditional manager duty ambiguous.
            first = re.split(r",\s*(?:а\s+)?(?=кредитору\b)", clause, flags=re.IGNORECASE)[0]
            if _SUBMIT.search(first) or not _OBJECTIONS_IF_ANY.search(clause):
                clause = first
            if not _REVIEW.search(clause):
                continue
            service.append(clause)
            if re.search(r"\b(?:апелляцион\w*|кассацион\w*)\s+жалоб\w*", clause, re.I):
                continue
            if _RECIPIENT.search(clause) and re.search(
                r"сообщить о наличии\s*\(отсутствии\)\s+возражений|обеспечить поступление[^;]*отзыва", clause, re.I
            ) and re.search(r"по желанию|сообщить о наличии", clause, re.I):
                ambiguous.append(clause)
                continue
            if (headings and _LIST_REVIEW.match(clause)
                    and re.search(r"сторонам представить[^:]{0,40}:[^.]{0,120}\.\s*" + re.escape(clause), operative, re.I)
                    and re.search(r"отзыв на заявление, составленный", clause, re.I)):
                duties.append(clause)
                continue
            if not (_RECIPIENT.search(clause) and _SUBMIT.search(clause)) or _NEGATED.search(clause):
                continue
            objections = _OBJECTIONS_IF_ANY.search(clause)
            if objections:
                duty = _objections_duty(clause, objections)
                if duty is True:
                    duties.append(clause)
                elif duty is None:
                    ambiguous.append(clause)
                continue
            proposal = _PROPOSE.search(clause)
            if _GENERAL_RIGHT.search(clause):
                continue
            item = _REVIEW_ITEM.search(clause)
            if item and not _CONDITION.search(clause[:item.start()]):
                duties.append(clause)
            elif re.search(
                r"\bобязать должника и финансового управляющего\b[^.]{0,450}направить в суд[^.;]{0,120}отзыв\b",
                clause, re.I,
            ):
                duties.append(clause)
            elif proposal and headings and _addressed_review(clause, proposal):
                duties.append(clause)
            elif proposal or _CONDITION.search(clause):
                ambiguous.append(clause)
            elif _OPTIONAL.search(clause):
                continue
            elif re.search(r"\bвозражени\w*\b", clause, re.I) and not re.search(r"\b(?:требован\w*|отзыв\w*)\b", clause, re.I):
                ambiguous.append(clause)
            elif re.search(r"\bпояснени\w*\b", clause, re.I) and not re.search(r"\b(?:отзыв\w*|возражени\w*)\b", clause, re.I):
                quote = _quote(info, operative)
                if info.get("value") is True and contains_literal(clause, quote) and "требован" in clause.lower():
                    duties.append(clause)
                else:
                    ambiguous.append(clause)
            else:
                duties.append(clause)
        if duties:
            _set(info, True, f'Прямая обязанность представить отзыв: «{duties[0]}».', "resolutive_part")
            info["confidence"] = 1.0
        elif ambiguous or info.get("value") is None:
            phrase = ambiguous[0] if ambiguous else (_quote(info, operative) or operative[:240])
            if pending_dates is not None and isinstance(info.get("value"), bool):
                pending_dates["review_required"] = {
                    "value": info["value"], "quote": info.get("evidence_quote") or phrase,
                }
            _set(info, None, f'Обязанность представить отзыв неоднозначна. Цитата: «{phrase}».', "resolutive_part",
                 issue="Неоднозначное требование представить отзыв.")
        else:
            phrase = service[0] if service else operative[:240]
            _set(info, False, f'Прямой обязанности представить отзыв нет. Фрагмент: «{phrase}».', "resolutive_part")
            info["confidence"] = 1.0
    return fields


def rtk2_issues(fields: dict) -> list:
    """Use the same completeness/ambiguity policy in worker, webhook and GET."""
    from ocr_platform.api.schemas import ValidationIssue

    issues = []
    for name in REQUIRED_FIELDS:
        info = fields.get(name)
        value = info.get("value") if isinstance(info, dict) else None
        if (value is None or value == "" or value == []) and not (
            isinstance(info, dict) and info.get("validation_issue")
        ):
            issues.append(ValidationIssue(
                code="rtk2_requires_review", field_name=name, severity="error",
                message=f"Не установлено обязательное значение РТК2: {name}.",
            ))
    for name, info in fields.items():
        if not isinstance(info, dict):
            continue
        value = info.get("value")
        problem = info.get("validation_issue")
        if name in {"decision_date", "creditor_application_date", "hearing_date"} and value is not None:
            if not isinstance(value, str) or not re.fullmatch(r"\d{2}\.\d{2}\.\d{4}", value) or date_value(value) != value:
                problem = "Некорректная календарная дата РТК2."
        elif name == "review_required" and value is not None and not isinstance(value, bool):
            problem = "review_required должен быть boolean или null."
        elif name == "case_number" and value is not None:
            if not isinstance(value, str) or not re.fullmatch(r"А\d{1,3}-\d+/\d{4}", value):
                problem = "Требуется основной номер дела без номера обособленного спора."
        elif name == "creditor_name" and value is not None and not isinstance(value, str):
            problem = "Наименование кредитора должно быть строкой или null."
        if problem:
            issues.append(ValidationIssue(code="rtk2_requires_review", field_name=name,
                                          message=str(problem), severity="error"))
    return issues
