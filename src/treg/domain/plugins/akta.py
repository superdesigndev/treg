"""Akta: the hold of its rows whose `limit` takes values a row range would refuse: 0 is the
documented default of product reviews, and jobs and posts document no maximum. The call settles at
the credits the answer reports."""

from __future__ import annotations

from . import Request


def _asked(request: Request, default: int, most: int) -> int:
    """The `limit` sent, held at `most`; `default` when it is absent, 0 or not a number."""
    raw = str(request.query.get("limit", "")).strip()
    return min(int(raw), most) if raw.isascii() and raw.isdigit() and int(raw) else default


def product_reviews_held(request: Request) -> int:
    return _asked(request, 1, 50)


def listings_held(request: Request) -> int:
    return _asked(request, 10, 100)
