"""The refusal rows `/call/` really stores are the ones `lifecycle balance-refused` reads: a low balance
counts, a caller's own cost ceiling does not, on a direct and on a routed call."""

from datetime import timedelta

import pytest
from sqlalchemy import update

from test_lifecycle_email import _now
from test_marketplace_call import platform_on  # noqa: F401
from test_routing import ROUTED, _relay_by_provider, enrichment_on  # noqa: F401

from treg import audit
from treg.application import lifecycle_email as lc
from treg.application.call import service as call_service
from treg.domain import money
from treg.infra.db import session_maker
from treg.models import Org


@pytest.mark.parametrize("road", ["direct", "routed"])
@pytest.mark.parametrize(("empty", "refused"), [(True, 1), (False, 0)])
async def test_the_job_tells_a_low_balance_from_a_cost_ceiling(clients, enrichment_on, monkeypatch,
                                                              road, empty, refused):
    monkeypatch.setattr(call_service, "relay", _relay_by_provider({}, []))
    org_id = (await clients.get("/orgs")).json()[0]["org_id"]
    async with session_maker() as db:
        await money.topup(db, org_id, 10_000_000, "pi_1")
        await db.commit()
        if empty:
            await db.execute(update(Org).where(Org.id == org_id).values(balance_micro=0))
            await db.commit()
    headers = {} if empty else {"X-Treg-Route-Max-Cost": "0.000001"}
    if road == "direct":
        r = await clients.get("/call/tomba.people.email.verify?email=patrick@stripe.com", headers=headers)
    else:
        r = await clients.post(f"/call/{ROUTED}", headers=headers,
                               json={"full_name": "Patrick Collison", "domain": "stripe.com"})
    want = "insufficient_balance" if empty else "route_max_cost"
    assert (r.status_code, r.json()["detail"]["error"]) == (402, want), r.text
    await audit.drain()
    async with session_maker() as db:
        await db.execute(update(Org).where(Org.id == org_id).values(balance_micro=0, stripe_default_pm="pm_1"))
        await db.commit()
    out = await lc.run_refused(now=_now() + timedelta(hours=2), dry_run=True)
    assert out["refused"] == refused
