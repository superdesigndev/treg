"""Fish Audio: the hold of its speech row, billed by the text's UTF-8 bytes."""

from __future__ import annotations

from . import Request, at


def text_bytes(request: Request) -> int:
    """UTF-8 bytes in the `text` to speak, at least one."""
    text = at(request.body, "text")
    return max(1, len(text.encode("utf-8", "surrogatepass"))) if isinstance(text, str) else 1
