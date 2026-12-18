"""Matching views for PDF text with stray spaces in Russian document labels."""
from __future__ import annotations

import re

# Whole terms only. Never join arbitrary words, identifiers, table cells or lines.
_TERMS = frozenset("""
заявитель заявителя заявителем заявители кредитор кредитора кредиторы кредиторов кредитору
взыскатель взыскатели истец истцы должник должника должнику должником должница должницы
ответчик представитель представителя поручитель заемщик заёмщик залогодатель супруг супруга
финансовый финансового финансовым финансовому арбитражный арбитражного арбитражному
управляющий управляющего управляющим управляющему управляющая управляющей
дело дела делу деле судья судьи гражданин гражданина гражданки гражданка
инн огрн огрнип кпп снилс идентификационный налогоплательщика
паспорт паспорта выдан выдачи подразделения рождения регистрации адрес корреспонденции
заявление заявления заявлением заявлению требование требования требованию требований
рассмотрев рассмотрел определение определения решение решения определил решил установил
подано подал подала обратился обратилась обратилось направлено направил направила направило
поступил поступила поступило получено получена зарегистрировано входящий
представить предоставить направить предложить возражения возражений пояснения отзыв отзыва
наличии необходимости случае вправе заседание заседания заседании назначить назначено
завершить завершена завершено завершении завершения освобождение освободить обязательств
процедура процедуры процедуру реализации реализация реализацию имущества реструктуризация
реструктуризации реструктуризацию долгов банкротстве банкротом утвердить утвержден утверждён
включить реестр реестра очередь очереди договор договора договору размер размере сумма суммы
основной основного задолженность задолженности проценты процентов неустойка неустойки
госпошлина госпошлины пошлина пошлины залогом обеспеченное обеспеченных
отчет отчёт отчета отчёта платежи платежей обязательства оплачено уплачено погашено
оценщика стоимость цена остаток включено признано отсутствует отсутствуют
января февраля марта апреля мая июня июля августа сентября октября ноября декабря
""".split())  # noqa: SIM905 - keep terms grouped by purpose.
_ADDRESS = frozenset("""
область республика город поселок посёлок деревня улица переулок проспект набережная
бульвар площадь шоссе проезд корпус строение квартира помещение комната
""".split())  # noqa: SIM905 - address labels only.
_SPACE = r"[ \u00a0\u202f]"
_GAP = re.compile(_SPACE + "+")


def _pattern(terms: frozenset[str]) -> re.Pattern:
    # Prefer a complete short word over swallowing the next conjunction or initial.
    choices = ((_SPACE + "*").join(word) for word in sorted(terms))
    return re.compile(r"\b(?:" + "|".join(choices) + r")\b", re.IGNORECASE)


_LABEL = _pattern(_TERMS)
_LOCATION = _pattern(_ADDRESS)


def repair_terms(text: str, *, removed: list[int] | None = None, address: bool = False) -> str:
    """Keep spelling and case. Optional gap positions refer to the matching view."""
    def join(match: re.Match) -> str:
        word = match[0]
        if removed is not None:
            for gap in _GAP.finditer(word):
                removed.extend([match.start() + gap.start() - len(removed)] * len(gap[0]))
        return _GAP.sub("", word)

    return (_LOCATION if address else _LABEL).sub(join, text)


def literal_pattern(quote: str) -> str:
    """Allow extra horizontal OCR gaps *inside* a supplied token only.

    Spaces between quoted words remain mandatory. Never flatten the document
    before locating a match: callers need original spans and cell boundaries.
    """
    def token_pattern(token: str) -> str:
        return "".join((_SPACE + "*" if i and c.isalnum() and token[i-1].isalnum() else "")
                       + re.escape(c) for i, c in enumerate(token))

    return r"\s+".join(token_pattern(word) for word in repair_terms(quote).split())


def contains_literal(source: str, quote: str) -> bool:
    """Keep the exact fast path, including the caller's case sensitivity."""
    return bool(quote.strip()) and (quote in source or re.search(literal_pattern(quote), source) is not None)


def align_value(source: str, value: str) -> str:
    """For secondary parsers only. Remove gaps supported by a complete proposed value."""
    if not value.strip():
        return source
    pattern = r"(?<![\w-])" + literal_pattern(value) + r"(?![\w-])"
    return re.sub(pattern, lambda _: value, source, flags=re.IGNORECASE)


_DATE = re.compile(
    rf"(?<!\d)\d(?:{_SPACE}*\d)?[./-]\d(?:{_SPACE}*\d)?[./-]\d(?:{_SPACE}*\d){{3}}(?!\d)"
)


def repair_dates(text: str) -> str:
    """Only join groups inside a complete day/month/year pattern."""
    return _DATE.sub(lambda m: _GAP.sub("", m[0]), text)
