from __future__ import annotations

from typing import Any

from ocr_platform.services.model_json import refusal_scope


@refusal_scope
async def simple_extract_fields(
    text: str,
    profile_config: dict[str, Any],
    profile_id: str,
    pipeline_run_id: str,
    document_id: str,
    storage_path: str | None = None,
    *,
    content_type: str | None = None,
) -> dict[str, dict]:
    from ocr_platform.services import field_review

    review = field_review.Review(text, profile_config, profile_id, pipeline_run_id, document_id)
    token = field_review.current.set(review)
    try:
        fields = await _extract_fields(text, profile_config, profile_id, pipeline_run_id, document_id,
                                       storage_path, content_type=content_type)
        return await review.finish(fields)
    finally:
        field_review.current.reset(token)


async def _extract_fields(
    text: str,
    profile_config: dict[str, Any],
    profile_id: str,
    pipeline_run_id: str,
    document_id: str,
    storage_path: str | None = None,
    *,
    content_type: str | None = None,
) -> dict[str, dict]:
    """
    Извлечь структурированные поля из текста или оригинальных страниц документа.

    Для direct_vision передаёт оригинал модели без предварительного OCR.
    Для остальных профилей использует существующее текстовое извлечение.
    Сохранение, метрики и MLflow остаются в orchestration/run_processor.
    """
    from ocr_platform.services import passport_vision_service

    if profile_id == "procedure_completion":
        from ocr_platform.services.procedure_completion import extract_fields

        return await extract_fields(text, profile_config, document_id=document_id, pipeline_run_id=pipeline_run_id)

    if profile_id == "financial_manager_report":
        from ocr_platform.services.financial_manager_report import extract_fields

        if not storage_path:
            raise ValueError("Для отчёта финансового управляющего нужен исходный документ.")
        source_text = text if content_type in {"doc", "docx", "text"} else None
        return await extract_fields(
            storage_path, profile_config, document_id=document_id, pipeline_run_id=pipeline_run_id,
            source_text=source_text, content_type=content_type or "pdf",
        )

    if profile_id == "bankruptcy_application":
        if profile_config.get("extraction_mode") != "llm_header":
            raise ValueError("Заявления должны использовать настроенный llm_header, без локального fallback.")
        from ocr_platform.services.bankruptcy_application_llm import extract_fields

        return await extract_fields(text, profile_config, document_id=document_id, pipeline_run_id=pipeline_run_id,
                                    storage_path=storage_path if not text.strip() else None)

    if passport_vision_service.is_direct_vision_profile(profile_config):
        if not storage_path:
            raise ValueError("Passport direct vision requires the original document")
        if content_type in {"doc", "docx", "text"}:
            return await passport_vision_service.extract_passport_fields(storage_path, profile_config, source_text=text)
        return await passport_vision_service.extract_passport_fields(storage_path, profile_config)

    if profile_id == "court_decision_ru" and profile_config.get("extraction_mode") == "regex_jev":
        from ocr_platform.services.court_regex_jev import extract_court_regex_jev

        return await extract_court_regex_jev(
            text, profile_config, document_id=document_id, pipeline_run_id=pipeline_run_id,
        )

    if profile_id == "rtk3" and profile_config.get("extraction_mode") == "regex_jev":
        from ocr_platform.services.rtk3_regex_jev import extract_fields

        return await extract_fields(
            text, profile_config, document_id=document_id, pipeline_run_id=pipeline_run_id,
        )

    from ocr_platform.services.extraction_agent import run_agent_extraction

    fields_config = profile_config.get("fields", {})
    result = await run_agent_extraction(
        text,
        fields_config,
        profile_id=profile_id,
        profile_config=profile_config,
        storage_path=storage_path,
    )
    if profile_id == "court_decision_ru":
        from ocr_platform.services.court_field_provenance import finalize_court_fields

        return finalize_court_fields(text, result)
    return result
