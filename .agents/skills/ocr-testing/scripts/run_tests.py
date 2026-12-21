"""Run OCR pytest against isolated settings, with optional branch coverage."""

import argparse
import json
import os
import sys
from importlib.machinery import PathFinder
from importlib.util import module_from_spec
from pathlib import Path
from tempfile import TemporaryDirectory

PROJECT = Path(__file__).resolve().parents[4] / "OCR-document-parser"
LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", None}


def block_external_network(event, args):
    if event == "socket.connect" and isinstance(args[1], tuple):
        host = args[1][0]
    elif event in {"socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"}:
        host = args[0]
    else:
        return
    if host not in LOCAL_HOSTS:
        raise RuntimeError("OCR tests block external networking. Mock the provider.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-dir", type=Path, default=PROJECT, help="Path to OCR-document-parser in the target checkout")
    parser.add_argument("--coverage-dir", type=Path, help="Write coverage data, an interactive report and a PNG infographic")
    parser.add_argument("--report-prefix", default="", help="Initial file-name prefix filter for the visual reports")
    parser.add_argument("--scenarios", type=Path, help="JSON behavior scenarios and their pytest/branch evidence")
    parser.add_argument("--branch-map", type=Path, help="Require a fresh local branches.json and passing branch witnesses")
    parser.add_argument("selectors", nargs="*", help="Pytest paths or node IDs relative to OCR-document-parser")
    args = parser.parse_args()
    if args.branch_map and not (args.coverage_dir and args.scenarios):
        parser.error("--branch-map requires --coverage-dir and --scenarios")

    report_dir = args.coverage_dir.resolve() if args.coverage_dir else None
    if (args.report_prefix or args.scenarios) and report_dir is None:
        parser.error("--report-prefix and --scenarios require --coverage-dir")
    from scenario_coverage import evaluate_scenarios, load_scenarios

    try:
        scenarios = load_scenarios(args.scenarios) if args.scenarios else []
    except (OSError, TypeError, ValueError) as exc:
        parser.error(f"--scenarios: {exc}")
    project = args.project_dir.resolve()
    manifest = None
    if args.branch_map:
        import branch_map

        try:
            manifest = branch_map.load(args.branch_map, project)
        except (OSError, ValueError, KeyError) as exc:
            parser.error(f"--branch-map: {exc}")
    test_dir = project / "tests"
    if not test_dir.is_dir():
        parser.error(f"Test directory not found: {test_dir}")
    selectors = []
    for selector in args.selectors or ["tests"]:
        path, separator, node = selector.partition("::")
        path = (project / path).resolve()
        if not path.is_relative_to(test_dir):
            parser.error("Select tests within OCR-document-parser/tests")
        selectors.append(f"{path}{separator}{node}")

    for name in tuple(os.environ):
        if name.startswith(("OCR_", "LANGFUSE_", "MLFLOW_", "OTEL_", "OPENAI_", "ROUTERAI_", "PYTEST_")):
            del os.environ[name]
    os.environ.update(
        OCR_DATABASE_URL="sqlite://",
        OCR_RABBITMQ_URL="amqp://guest:guest@127.0.0.1:1/%2F",
        OCR_ROUTER_AI_API_KEY="offline-test-placeholder",
        OCR_LOG_FILE_PATH="",
        MLFLOW_TRACKING_URI="sqlite:///:memory:",
        LANGFUSE_TRACING_ENABLED="false",
    )

    source = project / "src"
    sys.path.insert(0, str(source))
    sys.addaudithook(block_external_network)
    # An editable install in the borrowed venv may provide another portion of this namespace.
    spec = PathFinder.find_spec("ocr_platform", [str(source)])
    if spec is None or spec.submodule_search_locations is None:
        parser.error(f"OCR package not found in {source}")
    spec.submodule_search_locations = list(spec.submodule_search_locations)
    package = module_from_spec(spec)
    sys.modules[spec.name] = package
    spec.loader.exec_module(package)
    import pytest

    original_dir = Path.cwd()
    with TemporaryDirectory(prefix="ocr-tests-") as temp:
        os.chdir(temp)
        os.environ["OCR_STORAGE_DIR"] = str(Path(temp) / "storage")
        try:
            pytest_args = [*selectors, "-q", "-o", f"cache_dir={Path(temp) / 'pytest-cache'}"]
            if report_dir is None:
                return pytest.main(pytest_args)

            from coverage import Coverage
            from report_coverage import write_reports

            test_stats = {}
            passed, unsuccessful = set(), set()

            class TestSummary:
                @pytest.hookimpl(hookwrapper=True, tryfirst=True)
                def pytest_runtest_call(self, item):
                    if scenarios:
                        coverage.switch_context(item.nodeid)
                    try:
                        yield
                    finally:
                        if scenarios:
                            coverage.switch_context("")

                def pytest_runtest_logreport(self, report):
                    if not report.passed or hasattr(report, "wasxfail"):
                        unsuccessful.add(report.nodeid)
                    elif report.when == "call":
                        passed.add(report.nodeid)

                def pytest_terminal_summary(self, terminalreporter):
                    test_stats.update({
                        name: len(terminalreporter.stats.get(name, ()))
                        for name in ("passed", "failed", "error", "skipped", "xfailed", "xpassed")
                    })

            if scenarios:
                # Python 3.14 defaults to sysmon, which cannot record switch_context().
                os.environ["COVERAGE_CORE"] = "ctrace"
            coverage = Coverage(branch=True, source=[str(source / "ocr_platform")], config_file=False, data_file=None)
            coverage.set_option("report:include_namespace_packages", True)
            with coverage.collect():
                result = pytest.main(pytest_args, plugins=[TestSummary()])
            report_dir.mkdir(parents=True, exist_ok=True)
            has_coverage = bool(coverage.get_data().measured_files())
            if has_coverage:
                coverage.json_report(outfile=str(report_dir / "coverage.json"))
                coverage.html_report(directory=str(report_dir / "html"))
            behavior = evaluate_scenarios(scenarios, coverage.get_data(), project, passed - unsuccessful) if scenarios else []
            check = None
            if manifest:
                check = branch_map.evaluate(manifest, project, coverage.get_data(), behavior, passed - unsuccessful)
                check["pytest_exit"] = int(result)
                check["scenarios"] = behavior
                check["ok"] = check["ok"] and not result
                try:
                    branch_map.verify(manifest, project)
                except ValueError as exc:
                    check.update(ok=False, error=str(exc))
                (report_dir / "branch-report.json").write_text(
                    json.dumps(check, ensure_ascii=False, indent=2), encoding="utf-8")
                if not check["ok"]:
                    result = result or 6
                    print("Проверка ветвей не пройдена. Подробности в branch-report.json")
                    for row in check["missing"]:
                        print(row["file"], *row["arc"])
            write_reports(report_dir, project, test_stats, result,
                          args.selectors or ["tests"], args.report_prefix, has_coverage, behavior,
                          branch_report=check)
            print(f"Interactive report: {report_dir / 'dashboard.html'}")
            print(f"Infographic: {report_dir / 'infographic.png'}")
            return result
        finally:
            os.chdir(original_dir)


if __name__ == "__main__":
    raise SystemExit(main())
