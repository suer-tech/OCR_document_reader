from __future__ import annotations

from collections.abc import Iterable
from typing import Dict, Tuple

from ocr_platform.services.field_retries import empty_value, required_names

# Processing metadata and the fixed RTK3 placeholder never represent extracted values.
SERVICE_KEYS = {"processing_started_at", "kad_publication_date", "_raw_text"}


def metric_names(profile_id: str | None, fields: dict, configured: Iterable[str]) -> set[str]:
    """The six-field RTK3 response predates evidence v2 and its additional fields."""
    names = set(configured) - SERVICE_KEYS
    if profile_id == "rtk3" and any(
        isinstance(info, dict) and info.get("source") == "rtk3_combined" for info in fields.values()
    ):
        names &= {"inclusion_date", "creditor", "total_claimed_amount", "claims", "grounds", "secured_by_pledge"}
    return names


def field_fill(fields: dict, names: Iterable[str]) -> tuple[int, int, float]:
    """The denominator includes declared but missing fields, even in a partial result."""
    keys = set(names) - SERVICE_KEYS
    # Historical structured versions can also contain unwrapped scalar values.
    values = (fields.get(name) for name in keys)
    filled = sum(not empty_value(info.get("value") if isinstance(info, dict) else info) for info in values)
    return len(keys), filled, filled / len(keys) if keys else 0.0


def compute_quality_scores(
    text: str, fields: Dict[str, dict], *,
    required_fields: set[str] | None = None, required_value_fields: set[str] | None = None,
    field_names: Iterable[str] | None = None,
) -> Tuple[float, float, float]:
    """
    Простейшая эвристика качества для MVP:
    - техническое качество считаем условно высоким, если текст не пустой;
    - семантическое качество привязываем к количеству заполненных полей;
    - итоговый скор — среднее из двух.
    """
    technical = 0.2
    if text.strip():
        technical = 0.8

    if required_value_fields is not None:
        filled = sum(
            isinstance(info := fields.get(name), dict)
            and not empty_value(info.get("value"))
            and not info.get("validation_issue")
            for name in required_value_fields
        )
        semantic = filled / len(required_value_fields) if required_value_fields else 0.0
        return technical, semantic, (technical + semantic) / 2.0

    if required_fields:
        scores = []
        for name in required_fields:
            info = fields.get(name, {})
            score = info.get("confidence") if info.get("value") is not None and not info.get("validation_issue") else None
            scores.append(score or 0.0)
        semantic = sum(scores) / len(required_fields)
        return technical, semantic, (technical + semantic) / 2.0

    _, _, semantic = field_fill(fields, fields if field_names is None else field_names)
    overall = (technical + semantic) / 2.0
    return technical, semantic, overall


def compute_rtk3_quality_scores(text: str, fields: dict, fields_config: dict) -> tuple[float, float, float]:
    return compute_quality_scores(text, fields, required_value_fields=required_names(fields_config))
