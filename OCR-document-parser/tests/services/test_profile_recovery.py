"""Offline checks across the different document extraction adapters."""
import json
from unittest.mock import MagicMock

import httpx
import pytest

from ocr_platform.orchestration.router import load_profile
from ocr_platform.services import document_intel_service, llm_gateway
from ocr_platform.services.validation_service import (
    profile_field_issues,
    review_requirement,
)

BACKUP = "deepseek/deepseek-v4.1-flash-1214"


@pytest.fixture
def replies(monkeypatch):
    calls, responses = [], []

    def respond(request):
        body = json.loads(request.content)
        if "questions" in body:
            return httpx.Response(200, json={"answers": {}})
        calls.append(body)
        content = responses.pop(0) if responses else '{"private":"synthetic'
        if isinstance(content, httpx.Response):
            return content
        message = content if isinstance(content, dict) else {"content": content}
        return httpx.Response(200, json={"choices": [{"message": message, "finish_reason": "stop"}]})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda self, request: respond(request))
    monkeypatch.setattr(llm_gateway, "_log_llm_call_to_mlflow", MagicMock())
    monkeypatch.setattr(llm_gateway, "_resolve_provider_credentials", lambda *args: ("test", "https://router.invalid"))
    return calls, responses


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["financial_manager_report", "bankruptcy_application", "rtk3", "court_decision_ru"])
@pytest.mark.parametrize("reply", ['{"private":"synthetic', '{}', '{"private":"injected"}'], ids=["broken", "empty", "wrong"])
async def test_profile_failure(replies, profile, reply):
    calls, responses = replies
    responses.extend([reply] * 8)
    config = load_profile(profile)
    fields = await document_intel_service.simple_extract_fields(
        "Синтетический текст акта", config, profile, "run", "doc", "synthetic.txt", content_type="text",
    )
    assert calls and all("max_tokens" not in req and "max_completion_tokens" not in req for req in calls)
    # Court can extract additional fields and verified fields in independent parallel requests.
    groups = {}
    for request in calls:
        groups.setdefault(str(request["messages"]), []).append(request["model"])
    assert all(group == [config["models"]["llm_extraction"]["model"], BACKUP] for group in groups.values())
    assert len(calls) == 2 or (profile == "court_decision_ru" and len(calls) == 4)
    review, reason = review_requirement(1, profile_field_issues(fields, profile))
    assert review and BACKUP in reason and "private" not in reason and "synthetic" not in reason
    assert "JSON" in reason or "пол" in reason


@pytest.mark.asyncio
@pytest.mark.parametrize("repair", [True, False])
async def test_financial_recovery(replies, repair):
    from test_financial_manager_report import REPORT_TEXT, model_report
    calls, responses = replies
    config = load_profile("financial_manager_report")
    data = model_report(page=1)
    good = json.dumps(data, ensure_ascii=False)
    responses.extend([good[:-1] + ",}"] if repair else ["{}", good])
    fields = await document_intel_service.simple_extract_fields(
        REPORT_TEXT, config, "financial_manager_report", "run", "doc", "sample.txt", content_type="text",
    )
    assert [r["model"] for r in calls] == ["google/gemini-4-argon"] + ([] if repair else [BACKUP])
    assert not profile_field_issues(fields, "financial_manager_report")
    assert fields["case_number"]["value"]
    assert fields["_raw_text"] == REPORT_TEXT


def tool_response(arguments):
    return httpx.Response(200, json={
        "id": "test", "object": "chat.completion", "created": 1, "model": "mock",
        "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
            "role": "assistant", "content": None, "tool_calls": [
                {"id": "call", "type": "function", "function": {"name": "final_result", "arguments": arguments}},
            ],
        }}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    })


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["rtk", "rtk2"])
@pytest.mark.parametrize("bad", ['{"secret":"not closed', '{}', 'unknown'], ids=["malformed", "schema", "unknown"])
async def test_agent_json(monkeypatch, profile, bad):
    calls = []

    async def respond(self, request):
        calls.append(json.loads(request.content))
        if bad == "unknown":
            data = tool_response("{}").json()
            data["choices"][0]["message"]["tool_calls"][0]["function"]["name"] = "bogus"
            return httpx.Response(200, json=data)
        return tool_response(bad)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    config = load_profile(profile)
    fields = await document_intel_service.simple_extract_fields("Текст", config, profile, "run", "doc")
    assert [r["model"] for r in calls] == [config["models"]["llm_extraction"]["model"], BACKUP]
    assert all("max_tokens" not in req and "max_completion_tokens" not in req for req in calls)
    review, reason = review_requirement(1, profile_field_issues(fields, profile))
    assert review and BACKUP in reason and "secret" not in reason


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["repair", "backup", "empty"])
async def test_agent_success(mode):
    from openai import AsyncOpenAI
    from pydantic import BaseModel

    from ocr_platform.services.agent_limits import BoundedAgent
    from ocr_platform.services.extraction_agent import ReasoningEffortOpenAIModel
    from ocr_platform.services.model_json import recover_fields

    class Result(BaseModel):
        amount: int | None
        confirmed: bool | None

    calls = []

    def respond(request):
        calls.append(json.loads(request.content))
        if mode == "repair":
            return tool_response('{"amount": 0 "confirmed": false}')
        if len(calls) == 1:
            return tool_response('{"amount": null, "confirmed": null}' if mode == "empty" else "broken")
        return tool_response('{"amount": 0, "confirmed": false}')

    @recover_fields
    async def extract():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            client = AsyncOpenAI(api_key="test", base_url="https://router.invalid/v1", http_client=http)
            model = ReasoningEffortOpenAIModel("google/gemini-4-argon", openai_client=client)
            result = await BoundedAgent(model, result_type=Result).run("extract")
            return result.data.model_dump()

    assert await extract() == {"amount": 0, "confirmed": False}
    assert [r["model"] for r in calls] == ["google/gemini-4-argon"] + ([] if mode == "repair" else [BACKUP])


@pytest.mark.asyncio
async def test_large_answer(replies):
    from pydantic import BaseModel

    from ocr_platform.services.model_json import recover_fields, validate_fields_reply

    class Large(BaseModel):
        text: str

    calls, responses = replies
    content = "Акт. " * 40000 + "конец"
    responses.append(json.dumps({"text": content}, ensure_ascii=False))

    @recover_fields
    async def extract():
        result = llm_gateway.call_llm_json_with_fallback(
            task_name="long", provider="router_ai", request_type="field_extraction", profile_id="court_decision_ru",
            timeout_seconds=10, models=["test"], system_prompt="", user_content="text", response_schema={},
            validate_reply=lambda data, fallback: validate_fields_reply(data, Large),
        )
        return result.parsed

    assert (await extract())["text"] == content
    assert len(calls) == 1 and "max_tokens" not in calls[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["repair", "backup", "partial", "nulls", "empty_backup"])
async def test_application(replies, mode):
    from test_bankruptcy_application_llm import TEXT, VALUES, answer

    calls, responses = replies
    profile = load_profile("bankruptcy_application")
    names = [*VALUES, "passport_kind", "debtor_header"]
    request = {"response_schema": {"json_schema": {"schema": {"properties": names}}}}
    good = answer(request).parsed
    if mode in {"partial", "empty_backup"}:
        missing = answer(request, values={"issue_date": None}).parsed
        patch = json.dumps({"issue_date": missing["issue_date"]})
        responses.extend([json.dumps(missing), "broken", patch if mode == "empty_backup" else "broken"])
    elif mode == "nulls":
        responses.extend([json.dumps(answer(request, values=dict.fromkeys(VALUES)).parsed), json.dumps(good)])
    elif mode == "backup":
        responses.extend(["broken", json.dumps(good)])
    else:
        responses.append(json.dumps(good)[:-1] + ",}")
    fields = await document_intel_service.simple_extract_fields(TEXT, profile, "bankruptcy_application", "run", "doc")
    assert fields["passport_number"]["value"] == "001234"
    review, reason = review_requirement(1, profile_field_issues(fields, "bankruptcy_application"))
    if mode in {"partial", "empty_backup"}:
        assert [c["model"] for c in calls] == ["google/gemini-4-argon"] * 2 + [BACKUP]
        assert review and BACKUP in reason and fields["issue_date"]["value"] is None
        assert calls[1]["messages"] == calls[2]["messages"]
        assert set(calls[2]["response_format"]["json_schema"]["schema"]["properties"]) == {"issue_date"}
    else:
        assert not review and fields["issue_date"]["value"] == "03.04.2010"
        assert [c["model"] for c in calls] == ["google/gemini-4-argon"] + ([] if mode == "repair" else [BACKUP])
        assert fields["passport_number"]["model"] == calls[-1]["model"]


@pytest.mark.asyncio
async def test_refusal_stops_chain(replies):
    calls, responses = replies
    responses.append({"refusal": "private text"})
    profile = load_profile("financial_manager_report")
    fields = await document_intel_service.simple_extract_fields(
        "Документ", profile, "financial_manager_report", "run", "doc", "test.txt", content_type="text",
    )
    review, reason = review_requirement(1, profile_field_issues(fields, "financial_manager_report"))
    assert len(calls) == 1 and review and "отказ" in reason and "private" not in reason


@pytest.mark.asyncio
async def test_no_tool_replay_on_bad_result():
    from openai import AsyncOpenAI
    from pydantic import BaseModel

    from ocr_platform.services.agent_limits import BoundedAgent
    from ocr_platform.services.extraction_agent import ReasoningEffortOpenAIModel
    from ocr_platform.services.model_json import recover_fields

    class Result(BaseModel):
        inn: str

    calls, lookups = [], []

    def respond(request):
        calls.append(json.loads(request.content))
        if len(calls) == 1:
            raw = tool_response('{"query":"synthetic"}').json()
            raw["choices"][0]["message"]["tool_calls"][0]["function"]["name"] = "lookup"
            return httpx.Response(200, json=raw)
        return tool_response("broken" if len(calls) == 2 else '{"inn":"1234567890"}')

    @recover_fields
    async def extract():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            client = AsyncOpenAI(api_key="test", base_url="https://router.invalid/v1", http_client=http)
            model = ReasoningEffortOpenAIModel("google/gemini-4-argon", openai_client=client)
            agent = BoundedAgent(model, result_type=Result)

            @agent.tool_plain
            def lookup(query: str) -> str:
                lookups.append(query)
                return "1234567890"

            return (await agent.run("resolve")).data.model_dump()

    assert await extract() == {"inn": "1234567890"}
    assert lookups == ["synthetic"]
    assert len(calls) == 3 and calls[-1]["model"] == BACKUP
    assert calls[-1]["messages"] == calls[1]["messages"]


@pytest.mark.asyncio
async def test_recovery_isolation(replies):
    from ocr_platform.services.model_json import current_recovery

    calls, responses = replies
    config = load_profile("financial_manager_report")
    responses.extend(["broken", "broken"])

    async def extract():
        return await document_intel_service.simple_extract_fields(
            "Документ", config, "financial_manager_report", "run", "doc", "test.txt", content_type="text",
        )

    await extract()
    assert current_recovery.get() is None
    await extract()
    assert [r["model"] for r in calls] == ["google/gemini-4-argon", BACKUP] * 2


def rtk2_answer(**changes):
    from test_rtk2_contract import DUTY, FILING, fields

    result = {"creditor_name_quote": FILING, "creditor_application_date_quote": FILING,
              "review_required_quote": DUTY, "has_text_distortions": False}
    for name, info in fields().items():
        result.update({name: info["value"], name + "_confidence": .95, name + "_reasoning": "Из текста"})
    return {**result, **changes}


def agent_transport(monkeypatch, responses):
    calls = []

    async def respond(self, request):
        calls.append(json.loads(request.content))
        reply = responses.pop(0) if responses else "broken"
        if isinstance(reply, httpx.Response):
            return reply
        if reply == "refusal":
            data = tool_response("unused").json()
            data["choices"][0].update(native_finish_reason="refusal", finish_reason="stop",
                                      message={"role": "assistant", "content": ""})
            return httpx.Response(200, json=data)
        return tool_response(json.dumps(reply) if isinstance(reply, dict) else reply)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    return calls


def content_response(text):
    body = tool_response("unused").json()
    body["choices"][0].update(finish_reason="stop", message={"role": "assistant", "content": text})
    return httpx.Response(200, json=body)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [
    "auto", "required", "empty", "broken", "schema", "tool", "exhausted", "error", "incomplete", "unknown",
])
async def test_rtk2_json_content(monkeypatch, mode):
    from copy import deepcopy

    from test_rtk2_contract import TEXT

    config = deepcopy(load_profile("rtk2"))
    if mode == "auto":
        config["models"]["llm_extraction"]["model"] = "anthropic/claude-sonnet-5.5"
    good = content_response(json.dumps(rtk2_answer()))
    first = {
        "empty": content_response(""), "broken": content_response('{"private":'),
        "schema": content_response(json.dumps(rtk2_answer(decision_date_confidence=2))),
        "tool": tool_response("{}"), "exhausted": content_response("{}"),
    }.get(mode, good)
    if mode in ("error", "incomplete", "unknown"):
        body = good.json()
        choice = body["choices"][0]
        if mode == "error":
            choice["error"] = {"code": 503}
        elif mode == "incomplete":
            choice["finish_reason"] = "tool_calls"
        else:
            tools = tool_response("{}").json()["choices"][0]["message"]["tool_calls"]
            tools[0]["function"]["name"] = "unknown"
            choice["message"]["tool_calls"] = tools
        first = httpx.Response(200, json=body)
    calls = agent_transport(monkeypatch, [first, content_response("[]") if mode == "exhausted" else good])
    fields = await document_intel_service.simple_extract_fields(TEXT, config, "rtk2", "run", "doc")
    retry = mode not in ("auto", "required")
    assert [r["model"] for r in calls] == [config["models"]["llm_extraction"]["model"]] + ([BACKUP] if retry else [])
    assert calls[0]["tool_choice"] == ("auto" if mode == "auto" else "required")
    if retry:
        assert calls[1]["tools"] == calls[0]["tools"]
        assert calls[1]["messages"][:-1] == calls[0]["messages"]
        reminder = calls[1]["messages"][-1]["content"]
        assert "final_result" in reminder and "схем" in reminder and "private" not in reminder
    assert fields["case_number"]["value"] == "А71-8761/2026"
    review, reason = review_requirement(1, profile_field_issues(fields, "rtk2"))
    if mode == "exhausted":
        assert review and BACKUP in reason
    else:
        assert not review
        assert fields["creditor_application_date"]["value"] == "28.08.2026"
        assert fields["hearing_date"]["value"] is None
        assert fields["review_required"]["value"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["partial", "vision", "refusal", "backup", "initial"])
async def test_rtk2_guard_after_failure(monkeypatch, mode):
    from unittest.mock import AsyncMock

    from test_rtk2_contract import TEXT

    from ocr_platform.services import extraction_agent

    good = rtk2_answer()
    bad = ["broken", "broken"]
    if mode == "partial":
        replies = [rtk2_answer(creditor_name="ООО Чужое", creditor_name_quote="", debtor_full_name=None,
                               financial_manager_full_name="Иванов И.И."), *bad]
    elif mode in ("vision", "refusal"):
        monkeypatch.setattr(extraction_agent, "_correct_text_via_vision", AsyncMock(return_value=TEXT + " corrected"))
        replies = [rtk2_answer(has_text_distortions=True), *(bad if mode == "vision" else ["refusal"])]
    else:
        replies = ["broken", good] if mode == "backup" else bad
    calls = agent_transport(monkeypatch, replies)
    config = load_profile("rtk2")
    fields = await document_intel_service.simple_extract_fields(TEXT, config, "rtk2", "run", "doc", "test.pdf")
    primary = config["models"]["llm_extraction"]["model"]
    assert [r["model"] for r in calls] == [primary] * (2 if mode in ("vision", "partial", "refusal") else 1) + (
        [] if mode == "refusal" else [BACKUP])
    assert fields["case_number"]["value"] == "А71-8761/2026"
    review, reason = review_requirement(1, profile_field_issues(fields, "rtk2"))
    if mode == "backup":
        assert not review
    else:
        assert review and ("отказ" if mode == "refusal" else BACKUP) in reason
    if mode != "initial":
        assert fields["hearing_date"]["value"] is None
        assert fields["decision_date"]["value"] == "04.09.2026"
        if mode == "partial":
            assert fields["creditor_name"]["value"] is None
            assert fields["financial_manager_full_name"]["value"] is None
        else:
            assert fields["creditor_name"]["value"] == good["creditor_name"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["refusal", "partial", "backup"])
async def test_rtk_keeps_verified_data(monkeypatch, mode):
    from test_rtk_identity import response

    good = vars(response("ООО Чужое", "1234567890").data)
    replies = {"refusal": ["refusal"], "partial": [{**good, "amounts": None}, "broken", "broken"],
               "backup": ["broken", good]}[mode]
    calls = agent_transport(monkeypatch, replies)
    config = load_profile("rtk")
    fields = await document_intel_service.simple_extract_fields(
        "Дело № А71-8761/2026", config, "rtk", "run", "doc",
    )
    assert fields["case_number"]["value"] == "А71-8761/2026"
    review, reason = review_requirement(1, profile_field_issues(fields, "rtk"))
    assert review
    if mode == "refusal":
        assert len(calls) == 1 and "отказ" in reason
    else:
        assert len(calls) == (3 if mode == "partial" else 2) and calls[-1]["model"] == BACKUP
        assert fields["creditor"]["value"] is None and fields["creditor_inn"]["value"] is None
        if mode == "partial":
            assert BACKUP in reason
        else:
            assert fields["claims_amount"]["value"] == "500.00"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["partial", "failure", "refusal"])
async def test_mixed_report_isolates_failed_transcription(monkeypatch, replies, mode):
    from test_financial_manager_report import REPORT_TEXT, model_report

    from ocr_platform.services import financial_manager_report as report

    calls, responses = replies
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}
    pages = [report.ReportPage(1, REPORT_TEXT, None), report.ReportPage(2, None, image),
             report.ReportPage(3, None, image)]
    monkeypatch.setattr(report, "read_pdf", lambda path: pages)
    if mode == "partial":
        responses.append(json.dumps({"pages": [{"page": 2, "text": "Сохранённая страница", "status": "readable"},
                                               {"page": 3, "status": "bad"}]}))
    responses.extend([{"refusal": "private"}] if mode == "refusal" else ["broken", "broken", json.dumps(model_report(page=1))])
    config = load_profile("financial_manager_report")
    fields = await report.extract_fields("mixed.pdf", config)
    review, reason = review_requirement(1, profile_field_issues(fields, "financial_manager_report"))
    assert review and fields["report_text_complete"]["value"] is False
    assert REPORT_TEXT in fields["_raw_text"]
    if mode == "refusal":
        assert len(calls) == 1 and "отказ" in reason
    else:
        assert BACKUP in reason and calls[-2]["model"] == BACKUP
        assert len(calls) == (4 if mode == "partial" else 3)
        assert fields["case_number"]["value"]
        assert REPORT_TEXT in calls[-1]["messages"][1]["content"]
        if mode == "partial":
            assert "Сохранённая страница" in fields["_raw_text"]
            assert "Сохранённая страница" in calls[-1]["messages"][1]["content"]
            assert len(calls[1]["messages"][1]["content"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["rtk3", "court_decision_ru"])
async def test_verified_profile_backup(replies, profile):
    from test_court_selective_llm import field

    calls, responses = replies
    text = "Дело № А71-8761/2026"
    if profile == "rtk3":
        key = "case_number"
        answer = {key: {"value": "А71-8761/2026", "quote": text}}
    else:
        text += " Срок процедуры шесть месяцев."
        key = "procedure_duration_months"
        answer = {key: field(6, evidence=text)}
    responses.extend(["broken", json.dumps(answer)])
    config = load_profile(profile)
    if profile == "court_decision_ru":
        from ocr_platform.services.court_selective_llm import extract_court_llm_fields

        result = await extract_court_llm_fields(text, {key: config["fields"][key]}, config)
    else:
        result = await document_intel_service.simple_extract_fields(text, config, profile, "run", "doc")
    assert result[key]["value"] == answer[key]["value"]
    assert [c["model"] for c in calls] == [config["models"]["llm_extraction"]["model"], BACKUP]


@pytest.mark.asyncio
@pytest.mark.parametrize("only", ["case_number", "review_required"])
async def test_rtk2_business_fields(monkeypatch, only):
    from test_rtk2_contract import TEXT

    from ocr_platform.services.extraction_agent import Rtk2Result

    initial = rtk2_answer()
    for name in Rtk2Result.model_fields:
        if not name.endswith(("_confidence", "_quote", "_reasoning")) and name != "has_text_distortions":
            initial[name] = None
    initial[only] = False if only == "review_required" else "А01-111/2026"
    calls = agent_transport(monkeypatch, [initial, rtk2_answer()])
    config = load_profile("rtk2")
    fields = await document_intel_service.simple_extract_fields(TEXT, config, "rtk2", "run", "doc")
    primary = config["models"]["llm_extraction"]["model"]
    assert fields["case_number"]["value"] == "А71-8761/2026"
    assert [r["model"] for r in calls] == [primary, BACKUP if only == "case_number" else primary]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["vision", "patch", "unknown_tool", "bad_arguments"])
async def test_rtk_stops_safely(monkeypatch, mode):
    from unittest.mock import AsyncMock

    from test_rtk_identity import response

    from ocr_platform.services import extraction_agent

    text = "Дело № А71-8761/2026, кредитный договор, 500 руб."
    good = vars(response("ООО Чужое", "1234567890").data)
    if mode == "vision":
        monkeypatch.setattr(extraction_agent, "_correct_text_via_vision", AsyncMock(return_value=text + " OCR"))
        replies = [{**good, "has_text_distortions": True}, "broken", "broken"]
    elif mode == "patch":
        amount = {"commitments_count": 1, "amounts": [500], "confidence": 1, "reasoning": "ok"}
        replies = [{**good, "amounts": None, "grounds": None}, amount, "broken", "broken"]
    else:
        invalid = tool_response("{}").json()
        fn = invalid["choices"][0]["message"]["tool_calls"][0]["function"]
        if mode == "unknown_tool":
            fn["name"] = "wrong_result"
        else:
            del fn["arguments"]
        replies = ["broken", httpx.Response(200, json=invalid)]
    calls = agent_transport(monkeypatch, replies)
    config = load_profile("rtk")
    fields = await document_intel_service.simple_extract_fields(text, config, "rtk", "run", "doc", "test.pdf")
    review, reason = review_requirement(1, profile_field_issues(fields, "rtk"))
    primary = config["models"]["llm_extraction"]["model"]
    assert review and BACKUP in reason and primary in reason
    assert [r["model"] for r in calls] == [primary] * {"vision": 2, "patch": 3}.get(mode, 1) + [BACKUP]
    assert fields["case_number"]["value"] == "А71-8761/2026"
    if mode in {"vision", "patch"}:
        assert fields["claims_amount"]["value"] == "500.00"
    if mode == "vision":
        assert fields["grounds"]["value"] == "кредитный договор"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["unreadable", "readable", "partial"])
async def test_scan_without_text_or_fields(monkeypatch, replies, status):
    from ocr_platform.services import financial_manager_report as report

    calls, responses = replies
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}
    monkeypatch.setattr(report, "read_pdf", lambda path: [report.ReportPage(1, None, image)])
    responses.extend([json.dumps({"pages": [{"page": 1, "status": status, "text": None}]})] * 4)
    config = load_profile("financial_manager_report")
    fields = await report.extract_fields("scan.pdf", config)
    review, reason = review_requirement(1, profile_field_issues(fields, "financial_manager_report"))
    assert [r["model"] for r in calls] == [config["models"]["llm_extraction"]["model"], BACKUP]
    assert review and BACKUP in reason and fields["report_text_complete"]["value"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 403, "mixed200", "mixed403"])
@pytest.mark.parametrize("profile", ["rtk2", "financial_manager_report"])
async def test_filter_error_stops_retries(monkeypatch, replies, profile, status):
    body = {"error": {"code": "content_filter", "message": "private text"}}
    if isinstance(status, str):
        status = int(status.removeprefix("mixed"))
        body = {"error": {"code": 403}, "choices": [
            {"finish_reason": "content_filter", "message": {"refusal": "private"}},
        ]}
    if profile == "rtk2":
        calls = agent_transport(monkeypatch, [httpx.Response(status, json=body)])
    else:
        calls, responses = replies
        responses.append(httpx.Response(status, json=body))
    config = load_profile(profile)
    fields = await document_intel_service.simple_extract_fields("Текст", config, profile, "run", "doc", "synthetic.txt", content_type="text")
    review, reason = review_requirement(1, profile_field_issues(fields, profile))
    assert len(calls) == 1 and review and "отказ" in reason
    assert "private" not in reason and BACKUP not in reason


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["missing_count", "missing_amount", "tax", "clarify"])
async def test_rtk_amount_and_clarification(monkeypatch, mode):
    from test_rtk_identity import response

    good = vars(response("ООО Чужое", "1234567890").data)
    text = "Дело № А71-8761/2026, кредитный договор, 500 руб."
    if mode == "tax":
        text = "МЕЖРАЙОННАЯ ИНСПЕКЦИЯ " + text
    if mode == "clarify":
        replies = [{**good, "grounds": "прочее"}, {"grounds": None, "confidence": 1, "reasoning": "нет"},
                   {"grounds": "кредитный договор", "confidence": 1, "reasoning": "ок"}]
    else:
        empty = dict(good, creditor_header=None, creditor_inn=None, grounds=None)
        empty["commitments_count" if mode == "missing_count" else "amounts"] = None
        replies = [empty, good]
    calls = agent_transport(monkeypatch, replies)
    config = load_profile("rtk")
    fields = await document_intel_service.simple_extract_fields(text, config, "rtk", "run", "doc")
    primary = config["models"]["llm_extraction"]["model"]
    assert [r["model"] for r in calls] == ([primary] * 3 if mode == "clarify" else [primary, BACKUP])
    assert fields["claims_amount"]["value"] == "500.00"
    assert fields["grounds"]["value"] == "кредитный договор"


@pytest.mark.asyncio
async def test_rtk3_fallback_source(replies):
    calls, responses = replies
    text = "по кредитному договору № 1406/ПК от 21.11.2025"
    answer = {"grounds_ocr": {"value": text, "quote": text}}
    responses.extend(["broken", json.dumps(answer)])
    config = load_profile("rtk3")
    result = await document_intel_service.simple_extract_fields(text, config, "rtk3", "run", "doc")
    assert calls[1]["model"] == BACKUP
    assert result["grounds_ocr"]["value"] == text
    assert result["grounds_ocr"]["extraction_route"] == "deepseek"


@pytest.mark.asyncio
@pytest.mark.parametrize("filled", [False, True])
async def test_rtk2_patch_checks_requested_value(monkeypatch, filled):
    from test_rtk2_contract import TEXT

    partial = rtk2_answer(debtor_full_name=None)
    backup = rtk2_answer() if filled else partial
    calls = agent_transport(monkeypatch, [partial, "broken", backup, rtk2_answer()])
    config = load_profile("rtk2")
    fields = await document_intel_service.simple_extract_fields(TEXT, config, "rtk2", "run", "doc")
    primary = config["models"]["llm_extraction"]["model"]
    assert [r["model"] for r in calls] == [primary, primary, BACKUP]
    assert "final_result" in calls[1]["messages"][-1]["content"]
    assert calls[2]["messages"] == calls[1]["messages"]
    assert fields["decision_date"]["value"] == "04.09.2026"  # date confirmed by the document guard
    assert fields["debtor_full_name"]["value"] == backup["debtor_full_name"]
    review, reason = review_requirement(1, profile_field_issues(fields, "rtk2"))
    if filled:
        assert not review
    else:
        assert review and BACKUP in reason and primary in reason and "пусты" in reason


@pytest.mark.asyncio
@pytest.mark.parametrize("first,second", [(False, True), (True, False), (True, True)])
async def test_rtk3_mixed_claim_sources(replies, first, second):
    from test_rtk3_regex_jev import ACT, MODEL_CLAIM, ORDER, PENALTY, service

    calls, responses = replies
    initial = {"claims_complete": True, "uncertainty": "", "claims": [{**MODEL_CLAIM, "components": [PENALTY]}]}
    patch = {"claim_1_principal_debt": {"items": [MODEL_CLAIM["components"][0]], "complete": True, "quote": ORDER}}
    for fallback, data in [(first, initial), (second, patch)]:
        if fallback:
            responses.append("broken")
        responses.append(json.dumps(data))
    fields = await service.extract_fields(ACT, load_profile("rtk3"))
    assert [r["model"] == BACKUP for r in calls] == [False] + [True] * first + [False] + [True] * second
    assert fields["claims"]["value"][0]["principal_debt"] == "100.00"
    assert fields["total_claimed_amount"]["value"] == "108.00"
    assert fields["claims"]["extraction_route"] == ("deepseek" if first and second else "merged_evidence")
    assert fields["total_claimed_amount"]["extraction_route"] == "computed"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["choices", "tools", "created", "usage", "error"])
async def test_bad_agent_envelope(monkeypatch, kind):
    from test_rtk2_contract import TEXT

    body = tool_response(json.dumps(rtk2_answer())).json()
    if kind == "choices":
        body["choices"] = {"bad": 1}
    elif kind == "tools":
        body["choices"][0]["message"]["tool_calls"] = 1
    elif kind == "created":
        body.pop("created")
    elif kind == "error":
        body["error"] = {"code": "invalid_response", "message": "private"}
    else:
        body["usage"] = {"total_tokens": "private"}
    calls = agent_transport(monkeypatch, [httpx.Response(200, json=body) for _ in range(2)])
    config = load_profile("rtk2")
    fields = await document_intel_service.simple_extract_fields(TEXT, config, "rtk2", "run", "doc")
    assert [r["model"] for r in calls] == [config["models"]["llm_extraction"]["model"], BACKUP]
    review, reason = review_requirement(1, profile_field_issues(fields, "rtk2"))
    assert review and BACKUP in reason and "private" not in reason


@pytest.mark.asyncio
async def test_report_rows_with_only_null_reasons(replies):
    from test_financial_manager_report import REPORT_TEXT, model_report

    from ocr_platform.services.financial_manager_report_schema import PropertyRow

    calls, responses = replies
    row = {name: {"value": None, "source": None, "reason": "not_stated"} for name in PropertyRow.model_fields}
    section = {"status": "listed", "source": None, "rows": [row]}
    responses.extend([json.dumps({"property_inventory": section}), json.dumps(model_report(page=1))])
    config = load_profile("financial_manager_report")
    fields = await document_intel_service.simple_extract_fields(
        REPORT_TEXT, config, "financial_manager_report", "run", "doc", "sample.txt", content_type="text",
    )
    assert [r["model"] for r in calls] == [config["models"]["llm_extraction"]["model"], BACKUP]
    assert fields["case_number"]["value"] and not profile_field_issues(fields, "financial_manager_report")


@pytest.mark.asyncio
async def test_court_empty_fallback_on_patch(replies):
    from test_court_selective_llm import field

    from ocr_platform.services.court_selective_llm import extract_court_llm_fields

    calls, responses = replies
    text = "Дело № А01-1/2026. Срок процедуры шесть месяцев."
    missing = {"procedure_duration_months": field(None, evidence="")}
    responses.extend([json.dumps({**missing, "case_number": field("А01-1/2026", evidence=text)}), "broken", json.dumps(missing),
                      json.dumps({"procedure_duration_months": field(6, evidence=text)})])
    config = load_profile("court_decision_ru")
    requested = {name: {"required": True} for name in ("case_number", "procedure_duration_months")}
    fields = await extract_court_llm_fields(text, requested, config)
    primary = config["models"]["llm_extraction"]["model"]
    assert [c["model"] for c in calls] == [primary, primary, BACKUP]
    assert fields["case_number"]["value"] == "А01-1/2026"
    assert any(BACKUP in info.get("llm_failure", "") for info in fields.values())
    assert fields["procedure_duration_months"]["value"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("initial", [True, False])
async def test_empty_claim_record(replies, initial):
    from test_rtk3_regex_jev import ACT, service

    calls, responses = replies
    blank = {"value": None, "quote": ""}
    row = {"priority_queue": blank, "included_total": blank, "decision_quote": "", "breakdown_quote": "",
           "components": [], "components_complete": False, "total_scope": "unknown", "pledge_resolution": "unknown",
           "pledge_quote": "", "is_salary_or_severance": None, "salary_quote": "", "uncertainty": "unknown"}
    data = json.dumps({"claims": [row], "claims_complete": False, "uncertainty": "unknown"})
    responses.extend([data if initial else "broken", data])
    config = load_profile("rtk3")
    fields = await service.extract_fields(ACT, config)
    primary = config["models"]["llm_extraction"]["model"]
    assert [c["model"] for c in calls] == [primary, BACKUP]
    review, reason = review_requirement(1, profile_field_issues(fields, "rtk3"))
    assert review and BACKUP in reason and "пусты" in reason


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["empty", "wrong", "duplicate", "unverified", "partial"])
async def test_empty_money_cell_on_fallback(replies, tmp_path, kind):
    from test_financial_manager_report import (
        cell,
        payment_with_wrong_amounts,
        pdf_bytes,
        service,
    )

    calls, responses = replies
    path = tmp_path / "report.pdf"
    path.write_bytes(pdf_bytes(["native", "native"]))
    empty_cell = {"target_id": 1, "fact": {"value": None, "source": None, "reason": "unreadable"}}
    document = payment_with_wrong_amounts()
    table = document["current_payments"]["source"]["table"]
    paid = cell("25100.00", "25 100,00", 2, table, "Итого", "Сумма погашения")
    first = {"target_id": 1, "fact": paid}
    wrong = {"target_id": 999, "fact": paid}
    unverified = {"target_id": 1, "fact": {"value": "1.00", "source": None, "reason": None}}
    cells = {"empty": [empty_cell], "wrong": [wrong], "duplicate": [first, first],
             "unverified": [unverified], "partial": [first, wrong]}[kind]
    responses.extend([json.dumps(document), "broken", json.dumps({"cells": cells})])
    config = load_profile("financial_manager_report")
    fields = await service.extract_fields(str(path), config)
    primary = config["models"]["llm_extraction"]["model"]
    assert [c["model"] for c in calls] == [primary, primary, BACKUP]
    assert "target_id" in calls[1]["messages"][1]["content"]
    row = fields["current_payments"]["value"]["rows"][-1]
    if kind == "partial":
        assert row["paid_amount"] == "25100.00"
        assert not any(info.get("llm_failure") for info in fields.values() if isinstance(info, dict))
        return
    assert row["paid_amount"] is None and row["unpaid_balance"] is None
    review, reason = review_requirement(1, profile_field_issues(fields, "financial_manager_report"))
    assert review and primary in reason and BACKUP in reason
    if kind == "empty":
        assert "пусты" in reason


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["principal", "money", "total", "absent"])
async def test_empty_component_patch(replies, kind):
    from test_rtk3_regex_jev import ACT, MODEL_CLAIM, ORDER, PENALTY, service

    calls, responses = replies
    empty = {"items": [], "complete": False, "quote": ""}
    text = ACT
    if kind == "principal":
        claim = {**MODEL_CLAIM, "components": [PENALTY]}
        patch = {"claim_1_principal_debt": empty}
    elif kind == "money":
        claim = {**MODEL_CLAIM, "components_complete": False, "complete_categories": ["principal_debt"]}
        patch = {"claim_1_financial_sanctions": {**empty, "relation": "unknown"}}
    else:
        order = ORDER + (" Госпошлина не взыскивается." if kind == "absent" else " Взыскать госпошлину 5 руб.")
        text = "ОПРЕДЕЛИЛ:\n" + order
        claim = {**MODEL_CLAIM, "decision_quote": order}
        if kind == "absent":
            claim.update(components_complete=False, complete_categories=["principal_debt", "financial_sanctions"])
            patch = {"claim_1_pau_only_amount": {"items": [], "complete": True, "relation": "absent",
                                                "quote": "Госпошлина не взыскивается.", "total_scope": "without_duty"}}
        else:
            claim["included_total"] = {"value": "999 руб.", "quote": "изначально заявлено 999 руб."}
            patch = {"claim_1_included_total": {"amount": "", "scope": "unknown", "quote": ""}}
    responses.extend([json.dumps({"claims": [claim], "claims_complete": True}), "broken", json.dumps(patch)])
    config = load_profile("rtk3")
    fields = await service.extract_fields(text, config)
    primary = config["models"]["llm_extraction"]["model"]
    assert [c["model"] for c in calls] == [primary, primary, BACKUP]
    row, = fields["claims"]["value"]
    if kind == "principal":
        prompt = json.loads(calls[1]["messages"][1]["content"])
        before = prompt["rows_after_validation"][0]
        assert row["principal_debt"] is None
        assert all(row[name] == value for name, value in before.items() if value is not None)
        assert row["priority_queue"] == "3 очередь"
    else:
        assert row["principal_debt"] == "100.00"
    if kind == "absent":
        assert row["pau_only_amount"] == "0.00"
        assert not any(info.get("llm_failure") for info in fields.values() if isinstance(info, dict))
        return
    review, reason = review_requirement(1, profile_field_issues(fields, "rtk3"))
    assert review and BACKUP in reason and primary in reason and "пусты" in reason


@pytest.mark.asyncio
@pytest.mark.parametrize("vision", ["success", "failed", "unavailable"])
async def test_rtk_vision_precedes_clarification(monkeypatch, vision):
    from unittest.mock import AsyncMock

    from test_rtk_identity import response

    from ocr_platform.services import extraction_agent

    text = "Дело № А71-8761/2026, 500 руб."
    corrected = text + " кредитный договор"
    read = AsyncMock(return_value=None if vision == "unavailable" else corrected)
    monkeypatch.setattr(extraction_agent, "_correct_text_via_vision", read)
    good = vars(response("ООО Чужое", "1234567890").data)
    initial = {**good, "grounds": "прочее", "has_text_distortions": True}
    clarification = {"grounds": "кредитный договор", "confidence": 1, "reasoning": "ок"}
    later = {"success": [good], "failed": ["broken", "broken"], "unavailable": [clarification]}[vision]
    calls = agent_transport(monkeypatch, [initial, *later])
    config = load_profile("rtk")
    fields = await document_intel_service.simple_extract_fields(text, config, "rtk", "run", "doc", "test.pdf")
    read.assert_awaited_once()
    primary = config["models"]["llm_extraction"]["model"]
    assert [r["model"] for r in calls] == [primary, primary] + ([BACKUP] if vision == "failed" else [])
    assert fields["claims_amount"]["value"] == "500.00"
    if vision == "failed":
        review, reason = review_requirement(1, profile_field_issues(fields, "rtk"))
        assert review and BACKUP in reason and not fields.get("grounds", {}).get("value")
    else:
        assert fields["grounds"]["value"] == "кредитный договор"
    if vision == "success":
        assert fields["_raw_text"] == corrected


@pytest.mark.asyncio
@pytest.mark.parametrize("valid", [True, False])
async def test_report_patch_requires_requested_page(monkeypatch, replies, valid):
    from test_financial_manager_report import REPORT_TEXT, model_report, service

    calls, responses = replies
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}
    scans = [service.ReportPage(n, None, image) for n in (1, 2)]
    monkeypatch.setattr(service, "read_pdf", lambda path: scans)
    first = {"page": 1, "status": "readable", "text": REPORT_TEXT}
    wrong = {"pages": [{**first, "text": "replacement"}]}
    good = {**model_report(page=1), "pages": [{"page": 2, "status": "readable", "text": "Second page"}]}
    responses.extend([json.dumps({"pages": [first]}), json.dumps(wrong), json.dumps(good if valid else wrong)])
    config = load_profile("financial_manager_report")
    fields = await service.extract_fields("scan.pdf", config)
    primary = config["models"]["llm_extraction"]["model"]
    assert [c["model"] for c in calls] == [primary, primary, BACKUP]
    assert calls[1]["messages"] == calls[2]["messages"]
    assert REPORT_TEXT in fields["_raw_text"] and "replacement" not in fields["_raw_text"]
    assert fields["report_text_complete"]["value"] is valid
    if valid:
        assert "Second page" in fields["_raw_text"] and fields["case_number"]["value"]
    else:
        review, reason = review_requirement(1, profile_field_issues(fields, "financial_manager_report"))
        assert review and BACKUP in reason and primary in reason


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["code", "type", "choice"])
@pytest.mark.parametrize("profile", ["financial_manager_report", "rtk2"])
async def test_refusal_precedes_envelope_validation(monkeypatch, replies, profile, kind):
    body = {"code": {"code": "content_filter"}, "type": {"type": "refusal", "choices": []},
            "choice": {"choices": [None, {"finish_reason": "content_filter"}]}}[kind]
    if profile == "rtk2":
        calls = agent_transport(monkeypatch, [httpx.Response(200, json=body)])
    else:
        calls, responses = replies
        responses.append(httpx.Response(200, json=body))
    config = load_profile(profile)
    fields = await document_intel_service.simple_extract_fields(
        "Текст", config, profile, "run", "doc", "synthetic.txt", content_type="text",
    )
    review, reason = review_requirement(1, profile_field_issues(fields, profile))
    assert len(calls) == 1 and review and "отказ" in reason and BACKUP not in reason


@pytest.mark.asyncio
@pytest.mark.parametrize("amounts", [["Infinity"], ["-Infinity"], ["NaN"], [1e308, 1e308]], ids=["inf", "neg", "nan", "sum"])
async def test_rtk_nonfinite_amount(monkeypatch, amounts):
    from test_rtk_identity import response

    bad = {**vars(response("ООО Чужое", "1234567890").data), "amounts": amounts}
    calls = agent_transport(monkeypatch, ["broken", bad])
    config = load_profile("rtk")
    fields = await document_intel_service.simple_extract_fields("Дело № А71-8761/2026", config, "rtk", "run", "doc")
    assert [r["model"] for r in calls] == [config["models"]["llm_extraction"]["model"], BACKUP]
    assert fields["case_number"]["value"] == "А71-8761/2026"
    assert fields.get("claims_amount", {}).get("value") is None
    review, reason = review_requirement(1, profile_field_issues(fields, "rtk"))
    assert review and BACKUP in reason and "недопустимое число" in reason
