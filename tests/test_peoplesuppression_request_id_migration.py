"""0153 adds `peoplesuppression.request_id` and moves the unique constraint to
(kind, digest, request_id); its downgrade refuses while two rows share a kind and a digest.

The Postgres CI job runs these against a real server.
"""
from importlib import import_module

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.exc import IntegrityError

from treg.infra import db
from tests.test_alembic_baseline import _drop_everything

migration = import_module("treg.alembic.versions.0153_peoplesuppression_request_id")


@pytest.fixture
async def head_schema():
    await db.reset_db()
    try:
        yield
    finally:
        await _drop_everything()
        await db.reset_db()


async def _apply(direction):
    def run(connection):
        context = MigrationContext.configure(connection)
        with context.begin_transaction(), Operations.context(context):
            getattr(migration, direction)()

    async with db._engine.connect() as connection:
        await connection.run_sync(run)
        await connection.commit()


async def _insert(digest: str, request_id: str | None = None) -> None:
    columns = "kind, digest, extra_digests, note, source, added_by, created_at"
    values = "'email', :digest, '', '', 'staff', '', CURRENT_TIMESTAMP"
    if request_id is not None:
        columns, values = f"{columns}, request_id", f"{values}, :request_id"
    async with db._engine.begin() as connection:
        await connection.execute(sa.text(f"INSERT INTO peoplesuppression ({columns}) VALUES ({values})"),
                                 {"digest": digest, "request_id": request_id})


async def _schema() -> tuple[set[str], list[list[str]]]:
    async with db._engine.connect() as connection:
        return await connection.run_sync(lambda c: (
            {col["name"] for col in sa.inspect(c).get_columns("peoplesuppression")},
            [u["column_names"] for u in sa.inspect(c).get_unique_constraints("peoplesuppression")]))


async def test_upgrade_keeps_rows_and_downgrade_refuses_a_shared_value(head_schema):
    await _apply("downgrade")
    assert await _schema() == ({"id", "kind", "digest", "extra_digests", "note", "source", "added_by",
                                "request_received_at", "created_at"}, [["kind", "digest"]])
    await _insert("d1")

    await _apply("upgrade")
    columns, unique = await _schema()
    assert "request_id" in columns and unique == [["kind", "digest", "request_id"]]
    async with db._engine.connect() as connection:
        assert (await connection.execute(sa.text("SELECT request_id FROM peoplesuppression"))).all() == [("",)]
    with pytest.raises(IntegrityError):
        await _insert("d1")
    await _insert("d1", "a-request")

    with pytest.raises(RuntimeError, match="share a kind and a digest"):
        await _apply("downgrade")
    async with db._engine.begin() as connection:
        await connection.execute(sa.text("DELETE FROM peoplesuppression WHERE request_id = 'a-request'"))
    await _apply("downgrade")
    columns, unique = await _schema()
    assert "request_id" not in columns and unique == [["kind", "digest"]]
    with pytest.raises(IntegrityError):
        await _insert("d1")
