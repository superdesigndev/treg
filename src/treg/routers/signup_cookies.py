"""HTTP referral cookie helpers used by signup entry points."""

from fastapi import Request, Response
from starlette.datastructures import MutableHeaders

from ..application import affiliates
from ..domain import referrals
from ..domain.identity.promotions import campaign_code
from ..infra import dub
from .auth_helpers import _is_https


REFERRAL_COOKIE = "treg_ref"
# A month. The gap between clicking a friend's link and actually creating a team is measured in days
# for the people this program is for — they read the landing, think about it, and come back. Shorter
# would silently drop the referrals that took the longest to convert, which are exactly the genuine
# ones; much longer would keep attributing a signup to a link somebody forgot they ever clicked.
REFERRAL_COOKIE_MAX_AGE = 30 * 24 * 3600


def _remember_referral(resp, request: Request, code: str) -> None:
    """Park a referral code from `/?ref=…` until the visitor creates their first team.

    Same shape as `_remember_oauth_return`: httponly (no script needs it), `samesite=lax` so it
    survives the click through to a GitHub/Google sign-in and back, and `secure` only when we are
    actually on HTTPS so local development still works.

    First code wins is NOT enforced here — the cookie is simply overwritten. Someone who clicks two
    different referral links before signing up gets attributed to the second, which is both the
    normal advertising convention (last touch) and the one that needs no extra state.
    """
    resp.set_cookie(REFERRAL_COOKIE, code, httponly=True, samesite="lax",
                    secure=_is_https(request), max_age=REFERRAL_COOKIE_MAX_AGE)


def _take_referral(request: Request) -> str:
    """The parked code, revalidated. "" when there is none or it is not a shape we ever mint.

    Validated on READ as well as on write, exactly like `_take_oauth_return`: a cookie is
    attacker-supplied, and this value reaches a database query. `normalize_code` is a strict
    allowlist, so anything odd becomes "" and the signup simply proceeds unreferred.
    """
    return referrals.normalize_code((request.cookies.get(REFERRAL_COOKIE) or "").strip('"'))


AFFILIATE_COOKIE = "treg_dub"
# Dub's own client script keeps the click for 90 days by default; the server-side cookie matches it.
AFFILIATE_COOKIE_MAX_AGE = 90 * 24 * 3600


def _remember_affiliate_click(resp, request: Request) -> bool:
    """Park Dub's `?dub_id=` click id until the visitor creates a team. Last click wins, as Dub's
    default attribution model does."""
    click_id = dub.valid_click_id(request.query_params.get("dub_id", ""))
    if click_id and affiliates.enabled():
        resp.set_cookie(AFFILIATE_COOKIE, click_id, httponly=True, samesite="lax",
                        secure=_is_https(request), max_age=AFFILIATE_COOKIE_MAX_AGE)
        return True
    return False


_CALLING_PREFIXES = ("/call/", "/table/", "/tasks/", "/agentpay/", "/mcp/",
                     "/.well-known/oauth-protected-resource/mcp")


def _is_calling_path(path: str) -> bool:
    return path == "/mcp" or path.startswith(_CALLING_PREFIXES)


def _is_page(message) -> bool:
    status = message["status"]
    if 300 <= status < 400:
        return True
    content_type = dict(message.get("headers") or []).get(b"content-type", b"")
    return status < 300 and content_type.startswith(b"text/html")


class AffiliateClickMiddleware:
    """Park the click on whatever page a partner's link opens: Dub lets a partner point a link at
    any path on the program's domain. Only an HTML page or a redirect carries the cookie, and never
    on a calling path, so an API answer and a relayed `/call/` answer are never changed."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (scope["type"] != "http" or scope["method"] not in ("GET", "HEAD")
                or b"dub_id=" not in scope.get("query_string", b"")
                or _is_calling_path(scope["path"])):
            return await self.app(scope, receive, send)
        parked = Response()
        if not _remember_affiliate_click(parked, Request(scope)):
            return await self.app(scope, receive, send)
        cookie = [value for name, value in parked.raw_headers if name == b"set-cookie"]

        async def send_with_cookie(message):
            if message["type"] == "http.response.start" and _is_page(message):
                headers = MutableHeaders(scope=message)
                for value in cookie:
                    headers.append("set-cookie", value.decode("latin-1"))
                headers["cache-control"] = "private, no-store"
            await send(message)

        return await self.app(scope, receive, send_with_cookie)


PARTNER_CODE_COOKIE = "treg_partner"


def _remember_partner_code(resp, request: Request, code: str) -> None:
    """Park the partner code `treg login --ref` carried into the browser sign-in, so the team made
    from that sign-in is attributed to the partner. Never the friend-referral cookie: a typed code
    is only ever a Dub partner's code."""
    code = dub.valid_partner_code(code)
    if code and affiliates.enabled():
        resp.set_cookie(PARTNER_CODE_COOKIE, code, httponly=True, samesite="lax",
                        secure=_is_https(request), max_age=AFFILIATE_COOKIE_MAX_AGE)


def _take_partner_code(request: Request) -> str:
    """The parked partner code, revalidated: a cookie is attacker-supplied."""
    return dub.valid_partner_code((request.cookies.get(PARTNER_CODE_COOKIE) or "").strip('"'))


def _forget_affiliate(resp) -> None:
    """Drop the parked click and partner code once a team is made: a partner earns on the person
    they brought, not on every team that browser makes in the next 90 days."""
    resp.delete_cookie(AFFILIATE_COOKIE)
    resp.delete_cookie(PARTNER_CODE_COOKIE)


def _client_country(request: Request) -> str:
    """Cloudflare's view of the caller's country, when the request came through it."""
    return request.headers.get("cf-ipcountry", "")


def _take_affiliate_click(request: Request) -> str:
    """The parked click id, revalidated: a cookie is attacker-supplied."""
    return dub.valid_click_id(request.cookies.get(AFFILIATE_COOKIE) or "")


PROMO_COOKIE = "treg_promo"


def _remember_promo(resp, request: Request, code: str) -> None:
    """Park a promo campaign code from `/?promo=…` until the visitor creates their first team, for as
    long as a referral (`REFERRAL_COOKIE_MAX_AGE`). Last link wins."""
    code = campaign_code(code)
    if code:
        resp.set_cookie(PROMO_COOKIE, code, httponly=True, samesite="lax",
                        secure=_is_https(request), max_age=REFERRAL_COOKIE_MAX_AGE)


def _take_promo(request: Request) -> str:
    """The parked promo code, revalidated: a cookie is attacker-supplied."""
    return campaign_code(request.cookies.get(PROMO_COOKIE))


def _forget_promo(resp) -> None:
    """Drop the parked promo code once a team is made, so a later account on the same browser does not
    take a spot without the link."""
    resp.delete_cookie(PROMO_COOKIE)
