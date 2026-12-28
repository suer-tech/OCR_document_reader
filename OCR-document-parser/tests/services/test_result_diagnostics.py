"""Shared result metrics, secure traces and API delivery. No live transports."""
import json
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from ocr_platform.observability import timeline
from ocr_platform.orchestration import mlflow_backfill, router
from ocr_platform.orchestration import run_processor as worker
from ocr_platform.services import document_intel_service, extraction_agent
from ocr_platform.services.quality_service import (
    compute_quality_scores,
    field_fill,
    metric_names,
)
from ocr_platform.storage import models, repository, trace_store
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from test_profile_recovery import agent_transport, rtk2_answer
from test_rtk2_contract import TEXT, fields, guard_contract, worker_result


@pytest.mark.parametrize("profile", sorted(router.load_all_profiles()))
def test_profile_fill(profile):
    config = router.load_profile(profile)["fields"]
    keys = set(config) - {"kad_publication_date"}
    data = {name: {"value": False} for name in keys}
    n = len(keys)
    expected = 1.0 if n else 0.0
    assert metric_names(profile, data, config) == keys
    assert field_fill(data, config) == (n, n, expected)
    before = compute_quality_scores("text", data)
    data.update(processing_started_at="2026-12-28", _raw_text="PRIVATE", kad_publication_date={"value": None})
    assert compute_quality_scores("text", data) == before == (0.8, expected, (0.8 + expected) / 2)
    data["unconfigured"] = {"value": "PRIVATE"}
    assert field_fill(data, config) == (n, n, expected)
    assert compute_quality_scores("text", data, field_names=config) == before
    for key in keys:
        item = data.pop(key)
        assert field_fill(data, config) == (n, n - 1, (n - 1) / n)
        data[key] = item


def test_legacy_rtk3_fill():
    from ocr_platform.observability.quality_signals import Diagnostics
    from test_rtk3_claimed_amount import claim
    from test_rtk3_claimed_amount import fields as legacy

    data = legacy(1000000.0, [claim(850000.0, "1000000.00")])
    config = router.load_profile("rtk3")
    names = metric_names("rtk3", data, config["fields"])
    assert names == set(data) and field_fill(data, names) == (6, 6, 1.0)
    data.pop("grounds")
    assert field_fill(data, metric_names("rtk3", data, config["fields"])) == (6, 5, 5 / 6)
    diag = Diagnostics(has_model_incident=True)
    diag.observe("profile", {"profile_id": "rtk3", "configuration": config})
    diag.observe("fields", {"reason": "committed", "fields": data})
    assert diag.result_summary(data, False) == {"count": 6, "after": 5, "names": [], "review": False}


def test_empty_values_and_special_scores():
    data = {str(i): {"value": v} for i, v in enumerate([False, 0, " ", [None, " "], {}, None, [{"x": 0}]])}
    assert field_fill(data, data) == (7, 3, 3 / 7)
    values = {"a": {"value": False, "confidence": .8}, "b": {"value": 0, "validation_issue": "rejected"}}
    assert compute_quality_scores("text", values, required_fields=set(values))[1] == .4
    assert compute_quality_scores("text", values, required_value_fields=set(values))[1] == .5


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["complete", "local", "jev"])
async def test_committed_result(monkeypatch, tmp_path, mode):
    data = fields()
    data["case_number"] = guard_contract(TEXT, fields())["case_number"]
    data["decision_date"] = {"value": "04.09.2026"}
    data["review_required"] = {"value": False}
    if mode != "complete":
        data["creditor_application_date"] = {"value": None}
    if mode == "jev":
        data["creditor_application_date"]["presence_check"] = {"status": "absent"}
    reason = {"local": "rtk2_requires_review", "jev": "jev_field_requires_review"}.get(mode)
    review = mode != "complete"
    count = 9 - int(review)
    records = []
    monkeypatch.setattr(document_intel_service, "simple_extract_fields", AsyncMock(return_value=data))
    monkeypatch.setattr(worker, "observe_field_fill_rate", MagicMock())
    monkeypatch.setattr(timeline.get_settings(), "trace_dir", str(tmp_path))
    monkeypatch.setattr(trace_store, "append", lambda record, private: records.append(record))
    with timeline.scope(str(uuid4())):
        returned, sent, stored = await worker_result(monkeypatch, tmp_path, TEXT)
    assert stored["review_required"]["value"] is False
    for public in (returned, sent):
        assert public["validation_status"] == ("errors" if review else "ok")
        assert public["human_review_required"] is review and public["human_review_reason"] == reason
        assert public["semantic_confidence_score"] == count / 9
        assert public["overall_quality_score"] == (0.8 + count / 9) / 2 >= .75
    worker.observe_field_fill_rate.assert_called_once_with(profile_id="rtk2", fill_rate=count / 9)
    worker.mlflow_log_metric.assert_any_call("human_review_required", float(review))
    worker.mlflow_log_metric.assert_any_call("field_fill_rate", count / 9)
    worker.mlflow_log_param.assert_any_call("fields_total", 9)
    worker.mlflow_log_param.assert_any_call("fields_filled", count)
    tracer = worker.get_pipeline_tracer.return_value
    tracer.score.assert_any_call(name="human_review_required", value=int(review))
    tracer.score.assert_any_call(name="field_fill_rate", value=count / 9)
    committed, = [r["payload"] for r in records if r["step_name"] == "fields"
                  and "human_review_required" in r["payload"]]
    assert committed["human_review_required"] is review
    result, = [r for r in records if r["step_name"] == "pipeline_result"]
    assert result["status"] == returned["validation_status"]
    assert result["payload"].items() >= {
        "human_review_required": review, "human_review_reason": reason, "fields_total": 9,
        "fields_filled": count, "field_fill_rate": count / 9, "validation_errors": int(review),
        "validation_warnings": 0, "technical": .8, "semantic": count / 9,
        "overall": returned["overall_quality_score"],
    }.items()
    assert any(r["step_name"] == "duplicate_done" for r in records)
    assert not any(r["status"] == "result_summary" for r in records)


@pytest.mark.asyncio
async def test_common_required_issue_reaches_get(monkeypatch, tmp_path):
    data = {
        "case_number": {"value": "А71-8761/2026"}, "creditor": fields()["creditor_name"],
        "creditor_inn": {"value": None}, "claims_amount": {"value": "120000.00"},
        "grounds": {"value": None},
    }
    monkeypatch.setattr(document_intel_service, "simple_extract_fields", AsyncMock(return_value=data))
    returned, sent, _ = await worker_result(monkeypatch, tmp_path, TEXT, "rtk")
    for result in (returned, sent):
        assert result["validation_status"] == "errors"
        issue, = result["validation_issues"]
        assert (issue["field_name"], issue["code"]) == ("grounds", "missing_required_field")
        assert result["human_review_reason"] == "low_quality_or_missing_fields"


def test_trace_filters(monkeypatch, tmp_path):
    records = []
    monkeypatch.setattr(trace_store, "append", lambda record, private: records.append(record))
    monkeypatch.setattr(timeline.get_settings(), "trace_dir", str(tmp_path))
    timeline.snapshot("committed", {}, review_required=True)
    assert not records
    with timeline.scope(str(uuid4())):
        timeline.snapshot("extracted", {}, review_required=True)
        timeline.snapshot("committed", {}, review_required="PRIVATE")
        timeline.event("pipeline_result", "errors", human_review_required=True,
                       human_review_reason="PRIVATE", technical="PRIVATE", raw_text="PRIVATE")
        for value in (None, "unrecognized PRIVATE"):
            clean = timeline.public_log(None, "warning", {"event": value, "step": "PRIVATE"})
            assert clean["event"] == "pipeline_diagnostic" and clean["step"] == "processing"
            assert clean["category"] == "warning" and "PRIVATE" not in repr(clean)
        clean = timeline.public_log(None, "error", {"event": "worker_failed", "error_code": "PRIVATE"})
        assert clean["event"] == "worker_failed" and clean["error_code"] == "model_error"
    assert all("human_review_required" not in r["payload"] for r in records[:2])
    assert records[-1]["payload"]["human_review_reason"] == "validation_message"
    assert "PRIVATE" not in json.dumps(records)


@pytest.mark.asyncio
async def test_agent_operations(monkeypatch, tmp_path, field_judge):
    logs = []
    monkeypatch.setattr(timeline.get_settings(), "trace_dir", str(tmp_path))
    monkeypatch.setattr(trace_store, "append", lambda *args: None)
    logger = MagicMock()
    logger.info.side_effect = lambda event, **kw: logs.append(timeline.public_log(None, "info", dict(event=event, **kw)))
    monkeypatch.setattr(extraction_agent, "logger", logger)
    calls = agent_transport(monkeypatch, [rtk2_answer()])
    with timeline.scope(str(uuid4())), timeline.stage("entity_extraction"):
        await document_intel_service.simple_extract_fields(TEXT, router.load_profile("rtk2"), "rtk2", "run", "doc")
        logs.append(timeline.public_log(None, "info", {"event": "Field PRIVATE already populated", "value": TEXT}))
    assert calls
    categories = {e["category"] for e in logs if e["event"] == "pipeline_diagnostic" and e["step"] == "entity_extraction"}
    assert {"provider_resolved", "agent_settings", "combined_extraction", "field_already_populated"} <= categories
    assert all(token not in repr(logs) for token in ("PRIVATE", "Иванов", "creditor_name", "https://"))


def test_historical_backfill_and_get(monkeypatch):
    from ocr_platform.api.main import app

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    models.Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(repository, "get_session", sessions)
    monkeypatch.setattr(repository, "init_db", lambda: None)
    publish = MagicMock()
    monkeypatch.setattr(mlflow_backfill, "mlflow_log_payload_sync", publish)
    with sessions() as db:
        for profile in ("rtk2", "retired"):
            db.add(models.Document(id=profile, source_type="external"))
            db.add(models.PipelineRun(id=profile, document_id=profile, profile_id=profile, status="done"))
            db.add(models.StructuredVersion(document_id=profile, pipeline_run_id=profile, data={
                "processing_started_at": "2026-01-01", "review_required": {"value": False},
                "extra": {"value": "PRIVATE"},
            }))
            db.add(models.QualityScore(pipeline_run_id=profile, overall_score=.82))
        for key, raw in (("encoded", json.dumps({"review_required": False})), ("broken", "{")):
            db.add(models.Document(id=key, source_type="external"))
            db.add(models.PipelineRun(id=key, document_id=key, profile_id="rtk2", status="done"))
            db.add(models.StructuredVersion(document_id=key, pipeline_run_id=key, data=raw))
        db.commit()
    result = mlflow_backfill.backfill_pipeline_runs_to_mlflow(limit=4, force=True)
    assert (result.logged, result.skipped_incomplete) == (2, 2)
    assert set(result.logged_run_ids) == {"rtk2", "encoded"}
    payloads = {c.kwargs["tags"]["pipeline_run_id"]: c.kwargs for c in publish.call_args_list}
    for key in ("encoded", "rtk2"):
        params = payloads[key]["params"]
        assert (params["fields_filled"], params["fields_total"]) == ("1", "9")
        assert dict(payloads[key]["metrics"])["field_fill_rate"] == 1 / 9
    assert dict(payloads["rtk2"]["metrics"])["quality_overall"] == .82
    with TestClient(app) as client:
        response = client.get("/documents/retired/result")
        assert response.status_code == 200 and response.json()["validation_status"] == "ok"
        assert response.json()["overall_quality_score"] == .82
        for key in ("rtk2", "encoded"):
            partial = client.get(f"/documents/{key}/result").json()
            assert partial["validation_status"] == "errors" and partial["human_review_required"]
        props = client.get("/openapi.json").json()["components"]["schemas"]["DocumentResultResponse"]["properties"]
        assert "jev_field_requires_review" in props["human_review_reason"]["description"]
        assert "processing_started_at" in props["semantic_confidence_score"]["description"]
    engine.dispose()
