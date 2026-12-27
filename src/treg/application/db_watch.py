"""Statements and transactions that have been open on the database for too long, for the scheduled watch.

PostgreSQL logs a slow statement only when it ends, so the log cannot show one still running. A
transaction left open between short statements never appears there at all, yet it holds back
vacuum for every table just as long.
"""

from __future__ import annotations

from sqlalchemy import text

from ..infra.db import session_maker

_CLIENTS = (
    "FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid() "
    "AND backend_type = 'client backend' ")
_QUERY = "left(regexp_replace(query, '\\s+', ' ', 'g'), 200) AS query "

_RUNNING = text(
    "SELECT pid, EXTRACT(EPOCH FROM clock_timestamp() - query_start)::float8 AS seconds, " + _QUERY
    + _CLIENTS + "AND state = 'active' "
    "AND query_start < clock_timestamp() - make_interval(secs => CAST(:min_seconds AS float8)) "
    "ORDER BY query_start LIMIT 5")

_OPEN = text(
    "SELECT pid, state, EXTRACT(EPOCH FROM clock_timestamp() - xact_start)::float8 AS seconds, "
    + _QUERY + _CLIENTS
    + "AND xact_start < clock_timestamp() - make_interval(secs => CAST(:min_seconds AS float8)) "
    "ORDER BY xact_start LIMIT 5")


async def watch(min_seconds: float, session_factory=session_maker) -> dict:
    """The longest-running client statements and the oldest open client transactions, oldest first.
    Nothing on SQLite, which has no activity view."""
    statements, transactions = [], []
    async with session_factory() as db:
        if db.get_bind().dialect.name == "postgresql":
            statements = (await db.execute(_RUNNING, {"min_seconds": min_seconds})).all()
            transactions = (await db.execute(_OPEN, {"min_seconds": min_seconds})).all()
        await db.commit()
    return {
        "longest_s": round(statements[0].seconds) if statements else 0,
        "long_queries": [{"pid": r.pid, "seconds": round(r.seconds), "query": r.query}
                         for r in statements],
        "oldest_xact_s": round(transactions[0].seconds) if transactions else 0,
        "long_transactions": [{"pid": r.pid, "seconds": round(r.seconds), "state": r.state,
                               "query": r.query} for r in transactions],
    }
