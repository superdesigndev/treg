import json

import pytest

from treg.jsonshape import (
    MAX_FIELD_LEN,
    MAX_JSON_DEPTH,
    JSONComplexityError,
    JSONDepthError,
    JSONNumberError,
    build_outline,
    dump_json,
    looks_like_json_prefix,
    parse_json,
    project_json,
    validate_projection,
)


def _bytes(value):
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode())


def test_outline_ranks_compact_bytes_and_collapses_array_paths():
    rows = [
        {"markdown": "漢" * 40, "tags": ["a", "b"]},
        {"markdown": "😀" * 30, "tags": ["c"]},
    ]
    value = {"small": True, "items": rows, "other": None}
    outline = build_outline(value)
    entries = {(entry["path"], entry["type"]): entry for entry in outline.pop("entries")}
    assert outline == {"root_type": "object", "root_keys": 3, "total_bytes": _bytes(value)}
    assert list(entries)[:3] == [("items", "array"), ("items[]", "object"), ("items[].markdown", "string")]
    assert entries["items", "array"] == {"path": "items", "type": "array", "bytes": _bytes(rows), "len": 2}
    assert entries["items[].markdown", "string"]["bytes"] == sum(_bytes(row["markdown"]) for row in rows)
    assert entries["items[].tags", "array"]["len"] == 3
    assert entries["items[].tags", "array"]["bytes"] == sum(_bytes(row["tags"]) for row in rows)
    assert entries["small", "boolean"]["bytes"] == 4 and entries["other", "null"]["bytes"] == 4


def test_outline_caps_depth_entries_and_bytes_and_counts_hidden_descendants():
    value = [{"nested": {"deeper": {"leaf": "é\n" * 100}}, "a.b": 10}]
    outline = build_outline(value, max_depth=2)
    assert outline["root_type"] == "array" and outline["root_len"] == 1
    assert outline["total_bytes"] == _bytes(value)
    assert {p["path"] for p in outline["entries"]} == {"[]", "[].nested", '[]["a.b"]'}
    assert len(build_outline(value, max_entries=1)["entries"]) == 1

    wide = {f"long_{i}_" + "x" * 100: ["漢" * 100] for i in range(80)}
    limited = build_outline(wide, max_outline_bytes=400)
    assert 0 < len(limited["entries"]) < 40
    assert _bytes(limited) <= 400


@pytest.mark.parametrize(("value", "path", "expected"), [
    ({"market_caps": [[1, 2], [3, 4]], "other": True}, "market_caps[][]", {"market_caps": [[1, 2], [3, 4]]}),
    ([[1, 2], [3]], "[][]", [[1, 2], [3]]),
    ({"items": [[{"id": 1, "extra": True}]]}, "items[][].id", {"items": [[{"id": 1}]]}),
    ({"@graph": [{"og:title": "Exhibit", "og:url": "example.test"}]}, '["@graph"][]["og:title"]',
     {"@graph": [{"og:title": "Exhibit"}]}),
    ({"data.v1": 1, "other": 2}, '["data.v1"]', {"data.v1": 1}),
    ({"名称": "北京", "other": True}, '["名称"]', {"名称": "北京"}),
    ({"a": {"b.c": {"d": 1, "extra": None}}}, 'a["b.c"].d', {"a": {"b.c": {"d": 1}}}),
    ({"": {'a"b]': 1}, "other": 2}, '[""]["a\\"b]"]', {"": {'a"b]': 1}}),
])
def test_all_outline_paths_validate_and_round_trip(value, path, expected):
    paths = [entry["path"] for entry in build_outline(value)["entries"]]
    assert path in paths
    for advertised in paths:
        validate_projection([advertised], None)
        _, missing, _ = project_json(value, fields=[advertised])
        assert missing == []
    assert project_json(value, fields=[path]) == (expected, [], [])


def test_outline_skips_oversized_entries_and_paths_before_filling_slots():
    too_long = {"x" * (MAX_FIELD_LEN + 1 + i): "a" * 100 for i in range(40)}
    over_budget = {f"long_{i}_" + "z" * 100: "x" * 100 for i in range(40)}
    value = {**too_long, **over_budget, "small": True}
    assert build_outline(value, max_outline_bytes=128)["entries"] == [
        {"path": "small", "type": "boolean", "bytes": 4},
    ]
    assert all(len(entry["path"]) <= MAX_FIELD_LEN for entry in build_outline(value)["entries"])


@pytest.mark.parametrize("value", [
    {f"key{i}": i for i in range(4_097)},
    [None] * 100_000,
])
def test_outline_rejects_excessive_paths_or_nodes(value):
    with pytest.raises(ValueError, match="JSON exceeds outline complexity limit"):
        build_outline(value)


def test_projection_merges_fields_and_distinguishes_null_from_missing():
    value = {
        "title": None,
        "author": {"name": "Lin", "email": "lin@example.test"},
        "data": {"results": [
            {"tags": ["a", "b"], "email": None},
            {"tags": ["c"], "extra": 5},
            {"extra": 6},
            None,
        ]},
    }
    projected, missing, truncated = project_json(
        value, fields=["title", "author.name", "data.results[].tags[]",
                       "data.results[].email", "data.results[].name", "absent"])
    assert projected == {"title": None, "author": {"name": "Lin"}, "data": {
        "results": [{"tags": ["a", "b"], "email": None}, {"tags": ["c"]}],
    }}
    assert missing == ["data.results[].name", "absent"]
    assert truncated == []
    assert project_json(value, fields=["author", "author.name", "author.age"]) == (
        {"author": value["author"]}, ["author.age"], [])


def test_projection_keeps_nested_row_positions_only_when_requested():
    value = [{"rows": [{"id": 1, "other": 2}, {"other": 3}, 4, None, [{"id": 5}], {"id": None}]},
             {"other": True}, False, {"rows": [{"id": 6.5}]}]
    original = json.dumps(value)
    fields = ["rows[].id"]
    projected, missing, truncated = project_json(value, fields=fields, keep_positions=True)
    assert projected == [
        {"rows": [{"id": 1}, {}, None, None, [], {"id": None}]}, {}, None, {"rows": [{"id": 6.5}]}]
    assert missing == truncated == []
    assert project_json(value, fields=fields) == (
        [{"rows": [{"id": 1}, {"id": None}]}, {"rows": [{"id": 6.5}]}], [], [])
    projected[0]["rows"][0]["id"] = 7
    assert json.dumps(value) == original


def test_projection_collapses_unmatched_subarrays_and_keeps_list_positions():
    value = {"a": [{"b": [{"x": 1}]}, {"b": [{"c": 3}]}]}
    assert project_json(value, fields=["a[].b[].c"], keep_positions=True) == (
        {"a": [{}, {"b": [{"c": 3}]}]}, [], [])
    nested = {"items": [[{"x": 1}], [{"id": 5}, {"x": 2}], []]}
    assert project_json(nested, fields=["items[][].id"], keep_positions=True) == (
        {"items": [[], [{"id": 5}, {}], []]}, [], [])
    assert project_json(nested, fields=["items[][].id"]) == ({"items": [[{"id": 5}]]}, [], [])


def test_projection_limits_visited_nodes_including_unmatched_rows():
    value = [{"x": 1}, {"id": 2}]
    with pytest.raises(JSONComplexityError):
        project_json(value, fields=["id"], keep_positions=True, max_nodes=3)
    assert project_json(value, fields=["id"], keep_positions=True, max_nodes=4) == ([{}, {"id": 2}], [], [])
    assert project_json(value, fields=["id"]) == ([{"id": 2}], [], [])


def test_projection_preserves_source_key_order():
    value = {"z": {"b": 1, "a": 2}, "unused": True, "y": 3}
    projected, _, _ = project_json(value, fields=["y", "z.a", "z.b"])
    assert dump_json(projected) == '{"z":{"b":1,"a":2},"y":3}'


def test_projection_accepts_root_arrays_and_preserves_terminal_empty_arrays():
    value = [{"name": "Lin", "tags": []}, {"tags": ["a"]}, 1, {"name": None}]
    assert project_json(value, fields=["name", "[].tags[]"]) == (
        [{"name": "Lin", "tags": []}, {"tags": ["a"]}, {"name": None}], [], [])
    assert project_json(value, fields=["[]"]) == (value, [], [])
    assert project_json({"items": []}, fields=["items[]", "items[].name"]) == (
        {"items": []}, ["items[].name"], [])
    assert project_json({"items": None}, fields=["items[].name"]) == (
        {}, ["items[].name"], [])
    assert project_json({"a": 1}, fields=[]) == ({"a": 1}, [], [])


def test_array_limit_precedes_projection_and_applies_at_every_level():
    value = {"rows": [
        {"name": "Lin", "tags": ["a", "b", "c"]},
        {"tags": ["d", "e", "f"]},
        {"secret": "past the cap"},
    ]}
    assert project_json(value, fields=["rows[].secret", "rows[].tags[]"], max_items=2) == (
        {"rows": [{"tags": ["a", "b"]}, {"tags": ["d", "e"]}]}, ["rows[].secret"],
        [{"path": "rows", "shown": 2, "total": 3},
         {"path": "rows[].tags", "shown": 4, "total": 6}])
    assert project_json(value["rows"], max_items=1) == (
        [{"name": "Lin", "tags": ["a"]}], [],
        [{"path": "$", "shown": 1, "total": 3}, {"path": "[].tags", "shown": 1, "total": 3}])
    assert project_json(value, fields=["rows[].secret"], max_items=2) == (
        {}, ["rows[].secret"], [{"path": "rows", "shown": 0, "total": 3}])


def test_projection_retains_zero_match_truncations_in_traversal_order():
    value = {"rows": [{"tags": [{}, {"name": "late"}]}, {"tags": [{}, {}, {}]}]}
    assert project_json(value, fields=["rows[].tags[].name"], max_items=1) == (
        {}, ["rows[].tags[].name"],
        [{"path": "rows", "shown": 0, "total": 2}, {"path": "rows[].tags", "shown": 0, "total": 2}])


def test_thousand_rows_rank_together_and_truncation_metadata_stays_bounded():
    rows = [{"id": i, "text": "漢" * 100, "tags": ["a", "b"]} for i in range(1_000)]
    outline = build_outline(rows)
    assert outline["root_len"] == 1_000
    text = next(entry for entry in outline["entries"] if entry["path"] == "[].text")
    assert text["bytes"] == 1_000 * _bytes(rows[0]["text"])

    projected, missing, truncated = project_json(rows, fields=["id"], max_items=25)
    assert projected == [{"id": i} for i in range(25)]
    assert missing == [] and truncated == [{"path": "$", "shown": 25, "total": 1_000}]
    _, _, truncated = project_json({f"key_{i}": [0, 1] for i in range(100)}, max_items=1)
    assert len(truncated) == 20


def test_projection_does_not_visit_discarded_array_items():
    class Unreadable(dict):
        def __getitem__(self, key):
            raise AssertionError("discarded row was read")

    rows = [{"id": 1}, Unreadable(id=2)]
    assert project_json(rows, fields=["id"], max_items=1)[0] == [{"id": 1}]


def test_safe_parse_handles_escaped_quotes_brackets_and_depth_boundary():
    value = {'"': ['[{"\\' * 100]}
    assert parse_json(json.dumps(value)) == value
    text = "[" * MAX_JSON_DEPTH + "null" + "]" * MAX_JSON_DEPTH
    parsed = parse_json(text)
    assert build_outline(parsed)["total_bytes"] == len(text)
    with pytest.raises(JSONDepthError, match="too deep"):
        parse_json(f"[{text}]")
    with pytest.raises(JSONDepthError, match="too deep"):
        parse_json("[" * 10_000)


def test_projection_preserves_number_literals_and_outline_sizes():
    raw = '[123456789012345.6789,1.000E-8,4e-400,-0.0,-0,120]'
    parsed = parse_json(f'{{"numbers":{raw},"extra":1}}')
    projected, _, _ = project_json(parsed, fields=["numbers[]"])
    assert dump_json(projected) == f'{{"numbers":{raw}}}'
    entry = next(item for item in build_outline(parsed)["entries"] if item["path"] == "numbers[]")
    assert entry["bytes"] == sum(len(number) for number in raw[1:-1].split(","))


def test_dump_json_uses_ascii_fallback_for_lone_surrogates():
    raw = r'{"\ud800":"é","number":123456789012345.6789,"values":[true,null,2]}'
    assert dump_json(parse_json(raw)) == raw.replace("é", r"\u00e9")


@pytest.mark.parametrize("value", ["<html>", '{"broken":', "true false", "[}]", "]"])
def test_parse_rejects_non_json(value):
    with pytest.raises(json.JSONDecodeError):
        parse_json(value)


@pytest.mark.parametrize("value", ["[NaN]", "[Infinity]", "[-Infinity]", "[1e400]"])
def test_parse_rejects_non_finite_numbers(value):
    with pytest.raises(JSONNumberError, match="not finite"):
        parse_json(value)


@pytest.mark.parametrize("fields", [
    [""], [".a"], ["a."], ["a..b"], ["a[0]"], ["a.[].b"], ["a b"],
    ["a/b"], ["é"], ["a" * 121], ["a"] * 21, [None],
    ['a.["b"]'], ['["x" ]'], ['[ "x"]'], ['["x"'], ['["a"]b'], ["[é]"], [r'["\q"]'],
])
def test_malformed_or_excessive_fields_are_rejected(fields):
    with pytest.raises(ValueError, match="field"):
        project_json({}, fields=fields)


@pytest.mark.parametrize("max_items", [-1, 0, 501, True, 1.5])
def test_max_items_validation(max_items):
    with pytest.raises(ValueError, match="max_items"):
        project_json([], max_items=max_items)


@pytest.mark.parametrize(("sample", "expected"), [
    ('{"a": 1', True),
    ('  [{"id": 1},', True),
    ('[[1, 2], [3', True),
    ('{"unterminated_key', True),
    ('[true, false', True),
    ('[-', True),
    ('[1.', True),
    ('[1e', True),
    ('[1.5e+', True),
    ('[-0.', True),
    ('[01', False),
    ('[1.]', False),
    ('[]', True),
    ('{}', True),
    ('[project]\nname = "treg"\n', False),
    ('[tool.ruff]\nline-length = 120\n', False),
    ('[2026-12-08 10:00:00] INFO started', False),
    ('[1]: https://example.com', False),
    ('{ color: red; }', False),
    ('key: value\n', False),
    ('<html>', False),
])
def test_looks_like_json_prefix(sample, expected):
    assert looks_like_json_prefix(sample) is expected
