"""Finding a team's own provider credential: which secret counts, and how many queries it takes."""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from httpx import AsyncClient
from sqlalchemy import event
from sqlmodel import select

from treg.application.call import route as call_route
from treg.application.call.resolve import CatalogCredentials, _marketplace_secret, _own_key_providers
from treg.domain.catalog import store as catalog_store
from treg.infra import db as infra_db
from treg.infra.db import session_maker
from treg.models import EndUser, Org, Secret

EMAIL_FIND = ("treg.people.email.find", {"full_name": "Patrick Collison", "domain": "stripe.com"})
STOCK_QUOTE = ("treg.stocks.quote.live", {"symbol": "AAPL"})


@contextmanager
def _statements():
    seen: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement.lower())

    engine = infra_db._engine.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", record)


async def _add(*rows: Secret) -> list[int]:
    async with session_maker() as db:
        db.add_all(rows)
        await db.flush()
        ids = [row.id for row in rows]
        await db.commit()
    return ids


async def _org() -> Org:
    async with session_maker() as db:
        return (await db.execute(select(Org))).scalars().one()


def _secret(org_id: int, name: str, provider: str = "", **fields) -> Secret:
    return Secret(org_id=org_id, name=name, provider=provider, value="sealed", **fields)


async def _plan(org: Org, routed: tuple[str, dict], **kwargs):
    endpoint_id, identity = routed
    return await call_route.build_plan(
        catalog_store.load().by_id[endpoint_id], identity, SimpleNamespace(org_id=org.id, org=org),
        call_route.RouteOptions.from_headers(lambda key: None), **kwargs)


def _own(plan) -> set[str]:
    return {c.endpoint["provider"] for c in plan.candidates if c.tier == "credential"}


def _providers(plan) -> set[str]:
    return ({c.endpoint["provider"] for c in plan.candidates}
            | {d["endpoint_id"].split(".")[0] for d in plan.dropped})


async def test_a_plan_s_queries_do_not_grow_with_its_candidate_providers(clients: AsyncClient):
    org = await _org()
    counted = []
    for routed in (STOCK_QUOTE, EMAIL_FIND):
        with _statements() as seen:
            plan = await _plan(org, routed)
        counted.append((len(_providers(plan)), len(seen), sum("from secret" in s for s in seen)))
    (few, few_queries, few_secret), (many, many_queries, many_secret) = counted
    assert many >= few + 5, counted
    assert few_secret == many_secret == 1, counted
    assert few_queries == many_queries, counted


async def test_the_plan_s_lookup_reads_no_credential_value(clients: AsyncClient):
    org = await _org()
    with _statements() as seen:
        await _plan(org, EMAIL_FIND)
    (lookup,) = [s for s in seen if "from secret" in s]
    assert "secret.value" not in lookup


async def test_a_preloaded_plan_asks_the_database_for_no_secret(clients: AsyncClient):
    org = await _org()
    await _add(_secret(org.id, "hunter"))
    async with session_maker() as db:
        credentials = await CatalogCredentials.load(db, org.id)
    with _statements() as seen:
        plan = await _plan(org, EMAIL_FIND, credentials=credentials)
    assert not [s for s in seen if "from secret" in s]
    assert _own(plan) == {"hunter"}


async def test_a_key_added_or_removed_counts_on_the_next_plan(clients: AsyncClient):
    org = await _org()
    assert _own(await _plan(org, EMAIL_FIND)) == set()
    (secret_id,) = await _add(_secret(org.id, "hunter"))
    assert _own(await _plan(org, EMAIL_FIND)) == {"hunter"}
    async with session_maker() as db:
        await db.delete(await db.get(Secret, secret_id))
        await db.commit()
    assert _own(await _plan(org, EMAIL_FIND)) == set()


@pytest.mark.parametrize("preloaded", [False, True])
async def test_the_batch_finds_the_providers_a_single_lookup_finds(clients: AsyncClient, preloaded: bool):
    org = await _org()
    async with session_maker() as db:
        other = Org(name="other", slug="other")
        end_user = EndUser(org_id=org.id, external_id="cust_1")
        db.add_all([other, end_user])
        await db.flush()
        other_id, end_user_id = other.id, end_user.id
        await db.commit()
    await _add(
        _secret(org.id, "work key", "hunter"),
        _secret(org.id, "tomba"),
        _secret(org.id, "leadmagic", "findymail"),
        _secret(org.id, "Prospeo"),
        _secret(org.id, "icypeas", "icypeas", end_user_id=end_user_id),
        _secret(other_id, "limadata", "limadata"),
        _secret(org.id, "unrelated"),
    )
    services = {"hunter", "tomba", "leadmagic", "findymail", "prospeo", "icypeas", "limadata"}
    async with session_maker() as db:
        credentials = await CatalogCredentials.load(db, org.id) if preloaded else None
        single = {s for s in services
                  if await _marketplace_secret(s, org.id, db, credentials=credentials) is not None}
        assert await _own_key_providers(services, org.id, db, credentials=credentials) == single
        assert await _own_key_providers(set(), org.id, db, credentials=credentials) == set()
    assert single == {"hunter", "tomba", "leadmagic", "findymail"}


@pytest.mark.parametrize("preloaded", [False, True])
@pytest.mark.parametrize(("rows", "winner"), [
    ([("a", "hunter"), ("hunter", "")], 0),               # tagged beats a newer name
    ([("hunter", ""), ("a", "hunter")], 1),
    ([("hunter", "tomba"), ("a", "hunter"), ("hunter", "")], 1),
    ([("a", "hunter"), ("b", "hunter"), ("hunter", "")], 1),  # the newest tagged
    ([("hunter", ""), ("hunter", "tomba"), ("other", "")], 1),  # the newest named, whatever its tag
    ([("Hunter", ""), ("other", "tomba")], None),
    ([], None),
])
async def test_a_tagged_secret_wins_then_a_named_one_newest_first(
        clients: AsyncClient, rows: list[tuple[str, str]], winner: int | None, preloaded: bool):
    org = await _org()
    ids = [(await _add(_secret(org.id, name, provider)))[0] for name, provider in rows]
    async with session_maker() as db:
        credentials = await CatalogCredentials.load(db, org.id) if preloaded else None
        with _statements() as seen:
            found = await _marketplace_secret("hunter", org.id, db, credentials=credentials)
    assert (found.id if found else None) == (None if winner is None else ids[winner])
    assert len(seen) == (0 if preloaded else 1)
