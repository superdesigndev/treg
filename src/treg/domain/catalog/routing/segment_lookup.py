"""Segment lookup tables: segment fields read from a table by a key the request carries.

A table maps one kind of key to category words, and `segment` adds them to a call's segment so
route rules can match them. Today's kind is `company_domain`: the first 64 bits of the call-event
key (`call_events.keyed`) of the request's company domain, mapped to the company's country,
industry and headcount band. Tables are built outside treg (treg-internal) and read whole into
each worker (`application/call/segment_lookup.py`), so a lookup is one binary search in memory and
never waits on the network. No domain is ever stored: only keys and words.

The table names its own fields and their values, so a new value needs no treg release; treg keeps
only `KINDS`, the fields it records per key kind with a check of their values. A table field treg
does not list is ignored (a table may carry it before treg learns it), and a value failing its
field's check refuses the whole table.

Format TSL1, little-endian: `MAGIC`, a 4-byte header length, a JSON header (`key`: the key kind,
`fields`: [{`name`, `values`}], `n`: rows), `n` strictly increasing unsigned 64-bit keys, then one
unsigned 8-bit column of `n` codes per field in header order: 0 is unknown, otherwise one past the
value's place in that field's `values`.
"""
from __future__ import annotations

import json
import re
import struct
from collections.abc import Callable
from dataclasses import dataclass

MAGIC = b"TSL1"
UNKNOWN = "unknown"
MAX_FIELDS = 16
MAX_VALUES = 255
_NAME = re.compile(r"[a-z][a-z0-9_]{0,39}")
_VALUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,39}")
_ISO2 = re.compile(r"[A-Z]{2}")
_WORD = re.compile(r"[a-z0-9][a-z0-9_.+-]{0,39}")


def _iso2(value: str) -> bool:
    return bool(_ISO2.fullmatch(value))


def _word(value: str) -> bool:
    return bool(_WORD.fullmatch(value))


# The fields treg records per key kind, each with the check its values must pass.
KINDS: dict[str, dict[str, Callable[[str], bool]]] = {
    "company_domain": {"company_country": _iso2, "company_industry": _word, "company_size": _word},
}


def checks(kind: str) -> dict[str, Callable[[str], bool]]:
    """Each field of `kind` with a test of a value `segment` can record for it (`unknown` included),
    for route rule validation."""
    return {name: (lambda v, ok=ok: v == UNKNOWN or ok(v)) for name, ok in KINDS[kind].items()}


def key_of(keyed_hex: str) -> int:
    """The table key of a call-event key (32 hex characters)."""
    return int(keyed_hex[:16], 16)


@dataclass(frozen=True)
class Table:
    kind: str
    keys: object                                        # numpy uint64, sorted
    fields: tuple[tuple[str, tuple[str, ...], object], ...]  # (name, values, numpy uint8 column)

    def __len__(self) -> int:
        return len(self.keys)

    def lookup(self, keyed_hex: str) -> dict[str, str]:
        """Every field treg records, `unknown` where the table has no row or no value for it."""
        import numpy as np

        k = np.uint64(key_of(keyed_hex))
        i = int(np.searchsorted(self.keys, k))
        row = i if i < len(self.keys) and self.keys[i] == k else None
        out = {}
        for name, values, column in self.fields:
            code = int(column[row]) if row is not None else 0
            out[name] = values[code - 1] if code else UNKNOWN
        return out


def encode(kind: str, names: tuple[str, ...], rows: dict[int, tuple[str | None, ...]]) -> bytes:
    """A table from {key: (value per field, None for unknown)}. For tests and tools."""
    lists = [sorted({r[i] for r in rows.values() if r[i] is not None}) for i in range(len(names))]
    index = [{v: n + 1 for n, v in enumerate(vs)} for vs in lists]
    keys = sorted(rows)
    header = json.dumps({"key": kind, "fields": [{"name": nm, "values": vs} for nm, vs in zip(names, lists)],
                         "n": len(keys)}, separators=(",", ":")).encode()
    columns = b"".join(bytes(index[i].get(rows[k][i], 0) for k in keys) for i in range(len(names)))
    return MAGIC + struct.pack("<I", len(header)) + header + struct.pack(f"<{len(keys)}Q", *keys) + columns


def _header(body: bytes) -> tuple[dict, int]:
    if len(body) < 8 or body[:4] != MAGIC:
        raise ValueError("not a segment lookup table")
    (hlen,) = struct.unpack("<I", body[4:8])
    header = json.loads(body[8:8 + hlen])
    if not isinstance(header, dict) or set(header) != {"key", "fields", "n"}:
        raise ValueError("header keys")
    fields, n = header["fields"], header["n"]
    if header["key"] not in KINDS or not isinstance(n, int) or isinstance(n, bool) or n < 0:
        raise ValueError("unknown key kind or bad row count")
    if not isinstance(fields, list) or not 1 <= len(fields) <= MAX_FIELDS:
        raise ValueError("fields")
    names = set()
    for f in fields:
        if not isinstance(f, dict) or set(f) != {"name", "values"} or not isinstance(f["name"], str) \
                or not _NAME.fullmatch(f["name"]) or f["name"] in names:
            raise ValueError("field name")
        names.add(f["name"])
        values = f["values"]
        if not isinstance(values, list) or len(values) > MAX_VALUES or len(set(values)) != len(values) \
                or not all(isinstance(v, str) and _VALUE.fullmatch(v) and v.lower() != UNKNOWN for v in values):
            raise ValueError("field values")
    return header, 8 + hlen


def decode(body: bytes) -> Table:
    """The table in `body`, keeping the fields treg records for its key kind; ValueError when it is
    damaged, a code is past its field's values, or a kept field's value fails its check."""
    import numpy as np

    header, start = _header(body)
    n, fields, kind = header["n"], header["fields"], header["key"]
    if len(body) != start + 8 * n + n * len(fields):
        raise ValueError("wrong length")
    # The JSON header's length leaves the keys wherever it ends: align them once here, or
    # searchsorted copies the whole key array on every lookup.
    keys = np.require(np.frombuffer(body, dtype="<u8", count=n, offset=start), requirements=["A"])
    if n > 1 and not bool(np.all(keys[1:] > keys[:-1])):
        raise ValueError("keys not sorted")
    kept = []
    for i, f in enumerate(fields):
        column = np.frombuffer(body, dtype="u1", count=n, offset=start + 8 * n + i * n)
        # An index past the list would read as unknown and could match an `unknown` rule.
        if n and int(column.max()) > len(f["values"]):
            raise ValueError("a code past its field's values")
        ok = KINDS[kind].get(f["name"])
        if ok is None:
            continue
        if not all(ok(v) for v in f["values"]):
            raise ValueError(f"a value {f['name']} cannot record")
        kept.append((f["name"], tuple(f["values"]), column))
    return Table(kind, keys, tuple(kept))
