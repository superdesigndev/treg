"""`added:` on every catalog tool row: the helper's line insert, the validator, the base guard and
the ingest carry (docs/context/architecture/catalog.md)."""

import subprocess
from datetime import UTC, datetime, timedelta

import yaml

from scripts import catalog_added as helper
from scripts import catalog_ingest as ingest
from scripts import catalog_validate as validator

CORE = """provider: example
# a hand-written comment the helper must keep
endpoints:
  - id: example.one
    method: GET
    path: /one   # inline comment
    verified: '2026-09-01'
    example_response: examples/example.one.json
  - id: example.two
    method: GET
    path: /two
  - id: example.three
    added: '2026-08-01'
    method: GET
    path: /three
"""


def test_helper_inserts_one_line_next_to_verified_or_after_id_and_keeps_the_rest():
    new, placed, unplaced = helper.insert_added(CORE, {"example.one": "2026-10-01",
                                                       "example.two": "2026-10-02",
                                                       "example.three": "2030-01-01"})
    assert placed == ["example.one", "example.two"] and unplaced == []
    assert new == CORE.replace(
        "    verified: '2026-09-01'\n", "    verified: '2026-09-01'\n    added: '2026-10-01'\n",
    ).replace("  - id: example.two\n", "  - id: example.two\n    added: '2026-10-02'\n")
    rows = {r["id"]: r for r in yaml.safe_load(new)["endpoints"]}
    assert rows["example.three"]["added"] == "2026-08-01"  # an existing date is never touched


def test_helper_extended_layout_and_rows_it_cannot_date():
    text = "provider: example\nendpoints:\n- id: example.x.a\n  tier: extended\n- id: example.x.b\n"
    new, placed, unplaced = helper.insert_added(text, {"example.x.a": "2026-10-01"})
    assert placed == ["example.x.a"] and unplaced == ["example.x.b"]
    assert "- id: example.x.a\n  added: '2026-10-01'\n  tier: extended\n" in new


def test_helper_writes_todays_utc_date_only_where_missing(tmp_path, monkeypatch, capsys):
    (tmp_path / "example.yaml").write_text(CORE)
    monkeypatch.setattr(helper, "CATALOG", tmp_path)
    assert helper.main(["--check"]) == 1
    assert helper.main([]) == 0
    today = datetime.now(UTC).date().isoformat()
    rows = {r["id"]: r["added"] for r in yaml.safe_load((tmp_path / "example.yaml").read_text())["endpoints"]}
    assert rows == {"example.one": today, "example.two": today, "example.three": "2026-08-01"}
    assert helper.main(["--check"]) == 0


def test_validator_requires_a_valid_past_added_date():
    future = (datetime.now(UTC).date() + timedelta(days=2)).isoformat()
    for value, ok in ((None, False), ("soon", False), ("2026-9-1", False), (future, False),
                      ("2026-09-01", True)):
        errors: list[str] = []
        validator.check_added({"added": value} if value else {}, "f.yaml:example.one", errors)
        assert (errors == []) is ok, (value, errors)
        if not ok:
            assert "example.one" in errors[0] and ("catalog_added.py" in errors[0] or "future" in errors[0])


def _git(cwd, *args):
    subprocess.run(["git", "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
                   cwd=cwd, check=True, capture_output=True)


def test_base_guard_compares_by_id_across_files(tmp_path, monkeypatch):
    catalog = tmp_path / "src" / "treg" / "catalog"
    catalog.mkdir(parents=True)
    (catalog / "example.yaml").write_text(CORE.replace("    path: /two\n", "    path: /two\n    added: '2026-08-02'\n"))
    (catalog / "example.extended.yaml").write_text(
        "provider: example\nendpoints:\n- id: example.x.moved\n  added: '2026-07-28'\n")
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "base")
    monkeypatch.setattr(helper, "ROOT", tmp_path)

    # promoted from extended to core with its date: passes; a brand-new id: passes
    (catalog / "example.extended.yaml").write_text("provider: example\nendpoints: []\n")
    (catalog / "example.yaml").write_text(
        (catalog / "example.yaml").read_text()
        + "  - id: example.x.moved\n    added: '2026-07-28'\n  - id: example.new\n    added: '2026-10-01'\n")
    assert helper.changed_dates("main", catalog) == []

    # a renamed tool keeps its date: its old id is an alias of the new one
    core = (catalog / "example.yaml").read_text()
    (catalog / "id_aliases.yaml").write_text("aliases: {example.x.moved: example.moved}\n")
    (catalog / "example.yaml").write_text(core.replace("example.x.moved", "example.moved"))
    assert helper.changed_dates("main", catalog) == []
    (catalog / "example.yaml").write_text((catalog / "example.yaml").read_text().replace("2026-07-28", "2026-10-01"))
    assert [c.split(":")[0] for c in helper.changed_dates("main", catalog)] == ["example.moved"]
    (catalog / "example.yaml").write_text(core)
    (catalog / "id_aliases.yaml").unlink()

    # a changed date fails and names the id; the label override passes
    (catalog / "example.yaml").write_text(
        (catalog / "example.yaml").read_text().replace("added: '2026-08-02'", "added: '2026-09-09'"))
    changes = helper.changed_dates("main", catalog)
    assert len(changes) == 1 and changes[0].startswith("example.two: added 2026-08-02")
    monkeypatch.setattr(helper, "CATALOG", catalog)
    assert helper.main(["--base", "main"]) == 1
    assert helper.main(["--base", "main", "--allow-change"]) == 0


def test_ingest_writes_no_derived_platform_and_prints_the_scope_gaps(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(ingest, "CATALOG", tmp_path)
    (tmp_path / "example.extended.yaml").write_text(
        "provider: example\nendpoints:\n"
        "- id: example.shop\n  capability: tiktok-shop.product.get\n  method: GET\n  path: /shop\n")
    fresh = {"platform": "tiktok", "method": "GET", "summary": "s", "scope_gap": "needs: dm.read"}
    out = ingest.write_extended("example", {}, [
        {"id": "example.shop", "path": "/shop", **fresh}, {"id": "example.plain", "path": "/plain", **fresh}], [])

    rows = {row["id"]: row for row in yaml.safe_load(out.read_text())["endpoints"]}
    assert "platform" not in rows["example.shop"]
    assert rows["example.shop"]["capability"] == "tiktok-shop.product.get"
    assert rows["example.plain"]["platform"] == "tiktok"
    assert not any("scope_gap" in row for row in rows.values())
    assert "scope gap on 2 route(s): needs: dm.read" in capsys.readouterr().err


def test_ingest_carries_added_by_id_even_when_the_route_moved(tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "CATALOG", tmp_path)
    (tmp_path / "example.yaml").write_text(
        "provider: example\nendpoints:\n  - id: example.core\n    added: '2026-08-01'\n")
    (tmp_path / "example.extended.yaml").write_text(
        "provider: example\nendpoints:\n"
        "- id: example.x.same\n  method: GET\n  path: /same\n  verified: '2026-08-05'\n  added: '2026-08-02'\n"
        "- id: example.x.moved\n  method: GET\n  path: /old\n  added: '2026-08-03'\n")
    endpoints = [
        {"id": "example.x.same", "method": "GET", "path": "/same", "summary": "s"},
        {"id": "example.x.moved", "method": "GET", "path": "/new", "summary": "m"},
        {"id": "example.core", "method": "GET", "path": "/c", "summary": "c"},
        {"id": "example.x.fresh", "method": "GET", "path": "/f", "summary": "f"},
    ]
    ingest.carry_verification("example", endpoints)
    by_id = {e["id"]: e for e in endpoints}
    assert by_id["example.x.same"]["added"] == "2026-08-02"
    assert list(by_id["example.x.same"]).index("added") == list(by_id["example.x.same"]).index("verified") + 1
    assert by_id["example.x.moved"]["added"] == "2026-08-03"
    assert "verified" not in by_id["example.x.moved"]
    assert by_id["example.core"]["added"] == "2026-08-01"
    assert by_id["example.x.fresh"]["added"] == datetime.now(UTC).date().isoformat()
    assert list(by_id["example.x.fresh"])[:2] == ["id", "added"]


def test_ingest_carries_reviewed_prices_rules_and_status_but_not_a_superseded_block(
    tmp_path, monkeypatch,
):
    """A re-ingest regenerates rows from the spec; the per-row facts a human or the verifier
    added (price, success rule, observed charge, status) must survive it. A legacy block yields to
    ownership the fresh row now declares."""
    monkeypatch.setattr(ingest, "CATALOG", tmp_path)
    (tmp_path / "example.extended.yaml").write_text(
        "provider: example\nendpoints:\n"
        "- id: example.x.priced\n  method: POST\n  path: /priced\n  added: '2026-08-02'\n"
        "  price: {value: '0.6'}\n  provenance: {source: docs}\n"
        "  expect: {path: response.ok, op: equals, value: true}\n  status: retired\n"
        "  untestable: needs a crawl\n  platform_blocked: no owner\n"
        "- id: example.x.reader\n  method: GET\n  path: /reader\n  added: '2026-08-02'\n"
        "  platform_blocked: no owner\n")
    endpoints = [
        {"id": "example.x.priced", "method": "POST", "path": "/priced", "summary": "p"},
        {"id": "example.x.reader", "method": "GET", "path": "/reader", "summary": "r",
         "resource_ownership": {"requires": {"kind": "task", "param": "id"}}},
    ]
    ingest.carry_verification("example", endpoints)
    priced, reader = endpoints
    assert priced["price"] == {"value": "0.6"} and priced["provenance"] == {"source": "docs"}
    assert priced["expect"] == {"path": "response.ok", "op": "equals", "value": True}
    assert priced["status"] == "retired" and priced["untestable"] == "needs a crawl"
    assert priced["platform_blocked"] == "no owner"
    assert "platform_blocked" not in reader


def test_ingest_carries_a_rows_people_data_decision_true_or_false(tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "CATALOG", tmp_path)
    (tmp_path / "example.extended.yaml").write_text(
        "provider: example\nendpoints:\n"
        "- id: example.x.person\n  method: GET\n  path: /person\n  added: '2026-08-02'\n  people_data: true\n"
        "- id: example.x.page\n  method: GET\n  path: /page\n  added: '2026-08-02'\n  people_data: false\n")
    endpoints = [
        {"id": "example.x.person", "method": "GET", "path": "/person", "summary": "p"},
        {"id": "example.x.page", "method": "GET", "path": "/page", "summary": "c"},
    ]
    ingest.carry_verification("example", endpoints)
    person, page = endpoints
    assert person["people_data"] is True
    assert page["people_data"] is False


def test_ingest_carries_a_v2_rows_reviewed_cost_and_outcome_rules(tmp_path, monkeypatch):
    """A row in the v2 spelling holds the miss its adapter used to, so a re-ingest that drops it
    would change how its answers are judged."""
    monkeypatch.setattr(ingest, "CATALOG", tmp_path)
    (tmp_path / "example.extended.yaml").write_text(
        "provider: example\nendpoints:\n"
        "- id: example.x.read\n  method: GET\n  path: /read\n  added: '2026-08-02'\n"
        "  price: {value: '0.002', currency: USD, per: 1, unit: call}\n"
        "  error: {when: {path: response.error, op: present}}\n"
        "  miss: {when: {path: response.data.items, op: empty}}\n")
    endpoints = [{"id": "example.x.read", "method": "GET", "path": "/read", "summary": "r",
                  "price": {"value": "0.001", "currency": "USD", "per": 1, "unit": "call"}}]
    ingest.carry_verification("example", endpoints)
    assert endpoints[0]["price"]["value"] == "0.002"
    assert endpoints[0]["error"] == {"when": {"path": "response.error", "op": "present"}}
    assert endpoints[0]["miss"] == {"when": {"path": "response.data.items", "op": "empty"}}


def test_ingest_carries_a_v2_rows_price_and_provenance_as_one_fact(tmp_path, monkeypatch):
    """A route the rate card moves to 0 keeps its reviewed price and the provenance it inherits; one
    that moves off 0 keeps its free price and its opt-out. Neither is a priced row without provenance."""
    monkeypatch.setattr(ingest, "CATALOG", tmp_path)
    (tmp_path / "example.extended.yaml").write_text(
        "provider: example\nendpoints:\n"
        "- id: example.x.priced\n  method: GET\n  path: /priced\n  added: '2026-08-02'\n"
        "  price: {value: '0.001', currency: USD, per: 1, unit: call}\n"
        "- id: example.x.free\n  method: GET\n  path: /free\n  added: '2026-08-02'\n"
        "  price: {value: '0', currency: USD, unit: call}\n  provenance: null\n")
    endpoints = [{"id": "example.x.priced", "method": "GET", "path": "/priced", "summary": "p",
                  "price": {"value": "0", "currency": "USD", "unit": "call"}, "provenance": None},
                 {"id": "example.x.free", "method": "GET", "path": "/free", "summary": "f",
                  "price": {"value": "0.002", "currency": "USD", "per": 1, "unit": "call"}}]
    ingest.carry_verification("example", endpoints)
    priced, free = endpoints
    assert priced["price"]["value"] == "0.001" and "provenance" not in priced
    assert free["price"]["value"] == "0" and "provenance" in free and free["provenance"] is None
