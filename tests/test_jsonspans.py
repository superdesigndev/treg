"""Exact positions in a JSON text, and an array without some of its elements."""
from __future__ import annotations

import json

import pytest

from treg import jsonspans

ROWS = '[ {"a":1}, {"a":2} ,{"a":3}]'


@pytest.mark.parametrize("drop, kept", [
    ({0}, ['{"a":2}', '{"a":3}']),
    ({1}, ['{"a":1}', '{"a":3}']),
    ({2}, ['{"a":1}', '{"a":2}']),
    ({0, 1}, ['{"a":3}']),
    ({0, 1, 2}, []),
    (set(), ['{"a":1}', '{"a":2}', '{"a":3}']),
])
def test_without_elements_keeps_the_other_elements_as_written(drop, kept):
    out = jsonspans.without_elements(ROWS, 0, drop)
    assert json.loads(out) == [json.loads(k) for k in kept]
    assert [out[start:end] for start, end, _ in jsonspans.elements(out, 0)] == kept


def test_without_elements_changes_nothing_outside_the_array():
    text = '{ "n": 1.50,\n "rows" : [1 , 2,3 ] , "after": "\\u00e9" }'
    start = text.index("[")
    assert jsonspans.without_elements(text, start, {1}) == text.replace("1 , 2,3 ", "1 , 3 ")
    assert jsonspans.without_elements(text, start, {0, 1, 2}) == text.replace("[1 , 2,3 ]", "[]")
    assert jsonspans.without_elements(text, start, set()) == text


def test_members_and_elements_give_exact_spans():
    text = ' {"a" : [10, "x"], "a":{} }'
    start = jsonspans.skip(text, 0)
    members, end = jsonspans.members(text, start)
    assert [(key, text[at:stop]) for key, at, _, stop in members] == [("a", '"a" : [10, "x"]'), ("a", '"a":{}')]
    assert end == len(text)
    first = members[0][2]
    assert [(text[s:e], value) for s, e, value in jsonspans.elements(text, first)] == [("10", 10), ('"x"', "x")]
    assert jsonspans.elements("[ ]", 0) == []
