from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import uuid
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from admin_ops.config import OpsSettings, get_ops_settings
from admin_ops.daily_summary import DailySummaries, build_summary
from admin_ops.github import PublicationError, create_draft_pr
from admin_ops.hr_daily_summary import HrDailySummaries
from admin_ops.hr_incidents import HrIncidentMonitor
from admin_ops.quality_monitor import notify
from admin_ops.schema_series import monitor_series
from admin_ops.read_tools import ReadTools
from admin_ops.release import (
    ReleaseError,
    deployment_result,
    dispatch_production_deploy,
    merge_approved_pr,
    reconciled_merge_sha,
)
from admin_ops.stats import load_daily_report, prometheus_snapshot, trace_summary
from admin_ops.tesseract_alerts import monitor_tesseract

logger = logging.getLogger(__name__)


def init_state(path: str) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS proposals (id TEXT PRIMARY KEY, payload TEXT NOT NULL, status TEXT NOT NULL, pr_url TEXT)"
        )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS bot_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )


def save_proposal(path: str, proposal: dict) -> str:
    proposal_id = uuid.uuid4().hex[:8]
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO proposals (id, payload, status) VALUES (?, ?, 'proposed')",
            (proposal_id, json.dumps(proposal, ensure_ascii=False)),
        )
    return proposal_id


def get_proposal(path: str, proposal_id: str) -> tuple[dict, str, str | None] | None:
    with sqlite3.connect(path) as connection:
        row = connection.execute(
            "SELECT payload, status, pr_url FROM proposals WHERE id = ?", (proposal_id,)
        ).fetchone()
    return (json.loads(row[0]), row[1], row[2]) if row else None


def set_proposal_status(path: str, proposal_id: str, status: str, pr_url: str | None = None) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE proposals SET status = ?, pr_url = ? WHERE id = ?",
            (status, pr_url, proposal_id),
        )


def save_proposal_progress(path: str, proposal_id: str, payload: dict, status: str, pr_url: str | None) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE proposals SET payload = ?, status = ?, pr_url = ? WHERE id = ?",
            (json.dumps(payload, ensure_ascii=False), status, pr_url, proposal_id),
        )


def pending_deployments(path: str) -> list[tuple[str, dict, str | None]]:
    with sqlite3.connect(path) as connection:
        rows = connection.execute(
            "SELECT id, payload, pr_url FROM proposals WHERE status IN ('deploy_queued', 'dispatching')"
        ).fetchall()
    return [(row[0], json.loads(row[1]), row[2]) for row in rows]


def get_offset(path: str) -> int:
    with sqlite3.connect(path) as connection:
        row = connection.execute("SELECT value FROM bot_state WHERE key = 'offset'").fetchone()
    return int(row[0]) if row else 0


def set_offset(path: str, offset: int) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO bot_state (key, value) VALUES ('offset', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(offset),),
        )


def format_daily(report: dict) -> str:
    totals = report["totals"]
    lines = [
        f"OCR за {report['date']} ({report['timezone']})",
        f"Уникальных документов: {totals['documents_unique']}; завершённых запусков: {totals['processed']}",
        f"Ошибок: {totals['errors']}, ретраев: {totals['retries']}",
        f"Сейчас в работе/очереди: {totals['in_progress']}",
    ]
    for kind, values in report["by_type"].items():
        average = values["avg_seconds"]
        time_text = f"{average} с" if average is not None else "нет данных"
        lines.append(
            f"{kind}: {values['processed']} завершено, {values['errors']} ошибок, "
            f"{values['retries']} ретраев, среднее {time_text}"
        )
    return "\n".join(lines)


def format_health(metrics: dict) -> str:
    def value(key: str, unit: str = "") -> str:
        number = metrics.get(key)
        return "нет данных" if number is None else f"{number:.2f}{unit}"

    return "\n".join(
        [
            f"API scrape: {value('api_up')}; worker scrape: {value('worker_up')}",
            f"Запросы за 5 мин: {value('request_rate_5m', ' req/s')}",
            f"Пик за 24 ч: {value('request_peak_24h', ' req/s')}; всего за 24 ч: {value('requests_24h')}",
            f"HTTP 5xx за 5 мин: {value('error_rate_5m', ' req/s')}",
            f"HTTP p95 за 5 мин: {value('http_p95_seconds_5m', ' с')}",
            f"RabbitMQ ready: {value('rabbitmq_ready')}",
        ]
    )


class AdminBot:
    def __init__(self, settings: OpsSettings):
        self.settings = settings
        self.history: dict[int, deque[dict[str, str]]] = defaultdict(lambda: deque(maxlen=6))
        self.dialog_queues: dict[int, deque[tuple[str, str]]] = {}
        self.dialog_tasks: dict[int, asyncio.Task] = {}
        self.alert_trackers = {}
        # Telegram URLs contain the bot token. Never emit HTTP request/debug logs.
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)
        self.client = httpx.AsyncClient(timeout=35.0, trust_env=False)
        self.telegram_client = httpx.AsyncClient(
            timeout=35.0, proxy=settings.telegram_proxy_url, trust_env=False,
        )

    async def aclose(self) -> None:
        tasks = list(self.dialog_tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.telegram_client.aclose()
        await self.client.aclose()

    def proposal_settings(self, proposal: dict) -> OpsSettings:
        target = proposal.get("target", "ocr")
        settings = self.settings.for_target(target)
        if (proposal.get("repository", settings.github_repo) != settings.github_repo
                or proposal.get("branch", settings.github_base_branch) != settings.github_base_branch):
            raise ValueError("Proposal repository identity differs from configured target")
        return settings

    async def show_typing(self, admin_id: int) -> None:
        while True:
            try:
                response = await self.telegram_client.post(
                    f"https://api.telegram.org/bot{self.settings.telegram_token}/sendChatAction",
                    json={"chat_id": admin_id, "action": "typing"}, timeout=5.0,
                )
                response.raise_for_status()
            except httpx.HTTPError:
                # A cosmetic indicator must never interrupt a useful response.
                logger.debug("telegram_typing_unavailable")
            await asyncio.sleep(4)

    async def enqueue_dialog(self, admin_id: int, question: str, mode: str = "pulse") -> None:
        queue = self.dialog_queues.setdefault(admin_id, deque())
        if len(queue) >= 3:
            await self.send(admin_id, "Уже обрабатываю три вопроса. Дождитесь ответа и отправьте следующий ещё раз.")
            return
        queue.append((question[:1500], mode))
        acknowledgement = (
            "Принял вопрос. Готовлю ответ."
            if len(queue) == 1 else
            f"Принял вопрос в очередь. Перед ним вопросов: {len(queue) - 1}."
        )
        if mode in {"analyze", "analyze_hh"}:
            acknowledgement += " Анализ кода в режиме только чтения; правок и PR не будет."
        try:
            await self.send(admin_id, acknowledgement)
        except httpx.HTTPError:
            logger.warning("dialog_ack_delivery_failed")
        if self.dialog_queues.get(admin_id) is queue and queue and admin_id not in self.dialog_tasks:
            self.dialog_tasks[admin_id] = asyncio.create_task(self.process_dialog(admin_id))

    async def process_dialog(self, admin_id: int) -> None:
        queue = self.dialog_queues[admin_id]
        try:
            while queue:
                question, mode = queue[0]
                typing_task = asyncio.create_task(self.show_typing(admin_id))
                try:
                    async with asyncio.timeout(540 if mode in {"analyze", "analyze_hh"} else 360):
                        if mode in {"analyze", "analyze_hh"}:
                            payload = {"request": question}
                            if mode == "analyze_hh":
                                payload["target"] = "hh"
                            answer = await self.worker(f"{self.settings.fixer_url}/analyze", payload)
                            await self.send(admin_id,
                                f"Анализ {answer['repository']} / {answer['branch']} @ {answer['base_sha'][:12]}\n"
                                "Это версия GitHub, её совпадение с VPS не проверялось.\n\n" + answer["answer"])
                        else:
                            answer = await self.worker(
                                f"{self.settings.pulse_url}/pulse",
                                {"question": question, "snapshot": await self.snapshot(),
                                 "history": list(self.history[admin_id])},
                            )
                            await self.send(admin_id, answer["answer"])
                            self.history[admin_id].append({
                                "question": question[:1000], "answer": answer["answer"][:1500],
                            })
                except Exception as exc:  # noqa: BLE001 - later questions must still run
                    status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
                    logger.error("%s_dialog_failed: %s status=%s", mode, type(exc).__name__, status)
                    try:
                        if mode in {"analyze", "analyze_hh"}:
                            await self.send(admin_id, f"Анализ кода не выполнен ({type(exc).__name__}, HTTP {status or '—'}). Проверьте логи fixer-ai. Правки и PR не создавались.")
                        else:
                            await self.send(admin_id, f"Не удалось получить ответ ({type(exc).__name__}). Повторите вопрос или используйте /health и /today.")
                    except httpx.HTTPError:
                        logger.error("dialog_error_delivery_failed")
                finally:
                    typing_task.cancel()
                    await asyncio.gather(typing_task, return_exceptions=True)
                    queue.popleft()
        finally:
            self.dialog_queues.pop(admin_id, None)
            self.dialog_tasks.pop(admin_id, None)

    async def poll_updates(self, offset: int) -> list[dict]:
        response = await self.telegram_client.get(
            f"https://api.telegram.org/bot{self.settings.telegram_token}/getUpdates",
            params={"offset": offset, "timeout": 25, "allowed_updates": json.dumps(["message"])},
        )
        response.raise_for_status()
        return response.json().get("result", [])

    async def send(self, chat_id: int, text: str) -> None:
        # Each Telegram message has a 4096-character limit; keep a margin.
        for index in range(0, len(text), 3500):
            response = await self.telegram_client.post(
                f"https://api.telegram.org/bot{self.settings.telegram_token}/sendMessage",
                json={"chat_id": chat_id, "text": text[index:index + 3500], "disable_web_page_preview": True},
            )
            response.raise_for_status()
            if response.json().get("ok") is not True:
                raise RuntimeError("Telegram rejected message")

    async def worker(self, url: str, payload: dict) -> dict:
        if url == f"{self.settings.pulse_url}/pulse":
            payload = {**payload, "interactive_tools": True}
        response = await self.client.post(
            url, json=payload, headers={"X-Ops-Token": self.settings.internal_token},
            timeout=510.0 if url == f"{self.settings.fixer_url}/analyze" else 330.0,
        )
        response.raise_for_status()
        result = response.json()
        if url == f"{self.settings.pulse_url}/pulse" and "job_id" in result:
            return await self.read_dialog(result["job_id"])
        return result

    async def read_dialog(self, job_id: str) -> dict:
        # No model-supplied URLs: only calls from this authenticated Pulse job.
        if len(job_id) != 32 or any(c not in "0123456789abcdef" for c in job_id):
            raise ValueError("Invalid Pulse job")
        base = f"{self.settings.pulse_url}/pulse/jobs/{job_id}"
        headers = {"X-Ops-Token": self.settings.internal_token}
        tools = ReadTools(self.settings)
        count = 0
        try:
            async with asyncio.timeout(320):
                while True:
                    response = await self.client.post(base + "/poll", headers=headers, timeout=10)
                    response.raise_for_status()
                    event = response.json()
                    if event.get("status") == "done":
                        return {"answer": event["answer"]}
                    if event.get("status") == "error":
                        raise RuntimeError("Pulse read session failed")
                    if event.get("status") == "tool":
                        count += 1
                        result = (await tools.call(event["name"], event["arguments"]) if count <= 12 else
                                  {"status": "unavailable", "reason": "tool_budget_exceeded"})
                        response = await self.client.post(base + "/result", headers=headers,
                                                          json={"call_id": event["call_id"], "result": result}, timeout=10)
                        response.raise_for_status()
        finally:
            try:
                await self.client.delete(base, headers=headers, timeout=3)
            except httpx.HTTPError:
                logger.warning("pulse_job_cleanup_failed")

    async def snapshot(self) -> dict:
        daily, metrics = await asyncio.gather(
            asyncio.to_thread(load_daily_report, self.settings.database_url, self.settings.timezone),
            prometheus_snapshot(self.settings.prometheus_url),
            return_exceptions=True,
        )
        def available(value):
            return ({"status": "unavailable", "reason": type(value).__name__}
                    if isinstance(value, Exception) else value)
        return {"daily": available(daily), "metrics": available(metrics),
                "as_of": datetime.now(timezone.utc).isoformat(), "timezone": self.settings.timezone}

    async def start_deploy(self, proposal_id: str, proposal: dict, pr_url: str | None) -> None:
        settings = self.proposal_settings(proposal)
        proposal["deploy_requested_at"] = datetime.now(timezone.utc).isoformat()
        save_proposal_progress(self.settings.state_path, proposal_id, proposal, "dispatching", pr_url)
        result = await dispatch_production_deploy(
            token=settings.github_token, repo=settings.github_repo,
            base_branch=settings.github_base_branch,
            workflow=settings.github_deploy_workflow,
            merge_sha=proposal["merge_sha"], proposal_id=proposal_id,
            pr_number=proposal["pr_number"],
        )
        proposal["deploy_run_id"] = result["run_id"]
        proposal["deploy_run_url"] = result["run_url"]
        save_proposal_progress(self.settings.state_path, proposal_id, proposal, "deploy_queued", pr_url)

    async def refresh_deployment(self, proposal_id: str, proposal: dict, pr_url: str | None) -> str:
        settings = self.proposal_settings(proposal)
        result = await deployment_result(
            token=settings.github_token, repo=settings.github_repo,
            workflow=settings.github_deploy_workflow,
            merge_sha=proposal["merge_sha"], run_id=proposal.get("deploy_run_id"),
            proposal_id=proposal_id, requested_at=proposal.get("deploy_requested_at"),
        )
        if result.get("run_id") and not proposal.get("deploy_run_id"):
            proposal["deploy_run_id"] = result["run_id"]
        if result.get("url"):
            proposal["deploy_run_url"] = result["url"]
        if result.get("status") == "completed":
            status = "deployed" if result.get("conclusion") == "success" else "deploy_failed"
            save_proposal_progress(self.settings.state_path, proposal_id, proposal, status, pr_url)
            return status
        if result.get("status") == "not_found" and proposal.get("deploy_requested_at"):
            requested = datetime.fromisoformat(proposal["deploy_requested_at"])
            if datetime.now(timezone.utc) - requested > timedelta(minutes=15):
                save_proposal_progress(self.settings.state_path, proposal_id, proposal, "deploy_unknown", pr_url)
                return "deploy_unknown"
        save_proposal_progress(self.settings.state_path, proposal_id, proposal, "deploy_queued", pr_url)
        return result.get("status", "unknown")

    async def handle(self, update: dict) -> None:
        message = update.get("message") or {}
        sender = message.get("from") or {}
        chat = message.get("chat") or {}
        admin_id = sender.get("id")
        if (
            admin_id not in self.settings.allowed_admin_ids
            or chat.get("type") != "private"
            or chat.get("id") != admin_id
        ):
            return
        text = (message.get("text") or "").strip()
        if not text:
            return
        command, _, argument = text.partition(" ")
        command = command.split("@", 1)[0].lower()
        if command in {"/start", "/help"}:
            await self.send(admin_id,
                "Я Пульс. Пишите обычным текстом — /pulse не обязателен. Помню последние 6 ответов в текущем сеансе; после перезапуска история сбрасывается.\n\n"
                "Анализ исходного кода без правок: /analyze вопрос. Например: /analyze Как вычисляется early_report_deadline? Читаю опубликованную ветку GitHub, не рабочие файлы VPS.\n\n"
                "OCR: /fix задача. Анализ кандидатов: /fix_hh задача и /analyze_hh вопрос. Обычное сообщение ничего не меняет.\n\n"
                "Команды: /today, /summary, /health, /trace ID, /pulse вопрос, /analyze вопрос, /fix задача, /diff ID, /approve ID, /confirm ID SHA8, /deploy ID, /status ID. /summary — краткая сводка за сегодня. /approve создаёт PR; только /confirm после CI разрешает merge и деплой.")
        elif command == "/trace":
            summary = await asyncio.to_thread(trace_summary, self.settings.database_url, argument.strip())
            await self.send(admin_id, summary)
        elif command == "/today":
            daily = await asyncio.to_thread(load_daily_report, self.settings.database_url, self.settings.timezone)
            await self.send(admin_id, format_daily(daily))
        elif command == "/health":
            await self.send(admin_id, format_health(await prometheus_snapshot(self.settings.prometheus_url)))
        elif command == "/summary":
            now = datetime.now(timezone.utc)
            await self.send(admin_id, await build_summary(self.settings, now, now))
        elif command in {"/analyze", "/analyze_hh"}:
            if not self.settings.enable_fixer:
                await self.send(admin_id, "Наладчик выключен; анализ кода недоступен.")
            elif not argument.strip():
                await self.send(admin_id, "Укажите вопрос: /analyze Как вычисляется early_report_deadline? Анализ без правок.")
            else:
                await self.enqueue_dialog(admin_id, argument.strip(), mode="analyze_hh" if command == "/analyze_hh" else "analyze")
        elif command in {"/fix", "/fix_hh"}:
            if not self.settings.enable_fixer:
                await self.send(admin_id, "Наладчик выключен. Для включения нужен изолированный Codex worker и настройка OPS_ENABLE_FIXER=true.")
            elif not argument.strip():
                await self.send(admin_id, "Укажите задачу после /fix.")
            else:
                target = "hh" if command == "/fix_hh" else "ocr"
                payload = {"request": argument.strip()[:1500]}
                if target == "hh":
                    payload["target"] = target
                await self.send(admin_id, f"Готовлю правку для {'анализа кандидатов' if target == 'hh' else 'OCR'} в изолированной копии. Деплой потребует отдельного подтверждения.")
                proposal = await self.worker(f"{self.settings.fixer_url}/fix", payload)
                settings = self.settings.for_target(target)
                if (proposal.get("target", target) != target
                        or proposal.get("repository", settings.github_repo) != settings.github_repo
                        or proposal.get("branch", settings.github_base_branch) != settings.github_base_branch):
                    await self.send(admin_id, "Ответ исполнителя относится к другому проекту. Предложение не сохранено.")
                    return
                proposal = {**proposal, "target": target, "repository": settings.github_repo, "branch": settings.github_base_branch}
                if proposal.get("status") == "no_changes":
                    await self.send(admin_id, "Файлы не изменены, предложение и PR не созданы. Для вопросов по коду используйте /analyze.\n\n" + proposal["summary"])
                    return
                proposal_id = save_proposal(self.settings.state_path, proposal)
                await self.send(
                    admin_id,
                    f"Предложение {proposal_id}: {settings.github_repo} / {settings.github_base_branch} ({len(proposal['files'])} файлов).\n"
                    f"Синтаксис Python: {proposal.get('checks', {}).get('python_syntax', 'unknown')}\n"
                    f"{proposal['summary'][:1200]}\n\n"
                    f"Прочитайте полный diff: /diff {proposal_id}\n"
                    f"После проверки создайте черновик PR: /approve {proposal_id}",
                )
        elif command == "/diff":
            proposal_id = argument.strip().lower()
            found = get_proposal(self.settings.state_path, proposal_id)
            await self.send(admin_id, found[0]["diff"] if found else "Предложение не найдено.")
        elif command == "/approve":
            proposal_id = argument.strip().lower()
            found = get_proposal(self.settings.state_path, proposal_id)
            if not found:
                await self.send(admin_id, "Предложение не найдено.")
            elif found[1] == "published":
                await self.send(admin_id, f"Черновик PR уже создан: {found[2]}")
            elif found[1] != "proposed":
                await self.send(admin_id, "Предложение уже публикуется или требует ручной проверки.")
            else:
                settings = self.proposal_settings(found[0])
                set_proposal_status(self.settings.state_path, proposal_id, "publishing")
                try:
                    pr_details = await create_draft_pr(
                        proposal_id=proposal_id, proposal=found[0],
                        token=settings.github_token, repo=settings.github_repo,
                        base_branch=settings.github_base_branch,
                    )
                except PublicationError as exc:
                    set_proposal_status(self.settings.state_path, proposal_id, "needs_review")
                    await self.send(admin_id, f"PR не создан: {exc}. Требуется проверка состояния GitHub.")
                else:
                    proposal = found[0]
                    proposal["pr_number"] = pr_details["number"]
                    proposal["pr_head_sha"] = pr_details["head_sha"]
                    save_proposal_progress(
                        self.settings.state_path, proposal_id, proposal, "published", pr_details["url"]
                    )
                    await self.send(
                        admin_id,
                        f"Черновик PR создан: {pr_details['url']}\n"
                        f"Ревизия: {pr_details['head_sha'][:8]}. Слияния и деплоя пока не было.\n"
                        f"После просмотра PR и успешного CI: /confirm {proposal_id} {pr_details['head_sha'][:8]}",
                    )
        elif command == "/confirm":
            parts = argument.strip().lower().split()
            if len(parts) != 2:
                await self.send(admin_id, "Формат: /confirm ID SHA8. SHA8 указан в сообщении о PR.")
                return
            proposal_id, sha_prefix = parts
            found = get_proposal(self.settings.state_path, proposal_id)
            if not self.settings.enable_release:
                await self.send(admin_id, "Merge/deploy выключен. Настройте CI, production workflow и OPS_ENABLE_RELEASE=true.")
            elif not found or found[1] != "published":
                await self.send(admin_id, "Нужен опубликованный, ещё не подтверждённый PR.")
            elif sha_prefix != found[0].get("pr_head_sha", "")[:8]:
                await self.send(admin_id, "SHA не совпадает с проверенной ревизией PR.")
            else:
                proposal, _, pr_url = found
                settings = self.proposal_settings(proposal)
                save_proposal_progress(self.settings.state_path, proposal_id, proposal, "confirming", pr_url)
                try:
                    merge_sha = await merge_approved_pr(
                        proposal_id=proposal_id, proposal=proposal,
                        token=settings.github_token, repo=settings.github_repo,
                        base_branch=settings.github_base_branch,
                        required_check=settings.github_required_check,
                    )
                except ReleaseError as exc:
                    try:
                        merge_sha = await reconciled_merge_sha(
                            token=settings.github_token, repo=settings.github_repo,
                            pr_number=proposal["pr_number"], proposal_id=proposal_id,
                            proposal=proposal, base_branch=settings.github_base_branch,
                        )
                    except ReleaseError:
                        save_proposal_progress(self.settings.state_path, proposal_id, proposal, "needs_review", pr_url)
                        await self.send(admin_id, f"Merge не подтверждён и состояние PR неясно: {exc}. Проверьте PR вручную: {pr_url}")
                        return
                    if merge_sha is None:
                        save_proposal_progress(self.settings.state_path, proposal_id, proposal, "published", pr_url)
                        await self.send(admin_id, f"Merge не выполнен: {exc}. После исправления повторите /confirm {proposal_id} {proposal['pr_head_sha'][:8]}")
                        return
                proposal["merge_sha"] = merge_sha
                save_proposal_progress(self.settings.state_path, proposal_id, proposal, "merged_awaiting_deploy", pr_url)
                try:
                    await self.start_deploy(proposal_id, proposal, pr_url)
                except ReleaseError as exc:
                    await self.send(
                        admin_id,
                        f"PR слит ({merge_sha[:8]}), но ответ о запуске деплоя не получен: {exc}. "
                        f"Бот проверит GitHub Actions; не повторяйте запуск до /status {proposal_id}.",
                    )
                else:
                    await self.send(admin_id, f"PR слит ({merge_sha[:8]}). Деплой запущен, результат сообщу отдельно. /status {proposal_id}")
        elif command == "/deploy":
            proposal_id = argument.strip().lower()
            found = get_proposal(self.settings.state_path, proposal_id)
            if not self.settings.enable_release or not found or found[1] != "merged_awaiting_deploy":
                await self.send(admin_id, "Нет подтверждённого merge, ожидающего деплоя.")
            else:
                try:
                    await self.start_deploy(proposal_id, found[0], found[2])
                except ReleaseError as exc:
                    await self.send(admin_id, f"Деплой не запущен: {exc}")
                else:
                    await self.send(admin_id, f"Деплой запущен для {found[0]['merge_sha'][:8]}; итог сообщу отдельно.")
        elif command == "/status":
            proposal_id = argument.strip().lower()
            found = get_proposal(self.settings.state_path, proposal_id)
            if not found:
                await self.send(admin_id, "Предложение не найдено.")
            elif found[1] in {"deploy_queued", "dispatching"}:
                status = await self.refresh_deployment(proposal_id, found[0], found[2])
                await self.send(admin_id, f"{proposal_id}: {status}. Workflow: {found[0].get('deploy_run_url') or 'ожидается'}")
            elif found[1] == "confirming":
                proposal, _, pr_url = found
                settings = self.proposal_settings(proposal)
                try:
                    merge_sha = await reconciled_merge_sha(
                        token=settings.github_token, repo=settings.github_repo,
                        pr_number=proposal["pr_number"], proposal_id=proposal_id,
                        proposal=proposal, base_branch=settings.github_base_branch,
                    )
                except ReleaseError:
                    await self.send(admin_id, f"{proposal_id}: состояние merge неизвестно. Проверьте PR вручную: {pr_url}")
                else:
                    if merge_sha:
                        proposal["merge_sha"] = merge_sha
                        save_proposal_progress(self.settings.state_path, proposal_id, proposal, "merged_awaiting_deploy", pr_url)
                        await self.send(admin_id, f"{proposal_id}: merge выполнен ({merge_sha[:8]}), деплой ещё не запущен. /deploy {proposal_id}")
                    else:
                        save_proposal_progress(self.settings.state_path, proposal_id, proposal, "published", pr_url)
                        await self.send(admin_id, f"{proposal_id}: merge не выполнен. Повторите /confirm {proposal_id} {proposal['pr_head_sha'][:8]}")
            else:
                await self.send(admin_id, f"{proposal_id}: {found[1]}. PR: {found[2] or 'нет'}")
        else:
            if command.startswith("/") and command != "/pulse":
                await self.send(admin_id, "Неизвестная команда. Для диалога пишите обычным текстом; для правок — /fix задача. Список команд: /help.")
                return
            question = argument.strip() if command == "/pulse" else text
            if not question:
                await self.send(admin_id, "Укажите вопрос после /pulse.")
                return
            if question.casefold().strip(" !.,?") in {"привет", "здравствуй", "здравствуйте", "добрый день", "доброе утро", "добрый вечер", "hello", "hi"}:
                await self.send(admin_id, "Привет! Я Пульс. Спрашивайте о работе системы обычным текстом. Правки кода — только по команде /fix задача.")
                return
            await self.enqueue_dialog(admin_id, question)

    async def run(self) -> None:
        init_state(self.settings.state_path)
        offset = get_offset(self.settings.state_path)
        alert_task = asyncio.create_task(self.monitor_alerts())
        tesseract_task = asyncio.create_task(monitor_tesseract(self))
        series_task = asyncio.create_task(monitor_series(self))
        deployment_task = asyncio.create_task(self.monitor_deployments())
        summary_task = asyncio.create_task(DailySummaries(self.settings, self.send).run())
        hr_monitor_task = asyncio.create_task(HrIncidentMonitor(self.settings, self.send).run())
        hr_summary_task = asyncio.create_task(HrDailySummaries(self.settings, self.send).run())
        try:
            while True:
                try:
                    updates = await self.poll_updates(offset)
                    for update in updates:
                        offset = update["update_id"] + 1
                        set_offset(self.settings.state_path, offset)
                        try:
                            await self.handle(update)
                        except Exception as exc:  # noqa: BLE001 - keep polling after a failed command
                            logger.error("admin_bot_request_failed: %s", type(exc).__name__)
                            message = update.get("message") or {}
                            sender = (message.get("from") or {}).get("id")
                            if sender in self.settings.allowed_admin_ids:
                                try:
                                    await self.send(sender, f"Запрос не выполнен ({type(exc).__name__}). Попробуйте /health или /today.")
                                except httpx.HTTPError:
                                    logger.error("admin_bot_error_delivery_failed")
                except (httpx.HTTPError, ValueError) as exc:
                    logger.warning("telegram_poll_failed: %s", type(exc).__name__)
                    await asyncio.sleep(5)
        finally:
            alert_task.cancel()
            tesseract_task.cancel()
            series_task.cancel()
            deployment_task.cancel()
            summary_task.cancel()
            hr_monitor_task.cancel()
            hr_summary_task.cancel()
            await asyncio.gather(alert_task, tesseract_task, series_task, deployment_task, summary_task, hr_monitor_task, hr_summary_task,
                                 return_exceptions=True)
            await self.aclose()

    async def monitor_alerts(self) -> None:
        while True:
            await asyncio.sleep(60)
            try:
                metrics = await prometheus_snapshot(self.settings.prometheus_url, include_history=False)
                await notify(self, metrics)
            except Exception:  # noqa: BLE001 - alerts must survive transient failures
                logger.error("critical_alert_delivery_failed")

    async def monitor_deployments(self) -> None:
        while True:
            await asyncio.sleep(60)
            for proposal_id, proposal, pr_url in pending_deployments(self.settings.state_path):
                try:
                    status = await self.refresh_deployment(proposal_id, proposal, pr_url)
                    if status in {"deployed", "deploy_failed", "deploy_unknown"}:
                        message = (
                            f"{proposal_id}: production-деплой успешен ({proposal['merge_sha'][:8]})."
                            if status == "deployed" else
                            (f"⚠️ {proposal_id}: запуск production workflow не найден. Проверьте GitHub Actions и VPS; merge уже выполнен."
                             if status == "deploy_unknown" else
                             f"⚠️ {proposal_id}: production-деплой завершился ошибкой. Проверьте workflow и VPS; merge уже выполнен.")
                        )
                        for admin_id in self.settings.allowed_admin_ids:
                            await self.send(admin_id, f"{message}\n{proposal.get('deploy_run_url') or ''}")
                except Exception:  # noqa: BLE001 - deployment monitoring survives API outages
                    logger.error("deployment_monitor_failed: %s", proposal_id)


def main() -> None:
    settings = get_ops_settings()
    if not settings.telegram_token or not settings.allowed_admin_ids or len(settings.internal_token) < 32:
        raise SystemExit("OPS_TELEGRAM_TOKEN, OPS_ADMIN_IDS and a 32+ character OPS_INTERNAL_TOKEN are required")
    if not settings.database_url:
        raise SystemExit("OPS_DATABASE_URL (preferably a read-only PostgreSQL user) is required")
    if settings.enable_release and not settings.github_token:
        raise SystemExit("OPS_GITHUB_TOKEN is required when OPS_ENABLE_RELEASE=true")
    logging.basicConfig(level=logging.INFO)
    asyncio.run(AdminBot(settings).run())


if __name__ == "__main__":
    main()
