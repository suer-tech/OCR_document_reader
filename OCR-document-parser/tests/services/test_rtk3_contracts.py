"""Contract reconciliation at the real extraction boundary with offline provider replies."""
import json
import re
from decimal import Decimal
from threading import Event
from types import SimpleNamespace

import pytest
from test_rtk3_joint_total import DEBT, JOINT, REFS, answer, joint_answer
from test_rtk3_review_regressions import claim

from ocr_platform.orchestration.router import load_profile
from ocr_platform.services import rtk3_contracts as contracts
from ocr_platform.services import rtk3_regex_jev as service
from ocr_platform.services.rtk3_gemini_prompts import CLAIM_RULES
from ocr_platform.services.rtk3_validation import rtk3_issues
from ocr_platform.services.validation_service import (
    profile_field_issues,
    review_requirement,
)

pytestmark = pytest.mark.asyncio


def sample():
    data = joint_answer()
    for row, ref in zip(data["claims"], REFS):
        _, number, _, date = ref.split()
        row["contract"] = {"name": "кредитным договорам", "number": number, "date": date, "quote": ref}
    return data


async def extract(monkeypatch, data, decisions=(), *, order=None, review_calls=None, review_decision=None,
                  request_log=None, **replies):
    calls = []
    scores = None if callable(decisions) else iter(decisions)
    order = order or data["claims"][0]["decision_quote"]

    def gateway(**kwargs):
        kind = kwargs["request_type"]
        if request_log is not None:
            request_log.append(kind)
        if kind == "rtk3_components":
            properties = kwargs["response_schema"]["json_schema"]["schema"]["properties"]
            assert {"amount_allocation", "amount_allocation_quote"} <= properties.keys()
            return SimpleNamespace(parsed=data)
        if kwargs["task_name"] == "rtk3_contract_verification":
            state = kwargs["decisions_state"]
            assert order in state["document"] and kwargs["single_attempt"]
            questions = kwargs["decisions_questions"]
            schema = json.dumps(kwargs["response_schema"], ensure_ascii=False)
            assert "Т-123" not in schema and DEBT not in schema and "01.01.2020" not in schema
            calls.append((list(questions), state["fields"]))
            values = decisions(state["fields"]) if scores is None else next(scores, "unexpected")
            assert values != "unexpected", calls
            if values is None:
                raise TimeoutError
            if values == "refused":
                kwargs["failure_details"]["code"] = "provider_refusal"
                return None
            if values == "stop":
                service.refusal_signal.get().set()
                values = (.5, .5)
            return SimpleNamespace(parsed={"answers": {k: {"type": "noul", "noul": v}
                                                      for k, v in zip(questions, values)}})
        if kind == "rtk3_evidence_clarification":
            questions = json.loads(kwargs["user_content"])["clarifications"]
            calls.append((list(questions), next(iter(questions.values()))))
            if replies.get("timeout"):
                raise TimeoutError
            assert kwargs["retry_before"] > 0
            return SimpleNamespace(parsed=replies, winner_model=service.FALLBACK_MODEL)
        assert kind not in {"rtk3_principal_retry", "rtk3_money_clarification"}
        return None

    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    monkeypatch.setattr(service, "dadata_party_suggestions", lambda *_: [])
    text = "ОПРЕДЕЛИЛ:\n" + order + " Определение может быть обжаловано."
    profile = load_profile("rtk3")
    if review_calls is None:
        return await service.extract_fields(text, profile), calls

    def decision(**kwargs):
        review_calls.append(kwargs["decisions_state"]["fields"])
        if review_decision:
            return review_decision(**kwargs)
        return SimpleNamespace(parsed={"answers": {"pau_only_amount": {"type": "noul", "noul": .94}}})

    monkeypatch.setattr(service.field_review, "request_decision", decision)
    monkeypatch.setattr(service.field_review, "request_presence", lambda **kw: SimpleNamespace(parsed={
        "answers": {k: {"type": "noul", "noul": .01} for k in kw["decisions_questions"]}}))
    review = service.field_review.Review(text, profile, "rtk3", "run", "doc")
    token = service.field_review.current.set(review)
    try:
        return await review.finish(await service.extract_fields(text, profile)), calls
    finally:
        service.field_review.current.reset(token)


@pytest.mark.parametrize("direction", ["match", "regex", "model", "absent_date", "full_heading"])
async def test_seventeen(monkeypatch, direction):
    refs = [f"от 01.01.2020 № {100 + i}" for i in range(17)]
    heading = "эмиссионного контракта" if direction == "full_heading" else "эмиссионному контакту"
    prefix = "договору на предоставление возобновляемой кредитной линии путем подписания " if direction == "full_heading" else ""
    order = JOINT.replace("кредитным договорам " + ", ".join(REFS),
                          f"{prefix}{heading} {refs[0]}, по договорам " + ", ".join(refs[1:]))
    data = answer(order, refs)
    data["document_included_total"].update(amount=DEBT, scope="without_duty")
    for i, row in enumerate(data["claims"]):
        row["priority_queue"]["quote"] = "третью очередь"
        row["contract"] = {"name": "договорам" if i else heading, "number": str(100 + i),
                               "date": "01.01.2020", "quote": refs[i]}
    if direction == "absent_date":
        data["claims"][0]["contract"].pop("date")
    if direction == "regex":
        original = contracts.references
        monkeypatch.setattr(contracts, "references", lambda act: {k: v for k, v in original(act).items() if k != "100"})
    omitted = data["claims"].pop(0) if direction == "model" else None
    if omitted:
        omitted = {k: v for k, v in omitted.items() if k in contracts.ObligationEvidence.model_fields}
    fields, calls = await extract(monkeypatch, data, [(.95, .95)], missing_contract=omitted)
    rows = fields["claims"]["value"]
    assert len(rows) == 17 and {r["contract_number"] for r in rows} == {str(i) for i in range(100, 117)}
    assert fields["claims"]["extraction_route"] == ("merged_evidence" if omitted else "gemini_argon")
    assert all(r["claimed_amount"] is None and r["priority_queue"] == "3 очередь" for r in rows)
    assert fields["total_claimed_amount"]["value"] == "120000.00"
    assert not fields["claims"].get("validation_issue")
    assert [q for q, _ in calls] == {"match": [], "absent_date": [], "full_heading": [], "regex": [["included", "in_total"]],
                                      "model": [["included", "in_total"], ["missing_contract"]]}[direction]
    if calls:
        assert calls[0][1]["contract"]["number"] == "100"


@pytest.mark.parametrize("mode", ["rejected", "contradiction", "uncertain", "no_quote", "outside",
                                  "timeout", "retry", "incomplete", "duplicate", "unclear_link"])
async def test_one_disputed_row(monkeypatch, mode):
    data = sample()
    data["claims"][0]["contract"]["date"] = "02.02.2021"
    if mode == "duplicate":
        data["claims"][1]["contract"] = data["claims"][0]["contract"]
    scores = {"rejected": [(.1, .1)], "contradiction": [(.1, .95)], "uncertain": [(.5, .95)],
              "no_quote": [(.95, .5)], "outside": [(.9, .1), (.9, .1)], "timeout": [None, None],
              "retry": [None, (.9, .9)], "incomplete": [(.9,), (.9, .9)], "duplicate": [(.9, .9), (.1, .1)],
              "unclear_link": [(.5, .5)]}
    link = {"included": True, "in_total": None if mode == "unclear_link" else True,
            "quote": "нет" if mode == "no_quote" else JOINT}
    fields, calls = await extract(monkeypatch, data, scores[mode], link=link)
    assert calls[0][0] == ["included", "in_total"]
    assert calls[0][1]["contract"]["number"] == "Т-123"
    assert len(fields["claims"]["value"]) == 2
    if mode == "duplicate":
        assert [row["contract_number"] for row in fields["claims"]["value"]] == ["Т-123", "Т-123"]
        assert "Дублирующиеся строки обязательства" in fields["claims"]["validation_issue"]
    if mode in {"contradiction", "uncertain", "no_quote", "unclear_link"}:
        assert calls[1][0] == ["link"]
    if mode == "outside":
        assert calls[1][0] == ["common", "individual"]
        assert "Не сверены обязательства за пределами напечатанного итога" in fields["claims"]["validation_issue"]
        assert fields["claims"]["evidence"]["document_included_total"]["amount"] == DEBT
    if mode in {"timeout", "retry", "incomplete"}:
        assert len(calls) == 2 and calls[0] == calls[1]
    if mode in {"timeout", "rejected"}:
        assert fields["claims"]["evidence"]["contract_proposals"] == [data["claims"][0]["contract"]]
        assert "contract_proposals" not in service.field_review.public_evidence("rtk3", "claims", fields["claims"])
    if mode not in {"duplicate", "outside"}:
        assert fields["total_claimed_amount"]["value"] == "120000.00"
    if mode in {"contradiction", "uncertain", "retry", "incomplete"}:
        assert not fields["claims"].get("validation_issue")
    else:
        assert fields["claims"]["validation_issue"]


@pytest.mark.parametrize("scores", [(.1, .1), (.9, .9), (.9, .1), (.5, .9)])
async def test_regex_only(monkeypatch, scores):
    data = sample()
    data["claims"].pop()
    fields, calls = await extract(monkeypatch, data, [scores])
    assert calls[0][1]["contract"]["number"] == "456"
    assert [r["contract_number"] for r in fields["claims"]["value"]] == ["Т-123"]
    assert len(calls) == (1 if scores[0] == .1 else 2)
    if scores[0] != .1:
        assert "456" in fields["claims"]["validation_issue"]
        assert fields["pledge_resolution"]["value"] is None
        assert fields["secured_by_pledge"]["value"] is None
        assert any(i.field_name == "claims" for i in rtk3_issues(fields))
        if scores == (.9, .9):
            assert fields["total_claimed_amount"]["value"] == "120000.00"
            assert fields["total_claimed_amount"]["extraction_route"] == "document_included_total"
            assert fields["claims"]["evidence"]["document_included_total"]["amount"] == DEBT
        else:
            assert fields["total_claimed_amount"]["value"] is None
    assert fields["claims"]["extraction_route"] == "gemini_argon"


@pytest.mark.parametrize("mode", ["unknown", "absent", "bad_quote", "uncertain", "unavailable", "neither",
                                  "individual", "partial", "shared_conflict"])
async def test_group_only(monkeypatch, mode):
    data = sample()
    data["amount_allocation"] = "unknown"
    if mode == "absent":
        data.pop("amount_allocation")
    if mode == "bad_quote":
        data.update(amount_allocation="shared", amount_allocation_quote="нет")
    if mode == "shared_conflict":
        data.update(amount_allocation="shared")
        data["claims"][0]["included_total"] = {"value": DEBT, "quote": JOINT}
    if mode in {"individual", "partial"}:
        data.update(amount_allocation=mode)
    scores = {"uncertain": [(.5, .1)], "unavailable": [None, None], "neither": [(.1, .1)],
              "individual": [(.1, .9)], "partial": [(.9, .9)]}
    fields, calls = await extract(monkeypatch, data, scores.get(mode, [(.9, .1)]))
    assert calls[0][0] == ["common", "individual"]
    if mode in {"individual", "partial"}:
        assert calls[1][0] == ["amounts"]
    if mode in {"absent", "bad_quote", "unknown"}:
        assert fields["total_claimed_amount"]["value"] == "120000.00"
        assert not fields["claims"].get("validation_issue")
    else:
        assert fields["claims"]["validation_issue"]
        assert fields["claims"]["evidence"]["document_included_total"]["amount"] == DEBT


@pytest.mark.parametrize("score", [.9, .5, .1])
async def test_without_printed_total(monkeypatch, score):
    order = JOINT.replace(f"в сумме {DEBT}, из которых:", "в размере")
    data = answer(order)
    data["document_included_total"] = None
    for row in data["claims"]:
        row["priority_queue"]["quote"] = "третью очередь"
    data["claims"][0]["contract"] = sample()["claims"][0]["contract"] | {"name": "договору"}
    fields, calls = await extract(monkeypatch, data, [(score,)], link={
        "included": True, "in_total": None, "quote": order})
    assert [q for q, _ in calls] == ([["included"], ["link"]] if score == .5 else [["included"]])
    assert "amount" not in calls[0][1]
    if score == .1:
        assert "Т-123" in fields["claims"]["validation_issue"]
        assert fields["claims"]["evidence"]["contract_proposals"] == [data["claims"][0]["contract"]]
    else:
        assert not fields["claims"].get("validation_issue")
    assert fields["total_claimed_amount"]["value"] == "120000.00"
    assert fields["total_claimed_amount"]["extraction_route"] == "document_components"


@pytest.mark.parametrize("mode", ["individual", "partial", "conflict", "bad_patch", "outside", "bad_partial",
                                  "partial_timeout", "partial_conflict", "clipped_conflict", "amount_timeout",
                                  "disagreement", "component_as_total"])
async def test_targeted_distribution(monkeypatch, mode):
    parts = [f"{ref} в размере {amount} руб." for ref, amount in zip(REFS, (100, 20))]
    partial = mode in {"partial", "bad_patch", "bad_partial", "partial_timeout", "partial_conflict", "clipped_conflict",
                       "component_as_total"}
    order = ("Включить в третью очередь реестра требование ООО «Пример» в общей сумме "
             + ("100" if mode in {"outside", "bad_partial"} else "121" if mode in {"conflict", "disagreement"} else "120")
             + " руб. по кредитным договорам " + parts[0] + ", по кредитным договорам "
             + (REFS[1] if partial else parts[1]))
    if mode in {"partial_conflict", "clipped_conflict", "component_as_total"}:
        order = order.replace("120 руб.", "120 руб., из которых 110 руб. — основной долг, 11 руб. — проценты,")
    if mode == "component_as_total":
        order = order.replace("в общей сумме", "в сумме")
    data = answer(order)
    data.update(uncertainty="", amount_allocation="partial" if partial else "individual")
    data["document_included_total"].update(amount=order.split("сумме ")[1].split(" руб.")[0] + " руб.", scope="without_duty")
    if mode == "clipped_conflict":
        data["document_included_total"]["quote"] = order.split(", из которых")[0]
    if mode == "component_as_total":
        data["document_included_total"]["amount"] = "110 руб."
    for row, ref in zip(data["claims"], sample()["claims"]):
        row["contract"] = ref["contract"]
        row["priority_queue"]["quote"] = "третью очередь"
    data["claims"][0].update(breakdown_quote=parts[0], components_complete=True, total_scope="without_duty",
                             included_total={"value": "100 руб.", "quote": parts[0]})
    patch = {"number": "456", "quote": parts[1], "components_complete": True, "components": [],
                 "included_total": {"value": "20 руб.", "quote": parts[1]}, "total_scope": "without_duty"}
    scores = [(.9, .1) if partial or mode == "disagreement" else (.1, .9)]
    if mode in {"bad_patch", "amount_timeout"}:
        scores = [(.9, .9)]
    if mode == "partial_timeout":
        scores = [None, None]
    if mode == "outside":
        data["claims"][1]["contract"]["date"] = "01.01.2020"
        scores.insert(0, (.95, .1))
    fields, calls = await extract(monkeypatch, data, scores, timeout=mode == "amount_timeout",
                                  amounts=[patch, patch | {"number": "Т-123"}])
    assert calls[int(mode == "outside")] == (["common", "individual"], {"numbers": ["456"]})
    if mode == "disagreement":
        assert len(calls) == 1
        assert [r["claimed_amount"] for r in fields["claims"]["value"]] == ["100.00", None]
        assert fields["total_claimed_amount"]["value"] == "121.00"
        assert any("полную разбивку" in i.message for i in rtk3_issues(fields))
        return
    expected_route = "gemini_argon" if partial or mode == "amount_timeout" else "merged_evidence"
    assert fields["claims"]["extraction_route"] == expected_route
    if not partial or mode == "bad_patch":
        assert calls[-1][1]["numbers"] == ["456"]
    rows = fields["claims"]["value"]
    assert [r["claimed_amount"] for r in rows] == ["100.00", None if partial or mode == "amount_timeout" else "20.00"]
    if mode == "component_as_total":
        assert fields["total_claimed_amount"]["value"] is None
        assert fields["claims"]["evidence"]["document_included_total"]["amount"] == "110 руб."
        assert any(all(n in issue.message for n in ("110.00", "120.00", "121.00")) for issue in rtk3_issues(fields))
    elif mode == "bad_partial":
        assert fields["total_claimed_amount"]["value"] is None
        assert "частичной разбивке" in fields["claims"]["validation_issue"]
    elif mode == "conflict":
        assert "расходится" in fields["claims"]["validation_issue"]
        assert fields["claims"]["evidence"]["document_included_total"]["amount"] == "121 руб."
        assert fields["total_claimed_amount"]["value"] == "120.00"
    else:
        assert fields["total_claimed_amount"]["value"] == "120.00"
        issues = [i for i in rtk3_issues(fields) if i.field_name.startswith(("claims", "total_claimed"))]
        if mode == "bad_patch":
            assert len(issues) == 1 and "цитаты с недостающими суммами" in issues[0].message
        elif mode == "partial_timeout":
            assert len(issues) == 1 and "JEV недоступен" in issues[0].message
            assert len(calls) == 2 and calls[0] == calls[1]
        elif mode == "amount_timeout":
            assert len(issues) == 1 and "Не получен ответ" in issues[0].message
        elif mode in {"partial_conflict", "clipped_conflict"}:
            assert len(calls) == 1 and calls[0][1]["numbers"] == ["456"]
            assert len(issues) == 1 and "121.00" in issues[0].message and "120.00" in issues[0].message
        else:
            assert not issues
        if partial:
            fields["claims"]["evidence"]["individual_contracts"] = []
            assert any(i.field_name == "total_claimed_amount" for i in rtk3_issues(fields))
            fields["claims"]["evidence"]["individual_contracts"] = ["456"]
            assert any(i.field_name == "total_claimed_amount" for i in rtk3_issues(fields))


async def test_single_number(monkeypatch):
    from test_rtk3_regex_jev import MODEL_CLAIM, ORDER
    data = {"claims_complete": True, "claims": [MODEL_CLAIM | {"contract": {
        "name": "кредитному договору", "number": "1406/ПК", "quote": "№ 1406/ПК от 21.11.2025",
        "date": "21.11.2025",
    }}]}
    fields, calls = await extract(monkeypatch, data)
    assert not calls
    assert fields["claims"]["value"][0]["contract_number"] == "1406/ПК"
    assert fields["total_claimed_amount"]["value"] == "108.00"
    assert data["claims"][0]["decision_quote"] == ORDER


async def test_refusal_prevents_retry(monkeypatch):
    import asyncio

    data = sample()
    data["claims"][0]["contract"]["date"] = None
    data["claims"][0]["contract"]["name"] = "договору"
    signal = asyncio.Event()
    signal.set()
    token = service.refusal_signal.set(signal)
    try:
        fields, calls = await extract(monkeypatch, data)
    finally:
        service.refusal_signal.reset(token)
    assert not calls
    assert "Т-123" in fields["claims"]["validation_issue"]


async def test_compact_answers_by_key(monkeypatch):
    profile = load_profile("rtk3")
    keys = [f"claim_{i}_{key}" for i in range(1, 18) for key in ("financial_sanctions", "pau_only_amount")]
    types = dict.fromkeys(keys, (service.NullableValue[service.MoneyClarification], ...))
    assert service._by_key({}, types) == {}
    value = {"items": [], "complete": True, "quote": JOINT, "relation": "absent"}

    def gateway(**kwargs):
        assert json.loads(kwargs["user_content"])["requested_keys"] == keys
        prompt = kwargs["system_prompt"]
        assert sorted(re.findall(r"claim_\d+_\w+", prompt)) == sorted(keys)
        assert all(prompt.count(CLAIM_RULES[k]) == 1 for k in ("financial_sanctions", "pau_only_amount"))
        assert list(kwargs["response_schema"]["json_schema"]["schema"]["properties"]) == ["answers"]
        return SimpleNamespace(parsed={"answers": [
            {"key": keys[-1], "value": value}, {"key": keys[0], "value": value},
            {"key": keys[0], "value": None}, {"key": "other", "value": None}, {}, {"key": keys[0], "value": value},
        ]})

    monkeypatch.setattr(service, "call_llm_json_with_fallback", gateway)
    answer = await service._gemini(JOINT, profile["models"]["llm_extraction"], {}, types, [], {},
                                   money_questions=dict.fromkeys(keys))
    assert list(answer) == [keys[-1]] and answer[keys[-1]].relation == "absent"


@pytest.mark.parametrize("mode", ["refused", "deadline", "stop", "clarify_timeout", "limit", "unavailable"])
async def test_contract_request_limits(monkeypatch, mode):
    data = sample()
    if mode == "limit":
        monkeypatch.setattr(contracts, "MAX_DECISIONS", 1)
    for row in data["claims"]:
        row["contract"]["name"] = "договору"
    signal = Event()
    event = service.refusal_signal.set(signal)
    limit = service.field_review.deadline.set(0 if mode == "deadline" else None)
    try:
        replies = {"refused": ["refused", None], "deadline": [], "stop": ["stop"],
                   "clarify_timeout": [(.5, .5), (.9, .9)], "limit": [(.9, .9)], "unavailable": [None, None]}
        fields, calls = await extract(monkeypatch, data, replies[mode], timeout=True)
    finally:
        service.field_review.deadline.reset(limit)
        service.refusal_signal.reset(event)
    assert len(calls) == {"refused": 2, "deadline": 0, "stop": 1, "clarify_timeout": 3,
                          "limit": 1, "unavailable": 2}[mode]
    assert signal.is_set() == (mode in {"refused", "stop"})
    issue = fields["claims"]["validation_issue"]
    if mode == "limit":
        assert "456" in issue and "лимит" in issue and "Т-123" not in issue
    else:
        assert "Т-123" in issue
    if mode == "unavailable":
        assert "456" in issue and "остановлена" in issue
    assert fields["total_claimed_amount"]["value"] == "120000.00"


@pytest.mark.parametrize("deadline", [100, 102, "refusal", "refusal_no_details"])
async def test_expired_clarification_does_not_start_backup(monkeypatch, deadline):
    import httpx

    from ocr_platform.services import llm_gateway

    calls = []
    signal = Event()

    def respond(self, request):
        calls.append(json.loads(request.content)["model"])
        if isinstance(deadline, str):
            signal.set()
        monkeypatch.setattr(llm_gateway, "monotonic", lambda: 101)
        return httpx.Response(503, json={"error": "unavailable"})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    monkeypatch.setattr(llm_gateway, "monotonic", lambda: 99)
    monkeypatch.setattr(llm_gateway, "_log_llm_call_to_mlflow", lambda **kwargs: None)
    monkeypatch.setattr(llm_gateway, "_resolve_provider_credentials", lambda *args: ("test", "https://router.invalid"))
    token = service.refusal_signal.set(signal)
    details = {}
    try:
        result = llm_gateway.call_llm_json_with_fallback(
            task_name="rtk3_gemini_missing_fields", provider="router_ai", request_type="rtk3_evidence_clarification",
            profile_id="rtk3", timeout_seconds=1, models=["test-primary", service.FALLBACK_MODEL], system_prompt="",
            user_content="", response_schema={}, retry_before=100 if isinstance(deadline, str) else deadline,
            failure_details=None if deadline == "refusal_no_details" else details)
    finally:
        service.refusal_signal.reset(token)
    assert result is None
    assert calls == (["test-primary", service.FALLBACK_MODEL] if deadline == 102 else ["test-primary"])
    if deadline == "refusal":
        assert details["code"] == "provider_refusal"


async def test_amount_allocation_alone_does_not_suppress_fallback(monkeypatch):
    import httpx
    from test_profile_recovery import BACKUP

    from ocr_platform.services import document_intel_service, llm_gateway

    calls = []
    empty = {"claims": [], "claims_complete": False, "amount_allocation": "unknown",
             "amount_allocation_quote": JOINT, "uncertainty": ""}
    def respond(self, request):
        body = json.loads(request.content)
        if "questions" in body:
            return httpx.Response(200, json={"answers": {}})
        calls.append(body["model"])
        message = {"content": json.dumps(empty if len(calls) == 1 else sample())}
        return httpx.Response(200, json={"choices": [{"message": message, "finish_reason": "stop"}]})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    monkeypatch.setattr(llm_gateway, "_log_llm_call_to_mlflow", lambda **kwargs: None)
    monkeypatch.setattr(llm_gateway, "_resolve_provider_credentials", lambda *args: ("test", "https://router.invalid"))
    monkeypatch.setattr(service, "dadata_party_suggestions", lambda *_: [])
    profile = load_profile("rtk3")
    fields = await document_intel_service.simple_extract_fields(
        "ОПРЕДЕЛИЛ:\n" + JOINT + " Определение может быть обжаловано.", profile, "rtk3", "run", "doc")
    assert calls[:2] == [profile["models"]["llm_extraction"]["model"], BACKUP]
    assert fields["claims"]["extraction_route"] == "deepseek"
    assert fields["total_claimed_amount"]["value"] == "120000.00"


async def test_contract_clarifications_keep_document_out_of_mlflow(monkeypatch):
    from contextlib import nullcontext

    from ocr_platform.services import llm_gateway

    logged = []
    monkeypatch.setattr(llm_gateway.timeline, "active", lambda: False)
    monkeypatch.setattr(llm_gateway, "mlflow_run", lambda *_: nullcontext())
    for name in ("mlflow_log_metric", "mlflow_set_tag", "mlflow_log_param", "mlflow_log_text"):
        monkeypatch.setattr(llm_gateway, name, lambda *args: logged.append(args))
    for task, kind in (("rtk3_gemini_missing_fields", "rtk3_evidence_clarification"),
                       ("rtk3_contract_verification", "decisions"), ("rtk3_regex_verification", "decisions")):
        logged.clear()
        llm_gateway._log_llm_call_to_mlflow(
            task_name=task, provider="router_ai", request_type=kind, profile_id="rtk3", winner_model="test",
            system_prompt="private-marker", user_content="private-marker", response_schema={"private-marker": {}},
            attempts=[{"model": "test", "status": "ok", "response": "private-marker"}],
            token_usage=None, avg_total_tokens=None, tags={"x": "private-marker"}, params={"y": "private-marker"})
        assert ("request_type", kind) in logged and "private-marker" not in repr(logged)


@pytest.mark.parametrize("first_number", ["0101 P 223344", "0101 223344"], ids=["indexed", "numeric"])
async def test_composite_contract_individual_amounts(monkeypatch, first_number):
    creditor = "ООО «Пример»"
    separate = f"Выделить в отдельное производство требование {creditor} по договору №303 от 05.06.2022."
    rows = []
    for name, marker, number, date, debt, penalty, fee, total in (
        ("эмиссионного контракт", "№", first_number, "01.02.2020", 100, 10, 3, 110),
        ("договору", "№ №", "202", "03.04.2021", 200, 20, 5, 221),
    ):
        ref = f"{marker}{number} от {date}"
        principal = f"{debt} руб. основного долга"
        sanction = f"{penalty} руб. неустойки"
        duty = f"{fee} руб. государственной пошлины при подаче заявления"
        if number == "202":
            duty += ", уплаченной платежным поручением №82"
        part = (f"{name} {ref} в размере {total} руб., из которых {principal}, {sanction}, а также {duty}")
        row = claim("", f"{total} руб.")
        row.update(contract={"name": name, "number": number, "date": date, "quote": ref},
                   breakdown_quote=part, included_total={"value": f"{total} руб.", "quote": part}, components=[
                       {"kind": "principal", "amount": f"{debt} руб.", "quote": principal},
                       {"kind": "sanction", "amount": f"{penalty} руб.", "quote": sanction},
                       {"kind": "duty", "amount": f"{fee} руб.", "quote": duty},
                   ])
        rows.append(row)
    order = (f"Включить в третью очередь реестра требование {creditor} в размере _____ руб., в том числе:\n"
             f"- по договору на предоставление возобновляемой кредитной линии путем подписания "
             f"{rows[0]['breakdown_quote']};\n- по {rows[1]['breakdown_quote']}.")
    for row in rows:
        row.update(decision_quote=order, salary_quote=order)
    data = {"claims_complete": True, "claims": rows, "amount_allocation": "individual",
            "amount_allocation_quote": order, "uncertainty": "", "creditor": {"value": creditor, "quote": creditor}}
    missing = {k: v for k, v in rows[0].items() if k in contracts.ObligationEvidence.model_fields}
    patch = {"number": first_number, "quote": rows[0]["breakdown_quote"], "components_complete": True,
             "components": rows[0]["components"][:2], "included_total": rows[0]["included_total"],
             "total_scope": "without_duty"}

    def scores(state):
        if "numbers" in state:
            return .36, .94
        return ({first_number: .97, "202": .96, "303": .29, "0101": .84}[state["contract"]["number"]],)

    def review_decision(**kwargs):
        return SimpleNamespace(parsed={"answers": {
            key: {"type": "noul", "noul": {"pledge_resolution": .33, "included_total": .91}[key]}
            for key in kwargs["decisions_questions"]}})

    allocations, evidence, reviews = [], [], []
    reconcile, build = contracts.reconcile, service.build_fields

    async def observe(*args, **kwargs):
        result = await reconcile(*args, **kwargs)
        allocations.append(result)
        return result

    def observe_build(document, *args, **kwargs):
        evidence.append(document)
        return build(document, *args, **kwargs)

    monkeypatch.setattr(contracts, "reconcile", observe)
    monkeypatch.setattr(service, "build_fields", observe_build)
    fields, calls = await extract(monkeypatch, data, scores, order=separate + "\n" + order, review_calls=reviews,
                                  review_decision=review_decision, missing_contract=missing, amounts=[patch])
    allocation, = allocations
    summary = fields["claims"]
    issues = profile_field_issues(fields, "rtk3")
    checks = summary["field_verifications"]
    assert checks["claims/1/included_total"]["accepted"]
    assert summary["value"][1]["included_total"] == "221 руб."
    arithmetic = [i for i in issues if i.field_name == "claims" and "Компоненты не совпадают" in i.message]
    assert arithmetic and review_requirement(1.0, arithmetic)[0]
    for index in (0, 1):
        path = f"claims/{index}/pledge_resolution"
        assert not checks[path]["accepted"]
        pledge = [i for i in issues if i.field_name == path]
        assert pledge and review_requirement(1.0, pledge)[0]
    assert [c.contract.model_dump() for c in evidence[-1].claims] == [r["contract"] for r in rows]
    assert fields["creditor"]["value"] == creditor
    assert fields["secured_by_pledge"]["value"] is None
    keys = ("contract_number", "principal_debt", "financial_sanctions", "pau_only_amount", "priority_queue")
    assert [tuple(r[k] for k in keys) for r in summary["value"]] == [
        (first_number, "100.00", "10.00", "3.00", "3 очередь"),
        ("202", "200.00", "20.00", "5.00", "3 очередь"),
    ]
    assert allocation.individual == {0, 1}, (allocation, [q for q, _ in calls], fields["total_claimed_amount"]["value"])
    assert not allocation.missing and not allocation.covered_without_row and not allocation.proposals
    assert not allocation.issues and not summary.get("evidence", {}).get("contract_proposals")
    assert all(q == ["included"] and state["contract"]["number"] in {"303", "202"} for q, state in calls)
    assert evidence[-1].claims_complete
    assert "пропущенная строка" not in summary["validation_issue"]
    assert "привязка индивидуальных сумм" not in summary["validation_issue"]
    net = [Decimal(r["principal_debt"]) + Decimal(r["financial_sanctions"]) for r in summary["value"]]
    assert [r["claimed_amount"] for r in summary["value"]] == [format(value, ".2f") for value in net]
    assert fields["total_claimed_amount"]["value"] == format(sum(net), ".2f")


async def mixed_duty_fields(monkeypatch):
    creditor = "ООО «Пример»"
    separate = (f"Выделить в отдельное производство обеспеченное залогом требование {creditor} "
                "по договору №303 от 05.06.2022.")
    order = f"Включить в третью очередь реестра требование {creditor} в размере _____ руб., в том числе:"
    rows = []
    for name, marker, number, date, total, parts in (
        ("договору на предоставление кредитной линии путем подписания эмиссионного контракт",
         "№", "0101 P 223344", "01.02.2020", "115 руб.", [
             ("principal", "100", "– просроченный основной долг"),
             ("interest", "10", "– просроченные проценты"),
             ("sanction", "1,25", "– неустойка за просроченный основной долг"),
             ("sanction", "0,75", "– неустойка за просроченные проценты"),
             ("contract_cost", "3", "– госпошлина"),
         ]),
        ("договору", "№ №", "202", "03.04.2021", "219 руб.", [
            ("principal", "200", "– просроченный основной долг"),
            ("interest", "9,75", "– просроченные проценты"),
            ("interest", "5,25", "– просроченные проценты на просроченный основной долг"),
            ("sanction", "1,50", "– неустойка за просроченный основной долг"),
            ("sanction", "2,50", "– неустойка за просроченные проценты"),
            ("contract_cost", "6", "расходов по оплате государственной пошлины"),
        ]),
    ):
        ref = f"по {name} {marker}{number} от {date}"
        heading = f"{ref} в размере {total}"
        components = [{"kind": kind, "amount": f"{amount} руб.", "quote": f"{amount} руб. {label}"}
                      for kind, amount, label in parts]
        quotes = [item["quote"] for item in components]
        if number == "202":
            quotes[-1] = f"а также {quotes[-1]}, уплаченной платежным поручением №82 от 07.08.2023."
        else:
            quotes[-1] += ";"
        breakdown = f"- {heading}, из которых " + ", ".join(quotes)
        order += "\n" + breakdown
        row = claim(order, total)
        row.update(contract={"name": name, "number": number, "date": date, "quote": ref},
                   breakdown_quote=breakdown, total_scope="with_duty", components=components,
                   complete_categories=["principal_debt", "financial_sanctions", "pau_only_amount"],
                   included_total={"value": total, "quote": heading}, salary_quote=breakdown)
        rows.append(row)
    data = {"claims_complete": True, "claims": rows, "document_included_total": None,
            "amount_allocation": "individual", "amount_allocation_quote": order, "uncertainty": "",
            "creditor": {"value": creditor, "quote": creditor}}
    text = (separate + "\n" + order + "\nТребования в части неустойки и государственной пошлины "
            "учитываются отдельно после погашения основной суммы задолженности и процентов.")
    allocations, requests, questions = [], [], []
    reconcile, build = contracts.reconcile, service.build_fields

    def observe_build(document, *args, **kwargs):
        assert document.claims_complete
        assert [c.contract.model_dump() for c in document.claims] == [r["contract"] for r in rows]
        return build(document, *args, **kwargs)

    monkeypatch.setattr(service, "build_fields", observe_build)

    async def observe(*args, **kwargs):
        result = await reconcile(*args, **kwargs)
        allocations.append(result)
        return result

    def decision(**kwargs):
        key, = kwargs["decisions_questions"]
        questions.append(key)
        assert key in ("pledge_resolution", "included_total"), kwargs["decisions_state"]["fields"]
        score = .33 if key == "pledge_resolution" else .91
        return SimpleNamespace(parsed={"answers": {key: {"type": "noul", "noul": score}}})

    def scores(state):
        return (.29 if state["contract"]["number"] == "303" else .96,)

    monkeypatch.setattr(contracts, "reconcile", observe)
    result, calls = await extract(monkeypatch, data, scores, order=text, review_calls=[],
                                  review_decision=decision, request_log=requests)
    allocation, = allocations
    assert allocation.individual == {0, 1}
    assert not allocation.missing and not allocation.proposals and not allocation.covered_without_row
    assert not allocation.issues
    assert all(keys == ["included"] for keys, _ in calls)
    assert requests.count("rtk3_components") == 1
    assert not {"rtk3_principal_retry", "rtk3_money_clarification", "rtk3_evidence_clarification"}.intersection(requests)
    assert questions.count("pledge_resolution") == 2
    return result


def assert_mixed_money(fields):
    first, second = fields["claims"]["value"]
    keys = ("principal_debt", "financial_sanctions", "pau_only_amount", "claimed_amount", "total_amount")
    assert tuple(first[k] for k in keys) == ("113.00", "2.00", "0.00", "115.00", "115.00")
    actual = tuple(second[k] for k in keys), fields["total_claimed_amount"]["value"]
    assert actual == (("215.00", "4.00", "6.00", "219.00", "225.00"), "334.00"), actual


async def test_mixed_contract_cost_and_additional_duty(monkeypatch):
    fields = await mixed_duty_fields(monkeypatch)
    summary = fields["claims"]
    assert fields["creditor"]["value"] == "ООО «Пример»"
    assert [row["contract_number"] for row in summary["value"]] == ["0101 P 223344", "202"]
    assert fields["secured_by_pledge"]["value"] is None
    issues = profile_field_issues(fields, "rtk3")
    for index in (0, 1):
        path = f"claims/{index}/pledge_resolution"
        assert not summary["field_verifications"][path]["accepted"]
        pledge = [issue for issue in issues if issue.field_name == path]
        assert pledge and review_requirement(1.0, pledge)[0]
    assert not any("пропущенная строка" in issue.message for issue in issues)
    assert_mixed_money(fields)
    assert not any(path.endswith("/included_total") for path in summary["field_verifications"])
    assert not any("Компоненты не совпадают" in issue.message for issue in issues)


async def test_individual_amounts_with_payment_orders(monkeypatch):
    rows, patches = [], []
    for ref, debt, penalty, fee, payment, pledge in (
        (REFS[0], 100, 10, 3, 81, "unknown"), (REFS[1], 200, 20, 5, 82, "no"),
    ):
        _, number, _, date = ref.split()
        total = f"{debt + penalty} руб."
        principal = f"{debt} руб. основного долга"
        sanction = f"{penalty} руб. неустойки"
        duty = f"{fee} руб. государственной пошлины, уплаченной платежным поручением № {payment}"
        if pledge == "unknown":
            duty += " при подаче заявления"
        breakdown = (f"по кредитному договору {ref} в размере {total}, из которых: "
                     f"{principal}, {sanction}, а также {duty}")
        order = f"Включить в третью очередь реестра требование ООО «Пример» {breakdown}."
        row = claim(order, total)
        row.update(contract={"name": "кредитному договору", "number": number, "date": date, "quote": ref},
                   breakdown_quote=breakdown, pledge_resolution=pledge,
                   pledge_quote="" if pledge == "unknown" else order, components=[
                       {"kind": "principal", "amount": f"{debt} руб.", "quote": principal},
                       {"kind": "sanction", "amount": f"{penalty} руб.", "quote": sanction},
                       {"kind": "duty", "amount": f"{fee} руб.", "quote": duty},
                   ])
        rows.append(row)
        patches.append({"number": number, "quote": f"{ref} в размере {total}", "components_complete": True,
                        "components": row["components"], "included_total": row["included_total"],
                        "total_scope": "without_duty"})
    text = "\n".join(row["decision_quote"] for row in rows)
    data = {"claims_complete": True, "claims": rows, "amount_allocation": "individual",
            "amount_allocation_quote": text, "uncertainty": "",
            "creditor": {"value": "ООО «Пример»", "quote": "ООО «Пример»"}}
    allocations, reviews = [], []
    reconcile = contracts.reconcile

    async def observe(*args, **kwargs):
        result = await reconcile(*args, **kwargs)
        allocations.append(result)
        return result

    monkeypatch.setattr(contracts, "reconcile", observe)
    fields, calls = await extract(monkeypatch, data, [(.1, .9)], order=text, review_calls=reviews, amounts=patches)
    allocation, = allocations
    summary = fields["claims"]
    first, second = summary["value"]
    keys = ("contract_number", "principal_debt", "financial_sanctions", "pau_only_amount", "claimed_amount", "total_amount")
    assert tuple(first[k] for k in keys) == ("Т-123", "100.00", "10.00", "3.00", "110.00", "113.00")
    assert tuple(second[k] for k in keys) == ("456", "200.00", "20.00", "5.00", "220.00", "225.00")
    assert fields["total_claimed_amount"]["value"] == "330.00"
    assert fields["creditor"]["value"] == "ООО «Пример»"
    assert first["priority_queue"] == second["priority_queue"] == "3 очередь"
    assert first["pledge_resolution"] is None and second["pledge_resolution"] == "no"
    assert fields["secured_by_pledge"]["value"] is None
    issues = profile_field_issues(fields, "rtk3")
    pledge = [i for i in issues if i.field_name == "claims/0/pledge_resolution"]
    assert pledge and review_requirement(1.0, pledge)[0] and review_requirement(1.0, issues)[0]
    assert [r["pau_only_amount"]["row"] for r in reviews] == ["claims/1/components/2"]
    requests = [(questions, state["numbers"]) for questions, state in calls]
    assert allocation.individual == {0, 1}, (requests, allocation.issues, summary.get("validation_issue"))
    assert not calls and not allocation.issues
    assert "недостающими суммами" not in summary.get("validation_issue", "")
    assert "привязка индивидуальных сумм" not in summary.get("validation_issue", "")


async def test_direct_items_without_subtotals(monkeypatch):
    parts = [f"{ref} в размере {amount} руб. основного долга" for ref, amount in zip(REFS, (100, 20))]
    order = ("Включить в третью очередь реестра требование ООО «Пример» в общей сумме 120 руб. "
             "по кредитным договорам " + parts[0] + ", по кредитным договорам " + parts[1])
    data = answer(order)
    data.update(uncertainty="", amount_allocation="individual")
    data["document_included_total"].update(amount="120 руб.", scope="without_duty")
    for row, original, part, amount in zip(data["claims"], sample()["claims"], parts, ("100 руб.", "20 руб.")):
        row["priority_queue"]["quote"] = "третью очередь"
        row.update(contract=original["contract"], breakdown_quote=part, components_complete=True,
                   components=[{"kind": "principal", "amount": amount, "quote": amount + " основного долга"}])
    fields, calls = await extract(monkeypatch, data)
    assert [r["claimed_amount"] for r in fields["claims"]["value"]] == ["100.00", "20.00"]
    assert fields["total_claimed_amount"]["value"] == "120.00"
    assert not calls and not fields["claims"].get("validation_issue")


async def test_payment_priority_does_not_deduct_an_included_expense(monkeypatch):
    from test_rtk3_joint_total import ORDER
    order = ORDER + " Требования в части госпошлины учесть отдельно после погашения основной суммы задолженности."
    fields, calls = await extract(monkeypatch, answer(order))
    assert not calls and not fields["claims"].get("validation_issue")
    assert fields["total_claimed_amount"]["value"] == "485650.70"


async def test_expense_order(monkeypatch):
    from ocr_platform.services.rtk3_evidence import joint_expense

    assert joint_expense("") is None
    cost = " Взыскать в пользу кредитора 500 руб. государственной пошлины по ст. 137."
    order = JOINT + cost
    data = joint_answer(order)
    data["uncertainty"] = ("Суммы по договорам не выделены. Отдельно взыскана государственная пошлина "
                           "в размере 500 руб. без распределения между ними.")
    fields, calls = await extract(monkeypatch, data)
    assert fields["total_claimed_amount"]["value"] == "120000.00"
    assert not calls and not fields["claims"].get("validation_issue")
    # A fee that precedes the debt quote cannot be sliced off its end.
    earlier = "Включить 100 руб." + cost + " "
    later = JOINT.replace("Включить", "Учесть")
    rows = fields["claims"]["value"]
    evidence = [service.ClaimEvidence.model_validate(row) for row in joint_answer(later)["claims"]]
    printed = service.CourtTotal.model_validate(data["document_included_total"])
    assert service._joint_award(printed, evidence, rows, service.AwardSource(earlier + later)) is None


@pytest.mark.parametrize("mode", ["included", "unclear", "no_heading", "trailing_note"])
async def test_itemized_expense(mode):
    heading = "Включить требование "
    if mode != "no_heading":
        heading += "в размере "
    order = heading + "110 руб., в том числе 100 руб. основного долга, 10 руб. судебные расходы"
    if mode == "unclear":
        order += " по настоящему заявлению"
    if mode == "trailing_note":
        order += ". Требования в части неустойки учесть отдельно."
    row = sample()["claims"][0]
    row.update(decision_quote=order, included_total={"value": "110 руб.", "quote": order},
               components=[{"kind": "principal", "amount": "100 руб.", "quote": "100 руб. основного долга"}])
    response = {"claims": [service.ClaimEvidence.model_validate(row)]}
    service.complete_itemized_cost(response, order)
    updated = response["claims"][0]
    if mode == "included":
        assert updated.components_complete and updated.components[-1].kind == "contract_cost"
        assert updated.components[-1].amount == "10 руб."
    else:
        assert not updated.components_complete and len(updated.components) == 1
