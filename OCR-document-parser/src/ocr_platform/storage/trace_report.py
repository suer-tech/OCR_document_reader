"""Operator-only reader for the trace archive. Never exposed by the document API."""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import select

from ocr_platform.config.settings import get_settings
from ocr_platform.storage import repository, trace_store
from ocr_platform.storage.models import PipelineEvent, PipelineRun


def recent() -> list[dict]:
    with repository.get_session() as session:
        runs = session.scalars(select(PipelineRun).order_by(PipelineRun.created_at.desc()).limit(100))
        return [{"id": run.id, "profile": run.profile_id, "status": run.status,
                 "created": run.created_at.isoformat() + "Z"} for run in runs]


def find(key: str) -> list[dict]:
    uid = str(UUID(key))
    with repository.get_session() as session:
        runs = session.scalars(select(PipelineRun).where(
            (PipelineRun.id == uid) | (PipelineRun.document_id == uid)
        ).order_by(PipelineRun.created_at.desc())).all()
        reports = []
        for run in runs:
            rows = session.scalars(select(PipelineEvent).where(
                PipelineEvent.pipeline_run_id == run.id, PipelineEvent.id < 0,
                PipelineEvent.created_at >= datetime.utcnow() - timedelta(seconds=trace_store._ttl()),
            ).order_by(PipelineEvent.created_at, PipelineEvent.id))
            events = [{
                "at": row.created_at.isoformat() + "Z", "step": row.step_name,
                "status": row.status, **row.payload,
            } for row in rows]
            reports.append({
                "id": run.id, "profile": run.profile_id, "status": run.status,
                "created": run.created_at.isoformat() + "Z",
                "started": run.started_at.isoformat() + "Z" if run.started_at else None,
                "finished": run.finished_at.isoformat() + "Z" if run.finished_at else None,
                "retries": run.retry_count, "events": events,
            })
        return reports


def unlock(report: dict, action: str) -> None:
    for event in report["events"]:
        if event.get("artifact") == "sealed":
            event["detail"] = trace_store.read_private(report["id"], event["event_id"], action)


def replay(report: dict) -> dict:
    """Revalidate committed data with current rules and the original profile, without OCR/LLM."""
    from ocr_platform.services.validation_service import validate_fields

    committed = [e for e in report["events"] if e["step"] == "fields"
                 and e.get("detail", {}).get("reason") == "committed"]
    if not committed:
        raise ValueError("No complete field snapshot")
    last = committed[-1]
    same = {e["step"]: e["detail"] for e in report["events"]
            if e["delivery"] == last["delivery"] and "detail" in e}
    profile = same["profile"]
    status, issues = validate_fields(last["detail"]["fields"], profile["profile_id"], profile["configuration"])
    previous = same["validation_result"]
    comparison = {}
    if profile["profile_id"] == "rtk3" and "text" in same:
        from ocr_platform.services.rtk3_regex_candidates import extract_candidates
        from ocr_platform.services.rtk3_evidence import remove_currency_page_marker
        from ocr_platform.observability.timeline import _clean

        candidates = extract_candidates(remove_currency_page_marker(same["text"]["text"]), include_claims=False)
        old = next((e["detail"]["fields"] for e in report["events"] if e["delivery"] == last["delivery"]
                    and e.get("detail", {}).get("reason") == "regex_candidates"), None)
        if old is not None:
            current = _clean(candidates.fields)
            comparison["changed_candidates"] = sorted(k for k in old.keys() | current.keys()
                                                      if old.get(k) != current.get(k))
    return {
        **comparison, "previous": previous["status"], "current": status, "previous_issues": len(previous["issues"]),
        "current_issues": len(issues),
    }


def render(reports: list[dict]) -> str:
    """Offline HTML. No scripts, external assets or unescaped document content."""
    parts = ['''<!doctype html><html lang="ru"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <meta http-equiv="Content-Security-Policy" content="default-src 'none';style-src 'unsafe-inline'">
    <title>OCR · История запуска</title><style>
    body{background:#101820;color:#dbe8f3;margin:4vw auto;max-width:980px;padding:0 16px;font:16px/1.5 system-ui}
    h1{font-size:clamp(20px,4vw,36px)}h2{font-size:18px}small,time{color:#a7bdd3}
    details{background:#172531;border-left:3px solid #39bfa7;padding:12px;margin:6px 0}
    summary{cursor:pointer;overflow-wrap:anywhere}pre{white-space:pre-wrap;overflow-wrap:anywhere}
    .warn{border-color:#f5aa5c}b{color:#85e6ce}code{overflow-wrap:anywhere}
    </style><h1>Обработка документов · OCR</h1><small>Время UTC · события по порядку</small>''']
    for report in reports:
        events = report["events"]
        parts.append(f'<h2>{html.escape(report["profile"])} · {html.escape(report["status"])}</h2>'
                     f'<code>{html.escape(report["id"])}</code>')
        calls = sum(e["step"] == "request" for e in events)
        priced = [e["cost_usd"] for e in events if "cost_usd" in e]
        tokens = sum(e.get("tokens_in", 0) + e.get("tokens_out", 0) for e in events)
        price = f'{sum(priced):.6f} USD ({len(priced)} из {calls} вызовов)' if priced else "нет тарифа или данных"
        parts.append(f'<p>События {len(events)} · Запросы {calls} · Учтено токенов {tokens} · Стоимость {price}</p>')
        if not events:
            parts.append("<p>Нет доступных событий. Запись могла истечь или ещё не доставлена.</p>")
        history = {}
        for event in events:
            if event["step"] == "fields" and "detail" in event:
                detail = event["detail"]
                for key, value in detail["fields"].items():
                    if key == "_raw_text":
                        continue
                    history.setdefault(key, []).append({
                        "stage": detail["reason"], "attempt": event["attempt"] + 1,
                        "snapshot": value,
                    })
        if history:
            parts.append("<h2>История полей</h2>")
            for key, versions in history.items():
                values = html.escape(json.dumps(versions, ensure_ascii=False, indent=2))
                parts.append(f"<details><summary>{html.escape(key)} · {len(versions)}</summary><pre>{values}</pre></details>")
            parts.append("<h2>Все события</h2>")
        for event in events:
            state = "warn" if event["status"] not in {"ok", "started"} or event.get("artifact") == "lost" else ""
            title = html.escape(f'{event["step"]} · {event["status"]} · попытка {event["attempt"] + 1}')
            if "duration_ms" in event:
                title += f' · {event["duration_ms"]} мс'
            body = html.escape(json.dumps(event, ensure_ascii=False, indent=2))
            parts.append(f'<details class="{state}"><summary><time>{html.escape(event["at"])}</time> '
                         f'<b>{title}</b></summary><pre>{body}</pre></details>')
    return "".join(parts) + "</html>"


def main() -> None:
    parser = argparse.ArgumentParser(description="Read trace by run or document UUID")
    parser.add_argument("id", type=UUID, nargs="?")
    parser.add_argument("--recent", action="store_true")
    parser.add_argument("--html", action="store_true")
    parser.add_argument("--private", action="store_true")
    parser.add_argument("--replay", action="store_true")
    parser.add_argument("--operator")
    args = parser.parse_args()
    if not get_settings().trace_dir:
        parser.error("Trace archive disabled")
    if args.private or args.replay:
        if not args.operator or not re.fullmatch(r"[a-zA-Z0-9._@-]{2,64}", args.operator):
            parser.error("--operator is required to audit archive access")
        os.environ["OCR_TRACE_OPERATOR"] = args.operator
    try:
        if args.recent:
            print(json.dumps(recent()))
            return
        if not args.id:
            parser.error("Provide a run or document UUID")
        reports = find(str(args.id))
        if not reports:
            parser.error("Unknown run or document")
        if args.private or args.replay:
            for report in reports:
                unlock(report, "replay" if args.replay else "read")
        if args.replay:
            print(json.dumps([replay(report) for report in reports]))
        elif args.html:
            print(render(reports))
        else:
            print(json.dumps(reports, ensure_ascii=False, indent=2))
    except Exception as exc:
        sys.exit(f"Trace unavailable: {type(exc).__name__}")


if __name__ == "__main__":
    main()
