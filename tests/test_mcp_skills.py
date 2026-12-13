from __future__ import annotations

import hashlib
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
import yaml
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from treg import mcp, mcp_skills
from treg.config import get_settings
from treg.domain.identity import mcp_oauth

MODERN = "2026-07-28"
LEGACY = "2025-11-25"
VERSIONS = (MODERN, LEGACY, "2025-06-18")
EXTENSION = "io.modelcontextprotocol/skills"
URI = "skill://treg/SKILL.md"
BASE = "https://registry.example"
WEB = Path(__file__).resolve().parents[1] / "src" / "treg" / "web"
SKILLS = {
    URI: "connector-skill.md",
    "skill://lead-signals/SKILL.md": "skills/lead-signals/SKILL.md",
    "skill://web-access/SKILL.md": "skills/web-access/SKILL.md",
    "skill://recruit/SKILL.md": "skills/recruit/SKILL.md",
}
FORBIDDEN = ("<!--", "{BASE}", "{ENDPOINTS}", "{PROVIDERS}", "install.sh", "| sh")


@pytest.fixture
def configure_skills(monkeypatch):
    def configure(*, enabled: bool):
        monkeypatch.setenv("TREG_MCP_SKILLS_ENABLED", str(enabled).lower())
        monkeypatch.setenv("TREG_PUBLIC_URL", BASE + "/")
        get_settings.cache_clear()

    configure(enabled=True)
    yield configure
    get_settings.cache_clear()


@asynccontextmanager
async def _session():
    transport = mcp.build_mcp_app()
    host = FastAPI()
    host.mount("/mcp", transport)
    async with mcp.mcp_lifespan(transport):
        async with AsyncClient(transport=ASGITransport(app=host), base_url="http://localhost") as client:
            yield client


async def _rpc(client, version, method, params=None, *, token="opaque-test-token", ua="test-host/1"):
    headers = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": version, "User-Agent": ua}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    params = dict(params or {})
    if version == MODERN:
        headers["MCP-Method"] = method
        if method == "resources/read":
            headers["MCP-Name"] = params["uri"]
        params["_meta"] = {
            "io.modelcontextprotocol/protocolVersion": version,
            "io.modelcontextprotocol/clientInfo": {"name": "test-host", "version": "1"},
            "io.modelcontextprotocol/clientCapabilities": {"extensions": {EXTENSION: {}}},
        }
    elif method == "initialize":
        params = {
            "protocolVersion": version,
            "clientInfo": {"name": "test-host", "version": "1"},
            "capabilities": {},
        }
    return await client.post("/mcp/", headers=headers, json={
        "jsonrpc": "2.0", "id": 1, "method": method, "params": params,
    })


async def _handshake(client, version, **kwargs):
    method = "server/discover" if version == MODERN else "initialize"
    return _result(await _rpc(client, version, method, **kwargs))


def _result(response):
    assert response.status_code == 200, response.text
    return response.json()["result"]


def _assert_cache_fields(result, version):
    if version == MODERN:
        assert result["resultType"] == "complete"
        assert result["ttlMs"] == 3_600_000
        assert result["cacheScope"] == "private"
    else:
        assert not {"resultType", "ttlMs", "cacheScope"}.intersection(result)


@pytest.mark.parametrize("version", VERSIONS)
async def test_team_skills_negotiation_and_integrity(configure_skills, version):
    async with _session() as client:
        handshake = await _handshake(client, version)
        capabilities = handshake["capabilities"]
        assert capabilities["extensions"] == {EXTENSION: {}}
        if version == MODERN:
            assert capabilities["resources"] == {"listChanged": False, "subscribe": False}
            assert capabilities["tools"]["listChanged"] is False
            assert capabilities["prompts"]["listChanged"] is False
        else:
            assert handshake["protocolVersion"] == version
            assert "resources" in capabilities

        listed = _result(await _rpc(client, version, "skills/list", {"cursor": None}))
        _assert_cache_fields(listed, version)
        assert "nextCursor" not in listed
        assert [skill["uri"] for skill in listed["skills"]] == list(SKILLS)

        resources = _result(await _rpc(client, version, "resources/list"))["resources"]
        assert [resource["uri"] for resource in resources] == list(SKILLS)
        for skill, resource in zip(listed["skills"], resources, strict=True):
            uri = skill["uri"]
            params = {"uri": uri}
            fetched = _result(await _rpc(client, version, "skills/get", params))
            _assert_cache_fields(fetched, version)
            assert fetched["skill"] == skill

            read = _result(await _rpc(client, version, "resources/read", params))
            _assert_cache_fields(read, version)
            content, = read["contents"]
            assert content["uri"] == uri
            assert content["mimeType"] == resource["mimeType"] == "text/markdown"
            expected = (WEB / SKILLS[uri]).read_bytes().decode("utf-8").replace("{BASE}", BASE)
            assert content["text"] == expected
            assert all(marker not in expected for marker in FORBIDDEN)
            raw = content["text"].encode("utf-8")
            assert skill["resources"] == [{
                "uri": uri, "digest": f"sha256:{hashlib.sha256(raw).hexdigest()}", "size": len(raw),
            }]
            _, frontmatter, _ = expected.split("---", 2)
            fields = yaml.safe_load(frontmatter)
            assert skill["frontmatter"] == fields
            assert fields["name"] == resource["name"] == uri.split("/")[2]
            assert fields["description"] == resource["description"]
            assert all(isinstance(value, str) or (
                isinstance(value, dict)
                and all(isinstance(k, str) and isinstance(v, str) for k, v in value.items())
            ) for value in fields.values())


@pytest.mark.parametrize("version", VERSIONS[:2])
async def test_invalid_skill_requests(configure_skills, version):
    async with _session() as client:
        for uri in (
            "skill://unknown/SKILL.md",
            "skill://treg/README.md",
            "skill://treg/a/../SKILL.md",
            "skill://treg/a/%2e%2E/SKILL.md",
            "skill://treg/%2e/SKILL.md",
            URI + "?",
            URI + "#",
            URI + "/",
        ):
            refused = await _rpc(client, version, "skills/get", {"uri": uri})
            assert refused.json()["error"]["code"] == -32602, (uri, refused.text)
        for cursor in ("", "unknown"):
            refused = await _rpc(client, version, "skills/list", {"cursor": cursor})
            assert refused.json()["error"]["code"] == -32602, refused.text

        directory = await _rpc(client, version, "resources/directory/read", {"uri": "skill://treg"})
        assert directory.json()["error"]["code"] == -32601


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(("enabled", "ua"), [
    (False, "test-host/1"), (True, "openai-mcp/1"), (True, "codex-mcp-client/1"),
])
async def test_skills_hidden_without_changing_tools_or_instructions(configure_skills, version, enabled, ua):
    configure_skills(enabled=False)
    async with _session() as client:
        baseline = await _handshake(client, version, ua=ua)
        tools = _result(await _rpc(client, version, "tools/list", ua=ua))
        assert tools["tools"]

        configure_skills(enabled=enabled)
        handshake = await _handshake(client, version, ua=ua)
        assert "extensions" not in handshake["capabilities"]
        assert handshake == baseline
        assert _result(await _rpc(client, version, "tools/list", ua=ua)) == tools
        listed = _result(await _rpc(client, version, "resources/list", ua=ua))
        assert listed["resources"] == []
        for method, params in (("skills/list", {}), ("skills/get", {"uri": URI})):
            refused = await _rpc(client, version, method, params, ua=ua)
            assert refused.json()["error"] == {"code": -32601, "message": "Method not found", "data": method}
        refused = await _rpc(client, version, "resources/read", {"uri": URI}, ua=ua)
        assert refused.json()["error"] == {
            "code": -32602, "message": f"Unknown resource: {URI}", "data": {"uri": URI},
        }


@pytest.mark.parametrize("version", VERSIONS[:2])
@pytest.mark.parametrize("scope", ("treg:read", "treg:catalog"))
async def test_skills_challenge_anonymous_requests_and_accept_oauth_scopes(configure_skills, version, scope):
    token = mcp_oauth.make_access_token(
        user_id=1, org_id=1, audience=mcp_oauth.mcp_resource_url("v1"), scope=scope,
    )
    async with _session() as client:
        for method, params, key in (
            ("skills/list", {}, "skills"),
            ("skills/get", {"uri": URI}, "skill"),
            ("resources/read", {"uri": URI}, "contents"),
        ):
            anonymous = await _rpc(client, version, method, params, token=None)
            assert anonymous.status_code == 401
            challenge = anonymous.headers["www-authenticate"]
            assert challenge.startswith("Bearer ")
            assert "/.well-known/oauth-protected-resource" in challenge
            assert _result(await _rpc(client, version, method, params, token=token))[key]


@pytest.mark.parametrize("version", VERSIONS[:2])
async def test_only_successful_reads_capture_pseudonymous_analytics(configure_skills, monkeypatch, version):
    events = []
    monkeypatch.setattr(get_settings(), "posthog_key", "phc_test_suite")
    monkeypatch.setattr(mcp.analytics, "capture", lambda *args: events.append(args))
    token = "test-bearer-for-skill-analytics"
    async with _session() as client:
        await _rpc(client, version, "skills/list", token=token)
        await _rpc(client, version, "skills/get", {"uri": URI}, token=token)
        await _rpc(client, version, "resources/read", {"uri": "skill://unknown/SKILL.md"}, token=token)
        await _rpc(client, version, "resources/read", {"uri": URI}, token=token, ua="openai-mcp/1")
        assert events == []

        _result(await _rpc(client, version, "resources/read", {"uri": URI}, token=token))
        caller = hashlib.sha256(token.encode()).hexdigest()[:16]
        assert events == [(caller, "mcp_skill_read", {
            "$process_person_profile": False,
            "$geoip_disable": True,
            "mcp_caller": caller,
            "skill": "treg",
            "host": "test-host" if version == MODERN else "test-host/1",
            "protocol_version": version,
        })]
        assert token not in repr(events)

        def fail_capture(*_args):
            raise RuntimeError("analytics unavailable")

        monkeypatch.setattr(mcp.analytics, "capture", fail_capture)
        assert _result(await _rpc(client, version, "resources/read", {"uri": URI}, token=token))["contents"]


def test_skill_snapshots_are_reproducible_and_cached_by_base_url(configure_skills):
    first = mcp_skills._current()
    assert first is mcp_skills._current()
    mcp_skills._entries.cache_clear()
    assert first == mcp_skills._current()
    assert first is not mcp_skills._current()
    other = mcp_skills._entries("https://other.example")
    assert first[URI].resource.digest != other[URI].resource.digest
    assert BASE in first[URI].text


@pytest.mark.parametrize("marker", FORBIDDEN)
def test_rendered_skill_rejects_forbidden_content(monkeypatch, tmp_path, marker):
    skill = tmp_path / "SKILL.md"
    base_url = BASE if marker != "{BASE}" else BASE + "/{BASE}"
    skill.write_text(f"---\nname: treg\ndescription: Test skill\n---\n{marker}\n", encoding="utf-8")
    monkeypatch.setattr(mcp_skills, "_SOURCES", {URI: ("treg", skill)})
    mcp_skills._entries.cache_clear()
    with pytest.raises(AssertionError, match="forbidden content"):
        mcp_skills._entries(base_url)


@pytest.mark.parametrize(("expected_name", "fields"), [
    ("treg", "name: other\ndescription: Test skill"),
    ("two--hyphens", "name: two--hyphens\ndescription: Test skill"),
    ("a" * 65, f"name: {'a' * 65}\ndescription: Test skill"),
    ("treg", "name: treg\ndescription: ''"),
    ("treg", f"name: treg\ndescription: {'a' * 1025}"),
    ("treg", "name: treg\ndescription: true"),
    ("treg", "name: treg\ndescription: Test skill\nmetadata: {value: 42}"),
    ("treg", "name: treg\ndescription: Test skill\nmetadata: [item]"),
])
def test_frontmatter_rejects_invalid_names_descriptions_and_types(expected_name, fields):
    with pytest.raises(ValueError):
        mcp_skills._frontmatter(f"---\n{fields}\n---\n", expected_name)
