"""When a counter kept as (count, UTC day) on one row already belongs to a newer day."""

from __future__ import annotations

from datetime import date

from sqlalchemy import Date, and_
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.functions import FunctionElement


class _LatestDay(FunctionElement):
    """The latest day a correct server can have stamped by now: the database's own UTC day, one
    minute ahead."""

    type = Date()
    inherit_cache = True


@compiles(_LatestDay)
def _postgresql(_element, _compiler, **_kw) -> str:
    # now() is fixed when the transaction begins, before the wait for the row; clock_timestamp()
    # is read when the row is written.
    return "CAST((clock_timestamp() AT TIME ZONE 'UTC') + interval '1 minute' AS date)"


@compiles(_LatestDay, "sqlite")
def _sqlite(_element, _compiler, **_kw) -> str:
    return "date('now', '+1 minute')"


def newer_day(stored, day: date):
    """Whether the `stored` day column is past `day`, the day of a statement that may have waited
    for the row over midnight. Such a statement leaves the counter alone.

    A stored day the database has not reached came from a server whose clock is ahead. It does not
    count as newer, so the next movement replaces it; kept, it would switch the limit off until
    that date.
    """
    return and_(stored > day, stored <= _LatestDay())
