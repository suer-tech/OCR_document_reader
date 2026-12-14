# AGENT: Все настройки приложения — только через Pydantic Settings из этого файла.
# AGENT: Не используй os.environ напрямую, импортируй get_settings().

from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="OCR_", env_file=".env", extra="ignore"
    )

    # No collection outside explicitly configured deployments.
    trace_dir: str = ""
    trace_key_dir: str = ""
    trace_retention_days: int = 14
    trace_min_free_mb: int = 4096
    trace_revision: str = "unknown"
    trace_prices_json: str = "{}"

    app_name: str = "OCR Document Parser"

    # БД: по умолчанию используем локальный SQLite для простого запуска.
    database_url: str = "sqlite:///./ocr.db"

    # Каталог для файлов документов.
    storage_dir: str = "data/documents"

    # Observability (Langfuse & MLflow)
    langfuse_public_key: str | None = Field(
        default=None, validation_alias="LANGFUSE_PUBLIC_KEY"
    )
    langfuse_secret_key: str | None = Field(
        default=None, validation_alias="LANGFUSE_SECRET_KEY"
    )
    langfuse_host: str = Field(
        default="https://cloud.langfuse.com", validation_alias="LANGFUSE_HOST"
    )

    # MLflow (опционально).
    mlflow_tracking_uri: str | None = None
    mlflow_experiment_name: str = "ocr-pipeline"
    mlflow_experiment_artifact_location: str = "mlflow-artifacts:/ocr-pipeline"
    mlflow_async_logging: bool = True
    mlflow_async_queue_size: int = 1000
    mlflow_async_retries: int = 3
    mlflow_async_retry_backoff_seconds: float = 0.5
    mlflow_async_enqueue_timeout_seconds: float = 1.0

    # OpenAI-compatible provider settings.
    openai_api_key: str | None = None
    openai_base_url: str = "https://api.openai.com/v1"
    openrouter_api_key: str | None = None
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    router_ai_api_key: str | None = None
    router_ai_base_url: str = "https://routerai.ru/api/v1"
    yandex_studio_api_key: str | None = None
    yandex_studio_base_url: str = "https://ai.api.cloud.yandex.net/v1"

    # Одна модель классификации для вызовов без конфигурации router.yaml.
    document_type_llm_provider: str = "router_ai"
    document_type_llm_model: str = "anthropic/claude-sonnet-5.5"

    # Legacy-поля принимаются для совместимости, цепочки моделей не используются.
    llm_default_fallback_models: str = ""
    openai_doc_type_models: str = ""
    openai_timeout_seconds: float = 180.0

    # RabbitMQ queue for async pipeline processing.
    rabbitmq_url: str = "amqp://guest:guest@localhost:5672/%2F"
    rabbitmq_ingest_queue: str = "ocr.ingest"
    worker_max_retries: int = 3

    # Internal Prometheus exporter used by the pipeline worker.
    worker_metrics_enabled: bool = True
    worker_metrics_host: str = "0.0.0.0"
    worker_metrics_port: int = 8001

    # DaData API for INN search
    dadata_api_key: str | None = None
    dadata_secret_key: str | None = None

    # Движок OCR для сканированных страниц и картинок: tesseract или router_ai.
    ocr_engine: str = Field(default="tesseract", validation_alias="OCR_ENGINE")

    # Настройки для OCR через RouterAI (Gemini)
    router_ai_ocr_model: str = Field(
        default="google/gemini-2.5-flash", validation_alias="OCR_ROUTER_AI_OCR_MODEL"
    )
    router_ai_ocr_timeout_seconds: float = Field(
        default=300.0, validation_alias="OCR_ROUTER_AI_OCR_TIMEOUT_SECONDS"
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
