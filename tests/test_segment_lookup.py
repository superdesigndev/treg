"""Segment lookup: a request's company country, industry and size band from an in-memory table."""
from __future__ import annotations

import json
import struct

import pytest

from treg.application import call_events as ev
from treg.domain.catalog.routing import segment_lookup as T

NAMES = ("company_country", "company_industry", "company_size")


def _key(domain: str) -> int:
    return T.key_of(ev.keyed(domain))


def _table(rows: dict, names=NAMES, kind="company_domain") -> bytes:
    return T.encode(kind, names, rows)


def test_a_table_round_trips_and_reads_unknown_for_what_it_lacks():
    table = T.decode(_table({_key("acme.de"): ("DE", "manufacturing_industrial", "51-200"),
                             _key("nolabel.com"): (None, "software_it", None)}))
    assert table.lookup(ev.keyed("acme.de")) == {
        "company_country": "DE", "company_industry": "manufacturing_industrial", "company_size": "51-200"}
    assert table.lookup(ev.keyed("nolabel.com")) == {
        "company_country": "unknown", "company_industry": "software_it", "company_size": "unknown"}
    assert set(table.lookup(ev.keyed("absent.io")).values()) == {"unknown"}


def test_a_new_value_needs_no_treg_release_and_an_unlisted_field_is_ignored():
    rows = {_key("acme.de"): ("DE", "space_launch", "seed")}
    table = T.decode(_table({k: (*v, "x1") for k, v in rows.items()}, names=(*NAMES, "company_future_field")))
    assert table.lookup(ev.keyed("acme.de")) == {
        "company_country": "DE", "company_industry": "space_launch", "company_size": "seed"}


def _with_header(body: bytes, change) -> bytes:
    (hlen,) = struct.unpack("<I", body[4:8])
    header = json.loads(body[8:8 + hlen])
    change(header)
    new = json.dumps(header).encode()
    return body[:4] + struct.pack("<I", len(new)) + new + body[8 + hlen:]


@pytest.mark.parametrize("mutate", [
    lambda b: b"XXXX" + b[4:],                                                  # not a table
    lambda b: b[:-1],                                                           # truncated
    lambda b: b[:-1] + b"\x02",                                                 # size code past its list of one
    lambda b: b.replace(b'"DE"', b'"de"'),                                      # a country treg cannot record
    lambda b: _with_header(b, lambda h: h.update(key="person_handle")),         # an unknown key kind
    lambda b: _with_header(b, lambda h: h["fields"][1].update(name="company_country")),  # a repeated field
    lambda b: _with_header(b, lambda h: h["fields"][1].update(values=["unknown"])),       # `unknown` as a value
    lambda b: _with_header(b, lambda h: h.update(extra=1)),                     # an extra header key
])
def test_a_damaged_table_is_refused(mutate):
    body = _table({1: ("DE", "software_it", "1-10")})
    T.decode(body)
    with pytest.raises(ValueError):
        T.decode(mutate(body))


def test_decode_aligns_keys_whatever_the_header_length():
    offsets = set()
    for pad in range(1, 9):
        rows = {i: ("A" + "ABCDEFGH"[i], None, None) for i in range(pad)}   # the header grows 5 bytes a country
        body = _table(rows)
        offsets.add((8 + int.from_bytes(body[4:8], "little")) % 8)
        assert T.decode(body).keys.flags.aligned
    assert len(offsets) > 1
