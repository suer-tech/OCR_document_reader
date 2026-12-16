"""Only restore locally grounded RTK2 values after both decisions."""
from ocr_platform.services import ambiguity_jev as jev
from ocr_platform.services.rtk2_contract import bounded_header, case_candidates


async def verify_fields(fields: dict, pending_dates: dict, config: dict, text: str) -> None:
    candidates = {key: jev.Candidate(key, data["value"], data["quote"], data.get("creditor_name", ""))
                  for key, data in pending_dates.items()}
    accepted = await jev.verify("rtk2", config, candidates)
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
        fields[key].update(value=candidate.value, evidence_quote=candidate.quote, confidence=score,
                           source="rtk2_jev", reasoning="JEV подтвердил значение и однозначность его назначения.")
        fields[key].pop("validation_issue", None)
