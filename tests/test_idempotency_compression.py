"""A retry copy stored compressed replays the exact bytes the caller was first sent."""
import json

import pytest
from sqlmodel import select

from treg import archive
from treg.application.call import idempotency
from treg.config import get_settings
from treg.infra.db import session_maker
from treg.models import IdempotentCall
from test_caller_response_redaction import EP, PLATFORM_KEY, _vendor, echoing, platform_on  # noqa: F401
from test_marketplace_call import _balance, _seed_answer

ANSWER = json.dumps({"comments": [{"cid": str(i), "text": "a fine video, would watch again", "digg_count": i}
                                  for i in range(60)], "cursor": 60, "has_more": 1}).encode()


@pytest.fixture
def compress(monkeypatch):
    monkeypatch.setattr(get_settings(), "idempotency_compress", True)


async def _row(key: str) -> IdempotentCall:
    async with session_maker() as db:
        return (await db.execute(select(IdempotentCall).where(IdempotentCall.key == key))).scalar_one()


async def _call(clients, key: str):
    return await clients.get(f"/call/{EP}?aweme_id=7", headers={"Idempotency-Key": key})


async def test_a_compressed_copy_replays_byte_for_byte_and_charges_nothing(clients, platform_on, compress,
                                                                           monkeypatch):
    seen = _vendor(monkeypatch, lambda request: ANSWER)
    live = await _call(clients, "packed")
    assert live.status_code == 200 and live.content == ANSWER
    row = await _row("packed")
    assert row.response_encoding == "zlib" and len(row.response_body) < len(ANSWER) // 3
    before = await _balance(clients)
    replay = await _call(clients, "packed")
    assert replay.status_code == 200 and replay.content == ANSWER
    assert replay.headers["X-Treg-Idempotent-Replay"] == "true"
    assert replay.headers["X-Treg-Call-Id"] == live.headers["X-Treg-Call-Id"]
    assert await _balance(clients) == before and len(seen) == 1


async def test_with_the_switch_off_the_copy_is_stored_as_sent(clients, platform_on, monkeypatch):
    _vendor(monkeypatch, lambda request: ANSWER)
    assert (await _call(clients, "plain")).status_code == 200
    row = await _row("plain")
    assert (row.response_encoding, row.response_body) == (None, ANSWER)
    assert (await _call(clients, "plain")).content == ANSWER


async def test_a_short_answer_is_kept_as_sent(clients, platform_on, compress, monkeypatch):
    _vendor(monkeypatch, lambda request: b'{"comments":[]}')
    assert (await _call(clients, "short")).status_code == 200
    row = await _row("short")
    assert (row.response_encoding, row.response_body) == (None, b'{"comments":[]}')


async def test_rows_written_before_compression_still_replay(clients, platform_on, compress):
    await _seed_answer(clients, "legacy", body=ANSWER)
    replay = await _call(clients, "legacy")
    assert replay.status_code == 200 and replay.content == ANSWER


async def test_a_masked_answer_is_replayed_masked(clients, platform_on, compress, echoing, monkeypatch):
    def quoting(request):
        return ANSWER[:-1] + b',"next":"https://api.tikhub.io/x?token=' + PLATFORM_KEY.encode() + b'"}'

    _vendor(monkeypatch, quoting)
    live = await _call(clients, "masked")
    assert live.status_code == 200 and PLATFORM_KEY.encode() not in live.content
    assert live.json()["next"].endswith("token=***")
    row = await _row("masked")
    assert row.response_encoding == "zlib"
    assert PLATFORM_KEY.encode() not in archive.unpack_body(row.response_body, row.response_encoding)
    replay = await _call(clients, "masked")
    assert replay.headers["X-Treg-Idempotent-Replay"] == "true" and replay.content == live.content


async def test_a_large_answer_is_packed_off_the_loop_and_replays_whole(clients, platform_on, compress,
                                                                       monkeypatch):
    big = b'{"rows":[' + b",".join(b'{"n":%d,"t":"%s"}' % (i, b"z" * 90) for i in range(2000)) + b"]}"
    assert len(big) > idempotency._PACK_INLINE_MAX_BYTES
    _vendor(monkeypatch, lambda request: big)
    assert (await _call(clients, "big")).content == big
    assert (await _row("big")).response_encoding == "zlib"
    assert (await _call(clients, "big")).content == big


async def test_an_answer_over_the_size_limit_keeps_its_410_note(clients, platform_on, compress, monkeypatch):
    monkeypatch.setattr(get_settings(), "archive_max_body_bytes", len(ANSWER) - 1)
    _vendor(monkeypatch, lambda request: ANSWER)
    assert (await _call(clients, "too-big")).content == ANSWER
    replay = await _call(clients, "too-big")
    assert replay.status_code == 410
    assert replay.json()["detail"]["error"] == "idempotency_response_too_large"
    assert replay.json()["detail"]["size_bytes"] == len(ANSWER)


async def test_an_unreadable_copy_answers_410_and_never_runs_again(clients, platform_on, compress, monkeypatch):
    seen = _vendor(monkeypatch, lambda request: ANSWER)
    live = await _call(clients, "broken")
    async with session_maker() as db:
        row = (await db.execute(select(IdempotentCall).where(IdempotentCall.key == "broken"))).scalar_one()
        row.response_body = b"not zlib at all"
        await db.commit()
    before = await _balance(clients)
    replay = await _call(clients, "broken")
    assert replay.status_code == 410
    detail = replay.json()["detail"]
    assert detail["error"] == "idempotency_response_lost"
    assert detail["call_id"] == live.headers["X-Treg-Call-Id"] and detail["charged_micro"] > 0
    assert await _balance(clients) == before and len(seen) == 1
