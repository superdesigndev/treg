"""The bundled benchmark file carries only the public board fields, in the published order, with the
published numbers. Everything private in the source site (call volumes, paid rates, tokens, test
cases) must never reach it."""

from __future__ import annotations

import json
from pathlib import Path

DATA = Path(__file__).resolve().parent.parent / "src" / "treg" / "web" / "media" / "benchmark" / "benchmarks.json"
ROW_KEYS = {"e", "v", "s", "c", "l", "n", "r", "w", "rank"}
BOARD_KEYS = {"label", "segment", "cases", "rows"}
PLATFORM_KEYS = {"name", "treg", "s", "ci", "n", "c", "l", "sub"}


def _d() -> dict:
    return json.loads(DATA.read_text())


def test_only_public_fields():
    d = _d()
    assert set(d) == {"names", "jobs", "round", "platforms"}
    assert all(isinstance(k, str) and isinstance(v, str) for k, v in d["names"].items())
    for j in d["jobs"]:
        assert set(j) == {"name", "cap", "desc", "win", "costLabel", "boards"}
        for b in j["boards"]:
            assert set(b) <= BOARD_KEYS, set(b) - BOARD_KEYS
            for r in b["rows"]:
                assert set(r) <= ROW_KEYS, r
    for by_input in d["platforms"].values():
        for block in by_input.values():
            assert set(block) == {"unit", "ref", "rows"}
            for r in block["rows"]:
                assert set(r) <= PLATFORM_KEYS, r


def test_seven_jobs_in_order():
    assert [j["cap"] for j in _d()["jobs"]] == [
        "people.email.find", "people.email.find.personal", "people.phone.find", "people.search",
        "people.enrich", "companies.search", "companies.enrich"]


def test_known_numbers():
    j = _d()["jobs"][0]
    b = next(b for b in j["boards"] if b["label"] == "Name + company domain" and not b["segment"])
    r = b["rows"][0]
    assert (r["v"], r["s"], r["c"], r["n"], r["rank"]) == ("anymailfinder", 55.7, 0.0086, 1330, "1")


def test_platform_treg_row():
    rows = _d()["platforms"]["people.email.find"]["Name + company domain"]["rows"]
    assert any(r["treg"] is True and r["s"] == 52.8 for r in rows)
