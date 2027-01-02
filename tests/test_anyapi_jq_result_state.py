"""AnyAPI's `jq` query parameter replaces `output`; a list answer with rows stays a hit."""

import json

import pytest

from treg.config import get_settings
from test_marketplace_call import _fake_relay


@pytest.fixture
def anyapi_on(monkeypatch):
    monkeypatch.setenv("TREG_PLATFORM_KEY_ANYAPI", "PLATFORM-ANYAPI-KEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "anyapi")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _example(endpoint_id: str) -> dict:
    with open(f"src/treg/catalog/examples/{endpoint_id}.json", encoding="utf-8") as fh:
        return json.load(fh)


@pytest.mark.parametrize("endpoint_id,body,rows_key", [
    ("anyapi.x.search.posts", {"query": "openai"}, "items"),
    ("anyapi.tiktok.search.videos", {"query": "openai"}, "videos"),
    ("anyapi.instagram.user.reels", {"username": "nasa"}, "reels"),
])
async def test_jq_reshaped_rows_are_not_marked_empty(
    clients, monkeypatch, anyapi_on, endpoint_id, body, rows_key,
):
    from treg.application.call import service as call_service

    example = _example(endpoint_id)
    rows = example["output"]["data"][rows_key]
    cases = [
        (example, None),
        ({**example, "output": rows}, None),
        ({**example, "output": {"n": len(rows)}}, None),
        ({**example, "items": 0, "output": {"found": False, "data": {rows_key: []}}}, "empty"),
        ({**example, "items": 0, "output": []}, "empty"),
    ]
    for doc, expected in cases:
        monkeypatch.setattr(call_service, "relay", _fake_relay(200, json.dumps(doc).encode()))
        response = await clients.post(f"/call/{endpoint_id}?jq=.output.data", json=body)
        assert response.status_code == 200, response.text
        assert response.json()["output"] == doc["output"]
        assert response.headers.get("X-Treg-Result-State") == expected
        assert response.headers.get("X-Treg-Cost-Micro") == str(round(example["costUsd"] * 1_000_000))
