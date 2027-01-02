---
title: Archive - versioned history and cache admission
status: building
sources:
  - src/treg/archive.py
  - src/treg/catalog/hunter.yaml
  - src/treg/domain/catalog/results.py
  - src/treg/alembic/versions/0031_archive_result_admission.py
  - tests/test_cache_result_admission.py
  - tests/test_archive_batch.py
  - tests/test_archive_batch_postgres.py
  - src/treg/archive_bodies.py
  - src/treg/call_frames.py
  - tests/test_call_frames.py
  - src/treg/domain/governance/call_object_jobs.py
  - tests/test_call_object_jobs.py
  - src/treg/domain/governance/call_object_cutoffs.py
  - tests/test_call_object_cutoffs.py
  - src/treg/application/call_objects.py
  - src/treg/application/call_object_check.py
  - tests/test_call_object_check.py
  - src/treg/application/call_object_writer.py
  - tests/test_call_object_writer.py
  - src/treg/application/call_object_worker.py
  - src/treg/application/call_object_erasure.py
  - tests/test_call_object_worker.py
  - tests/test_call_object_erasure.py
  - tests/test_call_objects.py
  - src/treg/config.py
  - src/treg/infra/object_store.py
  - src/treg/alembic/versions/0032_archive_body_storage.py
  - src/treg/alembic/versions/0138_archivesnapshot_reported_headers.py
  - tests/test_archive_r2.py
  - tests/fake_object_store.py
  - scripts/smoke_archive_r2.py
  - src/treg/alembic/versions/0002_archive_tables.py
  - src/treg/alembic/versions/0003_callrecord_cached.py
  - src/treg/alembic/versions/0004_archivekey_request_shape.py
  - src/treg/alembic/versions/0011_callrecord_archive_link.py
  - src/treg/application/call/service.py
  - src/treg/application/call/settle.py
  - src/treg/alembic/versions/0039_archive_own_key_and_repeat_pricing.py
  - src/treg/alembic/versions/0120_archivekeyorg_natural_key_index.py
  - src/treg/alembic/versions/0121_archivekeyorg_natural_primary_key.py
  - tests/test_archivekeyorg_natural_key_migration.py
  - src/treg/api.py
  - src/treg/application/call_history.py
  - src/treg/bootstrap.py
  - src/treg/routers/admin.py
  - src/treg/application/asynctasks.py
  - src/treg/application/archive_erasure.py
  - src/treg/application/call_data_erasure.py
  - src/treg/alembic/versions/0067_org_archive_opt_out.py
  - tests/test_archive_opt_out.py
  - tests/test_call_data_erasure.py
  - tests/test_call_data_erasure_old_calls.py
  - src/treg/application/archive_retention.py
  - src/treg/domain/governance/archive_objects.py
  - src/treg/alembic/versions/0122_archive_retention_cursor.py
  - src/treg/alembic/versions/0123_idempotentcall_archive_key_hash.py
  - tests/test_archive_retention.py
  - src/treg/alembic/versions/0149_remove_unused_archive_indexes.py
  - tests/test_archive_drop_unused_indexes_migration.py
related:
  - architecture/data-model.md
  - architecture/proxy-model.md
  - architecture/catalog.md
---

# The archive

Two concepts, one word each: **cache** is the last confirmed useful answer for a key, served
instead of a vendor call while it is fresh and no later decisive observation invalidates it;
**archive** is every version of every answer, kept with its timestamp. The cache is the archive's
top layer. History is kept on purpose (per-key time series are a future data product), so do not
"clean it up" as waste: an `archive`-policy endpoint keeps all of it, and only row retention, when
an operator turns it on, removes a whole question nobody asked for ("Row retention"). History endpoints over it do not exist yet; a team can read only the
answer its own call got (see "The call-archive link").

Relay faithfulness extends through time: served bytes are exactly what the vendor sent, and
`size_bytes` / `content_hash` always describe the raw bytes.

## The mode switch and serving gates

`TREG_ARCHIVE_MODE` (`archive.mode()`): `off` (default) | `shadow` (record and learn, serve
nothing) | `serve` (shadow plus fresh eligible hits). Any unrecognized value degrades to `off`: a
typo must disable, never enable.

In serve mode two more gates run before any lookup DB session opens (`rollout_reason`):

- `TREG_ARCHIVE_SERVE_ENDPOINTS`, default `*`. Comma-separated exact endpoint ids,
  `capability:<prefix>` families (matched against the entry's capability) and `*`. Empty serves
  nothing: the rollback lever.
- `TREG_ARCHIVE_SERVE_PERCENT`, default `100`. A sha256 of endpoint plus team buckets teams into
  0-99, so raising the percentage keeps existing treatment teams. Out of range, or a caller with
  no cohort, fails closed. A cohort is an experiment assignment, not an authorization boundary.

Recording is independent of both gates. `TREG_ARCHIVE_SERVE_MAX_AGE_S` is a JSON map of exact
endpoint ids to an operator freshness ceiling, and `TREG_ARCHIVE_HIT_REPEAT_PRICE_PERCENT`
(default 10) the repeat price. A hub tool call (`<team-slug>.<name>`) returns through
`hub_runner` before reaching any of this ([hub](hub.md)).

## Eligibility - three gates, in order

1. **Kind.** Only a `data` read is stored (`cacheable_kind`). `action` changes the world;
   `utility` is a task-status poll or model list, where a stored "running" breaks every poller;
   `account` answers about the caller's own account and is stale the moment it is spent.
2. **Licence.** `cache: forbidden | transient | archive`, a bare string or a provenance dict
   `{mode, license_quote, source_url, checked}` (plus optional `ignore_paths`, `max_age_s`),
   written once on the provider YAML header and overridable per endpoint. Absent takes
   `archive_default_policy` (`transient`, flippable to `forbidden` by env). A judged `forbidden`
   is always respected and a missing entry is never stored. A judged entry must carry its quote,
   source and date (`tests/test_archive.py`). A deployment can also name providers in
   `no_cache_providers` (env, read at catalog load): their endpoints load as
   `cache: forbidden` and `response_retention: forbidden`, whatever the YAML says, so the
   choice stays in the deployment's config rather than the public catalog.
3. **Body in hand.** A metered answer is already buffered for the settle, so recording adds no
   latency. An own-key catalog answer is read whole only when it fits the size cap ("Own-key
   answers"). Own-tool calls (no catalog entry) are never touched.

Gates 1 and 2 are `archive.policy(entry)`. Also never recorded or served:

- a 2xx the capacity signature table reads as treg's own account running dry;
- a submission (`_unfinished_submission`): on a row that creates an owned resource or is async,
  anything but a finished answer. A job id replayed to another team would sell it someone else's
  resource. The serve path skips such rows (`_only_submits`) unless `terminal_on_submission`;
- a body failing the endpoint's `expect` rule (lookup reports `result_error` for one already
  stored);
- free final fetches and free `utility` lists that stream (`streamable_free_result`, never on a
  row marked `echoes_credential`) and `spooled_response` answers: no
  buffered body, so no empty or partial hash is recorded. A body over the 8 MiB settlement buffer
  fails before recording.

Image/video entries carry effective `cache: forbidden`, and lookup re-checks the
current policy, so old stored responses are never replayed. Async terminal evidence is the
deliberate exception: the winning finalizer stores the terminal provider JSON under
`treg://asynctasks/<call_id>` independent of replay policy, as settlement evidence, with treg's
own credentials for the provider masked on a row marked `echoes_credential` and as received on any
other (settlement reads the provider's bytes first). In the people opt-out's enforce mode it holds
the answer without the opted-out rows, and a result withheld whole is not stored. It is never cache or learning evidence, the
worker never follows result URLs in it and never stores generated media bytes.
`load_terminal_responses` reads it back for Activity, which masks treg's credentials in it on
read, on every row.

## The cache key

`archive.cache_key(method, endpoint_id, upstream_url, body, headers, scope="")` is a sha256 over
the uppercased method, the catalog endpoint id, sorted query pairs, the canonical-JSON body hash
(raw hash for non-JSON), only `Accept` and `Accept-Language` from the caller, and the sharing
scope when the answer is not public. The URL is rebuilt as the vendor sees it, before credential
injection, so a credential cannot enter the key or the stored request shape from the request
side. From the answer side, on a row marked `echoes_credential` a platform-key answer that quotes
treg's credential is stored as the caller receives it, masked (`evidence.AnswerMask`), by the call
path's recorder. A hit on a marked row is masked again with the call's credentials and treg's for the
provider, and `GET /calls/{id}/result` masks treg's on every row, which covers a copy kept before
([proxy-model](proxy-model.md), "Answers that quote a credential"). On a row not so marked, a 2xx
that quotes a credential is relayed as received, stored as received on a call on treg's key, and
served so on other teams' hits; marking the row `echoes_credential` is the remedy.

### The stored request body

The key row keeps the request shape (`req_method`, `req_url`, `req_headers`, `req_body`) for the
readers below; a lookup never reads it, because the key hash is taken from the caller's own body.
A body within `archive_max_request_body_bytes` is kept as sent. A larger one is kept as a marker
holding only its sha256 and its size (`archive._request_body_to_keep`): inline media in a request
is large and rarely asked twice. `archive.stored_request_body` is the one reader of the column
and tells the three cases apart (kept, no body, omitted); a body that itself starts with the
marker's prefix is stored as a marker too, so a stored value with that prefix is never a caller's
bytes. For an omitted body:

- a hit answers as for any other key;
- `resolve_result` returns `request.body_text: null` with `request.body_omitted: {sha256,
  size_bytes}`, so the absence is never read as a request without a body;
- shadow evidence (`application/arena_insights._evidence`) leaves the call out, as it
  does a call whose key is gone.

Rows written before the limit keep their bytes and read as before.

## Own-key answers

An own-key catalog call (tier `tool`/`credential`) is looked up before the relay and recorded
like a metered one. After the relay its 2xx is read whole only when it fits
`archive_max_body_bytes` (`settle._read_whole_if_small`, bounded, before headers go out); one
that does not fit, or declares a larger `Content-Length`, streams untouched and is not recorded,
never as a prefix. The relay asks for identity encoding (`force_identity`) and a vendor that
compresses anyway is not recorded (`_identity_encoded`). A caller body the path never read cannot
key the question: no lookup, no recording. **An answer that quotes the team's own credential back
is never recorded** (`_echoes_own_credential`, failing closed when the renderings cannot be
built); on a row marked `echoes_credential` the caller receives it masked. Masking does not
depend on the archive: on such a row an own-key answer is read the same bounded way when nothing
will be recorded, while every other row's answer then streams as it comes
([proxy-model](proxy-model.md), "Answers that quote a credential").
The same guard, provenance and sharing apply to a metered call riding treg's
pay-per-use OAuth app (`billed_oauth`): the token is the team's.

**A hit on an own key is free**: nothing is reserved or settled (non-negotiable 1), and
`cache_price` reports `free`.

### Sharing: whose question is it

The licence says whether bytes may be kept; `archive.sharing(entry, own_credential=...)` says
whose question the answer is. "The vendor allows storage" never implies "the answer does not
depend on who asked".

| Who asked | `scope: any_account` | `scope: own_account` |
|---|---|---|
| treg's platform key | `public` | (never) |
| the org's own credential (API key or OAuth token, metered or not) | `org`, or `public` only where the endpoint declares `cache.sharing: public` | `connection` |

Sharing is enforced by the key, not by a read-time filter: `scope_tags` folds `org:<id>` or
`conn:<id>:<sorted bound secret ids>` into `cache_key`, so a private history lives under a hash
nobody else computes and its timer learns only from its own answers (a reconnect is a new secret,
hence a fresh history). A caller tries its scopes most specific first (connection only; org then
public; public only) and records under the first. `ArchiveKey.scope` (`org` | `conn` | NULL =
public) names the kind of key.

`cache.sharing: public` is an endpoint declaration only: `_validate_cache` refuses it on a
provider header, on an `own_account` endpoint, and any value but `public`. It is never inherited
from a provider's licence.

### Opting out: a team that wants nothing stored

A team admin opts out with `PATCH /orgs/{id}/settings {"archive": false}`. The setting is
`Org.archive_opt_out_at`, a timestamp rather than a flag because the moment the team objected is
the processing record a data-protection request asks for. It rides the call runtime's
`OrgSnapshot`, so the gate costs no query.

The gate is a full bypass on every tier: no lookup and no recording, so no key hash reaches the
settle and no `ArchiveKeyOrg` mark is written. The team is not served public answers either: a
hit touches demand and marks the team against the question, and the promise is "we do not record
what you asked". `cache_outcome` reads `org_opt_out`. A call in flight at the switch, or
made within a minute of it in another process ([the caller
cache](multi-tenancy.md#the-caller-cache)), may still land a recording; an erasure run after that
removes it.

A call on an end user's connection takes the same bypass (`cache_outcome` `end_user`): see
[end-user-connections](end-user-connections.md).

**Erasure is a separate act, never a side effect of the switch.** Team deletion and
`treg-worker admin erase-archive --org <id>` run `application/archive_erasure.erase_org`. Both
refuse a team still in the archive: with the gate shut nothing new is recorded while rows go, so
there is no sweep, pending state or call-recorder coordination. What is "the team's" is decided in
governance (`teams.private_archive_key_ids`, `teams.erase_archive_rows`): every key under the
team's `org:`/`conn:` scopes with its snapshots and request shape, plus every `ArchiveKeyOrg`
mark. Erasure also deletes the team's historical `CallComparison` rows
(`domain/feedback/comparisons.py`, `delete_for_org`, in the final cleanup transaction).
Platform-key answers are public questions and stay
by default. Once the marks go, the archive no longer names the team; `callrecord` still keeps the
team's `params_hash` per call.

On request (`erase-archive --include-sole-public`), erasure also takes the public keys only this
team paid for (`teams.sole_public_archive_key_ids`: marked by it and by no other team). A question
another team also paid for stays. Marks are the only record of who paid for a public answer, so
the phase acts on whether a mark exists, never on the endpoint: a public key the team has a mark
on and no other team does goes, whether or not its endpoint serves today (a mark written while it
served, or before marks followed the allowlist, still counts). Since a paid call is marked only
where the archive serves ("Pricing a hit"), a public answer the team paid for without a mark is not
found and stays, as every public answer does by default, and another team's payment that left no
mark is not counted, so that answer can go with this team's. These keys are found through the team's marks, so this phase
runs first, before the private phase deletes the marks. It reads every candidate before anything
is deleted, a page of marks (`teams.archive_mark_hashes`, by `key_hash` from a cursor) per capped
statement, so the read fits the cap however many questions the team paid for. An erasure of the
same team running alongside (an owner delete, a second worker) can delete the marks at any moment,
so the mark count is read before and after; fewer after means pages were read against vanishing
marks, and the job raises before deleting anything. Each batch then re-checks only that no other
team has paid for the key since; it does not require the team's own mark. A plain erasure that
finishes before the public phase starts still leaves nothing for it to find, so the run order
matters. Candidates are held in memory. It deletes keys and snapshots through
`teams.erase_archive_keys`, which leaves marks alone. Unlike a private key, a public key can gain
a snapshot from another team's call between the orphan judgment and the delete. That snapshot
goes with the key, and its object, if new, is recorded for a later check (below). The cost of the
phase is that other teams lose future hits on those questions; their next call goes live and
re-records.

Order matters:

1. Objects before rows, in key batches, in short transactions with no connection held across
   object I/O (non-negotiable 3).
2. `teams.archive_bodies_only_under` judges in one anti-join which content hashes no other key's
   snapshot shares (bodies are content-addressed and shared across keys); those objects are
   deleted and dropped from the in-process upload cache (`archive_bodies.forget`).
3. Only then the rows. A failed object delete stops the pass before the rows, so a retry starts
   from them; deleting a row first would orphan its object for good.
4. In the rows' transaction, after its last delete, `teams.finish_archive_erasure` puts on
   `archiveobjectpending` every object-stored hash the deleted snapshots named. After the last,
   also when a user's several teams go in one transaction: a recorder locks its key and then reads
   this table, so the other order can deadlock. An object step 2 left may lose its other key at the
   same moment, that key's deleter still seeing these rows, or that key may keep its bytes in the
   database. An object step 2 deleted may have been uploaded again before the rows went. With no
   object store configured, step 2 deletes nothing and every object is left to this record.
   Row retention checks it after the grace period and deletes it if no object-stored snapshot
   references it. With row retention off, the row waits until it is turned on.

Passes walk the team's keys by id from a cursor, and every statement in them runs under a
Postgres `statement_timeout`. One long transaction holds back the cleanup of old row versions in
every table, the hot `org` balance row included; a pass that runs over the cap fails the job
instead, and what earlier passes committed stays erased. That is why `body_of` is not a foreign
key (alembic 0094): with no index on it, Postgres checked each deleted snapshot with a scan of
the whole table, and no batch fit the cap. `erase-archive --dry-run`
(`archive_erasure.count_org`, with the same `--include-sole-public` switch) reads the same
archive passes and deletes nothing. It reports keys, snapshots, marks and distinct bodies (the
bodies count is an upper bound, because a shared body stays); `CallComparison` rows are not
included in the dry-run summary.

Endpoint running totals subtract what each DELETE returned, so two erasers subtract once, and
move in endpoint order, the order `archive.flush_stats` visits the same rows in (it holds at most
one of them at a time, and gives up on a held one after a short lock timeout), so the two cannot
deadlock. An erasure moves them after its last archive row, with the record of step 4
(`teams.finish_archive_erasure`): deleting several teams in one transaction would otherwise hold a
totals row while it needs the next team's rows. The worker prints the running totals to stderr after every committed batch. Because
another process's upload cache cannot be told, `archive_bodies.prepare` trusts a remembered
upload only after one `head` confirms the object still exists. Accepted race (documented in the
module): another team records identical bytes between the orphan judgment and the delete; its
snapshot then reads as "bytes not on file", which every reader treats as a miss.

### Erasing specific call data

An erasure request about specific calls (a person asking that their data go, or a team that looked
itself up) is narrower than `erase-archive`: the team keeps its account, its billing and audit rows,
and every call not named. `application/call_data_erasure.py` runs it in two steps.

**Find.** `treg-worker admin find-call-data --org <id> [--days 30]` reads the values (an email, a
phone, a profile URL) from stdin, one per line, and lists the team's calls in that window whose
upstream URL (`callrecord.path`, which holds a value an endpoint puts in its path), archived request
shape (`ArchiveKey.req_url`, `req_body`), error evidence, comparison input or async task request
(`AsyncTaskRecord.settlement_basis`) carries one of them, lower-cased or URL-encoded; a stored
text that holds a backslash is also read with its JSON string escapes decoded (`\uXXXX`, surrogate
pairs, `\/`), so a name an ASCII-only encoder wrote is found, and a comparison input is also
searched for the values as such an encoder writes them. Read-only: it
walks the window by time, reads pages of capped statements with a pause between them, and
the values never reach the command line or the output: only call refs and where each matched.
A call kept as an object ("Call objects") is searched by its row's `request_text`, and by its object where
the text ends with `call_objects.CUT`. When storage does not answer, the search is an error, not a shorter
list; `searched_in_part` names the calls whose request is nowhere whole.

**Erase.** `treg-worker admin erase-call-data --org <id> --call <ref>... [--review <id>] [--mark <id>]`
is a dry run that prints what would go and a fingerprint; the same command with
`--execute <fingerprint>` plans again, refuses a changed plan, then erases. A call is named by its
`call_ref` or numeric `callrecord.id`; a call, review or mark of another team is refused, and so
is a row with no `call_ref` (a local run), which the empty ref cannot single out. An async call
whose audit row was shed under back-pressure is named by its `AsyncTaskRecord`, which then gives
the team and the endpoint. A named call brings its own descendants (`<ref>:…`: routed attempts,
hub steps, polls, checks, the own-key fallback), read from an hour before to an hour after the call
(`audit.CHILD_ROWS_MAX`), since a prefix match cannot use the `call_ref` index. After it too, because a
fallback and the polls of an async submission are sent once the call's own row is written. A
descendant whose own row was shed is found by its `AsyncTaskRecord`; one that has neither is unknown to
the plan. The other children of a parent whose row was shed are looked for around the named child. A named child call brings the calls it was made for
(`a` for `a:r0`) only for what wraps its answer: their replays and error evidence, and, where the
parent's `served_call_ref` is the named call or one of its descendants, the parent's archive link
and archive key. A parent's request, its async task and its other children stay: each of those is
its own question, and find-call-data names it when it carries the value. An archive key that a
call left in place (a sibling, or a parent that did not serve the answer) also points at stays,
with this team's mark on it; the plan lists those calls in `other_calls_on_archive_keys`, and
naming them too erases the key. An unrelated call of the team that asked the same question holds the
same person's data: while a retry of it replays from the key (the trim dropped its own copy), the
plan refuses and lists it in `calls_to_name_too`, so its answer is neither lost unseen nor left
behind. The execute plans again, then checks once more after it deletes the keys, in case the trim
added one in between. If no snapshot names an object it deleted, it rolls back and asks for that call. Otherwise it
finishes, since a rollback would leave snapshots that name deleted objects for the trim to trust, and
lists the calls in `replays_lost`: their retries answer 410, and naming them in another
run erases the rest of what they hold. A call that still has its own copy, or whose retry window has
ended, does not block, and is not listed: it keeps that copy unless it is named. For the named calls and their descendants:

- the error evidence a row holds becomes `<erased>` (`evidence_retention.erase_for_calls`); a
  column that held none stays NULL, so a successful call does not read as a failure. The three
  call row changes here are also made on every copy of `callrecord` that exists
  ([data-model](data-model.md), "weekly partitions and a 64-bit id"), and
  the calls that lose their archive pointers or stored URL are listed for copies kept outside this
  database ([data-model](data-model.md), "Removals of call records");
- the archive pointers on the rows go (`archive_*`, `served_content_hash`), so
  `GET /calls/{id}/result` reports nothing on file;
- the stored upstream URL keeps only its origin and `params_hash` goes, as on a call recorded with
  `forget_request`;
- a finished async task's settlement basis keeps its price rule and amounts but loses the request
  it froze (`asynctasks.erase_requests`); a task that has not finished still settles from that
  request, so the plan refuses the call until it has;
- the archive keys behind the calls (their answers, and an async call's terminal answer) go with
  their snapshots through `erase_archive_keys`, so the running totals move by what was deleted;
  a key another team has also paid for stays, and only this team's `ArchiveKeyOrg` marks go;
- object bodies go before rows, and only bodies no other key's snapshot points at
  (`archive_bodies_only_under`); a failed object delete stops before any row changes;
- an `IdempotentCall` on the calls, finished or still storing its answer, keeps its money but answers a retry with 410 `erased`,
  never an empty success or the erased archive answer;
- the team's reviews and marks on the calls, comparisons with the calls on either side, and any
  `--review`/`--mark` named go;
- an object of its own ("Call objects") is unreadable at once and queued for deletion, now and again after
  `DELETE_AGAIN_AFTER`. `call_object_deletes_open` counts these: **the erasure is complete when
  `treg-worker archive call-objects` reports no open delete**, not when this command ends.

**Calls kept as one object.** The hash on such a row leads to other calls' copies of the same question only, so
it neither deletes a key of the archive's tables nor keeps one. A call with no row and no task can be named by
its own reference while its object or queued upload exists; its children are looked for around the moment the
frame says it began. `call_objects` in the plan also lists, where a bucket is configured, calls whose row does
not say how they are kept (`TREG_OLD_CALLS_REQUEST_TEXT` off). When storage does not answer a question the plan
needs, it is an error and nothing is erased.

**Old calls.** Where old call records are read from ClickHouse ([old-calls](old-calls.md)), the plan
asks there too, by the same line, before it opens its own session: for the named calls, the calls
they were made for and the children of both. It adds what it finds to the rows here, whatever their
age: until they are dropped, only these hold error evidence, and a call that one side lacks is still
found on the other. ClickHouse is not asked about a call that is here and was made an hour or more
after the line, since its whole run is here too. treg never writes there: the execute lists each call in
`callrecordremoval`, with or without a row here, in the transaction that erases the rest, and every
reader applies that table to what it reads, so the call reads as erased before the operator's own
job has applied it.

The search asks there as well, first. It walks the team's old calls in the order they are stored,
one page and one query at a time, with a pause at least as long as the query took, so it holds at
most one of the few places at ClickHouse and half of the time none. A read that fails, of a page here or of the
plan above, is asked again twice, some seconds apart, and what was read before it is kept; then the command ends
with the error and no list. Error evidence is
not kept there. While `callrecord_legacy` exists ([data-model](data-model.md)) it still has the evidence of rows that
`callrecord` no longer has, so the search reads its evidence too and the plan counts it; the erasure blanks it with the
other copies. Once the row is dropped from every table here, there is nothing of it to find.

What the operator sees:

- Run `find-call-data` and `erase-call-data` with the `TREG_OLD_CALLS_*` settings of the web service. Without them
  they read `callrecord` alone. They refuse, erase nothing and name the settings while `callrecord_legacy`, the table
  that the partitioned one replaced ([data-model](data-model.md)), has a lower id than `callrecord`: those calls would
  be missed. A legacy table whose rows are all in `callrecord` is no obstacle. A registry without ClickHouse
  can run them again once it has dropped the legacy table, which it does when it no longer needs it, also when it
  is retention that took those rows from `callrecord`.
- Calls that `TREG_CALLRECORD_RETENTION_DAYS` dropped, with no legacy table and no ClickHouse, are gone: they are not
  found, and the commands do not say that there were any. Nor do they when an operator's ClickHouse has them
  and only the settings are missing.
- While a week is being dropped, which takes some minutes, both refuse with "a week of callrecord is being dropped":
  its calls and their error evidence are out of sight but still there. Run the command again.
- When ClickHouse is down, slow, busy or answers in part, the output has the one error "the older
  call records in ClickHouse could not be read", no fingerprint, no list of calls and exit status 1. Nothing was erased,
  no object either: run the same command again. The execute reads ClickHouse for its own plan and
  deletes only after that.
- `old_calls_scanned` in the search counts the rows read from ClickHouse, `calls_scanned` those of this
  database. While both have a call, both count it.
- `old_call_refs` in the dry run names the calls that lose what is stored of them and that ClickHouse has;
  `old_calls_listed` in the result counts them. `calls_scrubbed`, `calls_unlinked` and `calls_trimmed` count
  rows of this database, so for a call that only ClickHouse has they are 0.
- `old_request_texts_searched: false` in the search means that `TREG_OLD_CALLS_REQUEST_TEXT` is off: of a
  call kept as an object that only ClickHouse has, the request was not searched.
- A dry run's fingerprint does not depend on which side has a call, so it stays valid over midnight.
  It changes when error evidence goes with the rows that are dropped here: run the dry run again.
- Where `TREG_CALLRECORD_RETENTION_DAYS` equals `TREG_OLD_CALLS_AFTER_DAYS`, run `find-call-data` again if it
  ran over 00:00 UTC, on any day: a week dropped here meanwhile can take a day that the search left to this
  database.
- Another team's old call is "not found", not "belongs to another team": a read there is bound to
  the team. So is a call from before the team was made (`Scope.team_since`).

Accepted limits: the archive is not opted out meanwhile, so a new call asking the same question
records it again; a question another team also paid for keeps its answer, since that answer is
also theirs; logs and analytics events are outside the database and follow their own retention.

Team deletion sets and commits the opt-out, calls `erase_org` after its request session has let go
of its connection and before the cascade (a failure keeps the team, opted out, for a retry), then
cascades. `cascade_delete_org` deletes the archive rows itself (the archive keys have no FK to the
team, so the FK-walking guard test cannot see them), which keeps every other deletion path from
leaving rows behind, at the price of objects those paths do not clear. Out of scope on purpose:
async terminal evidence (public key, no team provenance), the `callrecord` audit trail and the
idempotency replay store.

## Pricing a hit

A metered hit goes through the same reserve and settle as a live call: the hold is reserved
before the lookup and settled once, whatever answered. Only the amount differs, per team and per
question: a team's first billed call on a question pays full price whether the vendor or the
archive answered (the archive saved treg a vendor call, not the team its first price); from its
second call on, a hit settles at `archive_hit_repeat_price_percent` of the live price. A forced
live call (`Cache-Control: no-cache`) is billed and counts.

The evidence is `ArchiveKeyOrg`, one row per (org, key_hash), written by
`archive.note_org_use(s)_in_transaction` inside `_platform_settle` (the allowlisted write
`archive_org_use_in_settle`), so the mark lands with the charge or not at all. It is an atomic
upsert against the pair's primary key (the key, not any lookup, arbitrates concurrent counting); batches go in `(org_id, key_hash)` order and a write error propagates so
charge and marks roll back together. Only a question that can be a hit is marked: a storable
endpoint on the serving allowlist (`archive.markable`). Most recordings are one-off questions on
endpoints that never serve, and each mark is an insert into two large indexes inside the settle
transaction. One exception: a call whose recording the recorder shed (its queue full) is marked
wherever it is, because its key's timestamps did not move and the mark is then row retention's
only sign that the question was just paid for. The price reads whether the team has a mark, not
how it got one: a mark written before marks followed the allowlist, or while the endpoint served,
still makes the team's next hit a repeat. A team with no mark on a question pays full price on its
first hit, so on an endpoint newly added to the allowlist a team's first hit on a question it paid
for while the endpoint was off is billed at full price once, then repeats as usual. `lookup` reports
`repeat_for_org`; the settle scales the raw amount (floor division) before the ledger applies the
margin. `tool_called` carries `cache_price` (`full` | `repeat` | `free`). 100 restores "a hit
bills like a live call"; 0 makes repeats free.

A hit is settled from the stored answer. A `settle.reported` path reads the stored body as it
would live. The body carries no provider header, so for a row whose `settle.reported` reads a
header, `record()` keeps that one header's raw value on the snapshot (`reported_headers`,
`{name: value}`, the value null when the provider sent none; NULL for a row that reads no header),
and `lookup` hands it to the settle with the served
snapshot. The hit then settles as the live answer did ([money](money.md)): a stored figure is the
charge, a stored absence is 0 under `missing: 0`. A snapshot with nothing stored for the row's
current header (every row older than migration 0138, or one recorded while the row read no
header) leaves the figure unknown: `missing: 0` does not make it free, and it settles by the
outcome and `bill`, then the hold. The stored value feeds settlement only; the answer the caller
receives on a hit carries no provider header.

The mark is keyed by `(org_id, key_hash)` and nothing else, so writing one takes no number from
a sequence: a counter that can run out would make every first-time settle roll back, and a routed
call, which marks all its children in one transaction, would go unpaid whole. `id` is the retired
serial key (revisions 0120 and 0121 moved the primary key without rewriting the table): it is
nullable, has no default and is read by nothing; only code older than 0121 still assigns it, from
its sequence, during a rolling deploy. Dropping the column and its sequence is a later contract
revision.

0121 attaches a unique index on `(org_id, key_hash)` that 0120 makes sure exists. 0120 builds it
itself only on a small table (at most `BUILD_IN_MIGRATION_MAX_ROWS` rows, a bounded count); on a
larger one it refuses at once and prints the `CREATE UNIQUE INDEX CONCURRENTLY` statements to run
by hand before the deploy, because a concurrent build of a large table can outlast a deploy's
time limit and leave an INVALID index for every later deploy to rebuild. A lock timeout during
the small build is raised as a plain error, so `maintenance` does not retry a build from zero.

## Serving

`archive.lookup()` runs at the relay's position: after every access, deny and cap gate and after
the reserve, replacing only the network trip. The response carries `X-Treg-Cache: hit`,
`X-Treg-Fetched-At` and `X-Treg-Age`; the audit row carries `cached: true` (`CallRecord.cached`
is declared last in the model to match ALTER TABLE's append position). A hit is not an
observation: no snapshot, no learning, only a fire-and-forget `last_requested_at` touch, the
demand signal the pruner reads. A process writes one key's touch at most once per interval
(`_TOUCH_EVERY_S`): every hit on a key writes the same row, and a burst on one question would
otherwise queue its writers on that row's lock. A write that fails or times out clears its
key's mark, so the next hit tries again. The marks are bounded: when they are full, those whose
interval is over go first, and if they are still full only the oldest goes, so one key may write
once early and every other key keeps its mark. `lookup` uses the API pool on purpose so it never queues behind the
archive's own background writes. A metered hit leaves through the live answer's hand-off, so
`strip_reported_charge` removes the provider's reported charge from it as from a live answer.

Freshness: `ttl_for(entry)` gives fixed starting guesses by capability prefix; a positive learned
`ttl_s` replaces them. Serving takes the minimum of the learned TTL, the vendor
`cache.max_age_s` (`declared_max_age_s`), the operator ceiling and the caller's `X-Treg-Max-Age`;
the static default never caps a learned TTL. A **volatile capability** (`volatile_max_age_s`: a
segment `live`, `realtime`, `quote` at 60 s, `price` and `hot*`/`trend*` at 300 s) is a hard
ceiling even over a learned timer, because the learner cannot tell "flat over the weekend" from
"stable".

Caller controls are always honored: `Cache-Control: no-cache`/`no-store` forces a live call (the
read-after-write escape; the archive never guesses cross-endpoint effects); `X-Treg-Max-Age`
tightens, never widens; malformed values are ignored. Lookup returns None on every uncertain
branch, and a fault anywhere in lookup degrades to a live call.

## Result admission

`domain.catalog.results.classify` reads the buffered bytes, never rewriting them, into `found`,
`empty`, `error` or `unknown` with bounded reason codes. Result-aware behavior applies only to
endpoints with a verified adapter and a nonempty hit/miss expression (`has_result_rules`), reusing
`Adapter.is_miss`, and to a row with a verified adapter that declares a `miss` rule (for a 2xx or
a 4xx status), judged by its outcome declaration ([catalog-schema](catalog-schema.md)); a capability that must never be routed can opt in through a
`routed: false` contract ([catalog](catalog.md)). A 2xx failing the `expect` success rule is `error` /
`expect_failed` before any adapter reads it, but a value listed in the rule's `misses` is judged by
the adapter. A
row that needs a strict check of its own names an `error` plugin, so an answer the plugin rejects is `error`, which the
archive treats as it treats `unknown`.

`ArchiveKey.result_state` / `result_snapshot_id` track the last decisive found or empty
observation, separately from the newest snapshot; `result_observed_version` marks the newest
version assessed, so a version appended by an older binary invalidates the saved decision. Legacy
keys are classified lazily; lookup rechecks the candidate body against current rules and never
searches behind an explicit empty. The pointer has no FK (a snapshot is deleted only with its whole
key), avoiding a cyclic foreign key.

For result-aware endpoints: only found-to-found counts stable; found-to-empty counts a change and
invalidates serving; repeated empties neither grow nor shrink TTL; empty-to-found restores
eligibility; errors and unknowns add history but never replace decisive evidence or learn. A
retained positive result expires at its own timestamp. Endpoints without rules keep latest-snapshot serving and learning. Byte retention and
dedup stay independent of usefulness, and invalidation lands only when the background recording
commits: it is not a synchronous guarantee.

## The learner and comparison

The learner runs inside the recorder on decisive refetches of a known key. AIMD on `ttl_s`: stable
grows x1.5, capped by min(30 d, vendor `max_age_s`); changed halves, floored at 60 s. A key whose
first 4 refetches all changed marks itself `TTL_NEVER` (-1), never served until a stable refetch
resets it.

Comparison: identical raw hashes are stable; otherwise `_ignored_matches` compares JSON with
sorted keys and compact whitespace, after deleting declared `cache.ignore_paths` (`[*]` selects
array elements; missing paths are no-ops). Array order, length, types and other values stay
significant. Duplicate keys, precision-losing numbers, invalid JSON and unavailable bodies fall
back to raw hashes. Stored bytes, hashes and served responses never change. Declare an ignore path
only for a field the provider changes on every request without changing the answer (request ids,
credit counters, processing timestamps); never mailbox values, scores or statuses.
`test_catalog_preserves_ignore_paths_and_defaults` pins the shipped declarations. A
comparison-only `cache` mapping asserts no licence. `ArchiveKey.volatile_paths` is retained for
schema compatibility only.

The pre-read loads at most the latest and decisive snapshot bodies before the DB write, closes its
pointer session before JSON work or object I/O, and passes only matched snapshot ids into
`_store_locked`; a baseline that changed concurrently falls back to raw hashes rather than
holding a row lock across I/O.

## No refresh in advance

Nothing re-asks a stored question on treg's key. A copy past its window is a miss, and the next
caller's ordinary call replaces it (`lookup`, then `record`). No code writes
`origin="refresh"`; the admin report's `refreshes_today` still counts such snapshots.

## The recorder

Hooked right after `_buffer_response`. `archive.record()` is fire-and-forget with audit's
discipline: a pending set bounded by count (512) and body bytes (256 MiB; each task holds its
body), and failures logged at ERROR so a lost recording clears `FaultCaptureHandler`'s threshold
(free degradations such as a lookup falling back stay at WARNING). `drain()` runs on shutdown
before `analytics.drain()` and removes the tasks it gathered itself (the busy-spin this avoids is
pinned in `tests/test_audit.py`). A recorder crash cannot fail a call.

Every write (`_store_first`, `_store_locked`, `_touch_write`, `prune_once`) uses
`background_session_maker` (`tests/test_db_pool_isolation.py`). At most two recordings touch the
database at once (`_MAX_CONCURRENT_WRITES`, paid per process); the 30 s bound covers wait plus
write so a stuck queue sheds rather than wedges. A recording or touch waits for its locks and slot
once, for at most two thirds of that bound, and gives up there; a recording's comparison
(`_ignored_matches`) and write then run in that one slot with whatever is left of the bound, never
less than the last third (`_admitted_write`). A write the deadline cancels mid-statement leaves its
connection unusable: the pool drops it, and behind a transaction pooler the server connection is
closed and reopened too. A recording that queued twice, once to compare and again to write, met
the second queue behind every later arrival's first, so under sustained load it reached its write
slot with no time left. When writes arrive faster than the slots drain, the queue now sheds its
excess and every slot it grants goes to a write that can land. An in-process per-key lock is taken before the
semaphore so duplicates do not consume both slots. Once admitted, the writer locks and refreshes
the `ArchiveKey` row before reading the newest snapshot and allocating version N+1 (the refresh
matters because the earlier unlocked lookup filled the identity map); the row lock serializes
processes on Postgres, and version conflicts go to the bounded retry for SQLite and first-key
races. A question's first answer has no row to lock. On Postgres `_store_first` writes a caller's
first answer to a public question as one statement, its own transaction: key, version 1 and the
pointer between them. It writes nothing when the question is on file, or when the row would name an
object that row retention has any mark on, and `_store_locked` then records the answer; so does every recording
that is private, a task's terminal answer, or the process's first for its endpoint (whose
statistics row must exist first). `_store_locked` inserts a new key and version 1 in one
transaction, without a second read when the comparison just found no key, and a process that loses
the race for the key hash retries as a later answer. Both paths take their columns from
`_new_key_fields` and `_snapshot_fields`. The one statement must not lock a retention mark: it
would take it before the key, `_store_locked` takes it after, and the two could deadlock. A caller's recording, a touch and a running-total flush commit without waiting for the
WAL flush ([data-model](data-model.md), "Commits that do not wait for the WAL"); a task's
terminal answer, a private
recording whose body went to object storage (erasure finds the object only through its row), row
retention and erasure commit durably. The body prune does not wait: a strip a crash takes back is
found again by the next pass.

**Counted vs kept.** Statistics and the raw `content_hash` are recorded for every observed answer.
Bytes are kept only under a `transient`/`archive` policy and within `archive_max_body_bytes`
(skipped whole, never truncated). Consecutive identical answers dedup via `body_of`; an identical
answer arriving where bytes were never kept stores them, so a policy upgrade heals forward. DB
bodies compress with zlib when it shrinks them (`enc`; under 256 bytes stay raw); every reader
unpacks. Do not store bodies as rebuilt JSON values: that breaks the byte-verbatim promise the
hashes depend on.

In the people opt-out's enforce mode a hit on a people tool is checked against the list each time
it is served: a cut hit loses the listed rows, a withheld one releases the hold and never falls
through to the provider, and a cut fresh answer is never recorded. `GET /calls/{id}/result` and the
review judge check the stored question and answer as they read them
([suppression](suppression.md#enforce-mode)).

## The call-archive link

`record()` returns `(key_hash, content_hash)`, which the call service writes onto `CallRecord`
(`archive_key_hash`, `archive_content_hash`). `archive.resolve_result` walks row, key, newest
snapshot with that content hash, `body_of` carrier, and returns the pre-injection request shape
plus the answer; a hash-only version reports `stored: false`, and a key or answer no longer on
file (erasure, row retention) returns None, which the route reports as `expired`. `GET /calls/{id}/result` exposes it
to members of the row's org, whole: the route reads the pointer, closes its session, and the bytes
come from object storage or the row with no connection held. A successful direct async submission
without an audit pointer looks up its `AsyncTaskRecord` by call ref, team and pinned tags.
Pending, failed and timed-out tasks report their state in `note`. For a settled task, the
request session closes before `load_terminal_snapshots` reads the stored terminal JSON and
status, and `GET /calls` / `GET /activity` set `has_result` true when that snapshot is present. `offset`/`limit` (`_page_result`) cut
a page of characters after masking, so pages join into the masked whole; MCP clients cut long
tool replies, so the MCP `call_result` always pages and puts `page` (total, next offset) before
the body. The call row scopes the read to the team, pinned tags and any requested end user.
With `strip_reported_charge` on, the read removes the provider's reported charge from a metered
answer unless the request keeps it
([proxy-model](proxy-model.md), "The provider's reported charge"); the snapshot itself keeps the
provider's bytes, which repeat hits settle from.

A direct platform call without readable archive bytes can recover an unexpired
[private answer copy](media.md#private-answer-copies) in the same scope. The list views include
these copies in `has_result` using one token lookup per page. Call and team erasure revoke the
links in the erasure transaction.

A routed parent's result keeps its `children` and reads the one whose ref exactly matches
`served_call_ref` in that same team, pin and end-user scope. The child list runs from the first
attempt's start (`<ref>:r0` less its duration and a queue margin) to the parent's row, at most
the preceding hour (`audit.child_rows_since`). This bounds the prefix scan under collations where
`LIKE` cannot use the ref index. The list view's `has_result` describes each row's own storage.
Only a read by ID resolves the parent's answer.

The parent's `served_content_hash` must still be present after erasure checks. It identifies the
bytes delivered as `raw` ([data-model](data-model.md)). For a matching child archive pointer,
`resolve_result(verify=True)` checks those bytes before masking. For a settled async attempt,
`load_terminal_snapshots` can supply them under the submission ref even when the audit pointer
names a ticket. Its bytes must pass the same hash check. When the child's row declares
`provider_cost`, the archived bytes may also match with that field removed. An answer changed before delivery or
archived by another poller can fail that check. Never substitute another attempt. A 202 remains
a receipt and points to task progress even after settlement. Only an explicit false
`route_cost_hit` identifies a miss on an unlinked successful parent.

Failure evidence (`error_*`) stays admin-only. Rows without a link stay that way: matching them to
answers by size and time could show a team another team's answer, or undo an erasure.

## Body storage and R2 double writing

`archive_bodies` owns body preparation, object reads, the upload queue and storage observations;
`archive.py` owns keys, snapshots, transactions, learning and pruning.
`infra.object_store.ObjectStore` exposes put, get, head and delete. An archive body's name is the raw
body's SHA-256 with no prefix, whichever form is stored ("Compressed objects" below); PUT sends a SHA256 checksum and GET verifies size and the full hash
before returning bytes. The bucket also holds named objects, such as hosted media and call objects
(below), whose name is not the hash of their bytes, so a read cannot verify them by name.
`ArchiveSnapshot.body_storage` is `db`, `both` or `r2`; NULL is the legacy DB path and does not
promise bytes were retained. R2-only snapshots have no `body_of`.

| Setting (`TREG_` prefix) | Values | Default |
|---|---|---|
| `ARCHIVE_BODY_WRITE` | `db`, `both`, `r2` | `db` |
| `ARCHIVE_BODY_READ_LOOKUP` / `_RESULT` / `_TERMINAL` | `db`, `r2-first` | `db` |
| `ARCHIVE_BODY_COMPRESS` | `true`, `false` | `false` |

Server startup refuses `r2` writes unless all three reads are `r2-first`, and refuses any R2 switch
without the four `ARCHIVE_OBJECT_STORE_*` settings, before opening DB connections.
When R2 writes are enabled, `treg-worker asynctasks settle` opens the store for terminal answers.
If credentials are missing, it warns, continues settling holds and saves terminal answers in the database.
`scripts/smoke_archive_r2.py` runs a real PUT/HEAD/GET outside CI against the dev bucket only.

Invariants:

- **No object I/O under a row lock or a checked-out connection.** Uploads finish before the
  writer's transaction; readers collect an `archive_bodies.pointer` in a session, close it, then
  `archive_bodies.read`, opening a new short session only for DB fallback bytes. This holds for
  lookup, result, terminal, admin, Arena and replay reads.
- **A failed upload never publishes a pointer.** Eligible bytes fall back to a DB copy (`db`
  plan) in both R2 write modes, including terminal evidence in R2-only mode. A successful upload
  followed by a failed transaction can leave an unreferenced object; that is accepted.
- **A failed read never returns a different version.** `r2-first` tries the selected snapshot's
  hash regardless of `body_storage`; missing, timeout, error or checksum mismatch falls back to
  that exact snapshot or carrier, else unavailable. A successful `r2`-only write has no DB copy,
  so an R2 read failure is a cache miss. Authorization, key scope and result selection precede
  body resolution.
- **Uploads are deduplicated per process**: concurrent same-hash uploads share one leader flight
  (followers hold no slot and cannot cancel the leader), and a bounded LRU of completed hashes
  skips PUT, re-checked with `head` (see "Opting out"). A GET that finds an object missing or
  corrupt invalidates its entry.
- **Bounded and separate budgets.** R2 has its own concurrency and pending count/byte budgets
  (`ARCHIVE_R2_*`); admission failure falls back to the DB queue. Retryable failures (`timeout`,
  `rate_limited`, `upstream_error`, `store_error`) get one retry inside the same deadline; SDK
  retries stay disabled. Terminal evidence bypasses best-effort admission and retries
  synchronously before its DB write, because its settlement has already committed.
- Logs and events carry bounded reason names and the exception class, never exception text, keys,
  bodies or credentials.

`archive_body_stored` and `archive_body_read` are best-effort completion events; `tool_called`
never waits for archive work. A routine outcome (stored or deliberately not stored by policy, read
from its configured source, each in one attempt) is sent at `TREG_ARCHIVE_BODY_EVENT_SAMPLE_PERCENT`
(default 1); a timeout, failure, drop, retry or fallback is always sent. A record timeout is
expected shedding and logs a warning, not an error: its `archive_body_stored` event is the record.
Per-process counters reset on restart and are not fleet totals.

### Compressed objects

With `TREG_ARCHIVE_BODY_COMPRESS` on, an answer is uploaded as one gzip when that is smaller;
answers under 256 bytes and those that do not shrink stay plain. Only hash-named objects are
compressed, never named ones (card vectors, `treg host` files, answer copies, call objects).

- **One name for both forms**: the SHA-256 of the answer itself. So equal answers still share one
  object, either form may overwrite the other, and erasure and row retention delete by the same name.
- **The name decides the form, not a mark.** `get` hashes what it read: equal to the name, it is the
  answer, returned as stored, even when the answer is itself gzip data. Only otherwise, and only when
  it starts like gzip, is it unpacked, once, and the result must hash to the name. Anything else is
  `hash_mismatch`. The `application/gzip` content type is for people; no reader may rely on it. Never
  set `Content-Encoding`: HTTP clients undo it on their own.
- **Bounded**: unpacking stops one byte past `archive_max_body_bytes` (`too_large`). Bodies over
  16 KiB are packed on one thread of their own, so uploads use at most one core and never fill the
  pool that opens credentials.
- `size_bytes` stays the answer's size. `head` gives the stored size. `archive_body_stored` carries
  `raw_bytes` and `stored_bytes` for each upload.

**Order of the switch.** A build that cannot read the compressed form sees `hash_mismatch`: never
wrong bytes, but an R2-only answer is then unavailable to it.

1. Deploy a build that reads both forms to every process that opens the bucket: web, workers, every
   scheduled job, and any other service on the same bucket. Leave the setting off. Suspended jobs
   count: update them before they are resumed.
2. Move or stop every reader outside this repository that fetches hash-named objects itself. It must
   apply the same rule: hash first, then a bounded unpack, then hash again.
3. Turn the setting on, and compare `raw_bytes` with `stored_bytes`; `hash_mismatch` reads must stay
   at their usual level.

To go back, turn the setting off: new uploads are plain and stored gzips stay readable. **After step
3, never roll back to a build from before step 1.** Objects already stored are not rewritten.

## Call objects

A second way to keep a call: one object per call, `calls/<org id>/<call ref>`. A call is kept so when
its row's `request_text` is not NULL ([data model](data-model.md), "The request on a call's row").
Which calls: those to the endpoints that `TREG_CALL_STORE_ENDPOINTS` names, none by default ("Writing" below).

- **A name is written once.** `create_call` stores only under a free name, so a call's object never
  changes under a reader. The same bytes already there are a success (an upload that timed out may
  have been stored); other bytes raise `conflict` and stay as they are.
- **A team is listed by its exact prefix**, `calls/7/` and never `calls/70/`, so a team's objects
  can be deleted without a row that names them.
- **A frame proves whose it is.** `call_frames` packs the call's facts, request and answer into one
  byte string and reads it back only for the org and ref it names, with both hashes checked. A body
  left out keeps its size and hash; one never read has neither; an empty one is kept.
- **Its limits are fixed, not settings**: a lower archive limit must not make a stored frame
  unreadable. The store that reads frames is built with `call_frames.MAX_FRAME_BYTES`, since a frame
  is larger than the answer in it.
- **A frame can hold a credential** that a provider echoed on an unmarked row, as an archived body
  can. A reader masks it, and no log or error quotes it.

`callobjectpending` holds the work still to do, at most one row per call: a put with the frame's
bytes, or a delete. `domain/governance/call_object_jobs.py` is its only writer.

- **A worker holds no session during the upload or delete.** It claims rows for a lease, commits,
  works, and then finishes, retries or parks each one. Each of these names the version it claimed
  and does nothing when the row moved, so a slow worker cannot finish a job that is no longer its.
- **A delete replaces a put, never the reverse.** It drops the put's bytes at once and moves the
  version. An upload already running can still land after that delete, so a worker whose `finish`
  returns false after an upload must check whether the call was deleted, and delete again.
- **A delete can be promised once more** (`again_at`): object storage may still store an upload that
  timed out, after the first delete found nothing. The row stays until a delete began after that time.
  A later request can move the time further away, never nearer, and no delete before it ends the job.
- **A database error on a put is replaced** (`NotQueued`): the original can quote the frame.
- **What can never succeed is parked**, with a reason and no due time. A parked put stays readable.

**A call without a row.** When the audit writer drops the row of such a call, under back-pressure, because the
database refused it or because its team is being deleted (which can still fail), it queues a delete of the object (`audit._rowless`): nothing would lead to it. When that fails
too, it waits for the next audit row; what still waits at shutdown is logged and stays in the bucket until the team goes.

**Writing** (`application/call_object_writer.py`) takes the calls that the recorder would have taken, for the
endpoints in `TREG_CALL_STORE_ENDPOINTS`: exact ids, `capability:<prefix>` or `*`.

- **An endpoint that `TREG_ARCHIVE_SERVE_ENDPOINTS` names stays in the tables**, since only they can answer another
  call. With its default `*` no endpoint is kept as objects; the startup log says how many are.
- **The way is decided once per endpoint call**, for each child of a routed call on its own. A hit, an async task's
  answer (`treg://`) and a team outside the archive never have an object.
- **Such a call writes no `archivekey`, `archivesnapshot`, `archivekeyorg` or running total**, so its endpoint has no
  change observation, no learned lifetime and no history of a question. The hashes on its row stay.
- **The frame is handed over where its audit row is queued**, so no object exists without a row on its way. A row
  that is dropped has its object deleted.
- **Budgets are the writer's own** (`MAX_WAITING`, `MAX_WAITING_BYTES`, `UPLOADS_AT_ONCE`). A call over them is `shed`:
  its row has a NULL `request_text` and so promises nothing.
- **An upload is tried twice and then left to the queue table**, one insert at a time through the background pool,
  so an outage of storage takes one connection per process and not more. When the database refuses too, the call is `lost`, as
  a recording is.
- **The queue table has a limit**, `TREG_CALL_STORE_QUEUE_MAX_BYTES`. Over it a call whose upload failed is `no_room`:
  its row already promises an object, so its result reads as not there yet and later as expired. A process looks
  every `_LOOK_EVERY_S` or `_LOOK_EVERY_BYTES`. The limit counts the frames that wait and not the table's file, which stays
  large after an outage and would keep the limit on.
- **After `PAUSE_AFTER` failed uploads in a row nothing is uploaded for `PAUSE_S`**, then one upload tries. What is
  skipped meanwhile does not extend the pause, so uploads are back within `PAUSE_S` and one try of storage
  answering again, however much traffic there is.
- **An uploaded call is asked about once more** (`_check_landed`), since an erasure can commit during the upload.
- **A call is in memory for less than two minutes**, waits and tries included. `UPLOADED_WITHIN` and
  `DELETE_AGAIN_AFTER` must stay above that.
- **A stopping process** uploads for some seconds, then hands over what is left (`drain`, after audit's). The archive,
  the call events and the analytics drain after it, so it ends within `_DRAIN_UPLOADS_S` + `_DRAIN_REST_S` even when
  neither storage nor the database answers.
- **Counts** are per process: one log line a minute (`treg.call_object_counts`) while there is something new, and
  `call_objects` in `GET /admin/archive`, whose `pending` is the shared queue. They name no team, call or endpoint.
- **`treg-worker archive check-call-objects --endpoint ID`** reads the objects of an endpoint's newest calls and says how
  many are there and of the question and answer their rows name. It changes nothing and names no call. A call that was
  shed counts as `tables`: its row looks the same.
- **Startup refuses the setting** without a bucket, and without `TREG_OLD_CALLS_REQUEST_TEXT` where old calls are read
  from ClickHouse.

**The worker** (`treg-worker archive call-objects`, `application/call_object_worker.py`) does this work. Several
may run at once.

- **The queue gets half of a run at most before the teams' erasures**, and what is left after them. A backlog
  of uploads so delays an erasure and does not stop it. The time is looked at between batches: keep
  `--max-seconds` well above twice the longest one, which `REQUEST_TIMEOUT_S` bounds at some two minutes.
- **It asks about an erasure before and after an upload**, and turns the job into a delete. After, too:
  the erasure can commit while the bytes are on their way.
- **Each delete also erases the row once more** (`evidence_retention.erase_late`), by the rules of the erasure
  that named the call, where the row says that the call is kept as an object. A delete is also queued for calls
  of which nobody knew how they are kept.
- **A queued frame is read before its upload**, and parked as `unreadable` when it is damaged.
- **A failure costs its job or team only**, never the run, and waits longer each time, up to an hour. One that no later try can change is parked.
- **`open` in its output is the honest state**: an erasure is complete when its deletes are not in it. The
  second delete is no proof that a timed-out upload never lands, but no row leads to such an object.

**Erased calls.** `call_removals.erased` is the one answer to "may anything be kept of this call":

- **The team is gone**, or has a row in `callobjectcutoff` whose `before` is later than the call's start.
  `CallRecord.created_at` does not say when a call began: the audit writer sets it.
- **The call is in `callrecordremoval`**, or a call it was made on behalf of is there as `trimmed`: that
  one was erased whole. A parent that only lost its answer leaves its other children alone.
- **It sees committed rows only.** Whoever stores something of a call asks again afterwards.
- **A late audit row of a call kept as an object** gets what the erasure would have done to it
  (`call_removals.erase_from`): the hashes and `request_text` go, and for a call or parent erased whole also the path, the params
  hash and the error evidence. It queues a delete of its object, which the erasure may not have known.
- **A late row of a call kept in the tables stays whole** (`request_text` NULL): its hashes are the only way to its
  request, answer and paid mark there, and the next erasure that names it needs them.
- **An erasure and the audit batches with such calls never overlap** (`team_guard.ERASURE_GUARD`, exclusive against shared): the
  erasure finds the row of a batch that was first, and a later batch sees the erasure. A process has one audit
  writer, so the rows of all teams wait with such a batch: it logs a wait of `audit._LONG_WAIT_S` or more. An erasure of
  named calls looks for their children once more under it, and refuses when there is a new one.
- **A cutoff row stays for good** and its moments never move back. `due_at` says that a pass over the team's
  objects is still to do; the last one begins after `again_at`, for uploads that landed late.
- **A deleted team** gets a cutoff in `cascade_delete_org`, so on every way a team goes, and loses its queue.
  No row leads to its objects any more: the worker lists the team's prefix and deletes them
  (`call_object_erasure.erase_team`).
- **A pass that is cut short goes on where it ended** (`position`), after the other teams that are due: what it
  keeps stays in the listing, and from the start it might never get past it. `pass_began_at` is
  when its first part began. A cutoff that moves starts from the first object.
- **"Erase what you stored of us", and the team stays** (`erase-archive`, `call_object_erasure.erase_archive`): the
  cutoff commits first, so nothing is readable from then on; then the rows are cleared in batches, each call
  listed in `callrecordremoval`; the worker deletes the objects. Opting in again does not remove the cutoff.
  A run that broke off is started again; when the team has opted in meanwhile it is still refused, but first
  clears the rows from before the cutoff that exists. The command never says that the objects are gone.
- **It refuses before any change** when it could not be complete: calls kept as objects and no bucket here, or
  ClickHouse without `TREG_OLD_CALLS_REQUEST_TEXT`; more than `LISTED_MAX` removals in all where ClickHouse has
  old calls, since its copy reads the whole list each time (so one run at a time there); or a team that opted in or was deleted meanwhile.
- **The cutoff is the moment it is written**, under the erasure guard: rows of the batches before are looked for
  there once more, and any later row sees it.
- **Neither erasure asks object storage about a call that a row here or in ClickHouse knows**, and a queued delete
  is no sign that a team has calls kept as objects. A registry with none may not let its bucket be read or
  listed, and its erasures must work as ever. Without `TREG_OLD_CALLS_REQUEST_TEXT` the team's result says
  `not_asked`, and a named call that only ClickHouse has gets a delete, in case.
- **An object is judged by when it was stored**, and one stored from a minute before the cutoff to
  `DELETE_AGAIN_AFTER` after it by the start of its call: it can be of a newer call, also of a new team that
  SQLite gave the same id. One that cannot be read is counted as `unreadable`, and stays.

**Reading** (`application/call_objects.py`) begins at a call row the reader may see, never at a name that
somebody gave.

- **The queue, then the object, then the queue again**, also when storage failed: an uploader can hand a
  frame over between the first two looks. A queued delete means the call is gone, though its object may still be there.
- **It never falls back to the archive's tables.** They can hold the very same bytes, but for another
  call, and what that call's team erases must not be needed here.
- **Found nowhere is not gone** while the row is younger than `UPLOADED_WITHIN`: no process sees the
  uploads another one still has in hand. Storage that does not answer raises `Unreachable`, never None.
- **A frame counts only if it is this call's**: the org, the ref, both hashes, and the row's
  `endpoint_id`, `archive_key_hash` and `archive_content_hash`. Any other is logged by its reason alone and reads as none.
- **A frame's facts must hold** `endpoint_id`, `key_hash` (the row's `archive_key_hash`), `called_at` (when the
  call began, UTC with no offset), `method`, `url`, `status_code`, `media_type` and `fetched_at`.
- **An erased call reads as none**, asked last, so an erasure that commits during the read counts.
- **`GET /calls/{id}/result`** answers from it as from the archive, a routed call's served child too.
  Its note says `not stored yet` while the call may still come, `unreachable` when storage did not
  answer, `expired` when it is nowhere, and `hash-only` when the answer was left out of the frame.
- **The review judge** (`review_answers.answer_of`) treats a call it cannot find as unreadable now, and
  tries again later.
- **The shadow run's evidence** (`arena_insights._evidence`) leaves out a call whose object or question
  it cannot read. It reads each row again first: one erased since the batch was read is left out, since
  its old hashes could lead to another call's copy. `_evidence_pointers` alone knows only the archive's tables.
- **The bucket is opened whenever one is configured**, whatever the archive's switches say, so a call
  stays readable after its endpoint went back to the old way.

## The running totals

`ArchiveEndpointStat` is one row per endpoint (keys, stable, changed, snapshots, bodies_kept,
kept_bytes, newest_fetch), changed only by atomic column arithmetic, never read-modify-write. The
row is shared by every team, so a recording adds its counts to an in-process delta after its own
commit (`_count_stats`; a dropped or retried recording counts nothing), and `flush_stats` lands
them as one statement per endpoint, each in its own short transaction, in endpoint order, under
the archive's write semaphore. A flush never holds one endpoint's row while it waits for the
next, so a busy row costs the others nothing. On PostgreSQL each statement runs under a short
`lock_timeout`; an endpoint whose row another writer (a flush in another process, the pruner,
erasure) still holds past it keeps its delta, merged with newer ones, for the next flush, and the
flush moves on. Such a late delta still adds its counts, but `newest_fetch`, and the
provider and policy seen with it, only move forward (a `CASE` in the same `UPDATE`). Any other failure, or an interrupted flush, puts back the deltas that have not
committed and raises; a cancellation first waits for the endpoint transaction in flight to
finish, so the ones already committed are not counted again. That wait is bounded
(`_STATS_CANCEL_WAIT_S`), because `lock_timeout` does not cover a stalled connection or
COMMIT: past it the transaction is abandoned, its connection invalidated, and its delta
dropped, so it is counted at most once. `drain()` (shutdown) retries endpoints left busy within a budget of a few seconds that bounds the whole
pass: the wait for a write slot, each endpoint's lock wait (cut to what is left) and the start of
each endpoint all fit in it, and so does waiting for the timer's flush, which drain() takes
over; a flush still finishing past the budget puts its deltas back and re-arms the timer
itself. It then logs
how many deltas did not land and re-arms the timer, which shutdown cancels. Across endpoints the
totals are not one snapshot, which is fine for a staff report; a process that dies between
flushes loses that window, which is fine because nothing serves or bills from the totals.
The pruner, erasure and row retention subtract directly. Arithmetic commutes only while the row exists, so the
first recording of an endpoint creates it zeroed inside its own transaction (`_ensure_stat_row`),
and a process skips that check only after one of its recordings committed with the row.

## The pruner

`prune_once` strips bytes only: every version row keeps hash, size and timestamp; the newest
version of every key, the decisive snapshot and the carriers of surviving versions stay whole (the
strip set is decided before carrier protection). Order: never-servable (`TTL_NEVER`) keys keep
one body; then versions older than `archive_prune_min_age_days` beyond the newest
`archive_prune_keep_versions` on keys undemanded for 14 days. `archive`-policy endpoints are
exempt. Batch 0 disables. Stripped `both` rows become `r2` and keep their logical counts; only
erasure deletes objects.
Versions an unexpired trimmed `IdempotentCall` row names are protected too: that row replays from
them. Each key is decided again under its row lock (`FOR UPDATE SKIP LOCKED`) and committed before
the next: the trim holds the key `FOR SHARE` until it commits, so neither can miss the other and
strip or drop the last copy. An erasure takes the snapshots before the key, so the prune skips a
locked snapshot instead of waiting for it, which would deadlock. A result read in `db` mode falls back to the object of a stripped
`both` row.
It skips `r2` rows on purpose: they hold no Postgres bytes to strip, and their objects go only with
their rows (erasure, row retention).

## Row retention

`application/archive_retention.run`, the `treg-worker archive retain` command, deletes whole
questions: a key with its snapshots and every team's `ArchiveKeyOrg` mark on it, in one
transaction. A mark never goes without its key. Off unless `TREG_ARCHIVE_RETENTION_ENABLED`;
`--dry-run` reads the same batches, deletes nothing, leaves the cursor, and reports keys,
snapshots, marks and objects.

A key may go when, at the cutoff (now minus `TREG_ARCHIVE_RETENTION_DAYS`, default 30), it was
created and last fetched before it, nobody asked for it since (`last_requested_at` NULL or older),
no team paid for it since (`ArchiveKeyOrg.last_call_at`; a paid call leaves a mark where the
archive serves and where its recording was shed, see "Pricing a hit"; elsewhere the recording
itself moves `fetched_at`, and a caller's recording that fails after it was queued moves
`last_requested_at` instead, one such update in flight per key), its recorded policy and its endpoint's
current policy are not `archive`, its request URL is not `treg://` (async terminal evidence,
which Activity reads), and no unexpired trimmed `IdempotentCall` replays from it. A snapshot is
referenced only from inside its key (`body_of` carriers and `result_snapshot_id` are chosen under
the key's row lock), so deleting whole keys never removes a snapshot a kept key points at.

Each batch is an id range of `TREG_ARCHIVE_RETENTION_BATCH` keys (default 1,000, at most
`MAX_BATCH`, 10,000, because a batch's key ids are bound twice in one statement) over the primary
key, so a statement reads a bounded slice however few rows qualify, and `archiveretentioncursor`
keeps the position between runs (a pass reaching the end starts from 0).

**Rows before objects.** A batch reads its candidates, then in a fresh transaction under
`statement_timeout` and `lock_timeout` locks the keys `FOR UPDATE SKIP LOCKED`, repeating the
candidate predicate, leaves out a key with a snapshot someone else holds (an erasure takes the
snapshots before the key, so waiting for one would deadlock), and deletes snapshots and keys,
moving the running totals. In the same transaction it records in `archiveobjectpending` each
object-stored body hash (`r2`, `both`) that no snapshot references any more, with the time; a reference under a candidate key the batch skipped
does not count, since an erasure may be deleting it. Nothing in object storage is touched before that
commit, so a batch that rolls back deletes no object.

At its start, each real run deletes the pending objects recorded more than
`TREG_ARCHIVE_RETENTION_OBJECT_GRACE_S` ago (default 900 s), page after page (`OBJECT_PAGE`) until
none is due or the time budget is spent, `OBJECT_CONCURRENCY` object-store calls at a time, with no
session open while object storage is called. Each object goes in three steps:

1. Mark the row `deleting` and commit. The recorder locks the pending row of the hash it is about
   to point at `FOR UPDATE` in its own transaction (`archive._object_may_be_gone`): a recorder that
   read it first makes the mark wait for its commit, and one that reads it after sees the mark and
   keeps the bytes in its own row (`body_storage = db`). It also looks before it uploads
   (`archive._object_being_deleted`, skipped when no write slot is free or after a second) and
   uploads nothing while the mark stands, so the mark of a body recorded often normally expires.
   Skipped looks can keep it alive, and the bytes in the database, until parallel recordings pause.
   An upload already under way
   may land after the delete, and no snapshot will name it, so the recorder also has the object
   deleted once more (`archive_objects.reopen_if_deleting`): a tombstone becomes pending again, and
   a delete still running leaves its row pending. A row already pending keeps its due time.
2. Re-check that no committed snapshot references the hash; one does: the row goes, the object
   stays. A row recorded again since step 1 stays too: an erasure was deleting the reference seen.
3. Delete the object, then keep the row as a tombstone (`deleted_at`) for `TOMBSTONE_KEEP_S` (or
   the grace period, if longer), so a recorder that confirmed the object just before the delete
   still sees the mark. A row that changed since step 1 stays pending instead.

A failed delete moves the row to the back of the queue (`recorded_at` now, `attempts` + 1), so it
never blocks the rows after it; a row held by another session (its mark and its move-back both
time out) is logged and skipped for the rest of the run, and a database error outside one row
ends the run with `stopped: "error"`. The grace period is refused below `MIN_OBJECT_GRACE_S`, the
recorder's store timeout plus 120 s. Hashes are recorded `_HASH_CHUNK` (5,000) per statement; with no object store configured the due rows wait and the run
reports `stopped: "error"`. A hash recorded again restarts its grace period and keeps its
`deleting` mark.

`trim_archived_answers` (the idempotency pruner dropping a retry row's own copy) reads and hashes a
page's bodies first, then locks the keys it trims `FOR SHARE SKIP LOCKED` for its updates only (`archive.lock_keys_for_share`) and re-checks in its UPDATE
that the snapshot it found is still on file (`archive.answer_on_file`, by snapshot id: a search by key
would walk every older version of a long history, inside those locks): retention deletes a key only under
`FOR UPDATE SKIP LOCKED`, so a trimmed retry row never points at an answer retention removed. Its
`archive.bytes_on_file` check reads the keys by `key_hash`, then their snapshots by `key_id`, and
compares the content hash in Python: a common answer is shared by snapshots of a great many keys,
so a `content_hash IN` filter lets the planner walk all of them past the page's statement timeout.
The call link (`CallRecord` by `call_ref`) and this check run on the read session, the replica when
one is configured (with none, the page's own session, so a one-connection pool never waits on
itself): both are random reads over large tables, and the UPDATE re-checks both, so a replica
behind the primary only leaves a row for a later pass.

The marks go last, just before the commit. A settle locks its team's `org` row and then upserts
the mark, so a mark lock held across the slow deletes would queue that team's payments behind the
job. The mark delete repeats `last_call_at < cutoff` (a mark a team paid for after the locked read
stays, and its next call on the question is a repeat) and locks marks `FOR UPDATE SKIP LOCKED` in
`(org_id, key_hash)` order, `MARK_CHUNK` (500) at a time, deleting only those: a mark a settle
holds is left to it, never waited for. The "live retry" check reads the partial index
`ix_idempotentcall_archive_key_hash` (Alembic 0123), an index probe per candidate instead of a
scan of `idempotentcall`. A recorder that read a key unlocked and finds it deleted at the lock
retries and records it as a new question.
Batches sleep `TREG_ARCHIVE_RETENTION_PAUSE_S` (default 2 s) apart; a run stops at
`TREG_ARCHIVE_RETENTION_MAX_SECONDS`, after `TREG_ARCHIVE_RETENTION_MAX_KEYS` keys deleted
(default 200,000, `stopped: "max_keys"`), or after three consecutive failed batches (exit 1). A
real run holds `pg_try_advisory_lock(RUN_LOCK_KEY)` on a connection of its own (a session lock:
the worker must reach PostgreSQL directly, not through a transaction-mode pooler); a second run
while it works returns `stopped: "busy"` at once. `--dry-run` reads through
`read_session_maker`, the replica when one is configured. The deletes leave dead tuples in the
three large archive tables; plan a manual `VACUUM` of them after the first full pass. Autovacuum
follows `archivekey` and `archivekeyorg` at a small share of dead rows
([data-model](data-model.md), "Autovacuum on the large tables"); `archivesnapshot` keeps the
default dead-row threshold.

What a team sees: `GET /calls/{id}/result` for a call whose question went answers `expired`, and
the next call on it is a full-price first call (its mark went with the key).

## Indexes on the key and snapshot tables

Every read of `ArchiveKey` and `ArchiveSnapshot` starts from an identity: the key's hash
(`uq_archive_key_hash`) or id, a snapshot's `(key_id, version)` (`uq_archive_snapshot_version`),
an id range (retention), or the team's own rows (`ix_archivesnapshot_origin_org`). Two more
indexes serve the admin surfaces: `ix_archivekey_endpoint_id` (one endpoint's keys) and the
partial `ix_archivesnapshot_refresh_fetched` (refreshes since a moment). `ArchiveKey.fetched_at`,
`ArchiveKey.provider` and `ArchiveSnapshot.fetched_at` carry no index of their own (Alembic 0149
dropped the three from the first archive tables): no query searched by them, each cost an entry
on every insert, and an index on `ArchiveKey.fetched_at` kept the update `_store_locked` makes on
every recording from being heap-only. A new query that filters or orders a whole table by one of
these columns needs its own index first; `refresh_once` orders its candidates by `fetched_at`
after reading them all, so the worker must be off (or removed) when 0149 is released, and bounded
before it is ever switched on. A manual rebuild of one dropped index leaves 0149 applied; the
Alembic downgrade runs only once all three are rebuilt and valid.

## Change observation

After `_store_locked` commits, `_observe_change` emits `archive_change_observed` for the `caller`
origin, comparing against the baseline that actually drove learning. It reports only
structural JSON paths, counts and `masked_by_ignore`, never values, call references or key
identities; reported paths are not evidence a field is safe to ignore. It runs under the archive
semaphore with its own budget, only when a slot is free at once (otherwise it is skipped and
counted as `skipped_busy`, so it never queues against writes), reads bodies through the
pointer-then-read pattern, cannot affect
admission, learning, storage or serving, and is disabled by
`TREG_ARCHIVE_CHANGE_OBSERVATION_ENABLED=false`. Only `TREG_ARCHIVE_CHANGE_OBSERVATION_PERCENT`
(default 10) of changes are observed; the rest are counted as `sampled_out` before any body is read,
so a per-endpoint change rate weighs each event by its `sample_weight`.

## Admin surfaces

`GET /admin/archive` reports totals and per-endpoint rows from the running totals. `hits` alone counts
call records, so only from `hits_since` on (null: from the first call on).
`/admin/archive/keys` reads versions in one columns-only query (`body IS NOT NULL`), never loading
bodies. `/admin/archive/body` reads one version. A call kept as an object has none:
`/admin/archive/call?org_id=&id=` reads its object by the id of its row, of an old call too, with treg's own
credentials masked in the answer.

## What the archive must never touch

Balances. Archive code never imports the ledger or billing and never changes a balance; its one
write on the money path is the `ArchiveKeyOrg` mark inside the settle transaction. Nor the
upstream response: what it serves is byte for byte what the vendor sent, save a credential the
answer quoted, which it stores masked.
