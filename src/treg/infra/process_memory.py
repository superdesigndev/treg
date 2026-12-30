"""One `process_memory` line per web worker and minute: what the process holds and who holds it.
See docs/context/architecture/composition.md for how to read it. Linux only; silent elsewhere."""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
import sys
import threading

from .structured_logging import get_logger

WINDOW_S = 60
_STATUS = "/proc/self/status"
log = get_logger("treg.process_memory")


class _Mallinfo2(ctypes.Structure):
    _fields_ = [(name, ctypes.c_size_t) for name in (
        "arena", "ordblks", "smblks", "hblks", "hblkhd", "usmblks", "fsmblks", "uordblks",
        "fordblks", "keepcost")]


def _glibc() -> dict[str, int]:
    """Bytes glibc's allocator has handed out, and bytes freed to it that it still keeps."""
    try:
        mallinfo2 = ctypes.CDLL(None).mallinfo2
    except (AttributeError, OSError):   # not glibc, or older than 2.33
        return {}
    mallinfo2.restype = _Mallinfo2
    info = mallinfo2()
    return {"malloc_used_mb": (info.uordblks + info.hblkhd) >> 20, "malloc_free_mb": info.fordblks >> 20}


def read() -> dict[str, int]:
    with open(_STATUS, encoding="ascii") as status:
        fields = dict(line.split(":", 1) for line in status if ":" in line)
    return {"rss_mb": int(fields["VmRSS"].split()[0]) >> 10, "peak_mb": int(fields["VmHWM"].split()[0]) >> 10,
            **_glibc(), "python_blocks": sys.getallocatedblocks(), "threads": threading.active_count()}


def write_line() -> None:
    log.info("process_memory %s", json.dumps({"worker_pid": os.getpid(), **read()}, separators=(",", ":")))


async def report(every_s: float = WINDOW_S) -> None:
    if sys.platform != "linux":
        return
    while True:
        await asyncio.sleep(every_s)
        try:
            await asyncio.to_thread(write_line)
        except Exception:  # noqa: BLE001 - telemetry must never stop the server
            pass
