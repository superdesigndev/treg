"""`POST /media` hosts a reference file for a vendor to fetch; `GET /m/{token}[.ext]` serves it."""
import hashlib
import re

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import StreamingResponse

from ..application import media as media_app
from ..config import get_settings
from ..domain.identity.access import Caller, require_member
from .responses.meta import HostedMedia

app = APIRouter()


@app.post("/media", status_code=201, response_model=HostedMedia)
async def host_media(request: Request, caller: Caller = Depends(require_member)) -> dict:
    """Raw body in, public URL out. The Content-Type header names the media type; there is no
    multipart wrapper because the CLI and an agent's HTTP client both send bytes more simply."""
    # Refuse before buffering: no body-size middleware exists, so a declared or streamed body past
    # the cap must never reach worker RAM in full.
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > media_app.MAX_BYTES:
        raise HTTPException(status_code=413, detail=f"file is {declared} bytes; the cap is {media_app.MAX_BYTES}")
    chunks, total = [], 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > media_app.MAX_BYTES:
            raise HTTPException(status_code=413, detail=f"file exceeds the {media_app.MAX_BYTES}-byte cap")
        chunks.append(chunk)
    try:
        row = await media_app.put(org_id=caller.org_id, body=b"".join(chunks),
                                  content_type=request.headers.get("content-type", ""))
    except media_app.MediaRejected as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail) from None
    # Path ends in a content-type extension so vendors that check the URL suffix (not
    # Content-Type) accept the reference. The token itself stays extensionless in storage.
    url = f"{get_settings().public_url.rstrip('/')}/m/{row.token}{media_app.extension_for(row.content_type)}"
    return {"url": url, "token": row.token, "content_type": row.content_type, "size": row.size,
            "expires_at": row.expires_at.isoformat() + "Z"}


def _range(value: str, size: int) -> tuple[int, int] | None:
    """One HTTP byte range, converted to a half-open slice."""
    match = re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", value.strip(), re.I)
    if not match:
        return None
    first, last = match.groups()
    if not first:
        start, end = max(0, size - int(last or 0)), size
    else:
        start, end = int(first), min(size, int(last) + 1) if last else size
    return (start, end) if start < end else None


def _answer_type(ctype: str) -> tuple[str, str]:
    if ctype in {"image/png", "image/jpeg", "image/jpg", "image/gif", "image/webp"} or (
            re.fullmatch(r"(?:audio|video)/[a-z0-9][a-z0-9.+_-]*", ctype)
            and not ctype.endswith("+xml")):
        return ctype, "inline"
    if ctype in {"application/json", "application/pdf", "text/plain"}:
        return ctype, f'attachment; filename="result{media_app.extension_for(ctype)}"'
    return "application/octet-stream", 'attachment; filename="result.bin"'


@app.get("/m/{token}", include_in_schema=False)
async def serve_media(token: str, request: Request) -> Response:
    """The URL is the capability. An optional extension never determines the served type."""
    head = request.method == "HEAD"
    row = await media_app.get(media_app.token_from_path(token), metadata_only=head)
    if row is None:
        raise HTTPException(status_code=404, detail="no such media, or it expired")
    etag = hashlib.sha256(f"{row.token}:{row.size}".encode()).hexdigest()
    ctype = row.content_type
    headers = {"Cache-Control": "public, max-age=3600", "Accept-Ranges": "bytes", "ETag": f'"{etag}"',
               "X-Robots-Tag": "noindex", "Content-Disposition": "inline",
               "Content-Security-Policy": "sandbox", "X-Content-Type-Options": "nosniff"}
    if media_app.is_answer_copy(row):
        ctype, disposition = _answer_type(ctype)
        headers.update({"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer",
                        "Content-Disposition": disposition})
    start, end, status = 0, row.size, 200
    ranges = request.headers.getlist("range")
    if ranges and not head and request.headers.get("if-range", headers["ETag"]) == headers["ETag"]:
        span = _range(ranges[0], row.size) if len(ranges) == 1 else None
        if span is None:
            headers["Content-Range"] = f"bytes */{row.size}"
            return Response(status_code=416, headers=headers)
        start, end = span
        status = 206
        headers["Content-Range"] = f"bytes {start}-{end - 1}/{row.size}"
    headers["Content-Length"] = str(end - start)
    if head or row.object_key is None:
        return Response(content=None if head else row.body[start:end], status_code=status,
                        media_type=ctype, headers=headers)
    try:
        chunks = await media_app.open_body(row, start, end if status == 206 else None)
    except media_app.MediaUnavailable:
        raise HTTPException(status_code=503, detail="media storage is unavailable; try again",
                            headers={"Retry-After": "5"}) from None
    if chunks is None:
        raise HTTPException(status_code=404, detail="no such media, or it expired")
    return StreamingResponse(chunks, status_code=status, media_type=ctype, headers=headers)
