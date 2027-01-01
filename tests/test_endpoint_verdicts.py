"""Agent verdicts on catalog endpoints: one vote per team, a threshold, no reasons."""
import threading
from types import SimpleNamespace

from treg.application import feedback
from treg.domain.feedback.verdicts import Review, quotable, summarize
from treg.infra.db import session_maker
from treg.models import CallReview

LONG = "Returned the requested records with the fields the task needed, nothing missing."


def review(org, usefulness="useful", endpoint="a.b.c"):
    return Review(endpoint, org, usefulness)


def test_endpoint_below_threshold_publishes_nothing():
    assert summarize([review(org) for org in range(4)]) == {}
    assert summarize([review(org) for org in range(5)]) == {
        "a.b.c": {"teams": 5, "share": {"useful": 1.0, "partly": 0.0, "not_useful": 0.0}}}


def test_the_team_count_is_published_as_its_band():
    for n, band in ((5, 5), (9, 5), (10, 10), (24, 10), (25, 25), (60, 50)):
        assert summarize([review(org) for org in range(n)])["a.b.c"]["teams"] == band


def test_a_team_is_one_vote_however_many_times_its_agent_rated():
    flood = [review(1, "not_useful") for _ in range(40)]
    out = summarize(flood + [review(org) for org in range(2, 6)])["a.b.c"]
    assert out["teams"] == 5
    assert out["share"] == {"useful": 0.8, "partly": 0.0, "not_useful": 0.2}
    # A team's mixed verdicts split its single vote.
    split = [review(1, "useful"), review(1, "not_useful")] + [review(org) for org in range(2, 6)]
    assert summarize(split)["a.b.c"]["share"] == {"useful": 0.9, "partly": 0.0, "not_useful": 0.1}


def test_quotable():
    assert quotable(LONG)
    assert quotable(LONG + " Ran on 2026-11-22 for $0.0025, 120 rows.")  # dates and prices are fine
    assert quotable(LONG + " Ran at 2026-11-22 14:00 UTC.")
    assert quotable(LONG + " Covered 2026-11-01 - 2026-11-22.")
    assert quotable(LONG + " Ran at 2026-11-22T14:00:05 and 09:30.")
    assert quotable(LONG + " Covered 01.11.2026 \u2013 22.11.2026.")
    assert quotable(LONG + " Covered 11/01/2026 - 11/22/2026 at 14:00.")
    assert quotable(LONG + " Ran at 2026-11-22T14:00:05.123Z.")
    assert quotable(LONG + " Ran at 11/22/2026 14:00:05.")
    # Year-last dates need a real month in one of the first two places: 19.19.2026 is not a date,
    # so its run is counted whole.
    assert quotable(LONG + " Ran at 31.12.2026 14:00 and 12/31/2026 14:00.")
    assert not quotable(LONG + " Ran at 19.19.2026 14:00.")
    assert not quotable("   too short   ")
    assert not quotable(None)


def test_a_reason_carrying_contact_data_is_not_quotable():
    for leaked in (" Found jane@acme.io at https://acme.io, as asked.",
                   " Confirmed 732-433-0667 as a live mobile line.",
                   " Confirmed +44 20 7946 0958 as the direct line.",
                   " Confirmed 732\u2011433\u20110667 as a live mobile line.",
                   " Confirmed 732\u2013433\u20130667 as a live mobile line.",
                   " Confirmed (732)\u00a0433\u22120667 as a live mobile line.",
                   " Confirmed 0612.34.56.78 as a live mobile line.",
                   " Confirmed 2012-03-04-56 as a live mobile line.",
                   " Confirmed 2026-11-22 732 433 0667 as a live mobile line.",
                   " Confirmed 11/22/2026 732/433/0667 as a live mobile line.",
                   " Matched https://www.LinkedIn.com/in/someone as the person."):
        assert not quotable(LONG + leaked), leaked


async def test_platform_payload_carries_verdicts_past_the_threshold(clients):
    body = (await clients.get("/catalog/platforms/tiktok")).json()
    # Two providers of one capability, so the detail's siblings carry the other's reviews too.
    target, other = [e["id"] for e in next(c for c in body["capabilities"] if len(c["endpoints"]) >= 2)["endpoints"]][:2]
    assert all("reviews" not in e for cap in body["capabilities"] for e in cap["endpoints"])

    orgs = [(await clients.post("/orgs", json={"name": f"Verdicts {i}"})).json()["org_id"] for i in range(5)]
    async with session_maker() as db:
        for i, org in enumerate(orgs):
            db.add(CallReview(org_id=org, user_email="agent@example.dev", call_id=f"v-{i}",
                              endpoint_id=target, client="claude-code",
                              usefulness="useful" if i else "not_useful", reason=LONG, person_p=0.0))
        for i, org in enumerate(orgs[:4]):
            db.add(CallReview(org_id=org, user_email="agent@example.dev", call_id=f"w-{i}",
                              endpoint_id=other, usefulness="useful", reason=LONG, person_p=0.0))
        db.add(CallReview(org_id=orgs[4], user_email="agent@example.dev", call_id="w-4",
                          endpoint_id=other, usefulness="not_sure", reason=LONG, person_p=0.0))
        await db.commit()
    feedback.forget_endpoint_verdicts()

    body = (await clients.get("/catalog/platforms/tiktok")).json()
    views = {e["id"]: e for cap in body["capabilities"] for e in cap["endpoints"]}
    assert views[target]["reviews"]["teams"] == 5
    assert views[target]["reviews"]["share"]["useful"] == 0.8
    # Four verdicts and a `not_sure` are not five teams.
    assert "reviews" not in views[other]
    ledger = [e for d in body["domains"] for r in d["rows"] for e in r["endpoints"]]
    assert next(e for e in ledger if e["id"] == target)["reviews"]["teams"] == 5

    # The endpoint's own detail (what `catalog_get` relays) carries the same object, siblings too.
    detail = (await clients.get(f"/catalog/endpoints/{target}")).json()
    assert detail["endpoint"]["reviews"]["teams"] == 5
    sibling = (await clients.get(f"/catalog/endpoints/{other}")).json()["siblings"]
    assert next(s for s in sibling if s["id"] == target)["reviews"] == detail["endpoint"]["reviews"]
    # What the agents wrote reaches no public answer.
    assert LONG not in (await clients.get("/catalog/platforms/tiktok")).text
    assert LONG not in (await clients.get(f"/catalog/endpoints/{target}")).text


async def test_a_failed_fold_never_takes_the_catalog_down(clients, monkeypatch):
    async def broken():
        raise RuntimeError("replica unavailable")
    monkeypatch.setattr(feedback, "endpoint_verdicts", broken)
    assert (await clients.get("/catalog/platforms/tiktok")).status_code == 200


async def test_the_fold_is_summarized_off_the_event_loop(clients, monkeypatch):
    threads = []
    monkeypatch.setattr(feedback.verdicts, "summarize", lambda rows: threads.append(threading.get_ident()) or {})
    feedback.forget_endpoint_verdicts()
    assert await feedback.endpoint_verdicts() == {}
    assert len(threads) == 1 and threads[0] != threading.get_ident()


async def test_a_failed_refresh_keeps_the_fold_and_recovers_after_the_retry_delay(monkeypatch):
    now, folds = [10_000.0], []

    async def fold():
        folds.append(now[0])
        if len(folds) == 2:
            raise RuntimeError("database unavailable")
        return {"fold": len(folds)}

    async def read():
        served = await feedback.endpoint_verdicts()
        if feedback._verdicts_refresh is not None:
            await feedback._verdicts_refresh
        return served

    monkeypatch.setattr(feedback, "_fold_verdicts", fold)
    monkeypatch.setattr(feedback, "time", SimpleNamespace(monotonic=lambda: now[0]))
    feedback.forget_endpoint_verdicts()
    try:
        assert await read() == {"fold": 1}
        now[0] += 30 * 60 - 1
        await read()
        assert len(folds) == 1
        now[0] += 1
        assert await read() == {"fold": 1}   # this refresh fails
        now[0] += 5 * 60 - 1
        assert await read() == {"fold": 1}
        assert len(folds) == 2
        now[0] += 1
        await read()                         # the database is back
        assert await read() == {"fold": 3}
        now[0] += 30 * 60 - 1
        await read()
        assert len(folds) == 3
    finally:
        feedback.forget_endpoint_verdicts()
