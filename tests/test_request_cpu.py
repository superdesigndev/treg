"""The event loop's CPU is charged to the kind of request that used it, wherever its work runs."""
from __future__ import annotations

import asyncio
from time import thread_time

import pytest

from tests.test_mcp import _rpc
from treg.infra import request_cpu
from treg.infra.request_cpu import BACKGROUND, RequestCpuMiddleware


def _burn(ms: float) -> None:
    until = thread_time() + ms / 1000
    while thread_time() < until:
        pass


async def _ask(app, path: str) -> None:
    async def nothing(*_):
        return None
    await asyncio.create_task(RequestCpuMiddleware(app)(
        {"type": "http", "method": "GET", "path": path}, nothing, nothing))


async def _a_request_burns_everywhere() -> dict:
    left_behind = []

    async def behind():
        await asyncio.sleep(0)
        _burn(20)

    async def child():
        _burn(20)

    async def app(scope, receive, send):
        _burn(20)
        await asyncio.gather(child(), child())
        left_behind.append(asyncio.create_task(behind()))

    async def cheap(scope, receive, send):
        _burn(5)

    async with request_cpu.metering(True) as meter:
        await _ask(app, "/call/exa.web.search")
        await _ask(cheap, "/call/treg.web.search")
        await asyncio.gather(*left_behind)
        return meter.snapshot()


def _check(seen: dict) -> None:
    requests, ms = seen["kinds"]["call"]
    assert requests == 1 and ms >= 80
    requests, ms = seen["kinds"]["call routed"]
    assert requests == 1 and 5 <= ms < 60
    assert seen["loop_ms"] >= 85


async def test_a_requests_children_and_what_it_leaves_behind_are_its_own():
    _check(await _a_request_burns_everywhere())


def test_the_loop_production_runs_is_metered_too():
    uvloop = pytest.importorskip("uvloop")
    with asyncio.Runner(loop_factory=uvloop.new_event_loop) as runner:
        _check(runner.run(_a_request_burns_everywhere()))


async def test_a_worker_a_request_started_becomes_background():
    go, workers = asyncio.Event(), []

    async def worker():
        await go.wait()
        _burn(20)

    async def app(scope, receive, send):
        workers.append(asyncio.create_task(worker()))

    async with request_cpu.metering(True) as meter:
        await _ask(app, "/call/exa.web.search")
        meter.snapshot()
        meter.snapshot()
        go.set()
        await asyncio.gather(*workers)
        seen = meter.snapshot()
    assert "call" not in seen["kinds"] and seen["kinds"][BACKGROUND][1] >= 20


async def test_a_task_behaves_as_it_does_unmetered():
    async def fails():
        await asyncio.sleep(0)
        raise KeyError("x")

    async def waits():
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            return "cleaned up"

    async with request_cpu.metering(True):
        with pytest.raises(KeyError):
            await asyncio.create_task(fails())
        task = asyncio.create_task(waits(), name="mine")
        await asyncio.sleep(0)
        assert task.get_name() == "mine" and task.get_coro().__name__ == "waits"
        assert task.get_coro().cr_frame is not None and "waits" in repr(task)
        task.cancel()
        assert await task == "cleaned up"
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.01):
                await asyncio.create_task(asyncio.sleep(60))
    assert asyncio.get_running_loop().get_task_factory() is None


async def test_the_app_names_routes_and_mcp_tools_and_never_what_was_asked(clients):
    token = clients.headers["X-Treg-Token"]
    async with request_cpu.metering(True) as meter:
        assert (await clients.get("/catalog/search", params={"q": "secret words"})).status_code == 200
        await clients.get("/catalog/endpoints/exa.web.search")
        await clients.get("/no-such-page")
        assert (await clients.request("SECRET", "/catalog/search")).status_code == 405
        from treg import mcp
        async with mcp.mcp_lifespan():
            await _rpc(clients, "tools/list", token=token)
            await _rpc(clients, "tools/call", {"name": "catalog_get", "arguments": {
                "endpoint_id": "exa.web.search"}}, token=token)
            await _rpc(clients, "tools/call", {"name": "secret_tool", "arguments": {}}, token=token)
        kinds = meter.snapshot()["kinds"]
    assert {"GET /catalog/search", "mcp tools/list", "mcp catalog_get", "mcp tools/call"} <= set(kinds)
    assert all(kinds[kind][0] == 1 for kind in ("GET /catalog/search", "mcp catalog_get"))
    assert not [kind for kind in kinds if "secret" in kind.lower() or "no-such" in kind or "exa." in kind]


async def test_off_leaves_the_loop_alone():
    async with request_cpu.metering(False) as meter:
        assert meter is None and asyncio.get_running_loop().get_task_factory() is None
        await _ask(lambda *_: asyncio.sleep(0), "/call/exa.web.search")
