"""Narrow ambiguous RTK3 evidence to source spans before the ordinary ledger checks."""
from __future__ import annotations

import re
from contextvars import ContextVar
from functools import wraps

from ocr_platform.services import ambiguity_jev as jev
from ocr_platform.services.rtk3_evidence import (
    AMOUNTS,
    AwardSource,
    commission_item,
    compact,
    queue_supported,
    quoted,
    rtk3_money,
)
from ocr_platform.services.rtk3_regex_candidates import queue_candidates
from ocr_platform.services.rtk3_requisites import contract_numbers

# Only disputed components need a second opinion. Keep both rejected and
# accepted answers inside one extraction, including its clarification steps.
_decisions: ContextVar[dict | None] = ContextVar("rtk3_decisions", default=None)
MAX_DECISIONS = 8


def bounded_verification(extract):
    @wraps(extract)
    async def run(*args, **kwargs):
        token = _decisions.set({})
        try:
            return await extract(*args, **kwargs)
        finally:
            _decisions.reset(token)
    return run


async def confirm(field, value, quote, target, config):
    candidate = jev.Candidate(field, value, quote, target)
    cache = _decisions.get()
    if cache is None:
        return field in await jev.verify("rtk3", config, {field: candidate})
    if candidate not in cache:
        if len(cache) >= MAX_DECISIONS or cache.get("unavailable"):
            return False
        answer = await jev.verify("rtk3", config, {field: candidate}, availability=cache)
        cache[candidate] = field in answer
    return cache[candidate]


def _amounts(quote):
    return {n for m in AMOUNTS.finditer(compact(quote)) if (n := rtk3_money(m[0])) is not None}


def _clauses(quote):
    return [s.strip() for s in re.split(r";|\n|,(?!\d)|(?<=\.)\s+(?=[А-Я])", quote) if s.strip()]


def _contract(claim):
    contracts = contract_numbers(claim.decision_quote)
    if len(contracts) > 1:
        scoped = contract_numbers(claim.breakdown_quote)
        if not scoped.keys() <= contracts.keys():
            return ""
        contracts = scoped
    return next(iter(contracts.values())) if len(contracts) == 1 else ""


async def _component(item, contract, text, config):
    amount = rtk3_money(item.amount)
    if not quoted(item.quote, text) or amount is None:
        return item
    amounts = _amounts(item.quote)
    if amount not in amounts or len(amounts) < 2:
        return item
    matches = [part for part in _clauses(item.quote) if _amounts(part) == {amount}]
    if len(matches) != 1:
        return item
    narrowed = item.model_copy(update={"quote": matches[0]})
    if commission_item(narrowed):
        field = "financial_sanctions"
    elif item.kind == "principal" and re.search(r"основн|тело|ссудн", narrowed.quote, re.IGNORECASE):
        field = "principal_debt"
    elif item.kind == "duty" and re.search("пошлин", narrowed.quote, re.IGNORECASE):
        field = "pau_only_amount"
    else:
        return item
    if await confirm(field, item.amount, item.quote, contract, config):
        return narrowed
    # A rejected ambiguous quote must not qualify through a looser label check.
    return item.model_copy(update={"quote": ""})


async def resolve_patch(patch, claim, text, config):
    if not quoted(patch.quote, text):
        return patch
    items = [await _component(item, _contract(claim), text, config) for item in patch.items]
    return patch.model_copy(update={"items": items})


async def _breakdown(claim, config):
    quote = claim.decision_quote
    contracts = contract_numbers(quote)
    total = claim.included_total
    if (len(contracts) < 2 or _contract(claim) or not total.value or not quoted(total.quote, quote)
            or rtk3_money(total.value) not in _amounts(total.quote) or not claim.components):
        return claim
    # The schema has no separate model-selected number. Only consider a single
    # printed item containing the row total and every component of this row.
    spans = [part for part in re.split(r";|\n", quote)
             if len(contract_numbers(part)) == 1 and rtk3_money(total.value) in _amounts(part)
             and all(quoted(item.quote, part) for item in claim.components)]
    if len(spans) == 1:
        number = next(iter(contract_numbers(spans[0]).values()))
        if await confirm("contract_number", number, quote, str(rtk3_money(total.value)), config):
            return claim.model_copy(update={"breakdown_quote": spans[0].strip()})
    return claim


async def resolve_claim(claim, text, config):
    if not quoted(claim.decision_quote, text):
        return claim
    claim = await _breakdown(claim, config)
    contract = _contract(claim)
    if len(contract_numbers(claim.decision_quote)) > 1 and (
            not contract or not quoted(claim.breakdown_quote, text)):
        return claim
    changes = {}
    queue = claim.priority_queue
    if queue.value and quoted(queue.quote, claim.decision_quote):
        options = {fact.value: fact.quote for fact in queue_candidates(queue.quote)}
        # A refused request can mention another queue. Respect the ordinary
        # admission mask, including cases where it already leaves one queue.
        if (len(options) > 1 and queue.value in options
                and (decision := AwardSource(text).order(claim.decision_quote)[1])
                and not queue_supported(claim, text, decision, allow_shared=True)
                and queue.value in {f.value for f in queue_candidates(decision)}
                and await confirm("priority_queue", queue.value, queue.quote, contract, config)):
            changes["priority_queue"] = queue.model_copy(update={"quote": options[queue.value]})
    pledge = claim.pledge_quote
    if (contract and claim.pledge_resolution in {"yes", "no", "separated"} and quoted(pledge, claim.decision_quote)
            and len(contract_numbers(pledge)) > 1):
        spans = [part for part in re.split(r";|\n", pledge)
                 if list(contract_numbers(part).values()) == [contract] and re.search("залог", part, re.IGNORECASE)]
        if len(spans) == 1 and await confirm("pledge_resolution", claim.pledge_resolution, pledge, contract, config):
            changes["pledge_quote"] = spans[0].strip()
    changes["components"] = [await _component(item, contract, text, config) for item in claim.components]
    return claim.model_copy(update=changes)
