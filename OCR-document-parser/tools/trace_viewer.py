"""Operator desktop client. No listener, saved password, executable server HTML or disk export."""
from __future__ import annotations

import getpass
import json
import os
import re
import threading
import tkinter as tk
from datetime import datetime
from pathlib import Path
from queue import Empty, Queue
from tkinter import ttk
from tkinter.scrolledtext import ScrolledText
from uuid import UUID

import paramiko


class Viewer:
    def __init__(self, window):
        self.window = window
        self.client = None
        self.busy = False
        self.results = Queue()
        self.entries = {}
        window.title("OCR  /  История обработки")
        window.geometry("1250x800")
        window.minsize(890, 560)
        window.configure(bg="#101a27")
        style = ttk.Style()
        style.theme_use("clam")
        style.configure(".", font=("Segoe UI", 10), background="#101a27", foreground="#e2edf6")
        style.configure("Treeview", background="#172638", fieldbackground="#172638", rowheight=29,
                        foreground="#e2edf6", borderwidth=0)
        style.map("Treeview", background=[("selected", "#24615f")])
        style.configure("Treeview.Heading", foreground="#88d8c8", background="#213346")
        style.configure("TButton", background="#235951", foreground="white", padding=7)
        style.map("TButton", background=[("active", "#326e65")])
        style.configure("TEntry", fieldbackground="#f2f7fb", foreground="#101a27", padding=6)
        top = ttk.Frame(window, padding=12)
        top.pack(fill="x")
        ttk.Label(top, text="OCR    /    История обработки", font=("Segoe UI", 16, "bold")).pack(side="left")
        self.status = tk.StringVar(value="Введите имя SSH-пользователя и адрес сервера")
        ttk.Label(top, textvariable=self.status).pack(side="right")
        login = ttk.Frame(window, padding=(12, 4))
        login.pack(fill="x")
        self.host = self.entry(login, "SSH", 32)
        self.host.insert(0, os.getenv("OCR_TRACE_SSH", ""))
        self.password = self.entry(login, "Пароль или SSH-агент", 21)
        self.password.configure(show="*")
        ttk.Button(login, text="Подключиться", command=self.connect).pack(side="left")
        ttk.Button(login, text="Обновить список", command=self.latest).pack(side="left", padx=8)
        controls = ttk.Frame(window, padding=12)
        controls.pack(fill="x")
        self.key = self.entry(controls, "ID запуска или документа", 39)
        self.key.bind("<Return>", lambda _: self.load())
        ttk.Button(controls, text="Открыть", command=self.load).pack(side="left")
        ttk.Button(controls, text="Открыть с содержимым", command=lambda: self.load(True)).pack(side="left", padx=8)
        ttk.Button(controls, text="Повторить проверку", command=lambda: self.load(replay=True)).pack(side="left")
        pages = ttk.Notebook(window)
        pages.pack(fill="both", expand=True, padx=12, pady=10)
        self.pages = pages
        self.listing = self.table(pages, ("Время", "Профиль", "Статус", "ID запуска"), (165, 230, 120, 340))
        pages.add(self.listing.master, text="  Последние 100 запусков  ")
        self.listing.bind("<Double-1>", self.pick)
        self.listing.bind("<Return>", self.pick)
        pane = ttk.Panedwindow(pages, orient="horizontal")
        pages.add(pane, text="  Цепочка и результаты  ")
        self.steps = self.table(pane, ("Время", "Этап", "Исход", "мс"), (90, 196, 90, 76))
        pane.add(self.steps.master, weight=2)
        self.detail = ScrolledText(pane, bg="#111e2c", fg="#d0eee9", font=("Consolas", 11),
                                   relief="flat", wrap="word", width=52, padx=12, pady=12)
        pane.add(self.detail, weight=3)
        self.steps.bind("<<TreeviewSelect>>", self.show)
        ttk.Label(window, text="Двойной щелчок по запуску открывает события. Чтение содержимого регистрируется.",
                  padding=(12, 6)).pack(anchor="w")
        window.after(100, self.poll)
        window.protocol("WM_DELETE_WINDOW", self.close)

    @staticmethod
    def table(parent, columns, widths):
        frame = ttk.Frame(parent)
        tree = ttk.Treeview(frame, columns=columns, show="headings", selectmode="browse")
        for key, width in zip(columns, widths):
            tree.heading(key, text=key)
            tree.column(key, width=width)
        scroll = ttk.Scrollbar(frame, command=tree.yview)
        scroll.pack(side="right", fill="y")
        tree.configure(yscrollcommand=scroll.set)
        tree.pack(fill="both", expand=True)
        tree.tag_configure("warn", foreground="#ffbc83")
        return tree

    @staticmethod
    def entry(parent, label, width):
        ttk.Label(parent, text=label).pack(side="left", padx=(0, 6))
        field = ttk.Entry(parent, width=width)
        field.pack(side="left", padx=(0, 10))
        return field

    def execute(self, work, callback):
        if self.busy:
            return
        self.busy = True
        self.status.set("Запрос к серверу…")

        def background():
            try:
                self.results.put((callback, work()))
            except Exception as exc:
                self.results.put((self.status.set, "Не удалось выполнить запрос · " + type(exc).__name__))

        threading.Thread(target=background, daemon=True).start()

    def poll(self):
        try:
            callback, result = self.results.get_nowait()
            self.busy = False
            callback(result)
        except Empty:
            pass
        self.window.after(100, self.poll)

    def connect(self):
        if self.busy:
            return
        user, _, host = self.host.get().strip().partition("@")
        if not host or not user:
            self.status.set("Формат SSH — пользователь@сервер")
            return
        password = self.password.get()
        self.password.delete(0, "end")
        self.clear()
        self.listing.delete(*self.listing.get_children())
        if self.client:
            self.client.close()
            self.client = None

        def open_session():
            client = paramiko.SSHClient()
            client.load_host_keys(str(Path.home() / ".ssh" / "known_hosts"))
            client.connect(host, username=user, password=password or None, timeout=10,
                           allow_agent=not password, look_for_keys=not password)
            self.client = client
            return self.query("--recent")

        self.execute(open_session, self.show_list)

    def query(self, options):
        if not self.client:
            raise ConnectionError
        command = ("cd /opt/ocr-platform/OCR-document-parser && docker compose exec -T api "
                   "python -m ocr_platform.storage.trace_report " + options)
        stdin, output, _ = self.client.exec_command(command, timeout=60)
        stdin.close()
        result = output.read()
        if output.channel.recv_exit_status():
            raise RuntimeError
        return json.loads(result)

    def latest(self):
        self.execute(lambda: self.query("--recent"), self.show_list)

    def show_list(self, rows):
        self.listing.delete(*self.listing.get_children())
        for row in rows:
            self.listing.insert("", "end", values=(self.local(row["created"]), row["profile"], row["status"], row["id"]))
        self.status.set(f"Получено запусков · {len(rows)}")
        self.pages.select(0)

    @staticmethod
    def local(value):
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone().strftime("%d.%m %H:%M:%S")

    def pick(self, _):
        if self.listing.selection():
            self.key.delete(0, "end")
            self.key.insert(0, self.listing.item(self.listing.selection()[0], "values")[3])
            self.load()

    def load(self, private=False, replay=False):
        if self.busy:
            return
        try:
            key = str(UUID(self.key.get().strip()))
        except ValueError:
            self.status.set("Требуется UUID запуска или документа")
            return
        self.clear()
        operator = re.sub(r"[^a-zA-Z0-9._-]", "_", getpass.getuser())[:54]
        if replay or private:
            key += (" --replay" if replay else " --private") + " --operator desktop-" + operator
        self.execute(lambda: self.query(key), self.display)

    def clear(self):
        self.entries.clear()
        self.steps.delete(*self.steps.get_children())
        self.put("")

    def display(self, reports):
        self.pages.select(1)
        if "events" not in reports[0]:
            self.status.set("Повторная проверка без запросов к моделям")
            self.put(reports)
            return
        calls = 0
        for report in reports:
            head = self.steps.insert("", "end", values=(self.local(report["created"])[6:], report["profile"],
                                                        report["status"], ""))
            self.entries[head] = {k: v for k, v in report.items() if k != "events"}
            history = {}
            for event in report["events"]:
                if event["step"] == "request":
                    calls += 1
                if event["step"] == "fields" and "detail" in event:
                    info = event["detail"]
                    for name, field in info["fields"].items():
                        if name != "_raw_text":
                            history.setdefault(name, []).append({"stage": info["reason"], "field": field})
                warning = event["status"] not in ("started", "ok") or event.get("artifact") == "lost"
                item = self.steps.insert("", "end", values=(self.local(event["at"])[6:], event["step"],
                                         event["status"], event.get("duration_ms", event.get("http_ms", ""))),
                                         tags=("warn",) if warning else ())
                self.entries[item] = event
            for name, items in history.items():
                item = self.steps.insert("", "end", values=("", name, "поле", ""))
                self.entries[item] = items
        self.steps.selection_set(self.steps.get_children()[0])
        self.status.set(f"Внешних запросов · {calls}   /   Событий · {sum(len(r['events']) for r in reports)}")

    def show(self, _):
        if self.steps.selection():
            self.put(self.entries[self.steps.selection()[0]])

    def put(self, value):
        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        if value:
            self.detail.insert("end", json.dumps(value, ensure_ascii=False, indent=2))
        self.detail.configure(state="disabled")

    def close(self):
        if self.client:
            self.client.close()
        self.window.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    Viewer(root)
    root.mainloop()
