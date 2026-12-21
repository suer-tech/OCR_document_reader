# Локальная карта ветвлений OCR

Запускай из корня рабочего дерева. Используй Python проекта с dev-зависимостями, Git, Node.js и зависимости из `npm ci --prefix tools/scenario_map`. Для HTML нужны Markdown и PyYAML. На Windows генератор использует существующее окружение `%LOCALAPPDATA%/OCRScenarioAtlas/venv` или Python запуска. Другой интерпретатор для HTML передай в `--atlas-python`. Для графа кода нужна версия Python из Dockerfile OCR.

## Во время правок

```powershell
$py = (Resolve-Path OCR-document-parser/.venv/Scripts/python.exe).Path
$base = git rev-parse HEAD
$state = Join-Path (git rev-parse --absolute-git-dir) 'ocr-atlas'
$runner = '.agents/skills/ocr-testing/scripts/run_tests.py'
& $py tools/scenario_map/local.py --base $base --watch
```

Запускай наблюдение в отдельном терминале на время правок. При работе над серией коммитов задай исходную базу задачи вместо текущего HEAD. Каждые три секунды наблюдатель проверяет изменения и после сохранения пересобирает локальный атлас. Серия быстрых сохранений объединяется. Остановка через Ctrl+C или удаление `$state/local/watch.pid`. Повторный запуск в тот же каталог заменяет наблюдателя. Наблюдатель обновляет карту. Кодинг-агент сопоставляет исходы с контрактом, пишет тесты и запускает проверку.

Для однократного обновления выполни ту же команду без `--watch`. При ошибке сборки исправь причину и повтори её. Дождись успешного завершения для текущей версии перед выбором тестов и итоговым запуском. Можно передать `--out` с отдельным каталогом артефактов и `--repo` с корнем другого рабочего дерева того же репозитория.

- В `$state/local` находятся HTML, Markdown, `branches.md` с изменениями и `branches.json` для проверки. Общая карта GitHub и индекс пользователя сохраняются. Рабочий снимок собирается поверх HEAD из файлов на диске, включая новые неигнорируемые файлы и удаления. Его идентификатор относится только к локальному срезу.
- В срез входят Python, YAML, JSON и TOML в `OCR-document-parser/src/ocr_platform`, `tests`, `admin_ops`, а также `pyproject.toml`. Граф использует текст из [карты сценариев](../../../../docs/wiki/DOCUMENT_PROCESSING_SCENARIOS.md). Вручную изменяй только содержательную часть вне блока `live-map`.
- Для Python в `src/ocr_platform` сравниваются исходящие переходы coverage.py. В `added` и `modified` координаты текущей версии, в `removed` координаты базы. Отрицательная цель означает выход из функции. Сдвиг строк сам по себе сохраняет соответствие. Сверяй diff вручную, включая код внутри прежней ветви, изменения YAML, обработчики исключений и удалённые исходы.

## Закрытие пробелов

Составь [сценарии](../SKILL.md#покажи-результат-наглядно) в `$state/scenarios.json`. Задай массив `$selectors` из точных путей или node ID. Используй отдельный каталог результатов для каждого прогона.

```powershell
$report = Join-Path $state ([guid]::NewGuid().ToString())
& $py $runner --branch-map "$state/local/branches.json" --scenarios "$state/scenarios.json" --coverage-dir $report @selectors
if ($LASTEXITCODE) { throw "Проверьте код возврата и отчёт $report" }
```

Runner сверяет файлы и версии Python и coverage.py до и после прогона. Для каждой добавленной и изменённой пары нужен явный сценарий с этой парой в `branches` и прошедший тест, выполнивший его целиком в фазе `call`. Случайное исполнение из другого теста, setup, пропуск, xfail и упавший тест не засчитываются. При зелёном pytest и пробеле код возврата равен 6. При ошибке pytest сохраняется его код. Устаревший снимок при запуске отклоняется с кодом 2.

Сверь `branch-report.json` с diff. Для каждой записи в `missing` или `incomplete` найди подходящий тест, проверь утверждения, допиши недостающие тесты и обнови сценарии. Проверь граничные значения и соседний исход. После правок пересобери карту и повтори проверки. Смысл проверок подтверждают автор и ревьюер.

## Перед ревью

Используй [снимок кандидата](../../ocr-code-review/references/candidate.md) и его точную базу. Подготовь координаты и селекторы для этого дерева. Выполняй проверку и сборку карты в одном Python проекта.

```powershell
$candidate = & $py .agents/skills/ocr-code-review/scripts/snapshot.py --base origin/main --materialize | ConvertFrom-Json
if ($LASTEXITCODE) { throw 'Не удалось получить снимок' }
$report = Join-Path $state ([guid]::NewGuid().ToString())
& $py tools/scenario_map/local.py --base $candidate.base --tree $candidate.tree --out "$report/atlas"
if ($LASTEXITCODE) { throw 'Не удалось собрать карту кандидата' }
& $py $runner --project-dir (Join-Path $candidate.directory OCR-document-parser) --branch-map "$report/atlas/branches.json" --scenarios "$state/scenarios.json" --coverage-dir "$report/tests" @selectors
if ($LASTEXITCODE) { throw "Проверьте код возврата и отчёт $report" }
```

Сохрани использованный файл сценариев рядом с отчётом. Передай артефакты только для совпадающих базы и дерева. После изменения кандидата повтори весь цикл. Атлас содержит локальные исходники, храни его вне коммита.
