# Интерактивный атлас OCR

Откройте [готовый HTML](../../docs/wiki/DOCUMENT_PROCESSING_SCENARIOS.html) в браузере. Карты, переходы и просмотр кода работают прямо из файла. Для просмотра достаточно скачать HTML. [Текстовая версия](../../docs/wiki/DOCUMENT_PROCESSING_SCENARIOS.md) доступна отдельно.

## Windows

Для автоматического обновления нужен обычный полный клон с веткой `origin/main`, Git for Windows, Python 3.11 и Node.js с npm в `PATH`. Версия Python соответствует образу в [Dockerfile](../../OCR-document-parser/Dockerfile). Лаунчер ищет `py -3.11`, затем `python` версии 3.11.

Откройте [OPEN_OCR_ATLAS.cmd](../../docs/wiki/OPEN_OCR_ATLAS.cmd). При первом запуске он создаст `tools/scenario_map/.venv`, установит Markdown и PyYAML через pip и зависимости для диаграмм через `npm ci`. Для установки нужен доступ к реестрам пакетов. Откроется браузер, а в консоли появится адрес на `127.0.0.1`. Закройте окно консоли или нажмите Ctrl+C, чтобы остановить сервер.

## Linux и ручной запуск

В полном клоне с Git, Python 3.11 (с модулями venv и pip) и Node.js с npm выполните из корня репозитория:

```sh
python3.11 -m venv tools/scenario_map/.venv
tools/scenario_map/.venv/bin/python -m pip install Markdown==3.8.2 PyYAML==6.0.3
npm --prefix tools/scenario_map ci --ignore-scripts --no-audit --no-fund
tools/scenario_map/.venv/bin/python tools/scenario_map/serve.py
```

На машине без графического интерфейса используйте `serve.py --no-browser`. Сервер выдаст локальный адрес. Пока сервер запущен, он сверяет `origin/main` с удалённым репозиторием каждые три минуты. При недоступной сети можно продолжать читать сохранённую версию.

Для разового обновления запустите из корня:

```sh
tools/scenario_map/.venv/bin/python tools/scenario_map/sync.py --fetch
```

На Windows укажите `tools\scenario_map\.venv\Scripts\python.exe`. Без `--fetch` сборка использует уже полученный `origin/main`. Она обновляет HTML и автоматически формируемый раздел Markdown в `docs/wiki`. Исходники и конфигурацию сборка читает из объектов Git. Для сравнения ей нужна история до коммита последней содержательной сверки, указанного в Markdown. Если используете поверхностный клон, загрузите историю с помощью `git fetch --unshallow origin`.

## Необязательный хук Git

Хук `reference-transaction` обновляет атлас при изменении `origin/main` из любой рабочей копии. Исполняемые файлы, окружение и обновляемая карта находятся в отдельном detached worktree внутри служебного каталога Git. Версию инструментов выбирает владелец клона при установке. Данные для карты читаются из нового `origin/main`.

Откройте проверенный коммит с инструментами атласа. Из корня репозитория выполните в sh или Git Bash:

```sh
(
  set -e
  if git config --get core.hooksPath >/dev/null; then
    echo 'Уже настроен core.hooksPath. Подключите хук атласа из действующего обработчика вручную.' >&2
    exit 1
  fi
  hooks=$(git rev-parse --path-format=absolute --git-path hooks)
  hook="$hooks/reference-transaction"
  mkdir -p "$hooks"
  if [ -e "$hook" ] || [ -L "$hook" ]; then
    echo 'reference-transaction уже существует. Подключите хук атласа вручную.' >&2
    exit 1
  fi
  common=$(git rev-parse --path-format=absolute --git-common-dir)
  install="$common/ocr-atlas-viewer"
  trusted=$(git rev-parse --verify 'HEAD^{commit}')
  git worktree add --detach "$install" "$trusted"
  (set -C; echo "$trusted" > "$common/ocr-atlas-viewer.sha")
  (set -C; tr -d '\r' < "$install/tools/scenario_map/reference-transaction" > "$hook")
  chmod +x "$hook"
  echo "Каталог атласа: $install"
)
```

В выведенном каталоге подготовьте зависимости. На Windows один раз запустите оттуда `docs/wiki/OPEN_OCR_ATLAS.cmd` и после открытия браузера закройте консоль. На Linux выполните там команды из раздела «Linux и ручной запуск». Хук использует локальные `.venv` и `node_modules` этой копии. Обновляемый HTML находится в её `docs/wiki/DOCUMENT_PROCESSING_SCENARIOS.html`. В обычном клоне по-прежнему можно открыть его собственный HTML или запустить лаунчер вручную.

Для отключения удалите установленную копию `reference-transaction` из каталога, который показывает `git rev-parse --git-path hooks`. Чтобы сменить версию инструментов, отключите хук, сохраните нужные результаты и удалите служебный worktree командой `git worktree remove` (после очистки его окружения и сохранения изменений), удалите `ocr-atlas-viewer.sha` из общего каталога Git и повторите установку с проверенного коммита.

## Записи тестовых прогонов

[Архив записей OCR для e31b362](recordings/examples-e31b3629afdce812cf8363c3e41a3b0f1fc8114a.json.gz) относится к [исходникам этой ревизии](https://github.com/suer-tech/OCR_document_reader/tree/e31b3629afdce812cf8363c3e41a3b0f1fc8114a). Проигрыватель показывает записи при точном совпадении SHA. Чтобы открыть историческую карту после обновления основной ветки, выполните в Git Bash или sh из корня полного клона:

```sh
atlas_commit=$(git log --diff-filter=A -1 --format=%H -- tools/scenario_map/recordings/examples-e31b3629afdce812cf8363c3e41a3b0f1fc8114a.json.gz)
git show "${atlas_commit}:docs/wiki/DOCUMENT_PROCESSING_SCENARIOS.html" > ocr-atlas-e31b362.html
```

Откройте сохранённый `ocr-atlas-e31b362.html` локально и выберите «Записи тестов». Для создания записей нового среза нужен отдельный Python 3.12 или новее с зависимостями `OCR-document-parser[dev]`. Сначала получите нужную ревизию, затем выполните под этим интерпретатором `python tools/scenario_map/record_examples.py --ref origin/main`. Команда запускает изолированный pytest по архиву Git и записывает прошедшие примеры в общий служебный каталог Git, в подкаталог `ocr-atlas`. Проверьте код выхода pytest, затем запустите `tools/scenario_map/.venv/bin/python tools/scenario_map/sync.py` (в Windows — `tools\scenario_map\.venv\Scripts\python.exe tools/scenario_map/sync.py`). Сборка подхватит запись для той же ревизии.
