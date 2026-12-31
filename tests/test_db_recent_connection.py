"""A direct pool tests a connection on checkout only when it was not used a moment ago, and a
connection that dies in between costs no more than one that dies right after a test."""

from __future__ import annotations

import asyncio
import threading
from datetime import timedelta

import asyncpg
import pytest
from conftest import drain_background_writes
from sqlalchemy import event, func, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

from treg.api import app
from treg.application.call import reserve as call_reserve
from treg.application.call import settle as call_settle
from treg.domain import money
from treg.infra import db as infra_db
from treg.models import Hold, LedgerEntry, Org

from test_marketplace_call import EP, EP_MICRO, _balance, platform_on  # noqa: F401

pytestmark = pytest.mark.skipif(infra_db._is_sqlite, reason="needs asyncpg against PostgreSQL")
NAME = "conntest"
NO_POOLER = {"api_database_url": "", "background_database_url": ""}


@pytest.fixture
def load(load_db_module):
    def load(window: float = 30.0, **settings):
        return load_db_module(**{"database_url": infra_db._db_url, "db_test_idle_s": window,
                                 "database_application_name": NAME, **NO_POOLER, **settings})
    return load


@pytest.fixture
def pings(monkeypatch):
    """The connection tests each engine sends."""
    def count(engine) -> list:
        sent, dialect = [], engine.sync_engine.dialect
        ping = dialect.do_ping
        monkeypatch.setattr(dialect, "do_ping", lambda connection: (sent.append(connection), ping(connection))[1])
        return sent
    return count


def _end_sessions(name: str = NAME) -> None:
    """End every idle session of `name` on this test process's database while this process's event loop stands still,
    so the loop has not heard of it when the next line runs."""
    async def end() -> None:
        connection = await asyncpg.connect(
            make_url(infra_db._db_url).set(drivername="postgresql").render_as_string(hide_password=False))
        try:
            await connection.execute(
                "SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity "
                "WHERE datname = current_database() AND application_name LIKE $1",
                f"{name}:%")
        finally:
            await connection.close()

    failed: list[BaseException] = []

    def run() -> None:
        try:
            asyncio.run(end())
        except BaseException as exc:  # noqa: BLE001 - raised again below, in the test's thread
            failed.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    thread.join()
    if failed:
        raise failed[0]


async def _select(engine) -> int:
    async with engine.connect() as connection:
        return (await connection.execute(text("SELECT pg_backend_pid()"))).scalar_one()


async def _open(engine, count: int) -> set[int]:
    """`count` idle connections, each just used."""
    held = [await engine.connect() for _ in range(count)]
    pids = {(await c.execute(text("SELECT pg_backend_pid()"))).scalar_one() for c in held}
    for connection in held:
        await connection.close()
    assert len(pids) == count
    return pids


# ---- what is sent ----------------------------------------------------------------------------------

class _Wire:
    """A relay to PostgreSQL that counts the client's messages. The client waits for each answer
    before it sends the next, so one message is one round trip."""

    def __init__(self):
        url = make_url(infra_db._db_url)
        self._target, self.sent = (url.host, url.port or 5432), 0

    async def __aenter__(self):
        self._server = await asyncio.start_server(self._relay, "127.0.0.1", 0)
        self.url = make_url(infra_db._db_url).set(
            host="127.0.0.1", port=self._server.sockets[0].getsockname()[1]
        ).render_as_string(hide_password=False)
        return self

    async def __aexit__(self, *_exc):
        self._server.close()

    async def _relay(self, client_reader, client_writer):
        server_reader, server_writer = await asyncio.open_connection(*self._target)

        async def pump(reader, writer, count):
            try:
                while data := await reader.read(65536):
                    self.sent += count
                    writer.write(data)
                    await writer.drain()
            except (ConnectionError, OSError):
                pass
            finally:
                writer.close()

        await asyncio.gather(pump(client_reader, server_writer, 1), pump(server_reader, client_writer, 0))


@pytest.mark.parametrize(("window", "per_checkout"), [(0, 6), (30, 3)])
async def test_a_checkout_of_a_connection_just_used_saves_three_round_trips(load, window, per_checkout):
    async with _Wire() as wire:
        engine = load(window, database_url=wire.url)._engine
        for _ in range(3):
            await _select(engine)   # connect and prepare
        before = wire.sent
        for _ in range(20):
            await _select(engine)
        assert (wire.sent - before) / 20 == per_checkout   # BEGIN, the statement, ROLLBACK; and the test
        await engine.dispose()


async def test_every_direct_pool_skips_and_zero_is_the_plain_pre_ping(load, pings):
    replica = {"read_database_url": infra_db._db_url}
    module = load(**replica)
    assert len(module._engines) == 4
    for engine in module._engines:
        sent = pings(engine)
        assert not engine.sync_engine.pool._pre_ping
        for _ in range(5):
            await _select(engine)
        assert sent == []
    module = load(0, **replica)
    for engine in module._engines:
        sent = pings(engine)
        assert engine.sync_engine.pool._pre_ping
        for _ in range(5):
            await _select(engine)
        assert len(sent) == 4   # all but the one that opened the connection


async def test_the_window_counts_from_the_last_use_and_a_test_alone_does_not_extend_it(load, pings, monkeypatch):
    module = load(infra_db.get_settings().db_test_idle_s)
    assert infra_db.get_settings().db_test_idle_s == 0.5
    clock = [1000.0]
    monkeypatch.setattr(module, "time", type("Clock", (), {"monotonic": staticmethod(lambda: clock[0])}))
    sent = pings(module._engine)
    pid = await _select(module._engine)
    clock[0] += 0.4
    assert await _select(module._engine) == pid and len(sent) == 0
    clock[0] += 0.4
    async with module._engine.connect():
        pass   # no statement: it proves nothing
    assert len(sent) == 0
    clock[0] += 0.2
    async with module._engine.connect():
        pass
    assert len(sent) == 1
    assert await _select(module._engine) == pid and len(sent) == 2
    assert await _select(module._engine) == pid and len(sent) == 2


async def test_only_a_clean_return_counts_as_a_use(load, pings):
    module = load()
    engine = module._engine
    sent = pings(engine)

    async def tested() -> bool:
        before = len(sent)
        await _select(engine)
        return len(sent) > before

    assert not await tested()
    with pytest.raises(DBAPIError):
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1 / 0"))
    assert await tested(), "a statement failed"
    assert not await tested()

    async with engine.connect() as connection:
        await connection.execute(text("SELECT 1"))
        with pytest.raises(DBAPIError):
            async with connection.begin_nested():
                await connection.execute(text("SELECT 1 / 0"))
        await connection.execute(text("SELECT 1"))
    assert await tested(), "a statement failed inside a savepoint"

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.1), engine.connect() as connection:
            await connection.execute(text("SELECT pg_sleep(5)"))
    assert engine.sync_engine.pool.checkedin() == 1
    pid = await _select(engine)
    async with engine.connect() as connection:
        await connection.execute(text("SELECT 1"))
        await connection.invalidate()
    assert await _select(engine) != pid, "an invalidated connection is replaced"


# ---- a connection that dies ------------------------------------------------------------------------

@pytest.mark.parametrize("window", [0, 30])
async def test_connections_the_server_ended_are_replaced_and_no_caller_sees_it(load, window):
    engine = load(window)._engine
    old = await _open(engine, 5)
    _end_sessions()
    new = await asyncio.gather(*(_select(engine) for _ in range(5)))
    assert not old & set(new)


def _blind(module, monkeypatch) -> None:
    """The end of the session is still on its way over the network when the connection is handed out."""
    monkeypatch.setattr(module, "_nothing_from_the_server", lambda _connection: True)


async def test_an_end_still_on_its_way_costs_one_caller_and_the_other_connections_leave(load, monkeypatch):
    module = load()
    engine = module._engine
    old = await _open(engine, 5)
    _blind(module, monkeypatch)
    _end_sessions()
    with pytest.raises(DBAPIError) as raised:
        await _select(engine)
    assert infra_db.is_connection_lost(raised.value)
    new = [await _select(engine) for _ in range(10)]
    assert not old & set(new), "the first failure retires every connection opened before it"


async def test_callers_at_the_same_moment_lose_at_most_the_idle_connections(load, monkeypatch):
    module = load()
    engine = module._engine
    await _open(engine, 5)
    _blind(module, monkeypatch)
    _end_sessions()
    results = await asyncio.gather(*(_select(engine) for _ in range(15)), return_exceptions=True)
    lost = [r for r in results if isinstance(r, BaseException)]
    assert 1 <= len(lost) <= 5 and all(infra_db.is_connection_lost(e) for e in lost)
    assert all(isinstance(r, int) for r in
               await asyncio.gather(*(_select(engine) for _ in range(15)), return_exceptions=True))


async def test_a_lost_connection_has_every_other_one_tested_once_and_then_trusted_again(load, pings):
    """Also when SQLAlchemy does not take the error for a lost server and keeps the other
    connections: here the driver's own error reaches the pool on return."""
    engine = load()._engine
    old = await _open(engine, 3)
    sent = pings(engine)
    raw = await engine.raw_connection()
    await infra_db.greenlet_spawn(raw._connection_record.invalidate, OSError("reset"))
    await infra_db.greenlet_spawn(raw.close)
    for _ in range(3):
        await _select(engine)
    assert len(sent) == 2, "both others, and not the replacement"
    for _ in range(6):
        await _select(engine)
    assert len(sent) == 2, "traffic goes on and the skip is back"
    assert len(old & await _open(engine, 3)) == 2


@pytest.mark.parametrize("broken", ["no poll", "poll fails", "no socket"])
async def test_a_socket_that_cannot_be_looked_at_has_the_connection_tested(load, pings, monkeypatch, broken):
    module = load()
    pid = await _select(module._engine)
    sent = pings(module._engine)

    def fail():
        raise OSError("poll")

    if broken == "no socket":
        async with module._engine.connect() as connection:
            driver = (await connection.get_raw_connection()).driver_connection
            await connection.execute(text("SELECT 1"))
        monkeypatch.setattr(driver._transport, "get_extra_info", lambda _name: None, raising=False)
    else:   # Windows has no `select.poll`
        monkeypatch.setattr(module, "os_select", type("Select", (), {"POLLIN": 1} if broken == "no poll"
                                                      else {"POLLIN": 1, "poll": staticmethod(fail)}))
    assert await _select(module._engine) == pid and len(sent) == 1


async def test_a_cancelled_request_does_not_have_the_others_tested(load, pings):
    engine = load()._engine
    await _open(engine, 3)
    sent = pings(engine)
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.1), engine.connect() as connection:
            await connection.execute(text("SELECT pg_sleep(5)"))
    for _ in range(6):
        await _select(engine)
    assert sent == []


async def test_connections_the_idle_trim_closed_are_never_handed_out(load, pings):
    module = load()
    engine = module._engine
    await _open(engine, 5)
    sent = pings(engine)
    for _ in range(4):
        taken = engine.sync_engine.pool.take_idle()
        await asyncio.gather(*(module._close_idle(record) for record in taken))
    assert engine.sync_engine.pool.checkedin() == 1
    await asyncio.gather(*(_select(engine) for _ in range(5)))
    assert sent == [], "the one kept and the new ones are all fresh from a use"


async def test_a_pool_behind_a_pooler_still_waits_for_a_server_on_every_checkout(load, pings):
    if "background" not in infra_db._pooler_urls:
        pytest.skip("requires a PgBouncer via TREG_TEST_POOLER_URL")
    module = load(background_database_url=infra_db._pooler_urls["background"])
    engine = module._background_engine
    assert not engine.sync_engine.pool._pre_ping
    probes = pings(engine)
    checked: list[str] = []
    async with engine.connect() as connection:
        driver = (await connection.get_raw_connection()).driver_connection
        driver.add_query_logger(lambda record: checked.append(record.query))
    for _ in range(4):
        await _select(engine)
    assert checked.count("SELECT 1") == 4 and probes == []


# ---- money -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("window", [0, 30])
@pytest.mark.parametrize("moment", ["first statement", "commit"])
@pytest.mark.parametrize("step", ["reserve", "settle"])
async def test_a_connection_lost_in_a_money_step_ends_as_it_does_right_after_a_test(
        clients, platform_on, monkeypatch, load, step, moment, window):
    """The session ends after the checkout let the connection through (window 0: a test just
    passed; 30: the test was skipped), before the first statement or before COMMIT."""
    module = load(window)
    engine = module._engine
    await _open(engine, 2)
    monkeypatch.setattr(call_reserve, "session_maker", module.session_maker)
    monkeypatch.setattr(call_settle, "session_maker", module.session_maker)
    left, armed = ["the session of this step"], []
    step_module = {"reserve": call_reserve, "settle": call_settle}[step]
    money_session = step_module.money_session

    def arm(db):
        if left:
            armed.append(left.pop())
        return money_session(db)

    def end_now(*_args) -> None:
        if armed:
            armed.pop()
            _end_sessions()

    monkeypatch.setattr(step_module, "money_session", arm)
    event.listen(engine.sync_engine, "checkout" if moment == "first statement" else "commit", end_now)

    async def state() -> tuple[int, int, list[str]]:
        async with infra_db.session_maker() as db:
            holds = (await db.execute(select(func.count()).select_from(Hold))).scalar_one()
            kinds = (await db.execute(select(LedgerEntry.kind).where(
                LedgerEntry.kind.in_(["reserve", "settle", "release"])).order_by(LedgerEntry.created_at))).scalars()
            return await _balance(clients), holds, list(kinds)

    start = await _balance(clients)
    if step == "reserve":
        with pytest.raises(DBAPIError):   # the plain 500 of any lost connection
            await clients.get(f"/call/{EP}?aweme_id=1")
        assert await state() == (start, 0, []), "nothing reserved"
    else:
        r = await clients.get(f"/call/{EP}?aweme_id=1")
        assert r.status_code == 200, "the caller keeps the answer"
        assert await state() == (start - EP_MICRO, 1, ["reserve"]), "the hold is open, nothing charged"
        async with infra_db.session_maker() as db:
            await db.execute(update(Hold).values(
                created_at=Hold.created_at - timedelta(seconds=money.hold_ttl_s() + 60)))
            await db.commit()
            assert await money.reap_stale_holds(db) == 1
            assert await money.reap_stale_holds(db) == 0
        assert await state() == (start, 0, ["reserve", "release"]), "given back once"
    assert not left and not armed

    before = (await state())[2]
    r = await clients.get(f"/call/{EP}?aweme_id=2")
    assert r.status_code == 200
    assert await state() == (start - EP_MICRO, 0, before + ["reserve", "settle"]), "the next call is whole"
    await drain_background_writes()


async def test_sessions_that_end_while_the_vendor_answers_cost_the_settle_nothing(
        clients, platform_on, monkeypatch, load):
    module = load()
    await _open(module._engine, 2)
    monkeypatch.setattr(call_reserve, "session_maker", module.session_maker)
    monkeypatch.setattr(call_settle, "session_maker", module.session_maker)
    send = app.state.http.send

    async def send_and_end(*args, **kwargs):
        response = await send(*args, **kwargs)
        _end_sessions()
        return response

    monkeypatch.setattr(app.state.http, "send", send_and_end)
    start = await _balance(clients)
    assert (await clients.get(f"/call/{EP}?aweme_id=1")).status_code == 200
    async with infra_db.session_maker() as db:
        assert (await db.execute(select(func.count()).select_from(Hold))).scalar_one() == 0
        org = (await db.execute(select(Org.balance_micro).order_by(Org.id).limit(1))).scalar_one()
    assert org == start - EP_MICRO
    await drain_background_writes()
