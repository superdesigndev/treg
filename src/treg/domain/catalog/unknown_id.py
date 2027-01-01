"""What to search for when an id is not in the catalog: the one suggestion the JSON and text refusals share."""

from __future__ import annotations

import shlex

CODE = "unknown_endpoint"


def search_command(endpoint_id: str) -> str:
    """The whole id minus its provider, as words: the last segment alone matches half the catalog."""
    words = " ".join(endpoint_id.split(".")[1:] or [endpoint_id]).replace("-", " ").replace("_", " ").strip()
    return f"treg catalog search {shlex.quote(words or endpoint_id)}"
