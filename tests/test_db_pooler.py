"""The API and background pools can reach the database through a transaction-pooling PgBouncer."""

import ast
import asyncio
import logging
import os
import pathlib
import re
import time

import asyncpg
import pytest
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from tests.conftest import ensure_postgres_database
from treg import config
from treg.infra import db as infra_db
from treg.infra import money_trace

DIRECT = "postgresql+asyncpg://app:example@primary.invalid:5432/treg"
POOLER = "postgresql+asyncpg://app:example@primary.invalid:6432/treg"
SRC = pathlib.Path(infra_db.__file__).parent.parent


def _port(engine) -> int | None:
    return make_url(engine.url).port


async def test_the_background_pool_takes_its_own_url_and_the_rest_stay_direct(load_db_module, caplog):
    module = load_db_module(database_url=DIRECT, api_database_url="", background_database_url=POOLER,
                            read_database_url="postgresql+asyncpg://r:example@replica.invalid/treg")
    assert _port(module._background_engine) == 6432
    assert _port(module._engine) == 5432
    assert _port(module._admin_engine) == 5432
    assert make_url(module._read_engine.url).host == "replica.invalid"
    assert module._db_url == DIRECT, "migrations read `_db_url`, which must stay the direct URL"

    assert module._background_engine.sync_engine in money_trace._pooled_engines
    assert module._engine.sync_engine not in money_trace._pooled_engines
    assert module._admin_engine.sync_engine not in money_trace._pooled_engines

    with caplog.at_level(logging.INFO, logger="treg"):
        module.log_connection_budget()
    assert "db pools per process: api 5+10, admin 3+0 = 18;" in caplog.text
    assert "background 11+0 connects through TREG_BACKGROUND_DATABASE_URL, outside these totals" \
        in caplog.text


async def test_the_api_pool_takes_its_own_url_and_session_work_stays_direct(load_db_module, caplog):
    module = load_db_module(database_url=DIRECT, api_database_url=POOLER, background_database_url=POOLER)
    assert _port(module._engine) == 6432
    assert _port(module._background_engine) == 6432
    assert _port(module._admin_engine) == 5432
    assert module._db_url == DIRECT
    assert module._engine.sync_engine in money_trace._pooled_engines
    assert not module._engine.sync_engine.pool._pre_ping, "the checkout round trip replaces it"
    assert not module._admin_engine.sync_engine.pool._pre_ping, "tested by `_test_unless_just_used`"

    with caplog.at_level(logging.INFO, logger="treg"):
        module.log_connection_budget()
    assert "db pools per process: admin 3+0 = 3;" in caplog.text
    assert ("api 5+10 connects through TREG_API_DATABASE_URL, background 11+0 connects through "
            "TREG_BACKGROUND_DATABASE_URL, outside these totals") in caplog.text
    assert module.connection_budget(workers=2)["per_instance"] == 6


async def test_without_a_background_url_every_pool_is_direct_and_counted(load_db_module, caplog):
    module = load_db_module(database_url=DIRECT, api_database_url="", background_database_url="")
    assert {_port(e) for e in (module._engine, module._admin_engine, module._background_engine)} == {5432}
    assert module._background_engine.sync_engine not in money_trace._pooled_engines

    with caplog.at_level(logging.INFO, logger="treg"):
        module.log_connection_budget()
    assert "db pools per process: api 5+10, admin 3+0, background 11+0 = 29;" in caplog.text
    assert "TREG_BACKGROUND_DATABASE_URL" not in caplog.text


async def test_the_budget_counts_only_what_connects_directly(load_db_module):
    overrides = "api.pool_size=4,api.max_overflow=8,admin.pool_size=1,background.pool_size=5"
    direct = load_db_module(database_url=DIRECT, api_database_url="", background_database_url="",
                            db_pool_overrides=overrides).connection_budget(workers=8)
    pooled = load_db_module(database_url=DIRECT, api_database_url="", background_database_url=POOLER,
                            db_pool_overrides=overrides).connection_budget(workers=8)
    assert (direct["per_process"], direct["retained_per_process"]) == (18, 10)
    assert (pooled["per_process"], pooled["retained_per_process"]) == (13, 5)
    assert pooled["retained_per_instance"] == 40


@pytest.mark.parametrize("field", ["api_database_url", "background_database_url"])
@pytest.mark.parametrize("database_url", [DIRECT, "postgresql+psycopg://app:example@primary.invalid/treg"])
@pytest.mark.parametrize("pooler_url", ["sqlite+aiosqlite:///treg.db", "mysql://app@primary.invalid/treg"])
def test_a_postgres_database_needs_a_postgres_pooler_url(field, database_url, pooler_url):
    with pytest.raises(ValidationError, match=f"{field} must be a PostgreSQL URL"):
        config.Settings(_env_file=None, database_url=database_url, **{field: pooler_url})


@pytest.mark.parametrize("field", ["api_database_url", "background_database_url"])
def test_a_pooler_url_gets_the_async_driver(field):
    settings = config.Settings(_env_file=None, database_url=DIRECT,
                               **{field: "postgres://app:example@primary.invalid:6432/treg"})
    assert getattr(settings, field) == POOLER


async def test_sqlite_has_no_pools_to_route(load_db_module, tmp_path):
    module = load_db_module(database_url=f"sqlite+aiosqlite:///{tmp_path / 'treg.db'}",
                            api_database_url=POOLER, background_database_url=POOLER)
    assert module._background_engine is module._engine
    assert not module._pooler_urls
    await module.verify_pooler_databases()


async def test_startup_checks_the_pooler_urls_before_the_schema(monkeypatch):
    class Checked(Exception):
        pass

    async def checked():
        raise Checked

    monkeypatch.setattr(config.get_settings(), "secret_key", "configured")
    monkeypatch.setattr(infra_db, "verify_pooler_databases", checked)
    with pytest.raises(Checked):
        await infra_db.verify_db()


@pytest.fixture
def postgres_url():
    if not infra_db._db_url.startswith("postgresql"):
        pytest.skip("requires PostgreSQL via TREG_TEST_DB_URL")
    return infra_db._db_url


async def _admin(url: str) -> asyncpg.Connection:
    return await asyncpg.connect(make_url(url).set(drivername="postgresql")
                                 .render_as_string(hide_password=False))


@pytest.fixture
async def other_database(postgres_url):
    name = f"{make_url(postgres_url).database}_background_other"
    url = await ensure_postgres_database(postgres_url, name)
    yield url
    connection = await _admin(postgres_url)
    try:
        await connection.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    finally:
        await connection.close()


@pytest.fixture
async def other_role(postgres_url):
    name = f"treg_background_other_{os.getpid()}"
    connection = await _admin(postgres_url)
    try:
        await connection.execute(f"CREATE ROLE {name} LOGIN PASSWORD 'other'")
        await connection.execute(f'GRANT CONNECT ON DATABASE "{make_url(postgres_url).database}" TO {name}')
    finally:
        await connection.close()
    yield make_url(postgres_url).set(username=name, password="other").render_as_string(hide_password=False)
    connection = await _admin(postgres_url)
    try:
        await connection.execute(f'REVOKE CONNECT ON DATABASE "{make_url(postgres_url).database}" FROM {name}')
        await connection.execute(f"DROP ROLE IF EXISTS {name}")
    finally:
        await connection.close()


POOLED = pytest.mark.parametrize("pool", ["api", "background"])
NO_POOLER = {"api_database_url": "", "background_database_url": ""}


@POOLED
async def test_a_pooler_url_on_another_database_refuses_to_start(
        load_db_module, postgres_url, other_database, pool):
    module = load_db_module(database_url=postgres_url, **{**NO_POOLER, f"{pool}_database_url": other_database})
    with pytest.raises(RuntimeError, match=f"TREG_{pool.upper()}_DATABASE_URL reaches database "
                                           f"'{make_url(other_database).database}' instead of"):
        await module.verify_pooler_databases()


@POOLED
async def test_a_pooler_url_logging_in_as_another_role_refuses_to_start(
        load_db_module, postgres_url, other_role, pool):
    module = load_db_module(database_url=postgres_url, **{**NO_POOLER, f"{pool}_database_url": other_role})
    with pytest.raises(RuntimeError, match=f"role '{make_url(other_role).username}' instead of"):
        await module.verify_pooler_databases()


@POOLED
async def test_a_pooler_url_that_passes_prepared_statements_through_refuses_to_start(
        load_db_module, postgres_url, pool):
    module = load_db_module(database_url=postgres_url, **{**NO_POOLER, f"{pool}_database_url": postgres_url})
    with pytest.raises(RuntimeError, match=f"TREG_{pool.upper()}_DATABASE_URL passes asyncpg's prepared"):
        await module.verify_pooler_databases()


async def test_a_transaction_pooling_pgbouncer_passes_startup():
    if not infra_db._pooler_urls:
        pytest.skip("requires a PgBouncer via TREG_TEST_POOLER_URL")
    await infra_db.verify_pooler_databases()


class _Pooler:
    """A TCP relay to PostgreSQL that can stop answering, as a transaction pooler does while every
    server connection is busy, or drop every connection, as a pooler restart does."""

    def __init__(self, target: str):
        url = make_url(target)
        self._target = (url.host, url.port or 5432)
        self.answering = asyncio.Event()
        self.answering.set()
        self._writers: set[asyncio.StreamWriter] = set()

    async def __aenter__(self):
        self._server = await asyncio.start_server(self._relay, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_exc):
        self.drop()
        self._server.close()

    def drop(self) -> None:
        for writer in self._writers:
            writer.transport.abort()
        self._writers.clear()

    async def _relay(self, client_reader, client_writer):
        server_reader, server_writer = await asyncio.open_connection(*self._target)
        self._writers |= {client_writer, server_writer}

        async def pump(reader, writer, gated):
            try:
                while data := await reader.read(65536):
                    if gated:
                        await self.answering.wait()
                    writer.write(data)
                    await writer.drain()
            except (ConnectionError, OSError):
                pass
            finally:
                writer.transport.abort()

        await asyncio.gather(pump(client_reader, server_writer, True),
                             pump(server_reader, client_writer, False))


async def _select(module) -> int:
    async with module.session_maker() as session:
        return (await session.execute(text("SELECT 7"))).scalar_one()


async def test_a_pooler_with_no_free_server_is_saturation_within_the_pool_timeout(
        load_db_module, postgres_url, monkeypatch):
    async with _Pooler(postgres_url) as pooler:
        module = load_db_module(database_url=postgres_url, api_database_url=make_url(postgres_url)
                                .set(host="127.0.0.1", port=pooler.port).render_as_string(hide_password=False))
        monkeypatch.setattr(module, "_POOL_TIMEOUT_S", 0.3)
        assert await _select(module) == 7

        pooler.answering.clear()
        started = time.monotonic()
        with pytest.raises(PoolTimeoutError) as raised:
            async with asyncio.timeout(5):
                await _select(module)
        assert time.monotonic() - started < 2
        assert module.answers_db_busy(raised.value)

        pooler.answering.set()
        assert await _select(module) == 7


async def test_a_connection_the_pooler_dropped_is_replaced_on_checkout(load_db_module, postgres_url):
    async with _Pooler(postgres_url) as pooler:
        module = load_db_module(database_url=postgres_url, api_database_url=make_url(postgres_url)
                                .set(host="127.0.0.1", port=pooler.port).render_as_string(hide_password=False))
        assert await _select(module) == 7
        pooler.drop()
        assert await _select(module) == 7


async def test_a_job_run_lock_never_goes_through_the_api_pooler(load_db_module, postgres_url):
    unreachable = make_url(postgres_url).set(host="127.0.0.1", port=1).render_as_string(hide_password=False)
    module = load_db_module(database_url=postgres_url, api_database_url=unreachable)
    async with module.only_one_run(0x706F6F6C) as alone:
        assert alone


async def test_a_connection_with_settings_of_its_own_never_goes_through_a_pooler(load_db_module, postgres_url):
    """PgBouncer refuses a startup parameter it does not know."""
    unreachable = make_url(postgres_url).set(host="127.0.0.1", port=1).render_as_string(hide_password=False)
    module = load_db_module(database_url=postgres_url, api_database_url=unreachable,
                            background_database_url=unreachable)
    async with module.own_connection(lock_timeout="3s") as connection:
        assert (await connection.execute(text("SHOW lock_timeout"))).scalar_one() == "3s"


async def test_the_observation_read_survives_a_cursor_type_change_behind_the_pooler():
    """Behind a pooler with prepared statement support the server keeps one statement per query
    text, and PostgreSQL refuses every later run of a statement whose result changed type. Alembic
    0164 widens `endpointstatcursor.cursor_id`, so the background pool's observation read must not
    return that column."""
    if "background" not in infra_db._pooler_urls:
        pytest.skip("requires a PgBouncer via TREG_TEST_POOLER_URL")
    from treg.infra.catalog_observations import PostgresEndpointObservationReader
    from treg.models import EndpointStatCursor
    from treg.timeutil import utcnow_naive

    await infra_db.reset_db()
    reader = PostgresEndpointObservationReader(infra_db.background_session_maker)
    async with infra_db.session_maker() as session:
        await session.execute(text("ALTER TABLE endpointstatcursor ALTER COLUMN cursor_id TYPE integer"))
        session.add(EndpointStatCursor(id="callrecord", caught_up_at=utcnow_naive()))
        await session.commit()
    try:
        before = await reader.get_many(["any.endpoint"])
        async with infra_db.session_maker() as session:
            await session.execute(text("ALTER TABLE endpointstatcursor ALTER COLUMN cursor_id TYPE bigint"))
            await session.commit()
        for _ in range(5):   # each read may land on another server connection
            assert await reader.get_many(["any.endpoint"]) == before
    finally:
        async with infra_db.session_maker() as session:
            await session.execute(text("ALTER TABLE endpointstatcursor ALTER COLUMN cursor_id TYPE bigint"))
            await session.commit()


async def test_audit_writes_survive_a_call_record_id_type_change_behind_the_pooler(caplog):
    """The swap (the revision after alembic 0165) changes `callrecord.id` to bigint while the build before it still
    serves. Its pooled audit writers prepared the INSERT before that; behind a pooler the server
    keeps that statement, so it must not return the id, or every later run is refused."""
    if "background" not in infra_db._pooler_urls:
        pytest.skip("requires a PgBouncer via TREG_TEST_POOLER_URL")
    import asyncio

    from treg import audit
    from treg.models import CallRecord

    writers = 6
    fields = dict(user_email="w@example.test", tool_name="id-type-change", method="GET", path="/",
                  status_code=200)

    async def write_at_once() -> list[bool]:
        # Several sessions open together, so the writes below land on several server connections.
        opened = asyncio.Barrier(writers)

        async def hold() -> None:
            async with infra_db.background_session_maker() as session:
                await session.execute(text("SELECT 1"))
                await opened.wait()

        await asyncio.gather(*(hold() for _ in range(writers)))
        return await asyncio.gather(*(audit._write_batch([(CallRecord, dict(fields))])
                                      for _ in range(writers)))

    await infra_db.reset_db()
    try:
        assert await write_at_once() == [True] * writers
        async with infra_db.session_maker() as session:
            await session.execute(text("ALTER TABLE callrecord ALTER COLUMN id TYPE bigint"))
            await session.commit()
        caplog.clear()
        for _ in range(3):
            assert await write_at_once() == [True] * writers
        assert "audit write dropped" not in caplog.text
        async with infra_db.session_maker() as session:
            assert (await session.execute(text(
                "SELECT count(*) FROM callrecord WHERE tool_name = 'id-type-change'"))).scalar() \
                == 4 * writers
    finally:
        async with infra_db.session_maker() as session:
            await session.execute(text("DELETE FROM callrecord"))
            await session.execute(text("ALTER TABLE callrecord ALTER COLUMN id TYPE integer"))
            await session.commit()


# Session-level state does not survive a transaction behind a transaction-pooling PgBouncer. Only
# these places may hold it: migrations and a job's run lock (`only_one_run`) use TREG_DATABASE_URL,
# which never goes through a pooler.
SESSION_STATE_ALLOWED = {("alembic/", None), ("infra/db.py", "only_one_run")}
_SESSION_SQL = (
    re.compile(r"(^|;)\s*SET\s+(ROLE\b|SESSION\b|[a-z_][a-z0-9_.]*\s*(=|TO\b))", re.MULTILINE),
    re.compile(r"\bLISTEN\s+\w|\bWITH\s+HOLD\b"),
    re.compile(r"\bpg_(try_)?advisory_lock(_shared)?\s*\(|\bpg_advisory_unlock|"
               r"\bCREATE\s+(TEMP|TEMPORARY)\s+TABLE\b|\bset_config\s*\([^)]*,\s*false\s*\)", re.IGNORECASE),
)
_SESSION_FUNCS = {"pg_advisory_lock", "pg_try_advisory_lock", "pg_advisory_lock_shared",
                  "pg_try_advisory_lock_shared", "pg_advisory_unlock", "pg_advisory_unlock_all"}


def _docstrings(tree: ast.AST) -> set[int]:
    owners = [tree, *(n for n in ast.walk(tree)
                      if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)))]
    return {id(owner.body[0].value) for owner in owners
            if owner.body and isinstance(owner.body[0], ast.Expr)
            and isinstance(owner.body[0].value, ast.Constant)}


def _visit(node, function, relative, docstrings, sites) -> None:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        function = node.name
    if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
        if any(pattern.search(node.value) for pattern in _SESSION_SQL):
            sites.add((relative, function, node.lineno))
    if isinstance(node, ast.JoinedStr):
        joined = "".join(part.value if isinstance(part, ast.Constant) else "x" for part in node.values)
        if any(pattern.search(joined) for pattern in _SESSION_SQL):
            sites.add((relative, function, node.lineno))
    if isinstance(node, ast.Attribute) and node.attr in _SESSION_FUNCS:
        sites.add((relative, function, node.lineno))
    for child in ast.iter_child_nodes(node):
        _visit(child, function, relative, docstrings, sites)


def _session_state_sites() -> set[tuple[str, str | None, int]]:
    sites: set[tuple[str, str | None, int]] = set()
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text())
        _visit(tree, None, path.relative_to(SRC).as_posix(), _docstrings(tree), sites)
    return sites


def _allowed(path: str, function: str | None) -> bool:
    return any(path.startswith(prefix) and allowed in (None, function)
               for prefix, allowed in SESSION_STATE_ALLOWED)


def test_session_level_state_stays_off_the_pools_a_pooler_may_carry():
    sites = _session_state_sites()
    assert ("infra/db.py", "only_one_run") in {(p, f) for p, f, _ in sites}, \
        "the scan no longer recognizes the job run lock"
    stray = sorted(site for site in sites if not _allowed(site[0], site[1]))
    assert not stray, f"session-level PostgreSQL state outside {SESSION_STATE_ALLOWED}: {stray}"


@pytest.mark.parametrize("source", [
    'text("BEGIN; SET statement_timeout = 0")',
    '_SQL = "SET search_path TO other"',
    'sa.func.pg_try_advisory_lock(1)',
    'text(f"SET lock_timeout = {ms}")',
    'text("LISTEN changes")',
])
def test_the_session_state_scan_sees_each_form(tmp_path, monkeypatch, source):
    (tmp_path / "application").mkdir()
    (tmp_path / "application" / "writer.py").write_text(f"def write():\n    {source}\n")
    monkeypatch.setattr(f"{__name__}.SRC", tmp_path)
    assert _session_state_sites() == {("application/writer.py", "write", 2)}


@pytest.mark.parametrize("source", [
    'text("SET LOCAL statement_timeout = 5000")',
    'func.pg_advisory_xact_lock(1)',
    '"""Set the key to the value; listen to the caller."""',
    'print(f"  {name:<16} SET BY")',
    'Field(default=None, ondelete="SET NULL")',
])
def test_the_session_state_scan_leaves_transaction_scoped_forms(tmp_path, monkeypatch, source):
    (tmp_path / "application").mkdir()
    (tmp_path / "application" / "writer.py").write_text(f"def write():\n    {source}\n")
    monkeypatch.setattr(f"{__name__}.SRC", tmp_path)
    assert _session_state_sites() == set()
