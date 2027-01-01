"""Sign-in, identity and calls against a real registry, the Go CLI beside the Python CLI."""
from __future__ import annotations

import json
import re
import subprocess

import httpx

from .cli_go_harness import PYTHON_CLI, cli_env, normalize, run, same_stdout, write_config


def _pair(tmp_path, live, go_bin, argv, *, config=None, env=None, stdin=None):
    out = []
    for label, cli in (("py", PYTHON_CLI), ("go", [str(go_bin)])):
        home = tmp_path / label
        write_config(home, base_url=live.url, **(config or {}))
        out.append((home, run(cli + argv, home=home, env=env, stdin=stdin)))
    return out


def test_login_with_token_then_whoami(tmp_path, live, team, go_bin):
    (py_home, py), (go_home, go) = _pair(tmp_path, live, go_bin, ["login", "--token", team.token])
    assert (py.code, normalize(py.text)) == (go.code, normalize(go.text)), (py, go)
    py_cfg = json.loads((py_home / ".treg" / "config.json").read_text())
    go_cfg = json.loads((go_home / ".treg" / "config.json").read_text())
    assert py_cfg == go_cfg
    assert py_cfg["active_org"] == team.slug and py_cfg["token"] == team.token
    for argv in (["whoami"], ["--json", "whoami"], ["config"]):
        py2 = run(PYTHON_CLI + argv, home=py_home)
        go2 = run([str(go_bin)] + argv, home=go_home)
        if argv == ["config"]:  # the binary's own settings
            shown = json.loads(go2.out)
            assert (shown.pop("ask_above_usd"), shown.pop("telemetry")) == (None, None)
            assert (py2.code, json.loads(py2.out)) == (go2.code, shown)
            continue
        assert py2.code == go2.code and same_stdout(py2, go2), (argv, py2, go2)


def test_login_rejected_token(tmp_path, live, go_bin):
    (_, py), (go_home, go) = _pair(tmp_path, live, go_bin, ["login", "--token", "not-a-token"])
    assert py.code == go.code == 1
    assert normalize(py.err) == normalize(go.err)
    assert json.loads((go_home / ".treg" / "config.json").read_text()).get("token") is None


def _email_login(cli, home, email, env=None):
    with subprocess.Popen(cli + ["login", "--email", email], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=cli_env(home, env), cwd=home) as proc:
        first = proc.stdout.readline().decode()
        assert "your code is" in first, first
        out, err = proc.communicate((first.rsplit(" ", 1)[1].strip() + "\n").encode(), timeout=60)
        return proc.returncode, out, err


def test_login_with_email_code(tmp_path, live, go_bin):
    configs = []
    for label, cli in (("py", PYTHON_CLI), ("go", [str(go_bin)])):
        email = f"{label}-otp@example.com"
        home = tmp_path / label
        write_config(home, base_url=live.url)
        code, out, err = _email_login(cli, home, email)
        assert code == 0, (label, out, err)
        # No team yet: the Python CLI printed "Active org: None", the Go CLI says how to get one.
        assert normalize(out.decode()).endswith("or accept an invite.\n"), (label, out)
        cfg = json.loads((home / ".treg" / "config.json").read_text())
        configs.append({k: v for k, v in cfg.items() if k not in ("token", "email")})
        assert cfg["identity"] is True and cfg["email"] == email
    assert configs[0] == configs[1]


def test_go_disabled_default_refuses_login_and_names_the_current_key(tmp_path, live, team, go_bin):
    disabled = live.signup("paused@example.com", "Paused Team")
    headers = {"X-Treg-Token": disabled.token}
    keys = f"/orgs/{disabled.org_id}/api-keys"
    default = next(k for k in live.http.get(keys, headers=headers).json() if k["kind"] == "default_human")
    live.http.post(f"{keys}/{default['id']}/disable", headers=headers).raise_for_status()
    cli = [str(go_bin)]
    path = tmp_path / ".treg" / "config.json"
    write_config(tmp_path, base_url=live.url, token=team.token, active_org=team.slug, identity=True)
    original = path.read_bytes()
    url = live.url + "/app#orgs/keys"
    override = {"TREG_TOKEN": team.token}
    rejected = run(cli + ["login", "--token", disabled.token], home=tmp_path, env=override)
    assert rejected.code == 1 and "disabled key" in rejected.err and url in rejected.err
    assert path.read_bytes() == original
    code, out, err = _email_login(cli, tmp_path, disabled.email, override)
    assert code == 1 and b"Logged in" not in out
    assert disabled.slug in err.decode() and "disabled" in err.decode() and url in err.decode()
    assert path.read_bytes() == original

    write_config(tmp_path, base_url=live.url, token=disabled.token, active_org=disabled.slug, identity=True)
    original = path.read_bytes()
    for argv in (["whoami"], ["balance"], ["org", "use", "beta"]):
        result = run(cli + argv, home=tmp_path)
        assert result.code == 1 and "disabled key" in result.err and url in result.err, result
        assert "could not switch to" not in result.err and "invalid/expired" not in result.err
        assert path.read_bytes() == original

    code, out, err = _email_login(cli, tmp_path, team.email, {"TREG_TOKEN": disabled.token})
    assert code == 0 and b"Logged in" in out, err
    saved = json.loads(path.read_bytes())
    assert saved["active_org"] == team.slug and saved["token"] == team.token


def test_go_switch_to_disabled_team_preserves_saved_key(tmp_path, live, go_bin):
    source = live.signup("switch@example.com", "Source Team")
    headers = {"X-Treg-Token": source.token}
    target = live.http.post("/orgs", json={"name": "Destination Team"}, headers=headers).json()
    keys = f"/orgs/{target['org_id']}/api-keys"
    headers = {"X-Treg-Token": target["token"]}
    default, = live.http.get(keys, headers=headers).json()
    live.http.post(f"{keys}/{default['id']}/disable", headers=headers).raise_for_status()

    write_config(tmp_path, base_url=live.url, token=source.token, active_org=source.slug, identity=True)
    path = tmp_path / ".treg" / "config.json"
    original = path.read_bytes()
    result = run([str(go_bin), "org", "use", target["org"]], home=tmp_path)
    assert result.code == 1 and "could not switch to" in result.err
    assert target["org"] in result.err and "disabled" in result.err
    assert live.url + "/app#orgs/keys" in result.err
    assert path.read_bytes() == original


def test_call_own_tool(tmp_path, live, team, go_bin, echo):
    config = {"token": team.token, "active_org": team.slug, "identity": True}
    for argv in (
        ["call", "echo", "v1/items", "-p", "q=a b", "-p", "q=2"],
        ["call", "echo", "v1/items", "--data", '{"x": "ü"}'],
        ["--json", "call", "echo", "v1/items"],
        ["call", "echo", "status/404"],
        ["call", "echo", "text"],
        ["call", "echo", "bytes"],
        ["call", "nope", "x"],
    ):
        (_, py), (_, go) = _pair(tmp_path, live, go_bin, argv, config=config)
        assert py.code == go.code, (argv, py, go)
        assert same_stdout(_scrub(py), _scrub(go)), (argv, py.out, go.out)
        assert _lines(py.err) == _lines(go.err), (argv, py.err, go.err)


def _scrub(r):
    """Each call has its own id."""
    return type(r)(r.code, re.sub(rb'"call_id": ?"[0-9a-f]+"', b'"call_id":"-"', r.out), r.err)


def _lines(err):
    return [line for line in normalize(err).splitlines() if "call id" not in line]


def test_go_fixed_keys_and_environment_are_isolated(tmp_path, live, team, go_bin):
    other = live.signup("isolation@example.com", "Isolated Keys")
    headers = {"X-Treg-Token": other.token}
    agents = f"/orgs/{other.org_id}/agents"
    agent = live.http.post(agents, headers=headers, json={"name": "worker", "role": "viewer"}).raise_for_status().json()
    key = live.http.post(f"/orgs/{other.org_id}/api-keys", headers=headers, json={"name": "extra"}).raise_for_status().json()
    cli = [str(go_bin)]
    write_config(tmp_path, base_url=live.url, token=team.token, active_org=team.slug, identity=True)
    path = tmp_path / ".treg" / "config.json"
    original = path.read_bytes()
    cursor = tmp_path / ".cursor" / "mcp.json"
    cursor.parent.mkdir()
    cursor.write_text("{}")
    for token in (key["secret"], agent["token"]):
        env = {"TREG_TOKEN": token, "PATH": ""}
        for argv in (["org", "agent-new", "unwanted", "--all-tools"], ["mcp", "install"]):
            result = run(cli + ["--org", team.slug, *argv], home=tmp_path, env=env)
            assert result.code == 1 and other.slug in result.err and team.slug in result.err
    assert cursor.read_text() == "{}"
    assert [a["name"] for a in live.http.get(agents, headers=headers).json()] == ["worker"]
    who = run(cli + ["--json", "whoami"], home=tmp_path, env={"TREG_TOKEN": agent["token"]})
    assert who.code == 0 and json.loads(who.out) == {
        "email": agent["email"], "team": other.slug, "role": "viewer", "registry": live.url,
    }
    env = {"TREG_TOKEN": other.token}
    assert run(cli + ["tool", "ls"], home=tmp_path, env=env).code == 0
    switch = run(cli + ["org", "use", other.slug], home=tmp_path, env=env)
    assert switch.code == 1 and "TREG_TOKEN" in switch.err
    created = run(cli + ["org", "create", "Environment Only"], home=tmp_path, env=env)
    assert created.code == 0 and "active team" not in created.err
    assert path.read_bytes() == original


def test_go_renamed_team_and_account_commands(tmp_path, live, go_bin):
    account = live.signup("rename@example.com", "Before Rename")
    cli = [str(go_bin)]
    write_config(tmp_path, base_url=live.url, token=account.token, active_org=account.slug, identity=True)
    path = tmp_path / ".treg" / "config.json"
    original = path.read_bytes()
    headers = {"X-Treg-Token": account.token}
    new = live.http.patch(f"/orgs/{account.org_id}", headers=headers, json={"slug": "after-rename"}).raise_for_status().json()["org"]
    listed = run(cli + ["org", "ls"], home=tmp_path)
    assert listed.code == 0 and listed.text.startswith(f"* {new} ") and "(active)" in listed.text
    once = run(cli + ["--org", account.slug, "org", "members"], home=tmp_path)
    assert once.code == 0 and account.email in once.text and path.read_bytes() == original
    switched = run(cli + ["org", "use", account.slug], home=tmp_path)
    assert switched.code == 0 and json.loads(path.read_bytes())["active_org"] == new
    created = run(cli + ["--org", "missing", "org", "create", "Another Team"], home=tmp_path)
    assert created.code == 0
    saved = json.loads(path.read_bytes())
    assert saved["active_org"] == json.loads(created.out)["org"] and saved["token"] == json.loads(created.out)["token"]
    assert run(cli + ["--org", "missing", "logout"], home=tmp_path).code == 0
    saved = json.loads(path.read_bytes())
    assert saved["token"] is None and saved["active_org"] is None


def test_go_email_login_targets_a_usable_team(tmp_path, live, go_bin):
    from .cli_go_live import ADMIN_TOKEN

    account = live.signup("selection@example.com", "First Choice")
    headers = {"X-Treg-Token": account.token}
    other = live.http.post("/orgs", headers=headers, json={"name": "Second Choice"}).raise_for_status().json()
    write_config(tmp_path, base_url=live.url)
    cli = [str(go_bin), "--org", other["org"]]
    path = tmp_path / ".treg" / "config.json"
    code, _, err = _email_login(cli, tmp_path, account.email)
    assert code == 0, err
    saved = path.read_bytes()
    assert json.loads(saved)["active_org"] == other["org"] and json.loads(saved)["token"] == other["token"]
    live.http.post(f"/admin/orgs/{other['org_id']}/suspend", headers={"X-Treg-Token": ADMIN_TOKEN},
                   json={"value": True}).raise_for_status()
    code, _, err = _email_login(cli, tmp_path, account.email)
    assert code == 1 and b"suspended" in err and path.read_bytes() == saved


def test_login_with_setup_code(tmp_path, live, team, go_bin):
    other = live.signup("setup-code@example.com", "Setup Code Team")

    def mint(who):
        with httpx.Client(base_url=live.url, headers={"Origin": live.url}) as browser:
            browser.post("/auth/email/verify", json={
                "email": who.email, "code": live.email_code(who.email)}).raise_for_status()
            minted = browser.post("/auth/setup-code", json={"org": who.slug})
            minted.raise_for_status()
            return minted.json()["code"]

    def login(*argv):
        return run([str(go_bin), "login", "--code", *argv], home=tmp_path)

    def saved():
        cfg = json.loads((tmp_path / ".treg" / "config.json").read_text())
        return cfg["email"], cfg["active_org"]

    write_config(tmp_path, base_url=live.url)
    code = mint(team)
    first = login(code)
    assert first.code == 0 and team.slug in first.text, first
    assert code not in first.text and json.loads((tmp_path / ".treg" / "config.json").read_text())["token"] not in first.text
    assert saved() == (team.email, team.slug)
    assert run([str(go_bin), "whoami"], home=tmp_path).code == 0

    again = login(code)
    assert again.code == 1 and "already used" in again.err and f"saved login: {team.email}" in again.err

    others = mint(other)
    refused = login(others)
    assert refused.code == 1 and "--replace" in refused.err and saved() == (team.email, team.slug)
    path = tmp_path / ".treg" / "config.json"
    path.write_text(json.dumps(json.loads(path.read_text()) | {"email": None}))
    assert "unknown account" in login(others).err and saved() == (None, team.slug)
    replaced = login(others, "--replace")
    assert replaced.code == 0 and saved() == (other.email, other.slug), replaced
