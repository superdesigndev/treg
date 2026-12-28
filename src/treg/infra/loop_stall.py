"""Measure event-loop lag and name the code that holds the loop for seconds.

The loop queues one lag and full-GC summary per minute and each gap of `STALL_SECONDS` or more
between heartbeats. It never logs, writes or waits for this diagnostic.
Every such gap becomes one `loop_stall_end` line, measured on the loop's own clock, so a stall is
reported even when nothing caught it in progress. A daemon thread reads the stamp: once it is
`STALL_SECONDS` old, the thread also writes `loop_stall` with the loop thread's stack.

A Python thread cannot run while C code holds the GIL. When the watcher woke later than its own
schedule allows, its stack may show where the loop went next rather than what held it, and the
line says `stack_reliable: false`.

Lines go straight to the process's stderr descriptor, never through `logging`: a full pipe blocks
only the watcher thread and takes no lock that request logging or interpreter shutdown needs.
Never raises into the service: a diagnostic that cannot start leaves the service as it was.
"""

from __future__ import annotations

import asyncio
import collections
import gc
import json
import os
import sys
import threading
import time
import traceback
from dataclasses import dataclass

STALL_SECONDS = 5.0
HEARTBEAT_SECONDS = 0.05
REPORT_SECONDS = 60.0
_STACK_FRAMES = 40
_ENDS_KEPT = 64
# A pipe write of at most PIPE_BUF bytes is not interleaved with other writers (POSIX).
_LINE_BYTES = 4096


@dataclass
class _LagWindow:
    max_lag_ms: float = 0.0
    over_100ms: int = 0
    full_gc_count: int = 0
    max_gc_ms: float = 0.0


class LoopStallWatch:
    def __init__(self, *, stall_s: float = STALL_SECONDS, heartbeat_s: float = HEARTBEAT_SECONDS,
                 report_s: float = REPORT_SECONDS, out_fd: int = 2) -> None:
        self.stall_s = stall_s
        self.heartbeat_s = heartbeat_s
        self.report_s = report_s
        self.late_tolerance_s = stall_s / 5
        self.out_fd = out_fd
        self._beat = 0.0
        self._ends: collections.deque[float] = collections.deque(maxlen=_ENDS_KEPT)
        self._window = _LagWindow()
        self._reports: collections.deque[_LagWindow] = collections.deque(maxlen=1)
        self._gc_start: float | None = None
        self._loop_thread = 0
        self._task: asyncio.Task | None = None
        self._stop = threading.Event()

    def start(self) -> LoopStallWatch:
        if self._task is None:
            self._loop_thread = threading.get_ident()
            self._beat = time.monotonic()
            threading.Thread(target=self._watch, name="treg-loop-stall-watch", daemon=True).start()
            try:
                self._task = asyncio.create_task(self._heartbeat(), name="treg-loop-stall-heartbeat")
                self._task.add_done_callback(self._finished)
                gc.callbacks.append(self._on_gc)
            except BaseException:
                self._stop.set()
                raise
        return self

    def _remove_gc_callback(self) -> None:
        try:
            gc.callbacks.remove(self._on_gc)
        except ValueError:
            pass

    def _finished(self, task: asyncio.Task) -> None:
        self._stop.set()
        self._remove_gc_callback()

    def _on_gc(self, phase: str, info: dict) -> None:
        if info["generation"] != 2:
            return
        if phase == "start":
            self._gc_start = time.monotonic()
        elif self._gc_start is not None:
            duration_ms = (time.monotonic() - self._gc_start) * 1000
            self._gc_start = None
            window = self._window
            window.full_gc_count += 1
            window.max_gc_ms = max(window.max_gc_ms, duration_ms)

    async def _heartbeat(self) -> None:
        deadline = self._beat + self.report_s
        while True:
            now = time.monotonic()
            gap = now - self._beat
            if gap >= self.stall_s:
                self._ends.append(gap)
            self._beat = now
            lag_ms = (gap - self.heartbeat_s) * 1000
            window = self._window
            window.max_lag_ms = max(window.max_lag_ms, lag_ms)
            if lag_ms > 100:
                window.over_100ms += 1
            if now >= deadline:
                self._window = _LagWindow()
                self._reports.append(window)
                deadline = now + self.report_s
            await asyncio.sleep(self.heartbeat_s)

    def _watch(self) -> None:
        reported_beat = None
        while True:
            slept_from = time.monotonic()
            if self._stop.wait(self.heartbeat_s):
                return
            now = time.monotonic()
            late = now - slept_from - self.heartbeat_s
            beat = self._beat
            if beat != reported_beat and now - beat >= self.stall_s:
                frame = sys._current_frames().get(self._loop_thread)
                if self._beat == beat:
                    reported_beat = beat
                    self._emit("loop_stall", stalled_s=now - beat,
                               stack_reliable=late < self.late_tolerance_s,
                               stack=traceback.format_stack(frame)[-_STACK_FRAMES:] if frame else [])
            while self._ends:
                self._emit("loop_stall_end", stalled_s=self._ends.popleft())
            if self._reports:
                window = self._reports.popleft()
                self._emit("loop_lag", max_lag_ms=round(window.max_lag_ms, 3), over_100ms=window.over_100ms,
                           full_gc_count=window.full_gc_count, max_gc_ms=round(window.max_gc_ms, 3))

    def _emit(self, event: str, **fields) -> None:
        # A stopped watch writes nothing: a write it was blocked in can return after its owner
        # closed `out_fd`, and the number may by then name someone else's descriptor.
        if self._stop.is_set():
            return
        try:
            if "stalled_s" in fields:
                fields["stalled_s"] = round(fields["stalled_s"], 3)
            fields = {"event": event, "worker_pid": os.getpid(), **fields}
            while True:
                line = f"{event} {json.dumps(fields, separators=(',', ':'))}\n".encode()
                if len(line) <= _LINE_BYTES or not fields.get("stack"):
                    break
                fields["stack"] = fields["stack"][1:]
            os.write(self.out_fd, line[:_LINE_BYTES])
        except Exception:  # noqa: BLE001 - see the module docstring
            pass

    async def stop(self) -> None:
        self._stop.set()
        if self._task is None:
            self._remove_gc_callback()
            return
        self._task.cancel()
        try:
            await self._task
        except BaseException:  # noqa: BLE001 - stopping a diagnostic never replaces a shutdown's outcome
            pass
        self._remove_gc_callback()
        self._task = None


_active: LoopStallWatch | None = None
_users = 0


def start_loop_stall_watch() -> LoopStallWatch | None:
    global _active, _users
    try:
        if _active is None or _active._stop.is_set():
            _active = LoopStallWatch().start()
            _users = 0
        _users += 1
        return _active
    except Exception:  # noqa: BLE001 - see the module docstring
        return None


async def stop_loop_stall_watch(watch: LoopStallWatch | None) -> None:
    global _active, _users
    if watch is None:
        return
    if watch is _active:
        _users -= 1
        if _users:
            return
        _active = None
    await watch.stop()
