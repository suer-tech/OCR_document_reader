# Карта сценариев обработки документа

[Интерактивная HTML-карта](DOCUMENT_PROCESSING_SCENARIOS.html) открывается офлайн. На этом компьютере Git-хук обновляет файлы после изменения `origin/main`. Задание Windows `OCR-Atlas-GitHub-Sync` получает новые коммиты каждые три минуты в сеансе пользователя. Открытая файловая вкладка показывает новую версию после перезагрузки. Для обновления вкладки автоматически используйте [OPEN_OCR_ATLAS.cmd](OPEN_OCR_ATLAS.cmd). При недоступной сети остаётся последний сохранённый результат.

Для разработки, регрессионных тестов и ревью OCR. Срез на 3 декабря 2026 года по [GitHub main, e31b362](https://github.com/suer-tech/OCR_document_reader/tree/e31b3629afdce812cf8363c3e41a3b0f1fc8114a). Ключ сценария можно использовать в описании изменения и отчёте о тестировании. Ссылки на реализацию и тесты закреплены за этим коммитом.

**Как читать карту.** В колонке «Поведение» описана реализация данного среза. «Проверить» задаёт наблюдаемые условия приёмки. Пометка **пробел** означает, что для всего перехода в этой работе не подтверждён тест с указанными наблюдениями. **Решение владельца** означает, что поведение видно в коде, но его пригодность как постоянного контракта требует решения. Прошедшие тесты и границы их изоляции перечислены в конце.

### Диагностика результата для всех профилей

- При проверке ответа агента и структурированного ответа шлюза событие `schema_check` отдельно отмечает отклонённые поля, в том числе при частичном принятии. Три разных документа с ошибкой в одном поле одной схемы, профиля, модели и этапа за 15 минут дают сводку админ-бота. Повторные вызовы не увеличивают число документов. Обычные уведомления о конкретных случаях продолжают работать независимо. Подробности в [описании мониторинга](../../OCR-document-parser/admin_ops/README.md#серии-нарушений-схемы).

- После фиксации результата воркер сохраняет в снимке committed логический human_review_required и один раз пишет pipeline_result. При ошибке фиксации и повторной доставке завершённого запуска нового итога нет. Статус события совпадает с validation_status. В нём есть количества полей, ошибок и предупреждений, оценки, флаг сверки и безопасный код причины. Свободный текст заменяется на validation_message. Отдельная сводка result_summary по-прежнему обслуживает уведомления об инцидентах модели.
- Для field_fill_rate в Prometheus, Langfuse, MLflow и исторической выгрузке берутся поля YAML без processing_started_at, kad_publication_date и _raw_text. Для rtk3_combined используются только шесть полей прежней схемы. Отсутствующий ключ остаётся в знаменателе. False и 0 заполнены, пробельные строки и контейнеры без значений пусты. Без полей доля равна нулю. Историческая выгрузка сохраняет записанные оценки качества и пропускает снятые профили.
- Общая семантическая оценка равна этой доле. РТК-3 текущего формата и отчёт управляющего учитывают обязательные значения без замечания. Завершение процедуры использует среднюю уверенность по обязательным полям. MLflow и Langfuse получают решение воркера, включая сверку при оценке от 0,75.
- Для записей в формате объекта GET выполняет те же проверки сохранённых полей, что и вебхук, по текущей конфигурации. У старых строк JSON остаются профильные проверки без общей проверки полноты. После проверки наличия JEV пустое обязательное значение получает jev_field_requires_review вместо локальной ошибки этого поля. При нескольких замечаниях порядок выбора причины описан в API.
- При активной трассировке фильтр заменяет свободные сообщения агента категорией операции и этапом из фиксированных списков. Для неизвестных сообщений категорию задаёт уровень журнала. Текст сообщения не передаётся.

### Локальные изменения после сверки 22 декабря

Подробности по полям и границам проверки собраны в [реестре расхождений](LLM_VALIDATOR_MISMATCHES.md). Изменения относятся к рабочей копии без графа дополнительных вопросов РТК-3.

- РТК сопоставляет денежные компоненты с просительной частью. Ссылки на статьи закона и нулевой расход не меняют сумму. Внутреннее расхождение подытогов по соглашениям требует проверки.
- РТК различает общий итог заявления, подытоги очередей и их расшифровку. При полной разбивке подытог сверяется с деталями и не складывается с ними повторно. При явно неполной разбивке подтверждённый итог остаётся в БД, GET и вебхуке, а сумма частей и расхождение передаются на ручную сверку. При конкурирующих общих итогах или неверной цитате подмена суммы запрещена.
- РТК-2 получает основной номер из шапки с учётом вставки FORMTEXT перед годом. При отсутствии однозначного номера выполняется отдельный запрос. Имя заявителя сверяется с цитатой о требовании с учётом Е/Ё, падежа слова «банк», формы организации и реквизитов инспекции. Сначала завершается сверка кредитора, затем проверяется дата его обращения. Для текущего требования приоритет у явной даты подачи или отправки кредитором. При её отсутствии подходит дата поступления в суд. Регистрация и обработка сами по себе не подходят. Обозначение «кредитор» или «заявитель» можно связать с именем по цитате с «далее».
- РТК-2 учитывает право участников представить отзыв на текущее требование, в том числе общее разрешение и установленный срок. Если указаны только возражения или отзывы на возражения, поле `review_required` равно `false`. Общий срок возражений по-прежнему учитывается в `hearing_date`.
- РТК-2 проверяет контрольную дату текущего требования по [контракту](../../OCR-document-parser/docs/RTK2_REVIEW_CONTRACT.txt). Приоритет у назначенного рассмотрения, далее у предельной даты, даты «после», общего срока возражений и срока отзыва должника или управляющего. Если цитата на указанной странице прямо связывает предельный срок рассмотрения заявления с датой, уточнение порядка производства перед датой не вызывает запрос JEV по этому полю. Независимые основания ручной сверки сохраняются. Для PDF с текстовым слоем сохраняются границы страниц. Резервный запрос отдельного поля использует тот же список событий и приоритеты. Разные даты лучшего уровня или сбой резервного извлечения требуют сверки. Отказ по цитате или хронологии передаётся JEV только по спорному полю. После отказа либо двух сбоев значение сохраняется для ручной сверки.
- Во всех профилях, если поле допускает JSON `null`, пустая строка и строка `"null"` без учёта регистра и краевых пробелов означают отсутствие значения ещё до проверки типа и цитаты. Для применимого обязательного поля JEV проверяет наличие сведений отдельно. Только `present` разрешает один повтор. Если поле осталось пустым, GET и вебхук требуют ручной сверки. Текст документа, объяснения, ноль и `false` сохраняются. Для строгого признака расчётной даты суда строки `"true"`, `"false"` и числа по-прежнему недопустимы.
- РТК-2 до проверки полей считает пустую строку и строку `"null"` отсутствием контрольной даты, если нет кандидатов и явного назначения. Такие ответы сами по себе не вызывают JEV и ручную сверку. Явно назначенная дата и независимые ошибки других полей по-прежнему проверяются.
- РТК-2 извлекает тип действующей процедуры банкротства (`procedure_type`), когда его можно установить. Пустое значение допустимо и само по себе не вызывает проверку наличия через JEV, повторное извлечение или ручную сверку.
- РТК-2 сохраняет в `financial_manager_full_name` полное ФИО действующего управляющего, а при наличии только фамилии с инициалами сохраняет их одной строкой без расшифровки. При спорной принадлежности сокращённого имени проверяется только это поле через JEV. Отсутствие управляющего допустимо.
- РТК-3 сохраняет общий итог при подтверждённой стоимости требования без разбивки по договорам. Отдельно присуждённую пошлину не распределяет по строкам. При отсутствии напечатанного итога допустим расчёт по подтверждённому перечню составляющих.
- В общем перечне РТК-3 учитывается эмиссионный контракт, в том числе написание «эмиссионному контакту». Для каждой строки проверяется свой номер из цитаты. Если общий итог подтверждён, запросы о распределении основного долга, санкций и пошлины по строкам не выполняются.
- В РТК-3 поле claims[].contract в ответе модели содержит исходное наименование, номер, дату и цитату. Для общего наименования проверяется также decision_quote. Сопоставление идёт по номерам в обе стороны. При расхождении JEV получает только спорное обязательство и текст акта. В одном запросе проверяются включение требования и, при наличии напечатанного итога, его охват. После подтверждения пропущенной строки LLM возвращает её реквизиты без денежных полей. При неопределённости запрашивается цитата распоряжения. После двух недоступных ответов JEV сохраняются исходные данные для сверки.
- amount_allocation и amount_allocation_quote задают распределение долга внутри обработки. При shared подтверждённый итог сохраняется один раз, денежные поля строк пусты. При individual сверяются суммы всех строк. В исходной и уточнённой денежной цитате среди номеров договоров из распоряжения и строк требований должен встретиться только номер своего договора и ровно один раз. Номер платёжного поручения сам по себе не мешает привязке. Все компоненты и указанный итог должны подтверждаться этой цитатой. При partial сохраняются явно отнесённые суммы без распределения остатка. Если цитаты нет, тип неизвестен, заполнение ему противоречит или обязательство находится за пределами итога, два вопроса JEV проверяют общую и индивидуальные части. При подтверждённой разбивке запрашиваются суммы только по недостающим номерам. Неопределённость не запускает массовое дозаполнение.
- Для сверки спорных номеров РТК-3 применяется лимит MAX_DECISIONS (8 спорных номеров, без ограничения числа совпавших). После двух неудачных попыток получить ответ JEV по одному номеру проверка следующих спорных номеров прекращается. Оставшиеся расхождения сохраняются для сверки. При принятии строки или суммы от другой модели источник claims становится merged_evidence. Когда основная модель заявила полную разбивку, часть сумм подтверждена, а JEV отрицает остальные, подтверждённые суммы сохраняются с замечанием о противоречии.
- Отдельное распоряжение о пошлине по статье 137 не увеличивает общий долг. Расход внутри перечня «из которых» можно восстановить по тексту, когда известен итог, совпадают все остальные составляющие и арифметика, а в решении нет других сумм или признаков пошлины за текущий спор. Прочие сомнения проверяются независимо.
- Когда нужно уточнить более шести денежных полей РТК-3, модель получает схему списка ответов. Ключ содержит номер строки и имя поля. Ответы сопоставляются по ключам с проверкой исходного типа каждого поля. Неизвестные и повторяющиеся ключи игнорируются. Число запросов от этого не увеличивается.
- В РТК-3 код суммирует явные составляющие долга. Расчёт по остатку возможен только без таких составляющих, когда подтверждены итог строки, охват, санкции и текущая пошлина. Цитата из одного числа при пропущенных слагаемых требует уточнения. Неполные вычеты, конфликт или неподтверждённая сумма не разрешают вычислять долг.
- При проверке вычетов РТК-3 учитываются только удовлетворённые требования. Отказ во взыскании пеней или прямое указание на их отсутствие не меняют признанный долг. Цитата, оборванная перед разбивкой суммы или внутри неё, не подтверждает нулевые вычеты. Повтор всей суммы как основного долга в полной цитате не требует уточнения.
- Название компонента до или после суммы проверяется в самом акте. Из непосредственно названного основного долга не вычитаются пени. Пропущенные в ответе суммы санкций, комиссий или текущей пошлины в пределах этой очереди и договора нельзя принять за нулевые вычеты даже при полной цитате итога.
- Если цитата решения содержит также предыдущую строку, при проверке вычетов используется подтверждённая разбивка своего требования с итогом и всеми его компонентами.
- При спорном итоге или вычете РТК-3 ждёт решения JEV по каждому спорному полю. При отказе или двух неудачных попытках сохраняет предложение для сверки без расчёта зависимых сумм. Если сумма пошлины известна и её начислили сверх долга, спор о её цитате блокирует только итог с пошлиной. В конструкции «из них для удовлетворения во вторую очередь» итог до перечня не относится к первой очереди списка.
- В регистрации паспорта индекс определяет сервис. При оценке заполнения учитываются поля профиля. В заявлении о банкротстве отдельно проверяются реквизиты паспорта, дата и адрес по цитате шапки.
- В судебных актах явный срок отчёта имеет приоритет над расчётом. В завершении процедуры сохраняется дословный фрагмент для проверки спорного поля. В отчёте управляющего реквизиты и суммы сверяются в контексте подписи и ячейки.

<!-- live-map:start -->
## Актуальная конфигурация

Источник — [GitHub e26672d](https://github.com/suer-tech/OCR_document_reader/tree/e26672d21e00a31fdc76b0e73257d40a9d5e0c91). Последняя содержательная сверка сценариев — [e31b362](https://github.com/suer-tech/OCR_document_reader/tree/e31b3629afdce812cf8363c3e41a3b0f1fc8114a).

| Профиль | Маршрут | Режим | Обязательные / остальные поля | Модели | Шаги YAML |
|---|---|---|---|---|---|
| [bankruptcy_application](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/config/pipelines/profiles/bankruptcy_application.yaml) | bankruptcy_application | llm_header | passport_series, passport_number, last_name, first_name, gender, birth_date, birth_place, issue_date, department_code, issued_by, registration_address / patronymic, post_index, region, city, street | llm_extraction: google/gemini-4-argon, verification: typesafe/jev-1.14 | store_original → detect_document_type → extract_entities → validate_entities → compute_quality → route_to_human_review |
| [court_decision_ru](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/config/pipelines/profiles/court_decision_ru.yaml) | court_decision | regex_jev | debtor_full_name, debtor_gender, debtor_birth_place, debtor_birth_date, debtor_snils, debtor_registration_address, debtor_inn, case_number, judge_full_name, court_name, decision_date, document_basis / financial_manager_full_name, resolutive_part_date, procedure_type, procedure_end_date, procedure_end_date_is_calculated, application_acceptance_date, next_session_date, next_session_time, court_hearing_address, procedure_duration_months, procedure_end_date_source, early_report_required, early_report_deadline, motivating_part, resolutive_part | ocr: google/gemini-3.5-flash-lite, llm_extraction: google/gemini-4-argon, verification: typesafe/jev-1.14 | store_original → detect_document_type → extract_entities → validate_entities → compute_quality → route_to_human_review |
| [financial_manager_report](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/config/pipelines/profiles/financial_manager_report.yaml) | financial_manager_report | llm_report_pdf · явный выбор | case_number, debtor_full_name, procedure_type, report_date, property_inventory, property_sales, creditor_register, current_payments, report_text_complete / debtor_inn, inventory_date | verification: typesafe/jev-1.14, llm_extraction: google/gemini-4-argon | store_original → detect_document_type → extract_entities → validate_entities → compute_quality → route_to_human_review |
| [passport_main](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/config/pipelines/profiles/passport_main.yaml) | passport_main | direct_vision | passport_series, passport_number, last_name, first_name, gender, birth_date, birth_place, issue_date, department_code, issued_by / patronymic | verification: typesafe/jev-1.14, llm_extraction: google/gemini-3-flash-preview | store_original → detect_document_type → extract_entities → validate_entities → compute_quality → route_to_human_review |
| [passport_registration](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/config/pipelines/profiles/passport_registration.yaml) | passport_registration | direct_vision | registration_address / post_index, region, city, street | verification: typesafe/jev-1.14, llm_extraction: google/gemini-3-flash-preview | store_original → detect_document_type → extract_entities → validate_entities → compute_quality → route_to_human_review |
| [procedure_completion](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/config/pipelines/profiles/procedure_completion.yaml) | procedure_completion | llm_evidence · явный выбор | document_is_completion_act, document_type, case_number, judicial_act_date, completion_result, resolutive_part_text / document_title, case_number_raw, court_name, judge_name, resolutive_part_date, debtor_full_name, debtor_aliases, debtor_inn, debtor_snils, financial_manager_full_name, completed_procedure_type, next_procedure_type, debt_release_status, debt_release_text, debt_release_reason_text, excluded_creditors, secured_creditor_settlement_approved, secured_creditor_settlement_text, new_procedure_start_date, new_procedure_end_date, new_procedure_end_date_is_calculated, next_session_date, next_session_time, next_session_address, intermediate_report_required, intermediate_report_deadline | verification: typesafe/jev-1.14, llm_extraction: google/gemini-4-argon | store_original → detect_document_type → extract_entities → validate_entities → compute_quality → route_to_human_review |
| [rtk](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/config/pipelines/profiles/rtk.yaml) | rtk | общий обработчик | creditor, claims_amount, grounds, case_number / creditor_inn | verification: typesafe/jev-1.14, ocr: google/gemini-3.5-flash-lite, llm_extraction: google/gemini-4-argon | store_original → detect_document_type → extract_entities → validate_entities → compute_quality → route_to_human_review |
| [rtk2](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/config/pipelines/profiles/rtk2.yaml) | rtk2 | общий обработчик | case_number, creditor_name, creditor_application_date, decision_date, debtor_full_name, review_required / procedure_type, financial_manager_full_name, hearing_date | ocr: google/gemini-3.5-flash-lite, llm_extraction: google/gemini-4-argon, verification: typesafe/jev-1.14 | store_original → detect_document_type → extract_entities → validate_entities → compute_quality → route_to_human_review |
| [rtk3](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/config/pipelines/profiles/rtk3.yaml) | rtk3 | regex_jev | document_case_number, case_number, debtor_inn, creditor_inn, inclusion_date, creditor, total_claimed_amount, claims / kad_publication_date, grounds_ocr, pledge_resolution, grounds, secured_by_pledge | ocr: google/gemini-3.5-flash-lite, llm_extraction: google/gemini-4-argon, verification: typesafe/jev-1.14 | store_original → detect_document_type → extract_entities → validate_entities → compute_quality → route_to_human_review |
| [unknown](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/config/pipelines/profiles/unknown.yaml) | unknown | общий обработчик |  /  | ocr: google/gemini-2.5-flash | store_original → compute_quality → route_to_human_review |

HTTP-маршруты в api/main.py: GET /metrics, GET /health, POST /documents/ingest, POST /documents/upload, GET /pipeline-runs/{pipeline_run_id}, GET /documents/{document_id}/result, POST /mlflow/backfill.

Изменения после содержательной сверки. Уточните затронутые сценарии и повторите их тесты.

- `M OCR-document-parser/admin_ops/README.md`
- `M OCR-document-parser/admin_ops/alerts.py`
- `M OCR-document-parser/admin_ops/bot.py`
- `M OCR-document-parser/admin_ops/daily_summary.py`
- `M OCR-document-parser/admin_ops/deploy_vps.sh`
- `A OCR-document-parser/admin_ops/incident_text.py`
- `A OCR-document-parser/admin_ops/model_http200_events.sql`
- `A OCR-document-parser/admin_ops/quality_monitor.py`
- `A OCR-document-parser/admin_ops/quality_signals.sql`
- `A OCR-document-parser/admin_ops/quality_view.py`
- `A OCR-document-parser/admin_ops/review_store.py`
- `M OCR-document-parser/admin_ops/stats.py`
- `A OCR-document-parser/admin_ops/tesseract_alerts.py`
- `A OCR-document-parser/admin_ops/tesseract_events.sql`
- `A OCR-document-parser/admin_ops/tests/test_alert_run_tags.py`
- `A OCR-document-parser/admin_ops/tests/test_quality.py`
- `A OCR-document-parser/admin_ops/tests/test_review_store.py`
- `M OCR-document-parser/admin_ops/tests/test_telegram_proxy.py`
- `A OCR-document-parser/admin_ops/tests/test_trace_summary.py`
- `M OCR-document-parser/src/ocr_platform/api/main.py`
- `M OCR-document-parser/src/ocr_platform/api/schemas.py`
- `M OCR-document-parser/src/ocr_platform/config/financial_manager_report_profile.py`
- `M OCR-document-parser/src/ocr_platform/config/pipelines/profiles/bankruptcy_application.yaml`
- `M OCR-document-parser/src/ocr_platform/config/pipelines/profiles/court_decision_ru.yaml`
- `M OCR-document-parser/src/ocr_platform/config/pipelines/profiles/financial_manager_report.yaml`
- `M OCR-document-parser/src/ocr_platform/config/pipelines/profiles/passport_main.yaml`
- `M OCR-document-parser/src/ocr_platform/config/pipelines/profiles/passport_registration.yaml`
- `M OCR-document-parser/src/ocr_platform/config/pipelines/profiles/procedure_completion.yaml`
- `M OCR-document-parser/src/ocr_platform/config/pipelines/profiles/rtk.yaml`
- `M OCR-document-parser/src/ocr_platform/config/pipelines/profiles/rtk2.yaml`
- `M OCR-document-parser/src/ocr_platform/config/pipelines/profiles/rtk3.yaml`
- `M OCR-document-parser/src/ocr_platform/config/pipelines/schemas/rtk/ClaimsAmountResult.json`
- `M OCR-document-parser/src/ocr_platform/config/pipelines/schemas/rtk/RtkCombinedResult.json`
- `A OCR-document-parser/src/ocr_platform/config/pipelines/schemas/rtk/RtkTaxCombinedResult.json`
- `M OCR-document-parser/src/ocr_platform/config/pipelines/schemas/rtk/TaxCreditorHeaderResult.json`
- `M OCR-document-parser/src/ocr_platform/config/pipelines/schemas/rtk2/Rtk2Result.json`
- `M OCR-document-parser/src/ocr_platform/config/pipelines/system/router.yaml`
- `M OCR-document-parser/src/ocr_platform/config/settings.py`
- `M OCR-document-parser/src/ocr_platform/observability/langfuse_tracing.py`
- `M OCR-document-parser/src/ocr_platform/observability/logging.py`
- `M OCR-document-parser/src/ocr_platform/observability/metrics.py`
- `M OCR-document-parser/src/ocr_platform/observability/mlflow_client.py`
- `A OCR-document-parser/src/ocr_platform/observability/quality_signals.py`
- `A OCR-document-parser/src/ocr_platform/observability/timeline.py`
- `A OCR-document-parser/src/ocr_platform/observability/trace_http.py`
- `M OCR-document-parser/src/ocr_platform/orchestration/mlflow_backfill.py`
- `M OCR-document-parser/src/ocr_platform/orchestration/router.py`
- `M OCR-document-parser/src/ocr_platform/orchestration/run_processor.py`
- `M OCR-document-parser/src/ocr_platform/queueing/rabbitmq.py`
- `M OCR-document-parser/src/ocr_platform/services/agent_limits.py`
- `M OCR-document-parser/src/ocr_platform/services/agent_tools.py`
- `A OCR-document-parser/src/ocr_platform/services/ambiguity_jev.py`
- `A OCR-document-parser/src/ocr_platform/services/ambiguity_questions.py`
- `M OCR-document-parser/src/ocr_platform/services/bankruptcy_application.py`
- `A OCR-document-parser/src/ocr_platform/services/bankruptcy_application_jev.py`
- `M OCR-document-parser/src/ocr_platform/services/bankruptcy_application_llm.py`
- `A OCR-document-parser/src/ocr_platform/services/case_lookup.py`
- `M OCR-document-parser/src/ocr_platform/services/court_case_number_format.py`
- `M OCR-document-parser/src/ocr_platform/services/court_decision_additional.py`
- `M OCR-document-parser/src/ocr_platform/services/court_regex_candidates.py`
- `M OCR-document-parser/src/ocr_platform/services/court_regex_early_report_required.py`
- `M OCR-document-parser/src/ocr_platform/services/court_regex_jev.py`
- `M OCR-document-parser/src/ocr_platform/services/court_regex_report_deadline.py`
- `M OCR-document-parser/src/ocr_platform/services/court_regex_resolutive_part_date.py`
- `M OCR-document-parser/src/ocr_platform/services/court_report_validation.py`
- `M OCR-document-parser/src/ocr_platform/services/court_selective_llm.py`
- `M OCR-document-parser/src/ocr_platform/services/document_intel_service.py`
- `M OCR-document-parser/src/ocr_platform/services/document_type_service.py`
- `M OCR-document-parser/src/ocr_platform/services/docx_service.py`
- `M OCR-document-parser/src/ocr_platform/services/extraction_agent.py`
- `M OCR-document-parser/src/ocr_platform/services/field_retries.py`
- `A OCR-document-parser/src/ocr_platform/services/field_review.py`
- `M OCR-document-parser/src/ocr_platform/services/financial_manager_report.py`
- `M OCR-document-parser/src/ocr_platform/services/financial_manager_report_prompts.py`
- `M OCR-document-parser/src/ocr_platform/services/financial_manager_report_schema.py`
- `M OCR-document-parser/src/ocr_platform/services/llm_gateway.py`
- `A OCR-document-parser/src/ocr_platform/services/model_json.py`
- `M OCR-document-parser/src/ocr_platform/services/ocr_service.py`
- `M OCR-document-parser/src/ocr_platform/services/passport_vision_service.py`
- `M OCR-document-parser/src/ocr_platform/services/procedure_completion.py`
- `M OCR-document-parser/src/ocr_platform/services/quality_service.py`
- `M OCR-document-parser/src/ocr_platform/services/router_ai_ocr_service.py`
- `M OCR-document-parser/src/ocr_platform/services/rtk2_contract.py`
- `A OCR-document-parser/src/ocr_platform/services/rtk2_jev.py`
- `M OCR-document-parser/src/ocr_platform/services/rtk2_postprocessing.py`
- `A OCR-document-parser/src/ocr_platform/services/rtk3_ambiguity.py`
- `A OCR-document-parser/src/ocr_platform/services/rtk3_contracts.py`
- `M OCR-document-parser/src/ocr_platform/services/rtk3_evidence.py`
- `M OCR-document-parser/src/ocr_platform/services/rtk3_gemini_prompts.py`
- `M OCR-document-parser/src/ocr_platform/services/rtk3_regex_candidates.py`
- `M OCR-document-parser/src/ocr_platform/services/rtk3_regex_jev.py`
- `M OCR-document-parser/src/ocr_platform/services/rtk3_requisites.py`
- `M OCR-document-parser/src/ocr_platform/services/rtk3_validation.py`
- `A OCR-document-parser/src/ocr_platform/services/rtk_amounts.py`
- `A OCR-document-parser/src/ocr_platform/services/rtk_identity.py`
- `A OCR-document-parser/src/ocr_platform/services/split_terms.py`
- `M OCR-document-parser/src/ocr_platform/services/validation_service.py`
- `A OCR-document-parser/src/ocr_platform/storage/trace_report.py`
- `A OCR-document-parser/src/ocr_platform/storage/trace_store.py`
- `M OCR-document-parser/src/ocr_platform/workers/pipeline_worker.py`
- `A OCR-document-parser/tests/services/conftest.py`
- `M OCR-document-parser/tests/services/test_agent_budget.py`
- `A OCR-document-parser/tests/services/test_ambiguity_jev.py`
- `M OCR-document-parser/tests/services/test_bankruptcy_application.py`
- `M OCR-document-parser/tests/services/test_bankruptcy_application_llm.py`
- `A OCR-document-parser/tests/services/test_case_lookup.py`
- `M OCR-document-parser/tests/services/test_court_calculated_flag.py`
- `M OCR-document-parser/tests/services/test_court_regex_jev.py`
- `M OCR-document-parser/tests/services/test_court_selective_llm.py`
- `M OCR-document-parser/tests/services/test_document_type_single_model.py`
- `A OCR-document-parser/tests/services/test_docx_report_cells.py`
- `M OCR-document-parser/tests/services/test_financial_manager_report.py`
- `A OCR-document-parser/tests/services/test_jev_dependencies.py`
- `A OCR-document-parser/tests/services/test_jev_fields.py`
- `M OCR-document-parser/tests/services/test_llm_gateway_decisions.py`
- `A OCR-document-parser/tests/services/test_ocr_evidence.py`
- `M OCR-document-parser/tests/services/test_passport_vision.py`
- `M OCR-document-parser/tests/services/test_pipeline_refinements.py`
- `A OCR-document-parser/tests/services/test_postal_index_privacy.py`
- `M OCR-document-parser/tests/services/test_procedure_completion.py`
- `A OCR-document-parser/tests/services/test_procedure_recovery.py`
- `A OCR-document-parser/tests/services/test_profile_recovery.py`
- `A OCR-document-parser/tests/services/test_report_telemetry.py`
- `A OCR-document-parser/tests/services/test_required_presence.py`
- `A OCR-document-parser/tests/services/test_result_diagnostics.py`
- `M OCR-document-parser/tests/services/test_rtk2_contract.py`
- `A OCR-document-parser/tests/services/test_rtk2_control.py`
- `A OCR-document-parser/tests/services/test_rtk2_jev.py`
- `M OCR-document-parser/tests/services/test_rtk2_postprocessing.py`
- `M OCR-document-parser/tests/services/test_rtk3_award_balance.py`
- `M OCR-document-parser/tests/services/test_rtk3_claimed_amount.py`
- `A OCR-document-parser/tests/services/test_rtk3_contracts.py`
- `M OCR-document-parser/tests/services/test_rtk3_evidence.py`
- `M OCR-document-parser/tests/services/test_rtk3_gemini_prompts.py`
- `A OCR-document-parser/tests/services/test_rtk3_itemized_total.py`
- `A OCR-document-parser/tests/services/test_rtk3_joint_total.py`
- `A OCR-document-parser/tests/services/test_rtk3_literal_evidence.py`
- `M OCR-document-parser/tests/services/test_rtk3_regex_candidates.py`
- `M OCR-document-parser/tests/services/test_rtk3_regex_jev.py`
- `A OCR-document-parser/tests/services/test_rtk3_review_regressions.py`
- `A OCR-document-parser/tests/services/test_rtk_amount_reconciliation.py`
- `A OCR-document-parser/tests/services/test_rtk_confirmed_creditor.py`
- `A OCR-document-parser/tests/services/test_rtk_creditor_lookup.py`
- `A OCR-document-parser/tests/services/test_rtk_identity.py`
- `A OCR-document-parser/tests/services/test_split_terms.py`
- `A OCR-document-parser/tests/services/test_validator_contract_alignment.py`
- `A OCR-document-parser/tests/test_incident_notifications.py`
- `A OCR-document-parser/tests/test_trace_archive.py`

Компоненты для повторной сверки по путям изменений: DB, IN, LLM, N, OUT, Q, RT, TXT, W.

#### Ветви обработчика доставки по исходному Python

| Условие | Вызовы по порядку |
|---|---|
| Структура обработчика изменилась | Требуется сверить точку входа |

### Диаграммы маршрутов

<details>
<summary>Весь маршрут</summary>

```mermaid
flowchart TD
  n_in["Приём файла"]
  n_q["Очередь"]
  n_w{"Запуск свободен?"}
  n_busy["Вернуть в очередь"]
  n_fault{"Повтор доступен?"}
  n_failed["Завершить с ошибкой"]
  n_txt["Чтение документа"]
  n_rt["Выбор профиля"]
  n_ex["Извлечение полей"]
  n_db["Проверка и запись"]
  n_out(["Результат API"])
  n_cb(["Webhook"])
  n_in --> n_q
  n_q --> n_w
  n_w -->|"да"| n_txt
  n_w -.->|"занят"| n_busy
  n_busy -.-> n_q
  n_txt --> n_rt
  n_rt --> n_ex
  n_ex --> n_db
  n_ex -->|"сбой"| n_fault
  n_fault -.->|"следующая попытка"| n_q
  n_fault -->|"нет"| n_failed
  n_db -->|"запрос клиента"| n_out
  n_db -->|"указан URL"| n_cb
```

</details>

<details>
<summary>Приём и дубли</summary>

```mermaid
flowchart TD
  n_json["JSON · base64"]
  n_upload["Загрузка файла"]
  n_key{"Ключ уже есть?"}
  n_prev(["Прежний run"])
  n_valid{"Файл валиден?"}
  n_reject["Отказ API"]
  n_store["Запись оригинала"]
  n_tx["Транзакция БД"]
  n_race{"Конфликт ключа?"}
  n_conflict["HTTP 409"]
  n_pub(["Публикация"])
  n_json --> n_valid
  n_upload --> n_valid
  n_key -->|"да"| n_prev
  n_key -->|"новый"| n_store
  n_valid -->|"ошибка"| n_reject
  n_valid -->|"принят"| n_key
  n_store --> n_tx
  n_tx -->|"commit"| n_pub
  n_tx -->|"IntegrityError"| n_race
  n_race -->|"найден победитель"| n_prev
  n_race -->|"запись не найдена"| n_conflict
```

</details>

<details>
<summary>Доставка и ACK</summary>

```mermaid
flowchart TD
  n_pub["Публикация"]
  n_queue["RabbitMQ"]
  n_local["Локальный запуск"]
  n_consumer["Получение сообщения"]
  n_handle{"Итог обработчика"}
  n_ack["Подтверждение ACK"]
  n_again["ACK в обработчике ошибки"]
  n_redeliver["NACK · requeue"]
  n_record(["Подтверждено"])
  n_lost["Ошибка ACK"]
  n_pub -->|"брокер доступен"| n_queue
  n_pub -->|"сбой публикации"| n_local
  n_queue -->|"prefetch 1"| n_consumer
  n_consumer --> n_handle
  n_handle -->|"завершён"| n_ack
  n_handle -->|"ошибка сообщения / обработки"| n_again
  n_handle -.->|"run занят"| n_redeliver
  n_redeliver -.->|"та же попытка"| n_queue
  n_ack -.->|"ошибка связи · до 3 попыток"| n_ack
  n_ack -->|"принято"| n_record
  n_ack -->|"ACK выбросил исключение"| n_again
  n_again -.->|"ошибка связи · до 3 попыток"| n_again
  n_again -->|"принято"| n_record
  n_again -->|"исключение"| n_lost
```

</details>

<details>
<summary>Воркер и повторы</summary>

```mermaid
flowchart TD
  n_job["Получен run"]
  n_lock{"Блокировка свободна?"}
  n_busy(["Вернуть в очередь"])
  n_done{"Уже выполнен?"}
  n_skip(["Завершить доставку"])
  n_process["Обработка документа"]
  n_fault{"Что произошло?"}
  n_budget{"Остались повторы?"}
  n_retry["Записать retrying"]
  n_failed["Записать failed"]
  n_ok(["Записать done"])
  n_job --> n_lock
  n_lock -.->|"занято"| n_busy
  n_lock -->|"захвачена"| n_done
  n_done -->|"да"| n_skip
  n_done -->|"нет"| n_process
  n_process -->|"успех"| n_ok
  n_process -->|"сбой"| n_fault
  n_fault -->|"таймаут / лимит LLM"| n_failed
  n_fault -->|"другое исключение"| n_budget
  n_budget -->|"исчерпаны"| n_failed
  n_budget -.->|"можно повторить"| n_retry
  n_retry -.->|"публикация · attempt + 1"| n_job
```

</details>

<details>
<summary>Чтение и OCR</summary>

```mermaid
flowchart TD
  n_start{"Использовать TextVersion?"}
  n_cached(["Сохранённый текст"])
  n_fmt{"Формат файла?"}
  n_layer["Текстовый слой PDF"]
  n_decision{"Текста достаточно?"}
  n_mode{"Прямой vision?"}
  n_image["Изображение"]
  n_vision(["Оригинал для модели"])
  n_ocr["RouterAI OCR"]
  n_tess["Tesseract"]
  n_office["DOC / DOCX"]
  n_plain["Декодирование TXT"]
  n_text(["Текст для профиля"])
  n_start -->|"кэш применим"| n_cached
  n_start -->|"требуется чтение"| n_fmt
  n_fmt -->|"PDF"| n_layer
  n_fmt -->|"Word"| n_office
  n_fmt -->|"TXT"| n_plain
  n_fmt -->|"фото"| n_image
  n_layer -->|"ридеры профиля"| n_decision
  n_decision -->|"да"| n_text
  n_decision -->|"нет"| n_mode
  n_image --> n_mode
  n_mode -->|"да"| n_vision
  n_mode -->|"обычный OCR"| n_ocr
  n_ocr -->|"получен текст"| n_text
  n_ocr -.->|"пусто / ошибка"| n_tess
  n_tess -->|"результат OCR"| n_text
  n_office --> n_text
  n_plain --> n_text
```

</details>

<details>
<summary>Выбор профиля</summary>

```mermaid
flowchart TD
  n_type{"Тип передан?"}
  n_classify["Классификатор"]
  n_score{"Тип распознан?"}
  n_route{"Маршрут совместим?"}
  n_default(["unknown"])
  n_load["Загрузка YAML"]
  n_engine["PipelineEngine"]
  n_extract(["Профильное извлечение"])
  n_type -->|"явно / hint"| n_route
  n_type -->|"нет"| n_classify
  n_classify --> n_score
  n_score -->|"ошибка / ниже порога"| n_default
  n_score -->|"принят"| n_route
  n_route -->|"нет соответствия"| n_default
  n_route -->|"да"| n_load
  n_default --> n_load
  n_load --> n_engine
  n_engine --> n_extract
```

</details>

<details>
<summary>Качество и выдача</summary>

```mermaid
flowchart TD
  n_fields["Извлечённые поля"]
  n_valid["Валидация полей"]
  n_score{"Схема качества?"}
  n_general["Общая оценка"]
  n_v2["Оценка РТК-3 v2"]
  n_commit["Версия + оценка + done"]
  n_observe["Метрики и трассы"]
  n_read(["GET статуса / результата"])
  n_notify{"Указан webhook?"}
  n_post["POST · 10 секунд"]
  n_log(["Запись в журнал"])
  n_stop(["Конец обработки"])
  n_fields --> n_valid
  n_valid --> n_score
  n_score -->|"обычная"| n_general
  n_score -->|"РТК-3 v2"| n_v2
  n_general --> n_commit
  n_v2 --> n_commit
  n_commit -->|"доступно клиенту"| n_read
  n_commit --> n_observe
  n_observe --> n_notify
  n_notify -->|"нет"| n_stop
  n_notify -->|"да"| n_post
  n_post -->|"статус HTTP"| n_log
  n_post -->|"исключение"| n_log
```

</details>

<details>
<summary>Нужна ли ручная сверка?</summary>

```mermaid
flowchart TD
  n_start["Результат и замечания"]
  n_special{"Есть профильная причина?"}
  n_score{"Оценка ≥ 0,75?"}
  n_yes(["Нужна сверка"])
  n_no(["Сверка не требуется"])
  n_emit["Флаг и причина"]
  n_start --> n_special
  n_special -->|"да"| n_yes
  n_special -->|"нет"| n_score
  n_score -->|"ниже / отсутствует"| n_yes
  n_score -->|"да"| n_no
  n_yes --> n_emit
  n_no --> n_emit
```

</details>

<details>
<summary>Сбой и уведомление</summary>

```mermaid
flowchart TD
  n_exc["Исключение обработки"]
  n_db{"Удалось записать failed?"}
  n_cb{"Указан webhook?"}
  n_post["POST pipeline_failed"]
  n_worker["Решение воркера"]
  n_write{"Запись состояния в БД"}
  n_publish(["Следующая попытка"])
  n_done(["Терминальный отказ"])
  n_err["Ошибка дошла до consumer"]
  n_exc --> n_db
  n_db -->|"да"| n_cb
  n_db -->|"ошибка записи"| n_worker
  n_cb -->|"да"| n_post
  n_cb -->|"нет"| n_worker
  n_post -->|"после вызова"| n_worker
  n_worker -->|"повтор / отказ"| n_write
  n_write -.->|"retrying"| n_publish
  n_write -->|"failed"| n_done
  n_write -->|"запись сорвалась"| n_err
```

</details>

<details>
<summary>Агент и инструменты</summary>

```mermaid
flowchart TD
  n_start["Вызов агента"]
  n_action{"Нужен инструмент?"}
  n_budget{"Есть бюджет вызовов?"}
  n_tool["Выполнить инструмент"]
  n_final{"Есть данные для ответа?"}
  n_last["Ответ без инструментов"]
  n_err["UsageLimitExceeded"]
  n_out(["Результат извлечения"])
  n_start --> n_action
  n_action -->|"ответ готов"| n_out
  n_action -->|"запрошен инструмент"| n_budget
  n_budget -->|"да"| n_tool
  n_tool -.->|"результат в контекст"| n_action
  n_budget -->|"предел"| n_final
  n_final -->|"есть опора"| n_last
  n_final -->|"нет опоры"| n_err
  n_last -->|"корректный ответ"| n_out
  n_last -->|"лимит нарушен"| n_err
```

</details>

<details>
<summary>Профили извлечения</summary>

```mermaid
flowchart TD
  n_pick{"Профиль документа?"}
  n_court["Судебные акты"]
  n_p1(["court_decision_ru"])
  n_p5(["procedure_completion"])
  n_claims["Требования"]
  n_p6(["rtk"])
  n_p7(["rtk2"])
  n_p8(["rtk3"])
  n_identity["Паспорт"]
  n_p3(["passport_main"])
  n_p4(["passport_registration"])
  n_other["Другие документы"]
  n_p0(["bankruptcy_application"])
  n_p2(["financial_manager_report"])
  n_p9(["unknown"])
  n_pick --> n_court
  n_court --> n_p1
  n_court --> n_p5
  n_pick --> n_claims
  n_claims --> n_p6
  n_claims --> n_p7
  n_claims --> n_p8
  n_pick --> n_identity
  n_identity --> n_p3
  n_identity --> n_p4
  n_pick --> n_other
  n_other --> n_p0
  n_other --> n_p2
  n_other --> n_p9
```

</details>

<details>
<summary>Заявление о банкротстве</summary>

```mermaid
flowchart TD
  n_src{"Источник шапки?"}
  n_txt["Текстовый слой"]
  n_img["Оригинал для vision"]
  n_extract["Реквизиты должника"]
  n_fields{"Обязательные пусты?"}
  n_retry["Только пропущенные поля"]
  n_verify(["Проверка реквизитов"])
  n_src -->|"читаемый текст"| n_txt
  n_src -->|"скан / смешанный PDF"| n_img
  n_txt --> n_extract
  n_img --> n_extract
  n_extract --> n_fields
  n_fields -.->|"нужен повтор"| n_retry
  n_retry -.->|"до 3 повторов"| n_fields
  n_fields -->|"заполнено / исключение / лимит"| n_verify
```

</details>

<details>
<summary>Решение суда</summary>

```mermaid
flowchart TD
  n_field{"Метод поля?"}
  n_regex["Кандидат и цитата"]
  n_judge{"JEV принял?"}
  n_keep["Сохранить кандидата"]
  n_argon["Выборочный Argon"]
  n_proof(["Проверить формат и опору"])
  n_field -->|"regex + JEV"| n_regex
  n_field -->|"direct LLM"| n_argon
  n_regex -->|"есть кандидат"| n_judge
  n_regex -->|"отсутствует"| n_argon
  n_judge -->|"да"| n_keep
  n_judge -.->|"отказ / ошибка"| n_argon
  n_keep --> n_proof
  n_argon --> n_proof
```

</details>

<details>
<summary>Отчёт финансового управляющего</summary>

```mermaid
flowchart TD
  n_fmt{"Формат отчёта?"}
  n_pages["PDF / изображение"]
  n_word["DOC / DOCX / TXT"]
  n_page{"Страница прочитана?"}
  n_trans["Транскрипция страницы"]
  n_tables["Извлечение таблиц"]
  n_sum{"Сумма имеет опору?"}
  n_retry["Сверить ячейку строки"]
  n_out(["Поля и доказательства"])
  n_fmt -->|"страницы"| n_pages
  n_fmt -->|"текст / таблицы"| n_word
  n_pages --> n_page
  n_page -->|"есть текст"| n_tables
  n_page -->|"скан / пропуск"| n_trans
  n_trans -.->|"сбой страницы · повтор"| n_trans
  n_trans -->|"текст / отметка о пропуске"| n_tables
  n_word --> n_tables
  n_tables --> n_sum
  n_sum -->|"подтверждена"| n_out
  n_sum -.->|"сомнение"| n_retry
  n_retry -->|"число / неизвестно"| n_out
```

</details>

<details>
<summary>Паспорт, главный разворот</summary>

```mermaid
flowchart TD
  n_src{"Формат оригинала?"}
  n_img["Страницы / изображение"]
  n_txt["Текст документа"]
  n_model["Извлечь поля паспорта"]
  n_resp{"Ответ корректен?"}
  n_err["Ошибка попытки"]
  n_fields{"Поля заполнены?"}
  n_again["Запрос пустых полей"]
  n_out(["Результат профиля"])
  n_src -->|"PDF / фото"| n_img
  n_src -->|"DOC / DOCX / TXT"| n_txt
  n_img --> n_model
  n_txt --> n_model
  n_model --> n_resp
  n_resp -->|"исходный ответ повреждён"| n_err
  n_resp -->|"структура верна"| n_fields
  n_fields -.->|"пропуск и есть бюджет"| n_again
  n_again -.->|"обновить пустые"| n_fields
  n_fields -->|"готово / лимит"| n_out
```

</details>

<details>
<summary>Паспорт, регистрация</summary>

```mermaid
flowchart TD
  n_src{"Формат оригинала?"}
  n_img["Страницы / изображение"]
  n_txt["Текст документа"]
  n_model["Извлечь поля паспорта"]
  n_resp{"Ответ корректен?"}
  n_err["Ошибка попытки"]
  n_fields{"Поля заполнены?"}
  n_again["Запрос пустых полей"]
  n_out(["Результат профиля"])
  n_postal["Индекс по адресу"]
  n_src -->|"PDF / фото"| n_img
  n_src -->|"DOC / DOCX / TXT"| n_txt
  n_img --> n_model
  n_txt --> n_model
  n_model --> n_resp
  n_resp -->|"исходный ответ повреждён"| n_err
  n_resp -->|"структура верна"| n_fields
  n_fields -.->|"пропуск и есть бюджет"| n_again
  n_again -.->|"обновить пустые"| n_fields
  n_fields -->|"готово / лимит"| n_postal
  n_postal --> n_out
```

</details>

<details>
<summary>Акт завершения процедуры</summary>

```mermaid
flowchart TD
  n_src["Текст акта"]
  n_llm["Извлечение с цитатами"]
  n_trans{"Есть переход РД → РИ?"}
  n_date{"Указан срок?"}
  n_calc["Расчёт срока"]
  n_term["Срок из акта"]
  n_release["Условия освобождения"]
  n_out(["Результат и причины сверки"])
  n_src --> n_llm
  n_llm --> n_trans
  n_trans -->|"да"| n_date
  n_trans -->|"нет"| n_release
  n_date -->|"явно"| n_term
  n_date -->|"расчёт применим"| n_calc
  n_calc --> n_release
  n_term --> n_release
  n_release --> n_out
```

</details>

<details>
<summary>Заявление о включении требования</summary>

```mermaid
flowchart TD
  n_kind{"Кто кредитор?"}
  n_tax["Налоговое требование"]
  n_ordinary["Обычный кредитор"]
  n_fields["Кредитор, сумма, основания"]
  n_inn["Сверка ИНН"]
  n_missing{"Обязательные поля?"}
  n_retry["Запрос пустых полей"]
  n_done(["Поля требования"])
  n_kind -->|"налоговый орган"| n_tax
  n_kind -->|"другой"| n_ordinary
  n_tax --> n_fields
  n_ordinary --> n_fields
  n_fields --> n_inn
  n_inn --> n_missing
  n_missing -.->|"есть пропуски и бюджет"| n_retry
  n_retry -.->|"проверить ответ"| n_missing
  n_missing -->|"заполнено / лимит"| n_done
```

</details>

<details>
<summary>Рассмотрение требований</summary>

```mermaid
flowchart TD
  n_head["Шапка и номер дела"]
  n_agent["Извлечение по акту"]
  n_dates{"Заседание назначено?"}
  n_date["Дата из акта"]
  n_none["Пустая дата"]
  n_fields{"Остались пропуски?"}
  n_again["Адресный повтор"]
  n_end(["Нормализация результата"])
  n_head --> n_agent
  n_agent --> n_dates
  n_dates -->|"явно"| n_date
  n_dates -->|"нет основания"| n_none
  n_date --> n_fields
  n_none --> n_fields
  n_fields -.->|"есть бюджет"| n_again
  n_again -.->|"перепроверить"| n_fields
  n_fields -->|"готово / лимит"| n_end
```

</details>

<details>
<summary>Включение в реестр (ЕФРСБ)</summary>

```mermaid
flowchart TD
  n_candidates["Кандидаты и выдержки"]
  n_verify{"Подтверждено JEV?"}
  n_keep["Принять значение"]
  n_argon["Уточнить в Argon"]
  n_claims["Разобрать требования"]
  n_money{"Сумма подтверждена?"}
  n_again["Уточнить сумму строки"]
  n_proof(["Валидация РТК-3"])
  n_candidates --> n_verify
  n_verify -->|"да"| n_keep
  n_verify -->|"нет / нет кандидата"| n_argon
  n_keep --> n_claims
  n_argon --> n_claims
  n_claims --> n_money
  n_money -->|"да"| n_proof
  n_money -.->|"требуется уточнение"| n_again
  n_again -->|"сумма / нет опоры"| n_proof
```

</details>

<details>
<summary>Неизвестный документ</summary>

```mermaid
flowchart TD
  n_source{"Откуда тип unknown?"}
  n_explicit["Явный unknown"]
  n_fallback["Результат классификации"]
  n_profile["Профиль без предметных полей"]
  n_service["Служебные поля"]
  n_out(["Качество и выдача"])
  n_source -->|"передан в API"| n_explicit
  n_source -->|"тип не определён"| n_fallback
  n_explicit --> n_profile
  n_fallback --> n_profile
  n_profile --> n_service
  n_service --> n_out
```

</details>

<details>
<summary>Заявление о банкротстве · весь цикл</summary>

```mermaid
flowchart TD
  n_entry{"Способ загрузки?"}
  n_json["Декодировать base64"]
  n_upload["Прочитать multipart"]
  n_valid{"Запрос принят?"}
  n_reject["Отказ при приёме"]
  n_duplicate(["Уже есть запуск"])
  n_save["Оригинал и queued"]
  n_race{"Конфликт ключа"}
  n_conflict["HTTP 409"]
  n_lost["Ошибка записи в БД"]
  n_queue["Публикация в RabbitMQ"]
  n_local["Локальный обработчик"]
  n_localbusy["Запуск занят · PipelineRunBusy"]
  n_localend(["Локальный запуск завершён"])
  n_localerr["Ошибка локального запуска"]
  n_worker{"Блокировка run?"}
  n_busy["NACK и возврат"]
  n_state{"Статус запуска?"}
  n_already(["ACK готового run"])
  n_begin["Статус processing"]
  n_hint{"Явный тип?"}
  n_explicit["Предварительный профиль"]
  n_reader["Чтение по профилю"]
  n_pdf{"Текстовый слой PDF?"}
  n_office["DOC, DOCX или TXT"]
  n_ready["Текст для профиля"]
  n_generic["Чтение для классификации"]
  n_detect["Определение типа"]
  n_engine["PipelineEngine"]
  n_text["Сохранение TextVersion"]
  n_validate["Валидация полей"]
  n_quality["Оценка качества"]
  n_commit["Версия результата и done"]
  n_callback{"Указан webhook?"}
  n_post["POST результата"]
  n_log["Записать ошибку callback"]
  n_ack(["ACK доставки"])
  n_ackagain["ACK из обработчика ошибки"]
  n_ackfail["Ошибка подтверждения"]
  n_read(["GET результата"])
  n_exception["Ошибка обработки"]
  n_errornotice{"Webhook при сбое?"}
  n_failedpost["POST pipeline_failed"]
  n_disposition["Выход из обработчика"]
  n_budget{"Повтор запуска?"}
  n_failed["Терминальный отказ"]
  n_p_src{"Источник шапки?"}
  n_p_txt["Текстовый слой"]
  n_p_img["Оригинал для vision"]
  n_p_extract["Реквизиты должника"]
  n_p_fields{"Обязательные пусты?"}
  n_p_retry["Только пропущенные поля"]
  n_p_verify(["Проверка реквизитов"])
  n_confirmed(["Доставка подтверждена"])
  n_ack -->|"ACK принят"| n_confirmed
  n_entry -->|"JSON"| n_json
  n_entry -->|"multipart"| n_upload
  n_json --> n_valid
  n_upload --> n_valid
  n_valid -->|"новый"| n_save
  n_valid -->|"ошибка ввода"| n_reject
  n_valid -->|"повтор ключа"| n_duplicate
  n_save --> n_queue
  n_save -->|"IntegrityError"| n_race
  n_race -->|"есть победитель"| n_duplicate
  n_race -->|"запись отсутствует"| n_conflict
  n_save -->|"сбой БД"| n_lost
  n_queue --> n_worker
  n_queue -->|"сбой брокера"| n_local
  n_local -->|"прямой вызов"| n_worker
  n_worker -->|"захвачена"| n_state
  n_worker -->|"локальный запуск занят"| n_localbusy
  n_worker -.->|"занята"| n_busy
  n_busy -.->|"повтор доставки"| n_worker
  n_state -->|"требует обработки"| n_begin
  n_state -->|"done"| n_already
  n_state -->|"локально · уже done"| n_localend
  n_begin --> n_hint
  n_hint -->|"тип передан"| n_explicit
  n_explicit --> n_reader
  n_reader -->|"PDF"| n_pdf
  n_reader -->|"текстовый формат"| n_office
  n_pdf -->|"извлечён текст"| n_ready
  n_office --> n_ready
  n_ready --> n_engine
  n_engine --> n_text
  n_validate --> n_quality
  n_quality --> n_commit
  n_commit --> n_callback
  n_commit -->|"клиент читает результат"| n_read
  n_callback -->|"нет"| n_ack
  n_callback -->|"локально · без webhook"| n_localend
  n_callback -->|"да"| n_post
  n_post -->|"вызов завершён"| n_ack
  n_post -->|"локально · вызов завершён"| n_localend
  n_post -->|"транспорт / таймаут"| n_log
  n_log -->|"отказ записан"| n_ack
  n_log -->|"локально · отказ записан"| n_localend
  n_ack -.->|"потеря соединения"| n_ack
  n_ack -->|"потеря связи · лимит"| n_ackagain
  n_ack -->|"другая ошибка ACK"| n_ackagain
  n_ackagain -.->|"потеря связи"| n_ackagain
  n_ackagain -->|"попытки исчерпаны"| n_ackfail
  n_ackagain -->|"другая ошибка ACK"| n_ackfail
  n_exception --> n_errornotice
  n_errornotice -->|"URL задан"| n_failedpost
  n_errornotice -->|"без URL"| n_disposition
  n_failedpost -->|"вызов завершён"| n_disposition
  n_disposition -->|"очередь"| n_budget
  n_disposition -->|"локально"| n_localerr
  n_budget -.->|"retrying · новая попытка"| n_queue
  n_budget -->|"исчерпан бюджет"| n_failed
  n_hint -->|"тип отсутствует"| n_generic
  n_generic --> n_detect
  n_detect -->|"этот профиль"| n_engine
  n_pdf -->|"скан · оригинал для шапки"| n_engine
  n_reader -->|"изображение · прямой vision"| n_engine
  n_p_src -->|"читаемый текст"| n_p_txt
  n_p_src -->|"скан / смешанный PDF"| n_p_img
  n_p_txt --> n_p_extract
  n_p_img --> n_p_extract
  n_p_extract --> n_p_fields
  n_p_fields -.->|"нужен повтор"| n_p_retry
  n_p_retry -.->|"до 3 повторов"| n_p_fields
  n_p_fields -->|"заполнено / исключение / лимит"| n_p_verify
  n_text -->|"bankruptcy_application"| n_p_src
  n_p_verify --> n_validate
  n_reader -->|"исключение"| n_exception
  n_text -->|"исключение"| n_exception
  n_validate -->|"исключение"| n_exception
  n_commit -->|"исключение"| n_exception
  n_p_src -->|"исключение"| n_exception
  n_begin -->|"общий таймаут"| n_failed
  n_budget -->|"лимит LLM"| n_failed
  n_failed -->|"записан отказ"| n_ack
  n_failed -->|"локально · таймаут"| n_localend
  n_ackagain -->|"ACK принят"| n_confirmed
```

</details>

<details>
<summary>Шаги PipelineEngine · Заявление о банкротстве</summary>

```mermaid
flowchart TD
  n_s0["store_original"]
  n_s1["detect_document_type"]
  n_s2["extract_entities"]
  n_s3["validate_entities"]
  n_s4["compute_quality"]
  n_s5["route_to_human_review"]
  n_s0 --> n_s1
  n_s1 --> n_s2
  n_s2 --> n_s3
  n_s3 --> n_s4
  n_s4 --> n_s5
```

</details>

<details>
<summary>Решение суда · весь цикл</summary>

```mermaid
flowchart TD
  n_entry{"Способ загрузки?"}
  n_json["Декодировать base64"]
  n_upload["Прочитать multipart"]
  n_valid{"Запрос принят?"}
  n_reject["Отказ при приёме"]
  n_duplicate(["Уже есть запуск"])
  n_save["Оригинал и queued"]
  n_race{"Конфликт ключа"}
  n_conflict["HTTP 409"]
  n_lost["Ошибка записи в БД"]
  n_queue["Публикация в RabbitMQ"]
  n_local["Локальный обработчик"]
  n_localbusy["Запуск занят · PipelineRunBusy"]
  n_localend(["Локальный запуск завершён"])
  n_localerr["Ошибка локального запуска"]
  n_worker{"Блокировка run?"}
  n_busy["NACK и возврат"]
  n_state{"Статус запуска?"}
  n_already(["ACK готового run"])
  n_begin["Статус processing"]
  n_hint{"Явный тип?"}
  n_explicit["Предварительный профиль"]
  n_reader["Чтение по профилю"]
  n_cached["Восстановить TextVersion"]
  n_pdf{"Текстовый слой PDF?"}
  n_vision["RouterAI OCR"]
  n_tess["Tesseract"]
  n_office["DOC, DOCX или TXT"]
  n_ready["Текст для профиля"]
  n_generic["Чтение для классификации"]
  n_detect["Определение типа"]
  n_engine["PipelineEngine"]
  n_text["Сохранение TextVersion"]
  n_validate["Валидация полей"]
  n_quality["Оценка качества"]
  n_commit["Версия результата и done"]
  n_callback{"Указан webhook?"}
  n_post["POST результата"]
  n_log["Записать ошибку callback"]
  n_ack(["ACK доставки"])
  n_ackagain["ACK из обработчика ошибки"]
  n_ackfail["Ошибка подтверждения"]
  n_read(["GET результата"])
  n_exception["Ошибка обработки"]
  n_errornotice{"Webhook при сбое?"}
  n_failedpost["POST pipeline_failed"]
  n_disposition["Выход из обработчика"]
  n_budget{"Повтор запуска?"}
  n_failed["Терминальный отказ"]
  n_p_field{"Метод поля?"}
  n_p_regex["Кандидат и цитата"]
  n_p_judge{"JEV принял?"}
  n_p_keep["Сохранить кандидата"]
  n_p_argon["Выборочный Argon"]
  n_p_proof(["Проверить формат и опору"])
  n_confirmed(["Доставка подтверждена"])
  n_ack -->|"ACK принят"| n_confirmed
  n_entry -->|"JSON"| n_json
  n_entry -->|"multipart"| n_upload
  n_json --> n_valid
  n_upload --> n_valid
  n_valid -->|"новый"| n_save
  n_valid -->|"ошибка ввода"| n_reject
  n_valid -->|"повтор ключа"| n_duplicate
  n_save --> n_queue
  n_save -->|"IntegrityError"| n_race
  n_race -->|"есть победитель"| n_duplicate
  n_race -->|"запись отсутствует"| n_conflict
  n_save -->|"сбой БД"| n_lost
  n_queue --> n_worker
  n_queue -->|"сбой брокера"| n_local
  n_local -->|"прямой вызов"| n_worker
  n_worker -->|"захвачена"| n_state
  n_worker -->|"локальный запуск занят"| n_localbusy
  n_worker -.->|"занята"| n_busy
  n_busy -.->|"повтор доставки"| n_worker
  n_state -->|"требует обработки"| n_begin
  n_state -->|"done"| n_already
  n_state -->|"локально · уже done"| n_localend
  n_begin --> n_hint
  n_hint -->|"тип передан"| n_explicit
  n_explicit --> n_reader
  n_reader -->|"PDF"| n_pdf
  n_reader -->|"текстовый формат"| n_office
  n_pdf -->|"извлечён текст"| n_ready
  n_office --> n_ready
  n_ready --> n_engine
  n_engine --> n_text
  n_validate --> n_quality
  n_quality --> n_commit
  n_commit --> n_callback
  n_commit -->|"клиент читает результат"| n_read
  n_callback -->|"нет"| n_ack
  n_callback -->|"локально · без webhook"| n_localend
  n_callback -->|"да"| n_post
  n_post -->|"вызов завершён"| n_ack
  n_post -->|"локально · вызов завершён"| n_localend
  n_post -->|"транспорт / таймаут"| n_log
  n_log -->|"отказ записан"| n_ack
  n_log -->|"локально · отказ записан"| n_localend
  n_ack -.->|"потеря соединения"| n_ack
  n_ack -->|"потеря связи · лимит"| n_ackagain
  n_ack -->|"другая ошибка ACK"| n_ackagain
  n_ackagain -.->|"потеря связи"| n_ackagain
  n_ackagain -->|"попытки исчерпаны"| n_ackfail
  n_ackagain -->|"другая ошибка ACK"| n_ackfail
  n_exception --> n_errornotice
  n_errornotice -->|"URL задан"| n_failedpost
  n_errornotice -->|"без URL"| n_disposition
  n_failedpost -->|"вызов завершён"| n_disposition
  n_disposition -->|"очередь"| n_budget
  n_disposition -->|"локально"| n_localerr
  n_budget -.->|"retrying · новая попытка"| n_queue
  n_budget -->|"исчерпан бюджет"| n_failed
  n_hint -->|"тип отсутствует"| n_generic
  n_generic --> n_detect
  n_detect -->|"этот профиль"| n_engine
  n_reader -->|"кэш применим"| n_cached
  n_cached --> n_ready
  n_reader -->|"изображение"| n_vision
  n_pdf -->|"нужен OCR"| n_vision
  n_vision -->|"есть текст"| n_ready
  n_vision -.->|"сбой / пусто"| n_tess
  n_tess -->|"результат OCR"| n_ready
  n_p_field -->|"regex + JEV"| n_p_regex
  n_p_field -->|"direct LLM"| n_p_argon
  n_p_regex -->|"есть кандидат"| n_p_judge
  n_p_regex -->|"отсутствует"| n_p_argon
  n_p_judge -->|"да"| n_p_keep
  n_p_judge -.->|"отказ / ошибка"| n_p_argon
  n_p_keep --> n_p_proof
  n_p_argon --> n_p_proof
  n_text -->|"court_decision_ru"| n_p_field
  n_p_proof --> n_validate
  n_reader -->|"исключение"| n_exception
  n_text -->|"исключение"| n_exception
  n_validate -->|"исключение"| n_exception
  n_commit -->|"исключение"| n_exception
  n_p_field -->|"исключение"| n_exception
  n_begin -->|"общий таймаут"| n_failed
  n_budget -->|"лимит LLM"| n_failed
  n_failed -->|"записан отказ"| n_ack
  n_failed -->|"локально · таймаут"| n_localend
  n_ackagain -->|"ACK принят"| n_confirmed
```

</details>

<details>
<summary>Шаги PipelineEngine · Решение суда</summary>

```mermaid
flowchart TD
  n_s0["store_original"]
  n_s1["detect_document_type"]
  n_s2["extract_entities"]
  n_s3["validate_entities"]
  n_s4["compute_quality"]
  n_s5["route_to_human_review"]
  n_s0 --> n_s1
  n_s1 --> n_s2
  n_s2 --> n_s3
  n_s3 --> n_s4
  n_s4 --> n_s5
```

</details>

<details>
<summary>Отчёт финансового управляющего · весь цикл</summary>

```mermaid
flowchart TD
  n_entry{"Способ загрузки?"}
  n_json["Декодировать base64"]
  n_upload["Прочитать multipart"]
  n_valid{"Запрос принят?"}
  n_reject["Отказ при приёме"]
  n_duplicate(["Уже есть запуск"])
  n_save["Оригинал и queued"]
  n_race{"Конфликт ключа"}
  n_conflict["HTTP 409"]
  n_lost["Ошибка записи в БД"]
  n_queue["Публикация в RabbitMQ"]
  n_local["Локальный обработчик"]
  n_localbusy["Запуск занят · PipelineRunBusy"]
  n_localend(["Локальный запуск завершён"])
  n_localerr["Ошибка локального запуска"]
  n_worker{"Блокировка run?"}
  n_busy["NACK и возврат"]
  n_state{"Статус запуска?"}
  n_already(["ACK готового run"])
  n_begin["Статус processing"]
  n_hint{"Явный тип?"}
  n_explicit["Предварительный профиль"]
  n_reader["Чтение по профилю"]
  n_cached["Восстановить TextVersion"]
  n_office["DOC, DOCX или TXT"]
  n_ready["Текст для профиля"]
  n_engine["PipelineEngine"]
  n_text["Сохранение TextVersion"]
  n_validate["Валидация полей"]
  n_quality["Оценка качества"]
  n_commit["Версия результата и done"]
  n_callback{"Указан webhook?"}
  n_post["POST результата"]
  n_log["Записать ошибку callback"]
  n_ack(["ACK доставки"])
  n_ackagain["ACK из обработчика ошибки"]
  n_ackfail["Ошибка подтверждения"]
  n_read(["GET результата"])
  n_exception["Ошибка обработки"]
  n_errornotice{"Webhook при сбое?"}
  n_failedpost["POST pipeline_failed"]
  n_disposition["Выход из обработчика"]
  n_budget{"Повтор запуска?"}
  n_failed["Терминальный отказ"]
  n_original["Передать исходные страницы"]
  n_p_fmt{"Формат отчёта?"}
  n_p_pages["PDF / изображение"]
  n_p_word["DOC / DOCX / TXT"]
  n_p_page{"Страница прочитана?"}
  n_p_trans["Транскрипция страницы"]
  n_p_tables["Извлечение таблиц"]
  n_p_sum{"Сумма имеет опору?"}
  n_p_retry["Сверить ячейку строки"]
  n_p_out(["Поля и доказательства"])
  n_confirmed(["Доставка подтверждена"])
  n_ack -->|"ACK принят"| n_confirmed
  n_entry -->|"JSON"| n_json
  n_entry -->|"multipart"| n_upload
  n_json --> n_valid
  n_upload --> n_valid
  n_valid -->|"новый"| n_save
  n_valid -->|"ошибка ввода"| n_reject
  n_valid -->|"повтор ключа"| n_duplicate
  n_save --> n_queue
  n_save -->|"IntegrityError"| n_race
  n_race -->|"есть победитель"| n_duplicate
  n_race -->|"запись отсутствует"| n_conflict
  n_save -->|"сбой БД"| n_lost
  n_queue --> n_worker
  n_queue -->|"сбой брокера"| n_local
  n_local -->|"прямой вызов"| n_worker
  n_worker -->|"захвачена"| n_state
  n_worker -->|"локальный запуск занят"| n_localbusy
  n_worker -.->|"занята"| n_busy
  n_busy -.->|"повтор доставки"| n_worker
  n_state -->|"требует обработки"| n_begin
  n_state -->|"done"| n_already
  n_state -->|"локально · уже done"| n_localend
  n_begin --> n_hint
  n_hint -->|"тип передан"| n_explicit
  n_explicit --> n_reader
  n_reader -->|"текстовый формат"| n_office
  n_office --> n_ready
  n_ready --> n_engine
  n_engine --> n_text
  n_validate --> n_quality
  n_quality --> n_commit
  n_commit --> n_callback
  n_commit -->|"клиент читает результат"| n_read
  n_callback -->|"нет"| n_ack
  n_callback -->|"локально · без webhook"| n_localend
  n_callback -->|"да"| n_post
  n_post -->|"вызов завершён"| n_ack
  n_post -->|"локально · вызов завершён"| n_localend
  n_post -->|"транспорт / таймаут"| n_log
  n_log -->|"отказ записан"| n_ack
  n_log -->|"локально · отказ записан"| n_localend
  n_ack -.->|"потеря соединения"| n_ack
  n_ack -->|"потеря связи · лимит"| n_ackagain
  n_ack -->|"другая ошибка ACK"| n_ackagain
  n_ackagain -.->|"потеря связи"| n_ackagain
  n_ackagain -->|"попытки исчерпаны"| n_ackfail
  n_ackagain -->|"другая ошибка ACK"| n_ackfail
  n_exception --> n_errornotice
  n_errornotice -->|"URL задан"| n_failedpost
  n_errornotice -->|"без URL"| n_disposition
  n_failedpost -->|"вызов завершён"| n_disposition
  n_disposition -->|"очередь"| n_budget
  n_disposition -->|"локально"| n_localerr
  n_budget -.->|"retrying · новая попытка"| n_queue
  n_budget -->|"исчерпан бюджет"| n_failed
  n_reader -->|"кэш применим"| n_cached
  n_cached --> n_ready
  n_reader -->|"изображение / PDF"| n_original
  n_original --> n_engine
  n_p_fmt -->|"страницы"| n_p_pages
  n_p_fmt -->|"текст / таблицы"| n_p_word
  n_p_pages --> n_p_page
  n_p_page -->|"есть текст"| n_p_tables
  n_p_page -->|"скан / пропуск"| n_p_trans
  n_p_trans -.->|"сбой страницы · повтор"| n_p_trans
  n_p_trans -->|"текст / отметка о пропуске"| n_p_tables
  n_p_word --> n_p_tables
  n_p_tables --> n_p_sum
  n_p_sum -->|"подтверждена"| n_p_out
  n_p_sum -.->|"сомнение"| n_p_retry
  n_p_retry -->|"число / неизвестно"| n_p_out
  n_text -->|"financial_manager_report"| n_p_fmt
  n_p_out --> n_validate
  n_reader -->|"исключение"| n_exception
  n_text -->|"исключение"| n_exception
  n_validate -->|"исключение"| n_exception
  n_commit -->|"исключение"| n_exception
  n_p_fmt -->|"исключение"| n_exception
  n_begin -->|"общий таймаут"| n_failed
  n_budget -->|"лимит LLM"| n_failed
  n_failed -->|"записан отказ"| n_ack
  n_failed -->|"локально · таймаут"| n_localend
  n_ackagain -->|"ACK принят"| n_confirmed
```

</details>

<details>
<summary>Шаги PipelineEngine · Отчёт финансового управляющего</summary>

```mermaid
flowchart TD
  n_s0["store_original"]
  n_s1["detect_document_type"]
  n_s2["extract_entities"]
  n_s3["validate_entities"]
  n_s4["compute_quality"]
  n_s5["route_to_human_review"]
  n_s0 --> n_s1
  n_s1 --> n_s2
  n_s2 --> n_s3
  n_s3 --> n_s4
  n_s4 --> n_s5
```

</details>

<details>
<summary>Паспорт, главный разворот · весь цикл</summary>

```mermaid
flowchart TD
  n_entry{"Способ загрузки?"}
  n_json["Декодировать base64"]
  n_upload["Прочитать multipart"]
  n_valid{"Запрос принят?"}
  n_reject["Отказ при приёме"]
  n_duplicate(["Уже есть запуск"])
  n_save["Оригинал и queued"]
  n_race{"Конфликт ключа"}
  n_conflict["HTTP 409"]
  n_lost["Ошибка записи в БД"]
  n_queue["Публикация в RabbitMQ"]
  n_local["Локальный обработчик"]
  n_localbusy["Запуск занят · PipelineRunBusy"]
  n_localend(["Локальный запуск завершён"])
  n_localerr["Ошибка локального запуска"]
  n_worker{"Блокировка run?"}
  n_busy["NACK и возврат"]
  n_state{"Статус запуска?"}
  n_already(["ACK готового run"])
  n_begin["Статус processing"]
  n_hint{"Явный тип?"}
  n_explicit["Предварительный профиль"]
  n_reader["Чтение по профилю"]
  n_cached["Восстановить TextVersion"]
  n_office["DOC, DOCX или TXT"]
  n_ready["Текст для профиля"]
  n_generic["Чтение для классификации"]
  n_detect["Определение типа"]
  n_engine["PipelineEngine"]
  n_text["Сохранение TextVersion"]
  n_validate["Валидация полей"]
  n_quality["Оценка качества"]
  n_commit["Версия результата и done"]
  n_callback{"Указан webhook?"}
  n_post["POST результата"]
  n_log["Записать ошибку callback"]
  n_ack(["ACK доставки"])
  n_ackagain["ACK из обработчика ошибки"]
  n_ackfail["Ошибка подтверждения"]
  n_read(["GET результата"])
  n_exception["Ошибка обработки"]
  n_errornotice{"Webhook при сбое?"}
  n_failedpost["POST pipeline_failed"]
  n_disposition["Выход из обработчика"]
  n_budget{"Повтор запуска?"}
  n_failed["Терминальный отказ"]
  n_original["Передать исходные страницы"]
  n_p_src{"Формат оригинала?"}
  n_p_img["Страницы / изображение"]
  n_p_txt["Текст документа"]
  n_p_model["Извлечь поля паспорта"]
  n_p_resp{"Ответ корректен?"}
  n_p_err["Ошибка попытки"]
  n_p_fields{"Поля заполнены?"}
  n_p_again["Запрос пустых полей"]
  n_p_out(["Результат профиля"])
  n_confirmed(["Доставка подтверждена"])
  n_ack -->|"ACK принят"| n_confirmed
  n_entry -->|"JSON"| n_json
  n_entry -->|"multipart"| n_upload
  n_json --> n_valid
  n_upload --> n_valid
  n_valid -->|"новый"| n_save
  n_valid -->|"ошибка ввода"| n_reject
  n_valid -->|"повтор ключа"| n_duplicate
  n_save --> n_queue
  n_save -->|"IntegrityError"| n_race
  n_race -->|"есть победитель"| n_duplicate
  n_race -->|"запись отсутствует"| n_conflict
  n_save -->|"сбой БД"| n_lost
  n_queue --> n_worker
  n_queue -->|"сбой брокера"| n_local
  n_local -->|"прямой вызов"| n_worker
  n_worker -->|"захвачена"| n_state
  n_worker -->|"локальный запуск занят"| n_localbusy
  n_worker -.->|"занята"| n_busy
  n_busy -.->|"повтор доставки"| n_worker
  n_state -->|"требует обработки"| n_begin
  n_state -->|"done"| n_already
  n_state -->|"локально · уже done"| n_localend
  n_begin --> n_hint
  n_hint -->|"тип передан"| n_explicit
  n_explicit --> n_reader
  n_reader -->|"текстовый формат"| n_office
  n_office --> n_ready
  n_ready --> n_engine
  n_engine --> n_text
  n_validate --> n_quality
  n_quality --> n_commit
  n_commit --> n_callback
  n_commit -->|"клиент читает результат"| n_read
  n_callback -->|"нет"| n_ack
  n_callback -->|"локально · без webhook"| n_localend
  n_callback -->|"да"| n_post
  n_post -->|"вызов завершён"| n_ack
  n_post -->|"локально · вызов завершён"| n_localend
  n_post -->|"транспорт / таймаут"| n_log
  n_log -->|"отказ записан"| n_ack
  n_log -->|"локально · отказ записан"| n_localend
  n_ack -.->|"потеря соединения"| n_ack
  n_ack -->|"потеря связи · лимит"| n_ackagain
  n_ack -->|"другая ошибка ACK"| n_ackagain
  n_ackagain -.->|"потеря связи"| n_ackagain
  n_ackagain -->|"попытки исчерпаны"| n_ackfail
  n_ackagain -->|"другая ошибка ACK"| n_ackfail
  n_exception --> n_errornotice
  n_errornotice -->|"URL задан"| n_failedpost
  n_errornotice -->|"без URL"| n_disposition
  n_failedpost -->|"вызов завершён"| n_disposition
  n_disposition -->|"очередь"| n_budget
  n_disposition -->|"локально"| n_localerr
  n_budget -.->|"retrying · новая попытка"| n_queue
  n_budget -->|"исчерпан бюджет"| n_failed
  n_hint -->|"тип отсутствует"| n_generic
  n_generic --> n_detect
  n_detect -->|"этот профиль"| n_engine
  n_reader -->|"кэш применим"| n_cached
  n_cached --> n_ready
  n_reader -->|"изображение / PDF"| n_original
  n_original --> n_engine
  n_p_src -->|"PDF / фото"| n_p_img
  n_p_src -->|"DOC / DOCX / TXT"| n_p_txt
  n_p_img --> n_p_model
  n_p_txt --> n_p_model
  n_p_model --> n_p_resp
  n_p_resp -->|"исходный ответ повреждён"| n_p_err
  n_p_resp -->|"структура верна"| n_p_fields
  n_p_fields -.->|"пропуск и есть бюджет"| n_p_again
  n_p_again -.->|"обновить пустые"| n_p_fields
  n_p_fields -->|"готово / лимит"| n_p_out
  n_text -->|"passport_main"| n_p_src
  n_p_err --> n_exception
  n_p_out --> n_validate
  n_reader -->|"исключение"| n_exception
  n_text -->|"исключение"| n_exception
  n_validate -->|"исключение"| n_exception
  n_commit -->|"исключение"| n_exception
  n_p_src -->|"исключение"| n_exception
  n_begin -->|"общий таймаут"| n_failed
  n_budget -->|"лимит LLM"| n_failed
  n_failed -->|"записан отказ"| n_ack
  n_failed -->|"локально · таймаут"| n_localend
  n_ackagain -->|"ACK принят"| n_confirmed
```

</details>

<details>
<summary>Шаги PipelineEngine · Паспорт, главный разворот</summary>

```mermaid
flowchart TD
  n_s0["store_original"]
  n_s1["detect_document_type"]
  n_s2["extract_entities"]
  n_s3["validate_entities"]
  n_s4["compute_quality"]
  n_s5["route_to_human_review"]
  n_s0 --> n_s1
  n_s1 --> n_s2
  n_s2 --> n_s3
  n_s3 --> n_s4
  n_s4 --> n_s5
```

</details>

<details>
<summary>Паспорт, регистрация · весь цикл</summary>

```mermaid
flowchart TD
  n_entry{"Способ загрузки?"}
  n_json["Декодировать base64"]
  n_upload["Прочитать multipart"]
  n_valid{"Запрос принят?"}
  n_reject["Отказ при приёме"]
  n_duplicate(["Уже есть запуск"])
  n_save["Оригинал и queued"]
  n_race{"Конфликт ключа"}
  n_conflict["HTTP 409"]
  n_lost["Ошибка записи в БД"]
  n_queue["Публикация в RabbitMQ"]
  n_local["Локальный обработчик"]
  n_localbusy["Запуск занят · PipelineRunBusy"]
  n_localend(["Локальный запуск завершён"])
  n_localerr["Ошибка локального запуска"]
  n_worker{"Блокировка run?"}
  n_busy["NACK и возврат"]
  n_state{"Статус запуска?"}
  n_already(["ACK готового run"])
  n_begin["Статус processing"]
  n_hint{"Явный тип?"}
  n_explicit["Предварительный профиль"]
  n_reader["Чтение по профилю"]
  n_cached["Восстановить TextVersion"]
  n_office["DOC, DOCX или TXT"]
  n_ready["Текст для профиля"]
  n_generic["Чтение для классификации"]
  n_detect["Определение типа"]
  n_engine["PipelineEngine"]
  n_text["Сохранение TextVersion"]
  n_validate["Валидация полей"]
  n_quality["Оценка качества"]
  n_commit["Версия результата и done"]
  n_callback{"Указан webhook?"}
  n_post["POST результата"]
  n_log["Записать ошибку callback"]
  n_ack(["ACK доставки"])
  n_ackagain["ACK из обработчика ошибки"]
  n_ackfail["Ошибка подтверждения"]
  n_read(["GET результата"])
  n_exception["Ошибка обработки"]
  n_errornotice{"Webhook при сбое?"}
  n_failedpost["POST pipeline_failed"]
  n_disposition["Выход из обработчика"]
  n_budget{"Повтор запуска?"}
  n_failed["Терминальный отказ"]
  n_original["Передать исходные страницы"]
  n_p_src{"Формат оригинала?"}
  n_p_img["Страницы / изображение"]
  n_p_txt["Текст документа"]
  n_p_model["Извлечь поля паспорта"]
  n_p_resp{"Ответ корректен?"}
  n_p_err["Ошибка попытки"]
  n_p_fields{"Поля заполнены?"}
  n_p_again["Запрос пустых полей"]
  n_p_out(["Результат профиля"])
  n_p_postal["Индекс по адресу"]
  n_confirmed(["Доставка подтверждена"])
  n_ack -->|"ACK принят"| n_confirmed
  n_entry -->|"JSON"| n_json
  n_entry -->|"multipart"| n_upload
  n_json --> n_valid
  n_upload --> n_valid
  n_valid -->|"новый"| n_save
  n_valid -->|"ошибка ввода"| n_reject
  n_valid -->|"повтор ключа"| n_duplicate
  n_save --> n_queue
  n_save -->|"IntegrityError"| n_race
  n_race -->|"есть победитель"| n_duplicate
  n_race -->|"запись отсутствует"| n_conflict
  n_save -->|"сбой БД"| n_lost
  n_queue --> n_worker
  n_queue -->|"сбой брокера"| n_local
  n_local -->|"прямой вызов"| n_worker
  n_worker -->|"захвачена"| n_state
  n_worker -->|"локальный запуск занят"| n_localbusy
  n_worker -.->|"занята"| n_busy
  n_busy -.->|"повтор доставки"| n_worker
  n_state -->|"требует обработки"| n_begin
  n_state -->|"done"| n_already
  n_state -->|"локально · уже done"| n_localend
  n_begin --> n_hint
  n_hint -->|"тип передан"| n_explicit
  n_explicit --> n_reader
  n_reader -->|"текстовый формат"| n_office
  n_office --> n_ready
  n_ready --> n_engine
  n_engine --> n_text
  n_validate --> n_quality
  n_quality --> n_commit
  n_commit --> n_callback
  n_commit -->|"клиент читает результат"| n_read
  n_callback -->|"нет"| n_ack
  n_callback -->|"локально · без webhook"| n_localend
  n_callback -->|"да"| n_post
  n_post -->|"вызов завершён"| n_ack
  n_post -->|"локально · вызов завершён"| n_localend
  n_post -->|"транспорт / таймаут"| n_log
  n_log -->|"отказ записан"| n_ack
  n_log -->|"локально · отказ записан"| n_localend
  n_ack -.->|"потеря соединения"| n_ack
  n_ack -->|"потеря связи · лимит"| n_ackagain
  n_ack -->|"другая ошибка ACK"| n_ackagain
  n_ackagain -.->|"потеря связи"| n_ackagain
  n_ackagain -->|"попытки исчерпаны"| n_ackfail
  n_ackagain -->|"другая ошибка ACK"| n_ackfail
  n_exception --> n_errornotice
  n_errornotice -->|"URL задан"| n_failedpost
  n_errornotice -->|"без URL"| n_disposition
  n_failedpost -->|"вызов завершён"| n_disposition
  n_disposition -->|"очередь"| n_budget
  n_disposition -->|"локально"| n_localerr
  n_budget -.->|"retrying · новая попытка"| n_queue
  n_budget -->|"исчерпан бюджет"| n_failed
  n_hint -->|"тип отсутствует"| n_generic
  n_generic --> n_detect
  n_detect -->|"этот профиль"| n_engine
  n_reader -->|"кэш применим"| n_cached
  n_cached --> n_ready
  n_reader -->|"изображение / PDF"| n_original
  n_original --> n_engine
  n_p_src -->|"PDF / фото"| n_p_img
  n_p_src -->|"DOC / DOCX / TXT"| n_p_txt
  n_p_img --> n_p_model
  n_p_txt --> n_p_model
  n_p_model --> n_p_resp
  n_p_resp -->|"исходный ответ повреждён"| n_p_err
  n_p_resp -->|"структура верна"| n_p_fields
  n_p_fields -.->|"пропуск и есть бюджет"| n_p_again
  n_p_again -.->|"обновить пустые"| n_p_fields
  n_p_fields -->|"готово / лимит"| n_p_postal
  n_p_postal --> n_p_out
  n_text -->|"passport_registration"| n_p_src
  n_p_err --> n_exception
  n_p_out --> n_validate
  n_reader -->|"исключение"| n_exception
  n_text -->|"исключение"| n_exception
  n_validate -->|"исключение"| n_exception
  n_commit -->|"исключение"| n_exception
  n_p_src -->|"исключение"| n_exception
  n_begin -->|"общий таймаут"| n_failed
  n_budget -->|"лимит LLM"| n_failed
  n_failed -->|"записан отказ"| n_ack
  n_failed -->|"локально · таймаут"| n_localend
  n_ackagain -->|"ACK принят"| n_confirmed
```

</details>

<details>
<summary>Шаги PipelineEngine · Паспорт, регистрация</summary>

```mermaid
flowchart TD
  n_s0["store_original"]
  n_s1["detect_document_type"]
  n_s2["extract_entities"]
  n_s3["validate_entities"]
  n_s4["compute_quality"]
  n_s5["route_to_human_review"]
  n_s0 --> n_s1
  n_s1 --> n_s2
  n_s2 --> n_s3
  n_s3 --> n_s4
  n_s4 --> n_s5
```

</details>

<details>
<summary>Акт завершения процедуры · весь цикл</summary>

```mermaid
flowchart TD
  n_entry{"Способ загрузки?"}
  n_json["Декодировать base64"]
  n_upload["Прочитать multipart"]
  n_valid{"Запрос принят?"}
  n_reject["Отказ при приёме"]
  n_duplicate(["Уже есть запуск"])
  n_save["Оригинал и queued"]
  n_race{"Конфликт ключа"}
  n_conflict["HTTP 409"]
  n_lost["Ошибка записи в БД"]
  n_queue["Публикация в RabbitMQ"]
  n_local["Локальный обработчик"]
  n_localbusy["Запуск занят · PipelineRunBusy"]
  n_localend(["Локальный запуск завершён"])
  n_localerr["Ошибка локального запуска"]
  n_worker{"Блокировка run?"}
  n_busy["NACK и возврат"]
  n_state{"Статус запуска?"}
  n_already(["ACK готового run"])
  n_begin["Статус processing"]
  n_hint{"Явный тип?"}
  n_explicit["Предварительный профиль"]
  n_reader["Чтение по профилю"]
  n_cached["Восстановить TextVersion"]
  n_pdf{"Текстовый слой PDF?"}
  n_vision["RouterAI OCR"]
  n_tess["Tesseract"]
  n_office["DOC, DOCX или TXT"]
  n_ready["Текст для профиля"]
  n_engine["PipelineEngine"]
  n_text["Сохранение TextVersion"]
  n_validate["Валидация полей"]
  n_quality["Оценка качества"]
  n_commit["Версия результата и done"]
  n_callback{"Указан webhook?"}
  n_post["POST результата"]
  n_log["Записать ошибку callback"]
  n_ack(["ACK доставки"])
  n_ackagain["ACK из обработчика ошибки"]
  n_ackfail["Ошибка подтверждения"]
  n_read(["GET результата"])
  n_exception["Ошибка обработки"]
  n_errornotice{"Webhook при сбое?"}
  n_failedpost["POST pipeline_failed"]
  n_disposition["Выход из обработчика"]
  n_budget{"Повтор запуска?"}
  n_failed["Терминальный отказ"]
  n_p_src["Текст акта"]
  n_p_llm["Извлечение с цитатами"]
  n_p_trans{"Есть переход РД → РИ?"}
  n_p_date{"Указан срок?"}
  n_p_calc["Расчёт срока"]
  n_p_term["Срок из акта"]
  n_p_release["Условия освобождения"]
  n_p_out(["Результат и причины сверки"])
  n_confirmed(["Доставка подтверждена"])
  n_ack -->|"ACK принят"| n_confirmed
  n_entry -->|"JSON"| n_json
  n_entry -->|"multipart"| n_upload
  n_json --> n_valid
  n_upload --> n_valid
  n_valid -->|"новый"| n_save
  n_valid -->|"ошибка ввода"| n_reject
  n_valid -->|"повтор ключа"| n_duplicate
  n_save --> n_queue
  n_save -->|"IntegrityError"| n_race
  n_race -->|"есть победитель"| n_duplicate
  n_race -->|"запись отсутствует"| n_conflict
  n_save -->|"сбой БД"| n_lost
  n_queue --> n_worker
  n_queue -->|"сбой брокера"| n_local
  n_local -->|"прямой вызов"| n_worker
  n_worker -->|"захвачена"| n_state
  n_worker -->|"локальный запуск занят"| n_localbusy
  n_worker -.->|"занята"| n_busy
  n_busy -.->|"повтор доставки"| n_worker
  n_state -->|"требует обработки"| n_begin
  n_state -->|"done"| n_already
  n_state -->|"локально · уже done"| n_localend
  n_begin --> n_hint
  n_hint -->|"тип передан"| n_explicit
  n_explicit --> n_reader
  n_reader -->|"PDF"| n_pdf
  n_reader -->|"текстовый формат"| n_office
  n_pdf -->|"извлечён текст"| n_ready
  n_office --> n_ready
  n_ready --> n_engine
  n_engine --> n_text
  n_validate --> n_quality
  n_quality --> n_commit
  n_commit --> n_callback
  n_commit -->|"клиент читает результат"| n_read
  n_callback -->|"нет"| n_ack
  n_callback -->|"локально · без webhook"| n_localend
  n_callback -->|"да"| n_post
  n_post -->|"вызов завершён"| n_ack
  n_post -->|"локально · вызов завершён"| n_localend
  n_post -->|"транспорт / таймаут"| n_log
  n_log -->|"отказ записан"| n_ack
  n_log -->|"локально · отказ записан"| n_localend
  n_ack -.->|"потеря соединения"| n_ack
  n_ack -->|"потеря связи · лимит"| n_ackagain
  n_ack -->|"другая ошибка ACK"| n_ackagain
  n_ackagain -.->|"потеря связи"| n_ackagain
  n_ackagain -->|"попытки исчерпаны"| n_ackfail
  n_ackagain -->|"другая ошибка ACK"| n_ackfail
  n_exception --> n_errornotice
  n_errornotice -->|"URL задан"| n_failedpost
  n_errornotice -->|"без URL"| n_disposition
  n_failedpost -->|"вызов завершён"| n_disposition
  n_disposition -->|"очередь"| n_budget
  n_disposition -->|"локально"| n_localerr
  n_budget -.->|"retrying · новая попытка"| n_queue
  n_budget -->|"исчерпан бюджет"| n_failed
  n_reader -->|"кэш применим"| n_cached
  n_cached --> n_ready
  n_reader -->|"изображение"| n_vision
  n_pdf -->|"нужен OCR"| n_vision
  n_vision -->|"есть текст"| n_ready
  n_vision -.->|"сбой / пусто"| n_tess
  n_tess -->|"результат OCR"| n_ready
  n_p_src --> n_p_llm
  n_p_llm --> n_p_trans
  n_p_trans -->|"да"| n_p_date
  n_p_trans -->|"нет"| n_p_release
  n_p_date -->|"явно"| n_p_term
  n_p_date -->|"расчёт применим"| n_p_calc
  n_p_calc --> n_p_release
  n_p_term --> n_p_release
  n_p_release --> n_p_out
  n_text -->|"procedure_completion"| n_p_src
  n_p_out --> n_validate
  n_reader -->|"исключение"| n_exception
  n_text -->|"исключение"| n_exception
  n_validate -->|"исключение"| n_exception
  n_commit -->|"исключение"| n_exception
  n_p_src -->|"исключение"| n_exception
  n_begin -->|"общий таймаут"| n_failed
  n_budget -->|"лимит LLM"| n_failed
  n_failed -->|"записан отказ"| n_ack
  n_failed -->|"локально · таймаут"| n_localend
  n_ackagain -->|"ACK принят"| n_confirmed
```

</details>

<details>
<summary>Шаги PipelineEngine · Акт завершения процедуры</summary>

```mermaid
flowchart TD
  n_s0["store_original"]
  n_s1["detect_document_type"]
  n_s2["extract_entities"]
  n_s3["validate_entities"]
  n_s4["compute_quality"]
  n_s5["route_to_human_review"]
  n_s0 --> n_s1
  n_s1 --> n_s2
  n_s2 --> n_s3
  n_s3 --> n_s4
  n_s4 --> n_s5
```

</details>

<details>
<summary>Заявление о включении требования · весь цикл</summary>

```mermaid
flowchart TD
  n_entry{"Способ загрузки?"}
  n_json["Декодировать base64"]
  n_upload["Прочитать multipart"]
  n_valid{"Запрос принят?"}
  n_reject["Отказ при приёме"]
  n_duplicate(["Уже есть запуск"])
  n_save["Оригинал и queued"]
  n_race{"Конфликт ключа"}
  n_conflict["HTTP 409"]
  n_lost["Ошибка записи в БД"]
  n_queue["Публикация в RabbitMQ"]
  n_local["Локальный обработчик"]
  n_localbusy["Запуск занят · PipelineRunBusy"]
  n_localend(["Локальный запуск завершён"])
  n_localerr["Ошибка локального запуска"]
  n_worker{"Блокировка run?"}
  n_busy["NACK и возврат"]
  n_state{"Статус запуска?"}
  n_already(["ACK готового run"])
  n_begin["Статус processing"]
  n_hint{"Явный тип?"}
  n_explicit["Предварительный профиль"]
  n_reader["Чтение по профилю"]
  n_cached["Восстановить TextVersion"]
  n_pdf{"Текстовый слой PDF?"}
  n_vision["RouterAI OCR"]
  n_tess["Tesseract"]
  n_office["DOC, DOCX или TXT"]
  n_ready["Текст для профиля"]
  n_generic["Чтение для классификации"]
  n_detect["Определение типа"]
  n_engine["PipelineEngine"]
  n_text["Сохранение TextVersion"]
  n_validate["Валидация полей"]
  n_quality["Оценка качества"]
  n_commit["Версия результата и done"]
  n_callback{"Указан webhook?"}
  n_post["POST результата"]
  n_log["Записать ошибку callback"]
  n_ack(["ACK доставки"])
  n_ackagain["ACK из обработчика ошибки"]
  n_ackfail["Ошибка подтверждения"]
  n_read(["GET результата"])
  n_exception["Ошибка обработки"]
  n_errornotice{"Webhook при сбое?"}
  n_failedpost["POST pipeline_failed"]
  n_disposition["Выход из обработчика"]
  n_budget{"Повтор запуска?"}
  n_failed["Терминальный отказ"]
  n_p_kind{"Кто кредитор?"}
  n_p_tax["Налоговое требование"]
  n_p_ordinary["Обычный кредитор"]
  n_p_fields["Кредитор, сумма, основания"]
  n_p_inn["Сверка ИНН"]
  n_p_missing{"Обязательные поля?"}
  n_p_retry["Запрос пустых полей"]
  n_p_done(["Поля требования"])
  n_confirmed(["Доставка подтверждена"])
  n_ack -->|"ACK принят"| n_confirmed
  n_entry -->|"JSON"| n_json
  n_entry -->|"multipart"| n_upload
  n_json --> n_valid
  n_upload --> n_valid
  n_valid -->|"новый"| n_save
  n_valid -->|"ошибка ввода"| n_reject
  n_valid -->|"повтор ключа"| n_duplicate
  n_save --> n_queue
  n_save -->|"IntegrityError"| n_race
  n_race -->|"есть победитель"| n_duplicate
  n_race -->|"запись отсутствует"| n_conflict
  n_save -->|"сбой БД"| n_lost
  n_queue --> n_worker
  n_queue -->|"сбой брокера"| n_local
  n_local -->|"прямой вызов"| n_worker
  n_worker -->|"захвачена"| n_state
  n_worker -->|"локальный запуск занят"| n_localbusy
  n_worker -.->|"занята"| n_busy
  n_busy -.->|"повтор доставки"| n_worker
  n_state -->|"требует обработки"| n_begin
  n_state -->|"done"| n_already
  n_state -->|"локально · уже done"| n_localend
  n_begin --> n_hint
  n_hint -->|"тип передан"| n_explicit
  n_explicit --> n_reader
  n_reader -->|"PDF"| n_pdf
  n_reader -->|"текстовый формат"| n_office
  n_pdf -->|"извлечён текст"| n_ready
  n_office --> n_ready
  n_ready --> n_engine
  n_engine --> n_text
  n_validate --> n_quality
  n_quality --> n_commit
  n_commit --> n_callback
  n_commit -->|"клиент читает результат"| n_read
  n_callback -->|"нет"| n_ack
  n_callback -->|"локально · без webhook"| n_localend
  n_callback -->|"да"| n_post
  n_post -->|"вызов завершён"| n_ack
  n_post -->|"локально · вызов завершён"| n_localend
  n_post -->|"транспорт / таймаут"| n_log
  n_log -->|"отказ записан"| n_ack
  n_log -->|"локально · отказ записан"| n_localend
  n_ack -.->|"потеря соединения"| n_ack
  n_ack -->|"потеря связи · лимит"| n_ackagain
  n_ack -->|"другая ошибка ACK"| n_ackagain
  n_ackagain -.->|"потеря связи"| n_ackagain
  n_ackagain -->|"попытки исчерпаны"| n_ackfail
  n_ackagain -->|"другая ошибка ACK"| n_ackfail
  n_exception --> n_errornotice
  n_errornotice -->|"URL задан"| n_failedpost
  n_errornotice -->|"без URL"| n_disposition
  n_failedpost -->|"вызов завершён"| n_disposition
  n_disposition -->|"очередь"| n_budget
  n_disposition -->|"локально"| n_localerr
  n_budget -.->|"retrying · новая попытка"| n_queue
  n_budget -->|"исчерпан бюджет"| n_failed
  n_hint -->|"тип отсутствует"| n_generic
  n_generic --> n_detect
  n_detect -->|"этот профиль"| n_engine
  n_reader -->|"кэш применим"| n_cached
  n_cached --> n_ready
  n_reader -->|"изображение"| n_vision
  n_pdf -->|"нужен OCR"| n_vision
  n_vision -->|"есть текст"| n_ready
  n_vision -.->|"сбой / пусто"| n_tess
  n_tess -->|"результат OCR"| n_ready
  n_p_kind -->|"налоговый орган"| n_p_tax
  n_p_kind -->|"другой"| n_p_ordinary
  n_p_tax --> n_p_fields
  n_p_ordinary --> n_p_fields
  n_p_fields --> n_p_inn
  n_p_inn --> n_p_missing
  n_p_missing -.->|"есть пропуски и бюджет"| n_p_retry
  n_p_retry -.->|"проверить ответ"| n_p_missing
  n_p_missing -->|"заполнено / лимит"| n_p_done
  n_text -->|"rtk"| n_p_kind
  n_p_done --> n_validate
  n_reader -->|"исключение"| n_exception
  n_text -->|"исключение"| n_exception
  n_validate -->|"исключение"| n_exception
  n_commit -->|"исключение"| n_exception
  n_p_kind -->|"исключение"| n_exception
  n_begin -->|"общий таймаут"| n_failed
  n_budget -->|"лимит LLM"| n_failed
  n_failed -->|"записан отказ"| n_ack
  n_failed -->|"локально · таймаут"| n_localend
  n_ackagain -->|"ACK принят"| n_confirmed
```

</details>

<details>
<summary>Шаги PipelineEngine · Заявление о включении требования</summary>

```mermaid
flowchart TD
  n_s0["store_original"]
  n_s1["detect_document_type"]
  n_s2["extract_entities"]
  n_s3["validate_entities"]
  n_s4["compute_quality"]
  n_s5["route_to_human_review"]
  n_s0 --> n_s1
  n_s1 --> n_s2
  n_s2 --> n_s3
  n_s3 --> n_s4
  n_s4 --> n_s5
```

</details>

<details>
<summary>Рассмотрение требований · весь цикл</summary>

```mermaid
flowchart TD
  n_entry{"Способ загрузки?"}
  n_json["Декодировать base64"]
  n_upload["Прочитать multipart"]
  n_valid{"Запрос принят?"}
  n_reject["Отказ при приёме"]
  n_duplicate(["Уже есть запуск"])
  n_save["Оригинал и queued"]
  n_race{"Конфликт ключа"}
  n_conflict["HTTP 409"]
  n_lost["Ошибка записи в БД"]
  n_queue["Публикация в RabbitMQ"]
  n_local["Локальный обработчик"]
  n_localbusy["Запуск занят · PipelineRunBusy"]
  n_localend(["Локальный запуск завершён"])
  n_localerr["Ошибка локального запуска"]
  n_worker{"Блокировка run?"}
  n_busy["NACK и возврат"]
  n_state{"Статус запуска?"}
  n_already(["ACK готового run"])
  n_begin["Статус processing"]
  n_hint{"Явный тип?"}
  n_explicit["Предварительный профиль"]
  n_reader["Чтение по профилю"]
  n_cached["Восстановить TextVersion"]
  n_pdf{"Текстовый слой PDF?"}
  n_vision["RouterAI OCR"]
  n_tess["Tesseract"]
  n_office["DOC, DOCX или TXT"]
  n_ready["Текст для профиля"]
  n_generic["Чтение для классификации"]
  n_detect["Определение типа"]
  n_engine["PipelineEngine"]
  n_text["Сохранение TextVersion"]
  n_validate["Валидация полей"]
  n_quality["Оценка качества"]
  n_commit["Версия результата и done"]
  n_callback{"Указан webhook?"}
  n_post["POST результата"]
  n_log["Записать ошибку callback"]
  n_ack(["ACK доставки"])
  n_ackagain["ACK из обработчика ошибки"]
  n_ackfail["Ошибка подтверждения"]
  n_read(["GET результата"])
  n_exception["Ошибка обработки"]
  n_errornotice{"Webhook при сбое?"}
  n_failedpost["POST pipeline_failed"]
  n_disposition["Выход из обработчика"]
  n_budget{"Повтор запуска?"}
  n_failed["Терминальный отказ"]
  n_p_head["Шапка и номер дела"]
  n_p_agent["Извлечение по акту"]
  n_p_dates{"Заседание назначено?"}
  n_p_date["Дата из акта"]
  n_p_none["Пустая дата"]
  n_p_fields{"Остались пропуски?"}
  n_p_again["Адресный повтор"]
  n_p_end(["Нормализация результата"])
  n_confirmed(["Доставка подтверждена"])
  n_ack -->|"ACK принят"| n_confirmed
  n_entry -->|"JSON"| n_json
  n_entry -->|"multipart"| n_upload
  n_json --> n_valid
  n_upload --> n_valid
  n_valid -->|"новый"| n_save
  n_valid -->|"ошибка ввода"| n_reject
  n_valid -->|"повтор ключа"| n_duplicate
  n_save --> n_queue
  n_save -->|"IntegrityError"| n_race
  n_race -->|"есть победитель"| n_duplicate
  n_race -->|"запись отсутствует"| n_conflict
  n_save -->|"сбой БД"| n_lost
  n_queue --> n_worker
  n_queue -->|"сбой брокера"| n_local
  n_local -->|"прямой вызов"| n_worker
  n_worker -->|"захвачена"| n_state
  n_worker -->|"локальный запуск занят"| n_localbusy
  n_worker -.->|"занята"| n_busy
  n_busy -.->|"повтор доставки"| n_worker
  n_state -->|"требует обработки"| n_begin
  n_state -->|"done"| n_already
  n_state -->|"локально · уже done"| n_localend
  n_begin --> n_hint
  n_hint -->|"тип передан"| n_explicit
  n_explicit --> n_reader
  n_reader -->|"PDF"| n_pdf
  n_reader -->|"текстовый формат"| n_office
  n_pdf -->|"извлечён текст"| n_ready
  n_office --> n_ready
  n_ready --> n_engine
  n_engine --> n_text
  n_validate --> n_quality
  n_quality --> n_commit
  n_commit --> n_callback
  n_commit -->|"клиент читает результат"| n_read
  n_callback -->|"нет"| n_ack
  n_callback -->|"локально · без webhook"| n_localend
  n_callback -->|"да"| n_post
  n_post -->|"вызов завершён"| n_ack
  n_post -->|"локально · вызов завершён"| n_localend
  n_post -->|"транспорт / таймаут"| n_log
  n_log -->|"отказ записан"| n_ack
  n_log -->|"локально · отказ записан"| n_localend
  n_ack -.->|"потеря соединения"| n_ack
  n_ack -->|"потеря связи · лимит"| n_ackagain
  n_ack -->|"другая ошибка ACK"| n_ackagain
  n_ackagain -.->|"потеря связи"| n_ackagain
  n_ackagain -->|"попытки исчерпаны"| n_ackfail
  n_ackagain -->|"другая ошибка ACK"| n_ackfail
  n_exception --> n_errornotice
  n_errornotice -->|"URL задан"| n_failedpost
  n_errornotice -->|"без URL"| n_disposition
  n_failedpost -->|"вызов завершён"| n_disposition
  n_disposition -->|"очередь"| n_budget
  n_disposition -->|"локально"| n_localerr
  n_budget -.->|"retrying · новая попытка"| n_queue
  n_budget -->|"исчерпан бюджет"| n_failed
  n_hint -->|"тип отсутствует"| n_generic
  n_generic --> n_detect
  n_detect -->|"этот профиль"| n_engine
  n_reader -->|"кэш применим"| n_cached
  n_cached --> n_ready
  n_reader -->|"изображение"| n_vision
  n_pdf -->|"нужен OCR"| n_vision
  n_vision -->|"есть текст"| n_ready
  n_vision -.->|"сбой / пусто"| n_tess
  n_tess -->|"результат OCR"| n_ready
  n_p_head --> n_p_agent
  n_p_agent --> n_p_dates
  n_p_dates -->|"явно"| n_p_date
  n_p_dates -->|"нет основания"| n_p_none
  n_p_date --> n_p_fields
  n_p_none --> n_p_fields
  n_p_fields -.->|"есть бюджет"| n_p_again
  n_p_again -.->|"перепроверить"| n_p_fields
  n_p_fields -->|"готово / лимит"| n_p_end
  n_text -->|"rtk2"| n_p_head
  n_p_end --> n_validate
  n_reader -->|"исключение"| n_exception
  n_text -->|"исключение"| n_exception
  n_validate -->|"исключение"| n_exception
  n_commit -->|"исключение"| n_exception
  n_p_head -->|"исключение"| n_exception
  n_begin -->|"общий таймаут"| n_failed
  n_budget -->|"лимит LLM"| n_failed
  n_failed -->|"записан отказ"| n_ack
  n_failed -->|"локально · таймаут"| n_localend
  n_ackagain -->|"ACK принят"| n_confirmed
```

</details>

<details>
<summary>Шаги PipelineEngine · Рассмотрение требований</summary>

```mermaid
flowchart TD
  n_s0["store_original"]
  n_s1["detect_document_type"]
  n_s2["extract_entities"]
  n_s3["validate_entities"]
  n_s4["compute_quality"]
  n_s5["route_to_human_review"]
  n_s0 --> n_s1
  n_s1 --> n_s2
  n_s2 --> n_s3
  n_s3 --> n_s4
  n_s4 --> n_s5
```

</details>

<details>
<summary>Включение в реестр (ЕФРСБ) · весь цикл</summary>

```mermaid
flowchart TD
  n_entry{"Способ загрузки?"}
  n_json["Декодировать base64"]
  n_upload["Прочитать multipart"]
  n_valid{"Запрос принят?"}
  n_reject["Отказ при приёме"]
  n_duplicate(["Уже есть запуск"])
  n_save["Оригинал и queued"]
  n_race{"Конфликт ключа"}
  n_conflict["HTTP 409"]
  n_lost["Ошибка записи в БД"]
  n_queue["Публикация в RabbitMQ"]
  n_local["Локальный обработчик"]
  n_localbusy["Запуск занят · PipelineRunBusy"]
  n_localend(["Локальный запуск завершён"])
  n_localerr["Ошибка локального запуска"]
  n_worker{"Блокировка run?"}
  n_busy["NACK и возврат"]
  n_state{"Статус запуска?"}
  n_already(["ACK готового run"])
  n_begin["Статус processing"]
  n_hint{"Явный тип?"}
  n_explicit["Предварительный профиль"]
  n_reader["Чтение по профилю"]
  n_cached["Восстановить TextVersion"]
  n_pdf{"Текстовый слой PDF?"}
  n_vision["RouterAI OCR"]
  n_tess["Tesseract"]
  n_office["DOC, DOCX или TXT"]
  n_ready["Текст для профиля"]
  n_generic["Чтение для классификации"]
  n_detect["Определение типа"]
  n_engine["PipelineEngine"]
  n_text["Сохранение TextVersion"]
  n_validate["Валидация полей"]
  n_quality["Оценка качества"]
  n_commit["Версия результата и done"]
  n_callback{"Указан webhook?"}
  n_post["POST результата"]
  n_log["Записать ошибку callback"]
  n_ack(["ACK доставки"])
  n_ackagain["ACK из обработчика ошибки"]
  n_ackfail["Ошибка подтверждения"]
  n_read(["GET результата"])
  n_exception["Ошибка обработки"]
  n_errornotice{"Webhook при сбое?"}
  n_failedpost["POST pipeline_failed"]
  n_disposition["Выход из обработчика"]
  n_budget{"Повтор запуска?"}
  n_failed["Терминальный отказ"]
  n_p_candidates["Кандидаты и выдержки"]
  n_p_verify{"Подтверждено JEV?"}
  n_p_keep["Принять значение"]
  n_p_argon["Уточнить в Argon"]
  n_p_claims["Разобрать требования"]
  n_p_money{"Сумма подтверждена?"}
  n_p_again["Уточнить сумму строки"]
  n_p_proof(["Валидация РТК-3"])
  n_confirmed(["Доставка подтверждена"])
  n_ack -->|"ACK принят"| n_confirmed
  n_entry -->|"JSON"| n_json
  n_entry -->|"multipart"| n_upload
  n_json --> n_valid
  n_upload --> n_valid
  n_valid -->|"новый"| n_save
  n_valid -->|"ошибка ввода"| n_reject
  n_valid -->|"повтор ключа"| n_duplicate
  n_save --> n_queue
  n_save -->|"IntegrityError"| n_race
  n_race -->|"есть победитель"| n_duplicate
  n_race -->|"запись отсутствует"| n_conflict
  n_save -->|"сбой БД"| n_lost
  n_queue --> n_worker
  n_queue -->|"сбой брокера"| n_local
  n_local -->|"прямой вызов"| n_worker
  n_worker -->|"захвачена"| n_state
  n_worker -->|"локальный запуск занят"| n_localbusy
  n_worker -.->|"занята"| n_busy
  n_busy -.->|"повтор доставки"| n_worker
  n_state -->|"требует обработки"| n_begin
  n_state -->|"done"| n_already
  n_state -->|"локально · уже done"| n_localend
  n_begin --> n_hint
  n_hint -->|"тип передан"| n_explicit
  n_explicit --> n_reader
  n_reader -->|"PDF"| n_pdf
  n_reader -->|"текстовый формат"| n_office
  n_pdf -->|"извлечён текст"| n_ready
  n_office --> n_ready
  n_ready --> n_engine
  n_engine --> n_text
  n_validate --> n_quality
  n_quality --> n_commit
  n_commit --> n_callback
  n_commit -->|"клиент читает результат"| n_read
  n_callback -->|"нет"| n_ack
  n_callback -->|"локально · без webhook"| n_localend
  n_callback -->|"да"| n_post
  n_post -->|"вызов завершён"| n_ack
  n_post -->|"локально · вызов завершён"| n_localend
  n_post -->|"транспорт / таймаут"| n_log
  n_log -->|"отказ записан"| n_ack
  n_log -->|"локально · отказ записан"| n_localend
  n_ack -.->|"потеря соединения"| n_ack
  n_ack -->|"потеря связи · лимит"| n_ackagain
  n_ack -->|"другая ошибка ACK"| n_ackagain
  n_ackagain -.->|"потеря связи"| n_ackagain
  n_ackagain -->|"попытки исчерпаны"| n_ackfail
  n_ackagain -->|"другая ошибка ACK"| n_ackfail
  n_exception --> n_errornotice
  n_errornotice -->|"URL задан"| n_failedpost
  n_errornotice -->|"без URL"| n_disposition
  n_failedpost -->|"вызов завершён"| n_disposition
  n_disposition -->|"очередь"| n_budget
  n_disposition -->|"локально"| n_localerr
  n_budget -.->|"retrying · новая попытка"| n_queue
  n_budget -->|"исчерпан бюджет"| n_failed
  n_hint -->|"тип отсутствует"| n_generic
  n_generic --> n_detect
  n_detect -->|"этот профиль"| n_engine
  n_reader -->|"кэш применим"| n_cached
  n_cached --> n_ready
  n_reader -->|"изображение"| n_vision
  n_pdf -->|"нужен OCR"| n_vision
  n_vision -->|"есть текст"| n_ready
  n_vision -.->|"сбой / пусто"| n_tess
  n_tess -->|"результат OCR"| n_ready
  n_p_candidates --> n_p_verify
  n_p_verify -->|"да"| n_p_keep
  n_p_verify -->|"нет / нет кандидата"| n_p_argon
  n_p_keep --> n_p_claims
  n_p_argon --> n_p_claims
  n_p_claims --> n_p_money
  n_p_money -->|"да"| n_p_proof
  n_p_money -.->|"требуется уточнение"| n_p_again
  n_p_again -->|"сумма / нет опоры"| n_p_proof
  n_text -->|"rtk3"| n_p_candidates
  n_p_proof --> n_validate
  n_reader -->|"исключение"| n_exception
  n_text -->|"исключение"| n_exception
  n_validate -->|"исключение"| n_exception
  n_commit -->|"исключение"| n_exception
  n_p_candidates -->|"исключение"| n_exception
  n_begin -->|"общий таймаут"| n_failed
  n_budget -->|"лимит LLM"| n_failed
  n_failed -->|"записан отказ"| n_ack
  n_failed -->|"локально · таймаут"| n_localend
  n_ackagain -->|"ACK принят"| n_confirmed
```

</details>

<details>
<summary>Шаги PipelineEngine · Включение в реестр (ЕФРСБ)</summary>

```mermaid
flowchart TD
  n_s0["store_original"]
  n_s1["detect_document_type"]
  n_s2["extract_entities"]
  n_s3["validate_entities"]
  n_s4["compute_quality"]
  n_s5["route_to_human_review"]
  n_s0 --> n_s1
  n_s1 --> n_s2
  n_s2 --> n_s3
  n_s3 --> n_s4
  n_s4 --> n_s5
```

</details>

<details>
<summary>Неизвестный документ · весь цикл</summary>

```mermaid
flowchart TD
  n_entry{"Способ загрузки?"}
  n_json["Декодировать base64"]
  n_upload["Прочитать multipart"]
  n_valid{"Запрос принят?"}
  n_reject["Отказ при приёме"]
  n_duplicate(["Уже есть запуск"])
  n_save["Оригинал и queued"]
  n_race{"Конфликт ключа"}
  n_conflict["HTTP 409"]
  n_lost["Ошибка записи в БД"]
  n_queue["Публикация в RabbitMQ"]
  n_local["Локальный обработчик"]
  n_localbusy["Запуск занят · PipelineRunBusy"]
  n_localend(["Локальный запуск завершён"])
  n_localerr["Ошибка локального запуска"]
  n_worker{"Блокировка run?"}
  n_busy["NACK и возврат"]
  n_state{"Статус запуска?"}
  n_already(["ACK готового run"])
  n_begin["Статус processing"]
  n_hint{"Явный тип?"}
  n_explicit["Предварительный профиль"]
  n_reader["Чтение по профилю"]
  n_cached["Восстановить TextVersion"]
  n_pdf{"Текстовый слой PDF?"}
  n_vision["RouterAI OCR"]
  n_tess["Tesseract"]
  n_office["DOC, DOCX или TXT"]
  n_ready["Текст для профиля"]
  n_generic["Чтение для классификации"]
  n_detect["Определение типа"]
  n_engine["PipelineEngine"]
  n_text["Сохранение TextVersion"]
  n_validate["Валидация полей"]
  n_quality["Оценка качества"]
  n_commit["Версия результата и done"]
  n_callback{"Указан webhook?"}
  n_post["POST результата"]
  n_log["Записать ошибку callback"]
  n_ack(["ACK доставки"])
  n_ackagain["ACK из обработчика ошибки"]
  n_ackfail["Ошибка подтверждения"]
  n_read(["GET результата"])
  n_exception["Ошибка обработки"]
  n_errornotice{"Webhook при сбое?"}
  n_failedpost["POST pipeline_failed"]
  n_disposition["Выход из обработчика"]
  n_budget{"Повтор запуска?"}
  n_failed["Терминальный отказ"]
  n_p_source{"Откуда тип unknown?"}
  n_p_explicit["Явный unknown"]
  n_p_fallback["Результат классификации"]
  n_p_profile["Профиль без предметных полей"]
  n_p_service["Служебные поля"]
  n_p_out(["Качество и выдача"])
  n_confirmed(["Доставка подтверждена"])
  n_ack -->|"ACK принят"| n_confirmed
  n_entry -->|"JSON"| n_json
  n_entry -->|"multipart"| n_upload
  n_json --> n_valid
  n_upload --> n_valid
  n_valid -->|"новый"| n_save
  n_valid -->|"ошибка ввода"| n_reject
  n_valid -->|"повтор ключа"| n_duplicate
  n_save --> n_queue
  n_save -->|"IntegrityError"| n_race
  n_race -->|"есть победитель"| n_duplicate
  n_race -->|"запись отсутствует"| n_conflict
  n_save -->|"сбой БД"| n_lost
  n_queue --> n_worker
  n_queue -->|"сбой брокера"| n_local
  n_local -->|"прямой вызов"| n_worker
  n_worker -->|"захвачена"| n_state
  n_worker -->|"локальный запуск занят"| n_localbusy
  n_worker -.->|"занята"| n_busy
  n_busy -.->|"повтор доставки"| n_worker
  n_state -->|"требует обработки"| n_begin
  n_state -->|"done"| n_already
  n_state -->|"локально · уже done"| n_localend
  n_begin --> n_hint
  n_hint -->|"тип передан"| n_explicit
  n_explicit --> n_reader
  n_reader -->|"PDF"| n_pdf
  n_reader -->|"текстовый формат"| n_office
  n_pdf -->|"извлечён текст"| n_ready
  n_office --> n_ready
  n_ready --> n_engine
  n_engine --> n_text
  n_validate --> n_quality
  n_quality --> n_commit
  n_commit --> n_callback
  n_commit -->|"клиент читает результат"| n_read
  n_callback -->|"нет"| n_ack
  n_callback -->|"локально · без webhook"| n_localend
  n_callback -->|"да"| n_post
  n_post -->|"вызов завершён"| n_ack
  n_post -->|"локально · вызов завершён"| n_localend
  n_post -->|"транспорт / таймаут"| n_log
  n_log -->|"отказ записан"| n_ack
  n_log -->|"локально · отказ записан"| n_localend
  n_ack -.->|"потеря соединения"| n_ack
  n_ack -->|"потеря связи · лимит"| n_ackagain
  n_ack -->|"другая ошибка ACK"| n_ackagain
  n_ackagain -.->|"потеря связи"| n_ackagain
  n_ackagain -->|"попытки исчерпаны"| n_ackfail
  n_ackagain -->|"другая ошибка ACK"| n_ackfail
  n_exception --> n_errornotice
  n_errornotice -->|"URL задан"| n_failedpost
  n_errornotice -->|"без URL"| n_disposition
  n_failedpost -->|"вызов завершён"| n_disposition
  n_disposition -->|"очередь"| n_budget
  n_disposition -->|"локально"| n_localerr
  n_budget -.->|"retrying · новая попытка"| n_queue
  n_budget -->|"исчерпан бюджет"| n_failed
  n_hint -->|"тип отсутствует"| n_generic
  n_generic --> n_detect
  n_detect -->|"этот профиль"| n_engine
  n_reader -->|"кэш применим"| n_cached
  n_cached --> n_ready
  n_reader -->|"изображение"| n_vision
  n_pdf -->|"нужен OCR"| n_vision
  n_vision -->|"есть текст"| n_ready
  n_vision -.->|"сбой / пусто"| n_tess
  n_tess -->|"результат OCR"| n_ready
  n_p_source -->|"передан в API"| n_p_explicit
  n_p_source -->|"тип не определён"| n_p_fallback
  n_p_explicit --> n_p_profile
  n_p_fallback --> n_p_profile
  n_p_profile --> n_p_service
  n_p_service --> n_p_out
  n_text -->|"unknown"| n_p_source
  n_p_out --> n_validate
  n_reader -->|"исключение"| n_exception
  n_text -->|"исключение"| n_exception
  n_validate -->|"исключение"| n_exception
  n_commit -->|"исключение"| n_exception
  n_p_source -->|"исключение"| n_exception
  n_begin -->|"общий таймаут"| n_failed
  n_budget -->|"лимит LLM"| n_failed
  n_failed -->|"записан отказ"| n_ack
  n_failed -->|"локально · таймаут"| n_localend
  n_ackagain -->|"ACK принят"| n_confirmed
```

</details>

<details>
<summary>Шаги PipelineEngine · Неизвестный документ</summary>

```mermaid
flowchart TD
  n_s0["store_original"]
  n_s1["compute_quality"]
  n_s2["route_to_human_review"]
  n_s0 --> n_s1
  n_s1 --> n_s2
```

</details>


### Переходы в исходном коде

В HTML откройте «Развилки кода», выберите функцию и переход. Граф строится по инструкциям Python из Dockerfile и таблицам исключений. Циклические маршруты можно проходить повторно.

<details><summary>Индекс файлов Git и синтаксических точек управления</summary>

| Файл | Точки | Функции и вложенные области | Открыть в атласе |
|---|---:|---:|---|
| [.agents/skills/ocr-code-review/scripts/snapshot.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/.agents/skills/ocr-code-review/scripts/snapshot.py) | 12 | 3 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3A.agents%2Fskills%2Focr-code-review%2Fscripts%2Fsnapshot.py) |
| [.agents/skills/ocr-testing/scripts/branch_map.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/.agents/skills/ocr-testing/scripts/branch_map.py) | 68 | 23 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3A.agents%2Fskills%2Focr-testing%2Fscripts%2Fbranch_map.py) |
| [.agents/skills/ocr-testing/scripts/report_coverage.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/.agents/skills/ocr-testing/scripts/report_coverage.py) | 127 | 34 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3A.agents%2Fskills%2Focr-testing%2Fscripts%2Freport_coverage.py) |
| [.agents/skills/ocr-testing/scripts/run_tests.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/.agents/skills/ocr-testing/scripts/run_tests.py) | 62 | 8 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3A.agents%2Fskills%2Focr-testing%2Fscripts%2Frun_tests.py) |
| [.agents/skills/ocr-testing/scripts/scenario_coverage.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/.agents/skills/ocr-testing/scripts/scenario_coverage.py) | 72 | 10 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3A.agents%2Fskills%2Focr-testing%2Fscripts%2Fscenario_coverage.py) |
| [NLP-entity-extractor/scripts/augment_data.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/NLP-entity-extractor/scripts/augment_data.py) | 8 | 3 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3ANLP-entity-extractor%2Fscripts%2Faugment_data.py) |
| [NLP-entity-extractor/src/api/__init__.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/NLP-entity-extractor/src/api/__init__.py) | 0 | 1 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3ANLP-entity-extractor%2Fsrc%2Fapi%2F__init__.py) |
| [NLP-entity-extractor/src/api/app.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/NLP-entity-extractor/src/api/app.py) | 7 | 3 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3ANLP-entity-extractor%2Fsrc%2Fapi%2Fapp.py) |
| [NLP-entity-extractor/src/api/routes/__init__.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/NLP-entity-extractor/src/api/routes/__init__.py) | 0 | 1 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3ANLP-entity-extractor%2Fsrc%2Fapi%2Froutes%2F__init__.py) |
| [NLP-entity-extractor/src/api/schemas.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/NLP-entity-extractor/src/api/schemas.py) | 0 | 5 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3ANLP-entity-extractor%2Fsrc%2Fapi%2Fschemas.py) |
| [NLP-entity-extractor/src/api/services/__init__.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/NLP-entity-extractor/src/api/services/__init__.py) | 0 | 1 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3ANLP-entity-extractor%2Fsrc%2Fapi%2Fservices%2F__init__.py) |
| [NLP-entity-extractor/src/api/services/extractor.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/NLP-entity-extractor/src/api/services/extractor.py) | 3 | 5 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3ANLP-entity-extractor%2Fsrc%2Fapi%2Fservices%2Fextractor.py) |
| [NLP-entity-extractor/src/api/services/pdf.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/NLP-entity-extractor/src/api/services/pdf.py) | 14 | 6 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3ANLP-entity-extractor%2Fsrc%2Fapi%2Fservices%2Fpdf.py) |
| [NLP-entity-extractor/src/inference/__init__.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/NLP-entity-extractor/src/inference/__init__.py) | 0 | 1 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3ANLP-entity-extractor%2Fsrc%2Finference%2F__init__.py) |
| [NLP-entity-extractor/src/inference/contracts.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/NLP-entity-extractor/src/inference/contracts.py) | 4 | 6 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3ANLP-entity-extractor%2Fsrc%2Finference%2Fcontracts.py) |
| [NLP-entity-extractor/src/inference/heuristics.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/NLP-entity-extractor/src/inference/heuristics.py) | 2 | 3 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3ANLP-entity-extractor%2Fsrc%2Finference%2Fheuristics.py) |
| [NLP-entity-extractor/src/inference/loader.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/NLP-entity-extractor/src/inference/loader.py) | 5 | 3 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3ANLP-entity-extractor%2Fsrc%2Finference%2Floader.py) |
| [NLP-entity-extractor/src/inference/postprocess.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/NLP-entity-extractor/src/inference/postprocess.py) | 33 | 9 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3ANLP-entity-extractor%2Fsrc%2Finference%2Fpostprocess.py) |
| [NLP-entity-extractor/src/inference/predict.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/NLP-entity-extractor/src/inference/predict.py) | 3 | 6 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3ANLP-entity-extractor%2Fsrc%2Finference%2Fpredict.py) |
| [NLP-entity-extractor/src/inference/rules.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/NLP-entity-extractor/src/inference/rules.py) | 73 | 15 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3ANLP-entity-extractor%2Fsrc%2Finference%2Frules.py) |
| [NLP-entity-extractor/src/inference/transformer.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/NLP-entity-extractor/src/inference/transformer.py) | 145 | 35 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3ANLP-entity-extractor%2Fsrc%2Finference%2Ftransformer.py) |
| [NLP-entity-extractor/src/training/__init__.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/NLP-entity-extractor/src/training/__init__.py) | 0 | 1 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3ANLP-entity-extractor%2Fsrc%2Ftraining%2F__init__.py) |
| [NLP-entity-extractor/src/training/dataset.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/NLP-entity-extractor/src/training/dataset.py) | 6 | 3 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3ANLP-entity-extractor%2Fsrc%2Ftraining%2Fdataset.py) |
| [NLP-entity-extractor/src/training/generate_binary_data.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/NLP-entity-extractor/src/training/generate_binary_data.py) | 11 | 6 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3ANLP-entity-extractor%2Fsrc%2Ftraining%2Fgenerate_binary_data.py) |
| [NLP-entity-extractor/src/training/labeling.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/NLP-entity-extractor/src/training/labeling.py) | 3 | 4 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3ANLP-entity-extractor%2Fsrc%2Ftraining%2Flabeling.py) |
| [NLP-entity-extractor/src/training/preprocess.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/NLP-entity-extractor/src/training/preprocess.py) | 1 | 2 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3ANLP-entity-extractor%2Fsrc%2Ftraining%2Fpreprocess.py) |
| [NLP-entity-extractor/src/training/split_dataset.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/NLP-entity-extractor/src/training/split_dataset.py) | 14 | 4 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3ANLP-entity-extractor%2Fsrc%2Ftraining%2Fsplit_dataset.py) |
| [NLP-entity-extractor/src/training/train.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/NLP-entity-extractor/src/training/train.py) | 30 | 9 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3ANLP-entity-extractor%2Fsrc%2Ftraining%2Ftrain.py) |
| [NLP-entity-extractor/src/training/train_binary_classifier.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/NLP-entity-extractor/src/training/train_binary_classifier.py) | 6 | 6 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3ANLP-entity-extractor%2Fsrc%2Ftraining%2Ftrain_binary_classifier.py) |
| [NLP-entity-extractor/test_batch.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/NLP-entity-extractor/test_batch.py) | 29 | 8 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3ANLP-entity-extractor%2Ftest_batch.py) |
| [NLP-entity-extractor/test_inference.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/NLP-entity-extractor/test_inference.py) | 15 | 5 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3ANLP-entity-extractor%2Ftest_inference.py) |
| [NLP-entity-extractor/test_ner_batch.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/NLP-entity-extractor/test_ner_batch.py) | 16 | 3 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3ANLP-entity-extractor%2Ftest_ner_batch.py) |
| [NLP-entity-extractor/tests/api/test_app.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/NLP-entity-extractor/tests/api/test_app.py) | 9 | 4 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3ANLP-entity-extractor%2Ftests%2Fapi%2Ftest_app.py) |
| [NLP-entity-extractor/tests/inference/test_heuristics.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/NLP-entity-extractor/tests/inference/test_heuristics.py) | 6 | 3 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3ANLP-entity-extractor%2Ftests%2Finference%2Ftest_heuristics.py) |
| [NLP-entity-extractor/tests/inference/test_rules_and_roles.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/NLP-entity-extractor/tests/inference/test_rules_and_roles.py) | 47 | 6 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3ANLP-entity-extractor%2Ftests%2Finference%2Ftest_rules_and_roles.py) |
| [NLP-entity-extractor/tests/training/test_dataset.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/NLP-entity-extractor/tests/training/test_dataset.py) | 1 | 2 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3ANLP-entity-extractor%2Ftests%2Ftraining%2Ftest_dataset.py) |
| [NLP-entity-extractor/tests/training/test_split_dataset.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/NLP-entity-extractor/tests/training/test_split_dataset.py) | 10 | 5 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3ANLP-entity-extractor%2Ftests%2Ftraining%2Ftest_split_dataset.py) |
| [OCR-document-parser/add_worker.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/add_worker.py) | 2 | 2 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadd_worker.py) |
| [OCR-document-parser/admin_ops/__init__.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/__init__.py) | 0 | 1 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2F__init__.py) |
| [OCR-document-parser/admin_ops/ai.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/ai.py) | 152 | 27 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Fai.py) |
| [OCR-document-parser/admin_ops/alerts.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/alerts.py) | 17 | 7 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Falerts.py) |
| [OCR-document-parser/admin_ops/bot.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/bot.py) | 347 | 35 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Fbot.py) |
| [OCR-document-parser/admin_ops/ci_gate.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/ci_gate.py) | 20 | 6 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Fci_gate.py) |
| [OCR-document-parser/admin_ops/code_read.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/code_read.py) | 91 | 13 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Fcode_read.py) |
| [OCR-document-parser/admin_ops/code_write.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/code_write.py) | 58 | 9 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Fcode_write.py) |
| [OCR-document-parser/admin_ops/config.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/config.py) | 10 | 6 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Fconfig.py) |
| [OCR-document-parser/admin_ops/daily_summary.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/daily_summary.py) | 84 | 16 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Fdaily_summary.py) |
| [OCR-document-parser/admin_ops/github.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/github.py) | 35 | 5 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Fgithub.py) |
| [OCR-document-parser/admin_ops/hr_daily_summary.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/hr_daily_summary.py) | 35 | 9 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Fhr_daily_summary.py) |
| [OCR-document-parser/admin_ops/hr_incidents.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/hr_incidents.py) | 135 | 15 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Fhr_incidents.py) |
| [OCR-document-parser/admin_ops/hr_protocol.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/hr_protocol.py) | 58 | 5 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Fhr_protocol.py) |
| [OCR-document-parser/admin_ops/hr_snapshot.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/hr_snapshot.py) | 56 | 11 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Fhr_snapshot.py) |
| [OCR-document-parser/admin_ops/incident_text.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/incident_text.py) | 60 | 8 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Fincident_text.py) |
| [OCR-document-parser/admin_ops/login.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/login.py) | 9 | 3 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Flogin.py) |
| [OCR-document-parser/admin_ops/mcp_code.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/mcp_code.py) | 24 | 9 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Fmcp_code.py) |
| [OCR-document-parser/admin_ops/mcp_read.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/mcp_read.py) | 15 | 6 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Fmcp_read.py) |
| [OCR-document-parser/admin_ops/paths.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/paths.py) | 32 | 6 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Fpaths.py) |
| [OCR-document-parser/admin_ops/quality_monitor.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/quality_monitor.py) | 58 | 19 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Fquality_monitor.py) |
| [OCR-document-parser/admin_ops/quality_view.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/quality_view.py) | 13 | 4 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Fquality_view.py) |
| [OCR-document-parser/admin_ops/read_relay.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/read_relay.py) | 35 | 12 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Fread_relay.py) |
| [OCR-document-parser/admin_ops/read_tools.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/read_tools.py) | 105 | 19 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Fread_tools.py) |
| [OCR-document-parser/admin_ops/release.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/release.py) | 150 | 16 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Frelease.py) |
| [OCR-document-parser/admin_ops/review_store.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/review_store.py) | 133 | 35 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Freview_store.py) |
| [OCR-document-parser/admin_ops/sdk_code_smoke.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/sdk_code_smoke.py) | 29 | 4 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Fsdk_code_smoke.py) |
| [OCR-document-parser/admin_ops/sdk_hh_write_smoke.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/sdk_hh_write_smoke.py) | 35 | 5 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Fsdk_hh_write_smoke.py) |
| [OCR-document-parser/admin_ops/sdk_read_smoke.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/sdk_read_smoke.py) | 18 | 3 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Fsdk_read_smoke.py) |
| [OCR-document-parser/admin_ops/stats.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/stats.py) | 58 | 8 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Fstats.py) |
| [OCR-document-parser/admin_ops/tesseract_alerts.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/tesseract_alerts.py) | 75 | 12 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Ftesseract_alerts.py) |
| [OCR-document-parser/admin_ops/tests/conftest.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/tests/conftest.py) | 0 | 1 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Ftests%2Fconftest.py) |
| [OCR-document-parser/admin_ops/tests/run_hr_incident_postgres_acceptance.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/tests/run_hr_incident_postgres_acceptance.py) | 90 | 22 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Ftests%2Frun_hr_incident_postgres_acceptance.py) |
| [OCR-document-parser/admin_ops/tests/test_alert_run_tags.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/tests/test_alert_run_tags.py) | 8 | 4 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Ftests%2Ftest_alert_run_tags.py) |
| [OCR-document-parser/admin_ops/tests/test_analysis.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/tests/test_analysis.py) | 58 | 29 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Ftests%2Ftest_analysis.py) |
| [OCR-document-parser/admin_ops/tests/test_bot.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/tests/test_bot.py) | 28 | 17 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Ftests%2Ftest_bot.py) |
| [OCR-document-parser/admin_ops/tests/test_ci_gate.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/tests/test_ci_gate.py) | 3 | 7 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Ftests%2Ftest_ci_gate.py) |
| [OCR-document-parser/admin_ops/tests/test_code_read.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/tests/test_code_read.py) | 24 | 8 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Ftests%2Ftest_code_read.py) |
| [OCR-document-parser/admin_ops/tests/test_daily_summary.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/tests/test_daily_summary.py) | 66 | 20 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Ftests%2Ftest_daily_summary.py) |
| [OCR-document-parser/admin_ops/tests/test_dialog.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/tests/test_dialog.py) | 105 | 38 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Ftests%2Ftest_dialog.py) |
| [OCR-document-parser/admin_ops/tests/test_github.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/tests/test_github.py) | 20 | 19 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Ftests%2Ftest_github.py) |
| [OCR-document-parser/admin_ops/tests/test_hh_code_writer_acceptance.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/tests/test_hh_code_writer_acceptance.py) | 100 | 24 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Ftests%2Ftest_hh_code_writer_acceptance.py) |
| [OCR-document-parser/admin_ops/tests/test_hh_fixer_acceptance.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/tests/test_hh_fixer_acceptance.py) | 213 | 81 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Ftests%2Ftest_hh_fixer_acceptance.py) |
| [OCR-document-parser/admin_ops/tests/test_hr_daily_summary_acceptance.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/tests/test_hr_daily_summary_acceptance.py) | 92 | 39 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Ftests%2Ftest_hr_daily_summary_acceptance.py) |
| [OCR-document-parser/admin_ops/tests/test_hr_incident_acceptance.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/tests/test_hr_incident_acceptance.py) | 98 | 43 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Ftests%2Ftest_hr_incident_acceptance.py) |
| [OCR-document-parser/admin_ops/tests/test_quality.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/tests/test_quality.py) | 48 | 18 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Ftests%2Ftest_quality.py) |
| [OCR-document-parser/admin_ops/tests/test_read_relay.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/tests/test_read_relay.py) | 41 | 13 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Ftests%2Ftest_read_relay.py) |
| [OCR-document-parser/admin_ops/tests/test_read_tools.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/tests/test_read_tools.py) | 38 | 12 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Ftests%2Ftest_read_tools.py) |
| [OCR-document-parser/admin_ops/tests/test_release.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/tests/test_release.py) | 24 | 19 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Ftests%2Ftest_release.py) |
| [OCR-document-parser/admin_ops/tests/test_review_store.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/tests/test_review_store.py) | 99 | 36 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Ftests%2Ftest_review_store.py) |
| [OCR-document-parser/admin_ops/tests/test_safety.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/tests/test_safety.py) | 16 | 8 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Ftests%2Ftest_safety.py) |
| [OCR-document-parser/admin_ops/tests/test_stats.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/tests/test_stats.py) | 31 | 12 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Ftests%2Ftest_stats.py) |
| [OCR-document-parser/admin_ops/tests/test_telegram_proxy.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/tests/test_telegram_proxy.py) | 41 | 16 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Ftests%2Ftest_telegram_proxy.py) |
| [OCR-document-parser/admin_ops/tests/test_trace_summary.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/tests/test_trace_summary.py) | 12 | 5 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Ftests%2Ftest_trace_summary.py) |
| [OCR-document-parser/admin_ops/tests/test_vpn_compose.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/tests/test_vpn_compose.py) | 35 | 5 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Ftests%2Ftest_vpn_compose.py) |
| [OCR-document-parser/admin_ops/tests/test_workers.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/tests/test_workers.py) | 11 | 11 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Ftests%2Ftest_workers.py) |
| [OCR-document-parser/admin_ops/verify_release.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/verify_release.py) | 20 | 4 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Fverify_release.py) |
| [OCR-document-parser/admin_ops/vpn/proxy-smoke.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/admin_ops/vpn/proxy-smoke.py) | 17 | 2 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fadmin_ops%2Fvpn%2Fproxy-smoke.py) |
| [OCR-document-parser/patch_all.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/patch_all.py) | 4 | 2 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fpatch_all.py) |
| [OCR-document-parser/patch_minio.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/patch_minio.py) | 9 | 2 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fpatch_minio.py) |
| [OCR-document-parser/patch_redis.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/patch_redis.py) | 11 | 3 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fpatch_redis.py) |
| [OCR-document-parser/run_benchmark.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/run_benchmark.py) | 11 | 2 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Frun_benchmark.py) |
| [OCR-document-parser/run_scheduled.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/run_scheduled.py) | 5 | 2 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Frun_scheduled.py) |
| [OCR-document-parser/scripts/benchmark.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/scripts/benchmark.py) | 101 | 10 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fscripts%2Fbenchmark.py) |
| [OCR-document-parser/scripts/check_bankruptcy_applications.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/scripts/check_bankruptcy_applications.py) | 19 | 4 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fscripts%2Fcheck_bankruptcy_applications.py) |
| [OCR-document-parser/scripts/evaluate_rtk3_regex.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/scripts/evaluate_rtk3_regex.py) | 84 | 17 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fscripts%2Fevaluate_rtk3_regex.py) |
| [OCR-document-parser/scripts/langfuse_dataset.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/scripts/langfuse_dataset.py) | 51 | 11 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fscripts%2Flangfuse_dataset.py) |
| [OCR-document-parser/scripts/langfuse_prompts.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/scripts/langfuse_prompts.py) | 44 | 12 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fscripts%2Flangfuse_prompts.py) |
| [OCR-document-parser/scripts/prepare_rtk3_training.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/scripts/prepare_rtk3_training.py) | 107 | 18 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fscripts%2Fprepare_rtk3_training.py) |
| [OCR-document-parser/scripts/rtk2_metrics.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/scripts/rtk2_metrics.py) | 4 | 2 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fscripts%2Frtk2_metrics.py) |
| [OCR-document-parser/scripts/test_court_api.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/scripts/test_court_api.py) | 36 | 4 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fscripts%2Ftest_court_api.py) |
| [OCR-document-parser/scripts/test_rtk2_local.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/scripts/test_rtk2_local.py) | 7 | 3 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fscripts%2Ftest_rtk2_local.py) |
| [OCR-document-parser/src/ocr_platform/api/main.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/api/main.py) | 177 | 19 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fapi%2Fmain.py) |
| [OCR-document-parser/src/ocr_platform/api/schemas.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/api/schemas.py) | 19 | 20 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fapi%2Fschemas.py) |
| [OCR-document-parser/src/ocr_platform/config/financial_manager_report_profile.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/config/financial_manager_report_profile.py) | 43 | 5 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fconfig%2Ffinancial_manager_report_profile.py) |
| [OCR-document-parser/src/ocr_platform/config/pipeline_model_changes.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/config/pipeline_model_changes.py) | 45 | 7 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fconfig%2Fpipeline_model_changes.py) |
| [OCR-document-parser/src/ocr_platform/config/settings.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/config/settings.py) | 1 | 3 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fconfig%2Fsettings.py) |
| [OCR-document-parser/src/ocr_platform/observability/langfuse_datasets.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/observability/langfuse_datasets.py) | 54 | 12 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fobservability%2Flangfuse_datasets.py) |
| [OCR-document-parser/src/ocr_platform/observability/langfuse_prompts.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/observability/langfuse_prompts.py) | 53 | 14 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fobservability%2Flangfuse_prompts.py) |
| [OCR-document-parser/src/ocr_platform/observability/langfuse_tracing.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/observability/langfuse_tracing.py) | 47 | 13 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fobservability%2Flangfuse_tracing.py) |
| [OCR-document-parser/src/ocr_platform/observability/logging.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/observability/logging.py) | 2 | 3 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fobservability%2Flogging.py) |
| [OCR-document-parser/src/ocr_platform/observability/metrics.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/observability/metrics.py) | 11 | 18 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fobservability%2Fmetrics.py) |
| [OCR-document-parser/src/ocr_platform/observability/mlflow_client.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/observability/mlflow_client.py) | 97 | 17 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fobservability%2Fmlflow_client.py) |
| [OCR-document-parser/src/ocr_platform/observability/quality_signals.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/observability/quality_signals.py) | 77 | 15 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fobservability%2Fquality_signals.py) |
| [OCR-document-parser/src/ocr_platform/observability/timeline.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/observability/timeline.py) | 132 | 19 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fobservability%2Ftimeline.py) |
| [OCR-document-parser/src/ocr_platform/observability/trace_http.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/observability/trace_http.py) | 94 | 12 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fobservability%2Ftrace_http.py) |
| [OCR-document-parser/src/ocr_platform/orchestration/mlflow_backfill.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/orchestration/mlflow_backfill.py) | 25 | 3 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Forchestration%2Fmlflow_backfill.py) |
| [OCR-document-parser/src/ocr_platform/orchestration/pipeline_engine.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/orchestration/pipeline_engine.py) | 2 | 5 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Forchestration%2Fpipeline_engine.py) |
| [OCR-document-parser/src/ocr_platform/orchestration/router.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/orchestration/router.py) | 38 | 8 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Forchestration%2Frouter.py) |
| [OCR-document-parser/src/ocr_platform/orchestration/run_processor.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/orchestration/run_processor.py) | 176 | 11 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Forchestration%2Frun_processor.py) |
| [OCR-document-parser/src/ocr_platform/queueing/rabbitmq.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/queueing/rabbitmq.py) | 42 | 8 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fqueueing%2Frabbitmq.py) |
| [OCR-document-parser/src/ocr_platform/services/agent_limits.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/agent_limits.py) | 46 | 8 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fagent_limits.py) |
| [OCR-document-parser/src/ocr_platform/services/agent_tools.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/agent_tools.py) | 137 | 17 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fagent_tools.py) |
| [OCR-document-parser/src/ocr_platform/services/ambiguity_jev.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/ambiguity_jev.py) | 69 | 6 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fambiguity_jev.py) |
| [OCR-document-parser/src/ocr_platform/services/ambiguity_questions.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/ambiguity_questions.py) | 6 | 5 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fambiguity_questions.py) |
| [OCR-document-parser/src/ocr_platform/services/bankruptcy_application.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/bankruptcy_application.py) | 78 | 13 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fbankruptcy_application.py) |
| [OCR-document-parser/src/ocr_platform/services/bankruptcy_application_jev.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/bankruptcy_application_jev.py) | 24 | 3 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fbankruptcy_application_jev.py) |
| [OCR-document-parser/src/ocr_platform/services/bankruptcy_application_llm.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/bankruptcy_application_llm.py) | 311 | 50 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fbankruptcy_application_llm.py) |
| [OCR-document-parser/src/ocr_platform/services/case_lookup.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/case_lookup.py) | 137 | 21 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcase_lookup.py) |
| [OCR-document-parser/src/ocr_platform/services/court_case_number_format.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/court_case_number_format.py) | 1 | 2 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcourt_case_number_format.py) |
| [OCR-document-parser/src/ocr_platform/services/court_decision_additional.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/court_decision_additional.py) | 47 | 10 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcourt_decision_additional.py) |
| [OCR-document-parser/src/ocr_platform/services/court_decision_dates.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/court_decision_dates.py) | 77 | 16 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcourt_decision_dates.py) |
| [OCR-document-parser/src/ocr_platform/services/court_decision_legacy_rules.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/court_decision_legacy_rules.py) | 91 | 15 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcourt_decision_legacy_rules.py) |
| [OCR-document-parser/src/ocr_platform/services/court_decision_sections.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/court_decision_sections.py) | 36 | 4 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcourt_decision_sections.py) |
| [OCR-document-parser/src/ocr_platform/services/court_field_format.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/court_field_format.py) | 81 | 6 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcourt_field_format.py) |
| [OCR-document-parser/src/ocr_platform/services/court_field_provenance.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/court_field_provenance.py) | 112 | 9 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcourt_field_provenance.py) |
| [OCR-document-parser/src/ocr_platform/services/court_field_rules.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/court_field_rules.py) | 0 | 1 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcourt_field_rules.py) |
| [OCR-document-parser/src/ocr_platform/services/court_identifier_evidence.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/court_identifier_evidence.py) | 29 | 9 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcourt_identifier_evidence.py) |
| [OCR-document-parser/src/ocr_platform/services/court_jev_questions.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/court_jev_questions.py) | 34 | 4 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcourt_jev_questions.py) |
| [OCR-document-parser/src/ocr_platform/services/court_procedure_duration.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/court_procedure_duration.py) | 41 | 10 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcourt_procedure_duration.py) |
| [OCR-document-parser/src/ocr_platform/services/court_regex_application_acceptance_date.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/court_regex_application_acceptance_date.py) | 113 | 12 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcourt_regex_application_acceptance_date.py) |
| [OCR-document-parser/src/ocr_platform/services/court_regex_candidates.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/court_regex_candidates.py) | 112 | 11 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcourt_regex_candidates.py) |
| [OCR-document-parser/src/ocr_platform/services/court_regex_court_name.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/court_regex_court_name.py) | 35 | 12 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcourt_regex_court_name.py) |
| [OCR-document-parser/src/ocr_platform/services/court_regex_debtor_birth_date.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/court_regex_debtor_birth_date.py) | 65 | 13 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcourt_regex_debtor_birth_date.py) |
| [OCR-document-parser/src/ocr_platform/services/court_regex_debtor_birth_place.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/court_regex_debtor_birth_place.py) | 161 | 38 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcourt_regex_debtor_birth_place.py) |
| [OCR-document-parser/src/ocr_platform/services/court_regex_debtor_full_name.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/court_regex_debtor_full_name.py) | 330 | 68 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcourt_regex_debtor_full_name.py) |
| [OCR-document-parser/src/ocr_platform/services/court_regex_debtor_gender.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/court_regex_debtor_gender.py) | 55 | 10 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcourt_regex_debtor_gender.py) |
| [OCR-document-parser/src/ocr_platform/services/court_regex_debtor_inn.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/court_regex_debtor_inn.py) | 34 | 6 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcourt_regex_debtor_inn.py) |
| [OCR-document-parser/src/ocr_platform/services/court_regex_debtor_registration_address.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/court_regex_debtor_registration_address.py) | 148 | 27 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcourt_regex_debtor_registration_address.py) |
| [OCR-document-parser/src/ocr_platform/services/court_regex_debtor_snils.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/court_regex_debtor_snils.py) | 41 | 10 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcourt_regex_debtor_snils.py) |
| [OCR-document-parser/src/ocr_platform/services/court_regex_document_basis.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/court_regex_document_basis.py) | 19 | 11 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcourt_regex_document_basis.py) |
| [OCR-document-parser/src/ocr_platform/services/court_regex_early_report_required.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/court_regex_early_report_required.py) | 72 | 9 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcourt_regex_early_report_required.py) |
| [OCR-document-parser/src/ocr_platform/services/court_regex_financial_manager_full_name.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/court_regex_financial_manager_full_name.py) | 92 | 10 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcourt_regex_financial_manager_full_name.py) |
| [OCR-document-parser/src/ocr_platform/services/court_regex_hearing_address.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/court_regex_hearing_address.py) | 45 | 8 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcourt_regex_hearing_address.py) |
| [OCR-document-parser/src/ocr_platform/services/court_regex_jev.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/court_regex_jev.py) | 189 | 29 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcourt_regex_jev.py) |
| [OCR-document-parser/src/ocr_platform/services/court_regex_judge_full_name.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/court_regex_judge_full_name.py) | 140 | 19 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcourt_regex_judge_full_name.py) |
| [OCR-document-parser/src/ocr_platform/services/court_regex_next_session_date.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/court_regex_next_session_date.py) | 98 | 14 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcourt_regex_next_session_date.py) |
| [OCR-document-parser/src/ocr_platform/services/court_regex_next_session_time.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/court_regex_next_session_time.py) | 26 | 6 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcourt_regex_next_session_time.py) |
| [OCR-document-parser/src/ocr_platform/services/court_regex_procedure_end_date_source.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/court_regex_procedure_end_date_source.py) | 45 | 9 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcourt_regex_procedure_end_date_source.py) |
| [OCR-document-parser/src/ocr_platform/services/court_regex_procedure_type.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/court_regex_procedure_type.py) | 34 | 6 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcourt_regex_procedure_type.py) |
| [OCR-document-parser/src/ocr_platform/services/court_regex_report_deadline.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/court_regex_report_deadline.py) | 124 | 19 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcourt_regex_report_deadline.py) |
| [OCR-document-parser/src/ocr_platform/services/court_regex_resolutive_part_date.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/court_regex_resolutive_part_date.py) | 95 | 21 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcourt_regex_resolutive_part_date.py) |
| [OCR-document-parser/src/ocr_platform/services/court_report_validation.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/court_report_validation.py) | 49 | 4 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcourt_report_validation.py) |
| [OCR-document-parser/src/ocr_platform/services/court_selective_llm.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/court_selective_llm.py) | 265 | 25 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcourt_selective_llm.py) |
| [OCR-document-parser/src/ocr_platform/services/court_surname_morphology.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/court_surname_morphology.py) | 22 | 5 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fcourt_surname_morphology.py) |
| [OCR-document-parser/src/ocr_platform/services/doc_service.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/doc_service.py) | 23 | 3 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fdoc_service.py) |
| [OCR-document-parser/src/ocr_platform/services/document_content_validation.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/document_content_validation.py) | 11 | 2 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fdocument_content_validation.py) |
| [OCR-document-parser/src/ocr_platform/services/document_intel_service.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/document_intel_service.py) | 43 | 3 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fdocument_intel_service.py) |
| [OCR-document-parser/src/ocr_platform/services/document_type_service.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/document_type_service.py) | 43 | 13 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fdocument_type_service.py) |
| [OCR-document-parser/src/ocr_platform/services/docx_service.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/docx_service.py) | 55 | 10 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fdocx_service.py) |
| [OCR-document-parser/src/ocr_platform/services/extraction_agent.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/extraction_agent.py) | 933 | 84 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fextraction_agent.py) |
| [OCR-document-parser/src/ocr_platform/services/field_retries.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/field_retries.py) | 49 | 13 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Ffield_retries.py) |
| [OCR-document-parser/src/ocr_platform/services/field_review.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/field_review.py) | 199 | 36 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Ffield_review.py) |
| [OCR-document-parser/src/ocr_platform/services/financial_manager_report.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/financial_manager_report.py) | 705 | 126 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Ffinancial_manager_report.py) |
| [OCR-document-parser/src/ocr_platform/services/financial_manager_report_prompts.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/financial_manager_report_prompts.py) | 0 | 1 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Ffinancial_manager_report_prompts.py) |
| [OCR-document-parser/src/ocr_platform/services/financial_manager_report_schema.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/financial_manager_report_schema.py) | 1 | 17 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Ffinancial_manager_report_schema.py) |
| [OCR-document-parser/src/ocr_platform/services/fio_gender.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/fio_gender.py) | 20 | 7 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Ffio_gender.py) |
| [OCR-document-parser/src/ocr_platform/services/llm_gateway.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/llm_gateway.py) | 254 | 19 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fllm_gateway.py) |
| [OCR-document-parser/src/ocr_platform/services/model_json.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/model_json.py) | 304 | 40 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fmodel_json.py) |
| [OCR-document-parser/src/ocr_platform/services/ocr_service.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/ocr_service.py) | 163 | 26 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Focr_service.py) |
| [OCR-document-parser/src/ocr_platform/services/passport_vision_service.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/passport_vision_service.py) | 183 | 22 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fpassport_vision_service.py) |
| [OCR-document-parser/src/ocr_platform/services/procedure_completion.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/procedure_completion.py) | 439 | 42 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fprocedure_completion.py) |
| [OCR-document-parser/src/ocr_platform/services/quality_service.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/quality_service.py) | 31 | 9 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fquality_service.py) |
| [OCR-document-parser/src/ocr_platform/services/router_ai_ocr_service.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/router_ai_ocr_service.py) | 34 | 3 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Frouter_ai_ocr_service.py) |
| [OCR-document-parser/src/ocr_platform/services/rtk2_contract.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/rtk2_contract.py) | 310 | 46 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Frtk2_contract.py) |
| [OCR-document-parser/src/ocr_platform/services/rtk2_jev.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/rtk2_jev.py) | 20 | 4 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Frtk2_jev.py) |
| [OCR-document-parser/src/ocr_platform/services/rtk2_postprocessing.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/rtk2_postprocessing.py) | 21 | 6 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Frtk2_postprocessing.py) |
| [OCR-document-parser/src/ocr_platform/services/rtk3_ambiguity.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/rtk3_ambiguity.py) | 102 | 21 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Frtk3_ambiguity.py) |
| [OCR-document-parser/src/ocr_platform/services/rtk3_claims.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/rtk3_claims.py) | 43 | 8 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Frtk3_claims.py) |
| [OCR-document-parser/src/ocr_platform/services/rtk3_contracts.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/rtk3_contracts.py) | 185 | 23 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Frtk3_contracts.py) |
| [OCR-document-parser/src/ocr_platform/services/rtk3_evidence.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/rtk3_evidence.py) | 1062 | 136 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Frtk3_evidence.py) |
| [OCR-document-parser/src/ocr_platform/services/rtk3_gemini_prompts.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/rtk3_gemini_prompts.py) | 16 | 5 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Frtk3_gemini_prompts.py) |
| [OCR-document-parser/src/ocr_platform/services/rtk3_regex_candidates.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/rtk3_regex_candidates.py) | 1379 | 130 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Frtk3_regex_candidates.py) |
| [OCR-document-parser/src/ocr_platform/services/rtk3_regex_jev.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/rtk3_regex_jev.py) | 1402 | 131 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Frtk3_regex_jev.py) |
| [OCR-document-parser/src/ocr_platform/services/rtk3_requisites.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/rtk3_requisites.py) | 231 | 42 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Frtk3_requisites.py) |
| [OCR-document-parser/src/ocr_platform/services/rtk3_validation.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/rtk3_validation.py) | 144 | 18 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Frtk3_validation.py) |
| [OCR-document-parser/src/ocr_platform/services/rtk_amounts.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/rtk_amounts.py) | 174 | 26 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Frtk_amounts.py) |
| [OCR-document-parser/src/ocr_platform/services/rtk_identity.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/rtk_identity.py) | 381 | 34 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Frtk_identity.py) |
| [OCR-document-parser/src/ocr_platform/services/split_terms.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/split_terms.py) | 23 | 14 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fsplit_terms.py) |
| [OCR-document-parser/src/ocr_platform/services/validation_service.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/services/validation_service.py) | 153 | 20 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fservices%2Fvalidation_service.py) |
| [OCR-document-parser/src/ocr_platform/storage/file_storage.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/storage/file_storage.py) | 3 | 4 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fstorage%2Ffile_storage.py) |
| [OCR-document-parser/src/ocr_platform/storage/models.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/storage/models.py) | 0 | 12 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fstorage%2Fmodels.py) |
| [OCR-document-parser/src/ocr_platform/storage/pipeline_lock.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/storage/pipeline_lock.py) | 19 | 3 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fstorage%2Fpipeline_lock.py) |
| [OCR-document-parser/src/ocr_platform/storage/repository.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/storage/repository.py) | 11 | 6 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fstorage%2Frepository.py) |
| [OCR-document-parser/src/ocr_platform/storage/trace_report.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/storage/trace_report.py) | 74 | 17 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fstorage%2Ftrace_report.py) |
| [OCR-document-parser/src/ocr_platform/storage/trace_store.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/storage/trace_store.py) | 99 | 17 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fstorage%2Ftrace_store.py) |
| [OCR-document-parser/src/ocr_platform/workers/pipeline_worker.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/src/ocr_platform/workers/pipeline_worker.py) | 18 | 6 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fsrc%2Focr_platform%2Fworkers%2Fpipeline_worker.py) |
| [OCR-document-parser/test_langfuse.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/test_langfuse.py) | 5 | 2 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftest_langfuse.py) |
| [OCR-document-parser/tests/conftest.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/conftest.py) | 2 | 4 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fconftest.py) |
| [OCR-document-parser/tests/services/conftest.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/conftest.py) | 7 | 5 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Fconftest.py) |
| [OCR-document-parser/tests/services/test_agent_budget.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_agent_budget.py) | 63 | 25 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_agent_budget.py) |
| [OCR-document-parser/tests/services/test_ambiguity_jev.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_ambiguity_jev.py) | 147 | 36 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_ambiguity_jev.py) |
| [OCR-document-parser/tests/services/test_bankruptcy_application.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_bankruptcy_application.py) | 226 | 66 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_bankruptcy_application.py) |
| [OCR-document-parser/tests/services/test_bankruptcy_application_llm.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_bankruptcy_application_llm.py) | 378 | 114 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_bankruptcy_application_llm.py) |
| [OCR-document-parser/tests/services/test_case_lookup.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_case_lookup.py) | 152 | 37 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_case_lookup.py) |
| [OCR-document-parser/tests/services/test_court_calculated_flag.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_calculated_flag.py) | 21 | 9 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_calculated_flag.py) |
| [OCR-document-parser/tests/services/test_court_debtor_name_cases.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_debtor_name_cases.py) | 9 | 5 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_debtor_name_cases.py) |
| [OCR-document-parser/tests/services/test_court_decision_additional.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_decision_additional.py) | 61 | 27 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_decision_additional.py) |
| [OCR-document-parser/tests/services/test_court_decision_case_number.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_decision_case_number.py) | 7 | 6 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_decision_case_number.py) |
| [OCR-document-parser/tests/services/test_court_decision_dates.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_decision_dates.py) | 21 | 13 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_decision_dates.py) |
| [OCR-document-parser/tests/services/test_court_decision_extraction.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_decision_extraction.py) | 39 | 20 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_decision_extraction.py) |
| [OCR-document-parser/tests/services/test_court_end_date_quotes.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_end_date_quotes.py) | 4 | 4 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_end_date_quotes.py) |
| [OCR-document-parser/tests/services/test_court_field_contract_delivery.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_field_contract_delivery.py) | 32 | 9 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_field_contract_delivery.py) |
| [OCR-document-parser/tests/services/test_court_field_format.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_field_format.py) | 41 | 17 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_field_format.py) |
| [OCR-document-parser/tests/services/test_court_folder_quality.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_folder_quality.py) | 47 | 24 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_folder_quality.py) |
| [OCR-document-parser/tests/services/test_court_identity_safety.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_identity_safety.py) | 40 | 22 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_identity_safety.py) |
| [OCR-document-parser/tests/services/test_court_jev_questions.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_jev_questions.py) | 57 | 12 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_jev_questions.py) |
| [OCR-document-parser/tests/services/test_court_live_regressions.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_live_regressions.py) | 47 | 34 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_live_regressions.py) |
| [OCR-document-parser/tests/services/test_court_next_session_policy.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_next_session_policy.py) | 77 | 37 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_next_session_policy.py) |
| [OCR-document-parser/tests/services/test_court_procedure_date_sources.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_procedure_date_sources.py) | 15 | 11 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_procedure_date_sources.py) |
| [OCR-document-parser/tests/services/test_court_procedure_duration.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_procedure_duration.py) | 25 | 15 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_procedure_duration.py) |
| [OCR-document-parser/tests/services/test_court_procedure_end_roles.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_procedure_end_roles.py) | 16 | 13 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_procedure_end_roles.py) |
| [OCR-document-parser/tests/services/test_court_production_gaps.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_production_gaps.py) | 47 | 29 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_production_gaps.py) |
| [OCR-document-parser/tests/services/test_court_regex_application_acceptance_date.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_regex_application_acceptance_date.py) | 23 | 13 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_regex_application_acceptance_date.py) |
| [OCR-document-parser/tests/services/test_court_regex_candidates.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_regex_candidates.py) | 13 | 5 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_regex_candidates.py) |
| [OCR-document-parser/tests/services/test_court_regex_court_name.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_regex_court_name.py) | 16 | 7 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_regex_court_name.py) |
| [OCR-document-parser/tests/services/test_court_regex_debtor_birth_date.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_regex_debtor_birth_date.py) | 30 | 18 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_regex_debtor_birth_date.py) |
| [OCR-document-parser/tests/services/test_court_regex_debtor_birth_place.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_regex_debtor_birth_place.py) | 81 | 41 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_regex_debtor_birth_place.py) |
| [OCR-document-parser/tests/services/test_court_regex_debtor_full_name.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_regex_debtor_full_name.py) | 102 | 36 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_regex_debtor_full_name.py) |
| [OCR-document-parser/tests/services/test_court_regex_debtor_gender.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_regex_debtor_gender.py) | 46 | 20 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_regex_debtor_gender.py) |
| [OCR-document-parser/tests/services/test_court_regex_debtor_inn.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_regex_debtor_inn.py) | 35 | 18 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_regex_debtor_inn.py) |
| [OCR-document-parser/tests/services/test_court_regex_debtor_registration_address.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_regex_debtor_registration_address.py) | 93 | 65 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_regex_debtor_registration_address.py) |
| [OCR-document-parser/tests/services/test_court_regex_debtor_snils.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_regex_debtor_snils.py) | 48 | 24 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_regex_debtor_snils.py) |
| [OCR-document-parser/tests/services/test_court_regex_dispatch.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_regex_dispatch.py) | 3 | 3 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_regex_dispatch.py) |
| [OCR-document-parser/tests/services/test_court_regex_document_basis.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_regex_document_basis.py) | 19 | 8 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_regex_document_basis.py) |
| [OCR-document-parser/tests/services/test_court_regex_early_report_required.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_regex_early_report_required.py) | 19 | 13 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_regex_early_report_required.py) |
| [OCR-document-parser/tests/services/test_court_regex_financial_manager_full_name.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_regex_financial_manager_full_name.py) | 20 | 11 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_regex_financial_manager_full_name.py) |
| [OCR-document-parser/tests/services/test_court_regex_hearing_address.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_regex_hearing_address.py) | 26 | 17 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_regex_hearing_address.py) |
| [OCR-document-parser/tests/services/test_court_regex_jev.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_regex_jev.py) | 131 | 55 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_regex_jev.py) |
| [OCR-document-parser/tests/services/test_court_regex_judge_full_name.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_regex_judge_full_name.py) | 29 | 20 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_regex_judge_full_name.py) |
| [OCR-document-parser/tests/services/test_court_regex_next_session_date.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_regex_next_session_date.py) | 23 | 15 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_regex_next_session_date.py) |
| [OCR-document-parser/tests/services/test_court_regex_next_session_time.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_regex_next_session_time.py) | 23 | 11 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_regex_next_session_time.py) |
| [OCR-document-parser/tests/services/test_court_regex_procedure_end_date_source.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_regex_procedure_end_date_source.py) | 18 | 9 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_regex_procedure_end_date_source.py) |
| [OCR-document-parser/tests/services/test_court_regex_procedure_type.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_regex_procedure_type.py) | 19 | 9 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_regex_procedure_type.py) |
| [OCR-document-parser/tests/services/test_court_regex_report_deadline.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_regex_report_deadline.py) | 30 | 20 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_regex_report_deadline.py) |
| [OCR-document-parser/tests/services/test_court_regex_resolutive_part_date.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_regex_resolutive_part_date.py) | 39 | 21 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_regex_resolutive_part_date.py) |
| [OCR-document-parser/tests/services/test_court_remaining_fields.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_remaining_fields.py) | 21 | 12 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_remaining_fields.py) |
| [OCR-document-parser/tests/services/test_court_report_binding.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_report_binding.py) | 35 | 22 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_report_binding.py) |
| [OCR-document-parser/tests/services/test_court_report_deadline_policy.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_report_deadline_policy.py) | 39 | 19 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_report_deadline_policy.py) |
| [OCR-document-parser/tests/services/test_court_selective_llm.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_court_selective_llm.py) | 53 | 27 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_court_selective_llm.py) |
| [OCR-document-parser/tests/services/test_doc_service.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_doc_service.py) | 22 | 11 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_doc_service.py) |
| [OCR-document-parser/tests/services/test_document_content_validation.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_document_content_validation.py) | 1 | 4 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_document_content_validation.py) |
| [OCR-document-parser/tests/services/test_document_type_single_model.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_document_type_single_model.py) | 23 | 11 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_document_type_single_model.py) |
| [OCR-document-parser/tests/services/test_docx_report_cells.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_docx_report_cells.py) | 23 | 8 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_docx_report_cells.py) |
| [OCR-document-parser/tests/services/test_extraction_confidence.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_extraction_confidence.py) | 66 | 18 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_extraction_confidence.py) |
| [OCR-document-parser/tests/services/test_field_retries.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_field_retries.py) | 58 | 35 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_field_retries.py) |
| [OCR-document-parser/tests/services/test_financial_manager_report.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_financial_manager_report.py) | 755 | 150 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_financial_manager_report.py) |
| [OCR-document-parser/tests/services/test_fio_gender.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_fio_gender.py) | 2 | 4 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_fio_gender.py) |
| [OCR-document-parser/tests/services/test_jev_dependencies.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_jev_dependencies.py) | 196 | 46 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_jev_dependencies.py) |
| [OCR-document-parser/tests/services/test_jev_fields.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_jev_fields.py) | 259 | 93 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_jev_fields.py) |
| [OCR-document-parser/tests/services/test_llm_gateway_decisions.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_llm_gateway_decisions.py) | 20 | 26 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_llm_gateway_decisions.py) |
| [OCR-document-parser/tests/services/test_llm_gateway_tokens.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_llm_gateway_tokens.py) | 36 | 18 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_llm_gateway_tokens.py) |
| [OCR-document-parser/tests/services/test_ocr_evidence.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_ocr_evidence.py) | 81 | 17 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_ocr_evidence.py) |
| [OCR-document-parser/tests/services/test_passport_profiles.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_passport_profiles.py) | 33 | 15 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_passport_profiles.py) |
| [OCR-document-parser/tests/services/test_passport_validation.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_passport_validation.py) | 51 | 14 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_passport_validation.py) |
| [OCR-document-parser/tests/services/test_passport_vision.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_passport_vision.py) | 246 | 52 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_passport_vision.py) |
| [OCR-document-parser/tests/services/test_pipeline_refinements.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_pipeline_refinements.py) | 41 | 11 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_pipeline_refinements.py) |
| [OCR-document-parser/tests/services/test_postal_index_privacy.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_postal_index_privacy.py) | 50 | 17 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_postal_index_privacy.py) |
| [OCR-document-parser/tests/services/test_procedure_completion.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_procedure_completion.py) | 197 | 34 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_procedure_completion.py) |
| [OCR-document-parser/tests/services/test_procedure_recovery.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_procedure_recovery.py) | 100 | 34 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_procedure_recovery.py) |
| [OCR-document-parser/tests/services/test_profile_recovery.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_profile_recovery.py) | 700 | 124 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_profile_recovery.py) |
| [OCR-document-parser/tests/services/test_report_telemetry.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_report_telemetry.py) | 42 | 17 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_report_telemetry.py) |
| [OCR-document-parser/tests/services/test_required_presence.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_required_presence.py) | 246 | 58 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_required_presence.py) |
| [OCR-document-parser/tests/services/test_result_diagnostics.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_result_diagnostics.py) | 91 | 24 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_result_diagnostics.py) |
| [OCR-document-parser/tests/services/test_rtk2_contract.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_rtk2_contract.py) | 129 | 43 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_rtk2_contract.py) |
| [OCR-document-parser/tests/services/test_rtk2_control.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_rtk2_control.py) | 323 | 64 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_rtk2_control.py) |
| [OCR-document-parser/tests/services/test_rtk2_jev.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_rtk2_jev.py) | 374 | 62 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_rtk2_jev.py) |
| [OCR-document-parser/tests/services/test_rtk2_postprocessing.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_rtk2_postprocessing.py) | 8 | 8 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_rtk2_postprocessing.py) |
| [OCR-document-parser/tests/services/test_rtk3_award_balance.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_rtk3_award_balance.py) | 152 | 25 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_rtk3_award_balance.py) |
| [OCR-document-parser/tests/services/test_rtk3_claimed_amount.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_rtk3_claimed_amount.py) | 56 | 19 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_rtk3_claimed_amount.py) |
| [OCR-document-parser/tests/services/test_rtk3_contracts.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_rtk3_contracts.py) | 367 | 73 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_rtk3_contracts.py) |
| [OCR-document-parser/tests/services/test_rtk3_creditor_inn_order.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_rtk3_creditor_inn_order.py) | 17 | 5 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_rtk3_creditor_inn_order.py) |
| [OCR-document-parser/tests/services/test_rtk3_evidence.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_rtk3_evidence.py) | 320 | 84 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_rtk3_evidence.py) |
| [OCR-document-parser/tests/services/test_rtk3_gemini_prompts.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_rtk3_gemini_prompts.py) | 104 | 33 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_rtk3_gemini_prompts.py) |
| [OCR-document-parser/tests/services/test_rtk3_inline_duty.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_rtk3_inline_duty.py) | 14 | 7 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_rtk3_inline_duty.py) |
| [OCR-document-parser/tests/services/test_rtk3_itemized_total.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_rtk3_itemized_total.py) | 138 | 30 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_rtk3_itemized_total.py) |
| [OCR-document-parser/tests/services/test_rtk3_joint_total.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_rtk3_joint_total.py) | 242 | 45 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_rtk3_joint_total.py) |
| [OCR-document-parser/tests/services/test_rtk3_literal_evidence.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_rtk3_literal_evidence.py) | 20 | 7 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_rtk3_literal_evidence.py) |
| [OCR-document-parser/tests/services/test_rtk3_public_payment_quotes.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_rtk3_public_payment_quotes.py) | 8 | 2 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_rtk3_public_payment_quotes.py) |
| [OCR-document-parser/tests/services/test_rtk3_regex_candidates.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_rtk3_regex_candidates.py) | 420 | 131 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_rtk3_regex_candidates.py) |
| [OCR-document-parser/tests/services/test_rtk3_regex_jev.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_rtk3_regex_jev.py) | 361 | 63 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_rtk3_regex_jev.py) |
| [OCR-document-parser/tests/services/test_rtk3_requisites.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_rtk3_requisites.py) | 38 | 20 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_rtk3_requisites.py) |
| [OCR-document-parser/tests/services/test_rtk3_review_regressions.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_rtk3_review_regressions.py) | 490 | 110 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_rtk3_review_regressions.py) |
| [OCR-document-parser/tests/services/test_rtk3_training_preparation.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_rtk3_training_preparation.py) | 12 | 7 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_rtk3_training_preparation.py) |
| [OCR-document-parser/tests/services/test_rtk_amount_reconciliation.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_rtk_amount_reconciliation.py) | 391 | 66 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_rtk_amount_reconciliation.py) |
| [OCR-document-parser/tests/services/test_rtk_confirmed_creditor.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_rtk_confirmed_creditor.py) | 112 | 17 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_rtk_confirmed_creditor.py) |
| [OCR-document-parser/tests/services/test_rtk_creditor_lookup.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_rtk_creditor_lookup.py) | 99 | 30 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_rtk_creditor_lookup.py) |
| [OCR-document-parser/tests/services/test_rtk_identity.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_rtk_identity.py) | 426 | 102 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_rtk_identity.py) |
| [OCR-document-parser/tests/services/test_rtk_profiles.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_rtk_profiles.py) | 14 | 9 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_rtk_profiles.py) |
| [OCR-document-parser/tests/services/test_split_terms.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_split_terms.py) | 39 | 15 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_split_terms.py) |
| [OCR-document-parser/tests/services/test_validator_contract_alignment.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/services/test_validator_contract_alignment.py) | 7 | 4 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Fservices%2Ftest_validator_contract_alignment.py) |
| [OCR-document-parser/tests/test_financial_manager_report_config.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/test_financial_manager_report_config.py) | 14 | 7 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Ftest_financial_manager_report_config.py) |
| [OCR-document-parser/tests/test_incident_notifications.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/test_incident_notifications.py) | 80 | 22 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Ftest_incident_notifications.py) |
| [OCR-document-parser/tests/test_openapi_documentation.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/test_openapi_documentation.py) | 43 | 14 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Ftest_openapi_documentation.py) |
| [OCR-document-parser/tests/test_pipeline_model_changes.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/test_pipeline_model_changes.py) | 29 | 17 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Ftest_pipeline_model_changes.py) |
| [OCR-document-parser/tests/test_pipeline_tracing.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/test_pipeline_tracing.py) | 24 | 8 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Ftest_pipeline_tracing.py) |
| [OCR-document-parser/tests/test_prometheus_exposition.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/test_prometheus_exposition.py) | 13 | 5 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Ftest_prometheus_exposition.py) |
| [OCR-document-parser/tests/test_queue_budget_and_lock.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/test_queue_budget_and_lock.py) | 19 | 25 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Ftest_queue_budget_and_lock.py) |
| [OCR-document-parser/tests/test_trace_archive.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/test_trace_archive.py) | 174 | 64 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Ftest_trace_archive.py) |
| [OCR-document-parser/tests/test_webhooks.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tests/test_webhooks.py) | 4 | 3 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftests%2Ftest_webhooks.py) |
| [OCR-document-parser/tools/trace_viewer.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/tools/trace_viewer.py) | 54 | 28 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Ftools%2Ftrace_viewer.py) |
| [OCR-document-parser/verify_traces.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/OCR-document-parser/verify_traces.py) | 13 | 2 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3AOCR-document-parser%2Fverify_traces.py) |
| [pdf_to_base64.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/pdf_to_base64.py) | 2 | 1 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3Apdf_to_base64.py) |
| [tools/scenario_map/build.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/tools/scenario_map/build.py) | 143 | 36 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3Atools%2Fscenario_map%2Fbuild.py) |
| [tools/scenario_map/call_targets.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/tools/scenario_map/call_targets.py) | 59 | 13 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3Atools%2Fscenario_map%2Fcall_targets.py) |
| [tools/scenario_map/control_flow.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/tools/scenario_map/control_flow.py) | 114 | 20 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3Atools%2Fscenario_map%2Fcontrol_flow.py) |
| [tools/scenario_map/imports_map.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/tools/scenario_map/imports_map.py) | 27 | 9 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3Atools%2Fscenario_map%2Fimports_map.py) |
| [tools/scenario_map/journeys.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/tools/scenario_map/journeys.py) | 24 | 7 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3Atools%2Fscenario_map%2Fjourneys.py) |
| [tools/scenario_map/local.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/tools/scenario_map/local.py) | 55 | 15 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3Atools%2Fscenario_map%2Flocal.py) |
| [tools/scenario_map/profile_routes.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/tools/scenario_map/profile_routes.py) | 14 | 6 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3Atools%2Fscenario_map%2Fprofile_routes.py) |
| [tools/scenario_map/record_examples.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/tools/scenario_map/record_examples.py) | 31 | 15 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3Atools%2Fscenario_map%2Frecord_examples.py) |
| [tools/scenario_map/routes.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/tools/scenario_map/routes.py) | 49 | 13 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3Atools%2Fscenario_map%2Froutes.py) |
| [tools/scenario_map/serve.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/tools/scenario_map/serve.py) | 19 | 5 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3Atools%2Fscenario_map%2Fserve.py) |
| [tools/scenario_map/sync.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/tools/scenario_map/sync.py) | 20 | 6 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3Atools%2Fscenario_map%2Fsync.py) |
| [tools/scenario_map/tests/test_local_gate.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/tools/scenario_map/tests/test_local_gate.py) | 32 | 8 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3Atools%2Fscenario_map%2Ftests%2Ftest_local_gate.py) |
| [tools/scenario_map/verify_control_flow.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/tools/scenario_map/verify_control_flow.py) | 58 | 13 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3Atools%2Fscenario_map%2Fverify_control_flow.py) |
| [tools/scenario_map/verify_player.py](https://github.com/suer-tech/OCR_document_reader/blob/e26672d21e00a31fdc76b0e73257d40a9d5e0c91/tools/scenario_map/verify_player.py) | 19 | 3 | [Развилки](DOCUMENT_PROCESSING_SCENARIOS.html#map/source%3Atools%2Fscenario_map%2Fverify_player.py) |

</details>

<!-- live-map:end -->

## Путь одного документа

`ingest / upload → проверка содержимого и ключа → файл + транзакция БД → публикация → доставка и блокировка run → подготовка входа → выбор профиля → извлечение и проверка полей → запись результата и done → webhook, если задан → ACK`. Статус и результат также читаются через GET независимо от доставки webhook.

Входной явно заданный профиль разрешается ещё до подготовки текста, что позволяет сразу выбрать чтение оригинальных страниц. При автоопределении классификатор получает извлечённый текст. YAML перечисляет шаги, а `PipelineEngine.run` регистрирует их прохождение. Файлы, модели и БД фактически вызываются из API, обработчика запуска и профильных сервисов. Для теста проверяйте эффект конкретного вызова. [API](https://github.com/suer-tech/OCR_document_reader/blob/e31b3629afdce812cf8363c3e41a3b0f1fc8114a/OCR-document-parser/src/ocr_platform/api/main.py) · [PipelineEngine](https://github.com/suer-tech/OCR_document_reader/blob/e31b3629afdce812cf8363c3e41a3b0f1fc8114a/OCR-document-parser/src/ocr_platform/orchestration/pipeline_engine.py) · [Обработчик запуска](https://github.com/suer-tech/OCR_document_reader/blob/e31b3629afdce812cf8363c3e41a3b0f1fc8114a/OCR-document-parser/src/ocr_platform/orchestration/run_processor.py)

### Приём и маршрутизация

| ID | Условие | Поведение и что проверить |
|---|---|---|
| IN-01 | JSON с base64 / multipart с файлом | Оба маршрута возвращают идентификаторы документа и запуска. Для нового запроса создаются оригинал, Document, DocumentFile, PipelineRun со статусом queued и IngestRequest. Публикация с attempt=0 после commit. Сверить ID на каждой границе. |
| IN-02 | Пустая загрузка, неподдерживаемый тип multipart, HTML под видом PDF, повреждённый DOC/DOCX | Для ошибок формата проверять HTTP 400, отсутствие публикации и записей. Схема запроса может отклонить отсутствующие обязательные параметры раньше обработчика. Проверка заголовка PDF допускает преамбулу и сама по себе не доказывает читаемость страниц. Невалидный base64 проверять отдельно от валидной кодировки с неверным содержимым. |
| IN-03 | Повтор ключа, в том числе одновременно | Существующий запрос возвращает прежние ID и статус. После конфликта записи API повторно читает победившую запись, иначе возможен 409. В JSON ключ может вычисляться из хеша байтов, источника и external_id; multipart требует явного ключа. **Пробел:** две конкурентные загрузки, число публикаций, файлов-сирот и запусков; тот же ключ с другими байтами или профилем. |
| IN-04 | Файл сохранён, commit БД сорвался / процесс исчез после commit до публикации | Файловое сохранение, транзакция и брокер — отдельные операции. Проверить состояние файла, записи, статус, повтор с тем же ключом и достижимость обработки. **Решение владельца:** кто обнаруживает и восстанавливает queued без доставки. |
| RT-01 | Явный тип, устаревший hint, тип отсутствует, явный unknown | В JSON приоритет у document_type, далее hint. Лишь при отсутствии типа вызывается классификация. В upload тип обязателен. Явный unknown пропускает классификатор. Для alias passport роутер учитывает page_type; отдельно проверять передачу признака из фактической точки входа. |
| RT-02 | Классификатор не ответил, низкая уверенность, тип неизвестен, источник несовместим | Сверить profile_id, document_type и источник решения. Для confidence ниже 0.7 выбирается unknown, на границе 0.7 результат не отбрасывается по порогу. При несовместимом источнике — default. Для произвольного явного имени проверять отдельно тип документа и назначенный профиль. Два explicit_only профиля исключены из предложений классификатору. |
| TXT-01 | Текстовый PDF / скан / смешанный PDF / изображение | Ридеры текстового слоя идут по порядку профиля. При пустом тексте — предусмотренный OCR либо прямой vision. Для обычного RouterAI OCR проверить исключение, пустой ответ, переход к Tesseract и пустой результат обоих. Для специального direct_vision_fallback проверить страницу только с номерами и смешанный PDF. |
| TXT-02 | DOC, DOCX, TXT; повтор обработки | Проверить порядок текста и таблиц, потерю пробелов, отсутствие конвертера, битый контейнер, пустой текст. Для отчёта управляющего DOCX сохраняет строки таблиц. Непустую TextVersion можно читать при повторе; у явного заявления о банкротстве и при чтении страниц напрямую есть исключения. Проверить источник текста и число обращений к OCR. |
| TXT-03 | Нет записи файла / путь есть в БД, но оригинал исчез | При отсутствии записи оркестратор возбуждает ошибку. Общий ридер при отсутствующем пути способен вернуть пустой текст, специализированные читатели обрабатывают ошибку иначе. **Пробел:** прогнать утрату файла до и после сохранения TextVersion, проверить конечный статус, повторы и видимость причины. |

[Роутер](https://github.com/suer-tech/OCR_document_reader/blob/e31b3629afdce812cf8363c3e41a3b0f1fc8114a/OCR-document-parser/src/ocr_platform/orchestration/router.py) · [Правила определения типа](https://github.com/suer-tech/OCR_document_reader/blob/e31b3629afdce812cf8363c3e41a3b0f1fc8114a/OCR-document-parser/src/ocr_platform/config/pipelines/system/router.yaml) · [Валидация содержимого](https://github.com/suer-tech/OCR_document_reader/blob/e31b3629afdce812cf8363c3e41a3b0f1fc8114a/OCR-document-parser/src/ocr_platform/services/document_content_validation.py) · [Чтение текста](https://github.com/suer-tech/OCR_document_reader/blob/e31b3629afdce812cf8363c3e41a3b0f1fc8114a/OCR-document-parser/src/ocr_platform/services/ocr_service.py)

### Отказы, повторы и наблюдаемый результат

| ID | Место отказа | Поведение | Что должно быть видно в проверке |
|---|---|---|---|
| Q-01 | RabbitMQ недоступен при публикации | publish_ingest_job переключается на выполнение внутри процесса: create_task при активном event loop, иначе asyncio.run. Только исключение, дошедшее до API из публикации, переводит run в failed и даёт 503. | Проверить обе ветви, число обработок, ответ API и БД после завершения. **Пробел:** остановка процесса после ответа 202; отдельная проверка неясного исхода публикации при обрыве связи. |
| Q-02 | Второй воркер получил уже занятый run | PostgreSQL advisory lock охватывает обработку. При занятом запуске consumer делает nack(requeue=True) и паузу 5 с. Воркер не расходует прикладную попытку. SQLite проверяет исключение только внутри процесса. | Проверены вызовы nack, пауза, отсутствие ack и изменения статуса в изолированных тестах. Межпроцессное исключение проверять на отдельных соединениях PostgreSQL. |
| Q-03 | Воркер завершил запись, пропал до ACK | Повторный запуск со статусом done выходит до извлечения. ACK делается после возврата обработчика. Для отдельных ошибок соединения _safe_ack повторяет попытку до трёх раз. | **Пробел:** смоделировать повторную доставку после commit; одна версия результата, один набор оценок, ноль повторных запросов к модели. Отдельно проверить окно до отправки webhook. |
| Q-04 | Битый JSON доставки / отсутствует ID / исключение самого handler | Общая ветка consumer логирует исключение и пытается ACK. Для занятой задачи действует специальная ветка Q-02. Потеря соединения при consume вызывает переподключение. | **Решение владельца:** какой класс ошибок доставки допустимо подтверждать, куда попадает невосстановимое сообщение и как обнаружить потерянную работу. Проверить реальный ACK/NACK, а также состояние run. |
| W-01 | Обработчик или БД выбросили обычное исключение | Внутренний обработчик пытается записать failed и сообщить об ошибке. Воркер с оставшимся бюджетом записывает retrying и публикует attempt+1; после исчерпания записывает failed. По умолчанию worker_max_retries=3, исходная попытка 0. | Проверить первую/последнюю разрешённую попытку и следующую ошибку, retry_count, last_error, finished_at, число публикаций, ID. Ошибка записи самого failed/retrying может изменить дальнейший исход (Q-04). |
| W-02 | UsageLimitExceeded / общий таймаут запуска | Исчерпание бюджета LLM — терминальная ошибка воркера. Общий таймаут 1800 с обрабатывается отдельной обёрткой: она сохраняет failed и возвращается. При успешной записи обработчик доставки доходит до ACK. | Бюджет проверен на уровне воркера. **Пробел:** отмена в ожидании LLM/БД и при завершении, освобождение lock, отсутствие новой публикации, фактическое наличие webhook при таймауте. |
| LLM-01 | Временная ошибка модели / пустое обязательное поле / исчерпан бюджет инструментов | Различать повтор запроса по полю, резервную модель/метод профиля, повтор всего задания и повтор доставки. У BoundedAgent предусмотрено до трёх обращений с инструментами и при наличии их результатов одна финализация без инструментов; более строгие ограничения вызывающего кода сохраняются. | Счётчики по уровням; история свидетельств сохранена, невалидный финальный ответ не перезапускает поиск. Для профильного retry заполненные поля, нули и осмысленные false сохраняются согласно контракту поля. |
| DB-01 | Сбой до записи текста / текст записан, извлечение прервано / ошибка финального commit | TextVersion фиксируется отдельно. StructuredVersion, QualityScore и done записываются вместе. | **Пробел:** искусственно оборвать каждую границу и открыть новую сессию БД. Проверить видимые версии и статус, восстановление из кэша, отсутствие двойного результата после повторной доставки. |
| OUT-01 | GET во время queued, retrying, failed, done; отсутствующий run или документ | Статус читается через /pipeline-runs/{id}. /documents/{id}/result использует последний run документа и его версии. Для отсутствующего документа/запуска есть 404. Структурированный результат может отсутствовать или быть исторической JSON-строкой. | Сверять ID, поля, raw_text, оценки, причину ручной сверки. Ошибка валидации полей может сосуществовать с done. Для RTK3 v2 учитывать пересчёт качества при чтении. |
| OUT-02 | Пустые обязательные поля, низкая оценка, профильная причина сверки | review_requirement сначала учитывает специальные validation_issues, затем применяет общий порог overall ≥ 0.75. YAML-пороги и шаг route_to_human_review сами по себе не доказывают создание задачи оператору. | Проверить границы порога и высокий балл с обязательной причиной ручного разбора. Сверить GET и webhook одного run, включая исторические результаты. |
| OUT-03 | [Обязательное поле осталось пустым после проверки JEV](JEV_REQUIRED_NULL.md) | При `absent` и `uncertain` сохранить `null` без повторного извлечения. При `present` запросить поле один раз. Если значения нет, во всех профилях обязательна ручная сверка. | Проверить `jev_field_requires_review`, `errors` и `human_review_required=true` в GET и вебхуке даже при высокой оценке. Для РТК-2 при отсутствии подачи проверять наличие даты поступления именно этого требования в суд. |
| N-01 | Клиент передал webhook_url / адрес отсутствует / timeout, HTTP 4xx или 5xx | После done возможен pipeline_completed. При исключении внутри обработки возможен pipeline_failed ещё до решения воркера о retry. Отправка делает POST с таймаутом 10 с; HTTP-статус логируется, исключение перехватывается. | Проверять порядок событий для одной попытки и одного run, число запросов и доступность результата при сбое получателя. **Решение владельца:** сообщать ли о каждой попытке или только об окончательном сбое, нужна ли гарантированная доставка. |
| N-02 | Падение API/воркера, рост очереди, всплеск 5xx | Операторские сигналы определяет admin_ops/alerts.py по агрегированным метрикам с повторным наблюдением и cooldown. Клиентский callback относится к отдельному документу. | При тестировании отдельно фиксировать адресата, условие, окно и число уведомлений. Для обычного сбоя документа не предполагать автоматическое сообщение в Telegram. |

[Публикация и ACK](https://github.com/suer-tech/OCR_document_reader/blob/e31b3629afdce812cf8363c3e41a3b0f1fc8114a/OCR-document-parser/src/ocr_platform/queueing/rabbitmq.py) · [Решения воркера](https://github.com/suer-tech/OCR_document_reader/blob/e31b3629afdce812cf8363c3e41a3b0f1fc8114a/OCR-document-parser/src/ocr_platform/workers/pipeline_worker.py) · [Блокировка](https://github.com/suer-tech/OCR_document_reader/blob/e31b3629afdce812cf8363c3e41a3b0f1fc8114a/OCR-document-parser/src/ocr_platform/storage/pipeline_lock.py) · [Валидация и ручная сверка](https://github.com/suer-tech/OCR_document_reader/blob/e31b3629afdce812cf8363c3e41a3b0f1fc8114a/OCR-document-parser/src/ocr_platform/services/validation_service.py) · [Операторские сигналы](https://github.com/suer-tech/OCR_document_reader/blob/e31b3629afdce812cf8363c3e41a3b0f1fc8114a/OCR-document-parser/admin_ops/alerts.py)

## Профили и их развилки

Для каждого профиля ниже перечислены поля непосредственно из YAML в закреплённом коммите. Обязательность в YAML — исходная точка; исключения, условные поля, вложенные списки и вычисляемые значения проверяются по профильному контракту. Для моделей указан выбор конфигурации, доступность провайдера проверяется отдельно.

### Решение суда · `court_decision_ru`

Из текста собираются кандидаты regex с источниками. JEV оценивает кандидата по правилу поля; для его отказа, отсутствия или ошибки проверяется переход к выборочному Argon. Для полей в режиме direct LLM маршрут отдельный.

Проверять принятие на пороге и отклонение ниже, ошибку JEV, отсутствие подтверждающей цитаты, сохранность одобренных соседних полей. При отказе опорной даты перепроверяются зависимые срок, время или адрес; сверить явную дату и расчётную, причину ручной сверки. Отдельно проверять идентичность должника, судьи и управляющего.

- Обязательные поля YAML (12) — `debtor_full_name`, `debtor_gender`, `debtor_birth_place`, `debtor_birth_date`, `debtor_snils`, `debtor_registration_address`, `debtor_inn`, `case_number`, `judge_full_name`, `court_name`, `decision_date`, `document_basis`.
- Остальные поля YAML (15) — `financial_manager_full_name`, `resolutive_part_date`, `procedure_type`, `procedure_end_date`, `procedure_end_date_is_calculated`, `application_acceptance_date`, `next_session_date`, `next_session_time`, `court_hearing_address`, `procedure_duration_months`, `procedure_end_date_source`, `early_report_required`, `early_report_deadline`, `motivating_part`, `resolutive_part`.
- Конфигурация: `regex_jev`; ocr — `google/gemini-2.5-flash-lite`, llm_extraction — `google/gemini-4-argon`, verification — `typesafe/jev-1.14`. [Профиль](https://github.com/suer-tech/OCR_document_reader/blob/e31b3629afdce812cf8363c3e41a3b0f1fc8114a/OCR-document-parser/src/ocr_platform/config/pipelines/profiles/court_decision_ru.yaml)
- Проверенный пример: `test_fallback_cannot_overwrite_an_approved_field`. [Тест](https://github.com/suer-tech/OCR_document_reader/blob/e31b3629afdce812cf8363c3e41a3b0f1fc8114a/OCR-document-parser/tests/services/test_court_regex_jev.py)

### Заявление о включении требования · `rtk`

Для обычного кредитора и налогового документа действуют разные ветви. Для обычного используются в том числе объединённое извлечение и проверка кредитора/ИНН; суммы и основания привязываются к заявленному требованию.

Сравнить юрлицо, физлицо и налоговый орган, однозначный/неподтверждённый ИНН, несколько компонентов суммы и чужие суммы в тексте. На частичном ответе проверять адресный повтор и сохранность уже установленных значений. Отдельный сквозной тест налоговой ветви нужен для вывода о её покрытии.

- Обязательные поля YAML (4) — `creditor`, `claims_amount`, `grounds`, `case_number`.
- Остальные поля YAML (1) — `creditor_inn`.
- Конфигурация: ocr — `google/gemini-2.5-flash-lite`, llm_extraction — `anthropic/claude-sonnet-5.5`. [Профиль](https://github.com/suer-tech/OCR_document_reader/blob/e31b3629afdce812cf8363c3e41a3b0f1fc8114a/OCR-document-parser/src/ocr_platform/config/pipelines/profiles/rtk.yaml)
- Проверенный пример: `test_rtk_combined_extraction`. [Тест](https://github.com/suer-tech/OCR_document_reader/blob/e31b3629afdce812cf8363c3e41a3b0f1fc8114a/OCR-document-parser/tests/services/test_pipeline_refinements.py)

### Рассмотрение требований · `rtk2`

Основное дело выделяется из шапки. Дата подачи связывается с конкретным кредитором. Входящая регистрация не заменяет подачу. Если не подтверждено наименование кредитора или дата подачи либо неясна возможность представить отзыв, JEV получает полный текст документа и предложенные значения. Цитаты модели и причины отклонения остаются в локальной валидации. Когда отклонены и кредитор, и дата, JEV сначала проверяет наименование и роль кредитора по текущему требованию. Только после подтверждения имени JEV отдельным запросом проверяет дату подачи для этого кредитора. Если кредитор уже подтверждён локально, дата проверяется в первом запросе. Дата должна присутствовать в тексте. Отказ по дате не отменяет подтверждение кредитора. Для отзыва проверяется исходный ответ true или false. В текущей резолютивной части поручение, общее право, предложение или срок представления отзыва на требование дают true. «Отзыв (возражения) на требование» даёт true. Возражения без такого отзыва и отзыв на сами возражения дают false. В смешанном перечне приоритет имеет самостоятельный отзыв на требование. При сравнении названия кредитора с разметкой считать отдельно точные совпадения и совпадения после casefold(), сохраняя исходный регистр в результате. Если предмет отзыва не установлен или ответ модели расходится с локальным решением, JEV проверяет отдельно предложенное значение поля по тексту документа. По каждому полю обе оценки JEV должны достигнуть порога профиля. При отказе или недоступности JEV после повтора исходное значение сохраняется для ручной сверки. Контрольная дата определяется отдельно.

Проверить несколько номеров в шапке; отсутствие даты подачи; упоминание другого участника; явно назначенное заседание; false как заполненное логическое значение. В сквозной ветке сверять сохранённые значения, причины ручной проверки, GET и callback.

- Обязательные поля YAML (7) — `case_number`, `creditor_name`, `creditor_application_date`, `decision_date`, `debtor_full_name`, `procedure_type`, `review_required`.
- Остальные поля YAML (2) — `financial_manager_full_name`, `hearing_date`.
- OCR — `google/gemini-3.5-flash-lite`, извлечение — `google/gemini-4-argon`, проверка — `typesafe/jev-1.14`. [Профиль](../../OCR-document-parser/src/ocr_platform/config/pipelines/profiles/rtk2.yaml)
- Проверенный пример: `test_worker_storage_webhook_and_get_share_rtk2_contract`. [Тест](https://github.com/suer-tech/OCR_document_reader/blob/e31b3629afdce812cf8363c3e41a3b0f1fc8114a/OCR-document-parser/tests/services/test_rtk2_contract.py)

### Включение в реестр (ЕФРСБ) · `rtk3`

**Общий итог по договорам и отдельная госпошлина.** Если суд указал единый долг по договорам одной очереди и отдельным пунктом взыскал госпошлину, РТК-3 сохраняет подтверждённый итог без этой пошлины. Перечисленные части долга должны сходиться до копейки. Отсутствие разбивки в акте допускает пустые суммы строк без ручной сверки. При спорной пошлине, другом денежном требовании или расхождении итогов этот способ подтверждения не применяется. Проверить совпадение итогов и статусов в базе, GET и вебхуке, а также сохранение проверки по независимым замечаниям.

Кандидаты и выдержки проходят профильную проверку JEV/Argon. Раздельно отслеживаются номер дела и обособленного спора, стороны, включённые требования, отдельно пошлина и санкции. Дата публикации КАД возвращается null.

Проверить реестр и документ с совпадающими/разными ИНН, недоступный справочник, ответ модели без подтверждения. Для каждой строки claims проверить нулевую и неизвестную сумму, сумму основного долга против общего итога, отдельно присуждённую и уже включённую пошлину, залог и пределы целевого повтора. Для сохранённого старого формата и v2 сверять GET, качество и признак сверки.

- Обязательные поля YAML (8) — `document_case_number`, `case_number`, `debtor_inn`, `creditor_inn`, `inclusion_date`, `creditor`, `total_claimed_amount`, `claims`.
- Остальные поля YAML (5) — `kad_publication_date`, `grounds_ocr`, `pledge_resolution`, `grounds`, `secured_by_pledge`.
- Активный [профиль](../../OCR-document-parser/src/ocr_platform/config/pipelines/profiles/rtk3.yaml) использует `regex_jev`, OCR `google/gemini-3.5-flash-lite`, извлечение `google/gemini-4-argon` и проверку `typesafe/jev-1.14`.
- Проверенный пример: `test_principal_retry_preserves_zero_and_binds_the_missing_row`. [Тест](https://github.com/suer-tech/OCR_document_reader/blob/e31b3629afdce812cf8363c3e41a3b0f1fc8114a/OCR-document-parser/tests/services/test_rtk3_regex_jev.py)

### Паспорт, главный разворот · `passport_main`

Страницы PDF/изображения подаются модели как оригинал; DOC/DOCX/TXT в версии GitHub читаются текстовым путём. Для распознанного паспорта сохраняются raw_text, поля и результат нормализации.

Проверять несколько страниц, поворот/пустую страницу, неполное ФИО, лишние символы серии, неподтверждённые цифры. Различать валидный ответ без обязательного поля (целевой повтор) и обрыв/невалидный ответ. Валидность формата и действительное совпадение с визуальной разметкой проверяются раздельно.

- Обязательные поля YAML (10) — `passport_series`, `passport_number`, `last_name`, `first_name`, `gender`, `birth_date`, `birth_place`, `issue_date`, `department_code`, `issued_by`.
- Остальные поля YAML (1) — `patronymic`.
- Конфигурация: `direct_vision`; llm_extraction — `google/gemini-3-flash-preview`. [Профиль](https://github.com/suer-tech/OCR_document_reader/blob/e31b3629afdce812cf8363c3e41a3b0f1fc8114a/OCR-document-parser/src/ocr_platform/config/pipelines/profiles/passport_main.yaml)
- Проверенный пример: `test_direct_image_retries_only_missing_required_fields_bypasses_text_agent`. [Тест](https://github.com/suer-tech/OCR_document_reader/blob/e31b3629afdce812cf8363c3e41a3b0f1fc8114a/OCR-document-parser/tests/services/test_passport_vision.py)

### Паспорт, регистрация · `passport_registration`

Целевой результат — адрес регистрации, из него уточняются составляющие адреса и индекс. Чтение оригинала и текстовых форматов следует паспортному маршруту.

Проверить явный адрес, отсутствие адреса, индекс от модели против результата проверки по адресу, недоступное уточнение. Проверять число вызовов модели и поиска, отсутствие подстановки произвольного индекса, ручную сверку при отсутствии обязательного адреса.

- Обязательные поля YAML (1) — `registration_address`.
- Остальные поля YAML (4) — `post_index`, `region`, `city`, `street`.
- Конфигурация: `direct_vision`; llm_extraction — `google/gemini-3-flash-preview`. [Профиль](https://github.com/suer-tech/OCR_document_reader/blob/e31b3629afdce812cf8363c3e41a3b0f1fc8114a/OCR-document-parser/src/ocr_platform/config/pipelines/profiles/passport_registration.yaml)
- Проверенный пример: `test_registration_verifies_index_without_another_model_request`. [Тест](https://github.com/suer-tech/OCR_document_reader/blob/e31b3629afdce812cf8363c3e41a3b0f1fc8114a/OCR-document-parser/tests/services/test_passport_vision.py)

### Заявление о банкротстве · `bankruptcy_application`

Извлечение реквизитов должника из шапки. Для текстового PDF предпочтителен PyMuPDF; для скана или смешанного PDF предусмотрено чтение оригинала. Профиль выбирает llm_header; заполненные поля защищены при повторе.

Отдельные маршруты для паспорта РФ и иностранного без серии, подтверждённого отсутствия и пустого обязательного поля. Проверить до трёх адресных повторов, чужой адрес для корреспонденции, повреждённый ответ. Для номера, прочитанного с изображения, проверить запись причины ручной сверки. Метка «Должник:/Заявитель:» в начале цитаты необязательна при дословной цитате до заголовка заявления без признаков других лиц. Отклонённую текстовую шапку проверяет JEV (порог 0.6) с полным исходным текстом и кандидатом. При таймауте или отказе провайдера без оценки шлюз делает один повтор. Оценка ниже порога завершает проверку сразу. При подтверждении дозаполняются пустые обязательные поля с сохранением решения JEV. Чужой блок, текст вне шапки и подменённые реквизиты не принимаются даже при одобрении личности. При отрицательной оценке или недоступности JEV подтверждённые исходником значения сохраняются, а `debtor_header` требует ручной сверки. Тесты: `test_header_without_label_is_accepted_from_literal_source_without_jev`, `test_rejected_header_is_checked_by_jev_with_candidate_and_source`, `test_unavailable_jev_keeps_values_and_stops_retries`.

- Обязательные поля YAML (11) — `passport_series`, `passport_number`, `last_name`, `first_name`, `gender`, `birth_date`, `birth_place`, `issue_date`, `department_code`, `issued_by`, `registration_address`.
- Остальные поля YAML (5) — `patronymic`, `post_index`, `region`, `city`, `street`.
- Шапку извлекает `google/gemini-4-argon`. При отклонении цитаты должника используется `typesafe/jev-1.14`. После ответа JEV почтовый адрес суда перед ФИО допускается при дословном совпадении блока и проверке ролей. [Профиль](../../OCR-document-parser/src/ocr_platform/config/pipelines/profiles/bankruptcy_application.yaml)
- Проверенный пример: `test_foreign_number_and_null_series_do_not_cause_retries`. [Тест](https://github.com/suer-tech/OCR_document_reader/blob/e31b3629afdce812cf8363c3e41a3b0f1fc8114a/OCR-document-parser/tests/services/test_bankruptcy_application_llm.py)

### Акт завершения процедуры · `procedure_completion`

Только явный выбор. Сопоставляются вид акта, резолютивная часть, результат завершения РИ/РД, переход к следующей процедуре и условия освобождения от долгов. Для признака завершения допускается заголовок ОПРЕДЕЛИЛ или РЕШИЛ непосредственно перед первым распоряжением. Если цитата не подтверждена, JEV сверяет предложенное логическое значение с полным текстом без цитаты и причины отклонения. Подтверждение по обоим вопросам позволяет заново определить статус освобождения от долгов. Отказ или недоступность оставляет признак пустым для ручной сверки.

Проверять завершение без перехода, РД → РИ, явную и вычисленную даты, частичное освобождение и исключённых кредиторов, соглашение с залоговым кредитором, отсутствие опоры для спорного значения. Для исторических записей и новых ответов сверять причину ручной проверки и представление в GET.

- Обязательные поля YAML (6) — `document_is_completion_act`, `document_type`, `case_number`, `judicial_act_date`, `completion_result`, `resolutive_part_text`.
- Остальные поля YAML (26) — `document_title`, `case_number_raw`, `court_name`, `judge_name`, `resolutive_part_date`, `debtor_full_name`, `debtor_aliases`, `debtor_inn`, `debtor_snils`, `financial_manager_full_name`, `completed_procedure_type`, `next_procedure_type`, `debt_release_status`, `debt_release_text`, `debt_release_reason_text`, `excluded_creditors`, `secured_creditor_settlement_approved`, `secured_creditor_settlement_text`, `new_procedure_start_date`, `new_procedure_end_date`, `new_procedure_end_date_is_calculated`, `next_session_date`, `next_session_time`, `next_session_address`, `intermediate_report_required`, `intermediate_report_deadline`.
- Извлечение — `google/gemini-4-argon`, резервная модель — `deepseek/deepseek-v4.1-flash-1214`, проверка — `typesafe/jev-1.14`. [Профиль](../../OCR-document-parser/src/ocr_platform/config/pipelines/profiles/procedure_completion.yaml)
- Проверенный пример: `test_worker_and_get_use_the_same_completion_result`. [Тест](https://github.com/suer-tech/OCR_document_reader/blob/e31b3629afdce812cf8363c3e41a3b0f1fc8114a/OCR-document-parser/tests/services/test_procedure_completion.py)

### Отчёт финансового управляющего · `financial_manager_report`

Только явный выбор. PDF обрабатывается постранично, учитываются текстовый слой, сканы и смешанные страницы. В GitHub-срезе также поддержаны изображения, DOC, DOCX и TXT. Оцениваются обязательные значения и привязка показателей к строкам и страницам документа.

Проверять инвентаризацию, продажи имущества, реестр, текущие платежи: отсутствие раздела, нечитаемая ячейка, явный ноль, промежуточный итог. При проблеме суммы повтор использует контекст той же строки. При сбое транскрипции сохранять доступный текст и обозначение проблемной страницы; сверять evidence через API и webhook.

- Обязательные поля YAML (9) — `case_number`, `debtor_full_name`, `procedure_type`, `report_date`, `property_inventory`, `property_sales`, `creditor_register`, `current_payments`, `report_text_complete`.
- Остальные поля YAML (2) — `debtor_inn`, `inventory_date`.
- Конфигурация: `llm_report_pdf`; llm_extraction — `google/gemini-4-argon`. [Профиль](https://github.com/suer-tech/OCR_document_reader/blob/e31b3629afdce812cf8363c3e41a3b0f1fc8114a/OCR-document-parser/src/ocr_platform/config/pipelines/profiles/financial_manager_report.yaml)
- Проверенный пример: `test_report_accepts_supported_formats_through_api_worker_and_webhook`. [Тест](https://github.com/suer-tech/OCR_document_reader/blob/e31b3629afdce812cf8363c3e41a3b0f1fc8114a/OCR-document-parser/tests/services/test_financial_manager_report.py)

### Неизвестный документ · `unknown`

Ветка явного unknown, низкой уверенности или fallback классификатора. В YAML нет предметных полей; оркестратор всё равно выполняет общий маршрут и добавляет служебное время начала обработки.

Проверить отдельно явный unknown без классификатора и автоматический fallback. Сверять raw_text, служебные поля, качество и причину ручной сверки. Прошедший тест ниже показывает сбой классификации; полный путь неизвестного документа до GET и webhook остаётся отдельной проверкой.

- Обязательные поля YAML (0) — нет.
- Остальные поля YAML (0) — нет.
- Конфигурация: ocr — `google/gemini-2.5-flash`. [Профиль](https://github.com/suer-tech/OCR_document_reader/blob/e31b3629afdce812cf8363c3e41a3b0f1fc8114a/OCR-document-parser/src/ocr_platform/config/pipelines/profiles/unknown.yaml)
- Проверенный пример: `test_classifier_failure_returns_unknown_without_trying_another_model`. [Тест](https://github.com/suer-tech/OCR_document_reader/blob/e31b3629afdce812cf8363c3e41a3b0f1fc8114a/OCR-document-parser/tests/services/test_document_type_single_model.py)

## Как проверять изменение по этой карте

1. Определить вход, изменённый переход, все профили-потребители и соседнюю границу, на которой результат становится виден другому компоненту. Для изменений очереди проверять также последующее состояние БД и повторную доставку. Для общего валидатора перечислять затронутые поля по каждому профилю.
2. Ревьюеры до запуска тестов указывают ID сценария, условия, ожидаемое наблюдение, источник правила и точный pytest node ID. Если требования расходятся с реализацией, записать вопрос отдельно от дефекта. Если тест подменяет запись в БД, ему можно засчитать решение воркера, но для видимости результата в новой сессии нужен другой тест.
3. После исправлений дополнить тесты по открытым переходам и выполнить ocr-testing. В рабочей версии скилла у сценария есть `title`, последовательность `steps`, `tests` и `branches`. Привязывать контрольные дуги к строкам проверяемого коммита. Один прошедший тест должен выполнить контрольные переходы **и проверить итог assertions**. Для распределённого маршрута явно указывать, где используется ASGI, SQLite, заглушка брокера или имитация модели.
4. В отчёте различать «воспроизведено», «частично проверено», «тест отсутствует/не найден», «требуется решение». После правки обновлять строку карты, ссылку на код/тест и доказательство того же снимка. Качество OCR на настоящих документах измерять отдельно на размеченных данных.

## Что проверено на срезе

| Сценарий | Какой результат подтвердил офлайн-прогон | Что проверяется отдельно |
|---|---|---|
| IN-01/02 | Обе точки входа отчёта управляющего; для не-PDF форматов проверен путь до результата и callback. В тесте валидации отвергнут HTML вместо PDF. | Конкуренция запросов, падение БД и брокера. |
| RT-02 / unknown | При сбое классификатора выбран unknown без обращения ко второй модели. | GET/webhook неизвестного документа с пустым и непустым текстом. |
| Q-02 / W-02 | Занятый run возвращён в очередь; SQLite-lock освобождается. Исчерпанный бюджет передан в терминальную ветку воркера. | PostgreSQL с двумя отдельными процессами; запись ошибки и ACK при таймауте. |
| LLM-01 | После невалидной финализации поиск с инструментами не начинается заново. Для заявления проверены адресные повторы и иностранный паспорт без серии. | Перезапуск процесса во время внешнего обращения. |
| TXT-01/02 и паспортные профили | Параметризованный тест воркера охватывает успешный ответ, ошибки HTTP, рендера и ответа, текст, DOCX и DOC для обеих страниц паспорта. | Разметка реальных повёрнутых, обрезанных, многостраничных документов. |
| OUT-01/02 | Проверены профиль РТК-2 от воркера до GET/webhook, акт о завершении до GET, чтение паспортных исторических записей и сохранение проверенных полей суда при fallback. | Совпадение всех внешних представлений для остальных профилей при частичном результате. |
| N-01 | Тесты вызова webhook воспроизводят успешное обращение и исключение; профильные тесты перехватывают переданный payload. | Доступность реального клиента, HTTP 500 без исключения, падение процесса после done. |

Два изолированных офлайн-прогона через `ocr-testing/scripts/run_tests.py` на коде и тестах `e31b362`: **32 + 63 = 95 успешных параметризованных примеров**. Использованы тестовые настройки и блокировка внешней сети. Это выборка маршрутов; процент покрытия строк или ветвей в этих прогонах не измерялся. В сквозных тестах внешние компоненты подменены согласно фикстурам. Результат не удостоверяет доставку на реальный webhook, фактическое качество модели или межпроцессную блокировку PostgreSQL.

Точные селекторы для повторения (относительно `OCR-document-parser`):

**Прогон 1**

- `tests/test_queue_budget_and_lock.py`
- `tests/test_webhooks.py`
- `tests/services/test_document_content_validation.py`
- `tests/services/test_document_type_single_model.py::test_classifier_failure_returns_unknown_without_trying_another_model`
- `tests/services/test_court_regex_jev.py::test_fallback_cannot_overwrite_an_approved_field`
- `tests/services/test_pipeline_refinements.py::test_rtk_combined_extraction`
- `tests/services/test_rtk2_contract.py::test_worker_storage_webhook_and_get_share_rtk2_contract`
- `tests/services/test_rtk3_regex_jev.py::test_principal_retry_preserves_zero_and_binds_the_missing_row`
- `tests/services/test_passport_vision.py::test_direct_image_retries_only_missing_required_fields_bypasses_text_agent`
- `tests/services/test_passport_vision.py::test_registration_verifies_index_without_another_model_request`
- `tests/services/test_bankruptcy_application_llm.py::test_foreign_number_and_null_series_do_not_cause_retries`
- `tests/services/test_procedure_completion.py::test_worker_and_get_use_the_same_completion_result`
- `tests/services/test_financial_manager_report.py::test_report_accepts_supported_formats_through_api_worker_and_webhook`
- `tests/services/test_agent_budget.py::test_invalid_final_answer_does_not_restart_search`

**Прогон 2**

- `tests/services/test_court_regex_jev.py::test_current_profile_accepts_at_point_six_and_routes_lower_scores_to_llm`
- `tests/services/test_rtk3_creditor_inn_order.py::test_creditor_inn_resolution`
- `tests/services/test_rtk3_award_balance.py::test_partial_answer_cannot_authorize_a_balance`
- `tests/services/test_rtk3_inline_duty.py::test_fee_cannot_be_added_to_unreconciled_breakdown`
- `tests/services/test_bankruptcy_application_llm.py::test_only_required_empty_fields_get_three_retries`
- `tests/services/test_procedure_completion.py::test_partial_release_keeps_literal_creditor_basis_and_requests_review`
- `tests/services/test_passport_validation.py::test_get_result_revalidates_historical_data_without_rewriting_it`
- `tests/services/test_passport_vision.py::test_worker_routes_passport_input_and_saves_results`
- `tests/services/test_financial_manager_report.py::test_gateway_failure_leaves_fields_unknown_but_returns_native_text`
- `tests/services/test_rtk2_contract.py::test_incoming_registration_never_substitutes_for_filing_date`

### Приоритеты следующей проверки

1. **Потеря или дубль задания.** Сценарии IN-03/04, Q-01/03/04 и DB-01 проверять разрывами до/после commit, publish и ACK. Наблюдать число фактических обработок, остаток в очереди и сохранённый результат.
2. **Что видит клиент при повторе.** Для W-01/02 и N-01 воспроизвести ошибку → retrying → успех, исчерпание попыток и таймаут. Записать всю последовательность статусов и callback; согласовать публичную семантику временного failed.
3. **Потеря отдельных данных.** Для каждого профиля пройти обязательные и условные поля, валидные нули/false, пустые значения и неподтверждённую привязку к стороне, строке или странице. Для unknown проверить весь выходной контракт. Чтобы сделать вывод о точности распознавания паспорта, нужны разрешённые локальные визуальные эталоны.

**Различия рабочих копий.** На момент сверки основная локальная ветка имела HEAD `3f4efed` и незакоммиченные правки. В её API ещё встречается ограничение financial_manager_report только PDF; паспортный текстовый маршрут, строки таблиц DOCX и часть правил RTK3 отличаются от GitHub. При ревью этих участков фиксировать версию исходников. Указанный корневым AGENTS.md файл `OCR-document-parser/docs/PASSPORT_QUALITY_CONTEXT.md` не найден в рабочей копии и дереве GitHub-среза. Паспортные сценарии выведены из YAML, исполняемого кода и тестов; экспериментальный процесс улучшения распознавания следует сверять с отдельным паспортным контекстом, когда он доступен.
