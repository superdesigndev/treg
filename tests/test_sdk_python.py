"""The Python SDK (packages/sdk-python) against the real app: the end-user flow it wraps."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from httpx import AsyncClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "packages" / "sdk-python" / "src"))

from treg_sdk import AsyncTreg, TregError, parse_connect_return

from test_end_user_connections import GSC, _allow_hosts, clients, treg_google_app, used  # noqa: F401


async def test_the_sdk_connects_calls_lists_and_removes_an_end_user(
    clients: AsyncClient, treg_google_app, used,
):
    await _allow_hosts(clients, "app.example.com")
    treg = AsyncTreg("", base_url=str(clients.base_url), http_client=clients)

    link = await treg.end_users.connect("cust_42", GSC, return_url="https://app.example.com/done",
                                        label="Ana")
    assert link["end_user"] == "cust_42" and link["consent_url"]
    back = await clients.get(f"/oauth/callback?code=AUTHCODE&state={link['state']}")
    assert back.status_code == 303
    assert parse_connect_return(back.headers["location"]).status == "connected"

    r = await treg.for_end_user("cust_42").call(f"{GSC}.sites")
    assert r.status == 200 and r.call_id
    assert len(used) == 1

    with pytest.raises(TregError) as info:
        await treg.for_end_user("cust_43").call(f"{GSC}.sites")
    assert info.value.status == 404 and info.value.code == "end_user_not_connected"

    [row] = [e async for e in treg.end_users.iterate(q="cust")]
    assert (row["end_user"], row["label"], row["providers"]) == ("cust_42", "Ana", [GSC])
    assert [c["provider"] for c in (await treg.end_users.get("cust_42"))["connections"]] == [GSC]

    await treg.for_end_user("cust_42").set_limits(calls_per_day=5, daily_cap_micro=-1)
    kept = await treg.end_users.set_limits("cust_42", calls_per_day=None)
    assert kept["limits"] == {"daily_cap_micro": -1, "calls_per_day": None}

    assert (await treg.end_users.remove("cust_42"))["removed_connections"] == 1
    with pytest.raises(TregError) as info:
        await treg.end_users.get("cust_42")
    assert info.value.status == 404
