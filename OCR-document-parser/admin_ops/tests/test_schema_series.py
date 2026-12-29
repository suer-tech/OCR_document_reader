import asyncio
import sqlite3
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

from admin_ops import schema_series as series

NOW = datetime(2026, 12, 29, 11)
DIGEST = "0123456789abcdef"


def row(n, **changes):
    return dict(dict(event_id=str(n), detected=NOW, delivery_id=str(n), document_id=str(UUID(int=n)),
                     pipeline_run_id=str(UUID(int=n + 500)), profile_id="rtk2", service="agent",
                     model="google/gemini-4-argon", route="schema_check", names=["hearing_date_candidates"],
                     codes=[DIGEST, "object_expected"]), **changes)


def test_different_documents_and_rolling_window(tmp_path):
    path = tmp_path / "alerts.sqlite"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE ocr_alert_runs(number INTEGER, pipeline_run_id TEXT UNIQUE)")
        db.execute("INSERT INTO ocr_alert_runs VALUES(337,?)", (row(1)["pipeline_run_id"],))
    first = [row(1), row(2), row(1), row(1, event_id="retry"), row(8, names=[], codes=[DIGEST])]
    others = [row(4, model="backup"), row(5, profile_id="rtk3"), row(6, names=["other"]),
              row(7, codes=["f" * 16, "object_expected"]), row(10, service="gateway")]
    assert series.enqueue(path, first + others, [1], NOW) == []
    rows = first + others + [row(3), row(2, route="recovered", primary_model=row(2)["model"])]
    (identity, admin, message), = series.enqueue(path, rows, [1], NOW)
    # One clean response and a different failed field used the same schema.
    assert admin == 1 and "3 из 5 док." in message and "ответов с ошибкой 4" in message
    assert "15 мин" in message and "Всего документов в серии 3" in message
    assert "с успешным повтором на этапе 1" in message and "#OCR0337" in message
    for n in (1, 2, 3):
        assert message.count(row(n)["document_id"]) == 1
        assert message.count("/trace " + row(n)["pipeline_run_id"]) == 1
    assert row(8)["document_id"] not in message
    series.acknowledge(path, identity)
    assert not series.enqueue(path, rows, [1], NOW + timedelta(minutes=1))
    more = [row(9, detected=NOW + timedelta(minutes=14))]
    assert not series.enqueue(path, more, [1], NOW + timedelta(minutes=14))
    (identity, _, update), = series.enqueue(path, more, [1], NOW + series.WINDOW)
    assert "Всего документов в серии 4 · новых 1" in update
    assert row(9)["document_id"] in update and row(1)["document_id"] not in update
    series.acknowledge(path, identity)
    assert not series.enqueue(path, [], [1], NOW + timedelta(minutes=30))
    fresh = NOW + timedelta(minutes=31)
    assert len(series.enqueue(path, [row(n, detected=fresh) for n in range(3)], [1], fresh)) == 1


def test_all_documents_paginated(tmp_path):
    rows = [row(n, names=["amounts", "amounts"], codes=[DIGEST, "missing_key", "object_expected"])
            for n in range(1, 80)]
    pending = series.enqueue(tmp_path / "bot.db", rows, [1], NOW)
    text = "".join(body for _, _, body in pending)
    assert len(pending) > 1
    assert all(len(body) <= 3500 and "79 из 79 док." in body and "Часть" in body for _, _, body in pending)
    assert text.count("/trace ") == 79
    for item in rows:
        assert text.count(item["document_id"]) == 1 and text.count(item["pipeline_run_id"]) == 1


def test_retries_independent_of_existing_alerts_and_source(tmp_path, monkeypatch):
    path = tmp_path / "bot.db"
    settings = SimpleNamespace(state_path=path, allowed_admin_ids=[1, 2], timezone="Asia/Yekaterinburg")
    bot = SimpleNamespace(settings=settings, send=AsyncMock(side_effect=[RuntimeError(), None, None]))
    rows = [row(n) for n in range(3)]
    monkeypatch.setattr(series, "fetch", lambda *args: rows)
    asyncio.run(series.collect(bot, None, NOW, None))
    asyncio.run(series.deliver(bot))
    monkeypatch.setattr(series, "fetch", lambda *args: 1 / 0)
    asyncio.run(series.collect(bot, None, NOW, NOW))
    asyncio.run(series.deliver(bot))
    assert [a.args[0] for a in bot.send.await_args_list] == [1, 2, 1]
    assert "16:00 (Asia/Yekaterinburg)" in bot.send.await_args_list[0].args[1]
    assert not series.enqueue(path, rows, [1, 2], NOW)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT name FROM sqlite_master WHERE name='tesseract_delivery'").fetchone() is None


def test_no_cross_schema_or_malformed_signals(tmp_path):
    rows = [row(1), row(2), row(3, codes=[]), row(4, model="bad value"),
            row(5, names=["bad field"]), row(6, document_id="PRIVATE")]
    assert series.enqueue(tmp_path / "bot.db", rows, [1], NOW) == []


def test_last_unreported_member_survives_downtime(tmp_path):
    path = tmp_path / "bot.db"
    (identity, _, _), = series.enqueue(path, [row(n) for n in range(3)], [1], NOW)
    series.acknowledge(path, identity)
    extra = NOW + timedelta(minutes=2)
    assert not series.enqueue(path, [row(3, detected=extra)], [1], extra)
    assert not series.enqueue(path, None, [1], NOW + timedelta(hours=1))
    (identity, _, final), = series.enqueue(path, [], [1], NOW + timedelta(hours=1))
    assert "Всего документов в серии 4 · новых 1" in final and row(3)["document_id"] in final
    series.acknowledge(path, identity)
    assert not series.enqueue(path, [], [1], NOW + timedelta(hours=2))


def test_boundary_between_polls(tmp_path):
    for gap in (895, 905):
        path = tmp_path / f"poll-{gap}.db"
        initial = [row(n, detected=NOW + timedelta(seconds=10)) for n in range(3)]
        (identity, _, _), = series.enqueue(path, initial, [1], NOW + timedelta(minutes=1))
        series.acknowledge(path, identity)
        assert not series.enqueue(path, initial, [1], NOW + timedelta(minutes=15))
        new = row(3, detected=initial[0]["detected"] + timedelta(seconds=gap))
        pending = series.enqueue(path, [new], [1], NOW + timedelta(minutes=16))
        if gap < 900:
            (_, _, body), = pending
            assert "Всего документов в серии 4 · новых 1" in body and new["document_id"] in body
        else:
            assert pending == []


def test_distinct_fields_and_deliveries(tmp_path):
    path = tmp_path / "bot.db"
    rows = [row(i, names=[f"claim_{i}_financial_sanctions"]) for i in range(1, 4)]
    assert series.enqueue(path, rows, [1], NOW) == []
    same = [dict(item, names=rows[0]["names"]) for item in rows]
    same.append(row(1, route="recovered", delivery_id="second", primary_model=row(1)["model"]))
    (_, _, body), = series.enqueue(path, same, [1], NOW)
    assert "claim_1_financial_sanctions" in body and "с успешным повтором на этапе 0" in body


def test_initial_threshold_between_polls(tmp_path):
    previous = NOW + timedelta(minutes=15)
    for first in (5, 30):
        path = tmp_path / f"edge-{first}.db"
        rows = [row(i, detected=NOW + timedelta(seconds=t)) for i, t in enumerate([first, 600, 910])]
        assert not series.enqueue(path, rows[:2], [1], previous)
        pending = series.enqueue(path, rows, [1], previous + timedelta(minutes=1), since=previous)
        if first == 30:
            (_, _, body), = pending
            assert "2 из 2 док." in body and "Всего документов в серии 3" in body
            assert all(item["document_id"] in body for item in rows)
        else:
            assert pending == []


def test_overlapping_windows_keep_first_document(tmp_path):
    previous = NOW + timedelta(minutes=15)
    path = tmp_path / "overlap.db"
    rows = [row(i, detected=NOW + timedelta(seconds=t)) for i, t in enumerate([30, 600, 910, 940])]
    assert not series.enqueue(path, rows[:2], [1], previous)
    end = previous + timedelta(minutes=1)
    (identity, _, body), = series.enqueue(path, rows, [1], end, since=previous)
    assert "3 из 3 док." in body and "Всего документов в серии 4 · новых 4" in body
    for item in rows:
        assert body.count(item["document_id"]) == body.count("/trace " + item["pipeline_run_id"]) == 1
    series.acknowledge(path, identity)
    assert not series.enqueue(path, rows[1:], [1], end + timedelta(minutes=1), since=end)


def test_last_event_committed_after_poll(tmp_path):
    previous = NOW + timedelta(minutes=15)
    path = tmp_path / "commit.db"
    rows = [row(i, detected=NOW + timedelta(seconds=t)) for i, t in enumerate([30, 600, 899])]
    assert not series.enqueue(path, rows[:2], [1], previous)
    end = previous + timedelta(minutes=1)
    (identity, _, body), = series.enqueue(path, rows, [1], end, since=previous)
    assert "Всего документов в серии 3" in body
    assert all(body.count(item["document_id"]) == 1 for item in rows)
    series.acknowledge(path, identity)
    assert not series.enqueue(path, rows[1:], [1], end + timedelta(minutes=1), since=end)


def test_slow_delivery_does_not_block_collection(tmp_path, monkeypatch):
    settings = SimpleNamespace(state_path=tmp_path / "bot.db", allowed_admin_ids=[1], timezone="UTC")
    started = asyncio.Event()
    reads = []

    async def send(admin, body):
        started.set()
        await asyncio.Event().wait()

    def fetch(engine, end, since):
        reads.append((end, since))
        return [row(i, detected=end - timedelta(seconds=1)) for i in range(3)]

    async def pause(seconds):
        assert seconds == 60
        await asyncio.wait_for(started.wait(), 5)
        if len(reads) == 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(series, "fetch", fetch)
    bot = SimpleNamespace(settings=settings, send=AsyncMock(side_effect=send))
    try:
        asyncio.run(series.poll(bot, None, pause))
    except asyncio.CancelledError:
        pass
    assert len(reads) == 2 and reads[1][1] == reads[0][0]
    assert bot.send.await_count == 1 and len(series.enqueue(settings.state_path, None, [], None)) == 1
