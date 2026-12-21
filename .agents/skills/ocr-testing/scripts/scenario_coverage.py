"""Match described behavior to branch evidence from individual passing tests."""

import json
from pathlib import Path


def load_scenarios(path):
    scenarios = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(scenarios, list) or not scenarios:
        raise ValueError("Provide a nonempty JSON array of scenarios.")
    for index, scenario in enumerate(scenarios, 1):
        if not isinstance(scenario, dict):
            raise TypeError(f"Scenario {index} must be an object.")
        title, steps = scenario.get("title"), scenario.get("steps")
        if not isinstance(title, str) or not title.strip():
            raise ValueError(f"Scenario {index} needs a title.")
        if not isinstance(steps, list) or len(steps) < 2 or not all(isinstance(s, str) and s.strip() for s in steps):
            raise ValueError(f"Scenario {index} needs at least two behavior steps.")
        tests = scenario.get("tests", [])
        if not isinstance(tests, list) or not all(isinstance(t, str) and "::" in t for t in tests):
            raise ValueError(f"Scenario {index} tests must be exact pytest node IDs.")
        branches, lines = scenario.get("branches", {}), scenario.get("lines", {})
        if not isinstance(branches, dict) or not isinstance(lines, dict) or not (branches or lines):
            raise ValueError(f"Scenario {index} needs branches or lines grouped by source file.")
        for file in branches.keys() | lines.keys():
            if not file.startswith("src/") or ".." in Path(file).parts:
                raise ValueError(f"Scenario {index} uses an invalid source path: {file}")
        for file, numbers in lines.items():
            if not isinstance(numbers, list) or not numbers or not all(type(n) is int and n > 0 for n in numbers):
                raise ValueError(f"Scenario {index} needs positive line numbers for {file}.")
        for file, arcs in branches.items():
            if not isinstance(arcs, list) or not arcs or not all(
                isinstance(arc, list) and len(arc) == 2 and all(type(n) is int for n in arc)
                and arc[0] > 0 and arc[1] != 0 for arc in arcs
            ):
                raise ValueError(f"Scenario {index} needs valid [from, to] pairs for {file}.")
    return scenarios


def executed_arcs(data, filename, parsers):
    """Translate multiline conditions to the same coordinates as coverage.json."""
    from coverage.parser import PythonParser

    if filename not in parsers:
        parser = PythonParser(filename=filename)
        parser.parse_source()
        parsers[filename] = parser
    return parsers[filename].translate_arcs(data.arcs(filename) or ())


def evaluate_scenarios(scenarios, data, project, passed):
    parsers = {}
    measured = {Path(file).resolve(): file for file in data.measured_files()}
    results = []
    try:
        for scenario in scenarios:
            witnesses = []
            candidates = sorted(passed.intersection(scenario.get("tests", [])))
            branches, lines = scenario.get("branches", {}), scenario.get("lines", {})
            for nodeid in candidates:
                data.set_query_context(nodeid)
                for file in branches.keys() | lines.keys():
                    measured_file = measured.get((project / file).resolve())
                    if measured_file is None:
                        break
                    if file in branches and not set(map(tuple, branches[file])).issubset(
                            executed_arcs(data, measured_file, parsers)):
                        break
                    if file in lines and not set(lines[file]).issubset(data.lines(measured_file) or ()):
                        break
                else:
                    witnesses.append(nodeid)
            status = "covered" if witnesses else "partial" if candidates else "uncovered"
            results.append({**scenario, "status": status, "witnesses": witnesses, "passing_tests": candidates})
    finally:
        data.set_query_contexts(None)
    return results
