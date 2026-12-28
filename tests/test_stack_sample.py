"""One worker's stacks, sampled for a bounded time: names only, and the server never notices."""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import subprocess
import sys
import textwrap
import threading
import time
from datetime import datetime, timezone

import pytest

from treg.config import get_settings
from treg.infra import kv, stack_sample
from treg.infra.stack_sample import Sampler

NAME = re.compile(r"[A-Za-z0-9_.<>/:?-]+")
PARTS = {"started", "head", "packages", "threads_ms", "own", "inclusive", "paths", "stopped", "not_started"}


@pytest.fixture
def out(tmp_path):
    path = tmp_path / "lines"
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_APPEND)

    def lines() -> list[dict]:
        text = path.read_text()
        assert all(len(line) < 4096 for line in text.splitlines())
        return [json.loads(line.removeprefix("stack_sample ")) for line in text.splitlines()]

    yield fd, lines
    os.close(fd)


@pytest.fixture(autouse=True)
def signal_state():
    before = signal.getsignal(signal.SIGPROF)
    yield
    assert signal.getitimer(signal.ITIMER_PROF) == (0.0, 0.0)
    assert signal.getsignal(signal.SIGPROF) == before
    assert stack_sample._active is None


@pytest.fixture
def fleet(monkeypatch):
    store = kv.LocalStore()
    monkeypatch.setattr(kv, "configured", lambda: True)
    monkeypatch.setattr(kv, "store", lambda: store)
    return store


def _burn(seconds: float, secret: str = "") -> str:
    held = secret + "-held"
    until = time.thread_time() + seconds
    while time.thread_time() < until:
        sum(i * i for i in range(200))
    return held


def _sampled(fd: int, work, **options) -> Sampler:
    sampler = Sampler(hz=100, out_fd=fd, **options)
    assert sampler.start() is None
    try:
        work()
    finally:
        sampler.finish("test")
        sampler.join(5)
    return sampler


def _share(lines: list[dict], part: str, function: str) -> float:
    return sum(share for line in lines if line["part"] == part
               for name, share in line["rows"] if f":{function}:" in name)


def _now(offset_s: float = 0) -> str:
    return datetime.fromtimestamp(time.time() + offset_s, timezone.utc).isoformat()


def _python(code: str, **env) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-c", textwrap.dedent(code)], capture_output=True, text=True,
                          timeout=120, env={**os.environ, **env})


def test_off_by_default_the_lifespan_installs_and_imports_nothing(tmp_path):
    done = _python("""
        import asyncio, signal, sys, threading
        from treg import maintenance
        from treg.bootstrap import create_app
        async def main():
            await maintenance.upgrade()
            app = create_app("dataplane")
            async with app.router.lifespan_context(app):
                await asyncio.sleep(0.05)
                assert "treg.infra.stack_sample" not in sys.modules
                assert signal.getsignal(signal.SIGPROF) is signal.SIG_DFL
                assert signal.getitimer(signal.ITIMER_PROF) == (0.0, 0.0)
                assert "treg-stack-sample" not in {t.name for t in threading.enumerate()}
        asyncio.run(main())
        print("served")
    """, TREG_DB_URL=f"sqlite+aiosqlite:///{tmp_path}/off.db", TREG_STACK_SAMPLE_AT="")
    assert "served" in done.stdout, done.stderr[-2000:]


async def test_the_lifespan_samples_when_asked_and_leaves_no_trace(monkeypatch, fleet):
    from treg import mcp
    from treg.bootstrap import create_app
    from treg.infra.db import reset_db

    await reset_db()
    monkeypatch.setattr(mcp, "mcp_app", mcp.build_mcp_app())
    monkeypatch.setattr(get_settings(), "stack_sample_at", _now(-1))
    app = create_app("dataplane")
    async with app.router.lifespan_context(app):
        async with asyncio.timeout(5):
            while stack_sample._active is None:
                await asyncio.sleep(0.01)
        assert signal.getitimer(signal.ITIMER_PROF)[1] > 0
    assert "treg-stack-sample" not in {t.name for t in threading.enumerate()}


def test_the_code_that_uses_the_cpu_is_named_and_values_never_are(out):
    fd, lines = out
    secret = "sk-SECRET-customer@example.com"
    names: dict = {}
    exec(compile("def customer_name(burn, s):\n    burn(0.2, s)", "https://example.com/customer", "exec"), names)

    def work():
        _burn(0.5, secret)
        names["customer_name"](_burn, secret)

    _sampled(fd, work)
    seen = lines()
    assert _share(seen, "inclusive", "_burn") > 80
    assert {line["part"] for line in seen} <= PARTS
    text = json.dumps(seen)
    assert "SECRET" not in text and "customer" not in text and "example.com" not in text
    assert "generated" in text
    for line in seen:
        for name, _ in line.get("rows", []):
            assert all(NAME.fullmatch(n) for n in (name if isinstance(name, list) else [name]))


async def test_work_in_a_greenlet_stays_under_its_caller(out):
    from sqlalchemy.util import greenlet_spawn
    fd, lines = out

    async def the_request():
        await greenlet_spawn(_burn, 0.4)

    sampler = Sampler(hz=100, out_fd=fd)
    assert sampler.start() is None
    await the_request()
    sampler.finish("test")
    sampler.join(5)
    assert _share(lines(), "inclusive",
                  "test_work_in_a_greenlet_stays_under_its_caller.<locals>.the_request") > 80


def test_an_error_while_sampling_does_not_reach_the_running_code(out):
    fd, lines = out
    sampler = Sampler(hz=100, out_fd=fd)
    assert sampler.start() is None

    def broken():
        raise RuntimeError("sampling failed")

    sampler._getcurrent = broken
    assert _burn(0.3, "answer") == "answer-held"
    sampler.finish("test")
    sampler.join(5)
    assert sampler.errors > 0
    assert lines()[-1]["part"] == "stopped" and lines()[-1]["errors"] == sampler.errors


def test_a_failed_first_thread_reading_does_not_end_the_reports(monkeypatch, out):
    readings = iter([ValueError("odd /proc line")])

    def threads_ms():
        for error in readings:
            raise error
        return {}

    monkeypatch.setattr(stack_sample, "_threads_ms", threads_ms)
    sampler = _sampled(out[0], lambda: _burn(0.3))
    assert sampler.errors == 1
    assert _share(out[1](), "inclusive", "_burn") > 80


def test_the_queue_is_bounded(monkeypatch, out):
    monkeypatch.setattr(stack_sample, "_QUEUE", 3)
    monkeypatch.setattr(stack_sample, "_TICK_S", 60)
    sampler = _sampled(out[0], lambda: _burn(0.3))
    assert sampler.lost > 0
    assert next(line for line in out[1]() if line["part"] == "head")["samples"] == 3


def test_a_report_has_a_bounded_number_of_lines(out):
    fd, lines = out
    sampler = Sampler(out_fd=fd)
    sampler._started = time.monotonic()
    sampler._new_window()
    codes = [compile("0", f"/src/{'d' * 150}/{i}.py", "exec") for i in range(3000)]
    for i in range(0, 3000, 100):
        sampler._queue.append((1000, codes[i:i + 100]))
    sampler._queue.extend((1000, [code]) for code in codes)
    sampler._drain()
    sampler._report()
    assert 10 < len(lines()) <= stack_sample._REPORT_LINES


@pytest.mark.parametrize("why,options", [("time", {"run_s": 0.3}),
                                         ("cost", {"cost_limit": 0.0, "cost_after_s": 0.1})])
def test_it_stops_at_each_limit_even_while_the_loop_is_held(monkeypatch, out, why, options):
    monkeypatch.setattr(stack_sample, "_TICK_S", 0.05)
    fd, lines = out
    sampler = Sampler(hz=100, out_fd=fd, **options)
    assert sampler.start() is None
    try:
        _burn(1.0)   # never gives the loop back
        assert signal.getitimer(signal.ITIMER_PROF) == (0.0, 0.0)
        assert sampler.why == why
    finally:
        sampler.finish("test")
    sampler.join(5)
    assert lines()[-1]["part"] == "stopped" and lines()[-1]["why"] == why


async def test_a_run_ends_by_itself_while_the_loop_keeps_serving(monkeypatch, fleet, out):
    monkeypatch.setattr(stack_sample, "_TICK_S", 0.05)
    fd, lines = out
    running = asyncio.create_task(stack_sample.run(_now(), 1, 100, out_fd=fd))
    while stack_sample._active is None:
        await asyncio.sleep(0)
    started, turns = time.monotonic(), 0
    while stack_sample._active is not None:   # the busy loop must end it: its own thread hardly runs
        _burn(0.002)
        turns += 1
        await asyncio.sleep(0)
    assert turns > 20 and time.monotonic() - started < 5
    await running
    seen = lines()
    assert seen[0]["part"] == "started" and seen[-1]["why"] == "time"


async def test_one_worker_of_the_fleet_samples_and_one_run_at_a_time(fleet, out):
    fd, lines = out
    first = asyncio.create_task(stack_sample.run(_now(-1), 60, 50, out_fd=fd))
    async with asyncio.timeout(5):
        while stack_sample._active is None:
            await asyncio.sleep(0.01)
    async with asyncio.timeout(5):
        await stack_sample.run(_now(-1), 60, 50, out_fd=fd)      # another worker of the same run
        await stack_sample.run(_now(-30), 3600, 50, out_fd=fd)   # a run with another start time
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        await stack_sample.run(_now(-1), 60, 50, out_fd=fd)      # nobody takes over
    assert [line["part"] for line in lines()].count("started") == 1
    assert [line["why"] for line in lines() if line["part"] == "not_started"] == ["already_claimed"] * 3


async def test_web_and_sponsored_workers_claim_independently(monkeypatch, fleet, out):
    fd, lines = out
    monkeypatch.setattr(Sampler, "limit_reached", lambda self: "time")
    at = _now(-1)
    for _ in range(2):
        await stack_sample.run(at, 60, 50, out_fd=fd)
        await stack_sample.run(at, 60, 50, out_fd=fd, scope="sponsored")
    assert [line["part"] for line in lines()].count("started") == 2
    assert [line["why"] for line in lines() if line["part"] == "not_started"] == ["already_claimed"] * 2
    assert await fleet.use("treg:stack-sample:v1", 60) == 3
    assert await fleet.use("treg:stack-sample:v1:sponsored", 60) == 3


def test_a_second_sampler_in_one_process_is_refused(out):
    first = Sampler(out_fd=out[0])
    assert first.start() is None
    try:
        assert Sampler(out_fd=out[0]).start() == "in_use"
        assert signal.getsignal(signal.SIGPROF) == first._on_signal
    finally:
        first.finish("test")
        first.join(5)


async def test_no_store_no_answer_or_a_bad_time_starts_nothing(monkeypatch, out):
    fd, lines = out

    class Down(kv.LocalStore):
        async def use(self, key, ttl_s):
            return None

    monkeypatch.setattr(kv, "configured", lambda: False)
    await stack_sample.run(_now(-1), 60, 50, out_fd=fd)
    monkeypatch.setattr(kv, "configured", lambda: True)
    monkeypatch.setattr(kv, "store", Down)
    await stack_sample.run(_now(-1), 60, 50, out_fd=fd)
    await stack_sample.run("tomorrow", 60, 50, out_fd=fd)
    await stack_sample.run(_now(-90), 60, 50, out_fd=fd)     # over: nothing to say
    assert [line["why"] for line in lines()] == ["no_store", "store_unavailable", "bad_time"]


def test_limits_cannot_be_raised_by_a_setting():
    sampler = Sampler(hz=5000, run_s=86_400)
    assert (sampler.hz, sampler.run_s) == (stack_sample.MAX_HZ, 3600)


def test_outside_the_main_thread_it_stays_off():
    answers = []
    thread = threading.Thread(target=lambda: answers.append(Sampler().start()))
    thread.start()
    thread.join()
    assert answers == ["unsupported"]


def test_children_do_not_inherit_the_timer_and_stopping_under_load_never_ends_the_process():
    done = _python("""
        import os, signal, subprocess, sys, time
        from treg.infra.stack_sample import Sampler
        def burn(s):
            until = time.process_time() + s
            while time.process_time() < until: pass
        fd = os.open(os.devnull, os.O_WRONLY)
        for _ in range(300):                       # default action before and after: a late signal kills
            s = Sampler(hz=100, out_fd=fd)
            assert s.start() is None
            signal.setitimer(signal.ITIMER_PROF, 0.0005, 0.0005)
            burn(0.002)
            s.finish("test")
            s.join(5)
            assert signal.getsignal(signal.SIGPROF) is signal.SIG_DFL
        burn(0.1)
        s = Sampler(hz=100, out_fd=fd)
        assert s.start() is None
        pid = os.fork()
        if pid == 0:
            ok = signal.getitimer(signal.ITIMER_PROF) == (0.0, 0.0)
            burn(0.1)
            os._exit(0 if ok else 1)
        assert os.waitpid(pid, 0)[1] == 0
        child = ("import signal, time; assert signal.getitimer(signal.ITIMER_PROF) == (0.0, 0.0);"
                 "assert signal.getsignal(signal.SIGPROF) is signal.SIG_DFL;"
                 "until = time.process_time() + 0.1\\nwhile time.process_time() < until: pass")
        for options in ({}, {"preexec_fn": lambda: None, "start_new_session": True}):
            assert subprocess.run([sys.executable, "-c", child], **options).returncode == 0
        s.finish("test")
        s.join(5)
        print("alive")
    """)
    assert done.stdout.strip() == "alive", (done.returncode, done.stderr[-2000:])
