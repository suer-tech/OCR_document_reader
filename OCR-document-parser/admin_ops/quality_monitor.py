"""Aggregate OCR signals only. Never relay document values, log lines or exception messages."""
import asyncio
import logging
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import create_engine, text

from admin_ops.alerts import AlertTracker, critical_conditions

logger = logging.getLogger(__name__)

QUALITY = """
WITH health AS MATERIALIZED (
    SELECT id, empty_result, missing FROM ops_result_health WHERE finished_at >= :start AND finished_at < :end
)
SELECT count(*) FILTER (WHERE empty_result) AS empty_results,
       count(DISTINCT r.document_id) FILTER (WHERE cardinality(missing)>0) AS incomplete,
       count(*) AS completed,
       (SELECT string_agg(field || ' × ' || n, ', ' ORDER BY n DESC, field)
        FROM (SELECT unnest(missing) AS field, count(*) AS n FROM health
              GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 5) top_fields) AS gaps
FROM health JOIN pipeline_runs r ON r.id=health.id
"""
EVENTS = """
SELECT count(*) FILTER (WHERE step_name='response' AND e.status='error') AS no_response,
       count(*) FILTER (WHERE step_name='response' AND e.status='rejected') AS rejected,
       count(*) FILTER (WHERE step_name='response' AND e.status='missing') AS trace_missing,
       count(*) FILTER (WHERE step_name='model_parsed' AND e.status='error') AS model_errors
FROM pipeline_events e JOIN pipeline_runs r ON r.id=e.pipeline_run_id
WHERE r.finished_at >= :start AND r.finished_at < :end
"""
DIAGNOSTICS = """
WITH signals AS (
    SELECT route, codes->>-1 AS reason FROM ops_quality_signals
    WHERE detected >= :start AND detected < :end
)
SELECT count(*) FILTER (WHERE route='json_ok') AS json_repaired,
       count(*) FILTER (WHERE route='json_error') AS json_broken,
       count(*) FILTER (WHERE route='recovered') AS recovered,
       count(*) FILTER (WHERE route='exhausted') AS review_count,
       count(*) FILTER (WHERE route='gateway_failed') AS gateway_failed,
       count(*) FILTER (WHERE route='all_rejected') AS all_rejected,
       count(*) FILTER (WHERE route='required_rejected') AS required_rejected,
       count(*) FILTER (WHERE route IN ('attempt_failed','vision_failed')
                       AND reason IN ('timeout','connection')) AS timeout,
       count(*) FILTER (WHERE route IN ('attempt_failed','vision_failed')
                       AND reason IN ('empty_fields','empty_choices','empty_content')) AS empty_model,
       count(*) FILTER (WHERE route IN ('attempt_failed','vision_failed')
                       AND reason='invalid_schema') AS invalid_schema
FROM signals
"""
VOLUME = """
SELECT count(*) FILTER (WHERE created_at >= :start AND created_at < :end) AS arrivals,
       count(*) FILTER (WHERE finished_at >= :start AND finished_at < :end AND status='failed') AS failed,
       count(*) FILTER (WHERE status IN ('queued','retrying','processing') AND created_at < :stale) AS stale
FROM pipeline_runs
"""


def window_params(start, end):
    return {"start": start, "end": end, "stale": end - timedelta(minutes=5)}


def load_signals(url, start, end):
    params = window_params(start, end)
    engine = create_engine(url, connect_args={"connect_timeout": 4}, hide_parameters=True)
    result = {}
    try:
        with engine.connect() as conn:
            for query in (VOLUME, EVENTS, QUALITY, DIAGNOSTICS):
                try:
                    with conn.begin():
                        conn.execute(text("SET TRANSACTION READ ONLY"))
                        conn.execute(text("SET LOCAL statement_timeout = '4s'"))
                        result.update(conn.execute(text(query), params).mappings().one())
                except Exception as exc:  # noqa: BLE001 - isolate each source and recipient
                    logger.warning("ocr_signal_query_failed %s", type(exc).__name__)
        return result
    finally:
        engine.dispose()


LOG_FILTERS = {
    "exhausted": '{job="ocr-app",event="llm_call_failed"}',
    "retry_failures": '{job="ocr-app",event=~"agent_empty_fields_retry_failed|passport_empty_fields_retry_failed"}',
    "empty_retry": '{job="ocr-app",event=~"agent_empty_fields_retry|passport_empty_fields_retry"}',
}


async def log_counts(url, end, seconds):
    async with httpx.AsyncClient(timeout=5) as client:
        async def count(expr):
            response = await client.get(url.rstrip("/") + "/loki/api/v1/query", params={
                "time": str(int(end.timestamp() * 1e9)),
                "query": f"sum(count_over_time({expr}[{seconds}s]))",
            })
            response.raise_for_status()
            body = response.json()
            if body["status"] != "success" or body["data"]["resultType"] != "vector":
                raise ValueError("Invalid Loki response")
            values = body["data"]["result"]
            return int(float(values[0]["value"][1])) if values else 0

        return dict(zip(LOG_FILTERS, await asyncio.gather(*(count(expr) for expr in LOG_FILTERS.values())), strict=True))


async def snapshot(settings, start, end):
    if not settings.database_url.startswith("postgresql"):
        return {}
    first, last = (d.astimezone(timezone.utc).replace(tzinfo=None) for d in (start, end))
    db, logs = await asyncio.gather(
        asyncio.to_thread(load_signals, settings.database_url, first, last),
        log_counts(settings.loki_url, end, max(1, int((last - first).total_seconds()))),
        return_exceptions=True,
    )
    return {**(db if isinstance(db, dict) else {}), **(logs if isinstance(logs, dict) else {})}


LABELS = {
    "failed": "Обработка завершилась ошибкой",
    "stale": "Незавершённые запуски старше 5 мин",
    "empty_results": "Нет содержательных полей в готовом результате",
    "incomplete": "Пропуски обязательных полей в 3 и более документах (нужна проверка)",
    "no_response": "Ошибки вызова внешнего сервиса без HTTP-ответа",
    "rejected": "Неуспешные HTTP-ответы внешних сервисов",
    "trace_missing": "Ответ отсутствует в трассировке",
    "model_errors": "Ошибки попыток модели",
    "empty_model": "Пустые ответы модели по трассировке",
    "timeout": "Таймаут или потеря связи с моделью",
    "exhausted": "Сбои вызова модели после попыток",
    "retry_failures": "Ошибка повторного извлечения полей",
    "empty_retry": "Повтор из-за пустых полей",
}


def conditions(data):
    n = data.get("arrivals", 0)
    return {
        **{label: data.get(key, 0) > 0 for key, label in LABELS.items() if key not in {"incomplete", "empty_retry"}},
        LABELS["empty_retry"]: data.get("empty_retry", 0) >= 10,
        LABELS["incomplete"]: data.get("incomplete", 0) >= 3,
        "Всплеск HTTP-запросов на загрузку": (data.get("uploads") or 0) >= 30,
        "Всплеск входящих запусков": n >= 30,
        "Недоступны метрики API, воркера или очереди": any(
            data.get(k) is None for k in ("api_up", "worker_up", "rabbitmq_ready")
        ),
        "Неполные данные мониторинга БД или Loki": not all(k in data for k in LABELS),
        "В RabbitMQ нет потребителей": data.get("workers") == 0,
        "Очередь RabbitMQ от 20 сообщений": (data.get("rabbitmq_ready") or 0) >= 20,
    }


def describe(data):
    def val(key):
        return data.get(key, "н/д")

    return (f"Новых запусков {val('arrivals')}, завершено успешно {val('completed')}, "
            f"с ошибкой {val('failed')}.\n"
            f"Пустых результатов {val('empty_results')}, документов с пропусками обязательных полей {val('incomplete')}.\n"
            f"Частые пропуски по YAML: {data.get('gaps') or ('нет' if 'gaps' in data else 'н/д')}. "
            "Допустимый null требует сверки с источником.\n"
            f"Внешние вызовы завершённых запусков по трассировке: ошибки связи {val('no_response')}, "
            f"отказы провайдера {val('rejected')}, ошибки попыток модели {val('model_errors')}.\n"
            f"По трассировке: пустые ответы {val('empty_model')}, повторы из-за полей {val('empty_retry')}, "
            f"ошибки повторов {val('retry_failures')}, таймауты/связь {val('timeout')}.\n"
            f"🟡 JSON восстановлен {val('json_repaired')}, не исправлен {val('json_broken')}, "
            f"ошибки схемы {val('invalid_schema')}.\n"
            f"🟠 Успешный повтор {val('recovered')}, потеря обязательных полей {val('required_rejected')}.\n"
            f"🔴 Требуется проверка после отказа {val('review_count')}, "
            f"сбои вызова без результата {val('gateway_failed')}, "
            f"потеря всех значений {val('all_rejected')}. События могут относиться к одному документу.")


async def traffic(url):
    requests = 'ocr_http_requests_total{method="POST",route=~"/documents/(upload|ingest)"}'
    queries = {
        "workers": "sum(rabbitmq_queue_consumers)",
        "uploads": f"sum(increase({requests}[10m]))",
    }
    async with httpx.AsyncClient(timeout=4) as client:
        async def read(query):
            try:
                response = await client.get(url.rstrip("/") + "/api/v1/query", params={"query": query})
                response.raise_for_status()
                return round(float(response.json()["data"]["result"][0]["value"][1]))
            except (httpx.HTTPError, ValueError, OverflowError, IndexError, KeyError, TypeError):
                return None

        return dict(zip(queries, await asyncio.gather(*(read(q) for q in queries.values())), strict=True))


async def notify(bot, metrics):
    end = datetime.now(timezone.utc)
    signals, http = await asyncio.gather(snapshot(bot.settings, end - timedelta(minutes=10), end),
                                            traffic(bot.settings.prometheus_url))
    data = {**metrics, **signals, **http}
    active = {**critical_conditions(metrics), **conditions(data)}
    for recipient in bot.settings.allowed_admin_ids:
        tracker = bot.alert_trackers.setdefault(recipient, AlertTracker())
        pending = tracker.pending(active)
        if not pending:
            continue
        message = "⚠️ OCR · последние 10 мин (HTTP за 5 мин)\n" + "\n".join(f"• {name}" for name in pending)
        message += "\n" + describe(data)
        message += f"\nОчередь сейчас {data.get('rabbitmq_ready')}, потребителей {http.get('workers')}."
        message += f"\nPOST загрузки по Prometheus ≈ {http.get('uploads')} за 10 мин."
        try:
            await bot.send(recipient, message)
        except Exception as exc:  # noqa: BLE001 - isolate each source and recipient
            logger.warning("ocr_alert_delivery_failed %s", type(exc).__name__)
        else:
            tracker.confirm(pending)
