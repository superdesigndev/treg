"""Which teams a call gateway runs, and the version of what gateways are told: the only writer of `GatewayTeam`,
`GatewayExport` and `Org.on_gateway` (docs/context/architecture/gateway.md).

Functions here never commit; the application use case that opened the session does.
"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import AsyncTaskRecord, CallCharge, GatewayExport, GatewayTeam, Hold, LedgerEntry, Org
from ..timeutil import utcnow_naive

# A process may still know the team as it was before the move began: callers are remembered for a minute
# (`application/callers.py`), and a call that it let in then takes its hold soon after.
SETTLE = timedelta(minutes=5)
_CREDIT = ("grant", "topup")
# An entry is stamped before it commits, by less than this.
_LATE_COMMIT = timedelta(days=1)


class MoveError(ValueError):
    """A move that cannot be made now, with the reason."""


async def team(db: AsyncSession, org_id: int) -> GatewayTeam | None:
    return await db.get(GatewayTeam, org_id)


async def teams(db: AsyncSession) -> list[GatewayTeam]:
    return list((await db.scalars(select(GatewayTeam).order_by(GatewayTeam.org_id))).all())


async def begin(db: AsyncSession, org_id: int) -> GatewayTeam:
    """Stop the team's calls here. Its balance stays until `finish`."""
    org = await _locked(db, org_id)
    if await team(db, org_id) is not None:
        raise MoveError("the team is on the gateway already")
    if org.demo:
        raise MoveError("a demo team cannot move")
    org.on_gateway = True
    row = GatewayTeam(org_id=org_id, account=str(uuid.uuid4()))
    db.add(row)
    return row


async def cancel(db: AsyncSession, org_id: int) -> None:
    """Let the team's calls run here again, as long as the gateway has none of its balance."""
    org = await _locked(db, org_id)
    row = await team(db, org_id)
    if row is None:
        raise MoveError("the team is not on the gateway")
    if row.moved_at is not None:
        raise MoveError("the gateway has the team's balance")
    org.on_gateway = False
    await db.delete(row)


async def finish(db: AsyncSession, org_id: int) -> GatewayTeam:
    """Hand the balance over, once no call here can still change it."""
    org = await _locked(db, org_id)  # every change of the balance waits for this
    row = await team(db, org_id)
    if row is None or row.moved_at is not None:
        raise MoveError("no move of this team is under way")
    now = utcnow_naive()
    if now < row.started_at + SETTLE:
        raise MoveError(f"wait until {row.started_at + SETTLE:%H:%M:%S} UTC: calls let in before may still run")
    if open_money := await _unsettled(db, org_id):
        raise MoveError(f"the team still has {open_money}: try again when that has settled")
    if org.balance_micro < 0:
        raise MoveError("the team's balance is below zero")
    row.opening_micro, row.moved_at = org.balance_micro, now
    row.counted = [entry.id for entry in await _credit(db, row)]
    return row


async def grants(db: AsyncSession, row: GatewayTeam) -> list[tuple[str, int, str]]:
    """What the gateway may spend for the team, as (id, micro-USD, note): the balance handed over and all credit
    since."""
    if row.moved_at is None:
        return []
    found = [(str(uuid.uuid5(uuid.UUID(row.account), "opening")), row.opening_micro, "opening balance")]
    counted = set(row.counted)
    found += [(str(uuid.UUID(entry.id)), entry.amount_micro, entry.kind)
              for entry in await _credit(db, row) if entry.id not in counted]
    return [grant for grant in found if grant[1] > 0]


async def locked_version(db: AsyncSession) -> GatewayExport:
    """The export's row, locked: what is read after this is newer than what any earlier version was made of."""
    row = await db.get(GatewayExport, 1, with_for_update=True)
    if row is None:
        row = GatewayExport(id=1)
        db.add(row)
        await db.flush()
    return row


def note_routing(row: GatewayExport, rules: list[dict] | None, companies: str | None) -> dict:
    """How routed tools order providers. What could not be read just now (None) stays as it was."""
    if rules is not None:
        row.rules = json.dumps(rules, sort_keys=True)
    if companies is not None:
        row.companies = companies
    return {"rules": json.loads(row.rules), "companies": row.companies}


async def note_unopened(db: AsyncSession, version: int, unopened: list[list[str]]) -> None:
    row = await locked_version(db)
    if row.version == version:
        row.unopened = unopened


async def start_new_version(db: AsyncSession) -> None:
    """Have the next request raise the version, although what is stored did not change."""
    row = await locked_version(db)
    row.digest, row.unopened = "", []


def note_content(row: GatewayExport, digest: str) -> int:
    if row.digest != digest:
        row.version, row.digest, row.unopened = row.version + 1, digest, []
    return row.version


async def _locked(db: AsyncSession, org_id: int) -> Org:
    # An UPDATE takes the lock on SQLite too, where FOR UPDATE does nothing.
    await db.execute(update(Org).where(Org.id == org_id).values(on_gateway=Org.on_gateway))
    org = await db.get(Org, org_id, populate_existing=True)
    if org is None:
        raise MoveError("there is no such team")
    return org


async def _unsettled(db: AsyncSession, org_id: int) -> str:
    waiting = {
        "calls that are not settled": select(Hold.id).where(Hold.org_id == org_id),
        "charges that are not applied": select(CallCharge.call_id).where(CallCharge.org_id == org_id),
        "jobs that are not finished": select(AsyncTaskRecord.call_id).where(
            AsyncTaskRecord.org_id == org_id, AsyncTaskRecord.status == "pending"),
    }
    return " and ".join([what for what, query in waiting.items() if await db.scalar(query.limit(1)) is not None])


async def _credit(db: AsyncSession, row: GatewayTeam) -> list[LedgerEntry]:
    return list((await db.scalars(select(LedgerEntry).where(
        LedgerEntry.org_id == row.org_id, LedgerEntry.kind.in_(_CREDIT),
        LedgerEntry.created_at >= row.started_at - _LATE_COMMIT,
    ).order_by(LedgerEntry.created_at, LedgerEntry.id))).all())
