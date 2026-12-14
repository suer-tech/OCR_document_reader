"""All inputs are synthetic. Network access is blocked by tests/conftest.py."""
import asyncio
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass
from unittest.mock import MagicMock
from uuid import uuid4

import httpx
import pytest
from cryptography.exceptions import InvalidTag
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from ocr_platform.config.settings import get_settings
from ocr_platform.observability import timeline, trace_http
from ocr_platform.services.field_retries import merge_missing
from ocr_platform.storage import models, repository, trace_report, trace_store


@dataclass
class Archive:
    root: object
    run: str
    document: str


@pytest.fixture
def archive(tmp_path, monkeypatch):
    cfg = get_settings()
    root = tmp_path / "events"
    monkeypatch.setattr(cfg, "trace_dir", str(root))
    monkeypatch.setattr(cfg, "trace_key_dir", str(tmp_path / "key"))
    monkeypatch.setattr(cfg, "trace_min_free_mb", 0)
    monkeypatch.setattr(cfg, "trace_prices_json", '{"test":{"input":1,"output":2}}')
    monkeypatch.setattr(trace_store, "start", lambda: None)
    engine = create_engine("sqlite:///" + str(tmp_path / "test.db"))
    models.Base.metadata.create_all(engine)
    monkeypatch.setattr(repository, "SessionLocal", sessionmaker(bind=engine))
    run, doc = str(uuid4()), str(uuid4())
    with repository.get_session() as db:
        db.add(models.Document(id=doc, source_type="crm", document_type="rtk3"))
        db.add(models.PipelineRun(id=run, document_id=doc, profile_id="rtk3"))
        db.commit()
    yield Archive(root, run, doc)
    engine.dispose()


def test_public_report_and_authenticated_envelope(archive):
    with timeline.scope(archive.run):
        timeline.event("request", private={"name": "private-marker<script>",
                                          "Authorization": "private-key", "api_key": "test-key",
                                          "page": "data:image/jpeg;base64,Zm9vYmFy"})
    source = next((archive.root / "pending").iterdir())
    copy = source.read_bytes()
    assert all(b"private-marker" not in p.read_bytes() for p in archive.root.rglob("*") if p.is_file())
    assert trace_store.deliver(archive.root) == 1
    source.write_bytes(copy)  # process died between DB commit and unlink
    assert trace_store.deliver(archive.root) == 1
    report, = trace_report.find(archive.document)
    entry, = report["events"]
    assert entry["artifact"] == "sealed" and "private-marker" not in json.dumps(report)
    with pytest.raises(InvalidTag):
        trace_store.read_private("other-run", entry["event_id"], "test")
    trace_report.unlock(report, "test")
    data = entry["detail"]
    assert data["name"].endswith("<script>") and "sha256" in data["page"]
    assert not ({"api_key", "Authorization"} & data.keys())
    assert "<script>" not in trace_report.render([report])
    assert len(list((archive.root / "audit").iterdir())) == 2


def test_ten_concurrent_writers_separate_attempts(archive):
    def write(n):
        with timeline.scope(archive.run, n), timeline.stage("processing"):
            timeline.event("request", private={"n": n})
    with ThreadPoolExecutor(10) as pool:
        list(pool.map(write, range(10)))
    assert trace_store.deliver(archive.root) == 30
    report, = trace_report.find(archive.run)
    trace_report.unlock(report, "test")
    events = report["events"]
    assert len({e["delivery"] for e in events}) == 10
    for attempt in range(10):
        start, req, end = [e for e in events if e["attempt"] == attempt]
        assert start["span"] == req["parent"] == end["span"]
        assert req["detail"]["n"] == attempt
        assert end["status"] == "ok"


def test_recovery_and_retention(archive, monkeypatch):
    with timeline.scope(archive.run):
        timeline.event("accepted", private={"text": "fake"})
    with monkeypatch.context() as patch:
        patch.setattr(repository, "get_session", MagicMock(side_effect=RuntimeError("db down")))
        with pytest.raises(RuntimeError):
            trace_store.deliver(archive.root)
    assert trace_store.deliver(archive.root) == 1
    report, = trace_report.find(archive.run)
    event = report["events"][0]
    path = trace_store._artifact(archive.root, event["event_id"])
    past = time.time() - 86400 * 16
    os.utime(path, (past, past))
    with pytest.raises(FileNotFoundError):
        trace_report.unlock(report, "test")
    from datetime import datetime

    with repository.get_session() as db:
        db.scalar(select(models.PipelineEvent)).created_at = datetime.utcfromtimestamp(past)
        db.commit()
    trace_store.purge(archive.root)
    assert not path.exists()
    assert not trace_report.find(archive.run)[0]["events"]


def test_http_retry_without_credentials_and_price(archive):
    attempts = [503, 200]

    def respond(request):
        return httpx.Response(attempts.pop(0), json={"usage": {"prompt_tokens": 11, "completion_tokens": 4}})

    with timeline.scope(archive.run), httpx.Client(transport=httpx.MockTransport(respond)) as client:
        trace_http.instrument(client, "test")
        for _ in range(2):
            client.post("https://test.invalid?key=hidden", headers={"Authorization": "hidden"},
                        json={"model": "test", "messages": ["private-marker"]})
    trace_store.deliver(archive.root)
    report, = trace_report.find(archive.run)
    trace_report.unlock(report, "test")
    assert "hidden" not in json.dumps(report) and "private-marker" in json.dumps(report)
    first, second = [e for e in report["events"] if e["step"] == "response"]
    assert first["status"] == "rejected" and first["http_status"] == 503
    assert second["status"] == "ok" and second["cost_usd"] == pytest.approx(19 / 1e6)
    assert first["parent"] != second["parent"]


@pytest.mark.asyncio
async def test_async_timeout_preserves_exception_and_context(archive):
    error = httpx.ReadTimeout("private-marker")

    async def timeout(request):
        raise error

    async with httpx.AsyncClient(transport=httpx.MockTransport(timeout)) as client:
        with timeline.scope(archive.run):
            trace_http.instrument(client, "passport", asynchronous=True)
            with pytest.raises(httpx.ReadTimeout) as caught:
                await client.post("https://example.invalid", json={"model": "test"})
            assert caught.value is error
            await asyncio.to_thread(timeline.event, "after")
    assert not timeline.active()
    trace_store.deliver(archive.root)
    report, = trace_report.find(archive.run)
    trace_report.unlock(report, "test")
    assert "private-marker" not in json.dumps(report)
    assert [e["status"] for e in report["events"]] == ["started", "ok", "error", "error", "ok"]
    assert report["events"][-1]["parent"] is None


def test_artifact_failure_preserves_work_and_retry_history(archive, monkeypatch):
    fields = {"a": {"value": None}, "b": {"value": "keep"}}
    with timeline.scope(archive.run):
        assert merge_missing(fields, {"a": {"value": "new"}, "b": {"value": "unsafe"}}, {"a"}) == {"a"}
        monkeypatch.setattr(get_settings(), "trace_key_dir", "")
        timeline.event("request", private={"body": "hidden"})
    assert fields["b"]["value"] == "keep"
    trace_store.deliver(archive.root)
    records = trace_report.find(archive.run)[0]["events"]
    assert records[-1]["artifact"] == "lost"
    assert [r["step"] for r in records[:4]] == ["fields", "fields", "retry_merge", "fields"]


def test_disk_failure_does_not_change_control_flow(archive, monkeypatch):
    monkeypatch.setattr(trace_store, "append", MagicMock(side_effect=OSError("disk")))
    with pytest.raises(ValueError, match="business"), timeline.scope(archive.run), timeline.stage("save_result"):
        raise ValueError("business")
    assert not timeline.active()


def test_worker_telemetry_failure_does_not_retry(archive, monkeypatch):
    from ocr_platform.workers import pipeline_worker as worker

    async def ok(run):
        timeline.event("done")

    monkeypatch.setattr(worker, "process_pipeline_run", ok)
    monkeypatch.setattr(worker, "get_langfuse_client", MagicMock(side_effect=RuntimeError))
    monkeypatch.setattr(worker, "publish_ingest_job", lambda *_: pytest.fail("unexpected retry"))
    worker._handle_job(worker.IngestJob(archive.run))
    trace_store.deliver(archive.root)
    assert [e["step"] for e in trace_report.find(archive.run)[0]["events"]] == ["done", "langfuse_flush"]


@pytest.mark.asyncio
async def test_saved_pipeline_trace_and_replay(archive, monkeypatch):
    from ocr_platform.orchestration import run_processor as processor

    with repository.get_session() as db:
        db.add(models.DocumentFile(document_id=archive.document, storage_path="fake.txt", file_type="text"))
        db.add(models.TextVersion(document_id=archive.document, pipeline_run_id=archive.run, text="https://example.invalid/?access=secret\nг. Краснодар Дело№А32-321/2026"))
        db.commit()

    async def extract(**kwargs):
        from ocr_platform.services.rtk3_regex_candidates import extract_candidates

        candidates = extract_candidates(kwargs["text"], include_claims=False)
        assert candidates.fields["case_number"].value == "А32-321/2026"
        timeline.snapshot("regex_candidates", candidates.fields)
        return {"case_number": {"value": "А32-321/2026", "confidence": 1.0, "source": "fixture"},
                "_raw_text": "исправлено"}

    monkeypatch.setattr(processor.document_intel_service, "simple_extract_fields", extract)
    monkeypatch.setattr(processor, "get_pipeline_tracer", MagicMock())
    monkeypatch.setattr(processor, "mlflow_run", lambda *a: nullcontext())
    for name in ("mlflow_log_metric", "mlflow_log_param", "mlflow_log_text", "mlflow_set_tag"):
        monkeypatch.setattr(processor, name, MagicMock())
    await processor.process_pipeline_run(archive.run)
    await processor.process_pipeline_run(archive.run)
    trace_store.deliver(archive.root)
    report, = trace_report.find(archive.run)
    assert report["status"] == "done"
    assert len([e for e in report["events"] if e["step"] == "duplicate_done"]) == 1
    assert len([e for e in report["events"] if e["step"] == "save_result" and e["status"] == "ok"]) == 1
    trace_report.unlock(report, "test")
    from ocr_platform.services import llm_gateway

    monkeypatch.setattr(llm_gateway, "call_llm_json_with_fallback", lambda **kw: pytest.fail("unexpected call"))
    monkeypatch.setattr(processor.document_intel_service, "simple_extract_fields", lambda **kw: pytest.fail("no OCR"))
    final, = [e for e in report["events"] if e["step"] == "final_text"]
    with repository.get_session() as db:
        assert final["detail"]["text"] == db.scalar(select(models.TextVersion)).text == "исправлено"
    replay = trace_report.replay(report)
    assert replay["changed_candidates"] == [] and replay["previous"] == replay["current"]
    old = next(e["detail"] for e in report["events"] if e.get("detail", {}).get("reason") == "regex_candidates")
    old["fields"]["case_number"]["value"] = "old"
    assert trace_report.replay(report)["changed_candidates"] == ["case_number"]


def test_ingest_queue_fallback_and_log_filter(archive, monkeypatch):
    from ocr_platform.queueing import rabbitmq
    from ocr_platform.orchestration import run_processor

    calls = []

    async def process(run_id):
        calls.append(run_id)
        clean = timeline.public_log(None, "info", {
            "event": "worker_start", "inn": "secret", "error": "secret", "exc_info": True,
            "webhook_url": "secret", "profile_id": "rtk3",
        })
        assert "secret" not in repr(clean) and "exc_info" not in clean
        assert clean["pipeline_run_id"] == archive.run

    monkeypatch.setattr(run_processor, "process_pipeline_run", process)
    monkeypatch.setattr(rabbitmq, "_open_channel", MagicMock(side_effect=OSError))
    rabbitmq.publish_ingest_job(rabbitmq.IngestJob(archive.run, 2))
    assert calls == [archive.run]
    trace_store.deliver(archive.root)
    event, = trace_report.find(archive.run)[0]["events"]
    assert event["step"] == "inline_fallback" and event["attempt"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["ok", "rejected", "timeout"])
async def test_webhook_status_never_records_url_or_document(archive, monkeypatch, kind):
    from ocr_platform.orchestration import run_processor

    async def post(*a, **kw):
        if kind == "timeout":
            raise httpx.ReadTimeout("secret")
        return httpx.Response(200 if kind == "ok" else 503)

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    with timeline.scope(archive.run):
        await run_processor._trigger_webhook_safely(
            "https://example.invalid/secret", {"pipeline_run_id": archive.run, "event": "done", "data": "secret"}
        )
    trace_store.deliver(archive.root)
    report, = trace_report.find(archive.run)
    trace_report.unlock(report, "test")
    assert "secret" not in json.dumps(report)
    states = [(event["step"], event["status"]) for event in report["events"]]
    if kind == "timeout":
        assert ("webhook", "error") in states
    else:
        assert ("webhook_response", kind) in states


def test_separate_deliveries_busy_requeue_and_ack(archive, monkeypatch):
    from types import SimpleNamespace
    from ocr_platform.queueing import rabbitmq
    from ocr_platform.storage.pipeline_lock import PipelineRunBusy

    class Stop(BaseException):
        pass

    channel = MagicMock()
    connection = MagicMock()
    body = json.dumps({"pipeline_run_id": archive.run, "attempt": 2}).encode()

    def consume():
        callback = channel.basic_consume.call_args.kwargs["on_message_callback"]
        for tag in [7, 8]:
            callback(channel, SimpleNamespace(delivery_tag=tag), None, body)
        raise Stop

    channel.start_consuming.side_effect = consume
    monkeypatch.setattr(rabbitmq, "_open_channel", lambda: (connection, channel))
    with pytest.raises(Stop):
        rabbitmq.consume_ingest_jobs(MagicMock(side_effect=[PipelineRunBusy(archive.run), None]))
    channel.basic_nack.assert_called_once_with(delivery_tag=7, requeue=True)
    channel.basic_ack.assert_called_once_with(delivery_tag=8)
    connection.sleep.assert_called_once_with(5.0)
    trace_store.deliver(archive.root)
    events = trace_report.find(archive.run)[0]["events"]
    assert [e["step"] for e in events if e["status"] == "ok"] == ["delivered", "nack_requeue", "delivered", "ack"]
    assert {e["attempt"] for e in events} == {2}
    assert len({e["delivery"] for e in events}) == 2


def test_failed_attempt_does_not_replace_retry(archive, monkeypatch):
    from ocr_platform.workers import pipeline_worker as worker

    async def fail(run):
        raise ValueError("private-marker")

    monkeypatch.setattr(worker, "process_pipeline_run", fail)
    monkeypatch.setattr(worker, "publish_ingest_job", MagicMock())
    monkeypatch.setattr(get_settings(), "worker_max_retries", 1)
    worker._handle_job(worker.IngestJob(archive.run, 0))
    worker.publish_ingest_job.assert_called_once_with(worker.IngestJob(archive.run, 1))
    worker._handle_job(worker.IngestJob(archive.run, 1))
    assert worker.publish_ingest_job.call_count == 1
    trace_store.deliver(archive.root)
    report, = trace_report.find(archive.run)
    assert report["status"] == "failed"
    assert [e["step"] for e in report["events"]] == ["retry_scheduled", "retries_exhausted"]
    assert "private-marker" not in json.dumps(report)


def test_lost_run_does_not_block_delivery(archive):
    for run in (str(uuid4()), archive.run):
        with timeline.scope(run):
            timeline.event("accepted", private={"foo": "synthetic"})
    trace_store.deliver(archive.root)
    assert len(trace_report.find(archive.run)[0]["events"]) == 1
    assert len(list((archive.root / "archive").glob("*/*"))) == 1
    assert not list((archive.root / "pending").iterdir())


def test_published_after_successful_publish(archive, monkeypatch):
    from ocr_platform.queueing import rabbitmq

    channel = MagicMock()
    monkeypatch.setattr(rabbitmq, "_open_channel", lambda: (MagicMock(), channel))
    rabbitmq.publish_ingest_job(rabbitmq.IngestJob(archive.run, 1))
    assert channel.basic_publish.call_count == 1
    trace_store.deliver(archive.root)
    event, = trace_report.find(archive.run)[0]["events"]
    assert event["step"] == "published" and event["attempt"] == 1


def test_invalid_run_never_blocks_valid_batch(archive):
    bad = "private\x00identifier"
    with timeline.scope(bad):
        assert not timeline.active()
        timeline.event("delivered")
    with timeline.scope(archive.run):
        timeline.event("accepted")
    pending = archive.root / "pending"
    valid, = list(pending.iterdir())
    body = json.loads(valid.read_text())
    body["pipeline_run_id"] = bad
    body["payload"]["event_id"] = uuid4().hex
    (pending / body["payload"]["event_id"]).write_text(json.dumps(body))
    assert trace_store.deliver(archive.root) == 1
    assert not list(pending.iterdir())
    assert len(trace_report.find(archive.run)[0]["events"]) == 1


@pytest.mark.asyncio
async def test_global_timeout_and_cancellation(archive, monkeypatch):
    from ocr_platform.orchestration import run_processor as processor

    async def stalled(run_id):
        with timeline.stage("entity_extraction"):
            await asyncio.Event().wait()

    monkeypatch.setattr(processor, "_process_pipeline_run_impl", stalled)
    monkeypatch.setattr(processor, "GLOBAL_PIPELINE_TIMEOUT", 0.1)
    await processor.process_pipeline_run(archive.run)
    trace_store.deliver(archive.root)
    report, = trace_report.find(archive.run)
    assert report["status"] == "failed" and report["finished"]
    states = [(e["step"], e["status"]) for e in report["events"]]
    assert ("timeout", "error") in states and ("processing", "ok") not in states
    assert any(e["status"] == "interrupted" for e in report["events"])


def test_commit_then_ack_failure_and_redelivery(archive, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ocr_platform.orchestration import run_processor as processor
    from ocr_platform.queueing import rabbitmq
    from ocr_platform.workers import pipeline_worker as worker

    with repository.get_session() as db:
        db.get(models.PipelineRun, archive.run).webhook_url = "https://example.invalid"
        db.add(models.DocumentFile(document_id=archive.document, storage_path="fake.txt", file_type="text"))
        db.add(models.TextVersion(document_id=archive.document, pipeline_run_id=archive.run, text="synthetic text"))
        db.commit()

    extract = AsyncMock(return_value={"case_number": {"value": "mock", "confidence": 1.0}})
    webhook = AsyncMock()
    monkeypatch.setattr(processor, "_trigger_webhook_safely", webhook)
    monkeypatch.setattr(processor.document_intel_service, "simple_extract_fields", extract)
    monkeypatch.setattr(processor, "get_pipeline_tracer", MagicMock())
    monkeypatch.setattr(worker, "get_langfuse_client", MagicMock())
    monkeypatch.setattr(processor, "mlflow_run", lambda *a: nullcontext())
    for name in ("mlflow_log_metric", "mlflow_log_param", "mlflow_log_text", "mlflow_set_tag"):
        monkeypatch.setattr(processor, name, MagicMock())
    channel = MagicMock()
    body = json.dumps({"pipeline_run_id": archive.run}).encode()

    class Stop(BaseException):
        pass

    def consume():
        callback = channel.basic_consume.call_args.kwargs["on_message_callback"]
        callback(channel, SimpleNamespace(delivery_tag=1), None, b'{"pipeline_run_id":"bad\\u0000id"}')
        for tag in [7, 8]:
            callback(channel, SimpleNamespace(delivery_tag=tag), None, body)
        raise Stop

    channel.basic_ack.side_effect = [None, OSError("lost ACK"), OSError("closed"), None]
    channel.start_consuming.side_effect = consume
    monkeypatch.setattr(rabbitmq, "_open_channel", lambda: (MagicMock(), channel))
    with pytest.raises(Stop):
        rabbitmq.consume_ingest_jobs(worker._handle_job)
    assert [c.kwargs["delivery_tag"] for c in channel.basic_ack.call_args_list] == [1, 7, 7, 8]
    extract.assert_awaited_once()
    webhook.assert_awaited_once()
    with repository.get_session() as db:
        assert db.query(models.StructuredVersion).count() == db.query(models.QualityScore).count() == 1
    trace_store.deliver(archive.root)
    report, = trace_report.find(archive.run)
    states = [(e["step"], e["status"]) for e in report["events"]]
    assert ("error_ack", "error") in states and ("duplicate_done", "skipped") in states
    assert states[-1] == ("ack", "ok") and report["status"] == "done"


def test_scrubbing_keeps_text_after_urls_and_bounded_image_markers():
    prefix = "data:image/" * 50000
    message = prefix + " https://example.invalid/?token=hidden\ncase A-10\ndata:image/jpeg;base64,Zm9v"
    clean = timeline._clean(message)
    assert clean.startswith(prefix)
    assert "case A-10" in clean and "sha256=" in clean
    assert "hidden" not in clean and "Zm9v" not in clean
