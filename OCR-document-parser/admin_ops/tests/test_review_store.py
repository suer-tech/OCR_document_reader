import asyncio
import copy
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from admin_ops import review_store as store
from admin_ops.tesseract_alerts import deliver, enqueue, mark

RUN = "00000000-0000-4000-8000-000000000001"
REF = store.digest(RUN)
ROW = {"run_id": RUN, "ref": REF, "profile": "rtk2", "fields": ["date", "party"], "status": "done",
           "events": 50, "logs": 54, "gaps": [], "revision": "abc", "elapsed": 3, "retry_count": 0, "finished_at": "test"}
BATCH = {"bounds": ["2026-01-01 10:00:00", "2026-01-01T05:02:01", 26, 1], "since": None, "rows": [ROW]}


def event(names=("date",), route="required_rejected", key="one"):
    now = datetime.now(timezone.utc)
    return {"pipeline_run_id": RUN, "profile_id": "rtk2", "route": route, "event_id": key, "detected": now,
                "started_at": now, "names": list(names), "private": "NEVER_PERSIST"}


def finding(key, level="error"):
    return {"key": key, "level": level, "events": [18, 22], "reason": "Причина", "fix": "Проверка"}


def result(*keys):
    checks = {name: "error" if any(k.endswith(":" + name) for k in keys) else "ok" for name in ROW["fields"]}
    return {"verdict": "error" if keys else "ok", "reason": "Причина", "fix": "Проверка",
                "checks": checks, "findings": [finding(k) for k in keys]}


@pytest.fixture
def path(tmp_path):
    p = tmp_path / "bot.sqlite3"
    enqueue(p, [], [1], timezone.utc)
    return p


def call(path, action, admins=(1,), **kwargs):
    with closing(sqlite3.connect(path)) as db, db:
        store.attach(db, path)
        return store.dispatch(db, dict(action=action, **kwargs), admins)


def submit(path, data, admins=(1,)):
    return call(path, "finish", admins, reviews={REF: data})


@pytest.mark.parametrize("first", ["monitor", "review"])
def test_same_loss_both_orders(path, first):
    call(path, "register", batch=BATCH)
    data = result("missing:date")
    if first == "monitor":
        enqueue(path, [event()], [1], timezone.utc)
    submit(path, data)
    pending = enqueue(path, [event()], [1], timezone.utc)
    assert len(pending) == 1
    assert pending[0][2].startswith("#OCR0001 ")
    assert submit(path, data)["unchanged"] == 1
    assert call(path, "status") == {"runs": 1, "events": 1, "findings": 1, "reviewed": 1, "pending": 0,
                                        "delivery_pending": 1, "both": 1}
    assert "NEVER_PERSIST" not in json.dumps(call(path, "signals", ref=REF))
    mark(path, pending[0][0], 1, True)
    assert not enqueue(path, [event()], [1], timezone.utc)


def test_partial_overlap_preserves_new_fields_and_all_recipients(path):
    enqueue(path, [event()], [1, 2], timezone.utc)
    call(path, "register", batch=BATCH)
    data = result("missing:date", "wrong:party", "logic:party")
    assert submit(path, data, (1, 2))["queued"] == 2
    pending = enqueue(path, [event()], [1, 2], timezone.utc)
    assert len(pending) == 4
    for _, _, body in pending[2:]:
        assert "wrong:party" in body and "logic:party" in body and "missing:date" not in body
    assert call(path, "status")["findings"] == 3
    assert json.loads(call(path, "history")[0][2]) == data


def test_partial_overlap_monitor_after_review(path):
    call(path, "register", batch=BATCH)
    submit(path, result("missing:date"))
    pending = enqueue(path, [event(("date", "party"))], [1], timezone.utc)
    assert len(pending) == 2
    assert "Поля: party" in pending[1][2] and "date" not in pending[1][2]


def test_retry_and_real_event_key(path):
    bot = SimpleNamespace(settings=SimpleNamespace(state_path=path, allowed_admin_ids={1}, timezone="UTC"),
                          send=AsyncMock(side_effect=RuntimeError()))
    message = event((), "model_http200")
    asyncio.run(deliver(bot, [message]))
    assert len(enqueue(path, [message], [1], timezone.utc)) == 0
    assert call(path, "status")["delivery_pending"] == 1
    call(path, "register", batch=BATCH)
    assert submit(path, result("event:one"))["queued"] == 0
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE tesseract_delivery SET retry_at=0")
    bot.send = AsyncMock()
    asyncio.run(deliver(bot, [message]))
    bot.send.assert_awaited_once()
    assert call(path, "status")["delivery_pending"] == 0


def test_legacy_migration_no_replay(path):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("INSERT INTO tesseract_delivery(event_id,recipient) VALUES('one',1)")
    assert not enqueue(path, [event()], [1], timezone.utc)
    batch = dict(BATCH, rows=[dict(ROW, review={"verdict": "error", "reason": "Ошибка"})])
    for _ in range(2):
        assert call(path, "seed", batches=[batch])["imported"] == 1
    assert call(path, "status")["delivery_pending"] == 0
    assert not call(path, "list")["pending"]


def test_incomplete_review_never_commits(path):
    call(path, "register", batch=BATCH)
    for data in [dict(result(), checks={"date": "ok"}), dict(result(), verdict="error"),
                 dict(result(), checks={"date": "ok", "party": "error"}),
                 result("event:unknown"), result("missing:date", "missing:date"),
                 dict(result(), reason="token=do-not-log")]:
        with pytest.raises(ValueError):
            submit(path, data)
        assert call(path, "list")["pending"] == [REF]
    assert submit(path, result())["queued"] == 0
    with pytest.raises(ValueError):
        submit(path, result("wrong:party"))


def test_concurrent_finish_and_poll(path):
    call(path, "register", batch=BATCH)
    with ThreadPoolExecutor(4) as pool:
        tasks = [pool.submit(submit, path, result("missing:date")) for _ in range(2)]
        tasks += [pool.submit(enqueue, path, [event()], [1], timezone.utc) for _ in range(2)]
        for t in tasks:
            t.result()
    assert call(path, "status")["delivery_pending"] == 1


def test_large_review_and_suspects(path):
    call(path, "register", batch=BATCH)
    data = result()
    data.update(verdict="suspect", findings=[dict(finding(f"other:part{i}", "suspect"), reason="я"*780)
                                            for i in range(12)])
    submit(path, data)
    queue = enqueue(path, [], [1], timezone.utc)
    assert len(queue) > 1
    assert all(len(body) <= 3100 for _, _, body in queue)
    assert sum(body.count("Подозрение") for _, _, body in queue) == 12


def test_wrong_batch_cannot_advance_cursor(path):
    call(path, "register", batch=BATCH)
    duplicate = copy.deepcopy(BATCH)
    duplicate["bounds"][:2] = ["2026-01-01 11:00:00", "2026-01-01T06:02:01"]
    with pytest.raises(ValueError):
        call(path, "register", batch=duplicate)
    assert call(path, "list")["bounds"][0] == BATCH["bounds"][0]


def test_full_review_queue_delivery_and_lookup(path):
    call(path, "register", batch=BATCH)
    enqueue(path, [event()], [1], timezone.utc)
    mark(path, "one", 1, True)
    data = result("missing:date", "party:party")
    data["findings"].append(finding("retry:extraction", "suspect"))
    assert submit(path, data) == {"recorded": 1, "unchanged": 0, "queued": 1}
    bot = SimpleNamespace(settings=SimpleNamespace(state_path=path, allowed_admin_ids={1}, timezone="UTC"),
                          send=AsyncMock())
    for _ in range(2):
        asyncio.run(deliver(bot, [event()]))
    bot.send.assert_awaited_once()
    recipient, body = bot.send.await_args.args
    assert recipient == 1
    assert body.startswith("#OCR0001 ")
    assert "missing:date" not in body
    assert "party:party" in body and "retry:extraction" in body
    assert call(path, "status")["delivery_pending"] == 0
    for lookup in [RUN, REF, "OCR0001", "#OCR0001"]:
        report = call(path, "report", ref=lookup)
        assert report["review"] == data
        assert report["signals"][0]["keys"] == ["missing:date"]


def test_empty_selection_moves_watermark_without_sending(path):
    batch = {"bounds": ["2026-01-01 09:00:00", "2026-01-01T04:02:01", 0, 0],
             "since": None, "rows": []}
    call(path, "register", batch=batch)
    call(path, "register", batch={**BATCH, "since": batch["bounds"][1]})
    assert call(path, "list")["pending"] == [REF]
    assert call(path, "status")["delivery_pending"] == 0


def test_cli_before_first_poll(tmp_path, monkeypatch, capsys):
    import io

    from admin_ops import config

    settings = SimpleNamespace(state_path=tmp_path / "bot.sqlite3", allowed_admin_ids={1})
    monkeypatch.setattr(config, "get_ops_settings", lambda: settings)

    def cli(action, **payload):
        monkeypatch.setattr(store.sys, "stdin", io.StringIO(json.dumps({"action": action, **payload})))
        store.main()
        return json.loads(capsys.readouterr().out)

    assert cli("status")["runs"] == 0
    assert cli("register", batch=BATCH)["registered"]
    assert cli("finish", reviews={REF: result("missing:date")})["queued"] == 1
    pending = enqueue(settings.state_path, [event()], [1], timezone.utc)
    assert len(pending) == 1 and pending[0][0].startswith("review:")
    assert cli("status")["both"] == 1


def test_new_recipient_for_known_event(path):
    enqueue(path, [event()], [1], timezone.utc)
    mark(path, "one", 1, True)
    pending = enqueue(path, [event()], [1, 2], timezone.utc)
    assert [(key, admin) for key, admin, _ in pending] == [("one", 2)]
    assert call(path, "status")["events"] == 1


def test_reject_document_number_before_delivery(path):
    call(path, "register", batch=BATCH)
    data = result("missing:date")
    data["findings"][0]["reason"] = "Паспорт 00 00 № 000000"
    with pytest.raises(ValueError):
        submit(path, data)
    assert call(path, "list")["pending"] == [REF]
    assert call(path, "status")["delivery_pending"] == 0


def test_bad_second_review_rolls_back_first_and_delivery(path):
    other = "00000000-0000-4000-8000-000000000002"
    ref = store.digest(other)
    batch = copy.deepcopy(BATCH)
    batch["bounds"][-1] = 2
    batch["rows"].append(dict(ROW, run_id=other, ref=ref))
    call(path, "register", batch=batch)
    with pytest.raises(ValueError):
        call(path, "finish", reviews={REF: result("missing:date"), ref: dict(result(), checks={})})
    assert set(call(path, "list")["pending"]) == {REF, ref}
    assert call(path, "status")["delivery_pending"] == 0
    assert call(path, "status")["findings"] == 0


@pytest.mark.parametrize("text", ["Серия 00 00, номер 000000", " " * 3500 + "Описание"],
                         ids=["number-label", "oversize"])
def test_invalid_note_is_not_sent(path, text):
    call(path, "register", batch=BATCH)
    data = result("missing:date")
    data["findings"][0]["reason"] = text
    with pytest.raises(ValueError):
        submit(path, data)
    assert call(path, "status")["delivery_pending"] == 0


def test_restored_trace_validates_against_new_event_count(path):
    batch = dict(BATCH, rows=[dict(ROW, events=0, gaps=["trace/empty"])])
    call(path, "register", batch=batch)
    data = result("missing:date")
    with pytest.raises(ValueError):
        call(path, "finish", reviews={REF: data}, restored_events={REF: 21})
    assert call(path, "report", ref=REF)["metadata"]["events"] == 0
    assert call(path, "finish", reviews={REF: data}, restored_events={REF: 22})["queued"] == 1
    assert call(path, "report", ref=REF)["metadata"]["events"] == 22


def test_complete_trace_does_not_accept_out_of_range_events(path):
    call(path, "register", batch=BATCH)
    data = result("missing:date")
    data["findings"][0]["events"] = [51]
    with pytest.raises(ValueError):
        call(path, "finish", reviews={REF: data}, restored_events={REF: 51})
    assert call(path, "list")["pending"] == [REF]
