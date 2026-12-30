"""`treg skill bootstrap` and `treg update` bring the agents' skill copies to the ones the binary
carries; the background update never touches them. The frozen Python CLI downloads its skills, so
these run the Go CLI alone."""
from __future__ import annotations

import hashlib
import json
import os

import pytest

from .agent_sandbox import machine, run_in
from .cli_go_harness import ROOT, Canned

AGENTS = (".claude", ".cursor", ".codex")
CARRIED = ROOT / "cli" / "internal" / "skills" / "files"
OTHERS = sorted(p.name for p in CARRIED.iterdir() if p.name != "treg")


class Box:
    """One machine with three agents, and a registry with no newer CLI and no skill to serve."""

    def __init__(self, tmp_path, fake, go_bin):
        self.fake, self.go_bin = fake, go_bin
        self.m = machine(tmp_path, "go", registry=fake.url)
        self.m.mkdirs(*AGENTS)
        fake.route("/cli/latest", Canned(404, {}, b"{}"))

    def run(self, *argv, **env):
        return run_in(self.m, [str(self.go_bin)], list(argv), env=env)

    def path(self, agent: str, name: str = "treg"):
        return self.m.home / agent / "skills" / name / "SKILL.md"

    def carried(self, name: str = "treg") -> str:
        return (CARRIED / name / "SKILL.md").read_text().replace("{BASE}", self.fake.url)

    def old(self, name: str = "treg") -> str:
        return f"---\nname: {name}\ndescription: d\n---\nold {self.fake.url}/llms.txt\n"

    def current(self, agent: str, name: str = "treg") -> bool:
        p = self.path(agent, name)
        return p.exists() and p.read_text() == self.carried(name)

    def age(self, *names: str) -> None:
        """Every copy as an earlier CLI left it: older text, recorded as treg's own."""
        record = self.m.home / ".treg" / "skills.json"
        ledger = json.loads(record.read_text())
        for path in ledger:
            for name in names:
                if path.endswith(f"/{name}/SKILL.md") and os.path.exists(path):
                    with open(path, "w") as f:
                        f.write(self.old(name))
                    ledger[path] = hashlib.sha256(self.old(name).encode()).hexdigest()
        record.write_text(json.dumps(ledger))

    def backups(self) -> list[str]:
        return [p.read_text() for p in (self.m.home / ".treg" / "skill-backups").glob("*.md")]


@pytest.fixture
def box(tmp_path, fake, go_bin):
    return Box(tmp_path, fake, go_bin)


def test_an_install_says_where_it_wrote(box):
    r = box.run("skill", "bootstrap")
    assert r.code == 0 and all(box.current(a) for a in AGENTS)
    assert r.text == ("✓ treg skill: Claude Code, Cursor, Codex\n"
                      f"More skills: {', '.join(OTHERS)} (treg skill bootstrap --skills <name>)\n")
    r = box.run("skill", "bootstrap", "--skills", "treg,recruit")
    assert r.code == 0 and box.current(".codex", "recruit")
    assert r.text == ("✓ treg skill: Claude Code, Cursor, Codex (already current)\n"
                      "✓ recruit: Claude Code, Cursor, Codex\n")


def test_an_update_that_finds_no_newer_cli_still_updates_the_skills(box):
    box.run("skill", "bootstrap", "--skills", "recruit")
    box.age("treg", "recruit")
    r = box.run("update")
    assert r.code == 0, r
    assert all(box.current(a) and box.current(a, "recruit") for a in AGENTS)
    assert not box.path(".claude", "web-access").exists()
    assert box.backups() == []
    assert "✓ treg skill: updated in Claude Code, Cursor, Codex\n" in r.text
    assert box.run("update").text.endswith("✓ treg skill: Claude Code, Cursor, Codex (already current)\n")


@pytest.mark.parametrize("argv, env", [
    (["__update"], {}),
    # What a CLI that still refreshed skills daily runs on the binary it just installed.
    (["skill", "bootstrap"], {"TREG_SKILL_TRIGGER": "daily"})])
def test_the_background_update_never_touches_a_skill(box, argv, env):
    box.run("skill", "bootstrap", "--skills", "recruit")
    box.age("treg", "recruit")
    box.m.mkdirs(".gemini")
    before = {p: p.read_text() for p in box.m.home.rglob("SKILL.md")}
    r = box.run(*argv, **env)
    assert r.code == 0 and r.out == b"" and r.err == ""
    assert {p: p.read_text() for p in box.m.home.rglob("SKILL.md")} == before


def test_an_install_and_an_update_read_no_skill_from_the_registry(box):
    box.run("skill", "bootstrap", "--skills", "all")
    box.run("update")
    assert all(box.current(".claude", name) for name in ("treg", *OTHERS))
    assert not [r for r in box.fake.seen if "skill" in r.path]


def test_an_edited_treg_skill_is_saved_then_replaced(box):
    box.run("skill", "bootstrap")
    box.path(".claude").write_text("my edits\n")
    r = box.run("update")
    assert r.code == 0 and box.current(".claude")
    assert box.backups() == ["my edits\n"]
    assert "✓ treg skill: updated in Claude Code\n  The previous copy for Claude Code was saved to ~/.treg/skill-backups/treg-" in r.text
    box.path(".claude").write_text("my edits\n")
    box.run("update")
    assert box.backups() == ["my edits\n"]


def test_an_edited_optional_skill_is_saved_then_replaced(box):
    box.run("skill", "bootstrap", "--skills", "recruit")
    box.path(".claude", "recruit").write_text("my edits\n")
    r = box.run("update")
    assert r.code == 0 and box.current(".claude", "recruit") and box.backups() == ["my edits\n"]
    assert "✓ recruit: updated in Claude Code\n  The previous copy for Claude Code was saved to " in r.text


def test_a_skill_of_the_same_name_from_elsewhere_is_left_alone(box):
    box.m.write(".claude/skills/recruit/SKILL.md", "---\nname: recruit\n---\nmine\n")
    r = box.run("skill", "bootstrap")
    assert "kept" not in r.text
    r = box.run("skill", "bootstrap", "--skills", "recruit")
    assert "- recruit: kept your own copy in Claude Code" in r.text
    box.run("update")
    assert box.path(".claude", "recruit").read_text().endswith("mine\n")
    assert box.run("skill", "bootstrap", "--skills", "recruit", "--force").code == 0
    assert box.current(".claude", "recruit") and len(box.backups()) == 1


def test_a_copy_another_installer_wrote_is_adopted(box):
    """`npx skills add` keeps one copy and links to it, and leaves no record in treg's ledger."""
    old = box.old("recruit")
    kept = box.m.write(".agents/skills/recruit/SKILL.md", old)
    box.m.write(".agents/skills/recruit/.DS_Store", "")
    box.m.mkdirs(".claude/skills")
    link = box.m.home / ".claude/skills/recruit"
    link.symlink_to(kept.parent)
    assert box.run("update").code == 0
    assert link.is_symlink() and box.current(".claude", "recruit") and box.backups() == [old]


def test_an_update_respects_a_removed_skill_and_an_install_restores_it(box):
    box.run("skill", "bootstrap")
    box.path(".cursor").unlink()
    box.path(".cursor").parent.rmdir()
    assert box.run("update").code == 0 and not box.path(".cursor").exists()
    box.run("skill", "bootstrap")
    assert box.current(".cursor")


def test_an_update_respects_a_removed_link_to_a_shared_copy(box):
    shared = box.m.write(".agents/skills/treg/SKILL.md", box.old())
    for agent in (".claude", ".cursor", ".codex"):
        box.m.mkdirs(f"{agent}/skills")
        box.path(agent).parent.symlink_to(shared.parent)
    box.run("update")
    assert box.current(".claude")
    box.path(".claude").parent.unlink()
    box.run("update")
    assert not box.path(".claude").exists() and box.current(".cursor")


def test_an_update_reaches_an_agent_installed_later(box):
    box.run("skill", "bootstrap")
    box.m.mkdirs(".gemini")
    box.run("update")
    assert box.current(".gemini")


def test_an_update_installs_nothing_where_the_skill_was_never_wanted(box):
    assert box.run("update").code == 0
    assert not list(box.m.home.glob(".*/skills"))


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs a folder this user cannot write")
def test_one_folder_that_cannot_be_written_leaves_the_rest_done(box):
    box.run("skill", "bootstrap")
    box.age("treg")
    locked = box.path(".claude").parent
    locked.chmod(0o555)
    try:
        r = box.run("update")
    finally:
        locked.chmod(0o755)
    assert r.code == 1 and box.path(".claude").read_text() == box.old()
    assert box.current(".cursor") and box.current(".codex")
    assert "✗ treg skill: Claude Code - cannot write ~/.claude/skills/treg/SKILL.md (permission denied)" in r.text
    assert "To retry: treg skill bootstrap\n" in r.text
    assert sorted(p.name for p in locked.iterdir()) == ["SKILL.md"]


def test_a_dangling_link_is_replaced_and_a_dangling_skills_folder_is_reported(box):
    box.m.mkdirs(".claude/skills")
    (box.m.home / ".claude/skills/treg").symlink_to(box.m.home / "gone")
    (box.m.home / ".cursor/skills").symlink_to(box.m.home / "gone")
    r = box.run("skill", "bootstrap")
    assert r.code == 1 and box.current(".claude") and box.current(".codex")
    assert "Cursor - cannot write ~/.cursor/skills/treg/SKILL.md (a link to a folder that does not exist)" in r.text


def test_a_skill_that_does_not_exist_fails_the_command(box):
    r = box.run("skill", "bootstrap", "--skills", "nope,recruit")
    assert r.code == 1 and box.current(".claude", "recruit")
    rest = ", ".join(n for n in OTHERS if n != "recruit")
    assert f"✗ Not a skill this treg carries: nope\nMore skills: {rest} (" in r.text


def test_json_reports_each_outcome(box):
    box.run("skill", "bootstrap")
    box.path(".claude").write_text("my edits\n")
    r = box.run("--json", "skill", "bootstrap", "--skills", "recruit,zzz")
    body = json.loads(r.out)
    assert r.code == 1
    assert (body["installed"], body["locations"], body["unknown"]) == (["treg", "recruit"], 3, ["zzz"])
    assert len(body["backups"]) == 1 and body["failed"] == body["failures"] == body["skipped"] == []
    assert [a["name"] for a in body["available"]] == [n for n in OTHERS if n != "recruit"]
    assert all(a["summary"] for a in body["available"])


def test_a_pass_records_counts_and_skill_names_only(box):
    box.run("skill", "bootstrap", "--skills", "recruit", TREG_TELEMETRY="1")
    queue = box.m.home / ".treg" / "telemetry-queue.jsonl"
    (event,) = [e for e in map(json.loads, queue.read_text().splitlines()) if e["event"] == "cli_skills_synced"]
    p = event["properties"]
    assert (p["trigger"], p["outcome"], p["skills"], p["installed"], p["failed"]) == ("install", "ok", "treg,recruit", 6, 0)
    assert str(box.m.home) not in json.dumps(p)


def test_the_spending_limit_is_written_into_installed_copies_and_stays(box):
    box.run("skill", "bootstrap", "--skills", "recruit")
    box.path(".codex").unlink()
    r = box.run("config", "--ask-above", "0.05")
    assert r.code == 0 and "treg skill: updated in Claude Code, Cursor" in r.err
    assert not box.path(".codex").exists() and box.backups() == []
    assert box.current(".claude", "recruit")
    box.run("update")
    box.run("skill", "bootstrap")
    for agent in AGENTS:
        text = box.path(agent).read_text()
        assert "Before any call over $0.05 " in text and "price of $0.05 or less" in text
    r = box.run("config", "--ask-above", "0.01")
    assert r.code == 0 and all(box.current(a) for a in AGENTS)


def test_the_spending_limit_saves_an_edited_copy_and_installs_nothing(box):
    r = box.run("config", "--ask-above", "0")
    assert r.code == 0 and "treg skill" not in r.err and not box.path(".claude").exists()
    box.run("skill", "bootstrap")
    assert "Before any call over $0 " in box.path(".claude").read_text()
    edited = box.path(".claude").read_text() + "my note\n"
    box.path(".claude").write_text(edited)
    r = box.run("config", "--ask-above", "0.2")
    assert r.code == 0 and box.backups() == [edited] and "was saved to" in r.err
    assert "Before any call over $0.2 " in box.path(".claude").read_text()


def test_a_project_copy_keeps_the_default_limit(box):
    box.run("config", "--ask-above", "0.05")
    project = box.m.home / "project"
    project.mkdir()
    run_in(box.m, [str(box.go_bin)], ["skill", "bootstrap", "--project"], cwd=project)
    copies = list(project.rglob("treg/SKILL.md"))
    assert copies and all(p.read_text() == box.carried() for p in copies)


def test_the_spending_limit_leaves_a_copy_from_elsewhere_alone(box):
    store = (ROOT / "plugins" / "clawhub" / "skills" / "treg" / "SKILL.md").read_text()
    box.path(".claude").parent.mkdir(parents=True)
    box.path(".claude").write_text(store)
    r = box.run("config", "--ask-above", "0.05")
    assert r.code == 0 and "kept your own copy in Claude Code" in r.err
    assert box.path(".claude").read_text() == store
