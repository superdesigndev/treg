import json
import subprocess
from pathlib import Path

import pytest

from scripts import catalog_added
from scripts import catalog_validate as validator
from treg.domain.catalog import store as catalog_store
from treg.application.call import resolve
from treg.application.call.types import ResolutionFailed


def test_catalog_body_optional_arrays_are_optional_and_validate_each_item():
    endpoint = {
        "id": "example.items",
        "method": "POST",
        "body_allowlist": True,
        "input": {"body": {
            "name": {"type": "string", "required": True},
            "formats": {
                "type": "array", "items": {"type": "string", "enum": ["html", "markdown"]},
                "required": False, "minItems": 1, "maxItems": 2,
            },
        }},
    }

    for body in ({"name": "example"}, {"name": "example", "formats": ["markdown"]}):
        resolve._enforce_catalog_body(endpoint, json.dumps(body).encode())

    for formats in ([], ["markdown", "text"], "markdown", None):
        with pytest.raises(ResolutionFailed) as exc:
            resolve._enforce_catalog_body(
                endpoint, json.dumps({"name": "example", "formats": formats}).encode(),
            )
        assert exc.value.status_code == 400
        assert exc.value.detail["parameter"] == "body.formats"


def test_catalog_body_required_arrays_remain_required():
    endpoint = {
        "id": "example.items",
        "method": "POST",
        "strict_body": True,
        "input": {"body": {
            "items": {"type": "array", "items": {"type": "object"}, "required": True, "minItems": 1, "maxItems": 2},
        }},
    }

    with pytest.raises(ResolutionFailed) as exc:
        resolve._enforce_catalog_body(endpoint, b"{}")
    assert exc.value.status_code == 400
    assert exc.value.detail["parameter"] == "body.items"


@pytest.mark.parametrize(("bounds", "value", "message"), [
    ({}, "a=b", "example.items requires an array in body.cookies"),
    ({"minItems": 1}, [], "example.items requires at least 1 item in body.cookies"),
    ({"maxItems": 1}, ["a", "b"], "example.items requires at most 1 item in body.cookies"),
    ({"minItems": 1, "maxItems": 2}, [], "example.items requires between 1 and 2 item in body.cookies"),
    ({"minItems": 1, "maxItems": 1}, [], "example.items requires exactly 1 item in body.cookies"),
])
def test_a_strict_array_refusal_names_only_the_bounds_it_declares(bounds, value, message):
    endpoint = {
        "id": "example.items",
        "method": "POST",
        "body_allowlist": True,
        "input": {"body": {"cookies": {"type": "array", **bounds}}},
    }

    with pytest.raises(ResolutionFailed) as exc:
        resolve._enforce_catalog_body(endpoint, json.dumps({"cookies": value}).encode())
    assert exc.value.status_code == 400
    assert exc.value.detail["message"] == message


def test_cost_modifiers_accept_only_supported_declarative_credit_rules():
    base = {
        "type": "per_success", "value": 5, "currency": "credit", "per": 1,
        "unit": "call", "source": "docs", "source_url": "https://example.com/pricing",
        "checked": "2026-08-25", "confidence": "documented",
    }
    errors: list[str] = []
    validator.check_cost(base | {"settle": "modifiers", "modifiers": {
        "preview": {"location": "query", "when": "truthy", "set_credits": 0},
        "email": {"location": "lookups", "when": "present", "add_credits": 3,
                  "reserve_only": True},
        "enrich": {"location": "query", "when": "truthy", "add_credits_per_result": 1},
    }}, "catalog:test", errors, [])
    assert errors == []

    broken: list[str] = []
    validator.check_cost(base | {"modifiers": {
        "preview": {"location": "headers", "set_credits": 1},
        "email": {"add_credits": -1, "add_credits_per_result": 2},
        "rescrape": {"add_credits": 2, "reserve_only": "yes"},
        "enrich": {"add_credits_per_result": 1, "reserve_only": True},
    }}, "catalog:test", broken, [])
    assert any("location must be query, body, or lookups" in error for error in broken)
    assert any("set_credits currently supports only the free value 0" in error for error in broken)
    assert any("needs exactly one credit effect" in error for error in broken)
    assert any("add_credits must be a non-negative number" in error for error in broken)
    assert any("reserve_only must be a boolean" in error for error in broken)
    assert any("reserve_only currently supports only add_credits" in error for error in broken)

    bad_settle: list[str] = []
    validator.check_cost(base | {"settle": "estimate"}, "catalog:test", bad_settle, [])
    assert any("cost.settle currently supports only" in error for error in bad_settle)


def test_terminal_presence_cost_requires_a_bounded_async_result_rule():
    base = {
        "type": "per_success", "value": 1, "currency": "credit", "per": 1,
        "unit": "call", "source": "docs", "source_url": "https://example.com/pricing",
        "checked": "2026-10-27", "confidence": "documented",
        "settle": "terminal_presence", "presence": {"row": "data.0", "field": "email"},
    }
    errors: list[str] = []
    validator.check_cost(base, "catalog:test", errors, [])
    assert errors == []

    invalid: list[str] = []
    validator.check_cost(base | {"presence": {"row": "data..0", "field": "email"}},
                         "catalog:test", invalid, [])
    assert any("presence.field JSON path" in error for error in invalid)

    root_errors: list[str] = []
    validator.check_cost(base | {"presence": {"field": "number"}},
                         "catalog:test", root_errors, [])
    assert root_errors == []


def test_status_marker_references_must_exist_and_end_at_a_live_endpoint():
    statuses = {"provider.old": "retired", "provider.live": "", "provider.dead": "broken"}

    errors: list[str] = []
    validator.check_status_marker(
        {"id": "provider.old", "status": "retired", "status_note": "moved",
         "superseded_by": "provider.live"},
        "catalog:provider.old", statuses, errors,
    )
    assert errors == []

    broken: list[str] = []
    validator.check_status_marker(
        {"id": "provider.old", "status": "retired", "status_note": "",
         "superseded_by": "provider.missing"},
        "catalog:provider.old", statuses, broken,
    )
    validator.check_status_marker(
        {"id": "provider.old", "status": "retired", "status_note": "moved",
         "superseded_by": "provider.dead"},
        "catalog:provider.old", statuses, broken,
    )
    validator.check_status_marker(
        {"id": "provider.old", "status": "Retired", "status_note": "wrong spelling"},
        "catalog:provider.old", statuses, broken,
    )
    assert any("requires a non-empty status_note" in error for error in broken)
    assert any("is not a catalog endpoint id" in error for error in broken)
    assert any("is itself broken" in error for error in broken)
    assert any("status 'Retired' not one of" in error for error in broken)


def _valid_async():
    return {
        "id_from": "task_id",
        "poll": {"endpoint": "demo.video-gen.status",
                 "param": {"in": "pathParams", "name": "task_id"}},
        "status": {"path": "task.status", "success": ["succeeded"],
                   "failure": ["failed", "cancelled"]},
        "result": {"path": "task.content.url", "ttl_note": "9h"},
        "interval": 10,
    }


def _async_errors(descriptor, cost=None, endpoint_index=None):
    errors: list[str] = []
    default_index = {
        "demo.video-gen.status": {
            "provider": "demo", "kind": "utility", "method": "GET", "path": "/tasks/{task_id}",
            "input": {"pathParams": {"task_id": {"type": "string", "required": True}}},
        },
        "demo.video-gen.content": {
            "provider": "demo", "kind": "utility", "method": "GET", "path": "/content/{video_id}",
            "input": {"pathParams": {"video_id": {"type": "string", "required": True}}},
        },
        "other.video-gen.status": {
            "provider": "other", "kind": "utility", "method": "GET", "path": "/tasks/{task_id}",
            "input": {"pathParams": {"task_id": {"type": "string", "required": True}}},
        },
    }
    validator.check_async_descriptor(
        descriptor, "demo.yaml:submit", "demo", endpoint_index or default_index,
        cost or {"type": "per_success"}, errors,
    )
    return errors


def test_async_descriptor_accepts_both_poll_and_result_modes():
    assert _async_errors(_valid_async()) == []
    dynamic = _valid_async()
    dynamic["poll"] = {"url_from": "urls.get", "url_hosts": ["api.example.com"]}
    dynamic["result"] = {
        "fetch": "demo.video-gen.content",
        "fetch_param": {"in": "pathParams", "name": "video_id", "value_from": "id"}}
    assert _async_errors(dynamic) == []


@pytest.mark.parametrize(("mutate", "message"), [
    (lambda d: d.update(id_from=""), "async.id_from must be a dotted JSON path"),
    (lambda d: d.update(poll=[]), "async.poll must be a mapping"),
    (lambda d: d.update(poll={}), "async.poll needs exactly one"),
    (lambda d: d.update(poll={"endpoint": "demo.video-gen.status", "url_from": "url",
                              "param": {"in": "pathParams", "name": "task_id"},
                              "url_hosts": ["api.example.com"]}),
     "async.poll needs exactly one"),
    (lambda d: d.update(poll={"endpoint": "other.video-gen.status",
                              "param": {"in": "pathParams", "name": "task_id"}}),
     "existing same-provider catalog id"),
    (lambda d: d.update(poll={"endpoint": "demo.video-gen.status"}),
     "requires exactly in, name"),
    (lambda d: d.update(poll={"endpoint": "demo.video-gen.status",
                              "param": {"in": "headers", "name": "task_id"}}),
     "must name an input field in pathParams, queryParams or body"),
    (lambda d: d.update(poll={"endpoint": "demo.video-gen.status",
                              "param": {"in": "pathParams", "name": "missing"}}),
     "target does not declare input field"),
    (lambda d: d.update(poll={"endpoint": "demo.video-gen.status",
                              "param": {"in": "pathParams", "name": "task_id"},
                              "url_hosts": ["api.example.com"]}),
     "endpoint mode allows only endpoint and param"),
    (lambda d: d.update(poll={"url_from": "url"}), "requires non-empty url_hosts"),
    (lambda d: d.update(poll={"url_from": "url", "url_hosts": [""]}),
     "requires non-empty url_hosts"),
    (lambda d: d.update(poll={"url_from": "url", "url_hosts": ["https://api.example.com"]}),
     "requires non-empty url_hosts"),
    (lambda d: d.update(poll={"url_from": "url", "url_hosts": ["api.example.com"],
                              "param": {"in": "queryParams", "name": "id"}}),
     "url_from mode allows only url_from and url_hosts"),
    (lambda d: d.update(status=[]), "async.status must be a mapping"),
    (lambda d: d["status"].update(path=""), "async.status.path must be a dotted JSON path"),
    (lambda d: d["status"].update(success=[]), "async.status.success must be a non-empty list"),
    (lambda d: d["status"].update(failure=[]), "needs failure or billed_failure terminal values"),
    (lambda d: d["status"].update(failure=["succeeded"]), "must not overlap"),
    (lambda d: d["status"].update(success=[{"done": True}]),
     "values must be non-empty strings or numbers"),
    (lambda d: d.update(result=[]), "async.result must be a mapping"),
    (lambda d: d.update(result={}), "async.result needs exactly one"),
    (lambda d: d.update(result={"path": "url", "fetch": "demo.video-gen.content"}),
     "async.result needs exactly one"),
    (lambda d: d.update(result={"fetch": "other.video-gen.status",
                                "fetch_param": {"in": "pathParams", "name": "task_id",
                                                "value_from": "id"}}),
     "existing same-provider catalog id"),
    (lambda d: d.update(result={"fetch": "demo.video-gen.content"}),
     "requires exactly in, name and value_from"),
    (lambda d: d.update(result={"path": "url", "fetch_param": {
        "in": "pathParams", "name": "video_id", "value_from": "id"}}),
     "path mode allows only path and ttl_note"),
    (lambda d: d.update(result={"path": "url", "ttl_note": ""}),
     "ttl_note must be non-empty"),
    (lambda d: d.update(interval=0), "async.interval must be a positive finite number"),
])
def test_async_descriptor_rejects_each_invalid_contract_shape(mutate, message):
    descriptor = _valid_async()
    mutate(descriptor)
    errors = _async_errors(descriptor)
    assert any(message in error for error in errors), errors


def test_async_descriptor_must_be_a_mapping():
    assert any("async must be a mapping" in error for error in _async_errors([]))


def test_async_descriptor_requires_per_success_or_per_call_cost():
    assert _async_errors(_valid_async(), {"type": "per_call"}) == []
    errors = _async_errors(_valid_async(), {"type": "per_result"})
    assert any("cost.type per_success or per_call" in error for error in errors)


def test_async_descriptor_bounded_by_max_age_may_have_no_failure_word():
    descriptor = _valid_async()
    del descriptor["status"]["failure"]
    assert any("failure (optional with max_age)" in error for error in _async_errors(descriptor))
    descriptor.update(max_age=300, terminal_on_submission=True)
    assert _async_errors(descriptor) == []


@pytest.mark.parametrize(("key", "value", "message"), [
    ("max_age", 0, "async.max_age must be a positive number"),
    ("max_age", 86401, "async.max_age must be a positive number"),
    ("max_age", True, "async.max_age must be a positive number"),
    ("terminal_on_submission", False, "terminal_on_submission must be true"),
    ("answered_on_submission", {"path": "status"}, "answered_on_submission requires exactly"),
    ("answered_on_submission", {"path": "status", "in": []}, "answered_on_submission requires exactly"),
    ("answered_on_submission", {"path": "a b", "in": ["x"]}, "answered_on_submission requires exactly"),
])
def test_async_descriptor_rejects_invalid_bounds(key, value, message):
    descriptor = _valid_async()
    descriptor[key] = value
    assert any(message in error for error in _async_errors(descriptor))


def test_async_descriptor_rejects_non_get_or_non_utility_targets():
    target = {
        "demo.video-gen.status": {
            "provider": "demo", "kind": "data", "method": "POST",
            "input": {"pathParams": {"task_id": {"type": "string", "required": True}}},
        },
    }
    errors = _async_errors(_valid_async(), endpoint_index=target)
    assert any("must have kind utility" in error for error in errors)
    assert any("must use GET" in error for error in errors)


def test_async_descriptor_polls_a_body_id_only_through_a_post_target():
    """A provider that reads a task by POSTing its id (Icypeas) declares `in: body`; a path or
    query id still needs GET, and a body id needs POST."""
    index = {"demo.video-gen.status": {
        "provider": "demo", "kind": "utility", "method": "POST", "path": "/tasks/read",
        "input": {"body": {"id": {"type": "string", "required": True}}}}}
    descriptor = _valid_async()
    descriptor["poll"] = {"endpoint": "demo.video-gen.status", "param": {"in": "body", "name": "id"}}
    assert _async_errors(descriptor, endpoint_index=index) == []
    index["demo.video-gen.status"]["method"] = "GET"
    assert any("must use POST to read a body id" in e for e in _async_errors(descriptor, endpoint_index=index))
    fetch = _valid_async()
    fetch["result"] = {"fetch": "demo.video-gen.content",
                       "fetch_param": {"in": "body", "name": "video_id", "value_from": "id"}}
    assert any("must name an input field in pathParams or queryParams" in e for e in _async_errors(fetch))


def test_async_descriptor_rejects_unknown_keys_and_invalid_json_paths():
    descriptor = _valid_async()
    descriptor["webhook"] = "https://example.com"
    descriptor["result"] = {
        "fetch": "demo.video-gen.content",
        "fetch_param": {"in": "pathParams", "name": "video_id", "value_from": "bad..path"},
    }
    errors = _async_errors(descriptor)
    assert any("async has unknown keys" in error for error in errors)
    assert any("value_from must be a dotted" in error for error in errors)


def test_async_descriptor_validates_pending_response_shape():
    descriptor = _valid_async()
    descriptor["pending_response"] = {"status": 404, "path": "error_code", "equals": "result_pending"}
    assert _async_errors(descriptor) == []
    descriptor["pending_response"] = {"status": 200, "path": "error_code", "equals": "result_pending"}
    assert any("pending_response needs" in error for error in _async_errors(descriptor))


def test_resource_ownership_contract_validates_ids_and_declared_parameters():
    errors: list[str] = []
    validator.check_resource_ownership(
        {"requires": {"kind": "job", "param": "job_id"},
         "produces": [{"kind": "result", "path": "data.result_id"}]},
        "demo.yaml:status", {"pathParams": {"job_id": {"type": "string"}}}, errors,
    )
    assert errors == []
    validator.check_resource_ownership(
        {"requires": {"kind": "", "param": "missing"},
         "produces": [{"kind": "result", "path": "bad..path"}]},
        "demo.yaml:status", {}, errors,
    )
    assert any("requires needs exactly" in error for error in errors)
    assert any("produces item needs exactly" in error for error in errors)


def test_managed_public_lookup_is_read_only_bounded_and_use_only():
    schema = {"body": {"reference_id": {"type": "string"}}}
    valid = {
        "operation": "use", "kind": "voice",
        "id": {"in": "body", "path": "reference_id"},
        "public_lookup": {
            "method": "GET", "path": "/model/{id}",
            "requires": {"visibility": "public", "licensed": True},
        },
    }
    errors: list[str] = []
    validator.check_managed_resource(valid, "catalog:test", schema, errors)
    assert errors == []

    broken: list[str] = []
    validator.check_managed_resource(
        valid | {"operation": "update", "public_lookup": {
            "method": "POST", "path": "/model", "requires": {},
        }},
        "catalog:test", schema, broken,
    )
    assert any("public_lookup is use-only" in error for error in broken)
    assert any("public_lookup needs GET path" in error for error in broken)


def test_platform_async_object_reads_cannot_silently_omit_ownership_metadata():
    """A new/edited shared-account task reader must fail CI instead of becoming fail-open."""
    catalog = catalog_store.load()
    missing = []
    for endpoint in catalog.endpoints:
        capability = str(endpoint.get("capability") or "")
        inputs = endpoint.get("input") or {}
        path_ids = [name for name, spec in (inputs.get("pathParams") or {}).items()
                    if isinstance(spec, dict) and spec.get("required")
                    and name.lower().endswith(("id", "_id"))]
        query_ids = [name for name, spec in (inputs.get("queryParams") or {}).items()
                     if isinstance(spec, dict) and spec.get("required")
                     and name.lower().endswith(("id", "_id"))]
        looks_like_object_read = (
            endpoint.get("method") == "GET"
            and capability.endswith((".status", ".results"))
            and (path_ids or (endpoint.get("kind") == "utility" and query_ids))
        )
        if (catalog.platform_eligible(endpoint) and looks_like_object_read
                and not (endpoint.get("resource_ownership") or {}).get("requires")):
            missing.append(endpoint["id"])
    assert missing == []


def _valid_table():
    return {
        "type": "per_success",
        "table": [
            {"when": {"body.model": "Hailuo", "body.duration": 6}, "value": 0.3},
            {"when": {"body.model": "H3"}, "value": 0.13, "times": "body.duration"},
        ],
        "fallback": {"value": 2.0, "note": "most expensive supported combination"},
        "currency": "USD",
        "settle": "table",
        "source": "docs",
        "source_url": "https://example.com/pricing",
        "checked": "2026-09-01",
        "confidence": "documented",
    }


def _valid_input():
    return {"body": {
        "model": {"type": "string", "required": True},
        "duration": {"type": "integer", "required": False, "default": 6, "max": 10},
    }}


def _table_errors(cost, input_schema=None):
    errors: list[str] = []
    validator.check_cost(cost, "demo.yaml:submit", errors, [], input_schema or _valid_input())
    return errors


def test_cost_table_accepts_subset_rows_times_bounds_and_usage_settlement():
    assert _table_errors(_valid_table()) == []
    usage = _valid_table() | {
        "settle": "usage", "usage": {"path": "usage.cost", "unit": "usd"}}
    assert _table_errors(usage) == []
    # A credit meter is only billable when fx.yaml prices that provider's credit.
    credit = _valid_table() | {
        "settle": "usage", "usage": {"path": "usage.credits", "unit": "credit"}}
    errors: list[str] = []
    validator.check_cost(credit, "demo.yaml:submit", errors, [], _valid_input(), "reapi")
    assert errors == []
    validator.check_cost(credit, "demo.yaml:submit", errors, [], _valid_input(), "no-such-provider")
    assert any("needs a numeric fx.yaml credit_rates_usd entry" in e for e in errors)


@pytest.mark.parametrize(("mutate", "message"), [
    (lambda c: c.update(table=[]), "cost.table must be a non-empty list"),
    (lambda c: c.update(table=["row"]), "table row must be a mapping"),
    (lambda c: c["table"][0].update(when=[]), "when must be a mapping"),
    (lambda c: c["table"][0].update(when={}), "when is shadowed by an earlier subset row"),
    (lambda c: c["table"][0].update(when={"body.unknown": "x"}), "is not declared in input"),
    (lambda c: c["table"][0].update(value=-1), "value must be a finite non-negative number"),
    (lambda c: c["table"][1].update(times="body.frames"), "times field 'body.frames' is not declared"),
    (lambda c: c["table"][1].update(times=""), "times must name an input field"),
    (lambda c: c.pop("fallback"), "requires a fallback mapping"),
    (lambda c: c["fallback"].update(value=-1), "fallback.value must be a finite non-negative number"),
    (lambda c: c["fallback"].update(note=""), "fallback.note must explain"),
    (lambda c: c["fallback"].update(value=1.0), "must be at least every table row"),
    (lambda c: c.update(settle="later"), "settle must be 'table' or 'usage'"),
    (lambda c: c.update(settle="usage"), "requires usage.path and usage.unit"),
    (lambda c: c.update(usage={"path": "usage.cost", "unit": "usd"}),
     "usage is only valid with settle: usage"),
    (lambda c: c.update(currency="points"), "cost.table currency must be one of"),
])
def test_cost_table_rejects_each_invalid_contract_shape(mutate, message):
    cost = _valid_table()
    mutate(cost)
    errors = _table_errors(cost)
    assert any(message in error for error in errors), errors


def test_cost_table_when_fields_need_required_or_default_and_times_needs_max():
    optional = _valid_input()
    optional["body"]["duration"].pop("default")
    errors = _table_errors(_valid_table(), optional)
    assert any("must be required or declare a default" in error for error in errors)
    price = {"table": [{"when": [{"path": "body.duration", "op": "equals", "value": 6}], "value": "1"}],
             "fallback": {"value": "1", "note": "ceiling"}}
    assert _v2_cost_errors(GEMINI, input=optional, price=price) == []

    no_max = _valid_input()
    no_max["body"]["duration"].pop("max")
    errors = _table_errors(_valid_table(), no_max)
    assert any("must declare a positive input max" in error for error in errors)


def test_a_usage_path_may_declare_that_a_missing_field_means_zero():
    usage = _valid_table() | {"settle": "usage", "usage": {"path": "usage.cost", "unit": "usd", "missing": 0}}
    assert _table_errors(usage) == []
    usage["usage"]["missing"] = 1
    assert any("usage.missing may only be 0" in e for e in _table_errors(usage))


def test_cost_table_takes_a_last_catch_all_row_and_a_bounded_list_length_multiplier():
    """A job priced per item it asks for: `when: {}` matches every request, and `times` may name a
    list whose length is the quantity, bounded by its declared maxItems."""
    schema = {"body": {"rows": {"type": "array", "items": {"type": "string"}, "required": True,
                                "minItems": 1, "maxItems": 500},
                       "limit": {"type": "integer", "required": True, "min": 1, "max": 1000}}}
    by_rows = _valid_table() | {"table": [{"when": {}, "value": 0.02, "times": "body.rows"}],
                                "fallback": {"value": 10.0, "note": "the largest list"}}
    assert _table_errors(by_rows, schema) == []
    by_limit = by_rows | {"table": [{"when": {}, "value": 0.01, "times": "body.limit"}]}
    assert _table_errors(by_limit, schema) == []
    unbounded = {"body": {"rows": {"type": "array", "items": {"type": "string"}, "required": True}}}
    assert any("must be numeric or a list with maxItems" in e for e in _table_errors(by_rows, unbounded))
    low_fallback = by_rows | {"fallback": {"value": 1.0, "note": "too low"}}
    assert any("must be at least every table row" in e for e in _table_errors(low_fallback, schema))


def test_cost_table_rejects_shadowed_rows_and_ambiguous_or_non_finite_values():
    cost = _valid_table()
    cost["table"] = [
        {"when": {"body.model": "Hailuo"}, "value": 0.3},
        {"when": {"body.model": "Hailuo", "body.duration": 6}, "value": 0.4},
    ]
    cost["fallback"]["value"] = float("inf")
    cost["value"] = 1
    cost["table"][0]["unexpected"] = True
    errors = _table_errors(cost)
    assert any("unknown table row keys" in error for error in errors)
    assert any("shadowed by an earlier subset row" in error for error in errors)
    assert any("finite non-negative" in error for error in errors)
    assert any("cost.value and cost.table are mutually exclusive" in error for error in errors)


def test_cost_table_checks_enum_bounds_numeric_times_and_usage_shape():
    input_schema = _valid_input()
    input_schema["body"]["model"]["enum"] = ["Hailuo", "H3"]
    input_schema["body"]["duration"]["min"] = 2
    input_schema["body"]["label"] = {
        "type": "string", "required": False, "default": "short", "max": 10,
    }
    cost = _valid_table()
    cost["table"][0]["when"]["body.model"] = "Unknown"
    cost["table"][0]["when"]["body.duration"] = 20
    cost["table"][1]["times"] = "body.label"
    errors = _table_errors(cost, input_schema)
    assert any("not in input enum" in error for error in errors)
    assert any("above input max" in error for error in errors)
    assert any("must be numeric" in error for error in errors)

    usage = _valid_table() | {
        "settle": "usage", "usage": {"path": "usage..cost", "unit": "credits", "extra": True},
    }
    assert any("requires usage.path and usage.unit" in error for error in _table_errors(usage))


def test_validator_checks_the_endpoint_descriptor_that_replaces_the_provider_default(tmp_path, monkeypatch, capsys):
    (tmp_path / "capabilities.yaml").write_text(
        "platforms: {video-gen: Video}\n"
        "capabilities: {video-gen.from_text: Generate}\n")
    (tmp_path / "fx.yaml").write_text("credit_rates_usd: {}\n")
    (tmp_path / "tikhub.yaml").write_text(
        "provider: tikhub\n"
        "source: {docs: https://example.com/docs}\n"
        "async:\n"
        "  id_from: task_id\n"
        "  poll: {url_from: urls.get, url_hosts: [api.example.com]}\n"
        "  status: {path: status, success: [done], failure: [failed]}\n"
        "  result: {path: output.url}\n"
        "  interval: 10\n"
        "endpoints:\n"
        "  - id: tikhub.video-gen.from-text\n"
        "    capability: video-gen.from_text\n"
        "    platform: video-gen\n"
        "    method: POST\n"
        "    path: /generate\n"
        "    summary: Generate a video\n"
        "    added: '2026-09-01'\n"
        "    input:\n"
        "      body:\n"
        "        model: {type: string, required: true}\n"
        "        duration: {type: integer, required: false, default: 6, max: 10}\n"
        "    async:\n"
        "      id_from: task_id\n"
        "      poll: {url_from: urls.get, url_hosts: [api.example.com]}\n"
        "      status: {path: status, success: [succeeded], failure: [failed]}\n"
        "      result: {path: output.url}\n"
        "      interval: 10\n"
        "    cost:\n"
        "      type: per_success\n"
        "      table: [{when: {body.model: H3}, value: 0.13, times: body.duration}]\n"
        "      fallback: {value: 1.3, note: Maximum duration}\n"
        "      currency: USD\n"
        "      source: docs\n"
        "      source_url: https://example.com/pricing\n"
        "      checked: 2026-09-01\n"
        "      confidence: documented\n")
    monkeypatch.setattr(validator, "CATALOG", tmp_path)

    assert validator.main(["tikhub"]) == 0
    assert "0 error(s)" in capsys.readouterr().out


def test_async_param_location_must_agree_with_the_target_path(tmp_path, monkeypatch, capsys):
    """The worker substitutes by declared location: a pathParams id needs exactly one placeholder."""
    (tmp_path / "capabilities.yaml").write_text(
        "platforms: {video-gen: Video}\ncapabilities: {video-gen.from_text: Generate, video-gen.task.status: Poll}\n")
    (tmp_path / "fx.yaml").write_text("credit_rates_usd: {}\n")
    (tmp_path / "tikhub.yaml").write_text(
        "provider: tikhub\n"
        "source: {docs: https://example.com/docs}\n"
        "endpoints:\n"
        "  - id: tikhub.video-gen.from-text\n"
        "    capability: video-gen.from_text\n    platform: video-gen\n"
        "    method: POST\n    path: /generate\n    summary: Generate a video\n"
        "    input: {body: {prompt: {type: string, required: true}}}\n"
        "    async:\n"
        "      id_from: id\n"
        "      poll: {endpoint: tikhub.video-gen.task.status, param: {in: pathParams, name: id}}\n"
        "      status: {path: status, success: [done], failure: [failed]}\n"
        "      result: {path: url}\n"
        "      interval: 10\n"
        "    cost: {type: per_success, table: [{when: {body.prompt: a}, value: 0.1}],\n"
        "           fallback: {value: 0.1, note: flat}, currency: USD, settle: usage,\n"
        "           usage: {path: usage.cost, unit: usd}, source: docs,\n"
        "           source_url: https://example.com/pricing, checked: 2026-09-01, confidence: documented}\n"
        "  - id: tikhub.video-gen.task.status\n"
        "    kind: utility\n    capability: video-gen.task.status\n    platform: video-gen\n"
        "    method: GET\n    path: /tasks\n    summary: Poll\n"
        "    input: {pathParams: {id: {type: string, required: true}}}\n"
        "    cost: {type: free, value: 0, currency: USD, unit: call}\n")
    monkeypatch.setattr(validator, "CATALOG", tmp_path)
    assert validator.main(["tikhub"]) != 0
    out = capsys.readouterr().out
    assert "needs exactly one {id} in the target path" in out


def _flat_usage_cost() -> dict:
    return {"type": "per_call", "value": 0.0005, "currency": "USD", "per": 1, "unit": "call",
            "fallback": {"value": 0.0005, "note": "small ceiling; the reported cost settles"},
            "settle": "usage", "usage": {"path": "usage.cost", "unit": "usd"},
            "source": "docs", "source_url": "https://example.com/pricing",
            "checked": "2026-09-23", "confidence": "documented"}


@pytest.mark.parametrize(("mutate", "error", "warned"), [
    ({}, None, True),
    ({"worst_case": 0.01}, None, False),
    ({"worst_case": 0.0001}, "below the hold it raises", False),
    ({"worst_case": -1}, "must be a positive number", False),
    ({"worst_case": 0.01, "settle": None, "usage": None, "fallback": None,
      "reported_charge": {"path": "cost", "unit": "usd"}}, None, False),
    ({"worst_case": 0.01, "settle": None, "usage": None, "fallback": None},
     "belongs beside settle: usage or reported_charge", False),
])
def test_a_usage_row_declares_the_worst_case_its_hold_covers(mutate, error, warned):
    cost = {k: v for k, v in (_flat_usage_cost() | mutate).items() if v is not None}
    errors: list[str] = []
    warnings: list[str] = []
    validator.check_cost(cost, "x", errors, warnings, provider="openrouter")
    assert (error is None and errors == []) or any(error in e for e in errors)
    assert any("worst_case" in w for w in warnings) is warned


@pytest.mark.parametrize(("provider", "accepted"), [("crawl4ai", True), ("openrouter", False)])
def test_a_worst_case_stands_on_a_provider_whose_charge_rides_a_header(provider, accepted):
    cost = {"type": "per_success", "value": 1.76, "worst_case": 50, "currency": "credit", "per": 1,
            "unit": "call", "source": "observed", "source_url": "https://example.com/pricing",
            "checked": "2026-12-16", "confidence": "verified"}
    errors: list[str] = []
    validator.check_cost(cost, "x", errors, [], provider=provider)
    assert (not any("worst_case" in e for e in errors)) is accepted


def test_flat_price_usage_settlement_is_accepted():
    """A synchronous per-call price may settle the reply's own charge (`_platform_settle` hands
    the buffered body to the usage basis), so no async descriptor or table is required."""
    errors: list[str] = []
    validator.check_cost(_flat_usage_cost(), "x", errors, [], provider="openrouter")
    assert errors == []


@pytest.mark.parametrize(("mutate", "message"), [
    (lambda c: c.pop("fallback"), "requires a fallback mapping"),
    (lambda c: c.update(fallback={"value": 0.0005}), "fallback.note must explain"),
    (lambda c: c.update(fallback={"value": float("inf"), "note": "x"}), "finite non-negative"),
    (lambda c: c.pop("usage"), "requires usage.path and usage.unit"),
    (lambda c: c.update(usage={"path": "usage..cost", "unit": "usd"}),
     "requires usage.path and usage.unit"),
    (lambda c: c.update(usage={"path": "usage.cost", "unit": "tokens"}),
     "needs a numeric fx.yaml unit_rates_usd entry"),
    (lambda c: c.update(settle="base"), "usage is only valid with settle: usage"),
    (lambda c: c.update(settle="later"), "supports only 'base', 'modifiers', 'usage', 'quantity' or 'terminal_presence'"),
])
def test_flat_price_usage_settlement_rejects_bad_shapes(mutate, message):
    cost = _flat_usage_cost()
    mutate(cost)
    errors: list[str] = []
    validator.check_cost(cost, "x", errors, [], provider="openrouter")
    assert any(message in e for e in errors), errors


def test_usage_settlement_block_and_finite_interval():
    cost = _valid_table()
    cost.update(settle="usage", usage={"path": "usage.cost", "unit": "usd"})
    errors: list[str] = []
    validator.check_cost_table(cost, _valid_input(), "x", errors)
    assert errors == []
    descriptor = _valid_async()
    descriptor["interval"] = float("nan")
    errors = []
    validator.check_async_descriptor(descriptor, "x", "demo", {}, {"type": "per_success"}, errors)
    assert any("finite" in e for e in errors)


def test_async_descriptor_rejects_a_retired_or_broken_poll_target():
    errors: list[str] = []
    index = {"demo.video-gen.status": {
        "provider": "demo", "kind": "utility", "method": "GET", "path": "/tasks/{task_id}",
        "status": "retired",
        "input": {"pathParams": {"task_id": {"type": "string", "required": True}}}}}
    validator.check_async_descriptor(_valid_async(), "demo.yaml:submit", "demo", index,
                                     {"type": "per_success"}, errors)
    assert any("marked 'retired'" in e for e in errors)


@pytest.mark.parametrize('rule', [
    {'path': 'billing.charge', 'unit': 'usd'},
    {'path': 'billing.charge', 'unit': 'credit'},
    {'path': 'billing.charge', 'unit': 'credits'},
    {'path': '', 'unit': 'usd'},
    {'path': 'billing.charge', 'unit': 'usd', 'scale': 2},
])
def test_reported_charge_requires_supported_units_and_path(rule):
    cost = dict(catalog_store.load().by_id['trykitt.people.email.find']['cost'])
    cost['reported_charge'] = rule
    errors = []
    validator.check_cost(cost, 'test', errors, [], provider='serper')
    assert bool(errors) is (rule not in (
        {'path': 'billing.charge', 'unit': 'usd'},
        {'path': 'billing.charge', 'unit': 'credit'},
    ))


@pytest.mark.parametrize("rule,ok", [
    ({"in": "query", "name": "max_cost_usd", "unit": "usd"}, True),
    ({"in": "header", "name": "max_cost_usd", "unit": "usd"}, False),
    ({"in": "query", "name": "max_cost_usd", "unit": "micro"}, False),
    ({"in": "query", "name": "", "unit": "usd"}, False),
    ({"in": "query", "name": "max-cost", "unit": "usd"}, False),
    ({"in": "query", "name": "max_cost_usd", "unit": "usd", "extra": 1}, False),
    (None, False),
])
def test_ceiling_param_shape(rule, ok):
    errors: list[str] = []
    validator.check_ceiling_param(rule, "test", errors, prefix="cost.ceiling_param")
    assert bool(errors) is not ok
    cost = dict(catalog_store.load().by_id["trykitt.people.email.find"]["cost"])
    cost["ceiling_param"] = rule
    errors = []
    validator.check_cost(cost, "test", errors, [], provider="serper")
    assert bool(errors) is not ok


def test_reported_credit_charge_requires_a_provider_fx_rate():
    cost = dict(catalog_store.load().by_id['trykitt.people.email.find']['cost'])
    cost['reported_charge'] = {'path': 'billing.charge', 'unit': 'credit'}
    errors = []
    validator.check_cost(cost, 'test', errors, [], provider='no-such-provider')
    assert any('needs a numeric fx.yaml credit_rates_usd entry' in error for error in errors)


@pytest.mark.parametrize('rule,valid', [
    ({'body.realtime': True}, True),
    ({'body.realtime': False}, True),       # the field takes any boolean; the pin is treg's key's own
    ({'body.realtime': 1}, False),
    ({'body.missing': True}, False),
    ({'queryParams.realtime': True}, False),
    ({'queryParams.memory': 1024}, True),
    ({'queryParams.memory': '1024'}, False),
    ({'queryParams.memory': 64}, False),     # below the declared range
    ({'body.mode': 'sync'}, True),
    ({'body.mode': 'async'}, False),        # outside the declared enum
    ({'queryParams.type': None}, True),     # null: must be absent, declared or not
    ({'body.realtime': None}, True),        # a declared body field may be absent-only too
    ({'body.missing': None}, False),        # an absent-only body field is a declared one
    ({'headers.x-key': None}, True),        # null: the header must be absent, declared or not
    ({'pathParams.model': ['stable', 'stable-preview']}, True),   # a path or query pin may list values
    ({'pathParams.model': 'stable'}, True),
    ({'queryParams.memory': [1024, 2048]}, True),
    ({'pathParams.model': []}, False),
    ({'queryParams.memory': [1024, '2048']}, False),
    ({'body.mode': ['sync']}, False),       # a body pin is one value
    ({}, False),
])
def test_platform_request_pins_a_value_its_field_declares(rule, valid):
    errors = []
    validator.check_platform_request(rule, {'body': {
        'realtime': {'type': 'boolean'}, 'mode': {'type': 'string', 'enum': ['sync']},
    }, 'queryParams': {'memory': {'type': 'integer', 'min': 128}},
        'pathParams': {'model': {'type': 'string', 'required': True}}}, 'test', errors)
    assert (not errors) is valid


_PATH_ENUM_INPUT = {'pathParams': {'model': {'type': 'string', 'required': True, 'enum': ['stable']}}}


@pytest.mark.parametrize('extra,valid', [
    ({}, False),                                                   # treg's key would run any model
    ({'platform_request': {'pathParams.model': ['stable']}}, True),
    ({'platform_request': {'body.mode': 'sync'}}, False),          # a pin on another field
    ({'scope': 'own_account'}, True),                              # treg's key never serves it
    ({'platform_blocked': True}, True),
])
def test_a_path_enum_on_a_row_treg_serves_is_a_platform_pin(extra, valid):
    errors = []
    validator.check_path_enum_pins({'input': _PATH_ENUM_INPUT, **extra}, 'test', errors)
    assert (not errors) is valid


_LABEL_INPUT = {'body': {'agent': {'type': 'string'}, 'credits': {'type': 'integer'}},
                'pathParams': {'label': {'type': 'string'}}, 'headers': {'x-agent': {'type': 'string'}}}


@pytest.mark.parametrize('rule,valid', [
    (['body.agent'], True),
    (['pathParams.label', 'headers.x-agent'], True),
    (['body.credits'], False),          # a label is text, never a number
    (['body.missing'], False),
    (['body.agent', 'body.agent'], False),
    ([], False),
    ('body.agent', False),
])
def test_team_label_names_declared_text_fields(rule, valid):
    errors = []
    validator.check_team_label(rule, _LABEL_INPUT, 'test', errors)
    assert (not errors) is valid


@pytest.mark.parametrize('rule,valid', [
    (['body.notify.email'], True),
    (['body.notify'], False),            # an object, not an address
    (['pathParams.label'], False),
    (['body.nope'], False),
    ([], False),
])
def test_caller_email_names_declared_text_fields(rule, valid):
    errors = []
    validator.check_caller_email(rule, {**_LABEL_INPUT, 'body': {**_LABEL_INPUT['body'], 'notify': {
        'type': 'object', 'properties': {'email': {'type': 'string'}}}}}, 'test', errors)
    assert (not errors) is valid


_QTY = {'type': 'per_success', 'value': 1, 'currency': 'credit', 'per': 1, 'unit': 'credit',
        'quantity': {'field': 'body.credits', 'max': 100000}, 'settle': 'quantity'}


@pytest.mark.parametrize('patch,valid', [
    ({}, True),
    ({'quantity': {'field': 'body.agent', 'max': 10}}, False),        # not an integer field
    ({'quantity': {'field': 'body.credits'}}, False),                  # no maximum
    ({'quantity': {'field': 'body.credits', 'max': 0}}, False),
    ({'settle': None}, False),                                         # must settle at what was bought
    ({'type': 'per_call'}, False),
    ({'quantity': {'field': 'body.credits', 'max': 10, 'applied': 'added'}}, True),
    ({'quantity': {'field': 'body.credits', 'max': 10, 'applied': 5}}, False),
    ({'reported_charge': {'path': 'cost', 'unit': 'credit'}}, False),  # a report must not change it
])
def test_a_quantity_price_is_bounded_and_settles_at_what_was_bought(patch, valid):
    cost = {k: v for k, v in {**_QTY, **patch}.items() if v is not None}
    errors = []
    validator.check_cost_quantity(cost, _LABEL_INPUT, 'test', errors)
    assert (not errors) is valid


def test_octen_rate_table_matches_displayed_base_and_requires_every_meter():
    base = {"currency": "USD", "value": 5, "per": 1000,
            "octen_rates": {"call": 0.005, "full_content_extra": 0.0005}}
    errors = []
    validator.check_octen_rates("octen.web.search", base, "test", errors)
    assert errors == []
    for cost in (base | {"octen_rates": {"call": 0.005}},
                 base | {"octen_rates": {"call": 0.005, "full_content_extra": -0.0005}},
                 base | {"value": 1}):
        errors = []
        validator.check_octen_rates("octen.web.search", cost, "test", errors)
        assert errors


def test_enrichlayer_result_rule_requires_bounded_declared_credit_price():
    schema = {"queryParams": {"page_size": {"type": "string"},
                              "use_cache": {"type": "string"}}}
    base = {"type": "per_result", "currency": "credit", "value": 3, "per": 1,
            "enrichlayer": {"field": "results", "max_page": 10,
                            "extra_per_result": {"use_cache": {"if-recent": 2}}}}
    errors = []
    validator.check_enrichlayer_rule(base, schema, "test", errors)
    assert errors == []
    for broken in (
        {**base, "enrichlayer": {"field": "results", "max_page": 0}},
        {**base, "enrichlayer": {"field": "results", "max_page": 11}},
        {**base, "enrichlayer": {"field": "wrong", "max_page": 10}},
        {**base, "enrichlayer": {"field": "results", "max_page": 10,
                                  "extra_per_result": {"missing": {"on": 2}}}},
        {**base, "enrichlayer": {"field": "results", "max_page": 10,
                                  "extra_per_result": {"use_cache": {"if-recent": -1}}}},
    ):
        errors = []
        validator.check_enrichlayer_rule(broken, schema, "test", errors)
        assert errors


# ---- ContactOut ----


def test_contactout_person_routes_cannot_recapture_pii():
    import yaml
    path = Path(__file__).parents[1] / "src" / "treg" / "catalog" / "contactout.yaml"
    endpoints = yaml.safe_load(path.read_text())["endpoints"]
    safe = {"contactout.people.count", "contactout.people.email.verify",
            "contactout.companies.search", "contactout.companies.enrich"}
    structural = {"contactout.people.contact.work", "contactout.people.contact.phone",
                  "contactout.people.contact.personal", "contactout.people.audience.email-hash",
                  "contactout.people.email.verify.batch", "contactout.people.contact.batch",
                  "contactout.people.search", "contactout.people.search.reveal",
                  "contactout.people.decision-makers", "contactout.people.decision-makers.reveal",
                  "contactout.people.linkedin.enrich", "contactout.people.email.enrich"}
    shared = {"contactout.people.enrich.work_email": "contactout.people.enrich",
              "contactout.people.enrich.personal_email": "contactout.people.enrich"}
    for ep in endpoints:
        if ep["id"] in safe:
            continue
        assert ep["untestable"]
        assert not any(key in ep for key in ("test_request", "verified"))
        example = path.parent / "examples" / (shared.get(ep["id"], ep["id"]) + ".json")
        if ep["id"] in structural or ep["id"] in shared or ep["id"] in shared.values():
            assert ep["example_response"] == "examples/" + example.name
            payload = example.read_text()
            if ep.get("terminal_example_response"):
                payload += (path.parent / ep["terminal_example_response"]).read_text()
            assert any(fake in payload for fake in ("example.invalid", "+10000000000", "routing-fixture"))
        else:
            assert "example_response" not in ep
            assert not example.exists()


@pytest.mark.parametrize('display,valid', [
    ({'unit':'records','grouped':True,'round_up':True}, True),
    ({'unit':'item','variable':True}, True),
    ({'unit':'call','maximum':True}, True),
    ({'unit':'call','maximum':'yes'}, False),
    ({'unit':'records','round_up':True}, False),
    ({'unit':'item','variable':'yes'}, False),
    ({'unit':''}, False),
    ({'unit':'item','provider':'sumble'}, False),
])
def test_generic_price_display_metadata(display, valid):
    cost = {'type':'per_result','value':1,'currency':'USD','per':25,'unit':'record',
            'source':'docs','source_url':'https://example.com','checked':'2026-09-09',
            'confidence':'documented','display':display}
    errors = []
    validator.check_cost(cost, 'test', errors, [])
    assert (not errors) == valid


def test_price_table_may_disclose_its_validated_maximum_or_its_unit_price_only():
    base = {'type':'per_success', 'table':[{'when':{'body.mode':'basic'}, 'value':1}],
            'fallback':{'value':2, 'note':'documented upper bound'}, 'currency':'USD', 'unit':'call',
            'source':'docs', 'source_url':'https://example.com', 'checked':'2026-09-21',
            'confidence':'documented'}
    input_schema = {'body': {'mode': {'type':'string', 'required':True, 'enum':['basic']}}}
    errors = []
    validator.check_cost(base | {'display':{'unit':'call', 'maximum':True}}, 'test', errors, [], input_schema)
    assert not errors
    errors = []
    validator.check_cost(base | {'display':{'unit':'page', 'value':1}}, 'test', errors, [], input_schema)
    assert not errors
    errors = []
    validator.check_cost(base | {'display':{'unit':'call'}}, 'test', errors, [], input_schema)
    assert any('table maximum' in error for error in errors)


@pytest.mark.parametrize('patch,valid', [
    ({}, True), ({'strict_query': 'yes'}, False), ({'method': 'POST'}, True),
    ({'method': 'POST', 'input': {'queryParams': {'mode': {'type': 'string'}},
                                 'body': {'extra': {'type': 'string'}}}}, False),
    ({'path': '/{id}'}, False),
    ({'input': {'queryParams': {'mode': 'string'}}}, False),
])
def test_strict_query_contract_validation(patch, valid):
    ep = {'strict_query': True, 'method': 'GET', 'path': '/lookup',
          'input': {'queryParams': {'mode': {'type': 'string', 'enum': ['true']}}}}
    errors = []
    validator.check_strict_query(ep | patch, 'example', errors)
    assert bool(errors) is not valid


def test_strict_query_accepts_a_declared_path_parameter():
    ep = {'strict_query': True, 'method': 'GET', 'path': '/jobs/{id}',
          'input': {'pathParams': {'id': {'type': 'string', 'required': True}}}}
    errors = []
    validator.check_strict_query(ep, 'example', errors)
    assert not errors


def test_body_allowlist_object_item_presence_rules():
    ep = {'body_allowlist': True, 'method': 'POST',
          'input': {'body': {'data': {'type': 'array', 'items': {'type': 'object'},
                                      'item_required_any': ['email', 'linkedin']}}}}
    errors = []
    validator.check_body_allowlist(ep, 'example', errors)
    assert not errors
    ep['input']['body']['data']['item_required_any'] = []
    validator.check_body_allowlist(ep, 'example', errors)
    assert any('item_required_any' in error for error in errors)


@pytest.mark.parametrize('patch,valid', [
    ({}, True),
    ({'strict_body': 'yes'}, False),
    ({'method': 'GET'}, False),
    ({'input': {'body': {'items': {'type': 'array', 'items': {'type': 'object'}, 'minItems': 2, 'maxItems': 1}}}},
     False),
])
def test_strict_body_contract_validation(patch, valid):
    ep = {'strict_body': True, 'method': 'POST', 'path': '/lookup',
          'input': {'body': {'items': {'type': 'array', 'items': {'type': 'object'}, 'minItems': 1, 'maxItems': 1}}}}
    errors = []
    validator.check_strict_body(ep | patch, 'example', errors)
    assert bool(errors) is not valid


@pytest.mark.parametrize('formerly,body_allowlist,valid', [
    (['countries'], True, True),
    (['countries'], False, False),
    (['pageSize'], True, False),
    ([], True, False),
    (['countries', 'countries'], True, False),
])
def test_formerly_names_old_top_level_keys_once(formerly, body_allowlist, valid):
    ep = {'body_allowlist': body_allowlist, 'method': 'POST', 'path': '/search',
          'input': {'body': {'pageSize': {'type': 'integer'},
                             'filter': {'type': 'object', 'properties': {
                                 'country': {'type': 'array', 'formerly': formerly}}}}}}
    errors = []
    validator.check_formerly(ep, 'example', errors)
    assert bool(errors) is not valid


@pytest.mark.parametrize('parent_type,valid', [
    ('object', True), (['object', 'string'], True), ('string', False), (None, False),
])
def test_formerly_needs_a_parent_that_takes_an_object(parent_type, valid):
    term = {'properties': {'entity': {'type': 'string', 'formerly': ['old']}}}
    if parent_type is not None:
        term['type'] = parent_type
    ep = {'body_allowlist': True, 'method': 'POST', 'path': '/search', 'input': {'body': {'term': term}}}
    errors = []
    validator.check_formerly(ep, 'example', errors)
    assert bool(errors) is not valid


@pytest.mark.parametrize('ep', [
    {'method': 'GET', 'path': '/search', 'input': {'queryParams': {'formerly': {'type': 'string'}}}},
    {'method': 'POST', 'path': '/search', 'input': {'body': {
        'company': {'type': 'object', 'example': {'formerly': 'OldCo'},
                    'properties': {'formerly': {'type': 'string', 'enum': ['formerly']}}}}}},
])
def test_an_upstream_field_or_value_named_formerly_is_not_a_declaration(ep):
    errors = []
    validator.check_formerly(ep, 'example', errors)
    assert not errors


def test_formerly_is_refused_on_a_provider_shared_query_parameter():
    errors = []
    validator.check_provider_query_params(
        {'pageProbe': {'type': 'string', 'formerly': ['oldPage']}}, 'example', errors)
    assert any('formerly' in error for error in errors)
    errors = []
    validator.check_provider_query_params({'formerly': {'type': 'string'}}, 'example', errors)
    assert not errors


def test_formerly_is_refused_outside_a_nested_body_property():
    ep = {'body_allowlist': True, 'method': 'POST', 'path': '/search',
          'input': {'body': {'country': {'type': 'array', 'formerly': ['countries']}}}}
    errors = []
    validator.check_formerly(ep, 'example', errors)
    assert errors


@pytest.mark.parametrize('patch,valid', [
    ({}, True),
    ({'body_allowlist': 'yes'}, False),
    ({'method': 'GET'}, False),
    ({'input': {'body': {}}}, False),
])
def test_body_allowlist_contract_validation(patch, valid):
    ep = {'body_allowlist': True, 'method': 'POST', 'path': '/lookup',
          'input': {'body': {'domain': {'type': 'string', 'required': True}}}}
    errors = []
    validator.check_body_allowlist(ep | patch, 'example', errors)
    assert bool(errors) is not valid


@pytest.mark.parametrize('patch,valid', [
    ({}, True),
    ({'platform_auth': 'provider'}, False),
    ({'method': 'POST'}, False),
    ({'cost': {'type': 'per_success', 'value': 0.02}}, False),
    ({'verified': ''}, False),
    ({'scope': 'own_account'}, False),
    ({'authorization_method': 'oauth'}, False),
    ({'async': {'poll': {}}}, False),
    ({'cost': None, 'price': {'value': '0'}}, True),
    ({'cost': None, 'price': {'value': '0.0'}}, True),
    ({'cost': None, 'price': {'value': '0.00'}}, True),
    ({'cost': None, 'price': {'value': '0.02'}}, False),
    ({'cost': None, 'price': {'value': 'free'}}, False),
])
def test_anonymous_platform_auth_is_a_verified_free_read_only_contract(patch, valid):
    ep = {
        'id': 'example.public.values',
        'platform_auth': 'anonymous',
        'method': 'GET',
        'scope': 'any_account',
        'cost': {'type': 'free', 'value': 0, 'currency': 'USD', 'unit': 'call'},
        'verified': '2026-09-15',
    }
    errors = []
    validator.check_platform_auth(ep | patch, 'example', errors)
    assert (not errors) is valid


def test_anonymous_platform_auth_refuses_a_priced_v2_row_naming_the_free_price():
    ep = {'id': 'example.public.values', 'platform_auth': 'anonymous', 'method': 'GET',
          'scope': 'any_account', 'price': {'value': '0.02'}, 'verified': '2026-09-15'}
    errors = []
    validator.check_platform_auth(ep, 'example', errors)
    assert errors == ["example: platform_auth anonymous requires cost.type free (in v2, price.value '0')"]


def test_missing_platform_auth_normalizes_as_absent():
    normalized = catalog_store._normalize({
        'id': 'example.public.values',
        'method': 'GET',
        'path': '/values',
    }, 'example', Path('.'))
    assert normalized['platform_auth'] is None


def _proposal_findings(taxonomy, docs):
    errors: list[str] = []
    warnings: list[str] = []
    validator.check_proposed_capabilities(taxonomy, docs, errors, warnings)
    return errors, warnings


def _provider(name, proposed=None, used=()):
    return (f"{name}.yaml", {"provider": name, "proposed_capabilities": proposed or {},
                             "endpoints": [{"id": f"{name}.{cap}", "capability": cap} for cap in used]})


def test_proposed_capability_already_in_the_taxonomy_is_an_error():
    errors, _ = _proposal_findings(
        {"web.search": "Search the open web"},
        [_provider("exa", {"web.search": "Search the web by meaning"}, used=["web.search"])],
    )
    assert errors == ["proposed_capabilities web.search: already in capabilities.yaml; "
                      "delete the proposal from ['exa.yaml']"]


def test_one_proposed_id_with_two_descriptions_is_an_error_but_punctuation_is_not():
    errors, _ = _proposal_findings({}, [
        _provider("tomba", {"phones.verify": "Validate & format a phone number"}),
        _provider("trestleiq", {"phones.verify": "Validate and format a phone number"}),
    ])
    assert len(errors) == 1 and "different descriptions" in errors[0]

    errors, _ = _proposal_findings({}, [
        _provider("a", {"web.crawl.results": "List the pages produced by a website crawl"}),
        _provider("b", {"web.crawl.results": "List the pages produced by a website crawl."}),
    ])
    assert errors == []


def test_a_proposal_two_providers_use_warns_to_promote_it():
    _, warnings = _proposal_findings({}, [
        _provider("exa", {"web.answer": "Answer a question from the web"}, used=["web.answer"]),
        _provider("olostep", used=["web.answer"]),
    ])
    assert warnings == ["proposed_capabilities web.answer: used by ['exa', 'olostep']; "
                        "promote it to capabilities.yaml"]

    # one provider using it from both tiers is still one provider
    _, warnings = _proposal_findings({}, [
        _provider("exa", {"web.answer": "Answer a question from the web"}, used=["web.answer"]),
        ("exa.extended.yaml", {"provider": "exa", "endpoints": [{"id": "exa.x", "capability": "web.answer"}]}),
    ])
    assert warnings == []


def test_two_ids_of_one_platform_with_one_description_warn_across_taxonomy_and_proposals():
    _, warnings = _proposal_findings(
        {"companies.similar": "Find companies similar to a seed company",
         "people.lookalike": "Find companies similar to a seed company"},
        [_provider("findymail", {"companies.lookalike": "Find companies similar to a seed company!"})],
    )
    assert warnings == ["capabilities ['companies.lookalike', 'companies.similar'] share the description "
                        "'find companies similar to a seed company'; unify them on one id or tell the jobs apart"]



_TERMS = [{"path": "usageMetadata.promptTokenCount", "rate": 0.000002},
          {"path": "usageMetadata.candidatesTokensDetails[modality=IMAGE].tokenCount",
           "rate": 0.000108}]


def test_usage_terms_are_accepted_for_a_multi_meter_response():
    cost = _flat_usage_cost()
    cost["usage"] = {"terms": _TERMS, "unit": "usd"}
    errors: list[str] = []
    validator.check_cost(cost, "x", errors, [], provider="google-ai")
    assert errors == []


def test_usage_terms_may_count_in_the_providers_credit():
    """Icypeas bills a bulk file per counted row in credits: the rates stay in credits and fx.yaml
    prices them, instead of a dollar rate copied into the row."""
    cost = _flat_usage_cost()
    cost["usage"] = {"unit": "credit", "terms": [{"path": "files[task=email-search].found", "rate": 1},
                                                  {"path": "files[task=email-verification].done", "rate": 0.1}]}
    errors: list[str] = []
    validator.check_cost(cost, "x", errors, [], provider="icypeas")
    assert errors == []


@pytest.mark.parametrize(("usage", "message"), [
    ({"terms": [], "unit": "usd"}, "usage.terms must be"),
    ({"terms": [{"path": "a.b"}], "unit": "usd"}, "usage.terms must be"),
    ({"terms": [{"path": "a..b", "rate": 1}], "unit": "usd"}, "usage.terms must be"),
    ({"terms": [{"path": "a[b]", "rate": 1}], "unit": "usd"}, "usage.terms must be"),
    # The runtime splits on dots before reading a selector, so a dotted value would read as zero.
    ({"terms": [{"path": "a[version=v1.2].b", "rate": 1}], "unit": "usd"}, "usage.terms must be"),
    ({"terms": [{"path": "a.b", "rate": 0}], "unit": "usd"}, "usage.terms must be"),
    ({"terms": [{"path": "a.b", "rate": float("nan")}], "unit": "usd"}, "usage.terms must be"),
    ({"terms": [{"path": "a.b", "rate": 1}], "unit": "credit"}, "needs a numeric fx.yaml credit_rates_usd"),
    ({"terms": [{"path": "a.b", "rate": 1}], "path": "a.b", "unit": "usd"},
     "or usage.terms and usage.unit"),
])
def test_usage_terms_reject_bad_shapes(usage, message):
    cost = _flat_usage_cost()
    cost["usage"] = usage
    errors: list[str] = []
    validator.check_cost(cost, "x", errors, [], provider="google-ai")
    assert any(message in e for e in errors), errors



def _spooled_endpoint() -> dict:
    cost = _flat_usage_cost()
    cost["usage"] = {"terms": _TERMS, "unit": "usd"}
    return {"id": "google-ai.image-gen.demo", "cost": cost, "spooled_response": True}


def test_spooled_response_settles_from_reported_usage():
    errors: list[str] = []
    validator.check_spooled_response(_spooled_endpoint(), None, "x", errors)
    assert errors == []


@pytest.mark.parametrize(("mutate", "is_async", "message"), [
    (lambda ep: ep.update(spooled_response={"evidence": ["usageMetadata"]}), False, "must be true"),
    (lambda ep: ep.update(spooled_response=False), False, "must be true"),
    (lambda ep: ep.update(resource_ownership={"requires": {}}), False, "cannot be combined"),
    (lambda ep: None, True, "cannot be combined"),
    (lambda ep: ep["cost"].update(settle="base"), False, "settle: usage or an expect success rule"),
])
def test_spooled_response_rejects_bodies_something_else_must_read(mutate, is_async, message):
    ep = _spooled_endpoint()
    mutate(ep)
    errors: list[str] = []
    validator.check_spooled_response(ep, {"id_from": "id"} if is_async else None, "x", errors)
    assert any(message in e for e in errors), errors


def test_a_fixed_price_spools_when_its_success_rule_is_declared():
    """A per-song price has no meters: the `expect` leaf is the evidence a spooled answer keeps."""
    ep = _spooled_endpoint()
    ep["cost"].update(settle="base")
    ep["cost"].pop("usage")
    ep["expect"] = {"json_path": "candidates.0.finishReason", "equals": "STOP"}
    errors: list[str] = []
    validator.check_spooled_response(ep, None, "x", errors)
    assert errors == []


def test_echoes_credential_is_accepted_in_provider_defaults_and_on_one_endpoint(
    tmp_path, monkeypatch, capsys,
):
    """Graph's files set `echoes_credential` in `defaults:`; a provider can also set it on one
    row, and a row's `false` opts out of the default."""
    (tmp_path / "capabilities.yaml").write_text(
        "platforms: {web: Web}\ncapabilities: {web.read: Read a page}\n")
    (tmp_path / "fx.yaml").write_text("credit_rates_usd: {}\n")
    row = ("  - id: {provider}.web.{name}\n    capability: web.read\n    platform: web\n"
           "    method: GET\n    path: /{name}\n    summary: Read a page\n    added: '2026-11-27'\n"
           "    cost: {{type: free, value: 0, currency: USD, unit: call}}\n")
    (tmp_path / "facebook.yaml").write_text(
        "provider: facebook\nsource: {docs: https://example.com/docs}\n"
        "defaults:\n  echoes_credential: true\nendpoints:\n"
        + row.format(provider="facebook", name="page")
        + row.format(provider="facebook", name="raw") + "    echoes_credential: false\n")
    (tmp_path / "tikhub.yaml").write_text(
        "provider: tikhub\nsource: {docs: https://example.com/docs}\nendpoints:\n"
        + row.format(provider="tikhub", name="page") + "    echoes_credential: true\n"
        + row.format(provider="tikhub", name="plain"))
    monkeypatch.setattr(validator, "CATALOG", tmp_path)

    assert validator.main(["facebook", "tikhub"]) == 0
    assert "0 error(s)" in capsys.readouterr().out
    rows = catalog_store.load(directory=tmp_path).by_id
    assert {endpoint: row["echoes_credential"] for endpoint, row in rows.items()} == {
        "facebook.web.page": True, "facebook.web.raw": False, "tikhub.web.page": True,
        "tikhub.web.plain": False}


def test_the_catalog_loader_keeps_dates_as_strings(tmp_path):
    from treg.domain.catalog.schema import files
    (tmp_path / "row.yaml").write_text("checked: 2026-09-01\n")
    assert files.read_yaml(tmp_path / "row.yaml") == {"checked": "2026-09-01"}


def _per_result_cost(**extra):
    return {
        "type": "per_result", "value": 1, "currency": "USD", "per": 1, "unit": "keyword",
        "source": "docs", "source_url": "https://example.com/pricing", "checked": "2026-10-28",
        "confidence": "documented",
        "reserve": {"rows": {"param": "queryParams.limit",
                             "default": {"value": 100, "source": "docs"}, "max": 1000}},
    } | extra


_LIMIT_INPUT = {"queryParams": {"limit": {"type": "integer", "required": False}}}


def _cost_errors(cost, example=None):
    errors: list[str] = []
    validator.check_cost(cost, "x", errors, [], _LIMIT_INPUT)
    if isinstance(cost.get("settle"), dict):
        validator.check_cost_settle_count(cost, example, "x", errors)
    return errors


def test_cost_reserve_accepts_rows_and_entities():
    assert _cost_errors(_per_result_cost()) == []
    assert _cost_errors(_per_result_cost(reserve={"entities": {}})) == []


@pytest.mark.parametrize("reserve", [
    {"rows": {"param": "queryParams.size", "default": {"value": 100, "source": "docs"}, "max": 1000}},
    {"rows": {"param": "queryParams.limit", "default": {"value": 100}, "max": 1000}},
    {"rows": {"param": "queryParams.limit", "default": {"value": 100, "source": "guess"}, "max": 1000}},
    {"rows": {"param": "queryParams.limit", "default": {"value": 2000, "source": "docs"}, "max": 1000}},
    {"rows": {"param": "queryParams.limit", "default": {"value": 100, "source": "docs"}}},
    {"rows": {"param": "limit", "default": {"value": 100, "source": "docs"}, "max": 1000}},
    {"entities": {"param": "body.keywords"}},
    {"rows": {}, "entities": {}},
])
def test_cost_reserve_rejects_each_invalid_shape(reserve):
    assert any("cost.reserve" in e for e in _cost_errors(_per_result_cost(reserve=reserve)))


def test_cost_reserve_requires_a_per_result_price():
    errors = _cost_errors(_per_result_cost(type="per_call"))
    assert any("cost.reserve requires a per_result price" in e for e in errors)


def test_settle_count_needs_a_rows_hold_one_row_per_price_and_a_list_in_the_example():
    example = {"keywords": [{"keyword": "a"}], "total": 1}
    counted = {"count": {"path": "keywords"}}
    assert _cost_errors(_per_result_cost(settle=counted), example) == []
    for cost, message in (
        (_per_result_cost(settle=counted, reserve=None), "requires cost.reserve"),
        (_per_result_cost(settle=counted, per=10), "requires per: 1"),
        (_per_result_cost(settle=counted, reported_charge={"path": "cost", "unit": "usd"}),
         "without cost.settle"),
        (_per_result_cost(settle={"count": {"path": "total"}}), "is not a list in the example_response"),
        (_per_result_cost(settle={"count": {"path": "keywords", "where": "x"}}), "requires {count"),
        (_per_result_cost(settle={"count": {"path": "keywords"}, "reported": {}}), "requires {count"),
    ):
        assert any(message in e for e in _cost_errors(cost, example)), message


def _entity_row_catalog(tmp_path, endpoint_id: str, reserve: str = "") -> None:
    (tmp_path / "capabilities.yaml").write_text(
        "platforms: {google: Google}\ncapabilities: {google.keywords.ideas: Ideas}\n")
    (tmp_path / "fx.yaml").write_text("credit_rates_usd: {}\n")
    (tmp_path / "tikhub.yaml").write_text(
        "provider: tikhub\n"
        "source: {docs: https://example.com/docs}\n"
        "endpoints:\n"
        f"  - id: {endpoint_id}\n"
        "    capability: google.keywords.ideas\n"
        "    platform: google\n"
        "    method: GET\n"
        "    path: /ideas\n"
        "    summary: Keyword ideas\n"
        "    added: '2026-10-28'\n"
        "    input:\n"
        "      queryParams:\n"
        "        limit: {type: integer, required: false}\n"
        "    cost:\n"
        "      type: per_result\n"
        "      value: 0.001\n"
        "      currency: USD\n"
        "      unit: keyword\n"
        "      source: docs\n"
        "      source_url: https://example.com/pricing\n"
        "      checked: '2026-10-28'\n"
        "      confidence: documented\n" + reserve)


def test_an_entity_unit_per_result_row_must_declare_how_it_reserves(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(validator, "CATALOG", tmp_path)
    _entity_row_catalog(tmp_path, "tikhub.google.keywords.ideas")
    assert validator.main(["tikhub"]) == 1
    assert "needs cost.reserve" in capsys.readouterr().out

    _entity_row_catalog(tmp_path, "tikhub.google.keywords.ideas", "      reserve: {entities: {}}\n")
    assert validator.main(["tikhub"]) == 0


def test_the_undeclared_reserve_list_only_shrinks(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(validator, "CATALOG", tmp_path)
    monkeypatch.setattr(validator, "UNDECLARED_RESERVE", frozenset({"tikhub.google.keywords.ideas"}))
    _entity_row_catalog(tmp_path, "tikhub.google.keywords.ideas")
    assert validator.main(["tikhub"]) == 0

    _entity_row_catalog(tmp_path, "tikhub.google.keywords.ideas", "      reserve: {entities: {}}\n")
    assert validator.main(["tikhub"]) == 1
    assert "remove from UNDECLARED_RESERVE" in capsys.readouterr().out

    monkeypatch.setattr(validator, "UNDECLARED_RESERVE", frozenset({"tikhub.retired.row"}))
    assert validator.main([]) == 1
    assert "in UNDECLARED_RESERVE but not in the catalog" in capsys.readouterr().out


def test_the_validator_reads_the_settle_count_path_against_the_example(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(validator, "CATALOG", tmp_path)
    (tmp_path / "examples").mkdir()
    (tmp_path / "examples" / "ideas.json").write_text('{"keywords": [{"keyword": "a"}], "total": 1}')
    rows = ("      reserve: {rows: {param: queryParams.limit, default: {value: 100, source: docs}, max: 1000}}\n"
            "      settle: {count: {path: %s}}\n"
            "    example_response: examples/ideas.json\n")
    _entity_row_catalog(tmp_path, "tikhub.google.keywords.ideas", rows % "keywords")
    assert validator.main(["tikhub"]) == 0
    capsys.readouterr()

    _entity_row_catalog(tmp_path, "tikhub.google.keywords.ideas", rows % "total")
    assert validator.main(["tikhub"]) == 1
    assert "is not a list in the example_response" in capsys.readouterr().out


@pytest.mark.parametrize("block, ok", [
    ({"jq": {"type": "string"}}, True),
    ({}, False),
    ({"jq": "string"}, False),
    ({"bad-name": {"type": "string"}}, False),
    ({"jq": {"type": "string", "required": True}}, False),
])
def test_provider_query_params_shape(block, ok):
    errors: list[str] = []
    validator.check_provider_query_params(block, "test", errors)
    assert (not errors) is ok, errors


def test_bills_miss_is_true_and_only_on_a_per_success_or_per_result_price():
    base = {
        "type": "per_success", "value": 6, "currency": "credit", "per": 1,
        "unit": "result", "source": "docs", "source_url": "https://example.com/pricing",
        "checked": "2026-10-27", "confidence": "documented",
    }
    ok: list[str] = []
    validator.check_cost(base | {"bills_miss": True}, "catalog:test", ok, [])
    validator.check_cost(base | {"type": "per_result", "bills_miss": True}, "catalog:test", ok, [])
    assert ok == []
    for bad in (base | {"bills_miss": False}, base | {"bills_miss": "yes"},
                base | {"type": "per_call", "bills_miss": True}):
        errors: list[str] = []
        validator.check_cost(bad, "catalog:test", errors, [])
        assert any("bills_miss" in e for e in errors), bad


def test_a_v2_row_ships_priced_on_core_with_its_miss_on_the_row(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(validator, "CATALOG", tmp_path)
    _entity_row_catalog(tmp_path, "tikhub.google.keywords.ideas", "      reserve: {entities: {}}\n")
    legacy = (tmp_path / "tikhub.yaml").read_text()
    (tmp_path / "tikhub.yaml").write_text(legacy[:legacy.index("    cost:\n")] + "    price: {value: '0'}\n")
    assert validator.main(["tikhub"]) == 0

    (tmp_path / "tikhub.yaml").write_text(legacy[:legacy.index("    cost:\n")] + "    bill: {miss: charged}\n"
                                          "    ceiling_param: {in: query, name: max_usd, unit: usd}\n")
    (tmp_path / "adapters.yaml").write_text(
        "adapters:\n  tikhub.google.keywords.ideas: {accepts: [[q]], out: {a: b}, miss: 'a == []'}\n")
    assert validator.main(["tikhub"]) == 1
    out = capsys.readouterr().out
    assert "a core row needs a price" in out and "remove the adapter's miss" in out
    assert "ceiling_param" not in out

def _v2_cost_errors(endpoint_id: str, *, async_default=None, **keys) -> list[str]:
    from treg.domain.catalog.schema import parse_row
    provider = endpoint_id.split(".")[0]
    raw = next(ep for ep in validator.schema.read_yaml(validator.CATALOG / f"{provider}.yaml")["endpoints"]
               if ep["id"] == endpoint_id)
    ep = {**raw, **keys}
    errors: list[str] = []
    validator.check_v2_cost(parse_row(ep, "test"), ep, provider, "test", errors, async_default=async_default)
    return errors


GEMINI = "google-ai.image-gen.gemini-3-1-flash-image"


@pytest.mark.parametrize("endpoint_id,keys,message", [
    ("findymail.search.domain", {"settle": {"reported": {"path": "response.credits_used", "unit": "credits"}}},
     "settle.reported.unit 'credits' is not usd, credit"),
    ("findymail.search.domain", {"price": {"value": "0", "currency": "USD", "unit": "call"},
                                 "settle": {"reported": {"path": "response.cost", "unit": "usd"}}},
     "a free price never settles from a reported charge"),
    ("findymail.search.domain", {"price": {"value": "1", "currency": "unit", "unit": "page"}},
     "price.currency unit (unit page) has no fx.yaml rate"),
    ("findymail.search.domain", {"reserve": {"rows": {"param": "body.limit", "max": 10}}},
     "reserve.rows.param 'body.limit' must name a declared integer"),
    ("findymail.search.domain", {"reserve": {"entities": {"from": "body.domains"}}},
     "reserve.entities.from 'body.domains' must name a declared input field"),
    (GEMINI, {"settle": {"usage": {"path": "response.usageMetadata.totalTokenCount", "unit": "tokens"}}},
     "settle.usage.unit 'tokens' is not usd, credit"),
    (GEMINI, {"price": {"table": [
        {"when": [{"path": "body.generationConfig.imageConfig.imagesize", "op": "equals", "value": "512"}],
         "value": "0.05"}], "fallback": {"value": "0.165", "note": "4K"}}},
     "'body.generationConfig.imageConfig.imagesize' is not declared in input"),
    (GEMINI, {"price": {"table": [
        {"when": [{"path": "body.generationConfig.imageConfig.imagesize", "op": "in", "value": ["512"]}],
         "value": "0.05"}], "fallback": {"value": "0.165", "note": "4K"}}},
     "'body.generationConfig.imageConfig.imagesize' is not a declared input field"),
    (GEMINI, {"price": {"table": [
        {"when": [{"path": "body.generationConfig.imageConfig.imageSize", "op": "equals", "value": "512"}],
         "value": "0.05", "times": "body.contents"}], "fallback": {"value": "0.165", "note": "4K"}}},
     "times field 'body.contents' must be numeric"),
])
def test_the_v2_cost_checks_refuse_a_unit_without_a_rate_and_a_path_to_no_declared_field(endpoint_id, keys, message):
    assert any(message in error for error in _v2_cost_errors(endpoint_id, **keys))


def test_a_v2_fallback_covers_every_row_even_when_the_conditions_cannot_be_shown():
    price = {"table": [
        {"when": [{"path": "query.query", "op": "contains", "value": "facet"}], "value": "100"},
        {"when": [{"path": "query.query", "op": "present"}], "value": "25"},
    ], "fallback": {"value": "25", "note": "ceiling"}}
    inputs = {"queryParams": {"query": {"type": "string"}}}
    errors = _v2_cost_errors(GEMINI, input=inputs, price=price)
    assert any("price.table[0]" in e and "price.fallback.value" in e for e in errors)
    price["fallback"]["value"] = "100"
    assert _v2_cost_errors(GEMINI, input=inputs, price=price) == []


@pytest.mark.parametrize("multiplier,ceiling,error", [
    ({"times": "query.n"}, "0.29", "price.fallback.value"),
    ({"times": "query.n", "times_min": 2}, "0.3", None),
    ({"times": "body.items"}, "0.39", "price.fallback.value"),
    ({"times": "body.items", "times_min": 4}, "0.4", None),
    ({"times": "body.items", "times_min": 1}, "0.4", "within the times field's declared range"),
    ({"times": "query.n", "times_min": 4}, "0.4", "within the times field's declared range"),
    ({"times_min": 1}, "0.4", "only valid on a row with times"),
    ({"times": "query.unbounded"}, "0.4", "positive input max"),
    ({"times": "body.unknown"}, "0.4", "is not declared in input"),
])
def test_v2_multipliers_are_bounded_even_on_nested_predicates(multiplier, ceiling, error):
    inputs = {"queryParams": {"n": {"type": "integer", "min": 1, "max": 3},
                              "unbounded": {"type": "number"}},
              "body": {"items": {"type": "array", "items": {"type": "string"}, "minItems": 2, "maxItems": 4}}}
    when = [{"any": [{"path": "query.n", "op": "present"}, {"path": "body.items", "op": "present"}]}]
    price = {"table": [{"when": when, "value": "0.1", **multiplier}],
             "fallback": {"value": ceiling, "note": "ceiling"}}
    errors = _v2_cost_errors(GEMINI, input=inputs, price=price)
    assert errors == [] if error is None else any(error in e for e in errors)


def test_async_submission_cannot_read_a_v2_charge_from_a_header():
    header = {"reported": {"header": "x-cost", "unit": "usd"}}
    path = {"reported": {"path": "response.cost", "unit": "usd"}}
    assert _v2_cost_errors(GEMINI, settle=header) == []
    assert _v2_cost_errors(GEMINI, settle=header, async_default=_valid_async(), **{"async": None}) == []
    assert _v2_cost_errors(GEMINI, settle=path, **{"async": _valid_async()}) == []
    errors = _v2_cost_errors(GEMINI, settle=header, **{"async": _valid_async()})
    assert any("async submission billing cannot read settle.reported.header" in e for e in errors)
    assert _v2_cost_errors(GEMINI, settle=header, async_default=_valid_async()) == errors


@pytest.mark.parametrize("display,valid", [
    ({}, False), ({"display": {"unit": "item"}}, False), ({"display": {"unit": "item", "value": "0.01"}}, True),
])
def test_a_rates_price_names_one_items_price_so_its_hold_is_never_shown_as_one(display, valid):
    errors = _v2_cost_errors("contactout.people.contact.batch", price={"rates": {"phone": "0.25"}, **display})
    assert errors == [] if valid else "price.rates needs display" in errors[0]


def test_a_price_may_name_a_credit_rate_declared_unknown_but_never_a_missing_one():
    provenance = {"source": "docs", "source_url": "https://docs.coingecko.com/", "checked": "2026-08-15",
                  "confidence": "documented"}
    assert _v2_cost_errors("coingecko.simple.price", provenance=provenance) == []
    reported = {"reported": {"path": "response.credits", "unit": "credit"}}
    assert any("settle.reported.unit 'credit'" in error
               for error in _v2_cost_errors("coingecko.simple.price", provenance=provenance, settle=reported))
    assert any("price.currency credit has no fx.yaml rate for 'google-ai'" in error
               for error in _v2_cost_errors(GEMINI, price={"value": "1", "currency": "credit"}))



def _text_warnings(**row):
    warnings: list[str] = []
    validator.check_row_text({"id": "example.one", **row}, "example.yaml:example.one", warnings,
                             validator.reflect_entries())
    return warnings


def test_tokens_count_word_runs_and_each_cjk_character():
    assert validator.tokens("Find a company's work emails - name, title") == 8
    assert validator.tokens("抖音 profile by sec_uid") == 6


@pytest.mark.parametrize("row", [
    {"summary": "Find a company's work emails by domain - address, name, title and confidence"},
    {"summary": " ".join(["word"] * 50), "note": " ".join(["word"] * 75)},
    {"summary": "Search posts", "note": "When the account is private, the answer is empty.",
     "input": {"queryParams": {"q": {"type": "string", "note": "a hashtag without #"}}},
     "cost": {"type": "per_call", "note": "charged on every 2xx"}},
    {"summary": "Mayan calendar dates for a day, in a mayday format"},
])
def test_row_text_passes_a_row_that_says_what_the_tool_does(row):
    assert _text_warnings(**row) == []


@pytest.mark.parametrize("row, message", [
    ({"summary": " ".join(["word"] * 51)}, "summary is 51 tokens, over 50"),
    ({"summary": "Search posts", "note": " ".join(["word"] * 76)}, "note is 76 tokens, over 75"),
    ({"summary": "Search posts; results May lag"}, "summary says 'May' (may): a hedge"),
    ({"summary": "Search posts", "note": "It no\n  longer returns views."},
     "note says 'no\\n  longer' (no longer): argues with an earlier text"),
    ({"summary": "Search posts. Live 2026-09-08 it returned ten."}, "summary says '2026-09-08'"),
    ({"summary": "Search posts", "input": {"queryParams": {"q": {"type": "string", "note": "often a hashtag"}}}},
     "input.queryParams.q.note says 'often'"),
    ({"summary": "Search posts", "input": {"body": {"type": "object", "properties": {
        "filter": {"type": "object", "properties": {"tag": {"type": "string", "note": "usually empty"}}}}}}},
     "input.body.filter.tag.note says 'usually'"),
    ({"summary": "Search posts", "input": {"note": "one of q | tag, probed weekly"}}, "input.note says 'probed'"),
    ({"summary": "Search posts", "cost": {"type": "per_call", "note": "a retry might be charged"}},
     "cost.note says 'might'"),
    ({"summary": "Search posts", "price": {"value": "0.01", "note": "typically one credit"}},
     "price.note says 'typically'"),
])
def test_row_text_warns_once_per_match_and_names_the_entry(row, message):
    warnings = _text_warnings(**row)
    assert len(warnings) == 1 and message in warnings[0], warnings


def test_the_reflection_list_reads_phrases_regexes_reasons_and_comments(tmp_path):
    words = tmp_path / "words.txt"
    words.write_text("# a comment\n\nso that  # maintainer reasoning\nre:\\bv\\d+\\b\nobserved\n")
    entries = validator.reflect_entries(words)
    assert [(entry, reason) for entry, _, reason in entries] == [
        ("so that", "maintainer reasoning"), (r"re:\bv\d+\b", ""), ("observed", "")]
    assert entries[0][1].search("set so  that paging works") and not entries[0][1].search("also thatch")
    assert entries[1][1].search("moved to V2")


def _git(cwd, *args):
    subprocess.run(["git", "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
                   cwd=cwd, check=True, capture_output=True)


def test_the_base_names_rows_added_or_changed_and_rows_respelt(tmp_path, monkeypatch):
    catalog = tmp_path / "src" / "treg" / "catalog"
    catalog.mkdir(parents=True)
    (catalog / "example.yaml").write_text(
        "provider: example\nendpoints:\n- id: example.old\n  summary: Old\n"
        "- id: example.moved\n  summary: Moved\n- id: example.edited\n  summary: Edited\n")
    (catalog / "other.yaml").write_text("provider: other\nendpoints: []\n")
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "base")
    monkeypatch.setattr(catalog_added, "ROOT", tmp_path)
    monkeypatch.setattr(validator, "CATALOG", catalog)

    (catalog / "example.yaml").write_text(
        "provider: example\nendpoints:\n- id: example.old\n  summary: Old\n"
        "- id: example.edited\n  summary: Edited\n  added: '2026-10-01'\n- id: example.new\n  summary: New\n")
    (catalog / "other.yaml").write_text("provider: other\nendpoints:\n- id: example.moved\n  summary: Moved\n")
    assert validator.compare_with_base("main") == ({"example.edited", "example.new"}, [], [])

    (catalog / "other.yaml").write_text(
        "provider: other\nendpoints:\n- id: example.moved\n  summary: Moved\n  price: {value: '0.01'}\n")
    changed, respelt, errors = validator.compare_with_base("main")
    assert changed == {"example.edited", "example.new", "example.moved"}
    assert not errors
    assert respelt == ["example.moved: written in the legacy spelling on main, now v2"]

    (catalog / "id_aliases.yaml").write_text("aliases: {example.moved: example.renamed}\n")
    (catalog / "other.yaml").write_text((catalog / "other.yaml").read_text().replace("example.moved", "example.renamed"))
    assert validator.compare_with_base("main")[1] == [
        "example.renamed: written in the legacy spelling on main, now v2"]


@pytest.mark.parametrize(("existing", "added", "error"), [
    ([], "cost", "new providers must use the v2 spelling"),
    (["price"], "cost", "demo uses only v2 on main and cannot add a legacy row"),
    ([], None, None),
    (["price"], None, None),
    ([], "price", None),
    (["price"], "price", None),
    (["cost"], "cost", None),
    (["price", "cost"], "cost", None),
])
def test_new_rows_follow_the_providers_spelling_across_tiers(tmp_path, monkeypatch, existing, added, error):
    base = {}
    if existing:
        base["demo.yaml"] = "provider: demo\nendpoints:\n" + "".join(
            f"- id: demo.{key}\n  {key}: {{}}\n" for key in existing)
        (tmp_path / "demo.yaml").write_text(base["demo.yaml"])
    monkeypatch.setattr(validator, "base_texts", lambda ref, directory: base)
    monkeypatch.setattr(validator, "CATALOG", tmp_path)
    extra = f"  {added}: {{}}\n" if added else ""
    (tmp_path / "demo.extended.yaml").write_text(
        f"provider: demo\nendpoints:\n- id: demo.new\n{extra}")
    assert validator.compare_with_base("main") == (
        {"demo.new"}, [], [f"demo.new: {error}"] if error else [])


def test_partial_defaults_override_requires_restating_non_default_charge_subkeys():
    defaults = {
        "bill": {"miss": "charged", "error": "charged"},
        "price": {"value": "1", "currency": "credit", "unit": "record", "per": 10, "round": "up", "base": "0.01"},
    }
    errors: list[str] = []
    validator.check_partial_override({"bill": {"error": "charged"}}, defaults, "demo:a", errors)
    assert errors == ["demo:a: bill replaces the provider's default whole and drops its miss: charged; write miss on the row"]

    errors.clear()
    validator.check_partial_override({"bill": {"miss": "free", "error": "charged"}}, defaults, "demo:b", errors)
    validator.check_partial_override({"bill": None, "price": None}, defaults, "demo:c", errors)
    validator.check_partial_override({"price": {"value": "0"}}, defaults, "demo:d", errors)
    validator.check_partial_override(
        {"price": {"rates": {"a": "1"}, "currency": "credit", "unit": "record"}}, defaults, "demo:e", errors)
    validator.check_partial_override(
        {"price": {"value": "2"}}, {"price": {"value": "1", "currency": "USD", "per": 1}}, "demo:f", errors)
    assert errors == []

    validator.check_partial_override({"price": {"table": [], "fallback": {"value": "2"}}}, defaults, "demo:g", errors)
    assert [e.split("drops its ", 1)[1].split(":", 1)[0] for e in errors] == ["currency", "unit", "base", "per", "round"]


def test_validator_with_a_base_judges_the_text_of_touched_rows_only(tmp_path, monkeypatch, capsys):
    catalog = tmp_path / "src" / "treg" / "catalog"
    catalog.mkdir(parents=True)
    (catalog / "capabilities.yaml").write_text("platforms: {tiktok: TikTok}\n"
                                               "capabilities: {tiktok.user.profile: Profile}\n")
    (catalog / "fx.yaml").write_text("credit_rates_usd: {}\n")
    row = ("provider: tikhub\nsource: {docs: https://example.com/docs}\nendpoints:\n"
           "  - id: tikhub.tiktok.user.profile\n    capability: tiktok.user.profile\n"
           "    platform: tiktok\n    method: GET\n    path: /profile\n"
           "    summary: Public TikTok profile by username, observed weekly\n    added: '2026-09-01'\n"
           "    cost: {type: free, value: 0, currency: USD, unit: call}\n")
    (catalog / "tikhub.yaml").write_text(row)
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "base")
    monkeypatch.setattr(catalog_added, "ROOT", tmp_path)
    monkeypatch.setattr(validator, "CATALOG", catalog)
    warning = "WARN tikhub.yaml:tikhub.tiktok.user.profile: summary says 'observed' (observed)"

    assert validator.main(["tikhub"]) == 0
    assert any(line.startswith(warning) for line in capsys.readouterr().out.splitlines())
    assert validator.main(["--base", "main", "tikhub"]) == 0
    assert not any(line.startswith(warning) for line in capsys.readouterr().out.splitlines())

    (catalog / "tikhub.yaml").write_text(row.replace("path: /profile", "path: /v2/profile"))
    assert validator.main(["--base", "main", "tikhub"]) == 0
    assert any(line.startswith(warning) for line in capsys.readouterr().out.splitlines())


def test_a_respelt_row_fails_unless_the_migration_label_allows_it(tmp_path, monkeypatch, capsys):
    catalog = tmp_path / "src" / "treg" / "catalog"
    catalog.mkdir(parents=True)
    (catalog / "capabilities.yaml").write_text("platforms: {tiktok: TikTok}\ncapabilities: {}\n")
    (catalog / "fx.yaml").write_text("credit_rates_usd: {}\n")
    (catalog / "tikhub.extended.yaml").write_text(
        "provider: tikhub\nsource: {spec_urls: [https://example.com/openapi.json]}\nendpoints:\n"
        "  - id: tikhub.profile\n    platform: tiktok\n    method: GET\n    path: /profile\n"
        "    summary: Public TikTok profile\n    added: '2026-09-01'\n    tier: extended\n")
    monkeypatch.setattr(validator, "CATALOG", catalog)
    base = {"tikhub.yaml": "provider: tikhub\ndefaults: {bill: {miss: charged}}\n"
                           "endpoints:\n  - id: tikhub.profile\n"}
    monkeypatch.setattr(validator, "base_texts", lambda ref, directory: base)
    line = "tikhub.profile: written in the v2 spelling on main, now legacy"

    assert validator.main(["--base", "main", "tikhub"]) == 1
    assert f"{line}; keep the row's spelling, or label a migration batch `catalog-migration`" \
        in capsys.readouterr().out.splitlines()
    assert validator.main(["--base", "main", "--allow-respelling", "tikhub"]) == 0
    assert f"WARN {line} (catalog-migration)" in capsys.readouterr().out.splitlines()

    base["tikhub.yaml"] = base["tikhub.yaml"].replace("tikhub.profile", "tikhub.other")
    assert validator.main(["--base", "main", "--allow-respelling", "tikhub"]) == 1
    assert "tikhub.profile: tikhub uses only v2 on main and cannot add a legacy row" in capsys.readouterr().out


def test_a_public_providers_every_row_is_anonymous():
    from types import SimpleNamespace
    public, key = SimpleNamespace(auth_kind="public"), SimpleNamespace(auth_kind="key")
    errors = []
    validator.check_public_provider_row({"platform_auth": "anonymous"}, public, "ok", errors)
    validator.check_public_provider_row({}, key, "keyed", errors)
    assert errors == []
    validator.check_public_provider_row({}, public, "bad", errors)
    assert errors == ["bad: a public provider's every row must be platform_auth: anonymous"]


def test_an_adapters_soft_list_must_name_its_contracts_keys(tmp_path, monkeypatch):
    monkeypatch.setattr(validator, "CATALOG", tmp_path)
    (tmp_path / "contracts.yaml").write_text(
        "contracts:\n  x.search:\n    identity: [{q: string}]\n    filters: {country: {type: string}}\n"
        "    output: {results: {type: array, items: {type: object}, required: true}}\n    miss: 'results == []'\n")
    adapter = "adapters:\n  p.x.search: {accepts: [[q]], in: {q: body.q}, out: {results: r}, miss: 'r == []', soft: %s}\n"
    for soft, problem in (("[country]", None), ("[countyr]", "soft names countyr"), ("country", "soft is a list")):
        (tmp_path / "adapters.yaml").write_text(adapter % soft)
        errors: list[str] = []
        validator.check_routing(errors, {"p.x.search": {"capability": "x.search"}})
        assert (problem is None and errors == []) or any(problem in e for e in errors), (soft, errors)


def test_a_soft_parameter_no_contract_filter_reaches_is_a_warning(tmp_path, monkeypatch):
    monkeypatch.setattr(validator, "CATALOG", tmp_path)
    (tmp_path / "contracts.yaml").write_text(
        "contracts:\n  x.search:\n    identity: [{q: string}]\n    filters: {country: {type: string}}\n"
        "    output: {results: {type: array, items: {type: object}, required: true}}\n    miss: 'results == []'\n")
    (tmp_path / "adapters.yaml").write_text(
        "adapters:\n  p.x.search: {accepts: [[q]], in: {q: queryParams.q, country: queryParams.gl}, "
        "out: {results: r}, miss: 'r == []'}\n")
    soft = {"type": "string", "applied": "soft"}
    row = {"capability": "x.search", "input": {"queryParams": {"q": {"type": "string"}, "gl": soft, "sites": soft}}}
    errors: list[str] = []
    warnings: list[str] = []
    validator.check_routing(errors, {"p.x.search": row}, warnings)
    assert errors == [] and warnings == [
        "p.x.search: queryParams.sites is applied: soft but no contract filter maps into it; only catalog get shows it"]


def test_an_endpoint_id_cannot_contain_a_colon(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(validator, "CATALOG", tmp_path)
    _entity_row_catalog(tmp_path, "tikhub.google.keywords.ideas:free", "      reserve: {entities: {}}\n")
    assert validator.main(["tikhub"]) == 1
    assert "id must not contain ':'" in capsys.readouterr().out
