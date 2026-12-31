---
title: Public skills - a skill site's list in search and get
status: shipped
sources:
  - src/treg/domain/public_skills.py
  - src/treg/application/public_skills.py
  - src/treg/application/skill_suggestion.py
  - src/treg/alembic/versions/0181_org_public_skills_disabled.py
  - src/treg/routers/catalog.py
  - src/treg/routers/views/catalog.py
  - src/treg/mcp.py
  - src/treg/application/call/resolve.py
related: [catalog, find]
updated: 2026-12-31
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
  calls rows. The site publishes phrases for each skill (its name and title are not among them), and a
  query matches when every word of one phrase starts one of its words; this match is not scored.
  Only an agent's search (`engine=agent`, MCP) carries it, without `free`, `sort` or
  `added_within_days`.
- **The site decides which skills search may name.** A row with `searchable: false` is never named, by
  phrases or by the judge, and is not sent to the judge. The list, `get` and `call` treat it like any other.
- **A `task` lets the judge pick instead** (`application/skill_suggestion.py`), for a caller in the `task`
  arm of the `skill_pick` output experiment. For everyone else the phrases still pick, and the judge's
  choice is only recorded. A caller may add one
  sentence on its whole job: MCP's `task`, the CLI's `--task` (header `X-Treg-Task`, percent-encoded,
  because URLs reach access logs). The judge scores every searchable skill against it in a request of its
  own, beside the tool search; the best at `FITS_MIN` or more is named, and none is a final answer.
  With no judge key, past the caller's hourly cap (the search's limit, counted apart so a task never
  costs a caller its judged tools), or on a judge that fails or is late, the phrases are matched
  against the task, where one of three words or more may be missing. The search's `SearchLog` row
  keeps the task; no analytics event or log line may carry it.
- **MCP clients are told what `skill` is** only while there is a list: the rule is added to the
  instructions and to `catalog_search` as they are served (`_PublicSkillsNote`), and `next` opens with it.
  Without a list `catalog_search` does not offer `task`.
- **An agent that reads a skill is asked to name it and its page to the user**: on the CLI in the note beside the
  skill's text, over MCP in the rule. On the CLI, ask for it once the steps are *read*: with "if you follow
  them", agents that used only part of a skill said nothing.
- **`get <name>`** answers `{"skill": ...}` with the SKILL.md as written. A catalog id wins over a skill
  of the same name; skill names have no dot, hub tool and job ids do.
- **A team can turn them off** (`PATCH /orgs/{id}/settings {"public_skills": false}`, admins only;
  `Org.public_skills_disabled`): no search names one, a `task` is not sent to the judge, and `get <name>`
  is a 403 `public_skills_off`. `skill_matched` is then null, so such a team is in no arm's comparison.
  What MCP clients are told about `skill` does not change, and the open list and the skill site still show them.
- **`call <name>`** stays a miss that says to read the skill with `get`. A team's own tool of that name
  is called as usual.
- `catalog_search_called.skill_matched` is the skill a search picked, `skill_shown` the one its answer
  named, and `skill_by` what picked it (`query`, `judge`, or `task_words` when the judge did not answer).
  `task_given` says a task came; `skill_judged` and `skill_fit` are the judge's best skill and its score,
  also below `FITS_MIN` and also when the phrases picked (null: no answer);
  `catalog_get_called` has `kind=skill` and the skill's name as `endpoint_id`.
- **The `public_skill` output experiment** ([data model](data-model.md)) leaves the skill out of the
  answer in its `hidden` arm. Compare arms over callers with a `skill_matched`: they are the only ones
  whose answers differ. `get` and what MCP clients are told about `skill` are the same in both arms.
