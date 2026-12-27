---
title: Public skills - a skill site's list in search and get
status: shipped
sources:
  - src/treg/domain/public_skills.py
  - src/treg/application/public_skills.py
  - src/treg/routers/catalog.py
  - src/treg/routers/views/catalog.py
  - src/treg/mcp.py
  - src/treg/application/call/resolve.py
related: [catalog, find]
updated: 2026-12-25
---

# Public skills

A public skill is a SKILL.md for one whole job, published on a skill site this repository does not
hold. `TREG_PUBLIC_SKILLS_URL` names that site's `/skills/index.json`; empty, the default, turns
everything here off. A team's own uploaded skills are a separate thing, called **team skills**.

- **In memory only.** Each worker holds the list and every SKILL.md (`application/public_skills.py`),
  so no request waits on the site or holds a database connection for it. A failed read keeps the last
  copy; a successful one replaces it, so unlisting a skill on the site removes it here. SKILL.md is
  read only from the index's own origin.
- **Search names at most one**, in its own `skill` field before `results`, never as a row: an agent
  calls rows. The match is not scored. The site publishes phrases for each skill (its name and title
  are not among them), and a query matches when every word of one phrase starts one of its words.
  Only an agent's search (`engine=agent`, MCP) carries it, without `free`, `sort` or
  `added_within_days`.
- **MCP clients are told what `skill` is** only while there is a list: the rule is added to the
  instructions and to `catalog_search` as they are served (`_PublicSkillsNote`), and `next` opens with it.
- **`get <name>`** answers `{"skill": ...}` with the SKILL.md as written. A catalog id wins over a skill
  of the same name; skill names have no dot, hub tool and job ids do.
- **`call <name>`** stays a miss that says to read the skill with `get`. A team's own tool of that name
  is called as usual.
- `catalog_search_called.skill_matched` is the skill a search's words fit and `skill_shown` the one its
  answer named; `catalog_get_called` has `kind=skill` and the skill's name as `endpoint_id`.
- **The `public_skill` output experiment** ([data model](data-model.md)) leaves the skill out of the
  answer in its `hidden` arm. Compare arms over callers with a `skill_matched`: they are the only ones
  whose answers differ. `get` and what MCP clients are told about `skill` are the same in both arms.
