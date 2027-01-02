"""A deployment's public skills in search, `get`, `call` and their list."""
from __future__ import annotations

import asyncio
import json
import logging
import re
from urllib.parse import quote

import httpx
import pytest

from test_mcp_catalog_get_analytics import _get, _tool
from test_mcp_directory import _rpc, paired_mcp_session

from sqlmodel import select

from conftest import accept_with_code, verified_signup
from treg import audit, cli
from treg.application import public_skills
from treg.config import get_settings
from treg.domain.public_skills import Skill, match
from treg.infra import judge
from treg.infra.db import session_maker
from treg.models import SearchLog, SearchMiss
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


@pytest.mark.parametrize("task,name", [
    ("Source candidates for a design role", "recruit"),
    ("Source some candidates", None),
    ("Find a role", "short"),
    ("Write a poem", None),
])
def test_a_task_may_lack_one_word_of_a_longer_phrase(task, name):
    shelf = [skill(search=("source candidate role now",)), skill("short", ("find role",)), skill("two", ("write essay",))]
    found = match(task, shelf, miss_one=True)
    assert (found.name if found else None) == name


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


TASK = "Work out why buyers of a rival's kettle send it back"


@pytest.fixture
def jev(monkeypatch, connections_held_here):
    """The judge, answering `jev.fits` (a skill it leaves out scores 0) or, when None, an error."""
    class Jev:
        fits, states, held = {}, [], []

    async def ask(state, questions, **_):
        Jev.states.append(state)
        Jev.held.append(connections_held_here())
        if Jev.fits is None:
            return judge.Reply(answers=None, ms=1, error="http_500")
        return judge.Reply(answers={name: {"noul": Jev.fits.get(name, 0.0)} for name in questions}, ms=1)
    Jev.states, Jev.held = [], []
    monkeypatch.setattr(get_settings(), "typesafe_api_key", "test-key")
    monkeypatch.setattr(get_settings(), "search_experiment", "off")
    monkeypatch.setattr(judge, "ask", ask)
    return Jev


@pytest.fixture
def picked_by_task(monkeypatch):
    monkeypatch.setattr(get_settings(), "output_experiments", json.dumps(
        {"skill_pick": {"arms": {"phrases": 0, "task": 100}, "salt": "pick-test"}}))


@pytest.fixture(params=["mcp", "cli"])
def search(request, clients):
    async def by_mcp(query, task, **options):
        async with paired_mcp_session() as client:
            return (await _tool(client, "/mcp/", clients.headers["X-Treg-Token"], "catalog_search",
                                {"query": query, "task": task} | options))[1]

    async def by_cli(query, task, **options):
        answer = await clients.get("/catalog/search", params={"q": query, "engine": "agent"} | options,
                                   headers=CLI | VIEW | {"X-Treg-Task": quote(task)})
        assert "no-store" in answer.headers["cache-control"]
        before, _, results = answer.json()["text"].partition("results")
        named = re.search(r"treg catalog get (\w+)", before)
        return {"skill": {"id": named[1]} if named else None, "results": results}
    return by_mcp if request.param == "mcp" else by_cli


async def test_a_task_lets_the_judge_pick_the_skill(recruit, jev, picked_by_task, search, posthog_events):
    jev.fits = {"reviews": 0.9, "recruit": 0.75}
    found = await search("find candidates", TASK)
    assert found["skill"]["id"] == "reviews" and found["results"]
    (state,) = jev.states
    assert state["task"] == TASK and set(state["skills"]) == {"recruit", "reviews"}
    assert jev.held == [0]
    (event,) = await posthog_events("catalog_search_called")
    assert (event["properties"]["skill_shown"], event["properties"]["skill_by"]) == ("reviews", "judge")


@pytest.mark.parametrize("fits,judged", [({"reviews": 0.9}, ("reviews", 0.9)), ({"reviews": 0.2}, ("reviews", 0.2)),
                                         (None, (None, None))])
@pytest.mark.parametrize("query,shown", [("find candidates", "recruit"), ("find work email", None)])
async def test_outside_the_task_arm_the_judge_is_recorded_and_changes_no_answer(
    recruit, jev, search, posthog_events, query, shown, fits, judged,
):
    jev.fits = fits
    found = await search(query, TASK)
    assert (found.get("skill") or {}).get("id") == shown and found["results"]
    (event,) = await posthog_events("catalog_search_called")
    props = event["properties"]
    assert (props["skill_matched"], props["skill_shown"], props["skill_by"], props["task_given"]) == \
        (shown, shown, "query", True)
    assert (props["skill_judged"], props["skill_fit"]) == judged


async def test_the_hidden_arm_leaves_out_the_skill_the_judge_picked(clients, recruit, jev, posthog_events, monkeypatch):
    monkeypatch.setattr(get_settings(), "output_experiments", json.dumps(
        {"public_skill": {"arms": {"control": 0, "hidden": 100}, "salt": "skill-test"},
         "skill_pick": {"arms": {"phrases": 0, "task": 100}, "salt": "pick-test"}}))
    jev.fits = {"reviews": 0.9}
    async with paired_mcp_session() as client:
        _, found = await _tool(client, "/mcp/", clients.headers["X-Treg-Token"], "catalog_search",
                               {"query": "find candidates", "task": TASK})
    page = (await clients.get("/catalog/search", params={"q": "find candidates", "engine": "agent"},
                              headers=CLI | VIEW | {"X-Treg-Task": quote(TASK)})).json()
    assert not found.get("skill") and found["results"]
    assert "treg catalog get reviews" not in page["text"]
    events = await posthog_events("catalog_search_called")
    assert [[e["properties"][k] for k in ("source", "skill_matched", "skill_shown", "skill_by")] for e in events] == \
        [[s, "reviews", None, "judge"] for s in ("mcp", "cli")]


async def test_no_skill_when_the_judge_finds_none_fits(recruit, jev, picked_by_task, search):
    jev.fits = {"recruit": 0.65}
    found = await search("find candidates", "Find candidates")
    assert not found.get("skill") and found["results"]


@pytest.mark.parametrize("fits", [{"recruit": 0.9}, None])
@pytest.mark.parametrize("arm", ["phrases", "task"])
async def test_a_skill_kept_out_of_search_is_never_named_and_still_read(clients, jev, search, monkeypatch, arm, fits):
    monkeypatch.setattr(get_settings(), "output_experiments", json.dumps(
        {"skill_pick": {"arms": {"phrases": 0, "task": 0} | {arm: 100}, "salt": "pick-test"}}))
    public_skills.reset(skill(searchable=False), skill("reviews", ("customer complain",)))
    try:
        jev.fits = fits
        found = await search("find candidates", "Find candidates for this job post")
        assert not found.get("skill") and found["results"]
        assert all("recruit" not in state["skills"] for state in jev.states)
        assert (await clients.get("/catalog/endpoints/recruit")).json()["skill"]["text"] == TEXT
        assert "recruit" in [s["id"] for s in (await clients.get("/catalog/skills")).json()["skills"]]
    finally:
        public_skills.reset()


@pytest.mark.parametrize("trouble", ["error", "no key", "slow", "over the cap", "bad answer"])
async def test_without_the_judge_the_words_of_the_task_pick(recruit, jev, picked_by_task, search, trouble, monkeypatch):
    async def slow(*_, **__):
        await asyncio.sleep(30)

    async def bad(*_, **__):
        return judge.Reply(answers={}, ms=1)
    settings = get_settings()
    jev.fits = None if trouble == "error" else {"recruit": 0.9}
    if trouble == "no key":
        monkeypatch.setattr(settings, "typesafe_api_key", "")
    elif trouble == "slow":
        monkeypatch.setattr(settings, "typesafe_timeout_s", 0.05)
        monkeypatch.setattr(judge, "ask", slow)
    elif trouble == "over the cap":
        monkeypatch.setattr(settings, "search_judge_max_per_caller_hour", 0)
    elif trouble == "bad answer":
        monkeypatch.setattr(judge, "ask", bad)
    async with asyncio.timeout(10):
        found = await search("find candidates", "Learn what customers complain about")
    assert found["skill"]["id"] == "reviews" and found["results"]
    assert len(jev.states) == (trouble == "error")


async def test_a_filtered_search_never_sends_the_task(recruit, jev, picked_by_task, search):
    jev.fits = {"reviews": 0.9}
    assert not (await search("find candidates", TASK, sort="newest")).get("skill")
    assert jev.states == []


@pytest.mark.parametrize("fits", [{"reviews": 0.9}, None])
async def test_the_task_is_kept_only_on_the_search_record(recruit, jev, search, posthog_events, caplog, monkeypatch, fits):
    async def answers(*_, **__):
        return judge.Judgement(probs=None, ms=1, error="timeout")
    monkeypatch.setattr(get_settings(), "search_experiment", "v2")
    monkeypatch.setattr(judge, "judge", answers)
    jev.fits = fits
    long_task = TASK + " and" * 200
    with caplog.at_level(logging.DEBUG):
        await search("zzqx vvqwk", long_task)
        await audit.drain()
        events = [event for name in ("catalog_search_called", "$exception") for event in await posthog_events(name)]
    async with session_maker() as db:
        (row,) = (await db.execute(select(SearchLog))).scalars()
        misses = [miss.model_dump() for miss in (await db.execute(select(SearchMiss))).scalars()]
    assert row.task == long_task[:500]
    assert jev.states and events and misses
    lines = [record.getMessage() for record in caplog.records if record.name != "aiosqlite"]  # the test's own driver
    kept = " ".join(map(str, [row.model_dump(exclude={"task"}), *misses, *events, *lines]))
    assert "zzqx" in kept and "kettle" not in kept


async def test_a_search_without_a_task_records_none(clients, recruit, jev, monkeypatch):
    async def answers(*_, **__):
        return judge.Judgement(probs=None, ms=1, error="timeout")
    monkeypatch.setattr(get_settings(), "search_experiment", "v2")
    monkeypatch.setattr(judge, "judge", answers)
    await clients.get("/catalog/search", params={"q": "zzqx vvqwk", "engine": "agent"}, headers=CLI)
    await audit.drain()
    async with session_maker() as db:
        assert (await db.execute(select(SearchLog.task))).scalars().all() == [None]


async def test_get_reads_the_skill_as_written(clients, recruit, posthog_events):
    body = (await clients.get("/catalog/endpoints/recruit", headers=CLI)).json()
    assert body["skill"]["text"] == TEXT
    assert body["skill"]["files"] == [f"{SITE}/recruit/references/ranking.md"]
    (event,) = await posthog_events("catalog_get_called")
    text = (await clients.get("/catalog/endpoints/recruit", headers=CLI | VIEW)).json()["text"]
    assert text.startswith("id: recruit\nkind: skill\n") and text.endswith(TEXT)
    assert "link its page in your answer" in text.removesuffix(TEXT)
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


async def _set_public_skills(client, on, headers=None):
    (team,) = (await client.get("/orgs", headers=headers or {})).json()
    return await client.patch(f"/orgs/{team['org_id']}/settings", json={"public_skills": on}, headers=headers or {})


async def test_a_team_that_turned_skills_off_is_named_none_and_reads_none(clients, recruit, monkeypatch):
    monkeypatch.setattr(get_settings(), "public_skills_url", f"{SITE}/index.json")
    token, params = clients.headers["X-Treg-Token"], {"q": "find candidates work email", "engine": "agent"}

    async def seen():
        async with paired_mcp_session() as client:
            _, found = await _tool(client, "/mcp/", token, "catalog_search", {"query": params["q"]})
            _, got = await _get(client, token, "recruit")
        page = (await clients.get("/catalog/search", params=params, headers=CLI)).json()
        read = await clients.get("/catalog/endpoints/recruit", headers=CLI)
        assert found["results"] and page["results"]
        return bool(found.get("skill")), bool(got.get("skill")), "skill" in page, read.status_code, got, read

    assert (await seen())[:4] == (True, True, True, 200)
    assert (await _set_public_skills(clients, False)).json()["public_skills"] is False
    *off, got, read = await seen()
    assert off == [False, False, False, 403]
    assert got["error"] == "public_skills_off" and "admin turned public skills off" in got["detail"]
    assert read.json()["detail"]["skill"] == "recruit"

    other = {"X-Treg-Token": (await verified_signup(clients, json={"email": "other-team@example.com"})).json()["token"]}
    answer = await clients.get("/catalog/endpoints/recruit", headers=CLI | other)
    assert answer.status_code == 200 and "no-store" in answer.headers["cache-control"]

    assert (await _set_public_skills(clients, True)).json()["public_skills"] is True
    assert (await seen())[:4] == (True, True, True, 200)


async def test_a_team_that_turned_skills_off_sends_no_task_to_the_judge(clients, recruit, jev, picked_by_task, search):
    jev.fits = {"recruit": 0.9}
    await _set_public_skills(clients, False)
    assert not (await search("kettle returns", TASK)).get("skill")
    assert jev.states == []


async def test_only_an_admin_turns_public_skills_off(clients, recruit):
    (team,) = (await clients.get("/orgs")).json()
    who = {"email": "skills-member@example.com"}
    invite = (await clients.post(f"/orgs/{team['org_id']}/invites", json=who | {"role": "member"})).json()
    joined = (await accept_with_code(clients, json=who | {"code": invite["code"]})).json()
    member = {"X-Treg-Token": joined["token"]}
    assert (await _set_public_skills(clients, False, member)).status_code == 403


async def test_the_setting_is_absent_where_there_are_no_public_skills(clients):
    (team,) = (await clients.get("/orgs")).json()
    assert (await clients.get(f"/orgs/{team['org_id']}/settings")).json()["public_skills"] is None


@pytest.mark.parametrize("agent", ["claude-code/2.1.335", "codex-mcp-client/0.171.0"])
async def test_mcp_explains_skill_only_while_there_is_one(clients, recruit, agent):
    async def said(client) -> tuple[str, str, bool]:
        async def ask(method, params=None):
            answer = await _rpc(client, method, params, clients.headers["X-Treg-Token"], {"User-Agent": agent}, path="/mcp/")
            return answer.json()["result"]
        start = await ask("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                         "clientInfo": {"name": "test", "version": "1"}})
        tool = next(t for t in (await ask("tools/list"))["tools"] if t["name"] == "catalog_search")
        return start["instructions"], tool["description"], "task" in tool["inputSchema"]["properties"]

    rule = "If the answer has `skill`, it is written steps for a whole job"
    async with paired_mcp_session() as client:
        *texts, asks_for_task = await said(client)
        assert all(rule in text for text in texts) and asks_for_task
        assert all("let the user know which skill it is and where its page is" in text for text in texts)
        public_skills.reset()
        *texts, asks_for_task = await said(client)
        assert not any("`skill`" in text for text in texts) and not asks_for_task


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
            site.rows = [site.row(description="Use when hiring"), site.row("stolen", read="https://elsewhere.example/SKILL.md"), "junk", {}]
            await public_skills.refresh(client)
            assert names() == ["recruit"] and public_skills.named("recruit").text == TEXT
            assert public_skills.named("recruit").description == "Use when hiring"
            assert public_skills.named("recruit").searchable
            site.rows = [site.row(searchable=False)]
            await public_skills.refresh(client)
            assert len(site.reads) == 1 and not public_skills.named("recruit").searchable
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
