"""Synthetic gateway failures through the trace, notification formatter and outbox."""
import json
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from ocr_platform.observability import timeline
from ocr_platform.observability.quality_signals import Diagnostics
from ocr_platform.orchestration import router, run_processor
from ocr_platform.storage import models, repository, trace_store


@pytest.fixture
def alerts(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from admin_ops import tesseract_alerts

    return tesseract_alerts


@pytest.fixture
def incident_db(monkeypatch, tmp_path):
    engine = create_engine("sqlite:///" + str(tmp_path / "test.db"))
    models.Base.metadata.create_all(engine)
    monkeypatch.setattr(repository, "SessionLocal", sessionmaker(bind=engine))
    settings = timeline.get_settings()
    monkeypatch.setattr(settings, "trace_dir", str(tmp_path / "events"))
    monkeypatch.setattr(settings, "trace_key_dir", str(tmp_path / "keys"))
    monkeypatch.setattr(settings, "trace_min_free_mb", 0)
    monkeypatch.setattr(trace_store, "start", lambda: None)
    monkeypatch.setattr(run_processor, "get_pipeline_tracer", MagicMock())
    monkeypatch.setattr(run_processor, "mlflow_run", lambda *a: nullcontext())
    for name in ("mlflow_log_metric", "mlflow_log_param", "mlflow_log_text", "mlflow_set_tag"):
        monkeypatch.setattr(run_processor, name, MagicMock())
    run, doc = str(uuid4()), str(uuid4())
    with repository.get_session() as db:
        db.add(models.Document(id=doc, source_type="external", document_type="court_decision"))
        db.add(models.DocumentFile(document_id=doc, storage_path="fake.txt", file_type="text"))
        db.add(models.PipelineRun(id=run, document_id=doc, profile_id="court_decision_ru"))
        db.add(models.TextVersion(document_id=doc, pipeline_run_id=run, text="PRIVATE synthetic text"))
        db.commit()
    yield run
    engine.dispose()


@pytest.mark.asyncio
async def test_partial_court_result_notifies_once_after_commit(incident_db, alerts, tmp_path, monkeypatch):
    from ocr_platform.storage import trace_report

    async def extract(**kwargs):
        assert kwargs["profile_id"] == "court_decision_ru"
        failures = []
        for model in ("primary", "backup"):
            timeline.model_outcome("gateway", failures, model, error="empty_fields")
        timeline.model_outcome("gateway", failures, "backup", exhausted=True)
        missing = {"debtor_snils", "application_acceptance_date", "next_session_time", "court_hearing_address"}
        fields = {k: {"value": None if k in missing else "PRIVATE", "confidence": 0.9}
                  for k in kwargs["profile_config"]["fields"]}
        fields["debtor_snils"]["llm_failure"] = "PRIVATE details"
        fields["procedure_end_date_is_calculated"]["value"] = False
        fields["procedure_duration_months"]["value"] = 0
        return fields

    monkeypatch.setattr(run_processor.document_intel_service, "simple_extract_fields", extract)
    run = incident_db
    with timeline.scope(run):
        await run_processor._process_pipeline_run_impl(run)
    trace_store.deliver(tmp_path / "events")
    report, = trace_report.find(run)
    assert report["status"] == "done"
    events = [e for e in report["events"] if e["step"] == "quality_signal"]
    assert "PRIVATE" not in json.dumps(events)
    summary, = [e for e in events if e["status"] == "result_summary"]
    assert summary["count"] == 27 and summary["after"] == 23
    assert summary["names"] == ["debtor_snils"] and summary["review"] is True
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    # Match the aliases and JSON text casts from ops_quality_signals.
    rows = [dict(e, route=e["status"], status="done", pipeline_run_id=run, profile_id=report["profile"],
                 delivery_id=e["delivery"], primary_model=e.get("primary"), detected=now, started_at=now,
                 pages=str(e.get("count")), populated_after=str(e.get("after")), review=str(e.get("review")).lower())
            for e in events if e["status"] in ("exhausted", "result_summary")]
    assert alerts.quality_notifications([r for r in rows if r["route"] == "exhausted"], now) == []
    pending = alerts.quality_notifications(rows, now)
    settings = SimpleNamespace(allowed_admin_ids=[1], state_path=tmp_path / "bot.sqlite3", timezone="UTC")
    bot = SimpleNamespace(settings=settings, send=AsyncMock())
    await alerts.deliver(bot, pending)
    await alerts.deliver(bot, pending)
    bot.send.assert_awaited_once()
    message = bot.send.await_args.args[1]
    assert message.startswith("#OCR0001 🟠 Не заполнено обязательное поле «СНИЛС должника»")
    assert "Сохранено 23 из 27 полей · требуется ручная сверка" in message
    assert "Повторов 1 · backup" in message and f"/trace {run}" in message
    assert "PRIVATE" not in message and "Сбой на этапе извлечения" not in message


@pytest.mark.parametrize("route,saved,review,headline", [
    ("exhausted", 0, "true", "🔴 Документ обработан без заполненных полей"),
    ("recovered", 3, "false", "🟠 Ответ принят после повтора"),
    ("gateway_failed", 2, "false", "🟠 Запрос к модели не дал результата"),
])
def test_result_severity_and_delivery_matching(alerts, route, saved, review, headline):
    now = datetime(2026, 1, 1)
    row = dict(route=route, pipeline_run_id="run", delivery_id="delivery", status="done",
               detected=now, finished_at=now, started_at=now, retry="1")
    summary = dict(row, route="result_summary", pages="3", populated_after=str(saved), review=review, names=[])
    assert not alerts.quality_notifications([row, dict(summary, delivery_id="other"),
                                            dict(summary, pipeline_run_id="other")], now)
    failed, = alerts.quality_notifications([summary, dict(row, status="failed")], now)
    failure = alerts.format_event(failed, timezone.utc)
    assert failure.startswith("🔴 Попытка обработки завершилась ошибкой")
    assert f"Сохранено {saved} из 3 полей" in failure
    ready, = alerts.quality_notifications([summary, row], now)
    message = alerts.format_event(ready, timezone.utc)
    assert message.startswith(headline)
    assert f"Сохранено {saved} из 3 полей" in message
    assert ("требуется ручная сверка" in message) == (review == "true")


def test_bounded_wait_and_legacy_events(alerts):
    now = datetime(2026, 1, 1)
    row = dict(route="exhausted", status="running", detected=now, started_at=now, pipeline_run_id="run")
    assert not alerts.quality_notifications([row], now + timedelta(seconds=59))
    legacy, = alerts.quality_notifications([row], now + timedelta(seconds=60))
    assert "Сводка по сохранённым полям недоступна" in alerts.format_event(legacy, timezone.utc)
    failed, = alerts.quality_notifications([dict(row, status="failed")], now)
    assert alerts.format_event(failed, timezone.utc).startswith("🔴 Попытка обработки завершилась ошибкой")
    done = dict(row, status="done", finished_at=now)
    assert alerts.quality_notifications([done], now + timedelta(seconds=4)) == [done]
    unsafe = dict(row, result_filled="2", result_total="4", missing_required=["debtor_inn", "PRIVATE", "case_number"])
    message = alerts.format_event(unsafe, timezone.utc)
    assert "ИНН должника, Номер дела" in message and "PRIVATE" not in message
    assert "PRIVATE" not in alerts.format_event(dict(unsafe, result_total="PRIVATE"), timezone.utc)
    review = dict(row, result_filled="8", result_total="9", missing_required=["review_required"], result_review=True)
    assert "«Требуется отзыв»\nСохранено 8 из 9 полей · требуется ручная сверка" in alerts.format_event(review, timezone.utc)


@pytest.mark.parametrize("profile", ["court_decision_ru", "passport_main", "passport_registration",
                                    "bankruptcy_application", "procedure_completion", "financial_manager_report",
                                    "rtk", "rtk2", "rtk3", "unknown"])
def test_profile_counts_only_declared_fields(profile, alerts):
    from admin_ops.incident_text import FIELD_LABELS

    config = router.load_profile(profile)
    diag = Diagnostics()
    diag.observe("profile", {"profile_id": profile, "configuration": config})
    assert diag.result_summary({}, False) is None
    diag.has_model_incident = True
    fields = {"processing_started_at": "PRIVATE", "untrusted": {"value": "PRIVATE"}}
    if not config["fields"]:
        assert diag.result_summary(fields, True) is None
        return
    assert diag.required <= FIELD_LABELS.keys()
    if profile == "bankruptcy_application":
        fields["passport_number"] = {"passport_kind": "foreign", "value": "PRIVATE"}
    summary = diag.result_summary(fields, True)
    assert summary["count"] == len(set(config["fields"]) - {"kad_publication_date"})
    assert summary["after"] == int(profile == "bankruptcy_application")
    assert "PRIVATE" not in json.dumps(summary)
    if profile == "bankruptcy_application":
        assert not {"passport_series", "department_code", "passport_number"}.intersection(summary["names"])


@pytest.mark.asyncio
async def test_failed_result_commit_does_not_publish_summary(incident_db, tmp_path, monkeypatch):
    from ocr_platform.storage import trace_report

    async def extract(**kwargs):
        failures = []
        timeline.model_outcome("gateway", failures, "primary", error="empty_fields")
        timeline.model_outcome("gateway", failures, "primary", exhausted=True)
        return {key: {"value": None} for key in kwargs["profile_config"]["fields"]}

    session_class = repository.SessionLocal.class_
    commit = session_class.commit

    def fail_result(session):
        if any(isinstance(row, models.PipelineRun) and row.status == "done" for row in session.dirty):
            raise RuntimeError("synthetic commit failure")
        return commit(session)

    callback = AsyncMock()
    monkeypatch.setattr(run_processor, "_trigger_webhook_safely", callback)
    monkeypatch.setattr(run_processor.document_intel_service, "simple_extract_fields", extract)
    with repository.get_session() as db:
        db.get(models.PipelineRun, incident_db).webhook_url = "https://callback.invalid/ocr"
        db.commit()
    monkeypatch.setattr(session_class, "commit", fail_result)
    with pytest.raises(RuntimeError, match="synthetic commit failure"), timeline.scope(incident_db):
        await run_processor._process_pipeline_run_impl(incident_db)
    with repository.get_session() as db:
        assert db.get(models.PipelineRun, incident_db).status == "failed"
        assert not db.query(models.StructuredVersion).count()
        assert not db.query(models.QualityScore).count()
    trace_store.deliver(tmp_path / "events")
    report, = trace_report.find(incident_db)
    assert any(e["status"] == "exhausted" for e in report["events"])
    assert not any(e["status"] == "result_summary" or e["step"] == "pipeline_result" for e in report["events"])
    callback.assert_awaited_once()
    assert callback.await_args.args[1]["event"] == "pipeline_failed"
