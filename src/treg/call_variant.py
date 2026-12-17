"""Call variants: `<endpoint_id>:<variant>`, read where a call enters (`/call/`, the MCP `call` tool)
and stripped there, so nothing past the entry sees anything but the endpoint id
(docs/context/architecture/policy-extensions.md, "Forwarding"). `:free` goes to the sponsored
service, except on an endpoint already priced at $0 (`application.daily_free.priced_at_zero`). That one
and the route variant (`:max`) stay on the paid path as the `X-Treg-Route` header, which a
caller may also send itself (docs/context/architecture/route-rules.md, "Route variants")."""
from __future__ import annotations

import re

SPONSORED = "free"
SPONSORED_OUTCOME = "x-treg-sponsored-outcome"
ROUTE_HEADER = "x-treg-route"
ROUTE_VARIANTS = ("max",)
# Old names still read as the variant they became (`:quality` was renamed `:max` on 2026-12-17).
ALIASES = {"quality": "max"}
ROUTE_VALUES = (*ROUTE_VARIANTS, SPONSORED)   # what `X-Treg-Route` takes; `free`: charge nothing, or refuse
VARIANTS = (SPONSORED, *ROUTE_VARIANTS)
_SEPARATOR = re.compile(r":|%3[Aa]")


def unknown(rest: str) -> str:
    """What a caller is told when `rest` names a variant this deployment does not know."""
    return (f"{rest} names a call variant this deployment does not know. A call takes at most one, "
            f"written <endpoint_id>:<variant>, where <variant> is one of: {', '.join(VARIANTS)}.")


def canonical(variant: str | None) -> str | None:
    """`variant` under its current name: an old name (`ALIASES`) reads as the one it became."""
    return ALIASES.get(variant, variant) if variant else variant


class UnknownVariant(ValueError):
    def __init__(self, rest: str) -> None:
        super().__init__(unknown(rest))


def is_route(variant: str | None) -> bool:
    """Whether `variant` picks the router's order (the paid path) rather than who pays."""
    return variant in ROUTE_VARIANTS


def route_conflict(sent: str | None, variant: str) -> str | None:
    """Why a call that writes `:<variant>` and also sends `X-Treg-Route: <sent>` is refused, or None."""
    if sent is None or canonical(sent.strip().lower()) == variant:
        return None
    return (f"The endpoint id asks for :{variant} and X-Treg-Route asks for {sent.strip()!r}; send one. "
            "Nothing was charged.")


def spell(endpoint_id: str, variant: str | None) -> str:
    """How a caller writes `endpoint_id` with `variant`: `<endpoint_id>:<variant>`, or the id alone."""
    return f"{endpoint_id}:{variant}" if variant else endpoint_id


def could_name_one(raw: str) -> bool:
    """Whether `raw` holds a separator, and so could name a variant wherever it ends up."""
    return _SEPARATOR.search(raw) is not None


def split(rest: str) -> tuple[str, str | None]:
    """`rest` without its variant, and the variant; `(rest, None)` when it names none. Only the
    endpoint-id form (one path segment, so never a URL) takes one: a colon anywhere else is the
    upstream's (`models/x:generateContent`, `https://`). `:` and `%3A`/`%3a` both separate; the
    variant itself is matched exactly, an old name (`ALIASES`) returned as its current one.
    `UnknownVariant` for any other variant, or more than one."""
    if not could_name_one(rest) or "/" in rest or "%2f" in rest.lower():
        return rest, None
    endpoint_id, *variants = _SEPARATOR.split(rest)
    if endpoint_id in ("", ".", ".."):
        return rest, None
    variant = canonical(variants[0]) if len(variants) == 1 else None
    if variant not in VARIANTS:
        raise UnknownVariant(rest)
    return endpoint_id, variant


def read(rest: str) -> tuple[str, str | None]:
    """`split`, for a reader that only reports what was asked: a variant this deployment does not
    know leaves `rest` whole, with no variant."""
    try:
        return split(rest)
    except UnknownVariant:
        return rest, None
