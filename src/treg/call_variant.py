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
# The route variant a paid call that names none runs (`route._default_route`). A free call (`:free`,
# `X-Treg-Route: free`) names none and runs the base rules.
DEFAULT_ROUTE = "pro"
# The variant the rules without a variant are: what a variant with no rule of its own for the call
# falls back to, and what a free call runs.
BASE_ROUTE = "flash"
ROUTE_VALUES = (*ROUTE_VARIANTS, SPONSORED)   # what `X-Treg-Route` takes; `free`: charge nothing, or refuse
VARIANTS = (SPONSORED, *ROUTE_VARIANTS)
_SEPARATOR = re.compile(r":|%3[Aa]")


NAMES = {"pro": "Treg Router Pro", "flash": "Treg Router Flash"}
# What `:pro` gets on a capability, in the words users ask with ("verified work emails", "direct
# dials"), and when it is worth it: (with a check, without one) each, as its rules run one or not.
# A capability not named reads the general lines.
_EMAIL_USE = ("Use it when the user asks for verified or deliverable emails, or is about to send.",
              "Use it when a wrong email costs more than the call.")
_PRO_GETS = {
    "people.email.find": (("a verified work email", "the work email most likely to be right"), _EMAIL_USE),
    "people.email.find.personal": (("a verified personal email", "the personal email most likely to be right"),
                                   _EMAIL_USE),
    "people.phone.find": (("the person's own number", "the number most likely to be the person's"),
                          ("Use it when the user wants direct dials or mobile numbers they will actually call.",) * 2),
    "people.search": (("the right people first",) * 2,
                      ("Use it when the list goes to outreach and a wrong person costs more than the call.",) * 2),
    "people.enrich": (("the most complete, correct profile",) * 2,
                      ("Use it when the profile feeds outreach or a decision.",) * 2),
    "companies.enrich": (("the most complete, correct company profile",) * 2,
                         ("Use it when the profile feeds account research, scoring or a decision.",) * 2),
    "companies.jobs.search": (("better job matches",) * 2,
                              ("Use it when you will act on the list and a wrong job costs more than the call.",) * 2),
}
_PRO_GENERAL = (("the best answer",) * 2, ("Use it when a wrong or missing answer costs more than the call.",) * 2)
_ORDER = {"people.search": "Providers that return the most matching people for queries like this are asked "
                           "ahead of cheaper ones."}
_ORDER_GENERAL = "Providers that answer best for this kind of input are asked first, ahead of cheaper ones."
_ANSWER = {"people.email.find": "email", "people.email.find.personal": "email", "people.phone.find": "number"}
_FLASH_USE = "Use it for bulk or exploratory lookups where price matters more than"


def offered_routes() -> tuple[str, ...]:
    """The route variants a catalog entry offers beside its default call: every one but `DEFAULT_ROUTE`."""
    return tuple(v for v in ROUTE_VARIANTS if v != DEFAULT_ROUTE)


def _pro_check(capability: str, verifies: list, hops: list) -> str | None:
    """What the rules' `verify` does to the answer, said only as far as every rule does it."""
    if not verifies or not any(verifies):
        return None
    if len(set(verifies)) > 1:
        return "On some of them the answer is checked before it comes back."
    answer = _ANSWER.get(capability, "answer")
    upto = f", up to {max(hops)} providers," if hops and None not in hops else ""
    unrun = f" If the check cannot run, the {answer} comes back with _treg.verification saying so."
    return {"strict": f"Each {answer} is checked, and only one the check calls valid is returned; treg keeps "
                      f"asking{upto} past the rest.{unrun}",
            "name": f"Each {answer} is checked against the person's name, and one that does not match is "
                    f"skipped; treg keeps asking{upto} until one does.{unrun}",
            }.get(verifies[0], f"Each {answer} is checked, and the verdict comes back with it in "
                               f"_treg.verification; an {answer} the check calls invalid is still returned.")


def _inputs(inputs: list) -> str:
    """The input types the rules cover, as a caller writes them: `domain + full_name`."""
    named = list(dict.fromkeys(i.replace("+", " + ") for i in inputs))
    return named[0] if len(named) == 1 else ", ".join(named[:-1]) + " and " + named[-1]


_ANSWERS = {"email": "addresses", "number": "numbers", "answer": "answers"}


def _verified(verifies: list | tuple) -> bool:
    """Whether an answer reads as verified: every rule drops what the check rejects (`strict`, `name`);
    `true` checks and returns anyway."""
    return bool(verifies) and len(set(verifies)) == 1 and verifies[0] in ("strict", "name")


def _pro_parts(capability: str, verifies: list, hops: list, inputs: list) -> tuple[str, str]:
    """Pro on `capability`: (the one-line offer, the details a caller about to use it needs)."""
    (checked_gets, plain_gets), (checked_use, plain_use) = _PRO_GETS.get(capability, _PRO_GENERAL)
    check = _pro_check(capability, verifies, hops)
    full = _verified(verifies)
    gets, use = (checked_gets, checked_use) if full else (plain_gets, plain_use)
    if full:
        answers = _ANSWERS[_ANSWER.get(capability, "answer")]
        gets += (f" (only {answers} the check calls valid)" if verifies[0] == "strict"
                 else f" (only {answers} that match the person's name)")
    scope = (f" for {_inputs(inputs)} inputs" if inputs and None not in inputs
             else " on the inputs its rules cover")
    note = f"{NAMES['pro']}: {gets}{scope}. {use}"
    how = check or _ORDER.get(capability, _ORDER_GENERAL)
    others = f" Other inputs run {NAMES[BASE_ROUTE]}" + (", unchecked." if check else ".")
    price = " The check and any further find are billed at their own price." if check else ""
    return note, f"{how}{others}{price}"


def _flash_note(capability: str, verifies: list, hops: list, inputs: list, checks: bool = False) -> str:
    """Flash beside Pro on `capability`, said from what Pro's rules add (`verifies`, `inputs`).
    `checks`: a published `flash` rule runs a check of its own, so "no check" would be untrue."""
    (checked_gets, plain_gets), _ = _PRO_GETS.get(capability, _PRO_GENERAL)
    full = _verified(verifies)
    if checks:
        what = f"with the {_ANSWER.get(capability, 'answer')} checked only on some inputs"
    elif any(verifies):
        what = f"with no {_ANSWER.get(capability, 'answer')} check"
    else:
        what = "with cheaper providers asked first"
    return f"{NAMES['flash']}: the same lookup tuned for price, {what}. {_FLASH_USE} {checked_gets if full else plain_gets}."


# When Pro is worth it, in the few words a search row has room for.
_PRO_WHEN = {"people.email.find": "before you send", "people.email.find.personal": "before you send",
             "people.phone.find": "numbers you will call", "people.search": "lists for outreach",
             "people.enrich": "profiles for outreach or a decision",
             "companies.enrich": "accounts you will score or act on",
             "companies.jobs.search": "lists you will act on"}
_PRO_WHEN_GENERAL = "when it must be right"


def search_line(variant: str, capability: str | None = None, *, verifies: list | tuple = (),
                inputs: list | tuple = (), flash_checks: bool = False) -> str:
    """The short line a catalog search row gives a route variant on `capability`, from the same facts
    as `route_note` (the Pro rules' `verifies` and `inputs`; `flash_checks`: a `flash` rule runs a
    check). Pro: what it gets, for the input types its rules cover, and when it is worth it. Flash:
    the same lookup tuned for price, and what it leaves out; never a promise that a call costs less."""
    (checked, plain), _ = _PRO_GETS.get(capability or "", _PRO_GENERAL)
    if variant == "pro":
        default = " (default)" if DEFAULT_ROUTE == "pro" else ""
        gets = checked if _verified(verifies) else plain
        scope = f" for {_inputs(inputs)} inputs" if inputs and None not in inputs else " on some inputs"
        return f"{NAMES['pro']}{default}: {gets}{scope}; {_PRO_WHEN.get(capability or '', _PRO_WHEN_GENERAL)}"
    answer = _ANSWER.get(capability or "", "answer")
    what = (f"the {answer} checked only on some inputs" if flash_checks
            else f"no {answer} check" if any(verifies) else "cheaper providers first")
    default = " (default)" if DEFAULT_ROUTE == "flash" else ""
    return f"{NAMES['flash']}{default}: the same lookup tuned for price, {what}; for bulk or exploring"


def _tail(variant: str) -> str:
    """What a call with no suffix runs, said beside `:<variant>`."""
    return f"Without :{variant} the call runs {NAMES[DEFAULT_ROUTE]}, the default" + (
        ", tuned for price." if DEFAULT_ROUTE == "flash" else ".")


def route_note(variant: str, capability: str | None = None, *, verifies: list | tuple = (),
               hops: list | tuple = (), inputs: list | tuple = (), flash_checks: bool = False) -> str:
    """The one line a catalog entry gives a route variant on `capability`: beside `call_<variant>`
    for an offered one, as `call_note` for the default. For Pro: what it gets, for the inputs its
    rules cover (`inputs`, each Pro rule's `input_type`, None where a rule covers no whole type), and
    when to use it; "verified" only where every Pro rule (`verifies`) drops what the check rejects.
    For Flash: the same lookup for less, said from what those Pro rules add. The facts are always the
    Pro rules'. The details are `route_details`."""
    parts = (capability or "", list(verifies), list(hops), list(inputs))
    return _pro_parts(*parts)[0] if variant == "pro" else _flash_note(*parts, checks=flash_checks)


def route_details(variant: str, capability: str | None = None, *, verifies: list | tuple = (),
                  hops: list | tuple = (), inputs: list | tuple = ()) -> str:
    """What a caller about to use `variant` needs beside its note. For Pro: how its rules get the
    answer (the check, `max_hops` as `hops`, said only as far as every rule runs it; else the order),
    that other inputs run the base rules, and what is billed. Then, for an offered variant, what a
    call with no suffix runs."""
    pro = _pro_parts(capability or "", list(verifies), list(hops), list(inputs))[1] if variant == "pro" else ""
    tail = "" if variant == DEFAULT_ROUTE else _tail(variant)
    return " ".join(x for x in (pro, tail) if x)


def default_hint(endpoint_id: str, note: str, details: str, *, mcp: bool = False) -> str:
    """What a catalog entry's hints say about a call with no suffix where the default variant's rules
    order some calls: its note and details, and that `:<base>` runs the base rules."""
    names = ("The receipt's route_variant names the order that ran." if mcp
             else "X-Treg-Route-Variant names the order that ran.")
    return (f'"{endpoint_id}" with no suffix runs {NAMES[DEFAULT_ROUTE]}, the default. {note} {details} '
            f"{names}")


def route_hint(endpoint_id: str, variant: str, note: str, details: str, *, mcp: bool = False) -> str:
    """What a catalog entry's hints say about `<endpoint_id>:<variant>`: its note, its details, and
    where the answer names the order that ran (over MCP the receipt, not a header)."""
    names = ("The receipt's route_variant names the order that ran." if mcp
             else "X-Treg-Route-Variant names the order that ran.")
    return f'"{endpoint_id}:{variant}" runs {note} {details} {names}'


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
