"""org.autotopup_max_per_hour: a stored 5 becomes 0, no hourly limit

Revision ID: 0142
Revises: 0141
Create Date: 2026-11-30

Auto top-up's charges per hour used to default to 5, and the dashboard pre-filled 5 and saved it on
every enable, so a stored 5 cannot be told apart from the old default. The default is now no hourly
limit (0, docs/context/architecture/money.md); this moves every stored 5 to 0 as well. A stored 0
already reads as no limit, and any other stored number was the team's own choice and is kept.

`org` is the hottest table: the call path locks a team's row for every balance change. The update
runs outside a transaction, in batches of `BATCH` rows in id order, each its own short
statement under the session's bounded lock wait, so no batch holds many hot rows for long. It is
idempotent (`WHERE autotopup_max_per_hour = 5`): a batch that times out fails the revision with
every earlier batch committed, and the retried upgrade carries on from there.

Rollback floor: a data change. A migrated row cannot be told from one that was 0 before, so
`downgrade` leaves the data alone; a team that wants its hourly limit back sets it again (ops sets
5 for a team that asks). An earlier build reads 0 as its own default of 5 and keeps working.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0142"
down_revision: str | Sequence[str] | None = "0141"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
contract = True  # a one-way data change; see the rollback floor note

BATCH = 200
OLD_DEFAULT = 5

_NEXT = sa.text(
    "SELECT id FROM org WHERE autotopup_max_per_hour = :old AND id > :after ORDER BY id LIMIT :n")
_SET = sa.text("UPDATE org SET autotopup_max_per_hour = 0 "
               "WHERE id >= :lo AND id <= :hi AND autotopup_max_per_hour = :old")


def upgrade() -> None:
    if op.get_context().as_sql:
        op.execute(f"UPDATE org SET autotopup_max_per_hour = 0 WHERE autotopup_max_per_hour = {OLD_DEFAULT}")
        return
    with op.get_context().autocommit_block():
        bind = op.get_bind()
        after = 0
        while True:
            ids = bind.execute(_NEXT, {"old": OLD_DEFAULT, "after": after, "n": BATCH}).scalars().all()
            if not ids:
                break
            bind.execute(_SET, {"lo": ids[0], "hi": ids[-1], "old": OLD_DEFAULT})
            after = ids[-1]


def downgrade() -> None:
    pass
