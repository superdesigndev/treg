"""Download receipts for answer copies and embedded media in an MCP JSON reply."""
from __future__ import annotations

import asyncio
import base64
import binascii
import json
import re
from typing import NotRequired, TypedDict

from .application import media as media_app
from .application.call.evidence import platform_answer_mask
from .config import get_settings
from .models import Media

COPY_WAIT_S = 20.0
_MIN_BYTES = 4096
_MAX_FILES = 10
_MAGIC = {
    b"\x89PNG\r\n\x1a\n": "image/png", b"\xff\xd8\xff": "image/jpeg",
    b"GIF87a": "image/gif", b"GIF89a": "image/gif", b"OggS": "audio/ogg",
    b"fLaC": "audio/flac", b"ID3": "audio/mpeg", b"\x1a\x45\xdf\xa3": "video/webm",
    b"%PDF-": "application/pdf",
}


class DownloadOut(TypedDict):
    url: str
    mime_type: str
    bytes: int
    expires_at: str
    path: NotRequired[str | None]


def download(row: Media) -> DownloadOut:
    return {"url": media_app.answer_url(row), "mime_type": row.content_type, "bytes": row.size,
            "expires_at": row.expires_at.isoformat() + "Z"}


def _mime(head: bytes, audio: bool) -> str | None:
    if head.startswith(b"RIFF"):
        return {b"WEBP": "image/webp", b"WAVE": "audio/wav"}.get(head[8:12])
    if head[4:8] == b"ftyp":
        return "video/mp4"
    if audio and head.startswith((b"\xff\xfb", b"\xff\xf3", b"\xff\xf2", b"\xff\xfa")):
        return "audio/mpeg"
    return next((mime for magic, mime in _MAGIC.items() if head.startswith(magic)), None)


def _signature(value: str, audio: bool) -> tuple[str, int] | None:
    if len(value) < _MIN_BYTES * 4 // 3:
        return None
    uri = re.match(r"data:([\w.+-]+/[\w.+-]+);base64,", value, re.I)
    start = uri.end() if uri else 0
    try:
        mime = _mime(base64.b64decode(value[start:start + 16], validate=True), audio)
        if not mime:
            return None
        if uri:
            declared = uri[1].lower()
            if {"image/jpg": "image/jpeg", "audio/mp3": "audio/mpeg",
                    "audio/x-wav": "audio/wav"}.get(declared, declared) != mime:
                return None
        return mime, start
    except (ValueError, binascii.Error):
        return None


def _decode(value: str, audio: bool) -> tuple[str, bytes] | None:
    candidate = _signature(value, audio)
    if candidate is None:
        return None
    mime, start = candidate
    try:
        raw = base64.b64decode(value[start:], validate=True)
    except (ValueError, binascii.Error):
        return None
    return (mime, raw) if _MIN_BYTES <= len(raw) <= media_app.ANSWER_MAX_BYTES else None


def _strings(node, path="", depth=0):
    if depth > 64 or not isinstance(node, (dict, list)):
        return
    obj = isinstance(node, dict)
    audio = obj and any(isinstance(v, str) and re.fullmatch(r"audio/[\w.+-]+(?:;.*)?", v, re.I)
                        for v in node.values())
    for key, value in (node.items() if obj else enumerate(node)):
        if not isinstance(value, (dict, list)) and not (isinstance(value, str) and len(value) >= _MIN_BYTES):
            continue
        if obj and key.isidentifier():
            child = f"{path}.{key}" if path else key
        else:
            child = f"{path}[{json.dumps(key, ensure_ascii=False)}]"
        if isinstance(value, str):
            yield node, key, child, audio
        else:
            yield from _strings(value, child, depth + 1)


def lift_eligible(body, body_bytes: int) -> bool:
    """Recognize a candidate by signature and encoded size, without decoding a whole file."""
    if body_bytes < _MIN_BYTES * 4 // 3:
        return False
    for parent, key, _, audio in _strings(body):
        value = parent[key]
        if candidate := _signature(value, audio):
            length = len(value) - candidate[1]
            padding = int(value.endswith("=")) + int(value.endswith("=="))
            if length % 4 == 0 and _MIN_BYTES <= length // 4 * 3 - padding <= media_app.ANSWER_MAX_BYTES:
                return True
    return False


async def lift(body, *, org_id: int, call_id: str, provider: str) -> list[DownloadOut]:
    """Only replace a value in the parsed MCP body after its private copy has a URL."""
    files: list[DownloadOut] = []
    ttl = get_settings().answer_copy_ttl_s
    if ttl <= 0:
        return files
    mask = platform_answer_mask(provider)
    try:
        async with asyncio.timeout(COPY_WAIT_S):
            for parent, key, path, audio in _strings(body):
                value = parent[key]
                decoded = (await asyncio.to_thread(_decode, value, audio) if len(value) > 256 * 1024
                           else _decode(value, audio))
                if decoded is None:
                    continue
                mime, raw = decoded
                raw = mask.mask(raw)
                idx = len(files)
                task = media_app.start_answer_copy(
                    org_id=org_id, call_id=call_id, content_type=mime, size=len(raw),
                    body=raw, ttl_s=ttl, index=idx)
                if not task or not (row := await asyncio.shield(task)):
                    break
                item = download(row)
                item["path"] = mask.mask(path.encode()).decode()
                files.append(item)
                parent[key] = f"[{mime}, {len(raw)} bytes: downloads[{idx}]]"
                if len(files) == _MAX_FILES:
                    break
    except TimeoutError:
        pass
    return files
