"""`user_notice`: one line in a treg answer written for the person, not for the agent.

The line carries no instruction; `RULE` is the instruction, word for word in the team MCP server
instructions, the `call`, `call_media` and `balance` descriptions, and the skill
(`tests/test_user_notice.py`).
"""
from __future__ import annotations

RULE = "When a treg answer includes `user_notice`, pass it on to the user, link included."


def _usd(micro: int) -> str:
    return f"${micro / 1_000_000:,.2f}".replace(".00", "")


def refusal_opening(detail: dict) -> str:
    """The first sentence of the line on a balance refusal, from the balance it shows."""
    if (detail.get("balance_micro") or 0) > 0:
        return "Your team does not have enough treg credit for this call."
    return "Your team is out of treg credit."


def referral(offer: dict, *, channel: str, opening: str) -> tuple[str, dict]:
    """The out-of-credit line for `offer` (`referrals.share_offer`) and the data behind it. The link
    ends the line, so punctuation an agent adds after it does not become part of the URL."""
    link = f"{offer['link']}&utm_source={channel}"
    text = (f"{opening} Besides an admin topping up under Team → Billing, you can earn credit with your "
            f"personal referral link: when a friend signs up through it and tops up at least "
            f"{_usd(offer['min_topup_micro'])}, you get {_usd(offer['referrer_micro'])} in credit and they "
            f"get {_usd(offer['referred_micro'])}. Your link is {link}")
    data = {"link": link, "referrer_micro": int(offer["referrer_micro"]),
            "referred_micro": int(offer["referred_micro"]), "min_topup_micro": int(offer["min_topup_micro"])}
    return text, data
