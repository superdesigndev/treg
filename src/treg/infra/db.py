"""Async database engine, read-only startup verification, and test schema reset."""

from __future__ import annotations

import asyncio
import logging
import os
import select as os_select
import sys
import time
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import cache
from importlib import import_module

from asyncpg.exceptions import (CannotConnectNowError, ConnectionDoesNotExistError, ConnectionFailureError,
                                PostgresConnectionError, PostgresError,
                               TooManyConnectionsError)
from asyncpg.exceptions import InterfaceError as AsyncpgInterfaceError
from sqlalchemy import Engine, bindparam, event, exists, inspect, literal, select, text, union_all
from sqlalchemy.exc import DBAPIError, DisconnectionError, InterfaceError, InvalidatePoolError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.engine import make_url
from sqlalchemy.pool import AsyncAdaptedQueuePool, NullPool
from sqlalchemy.util import greenlet_spawn
from sqlmodel import SQLModel

from ..config import get_settings
from . import money_trace, team_config_version  # noqa: F401 - installs its listeners on every session

# `expire_on_commit=False` so objects stay usable after commit without a reload round-trip.
# On a real (non-SQLite) DB, add production pool hygiene: test a connection before it is handed out
# (Postgres/PgBouncer close idle ones, otherwise a post-idle request 500s) and a recycle window,
# sized against the relay's concurrency so bursts don't starve the pool and time out.
_db_url = get_settings().database_url
_read_db_url = get_settings().read_database_url
_is_sqlite = _db_url.startswith("sqlite")
_pooler_urls = {} if _is_sqlite else {
    name: url for name, url in (("api", get_settings().api_database_url),
                                ("background", get_settings().background_database_url)) if url}


# THREE PRIMARY POOLS, ONE DATABASE — a bulkhead. Each class of work can exhaust only its own slots, so
# admin pages and background writers cannot starve the API. Sizing is deliberately lopsided:
# the API is the product, the other two are not. A pool's cap is `pool_size + max_overflow`; both
# are bounded (`_OVERRIDE_FLOORS`), so overflow does not breach the bulkhead. A pool, not a
# semaphore: a semaphore bounds only the module that remembers to take one, a pool bounds every
# module routed to it.
#
# The two numbers cost different things. A pool opens connections lazily, never at startup, and
# keeps up to `pool_size` of them open after they are returned, so once a process has been that
# busy it holds them until `trim_idle_connections` sees they are not needed. Overflow
# connections close on return, so they cost only while in use, at the price of a fresh connect per
# burst. Moving capacity from `pool_size` to `max_overflow` lowers what stays open after traffic
# subsides; the peak under full load is still `pool_size + max_overflow`.
#
# `background` is sized from `BACKGROUND_CONSUMERS` below.
#
# `admin` is 3: one slot for a staff page left polling, one for a human using the dashboard, one
# spare. Any handler that opens a SECOND session eats two.
#
# Sizes are PER PROCESS: per-process size times workers times instances, doubled for a rolling
# deploy that runs old and new at once, must stay under the database's connection ceiling. See
# `connection_budget`.
#
# These numbers can only be validated in production: too small and real traffic gets 503s, too large
# and the bulkhead is decorative, and no test can tell you which. `TREG_DB_POOL_OVERRIDES` makes a
# wrong one a dashboard edit rather than a deploy.

# Everything that can hold a `background` slot at the same moment. Keep this in step with reality:
# it is what sizes the pool, and a consumer missing from it is a row silently dropped under load.
BACKGROUND_CONSUMERS: dict[str, int] = {
    "audit._flush": 1,            # one batching writer per process (audit._MAX_CONCURRENT_WRITES)
    "archive._store/_touch": 2,   # bounded by archive._MAX_CONCURRENT_WRITES (one shared semaphore)
    "adsconv.worker": 1,          # holds its slot across two Google round trips
    "archive.prune_worker": 1,    # holds one across a whole sweep
    "call_object_writer": 1,      # one write or check at a time (call_object_writer.MAX_WRITES)
    "catalog observation refresh": 1,   # singleflight, one task per process
    "api_keys last used": 1,      # throttled best-effort managed-key display metadata
    "allowance_sweep.worker": 2,  # one fold or idle close, and the lane beside it (_fold_behind)
    "first_free_call._record": 1,   # one write at a time (first_free_call.MAX_WRITES)
    "idempotency._start_storing": 1,   # one row write at a time (idempotency.MAX_STORING_WRITES)
    "affiliates.worker": 1,       # one short read or write; never held while Dub is called
}

_PRIMARY_POOL_NAMES = ("api", "admin", "background")
POOL_SPECS: dict[str, dict[str, int]] = {
    "api":        {"pool_size": 5, "max_overflow": 10},
    "admin":      {"pool_size": 3, "max_overflow": 0},
    "background": {"pool_size": sum(BACKGROUND_CONSUMERS.values()), "max_overflow": 0},
    "read":       {"pool_size": 2, "max_overflow": 0},  # optional replica, a separate DB budget
}

# A pool of 0 or a negative overflow means UNLIMITED to SQLAlchemy, not "off" — `pool_size=0`
# silently sets `_max_overflow=-1`. So the bounds are enforced here rather than trusted.
_OVERRIDE_FLOORS = {"pool_size": 1, "max_overflow": 0}


def _apply_overrides(specs: dict[str, dict[str, int]], raw: str) -> dict[str, dict[str, int]]:
    """`"admin.pool_size=4,background.pool_size=12"` → patched specs. Anything unknown, malformed or
    out of range is logged and skipped rather than raised: this knob gets reached for during an
    incident, and a typo in it must not be what stops the server from booting. But it must SAY so —
    a silently ignored override leaves an operator believing they resized the pool."""
    log = logging.getLogger("treg")
    for item in (part.strip() for part in raw.split(",") if part.strip()):
        path, sep, value = item.partition("=")
        pool, _, field = path.strip().partition(".")
        floor = _OVERRIDE_FLOORS.get(field)
        if not sep or pool not in specs or floor is None:
            log.warning("ignoring TREG_DB_POOL_OVERRIDES entry %r: unknown pool or field", item)
            continue
        try:
            parsed = int(value)
        except ValueError:
            log.warning("ignoring TREG_DB_POOL_OVERRIDES entry %r: not an integer", item)
            continue
        if parsed < floor:
            log.warning("ignoring TREG_DB_POOL_OVERRIDES entry %r: %s must be >= %d (SQLAlchemy "
                        "reads a lower value as UNLIMITED)", item, field, floor)
            continue
        specs[pool][field] = parsed
    return specs


if _overrides := get_settings().db_pool_overrides:
    POOL_SPECS = _apply_overrides(POOL_SPECS, _overrides)


# The database refusing a NEW connection (its connection slots are all taken, or it is not accepting
# connections yet) is the same condition as an exhausted local pool: treg is busy, the caller retries.
# SQLAlchemy's asyncpg dialect does not translate a connect-time error, so it arrives raw.
DB_BUSY_ERRORS = (PoolTimeoutError, TooManyConnectionsError, CannotConnectNowError)
# The SQLAlchemy wrappers a refused connection can arrive in; an IntegrityError or a
# ProgrammingError never carries one.
DB_BUSY_WRAPPERS = (OperationalError, InterfaceError)


def is_db_busy(exc: BaseException) -> bool:
    """True when `exc`, or the driver error a SQLAlchemy wrapper carries, is one of `DB_BUSY_ERRORS`."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, DB_BUSY_ERRORS):
            return True
        seen.add(id(exc))
        exc = getattr(exc, "orig", None) or exc.__cause__
    return False


def is_recovery_conflict(exc: BaseException) -> bool:
    """True when a replica cancelled the statement because it held up replaying the primary's WAL.
    `exc` is the SQLAlchemy wrapper, or a bare asyncpg error: one raised while connecting or while
    a stream is read arrives unwrapped."""
    driver = exc.orig if isinstance(exc, DBAPIError) else exc
    return (getattr(driver, "sqlstate", None) == _SERIALIZATION_FAILURE
            and "conflict with recovery" in str(driver).lower())


def is_connection_lost(exc: BaseException) -> bool:
    """True when the server closed the connection under `exc`. A replica does that to a session in
    its way between two statements (or two fetches of a stream): the reason goes to the server's
    log, and the client only learns the connection is closed."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, (ConnectionDoesNotExistError, ConnectionFailureError)) or (
                isinstance(exc, AsyncpgInterfaceError) and "connection is closed" in str(exc).lower()):
            return True
        seen.add(id(exc))
        exc = getattr(exc, "orig", None) or exc.__cause__
    return False


def answers_db_busy(exc: BaseException) -> bool:
    """True when the application-wide handlers answer `exc` with the typed busy 503: one of
    `DB_BUSY_ERRORS`, or a `DB_BUSY_WRAPPERS` wrapper carrying one. Any other error type, even one
    caused by a refused connection, stays a server error."""
    return isinstance(exc, DB_BUSY_ERRORS + DB_BUSY_WRAPPERS) and is_db_busy(exc)


def connection_budget(workers: int | None = None) -> dict[str, int]:
    """How many PRIMARY connections these specs can open, for ONE process and ONE instance.

    Every number in `POOL_SPECS` is per process. The optional read pool is budgeted against its
    target separately and is excluded here. `deploy_peak` is one instance replaced by one running
    the same specs. A deployment with several instances, or one changing these specs, sums each
    generation on its own: old specs times old processes plus new specs times new processes,
    compared with the database's `max_connections` with headroom left.

    `retained_per_process` counts only `pool_size`: the most connections a process keeps open
    after its load subsides, until `trim_idle_connections` closes them. It is not opened at startup.

    A pool that `api_database_url` or `background_database_url` routes through a pooler is
    excluded: the database sees the pooler's server connections for it, not its client connections.
    """
    direct = [name for name in _PRIMARY_POOL_NAMES if name not in _pooler_urls]
    per_process = sum(POOL_SPECS[name]["pool_size"] + POOL_SPECS[name]["max_overflow"]
                      for name in direct)
    retained_per_process = sum(POOL_SPECS[name]["pool_size"] for name in direct)
    if workers is None:
        try:
            workers = max(1, int(os.environ.get("WEB_CONCURRENCY", "1")))
        except ValueError:
            workers = 1
    return {"per_process": per_process, "workers": workers,
            "per_instance": per_process * workers, "deploy_peak": per_process * workers * 2,
            "retained_per_process": retained_per_process,
            "retained_per_instance": retained_per_process * workers}


def log_connection_budget() -> None:
    """Log the budget once per process. Called from the app lifespan, not at import: Uvicorn imports
    the app before treg's loggers are configured, and an import-time INFO line is dropped."""
    budget = connection_budget()
    pools = {name: f"{name} {POOL_SPECS[name]['pool_size']}+{POOL_SPECS[name]['max_overflow']}"
             for name in _PRIMARY_POOL_NAMES}
    pooled = ", ".join(f"{pools.pop(name)} connects through TREG_{name.upper()}_DATABASE_URL"
                       for name in _PRIMARY_POOL_NAMES if name in _pooler_urls)
    logging.getLogger("treg").info(
        "db pools per process: %s = %d; x%d workers = %d per instance at full load, %d retained once "
        "idle; a rolling deploy adds the new generation to the old one on every instance it "
        "replaces; compare with the database connection ceiling%s",
        ", ".join(pools.values()), budget["per_process"], budget["workers"], budget["per_instance"],
        budget["retained_per_instance"],
        f"; {pooled}, outside these totals" if pooled else "")


def announce_process(role: str) -> None:
    """One line per process start that names the build it runs. An operator reads it before turning on a
    setting that needs every process on one build (deploy.md, "The team snapshot"); a build that does
    not move `teamconfigversion` sends none. Printed, not logged: a worker command configures no
    logging, and the web process's handler wraps long lines."""
    from .. import analytics

    print(f"event=process_started role={role} build={analytics.build_id()} schema={_schema_info()[0]} "
          f"team_config_cache={'on' if get_settings().team_config_cache else 'off'}", file=sys.stderr, flush=True)


def _abort_socket_after_close(dialect) -> None:
    """Close the socket of every connection the pool closes or terminates, whatever interrupted it.

    asyncpg marks its protocol closing before a graceful close waits on anything, and its abort
    returns early once that mark is set. A cancellation that lands during the graceful close (a
    request cancelled again while its checkout pre-ping fails, for example) therefore leaves the
    socket open with no owner: the server keeps the session, idle in transaction after the
    pre-ping's `BEGIN; ;`, until the process exits."""
    for name in ("do_terminate", "do_close"):
        close = getattr(dialect, name)

        def closed_for_good(dbapi_connection, close=close) -> None:
            try:
                close(dbapi_connection)
            finally:
                driver = getattr(dbapi_connection, "driver_connection", None)
                transport = getattr(driver, "_transport", None)
                if transport is not None and not transport.is_closing():
                    transport.abort()

        setattr(dialect, name, closed_for_good)


_POOL_TIMEOUT_S = 5

# `trim_idle_connections` looks back this many passes, so a pass runs every idle time / this.
_TRIM_PASSES = 3


class _TrimmedPool(AsyncAdaptedQueuePool):
    """A pool that knows how many connections were in use at once lately, and gives up the rest.

    SQLAlchemy's pool never closes a connection for being idle: `pool_recycle` acts only on the
    next checkout, and a process that gets no more traffic makes none."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._peaks: deque[int] = deque([0] * _TRIM_PASSES, maxlen=_TRIM_PASSES)

    def _note_use(self) -> None:
        self._peaks[-1] = max(self._peaks[-1], self.checkedout())

    def _inc_overflow(self) -> bool:
        # A new connection takes its slot before it is open, and others may be returned meanwhile:
        # counted only once open, the peak would miss that they were all needed at once.
        taken = super()._inc_overflow()
        self._note_use()
        return taken

    def _do_get(self):
        record = super()._do_get()
        self._note_use()
        return record

    def take_idle(self) -> list:
        """Remove the idle connections beyond the peak of the last `_TRIM_PASSES` passes, always
        keeping one, and return them for the caller to close. Nothing here awaits, so no checkout
        runs in between. Their slots are free at once: a checkout that needs one opens a new
        connection instead of waiting for the close, so for that moment the server can hold more
        than the pool's cap."""
        in_use = self.checkedout()
        spare = self.checkedin() - (max(1, in_use, *self._peaks) - in_use)
        self._peaks.append(in_use)
        taken = []
        for _ in range(spare):
            taken.append(self._pool.get(False))   # the least recently used first
            self._dec_overflow()
        return taken


def _wait_for_a_server_on_checkout(engine) -> None:
    """A transaction-pooling PgBouncer hands out a client connection at once and queues the first
    statement until a server connection is free, up to its `query_wait_timeout`, then closes the
    client connection. So every checkout makes one round trip, bounded like `pool_timeout`: a pooler
    with no free server becomes the same `PoolTimeoutError`, and the pool replaces a dead connection
    as a pre-ping would."""
    @event.listens_for(engine.sync_engine, "checkout")
    def wait_for_a_server(dbapi_connection, _record, _proxy) -> None:
        try:
            dbapi_connection.await_(
                dbapi_connection._connection.execute("SELECT 1", timeout=_POOL_TIMEOUT_S))
        except TimeoutError as exc:
            # asyncpg's graceful close waits for the cancel of the queued statement, which the
            # pooler answers only once a server is free.
            dbapi_connection._connection.terminate()
            raise PoolTimeoutError(
                f"the pooler had no free server connection within {_POOL_TIMEOUT_S} s") from exc
        except (PostgresConnectionError, AsyncpgInterfaceError, OSError) as exc:
            raise DisconnectionError(str(exc)) from exc


def _nothing_from_the_server(dbapi_connection) -> bool:
    """True when the connection is open and its socket holds nothing unread. A server that ends an
    idle session sends an error and closes the socket, both readable here at once, even when the
    event loop has not come round to them. No I/O. Whatever stops the look (Windows has no
    `select.poll`) answers False, so the connection is tested."""
    try:
        driver = dbapi_connection.driver_connection
        transport = driver._transport
        if driver.is_closed() or transport.is_closing():
            return False
        waiting = os_select.poll()
        waiting.register(transport.get_extra_info("socket").fileno(), os_select.POLLIN)
        return not waiting.poll(0)
    except Exception:  # noqa: BLE001 - not known quiet, so test it
        return False


# Keys of a pooled connection's `info`, which SQLAlchemy clears when it opens a replacement.
_LAST_GOOD_USE = "treg_last_good_use"   # monotonic time of the connect or of the last clean return
_STATEMENTS_OK = "treg_statements_ok"   # this checkout: absent = none ran, False = one failed


def _test_unless_just_used(engine, window_s: float) -> None:
    """Pre-ping a connection on checkout (three round trips with asyncpg) only when it has not
    proved itself within `window_s`: opened, or returned to the pool after statements that all
    succeeded. A checkout that ran no statement proves nothing and leaves the time as it was.

    A connection lost to an error ends the trust in every connection of the pool: each is tested
    once before its own next clean return counts again, so nothing stays off after a recovery. A
    failed test invalidates the whole pool, as SQLAlchemy's own pre-ping does."""
    sync_engine = engine.sync_engine
    lost_at = float("-inf")

    @event.listens_for(sync_engine, "connect")
    def opened(_dbapi_connection, record) -> None:
        record.info[_LAST_GOOD_USE] = time.monotonic()

    @event.listens_for(sync_engine, "after_cursor_execute")
    def succeeded(connection, *_statement) -> None:
        connection.info.setdefault(_STATEMENTS_OK, True)

    @event.listens_for(sync_engine, "handle_error")
    def failed(context) -> None:
        connection = context.connection   # None for a pre-ping or a refused connect
        if connection is not None and not connection.closed and not connection.invalidated:
            connection.info[_STATEMENTS_OK] = False

    @event.listens_for(sync_engine, "invalidate")
    def lost(_dbapi_connection, _record, exception) -> None:
        nonlocal lost_at
        if isinstance(exception, Exception):   # a cancelled request says nothing about the server
            lost_at = time.monotonic()

    @event.listens_for(sync_engine, "checkin")
    def returned(dbapi_connection, record) -> None:
        all_succeeded = record.info.pop(_STATEMENTS_OK, None)
        if dbapi_connection is None or all_succeeded is False:
            record.info.pop(_LAST_GOOD_USE, None)
        elif all_succeeded:
            record.info[_LAST_GOOD_USE] = time.monotonic()

    @event.listens_for(sync_engine, "checkout")
    def test_unless_just_used(dbapi_connection, record, _proxy) -> None:
        good = record.info.get(_LAST_GOOD_USE)
        if (good is not None and good > lost_at and time.monotonic() - good < window_s
                and _nothing_from_the_server(dbapi_connection)):
            return
        if not sync_engine.dialect._do_ping_w_event(dbapi_connection):
            raise InvalidatePoolError()


def _application_name(connection: str, pooled: bool = False) -> str:
    """The `application_name` of a pool's or a single-use connection's sessions. Through a pooler it
    is the service's alone: PgBouncer sets a server connection's `application_name` again whenever
    the next client's differs, so one name per service keeps that off every transaction."""
    service = get_settings().database_application_name or "treg"
    return service if pooled else f"{service}:{connection}"


def _new_engine(name: str, url: str | None = None):
    """One pooled engine per `POOL_SPECS` entry.

    `pool_timeout` is 5 s, not SQLAlchemy's default 30: a request that cannot get a slot is treg
    saturated, and the caller should hear that fast and typed (`bootstrap_handlers` maps the
    TimeoutError to a `503 treg_saturated` with Retry-After) rather than wait 30 s for an anonymous
    500. Slots only bound concurrent DB PHASES, which are milliseconds — a `/call/` holds no
    connection during its upstream round trip (`call_tool` commits before `relay()`).

    A direct pool tests a connection on checkout unless it was used within `db_test_idle_s`
    (`_test_unless_just_used`); 0 is SQLAlchemy's pre-ping on every checkout. A pool that
    `_pooler_urls` routes through a pooler waits for a server on every checkout instead
    (`_wait_for_a_server_on_checkout`): a recent use does not say that a server is free now."""
    spec = POOL_SPECS[name]
    pooled = url is None and name in _pooler_urls
    db_url = url or _pooler_urls.get(name) or _db_url
    kwargs: dict = {"future": True}
    is_sqlite = db_url.startswith("sqlite")
    test_idle_s = 0 if is_sqlite or pooled else get_settings().db_test_idle_s
    if not is_sqlite:
        kwargs.update(
            pool_pre_ping=not pooled and not test_idle_s, pool_recycle=300, pool_timeout=_POOL_TIMEOUT_S,
            pool_size=spec["pool_size"], max_overflow=spec["max_overflow"],
            poolclass=_TrimmedPool,
        )
    server_settings: dict[str, str] = {}
    if not is_sqlite:
        server_settings["application_name"] = _application_name(name, pooled)
    if name == "read" and not is_sqlite:
        # A guard against accidental writes, including when the URL points at a writable server.
        # Use a replica/read-only database role as the access boundary, not this session default.
        server_settings["default_transaction_read_only"] = "on"
    if server_settings:
        kwargs["connect_args"] = {"server_settings": server_settings}
    engine = create_async_engine(db_url, **kwargs)
    if engine.dialect.driver == "asyncpg":
        _abort_socket_after_close(engine.dialect)
    money_trace.install_engine(engine.sync_engine, pool_name=name, pooled=pooled)
    if pooled:
        _wait_for_a_server_on_checkout(engine)
    if test_idle_s:
        _test_unless_just_used(engine, test_idle_s)
    if is_sqlite and name != "read":
        # SQLite's default journal makes a commit wait for every open read and blocks new reads
        # meanwhile, up to the 5 s lock timeout ("database is locked"). WAL lets reads and the one
        # writer proceed together.
        @event.listens_for(engine.sync_engine, "connect")
        def write_ahead_log(connection, _record):
            cursor = connection.cursor()
            try:
                cursor.execute("PRAGMA journal_mode = WAL")
            finally:
                cursor.close()
    if name == "read" and is_sqlite:
        # Keep this on the dedicated reader even when both URLs name the same SQLite file.
        # Applying it to the shared primary engine would also disable application writes.
        @event.listens_for(engine.sync_engine, "connect")
        def query_only(connection, _record):
            cursor = connection.cursor()
            try:
                cursor.execute("PRAGMA query_only = ON")
            finally:
                cursor.close()
    return engine


_engine = _new_engine("api")
_admin_engine = _new_engine("admin")
_background_engine = _new_engine("background")

if _is_sqlite:
    # No pool to protect, and file-level write locks it cannot share: three engines against one file
    # would only manufacture "database is locked". Tests pin the routing, not the isolation.
    _admin_engine = _background_engine = _engine

_engines = (_engine, _admin_engine, _background_engine)
_POOL_NAMES = _PRIMARY_POOL_NAMES
_read_engine = _new_engine("read", _read_db_url) if _read_db_url else _engine
if _read_db_url:
    _engines += (_read_engine,)
    _POOL_NAMES += ("read",)


async def _close_idle(record) -> None:
    try:
        async with asyncio.timeout(_POOL_TIMEOUT_S):
            await greenlet_spawn(record.close)
    except Exception:
        logging.getLogger("treg").warning("closing an idle database connection failed", exc_info=True)


async def trim_idle_connections() -> None:
    """Close the connections each direct primary pool has not needed for `db_pool_idle_s`.

    For a rolling deploy: the old processes stop getting requests well before they exit, and what
    they keep open counts against the database's ceiling while the new ones fill their pools. Under
    traffic a pool's recent peak is what it needs, so it closes little and does not reconnect for
    every burst. A pool behind a pooler is left alone: its idle client connections hold no server
    connection."""
    idle_s = get_settings().db_pool_idle_s
    pools = [engine for name, engine in zip(_PRIMARY_POOL_NAMES, _engines) if name not in _pooler_urls]
    if _is_sqlite or not idle_s:
        return
    while True:
        await asyncio.sleep(idle_s / _TRIM_PASSES)
        try:
            idle = [record for engine in pools for record in engine.sync_engine.pool.take_idle()]
            await asyncio.gather(*(_close_idle(record) for record in idle))
        except Exception:
            logging.getLogger("treg").exception("idle connection trim pass failed")


def pool_snapshot() -> dict[str, dict[str, int]]:
    """What each pool holds RIGHT NOW: connections checked out, of how many it may hand out.

    The sizing question `POOL_SPECS` answers by arithmetic ("13 is the sum of the semaphores") can
    only be settled by measurement; this is the measurement. `checked_out` counts slots in use
    (persistent and overflow alike), `capacity` is `pool_size + max_overflow`. SQLite pools are
    omitted. The optional `read` row belongs to the replica. No lock, no I/O.
    """
    out: dict[str, dict[str, int]] = {}
    for name, engine in zip(_POOL_NAMES, _engines):
        if engine.dialect.name == "sqlite":
            continue
        pool = engine.sync_engine.pool
        checked_out = getattr(pool, "checkedout", None)
        if checked_out is None:
            continue
        spec = POOL_SPECS[name]
        out[name] = {"checked_out": int(checked_out()),
                     "capacity": spec["pool_size"] + spec["max_overflow"]}
    return out


def fold_pool_peaks(peaks: dict[str, int], snapshot: dict[str, dict[str, int]]) -> dict[str, int]:
    """Keep the per-pool maximum of `checked_out` seen across samples (the gauge's whole job)."""
    for name, row in snapshot.items():
        if row["checked_out"] > peaks.get(name, 0):
            peaks[name] = row["checked_out"]
    return peaks

# The API pool: every request handler, through `get_session` or directly.
session_maker = async_sessionmaker(_engine, class_=AsyncSession, expire_on_commit=False)
# The admin pool: `/admin/*` only, through `get_admin_session`.
admin_session_maker = async_sessionmaker(_admin_engine, class_=AsyncSession, expire_on_commit=False)
# The background pool: writers that run off the request path and that no caller is awaiting.
background_session_maker = async_sessionmaker(
    _background_engine, class_=AsyncSession, expire_on_commit=False)
# Explicitly opted-in reads only. An unset replica aliases the existing maker; a configured
# replica failing to connect/query raises normally and must never silently load the primary.
read_session_maker = (async_sessionmaker(_read_engine, class_=AsyncSession, expire_on_commit=False)
                      if _read_db_url else session_maker)


_NO_WAL_FLUSH_WAIT = text("SET LOCAL synchronous_commit = off")


async def commit_loss_tolerant(session: AsyncSession) -> None:
    """Commit a transaction that writes only rows a primary crash may lose, without waiting for
    the WAL flush.

    PostgreSQL reads `synchronous_commit` when the transaction commits, so `SET LOCAL` just before
    `COMMIT` covers exactly this transaction. The commit is atomic and visible at once; what a
    crash can take back is the last few WAL-writer cycles of such commits, never part of one. A
    later synchronous commit flushes the WAL up to its own record, so a transaction that read one
    of these rows and committed durably carries it with it. Never for a transaction that writes
    money, an idempotency claim or anything a caller is promised (data-model.md, "Commits that do
    not wait for the WAL"). SQLite: a plain commit."""
    if session.get_bind().dialect.name == "postgresql":
        await session.execute(_NO_WAL_FLUSH_WAIT)
    await session.commit()


@asynccontextmanager
async def autocommit_connection(*, background: bool = False) -> AsyncIterator[AsyncConnection]:
    """An API-pool (or `background`-pool) connection on which each statement is its own transaction: the database commits
    it before it answers, so a row lock the statement takes is never held while this process gets
    back to the connection to send `COMMIT`. The pool restores the default isolation level on
    check-in."""
    maker = background_session_maker if background else session_maker
    async with maker.kw["bind"].connect() as connection:
        yield await connection.execution_options(isolation_level="AUTOCOMMIT")


@asynccontextmanager
async def read_session() -> AsyncIterator[AsyncSession]:
    """An API-pool session for reads that need no transaction around them: no BEGIN and no ROLLBACK
    is sent, and each statement reads at its own moment, as it does in a READ COMMITTED transaction.
    Not for a write, nor for a read bounded by `SET LOCAL`."""
    async with autocommit_connection() as connection, session_maker(bind=connection) as session:
        yield session


@asynccontextmanager
async def only_one_run(key: int) -> AsyncIterator[bool]:
    """Hold the session-level advisory lock `key` for a job's run -> whether this run got it.

    PostgreSQL: the lock lives on one server session for the whole run, a connection of its own
    opened outside every pool (idle between its two statements, so it pins no snapshot, and with
    `idle_session_timeout` off), so the job's own work keeps every slot of a one-connection pool. It
    goes to `database_url`, never through a transaction pooler. SQLite has no such lock: always
    True, and only the scheduler keeps two runs apart."""
    if _is_sqlite:
        yield True
        return
    engine = create_async_engine(_db_url, poolclass=NullPool, connect_args={
        "server_settings": {"application_name": _application_name("run-lock")}})
    try:
        async with engine.connect() as connection:
            await connection.execute(text("SET idle_session_timeout = 0"))
            got = bool((await connection.execute(text("SELECT pg_try_advisory_lock(:key)"),
                                                 {"key": key})).scalar_one())
            await connection.commit()
            try:
                yield got
            finally:
                if got:
                    await connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
                    await connection.commit()
    finally:
        await engine.dispose()


@asynccontextmanager
async def own_connection_session(connect_timeout_s: float, statement_timeout_s: float
                                 ) -> AsyncIterator[AsyncSession]:
    """A session on a connection of its own to the primary (the API URL), opened outside every pool
    and closed after use, for a reader that must still work while the pools are exhausted. Each
    statement of the session's first transaction is cut off by the server after
    `statement_timeout_s`. SQLite: an API session."""
    bind = session_maker.kw["bind"]
    if bind.dialect.name != "postgresql":
        async with session_maker() as db:
            yield db
        return
    pooled = bind.url in {make_url(url) for url in _pooler_urls.values()}
    connect_args = {"timeout": connect_timeout_s, "command_timeout": statement_timeout_s + 1,
                    "server_settings": {"application_name": _application_name("own", pooled)}}
    engine = create_async_engine(bind.url, poolclass=NullPool, connect_args=connect_args)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as db:
            await db.execute(text(f"SET LOCAL statement_timeout = {int(statement_timeout_s * 1000)}"))
            yield db
    finally:
        await engine.dispose()


@asynccontextmanager
async def own_connection(**server_settings: str) -> AsyncIterator:
    """An AUTOCOMMIT connection to `database_url` of its own, opened outside every pool with these session
    settings and closed after: for a statement that cannot run in a transaction block (`DETACH
    PARTITION ... CONCURRENTLY`), so `SET LOCAL` cannot bound it, and no pooled connection (or a
    transaction pooler in front of one, which refuses such settings) may carry them to another statement."""
    engine = create_async_engine(_db_url, poolclass=NullPool, isolation_level="AUTOCOMMIT",
                                 connect_args={"server_settings": server_settings})
    try:
        async with engine.connect() as connection:
            yield connection
    finally:
        await engine.dispose()


@cache
def _schema_info() -> tuple[str, frozenset[str]]:
    from alembic.script import ScriptDirectory

    # Dynamic and lazy to avoid both a runtime cycle and a static domain dependency: maintenance
    # imports this engine and also owns the one packaged Alembic Config.
    alembic_config = import_module("treg.maintenance")._alembic_config
    scripts = ScriptDirectory.from_config(alembic_config())
    head = scripts.get_current_head()
    known = frozenset(revision.revision for revision in scripts.walk_revisions())
    return head, known


def _is_newer_revision(revision: str) -> bool:
    """A stamp a later release of this project wrote: all digits and past this build's head.
    Another Alembic project's id or a typo is not one."""
    head, _ = _schema_info()
    return revision.isdigit() and head.isdigit() and int(revision) > int(head)


async def stamped_newer_than_build() -> bool:
    async with _engine.connect() as connection:
        revision = await connection.run_sync(_current_revision)
    return revision is not None and _is_newer_revision(revision)


def _current_revision(sync_connection) -> str | None:
    inspector = inspect(sync_connection)
    if "alembic_version" not in inspector.get_table_names():
        return None
    revisions = sync_connection.execute(text("SELECT version_num FROM alembic_version")).scalars().all()
    return revisions[0] if len(revisions) == 1 else None


_IDENTITY = text("SELECT current_database(), current_user, current_schema(), pg_postmaster_start_time()")
_IDENTITY_FIELDS = ("database", "role", "schema", "server start")
# asyncpg's own names for the statements it prepares; a transaction-pooling PgBouncer that tracks
# prepared statements replaces them with its own before they reach the server.
_DRIVER_STATEMENTS = text(r"SELECT count(*) FROM pg_prepared_statements WHERE name LIKE '\_\_asyncpg\_%'")


async def verify_pooler_databases() -> None:
    """`api_database_url` and `background_database_url` reach the database `database_url` does, as
    the same role and schema, and keep asyncpg's prepared statements usable across transactions. A
    wrong URL, or a pooler that would hand a statement prepared on one server connection to another,
    refuses to start instead of failing writes later."""
    if not _pooler_urls:
        return
    engine = create_async_engine(_db_url, poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            direct = tuple((await connection.execute(_IDENTITY)).one())
    finally:
        await engine.dispose()
    for name, pooled in (("api", _engine), ("background", _background_engine)):
        if name not in _pooler_urls:
            continue
        setting = f"TREG_{name.upper()}_DATABASE_URL"
        async with pooled.connect() as connection:
            routed = tuple((await connection.execute(_IDENTITY)).one())
            passed_through = (await connection.execute(_DRIVER_STATEMENTS)).scalar_one()
        if routed != direct:
            differences = ", ".join(f"{field} {mine!r} instead of {theirs!r}" for field, mine, theirs
                                    in zip(_IDENTITY_FIELDS, routed, direct) if mine != theirs)
            raise RuntimeError(f"{setting} reaches {differences} (TREG_DATABASE_URL)")
        if passed_through:
            raise RuntimeError(
                f"{setting} passes asyncpg's prepared statements to the server under their own "
                "names: it must be a transaction-pooling PgBouncer with prepared statement support "
                "(1.21 or later, max_prepared_statements above 0)")


async def verify_db() -> None:
    """Verify configuration and schema compatibility without writing to the database."""
    from .. import models  # noqa: F401 - populate SQLModel.metadata for app subsystems

    # With no TREG_SECRET_KEY, crypto uses a per-process ephemeral Fernet key, so every stored
    # secret becomes undecryptable after restart. Local SQLite may use it; a real DB must not.
    settings = get_settings()
    if not settings.secret_key and "sqlite" not in settings.database_url:
        raise RuntimeError(
            "TREG_SECRET_KEY is not set on a non-SQLite database - stored secrets would be lost on "
            "the next restart. Set a key (treg keygen) before starting."
        )
    if not settings.secret_key:
        logging.getLogger("treg").warning(
            "TREG_SECRET_KEY unset - using an EPHEMERAL key; stored secrets will not survive a restart."
        )

    await verify_pooler_databases()
    async with _engine.connect() as connection:
        revision = await connection.run_sync(_current_revision)

    if revision is None:
        raise RuntimeError(
            "Database schema is not initialized or was not adopted - run `python -m treg upgrade`. "
            "For a pre-adoption database, first install `tools-registry[server]==0.14.*` and run "
            "the command there."
        )

    head, known = _schema_info()
    if revision not in known:
        if not _is_newer_revision(revision):
            raise RuntimeError(
                f"Database revision {revision} is not one this build knows, nor a later "
                f"numbered revision than its head ({head}): this is not a treg database, or "
                "alembic_version holds a typo. Refusing to start."
            )
        logging.getLogger("treg").warning(
            "Database revision %s is unknown to this build; running code is older than the schema; "
            "additive revisions tolerate this, a contract revision does not.",
            revision,
        )
        return
    if revision != head:
        raise RuntimeError(
            f"Database schema revision {revision} is behind this build ({head}) - run "
            "`python -m treg upgrade`."
        )


async def _stamp_test_schema(connection) -> None:
    head, _ = _schema_info()
    await connection.execute(text(
        "CREATE TABLE IF NOT EXISTS alembic_version ("
        "version_num VARCHAR(32) NOT NULL, "
        "CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num))"
    ))
    await connection.execute(text("DELETE FROM alembic_version"))
    await connection.execute(
        text("INSERT INTO alembic_version (version_num) VALUES (:head)"),
        {"head": head},
    )


# The schema reset_db() last built. A test that alters the shared schema (a column, an index, a
# dropped table) changes the fingerprint, and the next reset rebuilds instead of only deleting rows.
_built_schema: tuple | None = None
# Whether any engine in this process ran DDL since the last reset. Only then can the schema differ
# from `_built_schema`, so only then is the fingerprint read.
_ddl_seen = True
_DDL_HEADS = ("CREATE", "ALTER", "DROP", "TRUNCATE", "COMMENT", "REINDEX", "CLUSTER")


def _note_ddl(_conn, _cursor, statement, _parameters, _context, _executemany) -> None:
    global _ddl_seen
    if not _ddl_seen and statement.lstrip()[:8].upper().startswith(_DDL_HEADS):
        _ddl_seen = True


async def _schema_fingerprint(connection) -> tuple:
    """Every column and index of the application tables, read in one catalog query."""
    names = sorted(table.name for table in SQLModel.metadata.sorted_tables)
    if _is_sqlite:
        rows = await connection.execute(
            text("SELECT type, name, tbl_name, sql FROM sqlite_master WHERE tbl_name IN :names")
            .bindparams(bindparam("names", expanding=True)),
            {"names": names},
        )
    else:
        rows = await connection.execute(
            text(
                "SELECT 'column', table_name, column_name, data_type || is_nullable "
                "FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name IN :names "
                "UNION ALL SELECT 'index', tablename, indexname, indexdef FROM pg_indexes "
                "WHERE schemaname = current_schema() AND tablename IN :names"
            ).bindparams(bindparam("names", expanding=True)),
            {"names": names},
        )
    return tuple(sorted(tuple(row) for row in rows))


async def _tables_with_rows(connection, tables: list) -> set[str]:
    """The names of the tables holding at least one row, read in one query."""
    probe = union_all(*(
        select(literal(table.name)).where(exists().select_from(table)) for table in tables
    ))
    return set((await connection.execute(probe)).scalars())


async def reset_db() -> None:
    """Give each test a clean, head-stamped registry.

    reset_db runs before every test, so it deletes the rows the previous test left behind instead
    of rebuilding every table: an order of magnitude cheaper, and no DDL (a containerized Postgres
    fed per-test DDL accumulates WAL until an unrelated commit stalls). Only the tables that hold
    rows are emptied, found by one probe. The schema is rebuilt only when it is not the one this
    function last built: a fresh database, or a test that altered it. After any DDL every pool is
    disposed, so no connection keeps a statement prepared against an old table; otherwise pooled
    connections live on into the next test, as a server's do between requests.
    """
    global _built_schema, _ddl_seen
    from .. import models  # noqa: F401 - populate SQLModel.metadata

    if not event.contains(Engine, "before_cursor_execute", _note_ddl):
        event.listen(Engine, "before_cursor_execute", _note_ddl)
    tables = SQLModel.metadata.sorted_tables
    if _built_schema is None:
        built = False
    elif _ddl_seen:
        async with _engine.begin() as connection:
            built = await _schema_fingerprint(connection) == _built_schema
    else:
        built = True
    if _ddl_seen:
        for engine in dict.fromkeys(_engines):  # de-duplicated: sqlite aliases all three to one
            await engine.dispose()
    if built:
        async with _engine.begin() as connection:
            filled = await _tables_with_rows(connection, tables)
    # Postgres holds every lock a transaction takes until it ends, in one table shared by every
    # database on the server (max_locks_per_transaction x max_connections entries). One
    # transaction over every table and index, in each of many parallel test workers, fills it
    # ("out of shared memory"), so each transaction covers a few tables. Children go first.
    if built:
        for batch in _batches([table for table in reversed(tables) if table.name in filled]):
            async with _engine.begin() as connection:
                for table in batch:
                    await connection.execute(table.delete())
    else:
        for batch in _batches(list(reversed(tables))):
            async with _engine.begin() as connection:
                await connection.run_sync(SQLModel.metadata.drop_all, tables=batch)
        for batch in _batches(tables):
            async with _engine.begin() as connection:
                await connection.run_sync(SQLModel.metadata.create_all, tables=batch)
    async with _engine.begin() as connection:
        if built and not _is_sqlite:
            # Rewind every sequence so ids restart at 1, as they do on an emptied sqlite table.
            await connection.execute(text(
                "SELECT setval(c.oid, 1, false) FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE c.relkind = 'S' AND n.nspname = current_schema()"
            ))
        if not built:
            _built_schema = await _schema_fingerprint(connection)
        await _stamp_test_schema(connection)
    _ddl_seen = False


_RESET_BATCH = 8


def _batches(tables: list) -> list[list]:
    return [tables[i:i + _RESET_BATCH] for i in range(0, len(tables), _RESET_BATCH)]


async def dispose_engine() -> None:
    for engine in dict.fromkeys(_engines):
        await engine.dispose()


async def get_session() -> AsyncIterator[AsyncSession]:
    async with session_maker() as session:
        yield session


async def get_admin_session() -> AsyncIterator[AsyncSession]:
    """The `/admin/*` dependency. A separate callable, not a flag, because FastAPI caches a
    dependency per request by identity. Primary handlers share it with the admin gate; opted-in
    reports use `get_admin_read_session` after the gate releases its primary transaction."""
    async with admin_session_maker() as session:
        yield session


_ADMIN_READ_STATEMENT_TIMEOUT_MS = 3_000


async def get_admin_read_session() -> AsyncIterator[AsyncSession]:
    """Opt-in admin reports: configured reader, otherwise the original admin primary pool.

    Never use the general reader's unconfigured API-pool fallback, or retry a failed replica on
    the primary. Authorization must finish on `get_admin_session` before this dependency runs.
    Each statement is capped at `_ADMIN_READ_STATEMENT_TIMEOUT_MS`, answered as `ReportBusy`, so a
    polled admin report cannot hold the read pool the dashboard reports share.
    """
    maker = read_session_maker if _read_db_url else admin_session_maker
    async with maker() as session, _report_queries(session, _ADMIN_READ_STATEMENT_TIMEOUT_MS):
        yield session


_REPORT_SLOTS = 2
_REPORT_WAIT_S = 1.0
_REPORT_STATEMENT_TIMEOUT_MS = 15_000
_REPORT_DEADLINE_S = 15.0
_QUERY_CANCELED = "57014"
_SERIALIZATION_FAILURE = "40001"
_report_gate: tuple[object, asyncio.Semaphore] | None = None


class ReportBusy(Exception):
    """A full gate, timeout or replica recovery conflict interrupted a report."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@asynccontextmanager
async def _report_queries(session: AsyncSession, timeout_ms: int) -> AsyncIterator[None]:
    try:
        if session.get_bind().dialect.name == "postgresql":
            await session.execute(text(f"SET LOCAL statement_timeout = {timeout_ms}"))
        yield
    except (DBAPIError, PostgresError) as exc:
        # Connect-time asyncpg errors arrive unwrapped instead of DBAPIError.
        driver = exc.orig if isinstance(exc, DBAPIError) else exc
        if getattr(driver, "sqlstate", None) == _QUERY_CANCELED:
            raise ReportBusy("timeout") from exc
        if is_recovery_conflict(exc):
            raise ReportBusy("conflict") from exc
        raise


def _report_slots() -> asyncio.Semaphore:
    global _report_gate
    loop = asyncio.get_running_loop()
    if _report_gate is None or _report_gate[0] is not loop:
        _report_gate = (loop, asyncio.Semaphore(_REPORT_SLOTS))
    return _report_gate[1]


_ADMIN_REPORT_SLOTS = 1
_ADMIN_REPORT_WAIT_S = 1.0
_ADMIN_REPORT_STATEMENT_TIMEOUT_MS = 60_000
_admin_report_gate: tuple[object, asyncio.Semaphore] | None = None


def _admin_report_slots() -> asyncio.Semaphore:
    global _admin_report_gate
    loop = asyncio.get_running_loop()
    if _admin_report_gate is None or _admin_report_gate[0] is not loop:
        _admin_report_gate = (loop, asyncio.Semaphore(_ADMIN_REPORT_SLOTS))
    return _admin_report_gate[1]


async def get_admin_report_session() -> AsyncIterator[AsyncSession]:
    """Whole-window admin aggregates (archive read-out, reconcile): the configured reader,
    otherwise the admin pool, one at a time per process, each statement capped at
    `_ADMIN_REPORT_STATEMENT_TIMEOUT_MS`. A client that gives up does not cancel the query.
    Authorization must finish on `get_admin_session` first."""
    slots = _admin_report_slots()
    try:
        async with asyncio.timeout(_ADMIN_REPORT_WAIT_S):
            await slots.acquire()
    except TimeoutError as exc:
        raise ReportBusy("busy") from exc
    try:
        maker = read_session_maker if _read_db_url else admin_session_maker
        async with maker() as session, _report_queries(session, _ADMIN_REPORT_STATEMENT_TIMEOUT_MS):
            yield session
    finally:
        slots.release()


async def get_report_session() -> AsyncIterator[AsyncSession]:
    """Dashboard reports: the configured reader, otherwise the API pool, behind a per-process gate.

    Authorization must finish on `get_session` first; `require_member` commits, so that session
    holds no connection while the report runs. A full gate, a statement timeout, or the report as a
    whole passing `_REPORT_DEADLINE_S` raises `ReportBusy` rather than waiting on, or pinning, a
    pooled connection. The deadline covers the handler: FastAPI runs a dependency's body and the
    endpoint in one task."""
    slots = _report_slots()
    try:
        async with asyncio.timeout(_REPORT_WAIT_S):
            await slots.acquire()
    except TimeoutError as exc:
        raise ReportBusy("busy") from exc
    try:
        async with read_session_maker() as session:
            try:
                async with (
                    asyncio.timeout(_REPORT_DEADLINE_S),
                    _report_queries(session, _REPORT_STATEMENT_TIMEOUT_MS),
                ):
                    yield session
            except TimeoutError as exc:
                raise ReportBusy("timeout") from exc
    finally:
        slots.release()
