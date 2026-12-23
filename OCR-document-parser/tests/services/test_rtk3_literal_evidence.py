"""Проверки схемы РТК-3 и обезличенных формулировок из обработанных судебных актов."""

from decimal import Decimal

from test_rtk3_review_regressions import claim

from ocr_platform.orchestration.router import load_profile
from ocr_platform.services import rtk3_regex_jev as service
from ocr_platform.services.rtk3_evidence import (
    _allocation_note,
    compact,
    publication_date_field,
)
from ocr_platform.services.rtk3_gemini_prompts import build_gemini_prompt


def test_ground_prompt_and_compatibility_date_are_scoped():
    schema = service._fallback_schema([], {}, {"grounds_ocr", "kad_publication_date"})
    prompt = build_gemini_prompt(set(schema), full_claims=True)
    assert "fragments" in prompt and "fragments" in schema["grounds_ocr"][0].model_fields
    assert "kad_publication_date" not in schema and "kad_publication_date" not in prompt
    compat = build_gemini_prompt({"kad_publication_date"}, full_claims=False)
    assert "fragments" not in compat and "kad_publication_date всегда равно null" in compat
    assert publication_date_field()["value"] is None


LAW = "Федерального закона от 26.10.2002 №127-ФЗ «О несостоятельности (банкротстве)»"
ACCOUNTING = (
    "учесть отдельно в реестре требований кредиторов, как подлежащие удовлетворению "
    "после погашения основной суммы задолженности и причитающихся процентов."
)


def admitted_contracts(order, references, printed=None, tail=""):
    """Реквизиты, участники и суммы заменены. Сохранены границы цитат каждого ответа."""
    items = []
    for ref in references:
        row = claim(order, None, queue_quote="третью очередь")
        row.update(breakdown_quote=ref, components_complete=False,
                   included_total={"value": None, "quote": ""}, total_scope="unknown")
        items.append(service.ClaimEvidence.model_validate(row))
    reply = {"claims": items, "claims_complete": True, "document_included_total": printed}
    text = "ОПРЕДЕЛИЛ:\n" + order + tail
    fields = service._model_claims(text, load_profile("rtk3"), reply, {})
    rows = fields["claims"]["value"]
    assert all(r["claimed_amount"] is None and r["pau_only_amount"] is None for r in rows)
    return [r["contract_number"] for r in rows], service._joint_award(printed, items, rows, service.AwardSource(text))


def test_three_contracts_overdue_components_and_cost_in_same_quote():
    references = ("№101 от 01.01.2020", "№202 от 02.02.2020", "№303 от 03.03.2020")
    order = (
        "Включить в третью очередь реестра требований кредиторов должника Иванова Ивана Ивановича "
        f"требование ПАО Банк по договорам {references[0]}, {references[1]} и {references[2]} в размере "
        "100 000,10 руб. – просроченный основной долг, 20 000,20 руб. – просроченные проценты, "
        "1 000,30 руб. – просроченные проценты на просроченный основной долг, "
        "500,40 руб. – неустойка за просроченный основной долг, 300,50 руб. – неустойка за просроченные проценты. "
        f"В соответствии с пунктом 3 статьи 137 {LAW.replace('127-ФЗ', '127- ФЗ')} "
        f"требование в части неустоек (штрафов, пеней) и иных финансовых санкций {ACCOUNTING} "
        "Судебные расходы по уплате государственной пошлины в размере 2 000 рублей подлежат отнесению "
        f"на должника и удовлетворению в порядке, предусмотренном пунктом 3 статьи 137 {LAW}."
    )
    numbers, total = admitted_contracts(order, references)
    assert numbers == ["101", "202", "303"]
    assert total == Decimal("121801.50")
    # As in the disputed joint table scenario, an additional table total must
    # not be ignored when the document amount is inferred from shared items.
    _, disputed = admitted_contracts(order, references, tail=" Итого (руб.): 121801,51.")
    assert disputed is None
    act = service.AwardSource(order)
    summary = (
        "Суд включил общие суммы основного долга (100 000,10 руб.), процентов (20 000,20 руб. и 1 000,30 руб.), "
        "неустоек (500,40 руб. и 300,50 руб.) и государственной пошлины (2 000 руб.) "
        f"по трем договорам ({references[0]}, {references[1]} и {references[2]}) "
        "без распределения сумм между договорами и без указания общего напечатанного итога."
    )
    row_note = ("Суд включил общие суммы задолженности и государственной пошлины по трем договорам "
                "без разбивки между ними; общий итог судом не напечатан.")
    assert _allocation_note(summary, None, act, compact(order))
    assert _allocation_note(row_note, None, act, compact(order))


def test_two_contracts_printed_total_and_separate_recovery():
    references = ("№101 от 01.01.2020", "от 02.02.2020 №202-30-40")
    amount = "121 000,00 рублей"
    order = (
        f"Включить требование ПАО Банк по кредитным договорам {', '.join(references)} в сумме {amount}, "
        "из которых: 100 000,00 руб. – основной долг; 20 000,00 руб. – проценты; "
        "700,00 руб. – неустойка за основной долг; 300,00 руб. – неустойка за проценты "
        "в третью очередь реестра требований кредиторов должника Иванова Ивана Ивановича."
    )
    tail = (
        f" В соответствии с пунктом 3 статьи 137 {LAW.replace('№127-ФЗ', '№ 127- ФЗ')} "
        f"требования об установлении штрафных санкций {ACCOUNTING} "
        "Судебные расходы по уплате государственной пошлины в размере 2 000 руб., подлежащие взысканию "
        "с Иванова Ивана Ивановича в пользу ПАО Банк, учитываются в реестре требований кредиторов "
        f"применительно к пункту 3 статьи 137 {LAW.replace('№127-ФЗ', '№ 127-ФЗ')}."
    )
    printed = service.CourtTotal(amount=amount, scope="without_duty", quote=order)
    numbers, total = admitted_contracts(order, references, printed, tail)
    assert numbers == ["101", "202-30-40"]
    assert total == Decimal("121000.00")
