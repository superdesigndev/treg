"""A deployment's public skills in search, `get`, `call` and their list."""
from __future__ import annotations

import json

import httpx
import pytest

from test_mcp_catalog_get_analytics import _get, _tool
from test_mcp_directory import _rpc, paired_mcp_session

from treg import cli
from treg.application import public_skills
from treg.config import get_settings
from treg.domain.public_skills import Skill, match
from treg.routers.views import catalog as catalog_views

SITE = "https://skills.example/skills"
CLI = {"X-Treg-Client": "claude-code", "X-Treg-Client-Version": "0.0.0-test", "X-Treg-Session": "task-1"}
VIEW = {"X-Treg-View": "1"}
TEXT = "---\nname: recruit\ndescription: Find candidates\n---\n\n# Find candidates\n\n- Ask for the role: title, city.\n"


def skill(name="recruit", search=("find candidate",), **fields) -> Skill:
    return Skill(**{"name": name, "version": 1, "title": name.title(), "summary": f"What {name} does",
                    "page": f"{SITE}/{name}", "read": f"{SITE}/{name}/SKILL.md",
                    "files": ("SKILL.md", "references/ranking.md"), "prompt": f"Read {name}", "price": "about $1 / 20 people",
                    "price_measured_on": "2026-01-02", "search": search, "text": TEXT} | fields)


@pytest.fixture
def recruit():
    public_skills.reset(skill(), skill("reviews", ("customer complain",)))
    yield
    public_skills.reset()


@pytest.mark.parametrize("query,name", [
    ("find candidates for this job post", "recruit"),
    ("Candidate finder: please find me one", "recruit"),
    ("search people by job title: recruit, reviews", None),
    ("what do customers complain about", "reviews"),
    ("find work email", None),
    ("candidates", None),
    ("", None),
])
def test_a_query_names_a_skill_only_by_a_whole_phrase(query, name):
    found = match(query, [skill(), skill("reviews", ("customer complain",))])
    assert (found.name if found else None) == name


def test_the_most_specific_phrase_wins_then_the_shelf_order():
    broad, narrow = skill("leads", ("find people",)), skill("hiring", ("find people role",))
    assert match("find people for this role", [broad, narrow]).name == "hiring"
    assert match("find people", [broad, skill("other", ("find people",))]).name == "leads"


async def test_cli_search_shows_one_skill_before_the_tools(clients, recruit):
    params = {"q": "find candidates work email", "engine": "agent"}
    body = (await clients.get("/catalog/search", params=params, headers=CLI)).json()
    assert body["skill"]["id"] == "recruit" and next(iter(body)) == "skill"
    assert all(row["id"] != "recruit" for row in body["results"])
    text = (await clients.get("/catalog/search", params=params, headers=CLI | VIEW)).json()["text"]
    assert text.index("recruit") < text.index("results")
    block = text[text.index("skill:"):text.index("results")]
    assert "treg catalog get recruit" in block and "about $1 / 20 people" in block and "2026-01-02" not in text


@pytest.mark.parametrize("params", [
    {"q": "find work email", "engine": "agent"},
    {"q": "find candidates"},
    {"q": "find candidates", "engine": "agent", "free": "true"},
    {"q": "find candidates", "engine": "agent", "sort": "newest"},
])
async def test_other_searches_carry_no_skill(clients, recruit, params):
    assert "skill" not in (await clients.get("/catalog/search", params=params)).json()


async def test_get_reads_the_skill_as_written(clients, recruit, posthog_events):
    body = (await clients.get("/catalog/endpoints/recruit", headers=CLI)).json()
    assert body["skill"]["text"] == TEXT
    assert body["skill"]["files"] == [f"{SITE}/recruit/references/ranking.md"]
    (event,) = await posthog_events("catalog_get_called")
    text = (await clients.get("/catalog/endpoints/recruit", headers=CLI | VIEW)).json()["text"]
    assert text.startswith("id: recruit\nkind: skill\n") and text.endswith(TEXT)
    props = event["properties"]
    (team,) = (await clients.get("/orgs")).json()
    assert (props["kind"], props["endpoint_id"], props["outcome"], props["team"]) == \
        ("skill", "recruit", "ok", team["slug"])


async def test_mcp_searches_gets_and_refuses_to_call_a_skill(clients, recruit, posthog_events):
    token = clients.headers["X-Treg-Token"]
    async with paired_mcp_session() as client:
        _, found = await _tool(client, "/mcp/", token, "catalog_search", {"query": "find candidates work email"})
        _, got = await _get(client, token, "recruit")
        _, called = await _tool(client, "/mcp/", token, "call", {"endpoint_id": "recruit"})
    assert found["skill"]["id"] == "recruit" and "catalog_get" in found["skill"]["read"]
    assert found["skill"]["price"] == "about $1 / 20 people"
    assert found["next"].index('catalog_get(endpoint_id="recruit")') < found["next"].index("call_template")
    assert got["skill"]["text"] == TEXT
    assert "is a skill" in called["error"] and "catalog_get" in called["hint"]
    (event,) = await posthog_events("catalog_search_called")
    assert event["properties"]["skill_shown"] == "recruit"


@pytest.mark.parametrize("arm,shown", [("control", "recruit"), ("hidden", None)])
async def test_the_hidden_arm_leaves_the_skill_out_and_still_records_the_match(
    clients, recruit, posthog_events, monkeypatch, arm, shown,
):
    monkeypatch.setattr(get_settings(), "output_experiments", json.dumps(
        {"public_skill": {"arms": {"control": 0, "hidden": 0} | {arm: 100}, "salt": "skill-test"}}))
    query = "find candidates work email"
    async with paired_mcp_session() as client:
        _, found = await _tool(client, "/mcp/", clients.headers["X-Treg-Token"], "catalog_search", {"query": query})
        _, got = await _get(client, clients.headers["X-Treg-Token"], "recruit")
    page = (await clients.get("/catalog/search", params={"q": query, "engine": "agent"}, headers=CLI | VIEW)).json()
    assert ((found.get("skill") or {}).get("id"), "recruit" in found["next"]) == (shown, shown is not None)
    assert ("treg catalog get recruit" in page["text"]) is (shown is not None)
    assert found["results"] and got["skill"]["text"] == TEXT
    events = await posthog_events("catalog_search_called")
    assert [(e["properties"]["source"], e["properties"]["exp_public_skill"], e["properties"]["skill_matched"],
             e["properties"]["skill_shown"]) for e in events] == [(s, arm, "recruit", shown) for s in ("mcp", "cli")]


@pytest.mark.parametrize("agent", ["claude-code/2.1.335", "codex-mcp-client/0.171.0"])
async def test_mcp_explains_skill_only_while_there_is_one(clients, recruit, agent):
    async def said(client) -> tuple[str, str]:
        async def ask(method, params=None):
            answer = await _rpc(client, method, params, clients.headers["X-Treg-Token"], {"User-Agent": agent}, path="/mcp/")
            return answer.json()["result"]
        start = await ask("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                         "clientInfo": {"name": "test", "version": "1"}})
        tools = {t["name"]: t["description"] for t in (await ask("tools/list"))["tools"]}
        return start["instructions"], tools["catalog_search"]

    rule = "If the answer has `skill`, it is written steps for a whole job"
    async with paired_mcp_session() as client:
        assert all(rule in text for text in await said(client))
        public_skills.reset()
        assert not any("`skill`" in text for text in await said(client))


async def test_http_call_on_a_skill_says_to_read_it(clients, recruit):
    answer = await clients.post("/call/recruit", json={})
    assert answer.status_code == 404 and "treg catalog get recruit" in answer.text


async def test_the_list_carries_what_a_person_copies(clients, recruit):
    first, second = (await clients.get("/catalog/skills")).json()["skills"]
    assert first["price_measured_on"] == "2026-01-02"
    assert (first["id"], first["prompt"], second["id"]) == ("recruit", "Read recruit", "reviews")


async def test_without_a_source_nothing_changes(clients):
    assert not public_skills.enabled()
    assert (await clients.get("/catalog/skills")).json() == {"page": "", "skills": []}
    assert "skill" not in (await clients.get("/catalog/search", params={"q": "recruit", "engine": "agent"})).json()
    assert (await clients.get("/catalog/endpoints/recruit")).status_code == 404


class Site:
    """The skill site as `refresh` reads it."""

    def __init__(self):
        self.rows, self.status, self.reads = [], 200, []

    def answer(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("index.json"):
            return httpx.Response(self.status, json={"skills": self.rows})
        self.reads.append(request.url.path)
        return httpx.Response(self.status, text=TEXT)

    def row(self, name="recruit", version=1, **fields) -> dict:
        return {"name": name, "version": version, "title": name, "line": "x", "url": f"{SITE}/{name}",
                "read": f"{SITE}/{name}/SKILL.md", "files": ["SKILL.md"]} | fields


async def test_a_worker_starts_when_the_site_does_not_answer(monkeypatch):
    monkeypatch.setattr(get_settings(), "public_skills_url", "http://127.0.0.1:9/skills/index.json")
    await public_skills.warm()
    assert public_skills.listed() == []


def test_the_python_cli_prints_the_skill_the_server_would(monkeypatch, capsys):
    body = {"skill": {"id": "recruit", "title": "Recruit", "page": SITE, "files": [], "text": TEXT}}
    answers = httpx.MockTransport(lambda request: httpx.Response(200, json=body))
    monkeypatch.setattr(cli, "_client", lambda *a, **k: httpx.Client(transport=answers, base_url=SITE))
    cli._catalog_get("recruit", {})
    assert capsys.readouterr().out == catalog_views.skill_text(body["skill"])


async def test_refresh_follows_the_site_and_keeps_the_last_copy_when_it_fails(monkeypatch):
    monkeypatch.setattr(get_settings(), "public_skills_url", f"{SITE}/index.json")
    site = Site()
    names = lambda: [s.name for s in public_skills.listed()]  # noqa: E731
    async with httpx.AsyncClient(transport=httpx.MockTransport(site.answer)) as client:
        try:
            site.rows = [site.row(), site.row("stolen", read="https://elsewhere.example/SKILL.md"), "junk", {}]
            await public_skills.refresh(client)
            assert names() == ["recruit"] and public_skills.named("recruit").text == TEXT
            await public_skills.refresh(client)
            assert len(site.reads) == 1
            site.rows = [site.row(version=2)]
            await public_skills.refresh(client)
            assert len(site.reads) == 2
            site.status = 503
            with pytest.raises(httpx.HTTPStatusError):
                await public_skills.refresh(client)
            assert names() == ["recruit"]
            site.status, site.rows = 200, []
            await public_skills.refresh(client)
            assert names() == []
        finally:
            public_skills.reset()
