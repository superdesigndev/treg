"""Perplexity's outcome plugin."""

from __future__ import annotations

import json

import pytest

from treg.domain.plugins import Answer, perplexity



def _message(text: str) -> dict:
    return {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}


def _answer(body: object) -> Answer:
    return Answer(status=200, headers={}, raw=json.dumps(body).encode(), body=body)


@pytest.mark.parametrize("body,missed", [
    ({"output": [{"type": "search_results"}, _message("An answer")]}, False),
    ({"output": [{"type": "search_results"}, _message(" ")]}, True),
    ({"output": [{"type": "search_results"}]}, True),
    ({"output": []}, True),
    ({}, True),
    ([], True),
    (None, True),
])
def test_no_answer_reads_the_last_assistant_text(body, missed):
    assert perplexity.no_answer(None, _answer(body)) is missed
