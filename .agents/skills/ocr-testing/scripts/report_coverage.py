"""Render visual reports from an offline pytest and coverage.py run."""

import json
from collections import Counter
from html import escape
from pathlib import Path
from string import Template

from PIL import Image, ImageDraw, ImageFont

SCENARIO_LABELS = {"covered": "Покрыт", "partial": "Покрыт частично", "uncovered": "Не покрыт"}
SCENARIO_FILTERS = {"covered": "Покрытые", "partial": "Частичные", "uncovered": "Непокрытые"}
SCENARIO_COLORS = {"covered": "#73e7cf", "partial": "#ffd080", "uncovered": "#ff9daa"}


def format_percent(covered, total):
    return f"{covered / total:.1%}".replace(".", ",") if total else "—"


def measured_files(directory, project):
    data = json.loads((directory / "coverage.json").read_text(encoding="utf-8"))
    status = directory / "html" / "status.json"
    html_files = json.loads(status.read_text(encoding="utf-8")).get("files", {}) if status.is_file() else {}
    pages = {Path(item["index"]["file"]): item["index"]["url"]
             for item in html_files.values() if item.get("index")}
    files = []
    for name, entry in data["files"].items():
        path = Path(name)
        summary = entry["summary"]
        files.append({
            "name": path.name,
            "path": path.relative_to(project).as_posix() if path.is_relative_to(project) else path.as_posix(),
            "lines": (summary["covered_lines"], summary["num_statements"]),
            "branches": (summary["covered_branches"], summary["num_branches"]),
            "missing_lines": entry["missing_lines"],
            "executed_branches": entry["executed_branches"],
            "missing_branches": entry["missing_branches"],
            "page": f"html/{pages[path]}" if path in pages else "",
        })
    return files


def indicators(files):
    for key, label in (("lines", "Строки кода"), ("branches", "Ветви условий")):
        covered = sum(file[key][0] for file in files)
        total = sum(file[key][1] for file in files)
        yield label, format_percent(covered, total), f"{covered} из {total}" if total else "Нет данных"


def test_result(stats, exit_code):
    if exit_code == 6:
        return "Проверка ветвей не пройдена", "failed"
    if exit_code == 0:
        return "Прогон успешен", "ok"
    if exit_code == 1 and (stats.get("failed") or stats.get("error")):
        return "Есть падения", "failed"
    return "Прогон не завершён", "failed"


def line_link(file, line):
    if file["page"]:
        return f'<a href="{escape(file["page"])}#t{line}">{line}</a>'
    return str(line)


def missing_lines_list(file):
    lines = file["missing_lines"]
    if not lines:
        return ""
    items = "".join(f"<li>{line_link(file, line)}</li>" for line in lines[:20])
    remaining = f"<p>Ещё {len(lines) - 20} в полном отчёте по файлу.</p>" if len(lines) > 20 else ""
    return f'<div><p><strong>Непокрытые строки · {len(lines)}</strong></p><ul class="positions">{items}</ul>{remaining}</div>'


def branch_group(file, label, transitions):
    items = []
    for source, target in sorted(transitions):
        destination = line_link(file, target) if target > 0 else f"выход ({line_link(file, -target)})"
        items.append(f"<li>{line_link(file, source)} → {destination}</li>")
    body = f'<ul class="positions">{"".join(items)}</ul>' if items else "<p>Нет переходов.</p>"
    return f'<section class="branch-group"><h3>{label} · {len(transitions)}</h3>{body}</section>'


def scenario_cards(scenarios, files):
    if not scenarios:
        return "<p>Для этого прогона сценарии не описаны. Статистика кода доступна ниже.</p>"
    pages = {file["path"]: file for file in files}
    cards = []
    for status, label in SCENARIO_LABELS.items():
        for scenario in (entry for entry in scenarios if entry["status"] == status):
            steps = "".join(f"<li>{escape(step)}</li>" for step in scenario["steps"])
            test_ids = scenario["witnesses"] or scenario["passing_tests"]
            tests = "".join(f"<li><code>{escape(nodeid)}</code></li>" for nodeid in test_ids)
            if tests:
                tests = f'<p>Прошедшие тесты</p><ul class="selectors">{tests}</ul>'
            else:
                tests = "<p>В этом прогоне нет прошедшего теста для сценария.</p>"
            links = []
            for path, arcs in scenario.get("branches", {}).items():
                file = pages.get(path, {"page": ""})
                links.append(f"<li><code>{escape(path)}</code>{branch_group(file, 'Контрольные переходы', arcs)}</li>")
            for path, lines in scenario.get("lines", {}).items():
                file = pages.get(path, {"page": ""})
                points = ", ".join(line_link(file, line) for line in sorted(set(lines)))
                links.append(f"<li><code>{escape(path)}</code> · Контрольные строки: {points}</li>")
            cards.append(f'''<article class="scenario" data-status="{status}">
                <div class="scenario-heading"><h3>{escape(scenario["title"])}</h3>
                    <span class="scenario-status {status}">{label}</span></div>
                <ol>{steps}</ol>
                <details><summary>Тесты и ссылки на код</summary>{tests}<ul>{''.join(links)}</ul></details>
            </article>''')
    return "".join(cards)


def scenario_filters(counts):
    if not counts:
        return ""
    buttons = [
        ('<button type="button" data-filter="all" aria-controls="scenario-list" aria-pressed="true">'
        f'Все <span>{sum(counts.values())}</span></button>'),
    ]
    for status, label in SCENARIO_FILTERS.items():
        buttons.append(
            f'<button type="button" data-filter="{status}" aria-controls="scenario-list" aria-pressed="false">'
            f'{label} <span>{counts[status]}</span></button>',
        )
    return ('<div id="scenario-filters" class="scenario-filters" role="group" '
            'aria-label="Показать сценарии по покрытию" hidden>' + "".join(buttons) + "</div>")


def file_row(file, prefix):
    lines, statements = file["lines"]
    branches, choices = file["branches"]
    missing = statements - lines + choices - branches
    matches = str(file["name"].startswith(prefix)).lower()
    link = f'<a href="{escape(file["page"])}">Открыть код с подсветкой</a>' if file["page"] else ""
    body = missing_lines_list(file)
    if choices:
        covered = branch_group(file, "Покрытые ветви", file["executed_branches"])
        uncovered = branch_group(file, "Непокрытые ветви", file["missing_branches"])
        body += (f'<details class="branch-evidence"><summary>Технические переходы</summary>'
                 f'<div class="branch-groups">{covered}{uncovered}</div></details>')
    else:
        body += "<p>В файле нет измеряемых ветвей.</p>"
    line_meter = f'<progress aria-label="Покрытие строк" value="{lines}" max="{statements}"></progress>' if statements else ""
    branch_meter = f'<progress aria-label="Покрытие ветвей" value="{branches}" max="{choices}"></progress>' if choices else ""
    return f'''<details data-match="{matches}" data-name="{escape(file["path"])}"
        data-missing="{missing}" data-branches="{branches / choices if choices else 1}">
        <summary class="file">
            <span><strong>{escape(file["name"])}</strong><small>{escape(file["path"])}</small></span>
            <span>{format_percent(lines, statements)}<small>{lines} из {statements}</small>{line_meter}</span>
            <span>{format_percent(branches, choices)}<small>{branches} из {choices}</small>{branch_meter}</span>
            <span>{missing}</span>
        </summary>
        <div class="detail">{body}{link}</div>
    </details>'''


def font(size, bold=False):
    names = ("segoeuib.ttf", "DejaVuSans-Bold.ttf", "Arial Bold.ttf") if bold else (
        "segoeui.ttf", "DejaVuSans.ttf", "Arial.ttf",
    )
    for name in names:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def make_infographic(path, scope, stats, result, files, scenario_counts, scenarios):
    remaining = [scenario for scenario in scenarios if scenario["status"] != "covered"]
    ordered = sorted(files, key=lambda file: len(file["missing_branches"]), reverse=True)
    shown = [file for file in ordered if file["missing_branches"]][:5]
    gaps_top = 529 + (51 + 33 * min(2, len(remaining)) if remaining else 0)
    footer = gaps_top + 86 + 40 * max(0, len(shown) - 1)
    image = Image.new("RGB", (1280, footer + 47), "#080e1b")
    draw = ImageDraw.Draw(image)
    ink, muted, blue, line = "#f1f5ff", "#adc0df", "#a3bdff", "#304362"
    status, state = test_result(stats, result)
    status_color = SCENARIO_COLORS["covered" if state == "ok" else "uncovered"]

    def text(x, y, value, size, color=ink, bold=False):
        draw.text((x, y), value, fill=color, font=font(size, bold))

    draw.rounded_rectangle((35, 28, 1245, 359), radius=24, fill="#14213b", outline=line, width=2)
    for y in range(50, 170, 19):
        for x in range(924, 1223, 19):
            draw.ellipse((x, y, x + 2, y + 2), fill="#53658a")
    draw.ellipse((60, 58, 70, 68), fill=status_color)
    text(80, 49, status, 21, status_color, True)
    text(55, 79, "Покрытие тестами", 54, bold=True)
    def fit(value, size, width):
        face = font(size)
        if face.getlength(value) > width:
            while face.getlength(value + "…") > width:
                value = value[:-1]
            return value + "…"
        return value

    text(59, 151, fit(scope, 24, 1145), 24, muted)
    test_text = f"{stats.get('failed', 0) + stats.get('error', 0)} падений · {stats.get('skipped', 0)} пропущено"
    cards = [("Тесты", str(stats.get("passed", 0)), test_text), *indicators(files)]
    for index, ((label, value, detail), accent) in enumerate(zip(cards, (status_color, blue, "#c4adff"))):
        x = 54 + index * 397
        draw.rounded_rectangle((x, 194, x + 377, 339), radius=16, fill="#0c1526", outline=line, width=2)
        draw.rounded_rectangle((x + 22, 209, x + 49, 212), radius=2, fill=accent)
        text(x + 22, 219, label, 22, muted)
        text(x + 22, 246, value, 44, accent, True)
        text(x + 22, 306, detail, 19, muted)

    text(56, 381, "Сценарии поведения", 29, bold=True)
    if scenario_counts:
        for index, (key, label) in enumerate(SCENARIO_FILTERS.items()):
            x = 54 + index * 397
            accent = SCENARIO_COLORS[key]
            draw.rounded_rectangle((x, 429, x + 377, 488), radius=14, fill="#111b2e", outline=line)
            draw.ellipse((x + 17, 453, x + 25, 461), fill=accent)
            text(x + 36, 444, label, 21, muted)
            draw.text((x + 355, 458), str(scenario_counts[key]), fill=accent, font=font(24, True), anchor="rm")
    else:
        text(56, 434, "Для этого прогона сценарии не описаны.", 22, muted)

    if remaining:
        text(56, 509, "Требуют проверки", 21, bold=True)
        for index, scenario in enumerate(remaining[:2]):
            y = 541 + 33 * index
            draw.ellipse((58, y + 9, 66, y + 17), fill=SCENARIO_COLORS[scenario["status"]])
            text(80, y, fit(scenario["title"], 20, 1138), 20, muted)
        if len(remaining) > 2:
            label = f"Всего: {len(remaining)}"
            draw.text((1226, 524), label, fill=muted, font=font(18), anchor="rm")

    draw.line((54, gaps_top - 19, 1226, gaps_top - 19), fill=line, width=2)
    text(56, gaps_top, "Файлы с пропущенными переходами", 25, bold=True)
    if not shown:
        text(56, gaps_top + 40, "Пропущенных переходов нет" if files else "Нет данных покрытия", 21, muted)
    for index, file in enumerate(shown):
        y = gaps_top + 39 + index * 40
        covered, total = file["branches"]
        label = file["name"]
        if len(label) > 36:
            label = label[:33] + "…"
        text(56, y, label, 23)
        draw.rounded_rectangle((516, y + 8, 941, y + 24), radius=8, fill=line)
        width = round(425 * covered / total)
        if width:
            draw.rounded_rectangle((516, y + 8, 516 + width, y + 24), radius=8, fill=blue)
        text(965, y, f"{format_percent(covered, total)}  ·  {total - covered} проп.", 22, muted)
    text(56, footer, "Покрытие показывает, какие строки и переходы выполнили тесты.", 18, muted)
    image.save(path)


def write_reports(directory, project, stats, result, selectors, prefix, has_coverage, scenarios=(), branch_report=None):
    files = measured_files(directory, project) if has_coverage else []
    scoped = [file for file in files if file["name"].startswith(prefix)]
    scope = f"Файлы с префиксом {prefix}" if prefix else "Все измеренные файлы"
    label, state = test_result(stats, result)
    failures = stats.get("failed", 0) + stats.get("error", 0)
    cards = [
        ("Тесты прошли", str(stats.get("passed", 0)), f"Падений {failures} · пропущено {stats.get('skipped', 0)}"),
        *indicators(scoped),
    ]
    assets = Path(__file__).resolve().parent.parent / "assets"
    template = Template((assets / "coverage_dashboard.html").read_text(encoding="utf-8"))
    counts = Counter(scenario["status"] for scenario in scenarios)
    cards_html = "".join(
        f'<article class="{state if index == 0 else ""}"><small>{name}</small>'
        f'<strong>{value}</strong><span>{detail}</span></article>'
        for index, (name, value, detail) in enumerate(cards)
    )
    selector_html = "".join(f"<li><code>{escape(selector)}</code></li>" for selector in selectors)
    reports = '<a href="html/index.html">Полный отчёт coverage.py</a>' if has_coverage else ""
    if branch_report:
        total = len(branch_report["evidence"])
        missing = branch_report["missing"]
        title = f"Подтверждено переходов {total - len(missing)} из {total}" if total else "Нет новых или изменённых переходов"
        reports += f'<a href="branch-report.json">{title}</a>'
        if missing:
            items = "".join(
                f'<li><code>{escape(row["file"])} · {row["arc"][0]} → {row["arc"][1]}</code></li>'
                for row in missing
            )
            reports += f'<details class="help" open><summary>Без подтверждения</summary><ul>{items}</ul></details>'
        if branch_report.get("error"):
            reports += f'<span>{escape(branch_report["error"])}</span>'
    (directory / "dashboard.html").write_text(template.substitute(
        scope=escape(scope), prefix=escape(prefix), state=state, result=label, cards=cards_html,
        rows="".join(file_row(file, prefix) for file in files), selectors=selector_html,
        reports=reports, scenarios=scenario_cards(scenarios, files), scenario_filters=scenario_filters(counts), run_counts=(
            f"Ожидаемые падения {stats.get('xfailed', 0)} · неожиданные успехи {stats.get('xpassed', 0)}"
        ),
    ), encoding="utf-8")
    make_infographic(directory / "infographic.png", scope, stats, result, scoped, counts, scenarios)
