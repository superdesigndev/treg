"""A sponsored call: one the deployment or a sponsor pays for, admitted and finished by the policy
extension's sponsor points (`policy.on_sponsor`), on treg's own key, with no money moved and nothing
recorded but its call event (docs/context/architecture/policy-extensions.md, "Sponsored calls")."""
from __future__ import annotations

from ... import policy
from ...domain.governance import access as access_policy
from ...infra.db import session_maker
from .admission import _read_team_facts
from .resolve import END_USER_HEADER, MarketplaceCall, _catalog_endpoint_for
from .types import AuthorizationFailed, CallContext, CallerSnapshot, ResolutionFailed, SponsoredCall

_WITHOUT_FREE = "Call it without :free to pay its normal price."


async def read_sponsored_call(caller: CallerSnapshot) -> SponsoredCall:
    """The caller's `SponsoredCall`, read now: the entry point that serves sponsored calls keeps it
    with the caller for up to a minute."""
    async with session_maker() as db:
        facts = await _read_team_facts(db, caller.org_id)
        rules = await access_policy.caller_deny_rules(caller, db)
    return SponsoredCall(owner_email=facts.owner_email, org_has_paid=facts.has_paid, deny_rules=rules)


def sponsored_endpoint(rest: str, caller: CallerSnapshot, *, tags: bool, end_user: bool) -> dict:
    """The catalog row a sponsored call names, or the 400 that says why there is none to pay for."""
    ep = _catalog_endpoint_for(rest)
    registry = policy.registry
    if not registry.offers_sponsored_calls:
        raise ResolutionFailed("sponsored_not_offered", status_code=400, detail={
            "error": "sponsored_not_offered", "message": policy.SPONSOR_NOT_OFFERED.message})
    if ep is None or not registry.is_sponsored_endpoint(ep["id"]):
        raise ResolutionFailed("sponsored_not_offered", status_code=400, detail={
            "error": "sponsored_not_offered", "endpoint_id": rest,
            "message": f"{rest} is not a sponsored endpoint on this deployment. {_WITHOUT_FREE}"})
    if caller.org.public_demo:
        why = "The public demo team cannot make sponsored calls: sign up for a team of your own."
    elif end_user:
        why = f"A sponsored call cannot act for an end user: send it without {END_USER_HEADER}."
    elif tags:
        why = "A sponsored call cannot carry tags: send it without X-Treg-Meta, from a key with no pinned tags."
    else:
        return ep
    raise ResolutionFailed("sponsored_unsupported", status_code=400, detail={
        "error": "sponsored_unsupported", "endpoint_id": ep["id"], "message": f"{why} {_WITHOUT_FREE}"})


async def admit(context: CallContext, mk: MarketplaceCall) -> None:
    """Ask the extension; keep its grant on `context` for `finish`, or raise its refusal."""
    call = context.input
    caller, facts = call.caller, call.sponsored
    ask = policy.CallAdmissionContext(
        org_id=caller.org_id,
        user_id=caller.user.id,
        caller_email=caller.user.email,
        owner_email=facts.owner_email,
        org_has_paid=facts.org_has_paid,
        org_created_at=caller.org.created_at,
        api_key_id=caller.api_key_id,
        endpoint_id=mk.endpoint_id,
        provider=mk.provider,
        platform=str((_catalog_endpoint_for(mk.endpoint_id) or {}).get("platform") or ""),
        funding="sponsored",
        estimate_micro=int(mk.estimate_micro or 0),
        client_ip=call.client_ip,
        client_asn=call.client_asn,
    )
    answer = await policy.registry.sponsor_admission(ask)
    if isinstance(answer, policy.SponsorGrant):
        context.sponsorship = (ask, answer)
        return
    kind = "sponsored_unavailable" if answer.status == 503 else "sponsored_refused"
    raise AuthorizationFailed(kind, status_code=answer.status, retry_after_s=answer.retry_after_s,
                              detail={"error": kind, "endpoint_id": mk.endpoint_id, "message": answer.message})


async def finish(context: CallContext) -> None:
    """Hand the grant back once: `SERVED` when the settle found a charge a paid call would have
    paid, else `FAILED`."""
    sponsorship, context.sponsorship = context.sponsorship, None
    if sponsorship is None:
        return
    mk = context.marketplace
    served = mk is not None and (mk.sponsored_charge_micro or 0) > 0
    await policy.registry.sponsor_finish(
        *sponsorship, policy.SponsorOutcome.SERVED if served else policy.SponsorOutcome.FAILED)
