"""`python -m treg` - run the server and its explicit maintenance commands."""

from __future__ import annotations

import os
import socket
import sys


async def _prepare_serve() -> None:
    """Apply release maintenance, then provision this local box when single-user mode allows it."""
    # Both imports are deliberately lazy so `python -m treg keygen` stays on the light path.
    import logging

    from . import api, maintenance
    from .infra.db import dispose_engine, stamped_newer_than_build

    try:
        await maintenance.upgrade()
    except maintenance.SchemaNewerThanBuild as exc:
        if not await stamped_newer_than_build():
            raise
        logging.getLogger("treg").warning("%s Serving anyway, as the ASGI entry does.", exc)
    await api._bootstrap_single_user()
    await dispose_engine()


async def _run_upgrade() -> None:
    from . import maintenance
    from .infra.db import dispose_engine

    await maintenance.upgrade()
    await dispose_engine()


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "keygen":
        from .crypto import new_key

        print(new_key())
        return

    if len(sys.argv) > 1 and sys.argv[1] == "upgrade":
        import asyncio

        asyncio.run(_run_upgrade())
        print("treg upgrade complete")
        return

    import asyncio
    import uvicorn

    asyncio.run(_prepare_serve())

    # Honor $PORT (hosting platforms set it and route/health-check that port) - a hard-coded port
    # makes the deploy unreachable. Falls back to the local dev port.
    port = int(os.environ.get("PORT", "18790"))
    admin_port = _admin_port(port)
    if admin_port is None or "--reload" in sys.argv:
        uvicorn.run("treg.api:app", host="0.0.0.0", port=port, reload="--reload" in sys.argv)
        return
    sockets = [_listen(port), _listen(admin_port)]
    uvicorn.Server(uvicorn.Config("treg.api:app")).run(sockets=sockets)


def _admin_port(port: int) -> int | None:
    from .config import get_settings

    admin_port = get_settings().admin_port
    if admin_port == port:
        raise SystemExit("TREG_ADMIN_PORT must differ from PORT: it keeps /admin off the public port")
    return admin_port


def _listen(port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("0.0.0.0", port))
    return sock


if __name__ == "__main__":
    main()
