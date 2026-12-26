"""Apollo: the request check its person match rows name."""

from __future__ import annotations

from . import Request

# Apollo delivers these answers later, at the caller's webhook, outside the response settlement
# reads, and the phone and waterfall reveals draw credits the 1-credit hold does not cover.
_SWITCHES = ("reveal_phone_number", "poll_only", "run_waterfall_email", "run_waterfall_phone")


def _off(value: object) -> bool:
    """Every value sent is an exact `false`, Apollo's documented default."""
    values = value if isinstance(value, list) else [value]
    return all(v == "false" for v in values)


def no_webhook_options(request: Request) -> dict | None:
    """Refuse the phone, waterfall and webhook options; a switch sent as `false` passes unchanged."""
    asked = [name for name in _SWITCHES if name in request.query and not _off(request.query[name])]
    if "webhook_url" in request.query:
        asked.append("webhook_url")
    if not asked:
        return None
    return {"parameter": f"queryParams.{asked[0]}",
            "message": "Apollo phone, waterfall and webhook options are not available on the shared "
                       "key; connect your own key for them"}
