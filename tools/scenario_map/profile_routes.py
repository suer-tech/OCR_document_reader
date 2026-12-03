"""Profile-specific decision diagrams for the scenario atlas."""

PASSPORT_PROFILES = {"passport_main", "passport_registration"}


def passport_direct_vision(profile):
    return profile["id"] in PASSPORT_PROFILES and profile["mode"] == "direct_vision"


def step_route(route, key, title, source, steps):
    nodes = "\n".join(f"s{i} step |" for i in range(len(steps)))
    edges = "\n".join(f"s{i-1} s{i}" for i in range(1, len(steps)))
    graph = route(key, title, source, nodes, edges)
    for i, label in enumerate(steps):
        graph["nodes"][f"s{i}"]["label"] = label
    return graph


def profile_routes(route, profiles):
    def graph(key, files, nodes, edges):
        return route(key, titles[key], files, nodes, edges)
    titles = {p["id"]: p["title"] for p in profiles}
    routes = []
    definitions = {
        "court_decision_ru": ("court", """
field decision | Метод поля?
regex step | Кандидат и цитата | regex
judge decision | JEV принял?
keep step | Сохранить кандидата
argon step | Выборочный Argon | select court
proof end | Проверить формат и опору | proof court | result
""", """
field regex | regex + JEV
field argon | direct LLM
regex judge | есть кандидат
regex argon | отсутствует
judge keep | да
judge argon retry | отказ / ошибка
keep proof
argon proof
"""),
        "rtk": ("agent extract", """
kind decision | Кто кредитор?
tax step | Налоговое требование
ordinary step | Обычный кредитор
fields step | Кредитор, сумма, основания
inn step | Сверка ИНН | agent tools
missing decision | Обязательные поля?
retry step | Запрос пустых полей | agent retry
done end | Поля требования | valid | result
""", """
kind tax | налоговый орган
kind ordinary | другой
tax fields
ordinary fields
fields inn
inn missing
missing retry retry | есть пропуски и бюджет
retry missing retry | проверить ответ
missing done | заполнено / лимит
"""),
        "rtk2": ("rtk2 post agent", """
head step | Шапка и номер дела
agent step | Извлечение по акту
dates decision | Заседание назначено?
date step | Дата из акта
none step | Пустая дата
fields decision | Остались пропуски?
again step | Адресный повтор | agent retry
end end | Нормализация результата | post rtk2 | result
""", """
head agent
agent dates
dates date | явно
dates none | нет основания
date fields
none fields
fields again retry | есть бюджет
again fields retry | перепроверить
fields end | готово / лимит
"""),
        "rtk3": ("r3jev", """
candidates step | Кандидаты и выдержки | r3regex
verify decision | Подтверждено JEV?
keep step | Принять значение
argon step | Уточнить в Argon
claims step | Разобрать требования | claims evidence
money decision | Сумма подтверждена?
again step | Уточнить сумму строки | claims r3jev
proof end | Валидация РТК-3 | r3valid requisites evidence | result
""", """
candidates verify
verify keep | да
verify argon | нет / нет кандидата
keep claims
argon claims
claims money
money proof | да
money again retry | требуется уточнение
again proof | сумма / нет опоры
"""),
        "bankruptcy_application": ("bank bankrules", """
src decision | Источник шапки? | run ocr
txt step | Текстовый слой
img step | Оригинал для vision
extract step | Реквизиты должника
fields decision | Обязательные пусты?
retry step | Только пропущенные поля
verify end | Проверка реквизитов | valid bankrules | result
""", """
src txt | читаемый текст
src img | скан / смешанный PDF
txt extract
img extract
extract fields
fields retry retry | нужен повтор
retry fields retry | до 3 повторов
fields verify | заполнено / исключение / лимит
"""),
        "procedure_completion": ("procedure", """
src step | Текст акта
llm step | Извлечение с цитатами
trans decision | Есть переход РД → РИ?
date decision | Указан срок?
calc step | Расчёт срока
term step | Срок из акта
release step | Условия освобождения
out end | Результат и причины сверки | valid procedure | result
""", """
src llm
llm trans
trans date | да
trans release | нет
date term | явно
date calc | расчёт применим
calc release
term release
release out
"""),
        "financial_manager_report": ("report", """
fmt decision | Формат отчёта? | run report
pages step | PDF / изображение
word step | DOC / DOCX / TXT | doc docx run
page decision | Страница прочитана?
trans step | Транскрипция страницы
tables step | Извлечение таблиц | report schema
sum decision | Сумма имеет опору?
retry step | Сверить ячейку строки
out end | Поля и доказательства | report valid | result
""", """
fmt pages | страницы
fmt word | текст / таблицы
pages page
page tables | есть текст
page trans | скан / пропуск
trans trans retry | сбой страницы · повтор
trans tables | текст / отметка о пропуске
word tables
tables sum
sum out | подтверждена
sum retry retry | сомнение
retry out | число / неизвестно
"""),
        "unknown": ("router run", """
source decision | Откуда тип unknown?
explicit step | Явный unknown
fallback step | Результат классификации
profile step | Профиль без предметных полей | extract router
service step | Служебные поля | run
out end | Качество и выдача | quality api | result
""", """
source explicit | передан в API
source fallback | тип не определён
explicit profile
fallback profile
profile service
service out
"""),
    }
    for key in ("passport_main", "passport_registration"):
        address = key == "passport_registration"
        definitions[key] = ("pass", """
src decision | Формат оригинала?
img step | Страницы / изображение
txt step | Текст документа | doc docx run
model step | Извлечь поля паспорта
resp decision | Ответ корректен?
err fail | Ошибка попытки | pass worker | execution
fields decision | Поля заполнены?
again step | Запрос пустых полей
out end | Результат профиля | pass valid | result
""" + ("postal step | Индекс по адресу | pass tools" if address else ""), """
src img | PDF / фото
src txt | DOC / DOCX / TXT
img model
txt model
model resp
resp err error | исходный ответ повреждён
resp fields | структура верна
fields again retry | пропуск и есть бюджет
again fields retry | обновить пустые
""" + ("fields postal | готово / лимит\npostal out" if address else "fields out | готово / лимит"))
    for profile in profiles:
        key = profile["id"]
        generic_passport = key in PASSPORT_PROFILES and not passport_direct_vision(profile)
        generic_legal = key in {"court_decision_ru", "rtk3"} and profile["mode"] != "regex_jev"
        if key == "bankruptcy_application" and profile["mode"] != "llm_header":
            routes.append(graph(key, "extract",
                                "mode step | Проверить режим извлечения заявления\n"
                                "invalid fail | ValueError до вызова модели | extract | failures",
                                "mode invalid error | режим отсутствует или отличается от llm_header"))
        elif key == "rtk3" and profile["mode"] == "evidence_components":
            routes.append(graph(key, "evidence", """
dispatch step | Передать текст обработчику компонентов РТК-3 | extract agent evidence
collect step | Извлечь факты и требования с цитатами
check decision | Нужен повтор недостающих или невалидных компонентов?
retry step | Запросить компоненты и принять совместимые дополнения
out end | Вернуть поля РТК-3
""", """
dispatch collect
collect check
check retry retry | есть пропуски и доступна попытка
retry check
check out | готово, достигнут лимит или получен терминальный отказ
"""))
        elif generic_passport or generic_legal:
            nodes = "agent step | Извлечь поля общим агентом | agent extract | agents\n"
            edges = "agent out"
            if key == "court_decision_ru":
                nodes += "proof step | Проверить формат и опору полей | proof\n"
                edges = "agent proof\nproof out"
            routes.append(graph(key, "extract agent", nodes + "out end | Результат извлечения", edges))
        elif key in definitions:
            routes.append(graph(key, *definitions[key]))
        else:
            # Newly added profiles immediately get their configured stages.
            steps = profile["steps"] or ["Профиль загружен"]
            routes.append(step_route(route, key, titles[key], "router engine", steps))
    return routes
