"""Authentication HTTP routes and presentation helpers."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import re
from urllib.parse import parse_qsl, unquote_plus, urlencode, urlsplit

from cryptography.fernet import InvalidToken
from fastapi import APIRouter, Cookie, Depends, Form, Header, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from .. import client_ip, crypto
from ..application import auth as auth_use_cases
from ..application import signup
from ..application import images, review_offers
from ..application.auth import (
    CLI_APPROVE_MAX_TRIES as CLI_APPROVE_MAX_TRIES,
    MAX_OTP_ATTEMPTS as MAX_OTP_ATTEMPTS,
    OTP_START_MAX_PER_EMAIL as OTP_START_MAX_PER_EMAIL,
    OTP_START_MAX_PER_IP as OTP_START_MAX_PER_IP,
)
from ..config import get_settings
from ..domain.identity import mcp_oauth
from ..domain.identity import session as sess
from ..domain.identity.access import require_person
from ..models import User
from .auth_helpers import (
    _is_https, _remember_oauth_return, _same_origin, require_managed_cli, trusted_public_base,
)
from .signup_cookies import (
    REFERRAL_COOKIE, _client_country, _forget_affiliate, _forget_promo, _take_promo, _remember_partner_code, _take_affiliate_click, _take_partner_code,
)

app = APIRouter()
email_router = app


# Human login via email one-time code. OTP code + its brute-force counter, and the
# /auth/email/start throttle, live in the DB (treg.ratestore over the Ephemeral table) - NOT
# per-process dicts - so a restart can't reset them and they stay correct across instances. The
# 'otp' namespace holds {code_hash, attempts} keyed by email; the 'otp_start' namespace holds the
# per-email + per-IP sliding windows (email-bomb + brute-force guard).


class EmailStartIn(BaseModel):
    email: str
    captcha_token: str = ""  # Turnstile widget token; only read when the deployment enables it


class EmailVerifyIn(BaseModel):
    email: str
    code: str
    cli_pairing: bool = False  # sent by the /login?cli= page: this sign-in completes a `treg login`


_EMAIL_HTTP_ERRORS = {
    "invalid_email": (400, "Use a plain email address, like name@example.com."),
    "demo_address": (400, "that's a demo address — pick a real email"),
    "machine_identity": (403, "this address cannot be used to sign in"),
    # Same words as machine_identity on purpose: the caller learns neither that a list exists nor
    # what is on it.
    "blocked_domain": (403, "this address cannot be used to sign in"),
    "rate_limited": (429, "too many code requests — please wait a few minutes"),
    "captcha_failed": (400, "We couldn't verify this browser. Refresh the page and try again, "
                            "or continue with Google or GitHub."),
    "captcha_blocked": (400, "Your browser blocked the security check from challenges.cloudflare.com. "
                             "Allow it and try again, or continue with Google or GitHub."),
    "captcha_pending": (400, "Tick the security check below the form, then send the code again."),
    "invalid_code": (401, "invalid code"),
    "suspended": (403, "account suspended"),
}


# Marks a refusal for want of a browser check, so a client (the CLI's `login --email`) can react
# to it without matching the English detail.
CAPTCHA_HEADER = "X-Treg-Captcha"


# A terminal cannot pass a browser check. Released CLIs print `detail` and stop, so tell them the
# command that works; newer ones read the header and continue in the browser on their own.
_CLI_CAPTCHA_DETAIL = ("Email codes need a browser check on this server. "
                       "Run `treg login` without --email to sign in through the browser.")


def _email_http_error(exc: auth_use_cases.EmailAuthError, client: str = "browser") -> HTTPException:
    status_code, detail = _EMAIL_HTTP_ERRORS[exc.kind]
    headers = None
    if exc.kind.startswith("captcha_"):
        headers = {CAPTCHA_HEADER: "required"}
        if client == "cli":
            detail = _CLI_CAPTCHA_DETAIL
    return HTTPException(status_code=status_code, detail=detail, headers=headers)


def _client(request: Request) -> str:
    """`cli` for the terminal's email door (`treg login --email`), else `browser`; for the logs."""
    return "cli" if request.headers.get("X-Treg-Key-Protocol") == "1" else "browser"


@app.post("/auth/email/start")
async def auth_email_start(
    request: Request, body: EmailStartIn,
) -> dict:
    """Prove ownership of an email: mint a 6-digit code. With no mail sender yet, dev mode returns
    + logs it (so dummy emails are testable); prod will email it instead. Throttled per-email AND per-IP
    (sliding window) so this open endpoint can't be used to email-bomb an inbox or reset the OTP
    brute-force counter at will. All this state is in the DB (survives restart, correct multi-instance)."""
    require_managed_cli(request)
    try:
        return await auth_use_cases.start_email_login(
            body.email, _client_ip(request), captcha_token=body.captcha_token, client=_client(request))
    except auth_use_cases.EmailAuthError as exc:
        raise _email_http_error(exc, _client(request)) from exc


@app.post("/auth/email/verify")
async def auth_email_verify(
    request: Request, body: EmailVerifyIn,
) -> JSONResponse:
    """Check the code → find-or-create the user → mint an identity token AND set a browser session
    cookie. The CLI reads the token from the body; the dashboard just reloads into session mode
    (same path as GitHub login) — one endpoint serves both clients."""
    require_managed_cli(request)
    try:
        client = _client(request)
        if client == "browser" and body.cli_pairing:
            client = "cli_browser"
        verified = await auth_use_cases.verify_email_login(body.email, body.code,
            entry_surface=request.cookies.get("treg_entry_surface", ""), client=client)
    except auth_use_cases.EmailAuthError as exc:
        raise _email_http_error(exc) from exc
    # Only a proven email: stashing at /start would let anyone tie their click to any address.
    await signup.stash_ad_click(verified.email, request.cookies.get("treg_ad", ""))
    resp = JSONResponse({"token": verified.token, "email": verified.email})
    resp.headers["Cache-Control"] = "no-store"
    resp.set_cookie(sess.COOKIE, verified.session_cookie, httponly=True,
                    samesite="lax", secure=_is_https(request), max_age=sess.TTL_SECONDS)
    return resp


async def _find_or_create_user(db: AsyncSession, email: str) -> User:
    """Find a user by email, else register them — the user ONLY, **no auto personal org**. The shared
    core of every identity door (GitHub / Google / email OTP). A brand-new user therefore lands with
    zero teams and is asked to NAME + CREATE their first team (the dashboard's mandatory welcome, or
    `treg org create`) — we never spawn a throwaway personal org they didn't ask for. Their identity
    token is user-scoped, so it works before they have any org (org chosen per-request via X-Treg-Org).
    Caller commits."""
    try:
        return await signup.find_or_create_user(db, email)
    except (signup.MachineIdentityError, signup.BlockedEmailError) as exc:
        raise HTTPException(status_code=403, detail="this address cannot be used to sign in") from exc


def _client_ip(request: Request) -> str:
    """The client address every per-IP limiter keys on; the rules live in client_ip.py."""
    return client_ip.of(request)


_PAIR_ALPHABET = auth_use_cases._PAIR_ALPHABET
_norm_pair_code = auth_use_cases._norm_pair_code
_orgs_brief = auth_use_cases._orgs_brief


# The dashboard's tokens (frontend/src/styles/base.css, DESIGN.md): light by default, dark when the
# dashboard's stored theme says so.
_AUTH_HEAD = (
    '<!doctype html><html><head><meta charset="utf-8">'
    '<meta name="viewport" content="width=device-width,initial-scale=1"><title>treg</title>'
    '<link rel="icon" href="/favicon.svg" type="image/svg+xml">'
    "<script>try{if(localStorage.getItem('treg-theme')==='dark')document.documentElement.dataset.theme='dark'}catch(e){}</script>"
    '<link rel="preconnect" href="https://fonts.googleapis.com">'
    '<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>'
    '<link href="https://fonts.googleapis.com/css2?family=DM+Mono:wght@400;500&display=swap" rel="stylesheet">'
    "<style>"
    ":root{--bg:#f4f4f1;--surface:#fff;--panel2:#f0f0ee;--ink:#1a1a1a;--muted:#6b6b6b;--muted2:#8a8a8a;"
    "--line:#2626231a;--line2:#25252233;--hover:#2a2a250a;--green:#118453;--amber:#ba6603;--red:#c0362f;"
    "--inverse:#1a1a1a;--inverse-ink:#f8f8f7;"
    "--shadow:0 1px 2px -1px #0000000a,0 4px 6px -1px #0000000f,0 8px 16px #0000000a;"
    "--ease:cubic-bezier(.2,.72,.25,1);--ease-out:cubic-bezier(.22,1,.36,1);"
    '--sans:ui-sans-serif,-apple-system,system-ui,"Segoe UI",Roboto,Helvetica,Arial,"PingFang SC",'
    '"Hiragino Sans GB","Microsoft YaHei",sans-serif;'
    '--mono:"DM Mono",ui-monospace,"SF Mono",Menlo,Consolas,monospace;color-scheme:light}'
    "[data-theme=dark]{--bg:#161518;--surface:#1e1d20;--panel2:#28272b;--ink:#f0f0ee;--muted:#a5a5a0;"
    "--muted2:#7f807b;--line:#f3f3f512;--line2:#f3f3f524;--hover:#f4f4f50a;--green:#45e39e;--amber:#f0c249;"
    "--red:#f08a84;--inverse:#f8f8f7;--inverse-ink:#1a1a1a;"
    "--shadow:0 1px 2px -1px #0000003d,0 4px 6px -1px #00000052,0 8px 16px #00000052;color-scheme:dark}"
    "*{box-sizing:border-box}"
    "html,body{margin:0;min-height:100%;background:var(--bg);color:var(--ink);"
    "font:14px/1.5 var(--sans);-webkit-font-smoothing:antialiased}"
    ".wrap{min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px 16px}"
    ".card{width:min(400px,100%);background:var(--surface);border-radius:20px;padding:32px 28px 28px;"
    "text-align:center;box-shadow:var(--shadow)}"
    ".brand{display:inline-flex;align-items:center;gap:8px;font-weight:600;font-size:15px;color:var(--ink);"
    "margin-bottom:22px}"
    ".glyph{display:grid;place-items:center;width:28px;height:28px;border-radius:8px;"
    "background:var(--inverse);color:var(--inverse-ink)}"
    ".glyph svg{width:57%;height:57%;display:block;fill:currentColor}"
    ".status{display:grid;place-items:center;width:44px;height:44px;border-radius:999px;margin:0 auto 14px}"
    ".status svg{width:22px;height:22px;display:block}"
    ".status.ok{color:var(--green);background:color-mix(in srgb,var(--green) 13%,transparent)}"
    ".status.bad{color:var(--amber);background:color-mix(in srgb,var(--amber) 13%,transparent)}"
    "h1{font-size:22px;font-weight:600;line-height:1.25;letter-spacing:-.015em;margin:0 0 6px;"
    "overflow-wrap:anywhere}"
    "p{color:var(--muted);font-size:14px;line-height:1.5;margin:0}"
    "b{color:var(--ink);font-weight:600}"
    "code{font-family:var(--mono);font-size:.9em;background:var(--panel2);color:var(--ink);"
    "padding:1px 6px;border-radius:6px}"
    "a{color:var(--ink);text-underline-offset:3px;text-decoration-color:var(--line2)}"
    "a:hover{text-decoration-color:var(--muted)}"
    ":focus-visible{outline:0;box-shadow:0 0 0 2px var(--surface),0 0 0 3.5px var(--ink)}"
    ".pbtn{display:inline-flex;align-items:center;justify-content:center;gap:8px;min-height:46px;"
    "padding:0 26px;border:0;border-radius:999px;background:var(--inverse);color:var(--inverse-ink);"
    "font:500 14px var(--sans);cursor:pointer;"
    "transition:opacity .18s var(--ease),transform .12s var(--ease-out)}"
    ".pbtn:hover{opacity:.88}.pbtn:active{transform:scale(.98)}"
    "@media (prefers-reduced-motion:reduce){*{transition:none!important}}"
    '</style><script src="/click-id.js" defer></script></head>'
)

# Same geometry as src/treg/web/favicon.svg and the dashboard's BrandMark.vue.
_BRAND = ('<div class="brand"><span class="glyph" aria-hidden="true"><svg viewBox="0 0 290 290">'
          '<rect width="140.5" height="140.5" rx="20"/><rect x="149.5" y="149.5" width="140.5" height="140.5" rx="20"/>'
          '</svg></span>treg</div>')
_ICON_OK = ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" '
            'stroke-linejoin="round"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg>')
_ICON_BAD = ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round">'
             '<path d="M12 7v6"/><path d="M12 17h.01"/></svg>')


def _login_callback_base(request: Request) -> str:
    """The base URL a GitHub/Google login round-trip is anchored to. Normally `public_url` — but
    the provider compares the exchange's `redirect_uri` byte-for-byte against the one the
    authorization request named, so a flow living on a legacy host (a login in flight across the
    cutover deploy, with its state cookie and provider registration both on the old name) must
    keep building the OLD host's callback. Any recognized alias Host therefore wins — in BOTH
    directions, so a login minted on treg.to also survives a TREG_PUBLIC_URL rollback."""
    return trusted_public_base(request)


app = APIRouter()
social_router = app


_SOCIAL_HTTP_ERRORS = {
    "github_not_configured": (503, "GitHub login not configured"),
    "google_not_configured": (503, "Google login not configured"),
    "machine_identity": (403, "this address cannot be used to sign in"),
    "one_tap_off": (404, "Google One Tap is off"),
}

_SOCIAL_PAGE_ERRORS = {
    "bad_state": ("Sign-in didn't finish", "Continue in this browser to sign in. Started from a terminal? "
                  "Run <code>treg login</code> again.", False, 400),
    "github_no_access_token": ("Login failed", "No access token from GitHub.", False, 400),
    "github_no_verified_email": ("Login failed", "No verified email on your GitHub account.", False, 400),
    "google_no_access_token": ("Login failed", "No access token from Google.", False, 400),
    "google_no_email": ("Login failed", "No email on your Google account.", False, 400),
    "google_unverified_email": ("Login failed", "Your Google email isn't verified.", False, 400),
    "callback_failed": ("Login failed", "Something went wrong. Please try again.", False, 502),
    "suspended": ("Account suspended", "This account has been suspended.", False, 403),
    # A page, like `suspended`: a human is in the browser. Names no list and no domain.
    "blocked_domain": ("Sign-in refused", "This address cannot be used to sign in.", False, 403),
    "check_expired": ("Sign-in expired", "Please start the sign-in again.", False, 400),
}


def _social_http_error(exc: auth_use_cases.SocialLoginError) -> HTTPException:
    status_code, detail = _SOCIAL_HTTP_ERRORS[exc.kind]
    return HTTPException(status_code=status_code, detail=detail)


@app.get("/auth/github")
async def auth_github(request: Request, cli: str = "", return_to: str = ""):
    try:
        started = await auth_use_cases.start_github_login(cli, lambda: _login_callback_base(request))
    except auth_use_cases.CliPairingError as exc:
        raise _cli_http_error(exc) from exc
    except auth_use_cases.SocialLoginError as exc:
        raise _social_http_error(exc) from exc
    resp = RedirectResponse(started.url, status_code=302)
    resp.set_cookie("treg_oauth_state", started.state, httponly=True, max_age=600,
                    samesite="lax", secure=_is_https(request))
    _arena_login_return(resp, request, return_to if not cli else "")
    return resp


def _auth_page(headline: str, sub: str = "", *, ok: bool = True, status: int = 200, action: str = "") -> HTMLResponse:
    """A brand-styled full-page response for the browser-facing auth flow (GitHub callback)."""
    sub_html = f"<p>{sub}</p>" if sub else ""
    html = (
        f'{_AUTH_HEAD}<body><div class="wrap"><div class="card">'
        f'{_BRAND}<div class="status {"ok" if ok else "bad"}">{_ICON_OK if ok else _ICON_BAD}</div>'
        f"<h1>{headline}</h1>{sub_html}{action}</div></div></body></html>"
    )
    return HTMLResponse(html, status_code=status)


def _arena_return_target(target: str) -> str:
    """Keep OAuth returns within Arena, including its selected task or saved run."""
    if len(target) > 2048 or any(ord(c) < 32 or ord(c) == 127 or c == "\\" for c in target):
        return ""
    try:
        url = urlsplit(target)
    except ValueError:
        return ""
    if url.scheme or url.netloc or url.fragment or url.path not in {
        "/enrich-arena", "/enrich-arena/leaderboard", "/enrich-arena/people-search-bench", "/web-arena",
        "/follower-analysis",
    }:
        return ""
    params = parse_qsl(url.query, keep_blank_values=True)
    if any(k not in {"run", "team", "capability", "variant", "mode"} for k, _ in params):
        return ""
    if len({k for k, _ in params}) != len(params):
        return ""
    return url.path + ("?" + urlencode(params) if params else "")


def _arena_login_return(resp, request: Request, target: str) -> None:
    target = _arena_return_target(target)
    if target:
        resp.set_cookie("treg_arena_return", crypto.encrypt(target), httponly=True, max_age=600,
                        samesite="lax", secure=_is_https(request))
    else:
        resp.delete_cookie("treg_arena_return")


def _finish_oauth_login(request: Request, user: User, st: tuple | None) -> RedirectResponse:
    """After a GitHub/Google callback proves an identity: set the browser session cookie, then either
    land on the dashboard (a plain browser login) or bounce to /login?cli=<id> so a `treg login`
    handshake goes through the SAME team picker as the other doors (instead of completing blind — which
    would leave the CLI guessing the org). The picker's POST /auth/cli/approve reads this same cookie."""
    login_id = st[0] if st is not None else None
    try:
        target = crypto.decrypt(request.cookies.get("treg_arena_return", ""))
    except (InvalidToken, ValueError, UnicodeError):
        target = ""
    browser_dest = _arena_return_target(target) or "/app"
    dest = f"/login?cli={login_id}" if login_id else browser_dest
    resp = RedirectResponse(dest, status_code=302)
    resp.set_cookie(sess.COOKIE, sess.make_session(user.id, token_version=user.token_version), httponly=True,
                    samesite="lax", secure=_is_https(request), max_age=sess.TTL_SECONDS)
    resp.delete_cookie("treg_oauth_state")
    resp.delete_cookie("treg_arena_return")
    return resp


def _social_login_failure(exc: auth_use_cases.SocialLoginError, door: str = "") -> HTMLResponse:
    if exc.kind in ("machine_identity", "one_tap_off"):
        raise _social_http_error(exc) from exc
    headline, sub, ok, status = _SOCIAL_PAGE_ERRORS[exc.kind]
    action = (f'<a class="pbtn" style="width:100%;margin-top:22px;text-decoration:none" href="/auth/{door}">'
              f'Continue with {_SOCIAL_NAMES[door]}</a>') if door and exc.kind == "bad_state" else ""
    return _auth_page(headline, sub, ok=ok, status=status, action=action)


@app.get("/auth/github/callback")
async def auth_github_callback(
    request: Request, code: str = "", state: str = "",
    treg_oauth_state: str = Cookie(default=""),
):
    try:
        proof = await auth_use_cases.complete_github_login(
            lambda: request.app.state.http, code, state, treg_oauth_state,
            lambda: _login_callback_base(request),
            entry_surface=request.cookies.get("treg_entry_surface", ""),
        )
    except auth_use_cases.CliPairingError:
        return _social_login_failure(auth_use_cases.SocialLoginError("callback_failed"))
    except auth_use_cases.SocialLoginError as exc:
        return _social_login_failure(exc, "github")
    return await _after_social_proof(request, proof)


_SOCIAL_CHECK_COOKIE = "treg_social_check"
_SOCIAL_NAMES = {"github": "GitHub", "google": "Google"}


async def _after_social_proof(request: Request, proof):
    if isinstance(proof, auth_use_cases.SocialCheckPending):
        resp = RedirectResponse("/auth/social/check", status_code=303)
        resp.set_cookie(_SOCIAL_CHECK_COOKIE, proof.nonce, httponly=True, max_age=600,
                        samesite="lax", secure=_is_https(request))
        return resp
    await signup.stash_ad_click(proof.user.email, request.cookies.get("treg_ad", ""))
    resp = _finish_oauth_login(request, proof.user, proof.cli_state)
    resp.delete_cookie(_SOCIAL_CHECK_COOKIE)
    return resp


_SOCIAL_CHECK_JS = """(function(){
var f=document.getElementById('go'),b=document.getElementById('btn'),m=document.getElementById('msg'),busy=false,tries=0;
function go(e){
  if(e)e.preventDefault();
  if(busy)return;
  if(!window.tregCaptcha){f.submit();return;}
  busy=true;b.disabled=true;tries++;
  window.tregCaptcha.token('social_start').then(function(t){
    if(t.charAt(0)==='!'&&tries<2){
      busy=false;b.disabled=false;
      m.textContent=t==='!pending'?'Finish the check below, then press Continue.'
        :'The browser check did not load. Allow challenges.cloudflare.com, then press Continue.';
      return;
    }
    f.captcha_token.value=t;f.submit();
  });
}
f.addEventListener('submit',go);
b.focus();
go();
})();"""


@app.get("/auth/social/check")
async def auth_social_check_page(request: Request):
    """A provider proved an address no verified user holds yet: run the browser check, then post
    its token to finish signing in. Without a waiting login (Back after signing in) go on to /app.
    A check with no token is offered once more, then the sign-in finishes without credit; without
    script the button finishes it at once."""
    door = await auth_use_cases.social_check_door(request.cookies.get(_SOCIAL_CHECK_COOKIE, ""))
    if door is None:
        return RedirectResponse("/app", status_code=302)
    name = _SOCIAL_NAMES[door]
    html = (
        f"{_AUTH_HEAD.replace('</style>', '.pbtn{width:100%}.pbtn:disabled{opacity:.55;cursor:progress}</style>')}"
        f'<body><div class="wrap"><form class="card" id="go" method="post" action="/auth/social/check">'
        f'{_BRAND}<h1>Almost there</h1>'
        f'<input type="hidden" name="captcha_token" value="">'
        f'<p id="msg" style="margin-bottom:22px">{name} confirmed your address. One quick browser check finishes signing you in.</p>'
        f'<button class="pbtn" id="btn" type="submit" data-captcha="social_start">Continue</button></form></div>'
        f'<script src="/captcha.js"></script><script>{_SOCIAL_CHECK_JS}</script></body></html>'
    )
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


@app.post("/auth/social/check")
async def auth_social_check(request: Request, captcha_token: str = Form("")):
    try:
        proof = await auth_use_cases.finish_social_check(
            request.cookies.get(_SOCIAL_CHECK_COOKIE, ""), captcha_token, _client_ip(request))
    except auth_use_cases.CliPairingError:
        return _social_login_failure(auth_use_cases.SocialLoginError("callback_failed"))
    except auth_use_cases.SocialLoginError as exc:
        return _social_login_failure(exc)
    return await _after_social_proof(request, proof)


@app.get("/auth/google")
async def auth_google(request: Request, cli: str = "", return_to: str = ""):
    """Human login via Google OAuth — a parallel door to GitHub, same session/CLI-handshake plumbing."""
    return await _start_google(request, cli, return_to, handoff=not cli and _in_x_app(request))


def _in_x_app(request: Request) -> bool:
    """X's in-app browser opens accounts.google.com in the system browser, which has none of the
    cookies the in-app one was given."""
    agent = request.headers.get("user-agent", "")
    return "TwitterAndroid" in agent or "Twitter for iP" in agent


async def _start_google(request: Request, cli: str = "", return_to: str = "", *, handoff: bool = False):
    try:
        started = await auth_use_cases.start_google_login(
            cli, lambda: _login_callback_base(request),
            handoff_to=_arena_return_target(return_to) if handoff else None)
    except auth_use_cases.CliPairingError as exc:
        raise _cli_http_error(exc) from exc
    except auth_use_cases.SocialLoginError as exc:
        raise _social_http_error(exc) from exc
    resp = RedirectResponse(started.url, status_code=302)
    if not handoff:
        resp.set_cookie("treg_oauth_state", started.state, httponly=True, max_age=600,
                        samesite="lax", secure=_is_https(request))
    _arena_login_return(resp, request, return_to if not cli else "")
    return resp


@app.get("/auth/google/callback")
async def auth_google_callback(
    request: Request, code: str = "", state: str = "",
    treg_oauth_state: str = Cookie(default=""),
):
    handoff_target = auth_use_cases.google_handoff_target(state)
    if handoff_target is not None:
        return await _start_google(request, return_to=handoff_target)
    try:
        proof = await auth_use_cases.complete_google_login(
            lambda: request.app.state.http, code, state, treg_oauth_state,
            lambda: _login_callback_base(request),
            entry_surface=request.cookies.get("treg_entry_surface", ""),
        )
    except auth_use_cases.CliPairingError:
        return _social_login_failure(auth_use_cases.SocialLoginError("callback_failed"))
    except auth_use_cases.SocialLoginError as exc:
        return _social_login_failure(exc, "google")
    return await _after_social_proof(request, proof)


_ONE_TAP_COOKIE = "treg_one_tap"


@app.post("/auth/google/one-tap/start")
async def auth_google_one_tap_start(request: Request, response: Response) -> dict:
    """What `/media/one-tap.js` needs to ask Google for a prompt; 404 while One Tap is off."""
    try:
        client_id, nonce = auth_use_cases.start_google_one_tap()
    except auth_use_cases.SocialLoginError as exc:
        raise _social_http_error(exc) from exc
    response.headers["Cache-Control"] = "no-store"
    response.set_cookie(_ONE_TAP_COOKIE, nonce, httponly=True, max_age=3600, path="/auth/google/one-tap",
                        samesite="strict", secure=_is_https(request))
    return {"client_id": client_id, "nonce": nonce}


@app.post("/auth/google/one-tap/callback")
async def auth_google_one_tap_callback(request: Request, credential: str = Form("")):
    try:
        proof = await auth_use_cases.complete_google_one_tap(
            lambda: request.app.state.http, credential, request.cookies.get(_ONE_TAP_COOKIE, ""),
            entry_surface=request.cookies.get("treg_entry_surface", ""),
        )
        resp = await _after_social_proof(request, proof)
        if resp.status_code == 302:
            resp.status_code = 303
    except auth_use_cases.SocialLoginError as exc:
        resp = _social_login_failure(exc, "google")
    resp.delete_cookie(_ONE_TAP_COOKIE, path="/auth/google/one-tap")
    return resp


app = APIRouter()
cli_router = app


@app.post("/auth/cli/start")
async def auth_cli_start(response: Response) -> dict:
    """`treg login` calls this FIRST. The SERVER mints both the login_id and a short pairing code and
    remembers them (pending approval). The code is shown only in that terminal; the browser must echo it
    back at approve time, where it's validated server-side, before any token is issued. So a login the
    user didn't start (a phished /login?cli=<id> link) can't be completed, and the poll endpoint carries
    no code to brute-force. Unauthenticated — on its own it grants nothing."""
    response.headers["Cache-Control"] = "no-store"
    try:
        return await auth_use_cases.start_cli_login()
    except auth_use_cases.CliPairingError as exc:
        raise _cli_http_error(exc) from exc


@app.get("/auth/cli/poll")
async def auth_cli_poll(response: Response, login_id: str = "") -> dict:
    """The CLI polls this after opening the browser; returns the identity token once, then forgets it.
    A token only lands here after auth_cli_approve validated the terminal pairing code, so a login the
    user didn't approve never yields one — there is nothing here to brute-force (no code parameter)."""
    response.headers["Cache-Control"] = "no-store"
    if not _LOGIN_ID_RE.fullmatch(login_id):
        return {"status": "pending"}
    try:
        return await auth_use_cases.poll_cli_login(login_id)
    except auth_use_cases.CliPairingError as exc:
        raise _cli_http_error(exc) from exc


class GitHubDeviceStartIn(BaseModel):
    source: str | None = None  # the tool that started the sign-in (`last30days`), for attribution


class GitHubDevicePollIn(BaseModel):
    login_id: str


_DEVICE_HTTP_ERRORS = {
    "github_not_configured": (503, "GitHub login not configured"),
    "rate_limited": (429, "too many sign-ins from this address — try again later"),
    "callback_failed": (502, "GitHub did not answer — try again"),
    "device_expired": (400, "this login has expired — run `treg login --github` again"),
    "device_denied": (403, "the sign-in was cancelled on GitHub"),
    "github_no_verified_email": (400, "no verified email on your GitHub account"),
    "machine_identity": (403, "this address cannot be used to sign in"),
    "blocked_domain": (403, "this address cannot be used to sign in"),
    "suspended": (403, "this account has been suspended"),
}


def _device_http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, auth_use_cases.CliPairingError):
        return _cli_http_error(exc)
    status_code, detail = _DEVICE_HTTP_ERRORS.get(exc.kind, (502, "sign-in failed — try again"))
    return HTTPException(status_code=status_code, detail=detail, headers={"Cache-Control": "no-store"})


@app.post("/auth/github/device/start")
async def auth_github_device_start(request: Request, response: Response,
                                   body: GitHubDeviceStartIn | None = None) -> dict:
    """`treg login --github` calls this first: GitHub's device flow, signed in from the terminal with
    no treg web page. Returns the code the person types at github.com/login/device and an opaque
    login_id to poll with; the GitHub device code never leaves the server."""
    response.headers["Cache-Control"] = "no-store"
    try:
        return await auth_use_cases.start_github_device_login(
            lambda: request.app.state.http, _client_ip(request), (body.source if body else "") or "")
    except (auth_use_cases.CliPairingError, auth_use_cases.SocialLoginError) as exc:
        raise _device_http_error(exc) from exc


@app.post("/auth/github/device/poll")
async def auth_github_device_poll(request: Request, response: Response, body: GitHubDevicePollIn) -> dict:
    """Pending until the person approves on GitHub, then the identity token and a session cookie,
    exactly once. The cookie is what lets the CLI fetch an existing team's key, as after
    /auth/email/verify; a bootstrap token alone cannot."""
    response.headers["Cache-Control"] = "no-store"
    if not _LOGIN_ID_RE.fullmatch(body.login_id or ""):
        raise _device_http_error(auth_use_cases.SocialLoginError("device_expired"))
    try:
        result = await auth_use_cases.poll_github_device_login(lambda: request.app.state.http, body.login_id)
    except (auth_use_cases.CliPairingError, auth_use_cases.SocialLoginError) as exc:
        raise _device_http_error(exc) from exc
    session_cookie = result.pop("session_cookie", "")
    if session_cookie:
        response.set_cookie(sess.COOKIE, session_cookie, httponly=True, samesite="lax",
                            secure=_is_https(request), max_age=sess.TTL_SECONDS)
    return result


# `treg login` mints the login_id with token_urlsafe(18) (24 chars); anything outside this shape is
# not one of ours. It's echoed into the /login page's JS, so the whitelist is also the XSS guard.
_LOGIN_ID_RE = re.compile(r"[A-Za-z0-9_-]{8,128}")


class CliApproveIn(BaseModel):
    login_id: str
    code: str | None = None  # the pairing code the user copied from their terminal (phishing guard)
    org: str | None = None  # the team slug the user picked in the /login org picker (optional)


@app.get("/auth/cli/orgs")
async def auth_cli_orgs(treg_session: str = Cookie(default="")) -> dict:
    """The /login page fetches this (session-cookie authed) to render the team picker before completing
    a `treg login` handshake. Returns the signed-in user's teams; empty list if no session."""
    return await auth_use_cases.cli_orgs(treg_session)


_CLI_HTTP_ERRORS = {
    "no_session": (401, "no session"),
    "expired": (400, "this login has expired — run `treg login` again"),
    "too_many_wrong_codes": (400, "too many wrong codes — run `treg login` again"),
    "wrong_code": (400, "that code doesn't match the one in your terminal"),
    "not_member": (403, "not a member of that team"),
    "sign_in_through_sso": (403, "sign in through this team's SSO"),
    "org_suspended": (403, "this team is suspended - pick another team"),
    "default_key_disabled": (
        409, "Your Default key for this team is disabled. A team admin can enable it in Team > API Keys; "
        "then pick the team again, or pick another one.",
    ),
    "unavailable": (503, "login storage unavailable — please try again"),
    "rate_limited": (429, "too many setup code requests - wait a few minutes"),
    "invalid_setup_code": (400, "This setup code is invalid, expired or already used. Copy a new one from the dashboard."),
    "other_account": (409, "This setup code belongs to a different account from the one signed in here."),
}


def _cli_http_error(exc: auth_use_cases.CliPairingError) -> HTTPException:
    status_code, detail = _CLI_HTTP_ERRORS[exc.kind]
    return HTTPException(status_code=status_code, detail=detail, headers={
        "Cache-Control": "no-store", "X-Treg-Error-Code": exc.kind})


@app.post("/auth/cli/approve")
async def auth_cli_approve(
    request: Request, body: CliApproveIn,
    treg_session: str = Cookie(default=""),
) -> dict:
    """Complete a `treg login` handshake from an EXISTING browser session (the "Continue as" button
    on /login, and the email door after /auth/email/verify sets the cookie). Deliberately a POST with
    a same-origin check — auto-completing on a GET would let a phisher mail out /login?cli=<their-id>
    and poll the victim's identity token straight out of /auth/cli/poll.

    `org` (optional) is the team slug the user picked in the /login org picker; it's validated to be
    one of the user's memberships and passed back to the CLI so it lands on the RIGHT team instead of
    guessing (`_pick_active_org`)."""
    if not _same_origin(request):
        raise HTTPException(status_code=403, detail="cross-origin approve rejected")
    if not _LOGIN_ID_RE.fullmatch(body.login_id or ""):
        raise HTTPException(status_code=400, detail="bad login_id")
    try:
        return await auth_use_cases.approve_cli_login(
            treg_session, body.login_id, body.code, body.org,
        )
    except auth_use_cases.CliPairingError as exc:
        raise _cli_http_error(exc) from exc


class SetupCodeIn(BaseModel):
    org: str


class SetupCodeExchangeIn(BaseModel):
    code: str
    signed_in_as: str | None = None


@app.post("/auth/setup-code")
async def auth_setup_code(
    request: Request, body: SetupCodeIn, treg_session: str = Cookie(default=""),
) -> dict:
    """Mint a one-time code for the setup text a signed-in person pastes to their agent. Only a
    browser session can: a key cannot mint its own successor."""
    if not _same_origin(request):
        raise HTTPException(status_code=403, detail="cross-origin request rejected")
    try:
        return await auth_use_cases.issue_setup_code(treg_session, body.org)
    except auth_use_cases.CliPairingError as exc:
        raise _cli_http_error(exc) from exc


@app.post("/auth/setup-code/exchange")
async def auth_setup_code_exchange(request: Request, body: SetupCodeExchangeIn) -> dict:
    """The CLI trades a setup code for the team's Default key, once. The code travels only in this
    body, never in a URL. `signed_in_as` is the account the CLI already holds: a code for another
    one is refused and stays usable. A lost answer needs a new code."""
    try:
        return await auth_use_cases.exchange_setup_code(body.code, _client_ip(request), body.signed_in_as or "")
    except auth_use_cases.CliPairingError as exc:
        raise _cli_http_error(exc) from exc


@app.get("/login", include_in_schema=False)
async def login_page(request: Request, cli: str = "", ad: str = "", ref: str = "",
                     treg_session: str = Cookie(default="")):
    """The universal sign-in page `treg login` opens: reuses an existing dashboard session with one
    click ("Continue as …"), else offers every configured door — GitHub, Google, email one-time code.
    The email door is always present, so login works even with no OAuth app configured.

    `ad` is the short install link's code (`architecture/ads-conversions.md`, "Capture"). `ref` is
    the partner code from `treg login --ref`, parked so the team made from this sign-in carries it."""
    if not cli:
        resp = RedirectResponse("/app" + ("?" + request.url.query if request.url.query else ""),
                                status_code=302)  # preserve incoming attribution for the SPA
    elif not _LOGIN_ID_RE.fullmatch(cli):
        return _auth_page("Login failed", "Bad login link. Run <code>treg login</code> again.", ok=False, status=400)
    else:
        s = get_settings()
        session_email = await auth_use_cases.cli_session_email(treg_session)
        resp = HTMLResponse(_login_page_html(
            cli, session_email=session_email,
            github=bool(s.github_client_id), google=bool(s.google_client_id)))
    _remember_partner_code(resp, request, ref)
    restored, max_age = await signup.redeem_ad_link(ad)
    if restored and not request.cookies.get("treg_ad"):
        resp.set_cookie("treg_ad", restored, max_age=max_age, path="/", samesite="lax",
                        secure=_is_https(request), httponly=False)
    return resp


def _login_page_html(login_id: str, *, session_email: str | None, github: bool, google: bool) -> str:
    """Server-rendered /login card. login_id is whitelist-validated by the caller; the session email
    is HTML-escaped (it's the only other interpolated value)."""
    # A pairing-code block sits above everything: whichever door the user takes, approve() won't complete
    # the CLI handshake until the code shown in their own terminal is echoed back (phishing guard — a
    # login they didn't start has no matching code). The user always types the code: the page never
    # takes it from the link, so a link alone can never carry a login through. #orgpick is ALWAYS present (filled by loadOrgs when a
    # session exists at load, and after the email door signs in). #doors holds the sign-in options; the
    # divider only shows when a session pre-exists.
    parts: list[str] = [
        '<div id="pcbox" class="pair"><label class="pklabel" for="paircode">Enter the code shown in your terminal</label>'
        '<input id="paircode" autocomplete="off" autocapitalize="characters" spellcheck="false" '
        'inputmode="latin" placeholder="7F3K" maxlength="9" autofocus></div>',
        '<div id="orgpick"></div>',
    ]
    # With a live session the doors are noise — the user is one click from done. Collapse them behind
    # the divider (an accordion); a click expands. No session → no divider, doors always visible.
    if session_email:
        parts.append('<button type="button" class="div acc" id="other-acct" onclick="toggleDoors()" '
                     'aria-expanded="false" aria-controls="doors">Use a different account'
                     '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M6 4l4 4-4 4"/></svg></button>')
    doors: list[str] = [
        '<div id="email-door">'
        '<div id="email-row"><label class="lbl" for="em">Email</label>'
        '<input id="em" type="email" data-captcha="email_start" placeholder="you@work.com" autocomplete="email" '
        'onkeyup="if(event.key===\'Enter\')sendCode()">'
        '<button class="btn primary" onclick="sendCode()"><img class="ico" src="/media/signin/mail.svg" alt="">'
        'Email me a sign-in code</button></div>'
        '<div class="hint" id="hint"></div>'
        '<div id="code-row" style="display:none"><input id="code" inputmode="numeric" autocomplete="one-time-code" '
        'placeholder="6-digit code" onkeyup="if(event.key===\'Enter\')verifyCode()">'
        '<button class="btn primary" onclick="verifyCode()">Sign in</button>'
        '<button class="btn" id="resend" onclick="resendCode()">Didn\'t receive the email? Send again</button>'
        '<div class="hint" id="resent" role="status"></div></div></div>']
    if github or google:
        doors.append('<div class="div">or sign in with</div>')
    if github:
        doors.append(f'<a class="btn" href="/auth/github?cli={login_id}">'
                     '<img class="ico mono" src="/media/recruit/github.svg" alt="">GitHub</a>')
    if google:
        doors.append(f'<a class="btn" href="/auth/google?cli={login_id}">'
                     '<img class="ico" src="/media/aeo/logos/google.svg" alt="">Google</a>')
    doors_style = ' style="display:none"' if session_email else ''
    parts.append(f'<div id="doors" class="stack"{doors_style}>{"".join(doors)}</div>')
    has_session = "true" if session_email else "false"
    return (
        f"{_AUTH_HEAD.replace('</style>', _LOGIN_CSS + '</style>')}"
        f'<body><div class="wrap"><main class="card" id="card">'
        f'{_BRAND}<h1>Sign in to treg</h1>'
        f'<p>Connect the treg CLI to your account.</p>'
        f'<div class="stack">{"".join(parts)}</div><div class="err" id="err" role="alert"></div>'
        f"</main></div>"
        f'<script src="/captcha.js" defer></script>'
        f"<script>const HAS_SESSION={has_session};{_LOGIN_JS.replace('__LOGIN_ID__', login_id).replace('__ICON_OK__', _ICON_OK)}</script></body></html>"
    )


_LOGIN_CSS = (
    ".stack{display:flex;flex-direction:column;gap:10px;margin-top:24px;text-align:left}"
    ".stack>div{display:flex;flex-direction:column;gap:10px}"
    ".stack>div:empty,.hint:empty,.err:empty{display:none}"
    ".stack .stack{margin-top:10px}"
    ".btn{display:flex;align-items:center;justify-content:center;gap:9px;width:100%;min-height:46px;"
    "padding:0 18px;border-radius:999px;border:1px solid var(--line2);background:var(--surface);color:var(--ink);"
    "font:500 14px var(--sans);cursor:pointer;text-decoration:none;"
    "transition:background-color .18s var(--ease),border-color .18s var(--ease),opacity .18s var(--ease),"
    "transform .12s var(--ease-out)}"
    ".btn:hover{background:var(--hover);border-color:var(--muted2)}"
    ".btn:active{transform:scale(.98)}"
    ".btn:disabled{opacity:.55;cursor:progress}"
    ".btn.primary{background:var(--inverse);border-color:var(--inverse);color:var(--inverse-ink)}"
    ".btn.primary:hover{background:var(--inverse);opacity:.88}"
    ".ico{width:17px;height:17px;flex:none}"
    ".btn.primary .ico{filter:invert(1)}"
    "[data-theme=dark] .btn.primary .ico{filter:none}"
    "[data-theme=dark] .btn:not(.primary) .ico.mono{filter:invert(1)}"
    ".div,.stack>.div{display:flex;flex-direction:row;align-items:center;gap:12px;color:var(--muted2);font-size:12.5px;margin:8px 0 2px}"
    ".div:before,.div:after{content:'';flex:1;height:1px;background:var(--line)}"
    "button.div{width:100%;padding:4px 0;border:0;background:none;font:inherit;font-size:12.5px;"
    "color:var(--muted);cursor:pointer;border-radius:6px}"
    "button.div:hover{color:var(--ink)}"
    "button.div svg{width:12px;height:12px;fill:none;stroke:currentColor;stroke-width:1.8;stroke-linecap:round;"
    "stroke-linejoin:round;margin-left:-6px;transition:transform .18s var(--ease)}"
    "button.div[aria-expanded=true] svg{transform:rotate(90deg)}"
    "#email-row,#code-row{display:flex;flex-direction:column;gap:10px}"
    ".lbl{font-size:13px;font-weight:500;color:var(--ink);margin-bottom:-4px}"
    "input{width:100%;min-height:46px;padding:0 14px;border-radius:12px;border:1px solid var(--line2);"
    "background:var(--surface);color:var(--ink);font:14px var(--sans);"
    "transition:border-color .18s var(--ease)}"
    "input::placeholder{color:var(--muted2)}"
    "input:focus,input:focus-visible{outline:0;border-color:var(--ink);"
    "box-shadow:0 0 0 3px color-mix(in srgb,var(--ink) 9%,transparent)}"
    ".err{color:var(--red);font-size:13px;line-height:1.45;margin-top:14px}"
    ".hint{color:var(--muted);font-size:12.5px;text-align:center}"
    ".muted{color:var(--muted)}"
    ".team{justify-content:space-between;gap:12px;min-height:56px;padding:9px 18px;border-radius:14px;"
    "text-align:left}"
    ".team .tn{display:flex;flex-direction:column;gap:1px;min-width:0}"
    ".team:disabled{cursor:not-allowed}"
    ".team .tnm{font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}"
    ".team .tm{font-size:12px;font-weight:400;color:var(--muted)}"
    ".team.primary .tm{color:var(--inverse-ink);opacity:.7}"
    ".pair{align-items:center;padding:16px;border-radius:16px;background:var(--panel2);text-align:center}"
    ".pklabel{font-size:12.5px;color:var(--muted)}"
    "#paircode{font-family:var(--mono);font-size:28px;font-weight:500;line-height:1.2;"
    "letter-spacing:.24em;text-indent:.24em;text-align:center;color:var(--ink);font-variant-numeric:tabular-nums}"
    "#paircode{min-height:52px;text-transform:uppercase;background:var(--surface)}"
    "#paircode::placeholder{color:var(--muted2);opacity:.5}"
    ".pick{font-size:12.5px;color:var(--muted);text-align:center}"
)

# The page's whole brain: every door funnels into approve(), which completes the CLI handshake.
# done() builds DOM via textContent (the email came over JSON — never trust it into innerHTML).
_LOGIN_JS = """
const LID='__LOGIN_ID__';
const pairCode=()=>((document.getElementById('paircode')||{}).value||'');
// Signed-in users see the doors collapsed behind the "use a different account" divider.
function toggleDoors(){const d=document.getElementById('doors');if(!d)return;
 const open=d.style.display==='none';d.style.display=open?'':'none';
 const b=document.getElementById('other-acct');if(b)b.setAttribute('aria-expanded',open)}
const err=m=>{document.getElementById('err').textContent=m||''};
async function post(p,b){const r=await fetch(p,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)});
 let d={};try{d=await r.json()}catch(e){}
 if(!r.ok){const e=new Error(d.detail||('error '+r.status));e.status=r.status;throw e}return d}
function done(email){const c=document.getElementById('card');const brand=c.querySelector('.brand');c.innerHTML='';
 const mk=(t,cls,txt)=>{const e=document.createElement(t);if(cls)e.className=cls;if(txt)e.textContent=txt;c.appendChild(e);return e};
 if(brand)c.appendChild(brand);
 mk('div','status ok').innerHTML='__ICON_OK__';
 mk('h1',null,'You\\u2019re signed in');
 const sub=mk('p');
 if(email){sub.append('Signed in as ');const b=document.createElement('b');b.textContent=email;sub.append(b,'. ')}
 sub.append('Return to your terminal. The CLI is finishing up.');
 // Don't strand the tab: the approve() above set a session cookie, so /app works. Count down to
 // Getting started, but let a click beat the clock — and a second click on "stay" cancel it.
 const row=mk('p','hint','');row.style.marginTop='18px';let left=10;
 const go=document.createElement('a');go.href='/app#start';go.textContent='Open Getting started now \\u2192';
 row.appendChild(go);
 const cnt=document.createElement('span');row.appendChild(cnt);
 const stay=document.createElement('a');stay.href='#';stay.textContent='stay here';stay.className='muted';
 row.appendChild(stay);
 const tick=()=>{cnt.textContent=' \\u00b7 auto in '+left+'s \\u00b7 '};tick();
 const timer=setInterval(()=>{left--;if(left<=0){clearInterval(timer);location.href='/app#start'}else tick()},1000);
 stay.onclick=e=>{e.preventDefault();clearInterval(timer);row.textContent='';
  const a=document.createElement('a');a.href='/app#start';a.textContent='Open Getting started \\u2192';
  row.appendChild(a)}}
async function approve(org){err('');
 const pc=pairCode();
 if(!pc.trim()){err('Enter the code shown in your terminal to continue.');const el=document.getElementById('paircode');if(el)el.focus();return}
 try{const b={login_id:LID,code:pc};if(org)b.org=org;const d=await post('/auth/cli/approve',b);done(d.email)}
 catch(e){err(e.message);
  if(e.status===409){
   const a=document.createElement('a');a.href='/app#orgs/keys';a.target='_blank';a.rel='noopener';a.textContent='Open API Keys ↗';
   a.onclick=()=>{if(org)try{localStorage.setItem('treg-active',org)}catch{}};
   document.getElementById('err').append(' ',a)}}}
let CREATED_ORG=null;  // remember a just-created team so a retry (e.g. after a wrong code) reuses it, never makes a 2nd
async function createTeam(){err('');
 const pc=pairCode();
 if(!pc.trim()){err('Enter the code shown in your terminal to continue.');const el=document.getElementById('paircode');if(el)el.focus();return}
 const inp=document.getElementById('newteam');const name=(inp&&inp.value||'').trim();if(!name)return err('Give your team a name.');
 try{if(!CREATED_ORG){const o=await post('/orgs',{name:name});CREATED_ORG=o.org;}await approve(CREATED_ORG);}catch(e){err(e.message)}}
// Render the team picker into #orgpick once a session exists (fetched, so it also runs after the
// email door signs in). One team → a single "Continue as" button; many → a labelled list.
async function loadOrgs(){const box=document.getElementById('orgpick');if(!box)return;
 let d;try{d=await(await fetch('/auth/cli/orgs',{credentials:'include'})).json()}catch(e){return}
 const orgs=d.orgs||[];box.innerHTML='';
 if(!orgs.length){  // brand-new user: no team yet → make them NAME one (never finish the CLI login team-less)
  const l=document.createElement('label');l.className='lbl';l.htmlFor='newteam';l.textContent='Name your team to finish signing in';box.appendChild(l);
  const inp=document.createElement('input');inp.id='newteam';inp.placeholder='Team name, e.g. Superdesign';inp.autocomplete='off';box.appendChild(inp);
  const b=document.createElement('button');b.className='btn primary';b.textContent='Create team \\u2192';b.onclick=createTeam;box.appendChild(b);
  inp.addEventListener('keyup',e=>{if(e.key==='Enter')createTeam()});inp.focus();return}
 const first=orgs.find(o=>!o.suspended);
 if(!first||orgs.length>1){const l=document.createElement('div');l.className='pick';
  l.textContent='Signed in as '+d.email+'. '+(first?'Pick a team':'No active team available. All your teams are suspended.');box.appendChild(l)}
 orgs.forEach(o=>{const b=document.createElement('button');b.className='btn team'+(o===first?' primary':'');
  if(o.suspended)b.disabled=true;else b.onclick=()=>approve(o.slug);
  const tn=document.createElement('div');tn.className='tn';
  const nm=document.createElement('div');nm.className='tnm';nm.textContent=o.name+(o.personal?' (personal)':'');
  const mt=document.createElement('div');mt.className='tm';mt.textContent=o.suspended?'Suspended':o.role+' · '+o.tool_count+' tool'+(o.tool_count===1?'':'s');
  tn.appendChild(nm);tn.appendChild(mt);b.appendChild(tn);
  if(first&&orgs.length===1){const c=document.createElement('span');c.textContent='→';b.appendChild(c)}
  box.appendChild(b)})}
async function sendCode(){err('');document.getElementById('resent').textContent='';const em=document.getElementById('em').value.trim();if(!em)return err('Enter your email address.');
 const b=document.querySelector('#email-row button');if(b.disabled)return;b.disabled=true;
 try{const t=window.tregCaptcha?await window.tregCaptcha.token('email_start'):'';  // /captcha.js
  const d=await post('/auth/email/start',{email:em,captcha_token:t});
  document.getElementById('email-row').style.display='none';
  document.getElementById('code-row').style.display='';
  const h=document.getElementById('hint');h.textContent=(d.dev_code?('Dev code: '+d.dev_code):('Code sent to '+d.email))+' \\u00b7 ';
  const ch=document.createElement('a');ch.href='#';ch.textContent='change';h.appendChild(ch);
  ch.onclick=e=>{e.preventDefault();h.textContent='';document.getElementById('code-row').style.display='none';
   document.getElementById('email-row').style.display='';document.getElementById('em').focus()};
  document.getElementById('code').focus();resendCountdown();return true;
 }catch(e){err(e.message)}finally{b.disabled=false}}
async function resendCode(){const b=document.getElementById('resend');b.disabled=true;
 if(await sendCode()){document.getElementById('code').value='';
  document.getElementById('resent').textContent='New code sent. Check spam too. Only the newest code works.'}
 else b.disabled=false}
let resendTimer=0;
function resendCountdown(){const b=document.getElementById('resend'),until=Date.now()+30000;clearInterval(resendTimer);
 const tick=()=>{const left=Math.ceil((until-Date.now())/1000);b.disabled=left>0;
  b.textContent=left>0?'Send again in '+left+'s':"Didn't receive the email? Send again";if(left<=0)clearInterval(resendTimer)};
 resendTimer=setInterval(tick,500);tick()}
async function verifyCode(){err('');const em=document.getElementById('em').value.trim(),co=document.getElementById('code').value.trim();
 if(!co)return err('Enter the 6-digit code from the email.');
 try{await post('/auth/email/verify',{email:em,code:co,cli_pairing:true});
  // The email door just set a session cookie — hide the doors and show the team picker.
  const d=document.getElementById('doors');if(d)d.style.display='none';
  const o=document.getElementById('other-acct');if(o)o.style.display='none';
  await loadOrgs();
 }catch(e){err(e.message)}}
if(HAS_SESSION)loadOrgs();
"""

app = APIRouter()
session_router = app


def _intercom_user_hash(email: str) -> str:
    """Intercom identity verification: HMAC-SHA256 of the identifier the dashboard boots the
    Messenger with (the email), keyed by the workspace secret — so a third party who knows an email
    can't impersonate that user in support chat. Empty when unconfigured (self-hosted: no widget)."""
    secret = get_settings().intercom_secret
    if not secret:
        return ""
    return hmac.new(secret.encode(), email.encode(), hashlib.sha256).hexdigest()


async def _current_identity(
    x_treg_token: str = Header(default=""),
    treg_session: str = Cookie(default=""),
) -> auth_use_cases.CurrentIdentity:
    try:
        return await auth_use_cases.current_identity(x_treg_token, treg_session)
    except auth_use_cases.TeamSSORequired as exc:
        raise HTTPException(403, str(exc), headers={"Cache-Control": "no-store"}) from exc
    except auth_use_cases.IdentityLookupError as exc:
        raise HTTPException(status_code=401, detail="no session") from exc


class ReviewOffersIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool


@app.put("/me/review-offers")
async def set_review_offers(
    body: ReviewOffersIn, request: Request,
    identity: auth_use_cases.CurrentIdentity = Depends(_current_identity),
) -> dict:
    """Whether agents may offer to post a review on your behalf. Yours, in every team."""
    if not _same_origin(request):
        raise HTTPException(status_code=403, detail="cross-origin request rejected")
    await review_offers.set_enabled(identity.user_id, body.enabled)
    return {"review_offers": body.enabled}


@app.get("/auth/me")
async def auth_me(identity: auth_use_cases.CurrentIdentity = Depends(_current_identity)) -> dict:
    """Who is the caller? Drives the dashboard's identity display in BOTH session mode (cookie) and
    token mode (X-Treg-Token) — the token door otherwise had no way to learn its own email, which
    broke `isPersonal` and join-by-code."""
    out = {"email": identity.email, "onboarded": identity.onboarded,
           "github": identity.github, "avatar_url": images.public_url(identity.avatar_key),
           "uploads": images.enabled(), "review_offers": identity.review_offers}
    if identity.is_person and (ich := _intercom_user_hash(identity.email)):
        out["intercom_user_hash"] = ich
    if (signup_credit := await auth_use_cases.signup_credit_of(identity.user_id)):
        out["signup_credit"] = signup_credit
    if identity.org_id is not None:
        out |= {"org_id": identity.org_id, "org": identity.org, "role": identity.role}
    return out


@app.post("/auth/logout")
async def auth_logout(request: Request) -> JSONResponse:
    # A cross-site auto-submitted form could force-logout the victim (the cookie delete is a "simple"
    # request). Bind it to same-origin: reject a request whose Origin isn't treg's own.
    if not _same_origin(request):
        raise HTTPException(status_code=403, detail="cross-origin logout rejected")
    await auth_use_cases.end_session(request.cookies.get(sess.COOKIE, ""))
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(sess.COOKIE)
    return resp


app = APIRouter()
invite_router = app


_live_invite_by_email_token = auth_use_cases._live_invite_by_email_token


@app.get("/auth/invite-signin")
async def auth_invite_signin(code: str = "", t: str = ""):
    """Landing for an invite email link. Neither secret signs anyone in: the emailed `t` and the
    admin-visible `code` only prefill the invitee's address on the SPA login, where they prove it
    through a real door (OTP / GitHub / Google) and the invite appears via /invites/mine. An
    invalid/expired secret lands on the site with the expired banner."""
    return await _invite_link_redirect(t, code)


@app.post("/auth/invite-signin")
async def auth_invite_signin_confirm(request: Request):
    """The confirm button of invite pages rendered before links stopped signing in. Treated like
    the GET: prefill, never a session. Body is parsed by hand (urlencoded form) to avoid the
    python-multipart dependency FastAPI's Form() would pull in."""
    from urllib.parse import parse_qs
    try:
        form = parse_qs((await request.body()).decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001 — any junk body = no token
        form = {}
    return await _invite_link_redirect((form.get("t", [""])[0] or "").strip(), "")


async def _invite_link_redirect(t: str, code: str) -> RedirectResponse:
    from urllib.parse import quote
    try:
        landing = await auth_use_cases.invite_signin_landing(t, code)
    except auth_use_cases.InviteSigninError as exc:
        if exc.kind != "expired":
            raise
        return RedirectResponse("/?invite_expired=1", status_code=303)
    return RedirectResponse(f"/?invite={quote(landing.email)}", status_code=303)


app = APIRouter()
oauth_server_router = app


class OAuthClientRegistration(BaseModel):
    """RFC 7591 registration request. Extra fields are ignored rather than refused — clients send
    plenty we do not use, and rejecting an unknown key would break them for no benefit."""

    client_name: str = ""
    redirect_uris: list[str] = []
    client_uri: str = ""
    logo_uri: str = ""
    scope: str = ""


def _oauth_json_error(exc: auth_use_cases.OAuthServerError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status,
        content={"error": exc.error, "error_description": exc.description},
    )


@app.post("/oauth/register", include_in_schema=False)
async def oauth_register(body: OAuthClientRegistration) -> JSONResponse:
    """Dynamic client registration (RFC 7591) — how Claude Code and most MCP clients arrive.

    Open by design: the spec has clients register unauthenticated, and a registration grants nothing
    on its own. Every token still requires a human to sign in and approve at the consent screen, so
    the worst a spurious registration achieves is a row in a table.

    What is NOT open is the redirect URI. It is fixed here and matched exactly at authorize time,
    because that is where authorization codes get delivered.
    """
    try:
        registered = await auth_use_cases.register_oauth_client(
            client_name=body.client_name,
            redirect_uris=body.redirect_uris,
            client_uri=body.client_uri,
            logo_uri=body.logo_uri,
            scope=body.scope,
        )
    except auth_use_cases.OAuthServerError as exc:
        return _oauth_json_error(exc)
    return JSONResponse(status_code=201, content=registered)


_resolve_oauth_client = auth_use_cases._resolve_oauth_client
AUTH_CODE_TTL_S = auth_use_cases.AUTH_CODE_TTL_S
_CONSENT_CSS = """
.consent{width:min(460px,100%);text-align:left}
.consent .brand{margin-bottom:20px}
.consent h1{font-size:20px;margin:0 0 4px}
.consent .who{color:var(--muted);font-size:13.5px;margin:0 0 18px;overflow-wrap:anywhere}
.consent .grants{list-style:none;padding:14px 16px;margin:0 0 20px;background:var(--panel2);border-radius:16px}
.consent .grants li{padding:6px 0 6px 26px;position:relative;font-size:13.5px;line-height:1.45}
.consent .grants li:before{content:"";position:absolute;left:4px;top:11px;width:10px;height:6px;
  border-left:2px solid var(--muted);border-bottom:2px solid var(--muted);transform:rotate(-45deg)}
.consent label{display:block;font-size:13px;font-weight:500;color:var(--ink);margin:0 0 6px}
.consent select{width:100%;min-height:46px;padding:0 12px;border-radius:12px;font:14px var(--sans);
  background:var(--surface);color:var(--ink);border:1px solid var(--line2);margin-bottom:18px}
.consent .newteam{min-height:46px;padding:12px;border-radius:12px;font-size:13.5px;line-height:1.45;
  box-sizing:border-box;background:var(--surface);color:var(--ink);border:1px solid var(--line2);margin:0 0 18px}
.consent .row{display:flex;gap:10px}
.consent button{flex:1;min-height:46px;padding:0 18px;border-radius:999px;font:500 14px var(--sans);cursor:pointer;
  border:1px solid var(--line2);background:var(--surface);color:var(--ink);
  transition:background-color .18s var(--ease),opacity .18s var(--ease),transform .12s var(--ease-out)}
.consent button:hover{background:var(--hover)}
.consent button:active{transform:scale(.98)}
.consent button.primary{background:var(--inverse);border-color:var(--inverse);color:var(--inverse-ink)}
.consent button.primary:hover{opacity:.88}
.consent .fine{color:var(--muted);font-size:12.5px;margin:14px 0 0;line-height:1.5}
"""


def _consent_page(*, client_name: str, client_uri: str, user_email: str, teams: list,
                  hidden: dict, unverified: bool, scope: str, new_team: str = "") -> HTMLResponse:
    """The one place a human sees what they are granting — so it says it in words, not scopes.

    Deliberately plain about the two things that cost money or leak data: this client will be able to
    spend the team's balance, and to use the keys the team registered. A consent screen that lists
    `treg:call` and calls it informed is a formality, not a decision.

    The team picker is here rather than anywhere else because this is the only moment a human is
    present to answer it. `balance` used to have to refuse and ask when someone belonged to several
    teams; that question belongs at the grant, once.
    """
    import html as _h

    def _label(t: dict) -> str:
        bal = t.get("balance_usd")
        if bal is None:
            money = ""
        elif bal <= 0:
            # Named, not hidden: an empty team is still a legitimate choice when the work uses the
            # team's OWN keys, which are never metered. Saying "no balance" is the useful warning;
            # removing the option would be wrong.
            money = "  ·  no balance — catalog calls will be refused"
        else:
            money = f"  ·  ${bal:.2f}"
        return f'{t["slug"]} — {t["role"]}{money}'

    opts = "".join(
        f'<option value="{t["org_id"]}">{_h.escape(_label(t))}</option>' for t in teams)
    fields = "".join(
        f'<input type="hidden" name="{_h.escape(k)}" value="{_h.escape(str(v))}"/>'
        for k, v in hidden.items())
    held = mcp_oauth.mcp_permissions(scope)
    grants = "".join(f"<li>{line}</li>" for perm, line in (
        (mcp_oauth.CATALOG_SCOPE, "Search the catalog and read prices"),
        (mcp_oauth.CALL_SCOPE, "Call tools on your team's behalf — <b>this spends the team's balance</b>"),
        (mcp_oauth.CALL_SCOPE, "Use the API keys and connections your team has registered, without seeing them"),
        (mcp_oauth.READ_SCOPE, "Read the team's balance, its own tools and the provider resources it owns"),
    ) if perm in held)
    if teams:
        picker = (f'<label for="org_id">Which team?</label>'
                  f'<select id="org_id" name="org_id" required>{opts}</select>')
    else:
        picker = ('<label>Team</label>'
                  f'<p class="newteam">Allowing creates your team, <b>{_h.escape(new_team)}</b>. '
                  'You can rename it in the dashboard.</p>'
                  '<input type="hidden" name="org_id" value="0"/>')
    who = _h.escape(client_name or "An application")
    where = (f' <span class="who">({_h.escape(client_uri)})</span>' if client_uri else "")
    back_to = urlsplit(str(hidden.get("redirect_uri") or "")).hostname or ""
    destination = (f'<p class="who">Allowing sends you back to <b>{_h.escape(back_to)}</b></p>'
                   if back_to else "")
    warn = ("" if not unverified else
            '<p class="fine"><b>This application registered itself.</b> treg has not reviewed it — '
            'only continue if you recognise it and started this yourself.</p>')
    return HTMLResponse(
        f"{_AUTH_HEAD.replace('</style>', _CONSENT_CSS + '</style>')}"
        f'<body><div class="wrap"><div class="card consent">'
        f'{_BRAND}'
        f"<h1>{who} wants to use treg</h1>{where}"
        f'<p class="who">Signed in as {_h.escape(user_email)}</p>'
        f'<ul class="grants">{grants}</ul>'
        f"{destination}"
        f'<form method="post" action="/oauth/authorize">{fields}'
        f"{picker}"
        f'<div class="row">'
        f'<button type="submit" name="decision" value="deny">Cancel</button>'
        f'<button type="submit" name="decision" value="allow" class="primary">Allow</button>'
        f"</div></form>{warn}"
        f'<p class="fine">You can revoke this at any time from your treg dashboard.</p>'
        f"</div></div></body></html>")


def _sheets_consent_page(*, user_email: str, teams: list, hidden: dict) -> HTMLResponse:
    """The consent page of "treg for Sheets" (the owner's mockup, 2026-09-26). No team picker: the
    grant is the person's, and the panel picks the team that pays on each request."""
    import html as _h
    fields = "".join(
        f'<input type="hidden" name="{_h.escape(k)}" value="{_h.escape(str(v))}"/>'
        for k, v in hidden.items())
    names = ", ".join(_h.escape(t["slug"]) for t in teams)
    return HTMLResponse(
        f"{_AUTH_HEAD.replace('</style>', _CONSENT_CSS + '</style>')}"
        f'<body><div class="wrap"><div class="card consent">'
        f'{_BRAND}'
        f"<h1>treg for Sheets wants to use your treg account</h1>"
        f'<p class="who">Signed in as {_h.escape(user_email)}</p>'
        f'<ul class="grants">'
        f"<li>Call treg tools for you (only when you click Run, or when you let formulas spend)</li>"
        f"<li>Spend from your team's balance (each run shows its cost before it starts)</li>"
        f"<li>See your teams and their balances (so you can pick the team that pays)</li>"
        f"</ul>"
        f'<p class="fine">Your teams: {names}</p>'
        f'<form method="post" action="/oauth/authorize">{fields}'
        f'<input type="hidden" name="org_id" value="0"/>'
        f'<div class="row">'
        f'<button type="submit" name="decision" value="deny">Cancel</button>'
        f'<button type="submit" name="decision" value="allow" class="primary">Allow</button>'
        f"</div></form>"
        f'<p class="fine">You can revoke this at any time from your treg dashboard, or with Sign out in the add-on.</p>'
        f"</div></div></body></html>")


def _vendor_console_consent_page(*, user_email: str, teams: list, new_team: str,
                                 hidden: dict) -> HTMLResponse:
    """The consent page of the vendor console. No team picker: it reads who signed in and which
    teams they belong to, and the vendor picks the team inside the console."""
    import html as _h
    fields = "".join(
        f'<input type="hidden" name="{_h.escape(k)}" value="{_h.escape(str(v))}"/>'
        for k, v in hidden.items())
    teams_line = (f"Your teams: {', '.join(_h.escape(t['slug']) for t in teams)}." if teams else
                  f"Continuing creates your team, <b>{_h.escape(new_team)}</b>. "
                  "You can rename it in the dashboard.")
    return HTMLResponse(
        f"{_AUTH_HEAD.replace('</style>', _CONSENT_CSS + '</style>')}"
        f'<body><div class="wrap"><div class="card consent">'
        f'{_BRAND}'
        f"<h1>Sign in to the treg vendor console</h1>"
        f'<p class="who">Signed in as {_h.escape(user_email)}</p>'
        f'<ul class="grants">'
        f"<li>See your email address</li>"
        f"<li>See your teams and your role in each (so you can apply for one of them)</li>"
        f"</ul>"
        f'<form method="post" action="/oauth/authorize">{fields}'
        f'<input type="hidden" name="org_id" value="0"/>'
        f'<div class="row">'
        f'<button type="submit" name="decision" value="deny">Cancel</button>'
        f'<button type="submit" name="decision" value="allow" class="primary">Continue</button>'
        f"</div></form>"
        f'<p class="fine">It cannot call tools, spend a balance or see your keys. {teams_line}</p>'
        f"</div></div></body></html>")


_wrong_resource = auth_use_cases._wrong_resource
_same_mcp_resource = auth_use_cases._same_mcp_resource


def _oauth_error(redirect_uri: str, state: str, error: str, desc: str = ""):
    """OAuth errors go BACK TO THE CLIENT via the redirect, once we trust the redirect.

    Before the client and redirect_uri are validated we must NOT redirect — bouncing an error to an
    unvalidated URI is an open redirect, and it would leak `state` to whoever asked for it. Those
    cases raise a plain 400 instead, which is why this helper is only ever called after validation.
    """
    from urllib.parse import urlencode

    q = {"error": error}
    if desc:
        q["error_description"] = desc
    if state:
        q["state"] = state
    sep = "&" if "?" in redirect_uri else "?"
    return RedirectResponse(f"{redirect_uri}{sep}{urlencode(q)}", status_code=302)


_authorize_request = auth_use_cases._authorize_request


def _oauth_server_failure(
    exc: auth_use_cases.OAuthServerError, redirect_uri: str, state: str,
):
    if exc.redirect:
        return _oauth_error(redirect_uri, state, exc.error, exc.description)
    return _oauth_json_error(exc)


@app.get("/oauth/authorize", include_in_schema=False)
async def oauth_authorize(
    request: Request,
    client_id: str = Query(default=""), redirect_uri: str = Query(default=""),
    response_type: str = Query(default="code"), scope: str = Query(default=""),
    state: str = Query(default=""), code_challenge: str = Query(default=""),
    code_challenge_method: str = Query(default=""), resource: str = Query(default=""),
    treg_session: str = Cookie(default=""),
):
    """What is this client asking for, and on behalf of which team?

    Step 3 answers that as JSON; step 4 puts a consent page on top of the same checks. It issues
    NOTHING — approval is a POST, because a GET that granted access could be triggered by any page
    that can make the browser navigate.
    """
    try:
        view = await auth_use_cases.prepare_oauth_authorization(
            client_id=client_id,
            redirect_uri=redirect_uri,
            response_type=response_type,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            resource=resource,
            scope=scope,
            session_cookie=treg_session,
        )
    except auth_use_cases.OAuthServerError as exc:
        return _oauth_server_failure(exc, redirect_uri, state)
    if view is None:
        # Sign in first, then come back to THIS request. Parked in a cookie rather than a `?next=`
        # query the sign-in page would have to understand.
        # The query is only a UI cue. The validated request stays in the HttpOnly return cookie.
        resp = RedirectResponse("/?signin=oauth", status_code=302)
        _remember_oauth_return(resp, request)
        return resp

    hidden = {"client_id": client_id, "redirect_uri": redirect_uri, "response_type": response_type,
              "scope": scope, "state": state, "code_challenge": code_challenge,
              "code_challenge_method": code_challenge_method, "resource": resource}
    if "application/json" in (request.headers.get("accept") or ""):
        return {
            "client": {"client_id": view.client_id, "name": view.client_name,
                       "uri": view.client_uri, "kind": view.client_kind},
            "redirect_uri": redirect_uri, "scope": view.scope, "resource": resource,
            "user": view.user_email,
            # The team picker. A person may belong to several, and which one this client may spend
            # from is a decision for the human here — not something resolved per call later.
            "teams": view.teams,
            "new_team": view.new_team or None,
            "approve_with": "POST /oauth/authorize with the same parameters plus org_id",
        }
    if view.client_id == mcp_oauth.SHEETS_CLIENT_ID:
        return _sheets_consent_page(user_email=view.user_email, teams=view.teams, hidden=hidden)
    if view.client_id == mcp_oauth.VENDOR_CONSOLE_CLIENT_ID:
        return _vendor_console_consent_page(user_email=view.user_email, teams=view.teams,
                                            new_team=view.new_team, hidden=hidden)
    return _consent_page(client_name=view.client_name, client_uri=view.client_uri,
                         user_email=view.user_email, teams=view.teams, hidden=hidden,
                         unverified=(view.client_kind == "dcr"), scope=view.scope,
                         new_team=view.new_team)


@app.post("/oauth/authorize", include_in_schema=False)
async def oauth_authorize_approve(
    request: Request,
    decision: str = Form(default="allow"),
    client_id: str = Form(default=""), redirect_uri: str = Form(default=""),
    response_type: str = Form(default="code"), scope: str = Form(default=""),
    state: str = Form(default=""), code_challenge: str = Form(default=""),
    code_challenge_method: str = Form(default=""), resource: str = Form(default=""),
    org_id: int = Form(default=0),
    treg_session: str = Cookie(default=""),
):
    """The human decided. On approval, mint a one-time code bound to everything that made this
    request; on anything else, tell the client no."""
    # The consent form is the security boundary, so the submission must have come from OUR page.
    # Without this, a page anywhere could auto-submit a form and grant itself a team's balance —
    # the user is signed in, so their cookie would ride along. Same guard `auth_logout` uses.
    if not _same_origin(request):
        raise HTTPException(status_code=403, detail=(
            "cross-origin authorization rejected — this form must be submitted from treg's own "
            f"consent page (saw Origin: {request.headers.get('origin') or 'none'}, "
            f"Sec-Fetch-Site: {request.headers.get('sec-fetch-site') or 'none'})"))

    try:
        approved = await auth_use_cases.approve_oauth_authorization(
            decision=decision,
            client_id=client_id,
            redirect_uri=redirect_uri,
            response_type=response_type,
            scope=scope,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            resource=resource,
            org_id=org_id,
            session_cookie=treg_session,
            ad_cookie=request.cookies.get("treg_ad") or "",
            utm_cookie=request.cookies.get("treg_utm") or "",
            referral_cookie=request.cookies.get(REFERRAL_COOKIE) or "",
            affiliate_cookie=_take_affiliate_click(request),
            ref_code=_take_partner_code(request), client_country=_client_country(request),
            promo_cookie=_take_promo(request),
        )
    except auth_use_cases.OAuthServerError as exc:
        return _oauth_server_failure(exc, redirect_uri, state)

    from urllib.parse import urlencode

    q = {"code": approved.code}
    if state:
        q["state"] = state
    sep = "&" if "?" in redirect_uri else "?"
    resp = RedirectResponse(f"{redirect_uri}{sep}{urlencode(q)}", status_code=302)
    if approved.created_team:
        _forget_affiliate(resp)
    _forget_promo(resp)
    return resp


_refresh_grant = auth_use_cases._refresh_grant


@app.post("/oauth/revoke", include_in_schema=False)
async def oauth_revoke(token: str = Form(default="")) -> JSONResponse:
    """RFC 7009. Revoking a refresh token ends its whole family — a user who disconnects an app
    means all of it, not the one string they happened to send.

    Always answers 200, as the RFC requires: an unknown token is already revoked as far as the caller
    is concerned, and saying otherwise would turn this into an oracle for guessing valid tokens.
    """
    await auth_use_cases.revoke_oauth_token(token)
    return JSONResponse({"ok": True})


def _basic_client_credentials(authorization: str) -> tuple[str, str] | None:
    """`client_secret_basic` (RFC 6749 2.3.1): both halves are form-urlencoded before base64."""
    scheme, _, value = authorization.partition(" ")
    if scheme.lower() != "basic" or not value.strip():
        return None
    try:
        decoded = base64.b64decode(value.strip(), validate=True).decode()
    except (binascii.Error, UnicodeDecodeError):
        return None
    client_id, sep, secret = decoded.partition(":")
    return (unquote_plus(client_id), unquote_plus(secret)) if sep else None


@app.post("/oauth/token", include_in_schema=False)
async def oauth_token(
    grant_type: str = Form(default=""), code: str = Form(default=""),
    redirect_uri: str = Form(default=""), client_id: str = Form(default=""),
    code_verifier: str = Form(default=""), resource: str = Form(default=""), scope: str = Form(default=""),
    refresh_token: str = Form(default=""), client_secret: str = Form(default=""),
    authorization: str = Header(default=""),
):
    """Exchange a code for an access token.

    Errors here are JSON, not redirects: this is a back-channel call from the client itself, and
    there is no browser to send anywhere.
    """
    basic = _basic_client_credentials(authorization)
    if basic is not None:
        if (client_id and client_id != basic[0]) or client_secret:
            return _oauth_json_error(auth_use_cases.OAuthServerError(
                "invalid_request", "use one client authentication method"))
        client_id, client_secret = basic
    try:
        token = await auth_use_cases.exchange_oauth_token(
            grant_type=grant_type,
            code=code,
            redirect_uri=redirect_uri,
            client_id=client_id,
            code_verifier=code_verifier,
            resource=resource,
            scope=scope,
            refresh_token=refresh_token,
            client_secret=client_secret,
        )
    except auth_use_cases.OAuthServerError as exc:
        response = _oauth_json_error(exc)
        if exc.error == "invalid_client" and basic is not None:
            response.headers["WWW-Authenticate"] = 'Basic realm="treg"'
        return response
    return JSONResponse(token, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})


@app.get("/.well-known/oauth-protected-resource/mcp/v2", include_in_schema=False)
@app.get("/.well-known/oauth-protected-resource/mcp/v2/", include_in_schema=False)
@app.get("/.well-known/oauth-protected-resource", include_in_schema=False)
@app.get("/.well-known/oauth-protected-resource/mcp", include_in_schema=False)
@app.get("/.well-known/oauth-protected-resource/mcp/", include_in_schema=False)
async def oauth_protected_resource():
    """Tells an MCP client which authorization server guards /mcp/ and what it may ask for.

    Several paths for one document: the spec has clients look it up either at the host root or under
    the resource's own path, and which one a given client tries is not something we get to choose.
    The resource is `/mcp/`, so RFC 9728's path insertion yields the trailing-slash form; it is
    served directly because some clients do not follow a redirect during discovery.
    """
    return JSONResponse(mcp_oauth.protected_resource_metadata(),
                        headers={"Cache-Control": "public, max-age=3600"})


@app.get("/.well-known/oauth-authorization-server", include_in_schema=False)
async def oauth_authorization_server():
    """How to get a token: the authorize and token endpoints, S256, and that we accept both dynamic
    registration and a client-id metadata document."""
    return JSONResponse(mcp_oauth.authorization_server_metadata(),
                        headers={"Cache-Control": "public, max-age=3600"})


@app.get("/.well-known/openai-apps-challenge", include_in_schema=False)
async def openai_apps_challenge():
    """Domain-verification token for the OpenAI plugin directory.

    The portal issues a token and fetches it here to confirm we control the host serving the MCP
    endpoint. It must return THAT token as plain text and nothing else — the documentation is
    explicit that JSON, a list, or several tokens all fail. 404 when unset, which is correct for
    every deployment that is not ours: an empty file would read as a verification that never
    completes.
    """
    token = (get_settings().openai_apps_challenge or "").strip()
    if not token:
        raise HTTPException(status_code=404, detail="not configured")
    return PlainTextResponse(token, headers={"Cache-Control": "no-store"})


app = APIRouter()
grants_router = app


class GrantTeamIn(BaseModel):
    team: str = ""          # the slug (or numeric id) of a team the signed-in user belongs to


@app.get("/oauth/grants", include_in_schema=False)
async def oauth_grants(user: User = Depends(require_person)) -> list[dict]:
    """The MCP connections this account has granted, and which team each one spends from.

    The team on a grant was chosen once, on a consent screen, and after that it was invisible from
    every side: the client reports a slug, the CLI lists the teams of whichever identity is logged
    in THERE, and the two need not be the same account at all. Somebody spent from a team they could
    not see listed anywhere and had no way to recognise as wrong.
    """
    return await auth_use_cases.list_oauth_grants(user.id)


@app.post("/oauth/grants/{family_id}/team", include_in_schema=False)
async def oauth_grant_set_team(family_id: str, body: GrantTeamIn,
                               user: User = Depends(require_person)) -> dict:
    """Re-point a live grant at another of the user's teams — without re-doing the OAuth dance.

    The team is stored on the refresh family rather than only inside the issued access token, so
    moving it is a row update and the next refresh picks it up. Re-consenting works too, but it
    means disconnecting a working connector in whatever client holds it, and "the only way to fix
    which balance this spends is to tear the connection down" is not an answer for the person who
    just found out they were spending from the wrong one.

    Only the GRANT'S OWN user may move it, and only to a team THEY are a member of — a grant must
    never become a way to reach a team the consent screen would not have offered.
    """
    try:
        return await auth_use_cases.move_oauth_grant(
            user_id=user.id, family_id=family_id, team=body.team,
        )
    except auth_use_cases.OAuthGrantError as exc:
        raise HTTPException(status_code=404, detail=exc.detail) from exc


@app.get("/vendor-console/me", include_in_schema=False)
async def vendor_console_me(authorization: str = Header(default="")) -> JSONResponse:
    """Who signed in to the vendor console, and their teams. Only a vendor console token works
    here, and it works nowhere else."""
    bearer = authorization[7:].strip() if authorization[:7].lower() == "bearer " else ""
    identity = await auth_use_cases.vendor_console_identity(bearer)
    if identity is None:
        raise HTTPException(status_code=401, detail="invalid or expired access token",
                            headers={"WWW-Authenticate": 'Bearer error="invalid_token"'})
    return JSONResponse(identity, headers={"Cache-Control": "no-store"})


app = APIRouter()
token_router = app


@app.get("/auth/cli-token")
async def auth_cli_token(
    response: Response,
    request: Request,
    user: User = Depends(require_person),
    x_treg_org: str = Header(default=""),
) -> dict:
    """Mint a CLI token from a session, live Default key or legacy org-less identity. Identity
    tokens are signed (`sess.make_identity`); minting the current generation invalidates nothing — it lets
    the dashboard embed a working token in copy-paste snippets + a 'copy token' button, so a human
    doesn't have to hunt for it in `~/.treg/config.json`.

    When the caller names a team (the dashboard sends `X-Treg-Org` for the active org, and only after
    confirming membership), the org slug is BAKED into the token. That is what makes the dashboard's
    "your API key" work as a bare bearer where no `X-Treg-Org` header can travel — pasted into an MCP
    server's Authorization it resolves to that team, no header, no per-org agent token to manage. A
    caller who sends no team receives a seven-day bootstrap credential for onboarding only. It
    cannot access team resources or use itself to mint a Default key. The response also identifies
    the selected Default control and its active/disabled state so Getting Started never reveals a
    disabled token."""
    try:
        result = await auth_use_cases.issue_cli_token(
            user_id=user.id, email=user.email, token_version=user.token_version,
            org_ref=x_treg_org,
            sso_org_id=getattr(request.state, "sso_org_id", None),
        )
    except auth_use_cases.IdentityLookupError as exc:
        raise HTTPException(403, str(exc), headers={"Cache-Control": "no-store"}) from exc
    if result["default_key_state"] == "disabled" and _client(request) == "cli":
        response.status_code = 409
        result["detail"] = (
            f"The Default key for {result['org']} is disabled. "
            f"A team admin can enable it at {get_settings().public_url.rstrip('/')}/app#orgs/keys"
        )
    return result


@app.post("/auth/revoke-tokens")
async def auth_revoke_tokens(
    request: Request,
    user: User = Depends(require_person),
) -> JSONResponse:
    """Invalidate this user's signed identity tokens and browser sessions.

    A browser session, live Default key or legacy org-less identity can request this change.
    The caller receives a fresh session and bootstrap token with the same SSO scope.
    Hash-backed team keys have their own lifecycle."""
    try:
        revoked = await auth_use_cases.revoke_identity_tokens(
            user.id, expected_tv=user.token_version, sso_org_id=getattr(request.state, "sso_org_id", None))
    except auth_use_cases.IdentityLookupError as exc:
        raise HTTPException(status_code=401, detail="not signed in") from exc
    resp = JSONResponse({"token": revoked.token, "email": revoked.email, "revoked": True})
    resp.headers["Cache-Control"] = "no-store"
    resp.set_cookie(sess.COOKIE, revoked.session_cookie, httponly=True,
                    samesite="lax", secure=_is_https(request), max_age=sess.TTL_SECONDS)
    return resp
