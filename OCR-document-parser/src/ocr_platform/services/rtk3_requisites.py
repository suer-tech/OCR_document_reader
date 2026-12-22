"""Source-bound requisites for RTK3; no metadata, network or party dictionaries."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

from ocr_platform.services.split_terms import (
    align_value,
    contains_literal,
    repair_dates,
)


def compact(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().casefold()


@dataclass(frozen=True)
class Requisite:
    value: str | None
    quote: str = ""
    problem: str = ""
    ambiguous: bool = False


LEGAL_FORMS = [
    (r"\bпубличн\w*\s+акционерн\w*\s+обще(?:-\s+)?ств\w*", "ПАО"),
    (r"непубличн\w*\s+акционерн\w*\s+обществ\w*", "АО"),
    (r"акционерн\w*\s+обществ\w*", "АО"),
    (r"обществ\w*\s+с\s+ограниченн\w*\s+ответственност\w*", "ООО"),
    (r"профессиональн\w*\s+коллекторск\w*\s+организаци\w*", "ПКО"),
]
GENERIC = {"нао", "пао", "ао", "ооо", "ип", "пко", "банк", "кредитор", "заявитель"}
FEDERAL_TAX_NAME = r"(?:\bФНС(?:\s+России)?|Федеральн\w*\s+налогов\w*\s+служб\w*(?:\s+России)?)"
TAX_REGION = (r"(?:[а-яё-]+\s+(?:област\w*|кра[юяй])|Республик\w*\s+(?-i:[А-ЯЁ][А-ЯЁа-яё-]+)"
              r"|г\.\s*[а-яё-]+(?:\s+[а-яё-]+\s+област\w*)?)")
TAX_INSPECTION = (
    r"(?:(?:межрайонн\w*\s+)?(?:МИФНС|ИФНС)(?:\s+России)?|"
    r"(?:межрайонн\w*\s+)?инспекци\w*\s+" + FEDERAL_TAX_NAME + r"|" + FEDERAL_TAX_NAME + r")"
    r"\s*№\s*\d+(?:\s+по\s+" + TAX_REGION + r")?"
)
TAX_OFFICE = (
    r"(?:" + TAX_INSPECTION
    + r"|(?:\bУФНС(?:\s+России)?|управлени\w*\s+" + FEDERAL_TAX_NAME + r")\s+по\s+" + TAX_REGION
    + r"|\bИФНС(?:\s+России)?\s+по\s+" + TAX_REGION + r")"
)
TAX_RECORD_START = re.compile(
    r"\b(?:межрайонн\w*\s+)?(?:(?:инспекци\w*|управлени\w*)\s+" + FEDERAL_TAX_NAME + r"|"
    + FEDERAL_TAX_NAME + r"|(?:МИФНС|ИФНС|УФНС)\b)", re.I,
)


def normalize_creditor(value: str) -> str:
    """Normalize spelling of legal forms and typography, never replace a brand."""
    value = re.sub(r"\s+", " ", value).strip()
    value = re.sub(r"^(?:кредитор[а-яё]*|заявител[а-яё]*|взыскател[а-яё]*)\s*[:—–-]?\s*", "", value, flags=re.I)
    for pattern, replacement in LEGAL_FORMS:
        value = re.sub(pattern, replacement, value, flags=re.I)
    value = re.sub(r"\bколлекторск(?:ого|ому|им|ом)\s+бюро\b", "коллекторское бюро", value, flags=re.I)
    value = re.sub(r"\bСБЕРБАНК\b", "Сбербанк", value)
    value = re.sub(r"\bиндивидуальн\w*\s+предпринимател\w*\b", "ИП", value, flags=re.I)
    for form in ["ООО", "НАО", "ПАО", "АО", "ПКО", "ИП", "ФГКУ", "ФГБУ"]:
        value = re.sub(r"\b" + form + r"\b", form, value, flags=re.I)
    if TAX_RECORD_START.search(value):
        value = re.sub(r"межрайонн[а-яё]+\s+инспекци[а-яё]+", "Межрайонная инспекция", value, flags=re.I)
    value = re.sub(r"№\s*([0-9])", r"№\1", value)
    value = re.sub(r"\s*\(?\s*(?:ИНН|ОГРН|КПП)\s*[:№]?\s*[0-9].*$", "", value, flags=re.I).rstrip(" ,;(")
    value = re.sub(r'(?<=[»"])\s*,\s*\d{6}\s*,\s*г\..*$', '', value)
    value = re.sub(r",\s*(?:г\.\s*|г\s+|город\s+).*$", "", value, flags=re.I)
    value = re.sub(r'(?<=[»"])\s+г\.\s*[А-ЯЁ][а-яё-]+.*$', '', value)
    # Straight/curly quotation pairs only; keep internal capitalization and ё.
    value = re.sub(r'^((?:НАО|ПАО|АО|ООО)\s+)["«]ПКО\s+["«]([^"»]+)["»]{1,2}$', r'\1ПКО «\2»', value)
    value = re.sub(r'["“„]([^"“”„]+)["“”]', r"«\1»", value)
    value = re.sub(r"«\s*", "«", value)
    value = re.sub(r"\s*»", "»", value)
    value = re.sub(r"\s+([,;])", r"\1", value).strip(" ,;")
    value = re.sub(r"^«([^»]+)»\s*\((ПАО|АО)\)$", r"\2 «\1»", value)
    if re.fullmatch(r"(?:ПАО\s+)?«?Банк(?:а|у|ом)?\s+«?ВТБ»?(?:\s*\(ПАО\))?", value, re.I):
        return "Банк ВТБ"
    if bank := re.fullmatch(r"Банк(?:а|у|ом)?\s+(?:«([^»]+)»|([А-ЯЁA-Z][А-ЯЁа-яёA-Za-z-]{1,60}))\s*\((ПАО|АО)\)", value, re.I):
        return bank[3].upper() + ' «Банк ' + (bank[1] or bank[2]) + '»'
    if "«" not in value and (organization := re.fullmatch(r"(ПАО|АО|ООО)(\s+ПКО)?\s+([^()]+)", value)):
        value = organization[1] + (organization[2] or "") + " «" + organization[3].strip() + "»"
    return value


def identity(value: str) -> tuple[str | None, frozenset[str]]:
    value = normalize_creditor(value)
    form = re.search(r"\b(?:ООО|НАО|ПАО|АО|ИП)\b", value)
    tokens = frozenset(t for t in re.findall(r"[а-яёa-z0-9]+", value.casefold()) if t not in GENERIC)
    return form.group(0) if form else None, tokens


def tax_identity(value: str) -> str | None:
    """Equate spelling of tax bodies, retaining region and inspection number."""
    if not TAX_RECORD_START.search(value):
        return None
    value = compact(value)
    value = re.sub(r"федеральн\w*\s+налогов\w*\s+служб\w*", "фнс", value)
    value = re.sub(r"межрайонн\w*\s+(?:инспекци\w*\s+фнс|ифнс)\b", "мифнс", value)
    value = re.sub(r"инспекци\w*\s+фнс\b", "ифнс", value)
    value = re.sub(r"управлени\w*\s+фнс\b", "уфнс", value)
    value = re.sub(r"\bроссии\b", "", value)
    value = re.sub(r"\s*№\s*", " №", value)
    value = re.sub(r"\bфнс(?=\s+№)", "ифнс", value)
    return re.sub(r"\s+", " ", value).strip()


def tax_name_matches(value: str, quote: str) -> bool:
    wanted, source = tax_identity(value), tax_identity(quote)
    if not wanted or not source:
        return False
    # A generic federal body can occur in a representative's full name. An
    # inspection, however, must retain its number AND geographical qualifiers.
    if wanted == "фнс":
        return bool(re.search(r"\bфнс\b", source))
    wanted = re.sub(r"\s*№\s*", " №", wanted)
    source = re.sub(r"\s*№\s*", " №", source)
    return bool(re.search(r"(?<!\w)" + re.escape(wanted) + r"(?!\w)", source))


def _registry_patronymic(word: str) -> bool:
    # Ильич, Кузьмич and Никитич do not end in -вич.
    return bool(_PATRONYMIC.search(word) or re.search(r"ич(?:а|у|ом|ем|е|н[а-яё]+)?$", word, re.I))


def entrepreneur_person(name: str) -> re.Match | None:
    """Only one full name may follow the sole trader designation."""
    bare = re.sub(r"^(?:ип|индивидуальн\w* предпринимател\w*) ", "", compact(name))
    person = PERSON.fullmatch(bare.replace("ё", "е").title())
    return person if person and "(" not in bare and _registry_patronymic(person[3]) else None


def _bound_legal_forms(name: str, source: str) -> set[str]:
    """Bind the form to one name, including a parenthesized suffix in a longer order."""
    source = re.sub(
        r"(?:\bбанк(?:а|у|ом)?\s+(?:«[^»]+»|[\w-]+)|«[^»]+»)\s*\((?:ПАО|АО)\)",
        lambda match: normalize_creditor(match[0]), source, flags=re.I,
    )
    form = r"\b(?:ООО|НАО|ПАО|АО|ИП)\b"
    bare_name = re.sub("^" + form, "", name).strip()
    target = registry_name_key(bare_name)
    mixed_or_private = private_or_mixed_subject(bare_name)
    person = entrepreneur_person(bare_name)
    found = set()
    for match in re.finditer(form, source):
        following = source[match.end():].lstrip()
        if match[0] == "ИП":
            candidate = PERSON.match(compact(following).replace("ё", "е").title())
            if person and candidate and person_key(person) == person_key(candidate):
                found.add("ИП")
            continue
        if mixed_or_private:
            continue
        # Normalize quotes, but preserve list boundaries such as "(ПАО), ...".
        if target and re.match(re.escape(target) + r"(?!\w)", registry_name_key(following)):
            found.add(match[0])
    return found


def directory_company_name(name: str) -> str:
    """Move a trailing legal form only for a single, standalone quoted brand."""
    if len(name) > 200 or len(name.splitlines()) != 1:
        return name
    match = re.fullmatch(
        r'(?:(КБ|АКБ|Банк|ПКО|МФК|МКК)\s+)?'
        r'(?:«([^«»"“”„]+)»|"([^«»"“”„]+)"|[„“]([^«»"“”„]+)[”“])'
        r'(?:\s*\(\s*(ООО|АО|ПАО|НАО)\s*\)|\s+(ООО|АО|ПАО|НАО))',
        name.strip(), re.I,
    )
    if not match:
        return name
    prefix, *brands, parenthesized, plain = match.groups()
    brand = next(b for b in brands if b).strip()
    if not brand or re.search(r"\b(?:ООО|АО|ПАО|НАО|ИП)\b", brand, re.I):
        return name
    return " ".join(filter(None, ((parenthesized or plain).upper(), prefix, f"«{brand}»")))


def quoted_subject_in_source(name: str, text: str) -> bool:
    """Keep quote boundaries when comparing the signed brand with OCR text."""
    def key(value):
        return re.sub(r'\s*([«»"“”„()])\s*', lambda m: m[1] if m[1] in "()" else '"', compact(value))

    return key(name) in key(text)


def short_company_query(name: str) -> str | None:
    """Shorten only an already checked organization name for a second registry search."""
    original = normalize_creditor(name)
    if tax_identity(original) or not re.match(r"^(?:ООО|НАО|ПАО|АО|ПКО|ФГКУ|ФГБУ|Банк)\b", original, re.IGNORECASE):
        return None
    quoted = re.fullmatch(r"[^«»]*«([^«»]+)»", original)
    short = quoted[1] if quoted else original
    short = re.sub(r"^(?:(?:ООО|НАО|ПАО|АО|ПКО|МФК|МКК|ФГКУ|ФГБУ|Банк)\s+)+", "", short, flags=re.IGNORECASE).strip()
    if not short or short == original or private_or_mixed_subject(short):
        return None
    return short


def registry_name_key(name: str) -> str:
    return compact(re.sub(r'[«»"“”„]', " ", name))


def private_or_mixed_subject(name: str) -> bool:
    """Reject extra parties before quote removal, even when only initials are printed."""
    name = re.sub(r'["“„]([^"“”„]+)["“”]', r"«\1»", compact(name))
    if re.search(r"»(?!»*(?:\s*\((?:ооо|нао|пао|ао)\))?$)|[,;]|\b[а-яё]\.|\b(?:и|или|либо|совместно с)\b|"
                 r"\b(?:в лице|по доверенности|представител(?:ь|я|ю|ем|е|и|ей))\b", name):
        return True
    bare = re.sub(r"^(?:(?:ооо|нао|пао|ао|пко|фгку|фгбу|банк|ип)\s+)+", "", registry_name_key(name))
    person = bare.title()
    # A preceding organization or representative label can overlap a person's
    # first words. Check every possible start before sending the whole subject.
    return any(_registry_patronymic(match[2]) or _registry_patronymic(match[3]) for word in re.finditer(r"\b[А-ЯЁ]", person)
               if (match := PERSON.match(person, word.start())))


def registry_prefix_matches(name: str, quote: str) -> bool:
    """A generic organization prefix is not evidence that a person is a company."""
    target = registry_name_key(name)
    if not re.match(r"^(?:банк|пко|фгку|фгбу)\b", target):
        return True
    if private_or_mixed_subject(name):
        return False
    source = registry_name_key(normalize_creditor(quote))
    source = re.sub(r"\bбанк(?:а|у|ом)\b", "банк", source)
    return bool(re.search(r"(?<!\w)" + re.escape(target) + r"(?!\w)", source))


def creditor_value(value: str | None, quote: str, text: str) -> Requisite:
    if not value or not contains_literal(text.casefold(), compact(quote)):
        return Requisite(None, problem="Наименование кредитора не подтверждено буквальной цитатой.")
    printed = quote
    quote = align_value(quote, value)
    normalized = normalize_creditor(value)
    if not registry_prefix_matches(normalized, quote):
        return Requisite(None, quote, "В цитате нет подтверждения полного имени кредитора.")
    form, tokens = identity(normalized)
    source = normalize_creditor(quote)
    if form == "НАО":
        source = normalize_creditor(re.sub(r"\bнепубличн\w*\s+акционерн\w*\s+обществ\w*",
                                           "НАО", quote, flags=re.I))
    source_tokens = set(re.findall(r"[а-яёa-z0-9]+", source.casefold()))
    # A shared generic word 'банк' cannot prove an invented organization name.
    person_names = list(persons(normalized))
    source_forms = _bound_legal_forms(normalized, source)
    same_person = "ИП" in source_forms or bool(form is None and len(person_names) == 1
        and compact(normalized) == compact(person_names[0].group(0)) and any(
        person_key(person_names[0]) == person_key(candidate) for candidate in persons(quote)))
    if not tokens or (not tokens <= source_tokens and not same_person and not tax_name_matches(normalized, quote)) or (form and form not in source_forms):
        return Requisite(None, quote, "Наименование кредитора не соответствует организации в цитате.")
    if not form and len(source_forms) == 1 and normalized != "Банк ВТБ":
        normalized = normalize_creditor(next(iter(source_forms)) + " " + normalized)
    return Requisite(normalized, printed)


INN = re.compile(r"\b(?:ИНН|идентификационный\s+номер\s+налогоплательщика)\s*[:№]?\s*([0-9]{12}|[0-9]{10})(?![0-9])", re.I)
WORD = r"[А-ЯЁ][А-ЯЁа-яё]+(?:-[А-ЯЁа-яё]+)*"
_PATRONYMIC = re.compile(r"(?:вич[а-яё]*|вн[а-яё]+|\s+(?:оглы|кызы))$", re.I)
PERSON = re.compile(
    rf"\b(?!(?:ИП|ПАО|АО|ООО|ПКО)\b)({WORD})"
    rf"(?:\s+\((?:(?i:ранее)(?:\s+(?i:фамилия))?\s*[-–—]?\s*)?{WORD}(?:,\s*{WORD})*\))?"
    rf"\s+({WORD})\s+({WORD}(?:\s+(?i:оглы|кызы)\b)?)"
)


def person_key(match: re.Match) -> tuple[str, str, str]:
    def stem(word):
        return re.sub(r"(?:ой|ей|ом|ем|ую|а|я|ы|и|у|ю|е)$", "", word.casefold())
    return tuple(stem(word) for word in match.groups())


def persons(text: str):
    for match in PERSON.finditer(text):
        if _PATRONYMIC.search(match[3]):
            yield match


REGISTRY_CREDITORS = r"реестр[а-яё]*\s+требований\s+кредито(?:-\s*)?ров"


def debtor_anchors(text: str) -> set[tuple[str, str, str]]:
    """Use current-act introduction, before historical reasons/settlement parties."""
    text = re.sub(r"\s+", " ", text)
    stop = re.search(r"\b(?:у\s*с\s*т\s*а\s*н\s*о\s*в\s*и\s*л|о\s*п\s*р\s*е\s*д\s*е\s*л\s*и\s*л)\s*:", text, re.I)
    intro = text[:stop.start() if stop else min(len(text), 6000)]
    operative = re.search(r"\bо\s*п\s*р\s*е\s*д\s*е\s*л\s*и\s*л\s*:", text, re.I)
    anchors = set()
    for match in persons(intro):
        prefix = intro[max(0, match.start()-140):match.start()]
        if re.search(r"\bв\s+рамках\s+дела\s+(?:№\s*[АAаa][0-9/-]+\s+)?о\s+несостоятельности"
                     r"\s*\(банкротстве\)\s*(?:гр\.\s*|индивидуальн\w*\s+предпринимател\w*\s+)?$", prefix, re.I):
            anchors.add(person_key(match))
            continue
        if re.search(r"(?:супруг[а-яё]*|поручител[а-яё]*|гарант|управляющ[а-яё]*)[^.;]{0,60}$", prefix, re.I):
            continue
        if re.match(r"\s*\(\s*должник\b", intro[match.end():], re.I):
            anchors.add(person_key(match))
            continue
        if operative and re.search(
            r"\b(?:по\s+делу(?:\s*№\s*[АAаa][0-9/-]+)?|в\s+деле)\s+по\s+заявлению\s*$", prefix, re.I,
        ):
            decision = text[operative.end():]
            if any(
                person_key(candidate) == person_key(match)
                and re.search(rf"{REGISTRY_CREDITORS}\s+(?:(?:должник|граждан)\w*\s+)?$",
                              decision[max(0, candidate.start() - 120):candidate.start()], re.I)
                for candidate in persons(decision)
            ):
                anchors.add(person_key(match))
                continue
        if re.search(
            r"\bв\s+рамках\s+дела\s*№\s*[АAаa][0-9/-]+(?:\s+FORMTEXT\s+\d{4})?"
            r"\s+(?:по\s+заявлению\s+)?о\s+признании\s*$",
            prefix, re.I,
        ) and re.match(
            r"\s*(?:\([^()]{0,450}\)\s*)?несостоятельн\w*\s*\(банкрот\w*\)", intro[match.end():], re.I,
        ):
            anchors.add(person_key(match))
            continue
        if re.search(r"\bрассмотрев\s+заявлени\w*\s+[^;]{0,135}\(\s*ИНН\s*[:№]?\s*\d{10}\b[^()]*\)"
                     r"\s+к\s*$", prefix, re.I) and re.match(
                r"\s*\(\s*ИНН\b[^()]{0,200}\)\s+об\s+установлении\s+требований\s+кредитора\b",
                intro[match.end():], re.I):
            anchors.add(person_key(match))
            continue
        if re.search(rf"(?:{REGISTRY_CREDITORS}|о\s+банкротстве|(?:о\s+)?несостоятельности\s*\(банкротстве\)|"
                     r"включени\w*\s+в\s+реестр\s+требований\s+кредиторов\s+задолженности|"
                     r"в\s+рамках\s+дел[а-яё]*\s+(?:№\s*[АAаa][0-9/-]+\s+)?по\s+заявлению|"
                     r"должник[а-яё]*|должниц[а-яё]*|гражданин[а-яё]*(?:\(ки\))?|гражданк[а-яё]*)"
                     r"\s*(?:(?:должник|гражданк|гражданин)[а-яё]*\s*)?[—–,:-]?\s*$", prefix, re.I):
            anchors.add(person_key(match))
    return anchors


def source_inn(text: str, role: str, creditor: str | None = None) -> Requisite:
    """Resolve unique labeled INN from the identified subject's own record."""
    source = re.sub(r"\s+", " ", text)
    anchors = debtor_anchors(source) if role == "debtor_inn" else set()
    wanted_form, wanted_tokens = identity(creditor or "")
    candidates = {}
    for match in INN.finditer(source):
        start = max(0, match.start()-650)
        prefix = source[start:match.start()]
        if role == "debtor_inn":
            names = list(persons(prefix))
            if len(match[1]) != 12 or len(anchors) != 1 or not names:
                continue
            name = names[-1]
            if person_key(name) not in anchors:
                continue
            record = prefix[name.start():] + match.group(0)
            # Do not cross from a person's record into a subsequent organization.
            if re.search(r"\b(?:ООО|ПАО|АО|поручител|управляющ)\b", record, re.I):
                continue
        else:
            if not wanted_tokens:
                continue
            starts = list(re.finditer(r'(?<![«"„“])\bБанк(?:а|у|ом)?\s+(?:[«"][^»"]+[»"]|[А-ЯЁA-Z][А-ЯЁа-яёA-Za-z-]{1,60})\s*\((?:ПАО|АО)\)|'
                r'(?<![«"„“])\bБанк(?:а|у|ом)?\s+ВТБ(?:\s*\((?:ПАО|публичн\w*\s+акционерн\w*\s+обществ\w*)\))?|'
                r"\b(?:ООО|ПАО|АО|ИП)\b|" + "|".join(
                pattern for pattern, _ in LEGAL_FORMS[:4]), prefix, re.I))
            if tax_identity(creditor or ""):
                starts = list(TAX_RECORD_START.finditer(prefix))
            if not starts:
                continue
            record_prefix = prefix[starts[-1].start():]
            # Never carry an organization's name across the closing of its
            # requisites into the next debtor/manager's tax ID.
            boundary_check = re.sub(r"\((?:ПАО|АО|публичн\w*\s+акционерн\w*\s+обществ\w*)\)", "", record_prefix, flags=re.I)
            if starts[-1].start() and prefix[starts[-1].start() - 1] == "(":
                # The corporate abbreviation can close immediately before its
                # own parenthesized registration details.
                boundary_check = re.sub(
                    r'(?<=[»"])\)\s*(?=\(\s*(?:(?:ОГРН|КПП)\s*[:№]?\s*\d+\s*[,;]?\s*)?$)',
                    "", boundary_check, flags=re.I,
                )
            if ")" in boundary_check or re.search(
                    r"должник|должниц|граждан|поручител|управляющ|требований\s+кредиторов", record_prefix, re.I):
                continue
            if not re.match(r"ИП\b", record_prefix, re.I) and list(persons(record_prefix)):
                continue
            name = normalize_creditor(record_prefix).split("(")[0].strip(" ,;")
            form, tokens = identity(name)
            if wanted_form and form != wanted_form:
                continue
            if tokens != wanted_tokens and not tax_name_matches(creditor or "", name):
                continue
            # Keep an actual source excerpt, not the normalized organization text.
            record = record_prefix + match.group(0)
        # A record containing two tax IDs is not a single-subject proof.
        if len(INN.findall(record)) != 1:
            continue
        candidates[match[1]] = record
    if len(candidates) == 1:
        value, quote = next(iter(candidates.items()))
        return Requisite(value, quote)
    return Requisite(
        None, problem="ИНН не связан однозначно с участником текущего дела.", ambiguous=len(candidates) > 1,
    )


MONTHS = {"января": 1, "февраля": 2, "марта": 3, "апреля": 4, "мая": 5, "июня": 6,
          "июля": 7, "августа": 8, "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12}
MONTHS.update(dict(zip(
    ["январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь"],
    range(1, 13))))
DATE = re.compile(r"(?<![0-9])([0-9]{1,2})\s*([./-])\s*([0-9]{1,2})\s*\2\s*([0-9]{4})(?![0-9])|"
                  r"(?<![0-9])(?:[«\"]\s*)?([0-9]{1,2})(?:\s*[»\"])?\s+(" + "|".join(MONTHS) + r")\s+([0-9]{4})(?![0-9])", re.I)


def dates(text: str) -> list[tuple[str, str]]:
    found = []
    for match in DATE.finditer(text):
        day, month, year = (int(match[1]), int(match[3]), int(match[4])) if match[1] else (
            int(match[5]), MONTHS[match[6].casefold()], int(match[7]))
        try:
            value = datetime(year, month, day).strftime("%d.%m.%Y")
        except ValueError:
            continue
        found.append((value, match.group(0)))
    return found


def date_value(value: str | None, quote: str) -> str | None:
    if not value or not re.fullmatch(r"[0-9]{2}\.[0-9]{2}\.[0-9]{4}", value):
        return None
    return value if any(candidate == value for candidate, _ in dates(repair_dates(quote))) else None


def ruling_date(text: str) -> Requisite:
    # Limit to the heading, before the judge starts describing the application.
    stop = re.search(r"\b(?:в\s+составе|рассмотрев|рассмотрел|ознакомившись|руководствуясь|"
                     r"у\s*с\s*т\s*а\s*н\s*о\s*в\s*и\s*л\s*:|"
                     r"о\s*п\s*р\s*е\s*д\s*е\s*л\s*и\s*л\s*:)", text, re.I)
    heading = text[:min(stop.start() if stop else len(text), 4000)]
    # An explicitly labelled publication/signature is never the act's heading date.
    heading = re.split(r"Дата\s+(?:публикации|размещения)|Электронная\s+подпись", heading, flags=re.I)[0]
    heading = re.sub(r"[0-9]{1,2}[./-][0-9]{1,2}[./-][0-9]{4}\s*(?:г\.?\s*)?№\s*[0-9]+[-–]?[А-Яа-я]*", "", heading)
    full = re.search(r"(?:изготовлен[оа]?|составлен[оа]?)\s+в\s+полном\s+объ[её]ме\s*[:—–-]?\s*([^\n]{0,80})", heading, re.I)
    if full and len(explicit := dict(dates(full[1]))) == 1:
        value = next(iter(explicit))
        return Requisite(value, full.group(0))
    # Pronouncement is explicitly another date, even without the boilerplate
    # "изготовлено в полном объеме" next to the current motivated ruling date.
    heading_without_pronouncement = re.sub(
        r"резолютивн\w*\s+часть\s+(?:определения\s+)?объявлен[ао]?\s+"
        r"(?:[0-9]{1,2}[./-][0-9]{1,2}[./-][0-9]{4}|[0-9]{1,2}\s+[а-яё]+\s+[0-9]{4})(?:\s+года)?",
        "", heading, flags=re.I)
    candidates = dict(dates(heading_without_pronouncement))
    if len(candidates) == 1:
        value, quote = next(iter(candidates.items()))
        return Requisite(value, quote)
    return Requisite(None, heading, "Дата текущего определения не установлена однозначно в шапке.")


def publication_date(text: str) -> Requisite:
    candidates = {}
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if not re.search(r"\bКАД\b|kad\.arbitr\.ru", line, re.I):
            continue
        label = re.search(r"дата\s+(?:публикации|размещения)|(?:опубликован|размещ[её]н)[аоы]?", line, re.I)
        if label:
            if not dates(line[label.start():]) and index + 1 < len(lines):
                following = lines[index+1].strip()
                if re.fullmatch(r"[0-9. /:]+", following):
                    line += "\n" + following
            for value, _ in dates(line[label.start():]):
                candidates[value] = line
    if len(candidates) == 1:
        value, line = next(iter(candidates.items()))
        return Requisite(value, line)
    return Requisite(None, problem="Дата публикации КАД явно не указана или неоднозначна.")


TAX_KIND = r"(?:транспортн\w*|земельн\w*|имущественн\w*)\s+налог\w*"
TAX_NONPAYMENT_GROUND = (
    r"\b(?:котор\w*\s+)?(?<!не\s)возник\w*\s+в\s+результате\s+неисполнения\s+"
    r"должник\w*\s+обязательств\s+по\s+уплате\s+налог(?:а|ов)\b"
)
GROUND_PATTERNS = {
    "Кредитный договор": (
        r"(?:кредитн\w+\s+(?:договор\w*|соглашени\w*|карт\w*)|"
        r"соглашени\w*\s+о\s+кредитовани\w*|"
        r"договор\w*\s+потребительск\w*\s+кредит\w*\b(?!\s*\(\s*займ\w*\s*\))|"
        r"договор\w*\s+.{0,45}?\s+кредитн\w*\s+лини\w*|"
        r"предоставлени\w*\s+(?:возобновляем\w*\s+)?кредитн\w*\s+лини\w*|"
        r"договор\w*\s+о\s+предоставлении\s+(?:потребительск\w+\s+)?кредит\w*\b"
        r"(?!\s*\(\s*займ\w*\s*\)))"
    ),
    "Договор займа": (
        r"(?:договор\w*\s+(?:(?:потребительск\w*|целев\w*|жилищн\w*)\s+){0,2}(?:микро)?займ\w*|"
        r"договор\w*\s+о\s+предоставлении\s+(?:потребительск\w+\s+)?"
        r"(?:кредит\w*\s*\(\s*займ\w*\s*\)|(?:микро)?займ\w*)|"
        r"\bвозврат\w*\s+(?:сумм\w*\s+)?(?:микро)?(?:займа|за[её]ма|за[её]м)\b|"
        r"процент\w*\s+за\s+пользование\s+займом)"
    ),
    "Налоговая задолженность": (
        r"(?:налогов\w+\s+задолжен\w*|задолжен\w*\s+по\s+(?:уплате\s+)?налог\w*|"
        r"недоимк\w*\s+по\s+налог\w*|основн\w+\s+долг\s*\(налог\w*\)|"
        r"задолжен\w*\s+в\s+бюджет(?:\s+и\s+внебюджетн\w*\s+фонд\w*)?|"
        r"страхов\w+\s+взнос\w*|задолжен\w*\s+по\s+обязательн\w*\s+платеж\w*|"
        rf"долг\w*\s+по\s+{TAX_KIND})"
    ),
    "Оплата коммунальных услуг": r"(?:(?:по\s+)?оплат\w*\s+(?:жилищно[- ]?)?коммунальн\w+\s+услуг\w*)",
}


NEGATED_GROUND = re.compile(r"\b(?:не\s+представлен\w*|отсутству\w*|не\s+заключ[её]н\w*)\s*$", re.I)
GENERAL_SANCTIONS_NOTICE = re.compile(
    r"\bза\s+неисполнение\s+или\s+ненадлежащее\s+исполнение\s+обязанности\s+по\s+уплате\s+обязательных\s+платежей\b",
    re.I,
)


def ground_categories(quote: str, creditor: str | None = None) -> set[str]:
    """Classify the quoted origin of the obligation, including how bank financing was used."""
    quote = GENERAL_SANCTIONS_NOTICE.sub(" ", re.sub(r"\s+", " ", quote))
    categories = {
        category for category, pattern in GROUND_PATTERNS.items()
        for match in re.finditer(pattern, quote, re.I)
        if not NEGATED_GROUND.search(quote[max(0, match.start() - 45):match.start()])
    }
    if re.search(rf"\b(?:по\s+(?:уплате\s+)?обязательн\w*\s+платеж\w*|по\s+налогам\s+и\s+пеням|{TAX_KIND})\b"
                 rf"|{TAX_NONPAYMENT_GROUND}",
                 quote, re.I):
        categories.add("Налоговая задолженность")
    credit_use = re.search(
        r"\b(?:потребительск\w*\s+кредит\w*\s*\(\s*(?:займ|заём|заем)\w*\s*\)|"
        r"овердрафт\w*|кредитовани\w*\s+(?:банковск\w*\s+)?сч[её]та|"
        r"кредитн\w*\s+(?:денежн\w*\s+)?средств\w*|"
        r"(?:пользовани\w*|погашени\w*|возврат\w*|выдач\w*|предоставлени\w*)\s+(?:банковск\w*\s+)?кредит(?:а|ом)\b|"
        r"(?:предоставлен|выдан|получен)\w*\s+(?:банковск\w*\s+)?кредит\b)", quote, re.I)
    if credit_use and not NEGATED_GROUND.search(quote[max(0, credit_use.start() - 45):credit_use.start()]):
        categories.add("Кредитный договор")
    if categories == {"Кредитный договор", "Договор займа"}:
        return {"Кредитный договор"}
    if (not categories and creditor and re.search(r"банк\b", creditor, re.I)
            and creditor_value(creditor, quote, quote).value
            and re.search(r"основн\w*\s+(?:долг|задолженн)", quote, re.I) and re.search(r"\bпроцент", quote, re.I)
            and not re.search(r"ст\.?\s*395|чужими\s+денежными|неосновательн|неустойк\w*\s+в\s+процент|"
                              r"аренд|подряд|поставк|оплат\w*\s+услуг|комисси|приобретенн\w*\s+прав|уступк|цессии", quote, re.I)):
        return {"Кредитный договор"}
    return categories


def explicit_ground_category(quote: str, creditor: str | None = None) -> str | None:
    categories = ground_categories(quote, creditor)
    return next(iter(categories)) if len(categories) == 1 else None


def contract_numbers(quote: str) -> dict[str, str]:
    """Return named contract references with a case-insensitive lookup key."""
    pattern = (
        r"(?:\b(?:кредитн\w*\s+)?договор\w*(?:"
        r"\s+о\s+выпуске\s+и\s+обслуживании\s+(?:банковск\w*\s+)?кредитн\w*\s+карт\w*\b"
        r"(?!\s*№?\s*(?:\d{4}[ -]?){3}\d{4}\b)|"
        r"\s+(?:(?:потребительск\w*|целев\w*|жилищн\w*)\s+){0,2}(?:микро)?займ\w*|"
        r"\s+(?:о|на)\s+предоставлени\w*\s+(?:возобновляем\w*\s+)?кредитн\w*\s+лини\w*|"
        r"\s+о\s+предоставлени\w*\s+(?:потребительск\w*\s+)?"
        r"(?:кредит\w*(?:\s*\(\s*займ\w*\s*\))?|(?:микро)?займ\w*))?"
        r"|\bсоглашени\w*\s+о\s+кредитовани\w*|^[-–—])"
        r"(?:\s*:?\s*(?:от\s+\d{1,2}\.\d{1,2}\.\d{4}\s*(?:г\.\s*)?)?№\s*"
        r"|\s+(?=[\w./-]*\d))([\w/-]+(?:\.[\w/-]+)*)"
    )
    return {match[1].casefold(): match[1] for match in re.finditer(pattern, quote.strip(), re.I)
            if not re.fullmatch(r"\d{1,2}\.\d{1,2}\.\d{4}", match[1])}
