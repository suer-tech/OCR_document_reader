"""Format only bounded operational attributes; never include private trace bodies."""
import re

MODEL_ROUTES = {"recovered", "exhausted", "gateway_failed"}

# The admin image has no access to documents or profile files. Keep display names
# local and never interpolate arbitrary labels from a model response.
FIELD_LABELS = {
    "debtor_snils": "СНИЛС должника", "debtor_inn": "ИНН должника",
    "debtor_full_name": "ФИО должника", "debtor_gender": "Пол должника",
    "debtor_birth_place": "Место рождения должника", "debtor_birth_date": "Дата рождения должника",
    "debtor_registration_address": "Адрес регистрации должника",
    "case_number": "Номер дела", "judge_full_name": "ФИО судьи", "court_name": "Название суда",
    "decision_date": "Дата судебного акта", "document_basis": "Основание", "procedure_type": "Тип процедуры",
    "passport_series": "Серия паспорта", "passport_number": "Номер паспорта", "last_name": "Фамилия",
    "first_name": "Имя", "gender": "Пол", "birth_date": "Дата рождения", "birth_place": "Место рождения",
    "issue_date": "Дата выдачи", "department_code": "Код подразделения", "issued_by": "Кем выдан паспорт",
    "registration_address": "Адрес регистрации", "report_date": "Дата отчёта",
    "property_inventory": "Опись имущества", "property_sales": "Реализация имущества",
    "creditor_register": "Реестр кредиторов", "current_payments": "Текущие платежи",
    "report_text_complete": "Полнота текста отчёта", "document_is_completion_act": "Признак завершения процедуры",
    "document_type": "Тип документа", "judicial_act_date": "Дата судебного акта",
    "completion_result": "Результат завершения процедуры", "resolutive_part_text": "Резолютивная часть",
    "creditor": "Кредитор", "claims_amount": "Сумма требований", "grounds": "Основания",
    "creditor_name": "Имя или название кредитора", "creditor_application_date": "Дата заявления кредитора",
    "review_required": "Требуется отзыв", "document_case_number": "Номер дела в документе",
    "creditor_inn": "ИНН кредитора", "inclusion_date": "Дата включения в реестр",
    "total_claimed_amount": "Общая сумма требований", "claims": "Требования",
}

LABELS = {
    "postprocessing": "значения исчезли при обработке полей",
    "incomplete_fields": "часть обязательных полей не заполнена",
    "empty_fields": "нет значений в ответе на этот запрос",
    "empty_content": "нет текста в ответе",
    "empty_choices": "нет вариантов ответа",
    "provider_error": "ошибка внутри ответа провайдера",
    "invalid_schema": "нарушена схема профиля",
    "invalid_json": "повреждён JSON",
    "timeout": "таймаут",
    "connection": "ошибка соединения",
    "missing_configuration": "нет настроек подключения",
    "provider_refusal": "отказ провайдера",
    "truncated_response": "ответ оборван",
    "missing_result_tool": "нет структурированного результата",
    "model_error": "ошибка вызова",
    "header_quote": "цитата не найдена в исходнике",
    "header_label": "нет ожидаемой метки должника в начале цитаты",
    "header_other_party": "в цитате признаки другого лица или адреса корреспонденции",
    "header_body": "цитата относится к тексту заявления вместо шапки",
    "identity_check": "должник не подтверждён проверкой JEV",
    "passport_kind": "тип паспорта не подтверждён",
    "field_evidence": "значение отклонено по формату или цитате",
}


def safe_model(name):
    return name if isinstance(name, str) and re.fullmatch(r"[a-zA-Z0-9._:/-]{1,140}", name) else "—"


def model_title(row):
    recovered = row["route"] == "recovered"
    call = "Ответ принят после повтора" if recovered else "Запрос к модели не дал результата"
    total, saved = str(row.get("result_total")), str(row.get("result_filled"))
    if not (re.fullmatch(r"[1-9][0-9]{0,4}", total) and re.fullmatch(r"[0-9]{1,5}", saved)
            and int(saved) <= int(total)):
        if row.get("status") == "failed":
            return f"🔴 Попытка обработки завершилась ошибкой · {call}"
        return f"🟠 {call}\nСводка по сохранённым полям недоступна"

    review = row.get("result_review")
    suffix = " · требуется ручная сверка" if review in ("true", True) else ""
    names = row.get("missing_required")
    if not isinstance(names, list):
        names = []
    missing = list(dict.fromkeys(n for n in names if isinstance(n, str) and n in FIELD_LABELS))
    if row.get("status") == "failed":
        headline = "🔴 Попытка обработки завершилась ошибкой"
    elif not int(saved):
        headline = "🔴 Документ обработан без заполненных полей"
    elif len(missing) == 1 and len(names) == 1:
        headline = f"🟠 Не заполнено обязательное поле «{FIELD_LABELS[missing[0]]}»"
    elif missing:
        labels = ", ".join(FIELD_LABELS[n] for n in missing[:8])
        headline = f"🟠 Не заполнены обязательные поля — {labels}" + ("…" if len(names) > 8 else "")
    else:
        headline = f"🟠 {call}"
    return f"{headline}\nСохранено {saved} из {total} полей{suffix}"


def incident(row):
    route = row["route"]
    codes = row.get("codes") or []
    reasons = [LABELS.get(code, "неизвестная причина") for code in codes if isinstance(code, str)]
    primary, model = safe_model(row.get("primary_model")), safe_model(row.get("model"))
    if route in MODEL_ROUTES:
        retry = str(row.get("retry") or "0")
        title = model_title(row)
        first = reasons[0] if reasons else "неизвестная причина"
        result = f"Основная модель {primary} · {first}\n"
        if re.fullmatch(r"[1-9][0-9]{0,3}", retry):
            final = "ответ принят" if route == "recovered" else reasons[-1] if reasons else "отказ"
            result += f"Повторов {retry} · {model} · {final}\n"
        else:
            result += "Повтора запроса к модели не было.\n"
        return title + "\n" + result
    if route == "vision_failed":
        return f"🟠 Сбой чтения изображения · {model}\nПричина: {reasons[-1] if reasons else 'не определена'}\n"
    titles = {
        "empty_result": "🔴 Обработка завершена без заполненных полей",
        "all_rejected": "🔴 Все найденные значения потеряны до сохранения",
        "required_rejected": "🟠 Потеряны обязательные поля до сохранения",
    }
    names = [name for name in (row.get("names") or []) if isinstance(name, str)
             and re.fullmatch(r"[a-z][a-z0-9_]{0,62}", name)]
    before, after = row.get("populated_before"), row.get("populated_after")
    reason = "; ".join(reasons) or ("нет значений" if route == "empty_result" else "проверить обработку полей")
    review = " · технический отказ модели" if row.get("review") == "true" else ""
    return (f"{titles[route]}\nМодель {model} · {reason}{review}\n"
            f"Найдено разных полей за все попытки {before}, сохранено {after}\n" +
            (f"Поля: {', '.join(names)[:800]}\n" if names else ""))
