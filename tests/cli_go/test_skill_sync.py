"""`treg skill bootstrap`, `treg update` and the daily check bring the agents' skill copies to the
served version. The frozen Python CLI does less here, so these run the Go CLI alone."""
from __future__ import annotations

import json
import os

import pytest

from .agent_sandbox import machine, run_in
from .cli_go_harness import Canned

AGENTS = (".claude", ".cursor", ".codex")


def skill(url: str, name: str, body: str) -> str:
    return f"---\nname: {name}\ndescription: d\n---\n{body} {url}/llms.txt\n"


class Box:
    """One machine with three agents, and a registry serving treg and two other skills."""

    def __init__(self, tmp_path, fake, go_bin):
        self.fake, self.go_bin = fake, go_bin
        self.m = machine(tmp_path, "go", registry=fake.url)
        self.m.mkdirs(*AGENTS)
        fake.route("/.well-known/skills/index.json", Canned(200, {}, json.dumps({"skills": [
            {"name": "treg"}, {"name": "recruit", "summary": "r"}, {"name": "web-access", "summary": "w"}]}).encode()))
        fake.route("/cli/latest", Canned(404, {}, b"{}"))
        self.serve("v1")

    def serve(self, body: str) -> None:
        self.fake.route("/skill.md", Canned(200, {}, skill(self.fake.url, "treg", body).encode()))
        for name in ("recruit", "web-access"):
            self.fake.route(f"/.well-known/skills/{name}/SKILL.md",
                            Canned(200, {}, skill(self.fake.url, name, body).encode()))

    def run(self, *argv, **env):
        return run_in(self.m, [str(self.go_bin)], list(argv), env=env)

    def path(self, agent: str, name: str = "treg"):
        return self.m.home / agent / "skills" / name / "SKILL.md"

    def holds(self, agent: str, body: str, name: str = "treg") -> bool:
        p = self.path(agent, name)
        return p.exists() and p.read_text() == skill(self.fake.url, name, body)

    def backups(self) -> list[str]:
        return [p.read_text() for p in (self.m.home / ".treg" / "skill-backups").glob("*.md")]


@pytest.fixture
def box(tmp_path, fake, go_bin):
    return Box(tmp_path, fake, go_bin)


def test_an_install_says_where_it_wrote(box):
    r = box.run("skill", "bootstrap")
    assert r.code == 0 and all(box.holds(a, "v1") for a in AGENTS)
    assert r.text == ("✓ treg skill: Claude Code, Cursor, Codex\n"
                      "More skills: recruit, web-access (treg skill bootstrap --skills <name>)\n")
    r = box.run("skill", "bootstrap", "--skills", "treg,recruit")
    assert r.code == 0 and box.holds(".codex", "v1", "recruit")
    assert r.text == ("✓ treg skill: Claude Code, Cursor, Codex (already current)\n"
                      "✓ recruit: Claude Code, Cursor, Codex\n")


@pytest.mark.parametrize("argv", [["update"], ["__update"]])
def test_a_check_that_finds_no_newer_cli_still_refreshes_the_skills(box, argv):
    box.run("skill", "bootstrap", "--skills", "recruit")
    box.serve("v2")
    r = box.run(*argv)
    assert r.code == 0, r
    assert all(box.holds(a, "v2") and box.holds(a, "v2", "recruit") for a in AGENTS)
    assert not box.path(".claude", "web-access").exists()
    assert box.backups() == []
    if argv == ["__update"]:
        assert r.out == b"" and r.err == ""
    else:
        assert "✓ treg skill: updated in Claude Code, Cursor, Codex\n" in r.text
        assert box.run("update").text.endswith("✓ treg skill: Claude Code, Cursor, Codex (already current)\n")


def test_an_edited_treg_skill_is_saved_then_replaced(box):
    box.run("skill", "bootstrap")
    box.path(".claude").write_text("my edits\n")
    r = box.run("update")
    assert r.code == 0 and box.holds(".claude", "v1")
    assert box.backups() == ["my edits\n"]
    assert "✓ treg skill: updated in Claude Code\n  The previous copy for Claude Code was saved to ~/.treg/skill-backups/treg-" in r.text
    box.path(".claude").write_text("my edits\n")
    box.run("update")
    assert box.backups() == ["my edits\n"]


def test_an_edited_optional_skill_is_kept_until_forced(box):
    box.run("skill", "bootstrap", "--skills", "recruit")
    box.path(".claude", "recruit").write_text("my edits\n")
    box.serve("v2")
    for argv in (["update"], ["skill", "bootstrap", "--skills", "recruit"]):
        r = box.run(*argv)
        assert r.code == 0 and box.path(".claude", "recruit").read_text() == "my edits\n"
        assert box.holds(".cursor", "v2", "recruit")
        assert "- recruit: kept your own copy in Claude Code" in r.text
    assert box.run("skill", "bootstrap", "--skills", "recruit", "--force").code == 0
    assert box.holds(".claude", "v2", "recruit") and box.backups() == ["my edits\n"]


def test_a_skill_of_the_same_name_from_elsewhere_is_left_alone(box):
    box.m.write(".claude/skills/recruit/SKILL.md", "---\nname: recruit\n---\nmine\n")
    r = box.run("skill", "bootstrap")
    assert "kept" not in r.text
    r = box.run("skill", "bootstrap", "--skills", "recruit")
    assert "- recruit: kept your own copy in Claude Code" in r.text
    assert box.path(".claude", "recruit").read_text().endswith("mine\n")


def test_a_copy_another_installer_wrote_is_adopted(box):
    """`npx skills add` keeps one copy and links to it, and leaves no record in treg's ledger."""
    old = skill(box.fake.url, "recruit", "v0")
    kept = box.m.write(".agents/skills/recruit/SKILL.md", old)
    box.m.write(".agents/skills/recruit/.DS_Store", "")
    box.m.mkdirs(".claude/skills")
    link = box.m.home / ".claude/skills/recruit"
    link.symlink_to(kept.parent)
    assert box.run("update").code == 0
    assert link.is_symlink() and box.holds(".claude", "v1", "recruit") and box.backups() == [old]


def test_a_refresh_respects_a_removed_skill_and_an_install_restores_it(box):
    box.run("skill", "bootstrap")
    box.path(".cursor").unlink()
    box.path(".cursor").parent.rmdir()
    for argv in (["update"], ["__update"]):
        assert box.run(*argv).code == 0 and not box.path(".cursor").exists()
    box.run("skill", "bootstrap")
    assert box.holds(".cursor", "v1")


def test_a_refresh_respects_a_removed_link_to_a_shared_copy(box):
    shared = box.m.write(".agents/skills/treg/SKILL.md", skill(box.fake.url, "treg", "v0"))
    for agent in (".claude", ".cursor", ".codex"):
        box.m.mkdirs(f"{agent}/skills")
        box.path(agent).parent.symlink_to(shared.parent)
    box.run("update")
    assert box.holds(".claude", "v1")
    box.path(".claude").parent.unlink()
    box.run("__update")
    assert not box.path(".claude").exists() and box.holds(".cursor", "v1")


def test_a_refresh_reaches_an_agent_installed_later(box):
    box.run("skill", "bootstrap")
    box.m.mkdirs(".gemini")
    box.run("__update")
    assert box.holds(".gemini", "v1")


def test_a_refresh_installs_nothing_where_the_skill_was_never_wanted(box):
    assert box.run("update").code == 0
    assert not list(box.m.home.glob(".*/skills"))


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs a folder this user cannot write")
def test_one_folder_that_cannot_be_written_leaves_the_rest_done(box):
    box.run("skill", "bootstrap")
    box.serve("v2")
    locked = box.path(".claude").parent
    locked.chmod(0o555)
    try:
        r = box.run("update")
    finally:
        locked.chmod(0o755)
    assert r.code == 1 and box.holds(".claude", "v1") and box.holds(".cursor", "v2") and box.holds(".codex", "v2")
    assert "✗ treg skill: Claude Code - cannot write ~/.claude/skills/treg/SKILL.md (permission denied)" in r.text
    assert "To retry: treg skill bootstrap\n" in r.text
    assert sorted(p.name for p in locked.iterdir()) == ["SKILL.md"]


def test_a_dangling_link_is_replaced_and_a_dangling_skills_folder_is_reported(box):
    box.m.mkdirs(".claude/skills")
    (box.m.home / ".claude/skills/treg").symlink_to(box.m.home / "gone")
    (box.m.home / ".cursor/skills").symlink_to(box.m.home / "gone")
    r = box.run("skill", "bootstrap")
    assert r.code == 1 and box.holds(".claude", "v1") and box.holds(".codex", "v1")
    assert "Cursor - cannot write ~/.cursor/skills/treg/SKILL.md (a link to a folder that does not exist)" in r.text


def test_a_skill_that_cannot_be_had_fails_the_command(box):
    r = box.run("skill", "bootstrap", "--skills", "nope,recruit")
    assert r.code == 1 and box.holds(".claude", "v1", "recruit")
    assert "✗ Not a skill on this registry: nope\nMore skills: web-access" in r.text
    box.fake.route("/.well-known/skills/web-access/SKILL.md", Canned(500, {}, b""))
    r = box.run("skill", "bootstrap", "--skills", "web-access")
    assert r.code == 1 and "✗ web-access: could not download it\n" in r.text
    assert "To retry: treg skill bootstrap --skills web-access\n" in r.text


def test_a_page_that_is_not_the_skill_is_never_written(box):
    box.run("skill", "bootstrap")
    box.fake.route("/skill.md", Canned(200, {}, b"<html>sign in to this network</html>"))
    r = box.run("update")
    assert r.code == 1 and "answered without the treg skill" in r.err
    assert box.holds(".claude", "v1")


def test_an_unreadable_skill_list_still_refreshes_what_is_installed(box):
    box.run("skill", "bootstrap", "--skills", "recruit")
    box.serve("v2")
    box.fake.route("/.well-known/skills/index.json", Canned(500, {}, b""))
    assert box.run("update").code == 0 and box.holds(".claude", "v2", "recruit")
    r = box.run("skill", "bootstrap", "--skills", "recruit")
    assert r.code == 1 and "✗ Could not read the skill list" in r.text


def test_json_reports_each_outcome(box):
    box.run("skill", "bootstrap")
    box.path(".claude").write_text("my edits\n")
    r = box.run("--json", "skill", "bootstrap", "--skills", "recruit,zzz")
    body = json.loads(r.out)
    assert r.code == 1
    assert (body["installed"], body["locations"], body["unknown"]) == (["treg", "recruit"], 3, ["zzz"])
    assert len(body["backups"]) == 1 and body["failed"] == body["failures"] == body["skipped"] == []
    assert body["available"] == [{"name": "web-access", "summary": "w"}]


def test_a_pass_records_counts_and_skill_names_only(box):
    box.run("skill", "bootstrap", "--skills", "recruit", TREG_TELEMETRY="1")
    queue = box.m.home / ".treg" / "telemetry-queue.jsonl"
    (event,) = [e for e in map(json.loads, queue.read_text().splitlines()) if e["event"] == "cli_skills_synced"]
    p = event["properties"]
    assert (p["trigger"], p["outcome"], p["skills"], p["installed"], p["failed"]) == ("install", "ok", "treg,recruit", 6, 0)
    assert str(box.m.home) not in json.dumps(p)
