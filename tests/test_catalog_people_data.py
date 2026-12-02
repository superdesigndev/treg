"""`people_data`: the internal label saying a tool handles a real person's data. A row or its
capability decides it; the resolved row carries the answer and whether anyone decided; no public
view serves either key."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from httpx import AsyncClient

from conftest import verified_signup
from test_mcp_directory import _call_tool, paired_mcp_session
from treg.domain.catalog import store as cs
from treg.domain.catalog.schema import CatalogSchemaError

TAXONOMY = ("platforms: {people: People}\n"
            "capabilities: {people.email.find: Find an email, people.email.verify: Verify an email,"
            " people.plain: Plain job}\n"
            "capability_people_data: {people.email.find: true, people.email.verify: false}\n")
LEGACY = "    cost: {type: free, value: 0, currency: USD, unit: call}\n"
V2 = "    price: {value: '0', currency: USD, unit: call}\n    provenance: null\n"


def _row(name: str, capability: str | None, spelling: str, extra: str = "") -> str:
    return (f"  - id: demo.{name}\n    platform: people\n"
            + (f"    capability: {capability}\n" if capability else "")
            + f"    method: GET\n    path: /{name}\n    summary: Row {name}\n{extra}{spelling}")


def _load(tmp_path, *rows: str, file: str = "demo.yaml", header: str = "", taxonomy: str = TAXONOMY):
    (tmp_path / "capabilities.yaml").write_text(taxonomy)
    (tmp_path / file).write_text(f"provider: demo\n{header}endpoints:\n" + "".join(rows))
    return cs.load(directory=tmp_path)


@pytest.mark.parametrize("spelling", [LEGACY, V2])
def test_row_inherits_people_data_from_its_capability(tmp_path, spelling):
    cat = _load(tmp_path, _row("yes", "people.email.find", spelling), _row("no", "people.email.verify", spelling),
                _row("silent", "people.plain", spelling))
    assert (cat.by_id["demo.yes"]["people_data"], cat.by_id["demo.yes"]["people_data_set"]) == (True, True)
    assert (cat.by_id["demo.no"]["people_data"], cat.by_id["demo.no"]["people_data_set"]) == (False, True)
    assert (cat.by_id["demo.silent"]["people_data"], cat.by_id["demo.silent"]["people_data_set"]) == (False, False)


@pytest.mark.parametrize("spelling", [LEGACY, V2])
def test_row_value_overrides_capability_both_ways(tmp_path, spelling):
    cat = _load(tmp_path,
                _row("off", "people.email.find", spelling, "    people_data: false\n"),
                _row("on", "people.email.verify", spelling, "    people_data: true\n"))
    assert (cat.by_id["demo.off"]["people_data"], cat.by_id["demo.off"]["people_data_set"]) == (False, True)
    assert (cat.by_id["demo.on"]["people_data"], cat.by_id["demo.on"]["people_data_set"]) == (True, True)


@pytest.mark.parametrize("spelling", [LEGACY, V2])
def test_row_without_capability_uses_its_own_value_or_false(tmp_path, spelling):
    cat = _load(tmp_path, _row("own", None, spelling, "    people_data: true\n"), _row("none", None, spelling),
                file="demo.extended.yaml")
    assert (cat.by_id["demo.own"]["people_data"], cat.by_id["demo.own"]["people_data_set"]) == (True, True)
    assert (cat.by_id["demo.none"]["people_data"], cat.by_id["demo.none"]["people_data_set"]) == (False, False)


def test_v2_and_todays_spelling_resolve_people_data_the_same(tmp_path):
    def resolved(spelling: str) -> list[tuple[bool, bool]]:
        rows = [_row("a", "people.email.find", spelling), _row("b", "people.email.verify", spelling, "    people_data: true\n"),
                _row("c", "people.plain", spelling), _row("d", None, spelling, "    people_data: false\n")]
        cat = _load(tmp_path, *rows)
        return [(cat.by_id[f"demo.{n}"]["people_data"], cat.by_id[f"demo.{n}"]["people_data_set"]) for n in "abcd"]

    assert resolved(LEGACY) == resolved(V2) == [(True, True), (True, True), (False, False), (False, True)]


@pytest.mark.parametrize("spelling", [LEGACY, V2])
def test_a_provider_default_decides_rows_that_do_not(tmp_path, spelling):
    cat = _load(tmp_path, _row("inherits", "people.plain", spelling),
                _row("own", "people.plain", spelling, "    people_data: false\n"),
                header="defaults:\n  people_data: true\n")
    assert cat.by_id["demo.inherits"]["people_data"] is True
    assert cat.by_id["demo.own"]["people_data"] is False


def test_a_proposed_capability_carries_its_people_data(tmp_path):
    header = ("proposed_capabilities: {people.new.job: A new job}\n"
              "proposed_people_data: {people.new.job: true}\n")
    cat = _load(tmp_path, _row("new", "people.new.job", V2), header=header)
    assert (cat.by_id["demo.new"]["people_data"], cat.by_id["demo.new"]["people_data_set"]) == (True, True)


def test_a_routed_row_carries_the_keys_too(tmp_path):
    cat = cs.load()
    assert all(isinstance(e["people_data"], bool) and isinstance(e["people_data_set"], bool) for e in cat.endpoints)


@pytest.mark.parametrize("taxonomy", [TAXONOMY.replace("people.email.verify: false", "people.typo: false"),
                                      TAXONOMY.replace("people.email.verify: false", "people.email.verify: yes please")])
def test_a_label_for_no_capability_or_a_non_boolean_fails_the_load(tmp_path, taxonomy):
    with pytest.raises(ValueError):
        _load(tmp_path, _row("x", "people.plain", V2), taxonomy=taxonomy)


def test_a_non_boolean_row_value_is_refused(tmp_path):
    with pytest.raises(CatalogSchemaError, match="people_data"):
        _load(tmp_path, _row("x", "people.plain", V2, "    people_data: maybe\n"))


async def test_people_data_is_never_in_a_public_view(clients: AsyncClient, monkeypatch, tmp_path):
    """Every catalog route and both MCP surfaces pick the fields they serve; neither key may appear."""
    cat = _load(tmp_path, _row("email", "people.email.find", V2, "    people_data: true\n"),
                _row("legacy", "people.email.find", LEGACY))
    monkeypatch.setattr(cs, "load", lambda *a, **k: cat)
    paths = ["/catalog/platforms", "/catalog/platforms/people", "/catalog/platforms/people?include_hidden=1",
             "/catalog/providers/demo", "/catalog/search?q=email",
             "/catalog/endpoints/demo.email", "/catalog/endpoints/demo.legacy"]
    served = []
    for path in paths:
        r = await clients.get(path)
        assert r.status_code == 200, (path, r.text)
        served.append(r.text)
    token = (await verified_signup(clients, json={"email": "people-data@superdesign.dev"})).json()["token"]
    async with paired_mcp_session() as c:
        for mount in ("/mcp/", "/mcp/v2/"):
            for name, args in (("catalog_search", {"query": "find an email"}),
                               ("catalog_get", {"endpoint_id": "demo.email"})):
                served.append(json.dumps(await _call_tool(c, name, args, token, path=mount)))
    assert any("demo.email" in text for text in served[:7])
    for text in served:
        assert "people_data" not in text


from scripts import catalog_validate as validator  # noqa: E402

FREE = "    cost: {type: free, value: 0, currency: USD, unit: call}\n"


@pytest.mark.parametrize("name", ["email", "work_email", "emailAddress", "phone_number", "mobile",
                                  "linkedin_url", "linkedinURL", "linkedinID", "e-mail", "Phone",
                                  "first_name", "firstName", "last_name", "full_name", "profile_url", "profileUrl"])
def test_each_spelling_of_a_personal_input_name_is_flagged(name):
    for place in ("queryParams", "pathParams", "body"):
        ep = {"id": "demo.x", "input": {place: {name: {"type": "string"}}}}
        assert validator.people_data_errors(ep, decided=False) == [
            f"demo.x: takes {name}; set people_data: true or false on the row or its capability"]
        assert validator.people_data_errors(ep, decided=True) == []


@pytest.mark.parametrize("name", ["query", "company", "name", "id", "profile_id"])
def test_other_input_names_are_not_flagged(name):
    ep = {"id": "demo.x", "input": {"queryParams": {name: {"type": "string"}}}}
    assert validator.people_data_errors(ep, decided=False) == []


def test_a_nested_name_is_not_flagged_a_documented_limit():
    ep = {"id": "demo.x", "input": {"body": {"person": {"type": "object", "properties": {
        "email": {"type": "string"}}}}}}
    assert validator.people_data_errors(ep, decided=False) == []


def _catalog(tmp_path, monkeypatch, rows: str, taxonomy_extra: str = "", header: str = ""):
    (tmp_path / "capabilities.yaml").write_text(
        "platforms: {people: People}\n"
        "capabilities: {people.email.find: Find an email, people.plain: Plain}\n" + taxonomy_extra)
    (tmp_path / "fx.yaml").write_text("credit_rates_usd: {}\n")
    (tmp_path / "tikhub.yaml").write_text(
        "provider: tikhub\nsource: {docs: https://example.com/docs}\n" + header + "endpoints:\n" + rows)
    monkeypatch.setattr(validator, "CATALOG", tmp_path)


def _vrow(name: str, capability: str, extra: str = "", param: str = "email") -> str:
    return (f"  - id: tikhub.{name}\n    capability: {capability}\n    platform: people\n    method: GET\n"
            f"    path: /{name}\n    summary: Row {name}\n    added: '2026-12-01'\n{extra}"
            f"    input: {{queryParams: {{{param}: {{type: string, required: true}}}}}}\n{FREE}")


def test_the_validator_asks_an_undecided_row_to_decide(tmp_path, monkeypatch, capsys):
    _catalog(tmp_path, monkeypatch, _vrow("a", "people.plain"))
    assert validator.main(["tikhub"]) != 0
    assert ("tikhub.a: takes email; set people_data: true or false on the row or its capability"
            in capsys.readouterr().out)


@pytest.mark.parametrize("decide", ["row", "capability", "provider_default", "proposed"])
def test_a_decision_anywhere_satisfies_the_validator(tmp_path, monkeypatch, capsys, decide):
    extra, taxonomy, header, cap = "", "", "", "people.plain"
    if decide == "row":
        extra = "    people_data: false\n"
    elif decide == "capability":
        taxonomy, cap = "capability_people_data: {people.plain: true}\n", "people.plain"
    elif decide == "provider_default":
        header = "defaults: {people_data: true}\n"
    else:
        header = ("proposed_capabilities: {people.new.job: A new job}\n"
                  "proposed_people_data: {people.new.job: true}\n")
        cap = "people.new.job"
    _catalog(tmp_path, monkeypatch, _vrow("a", cap, extra), taxonomy, header)
    assert validator.main(["tikhub"]) == 0, capsys.readouterr().out


def test_a_retired_row_is_judged_like_any_other(tmp_path, monkeypatch, capsys):
    _catalog(tmp_path, monkeypatch, _vrow("old", "people.plain", "    status: retired\n"))
    assert validator.main(["tikhub"]) != 0
    assert "tikhub.old: takes email" in capsys.readouterr().out


def test_a_proposed_people_capability_must_say_people_data(tmp_path, monkeypatch, capsys):
    _catalog(tmp_path, monkeypatch, _vrow("a", "people.new.job", "    people_data: false\n"),
             header="proposed_capabilities: {people.new.job: A new job, video-gen.x: Other}\n")
    assert validator.main(["tikhub"]) != 0
    out = capsys.readouterr().out
    assert "proposed_capabilities people.new.job: set people_data on it" in out
    assert "video-gen.x" not in out


def test_a_retired_row_resolves_people_data_too(tmp_path):
    row = _row("old", "people.email.find", LEGACY, "    status: retired\n")
    cat = _load(tmp_path, row)
    assert "demo.old" not in {e["id"] for e in cat.endpoints}
    assert (cat.by_id["demo.old"]["people_data"], cat.by_id["demo.old"]["people_data_set"]) == (True, True)


def test_a_row_on_the_people_platform_must_decide_even_without_a_personal_input(tmp_path, monkeypatch, capsys):
    _catalog(tmp_path, monkeypatch, _vrow("a", "people.plain", param="query"))
    assert validator.main(["tikhub"]) != 0
    assert ("tikhub.a: platform people; set people_data: true or false on the row or its capability"
            in capsys.readouterr().out)


def test_a_row_on_another_platform_without_a_personal_input_needs_no_decision():
    ep = {"id": "demo.x", "platform": "web", "input": {"queryParams": {"query": {}}}}
    assert validator.people_data_errors(ep, decided=False) == []


def _fake_catalog(kid: dict, decided: dict[str, bool]):
    cap = kid["capability"]
    rows = [{"id": f"treg.{cap}", "provider": "treg", "capability": cap, "platform": kid["platform"]},
            {"people_data": False, "people_data_set": False, "input": {}, **kid, "provider": "alpha"}]
    return SimpleNamespace(endpoints=rows, capability_people_data=decided,
                           for_capability=lambda c: [r for r in rows if r["capability"] == c])


@pytest.mark.parametrize("kid", [{"platform": "people"}, {"platform": "x", "people_data_set": True},
                                 {"platform": "x", "input": {"queryParams": {"email": {}}}}])
def test_routed_row_over_relevant_children_needs_a_capability_decision(kid):
    kid = {"id": "alpha.a", "capability": "x.y", **kid}
    assert validator.routed_people_data_errors(_fake_catalog(kid, {})) == [
        "treg.x.y: routed capability x.y has no capability_people_data decision"]
    assert validator.routed_people_data_errors(_fake_catalog(kid, {"x.y": False})) == []


def test_routed_row_over_unrelated_children_needs_no_decision():
    kid = {"id": "alpha.a", "capability": "x.y", "platform": "x", "input": {"queryParams": {"query": {}}}}
    assert validator.routed_people_data_errors(_fake_catalog(kid, {})) == []


def test_a_catalog_that_fails_to_load_reports_the_skipped_routed_check(tmp_path, monkeypatch, capsys):
    _catalog(tmp_path, monkeypatch, _vrow("a", "people.plain", "    people_data: true\n"))

    def broken(**_):
        raise ValueError("boom")

    monkeypatch.setattr(validator.store, "load", broken)
    assert validator.main([]) != 0
    assert "routed people_data check skipped: boom" in capsys.readouterr().out
