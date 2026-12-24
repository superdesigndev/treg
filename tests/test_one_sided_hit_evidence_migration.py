"""0169 clears the hit counts of day buckets that only ever counted misses, and nothing else. The
Postgres CI job runs it against a real server."""
from importlib import import_module

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlmodel import select

from treg import maintenance
from treg.infra import db
from treg.models import EndpointDayStat

migration = import_module("treg.alembic.versions.0169_one_sided_hit_evidence")


async def _upgrade():
    def run(connection):
        context = MigrationContext.configure(connection)
        with context.begin_transaction(), Operations.context(context):
            migration.upgrade()

    async with db._engine.connect() as connection:
        await connection.run_sync(run)
        await connection.commit()


async def test_only_the_hit_counts_of_the_one_sided_tools_are_cleared():
    await db.reset_db()
    kept = "datalegion.people.enrich"           # an adapter judged these
    async with db.session_maker() as session:
        for ep in ("datalegion.people.enrich.premium-contact", "datalegion.people.email.find", kept):
            session.add(EndpointDayStat(endpoint_id=ep, day="2026-01-02", n=9, ok=8, bad=1, hits=2,
                                        hit_decided=5, paid_hits=1, free_misses=1, latency_seen=8))
        await session.commit()
    for _ in range(2):      # a rerun changes nothing more
        await _upgrade()
        async with db.session_maker() as session:
            rows = (await session.execute(select(EndpointDayStat))).scalars().all()
            assert {r.endpoint_id: (r.hits, r.hit_decided) for r in rows} == {
                "datalegion.people.enrich.premium-contact": (0, 0),
                "datalegion.people.email.find": (0, 0), kept: (2, 5)}
            assert {(r.n, r.ok, r.bad, r.paid_hits, r.free_misses, r.latency_seen) for r in rows} == {
                (9, 8, 1, 1, 1, 8)}
    await db.reset_db()


def test_the_deploy_check_reads_it_as_changing_rows_only():
    assert not maintenance._takes_access_exclusive(migration.__file__)
