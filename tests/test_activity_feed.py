"""The dashboard's Activity feed: calls, server runs and local runs merged newest first, paged by
one cursor with no gap and no repeat, even where rows of different sources share a timestamp."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import event, insert

from treg.infra.db import _engine, session_maker
from treg.models import CallRecord, Org, RunRecord
from treg.routers import activity
from test_tag_billing import _mint_agent, _org_id

T = datetime(2026, 9, 30, 12)


def _call(org: int, at: int, kind: str = "http", **extra) -> CallRecord:
    return CallRecord(**{"org_id": org, "user_email": "a@example.com", "tool_name": "serp",
                         "method": "GET", "path": "/search", "status_code": 200, "kind": kind,
                         "created_at": T + timedelta(seconds=at), **extra})


async def _seed(org: int, other: int) -> None:
    async with session_maker() as db:
        db.add_all([
            _call(org, 4),
            # One timestamp shared by every source, and by two calls.
            _call(org, 3), _call(org, 3),
            _call(org, 3, kind="local_run", method="GRANT", path="gh pr list"),
            RunRecord(org_id=org, user_email="a@example.com", bundle_name="sh", argv=["x"],
                      exit_code=0, duration_ms=5, created_at=T + timedelta(seconds=3)),
            _call(org, 2, tags={"customer": "a"}),
            # Not a row of this feed: owned polling, another team's call.
            _call(org, 1, kind="async_poll"),
            _call(other, 5),
        ])
        await db.commit()


def _keys(rows: list[dict]) -> list[tuple]:
    return [(r["source"], r.get("where"), r["id"], r["created_at"]) for r in rows]


async def test_the_feed_pages_every_source_with_one_cursor(clients):
    org = await _org_id(clients)
    async with session_maker() as db:
        other = Org(name="Elsewhere", slug="elsewhere")
        db.add(other)
        await db.commit()
        other_id = other.id
    await _seed(org, other_id)
    whole = (await clients.get("/activity")).json()
    assert whole["next"] is None
    assert [(s, w) for s, w, _, _ in _keys(whole["rows"])] == [
        ("call", None), ("call", None), ("call", None), ("run", "local"), ("run", "server"), ("call", None)]
    assert [r["created_at"] for r in whole["rows"]] == sorted((r["created_at"] for r in whole["rows"]), reverse=True)

    paged, before = [], None
    while True:
        page = (await clients.get("/activity", params={"limit": 1, **({"before": before} if before else {})})).json()
        paged += page["rows"]
        before = page["next"]
        if before is None:
            break
    assert _keys(paged) == _keys(whole["rows"])


async def test_a_pinned_agent_pages_only_its_own_rows(clients):
    org = await _org_id(clients)
    await _seed(org, org)
    token = await _mint_agent(clients, org, "a", role="viewer", pinned_tags={"customer": "a"})
    rows = (await clients.get("/activity", headers={"X-Treg-Token": token})).json()["rows"]
    assert [r["tags"] for r in rows] == [{"customer": "a"}]


async def _pages(clients, **params) -> list[dict]:
    rows, before = [], None
    while True:
        page = (await clients.get("/activity", params={**params, **({"before": before} if before else {})})).json()
        rows += page["rows"]
        before = page["next"]
        if before is None:
            return rows


async def test_one_keys_feed_is_paged_by_time_whatever_order_its_rows_landed_in(clients):
    org = await _org_id(clients)
    late = 200
    # In id order: a call that landed before 200 older ones, then calls sharing one timestamp.
    times = [late + 50, *range(late), 900, 900, 900]
    async with session_maker() as db:
        for at in times:
            db.add(_call(org, at, api_key_id=7))
            await db.flush()
        db.add_all([_call(org, 901, api_key_id=8), _call(org, 900, api_key_id=7, kind="async_poll"),
                    _call(org, 900, api_key_id=7, kind="local_run", method="GRANT", path="gh pr list"),
                    RunRecord(org_id=org, user_email="a@example.com", bundle_name="sh", argv=["x"], exit_code=0,
                              duration_ms=5, api_key_id=7, created_at=T + timedelta(seconds=900))])
        await db.commit()
    rows = await _pages(clients, limit=3, api_key_id=7)
    assert [(datetime.fromisoformat(r["created_at"]) - T).seconds for r in rows] == sorted([*times, 900, 900], reverse=True)
    assert len(set(_keys(rows))) == len(rows)


async def test_one_keys_calls_are_never_sorted_from_its_whole_history(clients):
    """The planner's guess for a busy key can be a handful of rows, which makes sorting all of them
    look cheap; the read must walk the key's index and stop."""
    org = await _org_id(clients)
    async with session_maker() as db:
        await db.execute(insert(CallRecord), [
            _call(org, at, api_key_id=7 if at % 3 else 8).model_dump(exclude={"id"}) for at in range(3000)])
        await db.commit()
    ran: list[tuple] = []

    def record(conn, cursor, statement, parameters, *_):
        ran.append((statement, parameters))

    event.listen(_engine.sync_engine, "before_cursor_execute", record)
    try:
        assert len((await clients.get("/activity", params={"limit": 2, "api_key_id": 7})).json()["rows"]) == 2
    finally:
        event.remove(_engine.sync_engine, "before_cursor_execute", record)
    (calls, parameters), = [(s, p) for s, p in ran if "FROM callrecord" in s and "NOT IN" in s]
    assert "ORDER BY callrecord.id DESC" in calls and "LIMIT" in calls
    assert 2 + 1 + activity._LATE_ROWS in tuple(parameters)
    if _engine.dialect.name == "postgresql":
        assert ran[ran.index((calls, parameters)) - 1][0] == "SET LOCAL enable_sort = off"
        async with _engine.connect() as c:
            await c.exec_driver_sql("ANALYZE callrecord")
            await c.exec_driver_sql("SET LOCAL enable_sort = off")
            plan = "\n".join(r[0] for r in await c.exec_driver_sql("EXPLAIN " + calls, parameters))
        assert "Sort" not in plan and "Backward" in plan, plan


async def test_a_cursor_the_feed_did_not_return_is_refused(clients):
    for before in ["nonsense", "2026-09-30T12:00:00~x~1", "2026-09-30T12:00:00+00:00~c~1", "2026-09-30T12:00:00~c~z"]:
        r = await clients.get("/activity", params={"before": before})
        assert r.status_code == 400, before


async def test_activity_labels_a_former_catalog_id_but_not_a_team_tool_with_that_name(clients):
    org = await _org_id(clients)
    former = "branddev.web.scrape"
    async with session_maker() as db:
        db.add_all([_call(org, 2, tool_name=former, endpoint_id=former, provider="branddev"),
                    _call(org, 1, tool_name=former)])
        await db.commit()
    catalog, own = (await clients.get("/activity")).json()["rows"]
    assert catalog["endpoint_id"] == former
    assert catalog["catalog_tool"] == {"id": "contextdev.web.scrape", "provider": "Context",
                                       "name": "Scrape a web page", "logo": "branddev"}
    assert "catalog_tool" not in own and own["tool_name"] == former
