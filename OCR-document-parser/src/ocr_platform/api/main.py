# AGENT: Все HTTP эндпоинты регистрируются здесь, в create_app(). Схемы — в schemas.py.
# AGENT: Не добавляй бизнес-логику или SQL — используй orchestration и services.

from __future__ import annotations

import base64
import hashlib
from datetime import datetime
from time import perf_counter

from fastapi import FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy.exc import IntegrityError

from ocr_platform.observability import timeline
from ocr_platform.api import schemas
from ocr_platform.config.settings import get_settings
from ocr_platform.observability.logging import configure_logging, get_logger
from ocr_platform.observability.metrics import (
    http_request_started,
    inc_request,
    observe_http_request,
)
from ocr_platform.orchestration.mlflow_backfill import backfill_pipeline_runs_to_mlflow
from ocr_platform.orchestration.router import load_all_profiles, load_profile
from ocr_platform.queueing.rabbitmq import IngestJob, publish_ingest_job
from ocr_platform.storage import file_storage, models, repository
from ocr_platform.services.quality_service import compute_rtk3_quality_scores
from ocr_platform.services.field_review import public_evidence
from ocr_platform.services.rtk3_evidence import publication_date_field
from ocr_platform.services.rtk3_validation import is_v2
from ocr_platform.services.validation_service import profile_field_issues, review_requirement, validate_fields
from ocr_platform.services.document_content_validation import validate_document_content

logger = get_logger(__name__)


def _parse_content_length(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        parsed = int(value)
    except ValueError:
        return None
    return parsed if parsed >= 0 else None


def _infer_content_type(filename: str, content_type: str) -> str:
    """Определяет content_type по имени файла или MIME."""
    ext = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
    if ext == "docx" or content_type.lower() == "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
        return "docx"
    if ext == "doc" or content_type.lower().split(";", 1)[0].strip() == "application/msword":
        return "doc"
    if ext in ("pdf",) or "pdf" in content_type.lower():
        return "pdf"
    if ext in (
        "png",
        "jpg",
        "jpeg",
        "gif",
        "bmp",
        "webp",
    ) or content_type.lower().startswith("image/"):
        return "image"
    if ext in ("txt",) or content_type.lower().startswith("text/"):
        return "text"
    return "unknown"


def _build_idempotency_key(
    content_hash: str, source_type: str, external_id: str | None
) -> str:
    raw_key = f"{content_hash}:{source_type}:{external_id or ''}"
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def _format_ts(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.isoformat()


def _resolve_initial_profile_id(requested_document_type: str | None) -> str:
    if not requested_document_type:
        return "unknown"
    try:
        from ocr_platform.orchestration.router import load_router_config

        router_cfg = load_router_config()
        mapping = router_cfg.get("document_type_to_profile", {})
        doc_type_clean = requested_document_type.strip()
        if doc_type_clean in mapping and doc_type_clean != "unknown":
            return mapping[doc_type_clean]
    except Exception:
        pass
    return "unknown"


def create_app() -> FastAPI:
    configure_logging()
    repository.init_db()
    timeline.trace_store.start()

    settings = get_settings()
    app = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        description="""
# Платформа распознавания документов (OCR / NLP)

Эта платформа позволяет извлекать структурированные данные из судебных и других документов.

## Основной процесс (Workflow)
Для получения результата вам необходимо выполнить следующие шаги:
1. **Загрузите документ** через `POST /documents/upload` (как файл) или `POST /documents/ingest` (в base64). Сохраните `pipeline_run_id` и `document_id`.
2. **Проверяйте статус** (Polling) через `GET /pipeline-runs/{pipeline_run_id}` (рекомендуется раз в 3-5 секунд). При `done` получите результат; при `failed` проверьте `last_error`.
3. **Получите результат** через `GET /documents/{document_id}/result`. Вы получите текст, поля и оценки качества. Проверьте `validation_issues` и `human_review_required`.
Полный перечень полей каждого профиля и вложенных полей РТК3 приведён в `DocumentResultResponse.fields`.
Для результата доступны примеры судебного акта, РТК3 и РТК3 с ручной проверкой.
        """.strip(),
    )

    @app.middleware("http")
    async def collect_http_metrics(request: Request, call_next):  # type: ignore[no-untyped-def]
        if request.url.path == "/metrics":
            return await call_next(request)

        method = request.method
        http_request_started(method)
        started_at = perf_counter()
        status_code = 500
        response: Response | None = None

        try:
            response = await call_next(request)
            status_code = response.status_code
            return response
        finally:
            route_object = request.scope.get("route")
            route = getattr(route_object, "path", "unmatched")
            request_size = _parse_content_length(request.headers.get("content-length"))
            response_size = (
                _parse_content_length(response.headers.get("content-length"))
                if response is not None
                else None
            )
            observe_http_request(
                method=method,
                route=route,
                status_code=status_code,
                duration_seconds=perf_counter() - started_at,
                request_size_bytes=request_size,
                response_size_bytes=response_size,
            )

    @app.get(
        "/metrics",
        tags=["Служебные"],
        include_in_schema=False,
    )
    async def prometheus_metrics() -> Response:
        """Expose API-process metrics for the internal Prometheus scraper."""
        return Response(
            content=generate_latest(),
            headers={"Content-Type": CONTENT_TYPE_LATEST},
        )

    @app.get(
        "/health",
        response_model=schemas.HealthResponse,
        tags=["Служебные"],
        include_in_schema=False,
    )
    async def health() -> schemas.HealthResponse:
        return schemas.HealthResponse(status="ok")

    @app.post(
        "/documents/ingest",
        response_model=schemas.IngestDocumentResponse,
        status_code=202,
        tags=["1. Загрузка документов"],
        summary="Шаг 1. Загрузка документа (JSON)",
        description="Загружает документ в платформу в формате base64 внутри JSON. В ответ вы получаете `pipeline_run_id`, который нужно использовать для проверки статуса на Шаге 2.",
        include_in_schema=False,
    )
    async def ingest_document(
        request: schemas.IngestDocumentRequest,
    ) -> schemas.IngestDocumentResponse:
        inc_request("/documents/ingest")

        external_id = (
            request.external_id
            or str(request.meta.get("external_id", "")).strip()
            or None
        )
        try:
            content_bytes = base64.b64decode(request.content_base64)
        except Exception as exc:
            raise HTTPException(
                status_code=400, detail="content_base64 is invalid"
            ) from exc
        try:
            validate_document_content(content_bytes, request.content_type)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        content_hash = hashlib.sha256(content_bytes).hexdigest()
        idempotency_key = request.idempotency_key or _build_idempotency_key(
            content_hash=content_hash,
            source_type=request.source_type,
            external_id=external_id,
        )
        requested_document_type = request.document_type or request.document_type_hint
        initial_profile_id = _resolve_initial_profile_id(requested_document_type)

        with repository.get_session() as session:
            existing = (
                session.query(models.IngestRequest)
                .filter(models.IngestRequest.idempotency_key == idempotency_key)
                .first()
            )
            if existing:
                run = session.get(models.PipelineRun, existing.pipeline_run_id)
                if run:
                    return schemas.IngestDocumentResponse(
                        document_id=existing.document_id,
                        pipeline_run_id=existing.pipeline_run_id,
                        status=run.status,  # type: ignore[arg-type]
                        idempotency_key=idempotency_key,
                    )

        document_id = repository.generate_id()
        pipeline_run_id = repository.generate_id()
        storage_path = file_storage.save_document_bytes(
            document_id=document_id,
            content=content_bytes,
            content_type=request.content_type,
        )

        try:
            with repository.get_session() as session:
                doc = models.Document(
                    id=document_id,
                    source_type=request.source_type,
                    document_type=requested_document_type,
                )
                session.add(doc)

                session.add(
                    models.DocumentFile(
                        document_id=document_id,
                        storage_path=storage_path,
                        file_type=request.content_type,
                    )
                )

                session.add(
                    models.PipelineRun(
                        id=pipeline_run_id,
                        document_id=document_id,
                        profile_id=initial_profile_id,
                        status="queued",
                        idempotency_key=idempotency_key,
                        webhook_url=request.webhook_url
                        or request.meta.get("webhook_url"),
                    )
                )
                session.flush()

                session.add(
                    models.IngestRequest(
                        idempotency_key=idempotency_key,
                        request_hash=content_hash,
                        source_type=request.source_type,
                        external_id=external_id,
                        document_id=document_id,
                        pipeline_run_id=pipeline_run_id,
                    )
                )
                session.commit()
        except IntegrityError:
            with repository.get_session() as session:
                existing = (
                    session.query(models.IngestRequest)
                    .filter(models.IngestRequest.idempotency_key == idempotency_key)
                    .first()
                )
                if not existing:
                    logger.exception("Unexpected IntegrityError during ingest_document")
                    raise HTTPException(
                        status_code=409, detail="duplicate ingest detected"
                    )
                run = session.get(models.PipelineRun, existing.pipeline_run_id)
                status = run.status if run else "queued"
                return schemas.IngestDocumentResponse(
                    document_id=existing.document_id,
                    pipeline_run_id=existing.pipeline_run_id,
                    status=status,  # type: ignore[arg-type]
                    idempotency_key=idempotency_key,
                )

        try:
            with timeline.scope(pipeline_run_id, document=document_id):
                timeline.event("accepted", private={"document_id": document_id})
                publish_ingest_job(IngestJob(pipeline_run_id=pipeline_run_id, attempt=0))
        except Exception as exc:
            with repository.get_session() as session:
                run = session.get(models.PipelineRun, pipeline_run_id)
                if run:
                    run.status = "failed"
                    run.last_error = f"queue_publish_failed: {exc}"
                    run.finished_at = datetime.utcnow()
                    session.commit()
            with timeline.scope(pipeline_run_id, document=document_id):
                timeline.event("publish", "error")
            logger.exception("ingest_enqueue_failed", pipeline_run_id=pipeline_run_id)
            raise HTTPException(
                status_code=503, detail="failed to enqueue pipeline run"
            ) from exc

        logger.info(
            "ingest_enqueued",
            document_id=document_id,
            pipeline_run_id=pipeline_run_id,
            source_type=request.source_type,
            content_type=request.content_type,
            has_document_type=bool(request.document_type),
            has_document_type_hint=bool(request.document_type_hint),
        )
        return schemas.IngestDocumentResponse(
            document_id=document_id,
            pipeline_run_id=pipeline_run_id,
            status="queued",
            idempotency_key=idempotency_key,
        )

    @app.post(
        "/documents/upload",
        response_model=schemas.IngestDocumentResponse,
        status_code=202,
        tags=["1. Загрузка документов"],
        summary="Шаг 1. Загрузка документа (Файл)",
        description=(
            "Загрузка документа файлом (`multipart/form-data`), без base64. "
            "Возвращает `pipeline_run_id` для проверки статуса на Шаге 2."
        ),
    )
    async def upload_document(
        file: UploadFile = File(..., description="PDF, изображение, текстовый файл, DOCX или DOC"),
        source_type: str = Form(
            "external", description="Источник: crm, email, portal, external, other"
        ),
        document_type: str = Form(
            ...,
            description=schemas.DOCUMENT_TYPE_DESCRIPTION,
        ),
        idempotency_key: str = Form(..., description="Уникальный ключ для каждой новой загрузки. Повтор того же ключа возвращает прежний документ и запуск."),
        external_id: str | None = Form(None, description="Внешний идентификатор"),
        webhook_url: str | None = Form(
            None, description="URL для отправки вебхука по готовности"
        ),
    ) -> schemas.IngestDocumentResponse:
        inc_request("/documents/upload")

        content_bytes = await file.read()
        if not content_bytes:
            raise HTTPException(status_code=400, detail="file is empty")

        content_type = _infer_content_type(file.filename or "", file.content_type or "")
        if content_type not in ("pdf", "image", "text", "docx", "doc"):
            raise HTTPException(
                status_code=400,
                detail=f"unsupported file type: {file.filename or file.content_type}. Use pdf, image (png/jpg), text, docx, or doc.",
            )
        try:
            validate_document_content(content_bytes, content_type)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        source_type = source_type.strip().lower() or "external"
        if source_type not in ("crm", "email", "portal", "external", "other"):
            source_type = "external"

        content_hash = hashlib.sha256(content_bytes).hexdigest()
        requested_document_type = document_type.strip()
        initial_profile_id = _resolve_initial_profile_id(requested_document_type)

        with repository.get_session() as session:
            existing = (
                session.query(models.IngestRequest)
                .filter(models.IngestRequest.idempotency_key == idempotency_key)
                .first()
            )
            if existing:
                run = session.get(models.PipelineRun, existing.pipeline_run_id)
                if run:
                    return schemas.IngestDocumentResponse(
                        document_id=existing.document_id,
                        pipeline_run_id=existing.pipeline_run_id,
                        status=run.status,  # type: ignore[arg-type]
                        idempotency_key=idempotency_key,
                    )

        document_id = repository.generate_id()
        pipeline_run_id = repository.generate_id()
        storage_path = file_storage.save_document_bytes(
            document_id=document_id,
            content=content_bytes,
            content_type=content_type,
        )

        try:
            with repository.get_session() as session:
                doc = models.Document(
                    id=document_id,
                    source_type=source_type,
                    document_type=requested_document_type,
                )
                session.add(doc)
                session.add(
                    models.DocumentFile(
                        document_id=document_id,
                        storage_path=storage_path,
                        file_type=content_type,
                    )
                )
                session.add(
                    models.PipelineRun(
                        id=pipeline_run_id,
                        document_id=document_id,
                        profile_id=initial_profile_id,
                        status="queued",
                        idempotency_key=idempotency_key,
                        webhook_url=webhook_url,
                    )
                )
                session.flush()

                session.add(
                    models.IngestRequest(
                        idempotency_key=idempotency_key,
                        request_hash=content_hash,
                        source_type=source_type,
                        external_id=external_id,
                        document_id=document_id,
                        pipeline_run_id=pipeline_run_id,
                    )
                )
                session.commit()
        except IntegrityError:
            with repository.get_session() as session:
                existing = (
                    session.query(models.IngestRequest)
                    .filter(models.IngestRequest.idempotency_key == idempotency_key)
                    .first()
                )
                if existing:
                    run = session.get(models.PipelineRun, existing.pipeline_run_id)
                    status = run.status if run else "queued"
                    return schemas.IngestDocumentResponse(
                        document_id=existing.document_id,
                        pipeline_run_id=existing.pipeline_run_id,
                        status=status,  # type: ignore[arg-type]
                        idempotency_key=idempotency_key,
                    )
            logger.exception("Unexpected IntegrityError during upload_document")
            raise HTTPException(status_code=409, detail="duplicate ingest detected")

        try:
            with timeline.scope(pipeline_run_id, document=document_id):
                timeline.event("accepted", private={"document_id": document_id})
                publish_ingest_job(IngestJob(pipeline_run_id=pipeline_run_id, attempt=0))
        except Exception as exc:
            with repository.get_session() as session:
                run = session.get(models.PipelineRun, pipeline_run_id)
                if run:
                    run.status = "failed"
                    run.last_error = f"queue_publish_failed: {exc}"
                    run.finished_at = datetime.utcnow()
                    session.commit()
            with timeline.scope(pipeline_run_id, document=document_id):
                timeline.event("publish", "error")
            logger.exception("ingest_enqueue_failed", pipeline_run_id=pipeline_run_id)
            raise HTTPException(
                status_code=503, detail="failed to enqueue pipeline run"
            ) from exc

        logger.info(
            "ingest_uploaded",
            document_id=document_id,
            pipeline_run_id=pipeline_run_id,
            source_type=source_type,
            content_type=content_type,
            file_size=len(content_bytes),
        )
        return schemas.IngestDocumentResponse(
            document_id=document_id,
            pipeline_run_id=pipeline_run_id,
            status="queued",
            idempotency_key=idempotency_key,
        )

    @app.get(
        "/pipeline-runs/{pipeline_run_id}",
        response_model=schemas.PipelineRunStatusResponse,
        tags=["2. Статус обработки"],
        summary="Шаг 2. Проверка статуса (Polling)",
        description="Проверяет статус асинхронной задачи по `pipeline_run_id`. Рекомендуется опрашивать этот метод с задержкой (например, раз в 3-5 секунд), пока статус не станет `done`.",
    )
    async def get_pipeline_run_status(
        pipeline_run_id: str,
    ) -> schemas.PipelineRunStatusResponse:
        inc_request("/pipeline-runs/status")
        with repository.get_session() as session:
            run = session.get(models.PipelineRun, pipeline_run_id)
            if not run:
                raise HTTPException(status_code=404, detail="pipeline run not found")
            return schemas.PipelineRunStatusResponse(
                pipeline_run_id=run.id,
                document_id=run.document_id,
                profile_id=run.profile_id,
                status=run.status,  # type: ignore[arg-type]
                retry_count=run.retry_count,
                created_at=run.created_at.isoformat(),
                started_at=_format_ts(run.started_at),
                finished_at=_format_ts(run.finished_at),
                last_error=run.last_error,
            )

    @app.get(
        "/documents/{document_id}/result",
        response_model=schemas.DocumentResultResponse,
        tags=["3. Получение результата"],
        summary="Шаг 3. Получение извлеченных данных",
        description="Возвращает извлеченные поля (например, ФИО должника, номер дела), сырой текст и оценки качества. Вызывайте этот метод только после того, как статус обработки на Шаге 2 стал `done`.",
    )
    async def get_result(document_id: str) -> schemas.DocumentResultResponse:
        inc_request("/documents/result")
        with repository.get_session() as session:
            doc = session.get(models.Document, document_id)
            if not doc:
                raise HTTPException(status_code=404, detail="document not found")

            run = (
                session.query(models.PipelineRun)
                .filter(models.PipelineRun.document_id == document_id)
                .order_by(models.PipelineRun.created_at.desc())
                .first()
            )
            if not run:
                raise HTTPException(status_code=404, detail="pipeline run not found")

            text_version = (
                session.query(models.TextVersion)
                .filter(models.TextVersion.pipeline_run_id == run.id)
                .order_by(models.TextVersion.id.desc())
                .first()
            )
            structured = (
                session.query(models.StructuredVersion)
                .filter(models.StructuredVersion.pipeline_run_id == run.id)
                .order_by(models.StructuredVersion.id.desc())
                .first()
            )
            quality = (
                session.query(models.QualityScore)
                .filter(models.QualityScore.pipeline_run_id == run.id)
                .order_by(models.QualityScore.id.desc())
                .first()
            )

        raw_text_version_id = str(text_version.id) if text_version else None
        structured_version_id = str(structured.id) if structured else None

        fields = {}
        data_dict = {}
        if structured and structured.data:
            data_dict = structured.data
            if isinstance(data_dict, str):
                import json

                try:
                    data_dict = json.loads(data_dict)
                except Exception:
                    data_dict = {}
            if isinstance(data_dict, dict):
                if data_dict and run.profile_id == "rtk3":
                    data_dict = {**data_dict, "kad_publication_date": publication_date_field()}
                for name, value in data_dict.items():
                    if isinstance(value, dict):
                        fields[name] = schemas.FieldValue(
                            name=name,
                            value=value.get("value"),
                            reasoning=value.get("reasoning"),
                            confidence=value.get("confidence"),
                            source=value.get("source"),
                            extraction_method=value.get("extraction_method"),
                            evidence=public_evidence(run.profile_id, name, value),
                        )
                    else:
                        fields[name] = schemas.FieldValue(name=name, value=value)

        technical = quality.technical_score if quality else None
        semantic = quality.semantic_score if quality else None
        overall = quality.overall_score if quality else None
        if run.profile_id == "rtk3" and text_version and isinstance(data_dict, dict) and is_v2(data_dict):
            technical, semantic, overall = compute_rtk3_quality_scores(
                text_version.text or "", data_dict, load_profile("rtk3")["fields"],
            )

        # Current workers store JSON objects. Older JSON strings can contain only
        # a subset of the profile and retain their original profile-only checks.
        config = load_all_profiles().get(run.profile_id)
        if structured and isinstance(structured.data, dict) and config:
            validation_data = {
                name: value if isinstance(value, dict) else {"value": value}
                for name, value in data_dict.items()
            }
            validation_status, validation_issues = validate_fields(validation_data, run.profile_id, config)
        else:
            validation_status = "ok" if fields else "errors"
            validation_issues = (
                profile_field_issues(data_dict, run.profile_id) if isinstance(data_dict, dict) else []
            )
            if validation_issues:
                validation_status = ("warnings" if run.profile_id == "rtk3"
                                     and all(issue.severity != "error" for issue in validation_issues) else "errors")
        human_review_required, human_review_reason = review_requirement(overall, validation_issues)

        return schemas.DocumentResultResponse(
            document_id=document_id,
            pipeline_run_id=run.id,
            raw_text_version_id=raw_text_version_id,
            structured_version_id=structured_version_id,
            raw_text=text_version.text if text_version else None,
            fields=fields,
            technical_quality_score=technical,
            semantic_confidence_score=semantic,
            overall_quality_score=overall,
            validation_status=validation_status,  # type: ignore[arg-type]
            validation_issues=validation_issues,
            human_review_required=human_review_required,
            human_review_reason=human_review_reason,
        )

    @app.post(
        "/mlflow/backfill",
        response_model=schemas.MlflowBackfillResponse,
        tags=["Служебные"],
        summary="Админ: Бэкфилл в MLflow",
        description="Синхронизирует исторические запуски с MLflow для аналитики. Не используется в основном бизнес-процессе.",
        include_in_schema=False,
    )
    async def mlflow_backfill(
        request: schemas.MlflowBackfillRequest,
    ) -> schemas.MlflowBackfillResponse:
        inc_request("/mlflow/backfill")
        try:
            result = backfill_pipeline_runs_to_mlflow(
                limit=request.limit, force=request.force
            )
        except Exception as exc:
            logger.exception("mlflow_backfill_failed")
            raise HTTPException(
                status_code=500, detail=f"mlflow backfill failed: {exc}"
            ) from exc

        return schemas.MlflowBackfillResponse(
            total_candidates=result.total_candidates,
            processed=result.processed,
            logged=result.logged,
            skipped_existing=result.skipped_existing,
            skipped_incomplete=result.skipped_incomplete,
            failed=result.failed,
            logged_run_ids=result.logged_run_ids,
            failed_items=[
                schemas.MlflowBackfillFailedItem(
                    pipeline_run_id=item["pipeline_run_id"],
                    error=item["error"],
                )
                for item in result.failed_items
            ],
        )

    default_openapi = app.openapi

    def openapi_with_response_examples() -> dict:
        document = default_openapi()
        # FastAPI's OpenAPI encoding removes None recursively. Insert examples
        # afterwards so nullable values remain visible as JSON null in Swagger.
        response = document["paths"]["/documents/{document_id}/result"]["get"]["responses"]["200"]
        response["content"]["application/json"]["examples"] = schemas.DOCUMENT_RESULT_EXAMPLES
        return document

    app.openapi = openapi_with_response_examples
    return app


app = create_app()
