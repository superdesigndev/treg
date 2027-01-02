---
title: Running & deploying the server
status: shipped
sources:
  - pyproject.toml
  - hatch_build.py
  - scripts/build-dashboard.sh
  - scripts/build-web.sh
  - scripts/frontend-e2e-server.sh
  - src/treg/__main__.py
  - src/treg/bootstrap_sponsored.py
  - src/treg/maintenance.py
  - src/treg/alembic/env.py
  - src/treg/alembic/versions/0034_managed_api_keys.py
  - src/treg/alembic/versions/0035_default_key_generation.py
  - src/treg/alembic/versions/0036_activity_key_indexes.py
  - src/treg/worker.py
  - src/treg/application/db_watch.py
  - src/treg/web/selfhost.sh
  - src/treg/config.py
  - src/treg/infra/db.py
  - src/treg/infra/money_admission.py
  - scripts/bench_money_admission.py
  - scripts/bench_money_scaling.py
  - src/treg/email.py
  - src/treg/audit.py
  - scripts/dev-local.sh
  - deploy/render.example.yaml
related:
  - ops/capacity.md
  - architecture/data-model.md
  - architecture/ads-conversions.md
---

# Running & deploying

What every operator needs to run or self-host a registry. The hosted service's topology, live
settings, schedules and rollout state are private (`treg-internal`).

## Entry point (`__main__.py`)

`python -m treg upgrade` is the explicit release phase: `alembic upgrade head` for an empty or
stamped database, then the ordered, idempotent release tasks (never provisioning a local user). A
non-empty unstamped database is refused without writes: adoption ended with 0.14.x, so install
`tools-registry[server]==0.14.*`, run `python -m treg upgrade` there once, then continue. A database
stamped at a revision this build does not know is also refused, because an explicit upgrade may not
cross the rollback floor.

`python -m treg` runs the same upgrade phase, bootstraps the single local user when enabled, and
serves `treg.api:app` on `$PORT` (default 18790). On a database stamped at a revision this build
does not know (`maintenance.SchemaNewerThanBuild`) and that reads as a later revision of this
project (all digits and above this build's head, `db.stamped_newer_than_build`) it logs a warning,
skips the release tasks and serves anyway, as the ASGI entry (`verify_db`) does: a newer release
whose upgrade committed one revision and then failed on the next leaves such a stamp, and the old
release must still restart on it. Any other unknown stamp (another Alembic project's id, a typo)
is still refused. Both pre-Uvicorn paths dispose the async engine
before their `asyncio.run()` loop closes, so the serving loop never receives connections bound to a
closed loop; calling `maintenance.upgrade()` directly does not dispose it. `python -m treg keygen`
prints a Fernet key for `TREG_SECRET_KEY`.

Settings come from the environment and `.env`. With `TREG_AWS_SECRET_ID` set to a Secrets Manager
ARN, startup also reads that secret, a JSON object keyed by the same `TREG_*` names, and its values
win over the environment; a secret that cannot be read stops startup. The region is the ARN's, and
boto3 takes credentials from the standard `AWS_*` variables.

`TREG_ACCESS_LOG=false` stops the web server's line per request, which for calls duplicates the
app's own `request` line and can crowd out other lines on a host with a log limit. What then has no
line is in [organization traffic logs](../architecture/org-traffic.md#the-servers-own-lines).

Stored credentials move to KMS in three deploys ([auth & secrets](../architecture/auth-secrets.md),
Encryption): `TREG_KMS_KEY_ID` on every process that reads credentials, then `TREG_KMS_ENCRYPT_NEW`
on all of them, then `treg-worker admin reencrypt-credentials` (`--dry-run` first) until it reports
nothing left to re-seal. The KMS key stays as long as any row is sealed with it.

Rotating `TREG_SECRET_KEY`: deploy `old,new` to every process that decrypts, so processes
overlapping a rolling deploy can open what updated ones write; then deploy `new,old` everywhere;
run `treg-worker admin rotate-fernet` until it reports nothing left (it covers Arena payloads and
any stored credential still on Fernet); then set every process to `new` alone. Keep the old key
out of the environment but retrievable for as long as a database backup from before the rotation
can still be restored.

The lifespan and every worker command call read-only `verify_db()`: an unstamped database or a known
revision behind head is refused; an unknown newer revision (code older than schema: all digits and
above this build's head) warns and serves, because additive revisions tolerate rollback; any other
unknown stamp is refused. Startup never creates tables, stamps or runs release
tasks. If `TREG_SECRET_KEY` is empty on a non-SQLite database, `verify_db()` raises.

## The sponsored service

A deployment whose policy extension grants sponsored calls may serve them from a second process
([policy extensions](../architecture/policy-extensions.md), "The sponsored service"), from the same
build:

```
uvicorn --factory treg.bootstrap_sponsored:create_sponsored_app --host 0.0.0.0 --port $PORT
```

It runs no release phase, so deploy it after the main service's `python -m treg upgrade`; its
lifespan's `verify_db()` refuses a database behind its build. Give it the main service's settings
(database, platform keys, extensions and their configuration, call events, the shared key-value
store and `TREG_ORG_FLOW_CONTROL_ENABLED`, without which an operator's pause misses sponsored calls), plus
`TREG_SPONSORED_FORWARD_TOKEN`, the secret the main service forwards with, and
`TREG_DATABASE_APPLICATION_NAME`. Keep it off the public internet: only the main service should
reach it. `GET /healthz` answers without the secret and reads nothing.

On the main service, `TREG_SPONSORED_FORWARD_URL` is the sponsored service's base URL (private
network address); it refuses to start without `TREG_SPONSORED_FORWARD_TOKEN` beside it. Unset, every
`:free` call is a 400 with no call id, which is also how to stop forwarding. `TREG_CLIENT_ASN_HEADER` names a header
only the edge sets with the client's ASN; unset, the ASN is unknown.

A pooled endpoint whose provider has no platform key on a service is not offered there: each
service logs `event=sponsored_endpoints_closed reason=no_platform_key` at error level at startup,
naming the endpoints and providers, and starts. Give both services the same platform keys.

To prove the forward before any endpoint is sponsored, deploy both services with an extension that
opens no pool and make one `:free` call through the main service with a member's key:

| Answer | Meaning |
| --- | --- |
| 400 `sponsored_not_offered` with an `X-Treg-Call-Id` starting `sf1_` | The forward works: the sponsored service answered. |
| 503 `sponsored_misconfigured` | The far end refused the forward: the secrets differ, or the URL points at a main service. The main service logs `event=sponsored_forward_misconfigured`. |
| 503 `sponsored_unavailable` | The sponsored service could not be reached at the URL. |
| 400 `sponsored_not_offered` with no call id | The main service did not forward: the URL is unset or no extension registered a sponsor. |

Every PostgreSQL connection sends `application_name` as `TREG_DATABASE_APPLICATION_NAME` (unset:
`treg`). A direct connection adds a colon and the pool or connection it belongs to (`api`, `admin`,
`background`, `read`, `own`, `run-lock`); one through PgBouncer sends the service name alone, since
PgBouncer resets a server connection's `application_name` whenever the next client's differs. So
`pg_stat_activity` and a server log whose `log_line_prefix` has `%a` tell the two services apart,
and each direct pool. `pg_stat_statements` keys by database role, not by application name: it
cannot split them while both use one role.

## Schema upgrade safety

- **Rollback floors.** A revision marked `contract = True` is a hard floor: never run older code
  against it. `0034` (managed keys) is one because old code cannot enforce stored disable or revoke
  state. `0078` drops `onboardingprofile`; code older than it touches that table only while a
  `TREG_ONBOARDING_V2*` setting is on, so keep those off on any rollback past it. `0106` rebuilds
  `agentpayer` with a per-network key; code older than it writes that table only while
  `TREG_AGENT_PAYMENTS_ENABLED` is on, so keep it off on any rollback past it. `0114` removes
  queued call charges whose call is already settled, because a fold now applies every row it
  claims. With the database at `0114`, code may go back no further than the build whose charge
  writer takes back a re-queued settled call; that build and later ones run unchanged on what
  is left. An earlier writer can queue such a row again, and `0114`, already recorded, does not
  run on the next upgrade. If an earlier writer has run, then before a build with the new fold
  starts: stop writes, let transactions in flight end, and run the revision's statement by hand
  (`DELETE FROM callcharge WHERE EXISTS (SELECT 1 FROM ledgerentry WHERE ledgerentry.call_id =
  callcharge.call_id AND ledgerentry.org_id = callcharge.org_id AND ledgerentry.kind =
  'settle')`).
- **Rolling back past `0146` (end-user connections).** Older code takes a customer's connection for
  the team's own. Once a team has the feature on, never run a build older than `0146` on that schema:
  run the downgrade first, which deletes those connections. Turn the feature on for a first team only
  when every service and worker runs `0146` or later.
- **Rolling back past a revision.** A build cannot downgrade a revision it does not ship, and its
  `python -m treg upgrade` refuses a newer stamp, so a rollback deploy whose release phase runs
  `upgrade` fails there until the schema is back at that build's head. Downgrade first, with the
  newer build (a running instance of it, or a checkout of its commit pointed at the database):
  `alembic downgrade <older build's head>`. An upgrade that committed some revisions and then
  failed leaves the old build serving on a newer stamp (`verify_db` warns) with no running
  instance that has those downgrades; rolling forward resumes at the revision that failed. A
  revision that only drops a constraint the old code never relied on can stay applied: revert the
  code with a forward commit that keeps the revision file, never by deleting it.
- **Numbers only go up.** A new revision's number must be higher than every one already shipped, a
  gap in the numbers included: renumber a waiting revision, not only its `down_revision`. A build
  takes a stamp it does not know, and that is lower than its own head, for a wrong stamp, not for a
  newer schema, and refuses to start.
- **Revision-only schema.** An autogenerate drift guard requires Alembic head and
  `SQLModel.metadata` to match exactly. `reset_db()` uses `create_all` only to build a missing test
  schema and stamps it at head.
- **Deploy schema first**, then application and worker code that expects the new revision. A
  platform whose scheduled workers update independently must sequence them accordingly.

**Release order with scheduled workers.** Every `treg-worker` command refuses a database behind its
build (`verify_db()`), so a scheduled service that redeploys on its own the moment a revision is
merged fails every run until the web upgrade has applied it, and keeps failing if that upgrade
refused. Turn automatic deploys off for scheduled services and redeploy them from the release
script, only after the web pre-deploy upgrade passed:

1. Merge; the web service builds and its pre-deploy step runs `python -m treg upgrade`.
2. If the upgrade refused (lock timeout budget spent, or the long-lock-holder check), stop: the
   database is unchanged or stamped part-way, and both the old web code and the old scheduled
   workers keep running against it. Fix the cause and redeploy the web service.
3. Once the upgrade passed and the new web code serves, redeploy each scheduled service.

**PostgreSQL lock queueing.** While an `ALTER TABLE` waits for its `ACCESS EXCLUSIVE` lock, every
later query on that table queues behind it. So migrations set `lock_timeout` to
`TREG_MIGRATION_LOCK_TIMEOUT_S` (2 s, at most 5 s), the longest stall a deploy may inflict, and no
revision may raise it for an `ALTER`. The value stays above PostgreSQL's default `deadlock_timeout`
(1 s): that is when a waiting `ALTER` makes an ordinary autovacuum on the table give up its lock,
and a wait of exactly 1 s can time out at that same instant. `env.py` sets the timeouts again after
every revision (`on_version_apply`), so an index revision that restores fixed values does not
lengthen the next revision's wait. A deploy waits longer by retrying instead: `maintenance` re-runs
`alembic upgrade head` up to `TREG_MIGRATION_LOCK_RETRY_ATTEMPTS` times (30) after a lock timeout,
within `TREG_MIGRATION_LOCK_RETRY_BUDGET_S` (600 s),
pausing a random time between half and all of `TREG_MIGRATION_LOCK_RETRY_PAUSE_S` (2 s) so short
transactions drain, and `env.py` commits each revision on its own (`transaction_per_migration`) so a
retry resumes at the revision that timed out. Any other error fails the deploy at once.

**An `ALTER` of the partitioned `callrecord`** locks the table and then every week, and `lock_timeout`
limits each wait, not their sum: behind busy weeks it would hold up call records several times as long.
Take two locks first, as `0179` does. The advisory lock of `call_record_partitions._attach` keeps a
week from being made meanwhile, which would deadlock. `SHARE UPDATE EXCLUSIVE` on the table waits for
the autovacuums, which give way, while records are written and read. The `ALTER` then waits for the
open statements on the table, up to `lock_timeout`, and up to that again for each week that a session
reads by its own name, as the drop of old weeks does. Records wait meanwhile.

**A release that adds a column to `callrecord`** (`0179` adds `request_text`) comes after whatever copies
that table elsewhere, such as the job behind [old calls](../architecture/old-calls.md): give the copy
the column and make the job accept it first. A job that meets a column it does not know can stop, or
leave it out unseen, and `TREG_CALLRECORD_RETENTION_DAYS` drops no week whose copy is not equal.

**Dropping a constraint ahead of the deploy.** A revision that drops a constraint and reads
`pg_constraint` first (0140) takes no lock when the constraint is already gone, so an operator may
drop it at a quiet moment before the deploy. That avoids the release's `ALTER`, not the check below:
the preflight reads which tables a revision names, not whether it will lock them, so a session
holding the table past the threshold still stops the upgrade. Wait for it, or skip the check for
that revision as described below.

**Writers and deleters of two builds.** Between the drop of `callrecord`'s foreign key and the end
of a rolling deploy, an old process's audit writer (no team guard) or old team deletion (no audit
guard, no last pass over `callrecord`) can leave a deleted team's `callrecord` row behind; an old
deletion beside new folds can also leave its ledger and tag rows. Pause team deletion from the drop
until every old process has exited, then look for `callrecord` rows of teams that no longer exist
in the id range written meanwhile.

**Refusing behind a long lock holder.** Retrying helps only against holders that let go soon.
PostgreSQL never cancels an anti-wraparound autovacuum for a waiting `ALTER`, and an open
transaction keeps its locks until it ends; behind either, every attempt repeats the stall. So
before every attempt (the first and each retry), `maintenance._refuse_behind_long_lock_holder`
reads `pg_locks` and `pg_stat_activity` (read-only, PostgreSQL only) for the tables the pending
revisions name (string literals in their files, docstrings excluded), together with their
partitions (`pg_partition_tree`) and TOAST tables (`reltoastrelid`), and refuses at once, naming
the session, when an anti-wraparound autovacuum or a transaction older than
`TREG_MIGRATION_LOCK_HOLDER_MAX_XACT_S` (30 s) holds a conflicting lock on one of them. Only
conflicting modes count: a pending revision that plainly changes rows takes ROW EXCLUSIVE, so
readers and autovacuum do not stop it; any other revision is taken to need ACCESS EXCLUSIVE,
which every mode blocks. `maintenance._takes_access_exclusive` reads a revision fail-closed: it
is data-only only when every call in `upgrade()` and the module functions it calls is
`op.execute` of literal UPDATE/INSERT/DELETE/SELECT SQL, `op.bulk_insert`, a
`sa.text`/`sa.table`/`sa.column` expression or another module function, and no string there or
in a module constant names a DDL keyword (`DO` included) anywhere once SQL comments are removed.
Any other call (`op.get_bind()`, an imported helper, a class, `sa.Index(...).create`) means ACCESS
EXCLUSIVE. Table names are read from the revision's strings, docstrings and error messages left
out. Nothing ran after the check; wait for the holder (never cancel an anti-wraparound vacuum) or
end the transaction, then deploy again. To go ahead behind the bounded lock wait for this one
deploy, set `TREG_MIGRATION_LOCK_HOLDER_CHECK_SKIP` to the head revision id the refusal names: it
applies only while that revision is the head and stops by itself when a later one ships (a value
that no longer matches is ignored with a warning). `TREG_MIGRATION_LOCK_HOLDER_CHECK=false` still
turns the check off, for this one deploy only, then remove it; every upgrade logs a warning
while either bypass is in force. `pg_locks` and `pg_class` are readable by every role, but to a role without
`pg_read_all_stats` PostgreSQL shows another role's sessions, autovacuum included, with NULL
`backend_type`, `xact_start` and `query`. The check keeps those rows: one holding `SHARE UPDATE
EXCLUSIVE` on a table whose `age(relfrozenxid)` or `mxid_age(relminmxid)` has reached
`autovacuum_freeze_max_age` (or its multixact twin; a lower per-table reloption wins) is taken as
an anti-wraparound autovacuum and refused; any other hidden holder is logged as a warning naming
its pid, lock and table, and the upgrade continues, bounded by the lock wait. Granting
`pg_read_all_stats` to the migration role gives the check full sight.

**Retry time budget.** Beside the attempt count, retries stop once the next pause would pass
`TREG_MIGRATION_LOCK_RETRY_BUDGET_S` (600 s) since the first attempt, with an error naming the
setting; revisions committed before the timeout stay applied. The budget keeps the whole retry
loop well inside a platform's pre-deploy time limit even when each attempt runs long revisions
before it times out.

- Hot-table ALTERs belong in their own revision, add only nullable columns without defaults
  (metadata-only in PostgreSQL), and leave backfills and `NOT NULL` to later steps.
- `CREATE/DROP INDEX CONCURRENTLY` permits ordinary reads and writes, so such a revision may use
  longer bounded timeouts; it restores the caller's timeouts, rebuilds an invalid index left by an
  interrupted build, and keeps a partial removal retryable. An index build on a large table may lift
  `statement_timeout` for that one statement (the lock timeout stays bounded); deploy it in a quiet
  window. On a busy database, an index removal can be done out of band with
  `DROP INDEX CONCURRENTLY IF EXISTS` first, so the deploy only records the revision.

## The team snapshot

`TREG_TEAM_CONFIG_CACHE` trusts every process to move a team's version in the commit that changes its
setup ([multi-tenancy](../architecture/multi-tenancy.md#the-team-snapshot)). A build before alembic
`0176` does not, and its changes would reach calls only when a snapshot is read again
(`team_config.KEEP_S`). So the release and the switch are two steps.

**Turning it on:**

1. Release with the setting off, then redeploy every other process that opens the database: the
   sponsored service, each worker and each scheduled job ("Release order with scheduled workers").
   They move the version from now on; no call reads it yet.
2. Confirm that nothing runs an older build. Every web process and every `treg-worker` command writes
   one line to stderr when it starts (`infra.db.announce_process`), which an older build does not:
   `event=process_started role=<role> build=<commit> schema=<this build's head> team_config_cache=off`.
   Search the log of each service, and of the last run of each scheduled job, for it: `schema` must be
   `0176` or later in all of them, and no process that started before the release may still run (an
   old web process draining, a long worker run).
   Do not skip this step. While an older process still changes setups, a call can for up to 60 seconds
   go through that a new deny rule should stop, or be charged on the platform's key although the
   team has just added its own.
3. Confirm that nobody changes `tool`, `secret`, `capabilitypin` or `denyrule` with SQL sent outside
   a treg `Session`. An operator's own repair tool must refuse them, or run
   `team_config_version.MOVE_EVERY_TEAM` in the same transaction.
4. Set `TREG_TEAM_CONFIG_CACHE=true` on the services that answer calls and on the workers. While they
   restart, processes with it on and off run side by side: both move the version. Their
   `event=process_started` line then says `team_config_cache=on`.

**Turning it off** is setting it to false: calls read the tables as before, and nothing has to be
cleaned up.

**Rolling the release back:** turn it off first and wait until no process has it on, then run the older build.
The revision's `downgrade` keeps the table, because processes of the newer build write it in every
setup and token-refresh commit until they exit.

## Database pools

`POOL_SPECS` in `infra/db.py` defines three PostgreSQL pools: `api` (request handlers), `admin`
(`/admin/*`) and `background` (audit, archive and other background work). Each class can exhaust
only its own slots: a pool's cap is `pool_size + max_overflow`, and both are bounded, so overflow
stays inside the bulkhead. A new class of work gets an appropriate pool, not only a module-local
semaphore. `tests/test_db_pool_isolation.py` pins the routing.

Every process opens its own pools. Compute the connection peak from pool capacities, process count
and the maximum overlap during a rolling deploy, and keep it below the database ceiling with
headroom. The two halves of a capacity cost differently. A pool opens connections lazily, not
at startup, and keeps up to `pool_size` of them open after they are returned: once a process has
used that many at once, it holds them while idle. Overflow connections close when returned, so
they cost only while busy, at the price of a new connection per burst. Moving capacity from `pool_size` to `max_overflow` lowers
what stays open after traffic subsides; the full-load peak is still `pool_size + max_overflow`
per pool. `connection_budget()` reports both, per process and per instance
(`per_instance`, `retained_per_instance`).

`trim_idle_connections` closes what a direct primary pool has not needed for `TREG_DB_POOL_IDLE_S`
(15 by default, 0 turns it off): every third of that time it closes the idle connections beyond the
most that were in use at once in the last three passes, and always keeps one. It is for the rolling
deploy: an old process stops getting requests well before it exits, and gives its connections back
while the new ones fill their pools. SQLAlchemy does not do this: `pool_recycle` acts only on a
checkout. Too short a time makes a busy pool reconnect after every pause, which costs the database
more than an idle connection does, so watch the rate of new connections after changing it. Pools
behind PgBouncer are left alone.

During a rolling deploy both generations hold connections, each with its own specs. Budget the
overlap as a sum, not a doubling: `old per-process figure x old process count + new per-process
figure x new process count`, with process count = instances x workers. The first deploy that
changes `TREG_DB_POOL_OVERRIDES` still runs the old processes on the old specs, so only later
deploys see the new figure on both sides. Use the capacity for the worst case and the retained
figure for what an idle overlap keeps open. `TREG_DB_POOL_OVERRIDES` (`"admin.pool_size=4,background.pool_size=12"`) patches
`POOL_SPECS` at startup; invalid entries are logged and skipped, and zero or negative values must
never pass through because SQLAlchemy treats some as unlimited. `bootstrap.pool_gauge` emits
per-pool peak, capacity and headroom: resize from measurements, one pool at a time. A larger pool
does not repair a slow scan, lock queue or missing index.

A direct pool tests a connection on checkout (a pre-ping, three round trips with asyncpg) unless it
was used within `TREG_DB_TEST_IDLE_S` (0.5 by default; 0 tests on every checkout)
(`_test_unless_just_used`). Used means opened, or returned after statements that all succeeded; a
failed statement, a cancelled one, an invalidation or a checkout without a statement does not count.
Before a test is skipped, the connection's socket is looked at without waiting
(`_nothing_from_the_server`): the end of a session (a terminate, a server restart) is readable
there, so the connection is tested, found dead and replaced, and the caller sees nothing. Where the
look is not possible (Windows has no `select.poll`), every checkout is tested. A session whose end
is still on its way when the connection is handed out gives its caller the plain server error of any
lost connection, as it does right after a test that passed. The first such error retires every
connection the pool opened before it, so at most the connections idle at that moment can each fail
one request; and any connection lost to an error has each other one tested once before the skip
applies to it again. A money step cut off this way is not sent again: a reserve leaves no hold, a
settle leaves the hold to `reap_stale_holds`. Keep the time short: a network path that dropped the
connection may answer with a reset only once something is sent, which no look at the socket can see,
so a longer time lets more idle connections fail a request each, while a busy process skips nearly
every test at half a second already. `tests/test_db_recent_connection.py` pins this against a real
server.

A connection the pool closes or terminates has its socket aborted afterwards if it is still open
(`_abort_socket_after_close`). asyncpg marks a connection closing before its graceful close waits
on anything, and its abort does nothing once that mark is set, so a close interrupted by a
cancellation (a request cancelled again while its checkout pre-ping fails) used to leave the
socket open with nothing owning it: the server kept the session `idle in transaction` after the
pre-ping's `BEGIN` until the process exited, holding one of the database's connection slots. Such
a session has no xid and no snapshot (`backend_xid` and `backend_xmin` are null), so it does not
hold back `CREATE INDEX CONCURRENTLY`; for a build that waits, look for conflicting locks on the
table or a session with an old `backend_xmin`. `tests/test_db_cancelled_close.py` pins the abort
against a real server.

`TREG_API_DATABASE_URL` and `TREG_BACKGROUND_DATABASE_URL` send the API and background pools
through a transaction-pooling PgBouncer in front of the same database. The admin pool, the read
pool (PgBouncer refuses its `default_transaction_read_only` startup parameter), migrations
(`maintenance.py` reads `_db_url`), a job's run lock (`only_one_run`) and the drop of expired
call record weeks (`own_connection`) keep `TREG_DATABASE_URL`;
`own_connection_session` follows the API pool's URL. Startup (`verify_pooler_databases`) refuses
either URL when it reaches another database, role, schema or server, or when asyncpg's prepared
statements reach the server under their own names: asyncpg prepares every statement, so the pooler
must track prepared statements (PgBouncer 1.21 or later, `max_prepared_statements` above 0).

PgBouncer hands a client connection out at once and queues its first statement until a server
connection is free, for up to its `query_wait_timeout`, and then closes the client connection,
which asyncpg reports like any dropped connection. So a pool behind it does not pre-ping: each
checkout makes one round trip bounded like `pool_timeout`
(`_wait_for_a_server_on_checkout`), which raises the pool's own `TimeoutError`, hence the same 503,
when no server is free in time, and replaces a dropped connection as a pre-ping would.
`TREG_DB_TEST_IDLE_S` does not skip it: a recent use does not say that a server is free now. On a
timeout the connection is terminated, not closed: asyncpg's close waits for the cancel of the queued
statement, which PgBouncer answers only once a server is free. A statement after the checkout can
still wait for a server; only `query_wait_timeout` bounds it.

Behind PgBouncer a pool's retained connections are held by PgBouncer, so `connection_budget()`
leaves the pool out: the database sees the transactions in flight plus the server connections
PgBouncer keeps until its idle timeout, which count against the ceiling together with the direct
connections. PgBouncer's own server pool limit counts against that ceiling too: what it leaves
below `max_connections` is all the direct connections have. Nothing survives a transaction there:
session-level state (session advisory locks, a plain `SET`, `LISTEN`, temporary tables) is allowed
only where `tests/test_db_pooler.py` lists it.

A request that gets no slot within `pool_timeout` receives `503 {"treg_saturated": true}` with
`Retry-After: 2` (`bootstrap_handlers._pool_saturated`). The database refusing a new connection
(asyncpg `TooManyConnectionsError`, including "remaining connection slots are reserved", and
`CannotConnectNowError`, raw or inside a SQLAlchemy `OperationalError` or `InterfaceError`, the
`DB_BUSY_WRAPPERS`) is the same condition and gets the same response; `infra/db.py` `DB_BUSY_ERRORS`,
`is_db_busy` and `answers_db_busy` name it. Any other error type, even one whose cause is a refused
connection, stays a server error the call router stamps itself. A settle that meets it retries
once on a fresh session, like a pool timeout, because the error arises before any statement runs.
SQLite aliases all three makers to one
engine: it has file-level write locks it cannot share, so separate engines would only manufacture
lock failures.

Web roles and workers emit local money-transaction diagnostics (`money_trace_gauge`,
`money_txn_slow`, `money_txn_end`) independently of the PostHog key; join `money_txn_*` records within
their timestamp intervals because connections are reused. Read the coverage limits in
[data-model](../architecture/data-model.md#product-analytics-writer-analyticspy) before
interpreting missing records.

A web worker whose event loop stops for seconds writes `loop_stall` to stderr with the loop thread's
stack while it is stopped, and `loop_stall_end` with the gap between heartbeats for every stall,
seen in progress or not (`infra/loop_stall.py`). A stack with `stack_reliable: false` was taken
after the GIL came back and does not name the holder.

To learn which code uses a web worker's CPU, set `TREG_STACK_SAMPLE_AT` to a UTC start time and
release before it. The main and sponsored services each select one worker to write `stack_sample`
lines for up to an hour when configured
([composition](../architecture/composition.md#lifespan)).

### Dashboard reports

Team reports that aggregate whole windows of the audit and ledger tables (`/orgs/{id}/usage`,
`/orgs/{id}/usage/by-tag`, `/orgs/{id}/agents/observed`), and `GET /calls` with its pages of whole
audit rows, take `get_report_session`, which opens
`read_session_maker` (the replica when configured, else the API pool). At most `_REPORT_SLOTS`
reports run per process. A report that cannot get a slot within `_REPORT_WAIT_S`, exceeds
`_REPORT_STATEMENT_TIMEOUT_MS` per statement or `_REPORT_DEADLINE_S` overall, or conflicts with
replica recovery answers `429 {"report_busy": "busy" | "timeout" | "conflict"}` with
`Retry-After: 2`. This records no `db_pool` fault and leaves `treg_saturated` unset.
The deadline is an `asyncio.timeout` around the dependency's yield:
FastAPI runs a dependency body and the endpoint in one task, and cancelling an in-flight asyncpg
query cancels it on the server.

Authorization finishes on `get_session` first (`require_member` commits), so that session holds no
connection while the report runs, and `/call/` keeps the rest of the API pool.
`tests/test_report_session.py` pins which routes take the report session. The dashboard runs per-tag
reports one at a time and retries a 429 with backoff. The gate bounds a slow report but cannot make
it fast; the usage counts read the daily usage rollup, not the audit table.

### Optional read replica

`TREG_READ_DATABASE_URL` adds a datasource exposed as `read_session_maker` (`sqlite+aiosqlite` or
`postgresql+asyncpg`; bare `postgres://` URLs normalize as for the primary). Empty, the read maker
aliases `session_maker`, writes included, with no extra pool. A configured URL always gets an
independent engine, even when it names the primary:

- PostgreSQL: a `read` pool (overridable as `read.pool_size` / `read.max_overflow`) whose
  connections set `default_transaction_read_only=on`.
- SQLite: `PRAGMA query_only=ON` on every new read connection. A plain URL still creates a missing
  file; `?mode=ro&uri=true` opens an existing file read-only. A separate in-memory URL starts empty.

These settings guard accidental writes; they are not an authorization boundary. Use a read-only
database role or filesystem controls. Failures propagate with no fallback to the primary. Setting a
URL does not establish replication; operators provision a compatible schema and data.

`/admin/errors` reads evidence from this datasource with a 3-second statement limit (it shares the
read pool with dashboard reports); authorization stays on the admin pool and releases its connection
first, and with no read URL it keeps using the admin pool. `/admin/archive` and
`/admin/reconcile/*` read the same datasource through `get_admin_report_session`: one report per
process, a 60-second statement limit, the same fallback to the admin pool (where that limit is
what protects the primary). Further callers must tolerate replica lag
and keep writes, cursor advancement and concurrency control on the primary. `connection_budget()`
covers only primary pools: budget the read pool against its own target, and add both when they share
a server. Schema upgrades, startup verification and test resets target the primary.

### Connection budget

Per process, the primary connections are the sum over `api`, `admin` and `background` of
`pool_size + max_overflow` (`connection_budget()["per_process"]`). The ceiling to stay under is
`per_process * processes alive at once`, where processes alive is `WEB_CONCURRENCY * instances`, doubled
for the rolling-deploy overlap (`deploy_peak`), plus every worker, cron and admin process, all measured
against the database `max_connections` minus its reserved slots. Pools open lazily and a healthy
database holds far fewer than the capacity, but a slow database keeps connections checked out and the
peak approaches it. Do not shrink the `api` overflow to fit: a smaller api pool turns a short database
slowdown into saturation 503s. Before adding web workers or instances, put a connection pooler in
transaction mode between the services and the database (the code uses only `SET LOCAL` and
transaction-level advisory locks; asyncpg then needs its statement caches off). `python -m treg
upgrade` and Alembic use session-level settings and must keep a direct database URL, never the pooler's.

## Configuration (`config.py`)

`Settings` uses the `TREG_` prefix, reads `.env`, and is cached by `get_settings()`. Settings whose
meaning is not obvious from the field:

- `public_url` builds OAuth callbacks and public links; self-hosters must set their canonical URL.
- `secret_key` empty creates an ephemeral key, fit only for local development.
- `admin_token` is the cross-tenant super-admin bearer and the only credential `/admin` accepts;
  empty closes `/admin`.
- Empty OAuth client credentials make a provider unconfigured instead of failing mid-consent.
- `paused_providers` / `paused_provider_messages` pause provider services this deployment cannot
  serve; malformed JSON fails at boot, and removing an id restores the provider with no reconnect
  (`interface/api.md` § `503 provider_paused`).
- `promo_grant_micro` = 0 pauses new signup grants without changing balances.
- `blocked_email_domains` is a sign-in and team-creation speed bump, not a substitute for suspending
  a user.
- `run_proof` empty refuses shared-key local runs while owner-key runs keep working.
- `connect_demo_enabled` gates the developer OAuth test page; leave it off on public deployments.
- `email_from` must use a domain verified with the operator's mail provider.
- `otp_retry_from` is the sender, on another verified domain, of a sign-in code asked for again within a
  day while no sign-in used the last one. It is sent with `otp_retry_resend_api_key` (empty uses
  `resend_api_key`). When the provider refuses that send, the code goes from `email_from`; a later
  bounce is not retried. The code email carries no link or image, which could get it refused.
- `otp_retry_first_domains` lists recipient domains whose first code already goes from
  `otp_retry_from`, for mail hosts that refuse `email_from`. Subdomains are listed separately. Keep it
  short: the second sender stays useful only while it carries little mail.
- `TREG_PLATFORM_PROVIDERS` is the shared-serving allow-list; most providers also need a platform
  key, but a `platform_auth: anonymous` endpoint needs only the allow-list.
- `TREG_PLATFORM_DAILY_CAP_USD` is the default per-UTC-day shared-provider limit for a team without
  its own (0 = none); the team's setting wins either way.
- `TREG_OAUTH_BILLED_PROVIDERS` names OAuth providers whose upstream bill lands on the operator;
  own-app connections are never metered by it.
- `TREG_ROUTED_DISCOVERY` steers discovery to routed tools without making endpoint ids uncallable.
- `TREG_SEARCH_EXPERIMENT` ([find](../architecture/find.md)) and
  `TREG_FIND_ENGINE` ([find](../architecture/find.md)) are their own kill switches.
- `TREG_OUTPUT_EXPERIMENTS` ([data model](../architecture/data-model.md), "Output experiments")
  deals callers into arms of the catalog output experiments; empty or malformed runs none.
- `TREG_REQUIRED_EXTENSIONS` names installed [policy extensions](../architecture/policy-extensions.md)
  so a build that lost one fails to start instead of serving without it.
- `TREG_PARAM_CHECK` is `log` (the default; any value but `refuse` reads as it) or `refuse`. Log
  mode relays a catalog request that breaks a declared type, enum or range as before and logs a
  `catalog_parameter_would_refuse` line; read those lines before turning on `refuse`, which answers
  them 400 ([proxy model](../architecture/proxy-model.md#catalog-request-checks)).
- `TREG_TIME_ORDERED_IDS` (off by default) makes new ledger entry, credit block and call ids
  time-ordered (UUID version 7) instead of random; old rows keep their ids, and turning it off
  returns new ids to random ([data model](../architecture/data-model.md#callrecord-and-ledgerentry-indexes-are-throughput)).
- `TREG_TEAM_CONFIG_CACHE` (off by default) keeps each team's setup in memory, checked against its
  version on every call. Turn it on and off only in the order of ["The team snapshot"](#the-team-snapshot).

Credentials stay in the deployment secret store.

**Public host aliases.** `TREG_PUBLIC_HOST_ALIASES` is the complete JSON list of extra hostnames
accepted for social-login callbacks, MCP hosts, origins and token audiences, the hub self-relay
guard, and the host of invite-email links and Stripe return URLs; setting it replaces the list.
Those links never take any other `Host`: `routers/auth_helpers.trusted_public_base` falls back to
`TREG_PUBLIC_URL`, so a forged header cannot send an invite token elsewhere. It does not change `TREG_PUBLIC_URL`, canonical links or
provider-connect callbacks. Register each alias's `/auth/google/callback` and
`/auth/github/callback` with the OAuth clients first, and list it in Turnstile's widget hostnames
(a non-empty `TREG_TURNSTILE_HOSTNAMES` overrides the server-side fallback and must list every
host). Apply alias configuration before deploying code that consumes it.

**Per-host OAuth apps.** `TREG_OAUTH_HOST_APPS` (a secret, JSON) lets a provider connect started on an
alias use a different registered app for one `TREG_<APP>_CLIENT_ID` / `_CLIENT_SECRET` pair, for
example a second Instagram app while it is in a platform's review. The callback stays
`<TREG_PUBLIC_URL>/oauth/callback`, so register that URL with the second app. Keep an override
while connections made through it exist: refresh and App Secret Proof read that app's secret from
here, so removing it breaks those connections wherever either is needed. Reconnecting moves a
connection to the app of the host the reconnect starts on.
A host missing from `TREG_PUBLIC_HOST_ALIASES` never matches, and that is not a startup error,
because services that read the same secret store may run without the alias list.

**Admin port.** `TREG_ADMIN_PORT` makes the server listen on a second port and serve `/admin/...`
only there ([super-admin](../architecture/super-admin.md#authorization)). Never publish it; point
the operator console at it over the private network before setting it. It must differ from `PORT`.

**Client address.** Per-IP limits need an address the client cannot write. Behind Cloudflare set
`TREG_CLIENT_IP_HEADER=cf-connecting-ip`; otherwise set `TREG_TRUSTED_PROXY_HOPS` to the number of
proxies appending to `X-Forwarded-For` (0 when clients connect directly). Each process logs
`event=client_ip_sources` once and `event=client_ip_header_missing` when the configured header does
not arrive ([multi-tenancy](../architecture/multi-tenancy.md), "Client address"). For an authorized
security test or a probe that must not be throttled, list its addresses in
`TREG_RATE_LIMIT_EXEMPT_IPS` for the engagement and remove them after; the setting is read at startup.

**Call events** ([call-events](../architecture/call-events.md)) need `TREG_CALL_EVENTS_URL` and
`TREG_CALL_EVENTS_HMAC_SECRET` on every process that serves calls or settles async tasks. Keep the
secret stable: changing it breaks every join across the change.

**Provider client codes.** A provider file's `client_header` is filled only once
`TREG_CLIENT_ID_SECRET` is set on the processes that relay calls. Turn it on after the provider is
ready to read the header, and keep the secret stable: changing it gives every team a new code at
every provider. ComputeSDK uses the header once Customer IDs is set to Record or Require on the API
key; under Require a sandbox is reachable only with the code it was made with.

**Provider partner names.** A provider file's `partner_header` is filled only once
`TREG_PLATFORM_PARTNERS`, a JSON object of provider to name, holds the name that provider issued
for the deployment's account. An extra account in `TREG_PLATFORM_ACCOUNTS` names its own
`platform_partner` or sends none. A value that is not such an object, or a name that is not
letters, digits, `.`, `_` and `-`, stops startup.

**Agent payments.** `TREG_AGENT_PAYMENTS_ENABLED` lets a caller with no treg credential pay a
catalog call with MPP or x402. It needs `TREG_AGENT_PAYMENTS_SECRET` (32+ characters), at least one
of `TREG_AGENT_PAYMENTS_MPP_ENABLED` / `TREG_AGENT_PAYMENTS_X402_ENABLED` /
`TREG_AGENT_PAYMENTS_NANO_ENABLED` (which also needs a node URL and an XNO-per-USD rate), and each enabled rail's
recipient address; the defaults are testnets. The web app and `treg-worker agentpay reconcile`
refuse to start with one error naming every missing setting; other workers start without them, so
the payment secrets belong on those two, and the Stripe key also wherever
`treg-worker agentpay stripe-address` runs. A value of the wrong type still stops every process.
On mainnet the x402 facilitator is Coinbase's
(`TREG_AGENT_PAYMENTS_X402_FACILITATOR_URL=https://api.cdp.coinbase.com/platform/v2/x402`) and needs
`TREG_AGENT_PAYMENTS_X402_CDP_API_KEY_ID` and `_SECRET`, plus Base mainnet USDC as
`TREG_AGENT_PAYMENTS_X402_ASSET` with `TREG_AGENT_PAYMENTS_X402_ASSET_NAME="USD Coin"`.
Tempo's facilitator replaces it when `TREG_AGENT_PAYMENTS_X402_TEMPO_SETTLEMENT` names the Tempo
address to pay out to: then `TREG_AGENT_PAYMENTS_X402_FACILITATOR_URL=https://api.tempo.xyz/v1/x402`,
`TREG_AGENT_PAYMENTS_X402_PAY_TO` is the Base deposit address its `GET /supported` names, no CDP key,
and Tempo's API key (scope `mpp:write`) as `TREG_AGENT_PAYMENTS_X402_TEMPO_API_KEY` or, when empty,
the Tempo RPC key. No Base RPC is needed then: the reconciler asks the facilitator, not the chain.
Switching an x402 rail that already took payments through another facilitator to Tempo's: keep
`TREG_AGENT_PAYMENTS_X402_RPC_URL` set until its earlier `settling` and `credit` rows have cleared,
or they wait on the chain reader for good.
`TREG_AGENT_PAYMENTS_SETTLEMENT` is `wallet` (the recipients are treg's own wallet) or `stripe` (they
are Stripe deposit addresses from `treg-worker agentpay stripe-address`; needs
`TREG_AGENT_PAYMENTS_STRIPE_SECRET_KEY`, the key of the Stripe account with stablecoins enabled, or
`TREG_STRIPE_SECRET_KEY` when that is the same account, and an explicit
`TREG_AGENT_PAYMENTS_TEMPO_CURRENCY`). Tempo's hosted RPC takes `TREG_AGENT_PAYMENTS_TEMPO_RPC_URL`
with `TREG_AGENT_PAYMENTS_TEMPO_RPC_API_KEY`. x402 on Base mainnet through Coinbase's facilitator
also needs its own `TREG_AGENT_PAYMENTS_X402_RPC_URL` (a paid node: the reconciler reads it at
`TREG_AGENT_PAYMENTS_X402_BLOCK_TAG`, default `finalized`). Keyless traffic is capped by
`TREG_AGENT_PAYMENTS_MAX_PAYMENTS_PER_IP_MINUTE`, `TREG_AGENT_PAYMENTS_MAX_QUOTES_PER_IP_MINUTE`
(unpaid requests) and `TREG_AGENT_PAYMENTS_MAX_VERIFICATIONS_MINUTE` (payment and proof checks
that reach a chain or facilitator, across all clients). The x402 sign-in-with-x proof names `TREG_PUBLIC_URL`, so it must be the
origin agents call. See [agent payments](../architecture/agent-payments.md).

## Optional money admission

Org pause, rate and concurrency admission is separate: see
[org-flow-control](../architecture/org-flow-control.md) (its "Configuration, migration and
rollback" section covers enabling it, Redis failure behavior and the retired
`TREG_ORG_CONCURRENCY_*` settings).

`TREG_MONEY_ADMISSION_ENABLED` (default off) queues same-org balance work in a shared Redis lease
before the money session opens. Enabling it requires `TREG_KV_URL`, and every participating web
and money-worker process must use the same store and rollout settings; no migration is needed.
`TREG_MONEY_ADMISSION_ORG_IDS` selects an opt-in subset (`[]` = all orgs). Wait, lease and retry
semantics are in [money](../architecture/money.md#optional-admission-before-the-settlement-session).

`TREG_MONEY_EMPTY_MARK_TTL_S` (default `0`, off) is the lifetime in seconds of the balance-empty
mark: a team refused for its balance is refused again from a mark in the key-value store, before
the admission lease and the database, until a credit clears the mark or it expires
([money](../architecture/money.md#the-balance-empty-mark)). It needs no migration and is safe to
turn off at any time: marks already written expire on their own. Use a few seconds (10 at
most); the value is also the longest a team can keep being refused after money arrives if a
clear is lost. Set it on
every process that moves money (web and workers) with the same `TREG_KV_URL`: a process with it
off credits a balance without clearing the mark, which then waits out its lifetime.

`TREG_HOLDLESS_FREE_ORG_IDS` (default `[]`) lists orgs whose free platform calls (untagged, or
with tags no tag budget limits) skip the $0 hold, and with it money admission ([money](../architecture/money.md), "holdless").
`TREG_HOLDLESS_FREE_ALL_ORGS` (default `false`) does the same for every org except those in
`TREG_HOLDLESS_FREE_EXCLUDED_ORG_IDS`, which never skip the hold. To put one org back on the hold
path, add it to `TREG_HOLDLESS_FREE_EXCLUDED_ORG_IDS`; removing it from the list works only while
the all-orgs switch is off. No migration is needed.

`TREG_MONEY_ALLOWANCE_ORG_IDS` (default `[]`) lists orgs whose eligible metered calls spend from
a standing allowance instead of one hold per call ([money](../architecture/money.md), "Allowance");
`TREG_MONEY_ALLOWANCE_ALL_ORGS=true` puts every org on it instead, and
`TREG_MONEY_ALLOWANCE_EXCLUDED_ORG_IDS` (default `[]`) keeps the orgs it lists off either way, so
one team is taken off without turning the rest back. Every listed org's calls that keep their own
hold are counted by reason in one `allowance_skips` line per reason a minute per process; the orgs
in `TREG_MONEY_ALLOWANCE_ORG_IDS` also get `allowance_skipped` lines of their own. The allowance needs `TREG_KV_URL` and PostgreSQL, and is ignored on SQLite. `TREG_MONEY_ALLOWANCE_CHUNK_MICRO` is what a refill brings the counter up
to, `TREG_MONEY_ALLOWANCE_FRESH_S` how long a refill keeps admitting calls, and
`TREG_MONEY_ALLOWANCE_LINGER_MS` how long finished calls wait to share one insert.
`TREG_MONEY_ALLOWANCE_REFILL_WINDOW_S` (default `0`, off) sizes a refill to what the team took
from its counter over that many seconds instead (at most twice what it took since the last
refill), never below the chunk; the allowance hold then carries at most
`TREG_MONEY_ALLOWANCE_REFILL_MAX_MICRO`, at most `TREG_MONEY_ALLOWANCE_REFILL_BALANCE_PERCENT` of
the team's balance and at most that share of what its daily cap has left, and a call on the
exact path that the balance alone cannot pay for gets the counter back first when it holds
enough to make up the difference. A window longer
than `TREG_MONEY_ALLOWANCE_FRESH_S` buys nothing more. Processes started with it back at `0`
refill to the chunk again, with nothing else to undo, and processes of different settings can
run side by side. With the switch off, removing an id
returns that org's new calls to the hold path at once; no migration is needed. With the switch
on, removing an id only stops its own skip lines: the org stays on, and counted, until it is excluded. The allowance's
background loop (`application/allowance_sweep.py`) applies queued charges to the ledger and
closes idle allowances. It runs in the `all` and `control` roles and is two more consumers of
the `background` pool, which is two connections larger per process for it: the pass, and the
lane that folds the stalest starved team beside it. A `TREG_DB_POOL_OVERRIDES` that sets
`background.pool_size` must leave room for both, or the lane waits for a slot the pool's other
consumers hold. At most
`TREG_MONEY_ALLOWANCE_FOLD_SHARDS` processes (default 4) fold at once, each over its own share of
the teams; raise it when the queue's oldest charge keeps growing and the database has room, or
set `1` to go back to one process folding every team. The listing it folds by needs revision
`0126`, so a build from before it cannot be deployed again once `0126` has run (its `upgrade`
refuses the newer schema): withdraw the shares with `1`, or with a forward release that reverts
the code and keeps the revision; request processes do
not fold, so a deployment that turns the allowance on must run at least one process in one of
those roles. A queued charge is applied as it stands: a fold does not ask the ledger whether
its call was settled before. What makes that true is the charge writer, which takes back a
charge it re-queued for a settled call, so an upgrade to this behaviour from a build whose
writer did not do that is done in this order: stop every process of the earlier build and let
its transactions in flight end; run `python -m treg upgrade` (revision `0114` removes any such
row left queued); start the new build. The order matters: an earlier process still serving
calls after `0114` has run can queue another such row, the revision does not run a second
time, and the new build's fold would charge that call twice. Where every process already runs
a build with the writer's cleanup, no such row can be queued any more and the upgrade needs no
stop. The
allowance trusts the store to keep the writes it acknowledged for as long as the server
runs. A server that starts again (a restart that dropped its last writes, a restore from a
snapshot, a promoted replica) is recognised by its `run_id`: every counter built before is
discarded and rebuilt by the next refill. Nothing needs doing then, on two conditions.
Every process that serves calls runs a build with this check: an earlier one does not look
at the run and spends from a counter that went back until a newer process touches it. And
the store runs the counter's scripts, which call `INFO`: it must permit `INFO` inside a
script (some managed offerings refuse it there whatever the ACL grants) and allow it to the
store's user (ACL category `@dangerous`); where it does not, no counter operation answers
and every call takes the hold path. After a restart a team whose credit was all in its hold
is refused until the idle close returns it, since no refill can add the chunk a new counter
is built from. While processes of an earlier build share the store with newer ones, a
counter an earlier process builds is discarded by the next newer one that touches it: each
time, a chunk waits in the hold for the idle close. A freeze an earlier process wrote is
kept.

Not recognised: a server that goes back to older data WITHOUT starting again (a reload in
place; a server that kept running, took older data from another primary and became primary
again), and a restart while processes of an earlier build still serve calls. Either can
admit the same money twice, with no bound on amount or time while the allowance stays on,
and what a team's credit cannot cover is the platform's cost. After such an event, take every
team off: `TREG_MONEY_ALLOWANCE_ALL_ORGS=false` and `TREG_MONEY_ALLOWANCE_ORG_IDS=[]` together
(emptying the list alone leaves every team on while the switch is on). Put a team back, or turn
the switch on again, only when all of these can be seen:

- every process that serves calls has restarted with every team off (the settings are read
  per process, so one still running the old value keeps admitting from the counter);
- calls admitted before that have ended and their charges are written. A process that still
  runs logs when it could not confirm call charges and when they are written; the team having
  no `callcharge` rows shows only that the queue in the database is empty. A process that
  exited with unconfirmed charges took them with it, and no later log or row shows that:
  compare the team's calls with its `settle` entries for the interval;
- the team has no `hold` row with `allowance` set (the idle sweep closes it once no refill has
  stamped it for the hold lifetime plus its margin);
- the team's counter in the store has been retired or has expired. With every team off no
  call reaches a refill, so nothing else removes it; the sweep retires it after closing the
  hold, and that write is not retried. A counter still there when the team is back on is
  replaced by the first refill, which does not count what it shows.

When only some teams' counters were affected, list those teams in
`TREG_MONEY_ALLOWANCE_EXCLUDED_ORG_IDS` instead and remove them from
`TREG_MONEY_ALLOWANCE_ORG_IDS`, with the same restart of every process that serves calls and the
same checks for each before taking it out of the exclusion list. An exclusion wins over the
switch and the list, but a process built before the exclusion list existed reads only
`TREG_MONEY_ALLOWANCE_ORG_IDS`, and keeps admitting a team still named there.

Raising `TREG_MONEY_ADMISSION_WAIT_S` lengthens no other timeout: Redis command budgets, the
upstream `call_timeout_s`, hold age (`call_timeout_s + hold_grace_s`), CLI, local-proxy and MCP
client timeouts, the async settlement worker's processing deadline, hub and Arena deadlines and the
hosting edge all stay as they are, so a long queue can outlive its caller or its hold. Longer queues
hold more pending requests without adding a hot org's transaction throughput. Roll out by comparing
`money_admission_gauge` waits, fallback and lease-loss counters against the disabled baseline for a
small org set; disabling restores the database path, which remains authoritative throughout.

`tests/test_money_admission_postgres.py` and `scripts/bench_money_admission.py` need disposable
loopback services via `TREG_TEST_DB_URL` and `TREG_TEST_KV_URL` (skipped without them); the bench
requires database names starting `treg_admission_test` and resets that schema. Its timings are
local synthetic evidence, not deployed throughput.

`scripts/bench_money_scaling.py` takes the same two services and the same database-name guard. It
runs the reserve and the settle of each call from separate OS processes and prints, per process
count, one team's throughput, latency and database statements per call (BEGIN and COMMIT
included), then checks the ledger.
Use it to see whether a change lets a team's throughput grow with processes; its timings are
local synthetic evidence too.

## Safe local mode

`single_user` and `single_user_token_file` support `curl {BASE}/selfhost.sh | sh`: the serve
pre-phase creates the local identity and team and writes a stable 0600 token, re-minted only if
the file is deleted. Gated by `single_user_ok`, which requires a local SQLite database and a
loopback `public_url`, so a stray `TREG_SINGLE_USER=true` on a public deployment does nothing.
`email_dev_mode` exposes a login code only on local SQLite; hosted deployments leave it false.

## Web service and building

`GET /app`, the catalog pages and shared links serve the Vite-built Vue application; there is no
frontend switch, so a frontend rollback is a deploy of the previous build. Run
`bash scripts/build-dashboard.sh` before building a Python package: Hatch's build hook rejects a
wheel or sdist without the dashboard entry. Node and npm are build tools, not runtime services.
Hosted-page MP4 demos are excluded from wheels and sdists. The Hatch target exclusions in
`pyproject.toml` keep worktrees, plans, evidence, databases and env files out of public artifacts;
release validation inspects both archives, because a clean Git diff alone is not sufficient.

`TREG_FRONTEND_DEV=true` serves the authored entry through Vite on port 5173 and is accepted only
with SQLite and a loopback public URL (`scripts/dev-local.sh up` manages both). For previews from
another device, build the dashboard and run with `TREG_FRONTEND_DEV=false`. A feature flag set in the
calling shell reaches the dev server only through `dev-local.sh`'s passthrough list (tmux sessions
inherit the tmux server's environment); add a flag there to pass it through. The browser tests'
server runs on a port Playwright finds free each run (`TREG_E2E_PORT`).

[`deploy/render.example.yaml`](../../../deploy/render.example.yaml) is a generic self-hosting
example (one web service, one PostgreSQL database, build with `bash scripts/build-web.sh`, run
`python -m treg upgrade` before serving, health check `/meta`). It is not the hosted Blueprint.

### Build from the lock file

A deployment built from a checkout must install the dependency set `uv.lock` records, which is the
set CI tests (`uv sync --locked`). `pip install ".[server]"` does not read the lock: it resolves
every open range in `pyproject.toml` afresh, so a build made after a dependency publishes a breaking
release ships that release with no commit here, and the suite that passed on the lock proves nothing
about it. `--locked` refuses a stale lock instead of resolving, `--no-dev` leaves test tooling out,
and `--active` installs into the virtual environment the platform activated. Every process sharing a
database (web and scheduled workers) must build the same way. Render's bundled `uv` is older than
`[tool.uv] required-version` accepts; set `UV_VERSION` on the service. Upgrading a dependency is a
`uv lock --upgrade-package <name>` commit that CI tests first. The published wheel carries no lock,
so a wheel operator pins versions in their own requirements.

**Release order.** A server change that needs a new CLI ships only after that CLI is released.
Naming a release in `TREG_CLI_STABLE_VERSION` also tells every older CLI to update to it; set
`TREG_CLI_MIN_VERSION` when a server change stops an older CLI from working. Keep `TREG_CLI_BINARY_MIGRATE_PERCENT` at 100 while a binary release is
named there: below it, the rest of the Python CLIs update into the Python CLI again and keep being
told.

**The binary CLI** is released by pushing a `v1.2.3` tag (`v1.3.0-beta.1` for beta), which runs
the `CLI release` workflow; it needs the `cli-release` environment's `MINISIGN_SECRET_KEY` (an
unencrypted Ed25519 key from `minisign -G -W`, plus `-E` on minisign 2) and the `TREG_UPDATE_KEY`
variable (its public key line). A channel whose version the operator names
(`TREG_CLI_BETA_VERSION` for beta, `TREG_CLI_STABLE_VERSION` for stable) moves only when the
operator moves it; one left empty, or at a 0.x value, follows the newest GitHub release
([cli-binary](../interface/cli-binary.md)). A download mirror needs the `cli-mirror` environment
(variables `R2_ENDPOINT` and `R2_BUCKET`, secrets `R2_ACCESS_KEY_ID` and `R2_SECRET_ACCESS_KEY` for
an S3-compatible bucket served publicly) and `TREG_CLI_MIRROR_BASE_URL` naming where that bucket's
`cli/v{version}` is served; copy any release published before with the `CLI mirror` workflow, and
name a version on a channel only once its copy is there.

## Swapping the call record table

Alembic `0169` makes `callrecord` a table partitioned by week with 64-bit ids (PostgreSQL 14 or
newer; nothing to do on SQLite). A table of up to a million ids is copied during the upgrade, and an
upgrade as usual is all it takes. For a larger one follow the steps below in order: the last two days
are copied ahead, and ClickHouse ([old calls](../architecture/old-calls.md)) answers for everything
older. Each step has a **stop**: if it is true, do not go on. Until step 14
nothing has changed for anybody, and waiting a day costs nothing. S is the UTC day of the swap, whatever
day a step is done on; when the swap moves, S moves, and so do steps 5 and 6. Why each step is there:
[data model](../architecture/data-model.md), "weekly partitions and a 64-bit id".

**Days before**

1. `TREG_CALLRECORD_RETENTION_DAYS` is 0 everywhere, and stays 0. Every process, workers and crons
   included, runs a build that has `0167` and
   - whose `find-call-data` and `erase-call-data` read ClickHouse too
     ([archive](../architecture/archive.md), "Erasing specific call data"): others would miss calls that
     are only there;
   - whose `spend rollup` and `catalog stats` leave a day alone that `callrecord` does not hold whole
     ([data model](../architecture/data-model.md), "`callrecord` can begin later"). Others, still running
     after the swap or run again by a rollback, would book right charges to no key, for good.

   **Stop** if one does not. Release that first, without `0169`. Prepare the build of "Going back" too.
2. Old calls are on, and every process has the same `TREG_OLD_CALLS_*`, the one that runs
   `python -m treg upgrade` included. `TREG_OLD_CALLS_AFTER_DAYS` is 1 until step 19, later on day S. That changes what is
   read at once, so first run `treg-worker admin old-calls-check` in a process of its own with the
   settings to come. **Stop** if it exits other than 0 or prints `calls: 0`. It compares samples, and not
   `hit`, `verdict` or error evidence: the job that fills ClickHouse must have compared every day but the
   last two whole, with all columns it syncs, and found it equal. After the swap this database has no older
   day to compare with. At each UTC midnight one more day is read from ClickHouse only: with a line of 1, on
   Sunday 00:00 UTC every call before Saturday 00:00 UTC. **Stop** if the job has not brought all rows of the
   day that is handed over by then. A late `hit`, `verdict` or charge need not be
   there yet: the job reads the day again after it, the swap waits for that (step 7), and the next time it
   reads the day it corrects the few that land later still. Error evidence is not synced at all: step 20.
   Without old calls the upgrade wants every call copied: step 5 with as many days as there are. Do not
   turn old calls off after the swap: nothing else answers for the calls left behind.
3. As the role that will run the upgrade, and as the one that runs the backfill:

   ```sql
   SELECT relname, pg_get_userbyid(relowner), pg_has_role(relowner, 'USAGE')
   FROM pg_class WHERE relname IN ('callrecord', 'callrecord_partitioned', 'callrecord_id_seq');
   SELECT has_schema_privilege(current_schema(), 'CREATE'), pg_has_role('pg_read_all_stats', 'USAGE');
   SELECT seqcache FROM pg_sequence WHERE seqrelid = 'callrecord_id_seq'::regclass;
   ```

   As the role that runs maintenance, which is the `usage rollup` cron and the release tasks: it makes a
   table for each coming week and attaches it, so it needs more than to read and write. With
   `callrecord_partitioned` for `T`, this must run without an error and leaves nothing behind:

   ```sql
   BEGIN; SET LOCAL lock_timeout = '3s';
   CREATE TABLE callrecord_try (LIKE T INCLUDING DEFAULTS);
   ALTER TABLE T ATTACH PARTITION callrecord_try FOR VALUES FROM ('2099-01-05') TO ('2099-01-12');
   ROLLBACK;
   ```

   As the role the servers and workers run as:

   ```sql
   SELECT t, p, has_table_privilege(t, p) FROM unnest(ARRAY['callrecord', 'callrecord_partitioned']) t,
     unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE']) p;
   SELECT has_sequence_privilege('callrecord_id_seq', 'USAGE');
   ```

   **Stop** unless the three have one owner, `seqcache` is 1, everything else is true and the maintenance
   role could attach a week: a first `usage rollup` passes without that, since the weeks are there, and
   fails when the next one is due. After a change
   of `seqcache` every session that writes call records must reconnect.
4. `\d+ callrecord` shows no trigger or publication of your own, and no view reads the table:
   `SELECT DISTINCT r.ev_class::regclass FROM pg_depend d JOIN pg_rewrite r ON r.oid = d.objid WHERE d.refobjid = 'callrecord'::regclass`
   finds none. `callrecord_partitioned` has every index of `callrecord`, and this finds none:
   `SELECT indexrelid::regclass FROM pg_index WHERE NOT (indisvalid AND indisready) AND indrelid::regclass::text LIKE 'callrecord%'`.
   Free disk is several times the size of the days to copy with their indexes. **Stop** if not: a view or
   trigger would stay on the old table, and the upgrade refuses a missing index.
5. Every call from day S - 2, 00:00 UTC, on must be copied: two whole days and the day of the swap.
   Run `treg-worker admin callrecord-backfill --days N`. N counts back from the moment the run starts, so
   it is 1 on day S - 2, 2 on day S - 1 and 3 on day S; more does no harm. It writes a multiple of the
   rows' size to the WAL, which a replication slot or a replica that is behind keeps on disk. Run it
   again each day until the release: that copies what was written since. `--max-replica-lag S` makes it
   wait for the read replica. It can run from a checkout of the release that has `0169`, before that is
   deployed. **Stop** if a run does not end with `done: true`: run it again, and look at `waiting` (a
   session with a long transaction, or one that hides it with `track_activities` off) or `refused` (says why).
6. After each run, and again on day S, look at the newest calls that are not copied:

   ```sql
   SELECT max(created_at) FROM (SELECT created_at FROM callrecord
     WHERE id < (SELECT min(id) FROM callrecord_partitioned) ORDER BY id DESC LIMIT 100000) t;
   ```

   It must be before 23:00 UTC of day S - 3 (ids and times do not rise in the same order, hence the
   hour). No answer means that every call is copied, or none. Compare it with day S, never with today, and
   do not take `done: true` for it: that says the run reached N days before its own start. A first run that was cut off on day S - 2 and is
   run again a day later with the same N ends with `done: true` and lacks the first hours of S - 2.
   **Stop** if it is later: run the backfill with the N of today from step 5, or one more if that was the
   N. It goes on below what is there and copies nothing twice. The upgrade refuses too when a day is
   missing, but not when only the last hour of S - 3 is in doubt; step 19 would then have to wait a day.

**Right before the release**, in a quiet hour

7. The job that fills ClickHouse has ended today's reread of day S - 2, and all columns it syncs compare
   equal: from midnight until then ClickHouse shows late values as they were. The few that land after it
   are corrected by the next reread and are no reason to wait.
   The last `catalog stats`, `spend rollup` and `usage rollup` each printed `caught_up: true`, and none was
   held up by the replica. This finds three rows, all true, and 0:

   ```sql
   SELECT 'spend', EXISTS (SELECT 1 FROM apikeyspendcursor WHERE id = 'ledger' AND caught_up_at IS NOT NULL)
   UNION ALL SELECT 'usage', EXISTS (SELECT 1 FROM callusagecursor WHERE id = 'callrecord' AND caught_up_at IS NOT NULL)
   UNION ALL SELECT 'catalog', EXISTS (SELECT 1 FROM endpointstatcursor WHERE id = 'callrecord' AND caught_up_at IS NOT NULL);
   SELECT count(*) FROM endpointstatdirty WHERE day < to_char(now() AT TIME ZONE 'UTC' - interval '2 days', 'YYYY-MM-DD');
   ```

   **Stop** if not: counts of days that are not copied whole can no longer be worked out. The upgrade
   refuses while one of the four is not so. Never delete a cursor or a marker to get past it, nor add one.

   That last count need not be 0 yet: a large day takes several runs, and one that failed waits up to
   30 minutes for its next try. Then shortly before the release:
   - Pause the `catalog stats` cron, let its run end, and wait a minute: a day that failed once is
     not tried again sooner. A cron run beside this one would wait for its lock, count that as a failure, and
     put off days that this run then skips.
   - In a process of its own:
     `treg-worker catalog stats --bucket-timeout-seconds 180 --max-repair-seconds 3600 --max-dirty-buckets 200`.
   - Look at the count again, and run it again until it is 0. A run that exits 0 with `repair_failed: 0`
     can still leave old days: it takes no more than its number of days and its time, in the order they
     fell due and not the oldest first. With `repair_failed` above 0 wait until the `retry_at` its log line
     names and give the next run a longer slice timeout. `repair_pending` counts later days too, which can still be repaired after the
     swap and get new markers all the time: only the count decides. Start the cron again only in step 17.

   What that run holds up, for as long as it lasts: it locks the row of `endpointstatcursor` while it counts
   one slice of an endpoint and day, so for up to the slice timeout at a time. Only another `catalog stats` waits for
   that row, without a limit; calls, audit rows and all readers of the catalog do not. An audit correction
   of the very day it writes waits for that short write only. New calls are not folded meanwhile, and after
   two hours without a fold the catalog shows reliability as unmeasured, so end it before then. Each slice
   is also one open transaction and a read on the primary: vacuum cannot clean up behind it, and
   the backfill, `tagspend rollup` and the upgrade wait for it. Let it end before step 11.
8. If `TREG_API_DATABASE_URL` is set, first check the connection budget the processes log at startup
   against `max_connections`: the API pool needs direct connections for now. Then unset it and release
   that alone. **Stop** while a process with the old value still runs.
9. Pause the crons that read `callrecord` (rollups, insights, purges, reports), and hold every other
   release and migration.
10. No VACUUM of `callrecord` or `callrecord_w*` that was started by hand or prevents wraparound runs:
    `SELECT relid::regclass, phase FROM pg_stat_progress_vacuum`. **Stop** and let it end. An ordinary
    autovacuum is cancelled by the upgrade.
11. No old transaction is open:
    `SELECT pid, usename, state, xact_start FROM pg_stat_activity WHERE backend_type = 'client backend' AND (xact_start < now() - interval '1 minute' OR state = 'disabled')`.
    **Stop** while a row stays: the upgrade would wait for it and refuse.
12. Run the backfill again now, right before the release and however recent the last run is, without
    `--max-seconds`. When step 6 is met, `--days 1` is enough: it copies what is new, and more days would only
    copy older calls that nothing needs. Take a checkout of the release that has `0169`, which also
    checks what the upgrade's role needs. **Stop** unless it prints `phase: before_swap` and `done: true`,
    the answer of step 6 still holds, and no other backfill runs. Then go on at once. The upgrade refuses
    when more than 5,000,000 ids were written since the highest id that is copied, `copied_upto`. A run
    copies up to the highest id at its own start, so the calls written while it ran count too: a run of an
    hour has used up an hour of them when it ends. `SELECT max(id) - (obj_description('callrecord_partitioned'::regclass,
    'pg_class')::json ->> 'copied_upto')::bigint FROM callrecord` says how many are used. At R ids a second the rest
    lasts (5,000,000 - used) / R seconds, build and queue included. **Stop** if that is not enough, and run it again:
    a second run right after the first has little to copy and ends soon.

    **Stop** also if the UTC day ends before step 19 can be done: see there.

**The release**

13. Release. `python -m treg upgrade` copies what was written since (minutes, no lock), then tries for
    at most two minutes to get its lock. All it does with the lock is one statement that PostgreSQL ends
    after three seconds, whatever happens to the process that sent it; audit rows wait in memory meanwhile.
14. If it refused, was cut off, or a later part of the release failed, ask the database, not the log:

    ```sql
    SELECT (SELECT relkind FROM pg_class WHERE oid = 'callrecord'::regclass) AS live,
           (SELECT version_num FROM alembic_version) AS revision, to_regclass('callrecord_legacy') AS legacy;
    ```

    | live | revision | legacy | what it means |
    |---|---|---|---|
    | `r` | `0168` | none | Not swapped; the old code goes on serving and nothing copied is lost. Do what the message says and start again at step 10. |
    | `p` | `0168` | there | Swapped, not stamped yet. Run `python -m treg upgrade` of the same release again: it only stamps. |
    | `p` | `0169` | there | Swapped. If a later part of the release failed, repair that and release again. |

    **Stop** at any other answer, and change nothing. **Stop** after a refusal that says for how long the lock
    was held, or the second refusal of any kind in one hour: start the crons again and choose another day.

**After**

15. New calls arrive: `SELECT id, created_at FROM callrecord ORDER BY id DESC LIMIT 1`, twice, some
    seconds apart, moves. In the logs, "cached statement plan is invalid" once per connection and
    statement is expected; the same one again and again, or dropped audit rows, are not. **Stop** and go
    to "Going back" if calls do not arrive.
16. No call was left behind or copied twice. On the primary, `SELECT pg_current_wal_lsn()`; go on once
    `pg_last_wal_replay_lsn()` on the replica has passed it. Then, on the replica, `:from` is the first id
    of the first whole day that was copied, `:to` the highest id of `callrecord_legacy`. In steps of a few
    hundred thousand ids (`:a` to `:b`), all three are 0:

    ```sql
    SELECT count(*) FILTER (WHERE n.id IS NULL) AS missing,
           count(*) FILTER (WHERE (n.hit, n.verdict, n.cost_charged_micro)
                              IS DISTINCT FROM (o.hit, o.verdict, o.cost_charged_micro)) AS other_values
    FROM callrecord_legacy o LEFT JOIN callrecord n ON n.id = o.id AND n.created_at = o.created_at
    WHERE o.id >= :a AND o.id < :b;
    SELECT count(*) - count(DISTINCT id) AS twice FROM callrecord WHERE id >= :a AND id < :b;
    ```

    A call missing from the new table can count in `other_values` too. A late value written after the swap is
    only in `callrecord`: such a call has a task with `asynctaskrecord.completed_at` after the swap, or less
    than an hour before. An id only in `callrecord` belongs to a write after the swap. A team or call erased
    since is gone from both. **Stop** at any other difference: keep `callrecord_legacy`, and never copy by hand.
17. Start the crons. **Stop** if one runs a build without what step 1 asks for. The next `usage rollup`
    exits 0 without "callrecord partition upkeep failed". That is no proof that its role can add a week:
    the next four are there. Run the statements of step 3 as that role, with `callrecord` for `T`; neither
    a call nor a reader waits for them. **Stop** at an error and repair the role within four weeks, or
    audit rows are refused.
18. Only if step 8 unset it: make the pooler open new server connections, since it keeps prepared
    statements that PostgreSQL now refuses for good. On the PgBouncer admin console run
    `RECONNECT`, wait a minute, then `SHOW SERVERS`. **Stop** while a server of any pool of this database has
    `close_needed` 1 or a `connect_time` before the `RECONNECT`. Without a console, restart the pooler.
    Then set `TREG_API_DATABASE_URL` back, release, and read a call and make one, some ten times each: if
    "cached statement plan is invalid" repeats, unset it again.
19. On day S, before the next UTC midnight, set `TREG_OLD_CALLS_AFTER_DAYS` to 2 for every process. With 1,
    each midnight hands a day to ClickHouse that ended only a day ago, and calls whose task ended late show
    their old charge and verdict until that day has been read again. The new table is whole from day S - 2,
    which is exactly the line of 2 days, so no midnight passes with 1. Not before the swap: the upgrade
    would ask for a day more. First, both of these must be so, the second on the replica:

    ```sql
    SELECT obj_description('callrecord'::regclass, 'pg_class')::json ->> 'whole_from';
    SELECT max(created_at) FROM (SELECT created_at FROM callrecord_legacy
      WHERE id < (SELECT min(id) FROM callrecord) ORDER BY id DESC LIMIT 100000) t;
    ```

    `whole_from` is at or before the day that lies the new number of days before today, and the second is
    before `whole_from`. **Stop** if not: calls between would be on neither side. Leave the line at 1 until
    the next day; nothing is lost, only late values show late for one more night. While processes restart,
    some read day S - 2 here and some there: both have it.
    On later days it can go up by one a day, so 3 from day S + 1 on, and no further than the first
    condition allows. ClickHouse must go on filling as before.
20. Keep `callrecord_legacy` until every row in it has been compared with ClickHouse. Nothing here drops it
    or reads it for a user. An erasure by call and a team deletion still reach it. But its error evidence is
    in no other place: ClickHouse has none of any call, so look here for what a call before `whole_from`
    failed with, by its `call_ref`. `find-call-data` does not look here either: until the evidence window has passed, search
    `error_request` and `error_response` of the team's rows there by hand for each value that is asked about,
    and add the `call_ref` of each hit to the erasure.

Retention can go on after the last step: "Dropping old call records", below.

**Going back**

- Before step 14 there is nothing to undo. To give the copy up, also before a build older than `0165`
  runs: stop the backfill, then
  `TRUNCATE callrecord_partitioned; COMMENT ON TABLE callrecord_partitioned IS NULL;`. Alembic `0164`
  changed the type of the rollup cursors: if processes of the build before it linger behind a
  transaction pooler, recycle its server connections as in step 18.
- After it, code only, and forward: a build prepared before the release that reverts what is wrong and
  keeps
  - the revision file `0169`: `python -m treg upgrade` of a build without it refuses the database;
  - the 64-bit `CallRecord.id` and the lookup of a call by a numeric id past 32 bits (`call_history.result`);
  - the partition upkeep of that release (`call_record_partitions`), or audit rows are refused once the
    weeks that exist have passed;
  - all that step 1 asks for, and the same `TREG_OLD_CALLS_*`.

  The build of step 1 itself is no such build. Never run the downgrade on a large table: it copies every
  row back under a lock that blocks every audit insert, and fails once an id has passed the 32-bit range.

## Dropping old call records

`TREG_CALLRECORD_RETENTION_DAYS=N` on the worker that runs `usage rollup` drops a week of the partitioned
`callrecord` once its last day is more than `N` days old, so between `N` and `N + 6` days remain. 0, the
default, drops nothing. There is no way back from a drop.

- **With ClickHouse** the worker needs the same `TREG_OLD_CALLS_*` as the servers, a login that may read
  `day_check` ([old calls](../architecture/old-calls.md#before-the-rows-are-dropped-here)), and `N` at least
  `TREG_OLD_CALLS_AFTER_DAYS` and one more than the days your comparison looks back. Error evidence is not in
  ClickHouse: with `N` below 14 it is gone before its window ends.
- **Without ClickHouse** calls older than that are lost: Activity and `/calls` begin later. Allow it with
  `TREG_CALLRECORD_RETENTION_WITHOUT_COPY=true`; until then every week stays.
- Every process runs a build that finds a week which is half dropped, before retention goes on: an older one
  would miss it in an erasure or a team deletion. Where the servers run as another role than the maintenance, that
  role needs `SELECT`, `UPDATE` and `DELETE` on each week's own table too, also on the coming ones (`ALTER DEFAULT
  PRIVILEGES`): on `callrecord` alone they reach no week that is detached.
- Before you mark a day to be compared again by hand, set `N` to 0 and let a running `usage rollup` end: a drop
  that has begun does not see the mark. The first day that is left can no longer be compared.

A run drops one week at most, in a minute or so, and the fold waits for it. "is past the retention and stays"
in the log, as an error with the reason, and exit code 1 mean that a week may not go: a day of it, or the Monday
after it, is not `equal`, ClickHouse did not answer, or a count has not read it or waits for a repair of it. Repair that; nothing is lost meanwhile, and the
next run looks again. "the next run goes on", a warning, means that a lock was not free in time; look for a
transaction that stays open if it comes back for an hour. A drop that has begun is
finished also with `N` = 0. Until then `find-call-data` and `erase-call-data` refuse and say so.

## Audit, archive and spool back-pressure

`audit.record_call` enqueues rows off the request path; one batching writer per process drains them
through the background pool. `_MAX_PENDING` bounds queued rows, so overload sheds audit instead of
growing memory. A rejected batch retries row by row; unknown model fields are dropped with an error
log rather than discarding the record.
A batch holds each named team's guard shared and leaves out the rows of a team that is gone or
being deleted ([data-model](../architecture/data-model.md), "Call-path tables have no foreign key
to `org`").

Archive recording has independent task-count and byte limits (`_MAX_PENDING_BYTES` for database
writes, `archive_r2_max_pending_bytes` for object-store work). These are admission budgets, not an
RSS ceiling: SDK buffers and compression need additional headroom.

Spooled settlement evidence (`spooled_response`, proxy-model.md) writes large metered answers to the
process temp directory: `TREG_SPOOL_BUDGET_BYTES` bounds disk use per process, `TREG_SPOOL_MAX_BYTES`
one answer, `TREG_SPOOL_PARSE_CONCURRENCY` transient parse memory (up to about three times the body
each), and `TREG_SPOOL_DIR` overrides the directory. Size the budget against the host's ephemeral
disk: a platform that evicts an instance over its local-storage allowance turns an oversized budget
into a restart.

## Worker commands

`treg-worker` (console script in the `[server]` extra) hosts scheduled commands without importing
the database stack into the light `treg` CLI. Each calls `verify_db()` first unless noted and needs only its own
job's credentials. `treg-worker --help` lists them; what follows is what a scheduler must know.

Unlike active commands, `treg-worker compare collect` remains a compatibility no-op: it accepts
`--max-seconds`, skips database setup, prints `{"status": "removed"}` and exits successfully.

- **Analytics rollups.** `catalog stats`, `spend rollup` and `usage rollup` exist so no web process
  aggregates `callrecord` beside the money path; `callrecord` is read only through the cursors they
  own. Run them every few minutes. A first run backfills over as many runs as `--max-rows` needs.
  If `usage rollup` stops, reports read the tail after its cursor live and slow down as it grows;
  deleting `callusagecursor` returns reports to the live aggregate, but suspend the schedule first,
  because the next run clears the old rollup and backfills again.
- **`archive call-objects`** uploads and deletes the call objects still to do ([archive](../architecture/archive.md),
  "Call objects"). Run it every few minutes with the settings of the bucket: until it has run, an erasure
  has hidden a call but not deleted its object. `open` in its output is what is left, `parked` what needs a
  person. It fails when a step failed, or when there is work and no bucket. Schedule it before
  `TREG_CALL_STORE_ENDPOINTS` names an endpoint: calls whose upload failed wait in the database for it,
  up to `TREG_CALL_STORE_QUEUE_MAX_BYTES` (5 GiB by default, at least 1); more than that is not kept.
  Taking an endpoint out of that setting sends its next calls the old way; the calls already kept stay readable, so
  the bucket, `TREG_OLD_CALLS_REQUEST_TEXT` and this command stay. A build from before call objects cannot read them.
- **`tagspend rollup`** rolls closed UTC days of settled tag spend into `TagSpendDay`, which the
  monthly tag spend cap reads instead of the month's tag rows. Run it hourly. Its first run starts at
  the first day of the current month; `--max-days` caps one run. A run rolls nothing while a client
  transaction older than the run is still open after `WAIT_S` (`waiting` in its output). Its
  database role must see every session's transaction start (superuser or `pg_read_all_stats`): a
  session it cannot see counts as open, so without that it keeps waiting. If it stops
  or keeps waiting, the cap reads the days after its cursor from `tagspend` and slows down as they
  grow; it never counts less.
- **`catalog stats`** also repairs marked endpoint/day buckets within `--max-dirty-buckets`,
  `--max-repair-seconds` and `--bucket-timeout-seconds` (zero pauses repairs, not folding). Web
  readers read only these summaries: missing or stale worker evidence shows reliability as
  unmeasured, and the reader logs `endpoint stats fold unavailable`. A day is recounted in slices
  over as many runs as it needs, and the timeout is for one slice; a run that reached
  `--max-repair-seconds` still ends the slice it is in. The ERROR `catalog day repair stuck:
  endpoint=… day=… failures=… retry_at=…` means five or more tries in a row saved nothing: that
  endpoint keeps its old counts, and shows as unmeasured once its correction is two hours old. Read
  the exception below the line (a timeout: look for a lock, a slow disk or a missing index on
  `callrecord (endpoint_id, created_at)`) and repair that cause. Nothing needs a restart or a
  deleted marker: tries go on at most 30 minutes apart, and the first slice that is saved ends the
  state. A migration that alters `endpointstatdirty` runs between two runs of this job, with its
  schedule paused: a slice can hold the table for its whole timeout, longer than the migration waits
  for its lock. `repair_stuck` in the output counts such days and `repair_oldest_s` is the age of the oldest
  open correction. Writers older than the summary schema must be retired
  before a historical correction, or their unmarked changes need another one. `repair_pending > 0`
  on active buckets is normal.
- **`catalog stats` from ClickHouse.** The copy must be made in the order of the ids. Give the job `TREG_OLD_CALLS_*` and set `TREG_CATALOG_STATS_SOURCE`
  on it alone to `compare`: it folds as before and adds `compare` to its output, one entry per day that
  is over, with only what differs. Yesterday comes once an hour, the last seven days once after 10:00
  UTC. Days counted before a rule of the catalog changed, or that lost a deleted team, differ for that reason.
  With `clickhouse` it only counts there; the options above do nothing. A failed run changes nothing of the
  day it failed on. Two hours after the newest call that a run found there the catalog shows reliability as
  unmeasured, whether the job, ClickHouse or the copy stopped. `refused` in the output names days that
  the copy no longer has; they keep their counts. Going back to `postgres` continues at once, as long as
  `callrecord` holds every call since the last good run; `--max-rows` bounds how fast. A late result
  that the copy did not have yet is then not looked for again, and `limited` of that day misses refusals. Go back after a run that
  ended well: after one that stopped between two days, calls written around that midnight can be missed or counted twice.
- **`usage rollup` from ClickHouse.** The copy must be made in the order of the ids. Give the job `TREG_OLD_CALLS_*` and set
  `TREG_USAGE_ROLLUP_SOURCE` on it alone to `clickhouse`. It adds the same calls to the same rows with the same cursor, so
  switching either way continues where the other stopped, with nothing to rebuild. Reports read the calls after the
  cursor from `callrecord` as before, so a slow or stopped copy makes them slower, not wrong; `callrecord` must keep
  every call after the cursor. A run fails when ClickHouse does not answer or when calls have waited for the copy for more
  than an hour; what it added before stays, and the next run goes on. The first build always reads this database.
- **`catalog refusals`** is run by hand, not scheduled. It compares the published reliability score
  with one that counts provider 429s on treg's key: a JSON line per tool and per job that would move,
  then a summary. It reads `endpointdaystat` once, from the replica when one is configured, and
  writes nothing. Run it with the server's environment, which decides what is callable and any
  `TREG_RANKING_TIERS`. A tool with refusals but too few decided calls
  for a score is printed with null scores. The deploy day is recorded only in part, so read the
  result from the eighth day after it, when that day has left the window (`refusal_days` counts the
  days with refusals). Check by hand every tool that moves: a 429 that means treg's own account at
  the provider is empty counts like a rate limit.
- **`rankings refresh`** rebuilds /rankings from `endpointdaystat`, as its own job so a failure only
  leaves rankings a run older.
- **`capacity sweep`**, **`overflow verify`** (spends real money) and **`overflow sync`**: see
  [capacity](capacity.md); verify must be followed by sync. The sweep reads
  `TREG_PLATFORM_OPENROUTER_MANAGEMENT_KEY` and `TREG_PLATFORM_FISHAUDIO_WORKSPACE_ID` when those
  balances should be observed.
- **`asynctasks settle`** completes durable holds for asynchronous upstream operations. Where
  teams spend from an allowance it needs `TREG_KV_URL` too: a task that settles past its hold
  freezes its team's counter, and without the store the job cannot. Every worker command
  waits a bounded time before it exits for the freezes it owes (a hub check settles child calls
  too), waking any that were pausing before another attempt, and says on stderr how many it
  lost.
- **`team-accounts sweep`** (also `team-accounts close`) closes, with the provider's main key, the
  provider accounts of deleted teams and blanks their keys, applies the provider events whose
  delivery it gave up on, and deletes events older than 30 days
  ([team accounts](../architecture/team-accounts.md), "The sweep"). Run it hourly; until it runs, a
  deleted team's numbers keep their inbound credit on treg's main account. It exits 1 only when an
  account has kept failing to close for a day.
- **`billing reconcile`** checks the top-ups Stripe collected against the ledger
  ([money](../architecture/money.md), "Reconciliation against Stripe"); run it at least daily with an
  overlapping `--hours`. It exits 1 on a gap and posts to `TREG_OPS_SLACK_WEBHOOK_URL` when set.
- **`billing autotopup-blocked`** posts the paying teams whose auto top-up is held against their wish
  ([money](../architecture/money.md), "An operator hears when a team's own settings refuse it"); run
  it hourly with `TREG_OPS_SLACK_WEBHOOK_URL` set. It reads `callrecord` outside the rollup cursors,
  but only per team through `(org_id, created_at)`, two hours of each team already below its
  threshold, so a run reads no more rows than those teams sent. It reads the replica when the
  read database URL is set, pages the candidates by id, and takes one short transaction per team.
  With `TREG_AUTOTOPUP_BLOCKED_EMAIL_FROM` set it also emails each posted team's owner (money.md,
  same section), from that sender with `TREG_AUTOTOPUP_BLOCKED_EMAIL_REPLY_TO`, through
  `TREG_AUTOTOPUP_BLOCKED_RESEND_API_KEY`, a key allowed to send from the sender's domain; its outcome
  goes to stderr as one JSON line.
- **`lifecycle free-credit-used-up`** emails the owners of teams that never bought credit and are
  refused for balance ([lifecycle email](../architecture/lifecycle-email.md)); run it hourly with
  `TREG_LIFECYCLE_EMAIL_FROM`, `TREG_LIFECYCLE_EMAIL_REPLY_TO` and `TREG_UPDATES_RESEND_API_KEY`
  set. A run reads the replica when the read database URL is set and prints one JSON line of counts
  per step.
- **`lifecycle balance-refused`** emails the owners of paying teams refused for balance with a saved
  card and auto top-up off (same document); run it hourly with the same settings and
  `TREG_LIFECYCLE_BALANCE_REFUSED_ENABLED=true`. `--dry-run` prints the counts and sends nothing.
  `TREG_BALANCE_REFUSED_BANNER_ENABLED=true` on the web service shows the matching dashboard banner.
- **`lifecycle second-day`** emails the owners of new teams that called on one day and stopped (same
  document); run it every five minutes at `2-57/5 * * * *` with the same settings and
  `TREG_LIFECYCLE_SECOND_DAY_ENABLED=true`. `--dry-run` counts a day's teams per group and sends nothing;
  `lifecycle second-day-results` compares the groups after a week.
- **`db long-queries`** prints one JSON line: `longest_s` and the client statements running longer
  than `--min-seconds`, and `oldest_xact_s` and the client transactions open longer than that,
  idle ones included (each 0 when none). Run it every minute against the primary and alert on both:
  PostgreSQL logs a slow statement only when it ends, and one long read can use up the disk's IOPS
  and stall every commit before then; a transaction left open between short statements is never
  logged, yet holds back vacuum on every table, the hottest included. It skips `verify_db()`, so it
  also runs mid-release. Its role must see other roles' sessions (superuser or
  `pg_read_all_stats`), or it misses them.
- **`web-arena collect`** is needed only where Web Arena is on, or its totals were seeded.
- **`showcase activity`** is needed only where the showcase leaderboard is served.
- **`media sweep`** deletes unreferenced public pictures (only `img/`, older than a day). Pictures are
  off until `TREG_MEDIA_STORE_ENDPOINT`, its keys, `TREG_MEDIA_STAGING_BUCKET` and
  `TREG_MEDIA_PUBLIC_BUCKET` are set (SECURITY.md, "Picture storage"); `TREG_MEDIA_BASE_URL` empty
  means treg serves the bucket at `/media-files/`.
- **`idempotency prune`**: hourly. Deletes expired retry answers for every team and drops a live
  row's copy of an answer the archive holds (`--skip-trim` keeps copies). On PostgreSQL a second
  instance answers `busy` and does nothing (a session advisory lock on a connection of its own, so
  a one-connection API pool is enough); on SQLite there is no such lock and the scheduler must keep
  to one run at a time. The trim stops after `--trim-max-seconds` (1500 s), also inside a page,
  and the next run resumes after the last row it decided (`Ephemeral` namespace `idempotency`,
  saved after every committed page, never by `--dry-run`; `--trim-after` overrides). Exits nonzero
  only on an incomplete prune; a negative `--trim-after` or a time budget that is not a finite
  positive number is refused before anything runs.
- **`archive retain`**: does nothing until `TREG_ARCHIVE_RETENTION_ENABLED=true`; `--dry-run` counts
  what it would delete either way. Each run stops at `TREG_ARCHIVE_RETENTION_MAX_SECONDS` and the
  next resumes from its cursor (also after `TREG_ARCHIVE_RETENTION_MAX_KEYS` deletions); a second
  instance answers `busy` and does nothing (a session advisory lock: connect the worker to
  PostgreSQL directly, not through a transaction-mode pooler); run one at a time, with the archive object-store settings
  when R2 writes are on. Objects of deleted rows go in a later run, once
  `TREG_ARCHIVE_RETENTION_OBJECT_GRACE_S` (900 s) has passed ([archive](../architecture/archive.md),
  "Row retention").
- **`admin old-calls-check`**: by hand, before `callrecord` drops, or its swap leaves behind, rows
  that ClickHouse is to serve
  ([old calls](../architecture/old-calls.md#before-the-rows-are-dropped-here)).
- **`admin purge-evidence`** and **`admin purge-ad-clicks`**: daily. Without them expired rows stop
  being shown or read but stay in the database.
- **Call record partitions** (PostgreSQL). `usage rollup` creates the coming week partitions of
  `callrecord` before it folds, and every release does the same, so a deployment needs one of the
  two at least once every four weeks; without a partition for the week, audit rows are refused
  and logged. A `usage rollup` run whose partition upkeep failed still folds, logs
  "callrecord partition upkeep failed" as an error and exits 1, so alert on either. The upkeep
  also runs `ANALYZE` on the partitioned table when its row estimate falls below 90 % of its
  partitions' (autovacuum never analyzes a partitioned parent).
  `admin callrecord-partitions` does only that step. With `TREG_CALLRECORD_RETENTION_DAYS` it also drops
  old weeks: "Dropping old call records", below. The upgrade that partitions a large table is a procedure of
  its own: "Swapping the call record table", below.
- **`hub check`** runs each live [hub](../architecture/hub.md) tool's `check.json` as its maker
  (spending the maker's balance); health is derived from the last three runs.
- **`jev xboost`** needs `TREG_JEV_TREG_TOKEN` (a member token, so its spend is an ordinary bill) and
  `TREG_AI_GATEWAY_API_KEY`, also set on the web service for the visitor judge endpoint.
- **`agentpay reconcile`** resolves agent payments whose settlement went unanswered (older than
  `TREG_AGENT_PAYMENTS_RECONCILE_MIN_AGE_S`, default 300) from the chain, and with settlement
  `stripe` records settled payments to Stripe. Run it every few minutes when agent payments are on;
  it exits at once when they are off. **`agentpay stripe-address --network tempo|base`** creates one
  reusable Stripe crypto deposit address and prints it (setup for settlement `stripe`; run once per
  network).
