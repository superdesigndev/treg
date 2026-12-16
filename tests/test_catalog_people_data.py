"""`people_data`: the internal label saying a tool handles a real person's data. A row or its
capability decides it; the resolved row carries the answer and whether anyone decided; no public
view serves either key."""

from __future__ import annotations

import dataclasses
import json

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
    assert any(e["provider"] == "treg" for e in cat.endpoints)
    assert all(isinstance(e["people_data"], bool) and isinstance(e["people_data_set"], bool) for e in cat.endpoints)


@pytest.mark.parametrize("taxonomy", [TAXONOMY.replace("people.email.verify: false", "people.typo: false"),
                                      TAXONOMY.replace("people.email.verify: false", "people.email.verify: yes please")])
def test_a_label_for_no_capability_or_a_non_boolean_fails_the_load(tmp_path, taxonomy):
    with pytest.raises(ValueError):
        _load(tmp_path, _row("x", "people.plain", V2), taxonomy=taxonomy)


def test_two_files_proposing_opposite_people_data_fail_the_load(tmp_path):
    (tmp_path / "other.yaml").write_text(
        "provider: other\nproposed_capabilities: {people.new.job: A new job}\n"
        "proposed_people_data: {people.new.job: false}\nendpoints:\n"
        + _row("x", "people.new.job", V2).replace("demo.x", "other.x"))
    header = "proposed_capabilities: {people.new.job: A new job}\nproposed_people_data: {people.new.job: true}\n"
    with pytest.raises(ValueError, match="people.new.job: false disagrees"):
        _load(tmp_path, _row("y", "people.new.job", V2), header=header)


def test_a_non_boolean_row_value_is_refused(tmp_path):
    with pytest.raises(CatalogSchemaError, match="people_data"):
        _load(tmp_path, _row("x", "people.plain", V2, "    people_data: maybe\n"))


async def test_people_data_is_never_in_a_public_view(clients: AsyncClient, monkeypatch, tmp_path):
    """Every catalog route, the catalog HTML pages, llms.txt and both MCP surfaces pick the fields
    they serve; neither key may appear."""
    (tmp_path / "other.yaml").write_text(
        "provider: other\nendpoints:\n" + _row("email", "people.email.find", V2).replace("demo.email", "other.email"))
    (tmp_path / "examples").mkdir()
    (tmp_path / "examples" / "demo.email.json").write_text('{"email": "someone@example.com"}')
    cat = _load(tmp_path, _row("email", "people.email.find", V2,
                               "    people_data: true\n    example_response: examples/demo.email.json\n"),
                _row("legacy", "people.email.find", LEGACY))
    monkeypatch.setattr(cs, "load", lambda *a, **k: cat)
    monkeypatch.setattr(cs, "CATALOG_DIR", tmp_path)
    paths = ["/catalog/platforms", "/catalog/platforms/people", "/catalog/platforms/people?include_hidden=1",
             "/catalog/providers/demo", "/catalog/search?q=email",
             "/catalog/endpoints/demo.email", "/catalog/endpoints/demo.legacy", "/catalog/examples/demo.email",
             "/catalog", "/catalog/people", "/catalog/people/email.find", "/llms.txt"]
    served = []
    for path in paths:
        r = await clients.get(path)
        assert r.status_code == 200, (path, r.text)
        served.append(r.text)
    token = (await verified_signup(clients, json={"email": "people-data@superdesign.dev"})).json()["token"]
    for eid in ("demo.email", "demo.legacy"):
        r = await clients.get(f"/catalog/endpoints/{eid}/access", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200, (eid, r.text)
        served.append(r.text)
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
        row = {"id": "demo.x", "platform": "web", "people_data_set": False,
               "input": {place: {name: {"type": "string"}}}}
        assert validator.people_data_errors(row) == [
            f"demo.x: takes {name}; set people_data: true or false on the row or its capability"]
        assert validator.people_data_errors({**row, "people_data_set": True}) == []


@pytest.mark.parametrize("name", ["query", "company", "name", "id", "profile_id"])
def test_other_input_names_are_not_flagged(name):
    row = {"id": "demo.x", "platform": "web", "people_data_set": False,
           "input": {"queryParams": {name: {"type": "string"}}}}
    assert validator.people_data_errors(row) == []


def test_a_nested_name_is_not_flagged_a_documented_limit():
    row = {"id": "demo.x", "platform": "web", "people_data_set": False,
           "input": {"body": {"person": {"type": "object", "properties": {"email": {"type": "string"}}}}}}
    assert validator.people_data_errors(row) == []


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
    row = {"id": "demo.x", "platform": "web", "people_data_set": False, "input": {"queryParams": {"query": {}}}}
    assert validator.people_data_errors(row) == []


def test_a_linkedin_row_must_decide_whatever_its_inputs_are_called(tmp_path, monkeypatch, capsys):
    _catalog(tmp_path, monkeypatch, _vrow("a", "linkedin.member.thing", param="url").replace(
        "platform: people", "platform: linkedin"), header="proposed_capabilities: {linkedin.member.thing: A member thing}\n")
    assert validator.main(["tikhub"]) != 0
    assert ("tikhub.a: platform linkedin; set people_data: true or false on the row or its capability"
            in capsys.readouterr().out)


def test_the_platform_rule_reads_the_platform_the_store_resolved(tmp_path, monkeypatch, capsys):
    _catalog(tmp_path, monkeypatch, _vrow("a", "people.plain", param="query").replace("    platform: people\n", ""))
    assert validator.main(["tikhub"]) != 0
    assert "tikhub.a: platform people" in capsys.readouterr().out


def test_the_validator_reports_opposite_proposals_for_one_capability(tmp_path, monkeypatch, capsys):
    _catalog(tmp_path, monkeypatch, _vrow("a", "people.new.job"),
             header="proposed_capabilities: {people.new.job: A new job}\nproposed_people_data: {people.new.job: true}\n")
    (tmp_path / "tikhub.extended.yaml").write_text(
        "provider: tikhub\nsource: {spec_urls: [https://example.com/spec]}\n"
        "proposed_capabilities: {people.new.job: A new job}\nproposed_people_data: {people.new.job: false}\n"
        "endpoints:\n" + _vrow("b", "people.new.job").replace("added:", "tier: extended\n    added:"))
    assert validator.main(["tikhub"]) != 0
    assert "people.new.job: false disagrees" in capsys.readouterr().out


def test_a_routed_row_over_people_children_needs_a_capability_decision():
    cat = cs.load()
    cap = "linkedin.post.comments"
    assert any(e["provider"] == "treg" and e["capability"] == cap for e in cat.endpoints)
    undecided = dataclasses.replace(cat, capability_people_data={
        k: v for k, v in cat.capability_people_data.items() if k != cap})
    assert validator.routed_people_data_errors(undecided) == [
        f"treg.{cap}: routed capability {cap} has no capability_people_data decision"]


def test_a_routed_row_over_unrelated_children_needs_no_decision():
    cat = cs.load()
    cap = "google.serp.organic"
    assert any(e["provider"] == "treg" and e["capability"] == cap for e in cat.endpoints)
    assert cap not in cat.capability_people_data
    assert validator.routed_people_data_errors(cat) == []


def test_a_catalog_that_fails_to_load_reports_the_skipped_checks(tmp_path, monkeypatch, capsys):
    _catalog(tmp_path, monkeypatch, _vrow("a", "people.plain", "    people_data: true\n"))

    def broken(**_):
        raise ValueError("boom")

    monkeypatch.setattr(validator.store, "load", broken)
    assert validator.main([]) != 0
    assert "people_data checks skipped, the catalog does not load: boom" in capsys.readouterr().out


def _routed(capability: str = "people.plain") -> dict:
    return {"id": f"treg.{capability}", "capability": capability, "routed_children": ["demo.a", "demo.b"]}


@pytest.mark.parametrize(("decided", "children", "expected"), [
    (None, (False, False), (False, False)),
    (False, (False, False), (False, True)),
    (False, (False, True), (True, True)),
    (None, (True, False), (True, True)),
    (True, (False, False), (True, True)),
])
def test_a_routed_row_holds_people_data_when_its_capability_or_a_child_does(decided, children, expected):
    by_id = {"demo.a": {"people_data": children[0]}, "demo.b": {"people_data": children[1]}}
    row = _routed()
    cs._resolve_routed_people_data(row, by_id, {} if decided is None else {"people.plain": decided})
    assert (row["people_data"], row["people_data_set"]) == expected
    assert [by_id[c]["people_data"] for c in ("demo.a", "demo.b")] == list(children)


def test_every_shipped_routed_row_follows_its_capability_or_children():
    cat = cs.load()
    for row in (e for e in cat.endpoints if e["provider"] == "treg"):
        expected = (cat.capability_people_data.get(row["capability"]) is True
                    or any(cat.by_id[c]["people_data"] for c in row["routed_children"]))
        assert row["people_data"] is expected, row["id"]


@pytest.mark.parametrize(("answer", "sign"), [
    ({"results": [{"url": "https://www.linkedin.com/in/jane-example"}]}, "a LinkedIn profile URL"),
    ({"data": {"first_name": "[redacted]", "last_name": "[redacted]", "work_email": None}},
     "a person's name beside a contact field"),
    ({"company": {"name": "Acme", "founders": [{"full_name": "Jane Example"}]}},
     "a list of named people under 'founders'"),
    ({"company": {"name": "Acme", "email": "info@acme.example", "linkedin_url": "https://www.linkedin.com/company/acme"}},
     None),
    ({"posts": [{"author": {"name": "Jane"}, "text": "hello"}]}, None),
])
def test_an_answer_that_returns_a_person_is_seen(answer, sign):
    assert validator.answer_person_sign(answer) == sign


def test_an_unlabelled_row_whose_example_returns_a_person_is_flagged(tmp_path, monkeypatch):
    (tmp_path / "examples").mkdir()
    (tmp_path / "examples" / "demo.x.json").write_text('{"people": [{"full_name": "Jane Example"}]}')
    monkeypatch.setattr(validator, "CATALOG", tmp_path)
    row = {"id": "demo.x", "people_data": False, "example_file": "demo.x.json"}
    assert validator.people_answer_errors(row) == [
        "demo.x: its example answer holds a list of named people under 'people'; set people_data: true, "
        "or add the row to ANSWER_PEOPLE_EXCEPTIONS with a reason"]
    assert validator.people_answer_errors({**row, "people_data": True}) == []
    monkeypatch.setitem(validator.ANSWER_PEOPLE_EXCEPTIONS, "demo.x", "reviewed")
    assert validator.people_answer_errors(row) == []


def test_every_answer_exception_is_still_needed():
    assert validator.stale_answer_exceptions(cs.load()) == []


@pytest.mark.parametrize(("spec", "platform", "flagged"), [
    ({"type": "string", "note": "the LinkedIn slug, the part after linkedin.com/in/"}, "people", True),
    ({"type": "string", "note": "Public identifier of the LinkedIn profile"}, "people", True),
    ({"type": "string", "note": "LinkedIn profile URL or slug", "linkedin": True}, "people", False),
    ({"type": "string", "note": "Public identifier of the LinkedIn profile"}, "linkedin", False),
    ({"type": "string", "note": "a LinkedIn company URL or slug"}, "companies", False),
    ({"type": "string", "note": "LinkedIn article URL, e.g. linkedin.com/pulse/your-article-slug"}, "people", False),
    ({"type": "object", "note": "a LinkedIn URL or slug",
      "properties": {"value": {"type": "string", "linkedin": True}}}, "people", False),
])
def test_a_bare_linkedin_slug_input_must_be_marked(spec, platform, flagged):
    row = {"id": "demo.x", "platform": platform, "input": {"body": {"identifier": spec}}}
    expected = ["demo.x: parameter identifier takes a bare LinkedIn profile slug; mark it linkedin: true"]
    assert validator.linkedin_mark_errors(row) == (expected if flagged else [])


def test_an_async_people_rows_poll_and_result_rows_are_people_rows_too():
    cat = cs.load()
    assert validator.people_job_errors(cat) == []
    submit = next(e for e in cat.by_id.values()
                  if e["people_data"] and (e.get("async") or {}).get("poll", {}).get("endpoint"))
    poll_id = submit["async"]["poll"]["endpoint"]
    by_id = {**cat.by_id, poll_id: {**cat.by_id[poll_id], "people_data": False}}
    assert f"{poll_id}: the poll row of people_data row {submit['id']} must be people_data: true" in \
        validator.people_job_errors(dataclasses.replace(cat, by_id=by_id))


def test_a_people_row_may_not_be_relayed_from_disk():
    cat = cs.load()
    row = next(e for e in cat.by_id.values() if e["people_data"] and not e.get("async"))
    by_id = {**cat.by_id, row["id"]: {**row, "spooled_response": True}}
    assert validator.people_job_errors(dataclasses.replace(cat, by_id=by_id)) == [
        f"{row['id']}: a people_data row cannot declare spooled_response"]


def test_result_links_are_read_only_on_a_people_row_and_name_a_people_reader():
    cat = cs.load()
    jobs = cat.by_id["companyenrich.jobs.get"]
    rule = {"paths": ["resultsUrl"], "read_with": "companyenrich.people.search.async.results"}
    by_id = {**cat.by_id, jobs["id"]: {**jobs, "result_links": rule}}
    assert validator.result_link_errors(dataclasses.replace(cat, by_id=by_id)) == []
    wrong = {**rule, "read_with": "companyenrich.companies.enrich.bulk.results"}
    by_id = {**cat.by_id, jobs["id"]: {**jobs, "people_data": False, "result_links": wrong}}
    assert validator.result_link_errors(dataclasses.replace(cat, by_id=by_id)) == [
        f"{jobs['id']}: result_links is read only on a people_data row",
        f"{jobs['id']}: result_links.read_with must name a people_data row of companyenrich, "
        "not companyenrich.companies.enrich.bulk.results"]


@pytest.mark.parametrize("rule, error", [
    ({"paths": ["resultsUrl", "rawResultsUrl"]}, None),
    ({"paths": ["missingUrl"]}, "result_links path 'missingUrl' holds no text in the example answer"),
    ({"paths": []}, "result_links needs paths"),
    ({"paths": ["resultsUrl"], "other": 1}, "result_links needs paths"),
])
def test_result_links_paths_must_hold_text_in_the_example(rule, error):
    errors: list[str] = []
    validator.check_result_links(rule, "row", "examples/companyenrich.jobs.get.json", errors)
    assert (errors == []) if error is None else any(error in e for e in errors)
