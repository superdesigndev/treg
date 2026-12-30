"""TREG_ACCESS_LOG in real server processes: which lines two workers write with it on and off."""

from __future__ import annotations

import json
import logging
import os
import re
import signal
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

from treg.infra.structured_logging import apply_access_log

ROOT = Path(__file__).resolve().parents[1]
ACCESS = re.compile(r'"(?:GET|POST) \S+ HTTP/1\.1" \d{3}')
SESSION_END = "Terminating session"
MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


def _free_ports(count: int) -> list[int]:
    held = [socket.create_server(("127.0.0.1", 0)) for _ in range(count)]
    ports = [s.getsockname()[1] for s in held]
    for s in held:
        s.close()
    return ports


@pytest.fixture(scope="module")
def database(tmp_path_factory) -> dict[str, str]:
    """A local single-user database at head, for every server of this file."""
    home = tmp_path_factory.mktemp("access-log")
    # Not the whole environment: a failing test prints this dict.
    env = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR", "TREG_SECRET_KEY") if k in os.environ}
    env.update({
        "TREG_DATABASE_URL": f"sqlite+aiosqlite:///{home / 'treg.db'}",
        "TREG_PUBLIC_URL": "http://localhost:18790",
        "TREG_SINGLE_USER": "true",
        "TREG_SINGLE_USER_TOKEN_FILE": str(home / "token"),
        "TREG_SPONSORED_FORWARD_TOKEN": "forward-secret",
        "NO_COLOR": "1",
        "PYTHONUNBUFFERED": "1",
    })
    done = subprocess.run([sys.executable, "-m", "treg", "upgrade"], cwd=ROOT, env=env, text=True,
                          capture_output=True, timeout=120, check=False)
    assert done.returncode == 0, done.stderr
    return env


@contextmanager
def _server(env: dict[str, str], tmp_path: Path, args: list[str], port: int, *, workers: int, ready: str):
    """The server on `port`, once every worker has started; yields its base URL and its output so far."""
    output = tmp_path / "server.log"
    with output.open("w") as sink:
        process = subprocess.Popen(
            [sys.executable, "-m", *args], cwd=ROOT, stdout=sink, stderr=subprocess.STDOUT,
            env={**env, "PORT": str(port), "WEB_CONCURRENCY": str(workers)}, start_new_session=True)
        try:
            base = f"http://127.0.0.1:{port}"
            deadline = time.monotonic() + 90
            while output.read_text().count("Application startup complete") < workers:
                assert process.poll() is None and time.monotonic() < deadline, output.read_text()
                time.sleep(0.1)
            assert httpx.get(base + ready, timeout=30).status_code == 200
            yield base, output.read_text
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=10)


def _request_lines(text: str) -> list[dict]:
    return [json.loads(line.removeprefix("request ")) for line in text.splitlines() if line.startswith("request {")]


def _reach_every_worker(base: str, output, workers: int) -> int:
    """Refused calls on new connections until each worker has answered one; returns how many."""
    sent = 0
    deadline = time.monotonic() + 60
    with ThreadPoolExecutor(16) as pool:
        while len({line["worker_pid"] for line in _request_lines(output())}) < workers:
            assert time.monotonic() < deadline, output()
            answers = list(pool.map(lambda _: httpx.get(f"{base}/call/nothing", timeout=30).status_code, range(32)))
            assert set(answers) <= {401, 403, 404}
            sent += len(answers)
    return sent


def _wait_for(condition, output) -> None:
    deadline = time.monotonic() + 20
    while not condition():
        assert time.monotonic() < deadline, output()
        time.sleep(0.05)


MAIN = ["treg"]
RELOAD = ["treg", "--reload"]
SPONSORED = ["uvicorn", "--factory", "treg.bootstrap_sponsored:create_sponsored_app", "--host", "0.0.0.0", "--port"]


@pytest.mark.parametrize("start, access_log", [
    ("main", None), ("sponsored", None),
    ("main", "false"), ("two-ports", "false"), ("reload", "false"), ("sponsored", "false"),
])
def test_the_setting_holds_in_every_worker_of_every_start_command(database, tmp_path, start, access_log):
    port, admin_port = _free_ports(2)
    env = database if access_log is None else {**database, "TREG_ACCESS_LOG": access_log}
    workers = 1 if start == "reload" else 2
    args = {"main": MAIN, "two-ports": MAIN, "reload": RELOAD, "sponsored": [*SPONSORED, str(port)]}[start]
    if start == "two-ports":
        env = {**env, "TREG_ADMIN_PORT": str(admin_port)}
    ready = "/healthz" if start == "sponsored" else "/meta"

    with _server(env, tmp_path, args, port, workers=workers, ready=ready) as (base, output):
        sent = _reach_every_worker(base, output, workers)
        _wait_for(lambda: len(_request_lines(output())) >= sent, output)
        if start == "two-ports":
            assert httpx.get(f"http://127.0.0.1:{admin_port}/meta", timeout=30).status_code == 200
        if start != "sponsored":
            token = Path(env["TREG_SINGLE_USER_TOKEN_FILE"]).read_text().strip()
            listed = httpx.post(f"{base}/mcp/", timeout=60, headers={**MCP_HEADERS, "Host": "localhost:18790", "Authorization": f"Bearer {token}"},
                                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert listed.status_code == 200, listed.text
    text = output()

    # Refused before the route's work, each still has the app's own line.
    assert len(_request_lines(text)) == sent
    assert text.count("Started server process") == workers
    assert text.count("Application shutdown complete") == workers
    if access_log is None:
        assert len(ACCESS.findall(text)) >= sent
        assert start == "sponsored" or SESSION_END in text
    else:
        assert not ACCESS.findall(text)
        assert SESSION_END not in text


def test_a_client_that_leaves_keeps_its_request_line_with_the_access_log_off(database, tmp_path):
    [port] = _free_ports(1)
    env = {**database, "TREG_ACCESS_LOG": "false"}
    with _server(env, tmp_path, MAIN, port, workers=1, ready="/meta") as (_, output):
        token = Path(env["TREG_SINGLE_USER_TOKEN_FILE"]).read_text().strip()
        with socket.create_connection(("127.0.0.1", port), timeout=10) as client:
            client.sendall(f"POST /call/nothing HTTP/1.1\r\nHost: localhost\r\nX-Treg-Token: {token}\r\n"
                           "Content-Length: 100\r\n\r\npartial".encode())
            time.sleep(0.5)
        _wait_for(lambda: _request_lines(output()), output)
    [line] = _request_lines(output())
    assert line["method"] == "POST"


@pytest.fixture
def server_loggers():
    """The two loggers the setting changes, put back afterwards."""
    access, sdk = logging.getLogger("uvicorn.access"), logging.getLogger("mcp.server.streamable_http")
    before = (access.handlers, access.propagate, list(sdk.filters))
    yield access, sdk
    access.handlers, access.propagate, sdk.filters = before


def test_only_the_session_line_of_the_sdk_logger_is_dropped(server_loggers, caplog):
    _, sdk = server_loggers
    apply_access_log(False)
    apply_access_log(False)
    with caplog.at_level(logging.DEBUG, logger=sdk.name):
        sdk.info("Terminating session: None")
        sdk.info("another line")
        sdk.warning("Terminating session: slow")
        sdk.error("Error handling POST request")
    assert [r.getMessage() for r in caplog.records] == [
        "another line", "Terminating session: slow", "Error handling POST request"]


def test_uvicorn_builds_no_line_when_it_is_off(server_loggers):
    access, _ = server_loggers
    access.addHandler(logging.NullHandler())
    apply_access_log(True)
    assert access.hasHandlers()
    apply_access_log(False)
    assert not access.hasHandlers()  # what a Uvicorn connection asks before it formats anything
