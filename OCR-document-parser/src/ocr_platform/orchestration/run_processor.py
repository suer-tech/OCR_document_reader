# AGENT: Главный оркестратор пайплайна. Вызывает services по шагам из YAML профиля.
# AGENT: Не хардкодь бизнес-логику — всё должно быть в YAML + services.

from __future__ import annotations

import asyncio
from datetime import datetime
from time import perf_counter

from fastapi import HTTPException

from ocr_platform.observability import timeline
from ocr_platform.observability.langfuse_tracing import get_pipeline_tracer
from ocr_platform.observability.logging import get_logger
from ocr_platform.observability.metrics import (
    inc_ingest_status,
    inc_ocr_step,
    observe_field_fill_rate,
    observe_ocr_step_latency,
    observe_pipeline_latency,
    observe_quality_score,
    observe_validation_issue_count,
)
from ocr_platform.observability.mlflow_client import (
    mlflow_log_metric,
    mlflow_log_param,
    mlflow_log_text,
    mlflow_run,
    mlflow_set_tag,
)
from ocr_platform.config.settings import get_settings
from ocr_platform.orchestration import pipeline_engine, router
from ocr_platform.services import (
    document_intel_service,
    ocr_service,
    passport_vision_service,
    quality_service,
    field_review,
    validation_service,
)
from ocr_platform.storage import models, repository
from ocr_platform.storage.pipeline_lock import PipelineRunBusy, pipeline_run_lock

logger = get_logger(__name__)

GLOBAL_PIPELINE_TIMEOUT = 1800


async def _trigger_webhook_safely(webhook_url: str | None, payload: dict) -> None:
    if not webhook_url:
        return
    try:
        import httpx

        async with httpx.AsyncClient() as client:
            with timeline.stage("webhook", private={"event": payload.get("event")}):
                response = await client.post(webhook_url, json=payload, timeout=10.0)
                timeline.event("webhook_response", "ok" if 200 <= response.status_code < 300 else "rejected",
                               http_status=response.status_code)
            logger.info(
                "webhook_sent",
                status_code=response.status_code,
                pipeline_run_id=payload.get("pipeline_run_id"),
            )
    except Exception as exc:
        logger.warning(
            "webhook_send_failed",
            error=type(exc).__name__,
            pipeline_run_id=payload.get("pipeline_run_id"),
        )


async def process_pipeline_run(pipeline_run_id: str) -> None:
    with timeline.scope(pipeline_run_id, inherit=True):
        await _locked_run(pipeline_run_id)


async def _locked_run(pipeline_run_id: str) -> None:
    with pipeline_run_lock(pipeline_run_id) as acquired:
        if not acquired:
            timeline.event("processing_lock", "busy")
            logger.info("pipeline_run_busy", pipeline_run_id=pipeline_run_id)
            raise PipelineRunBusy(pipeline_run_id)
        await _process_pipeline_run_with_timeout(pipeline_run_id)


async def _process_pipeline_run_with_timeout(pipeline_run_id: str) -> None:
    token = field_review.deadline.set(asyncio.get_running_loop().time() + GLOBAL_PIPELINE_TIMEOUT)
    try:
        with timeline.stage("processing"):
            await asyncio.wait_for(
                _process_pipeline_run_impl(pipeline_run_id),
                timeout=GLOBAL_PIPELINE_TIMEOUT,
            )
    except asyncio.TimeoutError:
        timeline.event("timeout", "error")
        logger.error(
            "pipeline_timed_out",
            pipeline_run_id=pipeline_run_id,
            timeout=GLOBAL_PIPELINE_TIMEOUT,
        )
        with repository.get_session() as session:
            run = session.get(models.PipelineRun, pipeline_run_id)
            if run:
                run.status = "failed"
                run.last_error = f"Pipeline timed out after {GLOBAL_PIPELINE_TIMEOUT}s"
                run.finished_at = datetime.utcnow()
                session.commit()
    finally:
        field_review.deadline.reset(token)


async def _process_pipeline_run_impl(pipeline_run_id: str) -> None:
    document_id = None
    webhook_url = None
    profile_id = "unknown"
    current_step = "resolve_profile"
    start = perf_counter()

    tracer = get_pipeline_tracer()
    tracer.start_trace(
        "pipeline_run",
        input={"pipeline_run_id": pipeline_run_id},
        metadata={"pipeline_run_id": pipeline_run_id},
    )

    try:
        with repository.get_session() as session:
            run = session.get(models.PipelineRun, pipeline_run_id)
            if not run:
                raise HTTPException(status_code=404, detail="pipeline run not found")
            if run.status == "done":
                timeline.event("duplicate_done", "skipped")
                return

            webhook_url = run.webhook_url
            doc = session.get(models.Document, run.document_id)
            if not doc:
                raise HTTPException(status_code=404, detail="document not found")
            file_rec = (
                session.query(models.DocumentFile)
                .filter(models.DocumentFile.document_id == doc.id)
                .first()
            )
            if not file_rec:
                raise HTTPException(status_code=404, detail="file record not found")

            run.status = "processing"
            run.started_at = run.started_at or datetime.utcnow()
            processing_started_at = run.started_at
            run.last_error = None
            session.commit()

            document_id = doc.id
            timeline.bind(document_id)
            if timeline.active():
                timeline.event("worker_start", wait_ms=round((processing_started_at - run.created_at).total_seconds() * 1000, 2)
                               if run.created_at else None, private={"document_id": document_id, "file_id": file_rec.id,
                                                                   "content_type": file_rec.file_type})
            source_type = doc.source_type
            requested_document_type = doc.document_type
            content_type = file_rec.file_type
            storage_path = file_rec.storage_path
            page_type = run.page_type
        # Passport profiles read original pages directly, with bounded retries
        # for missing required fields. Resolve explicit types before separate OCR.
        initial_resolution = None
        direct_vision = False
        report_pages = False
        if requested_document_type:
            initial_resolution = router.resolve_profile(
                source_type=source_type,
                requested_document_type=requested_document_type,
                document_id=document_id,
                pipeline_run_id=pipeline_run_id,
                page_type=page_type,
            )
            report_pages = initial_resolution.profile_id == "financial_manager_report" and content_type in {"pdf", "image"}
            direct_vision = content_type in {"pdf", "image"} and passport_vision_service.is_direct_vision_profile(
                router.load_profile(initial_resolution.profile_id)
            )
        # Сначала проверим, нет ли уже извлеченного текста в БД для этого документа (после предыдущих попыток)
        extracted_text = "" if direct_vision or report_pages else None
        ocr_was_used = False
        ocr_latency_ms = None
        text_source = "passport_vision" if direct_vision else "database_cache"
        if report_pages:
            text_source = f"financial_manager_report_{content_type}"

        with timeline.stage("text_extraction"), tracer.span(
            "text_extraction",
            input={
                "document_id": document_id,
                "pipeline_run_id": pipeline_run_id,
                "content_type": content_type,
            },
        ) as extraction_span:
            with repository.get_session() as session:
                existing_txt = (
                    session.query(models.TextVersion)
                    .filter(models.TextVersion.document_id == document_id)
                    .order_by(models.TextVersion.id.desc())
                    .first()
                )
                if (not direct_vision and not report_pages and existing_txt and existing_txt.text.strip()
                        and (content_type != "pdf" or ocr_service.usable_pdf_text(existing_txt.text))
                        and not (initial_resolution and initial_resolution.profile_id == "bankruptcy_application")):
                    extracted_text = existing_txt.text
                    timeline.event("restored_text", private={"text_version": existing_txt.id})
                    logger.info(
                        "restored_text_from_db",
                        document_id=document_id,
                        pipeline_run_id=pipeline_run_id,
                        text_length=len(extracted_text),
                    )

            if not extracted_text and not direct_vision and not report_pages:
                ocr_config = None
                if requested_document_type:
                    temp_resolution = router.resolve_profile(
                        source_type=source_type,
                        requested_document_type=requested_document_type,
                        detection_text=None,
                        document_id=document_id,
                        pipeline_run_id=pipeline_run_id,
                        page_type=page_type,
                    )
                    temp_profile_config = router.load_profile(
                        temp_resolution.profile_id
                    )
                    ocr_config = temp_profile_config.get("models", {}).get("ocr")
                    if temp_resolution.profile_id == "financial_manager_report" and content_type == "docx":
                        ocr_config = {**(ocr_config or {}), "preserve_docx_table_rows": True}


                (
                    extracted_text,
                    ocr_was_used,
                    ocr_latency_ms,
                    text_source,
                ) = await asyncio.to_thread(
                    ocr_service.extract_text_at_ingest,
                    storage_path,
                    content_type,
                    ocr_config=ocr_config,
                    document_id=document_id,
                    pipeline_run_id=pipeline_run_id,
                )

                if (initial_resolution and initial_resolution.profile_id == "bankruptcy_application"
                        and text_source == "direct_vision"):
                    direct_vision = True

            if extraction_span is not None:
                extraction_span.update(
                    output={
                        "text_length": len(extracted_text),
                        "text_source": text_source,
                        "ocr_was_used": ocr_was_used,
                        "ocr_latency_ms": ocr_latency_ms,
                    },
                    metadata={
                        "text_source": text_source,
                        "ocr_was_used": ocr_was_used,
                        "text_length": len(extracted_text),
                        "document_id": document_id,
                        "pipeline_run_id": pipeline_run_id,
                    },
                )
        timeline.event("text", private={"source": text_source, "text": extracted_text})
        detection_text = extracted_text

        if ocr_was_used:
            status = "success" if extracted_text.strip() else "empty"
            inc_ocr_step(content_type, status)
            if ocr_latency_ms is not None:
                observe_ocr_step_latency(content_type, ocr_latency_ms / 1000.0)
            try:
                with mlflow_run("ocr_step"):
                    mlflow_set_tag("component", "ocr")
                    mlflow_set_tag("document_id", document_id)
                    mlflow_set_tag("pipeline_run_id", pipeline_run_id)
                    mlflow_set_tag("content_type", content_type)
                    mlflow_set_tag("text_source", text_source)
                    mlflow_log_param("content_type", content_type)
                    mlflow_log_param("text_source", text_source)
                    mlflow_log_param("status", status)
                    mlflow_log_param("text_length", len(extracted_text))
                    mlflow_log_metric("ocr_latency_ms", ocr_latency_ms or 0.0)
                    mlflow_log_metric(
                        "ocr_success", 1.0 if extracted_text.strip() else 0.0
                    )
                    text_artifact = extracted_text
                    if len(text_artifact) > ocr_service.OCR_TEXT_ARTIFACT_MAX_LEN:
                        text_artifact = (
                            text_artifact[: ocr_service.OCR_TEXT_ARTIFACT_MAX_LEN]
                            + f"\n\n[truncated: original_length={len(extracted_text)}]"
                        )
                    mlflow_log_text(text_artifact, "ocr/extracted_text.txt")
            except Exception:
                logger.warning(
                    "ocr_mlflow_failed",
                    document_id=document_id,
                    pipeline_run_id=pipeline_run_id,
                )

        with timeline.stage("document_classification"), tracer.span(
            "document_classification",
            input={
                "source_type": source_type,
                "requested_document_type": requested_document_type,
                "document_id": document_id,
                "pipeline_run_id": pipeline_run_id,
            },
        ) as classification_span:
            resolution = initial_resolution or router.resolve_profile(
                source_type=source_type,
                requested_document_type=requested_document_type,
                detection_text=detection_text,
                document_id=document_id,
                pipeline_run_id=pipeline_run_id,
                page_type=page_type,
            )
            profile_id = resolution.profile_id
            profile_config = router.load_profile(profile_id)
            timeline.event("profile", private={"profile_id": profile_id, "configuration": profile_config,
                                               "source": resolution.detection_source, "model": resolution.detection_model,
                                               "confidence": resolution.confidence})

            if classification_span is not None:
                classification_span.update(
                    output={
                        "profile_id": profile_id,
                        "document_type": resolution.document_type,
                        "detection_source": resolution.detection_source,
                        "confidence": resolution.confidence,
                        "detection_model": resolution.detection_model,
                    },
                    metadata={
                        "profile_id": profile_id,
                        "document_type": resolution.document_type,
                        "detection_source": resolution.detection_source,
                        "detection_confidence": resolution.confidence,
                        "detection_model": resolution.detection_model,
                    },
                )

            with repository.get_session() as session:
                run = session.get(models.PipelineRun, pipeline_run_id)
                doc = session.get(models.Document, document_id)
                if not run or not doc:
                    raise HTTPException(
                        status_code=404, detail="pipeline run not found"
                    )
                run.profile_id = profile_id
                doc.document_type = resolution.document_type
                session.commit()

        tags = [
            resolution.document_type,
            resolution.profile_id,
            source_type,
            text_source,
        ]
        tracer.update_trace(
            tags=tags,
            metadata={
                "document_type": resolution.document_type,
                "profile_id": resolution.profile_id,
                "source_type": source_type,
                "content_type": content_type,
                "detection_source": resolution.detection_source,
                "detection_model": resolution.detection_model or "",
                "detection_confidence": resolution.confidence,
                "ocr_was_used": ocr_was_used,
                "text_source": text_source,
                "chars": len(extracted_text),
                "ocr_engine": get_settings().ocr_engine,
            },
        )

        current_step = "run_pipeline"
        engine = router.build_pipeline_engine(profile_config)
        context = pipeline_engine.PipelineContext(
            document_id=document_id,
            pipeline_run_id=pipeline_run_id,
            profile_id=profile_id,
            data={},
        )
        with timeline.stage("pipeline_engine"), tracer.span(
            "pipeline_engine",
            input={
                "profile_id": profile_id,
                "steps_total": len(profile_config.get("pipeline", [])),
            },
        ) as engine_span:
            context = await engine.run(context)
            if engine_span is not None:
                engine_span.update(
                    output={"executed_steps": context.data.get("executed_steps", [])},
                    metadata={
                        "executed_steps": context.data.get("executed_steps", []),
                        "profile_id": profile_id,
                    },
                )

        current_step = "process_pipeline_outputs"
        text = extracted_text
        if (profile_id == "rtk2" and content_type == "pdf" and "\f" not in text
                and (initial_resolution is None or text_source == "database_cache") and not ocr_was_used):
            text = await asyncio.to_thread(ocr_service.restore_pdf_boundaries, storage_path, text)
        fields: dict = {}
        with repository.get_session() as session:
            file_rec = (
                session.query(models.DocumentFile)
                .filter(models.DocumentFile.document_id == document_id)
                .first()
            )
            if not file_rec:
                raise HTTPException(status_code=500, detail="file record not found")

            existing_run_txt = (
                session.query(models.TextVersion)
                .filter(models.TextVersion.pipeline_run_id == pipeline_run_id)
                .first()
            )
            if not existing_run_txt:
                text_version = models.TextVersion(
                    document_id=document_id,
                    pipeline_run_id=pipeline_run_id,
                    text=text,
                )
                session.add(text_version)
                session.commit()
            else:
                existing_run_txt.text = text
                session.commit()

        with timeline.stage("entity_extraction"), tracer.span(
            "entity_extraction",
            input={
                "profile_id": profile_id,
                "pipeline_run_id": pipeline_run_id,
                "document_id": document_id,
                "text_length": len(text),
            },
        ) as extraction_span:
            fields = await document_intel_service.simple_extract_fields(
                text=text,
                profile_config=profile_config,
                profile_id=profile_id,
                pipeline_run_id=pipeline_run_id,
                document_id=document_id,
                storage_path=storage_path,
                content_type=content_type,
            )
            if profile_id == "bankruptcy_application" and (ocr_was_used or text_source == "direct_vision"):
                fields["passport_number"]["header_image_review"] = True
            timeline.snapshot("extracted", fields)
            saved_text = text
            corrected_text = fields.pop("_raw_text", None)
            vision_fallback_used = corrected_text is not None and corrected_text != text and not (direct_vision or report_pages)
            if direct_vision or report_pages:
                corrected_text = corrected_text or ""
                text = corrected_text
            if corrected_text or direct_vision or report_pages:
                logger.info(
                    "direct_vision_text_saved" if direct_vision else "vision_fallback_text_saved",
                    pipeline_run_id=pipeline_run_id,
                    text_length=len(corrected_text),
                )
                with repository.get_session() as session:
                    existing_txt = (
                        session.query(models.TextVersion)
                        .filter(models.TextVersion.pipeline_run_id == pipeline_run_id)
                        .first()
                    )
                    if existing_txt:
                        existing_txt.text = corrected_text
                        session.commit()
                        saved_text = corrected_text
            if extraction_span is not None:
                extraction_span.update(
                    output={
                        "fields_count": len(fields),
                        "vision_fallback_used": vision_fallback_used,
                        "direct_vision": direct_vision,
                    },
                    metadata={
                        "fields_count": len(fields),
                        "vision_fallback_used": vision_fallback_used,
                        "direct_vision": direct_vision,
                        "profile_id": profile_id,
                    },
                )

        if profile_id == "rtk3":
            from ocr_platform.services.rtk3_evidence import publication_date_field

            fields["kad_publication_date"] = publication_date_field()
        fields["processing_started_at"] = (
            processing_started_at.isoformat() if processing_started_at else None
        )

        with timeline.stage("validation"), tracer.span("validation", metadata={"profile_id": profile_id}) as val_span:
            validation_status, validation_issues = validation_service.validate_fields(
                fields, profile_id, profile_config
            )
            timeline.event("validation_result", count=len(validation_issues), private={
                "status": validation_status, "issues": [{"field": i.field_name, "code": i.code,
                                                        "message": i.message, "severity": i.severity}
                                                       for i in validation_issues],
            })
            if val_span is not None:
                val_span.update(
                    output={
                        "validation_status": validation_status,
                        "issues_count": len(validation_issues),
                    },
                    metadata={
                        "validation_status": validation_status,
                        "issues_count": len(validation_issues),
                        "profile_id": profile_id,
                    },
                )

        with timeline.stage("quality_scoring"), tracer.span(
            "quality_scoring", metadata={"profile_id": profile_id}
        ) as quality_span:
            metric_names = quality_service.metric_names(profile_id, fields, profile_config.get("fields", {}))
            if profile_id == "rtk3" and validation_service.is_v2(fields):
                technical, semantic, overall = quality_service.compute_rtk3_quality_scores(
                    text, fields, profile_config["fields"],
                )
            else:
                quality_options = {}
                quality_config = profile_config.get("quality", {})
                if quality_config.get("score_required_values") or quality_config.get("score_required_fields"):
                    from ocr_platform.services.field_retries import required_names

                    key = "required_value_fields" if quality_config.get("score_required_values") else "required_fields"
                    quality_options[key] = required_names(profile_config["fields"])
                technical, semantic, overall = quality_service.compute_quality_scores(
                    text, fields, field_names=metric_names, **quality_options,
                )
            timeline.event("quality_result", private={"technical": technical, "semantic": semantic, "overall": overall})
            if quality_span is not None:
                quality_span.update(
                    output={
                        "technical_score": technical,
                        "semantic_score": semantic,
                        "overall_score": overall,
                    },
                    metadata={
                        "technical_score": technical,
                        "semantic_score": semantic,
                        "overall_score": overall,
                        "profile_id": profile_id,
                    },
                )

        with timeline.stage("save_result"), repository.get_session() as session:
            structured = models.StructuredVersion(
                document_id=document_id,
                pipeline_run_id=pipeline_run_id,
                data=fields,
            )
            session.add(structured)

            quality = models.QualityScore(
                pipeline_run_id=pipeline_run_id,
                technical_score=technical,
                semantic_score=semantic,
                overall_score=overall,
                details=None,
            )
            session.add(quality)

            run = session.get(models.PipelineRun, pipeline_run_id)
            if run:
                run.status = "done"
                run.finished_at = datetime.utcnow()
                run.last_error = None
            session.commit()

        human_review_required, human_review_reason = validation_service.review_requirement(overall, validation_issues)
        timeline.snapshot("committed", fields, review_required=human_review_required)
        timeline.event("final_text", private={"text": saved_text})
        elapsed = perf_counter() - start
        observe_pipeline_latency(profile_id, elapsed)
        inc_ingest_status(status="done", profile_id=profile_id)

        total_fields, filled_fields, field_fill_rate = quality_service.field_fill(fields, metric_names)
        validation_issue_count = len(validation_issues)
        validation_error_count = sum(
            1 for issue in validation_issues if issue.severity == "error"
        )
        validation_warning_count = sum(
            1 for issue in validation_issues if issue.severity == "warning"
        )

        timeline.event(
            "pipeline_result", validation_status, human_review_required=human_review_required,
            human_review_reason=human_review_reason,
            fields_total=total_fields, fields_filled=filled_fields, field_fill_rate=field_fill_rate,
            validation_errors=validation_error_count, validation_warnings=validation_warning_count,
            technical=technical, semantic=semantic, overall=overall,
        )
        observe_quality_score(
            profile_id=profile_id, score_type="technical", value=technical
        )
        observe_quality_score(
            profile_id=profile_id, score_type="semantic", value=semantic
        )
        observe_quality_score(
            profile_id=profile_id, score_type="overall", value=overall
        )
        observe_validation_issue_count(
            profile_id=profile_id, issues=validation_issue_count
        )
        observe_field_fill_rate(profile_id=profile_id, fill_rate=field_fill_rate)

        try:
            with mlflow_run("pipeline_request_summary"):
                mlflow_set_tag("component", "pipeline_request")
                mlflow_set_tag("pipeline_run_id", pipeline_run_id)
                mlflow_set_tag("document_id", document_id)
                mlflow_set_tag("profile_id", profile_id)
                mlflow_set_tag("detection_source", resolution.detection_source)
                mlflow_set_tag("validation_status", validation_status)
                mlflow_set_tag("content_type", content_type)
                mlflow_set_tag("source_type", source_type)
                mlflow_set_tag("resolved_document_type", resolution.document_type)
                mlflow_set_tag("detection_model", resolution.detection_model or "none")
                mlflow_set_tag("text_source", text_source)

                mlflow_log_param("text_source", text_source)
                mlflow_log_param(
                    "pipeline_steps_total", len(profile_config.get("pipeline", []))
                )
                mlflow_log_param(
                    "pipeline_steps_executed",
                    len(context.data.get("executed_steps", [])),
                )
                mlflow_log_param("fields_total", total_fields)
                mlflow_log_param("fields_filled", filled_fields)
                mlflow_log_param("validation_issue_count", validation_issue_count)
                mlflow_log_param("validation_error_count", validation_error_count)
                mlflow_log_param("validation_warning_count", validation_warning_count)
                mlflow_log_param(
                    "requested_document_type_provided",
                    int(bool(requested_document_type)),
                )

                mlflow_log_metric("pipeline_success", 1.0)
                mlflow_log_metric("latency_pipeline_ms", elapsed * 1000.0)
                mlflow_log_metric("quality_technical", technical)
                mlflow_log_metric("quality_semantic", semantic)
                mlflow_log_metric("quality_overall", overall)
                mlflow_log_metric("detection_confidence", resolution.confidence)
                mlflow_log_metric("field_fill_rate", field_fill_rate)
                mlflow_log_metric(
                    "human_review_required", float(human_review_required)
                )
                mlflow_log_metric(
                    "llm_used_for_doc_type",
                    1.0 if resolution.detection_source == "llm" else 0.0,
                )
                mlflow_log_metric(
                    "detection_fallback_used",
                    1.0 if "fallback" in resolution.detection_source else 0.0,
                )
                mlflow_log_metric("ocr_used", 1.0 if ocr_was_used else 0.0)
                mlflow_log_metric(
                    "score_final",
                    (overall * 100.0)
                    - (elapsed * 0.1)
                    - (validation_error_count * 2.0),
                )
        except Exception:
            logger.warning(
                "pipeline_summary_mlflow_failed",
                document_id=document_id,
                pipeline_run_id=pipeline_run_id,
            )

        tracer.score(name="overall_quality", value=overall)
        tracer.score(name="technical_quality", value=technical)
        tracer.score(name="semantic_quality", value=semantic)
        tracer.score(name="field_fill_rate", value=field_fill_rate)
        tracer.score(name="validation_errors", value=validation_error_count)
        tracer.score(name="human_review_required", value=int(human_review_required))
        tracer.score(name="pipeline_success", value=1)

        logger.info(
            "pipeline_completed",
            document_id=document_id,
            pipeline_run_id=pipeline_run_id,
            profile_id=profile_id,
            document_type=resolution.document_type,
            detection_source=resolution.detection_source,
            detection_model=resolution.detection_model,
            detection_confidence=resolution.confidence,
            text_source=text_source,
            executed_steps=context.data.get("executed_steps", []),
            elapsed_seconds=elapsed,
        )

        if webhook_url:
            webhook_payload = {
                "event": "pipeline_completed",
                "document_id": document_id,
                "pipeline_run_id": pipeline_run_id,
                "status": "done",
                "raw_text": text,
                "fields": {
                    name: (
                        {
                            "name": name,
                            "value": val.get("value") if isinstance(val, dict) else val,
                            "reasoning": val.get("reasoning")
                            if isinstance(val, dict)
                            else None,
                            "confidence": val.get("confidence")
                            if isinstance(val, dict)
                            else None,
                            "source": val.get("source")
                            if isinstance(val, dict)
                            else None,
                            "extraction_method": val.get("extraction_method")
                            if isinstance(val, dict)
                            else None,
                            **({"evidence": evidence} if (evidence := field_review.public_evidence(
                                profile_id, name, val)) else {}),
                        }
                    )
                    for name, val in fields.items()
                },
                "technical_quality_score": technical,
                "semantic_confidence_score": semantic,
                "overall_quality_score": overall,
                "validation_status": validation_status,
                "validation_issues": [
                    {
                        "code": issue.code,
                        "message": issue.message,
                        "field_name": issue.field_name,
                        "severity": issue.severity,
                    }
                    for issue in validation_issues
                ],
                "human_review_required": human_review_required,
                "human_review_reason": human_review_reason,
                "finished_at": datetime.utcnow().isoformat(),
            }
            await _trigger_webhook_safely(webhook_url, webhook_payload)

    except Exception as exc:
        tracer.score(name="pipeline_success", value=0)
        with repository.get_session() as session:
            run = session.get(models.PipelineRun, pipeline_run_id)
            if run:
                run.status = "failed"
                run.last_error = f"{type(exc).__name__}: {exc}"
                run.finished_at = datetime.utcnow()
                session.commit()
        inc_ingest_status(status="failed", profile_id=profile_id or "unknown")
        logger.exception(
            "pipeline_failed",
            pipeline_run_id=pipeline_run_id,
            profile_id=profile_id,
            current_step=current_step,
            error_type=type(exc).__name__,
            error_message=type(exc).__name__,
        )
        if webhook_url:
            webhook_payload = {
                "event": "pipeline_failed",
                "document_id": document_id,
                "pipeline_run_id": pipeline_run_id,
                "status": "failed",
                "error": f"{type(exc).__name__}: {exc}",
                "finished_at": datetime.utcnow().isoformat(),
            }
            await _trigger_webhook_safely(webhook_url, webhook_payload)
        raise
    finally:
        tracer.flush()
