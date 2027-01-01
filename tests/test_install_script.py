"""install.sh's install telemetry, run as a real shell script against stand-in installers.

The script is fetched from the route so the templating is part of what runs. Stand-in `uv`, `treg`
and `curl` live in a PATH that holds nothing else but the POSIX tools the script uses, so a host's
own uv or pip3 can never leak into a run.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import uuid
import zipfile
from pathlib import Path

import pytest
from httpx import AsyncClient

from treg.config import get_settings

TOOLS = ("sh", "tr", "awk", "cut", "od", "sed", "grep", "dirname", "mkdir", "cat", "uname", "head",
         "tail", "chmod", "cp")

FAKE_CURL = """#!/bin/sh
url=""
while [ $# -gt 0 ]; do
  case "$1" in
    -d) printf '%s\\n' "$2" >> "$CURL_LOG"; shift ;;
    http*) url="$1" ;;
  esac
  shift
done
case "$url" in *"/install.sh?channel=beta") cat "$FAKE_BIN_INSTALLER" ;; esac
"""

FAKE_BIN_INSTALLER = """#!/bin/sh
printf '%s %s\\n' "$0" "$*" >> "$RUN_LOG"
exit "${FAKE_BIN_EXIT:-0}"
"""

FAKE_TREG = """#!/bin/sh
case "$1" in --version) echo "treg $TREG_FAKE_VERSION" ;; esac
exit 0
"""


def _uv(exit_code: int) -> str:
    return f"""#!/bin/sh
echo uv >> "$RUN_LOG"
cp "$FAKE_TREG_SRC" "$TREG_BIN_DIR/treg"
chmod +x "$TREG_BIN_DIR/treg"
exit {exit_code}
"""


@pytest.fixture
def posthog_on(monkeypatch):
    monkeypatch.setattr(get_settings(), "posthog_key", "phc_test_suite", raising=False)
    monkeypatch.setattr(get_settings(), "posthog_host", "https://ph.example/", raising=False)


def _bin(tmp_path: Path, *, uv_exit: int | None) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in TOOLS:
        found = shutil.which(tool)
        assert found, tool
        (bin_dir / tool).symlink_to(found)
    (bin_dir / "curl").write_text(FAKE_CURL)
    (tmp_path / "treg-src").write_text(FAKE_TREG)
    (tmp_path / "bin-installer").write_text(FAKE_BIN_INSTALLER)
    if uv_exit is not None:
        (bin_dir / "uv").write_text(_uv(uv_exit))
    for f in bin_dir.iterdir():
        if not f.is_symlink():
            f.chmod(0o755)
    return bin_dir


def _run(script: str, tmp_path: Path, bin_dir: Path, *args: str, **env: str) -> tuple[int, list[dict]]:
    (tmp_path / "home").mkdir(exist_ok=True)
    log = tmp_path / "curl.log"
    log.unlink(missing_ok=True)
    (tmp_path / "run.log").unlink(missing_ok=True)
    result = subprocess.run(
        ["sh", "-c", script, "sh", *args], capture_output=True, text=True, timeout=30,
        env={"PATH": str(bin_dir), "HOME": str(tmp_path / "home"), "CURL_LOG": str(log),
             "FAKE_TREG_SRC": str(tmp_path / "treg-src"), "TREG_BIN_DIR": str(bin_dir),
             "FAKE_BIN_INSTALLER": str(tmp_path / "bin-installer"), "RUN_LOG": str(tmp_path / "run.log"),
             "TREG_FAKE_VERSION": "9.9.9", "TREG_TELEMETRY": "1", **env})
    events = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    return result.returncode, events


def _analytics_id(tmp_path: Path) -> str:
    return (tmp_path / "home" / ".treg" / "analytics-id").read_text().strip()


async def test_install_script_has_no_telemetry_key_without_one(clients: AsyncClient):
    script = (await clients.get("/install.sh")).text
    assert 'PH_KEY=""' in script and "{POSTHOG_KEY}" not in script and "{POSTHOG_HOST}" not in script


async def test_install_reports_start_and_success_under_the_cli_installation_id(
        clients: AsyncClient, posthog_on, tmp_path):
    script = (await clients.get("/install.sh")).text
    code, events = _run(script, tmp_path, _bin(tmp_path, uv_exit=0))
    assert code == 0
    assert [e["properties"]["install_step"] for e in events] == ["started", "installed"]
    installation = _analytics_id(tmp_path)
    uuid.UUID(installation)
    assert {e["distinct_id"] for e in events} == {installation}
    assert {e["api_key"] for e in events} == {"phc_test_suite"}
    assert {e["event"] for e in events} == {"cli_install_step"}
    started, installed = (e["properties"] for e in events)
    assert started["prior_version"] == "" and started["method"] == ""
    assert installed["method"] == "uv" and installed["version"] == "9.9.9" and installed["on_path"] is True
    assert installed["$process_person_profile"] is False and installed["with_token"] is False


async def test_a_reinstall_keeps_the_id_and_reports_the_prior_version(
        clients: AsyncClient, posthog_on, tmp_path):
    script = (await clients.get("/install.sh")).text
    bin_dir = _bin(tmp_path, uv_exit=0)
    _run(script, tmp_path, bin_dir)
    first = _analytics_id(tmp_path)
    code, events = _run(script, tmp_path, bin_dir, TREG_FAKE_VERSION="0.33.0")
    assert code == 0 and _analytics_id(tmp_path) == first
    assert {e["distinct_id"] for e in events} == {first}
    assert events[0]["properties"]["prior_version"] == "0.33.0"


async def test_a_failed_install_reports_why(clients: AsyncClient, posthog_on, tmp_path):
    script = (await clients.get("/install.sh")).text
    code, events = _run(script, tmp_path, _bin(tmp_path, uv_exit=1), FAKE_BIN_EXIT="1")
    assert code == 1 and _ran(tmp_path) == ["uv", "install-bin --channel stable"]
    assert [(e["properties"]["install_step"], e["properties"]["reason"]) for e in events] == [
        ("started", ""), ("failed", "install_command")]


async def test_no_installer_reports_why(clients: AsyncClient, posthog_on, tmp_path):
    script = (await clients.get("/install.sh")).text
    code, events = _run(script, tmp_path, _bin(tmp_path, uv_exit=None), FAKE_BIN_EXIT="1")
    assert code == 1 and _ran(tmp_path) == ["install-bin --channel stable"]
    assert events[-1]["properties"]["install_step"] == "failed"
    assert events[-1]["properties"]["reason"] == "no_installer"


@pytest.mark.parametrize("opt_out", [{"DO_NOT_TRACK": "1"}, {"TREG_TELEMETRY": "OFF"}, {"TREG_TELEMETRY": ""}])
async def test_without_consent_an_install_sends_nothing_and_writes_no_id(clients: AsyncClient, posthog_on, tmp_path, opt_out):
    script = (await clients.get("/install.sh")).text
    code, events = _run(script, tmp_path, _bin(tmp_path, uv_exit=0), **opt_out)
    assert code == 0 and events == []
    assert not (tmp_path / "home" / ".treg" / "analytics-id").exists()


@pytest.mark.parametrize(("saved", "steps"), [("true", ["started", "installed"]), ("false", [])])
async def test_a_reinstall_follows_the_saved_answer(clients: AsyncClient, posthog_on, tmp_path, saved, steps):
    (tmp_path / "home" / ".treg").mkdir(parents=True)
    (tmp_path / "home" / ".treg" / "config.json").write_text('{\n  "telemetry": %s\n}\n' % saved)
    script = (await clients.get("/install.sh")).text
    _, events = _run(script, tmp_path, _bin(tmp_path, uv_exit=0), TREG_TELEMETRY="")
    assert [e["properties"]["install_step"] for e in events] == steps


async def test_the_cli_reads_the_id_the_installer_wrote(clients: AsyncClient, posthog_on, tmp_path):
    from treg import cli_analytics

    script = (await clients.get("/install.sh")).text
    _run(script, tmp_path, _bin(tmp_path, uv_exit=0))
    config = tmp_path / "home" / ".treg" / "config.json"
    assert cli_analytics._installation_id(config) == _analytics_id(tmp_path)
    assert os.stat(config.with_name("analytics-id")).st_mode & 0o077 == 0


def _ran(tmp_path: Path) -> list[str]:
    log = tmp_path / "run.log"
    return log.read_text().splitlines() if log.exists() else []


def _installed(tmp_path: Path) -> Path:
    bin_dir = _bin(tmp_path, uv_exit=0)
    (bin_dir / "treg").write_text(FAKE_TREG)
    (bin_dir / "treg").chmod(0o755)
    return bin_dir


@pytest.mark.parametrize(("share", "ran", "arm"), [
    (100, ["install-bin --channel stable"], "binary"),
    (0, ["uv"], "python"),
])
async def test_running_over_a_python_cli_moves_its_share_to_the_binary(
        clients: AsyncClient, posthog_on, monkeypatch, tmp_path, share, ran, arm):
    monkeypatch.setattr(get_settings(), "cli_binary_migrate_percent", share)
    script = (await clients.get("/install.sh")).text
    code, events = _run(script, tmp_path, _installed(tmp_path), TREG_FAKE_VERSION="0.27.0")
    assert code == 0 and _ran(tmp_path) == ran
    assert events[0]["properties"]["prior_version"] == "0.27.0" and events[0]["properties"]["arm"] == arm


async def test_a_python_cli_the_binary_fails_to_replace_is_reinstalled(
        clients: AsyncClient, posthog_on, monkeypatch, tmp_path):
    monkeypatch.setattr(get_settings(), "cli_binary_migrate_percent", 100)
    script = (await clients.get("/install.sh")).text
    code, _ = _run(script, tmp_path, _installed(tmp_path), TREG_FAKE_VERSION="0.27.0", FAKE_BIN_EXIT="1")
    assert code == 0 and _ran(tmp_path) == ["install-bin --channel stable", "uv"]


@pytest.mark.parametrize(("config", "channel"), [
    (None, "stable"),
    ('{\n  "token": null,\n  "channel": "beta"\n}\n', "beta"),
])
async def test_running_over_the_binary_keeps_the_binary_and_its_channel(
        clients: AsyncClient, posthog_on, tmp_path, config, channel):
    script = (await clients.get("/install.sh")).text
    if config:
        (tmp_path / "home" / ".treg").mkdir(parents=True)
        (tmp_path / "home" / ".treg" / "config.json").write_text(config)
    code, _ = _run(script, tmp_path, _installed(tmp_path), TREG_FAKE_VERSION="1.0.0-beta.7")
    assert code == 0 and _ran(tmp_path) == [f"install-bin --channel {channel}"]


async def test_the_binary_is_never_replaced_by_the_python_cli(clients: AsyncClient, posthog_on, tmp_path):
    script = (await clients.get("/install.sh")).text
    code, events = _run(script, tmp_path, _installed(tmp_path),
                        TREG_FAKE_VERSION="1.0.0-beta.7", FAKE_BIN_EXIT="1")
    assert code == 1 and _ran(tmp_path) == ["install-bin --channel stable"]
    assert (events[-1]["properties"]["install_step"], events[-1]["properties"]["reason"]) == (
        "failed", "binary_install")


@pytest.mark.parametrize("prior", [None, "0.27.0", "1.9.0"])
async def test_a_setup_code_picks_the_binary_which_alone_can_use_it(
        clients: AsyncClient, posthog_on, tmp_path, prior):
    script = (await clients.get("/install.sh")).text
    bin_dir = _installed(tmp_path) if prior else _bin(tmp_path, uv_exit=0)
    code, events = _run(script, tmp_path, bin_dir, "--code", "tsc_abc", TREG_FAKE_VERSION=prior or "")
    assert code == 0 and _ran(tmp_path) == ["install-bin --channel stable --code tsc_abc"]
    assert "tsc_abc" not in json.dumps(events)


@pytest.mark.parametrize(("flags", "login_exit", "ran"), [
    ("--code", "0", ["login --code tsc_abc", "mcp install"]),
    ("--code", "1", ["login --code tsc_abc", "whoami"]),
    ("--token", "0", []),
], ids=["signed-in", "refused", "too-old-for-codes"])
async def test_a_setup_code_signs_in_a_homebrew_install(
        clients: AsyncClient, tmp_path, flags, login_exit, ran):
    script = (await clients.get("/install.sh?channel=beta")).text
    bin_dir = _bin(tmp_path, uv_exit=None)
    brew = tmp_path / ".linuxbrew" / "bin"
    brew.mkdir(parents=True)
    (brew / "treg").write_text("""#!/bin/sh
case "$1" in --version) echo "treg 1.9.0"; exit 0 ;; config) exit 0 ;; esac
[ "$*" != "login --help" ] || { echo "  $FLAGS string"; exit 0; }
echo "$*" >> "$RUN_LOG"
[ "$1" != login ] || exit "$LOGIN_EXIT"
""")
    (brew / "treg").chmod(0o755)
    code, _ = _run(script, tmp_path, bin_dir, "--channel", "stable", "--code", "tsc_abc",
                   PATH=f"{brew}:{bin_dir}", LOGIN_EXIT=login_exit, FLAGS=flags)
    assert code == 0 and _ran(tmp_path) == ran


@pytest.mark.parametrize(("system", "archive"), [
    ("Linux", "treg_9.9.9_linux_amd64.tar.gz"),
    ("MINGW64_NT-10.0-26300", "treg_9.9.9_windows_amd64.zip"),
])
async def test_the_binary_unpacks_where_the_tools_are_limited(
        clients: AsyncClient, tmp_path, system, archive):
    """A curl that cannot open an absolute path (Git Bash with MSYS_NO_PATHCONV), a tar that may not
    change owners (a sandbox's root) and reads no zip (Git Bash's), and no unzip."""
    bin_dir = _bin(tmp_path, uv_exit=None)
    for tool in ("rm", "mv", "mktemp", "date", "basename", "sleep"):
        (bin_dir / tool).symlink_to(shutil.which(tool))
    built = tmp_path / "build" / ("treg.exe" if system.startswith("MINGW") else "treg")
    built.parent.mkdir()
    built.write_text(FAKE_TREG)
    built.chmod(0o755)
    download = tmp_path / archive
    if archive.endswith(".zip"):
        with zipfile.ZipFile(download, "w") as packed:
            packed.write(built, built.name)
    else:
        with tarfile.open(download, "w:gz") as packed:
            packed.add(built, built.name)
    windows = tmp_path / "Windows" / "System32"
    windows.mkdir(parents=True)
    manifest = json.dumps({"version": "9.9.9", "url": f"https://dl.example/{archive}", "archive": archive,
                           "checksums_url": "https://dl.example/SHA256SUMS"})
    digest = hashlib.sha256(download.read_bytes()).hexdigest()
    (bin_dir / "uname").unlink()
    (bin_dir / "gzip").symlink_to(shutil.which("gzip"))
    real_tar = shutil.which("tar")
    for path, body in {
        bin_dir / "uname": f'[ "$1" = -m ] && echo x86_64 || echo {system}',
        bin_dir / "sha256sum": f"""exec "{sys.executable}" -c 'import hashlib, sys
print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' "$1\"""",
        bin_dir / "curl": f"""out=""
while [ $# -gt 0 ]; do case "$1" in -o) out=$2; shift ;; esac; shift; done
case "$out" in "") printf '%s' '{manifest}' ;; /*) exit 23 ;;
  SHA256SUMS) echo "{digest}  {archive}" >"$out" ;; *) cp "{download}" "$out" ;; esac""",
        bin_dir / "tar": f"""case "$*" in *.zip*) exit 2 ;; -xozf*) exec "{real_tar}" "$@" ;; esac
echo "tar: Cannot change ownership" >&2; exit 2""",
        windows / "tar.exe": f"""case "$1 $2" in "-xf /"*) exit 1 ;; "-xf "*) exec "{sys.executable}" -m zipfile -e "$2" . ;; esac
exit 1""",
    }.items():
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)
    script = (await clients.get("/install.sh?channel=beta")).text
    code, _ = _run(script, tmp_path, bin_dir, SYSTEMROOT=str(windows.parent), TREG_TELEMETRY="0")
    assert code == 0 and (tmp_path / "home" / ".local" / "bin" / built.name).exists()
