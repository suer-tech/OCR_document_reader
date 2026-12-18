# Обязательные поля по профилям

Всего 68 обязательных полей в девяти профилях, с учётом повторяющихся имён.

Источник списка — `OCR-document-parser/src/ocr_platform/config/pipelines/profiles/*.yaml`, ключ `fields.<имя>.required: true`. [Правило проверки пустого ответа](JEV_REQUIRED_NULL.md).

## `bankruptcy_application` (11)

Если паспорт иностранный, серия и код подразделения не требуются.

- `passport_series` — Серия паспорта
- `passport_number` — Номер паспорта
- `last_name` — Фамилия
- `first_name` — Имя
- `gender` — Пол
- `birth_date` — Дата рождения
- `birth_place` — Место рождения
- `issue_date` — Дата выдачи
- `department_code` — Код подразделения
- `issued_by` — Кем выдан
- `registration_address` — Адрес регистрации

## `court_decision_ru` (12)

- `debtor_full_name` — ФИО должника
- `debtor_gender` — Пол должника
- `debtor_birth_place` — Место рождения
- `debtor_birth_date` — Дата рождения
- `debtor_snils` — СНИЛС
- `debtor_registration_address` — Адрес регистрации
- `debtor_inn` — ИНН
- `case_number` — Номер дела
- `judge_full_name` — ФИО судьи
- `court_name` — Название суда
- `decision_date` — Дата полного решения
- `document_basis` — Основание

## `financial_manager_report` (9)

Первые четыре значения извлекает модель. Следующие четыре поля — разделы со статусом и строками. Частично прочитанный раздел сохраняет собственную проверку полноты. Признак `report_text_complete` вычисляется по страницам.

- `case_number` — Номер дела
- `debtor_full_name` — ФИО должника
- `procedure_type` — Тип процедуры
- `report_date` — Дата отчёта
- `property_inventory` — Состав и стоимость имущества
- `property_sales` — Реализация имущества
- `creditor_register` — Реестр требований кредиторов
- `current_payments` — Текущие платежи
- `report_text_complete` — Полнота текста отчёта

## `passport_main` (10)

- `passport_series` — Серия паспорта
- `passport_number` — Номер паспорта
- `last_name` — Фамилия
- `first_name` — Имя
- `gender` — Пол
- `birth_date` — Дата рождения
- `birth_place` — Место рождения
- `issue_date` — Дата выдачи
- `department_code` — Код подразделения
- `issued_by` — Кем выдан

## `passport_registration` (1)

- `registration_address` — Адрес регистрации

## `procedure_completion` (6)

- `document_is_completion_act` — Признак акта о завершении процедуры
- `document_type` — Вид судебного акта
- `case_number` — Номер дела
- `judicial_act_date` — Дата судебного акта
- `completion_result` — Результат завершения процедуры
- `resolutive_part_text` — Текст резолютивной части

## `rtk` (4)

- `creditor` — Кредитор
- `claims_amount` — Сумма требований
- `grounds` — Основания
- `case_number` — Номер дела

## `rtk2` (7)

- `case_number` — Номер дела
- `creditor_name` — Кредитор текущего требования
- `creditor_application_date` — Дата подачи заявления кредитором
- `decision_date` — Дата определения
- `debtor_full_name` — ФИО должника
- `procedure_type` — Тип процедуры банкротства
- `review_required` — Требуется отзыв

## `rtk3` (8)

ИНН кредитора может дать справочник. Итог требований вычисляется по строкам. Для массива `claims` отдельно проверяются суммы, очередь, признак зарплаты или выходного пособия и залог. Пропущенная часть строки не означает отсутствие всего массива.

- `document_case_number` — Номер обособленного спора
- `case_number` — Основное дело
- `debtor_inn` — ИНН должника
- `creditor_inn` — ИНН кредитора
- `inclusion_date` — Дата определения
- `creditor` — Кредитор
- `total_claimed_amount` — Общая сумма требований без госпошлины
- `claims` — Требования по очередям

## `unknown` (0)

Обязательных полей нет.

## Дополнительные условия профиля завершения процедуры

В `procedure_completion` шесть полей обязательны по YAML. Отдельно валидатор проверяет связанные значения в зависимости от исхода дела. Эти проверки не входят в число 68.

| Условие | Что проверяет валидатор |
| --- | --- |
| Процедура завершена | Вид завершённой процедуры `completed_procedure_type` |
| Акт подтверждает завершение | ИНН должника `debtor_inn`, ФИО управляющего `financial_manager_full_name` |
| После реструктуризации началась реализация | Новая процедура `next_procedure_type` |
| Завершена реализация имущества | Статус освобождения `debt_release_status`, при наличии решения — его текст `debt_release_text` |
| Освобождение частичное | Исключённые требования `excluded_creditors` и отдельная ручная сверка |
| Утверждено соглашение с залоговым кредитором | Цитата `secured_creditor_settlement_text` |
