"""ContactOut Hashed Email's plugins (catalog schema v2, section 5): the same API as contactout.py's
hashed rows, served from its own account and key."""

from __future__ import annotations

from .contactout import profiles_matched

__all__ = ["profiles_matched"]
