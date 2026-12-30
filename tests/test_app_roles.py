"""Explicit manifests for the phase-1 application roles."""

from __future__ import annotations

import gc
import json
from pathlib import Path

import pytest
from fastapi.routing import APIRoute
from starlette.routing import Mount

from treg import api, bootstrap
from treg.bootstrap import create_app


_SNAPSHOT = Path(__file__).parent / "snapshots" / "routes.json"
_CALL_ROUTE = "DELETE,GET,HEAD,OPTIONS,PATCH,POST,PUT /call/{rest:path}"
_TABLE_ROUTE = "DELETE,GET,HEAD,OPTIONS,PATCH,POST,PUT /table/{rest:path}"
_TASK_ROUTES = ("POST /tasks/{call_id}", "GET,HEAD /tasks/{call_id}")


def _all_routes() -> list[str]:
    rows = json.loads(_SNAPSHOT.read_text())
    result = []
    for row in rows:
        if row["kind"] == "Mount":
            result.append(f"MOUNT {row['path']}")
        else:
            result.append(f"{','.join(row['methods'])} {row['path']}")
    return result


_ALL_ROUTES = _all_routes()
# MCP is calling traffic: the dataplane owns its mount and its RFC 9728 resource metadata.
_DATAPLANE_ONLY = (
    _CALL_ROUTE,
    _TABLE_ROUTE,
    *_TASK_ROUTES,
    "GET,HEAD /agentpay/credit",
    "GET,HEAD /.well-known/oauth-protected-resource/mcp",
    "GET,HEAD /.well-known/oauth-protected-resource/mcp/",
    "GET,HEAD /.well-known/oauth-protected-resource/mcp/v2",
    "GET,HEAD /.well-known/oauth-protected-resource/mcp/v2/",
    "MOUNT /mcp",
)
_DATAPLANE_ROUTES = [route for route in _ALL_ROUTES if route in _DATAPLANE_ONLY]
_EXPECTED_ROUTES = {
    "all": _ALL_ROUTES,
    "dataplane": _DATAPLANE_ROUTES,
    "control": [route for route in _ALL_ROUTES if route not in _DATAPLANE_ONLY],
}
_EXPECTED_BACKGROUND_TASKS = {
    "all": ["treg.adsconv.worker", "treg.application.affiliates.worker",
                "treg.application.allowance_sweep.worker"],
    "dataplane": [],
    "control": ["treg.adsconv.worker", "treg.application.affiliates.worker",
                "treg.application.allowance_sweep.worker"],
}
_READ_ONLY_STARTUP_CHECKS = {
    "all": (
        "treg.infra.db.verify_db",
        "app.state.http",
        "treg.mcp.mcp_lifespan",
    ),
    "dataplane": (
        "treg.infra.db.verify_db",
        "app.state.http",
        "treg.mcp.mcp_lifespan",
    ),
    "control": (
        "treg.infra.db.verify_db",
        "app.state.http",
    ),
}


def _actual_routes(app) -> list[str]:
    result = []
    for route in app.routes:
        if isinstance(route, Mount):
            result.append(f"MOUNT {route.path}")
        else:
            methods = ",".join(sorted(getattr(route, "methods", ()) or ()))
            result.append(f"{methods} {route.path}")
    return result


@pytest.mark.parametrize("role", ["all", "dataplane", "control"])
def test_role_manifests_are_explicit_and_match_the_created_app(role):
    app = create_app(role)
    expected = {
        "routes": _EXPECTED_ROUTES[role],
        "background_tasks": _EXPECTED_BACKGROUND_TASKS[role],
        "startup_checks": list(_READ_ONLY_STARTUP_CHECKS[role]),
    }

    assert app.state.role == role
    assert app.state.endpoint_observation_reader is not None
    assert app.state.role_manifest == expected
    assert _actual_routes(app) == expected["routes"]


def test_api_app_remains_the_all_role_compatibility_entrypoint():
    assert api.app.state.role == "all"
    assert _actual_routes(api.app) == _EXPECTED_ROUTES["all"]


def test_factory_routes_bind_dependency_overrides_to_the_created_app():
    app = create_app("dataplane")
    route = next(route for route in app.routes if isinstance(route, APIRoute))
    assert route.dependency_overrides_provider is app


def test_unknown_role_is_refused():
    with pytest.raises(ValueError, match="unknown app role"):
        create_app("worker")


async def test_only_the_outer_lifespan_freezes_the_startup_heap(clients):
    app = create_app("control")
    before = gc.get_freeze_count()
    async with app.router.lifespan_context(app):
        assert gc.get_freeze_count() > before
        request = []
        with bootstrap.frozen_startup_heap():
            assert any(obj is request for obj in gc.get_objects())
        assert gc.get_freeze_count() > before
    assert gc.get_freeze_count() == 0
