"""The referral program — a door that hands out money to strangers, so these tests are mostly about
the ways it can be made to hand out money it shouldn't.

Covered: the whole loop (link → cookie → signup → top-up → hold → both grants); that NOTHING is
granted before the hold elapses and exactly one grant lands after, however many times the sweep
runs; every abuse gate (self-referral, a signup with no top-up, a top-up below the minimum, a second
top-up, one card claiming twice, the lifetime cap) — and that a FREE-TIER referrer is still
paid, which is the gate we deliberately removed; the dispute
clawback and its deliberate limit; and that one user can never see another's referrals — the single
failure here that leaks data rather than money.

Stripe is faked exactly as in test_billing.py: `billing._sdk` is the one funnel, and webhook payloads
are signed with the real HMAC scheme so the signature path is exercised rather than stubbed.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlmodel import select

from conftest import make_upstream, verified_signup

from treg.application import billing
from treg.domain import money as ledger
from treg.domain import referrals
from treg.domain.identity.session import make_session
from treg.api import app
from treg.config import get_settings
from treg.infra.db import reset_db, session_maker
from treg.models import CreditBlock, Org, Referral, User

WHSEC = "whsec_referral_suite"


def _h(token: str) -> dict:
    return {"X-Treg-Token": token}


@pytest.fixture
async def c(monkeypatch):
    await reset_db()
    s = get_settings()
    monkeypatch.setattr(s, "stripe_secret_key", "sk_test_suite", raising=False)
    monkeypatch.setattr(s, "stripe_webhook_secret", WHSEC, raising=False)
    billing._locks.clear()
    billing._scheduled.clear()
    app.state.http = AsyncClient(transport=ASGITransport(app=make_upstream()), base_url="http://upstream")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://registry") as client:
        yield client
    await app.state.http.aclose()


# ---- helpers -----------------------------------------------------------------------------------
def _ref_cookie(code: str) -> dict:
    """The parked referral code, as a request header. httpx deprecates per-request `cookies=`, and a
    raw Cookie header is also closer to what a browser actually sends."""
    return {"Cookie": f"{referrals_cookie()}={code}"}


async def _signup(c: AsyncClient, email: str, *, ref: str = "") -> tuple[int, str]:
    """Register a user (and their first team), optionally carrying a referral cookie."""
    r = await verified_signup(c, json={"email": email}, headers=_ref_cookie(ref) if ref else None)
    assert r.status_code == 200, r.text
    return r.json()["org_id"], r.json()["token"]


def referrals_cookie() -> str:
    from treg.routers.signup_cookies import REFERRAL_COOKIE
    return REFERRAL_COOKIE


def _sign(payload: bytes) -> str:
    t = int(time.time())
    mac = hmac.new(WHSEC.encode(), f"{t}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={t},v1={mac}"


async def _deliver(c: AsyncClient, event: dict):
    payload = json.dumps(event).encode()
    return await c.post("/billing/stripe/webhook", content=payload,
                        headers={"stripe-signature": _sign(payload), "content-type": "application/json"})


def _checkout_event(org_id: int, *, pi: str, cents: int = 1000) -> dict:
    """A `checkout.session.completed` — the door a FIRST top-up always comes through (auto-top-up
    needs a card saved by an earlier manual one), and the only one that carries a fingerprint."""
    return {"id": f"evt_{pi}", "type": "checkout.session.completed", "data": {"object": {
        "id": f"cs_{pi}", "object": "checkout.session", "mode": "payment", "payment_status": "paid",
        "amount_total": cents, "currency": "usd", "payment_intent": pi,
        "metadata": {"treg_org_id": str(org_id), "treg_kind": "topup"}}}}


def _fake_sdk(fingerprint: str | None = "fp_card_A"):
    """Stands in for every Stripe SDK call. The PaymentIntent retrieve is the only one that matters
    here: `_pm_and_fingerprint` expands `payment_method`, so the fake returns the expanded shape."""
    async def sdk(fn, **kw):
        return {"id": kw.get("id", "pi_x"), "object": "payment_intent",
                "payment_method": {"id": "pm_1", "object": "payment_method",
                                   "card": {"fingerprint": fingerprint} if fingerprint else {}}}
    return sdk


async def _topup(c: AsyncClient, monkeypatch, org_id: int, *, pi: str, cents: int = 1000,
                 fingerprint: str | None = "fp_card_A"):
    monkeypatch.setattr(billing, "_sdk", _fake_sdk(fingerprint))
    r = await _deliver(c, _checkout_event(org_id, pi=pi, cents=cents))
    assert r.status_code == 200, r.text
    return r


async def _referral_rows() -> list[Referral]:
    async with session_maker() as db:
        return list((await db.execute(select(Referral))).scalars().all())


async def _age_qualification(days: int = 30) -> None:
    """Backdate every qualified referral so its hold has elapsed. There is no clock to advance and
    no scheduler to run — the hold is `qualified_at` plus a config window, so this is the whole of
    'wait a week'."""
    async with session_maker() as db:
        for row in (await db.execute(select(Referral))).scalars().all():
            if row.qualified_at:
                row.qualified_at = row.qualified_at - timedelta(days=days)
                db.add(row)
        await db.commit()


async def _blocks(org_id: int, kind: str) -> list[CreditBlock]:
    async with session_maker() as db:
        return list((await db.execute(
            select(CreditBlock).where(CreditBlock.org_id == org_id, CreditBlock.kind == kind)
        )).scalars().all())


async def _ready_referrer(c: AsyncClient, monkeypatch, email="ann@superdesign.dev") -> tuple[int, str, str]:
    """A referrer holding a code. Also tops up — not because referring requires it (it does not,
    see test_a_free_tier_referrer_still_earns), but so these tests exercise the ordinary case where
    the referrer is also a paying team."""
    org_id, token = await _signup(c, email)
    await _topup(c, monkeypatch, org_id, pi="pi_referrer_seed", cents=2000, fingerprint="fp_referrer")
    r = await c.post("/referrals/code", headers=_h(token))
    assert r.status_code == 200, r.text
    return org_id, token, r.json()["code"]


# ---- the link ----------------------------------------------------------------------------------
async def test_meta_names_the_configured_rewards(c, monkeypatch):
    """The top-bar entry reads the offer from open /meta, so it must follow config, not a constant."""
    monkeypatch.setattr(get_settings(), "referral_referrer_micro", 7_000_000)
    monkeypatch.setattr(get_settings(), "referral_referred_micro", 3_000_000)
    body = (await c.get("/meta")).json()
    assert body["referral"] == {"referrer_micro": 7_000_000, "referred_micro": 3_000_000}


async def test_ref_link_serves_the_landing_and_parks_the_code(c):
    """`/?ref=CODE` must show the PITCH. It used to fall through to the SPA, because the landing
    route treats any query string as the dashboard's — which would send a stranger who clicked a
    friend's link to an empty app shell."""
    r = await c.get("/?ref=ann-ab3cd")
    assert r.status_code == 200
    assert "<!doctype html" in r.text[:200].lower() or "<html" in r.text[:200].lower()
    assert r.cookies.get(referrals_cookie()) == "ann-ab3cd"


async def test_ref_link_with_utm_tags_still_parks_the_code(c):
    """Sponsor short links redirect to `/?ref=CODE&utm_source=…`; that once dropped the code."""
    r = await c.get("/?ref=ann-ab3cd&utm_source=youtube&utm_medium=influencer&utm_campaign=x")
    assert r.status_code == 200
    assert r.cookies.get(referrals_cookie()) == "ann-ab3cd"


async def _share_code(c: AsyncClient, email: str) -> str:
    _, token = await _signup(c, email)
    code = (await c.get("/referrals", headers=_h(token))).json()["code"]
    c.cookies.clear()
    return code


@pytest.mark.parametrize("arm", ["control", "v2"])
async def test_a_friend_sees_the_offer_and_its_condition_before_signing_up(c, arm):
    code = await _share_code(c, "ann@superdesign.dev")
    page = (await c.get(f"/?ref={code}&home={arm}")).text
    bar = page[page.index('<div role="note"'):page.index("</body>")]
    assert "$5" in bar and "$10" in bar and '"role": "friend"' in bar
    dialog = page[page.index('id="signin-scrim"'):]
    assert "+$5 credit on a $10+ top-up" in dialog
    assert "ann@" not in page
    c.cookies.clear()
    back = (await c.get(f"/?home={arm}", headers=_ref_cookie(code))).text
    assert '"role": "friend"' in back and '"from_link": false' in back


async def test_the_owner_sees_their_own_link_to_copy(c):
    code = await _share_code(c, "ann@superdesign.dev")
    other = await _share_code(c, "bob@superdesign.dev")
    async with session_maker() as db:
        owner = (await db.execute(select(User).where(User.referral_code == code))).scalar_one()
        session = {"Cookie": f"treg_session={make_session(owner.id, token_version=owner.token_version)}"}
    own = (await c.get(f"/?ref={code}", headers=session)).text
    assert '"role": "owner"' in own and f"/?ref={code}" in own and '"role": "friend"' not in own
    c.cookies.clear()
    assert '<div role="note"' not in (await c.get(f"/?ref={other}", headers=session)).text


async def test_a_link_that_cannot_pay_promises_nothing(c, monkeypatch):
    code = await _share_code(c, "ann@superdesign.dev")

    async def offers(url: str, cookie: str = "") -> bool:
        c.cookies.clear()
        return '<div role="note"' in (await c.get(url, headers={"Cookie": cookie} if cookie else None)).text

    assert await offers(f"/?ref={code}")
    assert not await offers("/?ref=landing-nav")
    assert not await offers(f"/?ref={code}&dub_id=cm3w8x2abc")
    assert not await offers(f"/?ref={code}", "treg_dub=cm3w8x2abc")
    with monkeypatch.context() as at_cap:
        at_cap.setattr(get_settings(), "referral_cap", 0)
        assert not await offers(f"/?ref={code}")
    async with session_maker() as db:
        (await db.execute(select(User).where(User.referral_code == code))).scalar_one().suspended = True
        await db.commit()
    assert not await offers(f"/?ref={code}")


async def test_code_is_minted_once_and_is_stable(c, monkeypatch):
    _, token = await _signup(c, "ann@superdesign.dev")
    first = (await c.post("/referrals/code", headers=_h(token))).json()["code"]
    second = (await c.post("/referrals/code", headers=_h(token))).json()["code"]
    assert first == second
    assert referrals.normalize_code(first) == first
    assert first.startswith("ann-")


# ---- the happy path ----------------------------------------------------------------------------
async def test_full_loop_pays_both_sides_after_the_hold(c, monkeypatch):
    ann_org, ann_token, code = await _ready_referrer(c, monkeypatch)
    bob_org, bob_token = await _signup(c, "bob@example.com", ref=code)

    rows = await _referral_rows()
    assert [r.status for r in rows] == ["pending"], "signup alone must owe nothing"

    await _topup(c, monkeypatch, bob_org, pi="pi_bob_1", cents=1000, fingerprint="fp_bob")
    rows = await _referral_rows()
    assert rows[0].status == "qualified"
    s = get_settings()
    # The referee is paid AT ONCE — the balance is their only feedback. The referrer waits out the
    # hold, which is now the only clawback window that remains.
    assert [b.amount_micro for b in await _blocks(bob_org, "referral")] == [s.referral_referred_micro]
    assert await _blocks(ann_org, "referral") == []

    await _age_qualification()
    r = await c.get("/referrals", headers=_h(ann_token))
    assert r.status_code == 200
    body = r.json()

    bob_blocks = await _blocks(bob_org, "referral")
    ann_blocks = await _blocks(ann_org, "referral")
    assert [b.amount_micro for b in bob_blocks] == [s.referral_referred_micro]
    assert [b.amount_micro for b in ann_blocks] == [s.referral_referrer_micro]
    assert body["totals"]["earned_micro"] == s.referral_referrer_micro
    assert body["referrals"][0]["status"] == "paid"
    assert body["referrals"][0]["email"] == "bob@example.com"


async def test_sweeping_twice_pays_once(c, monkeypatch):
    """The sweep runs from every top-up AND every page load, so it is called far more often than
    there is work. Paying twice would be the most expensive bug in the feature."""
    ann_org, ann_token, code = await _ready_referrer(c, monkeypatch)
    bob_org, _ = await _signup(c, "bob@example.com", ref=code)
    await _topup(c, monkeypatch, bob_org, pi="pi_bob_1", fingerprint="fp_bob")
    await _age_qualification()

    async with session_maker() as db:
        assert await referrals.sweep(db) == 1
        assert await referrals.sweep(db) == 0
        assert await referrals.sweep(db) == 0
    await c.get("/referrals", headers=_h(ann_token))

    assert len(await _blocks(ann_org, "referral")) == 1
    assert len(await _blocks(bob_org, "referral")) == 1


async def test_referral_credit_burns_before_purchased(c, monkeypatch):
    """Referral credit is a marketing expense we can never be asked to return; purchased credit is a
    refundable liability. Spending ours first is what keeps the disputable pool small — and an
    unrecognised block kind would sort LAST, i.e. exactly backwards."""
    ann_org, ann_token, code = await _ready_referrer(c, monkeypatch)
    bob_org, _ = await _signup(c, "bob@example.com", ref=code)
    await _topup(c, monkeypatch, bob_org, pi="pi_bob_1", fingerprint="fp_bob")
    await _age_qualification()
    # Spend $2: more than the $1 signup promo (which also sorts at 0 and is older, so it goes
    # first), and enough to bite into the referral block — while staying well under the $10
    # purchased block, which must not be touched at all.
    async with session_maker() as db:
        await referrals.sweep(db)
        call_id = await ledger.reserve(db, bob_org, "e/1", 2_000_000)
        await ledger.settle(db, call_id, 2_000_000)
        blocks = {b.kind: b for b in (await db.execute(
            select(CreditBlock).where(CreditBlock.org_id == bob_org))).scalars().all()}
    assert blocks["promotional"].remaining_micro == 0, "the older zero-rank block goes first"
    assert blocks["referral"].remaining_micro < blocks["referral"].amount_micro, "referral spent next"
    assert blocks["purchased"].remaining_micro == blocks["purchased"].amount_micro, "purchased untouched"


# ---- the abuse gates ---------------------------------------------------------------------------
async def test_self_referral_is_never_attributed(c, monkeypatch):
    """The cheapest attack and the most common attempt: refer yourself with a second team."""
    _, ann_token, code = await _ready_referrer(c, monkeypatch)
    r = await c.post("/orgs", json={"name": "Ann Second Team"},
                     headers={**_h(ann_token), **_ref_cookie(code)})
    assert r.status_code == 200, r.text
    assert await _referral_rows() == []


async def test_a_short_topup_leaves_the_referral_alive(c, monkeypatch):
    """$5 is the FIRST preset on the billing page. Treating a short payment as a refusal meant the
    most obvious button silently destroyed the reward forever — punishing the exact person we are
    trying to convert, and removing their reason to add the rest. It stays pending."""
    _, _, code = await _ready_referrer(c, monkeypatch)
    bob_org, bob_token = await _signup(c, "bob@example.com", ref=code)
    await _topup(c, monkeypatch, bob_org, pi="pi_bob_small", cents=500, fingerprint="fp_bob")
    rows = await _referral_rows()
    assert rows[0].status == "pending" and rows[0].reject_reason == ""
    # ...and the offer is still on screen, now asking only for the remainder.
    offer = (await c.get("/billing", headers=_h(bob_token))).json()["referral_offer"]
    assert offer["topped_up_micro"] == 5_000_000
    assert offer["remaining_micro"] == get_settings().referral_min_topup_micro - 5_000_000


async def test_the_threshold_is_cumulative(c, monkeypatch):
    """$5 twice is the same $10 as $10 once. The money still has to arrive, so this costs nothing in
    abuse terms — it only stops us punishing someone for paying in two goes."""
    ann_org, _, code = await _ready_referrer(c, monkeypatch)
    bob_org, bob_token = await _signup(c, "bob@example.com", ref=code)
    await _topup(c, monkeypatch, bob_org, pi="pi_bob_1", cents=500, fingerprint="fp_bob")
    assert (await _referral_rows())[0].status == "pending"
    await _topup(c, monkeypatch, bob_org, pi="pi_bob_2", cents=500, fingerprint="fp_bob")
    assert (await _referral_rows())[0].status == "qualified"
    # The offer is gone (the referee's bonus is already in their balance), and the referrer's lands.
    assert (await c.get("/billing", headers=_h(bob_token))).json()["referral_offer"] is None
    await _age_qualification()
    async with session_maker() as db:
        assert await referrals.sweep(db) == 1
    s = get_settings()
    assert [b.amount_micro for b in await _blocks(ann_org, "referral")] == [s.referral_referrer_micro]


async def test_one_card_can_only_ever_claim_once(c, monkeypatch):
    """An email address is free; a card is not. The fingerprint is the signal that survives a farm
    of fresh addresses, so it is the gate that has to hold."""
    _, _, code = await _ready_referrer(c, monkeypatch)
    bob_org, _ = await _signup(c, "bob@example.com", ref=code)
    cat_org, _ = await _signup(c, "cat@example.com", ref=code)
    await _topup(c, monkeypatch, bob_org, pi="pi_bob", fingerprint="fp_same_card")
    await _topup(c, monkeypatch, cat_org, pi="pi_cat", fingerprint="fp_same_card")
    rows = sorted(await _referral_rows(), key=lambda r: r.id)
    assert rows[0].status == "qualified"
    assert rows[1].status == "rejected" and rows[1].reject_reason == "card_already_used"


async def test_a_free_tier_referrer_still_earns(c, monkeypatch):
    """A referrer who has NEVER topped up is paid in full — deliberately.

    There used to be a gate requiring the referrer to have paid us once. It was removed: a top-up is
    not a cost to a self-dealer (it converts into credit they keep), so requiring one of the referrer
    too only added a step that returns its own money — about one extra card per twenty referrals.
    Against that it hid the link from every free-tier user, who on a product pitched as "$1.00 free,
    no card" are most users and the likeliest to tell a friend. The card fingerprint is the gate with
    teeth; this one cost ~90% of legitimate referrers to tax a farm ~5%."""
    ann_org, token = await _signup(c, "ann@superdesign.dev")
    code = (await c.post("/referrals/code", headers=_h(token))).json()["code"]
    bob_org, _ = await _signup(c, "bob@example.com", ref=code)
    await _topup(c, monkeypatch, bob_org, pi="pi_bob", fingerprint="fp_bob")
    rows = await _referral_rows()
    assert rows[0].status == "qualified", "a free-tier referrer must still qualify"
    await _age_qualification()
    async with session_maker() as db:
        await referrals.sweep(db)
    s = get_settings()
    assert [b.amount_micro for b in await _blocks(ann_org, "referral")] == [s.referral_referrer_micro]


async def test_a_later_topup_cannot_earn_a_second_bounty(c, monkeypatch):
    """`pending` is the once-only guard: `qualify` only ever selects a pending row, so once a
    referral has been taken no further payment can re-earn it. That is what replaced the old
    "must be the first purchase" rule, which existed for this and cost us the short-payment case."""
    _, _, code = await _ready_referrer(c, monkeypatch)
    bob_org, _ = await _signup(c, "bob@example.com", ref=code)
    await _topup(c, monkeypatch, bob_org, pi="pi_bob_1", fingerprint="fp_bob")
    await _topup(c, monkeypatch, bob_org, pi="pi_bob_2", cents=5000, fingerprint="fp_bob")
    rows = await _referral_rows()
    assert len(rows) == 1 and rows[0].status == "qualified"
    assert rows[0].qualifying_payment_intent == "pi_bob_1", "the first crossing is the one recorded"


async def test_an_org_can_only_be_referred_once(c, monkeypatch):
    """The unique constraint, not `grant(once=True)`, is what arbitrates — so a second attribution
    attempt against the same org must lose."""
    _, _, code = await _ready_referrer(c, monkeypatch)
    _, _, dee_code = await _ready_referrer(c, monkeypatch, email="dee@superdesign.dev")
    bob_org, _ = await _signup(c, "bob@example.com", ref=code)
    async with session_maker() as db:
        bob = (await db.execute(select(User).where(User.email == "bob@example.com"))).scalars().one()
        again = await referrals.attribute(
            db, user=bob, org=await db.get(Org, bob_org), code=dee_code)
    assert again is None, "the first code keeps the org"
    rows = await _referral_rows()
    assert len(rows) == 1 and rows[0].code == code


async def test_lifetime_cap_records_but_does_not_pay(c, monkeypatch):
    """At the cap the answer is `capped`, not `rejected`: this person referred someone real and
    simply ran out of self-serve allowance. That distinction is what the support reply rests on."""
    monkeypatch.setattr(get_settings(), "referral_cap", 1, raising=False)
    _, ann_token, code = await _ready_referrer(c, monkeypatch)
    bob_org, _ = await _signup(c, "bob@example.com", ref=code)
    cat_org, _ = await _signup(c, "cat@example.com", ref=code)
    await _topup(c, monkeypatch, bob_org, pi="pi_bob", fingerprint="fp_bob")
    await _topup(c, monkeypatch, cat_org, pi="pi_cat", fingerprint="fp_cat")
    rows = sorted(await _referral_rows(), key=lambda r: r.id)
    assert rows[0].status == "qualified"
    assert rows[1].status == "capped" and rows[1].reject_reason == "referrer_at_cap"
    await _age_qualification()
    async with session_maker() as db:
        await referrals.sweep(db)
    assert await _blocks(cat_org, "referral") == [], "a capped referral pays nobody"


# ---- clawback ----------------------------------------------------------------------------------
async def test_dispute_inside_the_hold_cancels_the_referrers_half(c, monkeypatch):
    """The hold now protects ONE side. The referee's bonus went out on qualification and is treated
    like any already-paid credit — logged for a human, never reversed, because no code path here may
    drive a balance negative. Recovering half a bounty is the deliberate price of paying the referee
    immediately, and it is why the per-card gate matters more than this window does."""
    ann_org, _, code = await _ready_referrer(c, monkeypatch)
    bob_org, _ = await _signup(c, "bob@example.com", ref=code)
    await _topup(c, monkeypatch, bob_org, pi="pi_bob", fingerprint="fp_bob")

    r = await _deliver(c, {"id": "evt_d1", "type": "charge.dispute.created", "data": {"object": {
        "id": "dp_1", "object": "dispute", "payment_intent": "pi_bob"}}})
    assert r.status_code == 200 and r.json()["referrals_cancelled"] == 1

    await _age_qualification()
    async with session_maker() as db:
        assert await referrals.sweep(db) == 0
    assert await _blocks(ann_org, "referral") == [], "the referrer's half never goes out"
    s = get_settings()
    assert [b.amount_micro for b in await _blocks(bob_org, "referral")] == [s.referral_referred_micro]


async def test_dispute_does_not_touch_the_balance(c, monkeypatch):
    """A dispute cancels a pending BONUS but leaves the top-up's credit alone: a won dispute returns
    the money, and the ledger has no entry that would give revoked credit back."""
    _, _, code = await _ready_referrer(c, monkeypatch)
    bob_org, bob_token = await _signup(c, "bob@example.com", ref=code)
    await _topup(c, monkeypatch, bob_org, pi="pi_bob", fingerprint="fp_bob")
    async with session_maker() as db:
        before = await ledger.balance_of(db, bob_org)
    await _deliver(c, {"id": "evt_d1", "type": "charge.dispute.created", "data": {"object": {
        "id": "dp_1", "object": "dispute", "charge": "ch_1", "payment_intent": "pi_bob"}}})
    async with session_maker() as db:
        assert await ledger.balance_of(db, bob_org) == before


# ---- the read model ----------------------------------------------------------------------------
async def test_a_user_never_sees_another_users_referrals(c, monkeypatch):
    """This response carries the referred person's email address, so a scoping mistake leaks another
    user's data rather than merely miscounting. The one bug here worse than losing money."""
    _, ann_token, code = await _ready_referrer(c, monkeypatch)
    _, dee_token, _ = await _ready_referrer(c, monkeypatch, email="dee@superdesign.dev")
    bob_org, _ = await _signup(c, "bob@example.com", ref=code)
    await _topup(c, monkeypatch, bob_org, pi="pi_bob", fingerprint="fp_bob")

    ann = (await c.get("/referrals", headers=_h(ann_token))).json()
    dee = (await c.get("/referrals", headers=_h(dee_token))).json()
    assert [r["email"] for r in ann["referrals"]] == ["bob@example.com"]
    assert dee["referrals"] == []
    assert dee["totals"]["signed_up"] == 0


async def test_referrals_page_requires_a_signed_in_person(c):
    assert (await c.get("/referrals")).status_code == 401
    assert (await c.post("/referrals/code")).status_code == 401


async def test_a_brand_new_account_gets_a_working_link_immediately(c, monkeypatch):
    """No payment, no waiting: someone who signed up a minute ago can share their link. This is the
    whole point of removing the top-up gate — the free-tier user IS the referrer we want."""
    _, token = await _signup(c, "ann@superdesign.dev")
    body = (await c.get("/referrals", headers=_h(token))).json()
    assert body["eligible"] is True
    assert body["link"].endswith("?ref=" + body["code"]) and body["code"]
    assert body["credit_org"] is not None, "the reward needs somewhere to land"


async def test_admin_report_totals_pending_before_it_is_spent(c, monkeypatch):
    """`pending_payout_micro` is what the sweep will grant once holds elapse — the number that says
    whether the program is affordable BEFORE the money leaves."""
    monkeypatch.setenv("TREG_ADMIN_TOKEN", "adm_referrals")
    get_settings.cache_clear()
    # cache_clear() builds a NEW Settings, so the fixture's Stripe patches (applied to the old
    # instance) are gone with it — and every webhook below would 400 on the signature check.
    s = get_settings()
    monkeypatch.setattr(s, "stripe_secret_key", "sk_test_suite", raising=False)
    monkeypatch.setattr(s, "stripe_webhook_secret", WHSEC, raising=False)
    try:
        _, _, code = await _ready_referrer(c, monkeypatch)
        bob_org, _ = await _signup(c, "bob@example.com", ref=code)
        await _topup(c, monkeypatch, bob_org, pi="pi_bob", fingerprint="fp_bob")
        r = await c.get("/admin/referrals", headers={"X-Treg-Token": "adm_referrals"})
        assert r.status_code == 200, r.text
        s = get_settings()
        assert r.json()["counts"] == {"qualified": 1}
        assert r.json()["pending_payout_micro"] == s.referral_referrer_micro + s.referral_referred_micro
        assert r.json()["paid_micro"] == 0
    finally:
        get_settings.cache_clear()


async def test_admin_report_is_superadmin_only(c, monkeypatch):
    _, token, _ = await _ready_referrer(c, monkeypatch)
    assert (await c.get("/admin/referrals", headers=_h(token))).status_code == 403


# ---- the referee's side: telling them the bonus exists -----------------------------------------
async def test_a_referred_team_is_told_the_minimum_on_its_billing_page(c, monkeypatch):
    """The referee does not know a bonus exists, and the FIRST top-up preset ($5) is below the
    minimum — so without this the most-clicked button silently forfeits the reward."""
    _, _, code = await _ready_referrer(c, monkeypatch)
    _, bob_token = await _signup(c, "bob@example.com", ref=code)
    offer = (await c.get("/billing", headers=_h(bob_token))).json()["referral_offer"]
    s = get_settings()
    assert offer == {"referred_micro": s.referral_referred_micro,
                     "referrer_micro": s.referral_referrer_micro,
                     "min_topup_micro": s.referral_min_topup_micro,
                     "topped_up_micro": 0,
                     "remaining_micro": s.referral_min_topup_micro,
                     "hold_days": s.referral_hold_days,
                     "referrer_masked": "a•••@superdesign.dev"}


async def test_a_team_that_arrived_on_its_own_sees_no_offer(c, monkeypatch):
    """Null, not a zeroed object: the billing page must look exactly as it did before this shipped
    for the teams that were never referred."""
    _, token = await _signup(c, "solo@example.com")
    assert (await c.get("/billing", headers=_h(token))).json()["referral_offer"] is None


async def test_the_referee_is_paid_the_instant_they_qualify(c, monkeypatch):
    """The two sides are not in the same position. The referrer has a Referrals page where a pending
    reward is legible; the referee has none, so the BALANCE is their only feedback and a bonus that
    is merely "coming" is indistinguishable from one that never happened. Reported exactly that way.
    """
    _, _, code = await _ready_referrer(c, monkeypatch)
    bob_org, bob_token = await _signup(c, "bob@example.com", ref=code)
    before = (await c.get("/billing", headers=_h(bob_token))).json()["balance_micro"]
    await _topup(c, monkeypatch, bob_org, pi="pi_bob", cents=1000, fingerprint="fp_bob")
    s = get_settings()
    after = (await c.get("/billing", headers=_h(bob_token))).json()["balance_micro"]
    assert after == before + 10_000_000 + s.referral_referred_micro, "top-up AND bonus, immediately"
    assert [b.amount_micro for b in await _blocks(bob_org, "referral")] == [s.referral_referred_micro]


async def test_the_advertised_minimum_is_the_one_qualify_enforces(c, monkeypatch):
    """The offer and the gate read the same setting. If they ever diverge we would be promising a
    bonus at an amount that does not earn one — the worst possible bug on this screen."""
    _, _, code = await _ready_referrer(c, monkeypatch)
    bob_org, bob_token = await _signup(c, "bob@example.com", ref=code)
    offer = (await c.get("/billing", headers=_h(bob_token))).json()["referral_offer"]
    cents = int(offer["min_topup_micro"] // 10_000)
    await _topup(c, monkeypatch, bob_org, pi="pi_bob", cents=cents, fingerprint="fp_bob")
    rows = await _referral_rows()
    assert rows[0].status == "qualified", "the advertised minimum must actually qualify"


def test_the_referrer_is_named_but_never_in_full():
    """A referral link is PUBLIC: an influencer posts theirs, and printing the full address would
    publish their email to every stranger who signs up through it — a harvestable list at exactly the
    volume this program is built to produce. The domain survives because that is what makes a real
    friend recognisable; the local part collapses to one character plus a FIXED bullet run, so the
    mask does not leak its own length."""
    assert referrals.mask_email("jason@superdesign.dev") == "j•••@superdesign.dev"
    assert referrals.mask_email("jz@superdesign.dev") == "j•••@superdesign.dev", "length must not leak"
    assert referrals.mask_email("notanemail") == ""
    assert referrals.mask_email("") == ""


async def test_the_referee_never_receives_the_referrers_real_address(c, monkeypatch):
    """The whole point of the mask. Asserted on the wire, not on the helper, because the leak that
    matters is the one that ships in a response body."""
    _, _, code = await _ready_referrer(c, monkeypatch)
    _, bob_token = await _signup(c, "bob@example.com", ref=code)
    body = (await c.get("/billing", headers=_h(bob_token))).text
    assert "ann@superdesign.dev" not in body
    assert "a•••@superdesign.dev" in body


async def test_a_referred_team_can_still_be_deleted(c, monkeypatch):
    """Referral points at the team it credited as `referred_org_id`. The delete cascade only knew
    tables with a column literally named `org_id`, so on Postgres a team that signed up through a
    referral link could never be deleted: the org row hit the referral foreign key with a 500.
    SQLite does not enforce the key, so here the proof is that the Referral row is gone."""
    _, _, code = await _ready_referrer(c, monkeypatch)
    bob_org, bob_token = await _signup(c, "bob@example.com", ref=code)
    assert [r.referred_org_id for r in await _referral_rows()] == [bob_org]
    async with session_maker() as s:
        slug = (await s.get(Org, bob_org)).slug
    gone = await c.request("DELETE", f"/orgs/{bob_org}", params={"confirm": slug}, headers=_h(bob_token))
    assert gone.status_code == 200, gone.text
    assert await _referral_rows() == []
    async with session_maker() as s:
        assert await s.get(Org, bob_org) is None


async def _affiliate_user(c, monkeypatch, email="ann@superdesign.dev"):
    monkeypatch.setattr(get_settings(), "admin_token", "affiliate-test-admin")
    response = await c.get("/admin/referrals/users", params={"email": email},
                           headers=_h("affiliate-test-admin"))
    assert response.status_code == 200, response.text
    return response.json()


def _affiliate_operation(affiliate=True, version=0, **overrides):
    from uuid import uuid4
    return {"affiliate": affiliate, "expected_version": version,
            "reason": "Approved cap exemption", "operation_id": str(uuid4()), **overrides}


async def _set_affiliate(c, user_id, body):
    return await c.put(f"/admin/referrals/users/{user_id}/affiliate", json=body,
                       headers=_h("affiliate-test-admin"))


async def test_affiliate_enable_revoke_and_terminal_capped_history(c, monkeypatch):
    monkeypatch.setattr(get_settings(), "referral_cap", 1)
    ann_org, ann_token, code = await _ready_referrer(c, monkeypatch)
    state = await _affiliate_user(c, monkeypatch)
    uid = state["user"]["id"]
    assert state["affiliate"] is False and state["version"] == 0
    bob_org, _ = await _signup(c, "bob@example.com", ref=code)
    cat_org, _ = await _signup(c, "cat@example.com", ref=code)
    await _topup(c, monkeypatch, bob_org, pi="pi_bob", fingerprint="fp_bob")
    await _topup(c, monkeypatch, cat_org, pi="pi_cat", fingerprint="fp_cat")
    enabled = await _set_affiliate(c, uid, _affiliate_operation())
    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["cap"] == {"paid": 1, "limit": None, "standard_limit": 1, "affiliate": True}
    dee_org, _ = await _signup(c, "dee@example.com", ref=code)
    await _topup(c, monkeypatch, dee_org, pi="pi_dee", fingerprint="fp_dee")
    assert [r.status for r in sorted(await _referral_rows(), key=lambda r: r.id)] == ["qualified", "capped", "qualified"]
    assert await _blocks(cat_org, "referral") == []
    summary = (await c.get("/referrals", headers=_h(ann_token))).json()
    assert summary["cap"]["limit"] is None and summary["cap"]["affiliate"] is True
    assert len(await _blocks(dee_org, "referral")) == 1
    assert await _blocks(ann_org, "referral") == []
    revoked = await _set_affiliate(c, uid, _affiliate_operation(False, 1))
    assert revoked.status_code == 200 and revoked.json()["cap"]["limit"] == 1
    eve_org, _ = await _signup(c, "eve@example.com", ref=code)
    await _topup(c, monkeypatch, eve_org, pi="pi_eve", fingerprint="fp_eve")
    await _age_qualification()
    await c.get("/referrals", headers=_h(ann_token))
    assert len(await _blocks(ann_org, "referral")) == 2
    assert await _blocks(eve_org, "referral") == []
    assert [r.status for r in sorted(await _referral_rows(), key=lambda r: r.id)] == ["paid", "capped", "paid", "capped"]


async def test_affiliate_only_bypasses_cap_not_threshold_card_or_suspension(c, monkeypatch):
    monkeypatch.setattr(get_settings(), "referral_cap", 0)
    _, _, code = await _ready_referrer(c, monkeypatch)
    state = await _affiliate_user(c, monkeypatch)
    uid = state["user"]["id"]
    assert (await _set_affiliate(c, uid, _affiliate_operation())).status_code == 200
    bob_org, _ = await _signup(c, "bob@example.com", ref=code)
    await _topup(c, monkeypatch, bob_org, pi="pi_bob_short", cents=500, fingerprint="fp_same")
    assert (await _referral_rows())[0].status == "pending"
    await _topup(c, monkeypatch, bob_org, pi="pi_bob_rest", cents=500, fingerprint="fp_same")
    cat_org, _ = await _signup(c, "cat@example.com", ref=code)
    await _topup(c, monkeypatch, cat_org, pi="pi_cat", fingerprint="fp_same")
    async with session_maker() as db:
        user = await db.get(User, uid)
        user.suspended = True
        await db.commit()
    dee_org, _ = await _signup(c, "dee@example.com", ref=code)
    await _topup(c, monkeypatch, dee_org, pi="pi_dee", fingerprint="fp_dee")
    rows = sorted(await _referral_rows(), key=lambda r: r.id)
    assert [(row.status, row.reject_reason) for row in rows] == [
        ("qualified", ""), ("rejected", "card_already_used"), ("rejected", "referrer_unavailable")]


async def test_affiliate_api_auth_validation_lookup_and_audit_principal(c, monkeypatch):
    _, token = await _signup(c, "ann@superdesign.dev")
    state = await _affiliate_user(c, monkeypatch)
    uid = state["user"]["id"]
    url = f"/admin/referrals/users/{uid}/affiliate"
    body = _affiliate_operation()
    for headers, expected in [({}, 401), (_h(token), 403), (_h("wrong-admin"), 403)]:
        assert (await c.put(url, json=body, headers=headers)).status_code == expected
        assert (await c.get(f"/admin/referrals/users/{uid}", headers=headers)).status_code == expected
    for changes in [{"affiliate": "true"}, {"expected_version": True}, {"expected_version": -1},
                    {"reason": "  "}, {"reason": "x" * 1001}, {"actor": "pretend-admin"},
                    {"operation_id": "not-a-uuid"}]:
        assert (await _set_affiliate(c, uid, {**body, **changes})).status_code == 422
    assert (await c.get("/admin/referrals/users", params={"email": "ann"},
                        headers=_h("affiliate-test-admin"))).status_code == 404
    assert (await c.get("/admin/referrals/users/999999", headers=_h("affiliate-test-admin"))).status_code == 404
    assert (await _set_affiliate(c, 999999, body)).status_code == 404
    changed = (await _set_affiliate(c, uid, body)).json()
    assert changed["event"]["principal"] == "env-admin"


async def test_affiliate_operation_replay_does_not_undo_later_revocation(c, monkeypatch):
    await _signup(c, "ann@superdesign.dev")
    uid = (await _affiliate_user(c, monkeypatch))["user"]["id"]
    enable = _affiliate_operation()
    first = (await _set_affiliate(c, uid, enable)).json()
    assert first["changed"] is True and first["replayed"] is False
    duplicate = (await _set_affiliate(c, uid, enable)).json()
    assert duplicate["replayed"] is True and duplicate["version"] == 1
    assert len(duplicate["history"]) == 1
    assert (await _set_affiliate(c, uid, {**enable, "reason": "different approval"})).status_code == 409
    assert (await _set_affiliate(c, uid, _affiliate_operation(False, 0))).status_code == 409
    assert (await _set_affiliate(c, uid, _affiliate_operation(False, 1))).status_code == 200
    duplicate = (await _set_affiliate(c, uid, enable)).json()
    assert duplicate["affiliate"] is False and duplicate["version"] == 2
    assert duplicate["event"] == first["event"] and duplicate["replayed"] is True
    noop = (await _set_affiliate(c, uid, _affiliate_operation(False, 2))).json()
    assert noop["changed"] is False and noop["version"] == 3


async def test_affiliate_history_and_flag_roll_back_together(c, monkeypatch):
    from treg.models import ReferralAffiliateEvent
    await _signup(c, "ann@superdesign.dev")
    uid = (await _affiliate_user(c, monkeypatch))["user"]["id"]

    async def failed_response(*args, **kwargs):
        raise RuntimeError("synthetic failure after audit flush")

    monkeypatch.setattr(referrals, "affiliate_state", failed_response)
    with pytest.raises(RuntimeError, match="synthetic failure"):
        await _set_affiliate(c, uid, _affiliate_operation())
    async with session_maker() as db:
        user = await db.get(User, uid)
        assert user.referral_affiliate is False and user.referral_affiliate_version == 0
        assert (await db.execute(select(ReferralAffiliateEvent))).scalars().all() == []


async def test_concurrent_affiliate_updates_and_retries_are_serialized(c, monkeypatch):
    import asyncio
    await _signup(c, "ann@superdesign.dev")
    uid = (await _affiliate_user(c, monkeypatch))["user"]["id"]
    operation = _affiliate_operation()
    results = await asyncio.gather(*[_set_affiliate(c, uid, operation) for _ in range(2)])
    assert [r.status_code for r in results] == [200, 200]
    assert sorted(r.json()["replayed"] for r in results) == [False, True]
    results = await asyncio.gather(*[_set_affiliate(c, uid, _affiliate_operation(False, 1)) for _ in range(2)])
    assert sorted(r.status_code for r in results) == [200, 409]
    state = await _affiliate_user(c, monkeypatch)
    assert state["affiliate"] is False and state["version"] == 2 and len(state["history"]) == 2


async def _fund_without_qualifying(org_id, pi):
    async with session_maker() as db:
        await ledger.topup(db, org_id, get_settings().referral_min_topup_micro, pi)
        await db.commit()


async def _qualify_in_own_session(org_id, pi, fingerprint):
    async with session_maker() as db:
        return await referrals.qualify(db, org_id=org_id, payment_intent=pi,
                                       amount_micro=get_settings().referral_min_topup_micro,
                                       fingerprint=fingerprint)


async def test_concurrent_qualifications_cannot_exceed_the_final_cap_slot(c, monkeypatch):
    import asyncio
    monkeypatch.setattr(get_settings(), "referral_cap", 1)
    _, _, code = await _ready_referrer(c, monkeypatch)
    bob_org, _ = await _signup(c, "bob@example.com", ref=code)
    cat_org, _ = await _signup(c, "cat@example.com", ref=code)
    await _fund_without_qualifying(bob_org, "pi_bob")
    await _fund_without_qualifying(cat_org, "pi_cat")
    await asyncio.gather(_qualify_in_own_session(bob_org, "pi_bob", "fp_bob"),
                         _qualify_in_own_session(cat_org, "pi_cat", "fp_cat"))
    assert sorted(row.status for row in await _referral_rows()) == ["capped", "qualified"]
    assert len(await _blocks(bob_org, "referral")) + len(await _blocks(cat_org, "referral")) == 1


async def test_concurrent_affiliate_referrals_cannot_reuse_a_card_across_referrers(c, monkeypatch):
    import asyncio
    codes = []
    for email in ["ann@example.com", "dee@example.com"]:
        _, token = await _signup(c, email)
        codes.append((await c.post("/referrals/code", headers=_h(token))).json()["code"])
        uid = (await _affiliate_user(c, monkeypatch, email))["user"]["id"]
        assert (await _set_affiliate(c, uid, _affiliate_operation())).status_code == 200
    bob_org, _ = await _signup(c, "bob@example.com", ref=codes[0])
    cat_org, _ = await _signup(c, "cat@example.com", ref=codes[1])
    await _fund_without_qualifying(bob_org, "pi_bob")
    await _fund_without_qualifying(cat_org, "pi_cat")
    await asyncio.gather(_qualify_in_own_session(bob_org, "pi_bob", "same_card"),
                         _qualify_in_own_session(cat_org, "pi_cat", "same_card"))
    rows = await _referral_rows()
    assert sorted(row.status for row in rows) == ["qualified", "rejected"]
    assert next(row for row in rows if row.status == "rejected").reject_reason == "card_already_used"


async def test_concurrent_duplicate_qualification_and_sweep_pay_each_side_once(c, monkeypatch):
    import asyncio
    monkeypatch.setattr(get_settings(), "referral_hold_days", 0)
    ann_org, _, code = await _ready_referrer(c, monkeypatch)
    uid = (await _affiliate_user(c, monkeypatch))["user"]["id"]
    assert (await _set_affiliate(c, uid, _affiliate_operation())).status_code == 200
    bob_org, _ = await _signup(c, "bob@example.com", ref=code)
    await _fund_without_qualifying(bob_org, "pi_bob")

    async def immediate_sweep(db, row):
        async with session_maker() as sweep_db:
            await referrals.sweep(sweep_db)
        await original_grant(db, row)

    original_grant = referrals._grant_referee
    monkeypatch.setattr(referrals, "_grant_referee", immediate_sweep)
    await asyncio.gather(*[_qualify_in_own_session(bob_org, "pi_bob", "fp_bob") for _ in range(2)])
    async with session_maker() as db:
        assert await referrals.sweep(db) == 0
    assert len(await _blocks(ann_org, "referral")) == len(await _blocks(bob_org, "referral")) == 1


async def test_affiliate_history_does_not_follow_a_reused_user_id(c, monkeypatch):
    async with session_maker() as db:
        user = User(email="old@example.com")
        db.add(user)
        await db.commit()
        uid = user.id
    await _affiliate_user(c, monkeypatch, "old@example.com")
    operation = _affiliate_operation()
    assert (await _set_affiliate(c, uid, operation)).status_code == 200
    async with session_maker() as db:
        await db.delete(await db.get(User, uid))
        await db.commit()
        db.add(User(id=uid, email="new@example.com"))
        await db.commit()
    state = await _affiliate_user(c, monkeypatch, "new@example.com")
    assert state["history"] == [] and state["version"] == 0 and state["affiliate"] is False
    assert (await _set_affiliate(c, uid, operation)).status_code == 409
    assert (await _set_affiliate(c, uid, _affiliate_operation())).status_code == 200


async def test_a_dispute_cannot_overwrite_a_concurrent_paid_claim(c, monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncSession
    ann_org, _, code = await _ready_referrer(c, monkeypatch)
    bob_org, _ = await _signup(c, "bob@example.com", ref=code)
    await _topup(c, monkeypatch, bob_org, pi="pi_bob", fingerprint="fp_bob")
    await _age_qualification()
    original_execute = AsyncSession.execute
    swept = False

    async def sweep_after_dispute_read(db, statement, *args, **kwargs):
        nonlocal swept
        result = await original_execute(db, statement, *args, **kwargs)
        clause = getattr(statement, "whereclause", None)
        if not swept and clause is not None and "referral.qualifying_payment_intent =" in str(clause):
            swept = True
            async with session_maker() as sweep_db:
                assert await referrals.sweep(sweep_db) == 1
        return result

    monkeypatch.setattr(AsyncSession, "execute", sweep_after_dispute_read)
    response = await _deliver(c, {"id": "evt_dispute", "type": "charge.dispute.created",
                                 "data": {"object": {"id": "dp_1", "payment_intent": "pi_bob"}}})
    assert response.status_code == 200, response.text
    assert swept and response.json()["referrals_cancelled"] == 0
    assert (await _referral_rows())[0].status == "paid"
    assert len(await _blocks(ann_org, "referral")) == len(await _blocks(bob_org, "referral")) == 1
