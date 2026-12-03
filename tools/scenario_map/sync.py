"""Refresh the local atlas after origin/main moves, including across linked worktrees."""
import argparse
import json
import os
import subprocess
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from build import DOC, ROOT, TEMPLATE, build, git, recording_paths, save

TRACKING = "refs/remotes/origin/main"
STATE = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir")) / "ocr-atlas"
PAGE = DOC.with_suffix(".html")


@contextmanager
def build_lock():
    STATE.mkdir(exist_ok=True)
    with (STATE / "sync.lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def signature(tip):
    files = [DOC, PAGE, TEMPLATE, *(TEMPLATE.with_name(name) for name in
             ("build.py", "routes.py", "profile_routes.py", "imports_map.py", "layout.cjs", "package-lock.json",
              "journeys.py","control_flow.py","call_targets.py","player.js","player.css","player.html","code-view.js","examples.js",
              "route-view.html", "route-view.css", "route-view.js"))]
    files.extend(recording_paths(tip, STATE))
    return [tip, *[path.stat().st_mtime_ns if path.exists() else None for path in files]]


def refresh(fetch=False):
    # Fetch outside the build lock: its committed ref transaction can call this program.
    if fetch:
        subprocess.run(["git", "-c", "credential.interactive=never", "fetch", "--quiet",
                        "--no-tags", "origin", "+refs/heads/main:" + TRACKING],
                       cwd=ROOT, timeout=60, check=True, stdin=subprocess.DEVNULL,
                       env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    with build_lock():
        stamp = STATE / "snapshot.json"
        try:
            last = json.loads(stamp.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            last = {}
        tip = git("rev-parse", "--verify", TRACKING)
        if last.get("inputs") == signature(tip):
            return last["source"]
        source = build(tip)
        save(stamp, json.dumps({"inputs": signature(tip), "source": source,
                                "updated": datetime.now(timezone.utc).isoformat()}))
        return source


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--fetch", action="store_true")
    args = parser.parse_args()
    try:
        refresh(args.fetch)
    except Exception as exc:
        STATE.mkdir(exist_ok=True)
        save(STATE / "last-failure.txt", datetime.now(timezone.utc).isoformat() + " " + str(exc))
        raise
