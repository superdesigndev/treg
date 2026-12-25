import json

import pytest

from scripts import catalog_dump


def test_the_dump_is_canonical_json_of_every_loaded_catalog_field():
    text = catalog_dump.dump()
    doc = json.loads(text)
    assert text == catalog_dump.dump()
    assert {"by_id", "endpoints", "cost_views", "contracts", "adapters", "provider_meta"} <= doc.keys()
    assert set(doc["endpoints"]) <= doc["by_id"].keys() == doc["cost_views"].keys()


def test_compare_names_what_differs_and_fails(tmp_path, capsys):
    base = {"by_id": {"a.x": {"cost": 1}, "a.y": {}}, "fx": {"USD": 1.0}}
    candidate = {"by_id": {"a.x": {"cost": 2}, "a.y": {}}, "fx": {"USD": 1.0}}
    assert catalog_dump.compare(base, candidate) == ["first difference: by_id.a.x.cost", "by_id: 1 differ: a.x"]
    (tmp_path / "b.json").write_text(json.dumps(base))
    (tmp_path / "c.json").write_text(json.dumps(candidate))
    assert catalog_dump.main(["--compare", str(tmp_path / "b.json"), str(tmp_path / "c.json")]) == 1
    assert "first difference: by_id.a.x.cost" in capsys.readouterr().out
    assert catalog_dump.main(["--compare", str(tmp_path / "b.json"), str(tmp_path / "b.json")]) == 0
    assert "byte-identical" in capsys.readouterr().out


def test_a_declared_path_passes_and_any_other_difference_still_fails(tmp_path, capsys):
    base = {"by_id": {"a.x": {"cost": 1}, "a.y": {}}, "fx": {"USD": 1.0}}
    noted = {"by_id": {"a.x": {"cost": 1, "note": "n"}, "a.y": {"note": "m"}}, "fx": {"USD": 1.0}}
    body = tmp_path / "body.md"
    body.write_text("Why.\n\n```dump-declared\nby_id.*.note  # the loader serves a row's note\n```\n")
    assert catalog_dump.declared_paths(body.read_text()) == ["by_id.*.note"]
    for name, doc in (("b", base), ("c", noted), ("d", noted | {"fx": {"USD": 2.0}})):
        (tmp_path / f"{name}.json").write_text(json.dumps(doc))
    compare = ["--compare", str(tmp_path / "b.json")]
    assert catalog_dump.main([*compare, str(tmp_path / "c.json"), "--declared-in", str(body)]) == 0
    assert "declared by_id.*.note: 2 difference(s)" in capsys.readouterr().out
    assert catalog_dump.main([*compare, str(tmp_path / "c.json")]) == 1
    capsys.readouterr()
    assert catalog_dump.main([*compare, str(tmp_path / "d.json"), "--declared-in", str(body)]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "declared by_id.*.note: 2 difference(s)", "first difference: fx.USD", "fx: 1 differ: USD"]


def test_a_dataclass_field_at_its_default_is_left_out():
    import dataclasses

    @dataclasses.dataclass
    class Row:
        id: str
        note: str = ""
        tags: list = dataclasses.field(default_factory=list)

    assert catalog_dump._plain(Row("a")) == {"id": "a"}
    assert catalog_dump._plain(Row("a", note="n", tags=["t"])) == {"id": "a", "note": "n", "tags": ["t"]}
    # a set value that falls back to its default is a missing key, so compare still names it
    old, new = (json.loads(json.dumps({"r": r}, default=catalog_dump._plain)) for r in (Row("a", note="n"), Row("a")))
    assert catalog_dump.first_difference(old, new) == "r.note"


def test_first_difference_walks_lists_and_names_a_missing_key():
    assert catalog_dump.first_difference({"a": [1, {"b": 2}]}, {"a": [1, {"b": 3}]}) == "a.1.b"
    assert catalog_dump.first_difference({"a": {"x": 1}}, {"a": {"x": 1, "y": 2}}) == "a.y"
    assert catalog_dump.first_difference({"a": [1]}, {"a": [1, 2]}) == "a"
    assert catalog_dump.first_difference({"a": 1}, {"a": 1}) is None


def test_the_dump_reads_another_catalog_directory(tmp_path):
    (tmp_path / "capabilities.yaml").write_text("platforms: {web: Web}\ncapabilities: {}\n")
    (tmp_path / "demo.yaml").write_text("provider: demo\nendpoints:\n  - {id: demo.x, platform: web}\n")
    assert catalog_dump.main([str(tmp_path / "out.json"), "--catalog", str(tmp_path)]) == 0
    assert list(json.loads((tmp_path / "out.json").read_text())["by_id"]) == ["demo.x"]


def test_views_are_canonical_for_every_loaded_id_including_routed_parents(tmp_path):
    from treg.domain.catalog import store

    out = tmp_path / "views.json"
    assert catalog_dump.main(["--views", str(out)]) == 0
    text = out.read_text()
    views = json.loads(text)["views"]
    assert text == catalog_dump.dump(views=True) == json.dumps({"views": views}, sort_keys=True, ensure_ascii=False) + "\n"
    cat = store.load()
    assert views.keys() == cat.by_id.keys()
    for eid, ep in cat.by_id.items():
        view = views[eid]
        rows = ((ep.get("reserve") or {}).get("rows")
                or ((ep.get("cost") or {}).get("reserve") or {}).get("rows") or {})
        assert view["cost_at"].keys() == {"1", "10", str(rows.get("platform_max") or rows.get("max") or 100)}
        if ep.get("kind") == "routed":
            assert view["miss_billed_by"] == ep["miss_billed_by"]
            assert view["range"] == ep["cost_range_usd"]
            assert view["varies"] == ep["cost"].get("varies")
            assert view["note"] == ep["cost"]["note"]
        else:
            assert "miss_billed_by" not in view


def test_views_price_the_requested_catalog_directory(tmp_path):
    (tmp_path / "demo.yaml").write_text("""provider: demo
endpoints:
  - id: demo.rows
    platform: web
    price: {value: '0.01', unit: result}
    provenance: {source: docs, source_url: 'https://example.com', checked: '2026-10-01', confidence: documented}
    reserve: {rows: {param: query.limit, default: {value: 1, source: docs}, max: 25}}
    settle: {count: {path: response.rows}}
    bill: {miss: 2}
  - id: demo.table
    platform: web
    input: {body: {mode: {type: string, default: small}}}
    price:
      table: [{when: [{path: body.mode, op: equals, value: small}], value: '0.2'}]
      fallback: {value: '0.5', note: ceiling}
    provenance: {source: docs, source_url: 'https://example.com', checked: '2026-10-01', confidence: documented}
""")
    out = tmp_path / "views.json"
    assert catalog_dump.main(["--views", str(out), "--catalog", str(tmp_path)]) == 0
    views = json.loads(out.read_text())["views"]
    assert views.keys() == {"demo.rows", "demo.table"}
    assert views["demo.rows"] == {
        "usd": 0.01, "usd_min": None, "advertised_usd": 0.01, "platform_eligible": True,
        "cost_usd": "$0.01/result", "price_table": None,
        "cost_at": {"1": 10000, "10": 100000, "25": 250000}, "bills_miss": True, "miss_charge_micro": 20000,
    }
    table = views["demo.table"]
    assert (table["usd"], table["usd_min"], table["advertised_usd"]) == (0.5, 0.2, 0.2)
    assert table["price_table"]["price_table"][0] == {"when": "mode=small", "price": "$0.2"}


def test_views_tolerate_an_older_base_without_optional_helpers(tmp_path, monkeypatch):
    from treg.domain.catalog import store
    from treg.domain.catalog.routing import plan
    from treg.routers.views import catalog

    (tmp_path / "demo.yaml").write_text("provider: demo\nendpoints:\n  - {id: demo.x, platform: web}\n")
    monkeypatch.delattr(store, "configure_table_price")
    monkeypatch.delattr(store.Catalog, "advertised_usd")
    monkeypatch.delattr(plan, "miss_charge_micro")
    monkeypatch.delattr(catalog, "price_table_view")
    view = json.loads(catalog_dump.dump(tmp_path, views=True))["views"]["demo.x"]
    assert view["advertised_usd"] is view["miss_charge_micro"] is view["price_table"] is None
    assert view["cost_usd"] == "-"


@pytest.mark.parametrize("field,old,new,path", [
    ("platform_eligible", True, 1, "platform_eligible"),
    ("miss_charge_micro", 0, 1, "miss_charge_micro"),
    ("price_table", {"settle": "a"}, {"settle": "b"}, "price_table.settle"),
    ("miss_billed_by", [], ["demo.child"], "miss_billed_by"),
])
def test_only_views_declarations_cover_existing_view_changes(tmp_path, capsys, field, old, new, path):
    base, candidate, body = (tmp_path / name for name in ("base.json", "candidate.json", "body.md"))
    args = ["--views", "--compare", str(base), str(candidate), "--declared-in", str(body)]
    base.write_text(json.dumps({"views": {"demo.x": {field: old}}}))
    changed = {"demo.x": {field: new}, "demo.new": {}}
    candidate.write_text(json.dumps({"views": changed}))
    body.write_text("```dump-declared\n*\n```\n")
    assert catalog_dump.main(args) == 1
    assert f"first difference: views.demo.x.{path}" in capsys.readouterr().out
    body.write_text("```views-declared\nviews.demo.*  # updated price\n```\n")
    assert catalog_dump.main(args) == 0
    assert "declared views.demo.*: 1 difference(s)" in capsys.readouterr().out
    candidate.write_text(json.dumps({"views": changed | {"demo.x": {field: new, "note": "updated"}}}))
    body.write_text(f"```views-declared\nviews.*.{path}\n```\n")
    assert catalog_dump.main(args) == 1
    assert "first difference: views.demo.x.note" in capsys.readouterr().out


def test_only_new_view_ids_pass_without_a_declaration(tmp_path, capsys):
    base, candidate, body = (tmp_path / name for name in ("base.json", "candidate.json", "body.md"))
    args = ["--views", "--compare", str(base), str(candidate)]
    base.write_text(json.dumps({"views": {"demo.x": {}}}))
    candidate.write_text(json.dumps({"views": {"demo.x": {}, "demo.y": {}}}))
    assert catalog_dump.main(args) == 0
    candidate.write_text(json.dumps({"views": {"demo.y": {}}}))
    assert catalog_dump.main(args) == 1
    assert "first difference: views.demo.x" in capsys.readouterr().out
    body.write_text("```views-declared\nviews.demo.x\n```\n")
    assert catalog_dump.main([*args, "--declared-in", str(body)]) == 0
    base.write_text(json.dumps({"by_id": {}}))
    candidate.write_text(json.dumps({"by_id": {"demo.y": {}}}))
    body.write_text("```views-declared\n*\n```\n")
    assert catalog_dump.main(["--compare", str(base), str(candidate), "--declared-in", str(body)]) == 1
    assert "first difference: by_id.demo.y" in capsys.readouterr().out


def test_another_checkouts_catalog_is_read_with_its_own_violation_list(tmp_path, monkeypatch):
    from treg.domain.catalog.schema import violations

    monkeypatch.setattr(violations, "VIOLATIONS_FILE", violations.VIOLATIONS_FILE)
    catalog = tmp_path / "catalog"
    catalog.mkdir()
    (catalog / "capabilities.yaml").write_text("platforms: {web: Web}\ncapabilities: {}\n")
    (catalog / "demo.yaml").write_text(
        "provider: demo\nproposed_capabilities: {}\nendpoints:\n  - {id: demo.x, platform: web}\n")
    try:
        with pytest.raises(ValueError, match="proposed_capabilities"):
            catalog_dump.dump(catalog)
        listed = tmp_path / "domain/catalog/schema"
        listed.mkdir(parents=True)
        (listed / "violations.yaml").write_text(
            "rejected:\n  - {at: demo.yaml, path: proposed_capabilities, reason: kept by that checkout}\n")
        assert "demo.x" in json.loads(catalog_dump.dump(catalog))["by_id"]
    finally:
        violations.load.cache_clear()
