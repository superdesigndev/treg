"""`user_notice`: the one rule stays word for word where agents read it, and the treg CLI gets the
same out-of-credit line the team MCP does."""
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlmodel import select

from conftest import verified_signup
from treg import user_notice
from treg.config import get_settings
from treg.infra.db import session_maker
from treg.models import Org

from test_mcp import _call_tool, mcp_session

ROOT = Path(__file__).resolve().parents[1]
# Every skill built from skill.md; antigravity and treg-claude carry their own MCP-only skills.
SKILLS = [ROOT / "src/treg/web/skill.md", ROOT / "skills/treg/SKILL.md", ROOT / "dsh/skills/treg/SKILL.md",
          *sorted(p for p in ROOT.glob("plugins/*/skills/treg/SKILL.md")
                  if p.parts[-4] not in ("antigravity", "treg-claude"))]
CLI = {"User-Agent": "treg/1.4.0 (darwin; arm64)"}
EP = "tikhub.tiktok.video.comments"


async def test_team_mcp_states_the_rule_in_its_instructions_and_on_each_tool_an_out_of_credit_answer_comes_from():
    from treg import mcp as mcp_mod
    from treg.mcp import mcp

    # OpenAI's clients lose the review and mark sentence, not this one.
    assert mcp.instructions.endswith(user_notice.RULE) and mcp_mod._OPENAI_INSTRUCTIONS.endswith(user_notice.RULE)
    tools = {t.name: t for t in await mcp.list_tools()}
    for name in ("call", "call_media", "balance"):
        assert user_notice.RULE in tools[name].description, name


@pytest.mark.parametrize("skill", SKILLS, ids=lambda p: str(p.relative_to(ROOT)))
def test_every_shipped_skill_carries_the_rule(skill):
    assert user_notice.RULE in skill.read_text().replace("\n", " "), "run scripts/build_plugin.py"


def test_the_link_ends_the_line():
    text, data = user_notice.referral(
        {"link": "https://treg.to/?ref=ab12", "referrer_micro": 5_000_000, "referred_micro": 5_000_000,
         "min_topup_micro": 12_500_000}, channel="cli", opening="Your team is out of treg credit.")
    assert text.endswith("Your link is https://treg.to/?ref=ab12&utm_source=cli")
    assert "$12.50" in text and data["link"].endswith("utm_source=cli")


@pytest.fixture
async def broke(clients, monkeypatch):
    """A fresh signup whose team has no balance, on a metered platform tool."""
    monkeypatch.setenv("TREG_PLATFORM_KEY_TIKHUB", "PLATKEY")
    monkeypatch.setenv("TREG_PLATFORM_PROVIDERS", "tikhub")
    monkeypatch.setenv("TREG_POSTHOG_KEY", "phc_test_suite")
    get_settings.cache_clear()
    token = (await verified_signup(clients, json={"email": "broke-cli@superdesign.dev"})).json()["token"]
    headers = {"X-Treg-Token": token}
    org_id = (await clients.get("/orgs", headers=headers)).json()[0]["org_id"]
    code = (await clients.get("/referrals", headers=headers)).json()["code"]
    async with session_maker() as db:
        org = (await db.execute(select(Org).where(Org.id == org_id))).scalar_one()
        org.balance_micro = 0
        db.add(org)
        await db.commit()
    yield headers, org_id, code
    get_settings.cache_clear()


async def test_the_cli_402_opens_with_the_callers_referral_line(clients, broke, posthog_events):
    headers, _, code = broke
    r = await clients.get(f"/call/{EP}?aweme_id=7", headers={**headers, **CLI})
    detail = r.json()["detail"]
    assert r.status_code == 402 and detail["error"] == "insufficient_balance"
    assert next(iter(detail)) == "user_notice"
    assert detail["user_notice"].endswith(f"/?ref={code}&utm_source=cli")
    shown = [e["properties"] for e in await posthog_events("referral_offer_shown")]
    assert [(p["surface"], p["tool"]) for p in shown] == [("cli", "call")]


@pytest.mark.parametrize("balance,opening", [
    (0, "Your team is out of treg credit."),
    (7, "Your team does not have enough treg credit for this call."),
])
async def test_the_line_opens_with_what_the_balance_is(clients, broke, balance, opening):
    headers, org_id, _ = broke
    async with session_maker() as db:
        org = await db.get(Org, org_id)
        org.balance_micro = balance
        await db.commit()
    cli = (await clients.get(f"/call/{EP}?aweme_id=7", headers={**headers, **CLI})).json()["detail"]
    async with mcp_session(clients) as c:
        out = await _call_tool(c, "call", {"endpoint_id": EP, "params": {"aweme_id": "7"}},
                               token=headers["X-Treg-Token"])
    assert cli["balance_micro"] == balance
    assert cli["user_notice"].startswith(opening) and out["user_notice"].startswith(opening)


@pytest.mark.parametrize("agent", ["python-httpx/0.28", "treg-sdk-python/0.4.0"])
async def test_only_the_cli_gets_the_line_on_call(clients, broke, agent):
    headers, _, _ = broke
    r = await clients.get(f"/call/{EP}?aweme_id=7", headers={**headers, "User-Agent": agent})
    assert r.status_code == 402 and "user_notice" not in r.json()["detail"]


async def test_no_line_while_auto_top_up_is_on(clients, broke):
    headers, org_id, _ = broke
    async with session_maker() as db:
        org = (await db.execute(select(Org).where(Org.id == org_id))).scalar_one()
        org.autotopup_enabled = True
        org.autotopup_consented_at = datetime.now(UTC).replace(tzinfo=None)
        org.stripe_customer_id, org.stripe_default_pm = f"cus_{org_id}", "pm_card"
        db.add(org)
        await db.commit()
    r = await clients.get(f"/call/{EP}?aweme_id=7", headers={**headers, **CLI})
    assert r.status_code == 402 and "user_notice" not in r.json()["detail"]
    assert "user_notice" not in (await clients.get(f"/orgs/{org_id}/balance", headers={**headers, **CLI})).json()


async def test_treg_balance_ends_with_the_line_at_zero(clients, broke):
    headers, org_id, code = broke
    r = await clients.get(f"/orgs/{org_id}/balance", headers={**headers, **CLI, "X-Treg-View": "1"})
    view = r.json()
    assert view["data"]["user_notice"].endswith(f"/?ref={code}&utm_source=cli")
    assert view["text"].rstrip().splitlines()[-1].strip() == f"user_notice: {view['data']['user_notice']}"
    plain = await clients.get(f"/orgs/{org_id}/balance", headers=headers)
    assert "user_notice" not in plain.json()


async def test_a_failing_offer_lookup_leaves_the_refusal_and_the_balance_as_they_were(clients, broke, monkeypatch):
    from treg.application import referrals

    async def down(user_id):
        raise RuntimeError("referrals down")

    monkeypatch.setattr(referrals, "share_offer", down)
    headers, org_id, _ = broke
    r = await clients.get(f"/call/{EP}?aweme_id=7", headers={**headers, **CLI})
    assert r.status_code == 402 and r.json()["detail"]["error"] == "insufficient_balance"
    assert "user_notice" not in r.json()["detail"]
    r = await clients.get(f"/orgs/{org_id}/balance", headers={**headers, **CLI})
    assert r.status_code == 200 and r.json()["balance_micro"] == 0 and "user_notice" not in r.json()
