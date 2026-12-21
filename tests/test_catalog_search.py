"""Catalog search for agents (application.catalog_search) in `v2` mode: the job-first answer laid
out for an agent's page, the verdicts an agent sees (and the one it does not: "not a task" serves
the lexical page), the switch, the per-caller judge cap, and what each search records.
"""
from __future__ import annotations

import dataclasses
from collections import Counter

from sqlmodel import select

from tests.test_catalog_find import _abstain, _fake_v2, _on
from tests.test_find_recall import _cat
from tests.test_mcp import _rpc, mcp_session
from treg import audit
from treg import mcp as _mcp
from treg.application import catalog_find as find
from treg.application import catalog_search as cs
from treg.application import caller_keys
from treg.config import get_settings
from treg.domain.catalog import find_recall as fr
from treg.domain.catalog import store as catalog_store
from treg.infra import judge as judge_infra
from treg.infra.db import session_maker
from treg.models import SearchLog, SearchMiss

JOB = "people.email.find"            # 25 vendors, a routed row
JOB2 = "people.email.verify"         # 13 vendors, a routed row
PLAIN = "web.answer"                 # vendors, no routed row


def _v2(monkeypatch, **over):
    _on(monkeypatch, search_experiment="v2", **over)


async def _search(q, limit=8):
    return await _mcp._catalog_search_impl(q, limit, ctx=None)


async def _rows():
    await audit.drain()
    async with session_maker() as s:
        logs = (await s.execute(select(SearchLog).order_by(SearchLog.id))).scalars().all()
        misses = (await s.execute(select(SearchMiss).order_by(SearchMiss.id))).scalars().all()
    return logs, misses


async def test_podcast_queries_surface_exa_as_a_strong_agent_search_result(clients, monkeypatch):
    _v2(monkeypatch)
    seen = []
    monkeypatch.setattr(judge_infra, "judge", _fake_v2({"exa.web.search": 0.92}, seen, plat=("web", 0.9)))
    for query in ("Exa podcast search", "search podcast transcripts"):
        out = await _search(query)
        assert out["verdict"] == "strong", query
        assert out["results"][0]["endpoint_id"] == "exa.web.search", query
        assert any(c["id"] == "exa.web.search" and "podcast" in c["summary"] and "transcripts" in c["summary"]
                   for c in seen[-1][1]), query


# ---------------------------------------------------------------- the page, as a pure function

def _found(verdict, groups, reason=""):
    """An answer laid out by `expand_groups` (or `name_groups`): its groups and their flattening."""
    f = find.Found(verdict, judge_infra.Judgement(probs=[], ms=1, extra={}), [], [], reason)
    f.groups, f.rows = groups, find.flatten(groups)
    return f


def _job(cat, cap, p, own=None):
    """What `expand_groups` lays out for a job at `p`: every member in catalog order, a member rated
    on its own carrying its own fit."""
    unit = fr.index(cat).units[fr.index(cat).job_pos[cap]]
    rows = [{"ep": cat.by_id[m], "p": (own or {}).get(m, p),
             "fit_from": find.FIT_FROM_ENDPOINT if m in (own or {}) else find.FIT_FROM_JOB} for m in unit.members]
    return find.Group(cap, p, rows, len(unit.providers)), unit


def test_a_page_is_dealt_round_robin_across_jobs_and_laid_out_job_by_job():
    cat = catalog_store.load()
    (g1, u1), (g2, u2) = _job(cat, JOB, 0.9), _job(cat, JOB2, 0.8)
    found = _found(find.STRONG, [g1, g2])
    rows, total, jobs, hidden = cs.agent_page(found, cat, 8, hub=[], steer=True)
    # 4 + 4: a routed parent leads each job, then its members in `expand`'s order
    caps = [r["ep"].get("capability") for r in rows]
    assert caps == [JOB] * 4 + [JOB2] * 4
    assert rows[0]["ep"]["id"] == f"treg.{JOB}" and rows[4]["ep"]["id"] == f"treg.{JOB2}"
    assert [r["ep"]["id"] for r in rows[1:4]] == [r["ep"]["id"] for r in g1.rows[:3]]
    assert total == len(g1.rows) + len(g2.rows) + 2
    assert [(j.capability, j.providers, j.shown) for j in jobs] == [(JOB, len(u1.providers), 3), (JOB2, len(u2.providers), 3)]
    # the vendors the page left out, on each job's first row; a routed parent is not a vendor
    assert hidden[f"treg.{JOB}"] == len(set(u1.providers) - {r["ep"]["provider"] for r in rows[1:4]})
    assert hidden[f"treg.{JOB2}"] == len(set(u2.providers) - {r["ep"]["provider"] for r in rows[5:8]})
    # with routed discovery off, no parent and one more member per job
    rows_off, _, _, hidden_off = cs.agent_page(found, cat, 8, hub=[], steer=False)
    assert all(r["ep"].get("kind") != "routed" for r in rows_off) and len(rows_off) == 8
    assert hidden_off[rows_off[0]["ep"]["id"]] == len(set(u1.providers) - {r["ep"]["provider"] for r in rows_off[:4]})


def test_a_page_holds_a_few_jobs_so_the_best_one_still_shows_vendors():
    """Six kept jobs on a page of eight would give each one row, the best job only its routed
    parent; the page keeps the best four and the rest wait."""
    cat = catalog_store.load()
    ix = fr.index(cat)
    caps = [c for c, i in ix.job_pos.items() if len(ix.units[i].providers) >= 3][:6]
    groups = [_job(cat, cap, 0.9 - n * 0.02)[0] for n, cap in enumerate(caps)]
    page, total, jobs, _ = cs.agent_page(_found(find.STRONG, groups), cat, 8, hub=[], steer=False)
    assert [j.capability for j in jobs] == caps[:4] and [j.shown for j in jobs] == [2, 2, 2, 2]
    assert len(page) == 8 and total == sum(len(g.rows) for g in groups)
    assert cs.page_groups(8) == 4 and cs.page_groups(25) == 12 and cs.page_groups(1) == 1 and cs.page_groups(3) == 1


def _own(ep, p):
    return find.Group("", p, [{"ep": ep, "p": p, "fit_from": find.FIT_FROM_ENDPOINT}])


def _uncatalogued(cat, n):
    return [e for e in fr.shown_endpoints(cat) if not e["capability"]][:n]


def test_an_uncatalogued_endpoint_comes_after_every_job_whatever_its_fit():
    cat = catalog_store.load()
    raw = _uncatalogued(cat, 2)
    (g1, _), (g2, _) = _job(cat, JOB, 0.8), _job(cat, JOB2, 0.5)
    groups = [_own(raw[0], 0.95), g1, _own(raw[1], 0.7), g2]
    for verdict in (find.STRONG, find.CLOSEST):
        page, _, jobs, hidden = cs.agent_page(_found(verdict, groups), cat, 8, hub=[], steer=True)
        ids = [r["ep"]["id"] for r in page]
        assert ids[0] == f"treg.{JOB}" and ids[3] == f"treg.{JOB2}"
        assert [r["ep"]["capability"] for r in page] == [JOB] * 3 + [JOB2] * 3 + [""] * 2
        assert ids[6:] == [e["id"] for e in raw]
        assert [j.capability for j in jobs] == [JOB, JOB2] and set(hidden) == {ids[0], ids[3]}


def test_a_catalogued_endpoint_judged_on_its_own_stays_among_the_jobs():
    cat = catalog_store.load()
    (raw,), (g, _) = _uncatalogued(cat, 1), _job(cat, JOB, 0.6)
    alone = cat.by_id[fr.index(cat).units[fr.index(cat).job_pos[PLAIN]].members[0]]
    page, *_ = cs.agent_page(_found(find.CLOSEST, [_own(raw, 0.9), _own(alone, 0.8), g]), cat, 8, hub=[], steer=True)
    ids = [r["ep"]["id"] for r in page]
    assert ids[:2] == [alone["id"], f"treg.{JOB}"] and ids[-1] == raw["id"]


def test_uncatalogued_endpoints_are_the_page_when_no_job_fits():
    cat = catalog_store.load()
    raw = _uncatalogued(cat, 3)
    page, total, jobs, _ = cs.agent_page(_found(find.STRONG, [_own(e, 0.9) for e in raw]), cat, 8, hub=[], steer=True)
    assert [r["ep"]["id"] for r in page] == [e["id"] for e in raw] and total == 3 and jobs == []


def test_a_member_the_judge_rated_on_its_own_leads_its_job():
    """The vendor whose own words matched the query's qualifier sits in the evidence order where
    the page cut would lose it; at or over high it leads the job instead."""
    cat = catalog_store.load()
    unit = fr.index(cat).units[fr.index(cat).job_pos[JOB]]
    last = unit.members[-1]
    g, _ = _job(cat, JOB, 0.75, own={last: 0.9})
    page, *_ = cs.agent_page(_found(find.CLOSEST, [g]), cat, 3, hub=[], steer=False)
    assert [r["ep"]["id"] for r in page][0] == last and page[0]["p"] == 0.9
    # under high it keeps its evidence-order place
    g, _ = _job(cat, JOB, 0.75, own={last: 0.5})
    page, *_ = cs.agent_page(_found(find.CLOSEST, [g]), cat, 3, hub=[], steer=False)
    assert [r["ep"]["id"] for r in page] == [r["ep"]["id"] for r in g.rows[:3]]


def test_a_listed_hub_tool_joins_its_job_without_a_lexical_gate_and_never_a_none_page():
    cat = catalog_store.load()
    g, unit = _job(cat, PLAIN, 0.9)
    hub_ep = {"id": "hub-abc", "kind": "hub", "provider": "maker-team", "capability": PLAIN, "name": "My crawler"}
    other = {"id": "hub-xyz", "kind": "hub", "provider": "maker-team", "capability": "people.search", "name": "Other"}
    page, total, jobs, hidden = cs.agent_page(_found(find.STRONG, [g]), cat, 25,
                                              hub=[(hub_ep, 3.0), (other, 3.0)], steer=True)
    ids = [r["ep"]["id"] for r in page]
    assert ids[-1] == "hub-abc" and "hub-xyz" not in ids and total == len(g.rows) + 1
    assert all(r["ep"].get("kind") != "routed" for r in page)        # no routed row for this job
    assert jobs[0].shown == len(g.rows) + 1 and not hidden
    assert cs.serve(_found(find.NONE, [], reason=find.GAP), cat, 8, hub=[(hub_ep, 3.0)], steer=True) == ([], 0, [], {})
    assert cs.serve(find.Found(find.KEYWORD, judge_infra.Judgement(probs=None, ms=1), []), cat, 8, hub=[], steer=True) is None


# ---------------------------------------------------------------- the use case, through the MCP tool

async def test_a_strong_answer_lists_the_job_by_vendor_with_a_verdict(clients, monkeypatch):
    _v2(monkeypatch)
    seen = []
    monkeypatch.setattr(judge_infra, "judge", _fake_v2({JOB: 0.92}, seen))
    out = await _search("find the work email of a hotel manager in Cape Town", limit=8)
    cat = catalog_store.load()
    unit = fr.index(cat).units[fr.index(cat).job_pos[JOB]]
    provider_count = len(unit.providers)
    assert out["verdict"] == "strong" and "reason" not in out
    assert out["jobs"] == [{"capability": JOB, "providers": provider_count, "shown": 7}]
    rows = out["results"]
    assert len(rows) == 8 and rows[0]["endpoint_id"] == f"treg.{JOB}" and "below" not in rows[0]["routed"]
    assert all(r["job"] == JOB and r["score"] is None for r in rows)
    assert rows[0]["more_providers"] == provider_count - len({r["provider"] for r in rows[1:]})
    assert "more_providers" not in rows[1]
    assert out["total_matches"] == len(unit.members) + 1
    assert out["hint"].startswith(f"{JOB} does this; catalog_get('treg.{JOB}')")
    assert out["next"].startswith("catalog_get")
    (_, _, kw), = seen
    assert kw["timeout_s"] == get_settings().typesafe_timeout_s        # the agent's budget, not find's

    logs, misses = await _rows()
    (row,) = logs
    assert (row.engine, row.verdict, row.source) == ("v2", "strong", "mcp")
    assert (row.mode, row.arm, row.baseline_ids, row.differs) == ("", "", None, False)   # legacy, left empty
    assert row.judged == [[JOB, 0.92]] and all(owner == "judged" for _, owner, _ in row.shown)
    assert all(job == JOB for _, _, job in row.shown)                     # the job, for the report's credit
    assert [eid for eid, _, _ in row.shown] == [r["endpoint_id"] for r in rows]
    assert row.baseline_total == 0                                        # the lexical gate admitted nothing
    assert misses == []                                                   # a found answer is not a miss


async def test_a_gap_is_an_empty_page_that_says_so(clients, monkeypatch):
    _v2(monkeypatch)
    monkeypatch.setattr(judge_infra, "judge", _fake_v2({}, plat=("none", 0.9)))
    out = await _search("book a table for two tonight")
    assert out["count"] == 0 and out["verdict"] == "none" and out["reason"] == "gap" and out["jobs"] == []
    assert "catalog_request" in out["hint"] and "near" not in out and "next" not in out
    logs, misses = await _rows()
    assert logs[0].verdict == "none:gap" and logs[0].shown == []
    assert [(m.reason, m.engine, m.source) for m in misses] == [("gap", "v2", "mcp")]


async def test_a_gap_on_a_platform_the_catalog_has_names_the_platform(clients, monkeypatch):
    """The judge names the platform with confidence and keeps no job: the catalog has Threads, not
    posting to it. An empty page that says so, recorded as a gap, not the lexical page of Threads
    search rows the words would match."""
    _v2(monkeypatch)
    monkeypatch.setattr(judge_infra, "judge", _fake_v2({}, plat=("threads", 0.92)))
    out = await _search("publish post to Threads", limit=5)
    assert out["count"] == 0 and out["verdict"] == "none" and out["reason"] == "gap"
    assert out["hint"].startswith("the catalog has Threads but no tool for 'publish post to Threads'")
    logs, misses = await _rows()
    assert logs[0].verdict == "none:gap" and logs[0].platform_choice == "threads"
    assert [(m.reason, m.engine) for m in misses] == [("gap", "v2")]


async def test_not_a_task_serves_the_lexical_page_under_keyword(clients, monkeypatch):
    """An agent's input always means something; rule 8 was settled on people's queries."""
    _v2(monkeypatch)
    monkeypatch.setattr(judge_infra, "judge", _fake_v2({}, plat=("seo", 0.3)))
    out = await _search("backlinks", limit=5)
    assert out["verdict"] == "keyword" and out["count"] == 5 and out["jobs"] == []
    assert all(r["score"] is not None and "job" not in r for r in out["results"])
    assert out["hint"] == "ranked by keywords only"
    logs, misses = await _rows()
    assert logs[0].verdict == "keyword:not_task" and all(o == "baseline" for _, o, _ in logs[0].shown)
    assert misses == []
    # ...and an empty lexical page under it is still a miss, with the reason
    monkeypatch.setattr(judge_infra, "judge", _fake_v2({}, plat=("seo", 0.3)))
    out = await _search("zzzz-no-such-capability")
    assert out["count"] == 0 and out["verdict"] == "keyword" and "catalog_request" in out["hint"]
    _, misses = await _rows()
    assert [(m.reason, m.engine) for m in misses] == [("not_task", "v2")]


async def test_an_abstaining_judge_serves_the_lexical_page(clients, monkeypatch):
    _v2(monkeypatch)
    monkeypatch.setattr(judge_infra, "judge", _abstain)
    out = await _search("backlinks", limit=3)
    assert out["verdict"] == "keyword" and out["count"] == 3 and "judge did not answer" in out["hint"]
    logs, _ = await _rows()
    assert logs[0].judge_error == "timeout" and logs[0].verdict == "keyword:timeout" and logs[0].engine == "v2"


async def test_a_provider_name_lists_its_own_tools_with_no_routed_row(clients, monkeypatch):
    _v2(monkeypatch)
    monkeypatch.setattr(judge_infra, "judge", _fake_v2({}, name=0.95, plat=("none", 0.2)))
    out = await _search("hunter", limit=6)
    assert out["verdict"] == "name" and out["count"] == 6
    assert all(r["provider"] == "hunter" and r["score"] is None for r in out["results"])
    assert len(out["jobs"]) >= 2 and all(j["providers"] == 1 for j in out["jobs"]) and "search by the job" in out["hint"]
    logs, _ = await _rows()
    assert logs[0].verdict == "name" and all(o == "name" for _, o, _ in logs[0].shown)


class _Calls:
    """An observation reader that has seen `calls` per endpoint id."""

    def __init__(self, calls):
        self.calls = calls

    async def get_many(self, ids):
        return {i: {"samples": self.calls[i], "decided": self.calls[i], "ok_rate": 1.0} for i in ids if i in self.calls}


async def test_a_platform_name_leads_with_its_most_called_jobs_then_those_with_most_sellers(clients, monkeypatch):
    _v2(monkeypatch)
    monkeypatch.setattr(judge_infra, "judge", _fake_v2({}, name=0.95, plat=("companies", 0.9)))
    cat = catalog_store.load()
    ix = fr.index(cat)

    def members(cap):
        return ix.units[ix.job_pos[cap]].members
    similar, news = members("companies.similar"), members("companies.news")
    monkeypatch.setattr(_mcp, "_endpoint_observation_reader", _Calls({similar[-1]: 900, news[-1]: 500}))
    sellers = Counter()
    for cap, i in ix.job_pos.items():
        if ix.units[i].platform == "companies" and cap not in ("companies.similar", "companies.news"):
            sellers[cap] = len({cat.by_id[m]["provider"] for m in members(cap) if catalog_store.browsable(cat.by_id[m])})
    (third, _), (fourth, _) = sellers.most_common(2)
    for q in ("companies", "company"):
        out = await _search(q, limit=8)
        rows = out["results"]
        assert out["verdict"] == "name" and len(rows) == 8
        jobs = ["companies.similar", "companies.news", third, fourth]
        assert [(j["capability"], j["shown"]) for j in out["jobs"]] == [(cap, 1) for cap in jobs]
        assert [r["endpoint_id"] for r in rows[::2]] == [f"treg.{cap}" for cap in jobs]
        assert [r["job"] for r in rows[1::2]] == jobs and rows[1]["endpoint_id"] == similar[-1]
        assert rows[0]["more_providers"] == len({cat.by_id[m]["provider"] for m in similar}) - 1
    monkeypatch.setattr(get_settings(), "routed_discovery", "off")
    out = await _search("companies", limit=8)
    assert not any(r["endpoint_id"].startswith("treg.") for r in out["results"]) and len(out["jobs"]) == 4
    logs, _ = await _rows()
    assert logs[0].verdict == "name" and len(logs[0].shown) == 8


async def test_only_an_agent_gets_a_platform_name_by_job():
    """`/catalog/find` draws a platform name as platform cards and keeps its rows."""
    cat = _cat()
    hit = fr.name_of("tiktok", fr.build(cat))
    for agent, rows in ((False, find.name_page(hit, cat)),
                        (True, [r["ep"] for g in find.platform_groups(hit, cat, {}) for r in g.rows])):
        found = _found(find.NAME, [])
        found.name = hit
        await find.lay_out(found, "tiktok", cat, agent=agent)
        assert [r["ep"]["id"] for r in found.rows] == [e["id"] for e in rows]
    assert rows[-1]["id"] == "scrapecreators.x.trending" and find.name_page(hit, cat)[-1]["platform"] == "tiktok-ads"


def test_a_busier_sibling_platform_never_outranks_the_platform_named():
    cat = _cat()
    hit = fr.name_of("tiktok", fr.build(cat))
    assert hit.keys == ("tiktok", "tiktok-ads")
    busy = {"tiktok-ads.library.search": {"samples": 900, "decided": 900, "ok_rate": 1.0}}
    ids = [g.rows[0]["ep"]["id"] for g in find.platform_groups(hit, cat, busy)]
    assert ids == ["tt.tiktok.video.comments", "tiktok-ads.library.search", "scrapecreators.x.trending"]


def test_rejected_and_thinly_decided_calls_count_as_demand_for_a_job():
    cat = _cat()
    hit = fr.name_of("people", fr.build(cat))
    stats = {"hunter.people.email.find": {"samples": 100, "decided": 100, "ok_rate": 1.0},
             "pdl.people.search": {"samples": 900, "decided": 3, "ok_rate": None}}
    assert [g.capability for g in find.platform_groups(hit, cat, stats)] == ["people.search", "people.email.find"]


async def test_a_platform_name_on_a_shelf_lists_only_that_shelf():
    cat = _cat()
    found = _found(find.NAME, [])
    found.name = fr.name_of("tiktok", fr.build(cat))
    read = []

    async def evidence(ids):
        read.extend(ids)
        return {}
    await find.lay_out(found, "tiktok", cat, platform="tiktok-ads", evidence=evidence, agent=True)
    assert [r["ep"]["id"] for r in found.rows] == read == ["tiktok-ads.library.search"]


def _platform_page(cat, query, limit):
    hit = fr.name_of(query, fr.build(cat))
    assert hit.kind == "platform"
    found = _found(find.NAME, find.platform_groups(hit, cat, {}))
    found.name = hit
    return cs.agent_page(found, cat, limit, hub=[], steer=True)


def test_a_platform_of_one_vendor_jobs_fills_the_page_with_more_jobs():
    cat = catalog_store.load()
    rows, _, jobs, _ = _platform_page(cat, "google ads", 25)
    assert len(rows) == 25 and len(jobs) > cs.page_groups(25)
    assert all(r["ep"]["platform"] == "google-ads" and r["ep"]["capability"] for r in rows)


def test_uncatalogued_endpoints_join_a_platform_page_only_once_its_jobs_run_out():
    base = _cat()
    more = [{**base.by_id["falco.flux.pro"], "id": f"{p}.flux.pro", "provider": p} for p in ("acme", "zed")]
    cat = dataclasses.replace(base, endpoints=[*base.endpoints, *more], by_id={**base.by_id, **{e["id"]: e for e in more}})
    for limit, extra in ((4, 0), (5, 1), (8, 2)):
        ids = [r["ep"]["id"] for r in _platform_page(cat, "image generation", limit)[0]]
        assert sum(".flux." in i for i in ids[:4]) == 4 and len(ids) == 4 + extra
        assert all(i.startswith("vox.tts") for i in ids[4:])


async def test_the_answer_runs_only_at_v2_with_a_judge_key(clients, monkeypatch):
    calls = []

    async def judge(query, cands, **kw):
        calls.append(query)
        return await _fake_v2({JOB: 0.92})(query, cands, **kw)
    monkeypatch.setattr(judge_infra, "judge", judge)
    for value in ("off", "shadow", "interleave", "banana"):     # the retired modes serve the lexical page
        _on(monkeypatch, search_experiment=value)
        assert not cs.v2_on()
        out = await _search("backlinks", limit=3)
        assert "verdict" not in out and "jobs" not in out and all(r["score"] is not None for r in out["results"])
    _v2(monkeypatch, typesafe_api_key="")
    assert not cs.v2_on()
    assert calls == [] and (await _rows()) == ([], [])
    _v2(monkeypatch)
    assert cs.v2_on() and (await _search("work email", limit=3))["verdict"] == "strong"


async def test_the_cap_keys_a_caller_by_identity_where_it_resolves():
    k = caller_keys.identity_key(7, "Agent@Example.com")
    assert k == caller_keys.identity_key(7, "agent@example.com ") and k is not None
    assert caller_keys.identity_key(None, "a@b") is None and caller_keys.identity_key(7, None) is None
    assert caller_keys.caller_key("tok") and caller_keys.caller_key("") is None


async def test_a_caller_past_the_judge_cap_gets_the_lexical_page(clients, monkeypatch):
    _v2(monkeypatch, search_judge_max_per_caller_hour=1)
    judged = []

    async def judge(query, cands, **kw):
        judged.append(query)
        return await _fake_v2({JOB: 0.92})(query, cands, **kw)
    monkeypatch.setattr(judge_infra, "judge", judge)

    async def identity(ctx, meta=None):
        return 7, "agent@example.com"
    monkeypatch.setattr(_mcp, "_search_identity", identity)
    first = await _search("work email", limit=3)
    second = await _search("work email again", limit=3)
    assert first["verdict"] == "strong" and second["verdict"] == "keyword" and judged == ["work email"]
    assert second["hint"] == "ranked by keywords only (the judge did not answer)"
    logs, _ = await _rows()
    assert (logs[1].verdict, logs[1].judge_error, logs[1].org_id, logs[1].user_email) == \
        ("keyword:rate_limited", "rate_limited", 7, "agent@example.com")


async def test_unresolved_mcp_callers_have_separate_judge_caps_by_address(clients, monkeypatch):
    _v2(monkeypatch, search_judge_max_per_caller_hour=1, client_ip_header="x-test-client-ip")
    monkeypatch.setattr(judge_infra, "judge", _fake_v2({JOB: 0.92}))
    results = []
    async with mcp_session(clients) as c:
        for ip, token in (
            ("192.0.2.1", "unknown-token-a"),
            ("192.0.2.1", "unknown-token-b"),
            ("192.0.2.2", "unknown-token-b"),
        ):
            c.headers["X-Test-Client-IP"] = ip
            r = await _rpc(c, "tools/call", {"name": "catalog_search", "arguments": {
                "query": "work email", "limit": 3,
            }}, token)
            assert r.status_code == 200, r.text
            results.append(r.json()["result"]["structuredContent"]["verdict"])

    assert results == ["strong", "keyword", "strong"]
    logs, _ = await _rows()
    assert [row.judge_error for row in logs] == [None, "rate_limited", None]
    assert all(row.org_id is None and row.user_email is None for row in logs)


async def test_unresolved_mcp_missing_address_shares_fallback_bucket(clients, monkeypatch):
    _v2(monkeypatch, search_judge_max_per_caller_hour=1, client_ip_header="x-test-client-ip")
    monkeypatch.setattr(judge_infra, "judge", _fake_v2({JOB: 0.92}))
    async with mcp_session(clients) as c:
        first = await _rpc(c, "tools/call", {"name": "catalog_search", "arguments": {
            "query": "work email", "limit": 3,
        }}, "unknown-token-a")
    assert first.status_code == 200
    assert first.json()["result"]["structuredContent"]["verdict"] == "strong"
    second = await _search("work email again", limit=3)
    assert second["verdict"] == "keyword"
    logs, _ = await _rows()
    assert [row.judge_error for row in logs] == [None, "rate_limited"]


async def test_unresolved_callers_share_one_cap_bucket(clients, monkeypatch):
    """The tool reads the catalog without validating a per-team token, so a made-up token reaches
    the judge; rotating one per search must not buy a fresh cap each time."""
    _v2(monkeypatch, search_judge_max_per_caller_hour=1)
    judged = []

    async def judge(query, cands, **kw):
        judged.append(query)
        return await _fake_v2({JOB: 0.92})(query, cands, **kw)
    monkeypatch.setattr(judge_infra, "judge", judge)
    tokens = iter(["made-up-1", "made-up-2"])

    async def identity(ctx, meta=None):
        next(tokens)
        return None, None                                                       # a new token, no identity
    monkeypatch.setattr(_mcp, "_search_identity", identity)
    first = await _search("work email", limit=3)
    second = await _search("work email again", limit=3)
    assert first["verdict"] == "strong" and second["verdict"] == "keyword" and judged == ["work email"]


async def test_a_failed_v2_serves_the_lexical_page(clients, monkeypatch):
    _v2(monkeypatch)

    async def boom(*a, **kw):
        raise RuntimeError("embedding exploded")
    monkeypatch.setattr(find, "recall_with_meaning", boom)
    out = await _search("backlinks", limit=3)
    assert out["verdict"] == "keyword" and out["count"] == 3
    logs, _ = await _rows()
    assert [(r.engine, r.judge_error, r.verdict) for r in logs] == [("v2", "error", "keyword:error")]


def test_the_hint_names_a_row_of_the_job_it_speaks_of():
    """With no routed row, the hint sends the agent to catalog_get on a row of the job; the page
    can lead with an endpoint the judge kept on its own, which is not one."""
    cat = catalog_store.load()
    g, unit = _job(cat, PLAIN, 0.9)
    other = next(e for e in cat.endpoints if catalog_store.browsable(e) and e.get("capability") not in (PLAIN, None))
    page = cs.Page(rows=[(other, 0.0), (g.rows[0]["ep"], 0.0)], total=2, tie_truncated=False, stats={}, hidden={},
                   steering=True, verdict=find.STRONG, jobs=[cs.Job(PLAIN, g.providers, 1)])
    hint = _mcp._verdict_hint(page, cat)
    assert f"catalog_get('{g.rows[0]['ep']['id']}')" in hint and other["id"] not in hint


def test_the_search_experiment_is_gone():
    import importlib.util

    from treg.config import Settings
    for module in ("treg.application.search_experiment", "treg.domain.catalog.interleave"):
        assert importlib.util.find_spec(module) is None
    assert not {"search_experiment_holdout_percent", "search_experiment_salt",
                "search_experiment_candidates"} & set(Settings.model_fields)
