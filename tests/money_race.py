"""Every writer of a team's money at once, on a real PostgreSQL, and what must hold after it.

Not a test file: `test_money_one_statement_race_postgres.py` runs it in one process, and it can be
run by several processes on the same teams at once (`race` and `verdict` share only the database).
"""

from __future__ import annotations

import asyncio
import random
from collections import Counter
from datetime import timedelta

from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError

from treg.application.call import allowance as allowance_runtime
from treg.application.call import settle as call_settle
from treg.application.call.resolve import MarketplaceCall
from treg.application.call.settle import DeferredSettle, close_deferred
from treg.domain import money as ledger
from treg.domain.governance import teams
from treg.domain.money import allowance
from treg.infra.db import session_maker
from treg.infra.money_session import money_session
from treg.models import Hold, LedgerEntry, Org

ENDPOINT = "provider.operation"
PRICE = 1_000


async def open_team(slug: str, amounts: tuple[int, ...]) -> int:
    async with session_maker() as db:
        org = Org(name=slug, slug=slug)
        db.add(org)
        await db.flush()
        for index, amount in enumerate(amounts):
            await ledger.grant(db, org.id, amount_micro=amount, once=False,
                               kind="purchased" if index % 2 else "promotional")
        await db.commit()
        return org.id


async def _reserve(org_id: int, call_id: str, rng: random.Random) -> bool:
    async with money_session(session_maker()) as db:
        try:
            await ledger.reserve(
                db, org_id, ENDPOINT, PRICE, call_id=call_id, member_id=rng.choice((None, 5)),
                tags=rng.choice(({}, {"customer": f"c{rng.randrange(4)}"})),
                purchased_only=rng.random() < .03)
            return True
        except ledger.InsufficientBalance:
            return False


def _mk(org_id: int, call_id: str) -> MarketplaceCall:
    return MarketplaceCall(
        tool=None, upstream="https://provider.test/x", consumed=set(), endpoint_id=ENDPOINT,
        provider="provider", tier="platform", cost_type="per_call", estimate_micro=PRICE,
        call_id=call_id, payer_org_id=org_id, reserved_micro=PRICE,
        cost_terms={"provider": "provider", "method": "GET"})


async def _close(org_id: int, call_id: str, rng: random.Random) -> None:
    """End one call as the application does; sometimes twice at once, sometimes cut off."""
    use = (org_id, f"q{rng.randrange(6)}") if rng.random() < .4 else None
    cost = rng.choice((None, 0, 250, 999, PRICE, PRICE + 700))
    how = rng.random()

    def settle():
        return call_settle._platform_settle(
            _mk(org_id, call_id), 200, observed_override=cost, archive_use=use)

    def release():
        return call_settle._platform_settle(_mk(org_id, call_id), None, reason="call_failed_502")

    def deferred(charge=True):
        return close_deferred([DeferredSettle(
            call_id, True, cost, use, "", {"provider": "provider"}, payer_org_id=org_id,
            reserved_micro=PRICE)], charge=charge)

    if how < .45:
        await settle()
    elif how < .6:
        await release()
    elif how < .7:
        await deferred(rng.random() < .8)
    elif how < .85:
        await asyncio.gather(*rng.sample([settle(), release(), deferred()], 3))
    elif how < .95:
        cut = asyncio.create_task(settle())
        await asyncio.sleep(rng.random() * .01)
        cut.cancel()
        await asyncio.gather(cut, return_exceptions=True)
        await call_settle._finish_cancelled_call(None, _mk(org_id, call_id), call_id)
    # else: the process died here, and the reaper closes it


async def _pay_maker(call_id: str, maker: int) -> None:
    async with money_session(session_maker()) as db:
        await ledger.settle_to_in_transaction(db, call_id, maker, actual_micro=600)
        await db.commit()


async def race(orgs: list[int], *, name: str, seed: int, workers: int, loops: int,
               processes: int = 1, delete: bool = False) -> Counter:
    """`workers` callers beside the jobs that write the same rows. `orgs[0]` is the busy team, and
    with `delete` the last one is deleted halfway: the walk of a deletion takes a team's rows in an
    order of its own, so it can deadlock with any close, which is then tried again. Each job runs
    `processes` times less often, so several processes together run it as often as one."""
    seen: Counter = Counter()
    done = asyncio.Event()
    doomed = orgs[-1]

    async def quietly(what: str, work) -> None:
        try:
            await work
            seen[what] += 1
        except DBAPIError as exc:
            # What the callers of these functions retry or log; the verdict reads the rows.
            seen[f"error {what} {getattr(exc.orig, 'sqlstate', None)}"] += 1

    async def caller(number: int) -> None:
        rng = random.Random(f"{seed}/{number}")
        for loop in range(loops):
            org_id = orgs[0] if rng.random() < .7 else rng.choice(orgs)
            ids = [f"{name}-{number}-{loop}-{part}" for part in range(3 if rng.random() < .1 else 1)]
            held = []
            for call_id in ids:
                try:
                    if await _reserve(org_id, call_id, rng):
                        held.append(call_id)
                except DBAPIError as exc:
                    seen[f"error reserve {getattr(exc.orig, 'sqlstate', None)}"] += 1
            seen["reserved"] += len(held)
            seen["refused"] += len(ids) - len(held)
            await asyncio.sleep(rng.random() * .004)
            if len(held) > 1:
                await close_deferred([DeferredSettle(
                    call_id, rng.random() < .7, rng.choice((None, 300, 1_400)), None, "miss", {},
                    payer_org_id=org_id, reserved_micro=PRICE) for call_id in held], charge=True)
            elif held and rng.random() < .05:
                await quietly("maker paid", _pay_maker(held[0], orgs[1]))
            elif held:
                await _close(org_id, held[0], rng)

    async def every(pause: float, what: str, job) -> None:
        rng, turn = random.Random(f"{seed}/{what}"), 0
        while not done.is_set():
            turn += 1
            await quietly(what, job(rng, turn))
            await asyncio.sleep(pause * processes)

    async def reap(_rng, _turn) -> None:
        # As if a call lived two seconds: the ones still running then are closed by whoever is first.
        async with money_session(session_maker()) as db:
            await db.execute(update(Hold).where(Hold.id.in_(select(Hold.id).where(
                Hold.allowance.is_(False), Hold.created_at < ledger._now() - timedelta(seconds=2),
                Hold.created_at > ledger._now() - timedelta(seconds=ledger.hold_ttl_s()),
            ).with_for_update(skip_locked=True))).values(
                created_at=Hold.created_at - timedelta(seconds=ledger.hold_ttl_s())))
            await db.commit()
            await ledger.reap_stale_holds(db)

    async def fund(rng, turn) -> None:
        async with session_maker() as db:
            await ledger.topup(db, rng.choice(orgs[:-1]), rng.randint(1_000, 60_000), f"{name}-{turn}")
            await db.commit()

    async def refund(rng, _turn) -> None:
        async with session_maker() as db:
            org_id = rng.choice(orgs[:-1])
            blocks = [b for b in await ledger.blocks_of(db, org_id) if b.kind == "purchased"]
            targets = [ledger.RevokeTarget(b.id, b.amount_micro // 3) for b in blocks[-3:]]
            await db.rollback()
            await ledger.revoke_in_transaction(db, org_id, targets)
            await db.commit()

    async def queue(rng, turn) -> None:
        """Calls on the allowance: charges written, some above what they set aside."""
        org_id = rng.choice(orgs[:-1])
        async with session_maker() as db:
            opened = (await db.execute(select(Hold.created_at).where(
                Hold.id == allowance.allowance_id(org_id)))).scalar_one_or_none()
        epoch = None if opened is None else allowance._epoch_of(opened)
        await allowance_runtime._ChargeWriter._write_team(org_id, [(allowance.Charge(
            f"{name}-charge-{turn}-{part}", org_id, ENDPOINT, rng.choice((200, 1_000, 1_500)),
            reserved_micro=PRICE, epoch=epoch, meta={}), None) for part in range(4)], False)

    async def refill(rng, turn) -> None:
        async with money_session(session_maker()) as db:
            org_id = rng.choice(orgs[:-1])
            # The team's money lease: one refill or fold of a team at a time, across processes.
            await db.execute(text("SELECT pg_advisory_xact_lock(77, :org)"), {"org": org_id})
            if turn % 5 == 0:
                await allowance.close_allowance_in_transaction(db, org_id, reason="race")
            elif turn % 5 == 1:
                await allowance.fold_charges_in_transaction(db, org_id)
            else:
                await allowance.refill_allowance_in_transaction(db, org_id, 6_000)
            await db.commit()

    async def delete_team() -> None:
        await asyncio.sleep(.8)
        for _attempt in range(5):
            try:
                async with session_maker() as db:
                    org = await db.get(Org, doomed)
                    if org is not None:
                        await teams.cascade_delete_org(org, db)
                        await db.commit()
                return
            except Exception as exc:  # noqa: BLE001 - the walk may lose to a call; it is run again
                seen[f"retried deletion {type(exc).__name__}"] += 1

    async def watch(_rng, _turn) -> None:
        async with session_maker() as db:
            wrong = (await db.execute(text(UNEQUAL))).all()
        assert not wrong, wrong

    jobs = [asyncio.create_task(every(*job)) for job in (
        (.05, "reaped", reap), (.02, "funded", fund), (.03, "refunded", refund),
        (.004, "queued", queue), (.01, "refilled", refill), (.01, "watched", watch))]
    if delete:
        jobs.append(asyncio.create_task(delete_team()))
    try:
        await asyncio.gather(*(caller(number) for number in range(workers)))
    finally:
        done.set()
        await asyncio.gather(*jobs)
    return seen


UNEQUAL = """
SELECT o.id, o.balance_micro, b.left_micro, h.held_micro, b.lowest FROM org o
  CROSS JOIN LATERAL (SELECT COALESCE(sum(remaining_micro), 0) AS left_micro,
                             COALESCE(min(remaining_micro), 0) AS lowest
                        FROM creditblock WHERE org_id = o.id) b
  CROSS JOIN LATERAL (SELECT COALESCE(sum(amount_micro), 0) AS held_micro
                        FROM hold WHERE org_id = o.id) h
 WHERE o.balance_micro <> b.left_micro - h.held_micro OR b.lowest < 0
"""


async def verdict(orgs: list[int]) -> dict:
    """Close what the race left open, then check every row the race wrote."""
    living = orgs[:-1]
    for org_id in living:
        async with money_session(session_maker()) as db:
            await allowance.close_allowance_in_transaction(db, org_id, reason="end")
            await db.commit()
    async with money_session(session_maker()) as db:
        await db.execute(update(Hold).values(created_at=Hold.created_at - timedelta(
            seconds=ledger.hold_ttl_s() + 60)))
        await db.commit()
        while await ledger.reap_stale_holds(db):
            pass
    found: dict = {}
    async with session_maker() as db:
        found["unequal"] = [tuple(row) for row in (await db.execute(text(UNEQUAL))).all()]
        found["open_holds"] = (await db.execute(select(func.count()).select_from(Hold).where(
            Hold.org_id.in_(living)))).scalar_one()
        found["not_closed_once"] = [tuple(row) for row in (await db.execute(text("""
            SELECT call_id, count(*) FILTER (WHERE kind = 'reserve'),
                   count(*) FILTER (WHERE kind IN ('settle', 'release'))
              FROM ledgerentry WHERE call_id NOT LIKE 'allowance:%' AND org_id = ANY(:living)
               AND kind IN ('reserve', 'settle', 'release')
             GROUP BY call_id
            HAVING count(*) FILTER (WHERE kind IN ('settle', 'release')) <> 1
                OR count(*) FILTER (WHERE kind = 'reserve') <> CASE WHEN call_id LIKE '%-charge-%'
                                                                    THEN 0 ELSE 1 END LIMIT 5"""),
            {"living": living})).all()]
        found["ledger_against_blocks"] = [tuple(row) for row in (await db.execute(text("""
            SELECT o.id FROM org o WHERE o.id = ANY(:living) AND
              (SELECT COALESCE(sum(amount_micro - remaining_micro), 0) FROM creditblock b WHERE b.org_id = o.id)
              <> (SELECT COALESCE(-sum(amount_micro), 0) FROM ledgerentry l
                   WHERE l.org_id = o.id AND kind IN ('settle', 'revoke'))"""),
            {"living": living})).all()]
        found["tags_against_ledger"] = (await db.execute(text("""
            SELECT count(*) FROM tagspend t LEFT JOIN ledgerentry l
                ON l.call_id = t.hold_id AND l.kind = 'settle' AND l.org_id = t.org_id
             WHERE t.org_id = ANY(:living) AND (NOT t.settled OR l.id IS NULL
                OR t.amount_micro <> -l.amount_micro OR t.created_at <> l.created_at)"""),
            {"living": living})).scalar_one()
        found["counter_against_ledger"] = [
            org_id for org_id in living
            if await ledger.spent_today(db, org_id) != await ledger.spent_today_from_ledger(db, org_id)]
        found["left_of_the_deleted_team"] = (await db.execute(select(func.count()).select_from(
            Hold).where(Hold.org_id == orgs[-1]))).scalar_one()
        settled = (await db.execute(select(func.count()).select_from(LedgerEntry).where(
            LedgerEntry.kind == "settle"))).scalar_one()
    assert settled
    return {name: value for name, value in found.items() if value}
