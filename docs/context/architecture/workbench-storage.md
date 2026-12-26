---
title: Workbench table storage
status: foundational
sources:
  - src/treg/models.py
  - src/treg/alembic/versions/0077_workbench_table_metadata.py
  - src/treg/domain/governance/teams.py
  - tests/test_workbench_table_schema.py
related:
  - architecture/import-boundaries.md
---

# Workbench table storage

Schema only: nothing provisions team databases, connects to them or serves tables yet.

## Management metadata (`TeamDatabase`, `TableDoc`)

- **No database foreign keys, on purpose.** Creating these tables must not take foreign-key locks on
  the existing `org` table (`test_workbench_table_schema.py` holds an Org update open during the
  upgrade). Ownership checks are the application's job; an unchecked database id is not
  authorization.
- `connection_ref` is an opaque reference to trusted configuration; never store tokens here.
- `TeamDatabase.database_generation` fences a replaced or restored database; it is not a schema
  revision. `TableDoc.database_generation` is the generation in which the physical table was last
  verified: null until verification, and it must not follow the database's generation on restore. A
  table is usable only when both records are ready and the generations match.
- Physical table names are lowercase `[a-z_][a-z0-9_]*`, never `sqlite_`-prefixed, so uniqueness agrees
  with Turso's case-insensitive identifiers; DDL must still quote them.
- Team deletion removes `TableDoc` before `TeamDatabase` through `ORG_SCOPED_MODELS`; it does not touch
  remote databases, so remote cleanup must exist before provisioning is enabled.
