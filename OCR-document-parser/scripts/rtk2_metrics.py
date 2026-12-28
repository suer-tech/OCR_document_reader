"""Compare extracted RTK2 names with manual labels, without changing either value."""


def creditor_matches(value: str | None, confirmed: str | None) -> tuple[bool, bool]:
    """Return exact and case-insensitive matches. Missing names are never a hit."""
    if not value or not confirmed:
        return False, False
    return value == confirmed, value.casefold() == confirmed.casefold()
