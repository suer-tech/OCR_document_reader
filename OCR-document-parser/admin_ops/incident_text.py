"""Format only bounded operational attributes; never include private trace bodies."""
import re

LABELS = {
    "postprocessing": "значения исчезли при обработке полей",
    "incomplete_fields": "часть обязательных полей не заполнена",
    "empty_fields": "все запрошенные поля пусты",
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
    "passport_kind": "тип паспорта не подтверждён",
    "field_evidence": "значение отклонено по формату или цитате",
}


def safe_model(name):
    return name if isinstance(name, str) and re.fullmatch(r"[a-zA-Z0-9._:/-]{1,140}", name) else "—"


def incident(row):
    route = row["route"]
    codes = row.get("codes") or []
    reasons = [LABELS.get(code, "неизвестная причина") for code in codes if isinstance(code, str)]
    primary, model = safe_model(row.get("primary_model")), safe_model(row.get("model"))
    if route in {"recovered", "exhausted", "gateway_failed"}:
        retry = str(row.get("retry") or "0")
        title = ("🟠 Повторный вызов вернул пригодный ответ" if route == "recovered"
                 else "🔴 Сбой на этапе извлечения · требуется ручная проверка")
        if route == "gateway_failed":
            title = "🔴 Вызов модели завершился без результата"
        first = reasons[0] if reasons else "неизвестная причина"
        result = f"Основная модель {primary} · {first}\n"
        if retry.isdigit() and int(retry):
            final = "ответ принят" if route == "recovered" else reasons[-1] if reasons else "отказ"
            result += f"Повторов {retry} · {model} · {final}\n"
        else:
            result += "Повтор не выполнялся.\n"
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
