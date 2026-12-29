from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from agentevals.api.app import create_app
from agentevals.otel.model import load_json


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (r'"cut \ud83d"', "cut \ufffd"),
        ('"cut \ud83d"', "cut \ufffd"),
        (b'"cut \xed\xa0\xbd"', "cut \ufffd"),
        (r'"\ud83d\ude00"', "\U0001f600"),
        (r'"\\ud83d"', r"\ud83d"),
        ('"\ud55c"', "\ud55c"),
    ],
)
def test_only_lone_surrogates_are_replaced(text, expected):
    assert load_json(text) == expected


def test_invalid_requests_with_a_lone_surrogate_answer_422():
    content = json.dumps({"runId": "\ud83d"})
    response = TestClient(create_app()).post("/api/runs", content=content, headers={"Content-Type": "application/json"})
    assert response.status_code == 422
