"""TheirStack's plugins (catalog schema v2, section 5): the request shapes treg's key serves."""

from __future__ import annotations

from . import Request

_IDENTIFIERS = ("company_name", "company_domain", "company_linkedin_url")


def _body(request: Request) -> dict:
    return request.body if isinstance(request.body, dict) else {}


def unblurred(request: Request) -> dict | None:
    """Search on treg's key returns ordinary results: blurred company data is refused."""
    if _body(request).get("blur_company_data") is True:
        return {"message": "TheirStack shared-key search requires ordinary, unblurred results.",
                "parameter": "body.blur_company_data"}
    return None


def one_company(request: Request) -> dict | None:
    """A company lookup on treg's key names exactly one company by one singular identifier."""
    body = _body(request)
    if (sum(bool(body.get(name)) for name in _IDENTIFIERS) != 1
            or body.get("company_name_or") or body.get("company_id")):
        return {"message": "TheirStack shared-key lookup requires exactly one singular company identifier.",
                "parameter": "body"}
    return None
