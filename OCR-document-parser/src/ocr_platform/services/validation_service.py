from __future__ import annotations

from typing import Any

from ocr_platform.api.schemas import ValidationIssue
from ocr_platform.services import field_review
from ocr_platform.services.court_decision_additional import (
    ADDITIONAL_FIELDS,
    COURT_ISSUE_CODE,
)
from ocr_platform.services.court_field_rules import FIELD_RULES as COURT_FIELDS
from ocr_platform.services.rtk3_claims import (
    CLAIMED_AMOUNT_REVIEW_CODES,
    claimed_amount_issues,
)
from ocr_platform.services.rtk3_validation import is_v2, rtk3_issues

PASSPORT_PROFILES = {"passport_main", "passport_registration"}


def _required_field_names(profile_config: dict[str, Any]) -> list[str]:
    extractor_type = (profile_config.get("extractor") or "llm").lower().strip()
    fields_cfg = (
        profile_config.get(f"fields_{extractor_type}")
        or profile_config.get("fields_llm")
        or profile_config.get("fields_nlp")
        or profile_config.get("fields")
        or {}
    )
    return [name for name, cfg in fields_cfg.items()
            if isinstance(cfg, dict) and cfg.get("required", False)]


def passport_field_issues(
    fields: dict, profile_id: str, profile_config: dict[str, Any] | None = None,
) -> list[ValidationIssue]:
    if profile_config is None:
        from ocr_platform.orchestration.router import load_profile

        profile_config = load_profile(profile_id)
    issues = []
    for name in _required_field_names(profile_config):
        field = fields.get(name)
        value = field.get("value") if isinstance(field, dict) else field
        if value is None or value == [] or value == {} or (isinstance(value, str) and not value.strip()):
            issues.append(ValidationIssue(
                code="passport_requires_review", message=f"Отсутствует обязательное поле: {name}",
                field_name=name, severity="error",
            ))
    return issues


def court_field_issues(fields: dict) -> list[ValidationIssue]:
    return [
        ValidationIssue(code=COURT_ISSUE_CODE, message=str(info["validation_issue"]),
                        field_name=name, severity="error")
        for name, info in fields.items()
        if isinstance(info, dict) and info.get("validation_issue") and (
            name in ADDITIONAL_FIELDS or (name in COURT_FIELDS and (info.get("extraction_method") or info.get("source")) in {
                "regex_jev", "court_llm_fallback", "court_ambiguity_jev"}))
    ]


def profile_field_issues(
    fields: dict, profile_id: str | None = None, profile_config: dict[str, Any] | None = None,
) -> list[ValidationIssue]:
    issues = court_field_issues(fields)
    for name, info in fields.items():
        if isinstance(info, dict) and info.get("llm_failure"):
            issues.append(ValidationIssue(code="llm_extraction_failed", field_name=name,
                                          message=info["llm_failure"], severity="error"))
    if profile_id == "rtk":
        amount = fields.get("claims_amount")
        if isinstance(amount, dict) and amount.get("incomplete_components") and amount.get("value") is None:
            issues.append(ValidationIssue(
                code=field_review.REVIEW_CODE, field_name="claims_amount", severity="error",
                message="Для расчёта суммы требований не хватает данных. Требуется ручная сверка.",
            ))
        case = fields.get("case_number")
        if ((isinstance(case, dict) and not str(case.get("value") or "").strip())
                or ("case_number" not in fields and {"grounds", "claims_amount"} <= fields.keys())):
            issues.append(ValidationIssue(code="missing_required_field", field_name="case_number",
                                          message="Отсутствует обязательное поле: case_number", severity="error"))
        for name in ("creditor", "creditor_inn"):
            field = fields.get(name)
            if isinstance(field, dict) and field.get("validation_issue"):
                issues.append(ValidationIssue(
                    code="rtk_identity_requires_review", field_name=name,
                    message=field["validation_issue"], severity="error",
                ))
    if profile_id in PASSPORT_PROFILES:
        issues.extend(passport_field_issues(fields, profile_id, profile_config))
    if profile_id == "bankruptcy_application":
        from ocr_platform.orchestration.router import load_profile
        from ocr_platform.services.bankruptcy_application import field_issues

        issues.extend(field_issues(fields, profile_config or load_profile(profile_id)))
    if profile_id == "procedure_completion":
        from ocr_platform.orchestration.router import load_profile
        from ocr_platform.services.procedure_completion import field_issues

        issues.extend(field_issues(fields, profile_config or load_profile(profile_id)))
    if profile_id == "financial_manager_report":
        from ocr_platform.orchestration.router import load_profile
        from ocr_platform.services.financial_manager_report import field_issues

        issues.extend(field_issues(fields, profile_config or load_profile(profile_id)))
    if profile_id == "rtk2":
        from ocr_platform.services.rtk2_contract import rtk2_issues

        issues.extend(rtk2_issues(fields))
    if profile_id == "rtk3":
        if not is_v2(fields):
            issues.extend(claimed_amount_issues(fields))
        issues.extend(rtk3_issues(fields))
    if profile_id and any(isinstance(info, dict) and info.get("empty_field_retries") for info in fields.values()):
        from ocr_platform.orchestration.router import load_profile
        from ocr_platform.services.field_retries import (
            MAX_EMPTY_FIELD_RETRIES,
            empty_value,
            required_names,
        )

        config = profile_config or load_profile(profile_id)
        for name in required_names(config.get("fields", {})):
            info = fields.get(name)
            if (isinstance(info, dict) and info.get("empty_field_retries", 0) >= MAX_EMPTY_FIELD_RETRIES
                    and empty_value(info.get("value")) and not any(issue.field_name == name for issue in issues)):
                issues.append(ValidationIssue(
                    code="required_field_retry_exhausted", field_name=name, severity="error",
                    message="Обязательное поле осталось пустым после трёх повторов; требуется ручная проверка.",
                ))
    for info in fields.values():
        if not isinstance(info, dict):
            continue
        for path, decision in info.get("field_verifications", {}).items():
            # Revalidation on GET and in the worker must respect the same decision.
            issues = [i for i in issues if not (i.field_name == path and (
                i.message == decision["local_reason"] or i.message in decision.get("resolved_issues", ())
            ))]
            if not decision["accepted"]:
                issues.append(ValidationIssue(code=field_review.REVIEW_CODE, field_name=path,
                                              message=decision["message"], severity="error"))
    for name, info in fields.items():
        if not isinstance(info, dict) or not info.get("presence_check") or info.get("value") is not None:
            continue
        issues = [i for i in issues if i.field_name != name or i.code == "llm_extraction_failed"]
        # Review.select_retry checks only applicable required fields. Older stored
        # results with status=absent have no validation_issue to restore on GET.
        message = field_review.ABSENT_REVIEW if field_review.confirmed_absent(info) else (
            info.get("validation_issue") or "Требуется ручная сверка."
        )
        issues.append(ValidationIssue(code=field_review.REVIEW_CODE, field_name=name, severity="error",
                                      message=message))
    # A model verdict on a quotation cannot override an arithmetic check.
    if profile_id == "rtk" and isinstance(amount, dict) and amount.get("amount_issue"):
        issues.append(ValidationIssue(code="rtk_amount_requires_review", field_name="claims_amount",
                                      severity="error", message=amount["amount_issue"]))
    return issues


def review_requirement(overall: float | None, issues: list[ValidationIssue]) -> tuple[bool, str | None]:
    failures = [issue.message for issue in issues if issue.code == "llm_extraction_failed"]
    if failures:
        return True, " ".join(dict.fromkeys(failures))
    if any(issue.code == COURT_ISSUE_CODE for issue in issues):
        return True, "court_field_requires_review"
    for issue in issues:
        if issue.code in {field_review.REVIEW_CODE, "rtk_identity_requires_review", "rtk_amount_requires_review"}:
            return True, issue.code
        if issue.code == "required_field_retry_exhausted":
            return True, issue.code
        if issue.code == "bankruptcy_application_requires_review":
            return True, issue.code
        if issue.code == "passport_requires_review":
            return True, issue.code
        if issue.code == "rtk2_requires_review":
            return True, issue.code
        if issue.code == "rtk3_requires_review":
            return True, issue.code
        if issue.code == "financial_manager_report_requires_review":
            return True, issue.code
        if issue.code in {"procedure_completion_requires_review", "partial_debt_release"}:
            return True, issue.message
        if issue.code in CLAIMED_AMOUNT_REVIEW_CODES:
            return True, issue.code
    if any(issue.code == "rtk3_external_data_required" and issue.field_name in {"debtor_inn", "creditor_inn"}
           for issue in issues):
        return True, "rtk3_external_data_required"
    if any(issue.code == "missing_required_field" and issue.field_name == "case_number" for issue in issues):
        return True, "missing_required_field"
    if overall is not None and overall >= 0.75:
        return False, None
    return True, "low_quality_or_missing_fields"


def validate_fields(
    fields: dict[str, dict],
    profile_id: str | None = None,
    profile_config: dict[str, Any] | None = None,
) -> tuple[str, list[ValidationIssue]]:
    """
    Базовая валидация: проверка наличия обязательных полей.
    Динамически загружает список обязательных полей из profile_config.
    """
    required_fields = []
    if profile_config:
        required_fields = _required_field_names(profile_config)
    else:
        required_fields = [
            "debtor_full_name",
            "debtor_inn",
            "case_number",
            "judge_full_name",
            "court_name",
            "decision_date",
        ]

    issues: list[ValidationIssue] = profile_field_issues(fields, profile_id, profile_config)

    if profile_id in PASSPORT_PROFILES or profile_id in {
        "bankruptcy_application", "procedure_completion", "financial_manager_report",
    }:
        # The same completeness checks run for workers and historical GET results.
        required_fields = []
    elif profile_id == "rtk2":
        # Centralized checks also run when reading an already stored result.
        required_fields = []
    elif profile_id == "rtk3" and is_v2(fields):
        # RTK3 v2 checks completeness centrally, including in GET results.
        required_fields = []
    elif profile_id == "rtk3":
        # Historical results keep the original optional-field contract.
        required_fields = [name for name in required_fields if name in {
            "inclusion_date", "creditor", "secured_by_pledge"}]

    for name in required_fields:
        if any(issue.field_name == name and issue.code in {
            "rtk_identity_requires_review", "required_field_retry_exhausted", "missing_required_field", COURT_ISSUE_CODE, field_review.REVIEW_CODE,
        } for issue in issues):
            continue
        if name not in fields or fields[name].get("value") in (None, "", []):
            issues.append(
                ValidationIssue(
                    code="missing_required_field",
                    message=f"Отсутствует обязательное поле: {name}",
                    field_name=name,
                    severity="error",
                )
            )

    if profile_id == "rtk3" and issues and all(issue.severity != "error" for issue in issues):
        status = "warnings"
    elif not issues:
        status = "ok"
    else:
        status = "errors"

    return status, issues
