"""Which rows serve a capability (`for_capability`). Every routed call reads it to list its children,
so a missing row would take a provider out of routing."""

from types import SimpleNamespace

from treg.domain.catalog import store


def _row(eid: str, capability: str | None) -> dict:
    return {"id": eid, "capability": capability}


def _adapter(*capabilities: str) -> SimpleNamespace:
    return SimpleNamespace(verified_capabilities=capabilities)


def test_a_row_serves_its_own_capability_and_those_its_adapter_was_verified_for():
    one, two, three = _row("a.one", "x.find"), _row("b.two", "x.search"), _row("c.three", "x.find")
    cat = store.Catalog(endpoints=[one, two, three],
                        adapters={"b.two": _adapter("x.find", "x.search"), "c.three": _adapter()})
    assert cat.for_capability("x.find") == [one, two, three], "in catalog order"
    assert cat.for_capability("x.search") == [two], "once, though named twice"


def test_no_capability_names_no_row():
    cat = store.Catalog(endpoints=[_row("a.one", ""), _row("a.two", None)])
    assert cat.for_capability("") == cat.for_capability(None) == cat.for_capability("x.unknown") == []


def test_a_caller_changing_its_list_does_not_change_the_catalog():
    one = _row("a.one", "x.find")
    cat = store.Catalog(endpoints=[one])
    cat.for_capability("x.find").clear()
    assert cat.for_capability("x.find") == [one]


def test_the_loaded_catalog_answers_as_a_scan_of_its_rows_does():
    cat = store.load()

    def scan(capability: str) -> list[str]:
        return [e["id"] for e in cat.endpoints if e["capability"] == capability or (
            e["id"] in cat.adapters and capability in cat.adapters[e["id"]].verified_capabilities)]

    capabilities = {e["capability"] for e in cat.endpoints if e["capability"]} | set(cat.contracts)
    expected: dict[str, list[str]] = {c: scan(c) for c in capabilities}
    assert {c: [e["id"] for e in cat.for_capability(c)] for c in capabilities} == expected
    routed = [e for e in cat.endpoints if e["kind"] == "routed"]
    assert routed and all(e in cat.for_capability(e["capability"]) for e in routed)
