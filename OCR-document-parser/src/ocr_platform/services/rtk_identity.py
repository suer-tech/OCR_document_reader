"""Verify the applicant independently of RTK extraction. Never replace the signed name."""
from __future__ import annotations

import asyncio
import re
from itertools import pairwise

from requests.exceptions import RequestException

from ocr_platform.observability import timeline
from ocr_platform.services import field_review
from ocr_platform.services.agent_tools import dadata_party_suggestions
from ocr_platform.services.rtk3_requisites import (
    FEDERAL_TAX_NAME,
    LEGAL_FORMS,
    TAX_OFFICE,
    directory_company_name,
    normalize_creditor,
    private_or_mixed_subject,
    quoted_subject_in_source,
    short_company_query,
    tax_identity,
)
from ocr_platform.services.split_terms import (
    align_value,
    contains_literal,
    literal_pattern,
    repair_terms,
)

CANDIDATE_CONFIDENCE = 0.20
PARTY = r"\b(?:заявитель|кредитор|взыскатель|истец)\b"
ROLE = re.compile(rf"{PARTY}(?:\s*\(\s*{PARTY}\s*\))?", re.I)
NON_APPLICANT = (
    r"(?:должни(?:к|ц)|ответчи|заемщи|поручител|представител|правопредшественник|залогодател|"
    r"созаемщи|цедент|цессионари|третье лицо|заинтересованное лицо|получател|отправител|"
    r"вкладчи|плательщи|контрагент|супруг|руководител|директор|судь[яи]|нотариус|владелец)\w*"
)
EXCLUDED = re.compile(
    r"\b(?:первоначальн|бывш|предыдущ|прежн|исходн|первичн|управляющ)\w*\W*$"
    r"|\b" + NON_APPLICANT + r"\W*$"
)
DETAILS = re.compile(
    r"\b(?:инн|огрн(?:ип)?|кпп|снилс|паспорт\w*|адрес\w*|тел|телефон\w*|моб(?:ильн\w*)?|сот(?:ов\w*)?|бульвар\w*|б-р|набережн\w*|наб|проезд|просп|пр-т|площадь|пл|факс|почта(?!\s+банк)|e-?mail|"
    r"ул|улица|дом(?=\s*№?\s*\d)|квартира|проспект|переулок|пер|шоссе|связной|юрист\w*|сотрудник\w*|исполнител\w*|куратор\w*|контакт\w*|директор\w*|место|прожива\w*|рождени\w*|счет|бик|доверенност\w*)\b"
)
BASIC_DETAILS = re.compile(r"\b(?:кпп|окпо|дата регистрации|дата рождения|год[а]? рождения|г\.\s*р\.|телефон|тел\.|снилс|паспорт)(?!\w)")
ADDRESS = re.compile(r"^[\W\d]*(?:кпп\b[\W\d]*)?(?:юридический |почтовый )?(?:адрес\b|место нахождения\b|россия\b|рф(?=\s*,)|г\.)")

OTHER = re.compile(
    r"\b(?:" + NON_APPLICANT + r"|управляющ(?:ий|его|ему|им|ая(?!\s+компания))|в лице|по доверенности)\b", re.I
)
COMPANY = re.compile(r"^(?:ооо|ао|пао|нао|пко|банк|фгку|фгбу|мку|муп|гуп|фгуп|фку|публичное акционерное общество)\b")
PERSON = re.compile(r"[а-я-]+ [а-я-]+ [а-я-]+")
_HEADER_PERSON = re.compile(r"[а-я]+(?:-[а-я]+)*(?: [а-я]+(?:-[а-я]+)*){1,3}")
_NAME_END = re.compile(r"^\s*(?:$|[,;:]|\b(?:инн|огрнип|адрес|дело|дата|место|телефон)\b)")
# The record ends at another subject. Only accept numbers next to a label.
REQUISITES = re.compile(r"\b(инн(?:\s*/\s*кпп)?|огрнип|огрн)[\W_]*(?:n[\W_]*)?([0-9]{10,15})(?!\w)")


def _key(value: str) -> str:
    value = " ".join(value.lower().replace("ё", "е").split())
    for pattern, short in LEGAL_FORMS:
        value = re.sub(pattern, short.lower(), value)
    value = re.sub(r"\bиндивидуальный предприниматель\b", "ип", value)
    return re.sub(r'[«»"“”„]', "", value).strip()


def _mixed_name(name: str) -> bool:
    # A conjunction within a single quoted brand is part of the name.
    value = re.sub(r"\bг\.", "город", name.lower())
    if re.fullmatch(r'[^«»"“”„]{1,60}[«"“„][^«»"“”„]+[»"”]', value):
        value = re.sub(r'([«"“„][^«»"“”„]*)\bи\b(?=[^«»"“”„]*[»"”]$)', r"\1&", value)
    return private_or_mixed_subject(value)


def _same_name(expected: str, actual: str, personal: bool) -> bool:
    if personal:
        return expected.removeprefix("ип ") == actual.removeprefix("ип ")
    return expected == actual or bool(tax_identity(expected) and tax_identity(expected) == tax_identity(actual))


_STREET_LINE = re.compile(
    r"(?im)^[ \t]*(?=(?:проспект|улица|переулок|бульвар|шоссе|набережная)[ \t]+"
    r"[^\n]{1,65}\b(?:д\.|дом)\s*\d)"
)
_LOOKALIKES = str.maketrans("aceopxyABCEHKMOPTXY", "асеорхуАВСЕНКМОРТХУ")
_WRAPPED_BRAND = re.compile(
    r'[«“"]([а-яёa-z]{3,30}-?)[ \t]*\r?\n[ \t]*([а-яёa-z]{3,30})[»”"](?=[ \t]*\r?\nадрес )', re.IGNORECASE
)


def _header_key(source: str, name: str, text: str) -> str:
    # Mark address lines before _key flattens the header. A street word inside
    # a company name is not a boundary by itself.
    source = _STREET_LINE.sub("адрес ", source)
    if not re.fullmatch(r"(?:пао|ао|ооо) [а-я]{3,30}-?[а-я]{3,30}", name) or not _WRAPPED_BRAND.search(source):
        return _key(source)
    # Require independent support in the request, not just another party's
    # details. Never fuzzy-match people or identifiers.
    # Keep a closing quote as a name boundary even when followed by a new
    # paragraph, which _key would otherwise merge into the previous line.
    body = _key(re.sub(r'[»”"](?=[ \t]*\r?\n)', ".", text[:10000]))
    subject = re.escape(name)
    if not (re.search(rf"(?<![\w-]){subject}\s+просит\b", body)
            or re.search(rf"\bвключить\b.{{0,120}}\bтребован\w*\s+{subject}"
                         r"(?=$|[.,;:(]|\s+(?:в|на|по|о|к|из|от|за|для|инн|огрн)\b)", body)):
        return _key(source)
    brand = name.split()[1]

    def restore(match: re.Match) -> str:
        word = "".join(match.groups()).translate(_LOOKALIKES).lower().replace("ё", "е")
        return brand if word == brand else match[0]

    return _key(_WRAPPED_BRAND.sub(restore, source))


def _records(text: str, name: str, *, suffix: bool = False) -> list[str]:
    """Only keep occurrences in the applicant header, never another party's details."""
    company = suffix or COMPANY.match(name)
    source = repair_terms(text[:10000])
    # "От" is a role only at the start of a header line. Never treat
    # references such as "договор от 01.01.2020" as a new applicant.
    source = re.sub(r"(?im)^[ \t]*от\b[ \t]*[:–—-]?[ \t]*(?=[а-яё])", "Кредитор: ", source, count=1)
    title = re.search(r"(?im)^[ \t]*заявление\b", source)
    if title and ROLE.search(source[:title.start()]):
        source = source[:title.start()]
    header = align_value(_header_key(source, name, text), name)
    # OCR may separate groups of digits inside a labelled identifier.
    header = re.sub(r"(?<!\d)[0-9](?:\s*[0-9]){9,14}(?!\s*\d)",
                    lambda m: re.sub(r"\s+", "", m[0]), header)
    if re.search(r"\b(?:заявители|кредиторы|истцы|взыскатели)\s*(?:\([^)]{1,40}\)\s*)?[:—–-]", header):
        return []
    matches = list(ROLE.finditer(header))
    labels = []
    for m in matches:
        if EXCLUDED.search(header[:m.start()]):
            continue
        after = header[m.end():].lstrip()
        if not after or re.match(r"(?:просит|считает|обратил\w*|указывает|является|был|и|в|по)\b", after):
            continue
        # In prose "Заявитель направил должнику требование" is not a label.
        person = re.match(r"(?:ип )?[а-я-]+ [а-я-]+ [а-я-]+(?:вич|вна|ична)\b", after)
        if (after[0] in ":–—-" or COMPANY.match(after) or person or tax_identity(after)
                or re.match(re.escape(name) + r"(?![\w-])", after)):
            labels.append(m)
    applicants = [m for m in labels if "заявитель" in m[0]]
    explicit = applicants or labels
    # Account for every labelled applicant, including names with a common prefix.
    seen = set()
    records = []
    offset = 0
    for match in re.finditer(r"(?<![\w-])" + re.escape(name) + r"(?![\w-])", header):
        before = header[:match.start()]
        role = None
        if matches:
            while offset < len(matches) and matches[offset].end() <= match.start():
                offset += 1
            if not offset:
                # A company letterhead can precede a later mention of the role.
                if explicit or before.strip() or matches[0].start() < 200 or not company:
                    continue
            else:
                role = matches[offset - 1]
                if role not in labels:
                    continue
                prefix = before[role.end():]
                if len(prefix) > 80 or re.search(r"\w", prefix):
                    continue
        elif before.strip():
            continue
        tail = header[match.end():]
        tail = OTHER.split(ROLE.split(tail, maxsplit=1)[0], maxsplit=1)[0]
        if company and re.match(r"[./–—-]\w", tail):
            continue
        if company and re.match(r"[\s./–—-]+[\w№]", tail):
            if not ADDRESS.match(tail) and not re.match(r"\s+(?:инн|кпп|огрн|окпо|дата регистрации|место|тел(?:ефон)?|факс|e-?mail|электронная почта|дело)\b", tail):
                continue
        # A second subject may follow the first applicant's requisites
        # under a single label. Do not select either one from a list.
        for join in re.finditer(r"\b(?:и|или|либо|совместно с|а также)\s+|[,;]\s*", tail):
            rest = tail[join.end():]
            if (COMPANY.match(rest) or re.match(r"(?:ип\b|[а-я-]+ [а-я-]+ [а-я-]+(?:вич|вна|ична)\b)", rest)):
                if join[0][0].isalpha() or REQUISITES.search(tail[:join.start()]):
                    return []
        records.append(tail)
        if role:
            seen.add(role)
    return records if set(explicit) <= seen else []


def _numbers(records: list[str], personal: bool) -> tuple[set[str], set[str]]:
    inns, ogrns = set(), set()
    for tail in records:
        # Do not silently drop a conflicting label after unfamiliar text.
        labelled = list(REQUISITES.finditer(tail))
        # One label can introduce a list. A nine-digit KPP cannot be an INN.
        for label in labelled:
            for token in re.finditer(r"\w+", tail[label.end():]):
                value = token[0]
                if value in {"и", "или", "либо", "кпп"} or re.fullmatch(r"[0-9]{9}", value):
                    continue
                if not re.fullmatch(r"[0-9]{10,15}", value):
                    break
                if value != label[2]:
                    values = {label[2], value}
                    return (values, ogrns) if label[1].startswith("инн") else (inns, values)
        for kind, numbers in (("инн", inns), ("огрн", ogrns)):
            values = {m[2] for m in labelled if m[1].startswith(kind)}
            if len(numbers | values) > 1:
                numbers.update(values)
                return inns, ogrns
        last = 0
        after_ogrn = False
        for match in labelled:
            # Reject an intervening name or role, even on the same line.
            gap = re.sub(r"\b(?:тел(?:ефон)?\.?|факс)\s*[:–-]?\s*[\d()+ -]+", "", tail[last:match.start()])
            gap = BASIC_DETAILS.sub("", gap)
            if after_ogrn and match[1].startswith("инн"):
                # A bank routing code (possibly truncated by OCR) is neither
                # an owner change nor an identifier to use for the lookup.
                gap = re.sub(r"\bбик\s*[:№]?\s*\d{8,9}\b", "", gap)
            gap = re.sub(r"\b(?:e-?mail|электронная почта)\s*[:–-]?\s*[\w.+-]+@[\w.-]+", "", gap)
            if re.search(r"[а-яa-z]", gap) and (
                not ADDRESS.match(gap)
                or re.search(r"\b[а-я]\.\s*[а-я]\.|[а-я]+:\s*[а-я]+(?![а-я])", re.sub(r"\bадрес:", "", gap))
                or re.search(r"\b(?:ооо|ао|пао|нао|ип|пко|банк|ифнс|[а-я]+(?:вич|вна|ична))\b", gap)
            ):
                break
            label, digits = match.groups()
            after_ogrn = not personal and label == "огрн" and len(digits) == 13
            last = match.end()
            if label.startswith("инн") and len(digits) == (12 if personal else 10):
                inns.add(digits)
            if label == ("огрнип" if personal else "огрн") and len(digits) == (15 if personal else 13):
                ogrns.add(digits)
    return inns, ogrns


def _registry(query: str, by_inn: bool) -> list[dict] | None:
    try:
        return dadata_party_suggestions(query, by_inn=by_inn)
    except (RequestException, ValueError):
        return None


def _candidates(rows: list[dict], key: str, personal: bool, ogrns: set[str], *,
                active_only: bool = False) -> tuple[set[str], set[str], set[str]]:
    found, matched, registrations = set(), set(), set()
    for row in rows:
        data = row.get("data")
        if not isinstance(data, dict):
            continue
        inn = data.get("inn")
        if not isinstance(inn, str) or not re.fullmatch(r"[0-9]{12}" if personal else r"[0-9]{10}", inn):
            continue
        found.add(inn)
        if data.get("type") != ("INDIVIDUAL" if personal else "LEGAL"):
            continue
        names = data.get("name")
        names = names if isinstance(names, dict) else {}
        aliases = (row.get("value"), names.get("full_with_opf"), names.get("short_with_opf"))
        if not any(_same_name(key, _key(directory_company_name(n)), personal) for n in aliases if isinstance(n, str)):
            continue
        if ogrns and (not isinstance(data.get("ogrn"), str) or data["ogrn"] not in ogrns):
            continue
        if not personal and data.get("branch_type") != "MAIN":
            continue
        if active_only:
            state = data.get("state")
            status = state.get("status") if isinstance(state, dict) else None
            if status == "LIQUIDATED":
                continue
            if status != "ACTIVE":
                # A namesake with unknown status cannot be ruled out.
                return found, set(), set()
        matched.add(inn)
        if isinstance(data.get("ogrn"), str) and data["ogrn"]:
            registrations.add(data["ogrn"])
    return found, matched, registrations


def _reset(field: dict) -> None:
    retries = field.get("empty_field_retries")
    field.clear()
    if retries is not None:
        field["empty_field_retries"] = retries


def _review(field: dict, reason: str, candidate: str | None = None) -> None:
    _reset(field)
    field.update(value=candidate, confidence=CANDIDATE_CONFIDENCE if candidate else 0.0,
                 source="rtk_unverified" if candidate else "rtk_missing",
                 reasoning=reason, validation_issue=reason)


def _principal(text: str, name: str) -> str:
    parts = re.split(r"\s+в\s+лице\s+", name, flags=re.IGNORECASE)
    if (len(parts) != 2 or not COMPANY.match(_key(parts[0]))
            or not re.fullmatch(r'[^«»"“”„]{1,60}[«"“„][^«»"“”„]+[»"”]', parts[0])):
        return name
    # Require the full heading, including the representative. Only the
    # principal may be used for a lookup. OTHER terminates its requisites.
    if (re.search(r"\b(?:банка|филиала|отделения)\b", parts[1], re.IGNORECASE)
            and not re.search(r"\b(?:и|или|либо|совместно с)\b|[,;]", parts[1], re.IGNORECASE)
            and _records(text, _key(name))):
        return parts[0]
    return name


async def _resolve_inn(name, records, inns, value, personal, config):
    from ocr_platform.services import ambiguity_jev as jev

    size = 12 if personal else 10
    if not isinstance(value, str) or value not in inns or any(len(n) != size for n in inns):
        return False
    # Keep both labels and corrections, without unrelated contact details.
    spans = []
    for record in records:
        labels = list(REQUISITES.finditer(record))
        if not labels:
            continue
        if any(m[1].startswith("огрн") for m in labels):
            return False  # _numbers can stop at the first conflict, before checking the OGRN.
        # Conflict detection in _numbers returns early. Check ownership before
        # trimming the prefix, otherwise a neighbouring party can be lost.
        if _numbers([record[:labels[0].end()]], personal)[0] != {labels[0][2]}:
            return False
        # Only pass correction language and requisites, never adjacent contacts.
        start = labels[0].start()
        for left, right in pairwise(labels):
            gap = record[left.end():right.start()]
            if re.sub(r"\b(?:исправленн\w*|верн\w*|правильн\w*|уточн\w*|ошибочн\w*|вместо|или|и)\b"
                      r"|[\s,;:.()–—-]", "", gap, flags=re.IGNORECASE):
                return False
        spans.append(_key(name) + " " + record[start:labels[-1].end()].strip())
    quote = "\n".join(spans)
    if {m[2] for m in REQUISITES.finditer(quote)} != inns:
        return False
    item = jev.Candidate("creditor_inn", value, quote, name)
    return bool(await jev.verify("rtk", config, {"creditor_inn": item}))


def safe_directory_name(name: str) -> bool:
    """A positive model verdict never authorizes sending contact details."""
    if not isinstance(name, str) or len(name) > 200 or len(name.strip().splitlines()) != 1:
        return False
    key = _key(name)
    if re.search(r"\s(?:ооо|нао|ао|пао|ип|фгку|фгбу)\s", key):
        return False
    return bool(3 <= len(key) <= 200 and not (
        OTHER.search(key) or ROLE.search(key) or DETAILS.search(key)
        or re.search(r"\b(?:менеджер|специалист|секретарь|подписант|горячая линия|микрорайон|мкр|корпус|строение|доверенное лицо|для связи|связаться|мессенджер|telegram|телеграмм?|whatsapp|ватсап|viber|вайбер|тг|tg|логин|никнейм|сайт|www)\b", key)
        or re.search(r"[@+:;/_\\]|\d{2}[- ]\d{2,3}\b", name) or sum(c.isdigit() for c in name) > 3
    ))


def _safe_subject(name: str, key: str, personal: bool) -> bool:
    return safe_directory_name(name) and (bool(PERSON.fullmatch(key.removeprefix("ип "))) if personal else not _mixed_name(name))


def _confirmed_subject(name: str) -> str | None:
    """Derive a single directory query without changing the confirmed model value."""
    if not isinstance(name, str) or len(name) > 200:
        return None
    office = re.fullmatch(rf"{FEDERAL_TAX_NAME}\s+в\s+лице\s+({TAX_OFFICE})", name.strip(), re.IGNORECASE)
    if office and re.search(r"\bпо\s+", office[1], re.IGNORECASE):
        return re.sub(r"^МИФНС\b", "Межрайонная ИФНС", office[1], flags=re.IGNORECASE)
    if re.fullmatch(r'(?:ООО|АО|ПАО|НАО)\s+["«]ПКО\s+["«][^"«»\n]+["»]{1,2}', name.strip(), re.IGNORECASE):
        clean = normalize_creditor(name)
        if _key(clean) == _key(name):
            return clean
    return None


def _header_conflict(text: str, key: str, inn: str, registrations: set[str], *, tax: bool) -> bool:
    """Detect contrary requisites even if a heading has no role or uses a different abbreviation."""
    header = re.split(r"(?im)^\s*заявление\b", text[:10000].replace("**", ""), maxsplit=1)[0]
    header = repair_terms(header)
    if not tax:
        header = _key(header)
    pattern = TAX_OFFICE if tax else rf"(?<![\w-]){re.escape(key)}(?![\w-])"
    for subject in re.finditer(pattern, header, re.IGNORECASE):
        if not _same_name(key, _key(subject[0]), False):
            continue
        tail = re.sub(rf"\(\s*(?:далее\s*[-–—:]?\s*)?{PARTY}\s*\)", " ", _key(header[subject.end():]))
        tail = OTHER.split(ROLE.split(tail, maxsplit=1)[0], maxsplit=1)[0]
        tail = re.sub(r"(?<!\d)[0-9](?:\s*[0-9]){9,14}(?!\s*\d)",
                      lambda m: re.sub(r"\s+", "", m[0]), tail)
        # A label after free text can contradict the directory even if the
        # intervening text prevents using the number for a positive match.
        for label, value in REQUISITES.findall(tail):
            if (value != inn if label.startswith("инн") else value not in registrations):
                return True
    return False


def _pko_registrations(text: str, name: str) -> set[str]:
    """Bind the printed OGRN to this exact corporate letterhead, not another party."""
    header = re.split(r"(?im)^\s*заявление\b", text[:10000].replace("**", ""), maxsplit=1)[0]
    pattern = (
        rf"^(?:(?:заявитель-кредитор|кредитор|заявитель):\s*)?{re.escape(name)}\s+"
        r"(?:\(в порядке правопреемства по договору уступки права требования\)\s+)?"
        r"(?:(?:юридический адрес:\s*)?(\d{6},[^\n;]{1,180})[;\n]\s*)?"
        r"ОГРН\s*:?\s*(\d{13})\b"
    )
    records = [
        f"адрес {_key(match[1] or '')} огрн {match[2]}"
        for match in re.finditer(pattern, header, re.IGNORECASE | re.MULTILINE)
        if not OTHER.search(match[0]) and not ROLE.search(match[1] or "")
    ]
    return _numbers(records, personal=False)[1]


async def verify_creditor(text: str, fields: dict, *, verification: dict | None = None) -> None:
    creditor = fields.setdefault("creditor", {})
    name = creditor.get("value")
    if isinstance(name, str) and len(name) <= 200:
        name = _principal(text, name)
    key = _key(name) if isinstance(name, str) else ""
    # Keep the printed order for header boundaries and conflicting requisites.
    query = directory_company_name(name) if isinstance(name, str) else name
    suffix = query != name
    personal = not (suffix or COMPANY.match(key) or tax_identity(key))
    records = _records(text, key, suffix=suffix) if 3 <= len(key) <= 200 else []
    inn_field = fields.setdefault("creditor_inn", {})
    # Send only a single name. Reject extra parties, identifiers and contact
    # details even when the model includes them verbatim from the document.
    safe_name = _safe_subject(" ".join(query.split()) if records else query, key, personal)
    # A complete two- or four-part name is evidence in its own right. Do not
    # relax the separate constraints on transmitting names to the directory.
    printed_name = (records and personal and not safe_name and _HEADER_PERSON.fullmatch(key.removeprefix("ип "))
                    and safe_directory_name(name) and not re.search(r"\b(?:и|или|либо|совместно с)\b", key)
                    and all(_NAME_END.match(record) for record in records))
    normalized = False
    if not records or not (safe_name or printed_name):
        reason = "Кредитор не подтверждён в шапке заявления. Требуется сверка."
        review = field_review.current.get()
        if not review or "creditor" not in review.proposals:
            _review(creditor, reason)
            _review(inn_field, "Нельзя подтвердить ИНН без установленного кредитора.")
            return
        review.text = text
        review.reject("creditor", *review.proposals["creditor"], reason)
        if await review.unconfirmed("creditor"):
            _review(inn_field, "Нельзя подтвердить ИНН без установленного кредитора.")
            return
        # Confirmation of the applicant does not authorize forwarding a mixed block.
        if not safe_name:
            subject = _confirmed_subject(name)
            if not subject or not _safe_subject(subject, _key(subject), False):
                _review(inn_field, "Нельзя отделить наименование кредитора от иных данных для поиска.")
                return
            name, key, personal = subject, _key(subject), False
            query = subject
            normalized = True
    if not normalized and name != creditor.get("value"):
        creditor.update(value=name, reasoning="В шапке указан доверитель. Реквизиты представителя исключены.")
    inns, ogrns = _numbers(records, personal)
    if normalized and COMPANY.match(key):
        ogrns.update(_pko_registrations(text, creditor["value"]))
    resolved = False
    if len(inns) > 1 and not ogrns and verification:
        resolved = await _resolve_inn(name, records, inns, inn_field.get("value"), personal, verification)
    if (len(inns) > 1 and not resolved) or len(ogrns) > 1:
        _review(inn_field, "В заявлении противоречивые реквизиты кредитора.")
        return
    printed = inn_field["value"] if resolved else next(iter(inns), None)
    if printed_name and not printed:
        _review(inn_field, "Имя указано в шапке. Для сверки ИНН недостаточно реквизитов.")
        return
    # Search by the document name if no labelled INN was found. Results are
    # candidates only. A matching personal name cannot prove identity.
    directory_key = _key(query)
    if not printed and not personal and not COMPANY.match(directory_key) and not re.fullmatch(TAX_OFFICE, name, re.I):
        _review(inn_field, "Не удалось выделить полное название налогового органа для поиска.")
        return
    if not printed and COMPANY.match(directory_key):
        # Without a number, only transmit short corporate names or an explicitly
        # quoted business name. A free-form header may include another person.
        quoted = re.fullmatch(r'[^«»"“”„]{1,25}[«"“„][^«»"“”„]+[»"”]', query.strip())
        one_line = any(re.search(r"(?<![\w-])" + literal_pattern(key) + r"(?![\w-])", _key(line))
                       for line in text[:10000].splitlines())
        quoted_in_document = quoted and contains_literal(text[:10000].casefold(), name.casefold())
        # A confirmed single name can differ from its OCR spelling.
        if ((suffix and not quoted_subject_in_source(name, text[:10000]))
                or (records and not one_line and not quoted_in_document) or re.search(r"\b(?:г|д|кв)\.", key)
                or (not quoted and len(key.split()) > 3)):
            _review(inn_field, "Нельзя отделить наименование организации от иных данных для поиска.")
            return
    by_name = not printed
    fragments = set()
    if by_name and not personal:
        fragments = {value for record in records for value in re.findall(r"\bинн\W*([0-9]{9})\b", record)}
    regional_tax = bool((by_name or normalized) and re.fullmatch(TAX_OFFICE, name.strip(), re.IGNORECASE)
                        and re.search(r"\bпо\s+", name, re.IGNORECASE))
    strict_lookup = normalized or regional_tax or suffix
    recovered = False
    tax_verified = False
    with timeline.stage("directory_search", private={"by_name": by_name}):
        rows = await asyncio.to_thread(_registry, printed or " ".join(query.split()), bool(printed))
        short_query = short_company_query(query) if rows == [] and by_name and not personal else None
        if short_query:
            rows = await asyncio.to_thread(_registry, short_query, False)
        # A regional office may share its exact name with a liquidated predecessor.
        found, matched, registrations = _candidates(rows or [], directory_key, personal, ogrns, active_only=regional_tax)
        candidate = printed
        if printed and strict_lookup and (
            matched != {printed} or found != matched or len(registrations) > 1
            or _header_conflict(text, key, printed, registrations, tax=regional_tax)
        ):
            matched.clear()
        if not printed:
            # A shortened query can return unrelated namesakes. Never use a weak match here.
            choices = matched if short_query or strict_lookup else matched or found
            if len(choices) == 1:
                candidate = next(iter(choices))
            if candidate:
                # Check the proposed number even for a weak name match. The
                # reverse lookup cannot by itself prove a person's identity.
                rows = await asyncio.to_thread(_registry, candidate, True)
                reverse_found, verified, reverse_ids = _candidates(
                    rows or [], directory_key, personal, ogrns, active_only=regional_tax,
                )
                # Require the same unique legal entity in both directions.
                # Intersection alone would hide an ambiguous reverse lookup.
                unique = matched == verified == reverse_found == {candidate}
                recovered = (len(fragments) == 1 or normalized) and len(ogrns) == 1 and unique
                matched &= verified
                if strict_lookup:
                    ids = registrations | reverse_ids
                    unique = unique and len(ids) <= 1 and not _header_conflict(text, key, candidate, ids, tax=regional_tax)
                    tax_verified = regional_tax and unique
                if strict_lookup and not unique:
                    candidate = None
        timeline.event("directory_results", private={"count": len(found), "matching": len(matched)})
    if resolved and candidate not in matched:
        _review(inn_field, "Спорный ИНН не подтверждён реестром для указанного кредитора.")
    elif not candidate:
        _review(inn_field, "Нет однозначного ИНН кредитора. Нужна ручная сверка.")
    elif fragments and not recovered:
        _review(inn_field, "Неполный ИНН в шапке. Не удалось однозначно сверить название и ОГРН в обоих запросах.")
    elif by_name and not recovered and re.search(r"(?<![0-9])" + r"\s*".join(candidate) + r"(?![0-9])", text):
        _review(inn_field, "Найденный номер встречается вне подтверждённых реквизитов кредитора.")
    elif any((m[2] != candidate and not resolved if m[1].startswith("инн") else m[2] not in ogrns)
             for record in records for m in REQUISITES.finditer(record)):
        _review(inn_field, "Номер в шапке не удалось однозначно связать с кредитором. Сверьте вручную.", candidate)
    elif candidate not in matched:
        _review(inn_field, "ИНН не подтверждён реестром для указанного кредитора. Сверьте вручную.", candidate)
    elif personal and not printed and not ogrns:
        _review(inn_field, "Кандидат найден только по ФИО. ОГРНИП или ИНН в заявлении не подтверждены.", candidate)
    elif not printed and not ogrns and not tax_verified:
        _review(inn_field, "Номер найден только по наименованию. Сверьте реквизиты организации вручную.", candidate)
    else:
        _reset(inn_field)
        reason = ("ИНН восстановлен по названию и ОГРН кредитора и подтверждён обратным запросом DaData."
                  if recovered else "Реквизиты кредитора сверены с записью DaData по ИНН.")
        if tax_verified:
            reason = "Единственный действующий налоговый орган подтверждён по названию и обратным запросом DaData по ИНН."
        inn_field.update(value=candidate, confidence=0.95, source="rtk_registry_verified",
                         reasoning=reason)
