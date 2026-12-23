"""How much of a worker's event-loop CPU each kind of request uses. Off unless `request_cpu_log`.

A worker's requests share one thread, so a process CPU figure cannot say which of them is dear. Every
task on the loop is wrapped so that each of its steps reads the thread's CPU clock before and after,
and the step is charged to the kind of request the task was started for: a task inherits the context
it was created in, so work a request leaves running behind its answer is charged to it too.

Once a minute each worker writes one `request_cpu` line. Its kinds are route templates and MCP method
and tool names, never a path, a query or an identity.
See docs/context/architecture/org-traffic.md for how to read it.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Coroutine
from contextlib import asynccontextmanager
from contextvars import ContextVar
from time import process_time_ns, thread_time_ns

from ..call_surface import split_call_path
from .structured_logging import get_logger

WINDOW_S = 60
KINDS_LOGGED = 40
BACKGROUND = "background"
OTHER = "other"
log = get_logger("treg.request_cpu")


class _Request:
    """One request's kind, and what it has used in the current window."""
    __slots__ = ("kind", "used_ns", "window", "ended")

    def __init__(self, kind: str) -> None:
        self.kind, self.used_ns, self.window, self.ended = kind, 0, 0, None


_request: ContextVar[_Request | None] = ContextVar("request_cpu", default=None)


class _Step(Coroutine):
    """A task's coroutine, timed one step at a time. It answers every other question (`cr_frame`,
    `cr_await`, its name) as the coroutine itself, for what inspects tasks."""
    __slots__ = ("_coro", "_meter")

    def __init__(self, coro, meter: Meter) -> None:
        self._coro, self._meter = coro, meter

    def send(self, value):
        started = thread_time_ns()
        try:
            return self._coro.send(value)
        finally:
            self._meter.charge(thread_time_ns() - started)

    def throw(self, *exc):
        started = thread_time_ns()
        try:
            return self._coro.throw(*exc)
        finally:
            self._meter.charge(thread_time_ns() - started)

    def close(self):
        return self._coro.close()

    def __await__(self):
        return self._coro.__await__()

    def __getattr__(self, name):
        return getattr(self._coro, name)

    def __repr__(self) -> str:
        return repr(self._coro)


class Meter:
    def __init__(self) -> None:
        self.kinds: dict[str, list[int]] = {}   # kind -> [requests ended, CPU ns]
        self.window = 0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._timer: asyncio.TimerHandle | None = None
        self._factory = self._own_factory = None
        self._thread_ns = self._process_ns = 0

    def start(self) -> Meter:
        self._loop = asyncio.get_running_loop()
        self._factory = self._loop.get_task_factory()
        self._own_factory = self._task
        self._loop.set_task_factory(self._own_factory)
        self._thread_ns, self._process_ns = thread_time_ns(), process_time_ns()
        self._timer = self._loop.call_later(WINDOW_S, self._tick)
        return self

    def stop(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self._loop is not None and self._loop.get_task_factory() is self._own_factory:
            self._loop.set_task_factory(self._factory)

    def _task(self, loop, coro, **kwargs):
        if asyncio.iscoroutine(coro):
            coro = _Step(coro, self)
        if self._factory is not None:
            return self._factory(loop, coro, **kwargs)
        return asyncio.Task(coro, loop=loop, **kwargs)

    def _row(self, kind: str) -> list[int]:
        return self.kinds.setdefault(kind, [0, 0])

    def charge(self, ns: int) -> None:
        # Read after the step, not when the task began: a request is known only once its first
        # step has reached the middleware.
        request = _request.get()
        # A task still running a whole window after its request ended is a worker the request
        # happened to start, not the request's own work.
        if request is None or (request.ended is not None and self.window - request.ended > 1):
            self._row(BACKGROUND)[1] += ns
            return
        if request.window != self.window:
            request.window, request.used_ns = self.window, 0
        request.used_ns += ns
        self._row(request.kind)[1] += ns

    def begin(self, kind: str) -> _Request | None:
        """The request that starts here; None inside another one (MCP asks the app in process)."""
        current = _request.get()
        if current is not None and current.ended is None:
            return None
        request = _Request(kind)
        request.window = self.window
        _request.set(request)   # never reset: the task's last step is still this request's
        return request

    def rename(self, request: _Request, kind: str) -> None:
        if kind == request.kind:
            return
        if request.window == self.window and request.used_ns:
            self._row(request.kind)[1] -= request.used_ns
            self._row(kind)[1] += request.used_ns
        request.kind = kind

    def end(self, request: _Request) -> None:
        request.ended = self.window
        self._row(request.kind)[0] += 1

    def snapshot(self) -> dict:
        """This window's figures, and the start of the next. Runs on the loop, between steps."""
        thread_ns, process_ns = thread_time_ns(), process_time_ns()
        rows = sorted(((kind, n, ns) for kind, (n, ns) in self.kinds.items() if n or ns),
                      key=lambda row: (-row[2], row[0]))
        loop_ns = thread_ns - self._thread_ns
        out = {"window_s": WINDOW_S, "loop_ms": _ms(loop_ns),
               "process_ms": _ms(process_ns - self._process_ns),
               "outside_tasks_ms": _ms(loop_ns - sum(ns for _, _, ns in rows)),
               "kinds": {kind: [n, _ms(ns)] for kind, n, ns in rows[:KINDS_LOGGED]}}
        if rest := rows[KINDS_LOGGED:]:
            out["rest"] = [sum(n for _, n, _ in rest), _ms(sum(ns for _, _, ns in rest))]
        self._thread_ns, self._process_ns = thread_ns, process_ns
        self.kinds, self.window = {}, self.window + 1
        return out

    def _tick(self) -> None:
        self._timer = self._loop.call_later(WINDOW_S, self._tick)
        try:
            log.info("request_cpu %s", json.dumps({"worker_pid": os.getpid(), **self.snapshot()},
                                                  separators=(",", ":")))
        except Exception:  # noqa: BLE001 - telemetry must never fail the service
            pass


def _ms(ns: int) -> float:
    return round(ns / 1e6, 1)


_meter: Meter | None = None


@asynccontextmanager
async def metering(on: bool):
    """Meter the running loop for the length of the block, when `on`."""
    global _meter
    if not on:
        yield None
        return
    before, _meter = _meter, Meter().start()
    meter = _meter
    try:
        yield meter
    finally:
        meter.stop()
        _meter = before


def name(kind: str) -> None:
    """Name the running request more closely than its route can. `kind` must come from a fixed set."""
    request = _request.get()
    if _meter is not None and request is not None and request.ended is None:
        _meter.rename(request, kind)


def _first_kind(path: str) -> str:
    if (call := split_call_path(path)) is not None:
        return f"{call[0]} routed" if call[1].startswith("treg.") else call[0]
    return "mcp" if path == "/mcp" or path.startswith("/mcp/") else OTHER


class RequestCpuMiddleware:
    """Gives every request its kind. Passes straight through while the meter is off."""
    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        meter = _meter
        if meter is None or scope["type"] != "http":
            return await self.app(scope, receive, send)
        request = meter.begin(_first_kind(scope.get("path", "")))
        if request is None:
            return await self.app(scope, receive, send)
        try:
            return await self.app(scope, receive, send)
        finally:
            # A 405 keeps the route it missed, so the method is the caller's own word until the
            # route is seen to serve it.
            route = scope.get("route")
            if request.kind == OTHER and scope["method"] in (getattr(route, "methods", None) or ()):
                meter.rename(request, f"{scope['method']} {route.path}")
            meter.end(request)
