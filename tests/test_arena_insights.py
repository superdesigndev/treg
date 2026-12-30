"""Synthetic database evidence only; no production metrics or network calls."""
import hashlib
import json
from datetime import timedelta

import pytest
from sqlalchemy import select, text

from treg import archive, archive_bodies
from treg.application import arena_insights as service
from treg.infra.db import session_maker
from treg.models import ArchiveKey, ArchiveSnapshot, ArenaInsightState, CallRecord
from treg.timeutil import utcnow_naive as now

EP = "tomba.people.email.find"


async def record(hash_, *, status=200, response=None, error=None, cached=False, tier="platform", ago=180, duration=100):
    async with session_maker() as db:
        row = CallRecord(user_email="synthetic@example.test", tool_name=EP, method="GET", path="/v1/email-finder",
            status_code=status, endpoint_id=EP, provider="tomba", credential_tier=tier, params_hash=hash_,
            error_request="?full_name=Example+Person&domain=example.test", error_response=error,
            hit=True, cached=cached, duration_ms=duration, created_at=now()-timedelta(seconds=ago))
        db.add(row)
        await db.flush()
        if response is not None:
            key = ArchiveKey(key_hash=f"synthetic-{row.id}", endpoint_id=EP,
                req_url="https://api.tomba.io/v1/email-finder?full_name=Example+Person&domain=example.test")
            db.add(key); await db.flush()
            db.add(ArchiveSnapshot(key_id=key.id, content_hash=f"body-{row.id}", body=json.dumps(response).encode()))
            row.archive_key_hash=key.key_hash; row.archive_content_hash=f"body-{row.id}"
            db.add(row)
        await db.commit()
        return row.id


async def test_evidence_pointers_name_their_reader_and_carry_the_media_type(clients, monkeypatch):
    call_id = await record("media", response={"data": {"email": "found@example.test"}})
    async with session_maker() as db:
        snapshot = (await db.execute(select(ArchiveSnapshot))).scalars().one()
        snapshot.media_type = "application/json"
        db.add(snapshot)
        await db.commit()
        row = await db.get(CallRecord, call_id)
    readers = []
    options = archive_bodies.read_options
    monkeypatch.setattr(archive_bodies, "read_options", lambda path: readers.append(path) or options(path))
    async with session_maker() as db:
        keymap, pointers, media = await service._evidence_pointers(db, [row], path="replay")
    pair = (keymap[row.archive_key_hash].id, row.archive_content_hash)
    assert set(pointers) == {pair} and media == {pair: "application/json"}
    assert readers == ["replay"]


async def test_evidence_uses_exact_content_and_carrier_with_repeated_requests(clients):
    answer = {"data": {"email": "found@example.test"}}
    first = await record("first", response=answer)
    repeated = await record("repeated")
    missing = await record("missing")
    no_content = await record("no-content", status=404)
    async with session_maker() as db:
        original = await db.get(CallRecord, first)
        key = (await db.execute(select(ArchiveKey).where(
            ArchiveKey.key_hash == original.archive_key_hash))).scalar_one()
        carrier = (await db.execute(select(ArchiveSnapshot).where(
            ArchiveSnapshot.key_id == key.id))).scalar_one()
        db.add(ArchiveSnapshot(key_id=key.id, version=2, content_hash=carrier.content_hash,
            body_of=carrier.id, body=None))
        db.add(ArchiveSnapshot(key_id=key.id, version=3, content_hash="different-answer",
            body=b'{"data":{"email":null}}'))
        for ident, content_hash in ((repeated, carrier.content_hash), (missing, "absent"), (no_content, None)):
            row = await db.get(CallRecord, ident)
            row.archive_key_hash = key.key_hash
            row.archive_content_hash = content_hash
            db.add(row)
        await db.commit()
        records = (await db.execute(select(CallRecord).where(
            CallRecord.id.in_([first, repeated, missing, no_content])))).scalars().all()
    evidence = await service._evidence(records)
    assert evidence[first][2] == evidence[repeated][2] == answer
    assert evidence[missing][2] is None
    assert evidence[no_content][0]["domain"] == "example.test"
    assert evidence[no_content][2] is None
    # A batch containing request metadata but no response references is still valid.
    metadata_only = await service._evidence([r for r in records if r.id == no_content])
    assert metadata_only == {no_content: evidence[no_content]}


async def test_evidence_leaves_out_a_call_whose_request_body_is_not_on_file(clients, monkeypatch):
    from treg import archive
    from treg.config import get_settings
    monkeypatch.setattr(get_settings(), "archive_max_request_body_bytes", 16)
    kept, omitted = await record("kept", response={"data": 1}), await record("omitted", response={"data": 2})
    async with session_maker() as db:
        records = (await db.execute(select(CallRecord).where(CallRecord.id.in_([kept, omitted])))).scalars().all()
        for row, body in zip(sorted(records, key=lambda r: r.id), (b'{"a": 1}', b'{"media": "' + b"a" * 64 + b'"}')):
            key = (await db.execute(select(ArchiveKey).where(ArchiveKey.key_hash == row.archive_key_hash))).scalar_one()
            key.req_body = archive._request_body_to_keep(body)
            db.add(key)
        await db.commit()
    evidence = await service._evidence(records)
    assert set(evidence) == {kept} and evidence[kept][1] == {"a": 1}


async def _evidence_of(*ids):
    async with session_maker() as db:
        rows = (await db.execute(select(CallRecord).where(CallRecord.id.in_(ids)))).scalars().all()
    return await service._evidence(rows)


@pytest.mark.parametrize("read_mode", ["db", "r2-first"])
async def test_a_corrupt_compressed_body_does_not_block_other_evidence(clients, monkeypatch, read_mode):
    from treg.config import get_settings
    monkeypatch.setattr(get_settings(), "archive_body_read_result", read_mode)
    broken = await record("broken", response={"data": {"email": "broken@example.test"}})
    async with session_maker() as db:
        snap = (await db.execute(select(ArchiveSnapshot))).scalar_one()
        snap.body, snap.enc = b"not a zlib stream", "zlib"
        db.add(snap)
        await db.commit()
    healthy = await record("healthy", response={"data": {"email": "found@example.test"}})
    evidence = await _evidence_of(broken, healthy)
    assert evidence[broken][2] is None
    assert evidence[healthy][2] == {"data": {"email": "found@example.test"}}


async def test_a_body_the_object_store_lacks_is_read_under_the_statement_limit(clients, monkeypatch):
    if session_maker.kw["bind"].dialect.name != "postgresql":
        pytest.skip("statement_timeout is PostgreSQL's")
    from treg.config import get_settings
    monkeypatch.setattr(get_settings(), "archive_body_read_result", "r2-first")
    call_id = await record("fallback", response={"data": {"email": "found@example.test"}})
    limits, stored = [], archive._snapshot_body

    async def seen(session, snapshot):
        limits.append((await session.execute(text("SHOW statement_timeout"))).scalar_one())
        return await stored(session, snapshot)

    monkeypatch.setattr(archive, "_snapshot_body", seen)
    assert (await _evidence_of(call_id))[call_id][2] == {"data": {"email": "found@example.test"}}
    assert limits == ["1min"]


async def test_the_page_serves_the_latest_complete_publication(clients):
    assert (await service.public_snapshot(session_maker))["status"] == "warming"
    # The id the retired collector gave its own rules version: a newer publication wins over it.
    former = hashlib.sha256(json.dumps(["2", "2"]).encode()).hexdigest()
    ready = {"version": 2, "status": "ready", "updated_at": "2026-01-02T00:00:00Z", "rows": [{"hits": 1}]}
    async with session_maker() as db:
        for ident, payload in {
            "latest": ready,
            former: {**ready, "updated_at": "2026-01-01T00:00:00Z", "rows": []},
            "incompatible": {**ready, "version": 1, "updated_at": "2099-01-01T00:00:00Z"},
            "unfinished": service._empty(now()),
            "blank": {},
        }.items():
            db.add(ArenaInsightState(id=ident, scan_until=now(), payload=payload))
        await db.commit()
    assert await service.public_snapshot(session_maker) == {**ready, "verification": None}
