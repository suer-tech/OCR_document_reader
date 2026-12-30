import json
from unittest.mock import Mock

import pytest

from ocr_platform.orchestration.router import load_profile
from ocr_platform.services import ocr_service
from ocr_platform.services import router_ai_ocr_service as router


@pytest.fixture
def run_router(tmp_path, monkeypatch):
    path = tmp_path / "source.pdf"
    path.write_bytes(b"%PDF-1.4\n%%EOF")
    monkeypatch.setenv("OCR_ROUTER_AI_API_KEY", "offline-test")
    client = Mock()
    monkeypatch.setattr(router, "OpenAI", Mock(return_value=client))
    local = Mock(return_value="fallback")
    monkeypatch.setattr(ocr_service, "run_ocr", local)
    # Observe only the service's JSON calls, not those of HTTP or logging libraries.
    parser = Mock(wraps=json)
    monkeypatch.setattr(router, "json", parser)
    logger = Mock()
    monkeypatch.setattr(router, "logger", logger)

    def run(reply, *, boxes=False):
        config = load_profile("rtk")["models"]["ocr"].copy()
        if boxes:
            config["output_format"] = "json_with_boxes"
        else:
            assert "output_format" not in config
        create = client.chat.completions.create
        choice = Mock(finish_reason="stop")
        choice.message.content = reply
        create.return_value.choices = [choice]

        text, source = ocr_service.run_ocr_with_engine(str(path), "pdf", config)

        create.assert_called_once()
        request = create.call_args.kwargs
        assert request["model"] == config["model"]
        content = request["messages"][0]["content"]
        prompt = next(part["text"] for part in content if part["type"] == "text")
        if boxes:
            assert "JSON array" in prompt and "box_2d" in prompt and "text_content" in prompt
        else:
            assert "Extract all text" in prompt and "JSON" not in prompt
        local.assert_not_called()
        assert source == "router_ai"
        warnings = [
            call.args[0] for call in logger.warning.call_args_list
            if call.args[0].startswith("Failed to parse OCR output as JSON")
        ]
        return text, parser.loads, warnings

    return run


def test_rtk_plain_text(run_router):
    text, loads, warnings = run_router("  ```\n Текст документа \n```  ")
    assert text == "Текст документа"
    assert (loads.call_count, warnings) == (0, [])


def test_json_with_boxes_filters_mrz(run_router):
    keep = {"box_2d": [1, 2, 3, 4], "text_content": "Текст документа"}
    mrz = {"box_2d": [5, 6, 7, 8], "text_content": "ABC<<<<"}
    payload = json.dumps([keep, mrz], ensure_ascii=False)
    text, loads, warnings = run_router(payload, boxes=True)
    loads.assert_called_once_with(payload)
    assert json.loads(text) == [keep]
    assert warnings == []


def test_json_with_boxes_parse_failure(run_router):
    broken = '[{"box_2d":[1,2,3,4],"text_content":"Текст документа"}'
    text, loads, warnings = run_router(f"  ```json\n{broken}\n```  ", boxes=True)
    loads.assert_called_once_with(broken)
    assert text == broken
    assert len(warnings) == 1
