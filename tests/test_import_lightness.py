"""Runtime guard for the base CLI package's import-time dependency surface."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import textwrap


_LIGHTWEIGHT_MODULES = (
    "treg.cli",
    "treg.convert",
    "treg.skills",
    "treg.providers",
    "treg.localrun",
    "treg.shell",
    "treg.agents",
    "treg.egress",
    "treg.fsjail",
    # The CLI's `--await` reads the async descriptor through the server's own domain module; it
    # stays stdlib-only so the light install never learns what a database is.
    "treg.domain.asynctasks",
)
_SERVER_DEPENDENCY_ROOTS = (
    "obstore",
    "phonenumbers",
    "aiosqlite",
    "alembic",
    "asyncpg",
    "cryptography",
    "fastapi",
    "mcp",
    "pydantic",
    "pydantic_core",
    "pydantic_settings",
    "sqlalchemy",
    "sqlmodel",
    "starlette",
    "stripe",
    "uvicorn",
    "yaml",
)


def test_lightweight_modules_do_not_load_server_dependencies():
    script = textwrap.dedent(
        f"""
        import importlib
        import json
        import sys

        for module in {repr(_LIGHTWEIGHT_MODULES)}:
            importlib.import_module(module)

        loaded = sorted(
            dependency
            for dependency in {repr(_SERVER_DEPENDENCY_ROOTS)}
            if dependency in sys.modules
        )
        print(json.dumps(loaded))
        """
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", script],
        check=True,
        capture_output=True,
        text=True,
    )

    assert json.loads(result.stdout) == []


def test_the_server_reads_the_catalog_once_while_it_starts():
    script = """
import sys
reads = []
sys.addaudithook(lambda event, args: event == "open" and str(args[0]).endswith("/capabilities.yaml")
                 and reads.append(args[0]))
import treg.api
from treg.domain.catalog import store
store.load()
print(len(reads))
"""
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "1"


async def test_a_repeated_outbound_request_searches_for_no_module(monkeypatch):
    from treg import bootstrap

    async def serve(reader, writer):
        try:
            while await reader.readuntil(b"\r\n\r\n"):
                writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\n\r\nok")
        except (asyncio.IncompleteReadError, ConnectionError):
            writer.close()

    searched = []

    class Recorder:
        @staticmethod
        def find_spec(name, path=None, target=None):
            searched.append(name)

    async with await asyncio.start_server(serve, "127.0.0.1", 0) as server:
        url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        async with bootstrap.upstream_http_client() as client:
            await client.get(url)
            monkeypatch.setattr(sys, "meta_path", [Recorder, *sys.meta_path])
            assert (await client.get(url)).text == "ok"

    assert searched == []
