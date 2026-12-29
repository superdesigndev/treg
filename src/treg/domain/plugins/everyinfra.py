"""EveryInfra's synchronous, single-page social operations."""

from . import Request


# EveryInfra accepts common options outside the operation schema, including mode=async
# and limit, which can buy multiple pages in one request.
_FIELDS = frozenset({
    "keyword", "sort", "publish_time", "page_token", "url", "user_id", "item_id",
    "country", "session_id", "rating", "with_media", "shop", "language", "time_window",
    "location", "content_type", "experience_level", "job_type",
    "page", "min_price", "max_price", "tmall_only", "city", "since", "until",
})


def single_page(request: Request) -> dict | None:
    body = request.body
    if isinstance(body, dict) and body.keys() <= _FIELDS and all(
        not isinstance(value, (dict, list)) for value in body.values()
    ):
        return None
    return {"parameter": "body", "message": "EveryInfra on treg's key takes one synchronous page. "
            "Use the listed fields and send the next page token in a separate call."}
