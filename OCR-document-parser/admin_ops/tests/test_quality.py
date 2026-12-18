import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import yaml

from admin_ops import quality_monitor as monitor
from admin_ops.daily_summary import report_window
from admin_ops.quality_view import generate


def test_today():
    end = datetime(2026, 12, 16, 19, tzinfo=timezone.utc)
    assert report_window(end) == (end.replace(hour=0), end)


def test_contracts():
    profiles = Path(__file__).resolve().parents[2] / "src/ocr_platform/config/pipelines/profiles"
    sql = generate(profiles)
    for path in profiles.glob("*.yaml"):
        fields = yaml.safe_load(path.read_text(encoding="utf-8"))["fields"]
        branch = next((s for s in sql.splitlines() if s.startswith(f"WHEN '{path.stem}'")), "")
        for name, spec in fields.items():
            assert (repr(name) in branch) == bool(spec.get("required"))
    assert "GRANT SELECT ON public.ops_result_health TO ops_reader" in sql
    assert "-> k -> 'presence_check' ->> 'status') IS DISTINCT FROM 'absent'" in sql


def test_thresholds():
    for n, expected in [(29, False), (30, True), (31, True)]:
        assert monitor.conditions({"arrivals": n})["Всплеск входящих запусков"] is expected
    for missing, total, expected in [(2, 2, False), (3, 6, True), (3, 1000, True)]:
        assert monitor.conditions({"incomplete": missing, "completed": total})[monitor.LABELS["incomplete"]] is expected
    for key, label in monitor.LABELS.items():
        assert not monitor.conditions({})[label]
        assert monitor.conditions({key: 10})[label]


def test_retry(monkeypatch):
    data = dict.fromkeys(monitor.LABELS, 0)
    data.update(empty_model=1, private="SECRET")
    monkeypatch.setattr(monitor, "snapshot", AsyncMock(return_value=data))
    monkeypatch.setattr(monitor, "traffic", AsyncMock(return_value={"workers": 10}))
    bot = SimpleNamespace(settings=SimpleNamespace(prometheus_url="", allowed_admin_ids=[1, 2]), alert_trackers={},
                          send=AsyncMock(side_effect=[RuntimeError(), None, None]))
    for _ in range(4):
        asyncio.run(monitor.notify(bot, {"api_up": 1, "worker_up": 1, "rabbitmq_ready": 0}))
    assert [call.args[0] for call in bot.send.await_args_list] == [1, 2, 1]
    assert "SECRET" not in str(bot.send.await_args_list)
    assert "Пустые ответы" in bot.send.await_args_list[0].args[1]


def test_loki(monkeypatch):
    client = httpx.AsyncClient

    def respond(request):
        query = request.url.params["query"]
        assert "[600s]" in query
        assert "empty_content" not in query and "timeout" not in query
        rows = [{"value": [0, "2"]}] if "llm_call_failed" in query else []
        return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector", "result": rows}})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond)))
    result = asyncio.run(monitor.log_counts("http://mock", datetime.now(timezone.utc), 600))
    assert result["exhausted"] == 2 and "timeout" not in result and "empty_model" not in result


def test_partial_outage(monkeypatch):
    monkeypatch.setattr(monitor, "load_signals", lambda *args: {"failed": 1})
    monkeypatch.setattr(monitor, "log_counts", AsyncMock(side_effect=httpx.TimeoutException("secret")))
    now = datetime.now(timezone.utc)
    settings = SimpleNamespace(database_url="postgresql://mock", loki_url="")
    assert asyncio.run(monitor.snapshot(settings, now, now)) == {"failed": 1}
    with pytest.raises(ValueError):
        generate(Path("absent"))


def test_http_surge(monkeypatch):
    client = httpx.AsyncClient

    def respond(request):
        query = request.url.params["query"]
        assert "offset" not in query
        value = "30" if "[10m]" in query else "10"
        return httpx.Response(200, json={"data": {"result": [{"value": [0, value]}]}})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond)))
    data = asyncio.run(monitor.traffic("http://mock"))
    assert data == {"workers": 10, "uploads": 30}
    label = "Всплеск HTTP-запросов на загрузку"
    assert monitor.conditions(data)[label]
    assert not monitor.conditions({"uploads": 29})[label]
    assert not monitor.conditions({"uploads": None})[label]


def test_stale_boundary():
    end = datetime(2026, 12, 16, 10, tzinfo=timezone.utc)
    params = monitor.window_params(end - timedelta(minutes=10), end)
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE pipeline_runs(created_at TEXT, finished_at TEXT, status TEXT)")
        for status in ("queued", "retrying", "processing", "failed", "done"):
            for seconds in (299, 300, 301):
                db.execute("DELETE FROM pipeline_runs")
                db.execute("INSERT INTO pipeline_runs VALUES(?,NULL,?)", (str(end - timedelta(seconds=seconds)), status))
                row = db.execute(monitor.VOLUME, {k: str(v) for k, v in params.items()}).fetchone()
                assert row[-1] == int(seconds > 300 and status in {"queued", "retrying", "processing"})


def test_unique_documents():
    with sqlite3.connect(":memory:") as db:
        db.create_function("cardinality", 1, len)
        db.execute("CREATE TABLE pipeline_runs(id INT, document_id INT)")
        db.execute("CREATE TABLE ops_result_health(id INT, finished_at INT, empty_result INT, missing TEXT)")
        db.executemany("INSERT INTO pipeline_runs VALUES(?,?)", [(1, 1), (2, 1), (3, 2), (4, 3), (5, 4)])
        db.executemany("INSERT INTO ops_result_health VALUES(?,?,0,?)",
                       [(1, 0, "x"), (2, 1, "xy"), (3, 2, "z"), (4, 10, "y"), (5, 5, "")])
        # Only the list of top field names needs PostgreSQL unnest/string_agg.
        query = monitor.QUALITY.split(",\n       (SELECT string_agg")[0] + "\nFROM health JOIN pipeline_runs r ON r.id=health.id"
        assert db.execute(query, {"start": 0, "end": 10}).fetchone() == (0, 2, 4)
        assert db.execute(query, {"start": 0, "end": 11}).fetchone() == (0, 3, 5)
