# AGENT: Все PydanticAI агенты для извлечения полей. Новый тип поля = новый агент.
# AGENT: Соблюдай API pydantic-ai==0.0.18 (result_type=, result.data).

import asyncio
import re
import tempfile
import os
import json
from pathlib import Path
from copy import deepcopy
from typing import Any, Dict, Literal

from bs4 import BeautifulSoup
import requests
from pydantic_ai import RunContext
from pydantic_ai.exceptions import UsageLimitExceeded
from ocr_platform.observability import timeline, trace_http
from ocr_platform.services.agent_limits import BoundedAgent as Agent
from ocr_platform.services.field_retries import MAX_EMPTY_FIELD_RETRIES, empty_value, merge_missing, required_names
from pydantic import BaseModel, field_validator

from ocr_platform.observability.logging import get_logger
from ocr_platform.services.rtk3_claims import format_claimed_amount
from ocr_platform.services.court_decision_additional import (
    LLM_ADDITIONAL_FIELDS, JOINT_INSTRUCTION, CourtAdditionalLLMResult,
    additional_fields_result, additional_fields_failure,
)
from langfuse import observe as _observe
from langfuse._client.get_client import get_client as _get_lf_client

logger = get_logger(__name__)

# Pydantic schemas for structured outputs
from pydantic import Field


class CreditorResult(BaseModel):
    creditor_name: str | None = Field(
        description="Наименование кредитора, найденное в тексте, или null"
    )
    creditor_name_web: str | None = Field(
        description="Наименование из интернета, если использовался поиск, иначе null"
    )
    creditor_final: str | None = Field(
        description="ИТОГОВОЕ финальное наименование кредитора после анализа"
    )
    confidence: float = Field(ge=0.0, le=1.0)
    reasoning: str


class CreditorInnResult(BaseModel):
    INN: str | None = Field(description="10 или 12 цифр ИНН кредитора")
    confidence: float = Field(ge=0.0, le=1.0)
    reasoning: str


class ClaimsAmountResult(BaseModel):
    commitments_count: int | None = Field(
        description="Количество отдельных обязательств/договоров, или null"
    )
    amounts: list[float] | None = Field(
        description="Список сумм для каждого обязательства, или null"
    )
    confidence: float = Field(ge=0.0, le=1.0)
    reasoning: str


class GroundsResult(BaseModel):
    grounds: str | None = Field(
        description="Точное значение из списка допустимых оснований, либо null"
    )
    confidence: float = Field(ge=0.0, le=1.0)
    reasoning: str


class TaxCreditorHeaderResult(BaseModel):
    creditor_header: str | None = Field(
        description="Наименование налоговой из шапки документа или null"
    )
    confidence: float = Field(ge=0.0, le=1.0)
    reasoning: str


class RtkCombinedResult(BaseModel):
    creditor_inn: str | None = Field(
        description="ИНН кредитора (10 или 12 цифр), либо null"
    )
    creditor_inn_confidence: float = Field(ge=0.0, le=1.0)
    creditor_inn_reasoning: str

    commitments_count: int | None = Field(
        description="Количество отдельных обязательств/договоров, или null"
    )
    amounts: list[float] | None = Field(
        description="Список сумм для каждого обязательства, или null"
    )
    claims_amount_confidence: float = Field(ge=0.0, le=1.0)
    claims_amount_reasoning: str

    has_text_distortions: bool = Field(
        description="True, если текст документа содержит искажения/ошибки OCR, из-за которых суммы или другие цифры могут быть прочитаны неверно. False, если текст чёткий и все суммы читаются однозначно."
    )

    grounds: str | None = Field(
        description="Точное значение из списка допустимых оснований, либо null"
    )
    grounds_confidence: float = Field(ge=0.0, le=1.0)
    grounds_reasoning: str


class RtkTaxCombinedResult(BaseModel):
    creditor_header: str | None = Field(
        description="Наименование налоговой из шапки документа или null"
    )
    creditor_header_confidence: float = Field(ge=0.0, le=1.0)
    creditor_header_reasoning: str

    creditor_inn: str | None = Field(
        description="ИНН кредитора (10 или 12 цифр), либо null"
    )
    creditor_inn_confidence: float = Field(ge=0.0, le=1.0)
    creditor_inn_reasoning: str

    commitments_count: int | None = Field(
        description="Количество отдельных обязательств/договоров, или null"
    )
    amounts: list[float] | None = Field(
        description="Список сумм для каждого обязательства, или null"
    )
    claims_amount_confidence: float = Field(ge=0.0, le=1.0)
    claims_amount_reasoning: str

    has_text_distortions: bool = Field(
        description="True, если текст документа содержит искажения/ошибки OCR, из-за которых суммы или другие цифры могут быть прочитаны неверно. False, если текст чёткий и все суммы читаются однозначно."
    )

    grounds: str | None = Field(
        description="Точное значение из списка допустимых оснований, либо null"
    )
    grounds_confidence: float = Field(ge=0.0, le=1.0)
    grounds_reasoning: str


class Rtk2Result(BaseModel):
    """Результат извлечения данных из судебного Определения (профиль rtk2)."""

    case_number: str | None = Field(
        description="Номер дела (например, 'А29-3258/2026'), либо null"
    )
    case_number_confidence: float = Field(ge=0.0, le=1.0)
    case_number_reasoning: str

    decision_date: str | None = Field(
        description="Дата вынесения определения в формате ДД.ММ.ГГГГ, либо null"
    )
    decision_date_confidence: float = Field(ge=0.0, le=1.0)
    decision_date_reasoning: str

    creditor_name: str | None = Field(description="Полное наименование кредитора текущего требования, именительный падеж; иначе null")
    creditor_name_confidence: float = Field(ge=0.0, le=1.0)
    creditor_name_reasoning: str
    creditor_name_quote: str = Field(description="Дословная цитата с наименованием кредитора текущего требования; пустая строка при отсутствии")

    creditor_application_date: str | None = Field(description="Дата подачи заявления именно этим кредитором, ДД.ММ.ГГГГ; иначе null")
    creditor_application_date_confidence: float = Field(ge=0.0, le=1.0)
    creditor_application_date_reasoning: str
    creditor_application_date_quote: str = Field(description="Дословная цитата: дата, наименование кредитора и факт подачи заявления; пустая строка при отсутствии")

    debtor_full_name: str | None = Field(
        description="ФИО должника в именительном падеже (например, 'Кузнецов Александр Александрович'), либо null"
    )
    debtor_full_name_confidence: float = Field(ge=0.0, le=1.0)
    debtor_full_name_reasoning: str

    procedure_type: str | None = Field(
        description="Тип процедуры банкротства: 'реструктуризация долгов' или 'реализация имущества', либо null"
    )
    procedure_type_confidence: float = Field(ge=0.0, le=1.0)
    procedure_type_reasoning: str

    financial_manager_full_name: str | None = Field(
        description="ФИО финансового управляющего в именительном падеже, либо null"
    )
    financial_manager_full_name_confidence: float = Field(ge=0.0, le=1.0)
    financial_manager_full_name_reasoning: str

    hearing_date: str | None = Field(
        description=(
            "Только явно назначенная дата заседания по текущему требованию, ДД.ММ.ГГГГ. "
            "Без заседания, без явной даты или при наличии только сроков отзыва/рассмотрения — null. Не вычислять дату."
        )
    )
    hearing_date_confidence: float = Field(ge=0.0, le=1.0)
    hearing_date_reasoning: str

    review_required: bool | None = Field(
        description=(
            "True — прямая обязанность должника/управляющего подать отзыв, возражения по требованию "
            "или заменяющие отзыв пояснения. False — обязанности нет; общие права и служебные фразы не учитываются. "
            "Null — смысл неоднозначен, требуется ручная проверка."
        )
    )
    review_required_confidence: float = Field(ge=0.0, le=1.0)
    review_required_reasoning: str
    review_required_quote: str = Field(description="Дословная фраза из текущей резолютивной части, обосновывающая решение")

    has_text_distortions: bool = Field(
        description="True, если текст документа содержит искажения/ошибки OCR. False, если текст чёткий."
    )


class Rtk3Claim(BaseModel):
    """Отдельное требование (очередь) в рамках профиля rtk3."""
    priority_queue: str | None = Field(description="Очередность удовлетворения (например, '3 очередь', 'За реестром'), либо null")
    principal_debt: float | None = Field(description="Сумма основного долга (включает проценты и госпошлину, исключает судебные расходы, как в ТЗ).")
    financial_sanctions: float | None = Field(description="Сумма финансовых санкций (пени, неустойки, штрафы).")
    total_amount: float | None = Field(description="Общая сумма по данной очереди (основной долг + санкции).")
    claimed_amount: str | None = Field(
        default=None,
        pattern=r"^[0-9]+\.[0-9]{2}$",
        description=(
            "Сумма, первоначально заявленная кредитором именно по этой очереди до решения суда; "
            "строка с точкой и двумя знаками после неё, без пробелов и валюты, либо null. "
            "Не подменяй включённой суммой и не распределяй общую сумму пропорционально."
        ),
    )

    @field_validator("claimed_amount", mode="before")
    @classmethod
    def normalize_claimed_amount(cls, value: Any) -> str | None:
        return format_claimed_amount(value)


class Rtk3ClaimsResult(BaseModel):
    value: list[Rtk3Claim] | None
    confidence: float = Field(ge=0.0, le=1.0)
    reasoning: str | None

class Rtk3Result(BaseModel):
    """Результат извлечения данных из профиля rtk3 (ЕФРСБ Включение кредитора)."""
    inclusion_date: str | None = Field(description="Дата вынесения определения в формате ДД.ММ.ГГГГ, либо null")
    inclusion_date_confidence: float = Field(ge=0.0, le=1.0)
    inclusion_date_reasoning: str

    creditor: str | None = Field(description="Наименование кредитора")
    creditor_confidence: float = Field(ge=0.0, le=1.0)
    creditor_reasoning: str

    total_claimed_amount: float | None = Field(description="Общая сумма заявленных требований по всему документу")
    total_claimed_amount_confidence: float = Field(ge=0.0, le=1.0)
    total_claimed_amount_reasoning: str

    claims: list[Rtk3Claim] | None = Field(description="Список требований (разбивка по очередям)")
    claims_confidence: float = Field(ge=0.0, le=1.0)
    claims_reasoning: str

    grounds: str | None = Field(description="Основания возникновения задолженности (например, реквизиты договоров)")
    grounds_confidence: float = Field(ge=0.0, le=1.0)
    grounds_reasoning: str

    secured_by_pledge: bool = Field(description="Обеспечено ли требование залогом (True/False)")
    secured_by_pledge_confidence: float = Field(ge=0.0, le=1.0)
    secured_by_pledge_reasoning: str

    has_text_distortions: bool = Field(description="True, если текст документа содержит искажения/ошибки OCR. False, если текст чёткий.")

class GenericFieldResult(BaseModel):
    value: Any = Field(description="Извлеченное значение поля, либо null")
    confidence: float = Field(ge=0.0, le=1.0)
    reasoning: str | None


class EarlyReportRequiredResult(BaseModel):
    value: bool = Field(
        strict=True,
        description="True, если суд обязал управляющего заранее представить отчёт; иначе False",
    )
    confidence: float = Field(ge=0.0, le=1.0)
    reasoning: str


class CourtDecisionResult(BaseModel):
    debtor_last_name: str | None = Field(
        description="Фамилия должника в именительном падеже, либо null"
    )
    debtor_first_name: str | None = Field(
        description="Имя должника в именительном падеже, либо null"
    )
    debtor_patronymic: str | None = Field(
        description="Отчество должника в именительном падеже, либо null"
    )
    debtor_name_confidence: float = Field(ge=0.0, le=1.0)
    debtor_name_reasoning: str

    debtor_gender: str | None = Field(
        description="Пол должника: 'Мужской' или 'Женский', определяется по ФИО (имени и отчеству), либо null"
    )
    debtor_gender_confidence: float = Field(ge=0.0, le=1.0)
    debtor_gender_reasoning: str

    debtor_birth_place: str | None = Field(
        description="Место рождения должника (например, 'гор. Москва' или 'д. Ивановка'), либо null"
    )
    debtor_birth_place_confidence: float = Field(ge=0.0, le=1.0)
    debtor_birth_place_reasoning: str

    debtor_snils: str | None = Field(
        description="СНИЛС должника (формат 'XXX-XXX-XXX XX' или 'XXXXXXXXXXX'), либо null"
    )
    debtor_snils_confidence: float = Field(ge=0.0, le=1.0)
    debtor_snils_reasoning: str

    debtor_registration_address: str | None = Field(
        description="Адрес регистрации должника (например, 'г. Москва, ул. Ленина, д. 1, кв. 1'), либо null"
    )
    debtor_registration_address_confidence: float = Field(ge=0.0, le=1.0)
    debtor_registration_address_reasoning: str

    debtor_inn: str | None = Field(
        description="ИНН должника (10 или 12 цифр), либо null"
    )
    debtor_inn_confidence: float = Field(ge=0.0, le=1.0)
    debtor_inn_reasoning: str

    judge_full_name: str | None = Field(
        description="ФИО судьи в формате 'Фамилия И.О.' или 'Фамилия Имя Отчество', либо null"
    )
    judge_full_name_confidence: float = Field(ge=0.0, le=1.0)
    judge_full_name_reasoning: str

    financial_manager_full_name: str | None = Field(
        description="ФИО финансового (арбитражного) управляющего, утвержденного судом, в именительном падеже, либо null"
    )
    financial_manager_full_name_confidence: float = Field(ge=0.0, le=1.0)
    financial_manager_full_name_reasoning: str

    court_name: str | None = Field(
        description="Полное название арбитражного суда, либо null"
    )
    court_name_confidence: float = Field(ge=0.0, le=1.0)
    court_name_reasoning: str

    procedure_type: str | None = Field(
        description="Тип процедуры банкротства: 'реализация имущества гражданина', 'реструктуризация долгов', либо null"
    )
    procedure_type_confidence: float = Field(ge=0.0, le=1.0)
    procedure_type_reasoning: str

    motivating_part: str | None = Field(
        description="Текст мотивировочной части судебного решения (между 'УСТАНОВИЛ' и 'РЕШИЛ'), либо null"
    )
    motivating_part_confidence: float = Field(ge=0.0, le=1.0)
    motivating_part_reasoning: str

    resolutive_part: str | None = Field(
        description="Текст резолютивной части (после 'РЕШИЛ'/'ОПРЕДЕЛИЛ'), либо null"
    )
    resolutive_part_confidence: float = Field(ge=0.0, le=1.0)
    resolutive_part_reasoning: str

    document_basis: str | None = Field(
        description="Основание: 'Решение' (если документ содержит 'РЕШИЛ') или 'Определение' (если документ содержит 'ОПРЕДЕЛИЛ'), либо null"
    )
    document_basis_confidence: float = Field(ge=0.0, le=1.0)
    document_basis_reasoning: str

    decision_date: str | None = Field(
        description="Дата полного текста решения в формате ДД.ММ.ГГГГ, либо null. Ищи фразу 'Полный текст решения изготовлен' или 'Решение изготовлено'."
    )
    decision_date_confidence: float = Field(ge=0.0, le=1.0)
    decision_date_reasoning: str

    resolutive_part_date: str | None = Field(
        description="Дата резолютивной части решения в формате ДД.ММ.ГГГГ, либо null. Ищи фразу 'Резолютивная часть решения объявлена'."
    )
    resolutive_part_date_confidence: float = Field(ge=0.0, le=1.0)
    resolutive_part_date_reasoning: str

    has_text_distortions: bool = Field(
        description="True, если текст документа содержит искажения/ошибки OCR, из-за которых суммы или другие цифры могут быть прочитаны неверно. False, если текст чёткий и все суммы читаются однозначно."
    )


class PassportMainResult(BaseModel):
    """Результат извлечения данных с главной страницы (разворота) паспорта РФ."""

    passport_series: str | None = Field(
        description="Серия паспорта (4 цифры), либо null"
    )
    passport_series_confidence: float = Field(ge=0.0, le=1.0)
    passport_series_reasoning: str

    passport_number: str | None = Field(
        description="Номер паспорта (6 цифр), либо null"
    )
    passport_number_confidence: float = Field(ge=0.0, le=1.0)
    passport_number_reasoning: str

    last_name: str | None = Field(
        description="Фамилия владельца паспорта в именительном падеже, либо null"
    )
    last_name_confidence: float = Field(ge=0.0, le=1.0)
    last_name_reasoning: str

    first_name: str | None = Field(
        description="Имя владельца паспорта в именительном падеже, либо null"
    )
    first_name_confidence: float = Field(ge=0.0, le=1.0)
    first_name_reasoning: str

    patronymic: str | None = Field(
        description="Отчество владельца паспорта в именительном падеже, либо null"
    )
    patronymic_confidence: float = Field(ge=0.0, le=1.0)
    patronymic_reasoning: str

    gender: str | None = Field(
        description="Пол владельца паспорта: 'Мужской' или 'Женский', либо null"
    )
    gender_confidence: float = Field(ge=0.0, le=1.0)
    gender_reasoning: str

    birth_date: str | None = Field(
        description="Дата рождения владельца паспорта в формате ДД.ММ.ГГГГ, либо null"
    )
    birth_date_confidence: float = Field(ge=0.0, le=1.0)
    birth_date_reasoning: str

    birth_place: str | None = Field(
        description="Место рождения владельца паспорта, либо null"
    )
    birth_place_confidence: float = Field(ge=0.0, le=1.0)
    birth_place_reasoning: str

    issue_date: str | None = Field(
        description="Дата выдачи паспорта в формате ДД.ММ.ГГГГ, либо null"
    )
    issue_date_confidence: float = Field(ge=0.0, le=1.0)
    issue_date_reasoning: str

    department_code: str | None = Field(
        description="Код подразделения (формат XXX-XXX), либо null"
    )
    department_code_confidence: float = Field(ge=0.0, le=1.0)
    department_code_reasoning: str

    issued_by: str | None = Field(
        description="Наименование органа, выдавшего паспорт, либо null"
    )
    issued_by_confidence: float = Field(ge=0.0, le=1.0)
    issued_by_reasoning: str

    has_text_distortions: bool = Field(
        description="True, если текст документа содержит искажения/ошибки OCR. False, если текст чёткий."
    )


class PassportRegistrationResult(BaseModel):
    """Результат извлечения данных со страницы прописки паспорта РФ."""

    registration_address: str | None = Field(
        description="Адрес регистрации (прописки), либо null"
    )
    registration_address_confidence: float = Field(ge=0.0, le=1.0)
    registration_address_reasoning: str

    has_text_distortions: bool = Field(
        description="True, если текст документа содержит искажения/ошибки OCR. False, если текст чёткий."
    )


# Backward compatibility alias
PassportResult = PassportMainResult


# Alias for backwards compatibility with tests
FieldResult = GenericFieldResult

from ocr_platform.services.agent_tools import (
    search_creditor_inn,
    search_creditor_name,
    search_postal_index_by_address,
    _search_by_inn,
)


def _extract_motivating_part(text: str) -> str | None:
    from ocr_platform.services.court_decision_sections import extract_motivating_part
    return extract_motivating_part(text)


def _extract_resolutive_part(text: str) -> str | None:
    from ocr_platform.services.court_decision_sections import extract_resolutive_part
    return extract_resolutive_part(text)


def _clean_llm_string(s: str | None) -> str | None:
    """Удаляет экранирующие бэкслеши и лишние кавычки только по краям строки."""
    if s is None:
        return None
    # Сначала удаляем любые литеральные бэкслеши
    s = s.replace('\\"', '"').replace("\\'", "'").replace("\\", "").strip()

    # Удаляем кавычки, только если они обертывают всю строку (например, "ООО Ромашка")
    if len(s) >= 2 and (
        (s.startswith('"') and s.endswith('"'))
        or (s.startswith("'") and s.endswith("'"))
    ):
        s = s[1:-1].strip()

    # Если внутри остались прямые двойные кавычки, заменяем их на ёлочки «»,
    # чтобы при сериализации в JSON не появлялись экранирующие слэши (\")
    if '"' in s:
        parts = s.split('"')
        new_s = ""
        for i, part in enumerate(parts):
            if i == len(parts) - 1:
                new_s += part
            else:
                new_s += part + ("«" if i % 2 == 0 else "»")
        s = new_s

    return s


from pydantic_ai.models.openai import OpenAIModel, OpenAIAgentModel
from pydantic_ai.models import check_allow_model_requests
from openai import NOT_GIVEN
from ocr_platform.config.settings import get_settings


class CustomOpenAIAgentModel(OpenAIAgentModel):
    async def _completions_create(self, messages, stream, model_settings):
        from pydantic_ai.messages import (
            ModelResponse,
            ModelRequest,
            ToolCallPart,
            ToolReturnPart,
        )

        # Check if there are already any tool calls/returns in the history
        has_tool_calls = False
        for msg in messages:
            if isinstance(msg, ModelResponse):
                for part in msg.parts:
                    if isinstance(part, ToolCallPart):
                        has_tool_calls = True
                        break
            elif isinstance(msg, ModelRequest):
                for part in msg.parts:
                    if isinstance(part, ToolReturnPart):
                        has_tool_calls = True
                        break
            if has_tool_calls:
                break

        # Check if we have search_creditor_name or search_creditor_inn tools
        search_tool_name = None
        if self.tools:
            for t in self.tools:
                name = t.get("function", {}).get("name")
                if name in ("search_creditor_name", "search_creditor_inn"):
                    search_tool_name = name
                    break

        if not self.tools:
            tool_choice = None
        elif search_tool_name and not has_tool_calls:
            # Force the model to call the search tool on the first turn
            tool_choice = {"type": "function", "function": {"name": search_tool_name}}
        elif not self.allow_text_result:
            tool_choice = "required"
        else:
            tool_choice = "auto"

        from itertools import chain

        openai_messages = list(chain(*(self._map_message(m) for m in messages)))
        model_settings = model_settings or {}

        # Only use json_object format if we are NOT using tools (to avoid API contradiction)
        response_format = {"type": "json_object"} if (not self.tools) else NOT_GIVEN

        return await self.client.chat.completions.create(
            model=self.model_name,
            messages=openai_messages,
            n=1,
            tools=self.tools or NOT_GIVEN,
            tool_choice=tool_choice or NOT_GIVEN,
            stream=stream,
            stream_options={"include_usage": True} if stream else NOT_GIVEN,
            max_tokens=model_settings.get("max_tokens", NOT_GIVEN),
            temperature=model_settings.get("temperature", NOT_GIVEN),
            top_p=model_settings.get("top_p", NOT_GIVEN),
            timeout=model_settings.get("timeout", NOT_GIVEN),
            response_format=response_format,
        )


class CustomOpenAIModel(OpenAIModel):
    async def agent_model(self, *, function_tools, allow_text_result, result_tools):
        check_allow_model_requests()
        tools = [self._map_tool_definition(r) for r in function_tools]
        if result_tools:
            tools += [self._map_tool_definition(r) for r in result_tools]
        return CustomOpenAIAgentModel(
            self.client,
            self.model_name,
            allow_text_result,
            tools,
        )


from pydantic_ai.models import Model, AgentModel
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    TextPart,
    ModelRequest,
    SystemPromptPart,
    UserPromptPart,
    ToolReturnPart,
    RetryPromptPart,
)
from pydantic_ai.usage import Usage
from pydantic_ai.tools import ToolDefinition


class OpenCodeCLIAgentModel(AgentModel):
    def __init__(
        self, model_name: str, result_tools: list[ToolDefinition] | None = None
    ):
        self.model_name = model_name
        self.result_tools = result_tools or []

    async def request(
        self, messages: list[ModelMessage], model_settings: Any | None
    ) -> tuple[ModelResponse, Usage]:
        prompt_lines = []
        for msg in messages:
            if isinstance(msg, ModelRequest):
                for part in msg.parts:
                    if isinstance(part, SystemPromptPart):
                        prompt_lines.append(f"SYSTEM: {part.content}")
                    elif isinstance(part, UserPromptPart):
                        prompt_lines.append(f"USER: {part.content}")
                    elif isinstance(part, ToolReturnPart):
                        prompt_lines.append(
                            f"TOOL RETURN ({part.tool_name}): {part.content}"
                        )
                    elif isinstance(part, RetryPromptPart):
                        prompt_lines.append(f"RETRY PROMPT: {part.content}")
                    elif isinstance(part, TextPart):
                        prompt_lines.append(f"TEXT: {part.content}")

        prompt_text = "\n\n".join(prompt_lines)

        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".txt", delete=False, encoding="utf-8"
        ) as f:
            f.write(prompt_text)
            temp_file_path = f.name

        try:
            prompt_instruction = (
                "IMPORTANT: Return ONLY raw JSON. No markdown blocks, no other text."
            )

            schema_title = None
            schema_content = ""
            if self.result_tools and hasattr(
                self.result_tools[0], "parameters_json_schema"
            ):
                schema_title = self.result_tools[0].parameters_json_schema.get("title")

            if schema_title:
                schemas_dir = (
                    Path(__file__).parent.parent / "config" / "pipelines" / "schemas"
                )
                schema_path = schemas_dir / f"{schema_title}.json"
                if not schema_path.exists():
                    schema_path = schemas_dir / "rtk" / f"{schema_title}.json"
                if not schema_path.exists():
                    schema_path = (
                        schemas_dir / "court_decision" / f"{schema_title}.json"
                    )
                if not schema_path.exists():
                    schema_path = (
                        schemas_dir / "passport_main" / f"{schema_title}.json"
                    )
                if not schema_path.exists():
                    schema_path = (
                        schemas_dir / "passport_registration" / f"{schema_title}.json"
                    )
                if schema_path.exists():
                    with open(schema_path, "r", encoding="utf-8") as f:
                        schema_content = f.read()
                    prompt_instruction += f"\n\nCRITICAL: Your final output MUST be a valid JSON object matching this JSON Schema. DO NOT output any thinking process. DO NOT use <think> tags. Return ONLY the JSON object. No other text is allowed.\nSCHEMA:\n{schema_content}"

            # Вписываем инструкцию в файл, чтобы избежать проблем с кавычками в командной строке
            with open(temp_file_path, "a", encoding="utf-8") as f:
                f.write("\n\n" + prompt_instruction)

            command = f'chcp 65001 >NUL && opencode run --model {self.model_name} "Please process the instructions in the attached file." -f "{temp_file_path}" --format json'

            process = await asyncio.create_subprocess_shell(
                command,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )

            final_text = ""

            async def read_output():
                nonlocal final_text
                while True:
                    line = await process.stdout.readline()
                    if not line:
                        break

                    line_str = line.decode("utf-8", errors="replace").strip()
                    if not line_str:
                        continue

                    try:
                        data = json.loads(line_str)
                        if data.get("type") == "textDelta":
                            final_text += data.get("textDelta", "")
                        elif (
                            data.get("type") == "text"
                            and "part" in data
                            and data["part"].get("type") == "text"
                        ):
                            final_text += data["part"]["text"]
                    except json.JSONDecodeError:
                        # Capture non-JSON output which might be an error message
                        logger.error(f"OpenCodeCLI raw output: {line_str}")
                        if (
                            "Free usage exceeded" in line_str
                            or "Insufficient Balance" in line_str
                        ):
                            raise RuntimeError(
                                f"OpenCode API limit reached: {line_str}"
                            )
                await process.wait()

            try:
                await asyncio.wait_for(read_output(), timeout=180.0)
            except asyncio.TimeoutError:
                try:
                    process.kill()
                except Exception:
                    pass
                raise TimeoutError("OpenCode CLI execution timed out after 180 seconds")

            # Извлекаем JSON из текста (на случай если модель добавила <think> или другой текст)
            import re

            json_match = re.search(r"(\{.*\})", final_text, re.DOTALL)
            if json_match:
                final_text = json_match.group(1)

            # Clean up the output string if it contains markdown formatting
            final_text = final_text.strip()
            if final_text.startswith("```json"):
                final_text = final_text[7:]
            if final_text.endswith("```"):
                final_text = final_text[:-3]
            final_text = final_text.strip()

            logger.info(f"OpenCodeCLIModel final extracted text: {final_text}")

            # If Pydantic AI expects a structured result tool, return a ToolCallPart
            if self.result_tools:
                try:
                    args_dict = json.loads(final_text)
                    tool_name = self.result_tools[0].name
                    from pydantic_ai.messages import ToolCallPart

                    return ModelResponse(
                        parts=[
                            ToolCallPart.from_raw_args(
                                tool_name=tool_name, args=args_dict
                            )
                        ]
                    ), Usage()
                except Exception as e:
                    logger.warning(
                        f"Failed to parse JSON for ToolCallPart: {e}. Falling back to TextPart."
                    )

            return ModelResponse(parts=[TextPart(content=final_text)]), Usage()

        finally:
            if os.path.exists(temp_file_path):
                try:
                    os.remove(temp_file_path)
                except Exception:
                    pass


class OpenCodeCLIModel(Model):
    def __init__(self, model_name: str):
        self.model_name = model_name

    async def agent_model(
        self,
        *,
        function_tools: list[Any],
        allow_text_result: bool,
        result_tools: list[Any],
    ) -> AgentModel:
        return OpenCodeCLIAgentModel(
            model_name=self.model_name,
            result_tools=result_tools,
        )

    def name(self) -> str:
        return self.model_name


import contextvars

_active_model: contextvars.ContextVar["Model"] = contextvars.ContextVar(
    "_active_model",
)
_active_temperature: contextvars.ContextVar[float] = contextvars.ContextVar(
    "_active_temperature", default=0.5
)
_active_max_tokens: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "_active_max_tokens", default=None
)


def _active_model_settings():
    max_tokens = _active_max_tokens.get()
    if max_tokens is not None:
        return ModelSettings(
            temperature=_active_temperature.get(), timeout=180.0, max_tokens=max_tokens
        )
    return ModelSettings(temperature=_active_temperature.get(), timeout=180.0)


class ReasoningEffortOpenAIAgentModel(OpenAIAgentModel):
    """Request adapter for PydanticAI 0.0.18 and RouterAI tool compatibility."""

    def __init__(self, client, model_name, allow_text_result, tools, reasoning_effort=None):
        super().__init__(client, model_name, allow_text_result, tools)
        self.reasoning_effort = reasoning_effort

    async def _completions_create(
        self, messages: list[Any], stream: bool, model_settings: Any | None
    ) -> Any:
        from itertools import chain
        from pydantic_ai.models.openai import NOT_GIVEN

        if not self.tools:
            tool_choice: Any = None
        elif self.model_name.startswith("anthropic/"):
            # Claude on RouterAI/Bedrock rejects forced tools with thinking.
            tool_choice = "auto"
        elif not self.allow_text_result:
            tool_choice = "required"
        else:
            tool_choice = "auto"

        openai_messages = list(chain(*(self._map_message(m) for m in messages)))
        model_settings = model_settings or {}

        kwargs: dict[str, Any] = dict(
            model=self.model_name,
            messages=openai_messages,
            n=1,
            parallel_tool_calls=True if self.tools and not self.model_name.startswith("anthropic/") else NOT_GIVEN,
            tools=self.tools or NOT_GIVEN,
            tool_choice=tool_choice or NOT_GIVEN,
            stream=stream,
            stream_options={"include_usage": True} if stream else NOT_GIVEN,
            max_tokens=model_settings.get("max_tokens", NOT_GIVEN),
            temperature=model_settings.get("temperature", NOT_GIVEN),
            top_p=model_settings.get("top_p", NOT_GIVEN),
            timeout=model_settings.get("timeout", NOT_GIVEN),
        )
        if self.reasoning_effort:
            kwargs["reasoning_effort"] = self.reasoning_effort
        response = await self.client.chat.completions.create(**kwargs)
        if not stream and not response.choices:
            from pydantic_ai.exceptions import UnexpectedModelBehavior

            raise UnexpectedModelBehavior(f"Provider returned no choices: {getattr(response, 'error', None)}")
        return response


class ReasoningEffortOpenAIModel(OpenAIModel):
    def __init__(self, model_name: str, *, reasoning_effort: str | None = None, **kwargs: Any):
        super().__init__(model_name, **kwargs)
        self.reasoning_effort = reasoning_effort

    async def agent_model(self, *, function_tools, allow_text_result, result_tools):
        check_allow_model_requests()
        tools = [self._map_tool_definition(tool) for tool in function_tools]
        tools += [self._map_tool_definition(tool) for tool in result_tools or []]
        return ReasoningEffortOpenAIAgentModel(
            self.client, self.model_name, allow_text_result, tools, self.reasoning_effort,
        )


def resolve_llm_model(profile_config: dict | None = None) -> "Model":
    """
    Build a pydantic-ai Model based on profile_config['models']['llm_extraction'].
    Supported providers:
      - 'opencode' → OpenCodeCLIModel (local CLI agent)
      - 'router_ai' → ReasoningEffortOpenAIModel pointing to routerai.ru/api/v1
      - 'openrouter' → ReasoningEffortOpenAIModel pointing to openrouter.ai/api/v1
      - 'yandex_studio' → ReasoningEffortOpenAIModel pointing to ai.api.cloud.yandex.net/v1 (Yandex AI Studio)
    Falls back to OpenCode if no profile_config is provided.
    """
    if profile_config is None:
        raise ValueError(
            "profile_config is required — model must be specified in the YAML profile"
        )

    models_cfg = profile_config.get("models", {})
    llm_cfg = models_cfg.get("llm_extraction", {})
    provider = llm_cfg.get("provider", "opencode").lower()
    model_name = llm_cfg.get("model", "")
    reasoning_effort = llm_cfg.get("reasoning_effort")

    if provider == "router_ai":
        from pydantic_ai.models.openai import OpenAIModel as PydanticOpenAIModel
        import httpx
        from openai import AsyncOpenAI

        settings = get_settings()
        base_url = (
            os.environ.get("OCR_ROUTER_AI_BASE_URL")
            or settings.router_ai_base_url
            or "https://routerai.ru/api/v1"
        )
        api_key = os.environ.get("OCR_ROUTER_AI_API_KEY") or settings.router_ai_api_key

        if not api_key:
            raise ValueError(
                "OCR_ROUTER_AI_API_KEY is not set in environment or settings"
            )

        timeout_seconds = float(llm_cfg.get("timeout_seconds", 180.0))
        if not model_name:
            raise ValueError("model must be specified in profile config for router_ai provider")
        model_id = model_name
        logger.info(
            f"Resolved LLM provider: router_ai, model: {model_id}, base_url: {base_url}, timeout: {timeout_seconds}s"
        )

        http_client = trace_http.instrument(httpx.AsyncClient(timeout=timeout_seconds), "agent", asynchronous=True)
        async_openai_client = AsyncOpenAI(
            base_url=base_url, api_key=api_key, http_client=http_client
        )
        return ReasoningEffortOpenAIModel(
            model_id,
            reasoning_effort=reasoning_effort,
            openai_client=async_openai_client,
        )
    elif provider == "openrouter":
        from pydantic_ai.models.openai import OpenAIModel as PydanticOpenAIModel
        import httpx
        from openai import AsyncOpenAI

        settings = get_settings()
        base_url = "https://openrouter.ai/api/v1"
        api_key = os.environ.get("OPENROUTER_API_KEY") or settings.openrouter_api_key

        if not api_key:
            raise ValueError("OPENROUTER_API_KEY is not set in environment or settings")

        timeout_seconds = float(llm_cfg.get("timeout_seconds", 180.0))
        if not model_name:
            raise ValueError("model must be specified in profile config for openrouter provider")
        logger.info(
            f"Resolved LLM provider: openrouter, model: {model_name}, base_url: {base_url}, timeout: {timeout_seconds}s"
        )

        http_client = trace_http.instrument(httpx.AsyncClient(timeout=timeout_seconds), "agent", asynchronous=True)
        async_openai_client = AsyncOpenAI(
            base_url=base_url, api_key=api_key, http_client=http_client
        )
        return ReasoningEffortOpenAIModel(
            model_name,
            reasoning_effort=reasoning_effort,
            openai_client=async_openai_client,
        )
    elif provider == "yandex_studio":
        from pydantic_ai.models.openai import OpenAIModel as PydanticOpenAIModel
        import httpx
        from openai import AsyncOpenAI

        settings = get_settings()
        base_url = (
            os.environ.get("OCR_YANDEX_STUDIO_BASE_URL")
            or settings.yandex_studio_base_url
            or "https://ai.api.cloud.yandex.net/v1"
        )
        api_key = (
            os.environ.get("OCR_YANDEX_STUDIO_API_KEY")
            or settings.yandex_studio_api_key
        )

        if not api_key:
            raise ValueError(
                "OCR_YANDEX_STUDIO_API_KEY is not set in environment or settings"
            )

        timeout_seconds = float(llm_cfg.get("timeout_seconds", 180.0))
        if not model_name:
            raise ValueError("model must be specified in profile config for yandex_studio provider")
        model_id = model_name
        logger.info(
            f"Resolved LLM provider: yandex_studio, model: {model_id}, base_url: {base_url}, timeout: {timeout_seconds}s"
        )

        http_client = trace_http.instrument(httpx.AsyncClient(timeout=timeout_seconds), "agent", asynchronous=True)
        async_openai_client = AsyncOpenAI(
            base_url=base_url,
            api_key=api_key,
            http_client=http_client,
        )
        return ReasoningEffortOpenAIModel(
            model_id,
            reasoning_effort=reasoning_effort,
            openai_client=async_openai_client,
        )
    else:
        # Default: opencode CLI
        if not model_name:
            raise ValueError("model must be specified in profile config for opencode provider")
        opencode_model = model_name
        logger.info(f"Resolved LLM provider: opencode, model: {opencode_model}")
        return OpenCodeCLIModel(opencode_model)


async def _correct_text_via_vision(storage_path: str, model: str = "google/gemini-2.5-flash-lite") -> str | None:
    """Send PDF to vision model for text correction."""
    import base64

    logger.info("vision_fallback_started", storage_path=storage_path)
    try:
        with open(storage_path, "rb") as f:
            pdf_b64 = base64.b64encode(f.read()).decode("utf-8")
    except Exception as e:
        logger.error("vision_fallback_read_failed", error=str(e))
        return None

    settings = get_settings()
    base_url = (
        os.environ.get("OCR_ROUTER_AI_BASE_URL")
        or settings.router_ai_base_url
        or "https://routerai.ru/api/v1"
    )
    api_key = os.environ.get("OCR_ROUTER_AI_API_KEY") or settings.router_ai_api_key
    if not api_key:
        logger.error("vision_fallback_no_api_key")
        return None

    try:
        import httpx
        from openai import AsyncOpenAI

        http_client = trace_http.instrument(httpx.AsyncClient(timeout=120.0), "agent", asynchronous=True)
        client = AsyncOpenAI(
            base_url=base_url, api_key=api_key, http_client=http_client
        )
        try:
            resp = await client.chat.completions.create(
                model=model,
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "image_url",
                                "image_url": {
                                    "url": f"data:application/pdf;base64,{pdf_b64}"
                                },
                            },
                            {
                                "type": "text",
                                "text": get_vision_fallback_prompt(),
                            },
                        ],
                    }
                ],
                max_tokens=32768,
                temperature=0.0,
                reasoning_effort="low",
            )
            corrected = resp.choices[0].message.content
            if corrected and corrected.strip():
                logger.info("vision_fallback_succeeded", text_length=len(corrected))
                return corrected.strip()
            logger.warning("vision_fallback_empty_response")
            return None
        finally:
            await http_client.aclose()
    except Exception as e:
        logger.error("vision_fallback_api_failed", error=str(e))
        return None


class DynamicModel(Model):
    """Proxy Model that delegates to whichever real Model is set in _active_model ContextVar."""

    async def agent_model(
        self,
        *,
        function_tools: list[Any],
        allow_text_result: bool,
        result_tools: list[Any],
    ) -> AgentModel:
        real_model = _active_model.get()
        return await real_model.agent_model(
            function_tools=function_tools,
            allow_text_result=allow_text_result,
            result_tools=result_tools,
        )

    def name(self) -> str:
        real_model = _active_model.get()
        return real_model.name()


model = DynamicModel()

# Agents definitions
from ocr_platform.observability.langfuse_prompts import (
    get_extraction_system_prompt,
    get_company_name_extraction_prompt,
    get_company_comparison_prompt,
    get_vision_fallback_prompt,
    get_field_instruction,
)

SYSTEM_PROMPT = get_extraction_system_prompt()

from pydantic_ai.settings import ModelSettings

default_settings = ModelSettings(temperature=0.5, timeout=180.0)

agent_generic = Agent(
    model,
    deps_type=str,
    result_type=GenericFieldResult,
    retries=3,
    system_prompt=SYSTEM_PROMPT,
    model_settings=default_settings,
)

agent_early_report_required = Agent(
    model,
    deps_type=str,
    result_type=EarlyReportRequiredResult,
    retries=3,
    system_prompt=SYSTEM_PROMPT,
    model_settings=default_settings,
)

agent_court_additional = Agent(
    model,
    deps_type=str,
    result_type=CourtAdditionalLLMResult,
    retries=3,
    system_prompt=SYSTEM_PROMPT,
    model_settings=default_settings,
)

agent_generic_with_tools = Agent(
    model,
    deps_type=str,
    result_type=GenericFieldResult,
    retries=3,
    system_prompt=SYSTEM_PROMPT,
    model_settings=default_settings,
)
agent_generic_with_tools.tool(search_creditor_inn)
agent_generic_with_tools.tool(search_creditor_name)

agent_creditor = Agent(
    model,
    deps_type=str,
    result_type=CreditorResult,
    retries=3,
    system_prompt=SYSTEM_PROMPT,
    model_settings=default_settings,
)
agent_creditor.tool(search_creditor_inn)
agent_creditor.tool(search_creditor_name)

agent_creditor_inn = Agent(
    model,
    deps_type=str,
    result_type=CreditorInnResult,
    retries=3,
    system_prompt=SYSTEM_PROMPT,
    model_settings=default_settings,
)
agent_creditor_inn.tool(search_creditor_inn)
agent_creditor_inn.tool(search_creditor_name)

agent_claims_amount = Agent(
    model,
    deps_type=str,
    result_type=ClaimsAmountResult,
    retries=3,
    system_prompt=SYSTEM_PROMPT,
    model_settings=default_settings,
)

agent_grounds = Agent(
    model,
    deps_type=str,
    result_type=GroundsResult,
    retries=3,
    system_prompt=SYSTEM_PROMPT,
    model_settings=default_settings,
)

agent_tax_creditor = Agent(
    model,
    deps_type=str,
    result_type=TaxCreditorHeaderResult,
    retries=3,
    system_prompt=SYSTEM_PROMPT,
    model_settings=default_settings,
)

agent_rtk_combined = Agent(
    model,
    deps_type=str,
    result_type=RtkCombinedResult,
    retries=3,
    system_prompt=SYSTEM_PROMPT,
    model_settings=default_settings,
)

agent_rtk_tax_combined = Agent(
    model,
    deps_type=str,
    result_type=RtkTaxCombinedResult,
    retries=3,
    system_prompt=SYSTEM_PROMPT,
    model_settings=default_settings,
)

agent_court_decision_combined = Agent(
    model,
    deps_type=str,
    result_type=CourtDecisionResult,
    retries=3,
    system_prompt=SYSTEM_PROMPT,
    model_settings=default_settings,
)

agent_passport_main_combined = Agent(
    model,
    deps_type=str,
    result_type=PassportMainResult,
    retries=3,
    system_prompt=SYSTEM_PROMPT,
    model_settings=default_settings,
)

agent_passport_registration_combined = Agent(
    model,
    deps_type=str,
    result_type=PassportRegistrationResult,
    retries=3,
    system_prompt=SYSTEM_PROMPT,
    model_settings=default_settings,
)

agent_rtk2_combined = Agent(
    model,
    deps_type=str,
    result_type=Rtk2Result,
    retries=3,
    system_prompt=SYSTEM_PROMPT,
    model_settings=default_settings,
)

agent_rtk3_combined = Agent(
    model,
    deps_type=str,
    result_type=Rtk3Result,
    retries=3,
    system_prompt=SYSTEM_PROMPT,
    model_settings=default_settings,
)

agent_rtk3_claims = Agent(
    model,
    deps_type=str,
    result_type=Rtk3ClaimsResult,
    retries=3,
    system_prompt=SYSTEM_PROMPT,
    model_settings=default_settings,
)

# agent_rtk2_combined intentionally has no tools -- Opredelenie docs do not require web search
# Attach tools to combined agents
agent_rtk_combined.tool(search_creditor_inn)
agent_rtk_combined.tool(search_creditor_name)

agent_rtk_tax_combined.tool(search_creditor_inn)
agent_rtk_tax_combined.tool(search_creditor_name)

agent_court_decision_combined.tool(search_creditor_inn)
agent_court_decision_combined.tool(search_creditor_name)

agent_passport_registration_combined.tool(search_postal_index_by_address)


# Compatibility aliases for legacy tests/code
extraction_agent = agent_generic
extraction_agent_with_tools = agent_generic_with_tools


# Вспомогательные модели и агенты для верификации кредитора
class CompanyNameResult(BaseModel):
    company_name: str | None = Field(
        description="Official company or organization name found in internet search results, or null"
    )
    reasoning: str | None = Field(
        description="Brief explanation of which search result evidence supports company_name"
    )


class CompanyComparisonResult(BaseModel):
    is_same: bool
    difference_type: Literal["exact", "minor", "critical"]
    reasoning: str


company_name_extraction_agent = Agent(
    model,
    result_type=CompanyNameResult,
    system_prompt=get_company_name_extraction_prompt(),
    model_settings=default_settings,
)

company_comparison_agent = Agent(
    model,
    result_type=CompanyComparisonResult,
    system_prompt=get_company_comparison_prompt(),
    model_settings=default_settings,
)


async def extract_company_name_from_search(inn: str, search_text: str) -> str | None:
    prompt = f"Official INN: {inn}\n\nSearch Results:\n{search_text}"
    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        try:
            result = await company_name_extraction_agent.run(prompt)
            return result.data.company_name
        except UsageLimitExceeded:
            raise
        except Exception as e:
            logger.warning(f"LLM company name extraction attempt {attempt} failed: {e}")
            if attempt == max_attempts:
                return None
            if attempt == 2:
                logger.info("Pausing for 15 seconds after the second failed attempt...")
                await asyncio.sleep(15)
    return None


async def compare_company_names(
    llm_name: str, web_name: str
) -> CompanyComparisonResult:
    prompt = f"Name Extracted from OCR: {llm_name}\nName Found in Registry by INN: {web_name}"
    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        try:
            result = await company_comparison_agent.run(prompt)
            return result.data
        except UsageLimitExceeded:
            raise
        except Exception as e:
            logger.warning(f"LLM company comparison attempt {attempt} failed: {e}")
            if attempt == max_attempts:
                return CompanyComparisonResult(
                    is_same=False,
                    difference_type="critical",
                    reasoning=f"Comparison failed with exception: {e}",
                )
            if attempt == 2:
                logger.info("Pausing for 15 seconds after the second failed attempt...")
                await asyncio.sleep(15)
    return CompanyComparisonResult(
        is_same=False,
        difference_type="critical",
        reasoning="Failed to compare due to unknown errors.",
    )


@_observe(as_type="generation", capture_input=False, capture_output=False)
async def run_agent_extraction(
    text: str,
    fields_config: Dict[str, Any],
    profile_id: str | None = None,
    profile_config: dict | None = None,
    storage_path: str | None = None,
    _vision_fallback_used: bool = False,
) -> Dict[str, dict]:
    # Resolve and activate the LLM model based on profile config
    if profile_id == "rtk3" and (profile_config or {}).get("extraction_mode") == "regex_jev":
        from ocr_platform.services.rtk3_regex_jev import extract_fields

        return await extract_fields(text, {**profile_config, "fields": fields_config})
    if profile_id == "rtk3" and (profile_config or {}).get("extraction_mode") == "evidence_components":
        from ocr_platform.services.rtk3_evidence import extract_rtk3

        return await extract_rtk3(text, profile_config)
    resolved_model = resolve_llm_model(profile_config)
    timeline.event("agent_model", private={"model": resolved_model.name()})
    token = _active_model.set(resolved_model)

    llm_cfg = (
        profile_config.get("models", {}).get("llm_extraction", {})
        if profile_config
        else {}
    )
    temp = float(llm_cfg.get("temperature", 0.5))
    temp_token = _active_temperature.set(temp)
    max_tokens = llm_cfg.get("max_tokens")
    max_tokens_token = _active_max_tokens.set(
        int(max_tokens) if max_tokens is not None else None
    )
    logger.info(f"Set active temperature={temp} from profile config")

    try:
        result = await _run_agent_extraction_impl(
            text, fields_config, profile_id, profile_config, storage_path, _vision_fallback_used
        )
        timeline.snapshot("agent_initial", result)
        if llm_cfg.get("provider") == "router_ai" and not _vision_fallback_used:
            for retry in range(1, MAX_EMPTY_FIELD_RETRIES + 1):
                pending = {name for name, cfg in fields_config.items()
                           if name in required_names(fields_config) and name != "post_index" and cfg.get("extraction_method", "llm") in {
                               "llm", "llm_with_tools", "llm_claims_amount"}
                           and empty_value(result.get(name, {}).get("value"))}
                if not pending:
                    break
                logger.info("agent_empty_fields_retry", profile_id=profile_id, retry=retry,
                            requested_fields=sorted(pending))
                subset = {name: cfg for name, cfg in fields_config.items() if name in pending}
                retained = {name: info for name, info in result.items() if name not in pending}
                for name in pending:
                    if name in result:
                        result[name]["empty_field_retries"] = retry
                try:
                    candidate = await _run_agent_extraction_impl(
                        result.get("_raw_text") or text, subset, profile_id, profile_config,
                        storage_path, True, retained_fields=retained,
                    )
                except UsageLimitExceeded:
                    raise
                except Exception as exc:
                    logger.warning("agent_empty_fields_retry_failed", profile_id=profile_id,
                                   retry=retry, error=type(exc).__name__)
                    continue
                for name in merge_missing(result, candidate, pending):
                    result[name]["empty_field_retries"] = retry
        if profile_id == "rtk2":
            from ocr_platform.services.rtk2_postprocessing import guard_rtk2_results

            timeline.snapshot("before_rtk2_guard", result)
            return guard_rtk2_results(result.get("_raw_text") or text, result)
        return result
    finally:
        _active_model.reset(token)
        _active_temperature.reset(temp_token)
        _active_max_tokens.reset(max_tokens_token)


async def _run_agent_extraction_impl(
    text: str,
    fields_config: Dict[str, Any],
    profile_id: str | None = None,
    profile_config: dict | None = None,
    storage_path: str | None = None,
    _vision_fallback_used: bool = False,
    retained_fields: dict | None = None,
) -> Dict[str, dict]:
    results = deepcopy(retained_fields or {})

    _vision_model = (
        profile_config.get("models", {}).get("ocr", {}).get("model", "google/gemini-2.5-flash-lite")
        if profile_config
        else "google/gemini-2.5-flash-lite"
    )

    is_tax_document = False
    if profile_id == "rtk":
        header_text = text[:2000]
        tax_pattern = r"(МИНФИН РОССИИ ФЕДЕРАЛЬНАЯ НАЛОГОВАЯ СЛУЖБА|МЕЖРАЙОННАЯ ИНСПЕКЦИЯ|ФЕДЕРАЛЬНОЙ НАЛОГОВОЙ СЛУЖБЫ)"
        if re.search(tax_pattern, header_text, re.IGNORECASE):
            is_tax_document = True

    ordered_fields = list(fields_config.keys())
    if is_tax_document:
        if "creditor" in ordered_fields and "creditor_inn" in ordered_fields:
            ordered_fields.remove("creditor")
            ordered_fields.insert(0, "creditor")
    else:
        # Упорядочиваем поля, чтобы creditor_inn обрабатывался раньше creditor
        if "creditor_inn" in ordered_fields and "creditor" in ordered_fields:
            ordered_fields.remove("creditor_inn")
            ordered_fields.insert(0, "creditor_inn")

    if profile_id == "rtk" and not is_tax_document:
        combined_fields = ["creditor_inn", "claims_amount", "grounds"]
        if all(f in fields_config for f in combined_fields):
            logger.info(
                "Executing combined RTK extraction for creditor_inn, claims_amount, grounds."
            )
            combined_prompt_parts = []
            for f in combined_fields:
                f_instruction = get_field_instruction(
                    profile_id,
                    f,
                    default=fields_config[f].get("prompt_instruction", ""),
                )
                combined_prompt_parts.append(f"--- FIELD: {f} ---\n{f_instruction}")
            combined_instructions = "\n\n".join(combined_prompt_parts)
            combined_prompt = (
                f"Instruction: You are extracting multiple fields at once. Here are the specific instructions for each field:\n\n"
                f"{combined_instructions}\n\n"
                f"Document Text:\n{text[:10000]}"
            )

            max_attempts = 3 if required_names(fields_config) else 1
            combined_data = None
            for attempt in range(1, max_attempts + 1):
                try:
                    result = await agent_rtk_combined.run(
                        combined_prompt,
                        deps=text,
                        model_settings=_active_model_settings(),
                    )
                    combined_data = result.data
                    break
                except UsageLimitExceeded:
                    raise
                except Exception as e:
                    logger.warning(
                        f"Combined RTK extraction attempt {attempt} failed: {e}"
                    )
                    if attempt == max_attempts:
                        logger.error(
                            "Combined RTK extraction completely failed. Falling back to individual extraction."
                        )
                    elif attempt == 2:
                        await asyncio.sleep(15)

            if combined_data:
                # 1. Store creditor_inn
                inn_val = None
                if combined_data.creditor_inn:
                    inn_match = re.search(r"\d{10,12}", str(combined_data.creditor_inn))
                    inn_val = (
                        inn_match.group(0) if inn_match else combined_data.creditor_inn
                    )
                results["creditor_inn"] = {
                    "value": inn_val,
                    "confidence": combined_data.creditor_inn_confidence,
                    "reasoning": combined_data.creditor_inn_reasoning,
                    "source": "rtk_combined",
                }

                # 2. Store claims_amount
                amt_val = None
                if (
                    combined_data.commitments_count is not None
                    and isinstance(combined_data.amounts, list)
                    and len(combined_data.amounts) > 0
                ):
                    total = sum(combined_data.amounts)
                    amt_val = f"{total:.2f}" if total > 0 else None
                results["claims_amount"] = {
                    "value": amt_val,
                    "confidence": combined_data.claims_amount_confidence,
                    "reasoning": combined_data.claims_amount_reasoning,
                    "source": "rtk_combined",
                }

                if not _vision_fallback_used and combined_data.has_text_distortions and storage_path:
                    logger.info("vision_fallback_triggered", storage_path=storage_path)
                    corrected_text = await _correct_text_via_vision(storage_path, model=_vision_model)
                    if corrected_text:
                        fallback_fields = await run_agent_extraction(
                            corrected_text, fields_config, profile_id, profile_config,
                            _vision_fallback_used=True,
                        )
                        if fallback_fields:
                            fallback_fields["_raw_text"] = corrected_text
                            return fallback_fields
                grounds_val = None
                grounds_conf = combined_data.grounds_confidence
                grounds_reason = combined_data.grounds_reasoning

                grounds_def = fields_config["grounds"]
                grounds_instruction = grounds_def.get("prompt_instruction", "")
                parsed_grounds = re.findall(r'-\s*"([^"]+)"', grounds_instruction)
                VALID_GROUNDS = (
                    parsed_grounds
                    if parsed_grounds
                    else [
                        "договор на предоставление коммунальных услуг",
                        "кредитный договор",
                        "соглашение о кредитовании",
                        "договор потребительского микрозайма",
                        "договор потребительского займа",
                        "договор банковского счета",
                        "договор энергоснабжения",
                        "договор займа",
                        "налоговая задолженность",
                        "исполнительный лист",
                        "исполнительный документ",
                        "судебный приказ",
                        "судебный акт",
                        "административное правонарушение",
                    ]
                )

                clean_val_str = "null"
                if combined_data.grounds:
                    clean_val_str = (
                        str(combined_data.grounds).strip().lower().strip("'.\",")
                    )

                if clean_val_str not in ("null", "none", ""):
                    matched_ground = None
                    for vg in VALID_GROUNDS:
                        if re.search(
                            r"\b" + re.escape(vg.lower()) + r"(?:$|\b)",
                            clean_val_str,
                            re.IGNORECASE | re.UNICODE,
                        ):
                            matched_ground = vg
                            break

                    if matched_ground:
                        grounds_val = matched_ground
                    else:
                        logger.warning(
                            f"Grounds validation failed for combined result '{clean_val_str}'. Launching retry loop with agent_grounds."
                        )
                        current_prompt = (
                            f"Instruction: {grounds_instruction}\n\nDocument Text:\n{text[:10000]}\n\n"
                            f"CRITICAL WARNING: В предыдущей попытке было получено значение '{clean_val_str}', которое НЕ ЯВЛЯЕТСЯ точным совпадением.\n"
                            f"Твой ответ должен СТРОГО соответствовать одному из этих значений: {', '.join(VALID_GROUNDS)}.\n"
                            f"Если в тексте нет ничего похожего, верни null. Не придумывай свои варианты!"
                        )
                        for attempt in range(1, 3):
                            try:
                                grounds_result = await agent_grounds.run(
                                    current_prompt,
                                    deps=text,
                                    model_settings=_active_model_settings(),
                                )
                                g_data = grounds_result.data
                                g_clean = "null"
                                if g_data.grounds:
                                    g_clean = (
                                        str(g_data.grounds)
                                        .strip()
                                        .lower()
                                        .strip("'.\",")
                                    )
                                if g_clean in ("null", "none", ""):
                                    grounds_val = None
                                    grounds_conf = g_data.confidence
                                    grounds_reason = g_data.reasoning
                                    break
                                g_match = None
                                for vg in VALID_GROUNDS:
                                    if re.search(
                                        r"\b" + re.escape(vg.lower()) + r"(?:$|\b)",
                                        g_clean,
                                        re.IGNORECASE | re.UNICODE,
                                    ):
                                        g_match = vg
                                        break
                                if g_match:
                                    grounds_val = g_match
                                    grounds_conf = g_data.confidence
                                    grounds_reason = g_data.reasoning
                                    break
                                else:
                                    current_prompt = (
                                        f"Instruction: {grounds_instruction}\n\nDocument Text:\n{text[:10000]}\n\n"
                                        f"CRITICAL WARNING: В предыдущей попытке ты вернул значение '{g_clean}', которое НЕ ЯВЛЯЕТСЯ точным совпадением.\n"
                                        f"Твой ответ должен СТРОГО соответствовать одному из этих значений: {', '.join(VALID_GROUNDS)}.\n"
                                        f"Если в тексте нет ничего похожего, верни null. Не придумывай свои варианты!"
                                    )
                            except UsageLimitExceeded:
                                raise
                            except Exception as e:
                                logger.warning(
                                    f"Grounds retry attempt {attempt} failed: {e}"
                                )

                results["grounds"] = {
                    "value": grounds_val,
                    "confidence": grounds_conf,
                    "reasoning": grounds_reason,
                    "source": "rtk_combined",
                }

    if profile_id == "rtk" and is_tax_document:
        tax_combined_fields = ["creditor", "creditor_inn", "claims_amount", "grounds"]
        if all(f in fields_config for f in tax_combined_fields):
            logger.info(
                "Executing combined tax extraction for creditor, creditor_inn, claims_amount, grounds."
            )
            combined_prompt_parts = []
            for f in tax_combined_fields:
                f_instruction = get_field_instruction(
                    profile_id or "rtk",
                    f,
                    default=fields_config[f].get("prompt_instruction", ""),
                )
                combined_prompt_parts.append(f"--- FIELD: {f} ---\n{f_instruction}")
            combined_instructions = "\n\n".join(combined_prompt_parts)
            combined_prompt = (
                f"Instruction: You are extracting multiple fields at once from a tax document. "
                f"Here are the specific instructions for each field:\n\n"
                f"{combined_instructions}\n\n"
                f"Document Text:\n{text[:10000]}"
            )

            max_attempts = 3 if required_names(fields_config) else 1
            combined_data = None
            for attempt in range(1, max_attempts + 1):
                try:
                    result = await agent_rtk_tax_combined.run(
                        combined_prompt,
                        deps=text,
                        model_settings=_active_model_settings(),
                    )
                    combined_data = result.data
                    break

                except UsageLimitExceeded:
                    raise
                except Exception as e:
                    logger.warning(
                        f"Combined tax extraction attempt {attempt} failed: {e}"
                    )
                    if attempt == max_attempts:
                        logger.error(
                            "Combined tax extraction completely failed. Falling back to individual extraction."
                        )
                    elif attempt == 2:
                        await asyncio.sleep(15)

            if combined_data:
                results["creditor"] = {
                    "value": combined_data.creditor_header,
                    "confidence": combined_data.creditor_header_confidence,
                    "reasoning": combined_data.creditor_header_reasoning,
                    "source": "rtk_tax_combined",
                }
                inn_val = None
                if combined_data.creditor_inn:
                    inn_match = re.search(r"\d{10,12}", str(combined_data.creditor_inn))
                    inn_val = (
                        inn_match.group(0) if inn_match else combined_data.creditor_inn
                    )
                results["creditor_inn"] = {
                    "value": inn_val,
                    "confidence": combined_data.creditor_inn_confidence,
                    "reasoning": combined_data.creditor_inn_reasoning,
                    "source": "rtk_tax_combined",
                }
                amt_val = None
                if (
                    combined_data.commitments_count is not None
                    and isinstance(combined_data.amounts, list)
                    and len(combined_data.amounts) > 0
                ):
                    total = sum(combined_data.amounts)
                    amt_val = f"{total:.2f}" if total > 0 else None
                results["claims_amount"] = {
                    "value": amt_val,
                    "confidence": combined_data.claims_amount_confidence,
                    "reasoning": combined_data.claims_amount_reasoning,
                    "source": "rtk_tax_combined",
                }
                results["grounds"] = {
                    "value": combined_data.grounds,
                    "confidence": combined_data.grounds_confidence,
                    "reasoning": combined_data.grounds_reasoning,
                    "source": "rtk_tax_combined",
                }

                if not _vision_fallback_used and combined_data.has_text_distortions and storage_path:
                    logger.info(
                        "vision_fallback_triggered_tax", storage_path=storage_path
                    )
                    corrected_text = await _correct_text_via_vision(storage_path, model=_vision_model)
                    if corrected_text:
                        fallback_fields = await run_agent_extraction(
                            corrected_text, fields_config, profile_id, profile_config,
                            _vision_fallback_used=True,
                        )
                        if fallback_fields:
                            fallback_fields["_raw_text"] = corrected_text
                            return fallback_fields

    if profile_id == "court_decision_ru":
        llm_fields = [
            "debtor_full_name",
            "debtor_gender",
            "debtor_birth_place",
            "debtor_snils",
            "debtor_registration_address",
            "debtor_inn",
            "judge_full_name",
            "financial_manager_full_name",
            "court_name",
            "procedure_type",
            "document_basis",
            "decision_date",
            "resolutive_part_date",
        ]
        present_fields = [f for f in llm_fields if f in fields_config]
        if present_fields:
            logger.info(
                f"Executing combined court_decision extraction for {len(present_fields)} fields: {present_fields}"
            )
            combined_prompt_parts = []
            for f in present_fields:
                f_instruction = get_field_instruction(
                    profile_id or "court_decision_ru",
                    f,
                    default=fields_config[f].get("prompt_instruction", ""),
                )
                combined_prompt_parts.append(f"--- FIELD: {f} ---\n{f_instruction}")
            combined_instructions = "\n\n".join(combined_prompt_parts)
            combined_prompt = (
                f"Instruction: You are extracting multiple fields at once from a court decision document. "
                f"Here are the specific instructions for each field:\n\n"
                f"{combined_instructions}\n\n"
                f"Document Text:\n{text}"
            )

            max_attempts = 3 if required_names(fields_config) else 1
            combined_data = None
            for attempt in range(1, max_attempts + 1):
                try:
                    result = await agent_court_decision_combined.run(
                        combined_prompt,
                        deps=text,
                        model_settings=_active_model_settings(),
                    )
                    combined_data = result.data
                    break
                except UsageLimitExceeded:
                    raise
                except Exception as e:
                    logger.warning(
                        f"Combined court_decision extraction attempt {attempt} failed: {e}"
                    )
                    if attempt == max_attempts:
                        logger.error(
                            "Combined court_decision extraction completely failed. Falling back to individual extraction."
                        )
                    elif attempt == 2:
                        await asyncio.sleep(15)

            if combined_data:
                field_mapping = {
                    "debtor_gender": (
                        "debtor_gender",
                        "debtor_gender_confidence",
                        "debtor_gender_reasoning",
                    ),
                    "debtor_birth_place": (
                        "debtor_birth_place",
                        "debtor_birth_place_confidence",
                        "debtor_birth_place_reasoning",
                    ),
                    "debtor_snils": (
                        "debtor_snils",
                        "debtor_snils_confidence",
                        "debtor_snils_reasoning",
                    ),
                    "debtor_registration_address": (
                        "debtor_registration_address",
                        "debtor_registration_address_confidence",
                        "debtor_registration_address_reasoning",
                    ),
                    "debtor_inn": (
                        "debtor_inn",
                        "debtor_inn_confidence",
                        "debtor_inn_reasoning",
                    ),
                    "judge_full_name": (
                        "judge_full_name",
                        "judge_full_name_confidence",
                        "judge_full_name_reasoning",
                    ),
                    "financial_manager_full_name": (
                        "financial_manager_full_name",
                        "financial_manager_full_name_confidence",
                        "financial_manager_full_name_reasoning",
                    ),
                    "court_name": (
                        "court_name",
                        "court_name_confidence",
                        "court_name_reasoning",
                    ),
                    "procedure_type": (
                        "procedure_type",
                        "procedure_type_confidence",
                        "procedure_type_reasoning",
                    ),
                    "document_basis": (
                        "document_basis",
                        "document_basis_confidence",
                        "document_basis_reasoning",
                    ),
                    "decision_date": (
                        "decision_date",
                        "decision_date_confidence",
                        "decision_date_reasoning",
                    ),
                    "resolutive_part_date": (
                        "resolutive_part_date",
                        "resolutive_part_date_confidence",
                        "resolutive_part_date_reasoning",
                    ),
                }
                for field_name in present_fields:
                    if field_name == "debtor_full_name":
                        val = {
                            "debtor_last_name": getattr(
                                combined_data, "debtor_last_name", None
                            ),
                            "debtor_first_name": getattr(
                                combined_data, "debtor_first_name", None
                            ),
                            "debtor_patronymic": getattr(
                                combined_data, "debtor_patronymic", None
                            ),
                        }
                        if not val["debtor_last_name"] and not val["debtor_first_name"]:
                            val = None
                        conf = getattr(combined_data, "debtor_name_confidence", 0.0)
                        reason = getattr(combined_data, "debtor_name_reasoning", "")
                    else:
                        val_attr, conf_attr, reason_attr = field_mapping[field_name]
                        val = getattr(combined_data, val_attr, None)
                        conf = getattr(combined_data, conf_attr, 0.0)
                        reason = getattr(combined_data, reason_attr, "")
                    if field_name == "debtor_inn" and val:
                        inn_match = re.search(r"\d{10,12}", str(val))
                        val = inn_match.group(0) if inn_match else val
                    results[field_name] = {
                        "value": val,
                        "confidence": conf,
                        "reasoning": reason,
                        "source": "court_decision_combined",
                    }

                if not _vision_fallback_used and combined_data.has_text_distortions and storage_path:
                    logger.info(
                        "vision_fallback_triggered_court", storage_path=storage_path
                    )
                    corrected_text = await _correct_text_via_vision(storage_path, model=_vision_model)
                    if corrected_text:
                        fallback_fields = await run_agent_extraction(
                            corrected_text, fields_config, profile_id, profile_config,
                            _vision_fallback_used=True,
                        )
                        if fallback_fields:
                            fallback_fields["_raw_text"] = corrected_text
                            return fallback_fields

    if profile_id == "rtk2":
        rtk2_llm_fields = [
            "decision_date",
            "creditor_name",
            "creditor_application_date",
            "debtor_full_name",
            "procedure_type",
            "financial_manager_full_name",
            "hearing_date",
            "review_required",
        ]
        present_rtk2_fields = [f for f in rtk2_llm_fields if f in fields_config]
        if present_rtk2_fields:
            logger.info(
                f"Executing combined rtk2 extraction for {len(present_rtk2_fields)} fields: {present_rtk2_fields}"
            )
            combined_prompt_parts = []
            for f in present_rtk2_fields:
                f_instruction = get_field_instruction(
                    profile_id or "rtk2",
                    f,
                    default=fields_config[f].get("prompt_instruction", ""),
                )
                combined_prompt_parts.append(f"--- FIELD: {f} ---\n{f_instruction}")
            combined_instructions = "\n\n".join(combined_prompt_parts)
            combined_prompt = (
                f"Instruction: You are extracting multiple fields at once from a Russian court ruling document (Определение) "
                f"related to personal bankruptcy proceedings. "
                f"Here are the specific instructions for each field:\n\n"
                f"{combined_instructions}\n\n"
                f"Document Text:\n{text}"
            )

            from ocr_platform.services.rtk2_contract import CONTRACT_INSTRUCTION

            combined_prompt += "\n\n" + CONTRACT_INSTRUCTION

            max_attempts = 3 if required_names(fields_config) else 1
            combined_rtk2_data = None
            for attempt in range(1, max_attempts + 1):
                try:
                    result = await agent_rtk2_combined.run(
                        combined_prompt,
                        deps=text,
                        model_settings=_active_model_settings(),
                    )
                    combined_rtk2_data = result.data
                    break
                except UsageLimitExceeded:
                    raise
                except Exception as e:
                    logger.warning(
                        f"Combined rtk2 extraction attempt {attempt} failed: {e}"
                    )
                    if attempt == max_attempts:
                        logger.error(
                            "Combined rtk2 extraction completely failed. Falling back to individual extraction."
                        )
                    elif attempt == 2:
                        await asyncio.sleep(15)

            if combined_rtk2_data:
                rtk2_field_mapping = {
                    "decision_date": (
                        "decision_date", "decision_date_confidence", "decision_date_reasoning"
                    ),
                    "creditor_name": (
                        "creditor_name", "creditor_name_confidence", "creditor_name_reasoning"
                    ),
                    "creditor_application_date": (
                        "creditor_application_date", "creditor_application_date_confidence", "creditor_application_date_reasoning"
                    ),
                    "debtor_full_name": (
                        "debtor_full_name", "debtor_full_name_confidence", "debtor_full_name_reasoning"
                    ),
                    "procedure_type": (
                        "procedure_type", "procedure_type_confidence", "procedure_type_reasoning"
                    ),
                    "financial_manager_full_name": (
                        "financial_manager_full_name",
                        "financial_manager_full_name_confidence",
                        "financial_manager_full_name_reasoning",
                    ),
                    "hearing_date": (
                        "hearing_date", "hearing_date_confidence", "hearing_date_reasoning"
                    ),
                    "review_required": (
                        "review_required", "review_required_confidence", "review_required_reasoning"
                    ),
                }
                for field_name in present_rtk2_fields:
                    val_attr, conf_attr, reason_attr = rtk2_field_mapping[field_name]
                    val = getattr(combined_rtk2_data, val_attr, None)
                    conf = getattr(combined_rtk2_data, conf_attr, 0.0)
                    reason = getattr(combined_rtk2_data, reason_attr, "")
                    results[field_name] = {
                        "value": val,
                        "confidence": conf,
                        "reasoning": reason,
                        "source": "rtk2_combined",
                        "evidence_quote": getattr(combined_rtk2_data, f"{field_name}_quote", ""),
                    }

                if not _vision_fallback_used and combined_rtk2_data.has_text_distortions and storage_path:
                    logger.info(
                        "vision_fallback_triggered_rtk2", storage_path=storage_path
                    )
                    corrected_text = await _correct_text_via_vision(storage_path, model=_vision_model)
                    if corrected_text:
                        fallback_fields = await run_agent_extraction(
                            corrected_text, fields_config, profile_id, profile_config,
                            _vision_fallback_used=True,
                        )
                        if fallback_fields:
                            fallback_fields["_raw_text"] = corrected_text
                            return fallback_fields
    if profile_id == "rtk3":
        rtk3_llm_fields = [
            "inclusion_date",
            "creditor",
            "total_claimed_amount",
            "claims",
            "grounds",
            "secured_by_pledge",
        ]
        present_rtk3_fields = [f for f in rtk3_llm_fields if f in fields_config]
        if present_rtk3_fields:
            logger.info(
                f"Executing combined rtk3 extraction for {len(present_rtk3_fields)} fields: {present_rtk3_fields}"
            )
            combined_prompt_parts = []
            for f in present_rtk3_fields:
                f_instruction = get_field_instruction(
                    profile_id or "rtk3",
                    f,
                    default=fields_config[f].get("prompt_instruction", ""),
                )
                if f == "claims":
                    # Keep the additive contract even with an older Langfuse prompt.
                    f_instruction += "\n\n" + fields_config[f].get("claimed_amount_instruction", "")
                combined_prompt_parts.append(f"--- FIELD: {f} ---\n{f_instruction}")
            combined_instructions = "\n\n".join(combined_prompt_parts)
            combined_prompt = (
                f"Instruction: You are extracting multiple fields at once from a Russian court ruling document (Определение) "
                f"related to inclusion of a creditor into the register (Включение кредитора ЕФРСБ). "
                f"Here are the specific instructions for each field:\n\n"
                f"{combined_instructions}\n\n"
                f"Document Text:\n{text}"
            )

            max_attempts = 3 if required_names(fields_config) else 1
            combined_rtk3_data = None
            for attempt in range(1, max_attempts + 1):
                try:
                    result = await agent_rtk3_combined.run(
                        combined_prompt,
                        deps=text,
                        model_settings=_active_model_settings(),
                    )
                    combined_rtk3_data = result.data
                    break
                except UsageLimitExceeded:
                    raise
                except Exception as e:
                    logger.warning(
                        f"Combined rtk3 extraction attempt {attempt} failed: {e}"
                    )
                    if attempt == max_attempts:
                        logger.error(
                            "Combined rtk3 extraction completely failed. Falling back to individual extraction."
                        )
                    elif attempt == 2:
                        await asyncio.sleep(15)

            if combined_rtk3_data:
                rtk3_field_mapping = {
                    "inclusion_date": (
                        "inclusion_date", "inclusion_date_confidence", "inclusion_date_reasoning"
                    ),
                    "creditor": (
                        "creditor", "creditor_confidence", "creditor_reasoning"
                    ),
                    "total_claimed_amount": (
                        "total_claimed_amount", "total_claimed_amount_confidence", "total_claimed_amount_reasoning"
                    ),
                    "claims": (
                        "claims", "claims_confidence", "claims_reasoning"
                    ),
                    "grounds": (
                        "grounds", "grounds_confidence", "grounds_reasoning"
                    ),
                    "secured_by_pledge": (
                        "secured_by_pledge", "secured_by_pledge_confidence", "secured_by_pledge_reasoning"
                    ),
                }
                for field_name in present_rtk3_fields:
                    val_attr, conf_attr, reason_attr = rtk3_field_mapping[field_name]
                    val = getattr(combined_rtk3_data, val_attr, None)

                    if field_name == "claims" and val is not None:
                        val = [claim.model_dump() for claim in val]

                    conf = getattr(combined_rtk3_data, conf_attr, 0.0)
                    reason = getattr(combined_rtk3_data, reason_attr, "")
                    results[field_name] = {
                        "value": val,
                        "confidence": conf,
                        "reasoning": reason,
                        "source": "rtk3_combined",
                    }

                if not _vision_fallback_used and combined_rtk3_data.has_text_distortions and storage_path:
                    logger.info(
                        "vision_fallback_triggered_rtk3", storage_path=storage_path
                    )
                    corrected_text = await _correct_text_via_vision(storage_path, model=_vision_model)
                    if corrected_text:
                        fallback_fields = await run_agent_extraction(
                            corrected_text, fields_config, profile_id, profile_config,
                            _vision_fallback_used=True,
                        )
                        if fallback_fields:
                            fallback_fields["_raw_text"] = corrected_text
                            return fallback_fields
    if profile_id == "passport_main":
        passport_main_fields = [
            "passport_series",
            "passport_number",
            "last_name",
            "first_name",
            "patronymic",
            "gender",
            "birth_date",
            "birth_place",
            "issue_date",
            "department_code",
            "issued_by",
        ]
        present_fields = [f for f in passport_main_fields if f in fields_config]
        if present_fields:
            logger.info(
                f"Executing combined passport_main extraction for {len(present_fields)} fields: {present_fields}"
            )
            combined_prompt_parts = []
            for f in present_fields:
                f_instruction = get_field_instruction(
                    profile_id or "passport_main",
                    f,
                    default=fields_config[f].get("prompt_instruction", ""),
                )
                combined_prompt_parts.append(f"--- FIELD: {f} ---\n{f_instruction}")
            combined_instructions = "\n\n".join(combined_prompt_parts)
            combined_prompt = (
                f"Instruction: You are extracting multiple fields from the MAIN PAGE (разворот) of a Russian passport. "
                f"This page contains personal data: passport_series, passport_number, last_name, first_name, patronymic, "
                f"gender, birth_date, birth_place, issue_date, department_code, issued_by. "
                f"Extract all requested fields. Fields not found should be null.\n\n"
                f"Here are the specific instructions for each field:\n\n"
                f"{combined_instructions}\n\n"
                f"Document Text:\n{text}"
            )

            max_attempts = 3 if required_names(fields_config) else 1
            combined_data = None
            for attempt in range(1, max_attempts + 1):
                try:
                    result = await agent_passport_main_combined.run(
                        combined_prompt,
                        deps=text,
                        model_settings=_active_model_settings(),
                    )
                    combined_data = result.data
                    break
                except UsageLimitExceeded:
                    raise
                except Exception as e:
                    logger.warning(
                        f"Combined passport_main extraction attempt {attempt} failed: {e}"
                    )
                    if attempt == max_attempts:
                        logger.error(
                            "Combined passport_main extraction completely failed. Falling back to individual extraction."
                        )
                    elif attempt == 2:
                        await asyncio.sleep(15)

            if combined_data:
                field_mapping = {
                    "passport_series": ("passport_series", "passport_series_confidence", "passport_series_reasoning"),
                    "passport_number": ("passport_number", "passport_number_confidence", "passport_number_reasoning"),
                    "last_name": ("last_name", "last_name_confidence", "last_name_reasoning"),
                    "first_name": ("first_name", "first_name_confidence", "first_name_reasoning"),
                    "patronymic": ("patronymic", "patronymic_confidence", "patronymic_reasoning"),
                    "gender": ("gender", "gender_confidence", "gender_reasoning"),
                    "birth_date": ("birth_date", "birth_date_confidence", "birth_date_reasoning"),
                    "birth_place": ("birth_place", "birth_place_confidence", "birth_place_reasoning"),
                    "issue_date": ("issue_date", "issue_date_confidence", "issue_date_reasoning"),
                    "department_code": ("department_code", "department_code_confidence", "department_code_reasoning"),
                    "issued_by": ("issued_by", "issued_by_confidence", "issued_by_reasoning"),
                }
                for field_name in present_fields:
                    val_attr, conf_attr, reason_attr = field_mapping[field_name]
                    val = getattr(combined_data, val_attr, None)
                    conf = getattr(combined_data, conf_attr, 0.0)
                    reason = getattr(combined_data, reason_attr, "")
                    results[field_name] = {
                        "value": val,
                        "confidence": conf,
                        "reasoning": reason,
                        "source": "passport_main_combined",
                    }

                if not _vision_fallback_used and combined_data.has_text_distortions and storage_path:
                    logger.info(
                        "vision_fallback_triggered_passport_main", storage_path=storage_path
                    )
                    corrected_text = await _correct_text_via_vision(storage_path, model=_vision_model)
                    if corrected_text:
                        fallback_fields = await run_agent_extraction(
                            corrected_text, fields_config, profile_id, profile_config,
                            _vision_fallback_used=True,
                        )
                        if fallback_fields:
                            fallback_fields["_raw_text"] = corrected_text
                            return fallback_fields

    if profile_id == "passport_registration":
        passport_reg_fields = [
            "passport_series",
            "passport_number",
            "registration_address",
        ]
        present_fields = [f for f in passport_reg_fields if f in fields_config]
        if present_fields:
            logger.info(
                f"Executing combined passport_registration extraction for {len(present_fields)} fields: {present_fields}"
            )
            combined_prompt_parts = []
            for f in present_fields:
                f_instruction = get_field_instruction(
                    profile_id or "passport_registration",
                    f,
                    default=fields_config[f].get("prompt_instruction", ""),
                )
                combined_prompt_parts.append(f"--- FIELD: {f} ---\n{f_instruction}")
            combined_instructions = "\n\n".join(combined_prompt_parts)
            combined_prompt = (
                f"Instruction: You are extracting fields from the REGISTRATION PAGE (страница прописки) of a Russian passport. "
                f"This page contains the registration address and possibly passport series/number. "
                f"Extract all requested fields. Fields not found should be null.\n\n"
                f"Here are the specific instructions for each field:\n\n"
                f"{combined_instructions}\n\n"
                f"Document Text:\n{text}"
            )

            max_attempts = 3 if required_names(fields_config) else 1
            combined_data = None
            for attempt in range(1, max_attempts + 1):
                try:
                    result = await agent_passport_registration_combined.run(
                        combined_prompt,
                        deps=text,
                        model_settings=_active_model_settings(),
                    )
                    combined_data = result.data
                    break
                except UsageLimitExceeded:
                    raise
                except Exception as e:
                    logger.warning(
                        f"Combined passport_registration extraction attempt {attempt} failed: {e}"
                    )
                    if attempt == max_attempts:
                        logger.error(
                            "Combined passport_registration extraction completely failed. Falling back to individual extraction."
                        )
                    elif attempt == 2:
                        await asyncio.sleep(15)

            if combined_data:
                field_mapping = {
                    "passport_series": ("passport_series", "passport_series_confidence", "passport_series_reasoning"),
                    "passport_number": ("passport_number", "passport_number_confidence", "passport_number_reasoning"),
                    "registration_address": ("registration_address", "registration_address_confidence", "registration_address_reasoning"),
                }
                for field_name in present_fields:
                    if field_name not in field_mapping:
                        continue
                    val_attr, conf_attr, reason_attr = field_mapping[field_name]
                    val = getattr(combined_data, val_attr, None)
                    conf = getattr(combined_data, conf_attr, 0.0)
                    reason = getattr(combined_data, reason_attr, "")
                    results[field_name] = {
                        "value": val,
                        "confidence": conf,
                        "reasoning": reason,
                        "source": "passport_registration_combined",
                    }

                if not _vision_fallback_used and combined_data.has_text_distortions and storage_path:
                    logger.info(
                        "vision_fallback_triggered_passport_registration", storage_path=storage_path
                    )
                    corrected_text = await _correct_text_via_vision(storage_path, model=_vision_model)
                    if corrected_text:
                        fallback_fields = await run_agent_extraction(
                            corrected_text, fields_config, profile_id, profile_config,
                            _vision_fallback_used=True,
                        )
                        if fallback_fields:
                            fallback_fields["_raw_text"] = corrected_text
                            return fallback_fields

    if profile_id == "court_decision_ru" and "procedure_duration_months" in fields_config:
        from ocr_platform.services.court_procedure_duration import procedure_duration_field
        from ocr_platform.observability.metrics import COURT_DURATION_REGEX_COUNT

        duration = procedure_duration_field(text)
        results["procedure_duration_months"] = duration
        status = "found" if duration["value"] is not None else "conflict" if duration.get("validation_issue") else "not_found"
        COURT_DURATION_REGEX_COUNT.labels(status=status).inc()
        logger.info("court_duration_regex_extracted", status=status, value=duration["value"],
                    confirmation_required=bool(duration.get("validation_issue")))

    if profile_id == "court_decision_ru" and any(f in fields_config for f in LLM_ADDITIONAL_FIELDS):
        from ocr_platform.services.court_procedure_duration import procedure_duration_field

        duration = results.get("procedure_duration_months") or procedure_duration_field(text)
        instructions = [JOINT_INSTRUCTION]
        for name in LLM_ADDITIONAL_FIELDS:
            if name in fields_config:
                instructions.append(
                    f"--- FIELD: {name} ---\n" + get_field_instruction(
                        profile_id, name, default=fields_config[name].get("prompt_instruction", ""),
                    )
                )
        prompt = "\n\n".join(instructions) + f"\n\nDocument Text:\n{text}"
        additional = additional_fields_failure()
        additional["procedure_duration_months"] = duration
        for attempt in range(3):
            try:
                response = await agent_court_additional.run(
                    prompt, deps=text, model_settings=_active_model_settings(),
                )
                additional = additional_fields_result(response.data, text, duration_field=duration)
                break
            except UsageLimitExceeded:
                raise
            except Exception as exc:
                logger.warning("court_additional_extraction_failed", attempt=attempt + 1, error=str(exc))
        results.update({name: value for name, value in additional.items() if name in fields_config})

    for field_name in ordered_fields:
        if field_name in results:
            logger.info(
                f"Field {field_name} already populated (likely from combined extraction), skipping."
            )
            continue
        field_def = fields_config[field_name]
        extraction_method = field_def.get("extraction_method", "llm")
        logger.info(f"Extracting field {field_name} using method {extraction_method}")

        if profile_id == "rtk2" and field_name == "case_number":
            from ocr_platform.services.rtk2_contract import case_field

            results[field_name] = case_field(text)
            continue

        if profile_id == "court_decision_ru" and field_name in [
            "case_number",
            "procedure_end_date",
            "procedure_end_date_is_calculated",
            "early_report_deadline",
            "motivating_part",
            "resolutive_part",
        ]:
            from ocr_platform.services.court_decision_legacy_rules import (
                extract_case_number,
                extract_decision_date,
                extract_procedure_end_date_with_meta,
                extract_early_report_deadline,
            )

            val = None
            if field_name == "case_number":
                val = extract_case_number(text)
                results[field_name] = {
                    "value": val,
                    "confidence": 1.0 if val else 0.0,
                    "reasoning": "Extracted via legacy regex",
                    "source": "regex_legacy",
                }
            elif field_name == "procedure_end_date":
                val, is_calc = extract_procedure_end_date_with_meta(text)
                results[field_name] = {
                    "value": val,
                    "confidence": 1.0 if val else 0.0,
                    "reasoning": "Extracted via legacy regex",
                    "source": "regex_legacy",
                }
                results["procedure_end_date_is_calculated"] = {
                    "value": is_calc,
                    "confidence": 1.0 if is_calc is not None else 0.0,
                    "reasoning": "Calculated alongside procedure_end_date via legacy regex",
                    "source": "regex_legacy",
                }
            elif field_name == "procedure_end_date_is_calculated":
                if field_name not in results:
                    results[field_name] = {
                        "value": None,
                        "confidence": 0.0,
                        "reasoning": "Not found",
                        "source": "regex_legacy",
                    }
            elif field_name == "early_report_deadline":
                ped = results.get("procedure_end_date", {}).get("value")
                val, source_reason = extract_early_report_deadline(text, ped)
                results[field_name] = {
                    "value": val,
                    "confidence": 1.0 if val else 0.0,
                    "reasoning": "Extracted via legacy regex and procedure_end_date",
                    "source": "regex_legacy",
                }
            elif field_name == "motivating_part":
                val = _extract_motivating_part(text)
                results[field_name] = {
                    "value": val,
                    "confidence": 1.0 if val else 0.0,
                    "reasoning": "Extracted via regex between УСТАНОВИЛ and РЕШИЛ",
                    "source": "regex",
                }
            elif field_name == "resolutive_part":
                val = _extract_resolutive_part(text)
                results[field_name] = {
                    "value": val,
                    "confidence": 1.0 if val else 0.0,
                    "reasoning": "Extracted via regex after РЕШИЛ",
                    "source": "regex",
                }
            continue

        if extraction_method == "regex":
            pattern = field_def.get("regex_pattern")
            if pattern:
                match = re.search(pattern, text, re.IGNORECASE)
                val = match.group(1) if match else None
                results[field_name] = {
                    "value": val,
                    "confidence": 1.0 if val else 0.0,
                    "reasoning": "Regex match",
                    "source": "regex",
                }
            else:
                results[field_name] = {
                    "value": None,
                    "confidence": 0.0,
                    "reasoning": "No pattern",
                }

        elif extraction_method in ["llm", "llm_with_tools", "llm_claims_amount"]:
            prompt_instruction = get_field_instruction(
                profile_id or "",
                field_name,
                default=field_def.get("prompt_instruction", ""),
            )
            if profile_id == "rtk3" and field_name == "claims":
                prompt_instruction += "\n\n" + field_def.get("claimed_amount_instruction", "")
            # Court appointments and signatures can be on later pages. Keep the
            # full document in individual extraction, including combined fallback.
            field_input_text = (
                text if profile_id == "court_decision_ru" or (profile_id == "rtk3" and field_name == "claims")
                else text[:10000]
            )
            if profile_id == "passport_registration" and field_name in {
                "post_index",
                "region",
                "city",
                "street",
            }:
                registration_address = results.get("registration_address", {}).get(
                    "value"
                )
                if not registration_address:
                    results[field_name] = {
                        "value": None,
                        "confidence": 0.0,
                        "reasoning": (
                            "Cannot derive the field because registration_address "
                            "is missing."
                        ),
                        "source": "registration_address",
                    }
                    continue
                field_input_text = str(registration_address)
                prompt_instruction = (
                    f"{prompt_instruction}\n\n"
                    "КРИТИЧЕСКОЕ ОГРАНИЧЕНИЕ: извлекай значение ТОЛЬКО из "
                    "переданного ниже итогового registration_address. Не используй "
                    "исходный текст паспорта и не выбирай другие или предыдущие адреса."
                )

            base_prompt = (
                f"Instruction: {prompt_instruction}\n\n"
                f"Document Text:\n{field_input_text}"
            )

            try:
                if is_tax_document and field_name == "creditor_inn":
                    creditor_name = results.get("creditor", {}).get("value")
                    if creditor_name:
                        logger.info(
                            f"Tax document detected. Injecting creditor_name '{creditor_name}' into creditor_inn prompt"
                        )
                        base_prompt = f"ВНИМАНИЕ! Для данного документа мы уже определили точное наименование кредитора (налогового органа): '{creditor_name}'.\nТы ОБЯЗАН использовать именно это наименование '{creditor_name}' для вызова инструмента search_creditor_inn, чтобы найти его ИНН в интернете.\n\n{base_prompt}"
                        # Allow to fall through to normal LLM extraction

                if field_name == "creditor":
                    if profile_id == "rtk" and not is_tax_document:
                        known_inn = results.get("creditor_inn", {}).get("value")
                        val = None
                        confidence = 0.0
                        reasoning = ""
                        if known_inn:
                            cleaned_inn = "".join(
                                c for c in str(known_inn) if c.isdigit()
                            )
                            if len(cleaned_inn) in (10, 12):
                                logger.info(
                                    f"Custom creditor extraction for RTK non-tax document. Using INN: {cleaned_inn}"
                                )
                                web_search_text = (
                                    await asyncio.wait_for(
                                        asyncio.to_thread(_search_by_inn, cleaned_inn),
                                        timeout=25,
                                    )
                                    or "Company name not found"
                                )

                                prompt_tmpl = field_def.get(
                                    "prompt_instruction_inn_web_search"
                                )
                                if prompt_tmpl:
                                    prompt = prompt_tmpl.format(
                                        inn=cleaned_inn, web_search_text=web_search_text
                                    )
                                else:
                                    prompt = (
                                        f"Выдели официальное наименование кредитора/организации по ИНН: {cleaned_inn} исключительно на основе результатов интернет-поиска.\n\n"
                                        f"Результаты поиска в интернете:\n{web_search_text}\n\n"
                                        f"ВНИМАНИЕ! Не используй текст самого судебного документа, извлеки имя строго по результатам поиска.\n"
                                        f"Примени стандартные правила сокращения организационно-правовой формы (например, ООО, ПАО, АО, ПКО и др.), но не сокращай само название.\n"
                                        f"Заполни поля схемы CompanyNameResult:\n"
                                        f"- company_name: итоговое официальное наименование с сокращенной организационно-правовой формой\n"
                                        f"- reasoning: краткое объяснение, из каких строк поиска взято наименование\n"
                                    )
                                try:
                                    result = await company_name_extraction_agent.run(
                                        prompt
                                    )
                                    data = result.data
                                    val = _clean_llm_string(data.company_name)
                                    confidence = 0.9 if val else 0.0
                                    reasoning = f"{data.reasoning} | Extracted directly from web search results by INN {cleaned_inn} without reading document text."
                                except UsageLimitExceeded:
                                    raise
                                except Exception as e:
                                    logger.warning(
                                        f"Custom creditor extraction failed: {e}"
                                    )
                                    val = None
                                    confidence = 0.0
                                    reasoning = f"Failed custom extraction: {e}"

                                results[field_name] = {
                                    "value": val,
                                    "confidence": confidence,
                                    "reasoning": reasoning,
                                    "source": "inn_web_search_only",
                                }
                                continue

                    if is_tax_document:
                        prompt_instruction = get_field_instruction(
                            profile_id or "rtk",
                            "creditor_header",
                            default="""МЕТОДОЛОГИЯ АНАЛИЗА (SGR / Step-by-Step Reasoning):
      Сначала выполни пошаговые рассуждения в поле "reasoning" строго следуя шагам:
      1. Шаг 1: Найди полное наименование и номер межрайонной налоговой инспекции в шапке документа. Обрати внимание что при наличии номера инспекции обзательно нужно найти к какому городу или области относится эта инспекция (например "МЕЖРАЙОННАЯ ИНСПЕКЦИЯ ФЕДЕРАЛЬНОЙ НАЛОГОВОЙ СЛУЖБЫ № 8 ПО САРАТОВСКОЙ ОБЛАСТИ").
      2. Шаг 2. Верни значение в поле creditor_header, оцени confidence.""",
                        )
                        base_prompt = f"Instruction: {prompt_instruction}\n\nDocument Text:\n{text[:10000]}"

                        agent = agent_tax_creditor
                        max_attempts = 3 if field_def.get("required") is True else 1
                        val = None
                        confidence = 0.0
                        reasoning = ""
                        for attempt in range(1, max_attempts + 1):
                            try:
                                result = await agent.run(
                                    base_prompt,
                                    deps=text,
                                    model_settings=_active_model_settings(),
                                )
                                val = result.data.creditor_header
                                confidence = result.data.confidence
                                reasoning = result.data.reasoning
                                break
                            except UsageLimitExceeded:
                                raise
                            except Exception as e:
                                logger.warning(
                                    f"LLM extraction attempt {attempt} failed for tax creditor: {e}"
                                )
                                if attempt == max_attempts:
                                    raise e
                                if attempt == 2:
                                    await asyncio.sleep(15)

                        results[field_name] = {
                            "value": _clean_llm_string(val),
                            "confidence": confidence,
                            "reasoning": reasoning,
                            "source": "llm_tax",
                        }
                        continue

                    # Передаем найденный ИНН в промпт для поля кредитора
                    known_inn = results.get("creditor_inn", {}).get("value")
                    if known_inn:
                        base_prompt = f"ВНИМАНИЕ! Ранее по этому документу был найден ИНН кредитора: {known_inn}\nИспользуй этот ИНН для вызова инструмента search_creditor_name.\n\n{base_prompt}"

                    agent = agent_creditor
                    CREDITOR_RETRIES = 3 if field_def.get("required") is True else 1
                    val = None
                    confidence = 0.0
                    reasoning = ""

                    for creditor_attempt in range(1, CREDITOR_RETRIES + 1):
                        current_prompt = base_prompt
                        if creditor_attempt > 1:
                            if not val and known_inn:
                                logger.info(
                                    f"Creditor extraction retry {creditor_attempt}/{CREDITOR_RETRIES} due to null value with known INN {known_inn}"
                                )
                                current_prompt = (
                                    f"{base_prompt}\n\n"
                                    f"CRITICAL WARNING: You previously returned null for the creditor name. "
                                    f"Однако, ИНН кредитора ИЗВЕСТЕН: '{known_inn}'.\n"
                                    f"Ты ОБЯЗАН прямо сейчас использовать инструмент `search_creditor_name`, передав туда этот ИНН '{known_inn}'. "
                                    f"Дождись ответа от инструмента и запиши полученное официальное наименование в поле 'creditor_final'. "
                                    f"Ни в коем случае не возвращай null!"
                                )
                            else:
                                logger.info(
                                    f"Creditor extraction retry {creditor_attempt}/{CREDITOR_RETRIES} due to recognition error"
                                )

                        max_attempts = 3 if field_def.get("required") is True else 1
                        for attempt in range(1, max_attempts + 1):
                            try:
                                result = await agent.run(
                                    current_prompt,
                                    deps=text,
                                    model_settings=_active_model_settings(),
                                )
                                break
                            except UsageLimitExceeded:
                                raise
                            except Exception as e:
                                import traceback

                                logger.warning(
                                    f"LLM call attempt {attempt} failed for field creditor: {e}\n{traceback.format_exc()}"
                                )
                                if attempt == max_attempts:
                                    raise e
                                if attempt == 2:
                                    logger.info(
                                        "Pausing for 15 seconds after the second failed attempt..."
                                    )
                                    await asyncio.sleep(15)

                        tool_called = False
                        try:
                            for msg in result.all_messages():
                                if hasattr(msg, "parts"):
                                    for part in msg.parts:
                                        if (
                                            hasattr(part, "tool_name")
                                            and getattr(part, "tool_name")
                                            == "search_creditor_name"
                                        ):
                                            tool_called = True
                        except UsageLimitExceeded:
                            raise
                        except Exception as e:
                            logger.error(f"Error checking tool calls: {e}")

                        if not is_tax_document and known_inn and not tool_called:
                            cleaned_inn = "".join(
                                c for c in str(known_inn) if c.isdigit()
                            )
                            if len(cleaned_inn) in (10, 12):
                                logger.info(
                                    f"LLM hallucinated and didn't call search_creditor_name. Forcing manual call for INN: {cleaned_inn}"
                                )
                                tool_result_text = (
                                    await asyncio.wait_for(
                                        asyncio.to_thread(_search_by_inn, cleaned_inn),
                                        timeout=25,
                                    )
                                    or "Company name not found"
                                )

                                forced_prompt = (
                                    f"{current_prompt}\n\n"
                                    f"ВНИМАНИЕ! Ты проигнорировал требование вызвать инструмент поиска имени по ИНН. Я вызвал его принудительно.\n"
                                    f"Результат поиска по ИНН {cleaned_inn}:\n{tool_result_text}\n"
                                    f"Учитывая эти данные поиска, извлеки корректное официальное наименование кредитора и верни JSON."
                                )
                                try:
                                    result = await agent.run(
                                        forced_prompt,
                                        deps=text,
                                        model_settings=_active_model_settings(),
                                    )
                                except UsageLimitExceeded:
                                    raise
                                except Exception as e:
                                    logger.warning(
                                        f"Forced LLM call failed for field creditor: {e}"
                                    )

                        data = result.data
                        val = _clean_llm_string(data.creditor_final)
                        confidence = data.confidence

                        sgr_reasoning_parts = []
                        if data.creditor_name:
                            sgr_reasoning_parts.append(
                                f"creditor_name: {data.creditor_name}"
                            )
                        if data.creditor_name_web:
                            sgr_reasoning_parts.append(
                                f"creditor_name_web: {data.creditor_name_web}"
                            )
                        reasoning = (
                            f"{data.reasoning} | SGR: {'; '.join(sgr_reasoning_parts)}"
                        )

                        # Сверка названия кредитора по ИНН через интернет
                        if val:
                            inn = results.get("creditor_inn", {}).get("value")
                            if inn:
                                cleaned_inn = "".join(
                                    c for c in str(inn) if c.isdigit()
                                )
                                if len(cleaned_inn) in (10, 12):
                                    web_search_text = await asyncio.wait_for(
                                        asyncio.to_thread(_search_by_inn, cleaned_inn),
                                        timeout=25,
                                    )
                                    if web_search_text:
                                        web_company_name = _clean_llm_string(
                                            await extract_company_name_from_search(
                                                cleaned_inn, web_search_text
                                            )
                                        )
                                        if web_company_name:
                                            comp_res = await compare_company_names(
                                                val, web_company_name
                                            )
                                            if comp_res.is_same:
                                                if comp_res.difference_type == "exact":
                                                    pass
                                                elif (
                                                    comp_res.difference_type == "minor"
                                                ):
                                                    logger.info(
                                                        f"Minor difference: doc='{val}', web='{web_company_name}'. Correcting to web name, setting confidence to 50%."
                                                    )
                                                    val = _clean_llm_string(
                                                        web_company_name
                                                    )
                                                    confidence = 0.5
                                                    reasoning = f"{reasoning} | Corrected from web registry by INN {cleaned_inn} (original: {val}, internet: {web_company_name}, confidence reduced to 50% due to minor mismatch)."
                                                else:
                                                    logger.warning(
                                                        f"Critical difference: doc='{val}', web='{web_company_name}'. Returning recognition error."
                                                    )
                                                    val = "Ошибка распознавания"
                                                    confidence = 0.0
                                                    reasoning = f"{reasoning} | CRITICAL MISMATCH with registry for INN {cleaned_inn} (internet: {web_company_name})."
                                            else:
                                                logger.warning(
                                                    f"Names do not match: doc='{val}', web='{web_company_name}'. Returning recognition error."
                                                )
                                                val = "Ошибка распознавания"
                                                confidence = 0.0
                                                reasoning = f"{reasoning} | CRITICAL MISMATCH with registry for INN {cleaned_inn} (internet: {web_company_name})."

                        # RouterAI empty values share the bounded field budget
                        # in run_agent_extraction, rather than nested retries.
                        if empty_value(val) and (profile_config or {}).get("models", {}).get(
                                "llm_extraction", {}).get("provider") == "router_ai":
                            break
                        if val != "Ошибка распознавания":
                            if not val and known_inn:
                                if creditor_attempt < CREDITOR_RETRIES:
                                    continue
                            break

                    if (
                        (not val or val == "Ошибка распознавания")
                        and profile_id == "rtk"
                        and not is_tax_document
                        and field_def.get("required") is True
                        and (profile_config or {}).get("models", {}).get("llm_extraction", {}).get("provider") != "router_ai"
                    ):
                        logger.info(
                            "Creditor not found or recognition error. Initiating fallback search for INN and creditor."
                        )
                        inn_fallback_prompt = (
                            "Поищи актуальный ИНН в тексте документа еще раз. "
                            "Рекомендуется использовать инструмент search_creditor_inn передав в него имя кредитора/заявителя."
                        )
                        max_attempts = 3 if field_def.get("required") is True else 1
                        new_inn_val = None
                        for attempt in range(1, max_attempts + 1):
                            try:
                                inn_result = await agent_creditor_inn.run(
                                    f"Instruction: {inn_fallback_prompt}\n\nDocument Text:\n{text[:10000]}",
                                    deps=text,
                                    model_settings=_active_model_settings(),
                                )
                                new_inn = inn_result.data.INN
                                if new_inn:
                                    inn_match = re.search(r"\d{10,12}", str(new_inn))
                                    new_inn_val = (
                                        inn_match.group(0) if inn_match else new_inn
                                    )
                                    if new_inn_val:
                                        logger.info(
                                            f"Fallback extracted new INN: {new_inn_val}"
                                        )
                                        results["creditor_inn"] = {
                                            "value": new_inn_val,
                                            "confidence": inn_result.data.confidence,
                                            "reasoning": inn_result.data.reasoning
                                            + " | fallback search",
                                            "source": "rtk_fallback_inn",
                                        }
                                break
                            except UsageLimitExceeded:
                                raise
                            except Exception as e:
                                logger.warning(
                                    f"Fallback INN extraction attempt {attempt} failed: {e}"
                                )
                                if attempt == max_attempts:
                                    logger.error(
                                        "Fallback INN extraction completely failed."
                                    )
                                elif attempt == 2:
                                    await asyncio.sleep(15)

                        if new_inn_val:
                            fallback_creditor_prompt = (
                                f"ВНИМАНИЕ! Найден уточненный ИНН кредитора: {new_inn_val}\n"
                                f"Используй этот ИНН для вызова инструмента search_creditor_name.\n\n"
                                f"Дождись ответа от инструмента и запиши полученное официальное наименование в поле 'creditor_final'.\n\n"
                                f"Ни в коем случае не возвращай null!\n\n"
                                f"Instruction: {field_def.get('prompt_instruction', '')}\n\nDocument Text:\n{text[:10000]}"
                            )
                            for attempt in range(1, max_attempts + 1):
                                try:
                                    cred_res = await agent_creditor.run(
                                        fallback_creditor_prompt,
                                        deps=text,
                                        model_settings=_active_model_settings(),
                                    )
                                    data = cred_res.data

                                    tool_called = False
                                    for attempt_cred in range(1, 4):
                                        if attempt_cred > 1:
                                            await asyncio.sleep(15)
                                        try:
                                            cred_res = await agent_creditor.run(
                                                retry_prompt,
                                                deps=text,
                                                model_settings=_active_model_settings(),
                                            )
                                            data = cred_res.data
                                        except UsageLimitExceeded:
                                            raise
                                        except Exception:
                                            pass

                                    tool_called = False
                                    try:
                                        for msg in cred_res.all_messages():
                                            if hasattr(msg, "parts"):
                                                for part in msg.parts:
                                                    if (
                                                        hasattr(part, "tool_name")
                                                        and getattr(part, "tool_name")
                                                        == "search_creditor_name"
                                                    ):
                                                        tool_called = True
                                    except UsageLimitExceeded:
                                        raise
                                    except Exception:
                                        pass

                                    if not tool_called:
                                        cleaned_inn = "".join(
                                            c for c in str(new_inn_val) if c.isdigit()
                                        )
                                        if len(cleaned_inn) in (10, 12):
                                            logger.info(
                                                f"Fallback LLM hallucinated. Forcing manual call for INN: {cleaned_inn}"
                                            )
                                            tool_result_text = (
                                                await asyncio.wait_for(
                                                    asyncio.to_thread(
                                                        _search_by_inn, cleaned_inn
                                                    ),
                                                    timeout=25,
                                                )
                                                or "Company name not found"
                                            )
                                            forced_prompt = (
                                                f"{fallback_creditor_prompt}\n\n"
                                                f"ВНИМАНИЕ! Ты проигнорировал требование вызвать инструмент поиска имени по ИНН. Я вызвал его принудительно.\n"
                                                f"Результат поиска по ИНН {cleaned_inn}:\n{tool_result_text}\n"
                                                f"Учитывая эти данные поиска, извлеки корректное официальное наименование кредитора и верни JSON."
                                            )
                                            cred_res = await agent_creditor.run(
                                                forced_prompt, deps=text
                                            )
                                            data = cred_res.data

                                    val = _clean_llm_string(data.creditor_final)
                                    confidence = data.confidence
                                    reasoning = data.reasoning + " | fallback retry"

                                    if val:
                                        cleaned_inn = "".join(
                                            c for c in str(new_inn_val) if c.isdigit()
                                        )
                                        if len(cleaned_inn) in (10, 12):
                                            web_search_text = await asyncio.wait_for(
                                                asyncio.to_thread(
                                                    _search_by_inn, cleaned_inn
                                                ),
                                                timeout=25,
                                            )
                                            if web_search_text:
                                                web_company_name = await extract_company_name_from_search(
                                                    cleaned_inn, web_search_text
                                                )
                                                if web_company_name:
                                                    web_company_name = (
                                                        _clean_llm_string(
                                                            web_company_name
                                                        )
                                                    )
                                                    comp_res = (
                                                        await compare_company_names(
                                                            val, web_company_name
                                                        )
                                                    )
                                                    if comp_res.is_same:
                                                        logger.info(
                                                            f"Fallback match: '{val}' and '{web_company_name}'"
                                                        )
                                                    elif (
                                                        comp_res.difference_type
                                                        == "minor"
                                                    ):
                                                        logger.info(
                                                            f"Fallback minor diff. Replacing '{val}' with '{web_company_name}'"
                                                        )
                                                        val = web_company_name
                                                    else:
                                                        logger.warning(
                                                            f"Fallback critical mismatch: doc='{val}', web='{web_company_name}'."
                                                        )
                                                        val = "Ошибка распознавания"
                                                        confidence = 0.0
                                                        reasoning = f"{reasoning} | CRITICAL MISMATCH with registry for INN {cleaned_inn} (internet: {web_company_name})."
                                    break
                                except UsageLimitExceeded:
                                    raise
                                except Exception as e:
                                    logger.warning(
                                        f"Fallback creditor attempt {attempt} failed: {e}"
                                    )
                                    if attempt == max_attempts:
                                        logger.error(
                                            "Fallback creditor completely failed."
                                        )
                                    elif attempt == 2:
                                        await asyncio.sleep(15)

                elif field_name == "claims_amount":
                    agent = agent_claims_amount
                    max_attempts = 3 if field_def.get("required") is True else 1
                    for attempt in range(1, max_attempts + 1):
                        try:
                            result = await agent.run(
                                base_prompt,
                                deps=text,
                                model_settings=_active_model_settings(),
                            )
                            break
                        except UsageLimitExceeded:
                            raise
                        except Exception as e:
                            logger.warning(
                                f"LLM call attempt {attempt} failed for field claims_amount: {e}"
                            )
                            if attempt == max_attempts:
                                raise e
                            if attempt == 2:
                                await asyncio.sleep(15)

                    data = result.data
                    confidence = data.confidence
                    reasoning = data.reasoning

                    if (
                        data.commitments_count is not None
                        and isinstance(data.amounts, list)
                        and len(data.amounts) > 0
                    ):
                        total = sum(data.amounts)
                        val = f"{total:.2f}" if total > 0 else None
                    else:
                        val = None

                elif field_name == "grounds":
                    # Парсим допустимые значения из промпта
                    parsed_grounds = re.findall(r'-\s*"([^"]+)"', prompt_instruction)
                    VALID_GROUNDS = (
                        parsed_grounds
                        if parsed_grounds
                        else [
                            "договор на предоставление коммунальных услуг",
                            "кредитный договор",
                            "соглашение о кредитовании",
                            "договор потребительского микрозайма",
                            "договор потребительского займа",
                            "договор банковского счета",
                            "договор энергоснабжения",
                            "договор займа",
                            "задолженность по уплате налога",
                            "налоговая задолженность",
                            "исполнительный лист",
                            "исполнительный документ",
                            "судебный приказ",
                            "судебный акт",
                            "административное правонарушение",
                        ]
                    )
                    agent = agent_grounds
                    max_attempts = 3 if field_def.get("required") is True else 1
                    val = None
                    confidence = 0.0
                    reasoning = ""

                    current_prompt = base_prompt

                    for attempt in range(1, max_attempts + 1):
                        try:
                            result = await agent.run(
                                current_prompt,
                                deps=text,
                                model_settings=_active_model_settings(),
                            )
                        except UsageLimitExceeded:
                            raise
                        except Exception as e:
                            logger.warning(
                                f"LLM call attempt {attempt} failed for field grounds: {e}"
                            )
                            if attempt == max_attempts:
                                raise e
                            await asyncio.sleep(5)
                            continue

                        data = result.data
                        confidence = data.confidence
                        reasoning = data.reasoning

                        clean_val_str = "null"
                        if data.grounds:
                            clean_val_str = (
                                str(data.grounds).strip().lower().strip("'.\",")
                            )

                        if clean_val_str in ("null", "none", ""):
                            val = None
                            break

                        # Проверяем регулярками (принудительно для РТК, но можно и для всех)
                        if profile_id == "rtk":
                            matched_ground = None
                            for vg in VALID_GROUNDS:
                                if re.search(
                                    r"\b" + re.escape(vg.lower()) + r"(?:$|\b)",
                                    clean_val_str,
                                    re.IGNORECASE | re.UNICODE,
                                ):
                                    matched_ground = vg
                                    break

                            if matched_ground:
                                val = matched_ground
                                break
                            else:
                                logger.warning(
                                    f"Grounds validation failed on attempt {attempt}: '{clean_val_str}' not in VALID_GROUNDS."
                                )
                                if attempt < max_attempts:
                                    current_prompt = (
                                        f"{base_prompt}\n\n"
                                        f"CRITICAL WARNING: В предыдущей попытке ты вернул значение '{clean_val_str}', которое НЕ ЯВЛЯЕТСЯ точным совпадением.\n"
                                        f"Твой ответ должен СТРОГО соответствовать одному из этих значений: {', '.join(VALID_GROUNDS)}.\n"
                                        f"Если в тексте нет ничего похожего, верни null. Не придумывай свои варианты!"
                                    )
                                else:
                                    # Принудительная проверка - если так и не совпало, возвращаем null
                                    val = None
                        else:
                            # Для других профилей просто берем значение
                            val = clean_val_str
                            break

                elif field_name == "creditor_inn":
                    agent = (
                        agent_creditor_inn
                        if extraction_method == "llm_with_tools"
                        else agent_generic
                    )
                    max_attempts = 3 if field_def.get("required") is True else 1
                    for attempt in range(1, max_attempts + 1):
                        try:
                            result = await agent.run(
                                base_prompt,
                                deps=text,
                                model_settings=_active_model_settings(),
                            )
                            break
                        except UsageLimitExceeded:
                            raise
                        except Exception as e:
                            logger.warning(
                                f"LLM extraction attempt {attempt} failed for field {field_name}: {e}"
                            )
                            if attempt == max_attempts:
                                raise e
                            if attempt == 2:
                                await asyncio.sleep(15)

                    data = result.data
                    confidence = data.confidence
                    reasoning = data.reasoning
                    val = None

                    if hasattr(data, "INN"):
                        if data.INN:
                            inn_match = re.search(r"\d{10,12}", str(data.INN))
                            val = inn_match.group(0) if inn_match else data.INN
                    else:
                        if data.value:
                            inn_match = re.search(r"\d{10,12}", str(data.value))
                            val = inn_match.group(0) if inn_match else data.value

                else:
                    agent = (
                        agent_generic_with_tools
                        if extraction_method == "llm_with_tools"
                        else agent_generic
                    )
                    if profile_id == "court_decision_ru" and field_name == "early_report_required":
                        agent = agent_early_report_required
                    if profile_id == "rtk3" and field_name == "claims":
                        agent = agent_rtk3_claims
                    max_attempts = 3 if field_def.get("required") is True else 1
                    for attempt in range(1, max_attempts + 1):
                        try:
                            result = await agent.run(
                                base_prompt,
                                deps=field_input_text,
                                model_settings=_active_model_settings(),
                            )
                            break
                        except UsageLimitExceeded:
                            raise
                        except Exception as e:
                            logger.warning(
                                f"LLM extraction attempt {attempt} failed for field {field_name}: {e}"
                            )
                            if attempt == max_attempts:
                                raise e
                            if attempt == 2:
                                await asyncio.sleep(15)

                    data = result.data
                    val = data.value
                    if profile_id == "rtk3" and field_name == "claims" and val is not None:
                        val = [claim.model_dump() for claim in val]
                    confidence = data.confidence
                    reasoning = data.reasoning

                results[field_name] = {
                    "value": val,
                    "confidence": confidence,
                    "reasoning": reasoning,
                    "source": (
                        "court_decision"
                        if profile_id == "court_decision_ru" and field_name == "early_report_required"
                        else extraction_method
                    ),
                }

            except UsageLimitExceeded:
                raise
            except Exception as e:
                import pydantic_ai

                raw_text = "Unknown"
                if isinstance(e, pydantic_ai.exceptions.UnexpectedModelBehavior):
                    if hasattr(e, "__cause__") and e.__cause__:
                        raw_text = str(e.__cause__)
                logger.error(
                    f"Failed to extract {field_name} with LLM: {e}. Raw cause: {raw_text}"
                )
                results[field_name] = {
                    "value": None,
                    "confidence": 0.0,
                    "reasoning": str(e),
                    "source": extraction_method,
                }

    # Final pass: if creditor_inn is null/missing, but creditor is found, force web search
    creditor_inn_info = results.get("creditor_inn")
    creditor_info = results.get("creditor")

    if "creditor_inn" in fields_config and creditor_info and creditor_info.get("value"):
        inn_val = creditor_inn_info.get("value") if creditor_inn_info else None
        if not inn_val:
            cred_name = creditor_info.get("value")
            logger.info(
                f"creditor_inn is missing/null, but creditor '{cred_name}' is found. Forcing search_creditor_inn tool call."
            )
            try:
                # search_creditor_inn is synchronous and ignores ctx
                found_inn = search_creditor_inn(None, cred_name)

                # Update the result if something was found, or even if not found (to record the attempt)
                if found_inn and "Not found" not in found_inn:
                    results["creditor_inn"] = {
                        "value": found_inn,
                        "confidence": 0.9,
                        "reasoning": f"Forced internet search by creditor name '{cred_name}' yielded INN {found_inn}.",
                        "source": "tool_fallback",
                    }
                    logger.info(f"Successfully found INN via fallback: {found_inn}")
                else:
                    results["creditor_inn"] = {
                        "value": None,
                        "confidence": 0.0,
                        "reasoning": f"Forced internet search by creditor name '{cred_name}' yielded no results.",
                        "source": "tool_fallback",
                    }
                    logger.info(f"Fallback search for INN returned no valid results.")
            except UsageLimitExceeded:
                raise
            except Exception as e:
                logger.warning(f"Forced search_creditor_inn failed: {e}")

    # Passport registration pages usually contain an address without a postal
    # index. Do not rely on the model to decide whether to call the tool: when
    # the index is absent from the extracted address, run the lookup here and
    # use only the tool-confirmed value.
    if profile_id == "passport_registration" and "post_index" in fields_config:
        registration_address = results.get("registration_address", {}).get("value")
        if registration_address:
            address_index_match = re.search(
                r"(?<!\d)(\d{6})(?!\d)", str(registration_address)
            )
            if address_index_match:
                results["post_index"] = {
                    "value": address_index_match.group(1),
                    "confidence": 1.0,
                    "reasoning": "Postal index extracted directly from registration_address.",
                    "source": "registration_address",
                }
            else:
                logger.info(
                    "Postal index is absent from registration_address. "
                    "Forcing search_postal_index_by_address tool call."
                )
                try:
                    tool_result = search_postal_index_by_address(
                        None, str(registration_address)
                    )
                    found_index = re.search(r"(?<!\d)(\d{6})(?!\d)", tool_result or "")
                    if found_index:
                        results["post_index"] = {
                            "value": found_index.group(1),
                            "confidence": 0.9,
                            "reasoning": (
                                "Forced postal-index search by registration address "
                                f"'{registration_address}' returned {found_index.group(1)}."
                            ),
                            "source": "tool_fallback",
                        }
                        logger.info(
                            f"Successfully found postal index via fallback: {found_index.group(1)}"
                        )
                    else:
                        results["post_index"] = {
                            "value": None,
                            "confidence": 0.0,
                            "reasoning": (
                                "Forced postal-index search by registration address "
                                f"'{registration_address}' yielded no results."
                            ),
                            "source": "tool_fallback",
                        }
                        logger.info(
                            "Fallback postal-index search returned no valid results."
                        )
                except UsageLimitExceeded:
                    raise
                except Exception as e:
                    logger.warning(f"Forced search_postal_index_by_address failed: {e}")
                    results["post_index"] = {
                        "value": None,
                        "confidence": 0.0,
                        "reasoning": f"Forced postal-index search failed: {e}",
                        "source": "tool_fallback",
                    }

    try:
        lf = _get_lf_client()
        lf.update_current_generation(model=_active_model.get().name())
    except UsageLimitExceeded:
        raise
    except Exception:
        logger.debug("langfuse_update_generation_skipped")

    return results
