"""Join the worker's shared lifecycle to each profile's own extraction graph."""
def journey(route, schema, extract):
    key = schema["id"]
    graph = route("journey-"+key, schema["title"]+" · весь цикл", "run", """
entry decision | Способ загрузки? | api | intake
json step | Декодировать base64 | api
upload step | Прочитать multipart | api
valid decision | Запрос принят? | api check | intake
reject fail | Отказ при приёме | api
duplicate end | Уже есть запуск | api db
save step | Оригинал и queued | file db api
race decision | Конфликт ключа | db api
conflict fail | HTTP 409 | api
lost fail | Ошибка записи в БД | api db
queue step | Публикация в RabbitMQ | mq | delivery
local step | Локальный обработчик | mq run
localbusy fail | Запуск занят · PipelineRunBusy | lock run
localend end | Локальный запуск завершён | mq run
localerr fail | Ошибка локального запуска | run mq
worker decision | Блокировка run? | mq worker lock | execution
busy step | NACK и возврат | mq
state decision | Статус запуска? | run repo
already end | ACK готового run | mq
begin step | Статус processing | repo run
hint decision | Явный тип? | router run | routing
explicit step | Предварительный профиль | router run
reader step | Чтение по профилю | run ocr | reading
cached step | Восстановить TextVersion | run db
pdf decision | Текстовый слой PDF? | ocr
vision step | RouterAI OCR | vision ocr
tess step | Tesseract | ocr
office step | DOC, DOCX или TXT | doc docx ocr
ready step | Текст для профиля | run
generic step | Чтение для классификации | run ocr | reading
detect step | Определение типа | type router | routing
engine step | PipelineEngine | engine router
text step | Сохранение TextVersion | db run
validate step | Валидация полей | valid
quality step | Оценка качества | quality
commit step | Версия результата и done | run db
callback decision | Указан webhook? | run
post step | POST результата | run
log step | Записать ошибку callback | run
ack end | ACK доставки | mq
ackagain step | ACK из обработчика ошибки | mq
ackfail fail | Ошибка подтверждения | mq
read end | GET результата | api
exception step | Ошибка обработки | run | failures
errornotice decision | Webhook при сбое? | run | failures
failedpost step | POST pipeline_failed | run
disposition step | Выход из обработчика | worker run
budget decision | Повтор запуска? | worker | execution
failed fail | Терминальный отказ | worker run
""","""
entry json | JSON
entry upload | multipart
json valid
upload valid
valid save | новый
valid reject error | ошибка ввода
valid duplicate | повтор ключа
save queue
save race error | IntegrityError
race duplicate | есть победитель
race conflict error | запись отсутствует
save lost error | сбой БД
queue worker
queue local error | сбой брокера
local worker | прямой вызов
worker state | захвачена
worker localbusy error | локальный запуск занят
worker busy retry | занята
busy worker retry | повтор доставки
state begin | требует обработки
state already | done
state localend | локально · уже done
begin hint
hint explicit | тип передан
explicit reader
reader pdf | PDF
reader office | текстовый формат
pdf ready | извлечён текст
office ready
ready engine
engine text
validate quality
quality commit
commit callback
commit read | клиент читает результат
callback ack | нет
callback localend | локально · без webhook
callback post | да
post ack | вызов завершён
post localend | локально · вызов завершён
post log error | транспорт / таймаут
log ack | отказ записан
log localend | локально · отказ записан
ack ack retry | потеря соединения
ack ackagain error | потеря связи · лимит
ack ackagain error | другая ошибка ACK
ackagain ackagain retry | потеря связи
ackagain ackfail error | попытки исчерпаны
ackagain ackfail error | другая ошибка ACK
exception errornotice
errornotice failedpost | URL задан
errornotice disposition | без URL
failedpost disposition | вызов завершён
disposition budget | очередь
disposition localerr error | локально
budget queue retry | retrying · новая попытка
budget failed error | исчерпан бюджет
""")
    # Explicit-only profiles cannot be selected by the classifier.
    if not schema["explicit"]:
        graph["edges"].extend([["hint","generic","flow","тип отсутствует"],
                               ["generic","detect","flow",""],["detect","engine","flow","этот профиль"]])
    else:
        for node in ("generic","detect"):
            del graph["nodes"][node]
    if key != "bankruptcy_application":
        graph["edges"].extend([["reader","cached","flow","кэш применим"],["cached","ready","flow",""]])
    else:
        del graph["nodes"]["cached"]
    if key in {"passport_main","passport_registration","financial_manager_report"}:
        graph["nodes"]["original"] = dict(label="Передать исходные страницы", kind="step",
                                         files=graph["nodes"]["reader"]["files"], target="reading")
        # With an explicit profile PDF and image bypass separate text extraction.
        graph["edges"] = [e for e in graph["edges"] if "pdf" not in e[:2]]
        for n in ("pdf","vision","tess"):
            del graph["nodes"][n]
        graph["edges"].extend([["reader","original","flow","изображение / PDF"],["original","engine","flow",""]])
    else:
        graph["edges"].extend([["reader","vision","flow","изображение"],["pdf","vision","flow","нужен OCR"],
                               ["vision","ready","flow","есть текст"],["vision","tess","retry","сбой / пусто"],
                               ["tess","ready","flow","результат OCR"]])
        if key == "bankruptcy_application":
            graph["edges"] = [e for e in graph["edges"] if not ({"vision","tess"} & set(e[:2]))]
            del graph["nodes"]["vision"],graph["nodes"]["tess"]
            graph["edges"].extend([["pdf","engine","flow","скан · оригинал для шапки"],
                                   ["reader","engine","flow","изображение · прямой vision"]])
    graph["nodes"].update({"p_"+n:dict(props) for n,props in extract["nodes"].items()})
    graph["edges"].extend([["p_"+a,"p_"+b,kind,label] for a,b,kind,label in extract["edges"]])
    first = next(iter(extract["nodes"]))
    graph["edges"].append(["text","p_"+first,"flow",schema["id"]])
    parents = {a for a,*_ in extract["edges"]}
    for n, props in extract["nodes"].items():
        if n not in parents:
            error = props["kind"]=="fail"
            graph["edges"].append(["p_"+n,"exception" if error else "validate","error" if error else "flow",""])
    for node in ("reader","text","validate","commit","p_"+first):
        graph["edges"].append([node,"exception","error","исключение"])
    graph["edges"].append(["begin","failed","error","общий таймаут"])
    graph["edges"].append(["budget","failed","error","лимит LLM"])
    graph["edges"].extend([["failed","ack","flow","записан отказ"],["failed","localend","flow","локально · таймаут"]])
    graph["profile"] = key
    graph["nodes"]["confirmed"] = dict(label="Доставка подтверждена", kind="end",
                                       files=graph["nodes"]["ack"]["files"],target="delivery")
    graph["edges"].insert(0,["ack","confirmed","flow","ACK принят"])
    graph["edges"].append(["ackagain","confirmed","flow","ACK принят"])
    graph["finish"] = "confirmed"
    return graph
