---
name: tools-registry-context
description: Loads the docs/context design fragment for the tools-registry area you are working on (proxy, auth and secrets, money, catalog, API, CLI, the registry skill), or warms up a fresh session on the architecture. Accepts a focus query (`/tools-registry-context <area>`). `/tools-registry-context sync` checks the fragments a change touches before a push.
argument-hint: "[sync | <focus query>]"
metadata:
  internal: true  # repo tooling: hidden from `npx skills add superdesigndev/treg`
---

# tools-registry-context

Design docs are fragments under `docs/context/`, one per subsystem. Each names the source files it
covers in frontmatter `sources:`; `docs/context/README.md` is the generated index. A fragment holds
what the code cannot say: invariants, decisions, gotchas. Code and tests are the truth for
behavior; when a fragment disagrees with them, fix the fragment.

## Load (default)

- **Fresh session:** read `docs/context/README.md`, run `git log --oneline -15` and `git status`,
  then read the fragments they and the focus query point at. Give a short orientation.
- **Mid-task:** read only the fragments naming the file you are changing:
  `grep -rlF -- '- src/treg/<path>' docs/context`.

## Sync (`/tools-registry-context sync`, before a push)

1. `bash .agents/skills/tools-registry-context/scripts/drift.sh` lists the fragments naming the
   sources changed in `origin/main..HEAD` (pass another range as the first argument).
2. In each, fix what your change made false. Add a sentence only if the next person would otherwise
   change the code wrongly; leave the rest of the behavior to the code and tests.
3. Commit the fix with the code.

A fragment that starts or stops covering a file edits its `sources:`. A new, renamed or removed
fragment, or a changed `title` or `status`, needs
`python3 .agents/skills/tools-registry-context/scripts/build-index.py`; CI checks the index is
current.

## Fragment format

Frontmatter: `title`, `status`, `sources:` (repo-relative paths), `related:` (other fragments).
Categories are the subfolders, ordered in `fragments.config`. Cite grep-able symbols, never line
numbers. Plans and handoffs are not fragments.
