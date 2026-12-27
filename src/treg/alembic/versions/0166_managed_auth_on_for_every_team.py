"""Managed Auth on for every team that exists, with the four default Google providers

Revision ID: 0166
Revises: 0165
Create Date: 2026-12-22

New teams start with Managed Auth on (`signup.create_org`); this turns it on for the teams made
before. Every team gets `end_users_enabled = true`. A team with no providers gets `DEFAULTS`; a team
an operator gave providers keeps them and gains the missing defaults. A team an operator had turned
off is turned on too: the column cannot tell that from a team never turned on. The defaults are
written here, not read from settings, so a rerun writes what the first run wrote.

Lock and expected duration (PostgreSQL): batches of `BATCH` teams in id order, written by one
autocommitted statement per distinct provider list, so a team's row is locked only while its own
statement runs and money's balance writes wait at most that long. Only rows that change are
written, so a rerun after an interruption writes only what is left.

Data only; downgrade cannot tell which rows were changed and leaves them.

Rollback floor: none. An older release reads the same two columns with the same meaning.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0166"
down_revision: str | Sequence[str] | None = "0165"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

contract = True  # pro forma, see the rollback floor note: the operation rewrites data

DEFAULTS = ("google-analytics", "google-business-profile", "google-search-console", "google-tag-manager")
BATCH = 2000

_READ = sa.text(
    "SELECT id, end_users_enabled, end_user_providers FROM org WHERE id > :after ORDER BY id LIMIT :n"
).columns(id=sa.Integer, end_users_enabled=sa.Boolean, end_user_providers=sa.JSON)
_WRITE = sa.text(
    "UPDATE org SET end_users_enabled = true, end_user_providers = :providers WHERE id IN :ids"
).bindparams(sa.bindparam("providers", type_=sa.JSON), sa.bindparam("ids", expanding=True))


def _wanted(providers) -> list[str]:
    return sorted(set(providers or []) | set(DEFAULTS))


def _run_batches(bind) -> None:
    after = 0
    while rows := bind.execute(_READ, {"after": after, "n": BATCH}).all():
        groups: dict[tuple[str, ...], list[int]] = {}
        for row in rows:
            wanted = _wanted(row.end_user_providers)
            if not row.end_users_enabled or list(row.end_user_providers or []) != wanted:
                groups.setdefault(tuple(wanted), []).append(row.id)
        for providers, ids in groups.items():
            bind.execute(_WRITE, {"providers": list(providers), "ids": ids})
        after = rows[-1].id


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            _run_batches(bind)
        return
    _run_batches(bind)


def downgrade() -> None:
    pass
