"""`user_notice`: the one rule stays word for word where agents read it."""
from pathlib import Path

import pytest
from treg import user_notice

ROOT = Path(__file__).resolve().parents[1]
# Every skill built from skill.md; antigravity and treg-claude carry their own MCP-only skills.
SKILLS = [ROOT / "src/treg/web/skill.md", ROOT / "skills/treg/SKILL.md", ROOT / "dsh/skills/treg/SKILL.md",
          *sorted(p for p in ROOT.glob("plugins/*/skills/treg/SKILL.md")
                  if p.parts[-4] not in ("antigravity", "treg-claude"))]


async def test_team_mcp_states_the_rule_in_its_instructions_and_on_call():
    from treg import mcp as mcp_mod
    from treg.mcp import mcp

    # OpenAI's clients lose the review and mark sentence, not this one.
    assert mcp.instructions.endswith(user_notice.RULE) and mcp_mod._OPENAI_INSTRUCTIONS.endswith(user_notice.RULE)
    tools = {t.name: t for t in await mcp.list_tools()}
    assert user_notice.RULE in tools["call"].description


@pytest.mark.parametrize("skill", SKILLS, ids=lambda p: str(p.relative_to(ROOT)))
def test_every_shipped_skill_carries_the_rule(skill):
    assert user_notice.RULE in skill.read_text().replace("\n", " "), "run scripts/build_plugin.py"
