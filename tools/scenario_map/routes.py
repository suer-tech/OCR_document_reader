"""Reviewed graph topology. Source paths and profile metadata resolve against the selected Git tree."""
import json
import os
import shutil
import subprocess
from pathlib import Path

HERE = Path(__file__).parent
FILES = {
    "api": "api/main.py", "check": "services/document_content_validation.py",
    "file": "storage/file_storage.py", "db": "storage/models.py", "repo": "storage/repository.py",
    "mq": "queueing/rabbitmq.py", "lock": "storage/pipeline_lock.py",
    "worker": "workers/pipeline_worker.py", "run": "orchestration/run_processor.py",
    "router": "orchestration/router.py", "conf": "config/pipelines/system/router.yaml",
    "type": "services/document_type_service.py", "ocr": "services/ocr_service.py",
    "vision": "services/router_ai_ocr_service.py", "doc": "services/doc_service.py",
    "docx": "services/docx_service.py", "engine": "orchestration/pipeline_engine.py",
    "extract": "services/document_intel_service.py", "valid": "services/validation_service.py",
    "quality": "services/quality_service.py", "llm": "services/llm_gateway.py",
    "tools": "services/agent_tools.py", "budget": "services/agent_limits.py",
    "retry": "services/field_retries.py", "agent": "services/extraction_agent.py",
    "court": "services/court_regex_jev.py", "regex": "services/court_regex_candidates.py",
    "select": "services/court_selective_llm.py", "proof": "services/court_field_provenance.py",
    "rtk2": "services/rtk2_contract.py", "post": "services/rtk2_postprocessing.py",
    "requisites": "services/rtk3_requisites.py", "claims": "services/rtk3_claims.py",
    "r3regex": "services/rtk3_regex_candidates.py", "r3jev": "services/rtk3_regex_jev.py",
    "evidence": "services/rtk3_evidence.py", "r3valid": "services/rtk3_validation.py",
    "pass": "services/passport_vision_service.py", "bank": "services/bankruptcy_application_llm.py",
    "bankrules": "services/bankruptcy_application.py", "procedure": "services/procedure_completion.py",
    "report": "services/financial_manager_report.py", "schema": "services/financial_manager_report_schema.py",
    "metrics": "observability/metrics.py", "trace": "observability/langfuse_tracing.py",
    "mlflow": "observability/mlflow_client.py",
}

def route(key, title, source, nodes, edges, ranks=()):
    """Node rows: id kind | display | source keys | optional drill-down. Edge rows: from to kind | label."""
    result = {"id": key, "title": title, "nodes": {}, "edges": [], "ranks": ranks}
    for line in nodes.strip().splitlines():
        ident_kind, label, *extra = [part.strip() for part in line.split("|")]
        ident, kind = ident_kind.split()
        if ident in result["nodes"]:
            raise ValueError(f"{key}: duplicate {ident}")
        files = extra[0] if extra and extra[0] else source
        result["nodes"][ident] = {"kind": kind, "label": label, "files": [FILES[k] for k in files.split()],
                                      "target": extra[1] if len(extra) > 1 else ""}
    for line in edges.strip().splitlines():
        endpoints, _, label = line.strip().partition("|")
        start, end, *style = endpoints.split()
        if start not in result["nodes"] or end not in result["nodes"]:
            raise ValueError(f"{key}: invalid edge {start} -> {end}")
        result["edges"].append([start, end, style[0] if style else "flow", label.strip()])
    return result

def common_routes():
    return [
        route("overview", "Весь маршрут", "run", """
in step | Приём файла | api check | intake
q step | Очередь | mq | delivery
w decision | Запуск свободен? | worker lock | execution
busy step | Вернуть в очередь | mq | delivery
fault decision | Повтор доступен? | worker | execution
failed fail | Завершить с ошибкой | worker run | failures
txt step | Чтение документа | ocr doc docx | reading
rt step | Выбор профиля | router conf | routing
ex step | Извлечение полей | engine extract | profiles
db step | Проверка и запись | valid db quality | result
out end | Результат API | api | result
cb end | Webhook | run | result
""", """
in q
q w
w txt | да
w busy retry | занят
busy q retry
txt rt
rt ex
ex db
ex fault error | сбой
fault q retry | следующая попытка
fault failed error | нет
db out | запрос клиента
db cb | указан URL
""", (("in","q","w"),("ex","rt","txt"),("db","out","cb"))),
        route("intake","Приём и дубли","api", """
json step | JSON · base64
upload step | Загрузка файла
key decision | Ключ уже есть?
prev end | Прежний run
valid decision | Файл валиден? | check api
reject fail | Отказ API
store step | Запись оригинала | file
tx step | Транзакция БД | api db
race decision | Конфликт ключа?
conflict fail | HTTP 409
pub end | Публикация | mq | delivery
""", """
json valid
upload valid
key prev | да
key store | новый
valid reject error | ошибка
valid key | принят
store tx
tx pub | commit
tx race error | IntegrityError
race prev | найден победитель
race conflict error | запись не найдена
"""),
        route("delivery","Доставка и ACK","mq", """
pub step | Публикация
queue step | RabbitMQ
local step | Локальный запуск | mq run
consumer step | Получение сообщения
handle decision | Итог обработчика | worker mq
ack step | Подтверждение ACK
again step | ACK в обработчике ошибки
redeliver step | NACK · requeue
record end | Подтверждено
lost fail | Ошибка ACK
""", """
pub queue | брокер доступен
pub local error | сбой публикации
queue consumer | prefetch 1
consumer handle
handle ack | завершён
handle again error | ошибка сообщения / обработки
handle redeliver retry | run занят
redeliver queue retry | та же попытка
ack ack retry | ошибка связи · до 3 попыток
ack record | принято
ack again error | ACK выбросил исключение
again again retry | ошибка связи · до 3 попыток
again record | принято
again lost error | исключение
"""),
        route("execution","Воркер и повторы","worker run", """
job step | Получен run | mq worker
lock decision | Блокировка свободна? | lock run
busy end | Вернуть в очередь | mq | delivery
done decision | Уже выполнен? | run
skip end | Завершить доставку | mq
process step | Обработка документа | run | reading
fault decision | Что произошло?
budget decision | Остались повторы?
retry step | Записать retrying
publish step | Опубликовать attempt + 1 | worker mq
prior step | ACK исходной доставки | mq | delivery
window fail | Новая попытка опубликована · старая может прийти повторно | mq | delivery
inline step | Сбой брокера · локальная попытка | mq run
inlineAck end | ACK исходной доставки | mq | delivery
inlineBusy end | NACK исходной доставки с requeue | mq | delivery
failed fail | Записать failed
ok end | Записать done | db run | result
""", """
job lock
lock busy retry | занято
lock done | захвачена
done skip | да
done process | нет
process ok | успех
process fault error | сбой
fault failed error | таймаут / лимит LLM
fault budget | другое исключение
budget failed error | исчерпаны
budget retry retry | можно повторить
retry publish
publish prior | новая доставка опубликована
prior job retry | ACK принят · далее показана новая доставка
publish window error | остановка до ACK
prior window error | подтверждение не установлено
publish inline error | ошибка публикации
inline inlineAck | возврат / обычное исключение
inline inlineBusy retry | PipelineRunBusy
"""),
        route("reading","Чтение и OCR","ocr run", """
start decision | Использовать TextVersion? | run db
cached end | Сохранённый текст | run db
fmt decision | Формат файла?
layer step | Текстовый слой PDF | ocr
decision decision | Текста достаточно?
mode decision | Прямой vision?
image step | Изображение
vision end | Оригинал для модели | run pass bank report
ocr step | RouterAI OCR | vision ocr
tess step | Tesseract | ocr
office step | DOC / DOCX | doc docx
plain step | Декодирование TXT
text end | Текст для профиля | run | routing
""", """
start cached | кэш применим
start fmt | требуется чтение
fmt layer | PDF
fmt office | Word
fmt plain | TXT
fmt image | фото
layer decision | ридеры профиля
decision text | да
decision mode | нет
image mode
mode vision | да
mode ocr | обычный OCR
ocr text | получен текст
ocr tess retry | пусто / ошибка
tess text | результат OCR
office text
plain text
"""),
        route("routing","Выбор профиля","router conf", """
type decision | Тип передан? | api run
classify step | Классификатор | type
score decision | Тип распознан? | type router
route decision | Маршрут совместим?
default end | unknown | router | unknown
load step | Загрузка YAML
engine step | PipelineEngine | engine
extract end | Профильное извлечение | extract run | profiles
""", """
type route | явно / hint
type classify | нет
classify score
score default error | ошибка / ниже порога
score route | принят
route default | нет соответствия
route load | да
default load
load engine
engine extract
"""),
        route("result","Качество и выдача","run", """
fields step | Извлечённые поля | extract
valid step | Валидация полей | valid
score decision | Схема качества? | quality run
general step | Общая оценка | quality
v2 step | Оценка РТК-3 v2 | quality
commit step | Версия + оценка + done | db run
observe step | Метрики и трассы | metrics trace mlflow
read end | GET статуса / результата | api | review
notify decision | Указан webhook?
post step | POST · 10 секунд
log end | Запись в журнал
stop end | Конец обработки
""", """
fields valid
valid score
score general | обычная
score v2 | РТК-3 v2
general commit
v2 commit
commit read | доступно клиенту
commit observe
observe notify
notify stop | нет
notify post | да
post log | статус HTTP
post log error | исключение
"""),
        route("review","Нужна ли ручная сверка?","valid", """
start step | Результат и замечания | valid quality
special decision | Есть профильная причина?
score decision | Оценка ≥ 0,75?
yes end | Нужна сверка
no end | Сверка не требуется
emit step | Флаг и причина | api run
""", """
start special
special yes | да
special score | нет
score yes | ниже / отсутствует
score no | да
yes emit
no emit
"""),
        route("failures","Сбой и уведомление","run", """
exc step | Исключение обработки
db decision | Удалось записать failed? | db repo run
cb decision | Указан webhook?
post step | POST pipeline_failed
worker step | Решение воркера | worker | execution
write decision | Запись состояния в БД | db worker
publish end | Следующая попытка | mq | delivery
done end | Терминальный отказ
err fail | Ошибка дошла до consumer | mq | delivery
""", """
exc db
db cb | да
db worker error | ошибка записи
cb post | да
cb worker | нет
post worker | после вызова
worker write | повтор / отказ
write publish retry | retrying
write done | failed
write err error | запись сорвалась
"""),
        route("agents","Агент и инструменты","budget agent", """
start step | Вызов агента | agent llm
action decision | Нужен инструмент?
budget decision | Есть бюджет вызовов?
tool step | Выполнить инструмент | tools budget
final decision | Есть данные для ответа?
last step | Ответ без инструментов
err fail | UsageLimitExceeded | budget worker | execution
out end | Результат извлечения | agent
""", """
start action
action out | ответ готов
action budget | запрошен инструмент
budget tool | да
tool action retry | результат в контекст
budget final | предел
final last | есть опора
final err error | нет опоры
last out | корректный ответ
last err error | лимит нарушен
"""),
    ]


def build_diagrams(profiles, tree, changed, prefix, modules):
    from profile_routes import profile_routes, step_route

    routes = common_routes()
    families = {"court": "Судебные акты", "claims": "Требования", "identity": "Паспорт", "other": "Другие документы"}
    by_profile = {"court_decision_ru": "court", "procedure_completion": "court", "rtk": "claims",
                  "rtk2": "claims", "rtk3": "claims", "passport_main": "identity", "passport_registration": "identity"}
    nodes = ["pick decision | Профиль документа?"]
    edges = []
    for family, label in families.items():
        members = [p for p in profiles if by_profile.get(p["id"], "other") == family]
        if members:
            nodes.append(f"{family} step | {label}")
            edges.append(f"pick {family}")
        for p in members:
            uid = "p" + str(profiles.index(p))
            nodes.append(f"{uid} end |")
            edges.append(f"{family} {uid}")
    selection = route("profiles", "Профили извлечения", "router", "\n".join(nodes), "\n".join(edges))
    for i, profile in enumerate(profiles):
        selection["nodes"][f"p{i}"].update(label=profile["id"], target=profile["id"])
    routes.append(selection)
    extraction = profile_routes(route, profiles)
    routes.extend(extraction)
    from journeys import journey
    for profile, graph in zip(profiles, extraction, strict=True):
        assert profile["id"] == graph["id"]
        full = journey(route, profile, graph)
        routes.append(full)
        steps = profile["steps"]
        if steps:
            plan_id = "plan-"+profile["id"]
            plan = step_route(route, plan_id, "Шаги PipelineEngine · "+profile["title"], "engine", steps)
            for step in plan["nodes"].values():
                step["files"].append("config/pipelines/profiles/"+profile["id"]+".yaml")
            full["nodes"]["engine"]["target"] = plan_id
            routes.append(plan)
    ids = {r["id"] for r in routes}
    for r in routes:
        for node in r["nodes"].values():
            if node["target"] and node["target"] not in ids | {"profiles"}:
                raise ValueError(f"Unknown route: {node['target']}")
            node["changed"] = any(prefix + "/" + f in changed for f in node["files"])
            node["missing"] = [f for f in node["files"] if f not in tree]
    node_exe = shutil.which("node") or str(Path(os.getenv("ProgramFiles", "")) / "nodejs/node.exe")
    rendered = routes + modules
    layout = subprocess.run([node_exe, str(HERE / "layout.cjs")],
                            input=json.dumps(rendered).encode(), stdout=subprocess.PIPE,
                            timeout=45, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    for r, svg in zip(rendered, json.loads(layout.stdout), strict=True):
        r["svg"] = svg
    return routes


def markdown_routes(routes):
    from html import escape

    lines = ["", "### Диаграммы маршрутов", ""]
    for r in routes:
        title = " ".join(r["title"].splitlines())
        lines += ["<details>", f"<summary>{escape(title)}</summary>", "", "```mermaid", "flowchart TD"]
        for key, n in r["nodes"].items():
            label = " ".join(n["label"].splitlines()).replace('"', "#quot;")
            opening, closing = {"decision": ("{", "}"), "end": ("([", "])")}.get(n["kind"], ("[", "]"))
            lines.append(f'  n_{key}{opening}"{label}"{closing}')
        for a,b,kind,label in r["edges"]:
            arrow = "-.->" if kind == "retry" else "-->"
            label = " ".join(label.splitlines()).replace('"', "#quot;")
            tag = f'|"{label}"|' if label else ""
            lines.append(f"  n_{a} {arrow}{tag} n_{b}")
        lines += ["```", "", "</details>", ""]
    return lines
