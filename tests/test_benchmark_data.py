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
    assert set(d) == {"names", "jobs", "round", "platforms", "past"}
    for p in d["past"]:
        assert set(p) == {"v", "cap", "test", "label", "month", "cases", "row", "ahead", "field"}, p
        assert set(p["row"]) <= ROW_KEYS, p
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


def test_platform_treg_rows_match_the_router_page():
    router = json.loads((DATA.parent.parent / "treg-router" / "benchmarks.json").read_text())
    company = next(c for c in router["comparison"] if c["id"] == "company-domain")
    rows = _d()["platforms"]["companies.enrich"]["Company domain"]["rows"]
    treg = [(r["name"], r["s"], r["c"]) for r in rows if r["treg"]]
    assert treg == [("treg Router Pro", company["best"]["score"], company["best"]["cost"]),
                    ("treg Router Flash", company["default"]["score"], company["default"]["cost"])]
    assert [r["name"] for r in rows] == [r["name"] for r in sorted(rows, key=lambda r: -r["s"])]
    others = {r["name"]: r["s"] for r in rows if not r["treg"]}
    assert others == {k: v["score"] for k, v in company["competitors"].items()}


def test_router_rows_replace_the_site_treg_row():
    import importlib.util
    spec = importlib.util.spec_from_file_location("bx", DATA.parents[5] / "scripts" / "benchmark_export.py")
    bx = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bx)
    plat = {"companies.enrich": {"Company domain": {"unit": "u", "ref": None, "rows": [
        {"name": "treg · Best value (default)", "treg": True, "s": 81.8, "ci": None, "n": 98, "c": 0.001, "l": None, "sub": "x"},
        {"name": "Exa", "treg": False, "s": 59.1, "ci": None, "n": 98, "c": 0.009, "l": 7.0, "sub": None}]}},
        "companies.search": {"Structured filters": {"unit": "u", "ref": None, "rows": [
            {"name": "treg · Best value (default)", "treg": True, "s": 93.0, "ci": None, "n": 1, "c": 0.0, "l": None, "sub": "y"}]}}}
    router = {"comparison": [{"id": "company-domain", "route": ["CompanyEnrich"], "defaultRoute": ["First match from 19 providers"],
                              "best": {"score": 94.5, "cost": 0.01}, "default": {"score": 82.2, "cost": 0.001}, "competitors": {}}]}
    out = bx.with_router(plat, router)
    rows = out["companies.enrich"]["Company domain"]["rows"]
    assert [(r["name"], r["s"], r["sub"]) for r in rows] == [
        ("treg Router Pro", 94.5, "Best route found on these questions: CompanyEnrich"),
        ("treg Router Flash", 82.2, "First match from 19 providers"),
        ("Exa", 59.1, None)]
    assert all(set(r) == set(rows[2]) for r in rows)
    assert out["companies.search"] == plat["companies.search"]


def _round(month: str, rows: list[dict], past: list | None = None) -> dict:
    return {"names": {r["v"]: r["v"].title() for r in rows}, "round": {"month": month, "built": "2026-11-01"},
            "jobs": [{"name": "Work email", "cap": "people.email.find", "desc": "", "win": "", "costLabel": "",
                      "boards": [{"label": "Name + company domain", "segment": None, "cases": 10, "rows": rows}]}],
            "platforms": {}, "past": past or []}


def _r(v: str, s: float, rank: str) -> dict:
    return {"e": f"{v}.find", "v": v, "s": s, "c": None, "l": None, "n": 10, "r": s, "w": 0, "rank": rank}


def test_carry_keeps_a_vendor_missing_from_the_new_round():
    from scripts.benchmark_export import carry
    old = _round("Nov 2026", [_r("a", 90, "1"), _r("gone", 80, "=2"), _r("b", 70, "=2")])
    new = _round("Dec 2026", [_r("a", 91, "1"), _r("b", 72, "2")])
    past = carry(old, new)
    assert len(past) == 1
    p = past[0]
    assert (p["v"], p["cap"], p["label"], p["month"]) == ("gone", "people.email.find", "Name + company domain", "Nov 2026")
    assert (p["ahead"], p["field"], p["row"]["s"], p["test"]) == (1, 3, 80, "Work email")
    assert set(p["row"]) == {"e", "v", "s", "c", "l", "n", "r", "w", "rank"}


def test_carry_drops_a_vendor_that_comes_back_and_keeps_older_ones():
    from scripts.benchmark_export import carry
    older = {"v": "old", "cap": "people.email.find", "test": "Work email", "label": "Name + company domain",
             "month": "Oct 2026", "cases": 10, "row": _r("old", 50, "4"), "ahead": 5, "field": 9}
    back = dict(older, v="b", row=_r("b", 60, "3"))
    old = _round("Nov 2026", [_r("a", 90, "1")], past=[older, back])
    new = _round("Dec 2026", [_r("a", 91, "1"), _r("b", 72, "2")])
    assert [p["v"] for p in carry(old, new)] == ["old"]
    assert carry(None, new) == []
