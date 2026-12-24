"""The same RTK3 checks run before storage, in webhooks and in GET results."""
from __future__ import annotations

import re
from decimal import Decimal

from ocr_platform.api.schemas import ValidationIssue
from ocr_platform.services.rtk3_evidence import (
    GROUNDS, PLEDGE_STATUSES, QUEUES, VERSION, amount_supported, date_value, is_duty_only,
    joint_component_sum, money, normalize_case, quoted, row_pledges, rtk3_money,
)


def is_v2(fields: dict) -> bool:
    return any(name != "kad_publication_date" and isinstance(info, dict) and info.get("source") == VERSION
               for name, info in fields.items())


def _joint_total(fields: dict, rows: list) -> bool:
    """Only the verified document route permits empty per-contract amounts."""
    total = fields.get("total_claimed_amount")
    if not isinstance(total, dict) or total.get("extraction_route") not in ("document_included_total", "document_components"):
        return False
    route = total["extraction_route"]
    evidence = fields["claims"].get("evidence")
    proof = evidence.get(route) if isinstance(evidence, dict) else None
    amounts = ("principal_debt", "financial_sanctions", "pau_only_amount", "claimed_amount", "total_amount")
    individual = evidence.get("individual_contracts") if isinstance(evidence, dict) else None
    if individual is not None:
        if (not isinstance(individual, list) or not 0 < len(individual) < len(rows)
                or not all(isinstance(row, dict) for row in rows) or not money(total.get("value"))):
            return False
        priced = [row for row in rows if row.get("contract_number") in individual]
        if (len(priced) != len(individual) or any(money(row.get(k)) is None for row in priced for k in amounts)
                or sum(money(row["claimed_amount"]) for row in priced) >= money(total["value"])):
            return False
    return bool(isinstance(proof, dict) and isinstance(proof.get("quote"), str)
                and isinstance(total.get("reasoning"), str) and quoted(proof["quote"], total["reasoning"])
                and money(total.get("value"))
                and (money(total["value"]) == joint_component_sum(proof["quote"]) if route == "document_components"
                     else proof.get("scope") in ("with_duty", "without_duty")
                     and money(total["value"]) == rtk3_money(proof.get("amount"))
                     and isinstance(proof.get("amount"), str) and amount_supported(proof["amount"], proof["quote"]))
                and len(rows) > 1 and all(isinstance(row, dict) and isinstance(row.get("contract_number"), str)
                                          and row["contract_number"].strip() and row.get("priority_queue") in QUEUES
                                          and (row["contract_number"] in (individual or [])
                                               or all(k in row and row[k] is None for k in amounts)) for row in rows)
                and len({row["contract_number"].casefold() for row in rows}) == len(rows)
                and len({row["priority_queue"] for row in rows}) == 1)


def rtk3_issues(fields: dict) -> list[ValidationIssue]:
    issues = []
    modern = is_v2(fields)

    def add(field, message):
        issues.append(ValidationIssue(code="rtk3_requires_review", field_name=field,
                                      message=message, severity="error"))

    def value(name):
        info = fields.get(name)
        return info.get("value") if isinstance(info, dict) else None

    if modern:
        required = ["document_case_number", "case_number", "debtor_inn", "creditor", "creditor_inn",
                    "inclusion_date", "claims"]
        for name in required:
            info = fields.get(name) or {}
            if (value(name) in (None, "", []) and not info.get("external_data_required")
                    and not info.get("validation_issue")):
                add(name, f"Не установлено обязательное значение РТК3: {name}.")
        for name in ["debtor_inn", "creditor_inn"]:
            if value(name) is None and fields.get(name, {}).get("external_data_required"):
                issues.append(ValidationIssue(
                    code="rtk3_external_data_required", field_name=name, severity="warning",
                    message=f"Поле {name} требует проверенного внешнего источника; это не подтверждённое значение из документа."))
        for name, info in fields.items():
            if name != "kad_publication_date" and isinstance(info, dict) and info.get("validation_issue"):
                add(name, str(info["validation_issue"]))
        for name in ["debtor_inn", "creditor_inn"]:
            inn = value(name)
            if inn is not None and not (isinstance(inn, str) and re.fullmatch(
                    r"[0-9]{12}" if name == "debtor_inn" else r"(?:[0-9]{10}|[0-9]{12})", inn)):
                add(name, "Некорректный строковый формат ИНН.")
        date = value("inclusion_date")
        if date is not None and (not isinstance(date, str) or date_value(date, date) is None):
            add("inclusion_date", "Некорректная календарная дата.")
        document, case = normalize_case(value("document_case_number"))
        if document and case != value("case_number"):
            add("case_number", "Основное дело не соответствует номеру обособленного спора.")
        if value("document_case_number") and document is None:
            add("document_case_number", "Некорректный номер документа.")
        if value("grounds") is not None and value("grounds") not in GROUNDS:
            add("grounds", "Основание не относится к согласованным категориям.")
    rows = value("claims")
    if not isinstance(rows, list):
        return issues
    individual_pledges = modern and any(isinstance(row, dict) and "pledge_resolution" in row for row in rows)
    joint = modern and _joint_total(fields, rows)
    nets = []
    for i, row in enumerate(rows):
        field = f"claims/{i}"
        if not isinstance(row, dict):
            add(field, "Некорректная строка требований.")
            continue
        names = ["principal_debt", "financial_sanctions", "total_amount"]
        if modern or "pau_only_amount" in row:
            names.append("pau_only_amount")
        parsed = {name: money(row.get(name)) for name in names}
        for name, amount in parsed.items():
            raw = row.get(name)
            if (raw not in (None, "") and amount is None) or (modern and not joint and (
                    not isinstance(raw, str) or re.fullmatch(r"[0-9]+\.[0-9]{2}", raw) is None)):
                add(field, f"Некорректная или неизвестная сумма: {name}.")
        if parsed["principal_debt"] is not None and parsed["financial_sanctions"] is not None:
            net = parsed["principal_debt"] + parsed["financial_sanctions"]
            if modern and money(row.get("claimed_amount")) != net:
                add(field, "claimed_amount не соответствует включённой сумме без пошлины.")
        else:
            net = money(row.get("claimed_amount")) if modern else None
        if net is not None:
            nets.append(net)
            # Confirmed EMU convention: total_amount is the PAU-inclusive total.
            duty, total = parsed.get("pau_only_amount", Decimal(0)), parsed["total_amount"]
            if duty is not None and total is not None and net + duty != total:
                add(field, "Сумма долга, санкций и пошлины не совпадает с итогом строки.")
        if modern and row.get("priority_queue") not in QUEUES and not is_duty_only(row):
            add(field, "Не установлена очередь требования.")
        if modern and not isinstance(row.get("is_salary_or_severance"), bool):
            add(field, "Не установлен признак зарплаты/выходного пособия.")
        if individual_pledges and not is_duty_only(row):
            pledge = row.get("pledge_resolution")
            if pledge not in PLEDGE_STATUSES or row.get("secured_by_pledge") is not (pledge == "yes"):
                add(f"{field}/pledge_resolution", "Не установлен залоговый статус отдельного требования.")
    if modern:
        pledge = value("pledge_resolution")
        if individual_pledges:
            statuses = row_pledges([row for row in rows if isinstance(row, dict)])
            expected = next(iter(statuses)) if len(statuses) == 1 else None
            if pledge != expected or value("secured_by_pledge") is not (expected == "yes" if expected else None):
                add("secured_by_pledge", "Общий залоговый статус не согласуется со строками требований.")
        elif pledge not in PLEDGE_STATUSES or value("secured_by_pledge") is not (pledge == "yes"):
            add("secured_by_pledge", "Не установлен согласованный результат рассмотрения залога.")
        raw_total = value("total_claimed_amount")
        if not isinstance(raw_total, str) or not re.fullmatch(r"[0-9]+\.[0-9]{2}", raw_total):
            add("total_claimed_amount", "Не установлена общая сумма требований без пошлины.")
        elif not joint and (len(nets) != len(rows) or sum(nets, Decimal(0)) != money(raw_total)):
            add("total_claimed_amount", "Общий итог не совпадает с включёнными требованиями без пошлины.")
    return issues
