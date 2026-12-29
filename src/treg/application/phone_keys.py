"""The digit keys of a phone number on the people opt-out list, for staff add and for the answer rule."""
from __future__ import annotations

import re

from ..domain import suppression as rules


def digit_keys(number, national: str) -> tuple[str, ...]:
    """The keys of a number parsed by `phonenumbers`: its country code with its `national` significant
    number, that number alone, and the digits of its national format."""
    import phonenumbers

    local = re.sub(r"\D", "", phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.NATIONAL))
    return tuple(dict.fromkeys((f"{number.country_code}{national}", national, local)))


def keys_of_digits(digits: str) -> set[str]:
    """The keys of every valid number these digits may be: with a country code, or as a US or a UK
    number without one. Empty when they are no valid number."""
    import phonenumbers

    keys: set[str] = set()
    for text, region in (("+" + digits, None), (digits, "US"), (digits, "GB")):
        try:
            number = phonenumbers.parse(text, region)
        except phonenumbers.NumberParseException:
            continue
        national = phonenumbers.national_significant_number(number)
        if phonenumbers.is_valid_number(number) and len(national) >= rules.PHONE_MIN:
            keys.update(digit_keys(number, national))
    return keys
