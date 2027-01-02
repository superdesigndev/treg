"""AnyAPI: the outcome rules its rows name that the predicate cannot say."""

from __future__ import annotations

import math

from . import Answer, Request


def scrape_miss(request: Request | None, answer: Answer) -> bool:
    """A scrape that brought back no page: the target site answered an HTTP error (a 4xx or 5xx in
    `output.data.statusCode`, a number or a numeric string, is the site's error page, not the page),
    or `output.data.markdown` is null, empty or an empty list. AnyAPI returns only the formats the
    request named, so a page without `markdown` is a miss only when `html` and `rawHtml` are empty
    too. An infinite `statusCode` is never a miss, whatever the page says."""
    data = answer.body
    for key in ("output", "data"):
        data = data.get(key) if isinstance(data, dict) else None
    data = data if isinstance(data, dict) else {}
    status = data.get("statusCode")
    if isinstance(status, float) and math.isinf(status):
        return False
    try:
        failed = 400 <= int(status) <= 599
    except (TypeError, ValueError, OverflowError):
        failed = False
    page = [data["markdown"]] if "markdown" in data else [data.get("html"), data.get("rawHtml")]
    return failed or all(part in (None, "", []) for part in page)


def scrape_error(request: Request | None, answer: Answer) -> bool:
    """A 2xx error envelope (a non-null `error` or `errors`) beside a page. One beside a scrape miss
    is the miss, so it stays free."""
    body = answer.body
    enveloped = isinstance(body, dict) and (body.get("error") is not None or body.get("errors") is not None)
    return enveloped and not scrape_miss(request, answer)


def list_miss(request: Request | None, answer: Answer) -> bool:
    """A list answer that brought back no rows. While `output` is still AnyAPI's envelope (an object
    with `found` or `data`), a miss is an envelope whose `output.data` holds no non-empty list, as
    the rows' former `output.data.<rows>` absent-or-empty rules read it. The `jq` query parameter
    replaces `output` with the expression's result, and the envelope's row list goes with it; the
    top-level `items`, the number of rows the run returned, stays, so a reshaped answer is a miss
    only when `items` is 0. A body with no `output`, or a null one, has no rows and stays a miss, as
    the former absent rule read it; so does a body that is not an object."""
    body = answer.body
    if not isinstance(body, dict):
        return True
    output = body.get("output")
    if output is None:
        return True
    if isinstance(output, dict) and ("found" in output or "data" in output):
        data = output.get("data")
        rows = [v for v in data.values() if isinstance(v, list)] if isinstance(data, dict) else []
        return not any(rows)
    items = body.get("items")
    return type(items) is int and items == 0
