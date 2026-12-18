"""Restore only the proposed RTK2 values confirmed by both JEV decisions."""
from ocr_platform.services import ambiguity_jev as jev
from ocr_platform.services.rtk2_contract import bounded_header, case_candidates, compact
from ocr_platform.services.split_terms import contains_literal, repair_terms


async def verify_fields(fields: dict, pending_dates: dict, config: dict, text: str) -> None:
    filing_key = "creditor_application_date"
    filing = pending_dates.get(filing_key)
    candidates = {key: jev.Candidate(key, data["value"], data["quote"])
                  for key, data in pending_dates.items() if key != filing_key}
    creditor = (fields.get("creditor_name") or {}).get("value")
    if filing and creditor and "creditor_name" not in candidates:
        # Already grounded locally: keep the original single batch.
        candidates[filing_key] = jev.Candidate(filing_key, filing["value"], filing["quote"], target=creditor)
    accepted = await jev.verify("rtk2", config, candidates, document=text)
    if filing and "creditor_name" in accepted:
        # Never ask about the date using a rejected or still unverified name.
        confirmed_name = candidates["creditor_name"].value
        date_candidate = jev.Candidate(filing_key, filing["value"], filing["quote"], target=confirmed_name)
        candidates[filing_key] = date_candidate
        accepted.update(await jev.verify("rtk2", config, {filing_key: date_candidate}, document=text))
    if "case_number" in fields and not fields["case_number"].get("value"):
        # Before targeted LLM fallback, require a complete comparison of all header numbers.
        bases = sorted(case_candidates(text))
        if 2 <= len(bases) <= 6:
            heading = bounded_header(text)
            choices = {f"case_{i}": jev.Candidate("case_number", value, heading)
                       for i, value in enumerate(bases)}
            confirmed = await jev.verify("rtk2", config, choices, require_complete=True)
            if len(confirmed) == 1:
                key, score = next(iter(confirmed.items()))
                candidates["case_number"] = choices[key]
                accepted["case_number"] = score
    for key, score in accepted.items():
        candidate = candidates[key]
        quote = candidate.quote
        reason = "JEV подтвердил значение и однозначность его назначения."
        if key in jev.RTK2_DOCUMENT_FIELDS:
            reason = "JEV подтвердил значение и его однозначность по полному тексту документа."
            # A positive decision verifies the value, not the model's transcription.
            if not contains_literal(repair_terms(text), compact(repair_terms(quote))):
                quote = ""
        fields[key].update(value=candidate.value, evidence_quote=quote, confidence=score,
                           source="rtk2_jev", reasoning=reason)
        fields[key].pop("validation_issue", None)
