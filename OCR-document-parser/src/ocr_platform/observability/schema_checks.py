"""Report validation outcomes without recording document data or Pydantic messages."""
from __future__ import annotations

import hashlib
import json
import re
from contextlib import contextmanager
from contextvars import ContextVar

from ocr_platform.observability import timeline
from ocr_platform.observability.quality_signals import model_id

_errors: ContextVar[list | None] = ContextVar("schema_errors", default=None)


def rejected(error, field=None):
    """Retain locations and error classes only, including discarded partial fields."""
    errors = _errors.get()
    if errors is not None:
        for issue in error.errors(include_url=False, include_context=False, include_input=False):
            loc = issue["loc"]
            errors.append((field or next(iter(loc), None), issue["type"]))


def _reason(code):
    if code in {"model_type", "model_attributes_type", "dict_type"}:
        return "object_expected"
    if code == "missing":
        return "missing_key"
    if code in {"enum", "literal_error"}:
        return "enum"
    return "invalid_type"


def _record(service, model, contract, errors):
    # Some profiles validate a different shape from the provider's JSON envelope.
    schema = contract["json_schema"]["schema"] if isinstance(contract, dict) else contract()
    schema = dict(schema, required=sorted(schema.get("required", ())))
    digest = hashlib.sha256(json.dumps(schema, sort_keys=True).encode()).hexdigest()[:16]
    fields = schema.get("properties", {})
    issues = set()
    for name, code in errors:
        # Never publish an unknown key from the model, including extra_forbidden.
        root = name if name in fields and re.fullmatch(r"[a-z][a-z0-9_]{0,62}", name) else "other"
        issues.add((root, _reason(code)))
    pairs = sorted(issues)
    # ops_quality_signals already exposes names and codes. codes[0] versions the
    # schema, subsequent codes describe the corresponding entry in names.
    timeline.event("quality_signal", "schema_check", service=service, model=model_id(model),
                   names=[name for name, _ in pairs], codes=[digest, *(reason for _, reason in pairs)])


@contextmanager
def observe(service, model, contract):
    """One event per validation, including a clean reply and a failed primary."""
    errors = []
    token = _errors.set(errors)
    try:
        yield
    finally:
        _errors.reset(token)
        try:
            _record(service, model, contract, errors)
        except Exception as exc:  # noqa: BLE001 - diagnostics must never change extraction
            timeline.log.warning("schema_check_unavailable", error=type(exc).__name__)


def issue(field, kind):
    """Record an adapter-level failure only inside the current validation."""
    errors = _errors.get()
    if errors is not None:
        errors.append((field, kind))
