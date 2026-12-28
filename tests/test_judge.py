"""The relevance judge client (infra.judge): it must abstain, never raise, and send every question
in one request; and the loose recall it reads (`store.candidates`)."""
from __future__ import annotations

import asyncio
import json
import re
import time

import httpx
import pytest

from treg.domain.catalog import store as catalog_store
from treg.config import get_settings
from treg.infra import judge as judge_infra
from treg.infra import kv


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


PLAT = {"type": "choice", "instructions": "which platform", "criteria": {"people": None, "none": "none"}}
PLAT_ANSWER = {"type": "choice", "choice": "people", "confidence": 0.9, "probabilities": {"people": 0.9, "none": 0.1}}
SHARED_QUERY = "find jane.doe@example.com"


@pytest.fixture
def shared(monkeypatch):
    """A shared store every "process" of the test reads; `_next_process` forgets a process's memory."""
    monkeypatch.setattr(kv, "configured", lambda: True)
    monkeypatch.setattr(kv, "_store", kv.LocalStore())
    judge_infra.clear_cache()
    yield kv._store
    judge_infra.clear_cache()


async def _next_process():
    await asyncio.gather(*judge_infra._shared_writes)
    judge_infra.clear_cache()


class _Judge:
    """A stub judge that counts its requests."""

    def __init__(self, answers=None, status=200):
        self.asked, self.status = 0, status
        self.answers = answers or {"c0": {"noul": 0.123456789}, "c1": {"noul": 0.93}, "x_plat": PLAT_ANSWER}

    async def __call__(self, query=SHARED_QUERY, model="jev-latest", url="https://judge.test/v1", providers=12):
        def handler(request):
            self.asked += 1
            return httpx.Response(self.status, json={"answers": self.answers})
        cands = [judge_infra.job_view("people.email.find", "Find a work email", "people", providers, ["Email finder"]),
                 {"id": "c1", "name": "", "summary": "", "capability": "", "platform": ""}]
        return await judge_infra.judge(query, cands, api_key="k", model=model, url=url, timeout_s=1.0,
                                       extra={"plat": PLAT}, transport=_transport(handler))


async def test_a_second_process_gets_the_stored_judgement_without_a_judge_request(shared):
    judge = _Judge()
    first = await judge()
    await _next_process()
    second = await judge()
    assert judge.asked == 1 and second.cached and not first.cached
    assert (second.probs, second.extra) == (first.probs, first.extra)
    # and that process's own memory answers from then on
    shared._texts.clear()
    assert (await judge()).cached and judge.asked == 1


async def test_the_stored_judgement_holds_no_query_and_expires(shared):
    await _Judge()()
    await _next_process()
    [(key, (expires, value))] = shared._texts.items()
    assert "jane" not in key + value and "example.com" not in key + value
    assert 0 < expires - time.monotonic() <= get_settings().search_judge_shared_ttl_s


@pytest.mark.parametrize("change", [{"query": "another task"}, {"model": "jev-2"}, {"url": "https://other.test/v1"},
                                    {"providers": 13}])
async def test_a_changed_request_never_reads_an_old_judgement(shared, change):
    """`providers` stands for the catalog: a tool added to, or paused in, a job changes its card."""
    judge = _Judge()
    await judge()
    await _next_process()
    assert not (await judge(**change)).cached and judge.asked == 2


@pytest.mark.parametrize("judge", [
    _Judge(status=500),
    _Judge({"c0": {"noul": 0.1}, "x_plat": PLAT_ANSWER}),
    _Judge({"c0": {"noul": 0.1}, "c1": {"noul": 7}, "x_plat": PLAT_ANSWER}),
    _Judge({"c0": {"noul": 0.1}, "c1": {"noul": 0.2}, "x_plat": {"type": "choice"}}),
], ids=["failed", "missing-candidate", "not-a-probability", "no-choice"])
async def test_a_failed_or_partial_answer_is_not_shared(shared, judge):
    await judge()
    await _next_process()
    assert shared._texts == {}


@pytest.mark.parametrize("entry", ["", "not json", "[]", "[[0.1],{}]", '[[0.1,NaN],{"plat":{"choice":"none","confidence":1,"probabilities":{}}}]',
                                   '[[0.1,0.2],{"plat":{"choice":"gone","confidence":1,"probabilities":{}}}]'])
async def test_an_unreadable_entry_is_a_miss_and_is_replaced(shared, entry):
    judge = _Judge()
    await judge()
    await _next_process()
    [key] = shared._texts
    await shared.set_text(key, entry, 60)
    assert (await judge()).probs == [0.123456789, 0.93] and judge.asked == 2
    await _next_process()
    assert (await judge()).cached and judge.asked == 2


async def test_stored_numbers_kept_as_text_are_read_as_numbers():
    asked = {"name": {"type": "noul"}, "plat": PLAT}
    entry = json.dumps([["0.1"], {"name": "0.5", "plat": {"choice": "people", "confidence": "0.9",
                                                          "probabilities": {"people": "0.9"}}}])
    assert judge_infra._whole(entry, 1, asked) == (
        [0.1], {"name": 0.5, "plat": {"choice": "people", "confidence": 0.9, "probabilities": {"people": 0.9}}})


async def test_a_hanging_store_costs_one_bounded_read_and_serves_again_once_it_recovers(shared, monkeypatch):
    monkeypatch.setattr(kv, "_OPTIONAL_TIMEOUT_S", 0.05)
    store = kv.RedisStore("redis://127.0.0.1:1")
    hanging, kept = True, {}

    async def get(key):
        if hanging:
            await asyncio.sleep(60)
        return kept.get(key)

    async def put(key, value, ex):
        if hanging:
            await asyncio.sleep(60)
        kept[key] = value
    monkeypatch.setattr(store, "_client", type("Client", (), {"get": staticmethod(get), "set": staticmethod(put)}))
    monkeypatch.setattr(kv, "_store", store)
    judge = _Judge()
    t0 = time.monotonic()
    assert (await judge()).probs == [0.123456789, 0.93]
    assert time.monotonic() - t0 < 5
    await _next_process()
    hanging = False                       # traffic goes on: the very next search shares again
    assert not (await judge()).cached
    await _next_process()
    assert (await judge()).cached and judge.asked == 2


@pytest.mark.parametrize("off", ["ttl", "store"])
async def test_without_sharing_each_process_asks_for_itself(shared, monkeypatch, off):
    if off == "ttl":
        monkeypatch.setattr(get_settings(), "search_judge_shared_ttl_s", 0)
    else:
        monkeypatch.setattr(kv, "configured", lambda: False)
    judge = _Judge()
    await judge()
    await _next_process()
    await judge()
    assert judge.asked == 2 and shared._texts == {}
