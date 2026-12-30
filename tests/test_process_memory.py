import asyncio
import json
import sys
import threading

import pytest

from treg.infra import process_memory

STATUS = "VmHWM:\t    9216 kB\nVmRSS:\t    5120 kB\n"


async def test_a_failed_reading_does_not_end_the_report_and_lines_leave_the_loop(monkeypatch, tmp_path):
    status, lines, threads = tmp_path / "status", [], set()

    def info(_format, line):
        lines.append(json.loads(line))
        threads.add(threading.get_ident())

    monkeypatch.setattr(process_memory.sys, "platform", "linux")
    monkeypatch.setattr(process_memory, "_STATUS", str(status))
    monkeypatch.setattr(process_memory.log, "info", info)
    task = asyncio.create_task(process_memory.report(every_s=0.001))
    try:
        await asyncio.sleep(0.05)
        assert not lines and not task.done()
        status.write_text(STATUS)
        async with asyncio.timeout(5):
            while not lines:
                await asyncio.sleep(0.001)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert (lines[0]["rss_mb"], lines[0]["peak_mb"]) == (5, 9) and lines[0]["worker_pid"] > 0
    assert threading.get_ident() not in threads


async def test_another_system_reports_nothing(monkeypatch):
    monkeypatch.setattr(process_memory.sys, "platform", "darwin")
    async with asyncio.timeout(5):
        await process_memory.report()


@pytest.mark.skipif(sys.platform != "linux", reason="reads /proc")
def test_linux_says_what_the_process_holds():
    memory = process_memory.read()
    assert 0 < memory["rss_mb"] <= memory["peak_mb"]
    assert memory["python_blocks"] > 0 and memory["threads"] > 0
