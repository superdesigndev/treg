"""Promo campaign links: `/?promo=<code>` pays a campaign's amount in place of the signup gift, for a
capped number of new verified users, and its video switch is read when credit is spent."""
from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlmodel import select

from conftest import make_upstream, unproven_member, verified_identity, verified_signup
from treg.api import app
from treg.config import get_settings
from treg.domain import money
from treg.domain.identity import promotions
from treg.infra.db import reset_db, session_maker
from treg.models import CreditBlock, LedgerEntry, Org, PromoCampaign
from treg.routers.signup_cookies import PROMO_COOKIE
from treg.timeutil import utcnow_naive

ADMIN = "ENV-ADMIN-SECRET"
STAFF = {"X-Treg-Token": ADMIN}


@pytest.fixture
async def c(monkeypatch):
    monkeypatch.setenv("TREG_ADMIN_TOKEN", ADMIN)
    get_settings.cache_clear()
    await reset_db()
    app.state.http = AsyncClient(transport=ASGITransport(app=make_upstream()), base_url="http://upstream")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://registry") as client:
        yield client
    await app.state.http.aclose()
    get_settings.cache_clear()


def _promo(code: str) -> dict:
    return {"Cookie": f"{PROMO_COOKIE}={code}"}


async def _campaign(c, code="creator", amount_usd=20, cap=2, **extra):
    r = await c.post("/admin/promo-campaigns", headers=STAFF,
                     json={"code": code, "amount_usd": amount_usd, "cap": cap, **extra})
    assert r.status_code == 200, r.text
    return r.json()


async def _signup(c, email, code=None):
    r = await verified_signup(c, json={"email": email}, headers=_promo(code) if code else None)
    assert r.status_code == 200, r.text
    return r.json()["org_id"]


async def _blocks(org_id):
    async with session_maker() as db:
        return [(b.kind, b.amount_micro, b.campaign_id) for b in (await db.execute(
            select(CreditBlock).where(CreditBlock.org_id == org_id))).scalars().all()]


async def _claimed(code):
    async with session_maker() as db:
        return (await db.execute(select(PromoCampaign.claimed).where(PromoCampaign.code == code))).scalar_one()


async def test_a_promo_link_pays_the_campaign_amount_in_place_of_the_gift(c):
    made = await _campaign(c, amount_usd=20, cap=2)
    org_id = await _signup(c, "viewer@example.org", "creator")
    async with session_maker() as db:
        campaign_id = (await db.execute(select(PromoCampaign.id))).scalar_one()
        org = await db.get(Org, org_id)
        entries = (await db.execute(select(LedgerEntry).where(LedgerEntry.org_id == org_id))).scalars().all()
    assert await _blocks(org_id) == [("campaign", 20_000_000, campaign_id)]
    assert org.balance_micro == 20_000_000
    assert [(e.kind, e.meta["source"]) for e in entries] == [("grant", "campaign")]
    assert made["spots_left"] == 2 and await _claimed("creator") == 1


async def test_once_the_spots_are_gone_a_signup_gets_the_normal_gift(c):
    await _campaign(c, cap=1)
    await _signup(c, "first@example.org", "creator")
    later = await _signup(c, "second@example.org", "creator")
    assert await _blocks(later) == [("promotional", get_settings().promo_grant_micro, None)]
    assert await _claimed("creator") == 1


async def test_two_signups_racing_for_the_last_spot_take_it_once(c):
    await _campaign(c, cap=1)
    # Prove the four inboxes one by one (the OTP helper is sequential), then race the team creations.
    tokens = [await verified_identity(c, f"racer{i}@example.org") for i in range(4)]

    async def team(index, token):
        r = await c.post("/orgs", json={"name": f"racer-team-{index}"},
                         headers={"X-Treg-Token": token, **_promo("creator")})
        assert r.status_code == 200, r.text
        return r.json()["org_id"]

    orgs = await asyncio.gather(*(team(i, token) for i, token in enumerate(tokens)))
    kinds = sorted([kind for org_id in orgs for kind, _, _ in await _blocks(org_id)])
    assert kinds == ["campaign", "promotional", "promotional", "promotional"]
    assert await _claimed("creator") == 1


@pytest.mark.parametrize("setup", ["ended", "inactive", "unknown"])
async def test_a_campaign_that_cannot_give_pays_the_normal_gift(c, setup):
    if setup == "ended":
        await _campaign(c, ends_at=(utcnow_naive() - timedelta(minutes=1)).isoformat())
    elif setup == "inactive":
        await _campaign(c)
        assert (await c.patch("/admin/promo-campaigns/creator", headers=STAFF, json={"active": False})).status_code == 200
    org_id = await _signup(c, "viewer@example.org", "creator")
    assert await _blocks(org_id) == [("promotional", get_settings().promo_grant_micro, None)]


async def test_an_inbox_gets_one_gift_through_any_alias(c):
    await _campaign(c, cap=5)
    first = await _signup(c, "jane.doe@gmail.com", "creator")
    second = await _signup(c, "janedoe+again@gmail.com", "creator")
    assert [kind for kind, _, _ in await _blocks(first)] == ["campaign"]
    assert await _blocks(second) == []
    assert await _claimed("creator") == 1


async def test_an_unverified_member_uses_no_spot(c):
    await _campaign(c, cap=1)
    host = await verified_signup(c, json={"email": "host@example.org"})
    c.headers["X-Treg-Token"] = host.json()["token"]
    member = await unproven_member(c, "unproven@example.org")
    del c.headers["X-Treg-Token"]
    r = await c.post("/orgs", json={"name": "unproven"},
                     headers={"X-Treg-Token": member["token"], **_promo("creator")})
    assert r.status_code == 200, r.text
    assert await _blocks(r.json()["org_id"]) == []
    assert await _claimed("creator") == 0


async def test_the_video_switch_is_read_when_credit_is_spent(c):
    await _campaign(c, video_allowed=True)
    org_id = await _signup(c, "video@example.org", "creator")
    async with session_maker() as db:
        hold = await money.reserve(db, org_id, "video", 600, purchased_only=True)
        assert await money.settle(db, hold) > 0
    # Switched off: credit already granted stops paying for purchased-only platforms.
    assert (await c.patch("/admin/promo-campaigns/creator", headers=STAFF,
                          json={"video_allowed": False})).status_code == 200
    async with session_maker() as db:
        with pytest.raises(money.PurchasedCreditShort):
            await money.reserve(db, org_id, "video", 600, purchased_only=True)
        # Other calls still spend it.
        hold = await money.reserve(db, org_id, "search", 600)
        assert await money.settle(db, hold) > 0


async def test_a_purchased_only_settle_skips_a_switched_off_campaign_block(c):
    await _campaign(c, video_allowed=True)
    org_id = await _signup(c, "overrun@example.org", "creator")
    async with session_maker() as db:
        hold = await money.reserve(db, org_id, "video", 600, purchased_only=True)
    assert (await c.patch("/admin/promo-campaigns/creator", headers=STAFF,
                          json={"video_allowed": False})).status_code == 200
    async with session_maker() as db:
        assert await money.settle(db, hold) == 0
    assert await _blocks(org_id) == [("campaign", 20_000_000, 1)]


async def test_staff_create_change_and_list_campaigns(c):
    assert (await c.post("/admin/promo-campaigns", headers=STAFF,
                         json={"code": "Bad Code", "amount_usd": 20, "cap": 1})).status_code == 400
    assert (await c.post("/admin/promo-campaigns", headers=STAFF,
                         json={"code": "big", "amount_usd": 5000, "cap": 1})).status_code == 400
    await _campaign(c, cap=3)
    assert (await c.post("/admin/promo-campaigns", headers=STAFF,
                         json={"code": "creator", "amount_usd": 20, "cap": 1})).status_code == 400
    assert (await c.patch("/admin/promo-campaigns/nobody", headers=STAFF, json={"cap": 1})).status_code == 404
    assert (await c.patch("/admin/promo-campaigns/creator", headers=STAFF, json={})).status_code == 400
    changed = await c.patch("/admin/promo-campaigns/creator", headers=STAFF, json={"amount_usd": 15, "cap": 10})
    assert changed.status_code == 200 and changed.json()["amount_micro"] == 15_000_000
    await _signup(c, "one@example.org", "creator")
    [row] = (await c.get("/admin/promo-campaigns", headers=STAFF)).json()["campaigns"]
    assert (row["code"], row["claimed"], row["spots_left"], row["teams"], row["unspent_micro"]) == (
        "creator", 1, 9, 1, 15_000_000)
    user = await verified_signup(c, json={"email": "outsider@example.org"})
    outsider = {"X-Treg-Token": user.json()["token"]}
    assert (await c.get("/admin/promo-campaigns", headers=outsider)).status_code in (401, 403)
    assert (await c.post("/admin/promo-campaigns", headers=outsider,
                         json={"code": "mine", "amount_usd": 20, "cap": 1})).status_code in (401, 403)


async def test_the_landing_page_shows_the_offer_and_parks_the_code(c):
    await _campaign(c, amount_usd=20, cap=1)
    r = await c.get("/?promo=creator")
    assert r.status_code == 200
    assert "New treg accounts" in r.text and "$20 in free credit" in r.text
    assert r.cookies.get(PROMO_COOKIE) == "creator"
    await _signup(c, "taken@example.org", "creator")
    full = await c.get("/?promo=creator")
    assert "$20 in free credit" not in full.text
    assert (await c.get("/?promo=nothing")).status_code == 200


async def test_the_offer_bar_is_pinned_to_the_bottom_clear_of_the_navigation(c):
    await _campaign(c, amount_usd=20, cap=1)
    r = await c.get("/?promo=creator")
    bar = r.text[r.text.index('<div role="note"'):]
    assert "position:fixed" in bar and "bottom:0" in bar and "Create account" in bar
    assert bar.index("Create account") < bar.index("</body>")
    assert "body{padding-bottom" not in r.text
    assert "$20 free from your link</span>" in r.text


async def test_an_existing_user_gets_nothing_for_another_team(c):
    await _campaign(c, cap=5)
    first = await verified_signup(c, json={"email": "regular@example.org"})
    assert [kind for kind, _, _ in await _blocks(first.json()["org_id"])] == ["promotional"]
    second = await c.post("/orgs", json={"name": "second"},
                          headers={"X-Treg-Token": first.json()["token"], **_promo("creator")})
    assert second.status_code == 200, second.text
    assert await _blocks(second.json()["org_id"]) == []
    third = await c.post("/orgs", json={"name": "third"},
                         headers={"X-Treg-Token": first.json()["token"], **_promo("creator")})
    assert await _blocks(third.json()["org_id"]) == []
    assert await _claimed("creator") == 0


async def test_ordinary_calls_spend_other_free_credit_before_campaign_credit(c):
    await _campaign(c, video_allowed=True)
    org_id = await _signup(c, "order@example.org", "creator")
    async with session_maker() as db:
        await money.grant(db, org_id, amount_micro=5_000_000, kind="referral", once=False)
        await db.commit()
        hold = await money.reserve(db, org_id, "search", 1_000_000)
        assert await money.settle(db, hold) == 1_000_000
    async with session_maker() as db:
        left = {b.kind: b.remaining_micro for b in (await db.execute(
            select(CreditBlock).where(CreditBlock.org_id == org_id))).scalars().all()}
    assert left == {"campaign": 20_000_000, "referral": 4_000_000}


async def test_a_campaign_pays_when_the_signup_gift_is_zero(c, monkeypatch):
    monkeypatch.setenv("TREG_PROMO_GRANT_MICRO", "0")
    get_settings.cache_clear()
    await _campaign(c, cap=1)
    assert await _blocks(await _signup(c, "zero@example.org", "creator")) == [("campaign", 20_000_000, 1)]
    assert await _blocks(await _signup(c, "plain@example.org")) == []
    assert await _blocks(await _signup(c, "late@example.org", "creator")) == []


async def test_making_a_team_drops_the_parked_promo_code(c):
    await _campaign(c, cap=5)
    first = await verified_signup(c, json={"email": "shared@example.org"})
    r = await c.post("/orgs", json={"name": "again"},
                     headers={"X-Treg-Token": first.json()["token"], **_promo("creator")})
    assert r.status_code == 200, r.text
    assert any(h.startswith(f'{PROMO_COOKIE}=""') or h.startswith(f"{PROMO_COOKIE}=;")
               for h in r.headers.get_list("set-cookie"))


async def test_a_duplicate_code_that_slips_past_the_check_is_a_400(c, monkeypatch):
    await _campaign(c, cap=1)

    async def unchecked(db, *, code, amount_micro, cap, **_):
        campaign = PromoCampaign(code=code, amount_micro=amount_micro, cap=cap)
        db.add(campaign)
        return campaign

    monkeypatch.setattr(promotions, "create_campaign", unchecked)
    r = await c.post("/admin/promo-campaigns", headers=STAFF,
                     json={"code": "creator", "amount_usd": 20, "cap": 1})
    assert r.status_code == 400 and "already exists" in r.text


async def test_a_return_visit_with_the_parked_code_still_shows_the_offer(c):
    await _campaign(c, amount_usd=20, cap=1)
    first = await c.get("/?promo=creator")
    assert first.cookies.get(PROMO_COOKIE) == "creator"
    back = await c.get("/", headers=_promo("creator"))
    assert "$20 free from your link" in back.text and "New treg accounts" in back.text
    assert PROMO_COOKIE not in back.headers.get("set-cookie", "")
    c.cookies.clear()
    assert "free from your link" not in (await c.get("/")).text


async def test_the_first_team_reply_says_what_the_link_gave(c):
    await _campaign(c, amount_usd=20, cap=1)
    linked = await verified_signup(c, json={"email": "said@example.org"}, headers=_promo("creator"))
    assert linked.json()["campaign_credit_micro"] == 20_000_000
    plain = await verified_signup(c, json={"email": "quiet@example.org"})
    assert "campaign_credit_micro" not in plain.json()


async def test_a_tiered_campaign_pays_each_spot_by_its_number(c):
    await _campaign(c, amount_usd=30, cap=3, tiers=[{"spots": 2, "amount_usd": 40}])
    assert "$40 in free credit" in (await c.get("/?promo=creator")).text
    paid = []
    for n in range(3):
        org = await _signup(c, f"tier{n}@example.org", "creator")
        paid += [amount for kind, amount, _ in await _blocks(org) if kind == "campaign"]
    assert paid == [40_000_000, 40_000_000, 30_000_000]
    [row] = (await c.get("/admin/promo-campaigns", headers=STAFF)).json()["campaigns"]
    assert row["tiers"] == [{"spots": 2, "amount_micro": 40_000_000}] and row["spots_left"] == 0


async def test_several_tiers_pay_in_order_then_the_campaign_amount(c):
    tiers = [{"spots": 1, "amount_usd": 40}, {"spots": 2, "amount_usd": 30}]
    await _campaign(c, amount_usd=20, cap=4, tiers=tiers)
    paid = []
    for n in range(4):
        org = await _signup(c, f"step{n}@example.org", "creator")
        paid += [amount for kind, amount, _ in await _blocks(org) if kind == "campaign"]
    assert paid == [40_000_000, 30_000_000, 30_000_000, 20_000_000]


async def test_tiers_added_to_a_running_campaign_count_spots_already_taken(c):
    await _campaign(c, amount_usd=20, cap=5)
    await _signup(c, "early@example.org", "creator")
    r = await c.patch("/admin/promo-campaigns/creator", headers=STAFF,
                      json={"tiers": [{"spots": 2, "amount_usd": 40}], "amount_usd": 30})
    assert r.status_code == 200 and r.json()["next_amount_micro"] == 40_000_000
    second = await _signup(c, "second@example.org", "creator")
    assert ("campaign", 40_000_000) in [(k, a) for k, a, _ in await _blocks(second)]
    assert "$30 in free credit" in (await c.get("/?promo=creator")).text
    cleared = await c.patch("/admin/promo-campaigns/creator", headers=STAFF, json={"clear_tiers": True})
    assert cleared.json()["tiers"] is None and cleared.json()["next_amount_micro"] == 30_000_000


async def test_bad_tiers_are_refused(c):
    six = [{"spots": 1, "amount_usd": 10}] * 6
    for tiers in (six, [], [{"spots": 1, "amount_usd": 5000}]):
        r = await c.post("/admin/promo-campaigns", headers=STAFF,
                         json={"code": "creator", "amount_usd": 20, "cap": 9, "tiers": tiers})
        assert r.status_code == 400, (tiers, r.text)
    r = await c.post("/admin/promo-campaigns", headers=STAFF,
                     json={"code": "creator", "amount_usd": 20, "cap": 9, "tiers": [{"spots": 0, "amount_usd": 10}]})
    assert r.status_code == 422
