"""Segment lookup: a request's company country, industry and size band from an in-memory table."""
from __future__ import annotations

import base64
import hashlib
import json
import struct

import pytest

from treg.application import call_events as ev
from treg.application.call import segment_lookup as app
from treg.domain.catalog.routing import segment_lookup as T

NAMES = ("company_country", "company_industry", "company_size")


def _key(domain: str) -> int:
    return T.key_of(ev.keyed(domain))


def _table(rows: dict, names=NAMES, kind="company_domain") -> bytes:
    return T.encode(kind, names, rows)


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv("TREG_SEGMENT_LOOKUP_ENABLED", "true")
    monkeypatch.setenv("TREG_KV_URL", "redis://kv.invalid:6379")
    monkeypatch.setenv("TREG_CALL_EVENTS_HMAC_SECRET", "test-secret")
    from treg.config import get_settings
    get_settings.cache_clear()
    yield
    app.reset()
    get_settings.cache_clear()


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


async def test_the_reader_loads_the_published_table_and_keeps_it_on_failure(on, monkeypatch):
    body = _table({_key("acme.de"): ("DE", None, "1-10")})
    sha = hashlib.sha256(body).hexdigest()
    meta = app.META_KEY.format("company_domain")
    data = {meta: json.dumps({"schema_version": 1, "key": "company_domain", "version": 1, "sha256": sha}),
            app.TABLE_KEY.format("company_domain", sha): base64.b64encode(body).decode()}
    reads = []

    class Client:
        async def get(self, key):
            reads.append(key)
            value = data.get(key)
            if isinstance(value, Exception):
                raise value
            return value

        async def aclose(self):
            pass

    monkeypatch.setattr(app, "_client", lambda: Client())
    app.reset()
    assert app.lookup("company_domain", ev.keyed("acme.de")) is None                # nothing loaded yet
    await app.warm()
    assert app.lookup("company_domain", ev.keyed("acme.de"))["company_size"] == "1-10"
    reads.clear()
    await app.warm()
    assert reads == [meta]                                                            # same digest: body not read again
    other = "0" * 64                                                                  # names a body that does not hash to it
    data[meta] = json.dumps({"schema_version": 1, "version": 2, "sha256": other})
    data[app.TABLE_KEY.format("company_domain", other)] = base64.b64encode(body).decode()
    await app.warm()
    assert app.lookup("company_domain", ev.keyed("acme.de"))["company_country"] == "DE"  # last table kept
    data[meta] = ConnectionError("down")
    await app.warm()
    assert app.loaded("company_domain")                                               # a failed read keeps it
    del data[meta]
    await app.warm()
    assert not app.loaded("company_domain")                                           # withdrawn
    data[meta] = json.dumps({"schema_version": 1, "version": 1, "sha256": sha})
    await app.warm()
    assert app.lookup("company_domain", ev.keyed("acme.de"))["company_country"] == "DE"  # republished from v1


def test_enabling_requires_the_hmac_secret():
    from treg.config import Settings
    with pytest.raises(ValueError, match="hmac"):
        Settings(segment_lookup_enabled=True, kv_url="redis://kv.invalid:6379", call_events_hmac_secret="")
