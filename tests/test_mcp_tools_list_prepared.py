"""`tools/list` is built once per variant, and the prepared answer is the built one byte for byte."""
from __future__ import annotations

import itertools
import sys
from contextvars import ContextVar
from types import SimpleNamespace

import pytest
from mcp.server.context import ServerRequestContext
from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS, MODERN_PROTOCOL_VERSIONS

from test_mcp_directory import MCP_HEADERS, paired_mcp_session
from treg import mcp
from treg.application import public_skills
from treg.config import Settings, get_settings
from treg.domain.catalog import store as catalog_store
from treg.domain.identity import mcp_oauth

VERSIONS = (None, *HANDSHAKE_PROTOCOL_VERSIONS, *MODERN_PROTOCOL_VERSIONS)
CLIENTS = (("test/1", "test"), ("openai-mcp/1", "test"), ("test/1", "codex-mcp-client"))
HUB = {"off": (False, ""), "all": (True, ""), "limited": (True, "acme")}
TEAMS = {"acme-token": "acme", "other-token": "other"}


@pytest.fixture(autouse=True)
def no_public_skills():
    yield
    public_skills.reset()


@pytest.fixture
def builds(monkeypatch):
    """One entry per list the SDK builds."""
    seen, build = [], mcp.mcp.list_tools

    async def counted():
        seen.append(1)
        return await build()

    monkeypatch.setattr(mcp.mcp, "list_tools", counted)
    return seen


def _use(monkeypatch, *, prior=0, hub="off", skills=False):
    settings = get_settings()
    enabled, teams = HUB[hub]
    monkeypatch.setattr(settings, "mcp_prior_review_rate", prior)
    monkeypatch.setattr(settings, "hub_enabled", enabled)
    monkeypatch.setattr(settings, "hub_teams", teams)
    monkeypatch.setattr(settings, "hub_users", "")
    public_skills.reset(*([SimpleNamespace(name="demo")] if skills else []))

    async def reader(token):
        return TEAMS.get(token), None

    monkeypatch.setattr(mcp, "_hub_reader", reader)


async def _list(client, *, version=None, agent="test/1", name="test", token="acme-token",
                path="/mcp/", rpc_id=1, gzip=True, params=None):
    headers = {**MCP_HEADERS, "Authorization": f"Bearer {token}", "User-Agent": agent,
               "Accept-Encoding": "gzip" if gzip else "identity"}
    body = {"jsonrpc": "2.0", "id": rpc_id, "method": "tools/list"}
    if version in MODERN_PROTOCOL_VERSIONS:
        params = {**(params or {}), "_meta": {
            "io.modelcontextprotocol/protocolVersion": version,
            "io.modelcontextprotocol/clientCapabilities": {},
            "io.modelcontextprotocol/clientInfo": {"name": name, "version": "1"},
        }}
        headers["MCP-Method"] = "tools/list"
    if version:
        headers["MCP-Protocol-Version"] = version
    if params is not None:
        body["params"] = params
    return await client.post(path, json=body, headers=headers)


def _wire(reply):
    return reply.status_code, sorted(reply.headers.items()), reply.content


async def test_every_variant_is_the_built_answer_byte_for_byte(monkeypatch, builds):
    tokens = (*TEAMS, *(mcp_oauth.make_access_token(
        user_id=1, org_id=1, audience=mcp_oauth.mcp_resource_url(), scope=scope)
        for scope in ("treg:catalog treg:call", "treg:call")))
    requests = [dict(version=version, agent=agent, name=name, token=token)
                for version, (agent, name), token in itertools.product(VERSIONS, CLIENTS, tokens)]
    deployments = [dict(prior=prior, hub=hub, skills=skills)
                   for prior, hub, skills in itertools.product((0, 1), HUB, (False, True))]
    # Another id, alias and encoding than the request that prepared the answer.
    other = dict(rpc_id="a-\u00e9\"7", path="/mcp/v2/", gzip=False)

    async def ask_all(client):
        out = []
        for deployment in deployments:
            _use(monkeypatch, **deployment)
            for request in requests:
                out.append((_wire(await _list(client, **request)), _wire(await _list(client, **request, **other))))
        return out

    async with paired_mcp_session() as client:
        with monkeypatch.context() as plain:
            async def build(self, ctx, call_next):
                return await call_next(ctx)

            plain.setattr(mcp._PreparedToolsList, "__call__", build)
            expected = await ask_all(client)
        assert len(builds) == 2 * len(expected) and not mcp._prepared_tools_list.ready
        builds.clear()
        answers = await ask_all(client)

    assert all(reply[0] == 200 for pair in expected for reply in pair)
    assert answers == expected
    ready = mcp._prepared_tools_list.ready
    # OpenAI's clients never see `prior`, so 3 of the 4 pairs exist.
    assert len(builds) == len(ready) == len(set(VERSIONS) - {None}) * 2 * 2 * 3


async def test_a_team_never_sees_the_list_of_another(monkeypatch, builds):
    _use(monkeypatch, hub="limited")
    async with paired_mcp_session() as client:
        for _ in range(2):
            for token, shown in (("acme-token", mcp._HUB_TOOL_NAMES), ("other-token", set())):
                tools = (await _list(client, token=token)).json()["result"]["tools"]
                assert {t["name"] for t in tools} & mcp._HUB_TOOL_NAMES == shown
    assert len(builds) == 2


async def test_an_access_change_during_a_build_is_not_kept_under_the_wrong_variant(monkeypatch):
    _use(monkeypatch, hub="limited")
    answers = iter(["acme", "other", "other"])

    async def flips(token):
        return next(answers), None

    monkeypatch.setattr(mcp, "_hub_reader", flips)
    async with paired_mcp_session() as client:
        await _list(client)
        await _list(client)
    for variant, result in mcp._prepared_tools_list.ready.items():
        assert bool({t["name"] for t in result["tools"]} & mcp._HUB_TOOL_NAMES) is variant.hub
    assert {v.hub for v in mcp._prepared_tools_list.ready} == {True, False}


@pytest.mark.parametrize("version", ["2025-06-18", *MODERN_PROTOCOL_VERSIONS])
async def test_malformed_params_get_the_sdk_error_though_an_answer_is_ready(monkeypatch, version):
    _use(monkeypatch)
    async with paired_mcp_session() as client:
        before = await _list(client, version=version, params={"cursor": 7})
        assert (await _list(client, version=version, params={"cursor": "x"})).json()["result"]["tools"]
        after = await _list(client, version=version, params={"cursor": 7})
    assert before.json()["error"]["code"] == -32602
    assert _wire(after) == _wire(before)


class _WatchedVar:
    def __init__(self, var, note):
        self._var, self._note = var, note

    def get(self, *default):
        self._note(f"context variable {self._var.name}")
        return self._var.get(*default)

    def __getattr__(self, name):
        return getattr(self._var, name)


@pytest.fixture
def unkeyed_reads(monkeypatch):
    """What is read while a list to keep is being built, besides its variant: any of it would be
    frozen into the answer of every later caller."""
    seen = set()

    def note(what):
        if mcp._tools_list_variant.get() is not None:
            seen.add(what)

    def watched(what, call):
        def noted(*args, **kwargs):
            note(what)
            return call(*args, **kwargs)
        return noted

    settings_get, ctx_get = Settings.__getattribute__, ServerRequestContext.__getattribute__

    def read_setting(self, name):
        if not name.startswith("_"):
            note(f"setting {name}")
        return settings_get(self, name)

    def read_ctx(self, name):
        # The method and the version are in the key. The SDK itself also checks `params`.
        ours = sys._getframe(1).f_globals.get("__name__", "").startswith("treg.")
        if not name.startswith("_") and name not in (("method", "protocol_version") if ours else
                                                     ("method", "protocol_version", "params")):
            note(f"caller field {name}")
        return ctx_get(self, name)

    monkeypatch.setattr(Settings, "__getattribute__", read_setting)
    monkeypatch.setattr(ServerRequestContext, "__getattribute__", read_ctx)
    for name, var in list(vars(mcp).items()):
        if isinstance(var, ContextVar) and var is not mcp._tools_list_variant:
            monkeypatch.setattr(mcp, name, _WatchedVar(var, note))
    for module, name in ((public_skills, "listed"), (catalog_store, "load")):
        monkeypatch.setattr(module, name, watched(f"{module.__name__}.{name}", getattr(module, name)))
    return seen


async def test_nothing_outside_the_key_is_read_while_a_kept_list_is_built(monkeypatch, builds, unkeyed_reads):
    """A read reported here belongs in `_ToolsListVariant`: decide it there, before the build."""
    async with paired_mcp_session() as client:
        for prior, hub, skills in itertools.product((0, 1), HUB, (False, True)):
            _use(monkeypatch, prior=prior, hub=hub, skills=skills)
            for version, (agent, name), token in itertools.product(VERSIONS, CLIENTS, TEAMS):
                assert (await _list(client, version=version, agent=agent, name=name, token=token)).status_code == 200
    assert builds
    assert unkeyed_reads == set()


@pytest.mark.parametrize("read,reported", [
    (lambda ctx: get_settings().public_url, "setting public_url"),
    (lambda ctx: ctx.request.headers.get("x-new"), "caller field request"),
    (lambda ctx: mcp._client_name(ctx), "caller field session"),
    (lambda ctx: ctx.params, "caller field params"),
    (lambda ctx: mcp._caller_end_user.get(), "context variable treg_mcp_caller_end_user"),
    (lambda ctx: public_skills.listed(), "treg.application.public_skills.listed"),
    (lambda ctx: catalog_store.load(), "treg.domain.catalog.store.load"),
])
async def test_the_guard_reports_a_new_read_in_a_gate(monkeypatch, unkeyed_reads, read, reported):
    _use(monkeypatch)
    gate = mcp._LeanSchemaGate.__call__
    # As code of a treg module, where a gate lives.
    leak = type(read)(read.__code__, {**globals(), "__name__": "treg.mcp"})

    async def leaking(self, ctx, call_next):
        leak(ctx)
        return await gate(self, ctx, call_next)

    monkeypatch.setattr(mcp._LeanSchemaGate, "__call__", leaking)
    async with paired_mcp_session() as client:
        await _list(client)
    assert reported in unkeyed_reads
