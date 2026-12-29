"""A commit that changes a team's setup moves its version, in that commit and by nothing else
(`infra/team_config_version.py`)."""

from __future__ import annotations

import asyncio
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest
import team_config_guard as guard
from conftest import seed_teams
from sqlalchemy import bindparam, delete, insert, select, text, update

from treg.infra import db as infra_db
from treg.infra import team_config_version as versions
from treg.infra.db import autocommit_connection, reset_db, session_maker
from treg.models import CapabilityPin, DenyRule, Secret, Tool

SRC = Path(infra_db.__file__).resolve().parents[1]
MODELS = {model.__tablename__: model for model in (Tool, Secret, CapabilityPin, DenyRule)}


def _tool(org_id=1, name="t", **values):
    return Tool(**{"org_id": org_id, "name": name, "base_url": "https://x.example", "host": "x.example",
                   "bindings": [], **values})


def _secret(org_id=1, **values):
    return Secret(**{"org_id": org_id, "name": "s", "value": "sealed", **values})


async def _version(org_id=1) -> versions.Version:
    async with autocommit_connection() as connection:
        return await versions.read(connection, org_id)


@pytest.fixture
async def rows():
    """Teams 1 and 2, each with one row of every kind; an end user's connection in team 1."""
    await reset_db()
    await seed_teams(1, 2)
    ids = {}
    async with session_maker() as db:
        for org_id in (1, 2):
            for row in (_tool(org_id), _secret(org_id, kind="oauth", refreshable=True),
                        CapabilityPin(org_id=org_id, capability="c", provider="p"),
                        DenyRule(org_id=org_id, host="h.example")):
                db.add(row)
                await db.flush()
                ids[row.__tablename__, org_id] = row.id
        connection = _secret(end_user_id=5)
        db.add(connection)
        await db.commit()
        ids["end_user"] = connection.id
    return ids


async def _moved_by(write) -> tuple[bool, bool, bool]:
    """Whether committing `write(db)` moved team 1's, team 2's and every team's version."""
    before = [(await _version(1))[0], *(await _version(2))]
    async with session_maker() as db:
        await write(db)
        await db.commit()
    after = [(await _version(1))[0], *(await _version(2))]
    return tuple(a > b for a, b in zip(after, before))


NOTHING, TEAM_1, BOTH, EVERY = (False,) * 3, (True, False, False), (True, True, False), (False, False, True)

BULK = {
    "a team's rules": (lambda ids: delete(DenyRule).where(DenyRule.org_id == 1), TEAM_1),
    "a team's tools, by its table": (lambda ids: delete(Tool.__table__).where(Tool.__table__.c.org_id == 1), TEAM_1),
    "one pin, by id": (lambda ids: update(CapabilityPin).where(
        CapabilityPin.id == ids["capabilitypin", 1]).values(provider="q"), TEAM_1),
    "a token refresh": (lambda ids: update(Secret).where(
        Secret.id == ids["secret", 1], Secret.value == "sealed").values(value="new", expires_at=datetime(2030, 1, 1)),
        TEAM_1),
    "an end user's token refresh": (lambda ids: update(Secret).where(
        Secret.id == ids["end_user"]).values(value="new", expires_at=datetime(2030, 1, 1)), NOTHING),
    "a value resealed": (lambda ids: update(Secret).where(Secret.id == ids["secret", 1]).values(value="new"), NOTHING),
    "a refresh that failed": (lambda ids: update(Secret).where(
        Secret.id == ids["secret", 1]).values(last_error="no"), NOTHING),
    "one member's rules in every team": (lambda ids: delete(DenyRule).where(DenyRule.user_id == 3), EVERY),
    "one of two teams": (lambda ids: update(Tool).where(
        (Tool.org_id == 1) | (Tool.org_id == 2)).values(host="y"), EVERY),
    "a condition written by hand": (lambda ids: update(Tool).where(
        Tool.org_id == 1, text("1 = 1 OR 1 = 1")).values(host="y"), EVERY),
    "rows inserted in bulk": (lambda ids: insert(DenyRule).values(org_id=1), EVERY),
    "a row that is not there": (lambda ids: delete(Tool).where(Tool.id == 999), NOTHING),
    "another table": (lambda ids: update(MODELS["tool"].metadata.tables["org"]).values(name="n"), NOTHING),
}


@pytest.mark.parametrize("case", BULK)
async def test_a_bulk_write_moves_the_team_it_names_and_otherwise_every_team(rows, case):
    statement, moved = BULK[case]
    assert await _moved_by(lambda db: db.execute(statement(rows))) == moved


async def test_ids_given_at_execution_move_every_team(rows):
    statement = update(Tool).where(Tool.id == bindparam("row", value=rows["tool", 1])).values(host="y")
    assert await _moved_by(lambda db: db.execute(statement, {"row": rows["tool", 2]})) == EVERY


@pytest.mark.parametrize("table", MODELS)
async def test_a_row_added_changed_and_deleted_moves_its_team_each_time(rows, table):
    new = {"tool": _tool(name="new"), "secret": _secret(), "denyrule": DenyRule(org_id=1),
           "capabilitypin": CapabilityPin(org_id=1, capability="new", provider="p")}[table]

    async def add(db):
        db.add(new)

    async def change(db):
        name, value = {"tool": ("bindings", [{"secret_id": 1}]), "denyrule": ("method", "DELETE")}.get(
            table, ("provider", "z"))
        setattr(await db.get(MODELS[table], new.id), name, value)

    async def drop(db):
        await db.delete(await db.get(MODELS[table], new.id))

    for write in (add, change, drop):
        assert await _moved_by(write) == TEAM_1, write.__name__


async def test_what_the_call_path_does_not_read_moves_nothing(rows):
    async def health(db):
        secret = await db.get(Secret, rows["secret", 1])
        secret.health_status, secret.last_error = "ok", ""
        (await db.get(Tool, rows["tool", 1])).examples = [{"path": "/"}]
        (await db.get(Secret, rows["end_user"])).expires_at = datetime(2030, 1, 1)

    assert await _moved_by(health) == NOTHING


async def test_two_teams_in_one_commit_both_move_once(rows):
    async def both(db):
        for org_id in (2, 1, 2):
            (await db.get(Tool, rows["tool", org_id])).host += "x"
            await db.flush()

    before = await _version(2)
    assert await _moved_by(both) == BOTH
    assert (await _version(2))[0] == before[0] + 1


async def test_only_a_commit_moves_it(rows):
    before = await _version()
    async with session_maker() as db:
        db.add(DenyRule(org_id=1))
        await db.flush()
        await db.rollback()
        await db.commit()
        assert await _version() == before, "rolled back"
        try:
            async with db.begin_nested():
                db.add(DenyRule(org_id=1))
                await db.flush()
                raise LookupError
        except LookupError:
            pass
        async with db.begin_nested():
            await db.execute(delete(DenyRule).where(DenyRule.org_id == 1))
        if not infra_db._is_sqlite:
            assert await _version() == before, "a savepoint is not a commit"
        await db.commit()
    assert (await _version())[0] == before[0] + 1


async def test_a_failed_move_undoes_the_change_with_it(rows, monkeypatch):
    monkeypatch.setattr(versions, "_MOVE", "INSERT INTO no_such_table VALUES {rows}")
    async with session_maker() as db:
        db.add(DenyRule(org_id=1, host="late.example"))
        with pytest.raises(Exception, match="no_such_table"):
            await db.commit()
    async with session_maker() as db:
        assert (await db.execute(select(DenyRule).where(DenyRule.host == "late.example"))).first() is None


# --- the lock -------------------------------------------------------------------------------------

postgres = pytest.mark.skipif(infra_db._is_sqlite, reason="PostgreSQL's row locks")


@postgres
async def test_the_version_is_the_last_statement_of_the_commit_and_never_makes_a_reader_wait(rows):
    sent = []

    def capture(_conn, _cursor, statement, *_):
        sent.append(" ".join(statement.split())[:40])

    from sqlalchemy import event
    engine = infra_db._engine.sync_engine
    async with session_maker() as db, session_maker() as holder:
        # Another commit is between its move and its COMMIT: the row is locked.
        await holder.execute(text(versions._MOVE.format(rows="(1, 1)")))
        assert await asyncio.wait_for(_version(), 2) == (1, 0), "a call reads beside the lock"
        event.listen(engine, "before_cursor_execute", capture)
        try:
            db.add(DenyRule(org_id=1))
            waiting = asyncio.create_task(db.commit())
            await asyncio.sleep(0.2)
            assert not waiting.done(), "one team's two changes take turns"
            async with session_maker() as other:   # another team's does not wait
                other.add(DenyRule(org_id=2))
                await asyncio.wait_for(other.commit(), 2)
            await holder.commit()
            await asyncio.wait_for(waiting, 2)
        finally:
            event.remove(engine, "before_cursor_execute", capture)
    assert [s for s in sent if "teamconfigversion" in s][0] == sent[1], sent
    assert (await _version())[0] == 3


@postgres
async def test_commits_moving_the_same_teams_in_any_order_never_deadlock(rows):
    async def change(first, second):
        async with session_maker() as db:
            for org_id in (first, second):
                db.add(DenyRule(org_id=org_id))
                await db.flush()
            await db.commit()

    before = [await _version(1), await _version(2)]
    await asyncio.wait_for(asyncio.gather(*(change(*pair) for pair in [(1, 2), (2, 1)] * 20)), 30)
    after = [await _version(1), await _version(2)]
    assert [a[0] - b[0] for a, b in zip(after, before)] == [40, 40]


# --- a writer nobody told -------------------------------------------------------------------------

async def test_the_guard_names_a_write_that_goes_around_the_session(rows):
    """What conftest's `every_setup_write_moves_the_version` catches in any other test."""
    scope = {"engine": infra_db._engine, "session_maker": session_maker, "text": text,
             "core": update(Tool).where(Tool.id == rows["tool", 1]).values(host="around")}
    exec(compile(
        "async def run():\n"
        "    async with engine.begin() as connection:\n"
        "        await connection.execute(core)\n"
        "    async with session_maker() as db:\n"
        "        await db.execute(text(\"UPDATE denyrule SET host = 'by.hand' WHERE org_id = 1\"))\n"
        "        await db.commit()\n", str(SRC / "elsewhere.py"), "exec"), scope)
    await scope["run"]()
    assert [re.search(r"UPDATE \w+", line)[0] for line in guard.unmoved] == ["UPDATE tool", "UPDATE denyrule"]
    guard.unmoved.clear()


async def test_a_savepoint_held_open_until_the_sessions_own_commit_moves_the_version(rows):
    """As several writers hold one: `Session.commit()` ends the savepoint first."""
    async def held(db):
        await db.begin_nested()
        db.add(DenyRule(org_id=1, host="inner.example"))
        await db.flush()

    assert await _moved_by(held) == TEAM_1


async def test_the_guard_names_a_savepoint_left_open_at_the_end_of_a_begin_block(rows):
    """There SQLAlchemy commits the savepoint's rows without telling the listener which of the two
    ends, so the version stays. `test_no_session_is_committed_by_a_begin_block` keeps it out."""
    async with session_maker() as db:
        async with db.begin():
            await db.begin_nested()
            db.add(DenyRule(org_id=1, host="inner.example"))
            await db.flush()
    assert len(guard.unmoved) == 1 and "INSERT INTO denyrule" in guard.unmoved[0]
    guard.unmoved.clear()


def test_no_session_is_committed_by_a_begin_block():
    # A key's last-used stamp: one update(), no savepoint, none of these tables.
    allowed = {"application/callers.py": 1}
    found: dict[str, int] = {}
    for path in SRC.rglob("*.py"):
        for receiver in re.findall(r"([\w.()]+)\.begin\(", path.read_text()):
            if "alembic" not in path.parts and re.search(r"(session\w*|\bdb|\bs)(\(\))?$", receiver):
                name = str(path.relative_to(SRC))
                found[name] = found.get(name, 0) + 1
    assert found == allowed, "end a session with `await db.commit()`, which moves the version"


def test_the_server_sends_no_hand_written_change_to_these_tables():
    offenders = []
    for path in SRC.rglob("*.py"):
        source = path.read_text()
        if "alembic" in path.parts:
            revision = path.name[:4]
            if revision.isdigit() and int(revision) > 175 and guard.WRITE.search(source) \
                    and "MOVE_EVERY_TEAM" not in source:
                offenders.append(f"{path.name}: run team_config_version.MOVE_EVERY_TEAM in the revision")
        elif re.search(r"\b(Tool|Secret|CapabilityPin|DenyRule)\.__table__|\.bulk_(save|insert|update)_", source) or re.search(
                r"[\"'](insert into|update|delete from) \"?(tool|secret|capabilitypin|denyrule)\b", source, re.I):
            offenders.append(f"{path.relative_to(SRC)}: write these rows through a Session")
    assert not offenders, offenders


def test_every_process_that_opens_a_session_has_the_listeners():
    """A worker or a script need not import anything of the call path."""
    script = ("import treg.infra.db; from sqlalchemy import event; from sqlalchemy.orm import Session; "
              "from treg.infra import team_config_version as v; "
              "assert event.contains(Session, 'before_commit', v._committing)"
              " and event.contains(Session, 'after_flush', v._flushed)"
              " and event.contains(Session, 'do_orm_execute', v._executed)")
    subprocess.run([sys.executable, "-c", script], check=True)


def test_no_table_deletes_these_rows_behind_the_session():
    """A database cascade would delete rows no listener sees."""
    for table in MODELS:
        for key in Tool.metadata.tables[table].foreign_keys:
            assert key.ondelete is None, f"{table}.{key.parent.name}"


@pytest.mark.parametrize("on", [False, True])
async def test_every_worker_command_says_which_build_it_runs(capsys, monkeypatch, on):
    """What an operator reads before the setting is turned on: an older build sends no such line. The
    web process's is in tests/test_maintenance.py, the sponsored service's in its own tests."""
    from argparse import Namespace

    from treg import worker
    from treg.config import get_settings

    monkeypatch.setattr(get_settings(), "build", "abc123")
    monkeypatch.setattr(get_settings(), "team_config_cache", on)
    head = infra_db._schema_info()[0]
    assert int(head) >= 175

    async def command(_args) -> int:
        return 0

    assert await worker._run_command(Namespace(fn=command)) == 0
    assert (f"event=process_started role=worker build=abc123 schema={head} "
            f"team_config_cache={'on' if on else 'off'}") in capsys.readouterr().err.splitlines()


async def test_the_revision_can_be_undone_and_redone_beside_running_processes():
    """`downgrade` keeps the table: a process of this build still writes it."""
    from importlib import import_module

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    revision = import_module("treg.alembic.versions.0175_team_config_version")
    await reset_db()
    await seed_teams(1)

    def run(connection, step):
        context = MigrationContext.configure(connection)
        with context.begin_transaction(), Operations.context(context):
            step()

    for step in (revision.downgrade, revision.upgrade):
        async with infra_db._engine.connect() as connection:
            await connection.run_sync(run, step)
            await connection.commit()
        before = await _version()
        async with session_maker() as db:
            db.add(DenyRule(org_id=1))
            await db.commit()
        assert (await _version())[0] == before[0] + 1
