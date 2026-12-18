from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


@pytest.fixture
def field_judge(monkeypatch):
    """Fake only post-validation decisions. Leave extraction and regex checks intact."""
    from ocr_platform.services import field_review

    def decide(**request):
        key, = request["decisions_questions"]
        assert list(request["decisions_state"]["fields"]) == [key]
        assert set(request["decisions_state"]["fields"][key]) <= {"value", "quote", "row"}
        return SimpleNamespace(parsed={"answers": {key: {"type": "noul", "noul": judge.score}}})

    judge = MagicMock(side_effect=decide)
    judge.score = 0.1
    monkeypatch.setattr(field_review, "request_decision", judge)
    return judge


@pytest.fixture
def presence_yes(monkeypatch):
    """Exercise the one-retry branch without sending document text to a provider."""
    from ocr_platform.services import field_review

    def decide(**request):
        key, = request["decisions_questions"]
        assert request["decisions_state"]["fields"] == {key: {"value": None}}
        return SimpleNamespace(parsed={"answers": {key: {"type": "noul", "noul": .95}}})

    judge = MagicMock(side_effect=decide)
    monkeypatch.setattr(field_review, "request_presence", judge)
    return judge
