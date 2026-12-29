"""Ids for ledger entries and calls: 32 lowercase hex characters, random or time-ordered. A sponsored
call's id carries a prefix, since nothing about it is recorded to look up."""
from __future__ import annotations

import os
import time
import uuid

from .config import get_settings

PG_INT32_MAX = 2_147_483_647
PG_INT64_MAX = 9_223_372_036_854_775_807

_RANDOM_BITS = (1 << 74) - 1
_LOW_62 = (1 << 62) - 1


def uuid7_hex() -> str:
    # RFC 9562 section 5.7: 48 bits of Unix milliseconds, version 7, 12 random bits, the RFC
    # variant (binary 10), 62 random bits.
    ms = time.time_ns() // 1_000_000
    rand = int.from_bytes(os.urandom(10), "big") & _RANDOM_BITS
    value = ((ms & 0xFFFFFFFFFFFF) << 80) | (0x7 << 76) | ((rand >> 62) << 64) | (0x2 << 62) | (rand & _LOW_62)
    return f"{value:032x}"


def new_id() -> str:
    return uuid7_hex() if get_settings().time_ordered_ids else uuid.uuid4().hex


SPONSORED_CALL_PREFIX = "sf1_"


def new_sponsored_call_id() -> str:
    return SPONSORED_CALL_PREFIX + new_id()


def is_sponsored_call_id(ref: str | None) -> bool:
    return bool(ref) and ref.startswith(SPONSORED_CALL_PREFIX)
