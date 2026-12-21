"""Build the working or candidate OCR atlas without touching the public atlas or index."""
import argparse
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from coverage.exceptions import CoverageException

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / ".agents/skills/ocr-testing/scripts"))
import branch_map as branches  # noqa: E402

APP = "OCR-document-parser"
DOC = "DOCUMENT_PROCESSING_SCENARIOS"
GUIDE = Path(f"docs/wiki/{DOC}.md")
SCOPES = [f"{APP}/{name}" for name in (*branches.SCOPES, "pyproject.toml")]


def git(*args, env=None, data=None):
    return subprocess.check_output(["git", *args], input=data, env=env)


def oid(ref, kind="tree"):
    return git("rev-parse", "--verify", "--end-of-options", ref + "^{" + kind + "}").decode().strip()


def blobs(tree, env):
    entries = {}
    for item in git("ls-tree", "-r", "-z", tree, "--", *SCOPES, env=env).split(b"\0"):
        if not item:
            continue
        meta, name = item.split(b"\t", 1)
        path = name.decode().removeprefix(APP + "/")
        if Path(path).suffix not in branches.SUFFIXES:
            continue
        if not meta.startswith(b"100"):
            raise ValueError(f"Ожидался обычный файл {path}")
        entries[path] = meta.split()[-1]
    stream = io.BytesIO(git("cat-file", "--batch", env=env,
                            data=b"".join(digest + b"\n" for digest in entries.values())))
    result = {}
    for path, digest in entries.items():
        key, kind, size = stream.readline().split()
        if key != digest or kind != b"blob":
            raise ValueError("Invalid Git snapshot")
        result[path] = stream.read(int(size))
        stream.read(1)
    return result


def working_tree(temp, env):
    # Keep even temporary working blobs outside the repository's object database.
    objects = Path(temp, "objects")
    objects.mkdir()
    original = git("rev-parse", "--path-format=absolute", "--git-path", "objects").decode().strip()
    env.update(GIT_INDEX_FILE=str(Path(temp, "index")), GIT_OBJECT_DIRECTORY=str(objects),
               GIT_ALTERNATE_OBJECT_DIRECTORIES=original)
    git("read-tree", "HEAD", env=env)
    paths = git("ls-files", "-co", "--exclude-standard", "-z", "--", *SCOPES, env=env)
    paths = [p for p in paths.split(b"\0") if p and Path(p.decode()).suffix in branches.SUFFIXES]
    if GUIDE.is_file():
        paths.append(GUIDE.as_posix().encode())
    if paths:
        git("--literal-pathspecs", "add", "-A", "--pathspec-from-file=-", "--pathspec-file-nul",
            env=env, data=b"\0".join(paths) + b"\0")
    return git("write-tree", env=env).decode().strip()


def save(path, content):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        handle.write(content.encode())
    os.replace(handle.name, path)


def build(base, tree, out, atlas_python):
    base = oid(base, "commit")
    mode = "candidate" if tree else "working"
    env = dict(os.environ, PYTHONUTF8="1")
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="ocr-atlas-") as temp:
        current = oid(tree) if tree else working_tree(temp, env)
        old, new = blobs(base, env), blobs(current, env)
        changed = sorted(name for name in old.keys() | new.keys() if old.get(name) != new.get(name))
        delta = {name: branches.delta(old.get(name, b"").decode("utf-8-sig"),
                                      new.get(name, b"").decode("utf-8-sig"))
                 for name in changed if name.startswith("src/ocr_platform/") and name.endswith(".py")}
        manifest = dict(base=base, tree=current, mode=mode, python=branches.PYTHON,
                        coverage=branches.COVERAGE_VERSION, changes=changed,
                        files={k: branches.fingerprint(v) for k, v in new.items()}, branches=delta)
        cmd = [atlas_python, str(HERE / "build.py"), "--ref", current, "--local-dir", str(out)]
        subprocess.run(cmd, check=True, env=env)
        if not tree:
            branches.verify(manifest, Path(APP).resolve())
        lines = ["# Локальная карта ветвлений OCR", "", f"База {base}  ", f"Дерево {current} ({mode})",
                 "", f"[Атлас]({DOC}.html)", "", "## Изменённые файлы", ""]
        for name in changed:
            lines.append(f"- `{name}`")
            for key, title in (("added", "Новые"), ("modified", "Изменённые"), ("removed", "Удалены, строки базы")):
                arcs = delta.get(name, {}).get(key)
                if arcs:
                    lines.append("    - " + title + " — " + ", ".join(f"{a} → {b}" for a, b in arcs))
        save(out / "branches.md", "\n".join(lines) + "\n")
        save(out / "branches.json", json.dumps(manifest, indent=2, ensure_ascii=False))
        print(current, out / "branches.json", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="HEAD")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--atlas-python")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--tree")
    mode.add_argument("--watch", action="store_true")
    args = parser.parse_args()
    os.chdir(args.repo)
    if git("rev-parse", "--show-prefix").strip():
        parser.error("Use --repo with the checkout root")
    state = Path(git("rev-parse", "--absolute-git-dir").decode().strip()) / "ocr-atlas"
    out = (args.out or state / ("candidate" if args.tree else "local")).resolve()
    if out == GUIDE.resolve().parent:
        parser.error("Choose an output directory outside the shared wiki")
    exe = Path(os.environ.get("LOCALAPPDATA", ""), "OCRScenarioAtlas/venv/Scripts/python.exe")
    python = args.atlas_python or (str(exe) if exe.is_file() else sys.executable)
    if not args.watch:
        build(args.base, args.tree, out, python)
        return
    last = None
    out.mkdir(parents=True, exist_ok=True)
    marker = out / "watch.pid"
    owner = str(os.getpid())
    save(marker, owner)
    while marker.is_file() and marker.read_text() == owner:
        try:
            signature = (oid("HEAD"), oid(args.base, "commit"), GUIDE.stat().st_mtime_ns,
                         branches.project_files(Path(APP).resolve()))
            if signature != last:
                build(args.base, None, out, python)
                last = signature
        except (OSError, ValueError, SyntaxError, CoverageException, subprocess.SubprocessError) as exc:
            print("Локальная карта не обновлена", type(exc).__name__, file=sys.stderr, flush=True)
        time.sleep(3)


if __name__ == "__main__":
    main()
