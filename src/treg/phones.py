"""Phone number rules with no catalog knowledge: the country calling code, national digits, and
numbers that cannot be a real line. Pure, so routed expressions and provider plugins share them."""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any


def e164_digits(v: Any) -> str | None:
    """`+44 7790 606023` or `0044…` → `447790606023`; None for a number not written internationally.

    Digits alone are never trusted: a national `6175551212` reads as a `61` (Australian) number."""
    if not isinstance(v, str):
        return None
    s = v.strip()
    if s.startswith("+"):
        digits = re.sub(r"\D", "", s)
    elif s.startswith("00"):
        digits = re.sub(r"\D", "", s)[2:]
    else:
        return None
    return digits if 7 <= len(digits) <= 15 else None


# ITU country calling codes are prefix-free: one digit for 1 and 7, these two-digit codes, and
# three digits for every other country.
_CC2 = frozenset({"20", "27", "30", "31", "32", "33", "34", "36", "39", "40", "41", "43", "44", "45", "46",
                  "47", "48", "49", "51", "52", "53", "54", "55", "56", "57", "58", "60", "61", "62", "63",
                  "64", "65", "66", "81", "82", "84", "86", "90", "91", "92", "93", "94", "95", "98"})


def calling_code(v: Any) -> str | None:
    """`+44 7790 606023` → `44`, `+1 617…` → `1`: the country calling code of an international
    number (shared by every country of one plan, so `1` is the US, Canada and the Caribbean)."""
    digits = e164_digits(v)
    if digits is None:
        return None
    if digits[0] in "17":
        return digits[0]
    return digits[:2] if digits[:2] in _CC2 else digits[:3]


# A national number is trusted only with a country whose numbering plan it fits exactly.
_NATIONAL_PLANS = {"US": ("1", re.compile(r"[2-9]\d{9}")), "CA": ("1", re.compile(r"[2-9]\d{9}"))}


def with_country_code(v: Any, country: Any) -> Any:
    """`6175550142` or `(617) 555-0142` with country `US` → `+16175550142`; anything else comes back unchanged.

    Only national digits (spaces, `-`, `.` and parentheses aside) that fit the plan of a country in
    `_NATIONAL_PLANS` are rewritten."""
    plan = _NATIONAL_PLANS.get(country.strip().upper()) if isinstance(country, str) else None
    digits = re.sub(r"[\s\-.()]", "", v) if isinstance(v, str) else ""
    if plan is None or not plan[1].fullmatch(digits):
        return v
    return f"+{plan[0]}{digits}"


# Calling codes whose national numbers never begin with 0: there a 0 written after the code is the
# national trunk prefix. Italy (39) and the other plans that keep a leading 0 are left out.
_TRUNK_ZERO = frozenset({"27", "31", "32", "33", "41", "43", "44", "46", "49", "61", "64", "91", "353"})


def drop_trunk_zero(v: Any) -> Any:
    """`+330612345678` or `+44 (0)20 7946 0000` → `+33612345678`, `+442079460000`: an international
    number that keeps its national trunk 0 after the country code, rewritten without it. Only for
    the calling codes in `_TRUNK_ZERO`; anything else comes back unchanged."""
    code = calling_code(v)
    if code not in _TRUNK_ZERO:
        return v
    rest = e164_digits(v)[len(code):]
    return f"+{code}{rest[1:]}" if rest.startswith("0") else v


_NANP = re.compile(r"[2-9]\d{2}[2-9]\d{6}")
_NANP_TOLL_FREE = frozenset({"800", "833", "844", "855", "866", "877", "888"})
_EXTENSION = re.compile(r"\s*(?:ext\.?|x|#)\s*\d+\s*$", re.I)


def off_plan(v: Any, country: Any = None) -> bool:
    """True when a number cannot be a subscriber line under the North American plan: without ten
    national digits that fit it (`+1 665 054 7370`, `+1 123 456 7890`), or on the unassigned 555
    exchange (`+1 514 555 5555`). A number is judged when it is written with `+1`, or is bare
    digits beside a `country` of `US` or `CA`; any other number is not this plan's to judge. An
    extension (`x123`, `ext. 4`, `#5`) is left out. Not judged: the 555-0100 to 555-0199 block,
    reserved for examples, and 555 under a toll-free area code."""
    if not isinstance(v, str):
        return False
    v = _EXTENSION.sub("", v)
    digits = e164_digits(v)
    if digits is not None:
        if digits[0] != "1":
            return False
        national = digits[1:]
    elif isinstance(country, str) and country.strip().upper() in _NATIONAL_PLANS:
        national = re.sub(r"[\s\-.()]", "", v)
        if not national.isdigit():
            return False
    else:
        return False
    if not _NANP.fullmatch(national):
        return True
    return national[3:6] == "555" and national[6:8] != "01" and national[:3] not in _NANP_TOLL_FREE


def first_usable(numbers: Iterable[Any]) -> str | None:
    """The first non-blank number that `off_plan` does not rule out, or None."""
    for number in numbers:
        if isinstance(number, str) and number.strip() and not off_plan(number):
            return number
    return None
