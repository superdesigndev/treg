"""Call variants: `<endpoint_id>:<variant>`, read where a call enters (`/call/`, the MCP `call` tool)
and stripped there, so nothing past the entry sees anything but the endpoint id
(docs/context/architecture/policy-extensions.md, "Forwarding"). `:free` goes to the sponsored
service, except on an endpoint already priced at $0 (`application.daily_free.priced_at_zero`). That one
and the route variants (`:pro`, `:flash`) stay on the paid path as the `X-Treg-Route` header, which a
caller may also send itself (docs/context/architecture/route-rules.md, "Route variants")."""
from __future__ import annotations

import re

SPONSORED = "free"
SPONSORED_OUTCOME = "x-treg-sponsored-outcome"
ROUTE_HEADER = "x-treg-route"
ROUTE_VARIANTS = ("pro", "flash")
# The route variant a call that asks for none gets: its rules are the ones without a variant.
DEFAULT_ROUTE = "flash"
ROUTE_VALUES = (*ROUTE_VARIANTS, SPONSORED)   # what `X-Treg-Route` takes; `free`: charge nothing, or refuse
VARIANTS = (SPONSORED, *ROUTE_VARIANTS)
_SEPARATOR = re.compile(r":|%3[Aa]")


NAMES = {"pro": "Treg Router Pro", "flash": "Treg Router Flash"}
# What each route variant does, beside the other one, on the inputs where they differ.
_DOES = {"pro": ("the order published for the best answer on some inputs. It may ask more providers and "
                 "check the answer, so it can cost more and take longer"),
         "flash": ("the cheaper, faster order. On some inputs it asks fewer providers and skips the check "
                   "Treg Router Pro runs, so it can cost less and find less")}
_SHORT = {"pro": "more providers and checks on some inputs; can cost more and take longer",
          "flash": "fewer providers and no check on some inputs; cheaper and faster, can find less"}


def offered_routes() -> tuple[str, ...]:
    """The route variants a catalog entry offers beside its default call: every one but `DEFAULT_ROUTE`."""
    return tuple(v for v in ROUTE_VARIANTS if v != DEFAULT_ROUTE)


def route_hint(endpoint_id: str, variant: str, *, mcp: bool = False) -> str:
    """What a catalog entry says about `<endpoint_id>:<variant>` where the published rules make it
    differ from the default call; over MCP the receipt, not a header, names the order that ran."""
    return (f'"{endpoint_id}:{variant}" runs {NAMES[variant]}: {_DOES[variant]}. Other inputs, and '
            f'"{endpoint_id}" with no suffix (or :{DEFAULT_ROUTE}), run {NAMES[DEFAULT_ROUTE]}, the default. '
            + ("The receipt's route_variant names the order that ran." if mcp
               else "X-Treg-Route-Variant names the order that ran."))


def route_note(variant: str) -> str:
    """The one line `treg catalog get` prints beside `call_<variant>`."""
    return (f"{NAMES[variant]}: {_SHORT[variant]}. Without :{variant} the call runs "
            f"{NAMES[DEFAULT_ROUTE]}, the default")


def unknown(rest: str) -> str:
    """What a caller is told when `rest` names a variant this deployment does not know."""
    return (f"{rest} names a call variant this deployment does not know. A call takes at most one, "
            f"written <endpoint_id>:<variant>, where <variant> is one of: {', '.join(VARIANTS)}.")


class UnknownVariant(ValueError):
    def __init__(self, rest: str) -> None:
        super().__init__(unknown(rest))


def is_route(variant: str | None) -> bool:
    """Whether `variant` picks the router's order (the paid path) rather than who pays."""
    return variant in ROUTE_VARIANTS


def route_conflict(sent: str | None, variant: str) -> str | None:
    """Why a call that writes `:<variant>` and also sends `X-Treg-Route: <sent>` is refused, or None."""
    if sent is None or sent.strip().lower() == variant:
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
    variant itself is matched exactly. `UnknownVariant` for any other variant, or more than one."""
    if not could_name_one(rest) or "/" in rest or "%2f" in rest.lower():
        return rest, None
    endpoint_id, *variants = _SEPARATOR.split(rest)
    if endpoint_id in ("", ".", ".."):
        return rest, None
    if len(variants) != 1 or variants[0] not in VARIANTS:
        raise UnknownVariant(rest)
    return endpoint_id, variants[0]


def read(rest: str) -> tuple[str, str | None]:
    """`split`, for a reader that only reports what was asked: a variant this deployment does not
    know leaves `rest` whole, with no variant."""
    try:
        return split(rest)
    except UnknownVariant:
        return rest, None
