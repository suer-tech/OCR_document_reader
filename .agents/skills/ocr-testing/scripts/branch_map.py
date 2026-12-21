"""Static OCR branch delta and its evidence from passed pytest calls."""
from difflib import SequenceMatcher
from hashlib import sha256
import json
from pathlib import Path
import sys

from coverage import __version__ as COVERAGE_VERSION
from coverage.parser import PythonParser

from scenario_coverage import executed_arcs

SCOPES = ("src/ocr_platform", "tests", "admin_ops")
SUFFIXES = {".py", ".yaml", ".yml", ".json", ".toml"}
PYTHON = list(sys.version_info[:2])


def fingerprint(raw):
    return sha256(raw.replace(b"\r\n", b"\n")).hexdigest()


def project_files(project):
    """Same scope for a checkout and a checkout-index directory without Git."""
    paths = [project / "pyproject.toml"]
    for folder in SCOPES:
        paths.extend((project / folder).rglob("*"))
    return {p.relative_to(project).as_posix(): fingerprint(p.read_bytes()) for p in paths
            if p.suffix in SUFFIXES and p.is_file() and "__pycache__" not in p.parts
            and not p.is_symlink() and p.resolve().is_relative_to(project)}


def _parse(text):
    if not text:
        return [], set()
    parser = PythonParser(text=text)
    parser.parse_source()
    counts = parser.exit_counts()
    arcs = {(a, b) for a, b in parser.arcs() if counts.get(a, 0) > 1}
    # Fold all physical lines of a continued condition into its first line.
    lines = text.splitlines()
    for i, line in enumerate(lines, 1):
        first = parser.first_line(i)
        if first != i:
            lines[first - 1] += "\n" + line
    return lines, arcs


def delta(before, after):
    """Compare complete successor sets, translating moved lines and function exits."""
    old, left = _parse(before)
    new, right = _parse(after)
    moved, paired = {}, {}
    for kind, a, b, c, d in SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if kind == "equal":
            moved.update(zip(range(a + 1, b + 1), range(c + 1, d + 1)))
        elif kind == "replace":
            paired.update(zip(range(a + 1, b + 1), range(c + 1, d + 1)))
    old_starts = {a for a, _ in left}
    new_starts = {a for a, _ in right}
    translated = {(moved[a], moved[abs(b)] * (1 if b > 0 else -1))
                  for a, b in left if a in moved and abs(b) in moved}
    changed = {a for a, _ in right ^ translated}
    changed.update(moved[a] for a, b in left if a in moved and abs(b) not in moved)
    paired.update(moved)
    matched = {paired[a] for a in old_starts if a in paired}
    return {
        "added": sorted([a, b] for a, b in right if a not in matched),
        "modified": sorted([a, b] for a, b in right if a in matched and a in changed),
        "removed": sorted([a, b] for a, b in left if paired.get(a) not in new_starts),
    }


def verify(manifest, project):
    if (manifest["python"] != PYTHON or manifest["coverage"] != COVERAGE_VERSION
            or manifest["files"] != project_files(project)):
        raise ValueError("Карта устарела или отличается версия Python/coverage. Пересоберите локальную карту.")
    return True


def evaluate(manifest, project, data, scenarios, passed):
    """A hit in setup, a failed test or a stale scenario is not a witness."""
    files = {Path(p).resolve(): p for p in data.measured_files()}
    parsers = {}
    targets = {}
    for name, changes in manifest["branches"].items():
        for arc in changes["added"] + changes["modified"]:
            targets.setdefault(name, {})[tuple(arc)] = []
    declared = {}
    for scenario in scenarios:
        for node in passed.intersection(scenario["witnesses"]):
            for name, arcs in scenario.get("branches", {}).items():
                declared.setdefault(node, {}).setdefault(name, set()).update(map(tuple, arcs))
    try:
        for node in sorted(declared):
            data.set_query_context(node)
            for name in targets.keys() & declared[node].keys():
                routes = targets[name]
                path = files.get((project / name).resolve())
                if path:
                    for arc in routes.keys() & declared[node][name] & executed_arcs(data, path, parsers):
                        routes[arc].append(node)
    finally:
        data.set_query_contexts(None)
    evidence = [{"file": name, "arc": list(arc), "tests": tests}
                for name, routes in targets.items() for arc, tests in routes.items()]
    missing = [row for row in evidence if not row["tests"]]
    incomplete = [s["title"] for s in scenarios if s["status"] != "covered"]
    return dict(base=manifest["base"], tree=manifest["tree"], mode=manifest["mode"],
                evidence=evidence, missing=missing, incomplete=incomplete,
                ok=bool(scenarios) and not missing and not incomplete)


def load(path, project):
    manifest = json.loads(path.read_text(encoding="utf-8"))
    verify(manifest, project)
    return manifest
