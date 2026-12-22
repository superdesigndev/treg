"""The official treg skill: served {BASE}-templated at GET /skill.md and indexed at
/.well-known/skills/."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml


async def test_skill_md_served_and_templated(clients):
    r = await clients.get("/skill.md")
    assert r.status_code == 200
    body = r.text
    assert body.startswith("---") and "name: treg" in body  # loadable skill frontmatter
    assert "{BASE}" not in body                                        # fully templated
    # A marketplace build swaps the parts marked `<!--store:NAME-->`; the served page keeps them.
    assert "<!--store:" not in body and "<!--/store:" not in body
    assert "Call at the listed price without asking" in body
    assert "Pending -> `task_status`. Lost, truncated or omitted -> `call_result`." in body


async def test_skill_md_explains_priced_mcp_templates_and_budget(clients):
    result = await clients.get("/skill.md")
    body = " ".join(result.text.split())
    for phrase in ("`call_template` directly with `call`", "`usd_per_call` is fixed",
                   "cap spend with `max_cost_usd`", "`catalog_get` when the row has no template",
                   "`price_varies` is true", "optional parameters or the full provider ranking",
                   "`usd_range` shows a price span", "before any call over $0.01 or a batch loop",
                   "Choose tools independently of `daily_free`"):
        assert phrase.lower() in body.lower()
    assert "agree on the expected total" in body


@pytest.mark.parametrize("path", ["/llms.txt", "/skill.md", "/routing.md"])
async def test_the_documents_say_which_route_a_bare_id_runs_and_how_to_pick_the_other(clients, monkeypatch, path):
    """An agent that calls from a document alone sees no search row or catalog entry to tell it."""
    from treg import call_variant
    from treg.routers import web
    monkeypatch.setattr(web, "routed_discovery_on", lambda: True)
    body = " ".join((await clients.get(path)).text.split())
    default = call_variant.NAMES[call_variant.DEFAULT_ROUTE].split()[-1]
    assert re.search(rf"(bare id|id alone|with no suffix) runs (Treg Router )?{default}\b", body), path
    for other in call_variant.offered_routes():
        assert f":{other}`" in body, (path, other)


def test_no_guide_shows_the_verify_header_on_a_bare_email_find():
    """The bare id runs Pro, whose strict check any `X-Treg-Route-Verify` the caller sends replaces."""
    repo = Path(__file__).resolve().parent.parent
    guides = [repo / "USAGE.md", *(repo / "src/treg/web").rglob("*.md"), *(repo / "plugins").rglob("*.md")]
    shown = [(str(g.relative_to(repo)), m[0]) for g in guides for m in re.finditer(
        r"treg call treg\.people\.email\.find(?:\.personal)? (?:[^\n]*\\\n)*[^\n]*", g.read_text(encoding="utf-8"))]
    assert shown and not [x for x in shown if "Route-Verify" in x[1]]


async def test_well_known_skills_index_advertises_the_skill(clients):
    """The agentskills.io convention: a host that serves this is itself a skill source, so treg can
    be installed from treg.to with no directory and no review queue in between."""
    r = await clients.get("/.well-known/skills/index.json")
    assert r.status_code == 200
    skills = r.json()["skills"]
    entry = skills[0]
    assert entry["name"] == "treg"
    assert entry["files"] == ["SKILL.md"]
    assert entry["description"], "the description is what registries index on"
    # It is read from the skill's own frontmatter at request time; a copy hard-coded in api.py
    # would be caught the moment the two disagree.
    served = await clients.get("/skill.md")
    assert f"description: {entry['description']}" in served.text
    # The installer offers the others to the human in one line each; a trigger description is no pitch.
    assert len(skills) > 1 and all(s.get("summary") for s in skills[1:])


async def test_well_known_skill_md_matches_the_canonical_one(clients):
    """The index promises this exact path. It must serve the SAME skill as /skill.md: a second copy
    that drifts is the whole failure mode the generated plugins exist to avoid."""
    r = await clients.get("/.well-known/skills/treg/SKILL.md")
    assert r.status_code == 200
    assert "{BASE}" not in r.text                    # templated to the serving host, like /skill.md
    canonical = await clients.get("/skill.md")
    assert r.text == canonical.text


_PUBLIC_SKILL_PATH = {"make-ugc": "/skills/ugc/SKILL.md"}


async def test_every_indexed_skill_is_served_and_advertised(clients):
    """Each skill the index promises is served at its well-known path and at its public URL, the
    same file, templated to the serving host, with the description the index advertises."""
    skills = (await clients.get("/.well-known/skills/index.json")).json()["skills"][1:]
    for idx in skills:
        name = idx["name"]
        r = await clients.get(_PUBLIC_SKILL_PATH.get(name, f"/skills/{name}/SKILL.md"))
        assert r.status_code == 200 and r.text.startswith(f"---\nname: {name}"), name
        assert "{BASE}" not in r.text, name
        wk = await clients.get(f"/.well-known/skills/{name}/SKILL.md")
        assert wk.text == r.text, name
        assert f"description: {idx['description']}" in r.text, name


async def test_doomscroll_skill_carries_a_working_merge_script(clients, tmp_path):
    """Every install channel ships SKILL.md alone, so the script travels inside it, and it runs."""
    import subprocess
    import sys
    r = await clients.get("/skills/doomscroll/SKILL.md")
    assert r.status_code == 200
    script = tmp_path / "doomscroll.py"
    script.write_text(r.text.split("```python\n", 1)[1].split("\n```", 1)[0])
    run = subprocess.run([sys.executable, "-I", str(script), "--selftest"], capture_output=True, text=True)
    assert run.returncode == 0 and run.stdout.strip() == "ok", run.stderr


async def test_web_access_landing_page_installs_the_skill(clients):
    """The /web-access launch page is served with its placeholders filled and points at the skill it sells."""
    r = await clients.get("/web-access")
    assert r.status_code == 200 and "{BASE}" not in r.text
    assert "npx skills add superdesigndev/treg --skill web-access" in r.text
    assert "/web-arena/api/leaderboard" in r.text


async def test_doomscroll_landing_page_installs_the_skill(clients):
    """The /doomscroll page is served with its placeholders filled and points at the skill it sells."""
    r = await clients.get("/doomscroll")
    assert r.status_code == 200 and "{BASE}" not in r.text and "{ENDPOINTS}" not in r.text
    assert "npx skills add superdesigndev/treg --skill doomscroll" in r.text
    assert "/app?ref=doomscroll" in r.text and 'rel="canonical" href="https://treg.to/doomscroll"' in r.text


async def test_opt_in_skills_are_served_but_not_indexed(clients):
    """Served by URL with their placeholders filled (a page's prompt points agents at them), but kept
    out of the index so install.sh never installs them unasked: several spend real money per run."""
    indexed = [s["name"] for s in (await clients.get("/.well-known/skills/index.json")).json()["skills"]]
    for name in ("rea-growth", "rea-marketing", "rea-seo", "ai-ugc-video", "jev-memory"):
        r = await clients.get(f"/skills/{name}/SKILL.md")
        assert r.status_code == 200, name
        assert yaml.safe_load(r.text.split("---\n", 2)[1])["name"] == name
        assert "{BASE}" not in r.text, name
        assert name not in indexed


async def test_jev_memory_skill_points_at_the_mod_in_the_repo(clients):
    """The skill points at the Claude Code memory mod in the repo, so that folder has to exist where
    the skill says it is."""
    r = await clients.get("/skills/jev-memory/SKILL.md")
    repo = Path(__file__).resolve().parent.parent
    mod = repo / "examples" / "claude-code-mods"
    assert "examples/claude-code-mods/jev-memory" in r.text
    assert (mod / "jev-memory" / ".claude-plugin" / "plugin.json").is_file()
    market = json.loads((mod / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
    assert f"jev-memory@{market['name']}" in r.text
    assert [p["source"] for p in market["plugins"]] == ["./jev-memory"]


def test_served_skills_name_only_endpoints_that_exist():
    """Several skills name endpoint ids step by step, so an agent calls them as written. A renamed or
    retired row would send it to a 404 mid-run, after money is spent on earlier steps; this fails first."""
    from treg.domain.catalog import store as catalog_store

    endpoints = catalog_store.load().endpoints
    ids, providers = {e["id"] for e in endpoints}, {e["provider"] for e in endpoints}
    skills = sorted((Path(__file__).resolve().parent.parent / "src/treg/web/skills").glob("*/SKILL.md"))
    named = {p.parent.name: {token for token in re.findall(r"`([a-z0-9-]+(?:\.[a-z0-9_-]+)+)`", p.read_text(encoding="utf-8"))
                             if token.split(".")[0] in providers}
             for p in skills}
    assert len(named["rea-growth"]) > 20 and len(named["rea-marketing"]) > 20 and len(named["rea-seo"]) > 20 and len(named["ai-ugc-video"]) >= 8
    assert {name: sorted(n - ids) for name, n in named.items() if n - ids} == {}


async def test_recruit_landing_page_installs_the_skill(clients):
    """The /recruit launch page is served with its placeholders filled and points at the skill it sells."""
    r = await clients.get("/recruit")
    assert r.status_code == 200 and "{BASE}" not in r.text
    assert "npx skills add superdesigndev/treg --skill recruit" in r.text
    assert "/skills/recruit/SKILL.md" in r.text


async def test_review_analysis_skill_carries_a_working_helper_script(clients, tmp_path):
    """Every install channel ships SKILL.md alone, so review_analysis.py travels inside it and runs."""
    import subprocess
    import sys
    r = await clients.get("/skills/review-analysis/SKILL.md")
    assert r.status_code == 200
    script = tmp_path / "review_analysis.py"
    script.write_text(r.text.split("```python\n", 1)[1].split("\n```", 1)[0])
    run = subprocess.run([sys.executable, "-I", str(script), "--selftest"], capture_output=True, text=True)
    assert run.returncode == 0 and run.stdout.strip() == "ok", run.stderr


async def test_reviews_landing_page_installs_the_skill(clients):
    """The /reviews launch page is served with its placeholders filled and points at review-analysis."""
    r = await clients.get("/reviews")
    assert r.status_code == 200 and "{BASE}" not in r.text
    assert "npx skills add superdesigndev/treg --skill review-analysis" in r.text
    assert "/app?ref=reviews" in r.text
    assert 'rel="canonical" href="https://treg.to/reviews"' in r.text


REPO = Path(__file__).resolve().parents[1]
PUBLISHED_SKILLS = sorted(
    p
    for pattern in ("src/treg/web/skill.md", "src/treg/web/skills/*/SKILL.md", "skills/*/SKILL.md",
                    "plugin*/**/SKILL.md", "dsh/skills/*/SKILL.md")
    for p in REPO.glob(pattern)
)


@pytest.mark.parametrize("path", PUBLISHED_SKILLS, ids=lambda p: str(p.relative_to(REPO)))
def test_published_skill_frontmatter_is_valid_yaml(path):
    """skills.sh and Claude Code parse the frontmatter as YAML and silently skip a skill that fails."""
    fm = yaml.safe_load(path.read_text().split("---\n", 2)[1])
    assert isinstance(fm, dict) and isinstance(fm.get("name"), str) and isinstance(fm.get("description"), str)


def test_skill_md_carries_every_branch_and_points_to_the_rest():
    size = len((Path(__file__).resolve().parent.parent / "src/treg/web/skill.md").read_text(encoding="utf-8"))
    assert size <= 25_000, (
        f"skill.md is {size} chars, over its 25,000 budget; every agent reads it whole on each use. "
        "Move what only some readers need (one feature's options, a builder's setup) into a served "
        "document and leave a pointer that says when to read it."
    )
