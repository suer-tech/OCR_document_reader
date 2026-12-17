"""Per-event OCR notifications, independent of aggregate alarms and their cooldown."""
import asyncio
import logging
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import create_engine, text

from admin_ops import review_store
from admin_ops.incident_text import MODEL_ROUTES, incident

logger = logging.getLogger(__name__)
DOCUMENT_TYPES = {
    "court_decision", "rtk", "rtk2", "rtk3", "passport_main", "passport_registration",
    "bankruptcy_application", "procedure_completion", "financial_manager_report", "unknown",
}
REASONS = {
    "direct": "прямой вызов",
    "configured": "локальный движок выбран конфигурацией",
    "empty": "RouterAI вернул пустой текст",
    "error": "ошибка RouterAI",
}


def format_event(row, zone):
    def attr(key):
        value = row.get(key)
        if key == "document_type" and value not in DOCUMENT_TYPES:
            return "—"
        return str(value) if value is not None and re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}", str(value)) else "—"

    def stamp(key):
        value = row.get(key)
        return value.replace(tzinfo=timezone.utc).astimezone(zone).strftime("%d.%m.%Y %H:%M:%S") if value else "—"

    kind, _, reason = attr("route").partition("_")
    start = row["started_at"] or row["received"]
    elapsed = (row["detected"] - start).total_seconds()
    if row.get("route") in MODEL_ROUTES | {"vision_failed", "empty_result", "all_rejected", "required_rejected"}:
        header = incident(row) + f"{stamp('detected')} ({zone}) · этап {attr('service')}\n"
    elif row.get("route") == "model_http200":
        model = row.get("model")
        if not isinstance(model, str) or not re.fullmatch(r"[a-zA-Z0-9._:/-]{1,140}", model):
            model = "—"
        cause = ("Модель недоступна новым пользователям" if row.get("failure_kind") == "model_unavailable"
                 else "Ошибка провайдера в теле ответа")
        header = (
            "🚨 КРИТИЧНО · ошибка модели при HTTP 200\n"
            f"{stamp('detected')} ({zone}) · {cause}\n"
            f"Модель {model} · этап {attr('service')}\n"
            f"Код провайдера {attr('provider_code')} · ответ за {attr('http_ms')} мс\n"
        )
    else:
        header = (
            "🚨 КРИТИЧНО · вызван Tesseract\n"
            f"{stamp('detected')} ({zone}) · {REASONS.get(reason, 'причина неизвестна')}\n"
            f"Формат {kind} · страниц на входе {attr('pages')} · язык rus+eng\n"
        )
    return header + (
        f"Профиль {attr('profile_id')} · тип {attr('document_type')} · страница {attr('page_type')}\n"
        f"Источник {attr('source_type')} · статус {attr('status')}\n"
        f"Поступил {stamp('received')} · старт {stamp('started_at')}\n"
        f"До события {elapsed:.1f} с · завершён {stamp('finished_at')}\n"
        f"Попытка воркера (с 0) {attr('attempt')} · повторов задания {attr('retry_count')}\n"
        f"document_id: {attr('document_id')}\npipeline_run_id: {attr('pipeline_run_id')}\n"
        f"ingest_id: {attr('ingest_id')} · external_id (UUID): {attr('external_id')}\n"
        f"event_id: {attr('event_id')} · запись {attr('row_id')}\n"
        f"delivery_id: {attr('delivery_id')}\n"
        f"Воркер {attr('worker')} · ревизия {attr('revision')}\n"
        f"/trace {attr('pipeline_run_id')}"
    )


def quality_notifications(rows, now):
    """Match only the same delivery. Never notify or allocate a tag for a summary."""
    summaries = {(r["pipeline_run_id"], r["delivery_id"]): r for r in rows
                 if r["route"] == "result_summary" and r.get("delivery_id")}
    alerts = []
    for row in rows:
        if row["route"] == "result_summary":
            continue
        if row["route"] in MODEL_ROUTES:
            summary = summaries.get((row["pipeline_run_id"], row.get("delivery_id")))
            if summary:
                # ops_quality_signals exposes payload.count as pages for every route.
                row = dict(row, result_total=summary["pages"], result_filled=summary["populated_after"],
                           missing_required=summary["names"], result_review=summary["review"])
            elif row["status"] != "failed":
                # Trace publication follows the commit. Allow a short grace period,
                # bounded even if the worker dies or runs an older version.
                until = row["detected"] + timedelta(seconds=60)
                if row.get("finished_at"):
                    until = min(until, row["finished_at"] + timedelta(seconds=4))
                if now < until:
                    continue
        alerts.append(row)
    return alerts


def fetch(engine, *, model_errors=False, quality=False):
    with engine.begin() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        conn.execute(text("SET LOCAL statement_timeout = '3s'"))
        query = ("SELECT * FROM ops_model_http200_events ORDER BY detected" if model_errors
                 else "SELECT * FROM ops_tesseract_events ORDER BY detected")
        if quality:
            query = """SELECT * FROM ops_quality_signals
                       WHERE route IN ('gateway_failed','exhausted','recovered','vision_failed','all_rejected',
                                       'required_rejected','empty_result','result_summary') ORDER BY detected"""
            rows = conn.execute(text(query)).mappings().all()
            return quality_notifications(rows, datetime.now(timezone.utc).replace(tzinfo=None))
        return conn.execute(text(query)).mappings().all()


def run_tag(db, run_id):
    if not run_id:
        return ""
    # Append-only mapping shared by all event sources and recipients.
    key = (str(run_id),)
    db.execute("INSERT INTO ocr_alert_runs(pipeline_run_id) VALUES(?) ON CONFLICT(pipeline_run_id) DO NOTHING", key)
    number, = db.execute("SELECT number FROM ocr_alert_runs WHERE pipeline_run_id=?", key).fetchone()
    return f"#OCR{number:04d} "


def enqueue(path, rows, admins, zone):
    with closing(sqlite3.connect(path)) as db, db:
        review_store.attach(db, path)
        for row in rows:
            review_store.monitor(db, row, admins, zone, run_tag, format_event)
        return db.execute("""SELECT event_id,recipient,body FROM tesseract_delivery
                             WHERE body IS NOT NULL AND retry_at<=? ORDER BY retry_at,rowid""",
                          (time.time(),)).fetchall()


def mark(path, event_id, admin, sent):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""UPDATE tesseract_delivery SET body=CASE WHEN ? THEN NULL ELSE body END,
                      retry_at=? WHERE event_id=? AND recipient=?""", (sent, time.time() + 10, event_id, admin))


async def deliver(bot, rows):
    settings = bot.settings
    admins = settings.allowed_admin_ids
    pending = await asyncio.to_thread(enqueue, settings.state_path, rows, admins, ZoneInfo(settings.timezone))
    for event_id, admin, body in pending:
        if admin not in admins:
            continue
        try:
            await bot.send(admin, body)
        except Exception as exc:  # noqa: BLE001 - keep failed recipient pending
            logger.warning("tesseract_delivery_failed %s", type(exc).__name__)
            await asyncio.to_thread(mark, settings.state_path, event_id, admin, False)
        else:
            await asyncio.to_thread(mark, settings.state_path, event_id, admin, True)


async def monitor_tesseract(bot):
    url = bot.settings.database_url
    if not url.startswith("postgresql"):
        return
    engine = create_engine(url, pool_pre_ping=True, connect_args={"connect_timeout": 4}, hide_parameters=True)
    logger.info("tesseract_monitor_started")
    try:
        while True:
            try:
                rows = await asyncio.to_thread(fetch, engine)
            except Exception as exc:  # noqa: BLE001 - still retry stored notifications
                logger.warning("tesseract_source_failed %s", type(exc).__name__)
                rows = []
            try:
                rows.extend(await asyncio.to_thread(fetch, engine, model_errors=True))
            except Exception as exc:  # noqa: BLE001 - preserve independent Tesseract delivery
                logger.warning("model_http200_source_failed %s", type(exc).__name__)
            try:
                rows.extend(await asyncio.to_thread(fetch, engine, quality=True))
            except Exception as exc:  # noqa: BLE001 - preserve other incident sources
                logger.warning("quality_signal_source_failed %s", type(exc).__name__)
            try:
                await deliver(bot, rows)
            except Exception as exc:  # noqa: BLE001 - state may be temporarily locked
                logger.warning("tesseract_monitor_failed %s", type(exc).__name__)
            await asyncio.sleep(2)
    finally:
        engine.dispose()
