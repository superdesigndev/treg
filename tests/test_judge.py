"""The relevance judge client (infra.judge): it must abstain, never raise, and send every question
in one request; and the loose recall it reads (`store.candidates`)."""
from __future__ import annotations

import json
import re

import httpx

from treg.domain.catalog import store as catalog_store
from treg.infra import judge as judge_infra


def test_candidates_admit_on_one_hit_and_hold_no_routed_rows():
    """The gate zeroes "apple stock closing prices for last year" (six rare words, four must hit);
    the judge's recall admits the daily-price rows on `stock`/`prices` alone and leaves routed
    parents to `with_routed_parents`."""
    cat = catalog_store.load()
    q = "apple stock closing prices for last year"
    assert catalog_store.search(q, cat)[1] == 0
    cands = catalog_store.candidates(q, cat, 40)
    ids = [ep["id"] for ep, _ in cands]
    assert "tiingo.daily.prices" in ids
    assert all(ep.get("kind") != "routed" for ep, _ in cands)
    assert len(cands) <= 40 and [s for _, s in cands] == sorted((s for _, s in cands), reverse=True)


def _transport(handler):
    return httpx.MockTransport(handler)


async def _judge(handler, query="scrape a page", n=2, timeout_s=1.0):
    cands = [{"id": f"c{i}", "name": "", "summary": "", "capability": "", "platform": ""} for i in range(n)]
    return await judge_infra.judge(query, cands, api_key="k", model="jev-latest", url="https://judge.test/v1",
                                   timeout_s=timeout_s, transport=_transport(handler))


async def test_judge_parses_probabilities_in_candidate_order_and_caches():
    judge_infra.clear_cache()
    seen = []

    def handler(request):
        body = json.loads(request.content)
        seen.append(body)
        assert body["model"] == "jev-latest" and set(body["questions"]) == {"c0", "c1"}
        assert "criteria" not in body["questions"]["c0"]     # the experiment's question, unchanged
        assert list(body["state"]["candidates"]) == ["endpoint c0", "endpoint c1"]
        return httpx.Response(200, json={"answers": {"c0": {"type": "noul", "noul": 0.12},
                                                     "c1": {"type": "noul", "noul": 0.93}},
                                         "usage": {"input_tokens": 321, "output_tokens": 7}})

    v = await _judge(handler)
    assert v.probs == [0.12, 0.93] and v.error is None and v.tokens_in == 321 and not v.cached
    again = await _judge(handler)
    assert again.probs == [0.12, 0.93] and again.cached
    assert len(seen) == 1                                    # the second answer came from the cache


async def test_judge_sends_criteria_and_extra_questions_in_the_same_request():
    judge_infra.clear_cache()
    seen = []

    def handler(request):
        body = json.loads(request.content)
        seen.append(body)
        return httpx.Response(200, json={"answers": {"c0": {"noul": 0.2}, "x_name": {"noul": 0.97}}})

    cands = [{"id": "c0", "name": "", "summary": "", "capability": "", "platform": ""}]
    kw = dict(api_key="k", model="jev-latest", url="https://judge.test/v1", timeout_s=1.0,
              transport=_transport(handler))
    crit = {"true": "fits", "false": "does not"}
    v = await judge_infra.judge("google", cands, criteria=crit, extra={"name": {"type": "noul", "instructions": "a name"}}, **kw)
    assert v.probs == [0.2] and v.extra == {"name": 0.97}
    assert seen[0]["questions"]["c0"]["criteria"] == crit and "x_name" in seen[0]["questions"]
    again = await judge_infra.judge("google", cands, criteria=crit, extra={"name": {"type": "noul", "instructions": "a name"}}, **kw)
    assert again.cached and again.extra == {"name": 0.97}
    # other questions are another answer: not served from that cache entry
    await judge_infra.judge("google", cands, **kw)
    assert len(seen) == 2


async def test_judge_asks_a_job_its_own_question_and_answers_a_choice():
    judge_infra.clear_cache()
    seen = []

    def handler(request):
        body = json.loads(request.content)
        seen.append(body)
        return httpx.Response(200, json={"answers": {
            "c0": {"noul": 0.8}, "c1": {"noul": 0.3},
            "x_plat": {"type": "choice", "choice": "people", "confidence": 0.9,
                       "probabilities": {"people": 0.9, "none": 0.1}}}})

    kw = dict(api_key="k", model="jev-latest", url="https://judge.test/v1", timeout_s=1.0,
              transport=_transport(handler))
    cands = [judge_infra.job_view("people.email.find", "Find a work email", "people", 12, ["Email finder"]),
             {"id": "hunter.people.email.find", "name": "", "summary": "", "capability": "", "platform": ""}]
    plat = {"type": "choice", "instructions": "which platform", "criteria": {"people": "People", "none": "none"}}
    job_crit = {"true": "does the job", "false": "does not"}
    v = await judge_infra.judge("work email", cands, job_criteria=job_crit, extra={"plat": plat}, **kw)
    assert v.probs == [0.8, 0.3]
    assert v.extra == {"plat": {"choice": "people", "confidence": 0.9, "probabilities": {"people": 0.9, "none": 0.1}}}
    q = seen[0]["questions"]
    assert q["c0"]["instructions"].startswith("Tools that do the job `job people.email.find`") and q["c0"]["criteria"] == job_crit
    assert q["c1"]["instructions"].startswith("Calling the API endpoint `endpoint hunter.people.email.find`")
    assert seen[0]["state"]["candidates"]["job people.email.find"]["providers"] == 12
    assert (await judge_infra.judge("work email", cands, job_criteria=job_crit, extra={"plat": plat}, **kw)).cached
    # the same ids asked as endpoints are another answer
    as_endpoints = [{k: v for k, v in c.items() if k != "job"} for c in cands]
    await judge_infra.judge("work email", as_endpoints, extra={"plat": plat}, **kw)
    assert len(seen) == 2


async def test_every_question_names_its_own_candidate_whatever_the_order():
    """A question points at its candidate by the key it has in the state, never by position: Jev reads
    a neighbour of a long list when it has to count. A job and an endpoint sharing an id stay two
    candidates."""
    judge_infra.clear_cache()
    cands = [{"id": "news.company", "name": "Company news", "summary": "", "capability": "", "platform": "companies"},
             judge_infra.job_view("people.email.find", "Find a work email", "people", 12, ["Email finder"]),
             {"id": "people.email.find", "name": "Direct lookup", "summary": "", "capability": "", "platform": "people"}]
    fit = {"Company news": 0.1, "Find a work email": 0.8, "Direct lookup": 0.3}

    def handler(request):
        body = json.loads(request.content)
        answers = {}
        for qid, q in body["questions"].items():
            named = body["state"]["candidates"][re.search(r"`([^`]+)`", q["instructions"])[1]]
            answers[qid] = {"noul": fit[named.get("name") or named["job"]]}
        return httpx.Response(200, json={"answers": answers})

    kw = dict(api_key="k", model="jev-latest", url="https://judge.test/v1", timeout_s=1.0,
              transport=_transport(handler))
    assert (await judge_infra.judge("work email", cands, **kw)).probs == [0.1, 0.8, 0.3]
    assert (await judge_infra.judge("work email", cands[::-1], **kw)).probs == [0.3, 0.8, 0.1]


async def test_with_no_candidates_only_the_extra_questions_are_asked():
    judge_infra.clear_cache()
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"answers": {"x_name": {"noul": 0.1}}})

    kw = dict(api_key="k", model="jev-latest", url="https://judge.test/v1", timeout_s=1.0,
              transport=_transport(handler))
    assert (await judge_infra.judge("weather", [], **kw)).probs == [] and not seen       # nothing to ask
    v = await judge_infra.judge("weather", [], extra={"name": {"type": "noul", "instructions": "a name"}}, **kw)
    assert v.probs == [] and v.extra == {"name": 0.1}
    assert set(seen[0]["questions"]) == {"x_name"} and seen[0]["state"]["candidates"] == {}


async def test_judge_abstains_on_timeout_http_error_and_bad_body():
    judge_infra.clear_cache()

    def slow(request):
        raise httpx.ReadTimeout("slow", request=request)
    v = await _judge(slow)
    assert v.probs is None and v.error == "timeout"

    def denied(request):
        return httpx.Response(403, json={"detail": "no"})
    v = await _judge(denied, query="other")
    assert v.probs is None and v.error == "http_403"

    def garbage(request):
        return httpx.Response(200, json={"answers": {}})
    v = await _judge(garbage, query="third")
    assert v.probs is None and v.error == "KeyError"


async def test_a_judge_refusal_is_logged_as_an_error_once_per_window(caplog, monkeypatch):
    """No credit (402) or a bad key (401/403) fails every search after it; the keyword page hides
    that, so it reaches error tracking: once, not once per search. A throttle (429) does not."""
    judge_infra.clear_cache()
    caplog.set_level("ERROR", logger="treg.judge")

    def broke(request):
        return httpx.Response(402, json={"detail": "insufficient credit"})
    for q in ("one", "two"):
        assert (await _judge(broke, query=q)).error == "http_402"
    assert [r.levelname for r in caplog.records] == ["ERROR"]
    assert "402" in caplog.records[0].getMessage()

    def busy(request):
        return httpx.Response(429)
    await _judge(busy, query="three")
    assert len(caplog.records) == 1

    clock = judge_infra.time.monotonic() + judge_infra._OUTAGE_LOG_EVERY_S + 1
    monkeypatch.setattr(judge_infra.time, "monotonic", lambda: clock)
    await _judge(broke, query="four")
    assert len(caplog.records) == 2


# ---- application: every arm gets a page -----------------------------------------------------------
