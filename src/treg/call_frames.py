"""One call as one byte string: a line of JSON about it, then its request and its answer
(docs/context/architecture/archive.md, "Call objects")."""

from __future__ import annotations

from dataclasses import dataclass
import gzip
import hashlib
import json
import re
import zlib

_MAGIC = b"TREGCALL1\n"
_GZIP_MAGIC = b"\x1f\x8b"
_SHA256 = re.compile(r"[0-9a-f]{64}")

# Fixed, and the same for writing and reading: a stored frame stays readable whatever a setting says.
MAX_HEADER_BYTES = 256 * 1024
MAX_REQUEST_BYTES = 1024 * 1024
MAX_ANSWER_BYTES = 64 * 1024 * 1024
MAX_FRAME_BYTES = len(_MAGIC) + MAX_HEADER_BYTES + 1 + MAX_REQUEST_BYTES + MAX_ANSWER_BYTES


class FrameError(ValueError):
    """`too_large`, `malformed`, `hash_mismatch` or `wrong_call`. Never quotes the frame."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True)
class Body:
    """A request or an answer. `data` is None when its bytes were left out; `size` and `sha256` are
    None too when they were never read. An empty body has `data == b""`."""

    data: bytes | None
    size: int | None
    sha256: str | None

    @classmethod
    def kept(cls, data: bytes) -> Body:
        return cls(data, len(data), hashlib.sha256(data).hexdigest())

    @classmethod
    def omitted(cls, data: bytes) -> Body:
        return cls(None, len(data), hashlib.sha256(data).hexdigest())

    @classmethod
    def unread(cls) -> Body:
        return cls(None, None, None)


@dataclass(frozen=True)
class Frame:
    org_id: int
    call_ref: str
    facts: dict
    request: Body
    answer: Body


def pack(frame: Frame) -> bytes:
    header = json.dumps({
        "org_id": frame.org_id, "call_ref": frame.call_ref, "facts": frame.facts,
        "request": _described(frame.request), "answer": _described(frame.answer),
    }, separators=(",", ":"), allow_nan=False).encode()
    request, answer = frame.request.data or b"", frame.answer.data or b""
    if len(header) > MAX_HEADER_BYTES or len(request) > MAX_REQUEST_BYTES or len(answer) > MAX_ANSWER_BYTES:
        raise FrameError("too_large")
    plain = b"".join((_MAGIC, header, b"\n", request, answer))
    packed = gzip.compress(plain, compresslevel=6, mtime=0)
    return packed if len(packed) < len(plain) else plain


def unpack(data: bytes, *, org_id: int, call_ref: str) -> Frame:
    """The frame of this very call, or FrameError."""
    plain = _gunzipped(data) if data.startswith(_GZIP_MAGIC) else data
    if len(plain) > MAX_FRAME_BYTES:
        raise FrameError("too_large")
    end = plain.find(b"\n", len(_MAGIC), len(_MAGIC) + MAX_HEADER_BYTES + 1)
    if not plain.startswith(_MAGIC) or end < 0:
        raise FrameError("malformed")
    try:
        header = json.loads(plain[len(_MAGIC):end])
        named, facts = (header["org_id"], header["call_ref"]), header["facts"]
        request, rest = _taken(header["request"], plain[end + 1:], MAX_REQUEST_BYTES)
        answer, rest = _taken(header["answer"], rest, MAX_ANSWER_BYTES)
    except (ValueError, KeyError, TypeError, RecursionError) as exc:
        raise exc if isinstance(exc, FrameError) else FrameError("malformed") from None
    if rest or type(named[0]) is not int or not isinstance(facts, dict):
        raise FrameError("malformed")
    if named != (org_id, call_ref):
        raise FrameError("wrong_call")
    return Frame(org_id, call_ref, facts, request, answer)


def _described(body: Body) -> dict:
    return {"kept": body.data is not None, "size": body.size, "sha256": body.sha256}


def _taken(described: dict, data: bytes, limit: int) -> tuple[Body, bytes]:
    kept, size, sha256 = described["kept"], described["size"], described["sha256"]
    if kept is False and size is None and sha256 is None:
        return Body.unread(), data
    if type(kept) is not bool or type(size) is not int or size < 0 or not _SHA256.fullmatch(sha256):
        raise FrameError("malformed")
    if not kept:
        return Body(None, size, sha256), data
    if size > len(data):
        raise FrameError("malformed")
    if size > limit:
        raise FrameError("too_large")
    body = Body.kept(data[:size])
    if body.sha256 != sha256:
        raise FrameError("hash_mismatch")
    return body, data[size:]


def _gunzipped(data: bytes) -> bytes:
    unzip = zlib.decompressobj(wbits=31)
    try:
        plain = unzip.decompress(data, MAX_FRAME_BYTES + 1)
    except zlib.error:
        raise FrameError("malformed") from None
    if len(plain) > MAX_FRAME_BYTES:
        raise FrameError("too_large")
    if not unzip.eof or unzip.unused_data:
        raise FrameError("malformed")
    return plain
