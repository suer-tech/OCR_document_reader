from __future__ import annotations

import base64
import json
import os
import re
from pathlib import Path

import httpx
from openai import OpenAI

from ocr_platform.config.settings import get_settings
from ocr_platform.observability import timeline, trace_http
from ocr_platform.observability.logging import get_logger

logger = get_logger(__name__)


def _clean_ocr_output(text: str, *, json_with_boxes: bool) -> str:
    text = text.strip()
    # Удаляем маркеры markdown (```json ... ```)
    text = re.sub(r'^```(?:json)?\s*', '', text)
    text = re.sub(r'\s*```$', '', text)
    text = text.strip()

    if not json_with_boxes:
        return text

    try:
        data = json.loads(text)
        if isinstance(data, list):
            # Отфильтровываем элементы, где есть MRZ-стрелки '<<<<'
            filtered_data = []
            for item in data:
                if isinstance(item, dict):
                    text_content = item.get("text_content", "")
                    if "<<<<" not in text_content:
                        filtered_data.append(item)
                else:
                    filtered_data.append(item)
            return json.dumps(filtered_data, ensure_ascii=False)
    except Exception as e:
        logger.warning(f"Failed to parse OCR output as JSON: {e}")

    return text

def run_router_ai_ocr(file_path: str, ocr_config: dict | None = None) -> str:
    """
    Выполняет OCR с использованием удаленной модели через RouterAI API (напр. Gemini 2.5).
    Поддерживает как изображения, так и PDF (отправляются целиком).
    """
    path = Path(file_path)
    if not path.exists():
        logger.warning("router_ai_ocr_skipped", reason="file_not_found", file_path=file_path)
        return ""

    settings = get_settings()
    base_url = (
        os.environ.get("OCR_ROUTER_AI_BASE_URL")
        or settings.router_ai_base_url
        or "https://routerai.ru/api/v1"
    )
    api_key = os.environ.get("OCR_ROUTER_AI_API_KEY") or settings.router_ai_api_key
    if not api_key:
        logger.error("router_ai_ocr_no_api_key")
        raise ValueError("OCR_ROUTER_AI_API_KEY is not set.")

    if ocr_config:
        model = ocr_config.get("model", settings.router_ai_ocr_model)
        timeout = float(ocr_config.get("timeout_seconds", settings.router_ai_ocr_timeout_seconds))
    else:
        model = settings.router_ai_ocr_model
        timeout = settings.router_ai_ocr_timeout_seconds

    logger.info("running_router_ai_ocr", file_path=file_path, url=base_url, model=model, timeout=timeout)

    try:
        with open(path, "rb") as f:
            file_b64 = base64.b64encode(f.read()).decode("utf-8")
    except Exception as e:
        logger.exception("router_ai_ocr_read_failed", file_path=file_path, error=str(e))
        raise RuntimeError(f"Failed to read file for RouterAI OCR: {e}") from e

    is_pdf = path.suffix.lower() == ".pdf"
    mime_type = "application/pdf" if is_pdf else "image/jpeg"

    http_client = trace_http.instrument(httpx.Client(timeout=timeout), "ocr")
    client = OpenAI(
        base_url=base_url, api_key=api_key, http_client=http_client
    )

    prompt_text = "Extract all text from this document accurately. Preserve the reading order."
    json_with_boxes = (ocr_config or {}).get("output_format") == "json_with_boxes"
    if json_with_boxes:
        prompt_text = "Extract all text from this document accurately. Return a JSON array of objects. Each object must represent a text bounding box and have exactly two fields: 'box_2d' (an array of 4 coordinates [ymin, xmin, ymax, xmax]) and 'text_content' (the extracted raw text). Preserve the reading order."

    try:
        resp = client.chat.completions.create(
            model=model,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:{mime_type};base64,{file_b64}"
                            },
                        },
                        {
                            "type": "text",
                            "text": prompt_text
                        },
                    ],
                }
            ],
            temperature=0.0,
        )
        extracted = resp.choices[0].message.content
        if extracted and extracted.strip():
            cleaned = _clean_ocr_output(extracted, json_with_boxes=json_with_boxes)
            logger.info("router_ai_ocr_succeeded", file_path=file_path, text_length=len(cleaned))
            return cleaned
        timeline.model_outcome("ocr", [], model, error="empty_content")
        logger.warning("router_ai_ocr_empty_response", file_path=file_path)
        return ""
    except Exception as e:
        code = timeline.vision_error(e, locals().get("resp"))
        timeline.model_outcome("ocr", [], model, error=code)
        logger.exception("router_ai_ocr_api_failed", error_code=code, file_path=file_path, error=str(e))
        raise RuntimeError(f"RouterAI OCR failed: {e}") from e
    finally:
        http_client.close()
