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
# What `:pro` gets on a capability, in the words users ask with ("verified work emails", "direct
# dials"), and when it is worth it; a capability not named reads the general line.
_PRO_GETS = {
    "people.email.find": ("a verified work email",
                          "Use it when the user asks for verified or deliverable emails, or is about to send."),
    "people.email.find.personal": ("a verified personal email",
                                   "Use it when the user asks for verified or deliverable emails, or is about to send."),
    "people.phone.find": ("the person's own number",
                          "Use it when the user wants direct dials or mobile numbers they will actually call."),
    "people.search": ("the right people first",
                      "Use it when the list goes to outreach and a wrong person costs more than the call."),
    "people.enrich": ("the most complete, correct profile",
                      "Use it when the profile feeds outreach or a decision."),
}
_PRO_GENERAL = ("the best answer", "Use it when a wrong or missing answer costs more than the call.")
_ORDER = {"people.search": "Providers that return the most matching people for queries like this are asked "
                           "ahead of cheaper ones."}
_ORDER_GENERAL = "Providers that answer best for this kind of input are asked first, ahead of cheaper ones."
_ANSWER = {"people.email.find": "email", "people.email.find.personal": "email", "people.phone.find": "number"}
_FLASH = ("Treg Router Flash: the cheaper, faster order. On some inputs it asks fewer providers and skips "
          "the check Treg Router Pro runs, so it can cost less and find less.")


def offered_routes() -> tuple[str, ...]:
    """The route variants a catalog entry offers beside its default call: every one but `DEFAULT_ROUTE`."""
    return tuple(v for v in ROUTE_VARIANTS if v != DEFAULT_ROUTE)


def _pro_check(capability: str, verifies: list, hops: list) -> str | None:
    """What the rules' `verify` does to the answer, said only as far as every rule does it."""
    if not verifies or not any(verifies):
        return None
    if len(set(verifies)) > 1:
        return "On some inputs the answer is checked before it comes back."
    answer = _ANSWER.get(capability, "answer")
    upto = f", up to {max(hops)} providers," if hops and None not in hops else ""
    return {"strict": f"Each {answer} is checked before it comes back, and one the check calls invalid is "
                      "never returned.",
            "name": f"Each {answer} is checked against the person's name, and treg keeps asking{upto} until "
                    "one matches.",
            }.get(verifies[0], f"Each {answer} is checked, and the check's verdict comes back with it.")


def route_note(variant: str, capability: str | None = None, *, verifies: list | tuple = (),
               hops: list | tuple = ()) -> str:
    """What a catalog entry says `:<variant>` gets: for Pro, what it gets on `capability` and when to
    use it, with the check its rules (`verifies`, `max_hops` as `hops`) run said as far as all of them
    run it."""
    tail = f"Without :{variant} the call runs {NAMES[DEFAULT_ROUTE]}, the default" + (
        ", tuned for price." if DEFAULT_ROUTE == "flash" else ".")
    if variant != "pro":
        return f"{_FLASH} {tail}"
    gets, use = _PRO_GETS.get(capability or "", _PRO_GENERAL)
    check = _pro_check(capability or "", list(verifies), list(hops))
    how = check or _ORDER.get(capability or "", _ORDER_GENERAL)
    price = " The check and any further find are billed at their own price." if check else ""
    return f"{NAMES[variant]}: {gets}. {how} {use}{price} {tail}"


def route_hint(endpoint_id: str, variant: str, note: str, *, mcp: bool = False) -> str:
    """What a catalog entry's hints say about `<endpoint_id>:<variant>`: its `note`, and where the
    answer names the order that ran (over MCP the receipt, not a header)."""
    names = ("The receipt's route_variant names the order that ran." if mcp
             else "X-Treg-Route-Variant names the order that ran.")
    return f'"{endpoint_id}:{variant}" runs {note} {names}'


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
