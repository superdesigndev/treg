"""A call's frame: what comes back is what went in, or an error that names no content."""

import gzip
import json
import os
import tracemalloc

import pytest

from treg import call_frames
from treg.call_frames import Body, Frame, FrameError, pack, unpack

REF = "0123456789abcdef" * 2
MAGIC = b"TREGCALL1\n"
ASKED, ANSWERED = Body.kept(b'{"q":"x"}'), Body.kept(b'{"ok":true}')


def _frame(request=ASKED, answer=ANSWERED, **facts) -> Frame:
    return Frame(7, REF, {"status": 200, **facts}, request, answer)


def _read(data: bytes) -> Frame:
    return unpack(data, org_id=7, call_ref=REF)


def _raw(request: bytes = b"ask", answer: bytes = b"reply", after: bytes = b"", **changes) -> bytes:
    """A frame written by hand, so a test can lie in it."""
    header = {"org_id": 7, "call_ref": REF, "facts": {},
              "request": {"kept": True, "size": len(request), "sha256": Body.kept(request).sha256},
              "answer": {"kept": True, "size": len(answer), "sha256": Body.kept(answer).sha256}}
    for path, value in changes.items():
        part, _, key = path.partition("__")
        if key:
            header[part][key] = value
        else:
            header[part] = value
    return MAGIC + json.dumps(header).encode() + b"\n" + request + answer + after


@pytest.mark.parametrize("body", [
    Body.kept(b""), Body.kept(b"\n\x00\xff" + MAGIC), Body.kept(b"x" * 100_000), Body.kept(os.urandom(5_000)),
    Body.omitted(b"not stored"), Body.omitted(b""), Body.unread()],
    ids=["empty", "binary", "compressible", "random", "omitted", "omitted-empty", "unread"])
def test_a_frame_reads_back_as_it_was_written(body):
    for frame in (_frame(request=body), _frame(answer=body), _frame(url="https://api.example.test/a?q=\n\u00e9")):
        assert _read(pack(frame)) == frame


def test_a_body_left_out_is_not_in_the_frame():
    data = pack(_frame(answer=Body.omitted(b"must not be stored")))
    assert b"must not be stored" not in (gzip.decompress(data) if data[:2] == b"\x1f\x8b" else data)


def test_the_same_call_packs_to_the_same_bytes_and_only_shrinks():
    long, noise = _frame(answer=Body.kept(b"abc" * 10_000)), _frame(answer=Body.kept(os.urandom(10_000)))
    assert pack(long) == pack(long) and len(pack(long)) < 1_000
    assert pack(noise).startswith(MAGIC)


@pytest.mark.parametrize("org_id, ref", [(8, REF), (7, REF + ":r1")])
def test_a_frame_of_another_call_is_refused(org_id, ref):
    with pytest.raises(FrameError) as refused:
        unpack(pack(_frame()), org_id=org_id, call_ref=ref)
    assert refused.value.reason == "wrong_call"


def test_the_handmade_frame_is_valid_as_it_stands():
    assert _read(_raw()).answer == Body.kept(b"reply")


def test_a_body_left_out_can_be_larger_than_any_that_is_kept():
    size = call_frames.MAX_ANSWER_BYTES + 1
    assert _read(_raw(answer=b"", answer__kept=False, answer__size=size)).answer.size == size


@pytest.mark.parametrize("data, reason", [
    (b"", "malformed"),
    (b"TREGCALL2\n{}\n", "malformed"),
    (MAGIC + b"{}", "malformed"),
    (MAGIC + b"{}\n", "malformed"),
    (MAGIC + b"[1]\n", "malformed"),
    (MAGIC + b"[" * 100_000 + b"\n", "malformed"),
    (_raw(after=b"!"), "malformed"),
    (_raw()[:-1], "malformed"),
    (_raw(facts=[]), "malformed"),
    (_raw(request=b"", request__size=-1), "malformed"),
    (_raw(request__size=True), "malformed"),
    (_raw(request__size=3.0), "malformed"),
    (_raw(org_id=True), "malformed"),
    (_raw(org_id=7.0), "malformed"),
    (_raw(request__kept=1), "malformed"),
    (_raw(request__kept=None, request__size=None, request__sha256=None), "malformed"),
    (_raw(request=b"", request__kept=False, request__size=-10), "malformed"),
    (_raw(request=b"", request__kept=False, request__size=None), "malformed"),
    (_raw(request=b"", request__kept=False, request__sha256=None), "malformed"),
    (_raw(request=b"", request__kept=False, request__sha256=[]), "malformed"),
    (_raw(request=b"", request__kept=False, request__sha256="0" * 63), "malformed"),
    (_raw(answer__sha256="0" * 64), "hash_mismatch"),
    (_raw(request__size=4, answer__size=4), "hash_mismatch"),
    (gzip.compress(_raw(), mtime=0)[:-9], "malformed"),
    (gzip.compress(_raw(), mtime=0) + b"!", "malformed"),
    (gzip.compress(_raw(), mtime=0) + gzip.compress(b"!", mtime=0), "malformed"),
    (b"\x1f\x8bnot gzip", "malformed")])
def test_a_damaged_frame_is_refused(data, reason):
    with pytest.raises(FrameError) as refused:
        _read(data)
    assert refused.value.reason == reason


@pytest.mark.parametrize("part, limit", [("request", "MAX_REQUEST_BYTES"), ("answer", "MAX_ANSWER_BYTES")])
def test_each_body_has_its_own_limit(monkeypatch, part, limit):
    monkeypatch.setattr(call_frames, limit, 100)
    assert _read(pack(_frame(**{part: Body.kept(b"x" * 100)})))
    with pytest.raises(FrameError) as refused:
        pack(_frame(**{part: Body.kept(b"x" * 101)}))
    assert refused.value.reason == "too_large"
    with pytest.raises(FrameError) as refused:
        _read(_raw(**{part: b"x" * 101}))
    assert refused.value.reason == "too_large"


def test_a_header_over_its_limit_is_refused():
    with pytest.raises(FrameError) as refused:
        pack(_frame(url="x" * call_frames.MAX_HEADER_BYTES))
    assert refused.value.reason == "too_large"


def test_a_small_object_cannot_unpack_without_a_bound(monkeypatch):
    monkeypatch.setattr(call_frames, "MAX_FRAME_BYTES", 10_000)
    bomb = gzip.compress(b"x" * 20_000_000)
    tracemalloc.start()
    try:
        with pytest.raises(FrameError) as refused:
            _read(bomb)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert refused.value.reason == "too_large" and peak < 1_000_000


def test_an_incompressible_answer_at_the_default_archive_limit_fits():
    from treg.config import Settings
    size = Settings(_env_file=None).archive_max_body_bytes
    frame = _frame(request=Body.kept(os.urandom(call_frames.MAX_REQUEST_BYTES)), answer=Body.kept(os.urandom(size)))
    data = pack(frame)
    assert size < len(data) <= call_frames.MAX_FRAME_BYTES
    assert _read(data) == frame
