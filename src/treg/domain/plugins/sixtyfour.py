"""Sixtyfour's plugins (catalog schema v2, section 5): the request shapes treg's key serves."""

from __future__ import annotations

from . import Request

_FIRST_PAGE = {"mode": "people", "persist_history": False, "page_size": 10, "max_results": 10,
               "output_shape": "raw"}


def people_search_page(request: Request) -> dict | None:
    """People search on treg's key is a bounded first page without account history, or the next page
    of one. Sixtyfour refuses a cursor sent with any other field; the first page's bounds carry over."""
    body = request.body if isinstance(request.body, dict) else {}
    if "cursor" in body:
        if not body["cursor"]:
            return {"message": "Sixtyfour's next page needs the next_cursor of the previous page.",
                    "parameter": "body.cursor"}
        extra = sorted(set(body) - {"cursor"})
        if extra:
            return {"message": "Sixtyfour takes cursor alone: omit every other field to get the next page.",
                    "parameter": f"body.{extra[0]}"}
        return None
    if not body.get("query"):
        return {"message": "Sixtyfour people search needs a query, or the cursor of a next page.",
                "parameter": "body.query"}
    for name, value in _FIRST_PAGE.items():
        actual = body.get(name)
        if actual != value or type(actual) is not type(value):
            return {"message": f"Sixtyfour shared-key people search fixes body.{name} to {value!r}.",
                    "parameter": f"body.{name}", "expected": value}
    return None
