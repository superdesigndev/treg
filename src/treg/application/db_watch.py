"""Statements that have been running on the database for too long, for the scheduled watch.

PostgreSQL logs a slow statement only when it ends, so the log cannot show one still running.
"""

from __future__ import annotations

from sqlalchemy import text

from ..infra.db import session_maker

_RUNNING = text(
    "SELECT pid, EXTRACT(EPOCH FROM clock_timestamp() - query_start)::float8 AS seconds, "
    "left(regexp_replace(query, '\\s+', ' ', 'g'), 200) AS query "
    "FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid() "
    "AND backend_type = 'client backend' AND state = 'active' "
    "AND query_start < clock_timestamp() - make_interval(secs => CAST(:min_seconds AS float8)) "
    "ORDER BY query_start LIMIT 5")


async def long_queries(min_seconds: float, session_factory=session_maker) -> list[dict]:
    """The longest-running client statements, oldest first. Empty on SQLite, which has no activity view."""
    async with session_factory() as db:
        if db.get_bind().dialect.name != "postgresql":
            return []
        rows = (await db.execute(_RUNNING, {"min_seconds": min_seconds})).all()
        await db.commit()
    return [{"pid": r.pid, "seconds": round(r.seconds), "query": r.query} for r in rows]
