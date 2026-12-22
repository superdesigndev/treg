from __future__ import annotations

from datetime import timedelta

import pytest
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select

from treg import crypto
from treg.application import fernet_rotation
from treg.config import get_settings
from treg.infra.db import reset_db, session_maker
from treg.models import ArenaRun, Org, Secret, TeamAccount, WebArenaRun
from treg.timeutil import utcnow_naive

OLD, NEW = Fernet.generate_key().decode(), Fernet.generate_key().decode()


@pytest.fixture
async def database():
    await reset_db()


@pytest.fixture
def secret_key(monkeypatch, database):
    def use(value: str) -> None:
        monkeypatch.setenv("TREG_SECRET_KEY", value)
        get_settings.cache_clear()

    yield use
    get_settings.cache_clear()


def test_a_key_list_encrypts_with_the_first_and_opens_with_any(secret_key):
    secret_key(OLD)
    old_token = crypto.encrypt("x")
    secret_key(f"{NEW},{OLD}")

    assert crypto.decrypt(old_token) == "x"
    assert not crypto.is_current(old_token)
    assert crypto.is_current(crypto.encrypt("y"))
    secret_key(NEW)
    with pytest.raises(InvalidToken):
        crypto.decrypt(old_token)


async def _arena_rows(payloads: list[str]) -> list[str]:
    now = utcnow_naive()
    async with session_maker() as db:
        org = Org(name="rotation", slug=f"rotation-{now.timestamp()}")
        db.add(org)
        await db.flush()
        ids = []
        for i, payload in enumerate(payloads):
            run_id = f"run-{now.timestamp()}-{i}"
            db.add(ArenaRun(id=run_id, org_id=org.id, user_id=1, request_key=run_id, fingerprint="f",
                            capability="c", mode="m", payload=payload, deadline_at=now,
                            expires_at=now + timedelta(days=30)))
            ids.append(run_id)
        db.add(WebArenaRun(id=f"web-{now.timestamp()}", org_id=org.id, user_id=1, task="t", mode="m",
                           state="done", payload=payloads[0], deadline_at=now,
                           expires_at=now + timedelta(days=30)))
        await db.commit()
    return ids


async def _payload(run_id: str) -> str:
    async with session_maker() as db:
        return (await db.execute(select(ArenaRun.payload).where(ArenaRun.id == run_id))).scalar_one()


async def test_rotation_moves_every_payload_to_the_first_key(secret_key):
    secret_key(OLD)
    ids = await _arena_rows([crypto.encrypt('{"a": 1}'), crypto.encrypt('{"b": 2}')])
    secret_key(f"{NEW},{OLD}")

    preview = await fernet_rotation.rotate(dry_run=True)
    assert preview["arenarun"]["rotated"] >= 2 and not crypto.is_current(await _payload(ids[0]))

    result = await fernet_rotation.rotate(batch_size=1)

    assert result["error"] is None
    assert result["arenarun"]["unreadable"] == 0 and result["webarenarun"]["rotated"] >= 1
    secret_key(NEW)
    assert [crypto.decrypt(await _payload(i)) for i in ids] == ['{"a": 1}', '{"b": 2}']
    assert (await fernet_rotation.rotate())["arenarun"]["rotated"] == 0


async def test_rotation_leaves_a_payload_updated_while_it_ran(secret_key):
    secret_key(OLD)
    [run_id] = await _arena_rows([crypto.encrypt('{"v": 1}')])
    secret_key(f"{NEW},{OLD}")
    updated = crypto.encrypt('{"v": 2}')
    opened = 0

    class _UpdatedFirst:
        """The first batch's write session, entered just after a request rewrote the run."""

        async def __aenter__(self):
            async with session_maker() as db:
                (await db.get(ArenaRun, run_id)).payload = updated
                await db.commit()
            self.session = session_maker()
            return await self.session.__aenter__()

        async def __aexit__(self, *exc):
            return await self.session.__aexit__(*exc)

    def racing_factory():
        nonlocal opened
        opened += 1
        return _UpdatedFirst() if opened == 2 else session_maker()

    result = await fernet_rotation.rotate(session_factory=racing_factory)

    assert result["arenarun"]["changed"] >= 1
    assert await _payload(run_id) == updated


async def test_without_kms_every_real_credential_survives_dropping_the_old_key(secret_key):
    secret_key(OLD)
    async with session_maker() as db:
        team, demo = Org(name="team", slug="rot-team"), Org(name="demo", slug="rot-demo", demo=True)
        db.add_all([team, demo])
        await db.flush()
        real = Secret(org_id=team.id, name="key", value=crypto.encrypt("sk-real"))
        sealed = Secret(org_id=team.id, name="kms", value="kms1:wrapped.body")
        seed = Secret(org_id=demo.id, name="echo-key", value=crypto.encrypt("demo-value"))
        db.add_all([real, sealed, seed])
        await db.commit()
        ids = real.id, sealed.id, seed.id
    secret_key(f"{NEW},{OLD}")

    result = await fernet_rotation.rotate()

    assert result["error"] is None and result["secret"]["rotated"] >= 1
    secret_key(NEW)
    async with session_maker() as db:
        real, sealed, seed = [await db.get(Secret, i) for i in ids]
    assert crypto.decrypt(real.value) == "sk-real"
    assert sealed.value == "kms1:wrapped.body"
    with pytest.raises(InvalidToken):
        crypto.decrypt(seed.value)


async def test_a_team_accounts_key_survives_dropping_the_old_key(secret_key):
    secret_key(OLD)
    async with session_maker() as db:
        row = TeamAccount(org_id=1, provider="agentline", external_id="treg-1-1", account_ref="sub-1",
                          sealed_key=crypto.encrypt("team-key"), status="active")
        closed = TeamAccount(org_id=1, provider="agentline", external_id="treg-1-0", status="closed")
        db.add_all([row, closed])
        await db.commit()
        row_id = row.id
    secret_key(f"{NEW},{OLD}")

    preview = await fernet_rotation.rotate(dry_run=True)
    result = await fernet_rotation.rotate()

    assert result["error"] is None
    assert result["teamaccount"]["rotated"] == preview["teamaccount"]["rotated"] == 1
    assert result["teamaccount"]["scanned"] == 1, "a closed account holds no key"
    secret_key(NEW)
    async with session_maker() as db:
        assert crypto.decrypt((await db.get(TeamAccount, row_id)).sealed_key) == "team-key"
    assert (await fernet_rotation.rotate())["teamaccount"]["current"] == 1
