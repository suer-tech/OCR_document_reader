"""Offline regressions for the local atlas and the pytest branch check."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

HERE = Path(__file__).resolve().parents[1]
SCRIPTS = HERE.parents[1] / ".agents/skills/ocr-testing/scripts"
sys.path.insert(0, str(HERE))
import local  # noqa: E402

branches = local.branches
NAME = "src/ocr_platform/demo.py"
CODE = "def choose(ok):\n    if ok:\n        return 1\n    return 0\n"


def test_delta_tracks_both_outcomes_and_ignores_line_shifts():
    assert branches.delta("", CODE)["added"] == [[2, 3], [2, 4]]
    assert branches.delta(CODE, "")["removed"] == [[2, 3], [2, 4]]
    assert not any(branches.delta(CODE, "\n" + CODE).values())
    assert branches.delta(CODE, CODE.replace("if ok", "if not ok"))["modified"] == [[2, 3], [2, 4]]
    multiline = CODE.replace("if ok:", "if (ok\n            and ok):")
    assert branches.delta(multiline, multiline.replace("and ok", "or ok"))["modified"] == [[2, 4], [2, 5]]
    implicit_exit = CODE.split("    return 0")[0]
    assert [2, -1] in branches.delta("", implicit_exit)["added"]
    assert not any(branches.delta(implicit_exit, "\n" + implicit_exit).values())


@pytest.fixture
def project(tmp_path):
    app = tmp_path / local.APP
    (app / NAME).parent.mkdir(parents=True)
    (app / NAME).write_text(CODE)
    (app / NAME).with_name("__init__.py").write_text("")
    (app / "tests").mkdir()
    (app / "pytest.ini").write_text("[pytest]\n")
    (app / "tests/test_demo.py").write_text(
        "from ocr_platform.demo import choose\n"
        "def test_yes():\n    assert choose(True) == 1\n"
        "def test_no():\n    assert choose(False) == 0\n"
    )
    return app


def test_multiline_witness_uses_report_coordinates(project):
    from coverage import CoverageData
    from scenario_coverage import evaluate_scenarios

    source = project / NAME
    source.write_text(CODE.replace("if ok:", "if (ok\n            and ok):"))
    data = CoverageData(no_disk=True)
    data.set_context("tests/test_demo.py::test_yes")
    data.add_arcs({str(source): [(1, 2), (2, 3), (3, 4)]})
    case = dict(title="yes", tests=["tests/test_demo.py::test_yes"], branches={NAME: [[2, 4]]})
    result = evaluate_scenarios([case], data, project, set(case["tests"]))
    assert result[0]["witnesses"] == case["tests"]
    manifest = dict(base="base", tree="tree", mode="candidate",
                    branches={NAME: branches.delta("", source.read_text())})
    check = branches.evaluate(manifest, project, data, result, set(case["tests"]))
    assert check["missing"] == [{"file": NAME, "arc": [2, 5], "tests": []}]


def test_working_snapshot_isolated_from_index(project, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    local.git("init", "-q")
    local.git("add", local.APP)
    local.git("-c", "user.name=Test", "-c", "user.email=t@example.invalid",
              "commit", "-qm", "base", "--no-gpg-sign")
    (project / NAME).write_text("# staged\n")
    local.git("add", local.APP)
    staged = local.git("write-tree")
    (project / NAME).write_text("# working\n")
    (project / NAME).with_name("__init__.py").unlink()
    (project / "tests/new.py").write_text("# new\n")
    env = os.environ.copy()
    tree = local.working_tree(tmp_path, env)
    snapshot = local.blobs(tree, env)
    assert snapshot[NAME].splitlines() == [b"# working"]
    assert "tests/new.py" in snapshot
    assert "src/ocr_platform/__init__.py" not in snapshot
    assert local.git("write-tree") == staged


def test_run_rejects_missing_scenario_and_stale_sources(project, tmp_path):
    manifest = tmp_path / "branches.json"
    manifest.write_text(json.dumps(dict(
        python=branches.PYTHON, coverage=branches.COVERAGE_VERSION, mode="working",
        files=branches.project_files(project), base="base", tree="tree",
        branches={NAME: branches.delta("", CODE)})))
    scenarios = tmp_path / "scenarios.json"
    cases = [dict(title=name, steps=["choose", name], tests=["tests/test_demo.py::test_" + name],
                  branches={NAME: [[2, line]]}) for name, line in (("yes", 3), ("no", 4))]

    def run(folder, expected):
        out = tmp_path / folder
        result = subprocess.run(
            [sys.executable, str(SCRIPTS / "run_tests.py"), "--project-dir", str(project),
             "--coverage-dir", str(out), "--scenarios", str(scenarios), "--branch-map", str(manifest),
             "tests/test_demo.py"], capture_output=True, encoding="utf-8",
            env={**os.environ, "PYTHONUTF8": "1"}, timeout=60)
        assert result.returncode == expected, result.stdout + result.stderr
        if expected == 2:
            assert not (out / "branch-report.json").exists()
            return
        assert 'href="branch-report.json"' in (out / "dashboard.html").read_text(encoding="utf-8")
        return json.loads((out / "branch-report.json").read_text(encoding="utf-8"))

    scenarios.write_text(json.dumps(cases[:1]))
    failed = run("gap", 6)
    assert not failed["ok"] and failed["pytest_exit"] == 0
    assert failed["missing"] == [{"file": NAME, "arc": [2, 4], "tests": []}]
    dashboard = (tmp_path / "gap/dashboard.html").read_text(encoding="utf-8")
    assert "Подтверждено переходов 1 из 2" in dashboard and f"{NAME} · 2 → 4" in dashboard
    scenarios.write_text(json.dumps(cases))
    passed = run("complete", 0)
    assert passed["ok"] and not passed["missing"] and not passed["incomplete"]
    assert passed["evidence"][1]["tests"] == cases[1]["tests"]
    cases[1]["tests"] = cases[0]["tests"]
    scenarios.write_text(json.dumps(cases))
    partial = run("partial", 6)
    assert partial["incomplete"] == ["no"] and partial["missing"] == failed["missing"]
    (project / "tests/new.py").write_text("# new\n")
    run("stale", 2)
