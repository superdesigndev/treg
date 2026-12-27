"""One hold's `settle` or `release` as one PostgreSQL statement that is its own transaction.

The same rows as `_settle_claimed` and `_release_claimed`, in the same lock order: the hold, the
team's credit blocks by primary key, the team's row, then everything only this call writes. No
lock is held while this process gets back to the connection, and a close is either committed whole
or did not happen.

The steps of one statement run in the order their data needs, not in the order they are written,
so the order is forced by what each step reads: `locked` reads the claimed hold, `calc` reads what
`draw` took, `moved` waits for `balance`, and the last writes read `moved`.
"""

from __future__ import annotations

import json
from functools import lru_cache
from typing import NamedTuple

from sqlalchemy import BigInteger, Date, DateTime, String, bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from ...config import get_settings
from ...infra import empty_balance
from ...infra.money_session import LOCK_WAIT_IN_ONE_STATEMENT
from ...infra.money_trace import mark_money, money_stage

# `lock_timeout` is read at each wait, so set here it bounds the waits of the statement it is set
# in, and ends with it. `statement_timeout` is read once, before the statement starts.
_CLAIM = """
WITH bound AS MATERIALIZED (
  SELECT set_config('lock_timeout', :lock_wait, true) AS lock_wait
), claimed AS (
  DELETE FROM hold
   WHERE id = :call_id AND allowance IS FALSE {only}
     AND (SELECT lock_wait FROM bound) IS NOT NULL
  RETURNING amount_micro, org_id, endpoint_id, created_at
)"""

# `calc` gives `back` (to the balance) and `spent_delta` (to the day's counter), as
# `_add_balance` takes them.
_BALANCE = """, balance AS (
  UPDATE org o SET
         balance_micro = o.balance_micro + c.back,
         spent_today_micro = CASE WHEN c.spent_delta = 0 THEN o.spent_today_micro
                                  WHEN o.spent_today_day = :today THEN o.spent_today_micro + c.spent_delta
                                  ELSE c.spent_delta END,
         spent_today_day = CASE WHEN c.spent_delta = 0 THEN o.spent_today_day ELSE :today END
    FROM calc c
   WHERE o.id = c.org_id AND (c.back <> 0 OR c.spent_delta <> 0)
  RETURNING o.id
), moved AS MATERIALIZED (
  SELECT c.* FROM calc c WHERE (SELECT count(*) FROM balance) >= 0
)"""

# PostgreSQL joins an UPDATE to the row its snapshot shows, then rechecks the newest version of a
# row another transaction changed meanwhile. `locked` waited for and read that newest version, so
# `draw` writes what it computed from it.
_SETTLE = _CLAIM.format(only="AND purchased_only IS FALSE") + """, want AS (
  SELECT c.*, COALESCE(:settled, c.amount_micro) AS settled FROM claimed c
), locked AS (
  SELECT b.id, b.kind, b.remaining_micro, b.created_at
    FROM creditblock b
   WHERE b.org_id = (SELECT org_id FROM want WHERE settled > 0) AND b.remaining_micro > 0
   ORDER BY b.id
     FOR UPDATE
), ranked AS (
  SELECT l.id, l.remaining_micro,
         COALESCE(SUM(l.remaining_micro) OVER (
           ORDER BY CASE l.kind {kind_order} ELSE 99 END, l.created_at, l.id COLLATE "C"
           ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING), 0) AS before
    FROM locked l
), draw AS (
  UPDATE creditblock b SET remaining_micro = r.remaining_micro - LEAST(r.remaining_micro, w.settled - r.before)
    FROM ranked r, want w
   WHERE b.id = r.id AND w.settled > r.before
  RETURNING LEAST(r.remaining_micro, w.settled - r.before) AS took
), calc AS MATERIALIZED (
  SELECT w.*, d.consumed, w.amount_micro - d.consumed AS back,
         d.consumed - CASE WHEN w.created_at >= :day_start THEN w.amount_micro ELSE 0 END
           AS spent_delta
    FROM want w, (SELECT CAST(COALESCE(SUM(took), 0) AS bigint) AS consumed FROM draw) d
)""" + _BALANCE + """, entry AS (
  INSERT INTO ledgerentry (id, org_id, kind, amount_micro, call_id, endpoint_id, meta, created_at)
  SELECT :entry_id, m.org_id, 'settle', -m.consumed, :call_id, m.endpoint_id,
         CAST(format(:meta, m.amount_micro, m.settled, m.consumed, m.back,
                     m.settled - m.consumed) AS json), :now
    FROM moved m
), tags AS (
  UPDATE tagspend t SET amount_micro = m.consumed, settled = TRUE, created_at = :now
    FROM moved m WHERE t.hold_id = :call_id
), member AS (
  UPDATE memberspend s SET amount_micro = m.consumed, settled = TRUE, created_at = :now
    FROM moved m WHERE s.hold_id = :call_id
){also}
SELECT org_id, consumed AS amount, back FROM moved
"""

_RELEASE = _CLAIM.format(only="") + """, calc AS MATERIALIZED (
  SELECT c.*, c.amount_micro AS back,
         CASE WHEN c.created_at >= :day_start THEN -c.amount_micro ELSE 0 END AS spent_delta
    FROM claimed c
)""" + _BALANCE + """, entry AS (
  INSERT INTO ledgerentry (id, org_id, kind, amount_micro, call_id, endpoint_id, meta, created_at)
  SELECT :entry_id, m.org_id, 'release', m.amount_micro, :call_id, m.endpoint_id,
         CAST(:meta AS json), :now
    FROM moved m
), tags AS (
  DELETE FROM tagspend t USING moved m WHERE t.hold_id = :call_id
), member AS (
  DELETE FROM memberspend s USING moved m WHERE s.hold_id = :call_id
)
SELECT org_id, amount_micro AS amount, back FROM moved
"""

_TYPES = {"lock_wait": String, "call_id": String, "settled": BigInteger, "day_start": DateTime,
          "today": Date, "now": DateTime, "entry_id": String, "meta": String}


class AlsoWrite(NamedTuple):
    """One more write of the settle statement, owned by the module that owns its table: an
    `INSERT ... SELECT ... FROM moved` (one row when the hold was claimed, none otherwise), with
    its parameters and their SQLAlchemy types. It runs after the team's row is written."""

    sql: str
    params: dict
    types: dict


class ClosedAlone(NamedTuple):
    """`amount_micro`: what `settle` or `release` returns for this close."""

    org_id: int
    amount_micro: int


class _Computed(NamedTuple):
    """A `meta` value only the statement knows: `format`'s argument number."""

    position: int


@lru_cache(maxsize=8)
def _statement(sql: str, also: str, extra_types: tuple):
    from . import _KIND_ORDER

    if also:
        also = f", also AS (\n{also}\n)"
    kinds = " ".join(f"WHEN '{kind}' THEN {rank}" for kind, rank in _KIND_ORDER.items())
    sql = sql.replace("{also}", also).replace("{kind_order}", kinds)
    types = {**_TYPES, **dict(extra_types)}
    return text(sql).bindparams(*(
        bindparam(name, type_=kind) for name, kind in types.items() if f":{name}" in sql))


def _format_string(meta: dict) -> str:
    """`json.dumps(meta)` as a `format` string: the same text once the computed values are in."""
    parts = []
    for key, value in meta.items():
        shown = (f"%{value.position}$s" if isinstance(value, _Computed)
                 else json.dumps(value).replace("%", "%%"))
        parts.append(f"{json.dumps(key).replace('%', '%%')}: {shown}")
    return "{" + ", ".join(parts) + "}"


async def close_hold_alone(db: AsyncSession, closing, *, also: AlsoWrite | None = None
                           ) -> ClosedAlone | None:
    """Settle or release one hold (`HoldClose`) in one statement. `db` must be a
    `money_session(..., autocommit=True)`: the server has committed the close when this returns,
    and the caller's `commit` sends nothing and runs what waits for a commit.

    None: nothing was claimed and nothing was written. The hold is gone, or it is marked
    `purchased_only`, or it is a team's allowance; the caller then runs the ordinary close, which
    decides."""
    from . import _day_start, _id, _now, with_margin

    now = _now()
    params = {"lock_wait": LOCK_WAIT_IN_ONE_STATEMENT, "call_id": closing.call_id,
              "day_start": _day_start(), "today": now.date(), "entry_id": _id(), "now": now}
    actual = closing.actual_micro
    if closing.settle:
        mark_money(db, "settle", call_id=closing.call_id)
        params["settled"] = None if actual is None else max(0, with_margin(int(actual)))
        params["meta"] = _format_string({
            **(closing.meta or {}),
            "reserved_micro": _Computed(1), "observed_micro": None if actual is None else int(actual),
            "settled_micro": _Computed(2), "consumed_micro": _Computed(3),
            "refunded_micro": _Computed(4), "margin": get_settings().platform_margin,
            "block_shortfall_micro": _Computed(5)})
    else:
        mark_money(db, "release", call_id=closing.call_id)
        params["meta"] = json.dumps({**(closing.meta or {}), "reason": closing.reason})
    if also is not None and closing.settle:
        statement = _statement(_SETTLE, also.sql, tuple(sorted(also.types.items())))
        params.update(also.params)
    else:
        statement = _statement(_SETTLE if closing.settle else _RELEASE, "", ())
    with money_stage(db, "close_in_one_statement"):
        row = (await db.execute(statement, params)).one_or_none()
    if row is None:
        return None
    mark_money(db, org_id=row.org_id)
    if row.back > 0:
        empty_balance.credited(db, row.org_id)
    return ClosedAlone(int(row.org_id), int(row.amount))
