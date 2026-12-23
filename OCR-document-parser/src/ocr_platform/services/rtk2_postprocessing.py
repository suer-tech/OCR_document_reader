from __future__ import annotations

import re

from ocr_platform.services.court_regex_financial_manager_full_name import _nominative
from ocr_platform.services.rtk2_contract import guard_contract

_NO_HEARING = re.compile(r"без\s+проведения\s+судебного\s+заседания", re.IGNORECASE)
_SCHEDULED_HEARING = re.compile(
    r"(?:назначить.{0,80}судебное\s+заседание|"
    r"судебное\s+заседание.{0,80}(?:назначено|состоится)|"
    r"рассмотрение.{0,80}назначить\s+на)",
    re.IGNORECASE | re.DOTALL,
)
_SHORT_NAME = re.compile(r"[А-ЯЁ][А-ЯЁа-яё-]+\s+[А-ЯЁ]\.(?:\s*[А-ЯЁ]\.)?", re.IGNORECASE)
_FULL_NAME = re.compile(r"[А-ЯЁа-яё-]{2,}(?:\s+[А-ЯЁа-яё-]{2,}){2}\b")
_ROLE = r"(?:финансов|арбитражн)ым\s+управляющим"
_SEPARATOR = r"(?:\s*[:–—-]\s*|\s+)"
_MANAGER_ROLE = re.compile(
    rf"\b(?:{_ROLE}(?:\s+должника)?\s+(?:суд(?:ом)?\s+)?"
    r"(?:утвержд[её]н[ао]?|утвердил[аи]?|назначен[ао]?|утвердить|назначить)"
    rf"|(?:утвердить|назначить)\s+{_ROLE}){_SEPARATOR}"
    # The name can precede the role, with optional registration details.
    r"|\b(?:утвердить|назначить|утвержд[её]н[ао]?|назначен[ао]?)\s+"
    rf"(?=(?:{_SHORT_NAME.pattern}|{_FULL_NAME.pattern})(?:\s*\([^)]{{1,250}}\))?\s+{_ROLE}\b)"
    r"|\b(?:утвердить|назначить)\s+на\s+должность\s+(?:финансов|арбитражн)ого\s+управляющего\s+"
    # A direct role label also identifies the manager without an appointment verb.
    r"|\b(?:финансов|арбитражн)ый\s+управляющий"
    rf"{_SEPARATOR}(?=(?-i:[А-ЯЁ][А-ЯЁа-яё-]+\s+[А-ЯЁ]))",
    re.IGNORECASE,
)
_ROLE_CONFLICT = re.compile(
    r"\b(?:бывш|прежн|предыдущ)\w*\s+(?:финансов|арбитражн)\w+\s+управляющ"
    r"|\b(?:просит|просят|просил[аи]?|предлагает|предложил[аи]?|ходатайствует|ходатайство)"
    r"\b[^.;]{0,100}\b(?:утвердить|назначить|об\s+утверждении|о\s+назначении)\b"
    r"|\b(?:освобожд[её]н[аы]?|отстран[её]н[аы]?|освободить|отстранить)\b.{0,120}?"
    r"(?:от\s+исполнения\s+обязанностей|управляющ)"
    r"|\b(?:кандидатур\w*|кандидат|не)\s+(?:утвердить|назначить|(?:финансов|арбитражн)\w+\s+управляющ)",
    re.IGNORECASE,
)


def _guard_manager(text: str, manager: dict) -> None:
    proposal = manager["value"].strip()
    roles = list(_MANAGER_ROLE.finditer(text))
    short_names = [
        match.group() for clause in roles if (match := _SHORT_NAME.match(text, clause.end()))
    ]
    if not short_names and not _SHORT_NAME.fullmatch(proposal):
        return  # Ordinary full names can be inflected in the source.

    # A full appointment and an abbreviated signature can identify the same person.
    # Derive initials only for comparison, never expand them into an output name.
    key = "".join(proposal.split()).casefold()
    short_keys = {"".join(name.split()).casefold() for name in short_names}
    conflict = _ROLE_CONFLICT.search(" ".join(text.split()))
    if not conflict and len(short_names) == len(roles) and short_keys == {key}:
        manager["value"] = re.sub(r"[\r\n\t]+", " ", short_names[0])
        return
    parts = proposal.casefold().split()
    if not conflict and len(parts) == 3:
        surname, given, patronymic = parts
        initials = f"{surname}{given[0]}.{patronymic[0]}."
        # Compare the source in the same case the instruction requires from the model.
        full = " ".join(parts).replace("ё", "е")
        matches = sum(
            _nominative(match.group()).casefold().replace("ё", "е") == full
            for role in roles if (match := _FULL_NAME.match(text, role.end()))
        )
        if matches and short_keys == {initials} and matches + len(short_names) == len(roles):
            return

    # Field review retains the original proposal for an isolated JEV decision.
    manager.update(
        value=None,
        validation_issue="Имя действующего управляющего не подтверждено однозначно.",
    )


def guard_rtk2_results(text: str, fields: dict[str, dict], *, pending_dates: dict | None = None) -> dict[str, dict]:
    """Check scheduled hearings and abbreviated manager names against the ruling."""
    hearing = fields.get("hearing_date")
    if (
        hearing
        and hearing.get("value") is not None
        and _NO_HEARING.search(text)
        and not _SCHEDULED_HEARING.search(text)
    ):
        hearing.update(
            value=None,
            confidence=1.0,
            reasoning=(
                "Документ прямо предусматривает рассмотрение без судебного заседания; "
                "дата заседания не назначена."
            ),
            source="rtk2_no_hearing_guard",
        )

    manager = fields.get("financial_manager_full_name")
    if manager and isinstance(manager.get("value"), str):
        _guard_manager(text, manager)
    return guard_contract(text, fields, pending_dates=pending_dates)
