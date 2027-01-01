"""Expiring call answers share hosted storage, never the host quota or cache policy."""
import asyncio
import hashlib
from datetime import timedelta

import pytest
from obstore.store import MemoryStore
from sqlalchemy import event, select, update

from conftest import statements_seen
from treg import archive, audit
from treg.application import archive_erasure, call_data_erasure, media, old_calls
from treg.application.call import service, settle
from treg.config import get_settings
from treg.domain.catalog import store as catalog_store
from treg.infra.db import session_maker
from treg.infra.object_store import ObjectStoreError, R2ObjectStore
from treg.models import CallRecord, IdempotentCall, Media, _now

from test_archive import serve  # noqa: F401
from test_archive_opt_out import _opt_out, _org_id
from test_call_data_erasure import _family, _retry, _same_question_twice, _trim
from test_call_response_limits import FETCH, GEMINI_BODY, _gemini_call, gemini, wire  # noqa: F401
from test_call_spool import BODY, _upstream
from test_marketplace_call import EP, PLATFORM_KEYS, _balance, platform_on  # noqa: F401
from test_media import PNG, _row, bucket  # noqa: F401
from test_tag_billing import _mint_agent
from test_team_accounts import team_accounts_on  # noqa: F401

MB = 1024 * 1024
TTL = 86400


async def _keep(org, ref="call", body=PNG, mime="image/png", index=None):
    return await media.keep_answer(org_id=org, call_id=ref, size=len(body), content_type=mime,
                                   body=body, ttl_s=TTL, index=index)


async def _expire(token):
    async with session_maker() as db:
        await db.execute(update(Media).where(Media.token == token).values(expires_at=_now() - timedelta(seconds=1)))
        await db.commit()


def test_names_are_stable_distinct_and_extension_safe():
    token = media.answer_token("id:r0.part")
    assert token == media.answer_token("id:r0.part")
    assert "." not in token and ":" not in token and len(token[-32:]) == 32
    assert len({media.answer_token("id:f1"), media.answer_token("id-f1"),
                media.answer_token("id", 1), media.answer_token("id")}) == 4
    assert "-f0_" in media.answer_token("id", 0)


async def test_put_precedes_row_and_duplicate_or_failed_insert_cleans_only_its_object(clients, bucket, monkeypatch):
    org = await _org_id(clients)
    st = media.store()
    original = st.put_named_stream

    async def before_publish(key, chunks, size):
        assert await _row(media.answer_token("call")) is None
        await original(key, chunks, size)
        assert await _row(media.answer_token("call")) is None

    monkeypatch.setattr(st, "put_named_stream", before_publish)
    bucket.fail = True
    with pytest.raises(ObjectStoreError):
        await _keep(org)
    assert await media.find_answer("call") is None
    bucket.fail = False
    row = await _keep(org)
    monkeypatch.setattr(st, "put_named_stream", original)
    assert row.object_key.startswith(media.ANSWER_KEY_PREFIX) and row.body is None
    assert (await _keep(org, body=b"second")).id == row.id
    assert await media.find_answer("call", org_id=org + 1) is None
    assert (await media.find_answer("call", org_id=org)).id == row.id

    def fail(*args):
        raise RuntimeError("insert failed")

    event.listen(Media, "before_insert", fail)
    try:
        with pytest.raises(RuntimeError, match="insert failed"):
            await _keep(org, "other")
    finally:
        event.remove(Media, "before_insert", fail)
    await media.drain()
    assert bucket.objects == {row.object_key: PNG}
    await _expire(row.token)
    assert await media.find_answer("call") is None
    other = await _keep(org, "other")
    await media.drain()
    assert await _row(row.token) is None and bucket.objects == {other.object_key: PNG}


@pytest.mark.parametrize("use_bucket", [False, True])
async def test_copies_never_count_against_host_quota_or_erase_hosted_files(clients, monkeypatch, request, use_bucket):
    if use_bucket:
        request.getfixturevalue("bucket")
    org = await _org_id(clients)
    base = await _keep(org)
    file = await _keep(org, index=0)
    child = await _keep(org, "call:r1")
    assert all(media.is_answer_copy(row) for row in (base, file, child))
    monkeypatch.setattr(media, "DAILY_ORG_BYTES", len(PNG))
    hosted = await media.put(org_id=org, body=PNG, content_type="image/png")
    assert not media.is_answer_copy(hosted)
    with pytest.raises(media.MediaRejected):
        await media.put(org_id=org, body=PNG, content_type="image/png")
    await media.delete_answers_for_call("call", org + 1)
    assert await media.get(base.token)
    await media.delete_answers_for_call("call", org)
    assert not await media.get(base.token) and not await media.get(file.token)
    assert await media.get(child.token)
    await media.delete_answers_for_org(org)
    assert not await media.get(child.token) and await media.get(hosted.token)
    await media.drain()


@pytest.mark.parametrize("mime,expected,disposition", [
    ("image/png", "image/png", "inline"), ("image/jpeg", "image/jpeg", "inline"),
    ("image/jpg", "image/jpg", "inline"), ("image/webp", "image/webp", "inline"),
    ("image/gif", "image/gif", "inline"), ("video/mp4", "video/mp4", "inline"),
    ("audio/mpeg", "audio/mpeg", "inline"),
    ("application/json; charset=utf-8", "application/json", 'attachment; filename="result.json"'),
    ("application/pdf", "application/pdf", 'attachment; filename="result.pdf"'),
    ("text/plain", "text/plain", 'attachment; filename="result.txt"'),
    *((mime, "application/octet-stream", 'attachment; filename="result.bin"')
      for mime in ("text/html", "image/svg+xml", "application/xml", "text/javascript",
                   "audio/mpeg\r\nSet-Cookie: x", "video/x+xml", "unknown")),
])
async def test_public_answer_is_inert_and_uncacheable(clients, mime, expected, disposition):
    row = await _keep(await _org_id(clients), mime=mime)
    path = f"/m/{row.token}.html"
    r = await clients.get(path)
    assert r.status_code == 200 and r.content == PNG
    assert r.headers["content-type"].partition(";")[0] == expected
    assert r.headers["content-disposition"] == disposition
    assert r.headers["cache-control"] == "private, no-store"
    assert r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["content-security-policy"] == "sandbox" and r.headers["x-robots-tag"] == "noindex"
    assert r.headers["accept-ranges"] == "bytes"
    head = await clients.head(path)
    assert head.status_code == 200 and not head.content and head.headers["etag"] == r.headers["etag"]
    assert int(head.headers["content-length"]) == len(PNG)


async def test_ranges_expiry_and_host_compatibility(clients):
    org = await _org_id(clients)
    row = await _keep(org)
    host = await media.put(org_id=org, body=PNG, content_type="image/png")
    for item in (row, host):
        path = f"/m/{item.token}"
        for req, start, end in (("2-5", 2, 6), ("1-", 1, len(PNG)), ("-5", len(PNG)-5, len(PNG)),
                                ("0-999", 0, len(PNG))):
            r = await clients.get(path, headers={"Range": "bytes=" + req})
            assert r.status_code == 206 and r.content == PNG[start:end]
            assert r.headers["content-range"] == f"bytes {start}-{end - 1}/{len(PNG)}"
            assert int(r.headers["content-length"]) == end - start
        for req in ("bytes=999-", "bytes=1-0", "bytes=0-1,3-5", "bytes=-0", "bad"):
            r = await clients.get(path, headers={"Range": req})
            assert r.status_code == 416 and r.headers["content-range"] == f"bytes */{len(PNG)}"
        await _expire(item.token)
        assert (await clients.get(path)).status_code == (await clients.head(path)).status_code == 404


class _Storage:
    def __init__(self, check_io):
        self.check_io = check_io
        self.backend = MemoryStore()
        self.puts = []
        self.ranges = []

    async def put_async(self, name, body, **kwargs):
        self.check_io()
        self.puts.append(kwargs)
        await self.backend.put_async(name, body, **kwargs)

    async def get_async(self, name, *, options):
        self.check_io()
        self.ranges.append(options["range"])
        return await self.backend.get_async(name, options=options)

    async def delete_async(self, name):
        self.check_io()
        await self.backend.delete_async(name)


@pytest.fixture
def streamed(bucket):
    client = _Storage(bucket._io)
    media.use_store(R2ObjectStore(client, media.ANSWER_MAX_BYTES))
    yield client
    media.use_store(None)


@pytest.mark.parametrize("object_store", [False, True])
async def test_answer_copy_event_counts_sent_bytes_for_ranges_and_whole_files(
        clients, request, posthog_events, object_store):
    if object_store:
        request.getfixturevalue("streamed")
    org = await _org_id(clients)
    ref = "a" * 32 + ":r2"
    row = await _keep(org, ref, mime="image/png; charset=binary", index=0)
    path = f"/m/{row.token}.png"
    for span, ua, fetcher, status, delivery, body in (
        (None, "Mozilla/5.0", "browser", 200, "full", PNG),
        ("bytes=0-", "curl/8", "cli", 206, "full", PNG),
        ("bytes=0-1", "Mozilla/5.0 Slackbot-LinkExpanding", "preview_bot", 206, "range", PNG[:2]),
        ("bytes=-2", "custom", "other", 206, "range", PNG[-2:]),
    ):
        headers = {"User-Agent": ua + " private-marker", "X-Forwarded-For": "192.0.2.1"}
        if span:
            headers["Range"] = span
        r = await clients.get(path, headers=headers)
        assert (r.status_code, r.content) == (status, body)
        event = (await posthog_events("answer_copy_served"))[-1]
        p = event["properties"]
        assert (p["call_ref"], p["file_index"], p["status"]) == (ref, 0, status)
        assert (p["size_bytes"], p["bytes_sent"], p["delivery"]) == (row.size, len(body), delivery)
        assert (p["fetcher"], p["content_type"], p["sample_weight"]) == (fetcher, "image/png", 1.0)
        assert p["$process_person_profile"] is False and p["$geoip_disable"] is True and "$groups" not in p
        assert all(secret not in str(event) for secret in (row.token, "private-marker", "192.0.2.1", "/m/"))
    assert (await clients.head(path)).status_code == 200
    assert (await clients.get(path, headers={"Range": "bytes=7-2"})).status_code == 416
    assert len(await posthog_events("answer_copy_served")) == 4


async def test_copy_event_only_for_validated_private_copies(clients, monkeypatch, posthog_events):
    from treg import analytics

    org = await _org_id(clients)
    ordinary = await media.put(org_id=org, body=PNG, content_type="image/png")
    for row in (ordinary, await _keep(org, "not-a-reference"), await _keep(org, "a" * 32, index=10)):
        assert (await clients.get(media.answer_url(row))).content == PNG
    assert not await posthog_events("answer_copy_served")
    row = await _keep(org, "b" * 32)
    assert (await clients.get(media.answer_url(row))).content == PNG
    event, = await posthog_events("answer_copy_served")
    assert event["properties"]["file_index"] == -1 and event["properties"]["call_ref"] == "b" * 32

    def fail(*args, **kwargs):
        raise RuntimeError("analytics failed")

    monkeypatch.setattr(analytics, "capture", fail)
    assert (await clients.get(media.answer_url(row))).content == PNG


@pytest.mark.parametrize("mode", ["send_error", "disconnect", "storage_error", "cancel"])
async def test_copy_event_counts_only_completed_sends(clients, streamed, monkeypatch, posthog_events, mode):
    from starlette.requests import ClientDisconnect, Request
    from treg.routers.media import serve_media

    row = await _keep(await _org_id(clients), "c" * 32, index=9)
    started = asyncio.Event()

    async def open_body(*args):
        async def parts():
            yield PNG[:2]
            if mode == "disconnect":
                await asyncio.Event().wait()
            if mode == "storage_error":
                raise ObjectStoreError("upstream_error")
            yield PNG[2:]
        return parts()

    async def receive():
        await started.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message.get("body") and started.is_set():
            if mode == "cancel":
                raise asyncio.CancelledError
            raise OSError("client disconnected")
        if message.get("body"):
            started.set()

    monkeypatch.setattr(media, "open_body", open_body)
    scope = {"type": "http", "method": "GET", "headers": [],
             "asgi": {"spec_version": "2.3" if mode == "disconnect" else "2.4"}}
    response = await serve_media(row.token, Request(scope))
    if mode == "disconnect":
        await asyncio.wait_for(response(scope, receive, send), 1)
    else:
        with pytest.raises({"send_error": ClientDisconnect, "storage_error": ObjectStoreError,
                            "cancel": asyncio.CancelledError}[mode]):
            await response(scope, receive, send)
    event, = await posthog_events("answer_copy_served")
    p = event["properties"]
    assert (p["status"], p["file_index"], p["bytes_sent"]) == (200, 9, 2)
    assert p["delivery"] == ("storage_error" if mode == "storage_error" else "interrupted")


async def test_copy_event_on_storage_open_failure(clients, streamed, bucket, posthog_events):
    row = await _keep(await _org_id(clients), "c" * 32)
    bucket.fail = True
    assert (await clients.get(media.answer_url(row))).status_code == 503
    bucket.fail = False
    await streamed.delete_async(row.object_key)
    assert (await clients.get(media.answer_url(row))).status_code == 404
    events = [e["properties"] for e in await posthog_events("answer_copy_served")]
    assert [(p["status"], p["delivery"], p["bytes_sent"]) for p in events] == [
        (503, "storage_error", 0), (404, "storage_error", 0)]


async def test_real_multipart_and_bounded_ranges_never_fetch_the_rest(clients, streamed):
    org = await _org_id(clients)
    await _keep(org, "single", b"x" * (8 * MB))
    assert not streamed.puts[-1]["use_multipart"]
    row = await _keep(org, body=b"x" * (8 * MB) + PNG)
    opts = streamed.puts[-1]
    assert opts["use_multipart"] and opts["chunk_size"] == 8 * MB and opts["max_concurrency"] == 1
    path = f"/m/{row.token}"
    assert (await clients.head(path)).status_code == 200 and streamed.ranges == []
    r = await clients.get(path, headers={"Range": "bytes=-5"})
    assert r.content == PNG[-5:] and streamed.ranges == [(row.size - 5, row.size)]
    streamed.ranges.clear()
    assert (await clients.get(path)).content == b"x" * (8 * MB) + PNG
    assert streamed.ranges == [(0, 4 * MB), (4 * MB, 8 * MB), (8 * MB, row.size)]
    await streamed.delete_async(row.object_key)
    assert (await clients.get(path)).status_code == 404


@pytest.mark.parametrize("mode", ["ok", "error", "disconnect", "cancel", "before_start"])
async def test_concurrent_spool_readers_release_once(clients, monkeypatch, mode):
    org = await _org_id(clients)
    released = []
    release = settle._release_spool

    def tracked(file, claimed):
        released.append(claimed)
        release(file, claimed)

    monkeypatch.setattr(settle, "_release_spool", tracked)
    response, _, size = await settle._spool_response(_upstream(BODY)[0], ("usageMetadata",))
    spool = response.spool
    copied = hashlib.sha256()
    started = asyncio.Event()
    resume = asyncio.Event()

    async def copy():
        async for part in spool.chunks():
            copied.update(part)
            started.set()
            await resume.wait()
            if mode == "error":
                raise OSError("upload failed")
            yield part

    task = media.start_answer_copy(org_id=org, call_id="call", content_type="application/json", size=size,
                                   body=copy(), release=spool.acquire(), ttl_s=TTL)
    if mode == "before_start":
        task.cancel()
    else:
        await started.wait()
    if mode == "disconnect":
        await anext(response.body_stream)
        await response.body_stream.aclose()
    else:
        relayed = hashlib.sha256()
        async for part in response.body_stream:
            relayed.update(part)
            if mode == "ok":
                resume.set()
        assert relayed.digest() == hashlib.sha256(BODY).digest()
    await response.close()
    await response.close()
    if mode in {"disconnect", "cancel", "error"}:
        assert not spool.file.closed and settle._spool_in_use == size
    if mode == "cancel":
        task.cancel()
    resume.set()
    await asyncio.gather(task, return_exceptions=True)
    await media.drain()
    if mode in {"ok", "disconnect"}:
        assert copied.digest() == hashlib.sha256(BODY).digest()
        assert task.result().body == BODY
    else:
        assert await media.find_answer("call") is None
    assert spool.file.closed and released == [size] and settle._spool_in_use == 0


async def test_upload_admission_releases_excess_readers_and_drain_waits(monkeypatch):
    resume = asyncio.Event()
    releases = []
    async def pause(**kwargs):
        await resume.wait()
    monkeypatch.setattr(media, "keep_answer", pause)
    tasks = [media.start_answer_copy(org_id=1, call_id=str(n), content_type="image/png", size=len(PNG),
                                     body=PNG, ttl_s=TTL, release=lambda: releases.append(1)) for n in range(5)]
    assert all(tasks[:4]) and tasks[4] is None and len(releases) == 1
    resume.set()
    await media.drain()
    assert len(releases) == 5 and not media._uploads


def _policy(**overrides):
    values = dict(ep={"provider": "sample", "platform": "image-gen", "cache": "forbidden"},
                  tier="platform", status=200, charged=1, size=100, content_type="application/json",
                  client_name="cli", keyed=False, opted_out=False, sponsored=False, end_user=False,
                  end_user_connection=False, failed=False)
    return service._keeps_answer(**(values | overrides))


@pytest.mark.parametrize("changes", [
    {"ep": None}, {"tier": "tool"}, {"tier": "credential"}, {"tier": "platform-overflow"},
    {"charged": 0}, {"end_user": True}, {"end_user_connection": True}, {"sponsored": True}, {"opted_out": True},
    {"size": media.ANSWER_MAX_BYTES + 1}, {"size": 0}, {"failed": True},
    {"status": 206}, {"status": 400}, {"status": 503},
    {"ep": {"platform": "image-gen", "response_retention": "forbidden"}},
    {"ep": {"platform": "image-gen", "platform_auth": "anonymous"}},
    {"ep": {"platform": "music-gen", "cache": {"mode": "forbidden"}}},
    {"ep": {"platform": "voice-gen", "provider": "restricted"}},
    {"ep": {"platform": "image-gen", "people_data": True}},
    {"ep": {"cache": "forbidden"}, "content_type": "audio/wav", "client_name": "mcp"},
])
def test_never_kept(monkeypatch, changes):
    settings = get_settings()
    monkeypatch.setattr(settings, "answer_copy_ttl_s", TTL)
    monkeypatch.setattr(settings, "no_cache_providers", "restricted")
    monkeypatch.setattr(settings, "suppression_enabled", False)
    assert _policy()
    assert not _policy(**changes)


def test_catalog_keeps_explicit_licence_ban_distinct_from_automatic_media_cache_ban(monkeypatch, tmp_path):
    monkeypatch.setattr(get_settings(), "answer_copy_ttl_s", TTL)
    source = {"id": "sample.image.generate", "platform": "image-gen"}
    allowed = catalog_store._normalize(source, "sample", tmp_path)
    assert allowed["cache"] == "forbidden" and _policy(ep=allowed)
    for cache in ("forbidden", {"mode": "forbidden"}):
        denied = catalog_store._normalize(source | {"cache": cache}, "sample", tmp_path)
        assert denied["cache"] == "forbidden" and not _policy(ep=denied)


def test_paid_generation_and_large_or_binary_matrix(monkeypatch):
    monkeypatch.setattr(get_settings(), "answer_copy_ttl_s", 0)
    assert not _policy()
    monkeypatch.setattr(get_settings(), "answer_copy_ttl_s", TTL)
    assert _policy(size=media.ANSWER_MAX_BYTES)
    assert _policy(ep={"spooled_response": True})
    assert not _policy(ep={"platform": "video-gen", "async": {"poll": "poll"}})
    ep = {"provider": "sample"}
    for mime in ("application/json", "application/problem+json", "text/plain"):
        assert not _policy(ep=ep, size=2_000_001, content_type=mime)
        for options in ({"client_name": "mcp"}, {"keyed": True}):
            assert _policy(ep=ep, size=2_000_001, content_type=mime, **options)
            assert not _policy(ep=ep, size=2_000_000, content_type=mime, **options)
    for mime in ("audio/wav", "image/png", "video/mp4", "application/pdf", "application/octet-stream"):
        assert _policy(ep=ep, content_type=mime, client_name="mcp")
        assert _policy(ep=ep, content_type=mime, size=2_000_001)
        assert not _policy(ep=ep, content_type=mime, keyed=True)


def _paid_upstream(monkeypatch, *, spooled=True, body=BODY, mime="application/json", declared=None):
    monkeypatch.setattr(get_settings(), "answer_copy_ttl_s", TTL)
    seen = []
    if spooled:
        monkeypatch.setitem(catalog_store.load().by_id[EP], "spooled_response", True)
        monkeypatch.setattr(service, "_read_evidence", _spooled_evidence)

    async def relay(*args, **kwargs):
        seen.append(1)
        upstream = _upstream(body, declared=declared)[0]
        upstream.raw_headers = ((b"content-type", mime.encode()), *upstream.raw_headers[1:])
        return upstream

    monkeypatch.setattr(service, "relay", relay)
    return seen


async def _spooled_evidence(mk, response):
    mk.spooled_evidence = ("usageMetadata",)
    return await settle._read_evidence(mk, response)


@pytest.mark.parametrize("missing", ["expired", "deleted", "object"])
async def test_paid_spool_replays_exactly_once_and_never_reruns(gemini, streamed, monkeypatch, missing):
    clients, state = gemini
    monkeypatch.setattr(get_settings(), "answer_copy_ttl_s", TTL)
    headers = {"Idempotency-Key": "paid"}
    before = await _balance(clients)
    first = await _gemini_call(clients, **headers)
    assert first.status_code == 200 and first.content == GEMINI_BODY
    cost = int(first.headers["x-treg-cost-micro"])
    ref = first.headers["x-treg-call-id"]
    assert cost > 0
    again = await _gemini_call(clients, **headers)
    assert again.status_code == 200 and again.content == GEMINI_BODY
    assert again.headers["x-treg-cost-micro"] == "0" and again.headers["x-treg-idempotent-replay"] == "true"
    assert again.headers["x-treg-original-cost-micro"] == str(cost) and again.headers["x-treg-call-id"] == ref
    assert int(again.headers["content-length"]) == len(GEMINI_BODY)
    async with session_maker() as db:
        saved = await db.scalar(select(IdempotentCall).where(IdempotentCall.call_ref == ref))
        assert saved.status == "done" and saved.response_body is None
    copy = await media.find_answer(ref)
    assert copy and copy.object_key and copy.body is None
    if missing == "expired":
        await _expire(copy.token)
    elif missing == "deleted":
        await media.delete_answers_for_call(ref)
    else:
        await streamed.delete_async(copy.object_key)
    gone = await _gemini_call(clients, **headers)
    assert gone.status_code == 410 and gone.json()["detail"]["error"] == "idempotency_response_lost"
    assert state["hits"] == 1 and await _balance(clients) == before - cost


@pytest.mark.parametrize("reason", ["disabled", "truncated", "opted_out", "forbidden", "failed_upload"])
async def test_paid_spool_without_a_copy_keeps_only_a_receipt(clients, platform_on, monkeypatch, bucket, reason):
    seen = _paid_upstream(monkeypatch, declared=len(BODY) + 7 if reason == "truncated" else None)
    if reason == "disabled":
        monkeypatch.setattr(get_settings(), "answer_copy_ttl_s", 0)
    elif reason == "opted_out":
        await _opt_out(clients, await _org_id(clients))
    elif reason == "forbidden":
        monkeypatch.setitem(catalog_store.load().by_id[EP], "response_retention", "forbidden")
    elif reason == "failed_upload":
        bucket.fail = True
    path = f"/call/{EP}?aweme_id=7"
    headers = {"Idempotency-Key": "charged"}
    first = await clients.get(path, headers=headers)
    assert first.status_code == 200 and int(first.headers["x-treg-cost-micro"]) > 0
    retry = await clients.get(path, headers=headers)
    assert retry.status_code == 410 and len(seen) == 1
    await media.drain()
    assert not bucket.objects and not await _row(media.answer_token(first.headers["x-treg-call-id"]))


@pytest.mark.parametrize("mode", ["spooled", "large", "inline", "binary"])
async def test_history_and_call_erasure(clients, platform_on, monkeypatch, streamed, mode):
    body = {"inline": b'{"usageMetadata":{},"answer":"hello"}', "binary": PNG}.get(mode, BODY)
    mime = "image/png" if mode == "binary" else "application/json"
    _paid_upstream(monkeypatch, body=body, mime=mime, spooled=mode in {"spooled", "inline"})
    if mode == "large":
        monkeypatch.setattr(get_settings(), "archive_mode", "shadow")
    if mode == "binary":
        monkeypatch.setitem(catalog_store.load().by_id[EP], "platform", "image-gen")
    org = await _org_id(clients)
    headers = {"Idempotency-Key": "history", "X-Treg-Meta": "customer=one"}
    first = await clients.get(f"/call/{EP}?aweme_id=7", headers=headers)
    assert first.status_code == 200
    await audit.drain()
    await archive.drain()
    await media.drain()
    ref = first.headers["x-treg-call-id"]
    copy = await media.find_answer(ref, org_id=org)
    assert copy is not None
    path = f"/calls/{ref}/result"
    saved = (await clients.get(path)).json()
    assert saved["stored"] and not saved["note"]
    if mode == "inline":
        assert saved["response"]["body_text"] == body.decode()
        assert (await clients.get(path + "?offset=2&limit=4")).json()["response"]["body_text"] == body[2:6].decode()
    else:
        assert saved["response"] is None and saved["download_url"] == media.answer_url(copy)
        assert saved["size_bytes"] == len(body) and saved["content_type"] == mime and saved["expires_at"]
        assert (await clients.get(saved["download_url"])).content == body
    assert (await clients.get("/calls")).json()[0]["has_result"]
    assert (await clients.get("/activity")).json()["rows"][0]["has_result"]
    assert (await clients.get(path, headers={"X-Treg-End-User": "unrelated"})).status_code == 404
    token = await _mint_agent(clients, org, "reader", role="viewer", pinned_tags={"customer": "two"})
    assert (await clients.get(path, headers={"X-Treg-Token": token})).status_code == 404
    file = await _keep(org, ref, index=2)
    plan = await call_data_erasure.dry_run(org, [ref])
    result = await call_data_erasure.execute(org, [ref], plan.fingerprint)
    assert not result.errors
    for row in (copy, file):
        assert (await clients.get(media.answer_url(row))).status_code == 404
    assert not (await clients.get(path)).json()["stored"]
    assert not (await clients.get("/calls")).json()[0]["has_result"]
    for row in (copy, file):
        assert await media.store().open_named_range(row.object_key, 0, 1) is None
    retry = await clients.get(f"/call/{EP}?aweme_id=7", headers=headers)
    assert retry.status_code == 410 and retry.json()["detail"]["error"] == "erased"


async def test_team_erasure_revokes_links_and_removes_rows(clients, bucket):
    org = await _org_id(clients)
    rows = [await _keep(org, index=i) for i in (None, 0, 1)]
    await _opt_out(clients, org)
    await archive_erasure.erase_org(org)
    for row in rows:
        assert (await clients.get(media.answer_url(row))).status_code == 404
        assert not await _row(row.token)
    assert not bucket.objects


@pytest.mark.parametrize("mode", ["complete", "partial", "no_room"])
async def test_binary_fetch_relays_the_whole_stream_but_never_keeps_a_prefix(wire, streamed, monkeypatch, mode):
    client, state = wire
    monkeypatch.setattr(get_settings(), "answer_copy_ttl_s", TTL)
    if mode == "partial":
        state["status"] = 206
    if mode == "no_room":
        monkeypatch.setattr(get_settings(), "spool_budget_bytes", MB)
    answer = await client.get(f"/call/{FETCH}?id=synthetic-task")
    assert answer.content == state["body"] and answer.status_code == state["status"]
    await media.drain()
    row = await media.find_answer(answer.headers["x-treg-call-id"])
    if mode == "complete":
        assert row and row.size == len(answer.content)
        assert (await client.get(f"/m/{row.token}")).content == answer.content
    else:
        assert row is None and not streamed.puts
    assert settle._spool_in_use == 0


async def test_cancel_after_settlement_cannot_free_the_paid_label(clients, platform_on, monkeypatch):
    seen = _paid_upstream(monkeypatch)
    saving, resume, saved = asyncio.Event(), asyncio.Event(), asyncio.Event()
    store = service._store_idempotent

    async def pause(*args, **kwargs):
        saving.set()
        await resume.wait()
        await store(*args, **kwargs)
        saved.set()

    monkeypatch.setattr(service, "_store_idempotent", pause)
    path = f"/call/{EP}?aweme_id=7"
    headers = {"Idempotency-Key": "disconnect"}
    request = asyncio.create_task(clients.get(path, headers=headers))
    try:
        await asyncio.wait_for(saving.wait(), 5)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
    finally:
        resume.set()
    await asyncio.wait_for(saved.wait(), 5)
    replay = await clients.get(path, headers=headers)
    assert replay.content == BODY and replay.headers["x-treg-cost-micro"] == "0"
    assert len(seen) == 1


@pytest.mark.parametrize("scope", ["call", "team"])
async def test_erasure_during_upload_cannot_republish_an_answer(clients, platform_on, bucket, monkeypatch, scope):
    _paid_upstream(monkeypatch)
    org = await _org_id(clients)
    started, resume = asyncio.Event(), asyncio.Event()
    upload = media.store().put_named_stream

    async def pause(*args):
        await upload(*args)
        started.set()
        await resume.wait()

    monkeypatch.setattr(media.store(), "put_named_stream", pause)
    try:
        first = await asyncio.wait_for(clients.get(f"/call/{EP}?aweme_id=7"), 5)
        ref = first.headers["x-treg-call-id"]
        await asyncio.wait_for(started.wait(), 5)
        assert bucket.objects and not await _row(media.answer_token(ref))
        await audit.drain()
        if scope == "team":
            await _opt_out(clients, org)
            await archive_erasure.erase_org(org)
        else:
            plan = await call_data_erasure.dry_run(org, [ref])
            erased = await call_data_erasure.execute(org, [ref], plan.fingerprint)
            assert not erased.errors
    finally:
        resume.set()
        await media.drain()
    assert not bucket.objects and not await _row(media.answer_token(ref))


async def test_answer_copy_uses_the_masked_bytes_and_not_upstream_credentials(clients, platform_on, monkeypatch):
    key = PLATFORM_KEYS["TIKHUB"].encode()
    body = b'{"echo":"' + key + b'","padding":"' + b'x' * 120 + b'"}'
    _paid_upstream(monkeypatch, spooled=False, body=body)
    monkeypatch.setitem(catalog_store.load().by_id[EP], "echoes_credential", True)
    monkeypatch.setattr(get_settings(), "archive_max_body_bytes", 100)
    first = await clients.get(f"/call/{EP}?aweme_id=7", headers={"Idempotency-Key": "masked"})
    assert first.status_code == 200 and key not in first.content
    copy = await media.find_answer(first.headers["x-treg-call-id"])
    assert copy is not None and copy.body == first.content


async def test_unmarked_large_copy_masks_platform_credential_without_altering_live_relay(
    clients, platform_on, monkeypatch,
):
    key = PLATFORM_KEYS["TIKHUB"].encode()
    body = b'{"echo":"' + key + b'","padding":"' + b'x' * 120 + b'"}'
    expected = body.replace(key, b"***")
    _paid_upstream(monkeypatch, spooled=False, body=body)
    monkeypatch.setattr(get_settings(), "archive_max_body_bytes", 100)
    first = await clients.get(f"/call/{EP}?aweme_id=7", headers={"Idempotency-Key": "unmarked-large"})
    assert first.status_code == 200 and first.content == body and key in first.content
    await audit.drain()
    await media.drain()
    ref = first.headers["x-treg-call-id"]
    result = (await clients.get(f"/calls/{ref}/result")).json()
    assert result["stored"] is True and result.get("download_url")
    fetched = await clients.get(result["download_url"])
    assert fetched.status_code == 200 and fetched.content == expected and key not in fetched.content
    assert int(fetched.headers["content-length"]) == len(expected)
    replay = await clients.get(f"/call/{EP}?aweme_id=7", headers={"Idempotency-Key": "unmarked-large"})
    assert replay.status_code == 410 and replay.json()["detail"]["error"] == "idempotency_response_too_large"


async def test_unmarked_spooled_copy_masks_platform_credential_across_chunk_boundary(
    clients, platform_on, monkeypatch,
):
    key = PLATFORM_KEYS["TIKHUB"].encode()
    prefix = b'{"usageMetadata":{"promptTokenCount":1,"candidatesTokenCount":1},"pad":"'
    pad_len = 65_536 - len(prefix) - (len(key) // 2)
    body = prefix + (b"a" * pad_len) + key + (b"z" * 40) + b'"}'
    expected = body.replace(key, b"***")
    _paid_upstream(monkeypatch, spooled=True, body=body)
    monkeypatch.setattr(get_settings(), "archive_max_body_bytes", 100)
    first = await clients.get(f"/call/{EP}?aweme_id=7", headers={"Idempotency-Key": "unmarked-spool"})
    assert first.status_code == 200 and first.content == body and key in first.content
    await audit.drain()
    await media.drain()
    ref = first.headers["x-treg-call-id"]
    result = (await clients.get(f"/calls/{ref}/result")).json()
    assert result["stored"] is True and result.get("download_url")
    fetched = await clients.get(result["download_url"])
    assert fetched.status_code == 200 and fetched.content == expected and key not in fetched.content
    assert int(fetched.headers["content-length"]) == len(expected)
    replay = await clients.get(f"/call/{EP}?aweme_id=7", headers={"Idempotency-Key": "unmarked-spool"})
    assert replay.status_code == 410 and replay.json()["detail"]["error"] == "idempotency_response_not_retained"


async def test_team_account_never_creates_an_answer_copy(clients, team_accounts_on, monkeypatch, bucket):
    seen = _paid_upstream(monkeypatch)
    first = await clients.get(f"/call/{EP}?aweme_id=7", headers={"Idempotency-Key": "team"})
    assert first.status_code == 200 and first.content == BODY and team_accounts_on.created
    await media.drain()
    assert not bucket.objects and not await media.find_answer(first.headers["x-treg-call-id"])
    retry = await clients.get(f"/call/{EP}?aweme_id=7", headers={"Idempotency-Key": "team"})
    assert retry.status_code == 410 and len(seen) == 1


@pytest.mark.parametrize("client_name", ["mcp", "cli"])
async def test_untyped_stream_is_binary_only_for_mcp(wire, client_name, monkeypatch):
    client, state = wire
    monkeypatch.setattr(get_settings(), "answer_copy_ttl_s", TTL)
    state.update(body=PNG, type="")
    reply = await client.get(f"/call/{FETCH}?id=synthetic-task", headers={"X-Treg-Client": client_name})
    assert reply.content == PNG and "content-type" not in reply.headers
    copy = await media.find_answer(reply.headers["x-treg-call-id"])
    if client_name == "mcp":
        assert copy and copy.content_type == "application/octet-stream" and copy.body == PNG
    else:
        assert copy is None


async def test_erasing_a_served_child_revokes_its_descendants_and_answering_parent(clients, serve, monkeypatch, bucket):
    org = await _org_id(clients)
    headers = {"Idempotency-Key": "parent"}
    parent, kids = await _family(clients, monkeypatch, headers, r0="21", r0_p1="22", r1="23")
    async with session_maker() as db:
        await db.execute(update(CallRecord).where(CallRecord.call_ref == parent).values(
            served_call_ref=kids["r0"], served_content_hash="served"))
        await db.commit()
    removed = [await _keep(org, ref, index=index)
               for ref in (parent, kids["r0"], kids["r0_p1"]) for index in (None, 0)]
    sibling = await _keep(org, kids["r1"])
    plan = await call_data_erasure.dry_run(org, [kids["r0"]])
    assert plan.parent_answer_refs == [parent] and plan.child_call_refs == [kids["r0_p1"]]
    result = await call_data_erasure.execute(org, [kids["r0"]], plan.fingerprint)
    assert not result.errors and result.replays_erased == 1
    assert bucket.objects == {sibling.object_key: PNG}
    for row in removed:
        assert not await _row(row.token)
    assert await media.find_answer(kids["r1"], org_id=org)
    retry = await clients.get(f"/call/{EP}?aweme_id=100", headers=headers)
    assert retry.status_code == 410 and retry.json()["detail"]["error"] == "erased"
    assert await _keep(org, parent, index=1) is None
    await media.drain()
    assert bucket.objects == {sibling.object_key: PNG}


@pytest.mark.parametrize("late", [False, True])
async def test_grouped_replay_erasure_keeps_copies_until_both_calls_are_named(clients, serve, monkeypatch, bucket, late):
    org = await _org_id(clients)
    kept, named = await _same_question_twice(clients, monkeypatch, trimmed=not late)
    copies = [await _keep(org, ref) for ref in (kept, named)]
    plan = await call_data_erasure.dry_run(org, [named])
    if late:
        assert not plan.errors
        original = call_data_erasure.still_unshared

        async def trim_after_plan(db, *args):
            await _trim(kept)
            return await original(db, *args)

        with monkeypatch.context() as during:
            during.setattr(call_data_erasure, "still_unshared", trim_after_plan)
            refused = await call_data_erasure.execute(org, [named], plan.fingerprint)
        assert refused.errors and kept in refused.errors[0]
    else:
        assert plan.calls_to_name_too == [kept] and plan.errors
    assert (await _retry(clients)).status_code == 200
    for row in copies:
        assert await _row(row.token)
    assert bucket.objects == {row.object_key: PNG for row in copies}
    plan = await call_data_erasure.dry_run(org, [kept, named])
    result = await call_data_erasure.execute(org, [kept, named], plan.fingerprint)
    assert not result.errors and result.replays_erased == 1 and not bucket.objects
    for row in copies:
        assert (await clients.get(media.answer_url(row))).status_code == 404
    retry = await _retry(clients)
    assert retry.status_code == 410 and retry.json()["detail"]["error"] == "erased"


async def test_old_and_recent_calls_share_one_page_lookup_and_filter_private_fields(clients, monkeypatch):
    org = await _org_id(clients)
    line = _now() - timedelta(hours=1)
    endpoint = catalog_store.load().by_id[EP]
    monkeypatch.setitem(endpoint, "provider_cost", {"path": "response.price", "hide": ["response.account"]})
    monkeypatch.setitem(endpoint, "settle", {"reported": {"path": "response.credits"}})
    monkeypatch.setattr(get_settings(), "strip_reported_charge", True)
    fields = dict(org_id=org, user_email="member@example.test", method="GET", tool_name="example",
                  path="https://example.test/result", endpoint_id=EP, credential_tier="platform",
                  status_code=200, cost_observed_micro=10, cost_charged_micro=12)
    old = CallRecord(**fields, id=1, call_ref="old", created_at=line - timedelta(seconds=1))
    async with session_maker() as db:
        db.add(CallRecord(**fields, id=2, call_ref="new"))
        await db.commit()
    await _keep(org, "old", b'{"price":3,"credits":2,"account":"private","result":1}', "application/json")
    await _keep(org, "new")

    async def older(scope, cutoff, **kwargs):
        assert cutoff == line and scope.org_id == org
        return [old]

    async def by_ref(scope, cutoff, ref, *, request_text):
        assert ref == "old" and request_text
        return (await older(scope, cutoff))[0]

    monkeypatch.setattr(old_calls, "line", lambda: line)
    monkeypatch.setattr(old_calls, "newest_by_time", older)
    monkeypatch.setattr(old_calls, "newest_by_id", older)
    monkeypatch.setattr(old_calls, "by_ref", by_ref)
    for path in ("/calls", "/activity"):
        with statements_seen() as queries:
            page = (await clients.get(path)).json()
        rows = page if path == "/calls" else page["rows"]
        assert [r["call_ref"] for r in rows] == ["new", "old"]
        assert all(r["has_result"] and r["cost_observed_micro"] is None for r in rows)
        reads = [q for q in queries if "from media " in q]
        assert len(reads) == 1 and "media.body" not in reads[0]
    path = "/calls/old/result"
    assert (await clients.get(path)).json()["response"]["body_text"] == '{"result":1}'
    with_charge = await clients.get(path, headers={"X-Treg-Keep-Reported-Charge": "true"})
    assert with_charge.json()["response"]["body_text"] == '{"credits":2,"result":1}'
    monkeypatch.setitem(endpoint, "people_data", True)
    assert not (await clients.get(path)).json()["stored"]


async def test_multipart_timeout_after_write_leaves_no_row_or_object(clients, streamed, monkeypatch):
    org = await _org_id(clients)
    original = streamed.put_async
    keys = []

    async def timeout(key, *args, **kwargs):
        await original(key, *args, **kwargs)
        keys.append(key)
        raise TimeoutError

    monkeypatch.setattr(streamed, "put_async", timeout)
    with pytest.raises(ObjectStoreError):
        await _keep(org, body=b"x" * (8 * MB + 1))
    await media.drain()
    assert not await media.find_answer("call") and len(keys) == 1
    assert await media.store().open_named_range(keys[0], 0, 1) is None


async def test_large_retry_uses_the_delivered_bytes_and_obeys_current_retention(clients, platform_on, monkeypatch):
    endpoint = catalog_store.load().by_id[EP]
    monkeypatch.setitem(endpoint, "provider_cost", {"path": "response.price", "hide": ["response.account"]})
    monkeypatch.setattr(get_settings(), "archive_max_body_bytes", 100)
    monkeypatch.setattr(get_settings(), "suppression_enabled", False)
    served = b'{"reply":"' + b"x" * 120 + b'"}'
    raw = b'{"price":0.001,"account":"private",' + served[1:]
    seen = _paid_upstream(monkeypatch, spooled=False, body=raw)
    path = f"/call/{EP}?aweme_id=7"
    headers = {"Idempotency-Key": "large", "X-Treg-Keep-Reported-Charge": "true"}
    first = await clients.get(path, headers=headers)
    assert first.status_code == 200 and first.content == served
    again = await clients.get(path, headers=headers)
    assert again.content == served and again.headers["x-treg-cost-micro"] == "0"
    await audit.drain()
    result = f"/calls/{first.headers['x-treg-call-id']}/result"
    saved = (await clients.get(result)).json()
    assert (await clients.get(saved["download_url"])).content == served
    monkeypatch.setitem(endpoint, "people_data", True)
    assert not (await clients.get(result)).json()["stored"]
    assert not (await clients.get("/calls")).json()[0]["has_result"]
    retry = await clients.get(path, headers=headers)
    assert retry.status_code == 410 and len(seen) == 1
