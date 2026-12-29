import ssl
from unittest.mock import patch

import httpx

from treg import call_events
from treg.infra import clickhouse, embed, judge
from treg.infra.tls import cached_ssl_context


def test_cached_context_keeps_certificate_and_hostname_checks():
    context = cached_ssl_context()
    assert isinstance(context, ssl.SSLContext)
    assert context is cached_ssl_context()
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname


async def test_outbound_clients_share_the_context_and_reopen_for_each_flush(monkeypatch):
    monkeypatch.setattr(call_events, "counters", call_events.counters.copy())
    monkeypatch.setattr(call_events, "_healthy", True)
    response = httpx.Response(200, json={"rows": 0, "data": []})
    options = dict(api_key="k", model="model", url="/", timeout_s=1)
    with (patch.object(httpx.AsyncClient, "post", return_value=response),
          patch.object(httpx, "AsyncClient", wraps=httpx.AsyncClient) as client):
        await call_events._post([b"{}"], retry=False)
        await call_events._post([b"{}"], retry=False)
        await clickhouse.query("SELECT 1", {}, max_rows=1, timeout_s=1)
        await judge.ask({}, {}, **options)
        await embed.embed(["a"], **options)
    assert [call.kwargs.get("verify") for call in client.call_args_list] == [cached_ssl_context()] * 5
