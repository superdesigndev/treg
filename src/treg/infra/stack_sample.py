"""Which code uses a web worker's event-loop CPU: one worker per service, one hour at most.

Loaded only when `stack_sample_at` is set. A timer on the process's CPU clock raises SIGPROF, and
Python runs the handler on the loop's thread between two steps of the running code. The handler only
copies the stack's code objects into a bounded queue. A daemon thread adds them up, writes the
`stack_sample` lines and enforces the time and cost limits, so a held loop cannot outlast them.

Lines carry code names, never a value; they go straight to the stderr descriptor, as in `loop_stall`.
See docs/context/architecture/composition.md for how to run it and read it.
"""

from __future__ import annotations

import asyncio
import collections
import json
import math
import os
import re
import signal
import sys
import threading
import time
from datetime import datetime, timezone

from . import kv

MAX_RUN_S = 3600
MAX_HZ = 100
COST_LIMIT = 0.02         # the sampler's own CPU, as a share of the time it has run
_COST_AFTER_S = 10.0
_CLAIM_KEY = "treg:stack-sample:v1"
_CLAIM_MARGIN_S = 60      # the claim outlives the run by more than the workers' clocks differ
_TICK_S = 1.0
_QUEUE = 1000
_DEPTH = 200
_CODES = 20_000
_PATHS = 5_000
_FUNCTIONS_LOGGED = 200
_PATHS_LOGGED = 20
_PATH_FRAMES = 24
_REPORT_LINES = 40
_LINE_BYTES = 4096        # a pipe write of at most PIPE_BUF bytes is not interleaved (POSIX)
_OTHER = 0                # the key of every code object past `_CODES`

_active: Sampler | None = None


def _label(code) -> tuple[str, str]:
    """(package, `module:function:line`). Code made at run time can carry data in its names, so it
    is only ever called `generated`."""
    file = code.co_filename
    if file.startswith("<frozen "):
        module, package = file[8:-1], "python"
    elif not file.endswith(".py"):
        return "generated", "generated"
    elif "/site-packages/" in file:
        module = file.rpartition("/site-packages/")[2][:-3]
        package = module.partition("/")[0]
    elif found := re.search(r"/lib/python3\.\d+/(.+)\.py$", file):
        module = found[1]
        package = "python/" + module.partition("/")[0]
    elif "/src/" in file:
        module = file.rpartition("/src/")[2][:-3]
        package = module.partition("/")[0]
    else:
        module = package = os.path.basename(file)[:-3]
    if package == "treg":
        package = "/".join(module.split("/")[:2])
    return _clean(package), _clean(f"{module}:{code.co_qualname}:{code.co_firstlineno}")


def _clean(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.<>/:-]", "?", name)[:160]


def _ruler_ms() -> float:
    """CPU this core needs for a fixed piece of Python, to compare one machine's figures with another's."""
    best = math.inf
    for _ in range(3):
        began, x = time.thread_time_ns(), 0
        for i in range(20_000):
            x += i * i % 7
        best = min(best, time.thread_time_ns() - began)
    return round(best / 1e6, 3)


def _threads_ms() -> dict[int, tuple[str, float]]:
    """CPU used so far by each thread, by native id. From /proc: `pthread_getcpuclockid` on a thread
    that has just ended is undefined behaviour."""
    if sys.platform != "linux":
        return {}
    names = {t.native_id: re.sub(r"[^A-Za-z.]+", "-", t.name).strip("-")[:40] for t in threading.enumerate()}
    tick_ms, out = 1000 / os.sysconf("SC_CLK_TCK"), {}
    try:
        tids = [int(tid) for tid in os.listdir("/proc/self/task")]
    except OSError:
        return {}
    for tid in tids:
        try:
            fd = os.open(f"/proc/self/task/{tid}/stat", os.O_RDONLY)
            try:
                fields = os.read(fd, 1024).rpartition(b")")[2].split()
            finally:
                os.close(fd)
            out[tid] = names.get(tid, "native"), (int(fields[11]) + int(fields[12])) * tick_ms
        except (OSError, ValueError, IndexError):
            continue
    return out


class Sampler:
    def __init__(self, *, hz: int = 50, run_s: float = MAX_RUN_S, window_s: float = 60.0, out_fd: int = 2,
                 cost_limit: float = COST_LIMIT, cost_after_s: float = _COST_AFTER_S) -> None:
        self.hz = min(max(hz, 1), MAX_HZ)
        self.run_s = min(run_s, MAX_RUN_S)
        self.window_s, self.out_fd = window_s, out_fd
        self.cost_limit, self.cost_after_s = cost_limit, cost_after_s
        self.why: str | None = None      # why it stopped; None while it runs
        self.errors = self.lost = self.handler_ns = self.thread_ns = 0
        self._queue: collections.deque = collections.deque()
        self._codes: dict[int, tuple] = {}   # id(code) -> (code, package, label); holding it keeps the id its own
        self._wake = threading.Event()
        self._thread = threading.Thread(target=self._watch, name="treg-stack-sample", daemon=True)
        self._previous = None
        self._getcurrent = None
        self._last_ns = 0
        self._threads_from: dict[int, tuple[str, float]] = {}

    # On the loop's thread.

    def start(self) -> str | None:
        """Begin sampling the calling thread; the reason when it cannot, with nothing changed."""
        global _active
        if threading.current_thread() is not threading.main_thread() or not hasattr(signal, "setitimer"):
            return "unsupported"
        previous = signal.getsignal(signal.SIGPROF)
        if (_active is not None or previous not in (signal.SIG_DFL, signal.SIG_IGN)
                or any(signal.getitimer(signal.ITIMER_PROF))):
            return "in_use"
        try:
            from greenlet import getcurrent
            self._getcurrent = getcurrent
        except ImportError:
            pass
        self._previous, _active = previous, self
        self._started = time.monotonic()
        self._last_ns = time.thread_time_ns()
        try:
            signal.signal(signal.SIGPROF, self._on_signal)
            # Python installs handlers without SA_RESTART. Its own code retries an interrupted
            # system call (PEP 475); C libraries on other threads may not.
            signal.siginterrupt(signal.SIGPROF, False)
            self._thread.start()
            signal.setitimer(signal.ITIMER_PROF, 1 / self.hz, 1 / self.hz)
        except Exception:  # noqa: BLE001 - a diagnostic that cannot start leaves the service as it was
            self.finish("error")
            return "error"
        return None

    def finish(self, why: str) -> None:
        global _active
        if _active is not self:
            return
        self.why = self.why or why
        signal.setitimer(signal.ITIMER_PROF, 0)
        # The default action of SIGPROF ends the process. Ignoring it first discards one already
        # raised but not delivered (POSIX), and with the timer off no other can follow.
        signal.signal(signal.SIGPROF, signal.SIG_IGN)
        signal.signal(signal.SIGPROF, self._previous)
        _active = None
        self._wake.set()

    def limit_reached(self) -> str | None:
        """Asked by both threads: a held loop leaves it to the sampler's own thread, and a busy loop
        that keeps retaking the GIL can keep that thread waiting."""
        ran = time.monotonic() - self._started
        if ran >= self.run_s:
            return "time"
        if ran >= self.cost_after_s and self.own_ms() / 1000 > self.cost_limit * ran:
            return "cost"
        return None

    def own_ms(self) -> float:
        return round((self.handler_ns + self.thread_ns) / 1e6, 1)

    def join(self, timeout_s: float) -> None:
        if self._thread.ident is not None:
            self._thread.join(timeout_s)

    def _on_signal(self, _signum, frame) -> None:
        # Flat on purpose: no lock, no log, no call into Python code. Code objects are not hashed
        # here: their hash walks the whole bytecode.
        try:
            if self.why is not None:
                return
            began = time.thread_time_ns()
            if len(self._queue) >= _QUEUE:
                self.lost += 1
            else:
                codes: list = []
                greenlet = self._getcurrent() if self._getcurrent is not None else None
                while len(codes) < _DEPTH:
                    if frame is not None:
                        codes.append(frame.f_code)
                        frame = frame.f_back
                        continue
                    # SQLAlchemy runs its synchronous half in a greenlet, whose stack ends at its own
                    # start; its caller is the greenlet that waits for it.
                    greenlet = greenlet.parent if greenlet is not None else None
                    if greenlet is None:
                        break
                    frame = greenlet.gr_frame
                self._queue.append((began - self._last_ns, codes))
            self._last_ns = time.thread_time_ns()
            self.handler_ns += self._last_ns - began
        except Exception:  # noqa: BLE001 - BaseException would swallow another signal's KeyboardInterrupt
            self.errors += 1

    # On the sampler's own thread.

    def _watch(self) -> None:
        report_at = self._started + self.window_s
        try:
            self._new_window()
        except Exception:  # noqa: BLE001 - the first window then has no thread figures to start from
            self.errors += 1
        while True:
            self._wake.wait(_TICK_S)
            now, self.thread_ns = time.monotonic(), time.thread_time_ns()
            if self.why is None and (why := self.limit_reached()):
                self.why = why
                signal.setitimer(signal.ITIMER_PROF, 0)   # `run` puts the handler back on the loop's thread
            stopped = self.why
            try:
                self._drain()
                if stopped or now >= report_at:
                    report_at = now + self.window_s
                    self._report()
            except Exception:  # noqa: BLE001 - a lost report must not lose the limits above
                self.errors += 1
            if stopped:
                emit({"part": "stopped", "why": stopped, "after_s": round(now - self._started, 1),
                      "own_ms": self.own_ms(), "errors": self.errors}, self.out_fd)
                return

    def _new_window(self) -> None:
        self._window_from, self._process_from = time.monotonic(), time.process_time_ns()
        self._samples = self._loop_ns = self._paths_lost = 0
        self._own: dict[int, int] = {}
        self._inclusive: dict[int, int] = {}
        self._paths: dict[tuple, int] = {}
        self._threads_from = _threads_ms()   # last: the one step that can fail

    def _key(self, code) -> int:
        key = id(code)
        if key in self._codes:
            return key
        if len(self._codes) >= _CODES:
            return _OTHER
        self._codes[key] = (code, *_label(code))
        return key

    def _names(self, key: int) -> tuple[str, str]:
        return self._codes[key][1:] if key != _OTHER else ("other", "other")

    def _drain(self) -> None:
        while self._queue:
            ns, codes = self._queue.popleft()
            path = tuple(map(self._key, codes))
            self._samples += 1
            self._loop_ns += ns
            if not path:
                continue
            self._own[path[0]] = self._own.get(path[0], 0) + ns
            for key in set(path):
                self._inclusive[key] = self._inclusive.get(key, 0) + ns
            path = path[:_PATH_FRAMES]
            if path in self._paths or len(self._paths) < _PATHS:
                self._paths[path] = self._paths.get(path, 0) + ns
            else:
                self._paths_lost += 1

    def _report(self) -> None:
        total = self._loop_ns or 1

        def shares(table: dict, name, most: int) -> list:
            rows = sorted(table.items(), key=lambda row: -row[1])[:most]
            return [[name(key), round(100 * ns / total, 2)] for key, ns in rows]

        packages: dict[str, int] = {}
        for key, ns in self._own.items():
            package = self._names(key)[0]
            packages[package] = packages.get(package, 0) + ns
        threads: dict[str, float] = {}
        for tid, (name, ms) in _threads_ms().items():
            used = ms - self._threads_from.get(tid, (name, 0.0))[1]
            if used > 0 and tid != threading.main_thread().native_id:
                threads[name] = threads.get(name, 0.0) + used
        lines = [{"part": "head", "window_s": round(time.monotonic() - self._window_from, 1), "hz": self.hz,
                  "samples": self._samples, "lost": self.lost, "errors": self.errors,
                  "paths_lost": self._paths_lost, "loop_ms": round(self._loop_ns / 1e6, 1),
                  "process_ms": round((time.process_time_ns() - self._process_from) / 1e6, 1),
                  "own_ms": self.own_ms(), "ruler_ms": _ruler_ms()}]
        for part, rows in (
            ("packages", shares(packages, str, _FUNCTIONS_LOGGED)),
            ("threads_ms", sorted(([n, round(ms)] for n, ms in threads.items()), key=lambda row: -row[1])),
            ("own", shares(self._own, lambda key: self._names(key)[1], _FUNCTIONS_LOGGED)),
            ("inclusive", shares(self._inclusive, lambda key: self._names(key)[1], _FUNCTIONS_LOGGED)),
            ("paths", shares(self._paths, lambda path: [self._names(key)[1] for key in path], _PATHS_LOGGED)),
        ):
            lines += _split(part, rows)
        for line in lines[:_REPORT_LINES]:
            emit(line, self.out_fd)
        self._new_window()


def _split(part: str, rows: list) -> list[dict]:
    lines, size = [], _LINE_BYTES
    for row in rows:
        length = len(json.dumps(row, separators=(",", ":"))) + 1
        while length > _LINE_BYTES - 200 and isinstance(row[0], list) and row[0]:
            row = [row[0][:-1], *row[1:]]
            length = len(json.dumps(row, separators=(",", ":"))) + 1
        if size + length > _LINE_BYTES - 200:
            lines.append({"part": part, "rows": []})
            size = 0
        lines[-1]["rows"].append(row)
        size += length
    return lines


def emit(fields: dict, out_fd: int = 2) -> None:
    try:
        line = json.dumps({"worker_pid": os.getpid(), **fields}, separators=(",", ":"))
        os.write(out_fd, f"stack_sample {line}\n".encode()[:_LINE_BYTES])
    except Exception:  # noqa: BLE001 - see the module docstring
        pass


def _start_time(text: str) -> float | None:
    try:
        at = datetime.fromisoformat(text.strip())
        return (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).timestamp()
    except (ValueError, OverflowError):
        return None


async def run(at: str, run_s: int, hz: int, *, scope: str = "", out_fd: int = 2) -> None:
    """Wait for the start time, claim one worker per scope in the shared store, then sample until the
    window ends, a limit is reached or the server stops."""
    if (start_at := _start_time(at)) is None:
        return emit({"part": "not_started", "why": "bad_time"}, out_fd)
    ends_at = start_at + min(run_s, MAX_RUN_S)
    if time.time() >= ends_at:
        return
    if not kv.configured():   # the local store counts one process, not the fleet
        return emit({"part": "not_started", "why": "no_store"}, out_fd)
    await asyncio.sleep(max(0.0, start_at - time.time()))
    left = ends_at - time.time()
    if left <= 0:
        return
    claim_key = f"{_CLAIM_KEY}:{scope}" if scope else _CLAIM_KEY
    claims = await kv.store().use(claim_key, math.ceil(left) + _CLAIM_MARGIN_S)
    if claims is None:
        return emit({"part": "not_started", "why": "store_unavailable"}, out_fd)
    if claims != 1:
        return emit({"part": "not_started", "why": "already_claimed"}, out_fd)
    sampler = Sampler(hz=hz, run_s=left, out_fd=out_fd)
    if why := sampler.start():
        return emit({"part": "not_started", "why": why}, out_fd)
    why = None
    try:
        emit({"part": "started", "hz": sampler.hz, "run_s": round(left)}, out_fd)
        while sampler.why is None and not (why := sampler.limit_reached()):
            await asyncio.sleep(_TICK_S)
    finally:
        sampler.finish(why or "shutdown")
        await asyncio.to_thread(sampler.join, 2.0)
