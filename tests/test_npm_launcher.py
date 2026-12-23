"""The npm launcher (packages/npm) as npm really installs it, against stand-in tregs on PATH.

Every node process a run starts is counted, and the one past MAX_NODES exits at once: a launcher
that starts itself again fails here instead of filling the machine.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1] / "packages" / "npm"
MAX_NODES = 20
LOOPED = 99

COUNT_NODES = f"""
const fs = require('node:fs');
fs.appendFileSync(process.env.NODES_LOG, process.pid + '\\n');
if (fs.readFileSync(process.env.NODES_LOG, 'utf8').split('\\n').length - 1 > {MAX_NODES}) process.exit({LOOPED});
if (process.env.FAKE_PLATFORM) Object.defineProperty(process, 'platform', {{ value: process.env.FAKE_PLATFORM }});
"""

REAL_TREG = """#!/bin/sh
printf '%s\\n' "$0" "$@"
"""

# The installer calls `treg` before and after it installs one, as install.sh does.
CURL = """#!/bin/sh
echo "$*" >> "$CURL_LOG"
cat "$INSTALLER"
"""
INSTALLER = """treg --version >/dev/null 2>&1
mkdir -p "$HOME/.local/bin"
cp "$REAL_TREG" "$HOME/.local/bin/treg"
treg config > "$HOME/configured"
"""


def _script(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)
    return path


@pytest.fixture(scope="module")
def installed(tmp_path_factory) -> dict[str, Path]:
    """The bin folders npm makes for `npx` (a project install) and for `npm install -g`."""
    if not shutil.which("npm"):
        pytest.skip("npm is not installed")
    root = tmp_path_factory.mktemp("npm")
    env = {**os.environ, "npm_config_cache": str(root / "cache"), "npm_config_offline": "true",
           "npm_config_audit": "false", "npm_config_fund": "false", "npm_config_update_notifier": "false"}

    def npm(*args: str) -> str:
        return subprocess.run(["npm", *args], cwd=root, env=env, check=True, timeout=60,
                              capture_output=True, text=True).stdout

    [packed] = json.loads(npm("pack", "--json", str(PACKAGE)))
    tarball = str(root / packed["filename"])
    npm("install", "--prefix", str(root / "npx"), tarball)
    npm("install", "--global", "--prefix", str(root / "global"), tarball)
    return {"npx": root / "npx" / "node_modules" / ".bin", "global": root / "global" / "bin"}


@pytest.fixture
def box(tmp_path, installed):
    return Box(tmp_path, installed)


class Box:
    def __init__(self, root: Path, installed: dict[str, Path]):
        self.root, self.npx, self.global_ = root, installed["npx"], installed["global"]
        self.home = root / "home"
        self.home.mkdir()
        tools = root / "tools"
        tools.mkdir()
        for tool in ("sh", "env", "which", "node", "cat", "cp", "mkdir", "sleep"):
            (tools / tool).symlink_to(shutil.which(tool))
        _script(tools / "curl", CURL)
        self.tools = tools
        self.real = _script(root / "real" / "treg", REAL_TREG)
        (root / "installer").write_text(INSTALLER)
        (root / "count.js").write_text(COUNT_NODES)
        self.nodes_log = root / "nodes"
        self.curl_log = root / "curl.log"

    def start(self, launcher: Path, *args: str, path: list[Path], **env: str) -> subprocess.Popen:
        return subprocess.Popen(
            [str(launcher / "treg"), *args], text=True, start_new_session=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={"PATH": os.pathsep.join(map(str, [*path, self.tools])), "HOME": str(self.home),
                 "NODE_OPTIONS": f"--require={self.root / 'count.js'}", "NODES_LOG": str(self.nodes_log),
                 "CURL_LOG": str(self.curl_log), "INSTALLER": str(self.root / "installer"),
                 "REAL_TREG": str(self.real), "TREG_BASE_URL": "https://treg.example", **env})

    def run(self, launcher: Path, *args: str, path: list[Path], stdin: str = "", **env: str):
        proc = self.start(launcher, *args, path=path, **env)
        try:
            out, err = proc.communicate(stdin, timeout=30)
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        assert proc.returncode != LOOPED, "the launcher started itself without end"
        return proc.returncode, out, err

    @property
    def nodes(self) -> int:
        return len(self.nodes_log.read_text().splitlines())


@pytest.mark.parametrize("launcher,order", [
    ("npx", ["npx", "real"]),
    ("npx", ["npx", "global_", "real"]),
    ("npx", ["real", "npx"]),
    ("global_", ["global_", "real"]),
    ("global_", ["real", "global_"]),
])
def test_the_launcher_runs_the_real_treg_wherever_it_is_on_path(box, launcher, order):
    dirs = {"npx": box.npx, "global_": box.global_, "real": box.real.parent}
    code, out, err = box.run(dirs[launcher], "call", "a b", "", "$HOME", "--x=*",
                             path=[dirs[name] for name in order])
    assert (code, out) == (0, f"{box.real}\ncall\na b\n\n$HOME\n--x=*\n"), err
    assert box.nodes == 1 and not box.curl_log.exists()


@pytest.mark.parametrize("launcher", ["npx", "global_"])
def test_without_a_treg_it_installs_once_and_runs_it(box, launcher):
    folder = getattr(box, launcher)
    code, out, err = box.run(folder, "login", path=[folder])
    treg = box.home / ".local" / "bin" / "treg"
    assert (code, out) == (0, f"{treg}\nlogin\n"), err
    assert box.curl_log.read_text() == "-fsSL https://treg.example/install.sh\n"
    # The installer's own `treg config` reached the treg it had just installed.
    assert (box.home / "configured").read_text() == f"{treg}\nconfig\n"


@pytest.mark.parametrize("installer,code,says", [
    ("exit 7\n", 7, "Automatic install failed"),
    ("", 1, "no treg was found"),
])
def test_an_install_that_gives_no_treg_is_an_error(box, installer, code, says):
    (box.root / "installer").write_text(installer)
    got, out, err = box.run(box.npx, "login", path=[box.npx])
    assert (got, out) == (code, "") and says in err
    assert len(box.curl_log.read_text().splitlines()) == 1


def test_a_pnpm_shim_of_this_package_is_passed_over(box):
    target = box.global_.parent / "lib" / "node_modules" / "@superdesign" / "treg" / "bin" / "treg.js"
    assert target.exists()
    pnpm = _script(box.root / "pnpm" / "treg", f'#!/bin/sh\nexec node "{target}" "$@"\n')
    code, out, err = box.run(box.npx, path=[pnpm.parent, box.real.parent])
    assert (code, out) == (0, f"{box.real}\n"), err
    assert box.nodes == 1


def test_a_shim_that_hides_the_launcher_gives_way_to_the_next_treg(box):
    # A version manager's shim names neither the package nor this file.
    shim = _script(box.root / "shims" / "treg", f'#!/bin/sh\nexec "{box.npx}/treg" "$@"\n')
    code, out, err = box.run(box.npx, "ls", path=[shim.parent, box.real.parent])
    assert (code, out) == (0, f"{box.real}\nls\n"), err


def test_a_chain_through_ever_new_shims_ends_in_an_error(box):
    for n in range(MAX_NODES):
        _script(box.root / "shims" / str(n) / "treg", f'#!/bin/sh\nexec "{box.npx}/treg" "$@"\n')
    code, out, err = box.run(box.npx, path=[box.root / "shims" / str(n) for n in range(MAX_NODES)])
    assert (code, out) == (1, "") and "keeps starting the npm launcher again" in err


def test_an_agent_started_by_treg_can_use_the_launcher_again(box):
    agent = _script(box.root / "agent" / "treg", f"""#!/bin/sh
[ "$1" = claude ] && exec "{box.npx}/treg" balance
echo "ran $1"
""")
    assert box.run(box.npx, "claude", path=[box.npx, agent.parent])[:2] == (0, "ran balance\n")


def test_windows_skips_npms_shims_and_explains_the_install(box):
    # The platform name is replaced; the file names are what npm writes on Windows.
    shims = box.root / "npm-windows"
    for name in ("treg", "treg.cmd", "treg.ps1"):
        _script(shims / name, "#!/bin/sh\necho shim\n")
    code, out, err = box.run(box.npx, path=[shims], FAKE_PLATFORM="win32")
    assert (code, out) == (1, "") and "irm https://treg.example/install.ps1 | iex" in err
    exe = _script(box.root / "real-windows" / "treg.exe", REAL_TREG)
    code, out, err = box.run(box.npx, "ls", path=[shims, exe.parent], FAKE_PLATFORM="win32")
    assert (code, out) == (0, f"{exe}\nls\n"), err


def test_stdin_and_the_exit_code_pass_through(box):
    _script(box.real, "#!/bin/sh\ncat\nexit 42\n")
    assert box.run(box.npx, path=[box.npx, box.real.parent], stdin="a\nb")[:2] == (42, "a\nb")


def test_a_treg_that_cannot_start_is_an_error(box):
    _script(box.real, "#!/no/such/python\n")
    code, _, err = box.run(box.npx, path=[box.real.parent])
    assert code == 1 and f"could not start {box.real}" in err


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_a_signal_reaches_treg_and_its_answer_comes_back(box, sig):
    _script(box.real, "#!/bin/sh\ntrap 'echo caught; exit 5' INT TERM HUP\necho ready\n"
                      "while :; do sleep 0.05; done\n")
    proc = box.start(box.npx, path=[box.real.parent])
    try:
        assert proc.stdout.readline() == "ready\n"
        proc.send_signal(sig)
        out, _ = proc.communicate(timeout=20)
        assert (proc.returncode, out) == (5, "caught\n")
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def test_a_treg_killed_by_a_signal_reports_it(box):
    _script(box.real, "#!/bin/sh\nkill -KILL $$\n")
    assert box.run(box.npx, path=[box.real.parent])[0] == 128 + signal.SIGKILL
