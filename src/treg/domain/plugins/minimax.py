"""MiniMax: the hold of its speech rows, billed by the text's characters."""

from __future__ import annotations

from . import Request, at


def text_characters(request: Request) -> int:
    """Characters in the `text` to speak, at least one."""
    text = at(request.body, "text")
    return max(1, len(text)) if isinstance(text, str) else 1
