"""Exercise the real gateway and profile with a synthetic RouterAI transport."""

import json
from uuid import uuid4

import httpx
import pytest
from test_procedure_completion import (
    END,
    HEADER,
    HISTORY,
    MANAGER,
    RELEASE,
    START,
    evidence,
    fact,
)

from ocr_platform.config.settings import get_settings
from ocr_platform.observability import timeline
from ocr_platform.orchestration.router import load_profile
from ocr_platform.services import llm_gateway
from ocr_platform.services import procedure_completion as service
from ocr_platform.services.validation_service import review_requirement

ARGON = "google/gemini-4-argon"
DEEPSEEK = "deepseek/deepseek-v4.1-flash-1214"
TEXT = f"{HEADER}\n{HISTORY}\nОПРЕДЕЛИЛ:\n{START}\n{RELEASE}\n{MANAGER}\n{END}"
GOOD = json.dumps(evidence(), ensure_ascii=False)
BROKEN = '{"secret-marker": "незакрытая строка'
PROFILE = load_profile(service.PROFILE)


@pytest.fixture
def router(monkeypatch, tmp_path):
    replies, calls, events = [], [], []

    def respond(request):
        calls.append(json.loads(request.content))
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, httpx.Response):
            return reply
        choice = reply if isinstance(reply, dict) else {"message": {"content": reply}}
        return httpx.Response(200, json={"choices": [choice]})

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(**kw, transport=httpx.MockTransport(respond)))
    monkeypatch.setattr(llm_gateway, "_resolve_provider_credentials", lambda *a: ("test", "https://router.invalid"))
    monkeypatch.setattr(llm_gateway, "_log_llm_call_to_mlflow", lambda **kw: None)
    monkeypatch.setattr(get_settings(), "trace_dir", str(tmp_path))
    monkeypatch.setattr(timeline.trace_store, "append", lambda record, data: events.append((record, data)))
    with timeline.scope(str(uuid4())):
        yield replies, calls, events


async def extract():
    return await service.extract_fields(TEXT, PROFILE, document_id="doc", pipeline_run_id="run")


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [
    GOOD.replace('}, "', '} "', 1),
    GOOD[:-1] + ",\n}",
    "```json\n" + GOOD + "\n```",
], ids=["delimiter", "trailing", "fenced"])
async def test_repaired(router, bad):
    replies, calls, events = router
    replies.append(bad)
    fields = await extract()
    assert [c["model"] for c in calls] == [ARGON]
    assert fields["debtor_inn"]["value"] == "012345678901"
    assert not service.field_issues(fields, PROFILE)
    assert any(r["step_name"] == "json_repair" and r["status"] == "ok" for r, _ in events)
    assert any(r["step_name"] == "response" and data and b"choices" in data for r, data in events)
    assert "012345678901" not in str([r for r, _ in events])


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [
    BROKEN, "{}", "[]", "", GOOD.replace("0.98", "NaN", 1),
    GOOD.replace("Выбор", r"\ud800", 1),
    '{"document_type":null,' + GOOD[1:], GOOD.replace('}, "', '} "'),
    {"finish_reason": "length", "message": {"content": GOOD}},
    httpx.ReadTimeout("secret-marker"), httpx.Response(503), httpx.Response(200, text=GOOD[:-1] + ",}"),
    json.dumps({k: (fact() if isinstance(v, dict) else "") for k, v in evidence().items()}),
], ids=["broken", "schema", "array", "empty", "nan", "unicode", "duplicate", "limit",
        "length", "timeout", "503", "envelope", "nulls"])
async def test_fallback(router, bad):
    replies, calls, events = router
    replies.extend([bad, GOOD])
    fields = await extract()
    assert [c["model"] for c in calls] == [ARGON, DEEPSEEK]
    assert calls[0]["messages"] == calls[1]["messages"]
    assert calls[1]["messages"][1]["content"] == TEXT
    assert fields["case_number"]["model"] == DEEPSEEK
    assert not service.field_issues(fields, PROFILE)
    assert any(r["step_name"] == "completion_fallback" for r, _ in events)


@pytest.mark.asyncio
@pytest.mark.parametrize(("last", "detail"), [
    (BROKEN, "столбец"), ('{"secret-marker": 1}', "схем"), ("", "пуст"),
    (httpx.ReadTimeout("secret-marker"), "таймаут"), (httpx.Response(503), "503"),
], ids=["json", "schema", "empty", "timeout", "http"])
async def test_manual(router, last, detail):
    replies, calls, events = router
    replies.extend([BROKEN, last])
    fields = await extract()
    assert [c["model"] for c in calls] == [ARGON, DEEPSEEK]
    assert set(fields) == {"completion_result"}
    review, reason = review_requirement(0, service.field_issues(fields, PROFILE))
    assert review and ARGON in reason and DEEPSEEK in reason and "JSON" in reason
    assert detail in reason.split(DEEPSEEK)[1].lower() and "secret-marker" not in reason
    assert any(r["step_name"] == "completion_review" for r, _ in events)


@pytest.mark.asyncio
@pytest.mark.parametrize("recovered", [True, False])
async def test_partial(router, recovered):
    replies, calls, _ = router
    first = evidence()
    patch = json.dumps({"judicial_act_date": first["judicial_act_date"] if recovered else fact()})
    first["judicial_act_date"] = fact()
    replies.extend([json.dumps(first), BROKEN, patch])
    fields = await extract()
    assert [c["model"] for c in calls] == [ARGON, ARGON, DEEPSEEK]
    assert calls[1]["messages"] == calls[2]["messages"]
    assert fields["case_number"]["model"] == ARGON and fields["case_number"]["value"] == "А12-12345/2025"
    review, reason = review_requirement(1, service.field_issues(fields, PROFILE))
    if recovered:
        assert fields["judicial_act_date"]["model"] == DEEPSEEK and not review
    else:
        assert review and "judicial_act_date" in reason and DEEPSEEK in reason


@pytest.mark.asyncio
async def test_refusal_and_no_text(router):
    replies, calls, _ = router
    replies.append({"message": {"refusal": "secret-marker"}})
    fields = await extract()
    assert "отказ" in service.field_issues(fields, PROFILE)[0].message.lower()
    fields = await service.extract_fields(" ", PROFILE, document_id="doc", pipeline_run_id="run")
    assert "пуст" in service.field_issues(fields, PROFILE)[0].message
    assert len(calls) == 1


def test_non_extraction_request_keeps_strict_parser(router):
    replies, calls, _ = router
    replies.append(GOOD[:-1] + ",}")
    assert llm_gateway.call_llm_json_with_fallback(
        task_name="other", provider="router_ai", request_type="other", profile_id="other",
        timeout_seconds=1, models=[ARGON], system_prompt="", user_content=TEXT, response_schema={},
    ) is None
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_last_patch_failure(router):
    replies, calls, _ = router
    initial = evidence(judicial_act_date=fact())
    patch = json.dumps({"judicial_act_date": fact()})
    replies.extend([json.dumps(initial), patch, patch, BROKEN, BROKEN])
    fields = await extract()
    assert [c["model"] for c in calls] == [ARGON] * 4 + [DEEPSEEK]
    assert fields["case_number"]["value"] == "А12-12345/2025"
    review, reason = review_requirement(1, service.field_issues(fields, PROFILE))
    assert review and "judicial_act_date" in reason and "незакрытая строка" in reason


@pytest.mark.asyncio
async def test_missing_credentials(router, monkeypatch):
    _, calls, _ = router
    monkeypatch.setattr(llm_gateway, "_resolve_provider_credentials", lambda *a: (None, None))
    fields = await extract()
    assert not calls and "настроек" in service.field_issues(fields, PROFILE)[0].message


@pytest.mark.asyncio
async def test_repair_does_not_change_strings_or_bypass_evidence(router):
    replies, calls, _ = router
    payload = evidence(debtor_inn=fact("111111111111", START, "resolutive_part"))
    literal = 'Суд,} "текст": 123,] «пример»'
    payload["document_type"]["reasoning"] = literal
    replies.extend([BROKEN, json.dumps(payload)[:-1] + ",}"])
    fields = await extract()
    assert [c["model"] for c in calls] == [ARGON, DEEPSEEK]
    assert fields["document_type"]["reasoning"].startswith(literal)
    assert fields["debtor_inn"]["value"] is None
    assert review_requirement(1, service.field_issues(fields, PROFILE))[0]


@pytest.mark.asyncio
async def test_valid_incomplete_retries(router):
    replies, calls, _ = router
    initial = evidence(judicial_act_date=fact())
    patch = json.dumps({"judicial_act_date": fact()})
    replies.extend([json.dumps(initial)] + [patch] * 3)
    fields = await extract()
    assert [c["model"] for c in calls] == [ARGON] * 4
    assert fields["case_number"]["value"] == "А12-12345/2025"
    review, reason = review_requirement(1, service.field_issues(fields, PROFILE))
    assert review and "judicial_act_date" in reason


@pytest.mark.asyncio
async def test_reject_destructive_patch(router):
    replies, calls, _ = router
    initial = evidence(completion_result=fact())
    # This change would clear document_is_completion_act and completed_procedure_type.
    wrong = {"completion_result": fact(service.TRANSITION, START, "resolutive_part")}
    correct = {"completion_result": evidence()["completion_result"]}
    replies.extend(map(json.dumps, [initial, wrong, correct]))
    fields = await extract()
    assert [c["model"] for c in calls] == [ARGON, ARGON, DEEPSEEK]
    assert fields["document_is_completion_act"]["value"] is True
    assert fields["completed_procedure_type"]["value"] == "realization"
    assert fields["completion_result"]["model"] == DEEPSEEK
    assert not service.field_issues(fields, PROFILE)
