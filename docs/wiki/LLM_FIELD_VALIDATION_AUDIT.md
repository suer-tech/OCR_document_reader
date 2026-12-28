# Поля LLM и последующая проверка в OCR

**[Итоги статической сверки инструкций, схем и валидаторов](LLM_VALIDATOR_MISMATCHES.md)**. В таблицах ссылки ведут к условиям отказа или замечаниям к запросу с префиксом S. Прочерк означает, что при чтении кода явного расхождения не найдено. «Код» означает отсутствие отдельного содержательного ответа модели. Оценка относится к локальным инструкциям, без прогона документов и без проверки удалённых переопределений Langfuse.

Столбец «Доказательство» показывает, что запрошено у модели для проверки поля. «Без отдельной цитаты» допускает проверку значения по документу средствами обработчика. В профилях паспорта общая транскрипция не заменяет проверку роли владельца. В таблицах отчёта управляющего и в требованиях РТК-3 детализация приведена после перечня полей.

**Исторический снимок от 22.12.2026.** Исходные таблицы и подсчёт полей относятся к ветке `codex/rtk3-separate-duty-20261222`, базе `43a47b6` и незакоммиченным изменениям на момент аудита. Номера замечаний обозначают исходные риски. Ссылки на код открывают файлы текущего дерева. Для определения действующего контракта сверяйте YAML, схему конкретного запроса и обработчик. Версия работающих контейнеров в рамках этого аудита не проверялась.

## Изменения после исходной сверки

РТК-3 вернули к варианту без графа дополнительных вопросов. Последующие изменения перечислены по локальному коду. В таблице разделены ключи ответа LLM и поля, которые система добавляет в итоговый результат.

| Пункт | Профиль | Что изменилось |
| --- | --- | --- |
| [S01](LLM_VALIDATOR_MISMATCHES.md#s01) | [Регистрация](#passport_registration) | В запросе четыре поля профиля и общая транскрипция. `post_index` исключён из схемы модели, в старых ответах игнорируется. Индекс по-прежнему выводится из адреса или справочника. |
| [S02](LLM_VALIDATOR_MISMATCHES.md#s02) | [РТК-2](#rtk2) | Из [Rtk2Result](../../OCR-document-parser/src/ocr_platform/config/pipelines/schemas/rtk2/Rtk2Result.json) убраны `case_number`, `case_number_confidence` и `case_number_reasoning`. Номер остаётся обязательным для результата. Его ищут в шапке и при необходимости восстанавливают отдельным запросом. |
| [S03](LLM_VALIDATOR_MISMATCHES.md#s03) | [РТК-2](#rtk2) | Инструкции для `decision_date`, `debtor_full_name`, `procedure_type`, `financial_manager_full_name` и `hearing_date` называют сами поля и ключи с окончаниями `_confidence`, `_reasoning`. Это соответствует основному запросу и выборочному повтору. |
| [S04](LLM_VALIDATOR_MISMATCHES.md#s04) | [РТК](#rtk) | Инструкция по `grounds` отсылает к ключам используемой схемы. Одиночный `GroundsResult` использует `confidence` и `reasoning`, объединённые ответы РТК и ФНС используют `grounds_confidence` и `grounds_reasoning`. |
| [S05](LLM_VALIDATOR_MISMATCHES.md#s05) | [Судебное решение](#court_decision_ru) | Прямо указанный срок `early_report_deadline` принимается без даты следующего заседания. Опорная дата нужна при расчёте относительного срока. |
| [S06](LLM_VALIDATOR_MISMATCHES.md#s06) | [РТК-3](#rtk3) | Инструкция о `kad_publication_date` появляется только при наличии этого поля в запросе совместимости. В обычной динамической схеме его нет, в результате код сохраняет `null`. |
| [S07](LLM_VALIDATOR_MISMATCHES.md#s07) | [РТК-3](#rtk3) | В `ClaimEvidence` по-прежнему нет отдельного ответа `contract_number`. Код распознаёт реквизит в цитатах, включая договор о выпуске и обслуживании кредитной карты. Сам номер карты не подтверждает номер договора. |
| [S08](LLM_VALIDATOR_MISMATCHES.md#s08) | [Завершение процедуры](#procedure_completion) | Для пяти полей из `VERBATIM_FIELDS` в спор JEV передаётся та же дословная строка, которую проверял валидатор. Пустой исходный `quote` допустим. |
| [S09](LLM_VALIDATOR_MISMATCHES.md#s09) | [РТК](#rtk) | В инструкции по `grounds` основание относится к текущему требованию. Упоминание чужого кредита не задаёт категорию. При неоднозначности модель возвращает `null`. |

<a id="открытое-расхождение-в-ртк-3"></a>
## Первоначальное расхождение в РТК-3

**Наблюдение до изменения схемы.** В обработке `b9e1d493` модель правильно классифицировала `grounds` как «Кредитный договор». Спор возник по другому полю, `grounds_ocr`, которое должно передать формулировку основания из акта. Оно необязательное, но его непустое значение всё равно проверяется.

1. [Исходная инструкция для grounds_ocr](../../OCR-document-parser/src/ocr_platform/services/rtk3_gemini_prompts.py) требовала дословности и сохранения всех относящихся к включённому требованию договоров с реквизитами. Способ передачи нескольких раздельных фрагментов в одной строке не был согласован с проверкой.
2. По акту подтверждаются две отдельные фразы. Между ними суд перечислил суммы. В ответе модель поставила фразы рядом через запятую. Условная запись без реквизитов — «по кредитному договору от [дата 1] № [А], по кредитному договору от [дата 2] № [Б]». Обе части есть в источнике, вся строка подряд там не встречается.
3. В исходной версии [проверка _model_fact](../../OCR-document-parser/src/ocr_platform/services/rtk3_regex_jev.py) искала `fact.quote` в тексте и требовала `quoted(fact.value, fact.quote)`. [Функция quoted](../../OCR-document-parser/src/ocr_platform/services/rtk3_evidence.py) допускала нормализацию текста, сохраняя содержательные промежутки. Для `grounds` действовала отдельная проверка категории.
4. В `_scalar_fields` отказ по заполненному значению регистрируется через `field_review.reject`. Общий механизм запрашивает решение JEV. В отдельном диагностическом прогоне оценка по `grounds_ocr` составила **0,94**. В проверенной версии документ был принят. Это пример дополнительной проверки при верно установленных договорах. Вопрос о принадлежности госпошлины в том же акте относится к другой ветви.

**Изменение G01.** Внутренний ответ `GroundsFact` допускает список `fragments`. Для непрерывной цитаты он пуст. Для раздельных фраз `_joined_grounds` проверяет кредитора и распоряжение о включении, порядок фрагментов в источнике, совпадение набора номеров договоров без повторов и соответствие собранной строки значению модели. Публичный `grounds_ocr` остаётся строкой.

**Критерии проверки изменения**

- Одно основание, общая непрерывная фраза и несколько доказанных раздельных фрагментов должны проходить без спора с JEV только из-за способа склейки.
- Ошибочный номер или дата, пропуск, повтор, лишний договор, чужой кредитор и отклонённое требование не должны получить автоматическое подтверждение по одному совпавшему фрагменту.
- При неясной связи оставить проверку спорного факта. Отдельно проверить сохранность `grounds`, `claims`, итогов, других замечаний и совпадение статусов в GET и вебхуке. Для сравнения использовать один и тот же исходный ответ модели до и после изменения.

## Охват

| Профиль | Полей YAML | Обязательных в YAML | Основной запрос | По условию | Код |
| --- | ---: | ---: | ---: | ---: | ---: |
| [bankruptcy_application](#bankruptcy_application) | 16 | 11 | 16 | 0 | 0 |
| [court_decision_ru](#court_decision_ru) | 27 | 12 | 0 | 27 | 0 |
| [financial_manager_report](#financial_manager_report) | 11 | 9 | 10 | 0 | 1 |
| [passport_main](#passport_main) | 11 | 10 | 11 | 0 | 0 |
| [passport_registration](#passport_registration) | 5 | 1 | 4 | 0 | 1 |
| [procedure_completion](#procedure_completion) | 32 | 6 | 30 | 0 | 2 |
| [rtk](#rtk) | 5 | 4 | 4 | 1 | 0 |
| [rtk2](#rtk2) | 9 | 7 | 8 | 1 | 0 |
| [rtk3](#rtk3) | 13 | 8 | 5 | 5 | 3 |
| [unknown](#unknown) | 0 | 0 | 0 | 0 | 0 |
| **Всего** | **129** | **68** | **88** | **34** | **7** |

Единица учёта — пара «профиль и поле верхнего уровня». Поля строк, факты, служебные цитаты и страницы приведены отдельно. **122 поля** связаны с ответом модели в основном или условном запросе. Это число выходных полей, а не количество вызовов или независимых ответов.

- **Основной** — в обычной схеме модель возвращает значение, его части, денежные составляющие либо границы фрагмента. В столбце проверки указано, когда результат собирается из этих данных.
- **Условно** — LLM привлекается для этого поля по условию, например после неподтверждённого кандидата или поиска по реестру. Два номера в РТК-3 могут быть восстановлены по единственному ответу.
- **Код** — отдельное содержательное значение этого поля модель не возвращает. Это производный результат, справочник либо фиксированный null. Такие поля включены для контроля полноты YAML. У них могут быть входные данные от модели.
- **Обяз.** — флаг `required` в YAML до учёта применимости. Проверка типа, нормализация, доказательство по цитате и проверка смысла имеют разную силу. Наличие строки в таблице не гарантирует независимой смысловой проверки этого поля.

## Когда участвует JEV

[`document_intel_service.py`](../../OCR-document-parser/src/ocr_platform/services/document_intel_service.py) выбирает обработчик и завершает проверку через `Review.finish` из [`field_review.py`](../../OCR-document-parser/src/ocr_platform/services/field_review.py). Итоговые замечания и необходимость ручной проверки определяют в том числе `profile_field_issues`, `validate_fields`, `review_requirement` в [`validation_service.py`](../../OCR-document-parser/src/ocr_platform/services/validation_service.py).

| Событие | Дальнейшая проверка |
| --- | --- |
| Есть кандидат из регулярных правил | В соответствующих профилях JEV может оценить кандидата ещё до основного обращения за этим полем к LLM. |
| Код оспорил непустой ответ и зарегистрировал спор | `jev_field_review` оценивает предложенное значение. Подтверждение конкретного значения не снимает независимые ошибки. |
| Применимое обязательное поле пусто | При проверке наличия `jev_field_presence` ответы `absent` и `uncertain` оставляют null и ручную сверку без повторного извлечения. При `present` допускается один целевой повтор. Если поле осталось пустым, сверка обязательна. |

Подробности есть в [правилах обязательности](REQUIRED_FIELDS.md), [порядке проверки спорных полей через JEV](JEV_FIELD_VALIDATION.md) и [карте сценариев](DOCUMENT_PROCESSING_SCENARIOS.md). В таблицах ниже указаны проверки по коду. Пункты «Проверить при аудите» — гипотезы для будущей проверки.

## Где в первую очередь искать похожие расхождения

| Что сопоставить | Поля для сравнения | Вопрос к проверке |
| --- | --- | --- |
| Несколько фрагментов в одном ответе | `rtk3.grounds_ocr`, `procedure_completion.debtor_aliases`, `procedure_completion.excluded_creditors` | Позволяет ли схема доказать каждый элемент отдельно, если сведения находятся в разных абзацах? |
| Дословность и границы цитаты | `procedure_completion.debt_release_text`, `procedure_completion.secured_creditor_settlement_text`, `court_decision_ru.motivating_part`, `court_decision_ru.resolutive_part` | Что происходит с верным фрагментом при переносе страницы, повторном заголовке или штампе? |
| Нормализованное значение и источник | ФИО в заявлении, паспорте, судебном акте и отчёте, кредитор в трёх профилях РТК | Допускает ли проверка именно те изменения падежа, регистра и формы наименования, которые разрешает инструкция? |
| Одна сумма на несколько строк | `rtk.claims_amount`, `rtk3.claims`, `rtk3.total_claimed_amount`, суммы в отчёте управляющего | Не отбрасывается ли подтверждённый итог из-за отсутствия детализации и не засчитывается ли одна сумма дважды? |

## bankruptcy_application

**Заявление о банкротстве** · [YAML](../../OCR-document-parser/src/ocr_platform/config/pipelines/profiles/bankruptcy_application.yaml) · [`bankruptcy_application_llm.py`](../../OCR-document-parser/src/ocr_platform/services/bankruptcy_application_llm.py) · [`bankruptcy_application_jev.py`](../../OCR-document-parser/src/ocr_platform/services/bankruptcy_application_jev.py) · [`bankruptcy_application.py`](../../OCR-document-parser/src/ocr_platform/services/bankruptcy_application.py)

Модель читает шапку должника, при необходимости по изображению. Сначала проверяются блок `debtor_header` и тип документа `passport_kind`. Для полей используются значение, фрагмент источника, уверенность и обоснование. В `_validated_header`, `_field`, `_supports_value` сверяются фрагмент и допустимое представление значения. Для спорной принадлежности блока предусмотрена проверка должника.

| Поле | Обяз. | Запрос | Что проверяется или как получается значение | Доказательство | Сверка |
| --- | --- | --- | --- | --- | --- |
| `passport_series` | да | основной | Серия паспорта. Проверка вместе с номером и видом паспорта. У иностранного паспорта серия может отсутствовать. | Непрерывная `evidence` в `debtor_header` | [A01](LLM_VALIDATOR_MISMATCHES.md#a01) |
| `passport_number` | да | основной | Номер паспорта. Цифры сверяются с паспортной парой в шапке, с учётом вида паспорта. | Непрерывная `evidence` в `debtor_header` | [A01](LLM_VALIDATOR_MISMATCHES.md#a01) |
| `last_name` | да | основной | Фамилия должника. Проверка по шапке с учётом формы имени. | Непрерывная `evidence` в `debtor_header` | — |
| `first_name` | да | основной | Имя того же должника. Сопоставление с фрагментом ФИО. | Непрерывная `evidence` в `debtor_header` | — |
| `patronymic` | нет | основной | Отчество того же должника. Учитывается отсутствие отчества. | Непрерывная `evidence` в `debtor_header` | — |
| `gender` | да | основной | Пол. Допускается вывод из ФИО, буквальное упоминание пола требуется не всегда. | Непрерывная `evidence` в `debtor_header` | — |
| `birth_date` | да | основной | Дата рождения. Нормализация и подтверждение даты в источнике, включая словесную запись. | Непрерывная `evidence` в `debtor_header` | [A02](LLM_VALIDATOR_MISMATCHES.md#a02) |
| `birth_place` | да | основной | Место рождения. Подтверждение текста с учётом переносов. | Непрерывная `evidence` в `debtor_header` | — |
| `issue_date` | да | основной | Дата выдачи паспорта. Подтверждение даты и нормализация. | Непрерывная `evidence` в `debtor_header` | [A02](LLM_VALIDATOR_MISMATCHES.md#a02) |
| `department_code` | да | основной | Код подразделения. Проверка шести цифр и допустимого разделителя. | Непрерывная `evidence` в `debtor_header` | — |
| `issued_by` | да | основной | Орган выдачи. Проверка текста по фрагменту шапки. | Непрерывная `evidence` в `debtor_header` | — |
| `registration_address` | да | основной | Адрес регистрации должника. Проверка самого адреса перед его частями. | Непрерывная `evidence` в `debtor_header` | [A03](LLM_VALIDATOR_MISMATCHES.md#a03) |
| `post_index` | нет | основной | Шесть цифр индекса в подтверждённом адресе. Модель должна его прочитать. | Непрерывная `evidence` в `debtor_header` | — |
| `region` | нет | основной | Регион из принятого адреса регистрации. | Непрерывная `evidence` в `debtor_header` | — |
| `city` | нет | основной | Населённый пункт из того же адреса. | Непрерывная `evidence` в `debtor_header` | — |
| `street` | нет | основной | Улица из того же адреса. | Непрерывная `evidence` в `debtor_header` | — |

**Проверить при аудите** — проверить склонение ФИО, иностранный паспорт без серии и переносы строк в адресе. Отдельно исключить смешение адреса должника с адресом представителя.

## court_decision_ru

**Судебный акт о банкротстве** · [YAML](../../OCR-document-parser/src/ocr_platform/config/pipelines/profiles/court_decision_ru.yaml) · [`court_field_rules.py`](../../OCR-document-parser/src/ocr_platform/services/court_field_rules.py) · [`court_jev_questions.py`](../../OCR-document-parser/src/ocr_platform/services/court_jev_questions.py) · [`court_regex_jev.py`](../../OCR-document-parser/src/ocr_platform/services/court_regex_jev.py) · [`court_selective_llm.py`](../../OCR-document-parser/src/ocr_platform/services/court_selective_llm.py) · [`court_field_format.py`](../../OCR-document-parser/src/ocr_platform/services/court_field_format.py) · [`court_report_validation.py`](../../OCR-document-parser/src/ocr_platform/services/court_report_validation.py) · [`case_lookup.py`](../../OCR-document-parser/src/ocr_platform/services/case_lookup.py)

В текущем профиле первоначальные кандидаты проверяются через JEV. Зависимые результаты пересматриваются при отклонении исходного поля. Только оставшиеся поля попадают в `extract_court_llm_fields`. Для номера дела выделен вызов с `CASE_MODEL`. В `_field_output` и `_checked_output` проверяются схема, неоднозначность и опора на текст, с исключениями для отсутствия и отрицательных ответов. Нормализованное значение может отличаться от буквальной цитаты. В `_validate_relationships` проверяются связи полей независимо от пути получения.

| Поле | Обяз. | Запрос | Что проверяется или как получается значение | Доказательство | Сверка |
| --- | --- | --- | --- | --- | --- |
| `debtor_full_name` | да | условно | ФИО должника. Модель возвращает debtor_last_name, debtor_first_name, debtor_patronymic. Код собирает и нормализует ФИО. | Непрерывная `evidence` | — |
| `debtor_gender` | да | условно | Пол должника. Допустимы «Мужской» и «Женский». | Непрерывная `evidence` | — |
| `debtor_birth_place` | да | условно | Место рождения. Строка, нормализация и цитата. | Непрерывная `evidence` | — |
| `debtor_birth_date` | да | условно | Дата рождения. Календарная дата и цитата. | Непрерывная `evidence` | — |
| `debtor_snils` | да | условно | СНИЛС. 11 цифр, пробелы и дефисы нормализуются. | Непрерывная `evidence` | — |
| `debtor_registration_address` | да | условно | Адрес регистрации должника. Строка, нормализация и цитата. | Непрерывная `evidence` | — |
| `debtor_inn` | да | условно | ИНН. После удаления пробелов допустимы 10 или 12 цифр. | Непрерывная `evidence` | — |
| `case_number` | да | условно | Номер дела. Отдельная модель, проверка цитаты в шапке и нормализация номера. | Непрерывная `evidence` | [N01](LLM_VALIDATOR_MISMATCHES.md#n01) |
| `judge_full_name` | да | условно | ФИО судьи. Строка, нормализация и цитата. | Непрерывная `evidence` | — |
| `financial_manager_full_name` | нет | условно | ФИО финансового управляющего. Строка, нормализация и цитата. | Непрерывная `evidence` | — |
| `court_name` | да | условно | Наименование суда. Строка, нормализация и цитата. | Непрерывная `evidence` | — |
| `resolutive_part_date` | нет | условно | Дата объявления резолютивной части. Календарная дата, подтверждение роли даты и связь с датой принятия заявления. | Непрерывная `evidence` | [C01](LLM_VALIDATOR_MISMATCHES.md#c01) |
| `decision_date` | да | условно | Дата акта. Календарная дата, проверка порядка относительно принятия заявления. | Непрерывная `evidence` | — |
| `procedure_type` | нет | условно | Тип введённой процедуры. Строка с подтверждением по тексту. | Непрерывная `evidence` | — |
| `procedure_end_date` | нет | условно | Окончание процедуры. Дата, связь с источником срока и признаком расчёта. | Непрерывная `evidence` | — |
| `procedure_end_date_is_calculated` | нет | условно | Признак расчёта. Строго логическое значение, согласованное с источником и датой. | Непрерывная `evidence` | — |
| `application_acceptance_date` | нет | условно | Принятие заявления. Дата не должна быть позже дат текущего акта. | Непрерывная `evidence` | — |
| `next_session_date` | нет | условно | Следующее заседание. Проверяется selection_basis. Подстановка окончания процедуры должна совпадать с этой датой. | `evidence` + `selection_basis` | — |
| `next_session_time` | нет | условно | Время. ЧЧ:ММ и связь с назначенным заседанием. При подстановке окончания процедуры время не подтверждено. | Непрерывная `evidence` | — |
| `court_hearing_address` | нет | условно | Адрес заседания. Нужна связь с установленной датой заседания, подстановка окончания процедуры недостаточна. | Непрерывная `evidence` | — |
| `procedure_duration_months` | нет | условно | Срок в месяцах. Положительное целое, учитывается при проверке дат. | Непрерывная `evidence` | — |
| `procedure_end_date_source` | нет | условно | Источник срока. explicit_date, explicit_duration или not_specified. Сверяется с датой и признаком расчёта. | Исключение для `not_specified` | — |
| `early_report_required` | нет | условно | Обязанность досрочного отчёта. Логическое значение, отдельная проверка обязанности и согласование со сроком. | Для `false` допустимо без цитаты | — |
| `early_report_deadline` | нет | условно | Срок отчёта. Проверяются deadline_basis, формулировка суда и при необходимости связь с заседанием. | `evidence` + `deadline_basis` | [C02](LLM_VALIDATOR_MISMATCHES.md#c02) · [S05](LLM_VALIDATOR_MISMATCHES.md#s05) |
| `document_basis` | да | условно | Вид акта. «Решение» или «Определение». | Непрерывная `evidence` | — |
| `motivating_part` | нет | условно | Мотивировочная часть. Модель указывает start_anchor и end_anchor. Код проверяет границы и извлекает фрагмент, предусмотрен альтернативный поиск. | Два дословных якоря | — |
| `resolutive_part` | нет | условно | Резолютивная часть. По start_anchor и end_anchor проверяются заголовок, порядок и границы, текст берётся из акта. | Два дословных якоря | — |

**Проверить при аудите** — проверить ФИО в косвенном падеже, две даты одного акта, подстановку окончания процедуры вместо даты заседания и фрагменты с повторяющимися заголовками.

## financial_manager_report

**Отчёт финансового управляющего** · [YAML](../../OCR-document-parser/src/ocr_platform/config/pipelines/profiles/financial_manager_report.yaml) · [`financial_manager_report_prompts.py`](../../OCR-document-parser/src/ocr_platform/services/financial_manager_report_prompts.py) · [`financial_manager_report_schema.py`](../../OCR-document-parser/src/ocr_platform/services/financial_manager_report_schema.py) · [`financial_manager_report.py`](../../OCR-document-parser/src/ocr_platform/services/financial_manager_report.py)

В `FinancialManagerReport` шесть реквизитов и четыре раздела. Проверки выполняют `_header_fact`, `_matches_header`, `_section`, `_row`, `_verify_report`, `field_issues`. Структура факта включает `value`, `source`, `reason`. Ссылка на источник содержит `page`, `table`, `row`, `column`, `quote`. Деньги проверяются по странице, строке, колонке и сумме, для спорных ячеек предусмотрено выборочное уточнение. Для остальных атрибутов глубина проверки зависит от типа.

| Поле | Обяз. | Запрос | Что проверяется или как получается значение | Доказательство | Сверка |
| --- | --- | --- | --- | --- | --- |
| `case_number` | да | основной | Номер дела. Формат и границы номера в цитате на указанной странице. | Страница и `source.quote` | [F02](LLM_VALIDATOR_MISMATCHES.md#f02) |
| `debtor_full_name` | да | основной | ФИО должника. Буквальная опора в цитате на странице. | Страница и `source.quote` | — |
| `debtor_inn` | нет | основной | ИНН должника. Все 12 цифр в подтверждающей цитате. | Страница и `source.quote` | [F01](LLM_VALIDATOR_MISMATCHES.md#f01) |
| `procedure_type` | да | основной | Вид процедуры. Однозначное соответствие РИ или РД. | Страница и `source.quote` | — |
| `report_date` | да | основной | Дата отчёта. Формат даты и сверка записи в источнике. | Страница и `source.quote` | — |
| `inventory_date` | нет | основной | Дата описи. Формат даты и сверка записи в источнике. | Страница и `source.quote` | — |
| `property_inventory` | да | основной | Опись. Статус раздела, строки имущества, оценки управляющего и оценщика. | Раздел и `source` ячеек | [F03](LLM_VALIDATOR_MISMATCHES.md#f03) · [F04](LLM_VALIDATOR_MISMATCHES.md#f04) |
| `property_sales` | да | основной | Реализация имущества. Статус, строки продажи, цена договора и фактическая оплата. | Раздел и `source` ячеек | [F03](LLM_VALIDATOR_MISMATCHES.md#f03) · [F04](LLM_VALIDATOR_MISMATCHES.md#f04) |
| `creditor_register` | да | основной | Реестр. Статус, вид строки, очередь, включённая и погашенная суммы. | Раздел и `source` ячеек | [F03](LLM_VALIDATOR_MISMATCHES.md#f03) · [F04](LLM_VALIDATOR_MISMATCHES.md#f04) |
| `current_payments` | да | основной | Текущие платежи. Статус, вид строки, обязательство, оплата и остаток. | Раздел и `source` ячеек | [F03](LLM_VALIDATOR_MISMATCHES.md#f03) · [F04](LLM_VALIDATOR_MISMATCHES.md#f04) |
| `report_text_complete` | да | код | Признак полноты. Вычисляется по непрочитанным страницам, false отмечается как проблема. | Входы расчёта | Код |

**Внутри каждого раздела** модель передаёт `status`, `source`, `rows[]`. Статусы `listed`, `none_declared`, `not_found`, `unreadable`, `partial` различают список, явное отсутствие, ненайденный, нечитаемый и неполный разделы.

| Путь | Поля строки по схеме |
| --- | --- |
| `property_inventory.rows[]` | `name`, `manager_valuation`, `appraiser_valuation`, `sole_home`, `secured_by_pledge`, `pledgee`, `pledge_details`, `exclusion_text`, `exclusion_basis` |
| `property_sales.rows[]` | `name`, `sale_method`, `sale_result`, `contract_price`, `paid_amount`, `unsold_return_text` |
| `creditor_register.rows[]` | `row_kind`, `source`, `queue`, `queue_part`, `creditor_name`, `claim_type`, `claim_category`, `secured_by_pledge`, `outside_register`, `included_amount`, `paid_amount` |
| `current_payments.rows[]` | `row_kind`, `source`, `queue`, `name`, `expense_category`, `obligation_amount`, `paid_amount`, `unpaid_balance` |

Для сканов у `pages[]` есть `page`, `status`, `text`. Повтор по денежной ячейке связывается с исходной целью через `cells[].target_id` и `cells[].fact`.

**Проверить при аудите** — проверить переносы таблиц, повтор одной суммы в разных колонках и различие между пустым разделом и нечитаемой страницей.

## passport_main

**Паспорт, основной разворот** · [YAML](../../OCR-document-parser/src/ocr_platform/config/pipelines/profiles/passport_main.yaml) · [`passport_vision_service.py`](../../OCR-document-parser/src/ocr_platform/services/passport_vision_service.py) · [`validation_service.py`](../../OCR-document-parser/src/ocr_platform/services/validation_service.py)

Модель получает изображение или текст. В `_prompt`, `_parse_fields`, `_normalize_passport_value` и `passport_field_issues` проверяются набор ключей, тип «строка или null», наличие транскрипции `raw_text` при заполнении и формат. Транскрипция сама по себе не подтверждает принадлежность каждого реквизита владельцу.

| Поле | Обяз. | Запрос | Что проверяется или как получается значение | Доказательство | Сверка |
| --- | --- | --- | --- | --- | --- |
| `passport_series` | да | основной | Серия. Четыре цифры после нормализации. | Общий `raw_text` | — |
| `passport_number` | да | основной | Номер. Шесть цифр. | Общий `raw_text` | — |
| `last_name` | да | основной | Фамилия. Строка и нормализация регистра. | Общий `raw_text` | — |
| `first_name` | да | основной | Имя. Строка и нормализация регистра. | Общий `raw_text` | — |
| `patronymic` | нет | основной | Отчество. Строка и нормализация регистра при наличии. | Общий `raw_text` | — |
| `gender` | да | основной | Пол. Нормализация к допустимому обозначению. | Общий `raw_text` | — |
| `birth_date` | да | основной | Дата рождения. Нормализация в ДД.ММ.ГГГГ и проверка даты. | Общий `raw_text` | — |
| `birth_place` | да | основной | Место рождения. Нормализация регистра, пробелов и пунктуации. | Общий `raw_text` | — |
| `issue_date` | да | основной | Дата выдачи. Нормализация в ДД.ММ.ГГГГ и проверка даты. | Общий `raw_text` | — |
| `department_code` | да | основной | Код подразделения. Две группы по три цифры. | Общий `raw_text` | — |
| `issued_by` | да | основной | Орган выдачи. Нормализация текста и пунктуации. | Общий `raw_text` | — |

**Проверить при аудите** — сопоставить чтение многострочного органа выдачи, дефисов и необычных имён с правилами нормализации и сохранением букв.

## passport_registration

**Паспорт, регистрация** · [YAML](../../OCR-document-parser/src/ocr_platform/config/pipelines/profiles/passport_registration.yaml) · [`passport_vision_service.py`](../../OCR-document-parser/src/ocr_platform/services/passport_vision_service.py) · [`validation_service.py`](../../OCR-document-parser/src/ocr_platform/services/validation_service.py)

Те же проверки структуры и `raw_text`, что у основного разворота. Выбор действующего штампа поручен модели. В `_verify_postal_index` отдельно определяется индекс.

| Поле | Обяз. | Запрос | Что проверяется или как получается значение | Доказательство | Сверка |
| --- | --- | --- | --- | --- | --- |
| `registration_address` | да | основной | Полный действующий адрес. Обязательная строка, нормализация переносов. | Общий `raw_text` | — |
| `post_index` | нет | код | На момент аудита модель должна была вернуть null. После S01 ключ исключён из запроса. Код ищет шесть цифр в адресе, затем запрашивает справочник. Без подтверждения остаётся null. | Адрес или справочник | [S01](LLM_VALIDATOR_MISMATCHES.md#s01) |
| `region` | нет | основной | Регион выбранного адреса. Базовая проверка строки и обрезка пробелов. | Общий `raw_text` | — |
| `city` | нет | основной | Город выбранного адреса. Базовая проверка строки и обрезка пробелов. | Общий `raw_text` | — |
| `street` | нет | основной | Тип и название улицы. Код отбрасывает явные признаки номера дома, квартиры или индекса, сохраняет числа в названии улицы. | Общий `raw_text` | — |

**Проверить при аудите** — проверить несколько штампов на одной странице, перенос улицы на другую строку и отсутствие индекса. Сравнить с правилами адреса в заявлении о банкротстве.

## procedure_completion

**Завершение процедуры** · [YAML](../../OCR-document-parser/src/ocr_platform/config/pipelines/profiles/procedure_completion.yaml) · [`procedure_completion.py`](../../OCR-document-parser/src/ocr_platform/services/procedure_completion.py) · [`court_procedure_duration.py`](../../OCR-document-parser/src/ocr_platform/services/court_procedure_duration.py)

В `CompletionEvidence` модель возвращает факты с `value`, `source`, `quote`, `confidence`, `reasoning`, `review_reason`. Для заполненного факта `_fact_output` обычно проверяет буквальное присутствие цитаты в тексте или в установленной резолюции. В `VERBATIM_FIELDS` самой цитатой служит значение. `_finalize_outcome` и `build_fields` дополнительно проверяют исход процедуры, применимость полей и расчёт срока.

| Поле | Обяз. | Запрос | Что проверяется или как получается значение | Доказательство | Сверка |
| --- | --- | --- | --- | --- | --- |
| `document_is_completion_act` | да | основной | Признак акта о завершении. Проверка источника, возможна отдельная оценка JEV по всему акту. | `quote` из `source` | [P04](LLM_VALIDATOR_MISMATCHES.md#p04) |
| `document_type` | да | основной | Вид документа. determination, decision, resolutive_only или other. Влияет на вывод об отсутствии соглашения. | `quote` из `source` | — |
| `document_title` | нет | основной | Заголовок. Само значение должно быть дословным фрагментом. | Дословное `value` | [S08](LLM_VALIDATOR_MISMATCHES.md#s08) |
| `case_number_raw` | нет | основной | Исходный номер дела. Само значение сверяется с текстом, затем проверяется возможность нормализации. | Дословное `value` | [N02](LLM_VALIDATOR_MISMATCHES.md#n02) · [S08](LLM_VALIDATOR_MISMATCHES.md#s08) |
| `case_number` | да | код | Основной номер. Код получает его из case_number_raw и проверяет формат. | Входы расчёта | [N02](LLM_VALIDATOR_MISMATCHES.md#n02) |
| `court_name` | нет | основной | Суд. Строка и цитата в указанном источнике. | `quote` из `source` | — |
| `judge_name` | нет | основной | Судья. Строка и цитата в указанном источнике. | `quote` из `source` | — |
| `judicial_act_date` | да | основной | Дата судебного акта. Требуется шапка и соответствие даты цитате. | `quote` из `source` | [P01](LLM_VALIDATOR_MISMATCHES.md#p01) |
| `resolutive_part_date` | нет | основной | Дата резолюции. Требуется шапка и соответствие даты цитате. | `quote` из `source` | [P01](LLM_VALIDATOR_MISMATCHES.md#p01) |
| `debtor_full_name` | нет | основной | ФИО должника. Строка и подтверждающая цитата. | `quote` из `source` | — |
| `debtor_aliases` | нет | основной | Другие имена должника. Список строк с общей опорой на источник. Пустое значение приводится к списку. | `quote` из `source` | — |
| `debtor_inn` | нет | основной | ИНН. Полная последовательность 12 цифр должна быть в цитате. | `quote` из `source` | — |
| `debtor_snils` | нет | основной | СНИЛС. Полная последовательность 11 цифр должна быть в цитате. | `quote` из `source` | — |
| `financial_manager_full_name` | нет | основной | ФИО управляющего. Строка и подтверждающая цитата. | `quote` из `source` | — |
| `completed_procedure_type` | нет | основной | Завершённая процедура. Реализация или реструктуризация, согласование с исходом. | `quote` из `source` | [P04](LLM_VALIDATOR_MISMATCHES.md#p04) |
| `completion_result` | да | основной | Исход. Завершение, переход в реализацию, отсутствие завершения или неясность. При переходе проверяются прежняя процедура и распоряжение суда. | `quote` из `source` | [P04](LLM_VALIDATOR_MISMATCHES.md#p04) |
| `next_procedure_type` | нет | основной | Следующая процедура. Реализация допустима при переходе из реструктуризации. | `quote` из `source` | — |
| `resolutive_part_text` | да | основной | Резолюция. По start_quote и end_quote код выделяет целый фрагмент. Проверяются границы и роль источника. | Две граничные цитаты | — |
| `debt_release_status` | нет | основной | Освобождение от долгов. Применимо при завершении реализации. not_specified допускается без цитаты, неопределённость учитывается в проверке. | `quote`, исключение для `not_specified` | — |
| `debt_release_text` | нет | основной | Текст освобождения. Нужен дословный полный абзац резолюции. | Дословное `value` | [P02](LLM_VALIDATOR_MISMATCHES.md#p02) · [S08](LLM_VALIDATOR_MISMATCHES.md#s08) |
| `debt_release_reason_text` | нет | основной | Причина решения об освобождении. Само значение сверяется дословно с источником. | Дословное `value` | [S08](LLM_VALIDATOR_MISMATCHES.md#s08) |
| `excluded_creditors` | нет | основной | Исключённые кредиторы. Проверка списка и подтверждающих фрагментов в резолюции. | `restriction_text`, `basis_text` по строке | [P01](LLM_VALIDATOR_MISMATCHES.md#p01) · [P03](LLM_VALIDATOR_MISMATCHES.md#p03) |
| `secured_creditor_settlement_approved` | нет | основной | Утверждение соглашения с залоговым кредитором. Для true нужен текст, для false без цитаты проверяется полнота акта. | Для `false` допустим полный акт без цитаты | — |
| `secured_creditor_settlement_text` | нет | основной | Соглашение. Дословный фрагмент резолютивной части. | Дословное `value` | [S08](LLM_VALIDATOR_MISMATCHES.md#s08) |
| `new_procedure_start_date` | нет | основной | Дата начала новой процедуры. Проверяется дата в цитате при переходе к реализации. | `quote` из `source` | [P01](LLM_VALIDATOR_MISMATCHES.md#p01) |
| `new_procedure_end_date` | нет | основной | Дата окончания. Прямая дата из цитаты либо расчёт по началу и подтверждённому сроку в 1–120 месяцев. | Дата или цитата о длительности | [P01](LLM_VALIDATOR_MISMATCHES.md#p01) |
| `new_procedure_end_date_is_calculated` | нет | код | Признак расчёта. Код различает прямую дату, расчёт и неизвестный срок. | Входы расчёта | Код |
| `next_session_date` | нет | основной | Дата следующего заседания. Проверка даты по цитате и применимости при переходе. | `quote` из `source` | [P01](LLM_VALIDATOR_MISMATCHES.md#p01) |
| `next_session_time` | нет | основной | Время заседания. ЧЧ:ММ и цитата при переходе. | `quote` из `source` | — |
| `next_session_address` | нет | основной | Адрес заседания. Строка и цитата при переходе. | `quote` из `source` | — |
| `intermediate_report_required` | нет | основной | Промежуточный отчёт. Логическое значение и подтверждение источником при переходе. | `quote` из `source` | — |
| `intermediate_report_deadline` | нет | основной | Срок промежуточного отчёта. Дата по цитате при переходе. | `quote` из `source` | [P01](LLM_VALIDATOR_MISMATCHES.md#p01) |

У `excluded_creditors[]` проверяются объекты с полями `creditor_name`, `creditor_inn`, `amount`, `restriction_text`, `basis_act_date`, `basis_text`. Внутренние ответы `prior_restructuring_quote` и `explicit_completion_quote` обосновывают переход, `new_procedure_duration_months` нужен для расчёта срока. При восстановлении номера дела `_retry_case` повторно спрашивает только `case_number_raw`.

**Проверить при аудите** — проверить полный абзац на стыке страниц, несколько имён в разных частях акта, явный и косвенный переход из реструктуризации в реализацию. Сопоставить правила дат с профилем судебного акта.

## rtk

**РТК, заявление кредитора** · [YAML](../../OCR-document-parser/src/ocr_platform/config/pipelines/profiles/rtk.yaml) · [`extraction_agent.py`](../../OCR-document-parser/src/ocr_platform/services/extraction_agent.py) · [`rtk_identity.py`](../../OCR-document-parser/src/ocr_platform/services/rtk_identity.py) · [`rtk_amounts.py`](../../OCR-document-parser/src/ocr_platform/services/rtk_amounts.py) · [`case_lookup.py`](../../OCR-document-parser/src/ocr_platform/services/case_lookup.py)

В `run_agent_extraction` используется общий ответ `RtkCombinedResult` либо `RtkTaxCombinedResult`. Поле `creditor` получается из `creditor_header`. Для денег модель передаёт `commitments_count`, `amounts[]`, `document_total`, `document_total_quote`. В `AmountEvidence` признак `components_complete` помечен как локальный. Итог проверяет `_reconcile`.

| Поле | Обяз. | Запрос | Что проверяется или как получается значение | Доказательство | Сверка |
| --- | --- | --- | --- | --- | --- |
| `creditor` | да | основной | Кредитор из шапки. Проверка наименования и принадлежности текущему заявителю. | Дословный `creditor_header` | [R02](LLM_VALIDATOR_MISMATCHES.md#r02) |
| `creditor_inn` | нет | основной | ИНН. Проверка владельца по реквизитам, при необходимости сверка по реестру через DaData. | Без отдельной цитаты | — |
| `claims_amount` | да | основной | Сумма требований. Код суммирует непересекающиеся составляющие, независимо ищет итог в тексте и сверяет его. Если указан только итог, проверяет его без умножения на число договоров. | `document_total_quote` для итога | [R01](LLM_VALIDATOR_MISMATCHES.md#r01) |
| `grounds` | да | основной | Категория основания. Сопоставление с перечнем в профиле. | Без отдельной цитаты | [S04](LLM_VALIDATOR_MISMATCHES.md#s04) · [S09](LLM_VALIDATOR_MISMATCHES.md#s09) |
| `case_number` | да | условно | Основное дело. Сначала поиск в шапке, для восстановления через recover_case проверяются цитата и формат. | Цитата шапки при восстановлении | [N01](LLM_VALIDATOR_MISMATCHES.md#n01) |

**Проверить при аудите** — проверить организационно-правовую форму после кавычек, представительство ФНС, повтор общего итога рядом с подытогами и документы только с полным набором составляющих.

## rtk2

**РТК-2, рассмотрение требования** · [YAML](../../OCR-document-parser/src/ocr_platform/config/pipelines/profiles/rtk2.yaml) · [`extraction_agent.py`](../../OCR-document-parser/src/ocr_platform/services/extraction_agent.py) · [`rtk2_postprocessing.py`](../../OCR-document-parser/src/ocr_platform/services/rtk2_postprocessing.py) · [`rtk2_contract.py`](../../OCR-document-parser/src/ocr_platform/services/rtk2_contract.py) · [`rtk2_jev.py`](../../OCR-document-parser/src/ocr_platform/services/rtk2_jev.py) · [`case_lookup.py`](../../OCR-document-parser/src/ocr_platform/services/case_lookup.py)

Профиль использует `Rtk2Result`, затем `guard_contract`, `guard_filing`, профильные уточнения и `rtk2_issues`. Внутри профиля `review_required` означает обязанность представить отзыв. Решение OCR о ручной проверке передаётся отдельно в `human_review_required`.

| Поле | Обяз. | Запрос | Что проверяется или как получается значение | Доказательство | Сверка |
| --- | --- | --- | --- | --- | --- |
| `case_number` | да | условно | Основное дело. Поиск по шапке, выборочное восстановление с цитатой и проверка формата без индекса спора. | Цитата шапки при восстановлении | [N01](LLM_VALIDATOR_MISMATCHES.md#n01) · [S02](LLM_VALIDATOR_MISMATCHES.md#s02) |
| `creditor_name` | да | основной | Кредитор. Имя в цитате должно относиться к рассматриваемому требованию. | `creditor_name_quote` | [T01](LLM_VALIDATOR_MISMATCHES.md#t01) · [T02](LLM_VALIDATOR_MISMATCHES.md#t02) |
| `creditor_application_date` | да | основной | Приоритет у даты подачи кредитором, затем у даты поступления того же заявления в суд. Одна лишь регистрация или обработка требует сверки. | `creditor_application_date_quote` | [T02](LLM_VALIDATOR_MISMATCHES.md#t02) · [T03](LLM_VALIDATOR_MISMATCHES.md#t03) · [D01](LLM_VALIDATOR_MISMATCHES.md#d01) |
| `decision_date` | да | основной | Дата текущего определения. Сверка с шапкой, календарём и конкурирующими датами. | Без отдельной цитаты | [D01](LLM_VALIDATOR_MISMATCHES.md#d01) · [S03](LLM_VALIDATOR_MISMATCHES.md#s03) |
| `debtor_full_name` | да | основной | ФИО должника. Схема ответа и обязательность. В rtk2_issues нет отдельной проверки каждой части ФИО. | Без отдельной цитаты | [S03](LLM_VALIDATOR_MISMATCHES.md#s03) |
| `procedure_type` | да | основной | Тип процедуры. Схема ответа и обязательность. В rtk2_issues нет отдельной проверки категории по цитате. | Без отдельной цитаты | [S03](LLM_VALIDATOR_MISMATCHES.md#s03) |
| `financial_manager_full_name` | нет | основной | Приоритет у полного ФИО. Если указаны только фамилия и инициалы действующего управляющего, сохранить их без расшифровки. | Без отдельной цитаты | [S03](LLM_VALIDATOR_MISMATCHES.md#s03) |
| `hearing_date` | нет | основной | Пустая строка и строка `"null"` приводятся к `null` до передачи предложения на проверку. [Контрольная дата](../../OCR-document-parser/docs/RTK2_REVIEW_CONTRACT.txt) выбирается по приоритету события. Проверяются дата, роль, страница, цитата и хронология. | Список `hearing_date_candidates` с цитатой каждого события | [T04](LLM_VALIDATOR_MISMATCHES.md#t04) · [D01](LLM_VALIDATOR_MISMATCHES.md#d01) · [S03](LLM_VALIDATOR_MISMATCHES.md#s03) |
| `review_required` | да | основной | Право или обязанность представить отзыв на текущее требование, включая общее право участников. Одни возражения и отзывы на них дают false. При неясном предмете отзыва проверяется предложенный ответ. | `review_required_quote` | [T05](LLM_VALIDATOR_MISMATCHES.md#t05) |

**Проверить при аудите** — сопоставить даты подачи, поступления и принятия, исключить перенос дат из других заявлений. Проверить предложения представить отзыв и отдельное право участников возражать.

## rtk3

**РТК-3, включение в реестр** · [YAML](../../OCR-document-parser/src/ocr_platform/config/pipelines/profiles/rtk3.yaml) · [`rtk3_gemini_prompts.py`](../../OCR-document-parser/src/ocr_platform/services/rtk3_gemini_prompts.py) · [`rtk3_regex_jev.py`](../../OCR-document-parser/src/ocr_platform/services/rtk3_regex_jev.py) · [`rtk3_requisites.py`](../../OCR-document-parser/src/ocr_platform/services/rtk3_requisites.py) · [`rtk3_evidence.py`](../../OCR-document-parser/src/ocr_platform/services/rtk3_evidence.py) · [`rtk3_validation.py`](../../OCR-document-parser/src/ocr_platform/services/rtk3_validation.py) · [`case_lookup.py`](../../OCR-document-parser/src/ocr_platform/services/case_lookup.py)

В `extract_fields` четыре исходных кандидата могут пройти проверку по правилам и JEV. Затем `_fallback_schema` строит запрос по оставшимся полям, залогу и требованиям. Ветви уточнения номера дела и ИНН кредитора выделены отдельно. `_model_fact` и `_scalar_fields` проверяют реквизиты, `build_fields` собирает строки, `rtk3_issues` сверяет конечные поля. Спор о буквальности основания проходит через общий механизм проверки поля.

| Поле | Обяз. | Запрос | Что проверяется или как получается значение | Доказательство | Сверка |
| --- | --- | --- | --- | --- | --- |
| `document_case_number` | да | условно | Полный номер документа с индексами. Проверяется шапка. При восстановлении используется один CaseReply.case_number на оба номера. | Цитата шапки при восстановлении | [N01](LLM_VALIDATOR_MISMATCHES.md#n01) · [N02](LLM_VALIDATOR_MISMATCHES.md#n02) |
| `case_number` | да | условно | Основное дело. Проверяется согласие с полным номером через normalize_case. Один ответ о номере может заполнить оба поля. | Цитата шапки при восстановлении | [N01](LLM_VALIDATOR_MISMATCHES.md#n01) · [N02](LLM_VALIDATOR_MISMATCHES.md#n02) |
| `debtor_inn` | да | условно | ИНН должника. 12 цифр, цитата и принадлежность должнику. При непринятом кандидате запрашивается у модели. | Непрерывная `quote` | — |
| `creditor_inn` | да | условно | ИНН кредитора. 10 или 12 цифр, связь с подтверждённым кредитором, поиск в реестре и уточнение у модели при неразрешённом владельце и наличии ИНН в тексте. | Непрерывная `quote` | — |
| `kad_publication_date` | нет | код | Дата публикации в КАД. Специальная заглушка publication_date_field с null. Дата определения вместо неё не подставляется. | Фиксированный null | [S06](LLM_VALIDATOR_MISMATCHES.md#s06) |
| `grounds_ocr` | нет | основной | Дословное основание. Проверяются непрерывная цитата либо последовательность фрагментов одного распоряжения. | `quote`, `value`, при необходимости `fragments` | [G01](LLM_VALIDATOR_MISMATCHES.md#g01) |
| `pledge_resolution` | нет | основной | Решение о залоге. Из document_pledge и данных строк. Проверяются статус, цитата и согласование между уровнями. | `document_pledge.quote` и цитаты строк | [G03](LLM_VALIDATOR_MISMATCHES.md#g03) · [G07](LLM_VALIDATOR_MISMATCHES.md#g07) |
| `inclusion_date` | да | условно | Дата текущего определения. При конкуренции дат учитывается изготовление в полном объёме. Проверяются источник и календарная дата. | Непрерывная `quote` | [D01](LLM_VALIDATOR_MISMATCHES.md#d01) |
| `creditor` | да | основной | Кредитор. Наименование в цитате, идентичность заявителя, специальные правила для налогового органа и сокращений. | Непрерывная `quote` | — |
| `total_claimed_amount` | да | код | Общий итог без отдельно учитываемой пошлины. Рассчитывается по строкам или выводится из подтверждённого общего итога. При наличии разбивки суммы сверяются. Общая сумма не дублируется по договорам. | Входы расчёта | Код |
| `claims` | да | основной | Требования. Проверяются основание и состав каждой строки, полнота, очередь, денежные категории, залог и сверка итогов. Подробности ниже. | Цитаты строк и компонентов | [G03](LLM_VALIDATOR_MISMATCHES.md#g03) · [G04](LLM_VALIDATOR_MISMATCHES.md#g04) · [G05](LLM_VALIDATOR_MISMATCHES.md#g05) · [G06](LLM_VALIDATOR_MISMATCHES.md#g06) · [G07](LLM_VALIDATOR_MISMATCHES.md#g07) · [S07](LLM_VALIDATOR_MISMATCHES.md#s07) |
| `grounds` | нет | основной | Категория основания. Проверка по содержанию цитаты, кредитору и допустимым категориям. Не требует дословного воспроизведения категории в тексте. | Непрерывная `quote` | [G02](LLM_VALIDATOR_MISMATCHES.md#g02) |
| `secured_by_pledge` | нет | код | Признак залога. Выводится из решения о залоге и данных требований, проверяется согласование со статусом. | Входы расчёта | Код |

**Внутренние ответы РТК-3 и проверяемые поля строк**

| Ответ или источник | Как используется |
| --- | --- |
| `claims_complete`, `document_included_total`, `uncertainty` | Полнота списка, общий итог акта и оговорки модели. У [общего итога](../../OCR-document-parser/src/ocr_platform/services/rtk3_regex_candidates.py) проверяются `amount`, `scope`, `quote`. Итог проверяется отдельно от сумм строк. |
| `claims[].decision_quote`, `breakdown_quote`, `uncertainty` | Связь с включённым требованием и его разбивкой. Для `contract_number` код извлекает реквизит из текста. В основной схеме `ClaimEvidence` нет самостоятельного ответа с этим ключом. |
| `priority_queue.value`, `priority_queue.quote` | Основание и допустимое значение очереди `priority_queue`. |
| `components[].kind`, `amount`, `quote` | Подтверждение денежных фрагментов. В `principal_debt` входят `principal`, `interest`, `prior_cost`, `contract_cost`. Отдельно проверяются `sanction` → `financial_sanctions` и `duty` → `pau_only_amount`. |
| `components_complete`, `complete_categories` | Код определяет возможность расчёта по остатку по составу строки, итогу, его охвату и полноте вычетов. Пропущенная категория сама по себе не доказывает ноль. |
| `included_total.value`, `included_total.quote`, `total_scope` | Проверка итога строки с учётом того, включена ли пошлина. При полной разбивке `claimed_amount` равен сумме основного долга и санкций, `total_amount` включает также пошлину строки. |
| `pledge_resolution`, `pledge_quote`, `document_pledge.value`, `document_pledge.quote` | Согласование решения о залоге по строке и акту. Код выводит `secured_by_pledge`. |
| `is_salary_or_severance`, `salary_quote` | Подтверждение природы выплаты в конкретном требовании. |

**Проверить при аудите** — проверить перенос номера из основания в строку требования. В наблюдении `55783c4b` номер договора об обслуживании карты был в `grounds_ocr`, но отсутствовал в `claims[].contract_number`. Причинная связь с проверкой непрерывности не установлена. Номер карты или поручения подставлять нельзя.

## unknown

**Неопределённый профиль** · [YAML](../../OCR-document-parser/src/ocr_platform/config/pipelines/profiles/unknown.yaml) · [`document_intel_service.py`](../../OCR-document-parser/src/ocr_platform/services/document_intel_service.py)

Профиль не задаёт извлекаемых полей. Распознавание текста не образует пары «поле LLM → проверка значения».

## Как продолжать аудит

1. При изменении профиля обновить эту таблицу по активным YAML, схеме запроса и действующему обработчику. Проверить также резервные модели и дозаполнение. Пометка `extraction_method` в YAML не всегда отражает все пути.
2. Для подозрительного поля сопоставить требование инструкции, обезличенную форму исходного текста, первоначальный ответ, условие отказа и фактически заданный вопрос JEV. Отдельно установить, что сохранилось в выдаче и требовалась ли сверка по другой причине.
3. Зафиксировать подтверждённый случай в начале страницы с профилем, полем, сокращённым идентификатором запуска, версией и статусом. Не переносить документы, закрытые трассировки и персональные данные в репозиторий.
4. При исправлении проверить синтетические положительные и отрицательные случаи и сравнить одинаковые исходные ответы на согласованной выборке. Отдельно считать лишние вызовы JEV, ручные сверки и ошибочные автоматические приёмки. Закрывать запись после проверки результата и ссылаться на изменение и тесты.
