"""Grounded fields for RTK2 reviews; no network calls or inferred hearing dates."""
from __future__ import annotations

import re
from datetime import datetime

from ocr_platform.services.split_terms import contains_literal, literal_pattern, repair_dates, repair_terms
from ocr_platform.services.court_case_number_format import normalize_court_case_number
from ocr_platform.services.court_decision_legacy_rules import CASE_NUMBER_RE, MONTHS, extract_case_number
from ocr_platform.services.rtk3_requisites import tax_identity, tax_name_matches

REQUIRED_FIELDS = (
    "case_number", "decision_date", "debtor_full_name",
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
_ADDRESSEE = r"(?:должнику|(?:финансовому|арбитражному)\s+управляющему)"
_REVIEW_TARGET = rf"\b{_ADDRESSEE}(?:\s+и\s+{_ADDRESSEE})?"
# review_required concerns a response to the claim. A response to objections
# is a different procedural step, even when both occur in the same order.
_REVIEW_WORD = re.compile(r"\bотзыв(?:а|у|ом|е|ы|ов|ам|ами|ах)?\b", re.I)
_REVIEW_OTHER = re.compile(
    r"\bотзыв\w*\s+(?:на|относительно)\s+(?:(?:поступивш|представленн|заявленн|письменн|мотивированн)\w*\s+)*"
    r"(?:возражени\w*|(?:апелляционн\w* |кассационн\w* )?жалоб\w*|(?:друг|ин)\w* (?:заявлени|требовани)\w*)", re.I,
)
_REVIEW_ACTION = re.compile(
    rf"\b(?:{_SUBMISSION}|представля\w*|представлени\w*|предоставлени\w*|направлени\w*|подач\w*|"
    r"поступлени\w*|дать|подготовить|вместо|заменяющ\w*)\b[^;]{0,180}?\bотзыв(?:ы|а|ов)?\b"
    r"|\bотзыв\w*\b[^;]{0,95}?\b(?:представить|подать|направить|долж\w* поступить|представляется|"
    r"направляется|могут быть представлены|может быть представлен|в срок до|до \d+)\b"
    r"|\bсрок\b[^;]{0,70}\bотзыв(?:а|ов)?\b", re.I,
)
_REVIEW_LIST = re.compile(
    rf"{_REVIEW_TARGET}\s*[:–—-]\s*(?:(?:письменный|мотивированный)\s+)*отзыв\b", re.I,
)
_REVIEW_NEGATED = re.compile(
    r"\bне\s+(?:обязан\w*|требуется|предусмотрен\w*|вправе|представля\w*|представить|направлять|подавать)\b"
    r"|\bбез\s+представления\s+отзыв\w*", re.I,
)
_REVIEW_NOTICE = re.compile(
    r"\b(?:заявлени\w*|ходатайств\w*|документ\w*)\s*,[^;]{0,90}\bотзыв\w*[^;]{0,100}"
    r"\bмогут быть (?:представлены|поданы|направлены)\b", re.I,
)
_INCOMING = re.compile(
    r"\b(?:вх\.?|входящ\w*|зарегистрир\w*|регистрац\w*(?!\w|\s+(?:права|по месту|должника|кредитора|транспорта)\b)"
    r"|поступ(?:ил|лен|ивш|ающ|ает)\w*|получен\w*|обработ(?:ан|к)\w*)\b",
    re.I,
)
_FILING_ACTION = re.compile(
    r"\b(?:обратил\w*|предъявил\w*|подал\w*|подан\w*|направил\w*|направлен(?:[оыа]|н\w*)?|отправил\w*|отправлен(?:[оыа]|н\w*)?"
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


_SENTENCE = re.compile(r"(?<!\bвх)(?<!\dг)(?<!\b[а-яёa-z])\.(?=\s|$)|[;!?]|\bустановил[аи]?\s*:|(?=\bсудебным приказом от\b)", re.I)
_RECEIPT = re.compile(r"\b(?:поступил[оаи]?|поступивш\w*|дата поступления)\b", re.I)
_COURT = re.compile(r"\bв (?:арбитражный )?суд\b", re.I)


def _court_receipt(quote: str) -> bool:
    # A reference to a stamp, a copy or an objection does not identify the received claim.
    return bool(_RECEIPT.search(quote) and _COURT.search(quote)
                and re.search(r"\b(?:заявлени|требовани)", quote, re.I)
                and not re.search(r"\b(?:копи[яию]|отзыв|возражени|жалоб|уточнени|ходатайств|"
                                  r"зарегистрир|регистраци|обработан|обработк|входящ|вх\.)", quote, re.I))


def _without_requisites(quote: str) -> str:
    return re.sub(rf"№\s*\S+(?:\s+\d+){{0,4}}\s+от\s+{DATE.pattern}", "", quote, flags=re.I)


def _competing_date(text: str, name: str, value: str) -> bool:
    """A receipt alone cannot establish priority over another dated event for this creditor."""
    for clause in _SENTENCE.split(compact(text)):
        clause = _filing_passage(clause)
        if not (_filing_action(clause) or _court_receipt(clause)):
            continue
        if not (_creditor_in_quote(name, clause) or re.search(r"\b(?:кредитор|заявител)\w*\b", clause, re.I)):
            continue
        if any(date_value(m[0]) not in (None, value) for m in DATE.finditer(clause)):
            return True
    return False


def _has_application_date(text: str, value: str) -> bool:
    # Keep a disputed receipt eligible for JEV even if the quote was lost.
    for clause in _SENTENCE.split(text):
        if (not _INCOMING.search(clause) or _court_receipt(_filing_passage(clause))) and any(
            date_value(m[0]) == value for m in DATE.finditer(clause)
        ):
            return True
    return False


# Appended after remotely managed field instructions so stale prompts cannot
# reinstate a calculated hearing date or the old keyword-only review policy.
CONTRACT_INSTRUCTION = """
RTK2 contract (takes precedence over older field instructions):
Use only the requested keys in the active response schema, including the field-specific
<field>_confidence and <field>_reasoning. creditor_name is the fullest name in nominative case
of the creditor whose CURRENT claim is being considered. Preserve capitalization from the source.
creditor_application_date
is the explicit filing or sending date of THAT creditor's current claim. If no such
date is stated, use the date the COURT RECEIVED the same application or claim
('в суд поступило заявление', 'поступило требование о включении в реестр').
Filing takes priority over receipt regardless of their order. Exclude the debtor's
bankruptcy filing, publication, ruling, objection deadline and future review.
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
review_required means that a response (отзыв) to the CURRENT creditor's claim
is requested, permitted or given a submission deadline in the operative part.
Any participants may be addressed. A general right, «вправе», «по желанию» or
a named item in a list is sufficient. «Отзыв (возражения) на требование» is true.
Objections alone, including mandatory objections and «возражения (при наличии)»,
and «отзывы на возражения» alone mean false. Keep a separate qualifying response
even when objections are also mentioned. A filing-channel notice, a prior act,
an appeal or no response provision means false. Count explanations only if they
explicitly replace a response. Return null if the subject cannot be established.
For every non-null
creditor_name and creditor_application_date provide a verbatim evidence quote
in <field>_quote. Quote the chosen filing or court receipt and identify the creditor.
If an alias (кредитор, заявитель) is used, link it to the name in creditor_name_quote.
A document date, incoming number, registration, processing or admission by the court
alone is not evidence of filing or receipt. Return null if neither date is stated.
For review_required provide review_required_quote from the CURRENT operative part
when present and quote it in reasoning. If absent, use an empty quote. Explain ambiguity instead of guessing.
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


def _review_evidence(operative: str) -> tuple[bool | None, str]:
    """Return a local decision and the original clause that supports it."""
    unclear = fallback = ""
    # Keep numeric dates intact when separating orders.
    clauses = re.split(r"(?<=\.)\s+(?=[А-ЯЁ])|;\s*|(?:^|\s)\d+[.)]\s+(?=[А-ЯЁ])", operative)
    for clause in clauses:
        if not re.search(r"\b(?:отзыв|возражени|пояснени)", clause, re.I):
            continue
        fallback = fallback or clause
        # Strip only the unrelated object, preserving a separate response in the same item.
        subject = _REVIEW_NOTICE.sub("", _REVIEW_OTHER.sub("", clause))
        if not _REVIEW_WORD.search(subject):
            continue
        if _REVIEW_NEGATED.search(subject):
            if re.search(r"\b(?:вправе|может|могут)\b", subject, re.I):
                unclear = unclear or clause
            continue
        if re.search(r"\b(?:ранее|предыдущ\w+ определением|был[ои]? предложено|уже представлен)\b", subject, re.I):
            continue
        if re.search(r"\b(?:кредитору|заявителю)\b[^;]{0,80}\b(?:представить|направить|подать)\b", subject, re.I) and not re.search(
            rf"{_REVIEW_TARGET}|\b(?:лицам|участникам|вправе)\b", subject, re.I,
        ):
            unclear = unclear or clause
            continue
        if _REVIEW_LIST.search(subject) or _REVIEW_ACTION.search(subject):
            return True, clause
        # An unfamiliar construction is not proof of a negative answer.
        unclear = unclear or clause
    if unclear:
        return None, unclear
    return False, fallback or operative[:240]


def _filing_passage(quote: str) -> str:
    """Keep an independent filing statement when a quote also includes the court's stamp."""
    quote = _without_requisites(quote)
    if not _INCOMING.search(quote):
        return quote
    # The filing and the parenthetical stamp are separate events. Preserve the
    # original verbatim quote in evidence_quote, including the creditor after it.
    quote = re.sub(r"\(\s*(?:зарегистрировано|обработано)\s+(?:(?:канцелярией\s+)?суд(?:а|ом)\s+)?"
                   + DATE.pattern + r"(?:\s*г\.?)?\s*\)", "", quote, flags=re.I)
    clauses = re.split(
        r";\s*|,\s*(?=(?:(?:заявление|которое)\s+)?(?:(?:в (?:арбитражный )?суд )?поступил|зарегистрир|обработан|вх\.))",
        quote, flags=re.IGNORECASE,
    )
    filings = [clause for clause in clauses if not _INCOMING.search(clause) and _filing_action(clause)]
    if len(filings) == 1 and DATE.search(filings[0]):
        return filings[0]
    # Keep a dated receipt even when the same sentence ends with a separate registration.
    return re.sub(r"(?:\b(?:обработано|зарегистрировано)\s+судом\s+|"
                  r",\s*(?:(?:которое|заявление)\s+)?(?:зарегистрировано|обработано)\s+)"
                  + DATE.pattern, "", quote, flags=re.I)


def guard_filing(text: str, fields: dict[str, dict], pending_dates: dict | None) -> None:
    creditor = fields.get("creditor_name")
    filing = fields.get("creditor_application_date")
    if filing:
        quote = _filing_passage(_quote(filing, text))
        name = (creditor or {}).get("value")
        dates = {date_value(m[0]) for m in DATE.finditer(quote)} - {None}
        raw_value = filing.get("value")
        value = date_value(raw_value) if isinstance(raw_value, str) else None
        action = _filing_action(quote)
        receipt = _court_receipt(quote)
        alias = re.match(rf"(?:{DATE.pattern}\s+(?:года\s+)?)?(?P<party>кредитор|заявитель)(?:ом)?\b", quote, re.I)
        if receipt and not alias:
            # «Поступило заявление кредитора» may use the alias defined in the heading.
            # A following proper name needs its own identity check.
            alias = re.search(
                r"\b(?:заявление|требование)\s+(?P<party>кредитора|заявителя)(?=\s*(?:$|[.,;]|\bо\b|\d))", quote, re.I,
            )
        # Bind a short reference to the same party in a separate literal passage.
        identity_quote = _quote(creditor or {}, text)
        roles = {"кредитор": "кредитор", "кредитора": "кредитор", "заявитель": "заявитель", "заявителя": "заявитель"}
        linked = bool(alias and re.search(
            rf"далее\s*[-–—:]\s*{roles[alias['party'].casefold()]}\b", identity_quote, re.I
        ) and _creditor_in_quote(name or "", identity_quote))
        claim = re.search(r"\b(?:заявлен\w*|требован\w*)\b", quote, re.I)
        if _INCOMING.search(quote) and (not receipt or action):
            _set(filing, None, "Входящая отметка не подтверждает однозначно событие и дату текущего требования.",
                 "rtk2_evidence_guard", issue="Не подтверждена дата подачи или поступления заявления в суд.")
        elif raw_value is None:
            pass
        elif not value or not name or not (_creditor_in_quote(name, quote) or linked) or not (action or receipt) or not claim:
            _set(filing, None, "Цитата не подтверждает дату и принадлежность требования кредитору.", "rtk2_evidence_guard",
                 issue="Не подтверждена дата подачи или поступления заявления в суд.")
        elif dates != {value} or (receipt and _competing_date(text, name, value)):
            # Preserve a grounded filing candidate even if a separate receipt
            # clause lies outside the cited passage in the same sentence.
            _ambiguous_date(pending_dates, "creditor_application_date", filing, dates, quote)
            _set(filing, None, "Не установлена однозначно приоритетная дата текущего требования.", "rtk2_evidence_guard",
                 issue="Не подтверждена дата подачи или поступления заявления в суд.")
        else:
            event = "Дата поступления заявления в суд" if receipt else "Дата подачи заявления кредитором"
            _set(filing, value, f'{event}. Цитата: «{filing.get("evidence_quote")}».', "rtk2_combined")

        # A footer may break both quotes. Keep the date pending until the
        # creditor is confirmed, but never accept a date absent from the source.
        if (pending_dates is not None and "creditor_application_date" not in pending_dates
                and filing.get("value") is None and value
                and (name or "creditor_name" in pending_dates)
                and DATE.fullmatch(compact(raw_value)) and (receipt or not _INCOMING.search(quote))
                and _has_application_date(text, value)):
            pending_dates["creditor_application_date"] = {
                "value": value, "quote": filing.get("evidence_quote") or "",
            }


_CONTROL_RULES = {
    "scheduled": r"(?:назнач\w*[^;]{0,180}\bна|(?<!не )состоится|рассмотр\w*[^;]{0,100}\bна)\s*$",
    "consideration_deadline": (
        r"(?:предельный срок рассмотрения (?:обособленного спора|требования|заявления)"
        r"(?: в порядке [а-яё]+ производства)?\s*[:–—-]?"
        r"|(?:рассмотр\w*|разрешения спора|резолютивной части)[^;]{0,240}(?:\bдо|не позднее))\s*$"
    ),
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


# An impersonal receipt deadline names the court, not the senders.
_COURT_OBJECTIONS = re.compile(
    r"\bвозражения (?:относительно требования|на требование) (?:кредитора )?"
    r"должны поступить (?:непосредственно )?в (?:арбитражный )?суд "
    r"(?:до истечения (?:указанного )?срока\s*,?\s*(?:т\.\s*е\.|то есть) )?"
    + _CONTROL_RULES["objections"], re.IGNORECASE,
)
_OBJECTION_TARGET = rf"(?:{_ADDRESSEE}|(?:конкурсному\s+)?кредитору)\b"
_OBJECTION_LIST = re.compile(
    rf"\b{_OBJECTION_TARGET}(?:(?:\s*,\s*|\s+и\s+){_OBJECTION_TARGET})+", re.IGNORECASE,
)
_OBJECTION_ROLE = re.compile(r"\b(должник|управляющ|кредитор)(?:у|ий|ему)?\b")


def _enumerated_objections(recipient: str, event: str) -> bool:
    # Compare distinct roles, not mentions of the creditor in the claim description.
    roles = set(_OBJECTION_ROLE.findall(recipient.lower()))
    return any(
        len(roles.intersection(_OBJECTION_ROLE.findall(targets.lower()))) >= 2
        for targets in _OBJECTION_LIST.findall(event)
    ) and bool(re.search(rf"\b{_SUBMISSION}\b", event, re.IGNORECASE))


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
    event, before_date = next((
        (part, part[:m.start()]) for part in clauses for m in DATE.finditer(part)
        if date_value(m[0]) == value and re.search(_CONTROL_RULES[kind], part[:m.start()], re.IGNORECASE)
    ), ("", ""))
    recipient = info["control_recipient"]
    if kind == "objections":
        group = r"\b(?:участник|участвующ|лица(?:м|ми)?\b|кредитор(?:ы|ам|ов)\b)"
        collective = re.search(group, recipient, re.IGNORECASE) and re.search(group, event, re.IGNORECASE)
        without_replies = re.sub(r"\bотзыв\w* на возражени\w*", "", event, flags=re.IGNORECASE)
        role = ((collective or _enumerated_objections(recipient, event) or _COURT_OBJECTIONS.search(before_date))
                and re.search(r"\bвозражени", without_replies, re.IGNORECASE))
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
        decision, phrase = _review_evidence(operative)
        if decision is None or (decision is False and info.get("value") is None):
            if pending_dates is not None and isinstance(info.get("value"), bool):
                pending_dates["review_required"] = {
                    "value": info["value"], "quote": info.get("evidence_quote") or phrase,
                }
            _set(info, None, f'Неясно, можно ли представить отзыв по текущему требованию. Фрагмент «{phrase}».',
                 "resolutive_part", issue="Не установлена возможность представить отзыв по требованию.")
        else:
            reason = ("Суд допускает или предписывает представить отзыв по требованию." if decision
                      else "Возможность представить отзыв по текущему требованию не указана.")
            _set(info, decision, f'{reason} Фрагмент «{phrase}».', "resolutive_part")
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
