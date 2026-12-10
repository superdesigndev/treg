"""The OpenAPI document publishes a typed response schema for every JSON route.

SDK generators read `/openapi.json`; a route that answers JSON but publishes a bare object
(`{"type": "object", "additionalProperties": true}`) or an empty schema gives them nothing.
Only the routes below answer something treg does not shape: the faithful `/call/` relay, a
stored upstream body, a redirect, a page or a file.
"""

from __future__ import annotations

import json

from treg.api import app

UNTYPED: dict[tuple[str, str], str] = {
    **{
        (method, "/call/{rest}"): "faithful relay of the upstream answer"
        for method in ("GET", "POST", "PUT", "PATCH", "DELETE")
    },
    ("POST", "/hub/run"): "relays the recipe's upstream answer",
    ("GET", "/tasks/{call_id}"): "relays the provider's poll answer",
    ("POST", "/tasks/{call_id}"): "relays the provider's submission answer",
    ("GET", "/catalog/find"): "NDJSON stream",
    ("GET", "/cli/latest/{platform}"): "redirect to the release asset",
    ("GET", "/auth/github"): "redirect to the identity provider",
    ("GET", "/auth/github/callback"): "redirect or HTML error page",
    ("GET", "/auth/google"): "redirect to the identity provider",
    ("GET", "/auth/google/callback"): "redirect or HTML error page",
    ("GET", "/auth/invite-signin"): "redirect",
    ("POST", "/auth/invite-signin"): "redirect",
    ("GET", "/auth/social/check"): "HTML page",
    ("POST", "/auth/social/check"): "redirect or HTML error page",
    ("GET", "/auth/sso/callback"): "redirect",
    ("GET", "/auth/sso/idp/start"): "redirect to the identity provider",
    ("GET", "/auth/sso/{org_slug}/start"): "redirect to the identity provider",
}

_METHODS = {"get", "post", "put", "patch", "delete"}


def _spec() -> dict:
    return app.openapi()


def _bare(schema: dict) -> bool:
    if not schema:
        return True
    if schema.get("type") == "array":
        return _bare(schema.get("items") or {})
    return (
        schema.get("type") == "object"
        and "properties" not in schema
        and schema.get("additionalProperties") in (None, True, {})
    )


def _ops(spec: dict):
    for path, item in spec["paths"].items():
        for method, op in item.items():
            if method in _METHODS:
                yield method.upper(), path, op


def _success_schemas(op: dict):
    for code, response in op.get("responses", {}).items():
        if code.startswith("2"):
            for media in (response.get("content") or {}).values():
                yield media.get("schema", {})


def test_document_is_openapi_3_1_and_serializes():
    spec = _spec()
    assert spec["openapi"].startswith("3.1.")
    assert spec["info"]["title"]
    json.dumps(spec)


def test_every_ref_resolves():
    spec = _spec()
    components = spec.get("components", {}).get("schemas", {})
    missing: set[str] = set()

    def walk(node):
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str):
                prefix = "#/components/schemas/"
                assert ref.startswith(prefix), ref
                if ref[len(prefix):] not in components:
                    missing.add(ref)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(spec)
    assert not missing


def test_json_routes_publish_typed_responses():
    spec = _spec()
    bare = sorted(
        (method, path)
        for method, path, op in _ops(spec)
        if (method, path) not in UNTYPED and any(_bare(s) for s in _success_schemas(op))
    )
    assert not bare, f"routes answering JSON without a response model: {bare}"


def test_untyped_allowlist_is_current():
    spec = _spec()
    ops = {(method, path): op for method, path, op in _ops(spec)}
    stale = sorted(key for key in UNTYPED if key not in ops)
    assert not stale, f"allowlisted routes that no longer exist: {stale}"
    typed = sorted(
        key
        for key in UNTYPED
        if (schemas := list(_success_schemas(ops[key]))) and not any(_bare(s) for s in schemas)
    )
    assert not typed, f"allowlisted routes that are typed now; drop them from UNTYPED: {typed}"


def test_typed_response_components_carry_properties():
    spec = _spec()
    components = spec.get("components", {}).get("schemas", {})
    referenced: set[str] = set()
    for _, _, op in _ops(spec):
        for schema in _success_schemas(op):
            text = json.dumps(schema)
            referenced.update(
                part.split('"')[0] for part in text.split("#/components/schemas/")[1:]
            )
    empty = sorted(
        name
        for name in referenced
        if components[name].get("type") == "object" and not components[name].get("properties")
    )
    assert not empty, f"response components without properties: {empty}"
