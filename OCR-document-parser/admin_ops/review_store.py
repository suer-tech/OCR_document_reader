"""Server-side OCR review journal. Only redacted diagnostics, never documents or prompts."""
import hashlib
import json
import re
import sqlite3
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path
from uuid import UUID

# Either the SSH review client or the polling loop can reach a fresh volume first.
SCHEMA = """
CREATE TABLE IF NOT EXISTS main.tesseract_delivery(
    event_id TEXT, recipient INTEGER, body TEXT, retry_at REAL DEFAULT 0,
    PRIMARY KEY(event_id,recipient));
CREATE TABLE IF NOT EXISTS main.ocr_alert_runs(
    number INTEGER PRIMARY KEY, pipeline_run_id TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS audit.batches(
    slot TEXT PRIMARY KEY, until_utc TEXT UNIQUE NOT NULL, total INTEGER, sampled INTEGER);
CREATE TABLE IF NOT EXISTS audit.runs(
    run_id TEXT PRIMARY KEY, ref TEXT UNIQUE NOT NULL, profile TEXT, slot TEXT REFERENCES batches(slot),
    metadata TEXT, review TEXT, reviewed_at TEXT, tag TEXT);
CREATE TABLE IF NOT EXISTS audit.events(
    event_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(run_id), route TEXT,
    details TEXT NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE INDEX IF NOT EXISTS audit.by_run ON events(run_id);
CREATE TABLE IF NOT EXISTS audit.findings(
    run_id TEXT NOT NULL REFERENCES runs(run_id), issue TEXT NOT NULL, monitor INTEGER DEFAULT 0,
    reviewer INTEGER DEFAULT 0, created_at TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(run_id,issue));
CREATE TABLE IF NOT EXISTS audit.notified(
    run_id TEXT, issue TEXT, recipient INTEGER, delivery_key TEXT NOT NULL,
    PRIMARY KEY(run_id,issue,recipient), FOREIGN KEY(run_id,issue) REFERENCES findings(run_id,issue));
"""
FIELD = re.compile(r"[a-z][a-z0-9_.]{0,119}")
KEY = re.compile(r"[a-z0-9_.:-]{1,160}")
LOSS = {"required_rejected", "all_rejected"}
STATUSES = {"ok", "error", "suspect", "insufficient"}
# Both writers use the same transaction and lock order. The existing bot state
# owns the retry queue and #OCR numbers, the attached database owns the journal.
def attach(db, path):
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("ATTACH DATABASE ? AS audit", (str(Path(path).with_name("ocr_review.sqlite3")),))
    db.executescript(SCHEMA)
    db.execute("BEGIN IMMEDIATE")


def digest(run):
    return hashlib.sha256(run.encode()).hexdigest()[:16]


def dump(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def event_keys(route, names, event):
    fields = [n for n in names if isinstance(n, str) and FIELD.fullmatch(n)]
    if route in LOSS and fields:
        return ["missing:" + n for n in dict.fromkeys(fields)]
    if route in {"empty_result", "all_rejected"}:
        return ["empty:result"]
    return ["event:" + event]


def record(db, run, keys, source):
    for key in keys:
        db.execute(f"""INSERT INTO audit.findings(run_id,issue,{source}) VALUES(?,?,1)
                       ON CONFLICT(run_id,issue) DO UPDATE SET {source}=1 WHERE {source}=0""", (run, key))


def reserve(db, run, keys, admin, delivery):
    return [k for k in keys if db.execute(
        "INSERT OR IGNORE INTO audit.notified VALUES(?,?,?,?)", (run, k, admin, delivery)).rowcount]


def monitor(db, row, admins, zone, tag, formatter):
    run = str(row.get("pipeline_run_id") or "")
    event = str(row.get("event_id") or row["row_id"])
    route = row["route"]
    if not run:
        run = "unlinked:" + event
    known = db.execute("SELECT 1 FROM audit.events WHERE event_id=?", (event,)).fetchone()
    pending = [a for a in admins if not db.execute(
        "SELECT 1 FROM tesseract_delivery WHERE event_id=? AND recipient=?", (event, a)).fetchone()]
    if known and not pending:
        return
    names = row.get("names") or []
    keys = event_keys(route, names, event)
    prefix = tag(db, row.get("pipeline_run_id"))
    if not known:
        db.execute("""INSERT INTO audit.runs(run_id,ref,profile,tag) VALUES(?,?,?,?)
                      ON CONFLICT(run_id) DO UPDATE SET tag=excluded.tag""",
                   (run, digest(run), row.get("profile_id"), prefix.strip()))
        details = {k: row.get(k) for k in (
            "names", "codes", "revision", "attempt", "provider_code", "failure_kind",
            "model", "service", "http_ms", "status", "retry_count", "populated_before", "populated_after")}
        details["detected"] = row["detected"].isoformat()
        details["keys"] = keys
        db.execute("INSERT INTO audit.events(event_id,run_id,route,details) VALUES(?,?,?,?)",
                   (event, run, route, dump(details)))
        record(db, run, keys, "monitor")
    for admin in admins:
        # Seed receipts from the original queue, including already delivered alerts.
        fresh = reserve(db, run, keys, admin, event)
        if admin not in pending:
            continue
        body = None
        if fresh:
            if route in LOSS and names:
                row = dict(row, names=[k.partition(":")[2] for k in fresh if k.startswith("missing:")])
            body = prefix + formatter(row, zone)
        db.execute("INSERT INTO tesseract_delivery(event_id,recipient,body) VALUES(?,?,?)",
                   (event, admin, body))


def signals(db, run):
    return [{"event": e, "route": route, **json.loads(details)} for e, route, details in db.execute(
        "SELECT event_id,route,details FROM audit.events WHERE run_id=? ORDER BY rowid", (run,))]


def require(condition):
    if not condition:
        raise ValueError("Invalid review or incomplete coverage")


def note(s, limit):
    # Reject common accidental leaks before persistence and Telegram delivery.
    require(isinstance(s, str) and s.strip() and len(s) <= limit and not re.search(
        r"[\x00-\x1f]|https?://|@\w|(?:\d[\s№-]*){10}|"
        r"(?<!\d)\d{2}\s*\d{2}\s*[,;]?\s*(?:номер|ном\.?|N)\s*[:№]?\s*\d{6}(?!\d)|"
        r"(?:bearer|password|token|secret)\s*[:= ]", s, re.IGNORECASE))
    return s


def check_review(data, metadata, events):
    require(set(data) == {"verdict", "reason", "fix", "checks", "findings"})
    require(data["verdict"] in STATUSES)
    note(data["reason"], 4000)
    note(data["fix"], 3000)
    checks = data["checks"]
    require(isinstance(checks, dict) and set(metadata["fields"]) == set(checks))
    require(all(v in STATUSES for v in checks.values()))
    findings = data["findings"]
    require(isinstance(findings, list))
    levels = set()
    seen = set()
    known = {key for signal in events for key in signal["keys"]}
    for item in findings:
        require(set(item) == {"key", "level", "reason", "fix", "events"})
        key = item["key"]
        require(key not in seen and (key in known or KEY.fullmatch(key)))
        kind, _, field = key.partition(":")
        require((kind == "event" and key in known) or (
            kind in {"empty", "missing", "wrong", "party", "duplicate", "logic", "status",
                     "retry", "model", "latency", "validation", "other"} and FIELD.fullmatch(field)))
        require(item["level"] in {"error", "suspect"})
        note(item["reason"], 800)
        note(item["fix"], 600)
        require(isinstance(item["events"], list) and all(
            type(n) is int and 1 <= n <= metadata["events"] for n in item["events"]))
        levels.add(item["level"])
        seen.add(key)
    for field, status in checks.items():
        if status in {"error", "suspect"}:
            require(any(i["key"].partition(":")[2] == field and i["level"] == status for i in findings))
    expected = "error" if "error" in levels else "suspect" if levels else None
    require(data["verdict"] == expected if expected else data["verdict"] in {"ok", "insufficient"})


def notify(db, run, profile, ref, findings, admins):
    if not findings:
        return 0
    from admin_ops.tesseract_alerts import run_tag
    require(bool(admins))
    prefix = run_tag(db, run)
    db.execute("UPDATE audit.runs SET tag=? WHERE run_id=?", (prefix.strip(), run))
    record(db, run, [i["key"] for i in findings], "reviewer")
    queued = 0
    for admin in admins:
        # Only new issues get a Telegram message. An independent second issue
        # on the very same field must not disappear behind the first one.
        chunks = []
        header = f"{prefix}Ревью OCR · {profile} · {ref}\n/trace {run}\n"
        for item in findings:
            key = item["key"]
            level = "🔴 Ошибка" if item["level"] == "error" else "🟠 Подозрение"
            numbers = ", ".join(map(str, item["events"][:20])) or "нет данных"
            line = f"\n{level} · {key}\n{item['reason']}\nПроверка: {item['fix']}\nСобытия: {numbers}\n"
            if not chunks or len(chunks[-1]) + len(line) > 3100:
                chunks.append(header)
            delivery = f"review:{ref}:{len(chunks)}"
            if reserve(db, run, [key], admin, delivery):
                chunks[-1] += line
        for number, body in enumerate(chunks, 1):
            if body != header:
                db.execute("INSERT INTO tesseract_delivery(event_id,recipient,body) VALUES(?,?,?)",
                           (f"review:{ref}:{number}", admin, body))
                queued += 1
    return queued


def register(db, batch, *, legacy=False):
    slot, until, total, sampled = batch["bounds"]
    datetime.fromisoformat(slot)
    datetime.fromisoformat(until)
    require(sampled == len(batch["rows"]) <= 20 and sampled <= total)
    current = db.execute("SELECT max(until_utc) FROM audit.batches").fetchone()[0]
    saved = db.execute("SELECT until_utc FROM audit.batches WHERE slot=?", (slot,)).fetchone()
    if saved:
        recorded = {t[0] for t in db.execute("SELECT ref FROM audit.runs WHERE slot=?", (slot,))}
        require(saved[0] == until and recorded == {r["ref"] for r in batch["rows"]})
        return
    require(legacy or (current == batch["since"] and (not current or until > current)))
    db.execute("INSERT INTO audit.batches VALUES(?,?,?,?)", (slot, until, total, sampled))
    for row in batch["rows"]:
        run = str(UUID(row["run_id"]))
        require(digest(run) == row["ref"] and FIELD.fullmatch(row["profile"]))
        meta = {k: row[k] for k in ("fields", "events", "logs", "gaps", "revision", "status",
                                    "elapsed", "retry_count", "finished_at")}
        require(all(FIELD.fullmatch(k) for k in meta["fields"]))
        result = dump(row["review"]) if legacy and row.get("review") else None
        added = db.execute("""INSERT INTO audit.runs(run_id,ref,profile,slot,metadata,review)
                   VALUES(?,?,?,?,?,?) ON CONFLICT(run_id) DO UPDATE SET
                   slot=excluded.slot,profile=excluded.profile,metadata=excluded.metadata,
                   review=excluded.review WHERE runs.slot IS NULL""",
                           (run, row["ref"], row["profile"], slot, dump(meta), result))
        require(added.rowcount == 1)


def dispatch(db, request, admins):
    action = request["action"]
    if action == "seed":
        # The one-off historical import must never become a way to silently finish live batches.
        if db.execute("SELECT 1 FROM audit.batches LIMIT 1").fetchone():
            require(all(db.execute("SELECT 1 FROM audit.batches WHERE slot=? AND until_utc=?",
                                   b["bounds"][:2]).fetchone() for b in request["batches"]))
        for batch in request["batches"]:
            register(db, batch, legacy=True)
        return {"imported": db.execute("SELECT count(review) FROM audit.runs").fetchone()[0]}
    if action == "register":
        register(db, request["batch"])
        return {"registered": True}
    if action == "list":
        bounds = db.execute("SELECT * FROM audit.batches ORDER BY slot DESC LIMIT 1").fetchone()
        rows = [] if not bounds else db.execute("""SELECT ref,profile,review IS NOT NULL,metadata
                FROM audit.runs WHERE slot=? ORDER BY ref""", (bounds[0],)).fetchall()
        pending = db.execute("SELECT ref FROM audit.runs WHERE slot IS NOT NULL AND review IS NULL").fetchall()
        return {"bounds": bounds, "rows": rows, "pending": [p[0] for p in pending]}
    if action == "report":
        ref = request["ref"]
        if re.fullmatch(r"#?OCR[0-9]+", ref, re.IGNORECASE):
            ref = "#" + ref.lstrip("#").upper()
        row = db.execute("""SELECT run_id,ref,tag,profile,slot,metadata,review FROM audit.runs
                            WHERE ref=? OR tag=? OR run_id=?""", (ref, ref, ref)).fetchone()
        require(row)
        return {"run_id": row[0], "ref": row[1], "tag": row[2], "profile": row[3], "slot": row[4],
                "metadata": json.loads(row[5] or "null"), "review": json.loads(row[6] or "null"),
                "signals": signals(db, row[0])}
    if action == "signals":
        row = db.execute("SELECT run_id FROM audit.runs WHERE ref=?", (request["ref"],)).fetchone()
        require(row)
        return signals(db, row[0])
    if action == "history":
        return db.execute("""SELECT slot,ref,review FROM audit.runs WHERE slot IS NOT NULL
                             ORDER BY slot DESC,ref LIMIT 40""").fetchall()
    if action == "finish":
        count = queued = 0
        for ref, data in request["reviews"].items():
            row = db.execute("""SELECT run_id,profile,metadata,review FROM audit.runs
                                WHERE ref=? AND slot IS NOT NULL""", (ref,)).fetchone()
            require(row)
            run, profile, meta, existing = row
            if existing:
                require(json.loads(existing) == data)
                continue
            metadata = json.loads(meta)
            # A local backfill can restore events missing from the initial export.
            # Keep the original gap report and never widen a complete trace.
            restored = request.get("restored_events", {}).get(ref)
            if metadata["gaps"] and type(restored) is int and restored > metadata["events"]:
                metadata["events"] = restored
            check_review(data, metadata, signals(db, run))
            db.execute("UPDATE audit.runs SET review=?,metadata=?,reviewed_at=CURRENT_TIMESTAMP WHERE run_id=?",
                       (dump(data), dump(metadata), run))
            queued += notify(db, run, profile, ref, data["findings"], admins)
            count += 1
        return {"recorded": count, "unchanged": len(request["reviews"])-count, "queued": queued}
    if action == "status":
        return {name: db.execute("SELECT count(*) FROM " + table).fetchone()[0] for name, table in {
            "runs": "audit.runs", "events": "audit.events", "findings": "audit.findings",
            "reviewed": "audit.runs WHERE review IS NOT NULL",
            "pending": "audit.runs WHERE slot IS NOT NULL AND review IS NULL",
            "delivery_pending": "tesseract_delivery WHERE body IS NOT NULL",
            "both": "audit.runs r WHERE r.review IS NOT NULL AND EXISTS "
                    "(SELECT 1 FROM audit.events e WHERE e.run_id=r.run_id)",
        }.items()}
    raise ValueError("Unknown request")


def main():
    from admin_ops.config import get_ops_settings
    settings = get_ops_settings()
    request = json.load(sys.stdin)
    with closing(sqlite3.connect(settings.state_path, timeout=15)) as db, db:
        attach(db, settings.state_path)
        result = dispatch(db, request, settings.allowed_admin_ids)
    print(dump(result))


if __name__ == "__main__":
    main()
