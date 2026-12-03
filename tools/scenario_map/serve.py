"""Local read-only viewer for the Markdown/HTML pair. Sync Git objects without switching branches."""
import argparse
import json
import logging
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from build import DOC
from sync import refresh

logger = logging.getLogger(__name__)
PAGE = DOC.with_suffix(".html")
INTERVAL = 180
state = {"status": "Проверка GitHub", "version": "0"}
guard = threading.Lock()


def update():
    while True:
        try:
            sha = refresh(fetch=True)
            version = str(PAGE.stat().st_mtime_ns)
            with guard:
                state.update(sha=sha, version=version, status="Сверено с GitHub в " + time.strftime("%H:%M"))
        except Exception as error:
            # A new upstream layout can invalidate an AST assumption for one revision.
            message = f"Синхронизация отложена ({type(error).__name__}) · " + time.strftime("%H:%M")
            with guard:
                state["status"] = message
            logger.exception(message)
        time.sleep(INTERVAL)


class Viewer(BaseHTTPRequestHandler):
    def do_GET(self):
        path = urlsplit(self.path).path
        if path in {"/", "/" + PAGE.name}:
            content, mime = PAGE.read_bytes(), "text/html"
        elif path == "/" + DOC.name:
            content, mime = DOC.read_bytes(), "text/plain"
        elif path == "/atlas-status.json":
            with guard:
                content = json.dumps(state).encode()
            mime = "application/json"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    if not PAGE.exists():
        refresh()
    with ThreadingHTTPServer(("127.0.0.1", 0), Viewer) as server:
        address = f"http://127.0.0.1:{server.server_port}/"
        state["version"] = str(PAGE.stat().st_mtime_ns)
        print(address, flush=True)
        threading.Thread(target=update, daemon=True).start()
        if not args.no_browser:
            webbrowser.open(address)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
