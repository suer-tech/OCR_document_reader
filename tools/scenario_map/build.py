"""Build the offline OCR atlas and refresh the live section in its Markdown source."""
import argparse
import base64
import gzip
import ast
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import quote

import markdown
import yaml
from routes import build_diagrams, markdown_routes
from imports_map import module_routes
from control_flow import packed_catalogue

ROOT = Path(__file__).resolve().parents[2]
DOC = ROOT / "docs/wiki/DOCUMENT_PROCESSING_SCENARIOS.md"
TEMPLATE = Path(__file__).with_name("atlas.html")
SRC = "OCR-document-parser/src/ocr_platform"
TESTS = "OCR-document-parser/tests"
START = "<!-- live-map:start -->"
END = "<!-- live-map:end -->"
SECTIONS = [
    ("IN", "Приём документа", "api/main.py", "storage/file_storage.py"),
    ("Q", "Доставка", "queueing/rabbitmq.py", "storage/pipeline_lock.py"),
    ("W", "Исполнение", "workers/pipeline_worker.py", "orchestration/run_processor.py"),
    ("TXT", "Чтение документа", "services/ocr_service.py", "services/docx_service.py"),
    ("RT", "Выбор профиля", "orchestration/router.py", "config/pipelines/system/router.yaml"),
    ("LLM", "Извлечение полей", "services/document_intel_service.py", "services/agent_limits.py"),
    ("DB", "Сохранение", "storage/repository.py", "storage/models.py"),
    ("OUT", "Результат", "api/main.py", "services/validation_service.py"),
    ("N", "Уведомления", "orchestration/run_processor.py"),
]


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).decode("utf-8").strip()


def render(source):
    return markdown.markdown(source, extensions=["tables", "fenced_code", "sane_lists"])


def save(path, text):
    content = text.encode("utf-8")
    if path.exists() and path.read_bytes() == content:
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        tmp = Path(handle.name)
        handle.write(content)
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def cell(value):
    return str(value).replace("|", r"\|").replace("\n", " ")


def worker_branches(source):
    """Describe the actual decisions and calls in the delivery handler, without importing it."""
    function = next((node for node in ast.parse(source).body
                     if isinstance(node, ast.FunctionDef) and node.name == "_handle_job"), None)
    if function is None:
        return []
    routes = []

    def visit(statements, conditions, actions):
        for index, node in enumerate(statements):
            if isinstance(node, ast.If):
                condition = ast.unparse(node.test)
                tail = statements[index + 1:]
                visit(node.body + tail, conditions + [condition], actions.copy())
                visit(node.orelse + tail, conditions + ["иначе"], actions.copy())
                return
            if isinstance(node, ast.Raise):
                actions.append("raise")
                break
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
                target = ast.unparse(node.value.func)
                if not target.startswith("logger."):
                    actions.append(ast.unparse(node.value.args[0].func)
                                   if target == "asyncio.run" and node.value.args and isinstance(node.value.args[0], ast.Call)
                                   else target)
        routes.append({"condition": " / ".join(conditions), "actions": actions})

    for node in function.body:
        if isinstance(node, ast.Try):
            visit(node.body, ["Основной путь"], [])
            for handler in node.handlers:
                visit(handler.body, [ast.unparse(handler.type) if handler.type else "except"], [])
    return routes


def build(ref, local_dir=None):
    if local_dir and local_dir.resolve() == DOC.parent.resolve():
        raise ValueError("Local atlas must be separate from the shared wiki")
    revision = git("rev-parse", "--verify", ref + ("^{tree}" if local_dir else "^{commit}"))
    scope = ["OCR-document-parser/src", TESTS, "OCR-document-parser/admin_ops"]
    sha = revision
    repo = "https://github.com/suer-tech/OCR_document_reader"
    url = f"{repo}/blob/{sha}/{SRC}/"

    def read(path):
        return git("show", f"{sha}:{SRC}/{path}")

    original = (git("show", f"{sha}:docs/wiki/{DOC.name}") if local_dir else DOC.read_text(encoding="utf-8"))
    doc = original
    if START in doc or END in doc:
        if doc.count(START) != 1 or doc.count(END) != 1 or doc.index(END) < doc.index(START):
            raise ValueError("Invalid live-map markers")
        doc = re.sub(re.escape(START) + ".*?" + re.escape(END) + r"\n*", "", doc, flags=re.S)
    reviewed = re.search(r"/tree/([a-f0-9]{40})", doc).group(1)
    profile_section = doc.split("## Профили и их развилки", 1)[1].split("\n## ", 1)[0]
    notes = dict(re.findall(r"^### (.*?) · " + chr(96) + r"([\w-]+)" + chr(96), profile_section, re.M))
    titles = {slug: title for title, slug in notes.items()}
    paragraphs = dict(re.findall(r"^### .*? · " + chr(96) + r"([\w-]+)" + chr(96) + r"\n\n(.*?)(?=^- Обязательные поля)", profile_section, re.M | re.S))

    directory = f"{SRC}/config/pipelines/profiles"
    files = git("ls-tree", "--name-only", f"{sha}:{directory}").splitlines()
    router = yaml.safe_load(read("config/pipelines/system/router.yaml"))
    profiles = []
    for filename in sorted(files):
        if not filename.endswith(".yaml"):
            continue
        path = "config/pipelines/profiles/" + filename
        config = yaml.safe_load(read(path))
        slug = config["profile_id"]
        fields = config.get("fields") or {}
        models = [f"{k}: {v['model']}" for k, v in (config.get("models") or {}).items() if isinstance(v, dict) and v.get("model")]
        profiles.append(dict(id=slug, title=titles.get(slug, config.get("name") or slug),
                             required=[k for k, v in fields.items() if v.get("required")],
                             optional=[k for k, v in fields.items() if not v.get("required")],
                             mode=config.get("extraction_mode") or "общий обработчик",
                             models=models, explicit=bool(config.get("explicit_only")), link=url+path,
                             routes=[k for k,v in router["document_type_to_profile"].items() if v == slug],
                             steps=[s["name"] for s in config.get("pipeline", [])],
                             notes=render(paragraphs.get(slug, "").strip())))
    changes = git("diff", "--name-status", reviewed, sha, "--", *scope).splitlines()
    paths = {part for change in changes for part in change.split("\t")[1:]}
    impact_paths = {
        "IN": ["api/", "storage/file_storage.py", "services/document_content_validation.py"],
        "Q": ["queueing/", "storage/pipeline_lock.py"], "W": ["workers/", "orchestration/run_processor.py"],
        "TXT": ["services/ocr_service.py", "services/doc", "services/passport_vision_service.py"],
        "RT": ["orchestration/router.py", "config/pipelines/", "services/document_type"],
        "LLM": ["services/", "config/pipelines/profiles/"], "DB": ["storage/", "orchestration/run_processor.py"],
        "OUT": ["api/", "services/quality_service", "services/validation_service", "orchestration/run_processor.py"],
        "N": ["orchestration/run_processor.py"],
    }
    impacted = {key for key, prefixes in impact_paths.items()
                if any(path.startswith(f"{SRC}/{prefix}") for path in paths for prefix in prefixes)}
    if any(path.startswith("OCR-document-parser/admin_ops/") for path in paths):
        impacted.add("N")
    api = ast.parse(read("api/main.py"))
    endpoints = []
    for node in ast.walk(api):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for deco in node.decorator_list:
                if isinstance(deco, ast.Call) and isinstance(deco.func, ast.Attribute) and deco.func.attr in {"get","post","delete","put","patch"} and deco.args and isinstance(deco.args[0],ast.Constant):
                    endpoints.append(deco.func.attr.upper()+" "+str(deco.args[0].value))
    live = ["## Актуальная конфигурация", "", f"Источник — [GitHub {sha[:7]}]({repo}/tree/{sha}). Последняя содержательная сверка сценариев — [{reviewed[:7]}]({repo}/tree/{reviewed}).", "",
            "| Профиль | Маршрут | Режим | Обязательные / остальные поля | Модели | Шаги YAML |",
            "|---|---|---|---|---|---|"]
    for p in profiles:
        live.append("| " + " | ".join(map(cell,[f"[{p['id']}]({p['link']})", ", ".join(p["routes"]) or "вне маршрутов",p["mode"]+(" · явный выбор" if p["explicit"] else ""), ", ".join(p["required"])+" / "+", ".join(p["optional"]), ", ".join(p["models"]), " → ".join(p["steps"])]))+" |")
    live += ["", "HTTP-маршруты в api/main.py: " + ", ".join(endpoints) + ".", ""]
    live += (["Изменения после содержательной сверки. Уточните затронутые сценарии и повторите их тесты.", ""] + ["- "+chr(96)+line.replace("\t"," ")+chr(96) for line in changes]) if changes else ["Код, конфигурации и тесты совпадают с проверенным срезом."]
    if impacted:
        live += ["", "Компоненты для повторной сверки по путям изменений: " + ", ".join(sorted(impacted)) + "."]
    branches = worker_branches(read("workers/pipeline_worker.py"))
    live += ["", "#### Ветви обработчика доставки по исходному Python", "",
             "| Условие | Вызовы по порядку |", "|---|---|"]
    for branch in branches:
        live.append("| " + cell(branch["condition"]) + " | " + cell(" → ".join(branch["actions"])) + " |")
    if not branches:
        live.append("| Структура обработчика изменилась | Требуется сверить точку входа |")
    tree = set(git("ls-tree", "-r", "--name-only", f"{sha}:{SRC}").splitlines())
    modules = module_routes(ROOT, sha, SRC)
    diagrams = build_diagrams(profiles, tree, paths, SRC, modules)
    worker_limit = next(n.value.value for n in ast.walk(ast.parse(read("config/settings.py")))
                        if isinstance(n, ast.AnnAssign) and getattr(n.target,"id","")=="worker_max_retries")
    ack_func = next(n for n in ast.walk(ast.parse(read("queueing/rabbitmq.py")))
                    if isinstance(n,ast.FunctionDef) and n.name=="_safe_ack")
    field_limit = next(n.value.value for n in ast.walk(ast.parse(read("services/field_retries.py")))
                       if isinstance(n,ast.Assign) and any(getattr(t,"id","")=="MAX_EMPTY_FIELD_RETRIES" for t in n.targets))
    for diagram in diagrams:
        if diagram.get("profile") or diagram["id"] in {"execution","delivery","passport_main","passport_registration","bankruptcy_application"}:
            diagram["limits"] = {"worker":worker_limit, "ack":ack_func.args.defaults[-1].value, "field":field_limit}
    live += markdown_routes(diagrams)
    packed, inventory, parse_errors = packed_catalogue(sha)
    if local_dir and any(path.startswith(SRC + "/") for path, _ in parse_errors):
        raise ValueError("Ошибка разбора исходников OCR в локальной карте")
    sample_file = Path(git("rev-parse","--path-format=absolute","--git-common-dir"))/"ocr-atlas"/f"examples-{sha}.json.gz"
    samples = ""
    if sample_file.exists():
        blob = sample_file.read_bytes()
        examples = json.loads(gzip.decompress(blob))
        if examples["sha"] != sha:
            raise ValueError("Test trace revision mismatch")
        samples = base64.b64encode(blob).decode()
        live += ["", "### Записи тестовых прогонов", "",
                 f"Число записей прошедших тестов для этого коммита — {len(examples['cases'])}. "
                 "В «Записях тестов» можно выбрать шаг по компонентам, функциям или строкам исходника. "
                 "Записаны только местоположения исполнения кода при изолированных тестах.", ""]
    live += ["", "### Переходы в исходном коде", "",
             "В HTML откройте «Развилки кода», выберите функцию и переход. Граф строится по инструкциям Python из Dockerfile и таблицам исключений. Циклические маршруты можно проходить повторно.",
             "", "<details><summary>Индекс файлов Git и синтаксических точек управления</summary>", "",
             "| Файл | Точки | Функции и вложенные области | Открыть в атласе |", "|---|---:|---:|---|"]
    live += [f"| [{path}]({repo}/blob/{sha}/{quote(path)}) | {sites} | {funcs} | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/{quote('source:'+path,safe='')}) |" for path,sites,funcs in inventory]
    live += [f"| {path} | Ошибка анализа | {cell(message)} |" for path,message in parse_errors]
    live += ["", "</details>", ""]
    if local_dir:
        live[2] = (f"Локальное дерево `{sha}`. [Изменённые ветви](branches.md). "
                   f"Последняя содержательная сверка сценариев — {reviewed[:7]}.")
        for profile in profiles:
            profile["link"] = "#guide"
        live = [re.sub(re.escape(f"{repo}/blob/{sha}/") + r"([^)]+)",
                       lambda m: "#map/" + quote("source:" + m[1], safe="") if m[1].endswith(".py")
                       else "#guide", line) for line in live]
    section = START+"\n"+"\n".join(live)+"\n"+END+"\n\n"
    doc = doc.replace("## Путь одного документа",section+"## Путь одного документа",1)
    scenarios = []
    scenario_section = doc.split("## Путь одного документа", 1)[1].split("## Профили и их развилки", 1)[0]
    for line in scenario_section.splitlines():
        if not re.match(r"^\| [A-Z]+-\d+ \|",line):
            continue
        ident, title, *details = [c.strip() for c in line.strip("|").split("|")]
        scenarios.append(dict(id=ident, stage=ident.split("-")[0], title=title,
                              detail=render("\n\n".join(details)), gap="пробел" in line.lower(),
                              decision="решение владельца" in line.lower()))
    stages = [dict(id=id, title=label, changed=id in impacted, files=[dict(name=f, url=url+f, changed=SRC+"/"+f in paths) for f in files])
              for id,label,*files in SECTIONS]
    if len({s["id"] for s in scenarios}) != len(scenarios):
        raise ValueError("Duplicate scenario ID")
    if not scenarios or any(s["stage"] not in {c["id"] for c in stages} for s in scenarios):
        raise ValueError("Check scenario-to-component mapping")
    if local_dir:
        for stage in stages:
            for file in stage["files"]:
                file["url"] = "#map/" + quote("source:" + SRC + "/" + file["name"], safe="")
    data = dict(profiles=profiles,scenarios=scenarios,stages=stages,sha=sha,reviewed=reviewed,local=bool(local_dir),
                repo=repo,changes=changes,endpoints=endpoints,branches=branches,diagrams=diagrams,modules=modules,sourceBase=url,
                controlFlow=packed,recordings=samples)
    payload=json.dumps(data,ensure_ascii=False).replace("<",r"\u003c").replace("&",r"\u0026")
    page=TEMPLATE.read_text(encoding="utf-8").replace("<!--FULL_MAP-->",render(doc)).replace("/*DATA*/",payload)
    if local_dir:
        page = page.replace("Конфигурация на GitHub ↗", "Конфигурация в справочнике")
    for name in ("route-view.html", "route-view.css", "route-view.js","player.html","player.css","player.js","code-view.js","examples.js"):
        page = page.replace(f"<!--{name}-->", TEMPLATE.with_name(name).read_text(encoding="utf-8"))
    if not local_dir and DOC.read_text(encoding="utf-8") != original:
        raise ValueError("Markdown changed during build; retry with the new contents")
    target = local_dir / DOC.name if local_dir else DOC
    save(target, doc)
    save(target.with_suffix(".html"), page)
    return sha


if __name__ == "__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--ref",default="HEAD")
    parser.add_argument("--local-dir", type=Path)
    args = parser.parse_args()
    build(args.ref, args.local_dir)
