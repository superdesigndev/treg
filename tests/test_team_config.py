"""The team snapshot of the call path (`application/call/team_config.py`): every change of a team's
setup reaches the next call, whatever happens while a snapshot is read."""

from __future__ import annotations

import asyncio
import dataclasses
import os
import sys

import pytest
from conftest import seed_teams, statements_seen
from sqlalchemy import delete, event, select, text, update
from sqlalchemy.exc import OperationalError
from test_marketplace_call import EP, EP_DFS, platform_on  # noqa: F401

from treg import crypto
from treg.application import callers
from treg.application.call import resolve, team_config
from treg.config import get_settings
from treg.infra import db as infra_db
from treg.infra import team_config_version as versions
from treg.infra.db import reset_db, session_maker
from treg.models import ApiKey, CapabilityPin, DenyRule, Hold, Membership, Org, Secret, Tool

postgres = pytest.mark.skipif(infra_db._is_sqlite, reason="needs PostgreSQL's snapshots")
SETUP = ("from tool", "from secret", "from capabilitypin", "from denyrule")


@pytest.fixture
def cache_on(monkeypatch):
    monkeypatch.setenv("TREG_TEAM_CONFIG_CACHE", "true")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
async def team(cache_on):
    await reset_db()
    await seed_teams(1)


@pytest.fixture
def clock(monkeypatch):
    now = [1_000.0]
    monkeypatch.setattr(team_config, "_clock", lambda: now[0])
    return now


async def _add(*rows):
    async with session_maker() as db:
        db.add_all(rows)
        await db.commit()


def _hosts(config) -> set[str]:
    return {rule.host for rule in config.deny_rules_for(0)}


# --- through /call/ -------------------------------------------------------------------------------

async def _call(clients, n=[0]):   # noqa: B006 - a fresh question each time
    n[0] += 1
    with statements_seen() as sent:
        answer = await clients.get(f"/call/{EP}?aweme_id={n[0]}")
    before_money = sent[:next((i for i, s in enumerate(sent) if " hold" in s or "update org" in s), len(sent))]
    return answer, [s for s in before_money if any(name in s for name in (*SETUP, "teamconfigversion"))]


async def test_a_warm_call_reads_the_version_and_nothing_else_of_the_setup(clients, platform_on, cache_on):
    await _call(clients)
    answer, sent = await _call(clients)
    assert answer.status_code == 200, answer.text
    assert len(sent) == 1 and "teamconfigversion" in sent[0], sent


async def test_off_a_call_reads_as_before_and_never_the_version(clients, platform_on, monkeypatch):
    monkeypatch.setenv("TREG_TEAM_CONFIG_CACHE", "false")
    get_settings.cache_clear()
    await _call(clients)
    _, sent = await _call(clients)
    assert len(sent) == 5 and not any("teamconfigversion" in s for s in sent), sent


async def test_each_change_made_by_another_process_reaches_the_very_next_call(clients, platform_on, cache_on):
    """Through a session of its own and no call to this cache: all another process could do."""
    org_id = (await clients.get("/auth/me")).json()["org_id"]
    answer, _ = await _call(clients)
    assert answer.status_code == 200 and int(answer.headers["X-Treg-Cost-Micro"]) > 0

    await _add(DenyRule(org_id=org_id, host="api.tikhub.io", note="no video"))
    answer, _ = await _call(clients)
    assert answer.status_code == 403 and "no video" in answer.text
    async with session_maker() as db:
        await db.execute(delete(DenyRule).where(DenyRule.org_id == org_id))
        await db.commit()
    assert (await _call(clients))[0].status_code == 200

    capability = resolve.catalog_store.load().by_id[EP]["capability"]
    await _add(CapabilityPin(org_id=org_id, capability=capability, provider="scrapecreators"))
    answer, _ = await _call(clients)
    assert answer.status_code == 403 and answer.json()["detail"]["error"] == "capability_pinned"
    async with session_maker() as db:
        pin = (await db.execute(select(CapabilityPin).where(CapabilityPin.org_id == org_id))).scalar_one()
        await db.delete(pin)
        await db.commit()

    # The team's own key wins from the next call on, unmetered, and stops with its removal.
    await _add(Secret(org_id=org_id, name="tikhub", kind="env", value=crypto.encrypt("TEAM-KEY")))
    answer, _ = await _call(clients)
    assert answer.status_code == 200 and int(answer.headers.get("X-Treg-Cost-Micro") or 0) == 0, answer.headers
    async with session_maker() as db:
        await db.execute(update(Secret).where(Secret.org_id == org_id).values(name="retired"))
        await db.commit()
    assert int((await _call(clients))[0].headers["X-Treg-Cost-Micro"]) > 0

    await _add(Tool(org_id=org_id, name=EP, base_url="http://upstream/own", host="upstream", bindings=[]))
    answer, _ = await _call(clients)
    assert "/own" in answer.text, "a tool of that name answers first"


@pytest.mark.parametrize("change", ["rule", "own tool"])
async def test_a_change_made_while_the_caller_sends_its_body_is_in_that_call(clients, platform_on, cache_on, change):
    """Every one of these rows was read after the body before there was a snapshot."""
    org_id = (await clients.get("/auth/me")).json()["org_id"]
    ask = {"url": "https://a.example"}
    assert (await clients.post(f"/call/{EP_DFS}", json=[ask])).status_code == 200

    async def body():
        await _add(DenyRule(org_id=org_id, host="api.dataforseo.com", note="meanwhile") if change == "rule" else
                   Tool(org_id=org_id, name="mine", base_url="https://api.dataforseo.com", host="api.dataforseo.com",
                        bindings=[{"secret_id": 999}]))
        yield b'[{"url": "https://a.example"}]'

    answer = await clients.post(f"/call/{EP_DFS}", content=body(), headers={"Content-Type": "application/json"})
    if change == "rule":
        assert answer.status_code == 403 and "meanwhile" in answer.text
    else:
        assert answer.status_code == 409 and "bound secret is missing" in answer.text


_WRITER = """
import asyncio, sys
from sqlalchemy import delete
from treg.infra.db import session_maker
from treg.models import DenyRule, Secret
org_id, what, sealed = int(sys.argv[1]), sys.argv[2], sys.argv[3]
async def main():
    async with session_maker() as db:
        if what == "rule":
            db.add(DenyRule(org_id=org_id, host="api.tikhub.io", note="from afar"))
        elif what == "key":
            db.add(Secret(org_id=org_id, name="tikhub", kind="env", value=sealed))
        else:
            await db.execute(delete(Secret if what == "no key" else DenyRule).where(
                (Secret if what == "no key" else DenyRule).org_id == org_id))
        await db.commit()
asyncio.run(main())
"""


@postgres
async def test_a_real_second_process_changes_what_the_next_call_here_does(clients, platform_on, cache_on):
    """With the setting off in that process: it moves the version all the same."""
    org_id = (await clients.get("/auth/me")).json()["org_id"]

    async def elsewhere(what: str) -> None:
        url = infra_db._engine.url.render_as_string(hide_password=False)
        writer = await asyncio.create_subprocess_exec(
            sys.executable, "-c", _WRITER, str(org_id), what, crypto.encrypt("TEAM-KEY"),
            env={**os.environ, "TREG_DATABASE_URL": url, "TREG_TEAM_CONFIG_CACHE": "false"})
        assert await writer.wait() == 0

    def paid(answer) -> bool:
        assert answer.status_code == 200, answer.text
        return int(answer.headers.get("X-Treg-Cost-Micro") or 0) > 0

    assert paid((await _call(clients))[0])
    await elsewhere("key")
    assert not paid((await _call(clients))[0]), "the team's own key wins from the next call on"
    await elsewhere("no key")
    assert paid((await _call(clients))[0])
    await elsewhere("rule")
    answer, _ = await _call(clients)
    assert answer.status_code == 403 and "from afar" in answer.text
    await elsewhere("no rule")
    assert paid((await _call(clients))[0])


@pytest.mark.parametrize("cache", ["true", "false"])
@pytest.mark.parametrize("change", ["team suspended", "key revoked", "member removed"])
async def test_who_may_call_applies_when_it_always_did(clients, platform_on, monkeypatch, cache, change):
    """A suspension, a revoked key or a removed member made by another process reaches calls here
    when the caller cache's answer ends, with the snapshot on as with it off."""
    monkeypatch.setenv("TREG_TEAM_CONFIG_CACHE", cache)
    get_settings.cache_clear()
    now = [1_000.0]
    monkeypatch.setattr(callers, "_clock", lambda: now[0])
    me = (await clients.get("/auth/me")).json()
    member = Membership.org_id == me["org_id"]
    statements = {
        "team suspended": [update(Org).where(Org.id == me["org_id"]).values(suspended=True)],
        "key revoked": [update(ApiKey).where(ApiKey.org_id == me["org_id"]).values(state="revoked")],
        "member removed": [update(ApiKey).where(ApiKey.org_id == me["org_id"]).values(
            membership_id=None, state="revoked"), delete(Membership).where(member)],
    }[change]
    for _ in range(2):   # the first call stamps its team row, which drops the caller's answer once
        assert (await _call(clients))[0].status_code == 200
    async with infra_db._engine.begin() as connection:   # no Session: as another process's commit
        for statement in statements:
            await connection.execute(statement)
    now[0] += callers.KEEP_S - 1
    assert (await _call(clients))[0].status_code == 200
    now[0] += 2
    assert (await _call(clients))[0].status_code in (401, 403)


@pytest.mark.parametrize("fails", ["the version", "the rows"])
async def test_a_failed_read_fails_that_call_as_before_and_no_later_one(
        clients, platform_on, cache_on, monkeypatch, fails):
    """No fallback to an older snapshot, nothing sent or held, and no state that outlives the failure."""
    await _call(clients)
    if fails == "the rows":
        team_config.clear()
    broken = OperationalError("SELECT", {}, OSError("connection lost"))

    async def fail(*_args, **_kwargs):
        raise broken

    with monkeypatch.context() as during:
        during.setattr(*((versions, "read") if fails == "the version" else (team_config, "_unrecorded_renewable")), fail)
        sent_upstream = []
        during.setattr("treg.application.call.service.relay", lambda *a, **k: sent_upstream.append(a))
        failures = [await _outcome(clients) for _ in range(2)]
    # What a failed read of the tables themselves answers with the setting off.
    monkeypatch.setenv("TREG_TEAM_CONFIG_CACHE", "false")
    get_settings.cache_clear()
    with monkeypatch.context() as during:
        during.setattr(resolve, "_resolve_call", fail)
        during.setattr("treg.application.call.service._resolve_call", fail)
        before = await _outcome(clients)
    assert failures == [before, before] and not sent_upstream
    async with session_maker() as db:
        assert not (await db.execute(select(Hold))).first()
    monkeypatch.setenv("TREG_TEAM_CONFIG_CACHE", "true")
    get_settings.cache_clear()
    assert (await _call(clients))[0].status_code == 200
    assert not team_config._building


async def _outcome(clients):
    """The status, or the error a test client is handed where a server answers 500."""
    try:
        return (await _call(clients))[0].status_code
    except OperationalError as exc:
        return type(exc)


async def test_a_body_that_already_arrived_costs_no_second_read(team):
    config = await team_config.current(1)

    async def arrived():
        return b"{}"

    with statements_seen() as sent:
        assert await config.body(arrived()) == b"{}"
        await config.recheck()
        assert not sent
        await config.body(asyncio.sleep(0))
        await config.recheck()
    assert len(sent) == 1


# --- the snapshot ---------------------------------------------------------------------------------

async def test_it_holds_what_the_call_path_reads_and_no_credential(team):
    await _add(Secret(org_id=1, name="old", kind="oauth", provider="x", value=crypto.encrypt('{"refresh_token": "R"}')),
               Secret(org_id=1, name="k", value="SEALED"), Secret(org_id=1, name="theirs", value="v", end_user_id=4),
               CapabilityPin(org_id=1, capability="c", provider="p"), DenyRule(org_id=1, user_id=None, host="all"),
               Tool(org_id=1, name="t", base_url="u", host="h", bindings=[{"secret_id": 2}]))
    config = await team_config.current(1)
    assert [s.name for s in config.secrets.values()] == ["k", "old"], "newest first, no end user's"
    assert next(s for s in config.secrets.values() if s.name == "old").refreshable is False
    assert dict(config.pins) == {"c": "p"} and _hosts(config) == {"all"}
    assert "SEALED" not in repr(config) and not hasattr(next(iter(config.secrets.values())), "value")
    for view, table in ((team_config.ToolView, "tool"), (team_config.SecretView, "secret")):
        assert tuple(f.name for f in dataclasses.fields(view)) == versions.REMEMBERED[table]


async def test_nothing_in_it_can_be_changed_by_a_call(team):
    await _add(Tool(org_id=1, name="t", base_url="u", host="h", bindings=[{"secret_id": 2}]), Secret(org_id=1, name="k", value="v"))
    config = await team_config.current(1)
    with pytest.raises(dataclasses.FrozenInstanceError):
        config.tools[0].host = "x"
    with pytest.raises(TypeError):
        config.tools[0].bindings[0]["secret_id"] = 3
    with pytest.raises(TypeError):
        config.secrets[9] = None


async def test_a_rule_aimed_at_one_member_binds_only_them(team):
    from treg.models import User
    async with session_maker() as db:
        db.add(User(id=7, email="a@b.example"))
        await db.flush()
        db.add_all([DenyRule(org_id=1, host="all"), DenyRule(org_id=1, user_id=7, host="seven")])
        await db.commit()
    config = await team_config.current(1)
    assert {r.host for r in config.deny_rules_for(7)} == {"all", "seven"} and _hosts(config) == {"all"}


# --- races ----------------------------------------------------------------------------------------

@postgres
async def test_a_change_committed_while_a_snapshot_is_read_reaches_the_next_call(team, monkeypatch):
    """The commit lands after the version was read and before the rules are."""
    read = versions.read
    changed = False

    async def then_change(db, org_id):
        nonlocal changed
        version = await read(db, org_id)
        if isinstance(db, team_config.AsyncSession) and not changed:
            changed = True
            await _add(DenyRule(org_id=1, host="late"), Tool(org_id=1, name="late", base_url="u", host="h"))
        return version

    monkeypatch.setattr(versions, "read", then_change)
    first = await team_config.current(1)
    assert changed and not _hosts(first) and not first.tools, "all of one moment: the one before"
    second = await team_config.current(1)
    assert _hosts(second) == {"late"} and len(second.tools) == 1


async def test_a_caller_never_takes_a_read_that_began_before_the_change_it_must_see(team, monkeypatch):
    """The first miss is still reading when the change commits; the second miss joins it."""
    build = team_config._build
    began, go_on = asyncio.Event(), asyncio.Event()

    async def held(org_id):
        snapshot = await build(org_id)
        if not began.is_set():
            began.set()
            await go_on.wait()
        return snapshot

    monkeypatch.setattr(team_config, "_build", held)
    first = asyncio.create_task(team_config.current(1))
    await began.wait()
    await _add(DenyRule(org_id=1, host="late"))
    second = asyncio.create_task(team_config.current(1))
    await asyncio.sleep(0.05)
    go_on.set()
    assert not _hosts(await first)
    assert _hosts(await second) == {"late"}


async def test_a_caller_that_finds_a_read_just_finished_starts_its_own(team, monkeypatch):
    """The read is done and its callback has not run yet: waiting on it again would never yield."""
    class Building(dict):
        asked = 0

        def get(self, *key):
            self.asked += 1
            assert self.asked < 20, "asks for the finished read for ever"
            return super().get(*key)

    monkeypatch.setattr(team_config, "_building", Building())
    build, late = team_config._build, []

    async def built(org_id):
        snapshot = await build(org_id)
        if not late:
            await _add(DenyRule(org_id=1, host="late"))
            async with session_maker() as db:
                version = await versions.read(db, org_id)
            late.append(asyncio.create_task(team_config._built(org_id, version)))
        return snapshot

    monkeypatch.setattr(team_config, "_build", built)
    await team_config.current(1)
    assert [rule.host for rule in (await late[0]).deny_rules] == ["late"]


async def test_concurrent_misses_share_one_read_and_a_cancelled_one_harms_nobody(team, monkeypatch):
    build, builds = team_config._build, []

    async def counted(org_id):
        builds.append(org_id)
        await asyncio.sleep(0.02)
        return await build(org_id)

    monkeypatch.setattr(team_config, "_build", counted)
    asking = [asyncio.create_task(team_config.current(1)) for _ in range(8)]
    while not builds:
        await asyncio.sleep(0)
    asking[0].cancel()
    answers = await asyncio.gather(*asking, return_exceptions=True)
    assert isinstance(answers[0], asyncio.CancelledError) and all(a.tools == () for a in answers[1:])
    assert builds == [1]


async def test_under_a_storm_of_changes_no_call_that_began_after_a_commit_misses_it(team):
    committed = [0]

    async def write():
        for n in range(1, 41):
            await _add(DenyRule(org_id=1, host=str(n)))
            committed[0] = n

    async def read():
        while committed[0] < 40:
            seen_before = committed[0]
            hosts = _hosts(await team_config.current(1))
            assert len(hosts) >= seen_before
            await asyncio.sleep(0)

    await asyncio.gather(write(), *(read() for _ in range(6)))
    assert len(_hosts(await team_config.current(1))) == 40


async def test_after_a_slow_request_body_the_rules_are_those_of_now(team, clock):
    config = await team_config.current(1)
    await _add(DenyRule(org_id=1, host="meanwhile"))
    await config.recheck()
    assert not _hosts(config), "read a moment ago"
    clock[0] += team_config.RECHECK_S * 2
    await config.recheck()
    assert _hosts(config) == {"meanwhile"}


async def test_a_change_by_a_build_that_moves_no_version_is_seen_within_a_minute(team, clock):
    """Side by side with an older process, or SQL sent by hand: the reason the setting stays off
    until every process moves the version."""
    await team_config.current(1)
    async with infra_db._engine.begin() as connection:
        await connection.execute(text("INSERT INTO denyrule (org_id, host, path_prefix, method, verdict, note, "
                                      "created_by, created_at) VALUES (1, 'old', '', '', 'deny', '', '', CURRENT_TIMESTAMP)"))
    assert not _hosts(await team_config.current(1))
    clock[0] += team_config.KEEP_S
    assert _hosts(await team_config.current(1)) == {"old"}


async def test_a_change_that_names_no_team_reaches_every_team(team):
    await seed_teams(2)
    before = [(await team_config.current(org_id)).snapshot for org_id in (1, 2)]
    async with session_maker() as db:
        await db.execute(text(versions.MOVE_EVERY_TEAM))
        await db.commit()
    after = [(await team_config.current(org_id)).snapshot for org_id in (1, 2)]
    assert all(new is not old for new, old in zip(after, before))


async def test_a_deleted_team_s_version_never_starts_again(team):
    from treg.domain.governance import teams
    from treg.models import Org
    await _add(DenyRule(org_id=1, host="h"))
    old = (await team_config.current(1)).snapshot.version
    async with session_maker() as db:
        await teams.cascade_delete_org(await db.get(Org, 1), db)
        await db.commit()
    config = await team_config.current(1)
    assert config.snapshot.version[0] > old[0] and not _hosts(config)


# --- bounds ---------------------------------------------------------------------------------------

async def test_a_team_too_large_to_keep_reads_as_before_and_is_tried_again(team, clock, monkeypatch):
    monkeypatch.setattr(team_config, "MAX_TEAM_BYTES", 1_500)
    await _add(DenyRule(org_id=1, host="a"), DenyRule(org_id=1, host="b"))
    assert _hosts(await team_config.current(1)) == {"a", "b"}, "the read that found out serves its call"
    with statements_seen() as sent:
        assert await team_config.current(1) is None
    assert not sent and not team_config._kept
    async with session_maker() as db:
        await db.execute(delete(DenyRule).where(DenyRule.org_id == 1))
        await db.commit()
    clock[0] += team_config.KEEP_S
    assert await team_config.current(1) is not None and 1 in team_config._kept


async def test_the_memory_is_bounded_in_teams_and_in_bytes(team, monkeypatch):
    await seed_teams(2, 3, 4)
    await _add(*(DenyRule(org_id=org_id, host="h") for org_id in (1, 2, 3, 4)))
    monkeypatch.setattr(team_config, "MAX_TEAMS", 3)
    for org_id in (1, 2, 3, 1, 4):
        await team_config.current(org_id)
    assert list(team_config._kept) == [3, 1, 4], "the longest unused goes first"
    monkeypatch.setattr(team_config, "MAX_BYTES", 2_500)
    await team_config.current(2)
    assert list(team_config._kept) == [4, 2]
    assert team_config._kept_bytes == sum(s.bytes for s in team_config._kept.values())


async def test_it_holds_one_connection_at_a_time_and_none_after(team, connections_held_here):
    most = [0]

    def seen(*_):
        most[0] = max(most[0], connections_held_here())

    event.listen(infra_db._engine.sync_engine, "after_cursor_execute", seen)
    try:
        await team_config.current(1)
        await team_config.current(1)
    finally:
        event.remove(infra_db._engine.sync_engine, "after_cursor_execute", seen)
    assert most[0] == 1 and connections_held_here() == 0
