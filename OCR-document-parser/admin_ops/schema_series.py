"""An independent, read-only OCR monitor. No access to prompts or document values."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import create_engine, text

logger = logging.getLogger(__name__)
WINDOW = timedelta(minutes=15)
MIN_DOCUMENTS = 3
REASONS = {
    "object_expected": "ожидался объект", "missing_key": "нет обязательного ключа",
    "enum": "значение вне списка", "invalid_type": "другое нарушение схемы",
}
QUERY = """
SELECT detected, event_id, pipeline_run_id, delivery_id, document_id, profile_id, service, model,
       primary_model, route, codes, names
FROM ops_quality_signals
WHERE detected >= :start AND detected < :end AND route IN ('schema_check', 'recovered')
ORDER BY detected, event_id
"""


def fetch(engine, end, since):
    with engine.begin() as conn:
        conn.execute(text("SET TRANSACTION READ ONLY"))
        conn.execute(text("SET LOCAL statement_timeout = '4s'"))
        return conn.execute(text(QUERY), {"start": since - WINDOW, "end": end}).mappings().all()


def groups(rows, end, since):
    """Count a delivery event once, a document once per field, and all validation calls."""
    totals = defaultdict(list)
    failures = defaultdict(list)
    recovered = set()
    seen = set()
    for row in rows:
        if row["route"] == "recovered":
            if row["delivery_id"]:
                recovered.add((row["pipeline_run_id"], row["delivery_id"], row["service"], row["primary_model"]))
            continue
        codes, names = row["codes"], row["names"]
        if not isinstance(codes, list) or not codes or not row["event_id"] or row["event_id"] in seen:
            continue
        key = (row["profile_id"], row["service"], row["model"], codes[0])
        if not (all(isinstance(part, str) and re.fullmatch(r"[a-zA-Z0-9._:/-]{1,140}", part) for part in key)
                and re.fullmatch(r"[a-f0-9]{16}", codes[0]) and isinstance(names, list)
                and len(codes) == len(names) + 1):
            continue
        try:
            doc = str(UUID(str(row["document_id"])))
            run = str(UUID(str(row["pipeline_run_id"])))
        except ValueError:
            continue
        seen.add(row["event_id"])
        totals[key].append((doc, row["detected"]))
        by_field = defaultdict(set)
        for field, reason in zip(names, codes[1:], strict=True):
            if (isinstance(field, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,62}", field)
                    and isinstance(reason, str) and reason in REASONS):
                by_field[field].add(reason)
        for field, reasons in by_field.items():
            failures[key, field].append((doc, run, row["detected"], reasons, row["delivery_id"]))
    for (key, field), history in failures.items():
        # Find the first qualifying window since the last poll. Later arrivals
        # belong to the same series even if the first member has aged out.
        cases = [item for item in history if item[2] >= end - WINDOW]
        if not cases:
            continue
        members = cases
        if since < end and history[0][2] < end - WINDOW:
            left = 0
            counts = Counter()
            for doc, _, timestamp, _, _ in history:
                counts[doc] += 1
                while history[left][2] <= timestamp - WINDOW:
                    old = history[left][0]
                    counts[old] -= 1
                    if not counts[old]:
                        del counts[old]
                    left += 1
                # The event timestamp can precede the poll that first sees its DB commit.
                if timestamp >= end - WINDOW and len(counts) >= MIN_DOCUMENTS:
                    members = history[left:]
                    break
        total = {doc for doc, detected in totals[key] if detected >= end - WINDOW}
        _, service, model, _ = key
        documents = {}
        reasons = Counter()
        retries = set()
        for doc, run, _, issues, delivery in cases:
            documents[doc] = run
            reasons.update(sorted(issues))
            if (run, delivery, service, model) in recovered:
                retries.add(doc)
        detail = ", ".join(f"{REASONS[r]} × {n}" for r, n in reasons.most_common())
        line = (f"Затронуто {len(documents)} из {len(total)} док., "
                f"ответов с ошибкой {len(cases)} ({detail}). "
                f"Документов с успешным повтором на этапе {len(retries)}.")
        all_documents = {item[0]: item[1] for item in members}
        yield "|".join((*key, field)), all_documents, members[0][2], members[-1][2], line


def messages(db, header, documents):
    tagged = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ocr_alert_runs'").fetchone()
    pages = [""]
    for index, (doc, run) in enumerate(documents.items(), 1):
        number = tagged and db.execute("SELECT number FROM ocr_alert_runs WHERE pipeline_run_id=?", (run,)).fetchone()
        tag = f"#OCR{number[0]:04d} · " if number else ""
        item = f"\n{index}. {tag}document_id {doc}\n/trace {run}\n"
        # AdminBot.send splits at 3500. Do not split a document or /trace command.
        if len(header) + len(pages[-1]) + len(item) > 3450:
            pages.append("")
        pages[-1] += item
    for index, page in enumerate(pages, 1):
        yield header + (f"\nЧасть {index} из {len(pages)}" if len(pages) > 1 else "") + page


def enqueue(path, rows, admins, end, zone=timezone.utc, since=None, read_pending=True):
    """Keep incident lifetimes and per-recipient delivery separate from document alerts."""
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS schema_series (
            series TEXT PRIMARY KEY, last_error TEXT NOT NULL, sent_at TEXT NOT NULL,
            documents TEXT NOT NULL, reported INTEGER NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS schema_outbox (
            id INTEGER PRIMARY KEY, recipient INTEGER NOT NULL, body TEXT NOT NULL)""")
        if rows is not None:
            update_series(db, rows, admins, end, zone, since or end)
        if not read_pending:
            return
        return db.execute("SELECT id,recipient,body FROM schema_outbox ORDER BY id").fetchall()


def update_series(db, rows, admins, end, zone, since):
    cutoff = (end - WINDOW).isoformat()
    current = list(groups(rows, end, since))
    first = {series: earliest for series, _, earliest, _, _ in current}
    for series, members, reported, last_error in db.execute(
        "SELECT series, documents, reported, last_error FROM schema_series WHERE last_error < ?", (cutoff,)
    ).fetchall():
        # A new failure can bridge the window boundary between two polls.
        if series in first and first[series] - datetime.fromisoformat(last_error) < WINDOW:
            continue
        known = dict(json.loads(members))
        if len(known) > reported:
            notify_series(db, series, known, reported, "Новых случаев нет.", admins, end, zone)
        db.execute("DELETE FROM schema_series WHERE series=?", (series,))
    for series, documents, _, latest, line in current:
        prior = db.execute("SELECT sent_at, documents, reported FROM schema_series WHERE series=?", (series,)).fetchone()
        if not prior and len(documents) < MIN_DOCUMENTS:
            continue
        sent_at, members, reported = prior or ("", "[]", 0)
        known = dict(json.loads(members))
        known.update(documents)
        db.execute("INSERT OR REPLACE INTO schema_series VALUES(?,?,?,?,?)",
                   (series, latest.isoformat(), sent_at, json.dumps(list(known.items())), reported))
        if sent_at <= cutoff and len(known) > reported:
            notify_series(db, series, known, reported, line, admins, end, zone)


def notify_series(db, series, known, reported, line, admins, end, zone):
    profile, service, model, digest, field = series.split("|")
    new = dict(list(known.items())[reported:])
    local = end.replace(tzinfo=timezone.utc).astimezone(zone)
    header = (f"🟠 OCR · серия нарушений схемы · {field}\n"
              f"{profile} · {service} · {model}\nСхема {digest} · {local:%d.%m %H:%M} ({zone})\n"
              f"Последние {WINDOW // timedelta(minutes=1)} мин\n{line}\n"
              f"Всего документов в серии {len(known)} · новых {len(new)}\n")
    for body in messages(db, header, new):
        db.executemany("INSERT INTO schema_outbox(recipient,body) VALUES(?,?)",
                       [(admin, body) for admin in admins])
    db.execute("UPDATE schema_series SET sent_at=?, reported=? WHERE series=?",
               (end.isoformat(), len(known), series))


def acknowledge(path, identity):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DELETE FROM schema_outbox WHERE id=?", (identity,))


async def collect(bot, engine, end, previous):
    path = bot.settings.state_path
    admins = bot.settings.allowed_admin_ids
    since = max(previous or end, end - WINDOW)
    try:
        rows = await asyncio.to_thread(fetch, engine, end, since)
    except Exception as exc:  # noqa: BLE001 - retry pending deliveries even during an OCR outage
        logger.warning("schema_series_read_failed %s", type(exc).__name__)
        rows = None
    await asyncio.to_thread(enqueue, path, rows, admins, end, ZoneInfo(bot.settings.timezone), since, read_pending=False)
    return end if rows is not None else previous


async def deliver(bot):
    path = bot.settings.state_path
    pending = await asyncio.to_thread(enqueue, path, None, [], None)
    for identity, admin, body in pending:
        if admin in bot.settings.allowed_admin_ids:
            try:
                await bot.send(admin, body)
            except Exception as exc:  # noqa: BLE001 - one recipient cannot block others
                logger.warning("schema_series_send_failed %s", type(exc).__name__)
                continue
        await asyncio.to_thread(acknowledge, path, identity)


async def poll(bot, engine, pause=asyncio.sleep):
    previous = None
    sender = None
    try:
        while True:
            try:
                previous = await collect(bot, engine, datetime.now(timezone.utc).replace(tzinfo=None), previous)
                if sender is None or sender.done():
                    if sender is not None and sender.exception():
                        logger.warning("schema_series_delivery_failed %s", type(sender.exception()).__name__)
                    sender = asyncio.create_task(deliver(bot))
            except Exception as exc:  # noqa: BLE001 - independent of existing alerts
                logger.warning("schema_series_failed %s", type(exc).__name__)
            await pause(60)
    finally:
        if sender is not None:
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)


async def monitor_series(bot):
    url = bot.settings.database_url
    if not url.startswith("postgresql"):
        return
    engine = create_engine(url, pool_pre_ping=True, connect_args={"connect_timeout": 4}, hide_parameters=True)
    try:
        await poll(bot, engine)
    finally:
        engine.dispose()
