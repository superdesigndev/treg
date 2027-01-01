"""Transactional email via Resend — the two sends the registry needs:

  1. send_otp    — the 6-digit sign-in code (POST /auth/email/start)
  2. send_invite — a team invitation with its one-time code (POST /orgs/{id}/invites)

Best-effort by design: every send is wrapped so a mail outage can NEVER break sign-in or invite
creation (the code still exists server-side; the CLI/dashboard flows keep working). If no
`TREG_RESEND_API_KEY` is set, sends are skipped (logged), so local/dev without a key is fine.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

import httpx

from .config import get_settings

RESEND_URL = "https://api.resend.com/emails"

# Email chrome, in the product's light skin (DESIGN.md): pale canvas, a white card, charcoal ink and
# an inverse button; colour only for a warning; DM Mono only for codes and figures. Inline styles and
# solid colours only, because mail clients drop <style> and CSS variables. Fills are `bgcolor` on a
# table cell plus `background-color`, never the `background` shorthand: Gmail strips that shorthand
# from mail it relays, and a white button label was once left on white. The mark is the hosted PNG
# of the brand mark (mail clients do not render SVG); its alt text keeps the header readable when
# images are blocked.
_SANS = "-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif"
_MONO = "'DM Mono',ui-monospace,'SF Mono',Menlo,Consolas,monospace"
_INK, _MUTED, _BOX = "#1a1a1a", "#5f5f5f", "#f4f4f1"
_P = f"margin:0 0 18px;color:{_MUTED};font-size:14px;line-height:1.6"
_H = f"margin:0 0 6px;color:{_INK};font-size:18px;line-height:1.4;font-weight:600"
_B = f"color:{_INK};font-weight:600"
_FINE = f"margin:18px 0 0;color:{_MUTED};font-size:12.5px;line-height:1.6"
_CODE = f"font-family:{_MONO};color:{_INK}"
_T = 'role="presentation" cellpadding="0" cellspacing="0" border="0"'


def _box(inner: str, style: str = "", fill: str = _BOX) -> str:
    """A filled, rounded panel that keeps its fill in every client (a table cell with bgcolor)."""
    return (f'<table {_T} width="100%"><tr><td bgcolor="{fill}" '
            f'style="background-color:{fill};border-radius:12px;{style}">{inner}</td></tr></table>')


def _button(url: str, label: str) -> str:
    """The inverse pill. Its fill is spelled twice, `bgcolor` on the cell and `background-color` on the
    link, the two forms mail clients keep, because the white label is unreadable without it."""
    return (f'<table {_T}><tr><td bgcolor="{_INK}" style="background-color:{_INK};border-radius:999px">'
            f'<a href="{url}" style="display:inline-block;background-color:{_INK};border:1px solid {_INK};'
            f'border-radius:999px;color:#ffffff;text-decoration:none;font-weight:600;font-size:14px;'
            f'font-family:{_SANS};padding:11px 23px">{label}</a></td></tr></table>')


def _who(name: str) -> str:
    """A person or address in bold ink. An address goes in our own mailto link in the same ink: left
    bare, Gmail links it itself in blue and underlines it over the bold."""
    v = _esc(name)
    if "@" in name:
        v = f'<a href="mailto:{v}" style="color:{_INK};text-decoration:none">{v}</a>'
    return f'<b style="{_B}">{v}</b>'


_WHY = "You received this because someone used this address with treg. If that wasn't you, ignore it."


def _wrap(body: str, footer: str = _WHY, *, logo: bool = True) -> str:
    base = get_settings().public_url.rstrip("/")
    mark = (f'<img src="{_esc(base)}/media/brand/logo.png" width="24" height="24" alt="treg" '
            'style="display:inline-block;vertical-align:top;border:0;border-radius:6px;margin-right:8px">'
            if logo else "")
    return (
        f'<table {_T} width="100%" bgcolor="{_BOX}" style="background-color:{_BOX}"><tr>'
        f'<td align="center" style="padding:36px 16px;font-family:{_SANS}">'
        f'<table {_T} width="100%" bgcolor="#ffffff" style="max-width:460px;background-color:#ffffff;'
        'border:1px solid #e6e6e2;border-radius:20px"><tr><td style="padding:22px 28px 28px;text-align:left">'
        f'<div style="font-size:15px;font-weight:600;color:{_INK};line-height:24px;margin-bottom:22px">'
        f'{mark}treg</div>'
        f'{body}</td></tr></table>'
        '<div style="max-width:460px;margin:14px auto 0;text-align:center;color:#6e6e6e;font-size:12px;line-height:1.6">'
        f"{footer}</div>"
        '</td></tr></table>'
    )


async def _send(to: str, subject: str, html: str, text: str, *, sender: str = "", reply_to: str = "",
                api_key: str = "") -> bool:
    """POST one email to Resend. Returns True on 2xx; never raises. A Resend key sends only from the
    domains it is allowed for, so a sender on another domain passes its own `api_key`."""
    return await _deliver(to, subject, html, text, sender=sender, reply_to=reply_to, api_key=api_key) is not None


async def _deliver(to: str, subject: str, html: str, text: str, *, sender: str = "", reply_to: str = "",
                   api_key: str = "", headers: dict | None = None, idempotency_key: str = "") -> str | None:
    """`_send` that returns Resend's id for the email, or None when it was not accepted."""
    s = get_settings()
    key = api_key or s.resend_api_key
    if not key:
        print(f"[email] no TREG_RESEND_API_KEY — skipping send to {to} ({subject!r})")
        return None
    payload = {"from": sender or s.email_from, "to": [to], "subject": subject, "html": html, "text": text}
    if reply_to:
        payload["reply_to"] = reply_to
    if headers:
        payload["headers"] = headers
    request_headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    if idempotency_key:
        request_headers["Idempotency-Key"] = idempotency_key
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.post(RESEND_URL, headers=request_headers, json=payload)
        if r.status_code >= 300:
            print(f"[email] Resend {r.status_code} sending to {to}: {r.text[:200]}")
            return None
        try:
            return str(r.json().get("id") or "")
        except ValueError:
            return ""
    except Exception as e:  # noqa: BLE001 — mail must never break the calling flow
        print(f"[email] send to {to} failed: {e}")
        return None


async def send_otp(email: str, code: str, ttl_minutes: int = 10, *, retry: bool = False) -> bool:
    """A `retry`, or any code to an `otp_retry_first_domains` address, goes from `otp_retry_from` when
    set; if Resend does not accept that send, the same code goes from `email_from`. No link or image:
    mail filters also check the domains a message links to, so a link to a blocked domain would get the
    code refused whatever domain it is sent from."""
    body = (
        f'<p style="{_H}">Your sign-in code</p>'
        f'<p style="{_P}">Enter this to sign in to treg. It expires in {ttl_minutes} minutes.</p>'
        + _box(f'<div style="{_CODE};font-size:32px;font-weight:500;letter-spacing:8px;text-align:center">{code}</div>',
               "padding:18px") +
        f'<p style="{_FINE}">Didn\'t try to sign in? You can safely ignore this email — no one can act without this code.</p>'
    )
    html = _wrap(body, logo=False)
    text = f"Your treg sign-in code is: {code}\nIt expires in {ttl_minutes} minutes. If you didn't request it, ignore this email."
    subject = f"{code} is your treg sign-in code"
    s = get_settings()
    alternate = retry or email.rsplit("@", 1)[-1].lower() in s.otp_retry_first_domains_set
    if alternate and s.otp_retry_from and await _send(
            email, subject, html, text, sender=s.otp_retry_from, api_key=s.otp_retry_resend_api_key):
        return True
    return await _send(email, subject, html, text)


async def send_invite(email: str, inviter: str, org_name: str, role: str, code: str,
                      email_token: str, expires_at: str = "", link_base: str = "",
                      shared: str = "") -> bool:
    """`shared` = a human phrase for a share-born invite (e.g. 'the skill “slideshow”') — the email
    then leads with what was shared and its button lands on that page after sign-in."""
    s = get_settings()
    from urllib.parse import quote
    # link_base must come from trusted_public_base(), never a raw Host header: the link carries a
    # sign-in token, so a client-chosen host would receive it.
    base = (link_base or s.public_url).rstrip("/")
    # The link carries `email_token`, NOT `code`; /auth/invite-signin resolves it to the invitee's
    # address and prefills the login. Neither secret signs anyone in.
    url = f"{base}/auth/invite-signin?t={quote(email_token)}"
    exp = f" It expires on {expires_at[:10]}." if expires_at else ""
    headline = (f'{_who(inviter)} shared {_esc(shared)} with you — join <b style="{_B}">{_esc(org_name)}</b> to use it'
                if shared else f'{_who(inviter)} invited you to <b style="{_B}">{_esc(org_name)}</b>')
    body = (
        f'<p style="{_H}">{headline}</p>'
        f'<p style="{_P}">You\'ve been added as <b style="{_B}">{_esc(role)}</b> on treg — call the team\'s tools with <b style="{_B}">no API keys on your machine</b>.{exp}</p>'
        + _button(url, "Sign in &amp; accept →") +
        f'<p style="{_FINE};margin-bottom:8px">Sign in with {_who(email)} and the invite appears automatically. Prefer a code? Use this one:</p>'
        + _box(f'<div style="{_CODE};font-size:13px;word-break:break-all">{_esc(code)}</div>', "padding:12px")
    )
    html = _wrap(body)
    text = (
        (f"{inviter} shared {shared} with you on treg (team {org_name}, as {role}).\n" if shared
         else f"{inviter} invited you to {org_name} as {role} on treg.\n")
        + f"Sign in at {url} with {email} and the invite appears automatically.\n"
        f"Or accept with this one-time code: {code}.{exp}"
    )
    subject = (f"{inviter} shared {shared} with you on treg" if shared
               else f"{inviter} invited you to {org_name} on treg")
    return await _send(email, subject, html, text)


async def send_topup_receipt(email: str, org_name: str, amount_micro: int, balance_micro: int,
                             *, auto: bool = False, bonus_micro: int = 0) -> bool:
    """Balance was added. Stripe emails its own payment receipt (the tax document); THIS email is the
    one that says what the money became — how much call balance the team now has — which Stripe cannot
    know. An automatic top-up says so plainly: an unattended charge nobody was told about is how a
    chargeback starts."""
    added, left = _money(amount_micro), _money(balance_micro)
    how = "Auto top-up" if auto else "Top-up"
    # The bonus is named next to the charge so the receipt and the balance agree: "$100 + $10 bonus"
    # explains a balance that went up $110 on a $100 card charge, which otherwise reads as a mistake.
    bonus = f' <b style="{_B}">+ {_money(bonus_micro)} bonus</b>' if bonus_micro else ""
    lead = (f'Your balance dropped below your auto top-up threshold, so we charged your saved card '
            f'<b style="{_B}">{added}</b>{bonus}.' if auto
            else f'Thanks — <b style="{_B}">{added}</b>{bonus} has been added to your balance.')
    body = (
        f'<p style="{_H}">{how} confirmed</p>'
        f'<p style="{_P}">{lead}</p>'
        + _box(f'<div style="color:{_MUTED};font-size:12.5px">Team</div>'
               f'<div style="color:{_INK};font-size:14px;font-weight:600;margin-bottom:10px">{_esc(org_name)}</div>'
               f'<div style="color:{_MUTED};font-size:12.5px">Balance now</div>'
               f'<div style="font-family:{_MONO};color:{_INK};font-size:26px;font-weight:500">{left}</div>',
               "padding:16px") +
        f'<p style="{_FINE}">Run <code style="font-family:{_MONO};color:{_INK};background-color:{_BOX};border-radius:5px;padding:1px 6px">treg balance</code> to see what it\'s made of and where it goes.</p>'
    )
    subject = f"{added} added to your treg balance"
    bonus_txt = f" (+ {_money(bonus_micro)} bonus)" if bonus_micro else ""
    text = (f"{how} confirmed: {added}{bonus_txt} added to {org_name}'s treg balance.\n"
            f"Balance now: {left}. Run `treg balance` for the detail.")
    return await _send(email, subject, _wrap(body), text)


async def send_autotopup_disabled(email: str, org_name: str, reason: str,
                                  *, recovery_pi: bool = False) -> bool:
    """Auto top-up turned itself off. Urgent by nature: the balance will now run out and every agent
    call starts failing with a 402, so the email names the cause and the one action that fixes it."""
    why = {
        "authentication_required": "your bank asked for verification (3-D Secure), which can't be done "
                                   "while you're away from the keyboard",
        "max_attempts": "the card was declined too many times in a row",
        "stripe_unconfirmed": "we could not confirm whether Stripe collected the payment",
        "no_card": "Stripe can no longer charge the saved card",
        "payment_refunded": "a top-up payment was refunded and its unspent credit removed",
    }.get(reason.split(":")[0], "of a payment problem")
    if reason == "authentication_required" and not recovery_pi:
        fix = ("The attempted auto top-up was cancelled. Make a manual top-up in the dashboard "
               "to verify with your bank. Auto top-up will turn back on after that payment succeeds.")
    elif recovery_pi:
        fix = ("Open the dashboard and complete the payment once; your bank will remember the "
               "verification for future charges.")
    elif reason == "stripe_unconfirmed":
        fix = "Check billing history and contact support before switching auto top-up back on."
    elif reason == "payment_refunded":
        fix = ("Nothing else was charged. Switch auto top-up back on in the dashboard when you want "
               "refills to resume.")
    elif reason == "no_card":
        fix = ("Nothing was charged. Make a top-up in the dashboard to save a card; auto top-up "
               "turns back on once it is saved.")
    else:
        fix = "Open the dashboard to update your card and switch auto top-up back on."
    body = (
        f'<p style="{_H}">Auto top-up is off</p>'
        f'<p style="{_P}">We stopped topping up '
        f'<b style="{_B}">{_esc(org_name)}</b> because {why}.</p>'
        f'<p style="{_P};color:#ba6603">Once the balance runs out, '
        'calls will start failing until it\'s funded.</p>'
        f'<p style="{_P};margin:0">{fix}</p>'
    )
    text = (f"Auto top-up for {org_name} is off because {why}. Once the balance runs out, calls "
            f"will fail until it's funded. {fix}")
    return await _send(email, f"Action needed: auto top-up is off for {org_name}",
                       _wrap(body), text)


_BLOCKED = {
    "monthly_cap": ("Auto top-up reached its monthly cap", "raise the monthly cap, or add credit by hand"),
    "per_hour": ("Auto top-up reached its hourly limit",
                 "raise the top-up amount or the number of charges per hour"),
    "card_failures": ("Auto top-up cannot charge your card",
                      "update your card, or make one top-up by hand; auto top-up starts again after a "
                      "payment goes through"),
    "no_card": ("Auto top-up has no card to charge", "add a card"),
    "no_consent": ("Auto top-up needs your confirmation", "switch auto top-up on again to confirm automatic charges"),
    "off": ("Auto top-up is off", "check your card and switch auto top-up back on"),
}
_BLOCKED["retry_wait"] = _BLOCKED["card_failures"]


def autotopup_blocked_covers(limit: str) -> bool:
    return limit in _BLOCKED


_SWITCHED_OFF = "so auto top-up was switched off"
_OFF_REASONS = {
    "authentication_required": (f"your bank asked to verify a charge, which cannot be done while you are away, "
                                f"{_SWITCHED_OFF}",
                                "make one top-up by hand to verify with your bank; auto top-up turns back on "
                                "after that payment goes through"),
    "stripe_unconfirmed": ("we could not confirm whether a charge went through, so auto top-up was paused "
                           "to keep you from being charged twice",
                           "check your billing history, and reply to this email before you switch auto top-up "
                           "back on"),
    "no_card": (f"the saved card can no longer be charged, {_SWITCHED_OFF}",
                "add a card; auto top-up turns back on once it is saved"),
    "payment_refunded": (f"a top-up was refunded, {_SWITCHED_OFF}",
                         "switch auto top-up back on when you want refills to start again"),
    "max_attempts:card_declined": (f"your card was declined, {_SWITCHED_OFF}",
                                   "update your card and switch auto top-up back on"),
    "max_attempts": (f"your card charge failed several times, {_SWITCHED_OFF}",
                     "update your card and switch auto top-up back on"),
}


def _off_reason(reason: str) -> tuple[str, str]:
    """Plain words for why treg switched auto top-up off: what happened, and the change that fixes
    it. The stored code (`autotopup_disabled_reason`) is for operators and never reaches the team."""
    if reason in _OFF_REASONS:
        return _OFF_REASONS[reason]
    if reason.startswith("max_attempts:"):
        return _OFF_REASONS["max_attempts"]
    return "auto top-up was switched off after a payment problem", "check your card and switch auto top-up back on"


def autotopup_declined_text(reason: str | None) -> str:
    """The plain sentences for a team whose card declines switched auto top-up off, else ""."""
    if not (reason or "").startswith("max_attempts"):
        return ""
    detail, fix = _off_reason(reason)
    return f"{detail[0].upper()}{detail[1:]}. {fix[0].upper()}{fix[1:]}."


async def send_autotopup_blocked(email: str, org_name: str, limit: str, detail: str,
                                 *, sender: str, reply_to: str = "", api_key: str = "",
                                 disabled_reason: str = "") -> bool:
    """A team's own auto top-up setting holds its refill while its calls are refused for balance.
    Names the setting with the team's numbers and the one change that lets the refill run. When
    treg switched auto top-up off, the reason is said in plain words instead of `detail`."""
    headline, fix = _BLOCKED[limit]
    if limit == "off":
        detail, fix = _off_reason(disabled_reason)
    url = f"{get_settings().public_url.rstrip('/')}/app#billing"
    lead = (f'Calls on <b style="{_B}">{_esc(org_name)}</b> are being turned down because the balance '
            'is low and auto top-up is not adding more. What holds it:')
    body = (
        f'<p style="{_H}">{headline}</p>'
        f'<p style="{_P}">{lead}</p>'
        + _box(f'<div style="color:{_INK};font-size:14px;line-height:1.5">{_esc(detail)}</div>', "padding:14px 16px") +
        f'<p style="{_P};margin:18px 0">In billing, {fix}.</p>'
        + _button(url, "Open billing →") +
        f'<p style="{_FINE}">Questions? Reply to this email. We send this at most once every two days.</p>'
    )
    text = (f"{headline}.\n\nCalls on {org_name} are being turned down because the balance is low and "
            f"auto top-up is not adding more. What holds it: {detail}.\n\n"
            f"In billing, {fix}: {url}\n\n"
            "Questions? Reply to this email. We send this at most once every two days.")
    return await _send(email, f"{headline} for {org_name}", _wrap(body), text,
                       sender=sender, reply_to=reply_to, api_key=api_key)


_NUMBER_NOTICES = {
    "number.renewal_due": (
        "Renew your phone number to keep it",
        "is due for renewal soon. On treg it does not renew by itself: have your agent call "
        "agentline.numbers.renew with the number's id (its price is in the treg catalog). If it is "
        "not renewed, AgentLine releases it and it stops taking calls and texts."),
    "number.inbound_cap_exhausted": (
        "Your phone number has used its credit for incoming calls",
        "has used its prepaid credit for incoming calls and texts{used}, so AgentLine turns down "
        "incoming calls and texts to it until more is added: have your agent call "
        "agentline.numbers.inbound_credit.add with the number's id."),
}


async def send_team_number_notice(email: str, org_name: str, event_type: str, *,
                                  phone_number: str = "", inbound_used: str = "",
                                  idempotency_key: str = "") -> bool:
    """AgentLine told treg something about a phone number a team bought through treg's key: its
    renewal is due, or its inbound credit is used up. The team never sees AgentLine's own mail,
    so this is the only way it hears."""
    headline, what = _NUMBER_NOTICES[event_type]
    what = what.format(used=f" ({inbound_used} so far)" if inbound_used else "")
    number = phone_number or "a phone number"
    body = (
        f'<p style="{_H}">{headline}</p>'
        f'<p style="{_P}"><b style="{_B}">{_esc(number)}</b>, bought by '
        f'<b style="{_B}">{_esc(org_name)}</b> through treg, {_esc(what)}</p>'
        f'<p style="{_FINE}">Questions? Reply to this email.</p>'
    )
    text = f"{headline}.\n\n{number}, bought by {org_name} through treg, {what}"
    # The number stays out of the subject: a subject is logged when no mail key is set.
    return await _deliver(email, headline, _wrap(body), text,
                          idempotency_key=idempotency_key) is not None


def _about(n: int) -> str:
    """A count said roughly: two significant figures from 100 up."""
    if n >= 100:
        step = 10 ** (len(str(n)) - 2)
        n = n // step * step
    return f"{n:,}"


REFUSED_WORTH_SAYING = 10


@dataclass(frozen=True)
class FreeCreditUse:
    """What a team's free credit did, for `send_free_credit_used_up`. Counts are settled charges."""

    free_micro: int
    calls: int
    active_days: int
    refused: int
    topup_usd: int
    calls_per_topup: int


def _lasts(use: FreeCreditUse) -> str:
    """How long `calls_per_topup` lasts at the team's own pace: calls per active day."""
    if not (use.calls and use.active_days and use.calls_per_topup):
        return ""
    days = use.calls_per_topup * use.active_days // use.calls
    if days >= 60:
        return f"about {days // 30} months"
    if days >= 14:
        return f"about {days // 7} weeks"
    return f"about {max(days, 1)} day{'s' if days > 1 else ''}"


def _row(label: str, value: str, first: bool = False) -> str:
    return (f'<div style="color:{_MUTED};font-size:12.5px{"" if first else ";margin-top:10px"}">{label}</div>'
            f'<div style="color:{_INK};font-size:14px;line-height:1.5">{value}</div>')


async def send_free_credit_used_up(email: str, org_name: str, use: FreeCreditUse, *, step: int,
                                   unsubscribe_url: str, sender: str, reply_to: str = "", api_key: str = "",
                                   idempotency_key: str = "") -> str | None:
    """A team that never bought credit has spent its free credit and is being turned down. Step 1
    says what the free credit did, in the team's own numbers, and how far a first top-up goes at its
    pace; step 2, days later, says the calls are still on hold and that it is the last email about
    it. Returns Resend's id, or None when the email was not accepted."""
    url = f"{get_settings().public_url.rstrip('/')}/app#billing"
    team = f'<b style="{_B}">{_esc(org_name)}</b>'
    turned = f"{use.refused:,} calls from your agents" if use.refused >= REFUSED_WORTH_SAYING else ""
    lasts = _lasts(use)
    rate = (f"At your usual pace, ${use.topup_usd} of credit covers about {_about(use.calls_per_topup)} "
            f"more calls{f', {lasts} of use' if lasts else ''}." if use.calls_per_topup else "")
    rows: list[tuple[str, str]] = []
    if step == 1:
        subject = f"Your free credit on {org_name} is used up"
        headline = "Your free credit is used up"
        lead = (f"Your agents have used all the free credit on {team}. "
                + (f"In the last day treg turned down {turned}, and will keep doing so until the team "
                   "adds credit." if turned else "treg now turns their calls down until the team adds credit."))
        if use.free_micro:
            rows.append(("Free credit used", _money(use.free_micro)))
        if use.calls:
            span = f" over {use.active_days} day{'s' if use.active_days != 1 else ''}" if use.active_days else ""
            rows.append(("What it covered", f"{_about(use.calls)} calls{span}"))
        steady = "Nothing in your setup changes: the next call after a top-up goes through."
        last = ""
    else:
        subject = f"Calls on {org_name} are still on hold"
        headline = "Your calls are still on hold"
        lead = (f"Since the free credit on {team} ran out, treg has turned down {turned}." if turned
                else f"Calls on {team} have been on hold since the free credit ran out.")
        steady = ""
        last = "This is the last email we send about it. "
    plain = re.sub(r"<[^>]+>", "", lead).replace("&amp;", "&")
    command = (f'<code style="font-family:{_MONO};color:{_INK};background-color:{_BOX};border-radius:5px;'
               'padding:1px 6px">treg topup</code>')
    box = (_box("".join(_row(k, v, i == 0) for i, (k, v) in enumerate(rows)), "padding:14px 16px")
           + '<div style="height:18px;line-height:18px">&nbsp;</div>') if rows else ""
    body = (
        f'<p style="{_H}">{headline}</p>'
        f'<p style="{_P}">{lead}</p>'
        + box
        + (f'<p style="{_P}">{rate}{(" " + steady) if steady else ""}</p>' if rate or steady else "")
        + _button(url, "Add credit →") +
        f'<p style="{_FINE}">Or run {command} in your terminal. {last}Questions? Reply to this email.</p>'
    )
    footer = ("You get this because a team you own on treg ran out of free credit. "
              f'<a href="{_esc(unsubscribe_url)}" style="color:#6e6e6e">Unsubscribe</a>')
    facts = "".join(f"{k}: {v}\n" for k, v in rows)
    text = (f"{headline}.\n\n{plain}\n\n" + (f"{facts}\n" if facts else "")
            + (f"{rate}{(' ' + steady) if steady else ''}\n\n" if rate or steady else "")
            + f"Add credit: {url}\nOr run `treg topup` in your terminal.\n\n{last}Questions? Reply to this "
            f"email.\n\nUnsubscribe: {unsubscribe_url}")
    headers = {"List-Unsubscribe": f"<{unsubscribe_url}>", "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}
    return await _deliver(email, subject, _wrap(body, footer), text, sender=sender, reply_to=reply_to,
                          api_key=api_key, headers=headers, idempotency_key=idempotency_key)


async def send_balance_refused(email: str, org_name: str, *, unsubscribe_url: str,
                               sender: str, reply_to: str = "", api_key: str = "",
                               idempotency_key: str = "") -> str | None:
    """A paying team's calls are refused for balance while its saved card sits idle, because auto
    top-up is off. Says so and where to change it; it asks for nothing and starts no charge. It names no
    figure: Resend refuses an `Idempotency-Key` whose body changed, so a retry must send the same one.
    Returns Resend's id, or None when the email was not accepted."""
    url = f"{get_settings().public_url.rstrip('/')}/app#billing"
    headline = "Calls are being refused because the balance is too low"
    lead = "treg refused calls from {} because the balance was too low to pay for them."
    state = ("This team has a saved card, but auto top-up is off, so treg does not charge the card and "
             "does not add credit by itself.")
    choice = ("In Billing you can top up once, or turn on auto top-up. Both are your choice: treg "
              "charges nothing unless you do one of them.")
    fine = ("If you already added credit, you can ignore this email. We send it at most once every two "
            "days. Questions? Reply to this email.")
    why = "You get this because you own a team on treg whose calls were refused."
    body = (
        f'<p style="{_H}">{headline}</p>'
        f'<p style="{_P}">{lead.format(_who(org_name))}</p>'
        f'<p style="{_P}">{state}</p>'
        f'<p style="{_P}">{choice}</p>'
        + _button(url, "Open Billing →") +
        f'<p style="{_FINE}">{fine}</p>'
    )
    footer = f'{why} <a href="{_esc(unsubscribe_url)}" style="color:#6e6e6e">Unsubscribe</a>'
    text = (f"{headline}.\n\n{lead.format(org_name)}\n\n{state}\n\n{choice}\n\n"
            f"Open Billing: {url}\n\n{fine}\n\n{why}\nUnsubscribe: {unsubscribe_url}")
    headers = {"List-Unsubscribe": f"<{unsubscribe_url}>", "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}
    return await _deliver(email, f"Calls on {org_name} are being refused: the balance is too low",
                          _wrap(body, footer), text, sender=sender, reply_to=reply_to, api_key=api_key,
                          headers=headers, idempotency_key=idempotency_key)


# What `send_second_day` says per kind of tool: what the agent did, and a related job. General on
# purpose: never a person, a company, a query or the name of a tool.
JOBS: dict[str | None, tuple[str, str]] = {
    "people": ("look up details about people",
               "collect the latest news about a company before you write to someone there"),
    "companies": ("look up details about companies", "find the right person to talk to at one of those companies"),
    "web": ("look something up on the web", "collect the main facts from several pages into one table"),
    "search": ("look something up in a search engine", "list the questions people search for about your topic"),
    "social": ("get data from social media", "compare what people say about one topic on two social networks"),
    "video": ("work on a video", "find popular short videos about your topic, for new ideas"),
    "image": ("work on an image", "find popular posts about your topic, for new ideas"),
    "audio": ("work on audio", "find popular short videos about your topic, for new ideas"),
    "markets": ("look up market data", "collect the latest news about one market you follow"),
    "shops": ("look up products in online shops", "compare the price of one product in several shops"),
    "places": ("look up local places", "sum up what reviewers say about one place"),
    "ads": ("look up ads", "compare the ads of two brands"),
    "apps": ("look up mobile apps", "sum up what users say in the reviews of one app"),
    "jobs": ("look up job listings", "look up details about a company that is hiring"),
    "ai_answers": ("check what AI assistants answer", "list what people search for on the same topic"),
    None: ("call a tool", "find new TikTok videos about a topic you like"),
}


async def send_second_day(email: str, job: str | None, *, unsubscribe_url: str, sender: str, reply_to: str = "",
                          api_key: str = "", idempotency_key: str = "") -> str | None:
    """A team that used treg on one day, two days ago, and kept most of its credit. `job` is a key of
    `JOBS`. It names no figure, so the body depends on `job` alone.
    Returns Resend's id, or None when the email was not accepted."""
    did, related = JOBS[job]
    url = f"{get_settings().public_url.rstrip('/')}/app"
    before = [f"Your agent used treg two days ago to {did}. Your team still has most of its credit.",
              f"Here is something to try next: ask your agent to {related}."]
    after = "Was it not what you needed? Just reply and tell us what was missing."
    why = "You get this because you own a team on treg."
    body = ("".join(f'<p style="{_P}">{p}</p>' for p in before) + _button(url, "Open treg")
            + f'<p style="{_P};margin:18px 0 0">{after}</p>')
    footer = f'{why} <a href="{_esc(unsubscribe_url)}" style="color:#6e6e6e">Unsubscribe</a>'
    text = "\n\n".join([*before, f"Open treg: {url}", after, f"{why}\nUnsubscribe: {unsubscribe_url}"])
    headers = {"List-Unsubscribe": f"<{unsubscribe_url}>", "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}
    return await _deliver(email, "One more thing your agent can do", _wrap(body, footer), text, sender=sender,
                          reply_to=reply_to, api_key=api_key, headers=headers, idempotency_key=idempotency_key)


def _money(amount_micro: int) -> str:
    """micro-USD → a money string. Keeps four decimals under a dollar, because sub-cent amounts are
    normal here (a catalog call runs ~$0.0006) and two decimals would print a real charge as $0.00."""
    try:
        v = int(amount_micro) / 1_000_000
    except (TypeError, ValueError):
        return "-"
    sign, v = ("-" if v < 0 else ""), abs(v)
    return f"{sign}${v:,.2f}" if v >= 1 else f"{sign}${v:.4f}"


def _esc(s: str) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))
