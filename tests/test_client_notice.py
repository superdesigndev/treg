"""The registry's notice to an outdated CLI: worded on the server, printed as-is by the CLI."""
from __future__ import annotations

import httpx
import pytest
from httpx import AsyncClient

from treg import cli, client_notice
from treg.config import get_settings


@pytest.mark.parametrize(("version", "latest", "minimum", "expected"), [
    ("0.30.0", "", "", None),
    ("0.30.0", "0.30.0", "", None),
    ("0.31.1", "0.31.0", "0.25.0", None),
    ("0.30.0", "0.31.0", "", "treg 0.31.0 is available (you have 0.30.0). Run `treg update`."),
    ("0.9.0", "0.10", "", "treg 0.10 is available (you have 0.9.0). Run `treg update`."),
    ("0.22.0", "0.31.0", "0.25.0",
     "treg 0.22.0 is no longer supported and some commands may fail. Run `treg update` to install 0.31.0."),
    ("0.22.0", "", "0.25.0",
     "treg 0.22.0 is no longer supported and some commands may fail. Run `treg update` to install 0.25.0."),
    ("0.31.0.dev1", "0.32.0", "", None),
    ("", "0.31.0", "0.25.0", None),
    ("0.30.0", "not-a-version", "", None),
    ("0.33.0", "1.0.0-beta.7", "", "treg 1.0.0-beta.7 is available (you have 0.33.0). Run `treg update`."),
    ("1.0.0-beta.6", "1.0.0-beta.7", "", None),
    ("1.0.0", "1.0.0-beta.7", "", None),
    ("1.0.0-beta.5", "1.1.1", "", "treg 1.1.1 is available (you have 1.0.0-beta.5). Run `treg update`."),
    ("1.1.1-beta.3", "1.1.1", "", "treg 1.1.1 is available (you have 1.1.1-beta.3). Run `treg update`."),
    ("1.2.0-beta.1", "1.1.1", "", None),
])
def test_notice_wording(version, latest, minimum, expected):
    assert client_notice.notice(version, latest=latest, minimum=minimum) == expected


@pytest.fixture
def released(monkeypatch):
    monkeypatch.setattr(get_settings(), "cli_stable_version", "1.1.1", raising=False)
    monkeypatch.setattr(get_settings(), "cli_min_version", "0.25.0", raising=False)


async def test_an_outdated_cli_gets_the_notice_on_any_answer(clients: AsyncClient, released):
    for path in ("/meta", "/no-such-route"):
        r = await clients.get(path, headers={"X-Treg-Client-Version": "0.22.0"})
        assert "no longer supported" in r.headers[client_notice.NOTICE_HEADER]


@pytest.mark.parametrize("version", ["0.33.0", "1.0.0-beta.5"])
async def test_an_older_cli_is_told_about_the_stable_release(clients: AsyncClient, released, version):
    r = await clients.get("/meta", headers={"X-Treg-Client-Version": version})
    assert r.headers[client_notice.NOTICE_HEADER] == (
        f"treg 1.1.1 is available (you have {version}). Run `treg update`.")


async def test_no_notice_for_a_current_cli_a_browser_or_an_unset_release(clients: AsyncClient, released,
                                                                         monkeypatch):
    assert client_notice.NOTICE_HEADER not in (await clients.get(
        "/meta", headers={"X-Treg-Client-Version": "1.1.1"})).headers
    assert client_notice.NOTICE_HEADER not in (await clients.get("/meta")).headers
    monkeypatch.setattr(get_settings(), "cli_min_version", "", raising=False)
    for stable in ("", "0.33.0"):
        monkeypatch.setattr(get_settings(), "cli_stable_version", stable, raising=False)
        assert client_notice.NOTICE_HEADER not in (await clients.get(
            "/meta", headers={"X-Treg-Client-Version": "0.1.0"})).headers


async def test_a_malformed_version_gets_no_notice_and_no_error(clients: AsyncClient, released):
    for raw in (b"0.\xb2", b"1" * 5000):
        r = await clients.get("/meta", headers={"X-Treg-Client-Version": raw})
        assert r.status_code == 200 and client_notice.NOTICE_HEADER not in r.headers


def _answer(text: str) -> httpx.Response:
    return httpx.Response(200, headers={client_notice.NOTICE_HEADER: text})


@pytest.fixture
def fresh_cli(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "CONFIG_PATH", tmp_path / "not-yet" / "config.json")
    monkeypatch.setattr(cli, "_client_notice_seen", False)
    monkeypatch.setattr(cli, "_JSON_OVERRIDE", False)


def test_the_cli_prints_a_notice_once_a_day(fresh_cli, monkeypatch, capsys):
    cli._print_client_notice(_answer("treg 0.31.0 is available"))
    cli._print_client_notice(_answer("treg 0.31.0 is available"))
    assert capsys.readouterr().err.count("treg 0.31.0 is available") == 1

    monkeypatch.setattr(cli, "_client_notice_seen", False)  # the next command, same day
    cli._print_client_notice(_answer("treg 0.31.0 is available"))
    assert capsys.readouterr().err == ""

    monkeypatch.setattr(cli, "_client_notice_seen", False)  # a newer release changes the notice
    cli._print_client_notice(_answer("treg 0.32.0 is available"))
    assert "treg 0.32.0 is available" in capsys.readouterr().err


def test_the_cli_stays_silent_under_json_and_without_a_notice(fresh_cli, monkeypatch, capsys):
    cli._print_client_notice(httpx.Response(200))
    monkeypatch.setattr(cli, "_JSON_OVERRIDE", True)
    cli._print_client_notice(_answer("treg 0.31.0 is available"))
    assert capsys.readouterr().err == ""


LEGACY_CLI = {"User-Agent": "python-httpx/0.28.1", "ngrok-skip-browser-warning": "1",
              "X-Treg-Key-Protocol": "1", "X-Treg-Client": "claude-code"}


async def _search_ids(clients: AsyncClient, headers: dict, q: str = "tiktok comments") -> list[str]:
    r = await clients.get("/catalog/search", params={"q": q}, headers=headers)
    assert r.status_code == 200
    return [row["id"] for row in r.json()["results"]]


@pytest.mark.parametrize("version", [None, "0.30.0"])
async def test_a_cli_before_the_header_notice_finds_the_update_row_last_in_its_search(
        clients: AsyncClient, monkeypatch, version):
    plain = await _search_ids(clients, {})
    monkeypatch.setattr(get_settings(), "cli_legacy_search_notice_percent", 100)
    headers = LEGACY_CLI | ({"X-Treg-Client-Version": version} if version else {})
    assert plain and await _search_ids(clients, headers) == [*plain, "treg update"]


@pytest.mark.parametrize(("percent", "headers", "q"), [
    (0, LEGACY_CLI, "tiktok comments"),
    (100, {**LEGACY_CLI, "X-Treg-Client-Version": "0.31.0"}, "tiktok comments"),
    (100, {**LEGACY_CLI, "X-Treg-Client-Version": "1.0.0-beta.5"}, "tiktok comments"),
    (100, {}, "tiktok comments"),
    (100, {**LEGACY_CLI, "User-Agent": "treg-sdk-python/1.0.0"}, "tiktok comments"),
    (100, LEGACY_CLI, "zzqx nonexistent wibble"),
])
async def test_no_update_row_otherwise(clients: AsyncClient, monkeypatch, percent, headers, q):
    monkeypatch.setattr(get_settings(), "cli_legacy_search_notice_percent", percent)
    assert "treg update" not in await _search_ids(clients, headers, q)


def test_the_update_row_reaches_a_stable_share_of_callers():
    headers = {k.lower(): v for k, v in LEGACY_CLI.items()}
    shown = [client_notice.legacy_search_row(headers, f"token-{i}", 30) is not None for i in range(1000)]
    assert 250 < sum(shown) < 350
    assert shown == [client_notice.legacy_search_row(headers, f"token-{i}", 30) is not None
                     for i in range(1000)]


async def test_an_old_python_cli_finds_the_update_row_in_its_search(clients: AsyncClient, monkeypatch):
    monkeypatch.setattr(get_settings(), "cli_legacy_search_notice_percent", 100, raising=False)
    r = await clients.get("/catalog/search", params={"q": "search"}, headers={
        "User-Agent": "python-httpx/0.27.0", "ngrok-skip-browser-warning": "1"})
    assert r.status_code == 200
    assert r.json()["results"][-1] == client_notice.LEGACY_SEARCH_ROW
