"""Per-delivery operational diagnostics. Never keep field values or exception text."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from ocr_platform.services.field_retries import empty_value
from ocr_platform.services.quality_service import SERVICE_KEYS, metric_names


def model_id(value):
    if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9._:/-]{1,140}", value):
        return value
    return None


def category(code):
    if code in ("incomplete_fields", "empty_fields", "empty_content", "empty_choices", "provider_refusal", "truncated_response",
                "missing_result_tool", "invalid_schema", "provider_error", "missing_configuration"):
        return code
    if code in ("JSONDecodeError", "duplicate_key", "invalid_json_value", "not_object", "RecursionError"):
        return "invalid_json"
    if code in ("ValidationError", "invalid_message", "invalid_response"):
        return "invalid_schema"
    if "timeout" in str(code).lower():
        return "timeout"
    if code in ("APIConnectionError", "ConnectError", "ReadError", "RemoteProtocolError"):
        return "connection"
    return "model_error"


@dataclass
class Diagnostics:
    configured: set[str] = field(default_factory=set)
    required: set[str] = field(default_factory=set)
    candidates: set[str] = field(default_factory=set)
    reasons: set[str] = field(default_factory=set)
    model: str | None = None
    reviewed: bool = False
    profile_id: str | None = None
    has_model_incident: bool = False

    def required_for(self, fields):
        passport = fields.get("passport_number")
        if isinstance(passport, dict) and passport.get("passport_kind") == "foreign":
            return self.required - {"passport_series", "department_code"}
        return self.required

    def result_summary(self, fields, review_required):
        """Only configured keys can leave the private snapshot, never values or reasons."""
        if not self.has_model_incident or not self.configured:
            return None
        present = self.filled(fields)
        return dict(count=len(self.configured), after=len(present),
                    names=sorted(self.required_for(fields) - present), review=review_required)

    def observe(self, action, data):
        if action == "profile":
            config = data.get("configuration", {})
            self.profile_id = data.get("profile_id")
            fields = config.get("fields", {})
            self.configured = {key for key in fields if re.fullmatch(r"[a-z][a-z0-9_]{0,62}", key)} - SERVICE_KEYS
            self.required = {key for key in self.configured if fields[key].get("required")}
            self.model = model_id(config.get("models", {}).get("llm_extraction", {}).get("model"))
            return
        if action == "extraction_review":
            self.reviewed = True
            return
        if action == "model_parsed" and "result" in data:
            # Only profiles whose parsed evidence maps directly to configured field keys.
            result = data["result"]
            # Once the header is accepted, retries contain only the missing keys.
            if isinstance(result, dict) and self.profile_id in {
                "bankruptcy_application", "procedure_completion", "financial_manager_report",
            }:
                # Fact metadata alone is not evidence of an extracted value.
                facts = {k: v for k, v in result.items() if isinstance(v, dict) and "value" in v}
                found = self.filled(facts)
                self.candidates.update(found)
                if self.profile_id == "procedure_completion" and "case_number_raw" in found:
                    self.candidates.update({"case_number"} & self.configured)
                self.model = model_id(data.get("model")) or self.model
            return
        if action != "fields" or not self.configured:
            return
        fields = data["fields"]
        if data.get("reason") in ("agent_initial", "passport_initial", "before_rtk_guard",
                                  "before_rtk2_guard", "after_money_check", "extracted"):
            self.remember(fields)
        if data.get("reason") != "committed":
            return
        self.configured = metric_names(self.profile_id, fields, self.configured)
        self.required.intersection_update(self.configured)
        present = self.filled(fields)
        for info in fields.values():
            if isinstance(info, dict) and model_id(info.get("model")):
                self.model = model_id(info["model"])
                break
        required = self.required_for(fields)
        lost = self.candidates - present
        for key in self.configured:
            info = fields.get(key)
            if isinstance(info, dict):
                self.reviewed |= bool(info.get("llm_failure"))
                if (key not in present and info.get("validation_issue")
                        and any(not empty_value(info.get(k)) for k in ("raw_value", "model_value"))):
                    lost.add(key)
        if lost and not self.reasons:
            self.reasons.add("postprocessing")
        if not present:
            kind = "all_rejected" if lost else "empty_result"
        elif lost & required:
            kind = "required_rejected"
        else:
            return
        return dict(outcome=kind, model=self.model, codes=sorted(self.reasons),
                    names=sorted(lost if not present else lost & required),
                    before=len(present | lost), after=len(present), review=self.reviewed)

    def filled(self, fields):
        def match(info):
            return not empty_value(info.get("value") if isinstance(info, dict) and "value" in info else info)
        return {key for key in self.configured if match(fields.get(key))}

    def remember(self, fields):
        self.candidates.update(self.filled(fields))
