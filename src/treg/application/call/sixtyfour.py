"""The Sixtyfour people searches treg's key serves."""

from __future__ import annotations

_FIRST_PAGE = {"mode": "people", "persist_history": False, "page_size": 10, "max_results": 10,
               "output_shape": "raw"}


def invalid_platform_parameter(document: dict) -> tuple[str, str] | None:
    """The refused parameter and why, or None. A search is a bounded first page without account
    history, or the next page of one: Sixtyfour refuses a cursor sent with any other field, and the
    first page's bounds carry over."""
    if "cursor" in document:
        if not document["cursor"]:
            return "body.cursor", "Sixtyfour's next page needs the next_cursor of the previous page."
        extra = sorted(set(document) - {"cursor"})
        return (f"body.{extra[0]}", "Sixtyfour takes cursor alone: omit every other field.") if extra else None
    if not document.get("query"):
        return "body.query", "Sixtyfour people search needs a query, or the cursor of a next page."
    for name, value in _FIRST_PAGE.items():
        actual = document.get(name)
        if actual != value or type(actual) is not type(value):
            return f"body.{name}", f"Sixtyfour shared-key people search fixes body.{name} to {value!r}."
    return None
