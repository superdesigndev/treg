"""Reads of a team's own credentials. An end user's connection is never among them.

Every read of `secret` goes through here; `tests/test_team_secret_reads.py` fails on one that does
not and is not listed there."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from ...models import Secret


def select_team_secrets(*columns):
    """`select(Secret)`, or `select(*columns)` of it, without end users' connections."""
    return select(*(columns or (Secret,))).where(Secret.end_user_id.is_(None))


async def get_team_secret(db: AsyncSession, secret_id: int | None) -> Secret | None:
    secret = await db.get(Secret, secret_id) if secret_id is not None else None
    return secret if secret is not None and secret.end_user_id is None else None
