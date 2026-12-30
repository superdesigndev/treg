"""MCP answer receipts and expiring download links."""
import asyncio
import base64
import hashlib
import json
from types import SimpleNamespace

import httpx
import pytest
from pydantic_core import to_json

from conftest import stub_mcp_calls
from test_archive_opt_out import _opt_out, _org_id
from test_call_response_limits import FETCH, wire as wire
from test_marketplace_call import EP, PLATFORM_KEYS, _balance, platform_on as platform_on
from test_mcp_directory import _rpc, paired_mcp_session
from test_media import PNG, bucket as bucket
from test_media_answers import MB, TTL, _paid_upstream, streamed as streamed
from treg import archive, audit, mcp, mcp_calls, mcp_files
from treg.application import media
from treg.application.call import service, settle
from treg.config import get_settings
from treg.domain.catalog import store

ARGS = {"endpoint_id": EP, "params": {"aweme_id": "7"}}
AUDIO = {"endpoint_id": "fishaudio.tts.s2-1-pro", "body": {"text": "hello"}, "headers": {"model": "s2.1-pro"}}
VIDEO = {"endpoint_id": FETCH, "params": {"id": "synthetic-task"}}
IMAGE = PNG + b"x" * 4096


def _b64(raw):
    return base64.b64encode(raw).decode()


def _enable(monkeypatch, **factors):
    monkeypatch.setattr(get_settings(), "output_experiments", json.dumps({
        name: {"arms": {"control": 0, arm: 100}, "salt": name} for name, arm in factors.items()}))


async def _invoke(clients, name="call", args=ARGS, *, host="codex-mcp-client/1", path="/mcp/"):
    async with paired_mcp_session() as session:
        response = await _rpc(session, "tools/call", {"name": name, "arguments": args},
                              clients.headers["X-Treg-Token"], {"User-Agent": host}, path=path)
    result = response.json()["result"]
    assert "structuredContent" in result, str(result)[:500]
    structured = result["structuredContent"]
    encoded = next(block["text"] for block in result["content"] if block["type"] == "text")
    text = json.loads(encoded)
    if text.get("downloads"):
        if name == "call":
            assert encoded == to_json(text).decode()
        assert structured["downloads"] == text["downloads"]
        for reply in (text, structured):
            for field in ("body", "result"):
                if field in reply:
                    assert list(reply).index("downloads") < list(reply).index(field)
    return text, result


async def _check_file(clients, item, raw, mime):
    assert item["mime_type"] == mime and item["bytes"] == len(raw)
    assert item["expires_at"].endswith("Z")
    async with httpx.AsyncClient(transport=clients._transport) as anon:
        response = await anon.get(item["url"])
    assert response.status_code == 200
    assert hashlib.sha256(response.content).digest() == hashlib.sha256(raw).digest()


@pytest.mark.parametrize("arm", ["control", "lift"])
@pytest.mark.parametrize("encoding", ["gzip", "identity"])
async def test_rendered_bytes_are_the_uncompressed_rpc_answer(clients, platform_on, streamed, monkeypatch,
                                                           posthog_events, arm, encoding):
    raw = json.dumps({"image": _b64(IMAGE), "note": "雪" * 500}, ensure_ascii=False).encode()
    _paid_upstream(monkeypatch, body=raw, spooled=False)
    lift = 100 if arm == "lift" else 0
    monkeypatch.setattr(get_settings(), "output_experiments", json.dumps({
        "mcp_media_lift": {"arms": {"control": 100 - lift, "lift": lift}, "salt": "media"}}))
    monkeypatch.setattr(get_settings(), "mcp_answer_rendered_sample_percent", 0)
    token = clients.headers["X-Treg-Token"]
    async with paired_mcp_session() as session:
        r = await _rpc(session, "tools/call", {"name": "call", "arguments": ARGS}, token,
                       {"User-Agent": "Cursor", "Accept-Encoding": encoding})
    out = r.json()["result"]["structuredContent"]
    assert r.headers.get("content-encoding", "identity") == encoding
    if encoding == "gzip":
        assert int(r.headers["content-length"]) < len(r.content)
    event, = await posthog_events("mcp_answer_rendered")
    p = event["properties"]
    assert p["team"] == (await clients.get("/orgs")).json()[0]["slug"]
    assert (p["call_ref"], p["endpoint_id"]) == (out["call_id"], EP)
    assert p["exp_mcp_media_lift"] == arm and p["lift_eligible"] is True
    assert p["body_bytes"] == len(raw) and p["payload_bytes"] == len(r.content)
    assert p["files"] == len(out.get("downloads", [])) == int(arm == "lift")
    assert p["delivery_mode"] == ("lifted" if lift else "inline")
    assert p["sample_weight"] == 1.0 and p["$process_person_profile"] is False
    assert "$groups" not in p and p["$geoip_disable"] is True
    assert token not in str(event) and "雪" not in str(event) and "/m/" not in str(event)
    assert "payload_bytes" not in r.text


async def test_render_sampling_uses_pre_lift_size_and_base_call_ref(clients, monkeypatch, posthog_events):
    threshold = 224 * 1024
    ref = "a" * 32
    headers = {"X-Treg-Call-Id": ref + ":r2"}
    draws = []

    def draw(percent, key):
        draws.append((percent, key))
        return None if percent == 1 else 100 / percent

    monkeypatch.setattr(mcp.analytics, "sample_weight", draw)
    monkeypatch.setattr(get_settings(), "mcp_answer_rendered_sample_percent", 1)
    monkeypatch.setattr(get_settings(), "mcp_answer_rendered_large_sample_percent", 10)
    for size in (threshold - 1, threshold):
        stub_mcp_calls(monkeypatch, lambda _, n=size: httpx.Response(200, text="x" * n, headers=headers))
        await _invoke(clients)
    monkeypatch.setattr(get_settings(), "mcp_answer_rendered_sample_percent", 20)
    stub_mcp_calls(monkeypatch, lambda _: httpx.Response(200, json={"value": 1}, headers=headers))
    await _invoke(clients)
    stub_mcp_calls(monkeypatch, lambda _: httpx.Response(200, text="x" * threshold, headers=headers))
    await _invoke(clients)
    monkeypatch.setitem(store.load().by_id[EP], "platform", "image-gen")
    await _invoke(clients)
    assert draws == [(1, ref), (10, ref), (20, ref), (20, ref)]
    large, sampled, large_floored, generated = [e["properties"] for e in await posthog_events("mcp_answer_rendered")]
    assert large["body_bytes"] == threshold and large["sample_weight"] == 10.0
    assert sampled["sample_weight"] == 5.0 and sampled["lift_eligible"] is False
    assert large_floored["body_bytes"] == threshold and large_floored["sample_weight"] == 5.0
    assert generated["sample_weight"] == 1.0


async def test_render_sampling_samples_routine_call_errors_but_keeps_upstream_failures(
        clients, monkeypatch, posthog_events):
    ref = "b" * 32
    headers = {"X-Treg-Call-Id": ref + ":r1"}
    draws = []

    def draw(percent, key):
        draws.append((percent, key))
        return None if percent <= 0 else 100 / percent

    monkeypatch.setattr(mcp.analytics, "sample_weight", draw)
    monkeypatch.setattr(get_settings(), "mcp_answer_rendered_sample_percent", 0)
    monkeypatch.setattr(get_settings(), "mcp_answer_rendered_large_sample_percent", 0)
    stub_mcp_calls(monkeypatch, lambda _: httpx.Response(404, json={"detail": "missing"}, headers=headers))
    await _invoke(clients)
    monkeypatch.setattr(get_settings(), "mcp_answer_rendered_sample_percent", 20)
    stub_mcp_calls(monkeypatch, lambda _: httpx.Response(429, json={"detail": "rate limited"}, headers=headers))
    await _invoke(clients)

    monkeypatch.setattr(get_settings(), "mcp_answer_rendered_sample_percent", 0)
    stub_mcp_calls(monkeypatch, lambda _: httpx.Response(
        200, json={"error": "bad"}, headers={**headers, "X-Treg-Upstream-Failed": "expect_failed"}))
    await _invoke(clients)

    stub_mcp_calls(monkeypatch, lambda _: (
        httpx.Response(503, json={"detail": "busy", "treg_saturated": True}, headers=headers),
        {"local_saturated": True},
    ))
    await _invoke(clients)

    assert draws == [(0, ref), (20, ref)]
    sampled_err, upstream_err, saturated_err = [e["properties"] for e in await posthog_events("mcp_answer_rendered")]
    assert sampled_err["delivery_mode"] == "error" and sampled_err["sample_weight"] == 5.0
    assert upstream_err["delivery_mode"] == "inline" and upstream_err["sample_weight"] == 1.0
    assert saturated_err["delivery_mode"] == "error" and saturated_err["sample_weight"] == 1.0


@pytest.mark.parametrize("mode", ["failed", "timeout"])
async def test_render_sampling_keeps_large_json_copy_failure_when_sampling_is_off(
        clients, platform_on, monkeypatch, streamed, posthog_events, mode):
    keep, resume = media.keep_answer, asyncio.Event()

    async def upload(**kwargs):
        if mode == "failed":
            raise media.MediaUnavailable()
        await resume.wait()
        return await keep(**kwargs)

    monkeypatch.setattr(media, "keep_answer", upload)
    monkeypatch.setattr(mcp_files, "COPY_WAIT_S", .01)
    monkeypatch.setattr(get_settings(), "mcp_answer_rendered_sample_percent", 0)
    monkeypatch.setattr(get_settings(), "mcp_answer_rendered_large_sample_percent", 0)
    _paid_upstream(monkeypatch, spooled=False, body=json.dumps({"value": "a" * (2 * MB)}).encode())
    try:
        await _invoke(clients)
    finally:
        resume.set()
        await media.drain()
    event, = await posthog_events("mcp_answer_rendered")
    p = event["properties"]
    assert p["delivery_mode"] == "error" and p["sample_weight"] == 1.0 and p["files"] == 0


@pytest.mark.parametrize("status,mime,mode", [(200, "audio/mpeg", "inline"), (502, "text/plain", "error")])
async def test_call_media_rendered_even_when_routine_sampling_is_off(clients, monkeypatch, posthog_events,
                                                                   status, mime, mode):
    raw = b"a" * 8192
    monkeypatch.setattr(get_settings(), "mcp_answer_rendered_sample_percent", 0)
    stub_mcp_calls(monkeypatch, lambda _: httpx.Response(
        status, content=raw, headers={"Content-Type": mime, "X-Treg-Call-Id": "media-answer"}))
    async with paired_mcp_session() as session:
        r = await _rpc(session, "tools/call", {"name": "call_media", "arguments": AUDIO},
                       clients.headers["X-Treg-Token"])
    event, = await posthog_events("mcp_answer_rendered")
    p = event["properties"]
    assert p["payload_bytes"] == len(r.content) and p["body_bytes"] == len(raw)
    assert p["delivery_mode"] == mode and p["files"] == 0 and p["sample_weight"] == 1.0
    assert p["call_ref"] == "media-answer" and not p["lift_eligible"]


async def test_render_telemetry_failure_keeps_answer(clients, monkeypatch, posthog_events):
    stub_mcp_calls(monkeypatch, lambda _: httpx.Response(200, json={"value": 1}))
    monkeypatch.setattr(get_settings(), "mcp_answer_rendered_sample_percent", 100)

    def fail(*args, **kwargs):
        raise RuntimeError("telemetry failed")

    monkeypatch.setattr(mcp, "_capture_mcp_event", fail)
    out, _ = await _invoke(clients)
    assert out["body"] == {"value": 1}


async def test_result_download_metadata_uses_authorized_reference_only(clients, monkeypatch, posthog_events):
    ref = "d" * 32
    token = media.answer_token(ref, 3)

    async def history(*args, **kwargs):
        return 200, {"call_id": ref, "stored": True, "content_type": "image/png", "size_bytes": len(IMAGE),
                     "download_url": f"/m/{token}.png", "expires_at": "unused"}

    monkeypatch.setattr(mcp, "_call_history", history)
    await _invoke(clients, "call_result", {"call_id": "lookup-string"})
    event, = await posthog_events("mcp_call_result_called")
    p = event["properties"]
    assert p["call_ref"] == p["call_id"] == ref and p["file_indexes"] == [3]
    assert p["file_classes"] == ["image"] and token not in str(event) and "lookup-string" not in str(event)


@pytest.mark.parametrize("mime", ["audio/mpeg", "video/mp4", "image/png", "application/pdf",
                                  "application/octet-stream", "application/unknown", "application/zip", "application/gzip"])
@pytest.mark.parametrize("path", ["/mcp/", "/mcp/v2/"])
async def test_binary_call_and_history(clients, platform_on, streamed, monkeypatch, posthog_events, mime, path):
    raw = b"\xff\xfe\x00" * 8192
    _paid_upstream(monkeypatch, spooled=False, body=raw, mime=mime)
    out, result = await _invoke(clients, path=path)
    assert out["body"] == {"binary": True, "content_type": mime, "bytes": len(raw)}
    assert "downloads[0].url" in out["hint"] and "\ufffd" not in str(result)
    opaque = mime in {"application/unknown", "application/zip", "application/gzip"}
    await _check_file(clients, out["downloads"][0], raw, "application/octet-stream" if opaque else mime)
    await audit.drain()
    await archive.drain()
    saved, _ = await _invoke(clients, "call_result", {"call_id": out["call_id"]}, path=path)
    assert saved["downloads"] == out["downloads"] and "downloads" in saved["hint"]
    rendered, = await posthog_events("mcp_answer_rendered")
    p = rendered["properties"]
    assert (p["body_bytes"], p["files"], p["delivery_mode"]) == (len(raw), 1, "file")
    read, = await posthog_events("mcp_call_result_called")
    p = read["properties"]
    assert p["call_ref"] == p["call_id"] == out["call_id"]
    assert p["has_download"] is True and p["files"] == 1 and p["file_indexes"] == [-1]
    assert p["file_classes"] == [{"image/png": "image", "audio/mpeg": "audio", "video/mp4": "video",
                                  "application/pdf": "pdf"}.get(mime, "other")]
    assert saved["downloads"][0]["url"] not in str(read)


@pytest.mark.parametrize("mode", ["whole", "untyped", "too_large", "too_large_disabled", "short"])
async def test_streaming_get_closes_without_retaining_the_video(clients, wire, streamed, monkeypatch, mode):
    _, state = wire
    monkeypatch.setattr(get_settings(), "answer_copy_ttl_s", 0 if mode == "too_large_disabled" else TTL)
    if mode.startswith("too_large"):
        state["body"] = b"v" * (media.ANSWER_MAX_BYTES + 1)
    if mode == "untyped":
        state["type"] = None
    if mode == "short":
        state["missing_tail"] = 1
    original = mcp_calls._answered

    async def inspect(result, **kwargs):
        assert result.context.streaming_free_result
        reply = await original(result, **kwargs)
        assert not reply.response.content
        return reply

    monkeypatch.setattr(mcp_calls, "_answered", inspect)
    balance = await _balance(clients)
    out, _ = await _invoke(clients, args=VIDEO)
    await media.drain()
    assert await _balance(clients) == balance
    assert settle._spool_in_use == 0 and state["closes"] == 1
    if mode in {"whole", "untyped"}:
        assert len(state["sizes"]) > 1 and out["body"]["bytes"] == len(state["body"])
        await _check_file(clients, out["downloads"][0], state["body"], state["type"] or "application/octet-stream")
    else:
        assert out["status"] == 502 and not out.get("downloads") and not streamed.puts
        if mode.startswith("too_large"):
            assert "CLI or HTTP" in str(out) and "not charged" in str(out)


@pytest.mark.parametrize("host,limit", [("codex-mcp-client/1", 3 * MB), ("openai-mcp/1", 128 * 1024),
                                        ("claude-user", 128 * 1024)])
@pytest.mark.parametrize("over", [False, True])
async def test_native_audio_and_download_receipt(clients, monkeypatch, host, limit, over):
    monkeypatch.setenv("TREG_PLATFORM_KEY_FISHAUDIO", "synthetic")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "fishaudio")
    get_settings.cache_clear()
    try:
        raw = b"a" * (limit + int(over))
        _paid_upstream(monkeypatch, spooled=False, body=raw, mime="audio/mpeg")
        out, result = await _invoke(clients, "call_media", AUDIO, host=host)
        assert out.get("status") == 200, out
        assert [item["type"] for item in result["content"]] == (["text"] if over else ["audio", "text"])
        if not over:
            assert base64.b64decode(result["content"][0]["data"]) == raw
        assert len(json.dumps(out)) < 2048
        await _check_file(clients, out["downloads"][0], raw, "audio/mpeg")
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize("head,mime", [
    (b"\xff\xd8\xff", "image/jpeg"), (PNG, "image/png"), (b"GIF87a", "image/gif"), (b"GIF89a", "image/gif"),
    (b"RIFF1234WEBP", "image/webp"), (b"RIFF1234WAVE", "audio/wav"), (b"OggS", "audio/ogg"),
    (b"fLaC", "audio/flac"), (b"1234ftyp", "video/mp4"), (b"\x1a\x45\xdf\xa3", "video/webm"),
    (b"%PDF-", "application/pdf"), (b"ID3", "audio/mpeg"),
])
def test_magic_and_matching_data_uri(head, mime):
    raw = head + b"z" * 4096
    for prefix in ("", f"data:{mime};base64,"):
        assert mcp_files._decode(prefix + _b64(raw), False) == (mime, raw)
    assert mcp_files._decode("data:text/html;base64," + _b64(raw), False) is None
    assert mcp_files._decode(_b64(head), True) is None
    assert mcp_files._decode(_b64(raw)[:-2] + "!!", False) is None


@pytest.mark.parametrize("sync", [b"\xff\xfb", b"\xff\xf3", b"\xff\xf2", b"\xff\xfa"])
async def test_lift_preserves_signature_and_uses_zero_based_tokens(clients, monkeypatch, streamed, sync):
    monkeypatch.setattr(get_settings(), "answer_copy_ttl_s", TTL)
    audio = sync + b"test" * 1024
    parts = [{"inlineData": {"kind": "audio/mpeg", "data": _b64(audio)}, "thoughtSignature": _b64(audio)},
             {"text": "hello", "image": "data:image/png;base64," + _b64(IMAGE)}]
    body = {"candidates": [{"content": {"parts": parts}}], "usage": {"n": 42}, "more": [_b64(IMAGE)] * 9}
    org_id = await _org_id(clients)
    files = await mcp_files.lift(body, org_id=org_id, call_id="lift", provider="tikhub")
    assert len(files) == 10 and body["more"][-1] == _b64(IMAGE)
    assert files[0]["path"] == "candidates[0].content.parts[0].inlineData.data"
    assert files[0]["url"].endswith(f"/m/{media.answer_token('lift', 0)}.mp3")
    assert files[9]["url"].endswith(f"/m/{media.answer_token('lift', 9)}.png")
    await _check_file(clients, files[0], audio, "audio/mpeg")
    assert parts[0]["thoughtSignature"] == _b64(audio)
    assert parts[0]["inlineData"]["data"] == f"[audio/mpeg, {len(audio)} bytes: downloads[0]]"
    assert parts[1] == {"text": "hello", "image": f"[image/png, {len(IMAGE)} bytes: downloads[1]]"}
    assert body["usage"] == {"n": 42}
    await media.drain()
    await media.delete_answers_for_call("lift", org_id)
    for item in files:
        assert (await clients.get(item["url"])).status_code == 404


@pytest.mark.parametrize("host", ["claude-code/1", "codex-mcp-client/1", "Cursor", "claude-user", "openai-mcp/1",
                                  "script/1", "codex-mcp-client-proxy/1"])
async def test_lift_only_for_interactive_hosts(clients, platform_on, streamed, monkeypatch, host):
    body = {"answer": _b64(IMAGE), "usage": 11, "text": "hello"}
    _paid_upstream(monkeypatch, body=json.dumps(body).encode(), spooled=False)
    control, baseline = await _invoke(clients, host=host)
    assert control["body"] == body and "downloads" not in control
    assert "downloads" not in baseline["structuredContent"]
    _enable(monkeypatch, mcp_media_lift="lift")
    args = ARGS | {"response_fields": ["body.usage", "body.unknown"]} if host == "Cursor" else ARGS
    out, result = await _invoke(clients, args=args, host=host)
    assert out == {k: v for k, v in result["structuredContent"].items() if v is not None}
    if host in {"script/1", "codex-mcp-client-proxy/1"}:
        assert out["body"] == body and "downloads" not in out and not streamed.puts
    else:
        await _check_file(clients, out["downloads"][0], IMAGE, "image/png")
        if host == "Cursor":
            assert out["body"] == {"usage": 11} and out["projection"]["applied"]
            assert out["projection"]["missing_fields"] == ["body.unknown"]
        else:
            assert out["body"] == body | {"answer": f"[image/png, {len(IMAGE)} bytes: downloads[0]]"}


@pytest.mark.parametrize("gate", ["own_tool", "byok", "end_user", "connection", "sponsored", "opt_out",
                                  "retention", "licence", "people", "team_account", "cache", "anonymous", "off"])
async def test_policy_excludes_both_files_and_whole_copies(clients, monkeypatch, streamed, gate):
    from treg.application.call.run import CallResult
    from treg.application.call.types import CallContext, CallOptions, ClientInfo
    from test_call_spool import _upstream

    monkeypatch.setattr(get_settings(), "answer_copy_ttl_s", 0 if gate == "off" else TTL)
    monkeypatch.setattr(get_settings(), "suppression_enabled", False)
    _enable(monkeypatch, mcp_media_lift="lift")
    caller = SimpleNamespace(org_id=await _org_id(clients), org=SimpleNamespace(
        archive_opt_out_at=True if gate == "opt_out" else None))
    ctx = CallContext(SimpleNamespace(
        raw_rest=EP, caller=caller, client=ClientInfo(name="mcp", hints=""),
        options=CallOptions(end_user="person" if gate == "end_user" else None),
        sponsored=object() if gate == "sponsored" else None), "private", None)
    ep = store.load().by_id[EP]
    monkeypatch.setitem(ep, "platform", "image-gen")
    if gate == "people":
        monkeypatch.setitem(ep, "people_data", True)
    if gate == "licence":
        monkeypatch.setitem(ep, "storage_forbidden", True)
    if gate == "retention":
        monkeypatch.setitem(ep, "response_retention", "forbidden")
    if gate == "cache":
        monkeypatch.setitem(ep, "cache", {"mode": "forbidden"})
    if gate == "anonymous":
        monkeypatch.setitem(ep, "platform_auth", "anonymous")
    mk = SimpleNamespace(endpoint_id=EP, provider="tikhub",
                         tier={"own_tool": "tool", "byok": "credential"}.get(gate, "platform"),
                         team_account=gate == "team_account")
    document = {"image": _b64(IMAGE)}
    raw = json.dumps(document).encode()
    response = _upstream(raw)[0]
    assert not await service._offer_answer_copy(
        ctx, mk, response, raw, len(raw), charged=1, keyed=False,
        end_user_connection=gate == "connection", streaming=False, failed=False)
    reply = await mcp_calls._answered(CallResult(ctx, response, None))
    assert reply.answer_copy is None and reply.files_org_id is None
    out = {"call_id": ctx.call_ref, "body": reply.response.json()}
    await mcp._answer_files(out, reply, ctx=SimpleNamespace(headers={"user-agent": "Cursor"}), token="test")
    assert "downloads" not in out and out["body"] == document and not streamed.puts


@pytest.mark.parametrize("embedded", [True, False])
async def test_additional_downloads_mask_platform_credentials(clients, platform_on, monkeypatch, streamed, embedded):
    key = PLATFORM_KEYS["TIKHUB"].encode()
    raw = IMAGE + key
    upstream = json.dumps({"image": _b64(raw)}).encode() if embedded else raw
    mime = "application/json" if embedded else "application/unknown"
    _paid_upstream(monkeypatch, body=upstream, spooled=False, mime=mime)
    _enable(monkeypatch, mcp_media_lift="lift")
    out, _ = await _invoke(clients)
    await _check_file(clients, out["downloads"][0], IMAGE + b"***",
                      "image/png" if embedded else "application/octet-stream")


async def test_lift_changes_only_the_live_mcp_answer(clients, platform_on, monkeypatch, streamed):
    body = {"image": _b64(IMAGE), "usageMetadata": {}}
    raw = json.dumps(body).encode()
    seen = _paid_upstream(monkeypatch, body=raw, spooled=True)
    _enable(monkeypatch, mcp_media_lift="lift")
    args = ARGS | {"idempotency_key": "lift-replay"}
    out, _ = await _invoke(clients, args=args)
    assert "downloads[0]" in out["body"]["image"]
    await _check_file(clients, out["downloads"][0], IMAGE, "image/png")
    await media.drain()
    row = await media.find_answer(out["call_id"])
    await _check_file(clients, mcp_files.download(row), raw, "application/json")
    replay, _ = await _invoke(clients, args=args)
    assert seen == [1] and replay["replayed"] and replay["body"] == body
    assert len(streamed.puts) == 2


async def test_lift_keeps_original_base64_when_storage_fails(
        clients, platform_on, monkeypatch, streamed, posthog_events):
    body = {"image": _b64(IMAGE)}
    _paid_upstream(monkeypatch, body=json.dumps(body).encode(), spooled=False)
    _enable(monkeypatch, mcp_media_lift="lift")

    async def failed(**kwargs):
        raise media.MediaUnavailable()

    monkeypatch.setattr(media, "keep_answer", failed)
    monkeypatch.setattr(get_settings(), "mcp_answer_rendered_sample_percent", 0)
    out, _ = await _invoke(clients)
    assert out["body"] == body and "downloads" not in out
    event, = await posthog_events("mcp_answer_rendered")
    p = event["properties"]
    assert p["lift_eligible"] is True and p["sample_weight"] == 1.0
    assert p["files"] == 0 and p["delivery_mode"] == "inline"


async def test_opt_out_skips_real_mcp_file_writes(clients, platform_on, monkeypatch, streamed):
    await _opt_out(clients, await _org_id(clients))
    _enable(monkeypatch, mcp_media_lift="lift")
    for mime, raw in (("image/png", IMAGE), ("application/json", json.dumps({"image": _b64(IMAGE)}).encode())):
        _paid_upstream(monkeypatch, mime=mime, body=raw, spooled=False)
        out, _ = await _invoke(clients)
        assert out["status"] == 200 and "downloads" not in out
        if mime == "image/png":
            assert "disabled" in out["hint"]
        else:
            assert out["body"] == json.loads(raw)
    assert not streamed.puts


@pytest.mark.parametrize("mode", ["failed", "timeout"])
async def test_copy_failures_keep_the_receipt_and_never_publish_a_broken_link(
        clients, platform_on, monkeypatch, streamed, mode):
    keep, resume = media.keep_answer, asyncio.Event()

    async def upload(**kwargs):
        if mode == "failed":
            raise media.MediaUnavailable()
        await resume.wait()
        return await keep(**kwargs)

    monkeypatch.setattr(media, "keep_answer", upload)
    monkeypatch.setattr(mcp_files, "COPY_WAIT_S", .01)
    _paid_upstream(monkeypatch, mime="image/png", body=IMAGE, spooled=False)
    try:
        out, _ = await _invoke(clients)
        assert out["body"]["bytes"] == len(IMAGE) and "downloads" not in out
        assert ("call_result" if mode == "timeout" else "Could not save") in out["hint"]
    finally:
        resume.set()
        await media.drain()
    assert bool(await media.find_answer(out["call_id"])) == (mode == "timeout")


@pytest.mark.parametrize("host,limit", [("openai-mcp/1", 100_000), ("claude-user", 100_000),
                                        ("codex-mcp-client/1", 40_000), ("Cursor", None),
                                        ("claude-code/1", None), ("script/1", None)])
async def test_large_answer_thresholds_count_characters_and_keep_json(clients, monkeypatch, host, limit):
    for extra in (0, 1):
        document = {"name": "雪" * ((limit or 120_000) - len('{"name":""}') + extra)}
        response = httpx.Response(200, json=document, headers={"X-Treg-Call-Id": "long"})
        stub_mcp_calls(monkeypatch, lambda _, response=response: response)
        out, result = await _invoke(clients, host=host)
        assert out["body"] == result["structuredContent"]["body"] == document
        assert ("call_result(call_id='long', fields=" in out.get("hint", "")) == bool(limit and extra)


async def test_large_plain_text_suggests_paging_instead_of_json_fields(clients, monkeypatch):
    message = "a" * 40_001
    stub_mcp_calls(monkeypatch, lambda _: httpx.Response(200, text=message, headers={"X-Treg-Call-Id": "long"}))
    out, _ = await _invoke(clients)
    assert out["body"] == message and "page.next_offset" in out["hint"] and "fields=" not in out["hint"]


async def test_large_json_copy_stays_whole_and_history_returns_the_link(
        clients, platform_on, streamed, monkeypatch, posthog_events):
    raw = json.dumps({"value": "a" * (2 * MB)}).encode()
    _paid_upstream(monkeypatch, spooled=False, body=raw)
    out, result = await _invoke(clients)
    assert out["body"] == result["structuredContent"]["body"] == json.loads(raw)
    assert "downloads[0].url" in out["hint"] and "call_result" in out["hint"]
    await _check_file(clients, out["downloads"][0], raw, "application/json")
    await audit.drain()
    await archive.drain()
    history, _ = await _invoke(clients, "call_result", {"call_id": out["call_id"]})
    assert history["downloads"] == out["downloads"] and history["result"]["response"] is None
    rendered, = await posthog_events("mcp_answer_rendered")
    assert rendered["properties"]["delivery_mode"] == "stored"
    read, = await posthog_events("mcp_call_result_called")
    assert read["properties"]["file_classes"] == ["json"] and read["properties"]["file_indexes"] == [-1]


async def test_kept_json_keeps_outline_paging_and_projection(clients, platform_on, streamed, monkeypatch):
    raw = json.dumps({"value": "a" * 120_000, "n": 2, "usageMetadata": {}}).encode()
    _paid_upstream(monkeypatch, body=raw, spooled=True)
    out, _ = await _invoke(clients)
    await audit.drain()
    await media.drain()
    args = {"call_id": out["call_id"], "max_chars": 8000}
    first, _ = await _invoke(clients, "call_result", args)
    await _check_file(clients, first["downloads"][0], raw, "application/json")
    assert first["outline"]["root_keys"] == 3 and first["page"]["next_offset"] == 8000
    assert first["result"]["response"]["body_text"] == raw[:8000].decode()
    later, _ = await _invoke(clients, "call_result", args | {"offset": 8000})
    assert "downloads" not in later and later["result"]["response"]["body_text"] == raw[8000:16000].decode()
    projected, _ = await _invoke(clients, "call_result", args | {"fields": ["n"]})
    assert json.loads(projected["result"]["response"]["body_text"]) == {"n": 2}


@pytest.mark.parametrize("mime,raw", [("image/png", IMAGE), ("application/unknown", IMAGE),
                                      ("application/json", b'{"data":"' + b"x" * (2 * MB) + b'"}')],
                         ids=["image", "unrecognized", "json"])
async def test_replay_keeps_the_original_download(clients, platform_on, monkeypatch, streamed, mime, raw):
    seen = _paid_upstream(monkeypatch, body=raw, mime=mime, spooled=False)
    args = ARGS | {"idempotency_key": "file-replay"}
    first, _ = await _invoke(clients, args=args)
    replay, _ = await _invoke(clients, args=args)
    assert seen == [1] and replay["replayed"] and replay["cost_usd"] == 0
    assert replay["downloads"] == first["downloads"] and replay["body"] == first["body"]


async def test_replay_rechecks_current_storage_policy(clients, platform_on, monkeypatch, streamed):
    seen = _paid_upstream(monkeypatch, body=IMAGE, mime="image/png", spooled=False)
    args = ARGS | {"idempotency_key": "policy-replay"}
    first, _ = await _invoke(clients, args=args)
    assert first["downloads"]
    monkeypatch.setitem(store.load().by_id[EP], "storage_forbidden", True)
    replay, _ = await _invoke(clients, args=args)
    assert seen == [1] and replay["replayed"] and "downloads" not in replay
