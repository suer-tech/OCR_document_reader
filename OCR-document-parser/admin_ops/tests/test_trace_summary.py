import asyncio
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from admin_ops import bot, stats
from admin_ops.config import OpsSettings
from ocr_platform.storage import models


def test_trace_sends_only_aggregates(tmp_path):
    url = f"sqlite:///{tmp_path / 'pulse.db'}"
    engine = create_engine(url)
    models.Base.metadata.create_all(engine)
    uid, doc = str(uuid4()), str(uuid4())
    with Session(engine) as db:
        db.add(models.Document(id=doc, source_type="test"))
        db.add(models.PipelineRun(id=uid, document_id=doc, profile_id="test", status="done", last_error="SECRET"))
        db.add(models.PipelineEvent(pipeline_run_id=uid, step_name="request", status="ok", payload={"text": "SECRET"}))
        db.add(models.PipelineEvent(pipeline_run_id=uid, step_name="response", status="error"))
        db.commit()
    for key in (uid, doc):
        summary = stats.trace_summary(url, key)
        assert "запросов 1" in summary and "ответов 1" in summary
        assert all(value not in summary for value in (uid, doc, "SECRET"))
    assert "не найден" in stats.trace_summary(url, str(uuid4()))
    assert "UUID" in stats.trace_summary(url, "invalid")
    models.PipelineEvent.__table__.drop(engine)
    assert "недоступны" in stats.trace_summary(url, uid)
    engine.dispose()


def test_trace_only_private_admin(monkeypatch):
    client = bot.AdminBot(OpsSettings(telegram_token="dummy", admin_ids="123", internal_token="x" * 32))
    client.send = AsyncMock()
    lookup = Mock(return_value="OK")
    monkeypatch.setattr(bot, "trace_summary", lookup)

    async def run():
        for admin, chat in ((321, "private"), (123, "group"), (123, "private")):
            await client.handle({"message": {"from": {"id": admin}, "chat": {"type": chat, "id": admin},
                                             "text": "/trace synthetic"}})
        await client.aclose()

    asyncio.run(run())
    lookup.assert_called_once()
    client.send.assert_awaited_once_with(123, "OK")
