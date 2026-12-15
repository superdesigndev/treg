---
title: People opt-out list - the request check and the answer rule
status: shipped
sources:
  - src/treg/domain/suppression/__init__.py
  - src/treg/domain/suppression/jsonvalues.py
  - src/treg/domain/suppression/answers.py
  - src/treg/domain/suppression/names.py
  - src/treg/domain/suppression/links.py
  - src/treg/application/suppression.py
  - src/treg/application/phone_keys.py
  - src/treg/application/call/suppression.py
  - src/treg/application/call/suppression_rehearse.py
  - src/treg/application/call/suppression_observe.py
  - src/treg/application/call/suppression_scan.py
  - src/treg/application/call/suppression_answer.py
  - src/treg/application/call/suppression_paid.py
  - src/treg/application/call_history.py
  - src/treg/application/review_answers.py
  - src/treg/routers/suppression.py
  - src/treg/alembic/versions/0145_peoplesuppression.py
  - src/treg/alembic/versions/0153_peoplesuppression_request_id.py
  - src/treg/application/call/service.py
  - src/treg/application/call/route.py
  - src/treg/application/call/overflow.py
  - src/treg/application/call/types.py
  - src/treg/application/call/async_bridge.py
  - src/treg/application/asynctasks.py
  - src/treg/application/hub/runner.py
  - src/treg/application/hub/health.py
  - src/treg/routers/call.py
  - tests/test_suppression_domain.py
  - tests/test_suppression_answers.py
  - tests/test_suppression_staff.py
  - tests/test_suppression_call.py
  - tests/test_suppression_rehearse.py
  - tests/test_suppression_observe.py
  - tests/test_suppression_answer.py
  - tests/test_suppression_paid.py
  - tests/test_suppression_roads.py
  - tests/test_suppression_jobs.py
  - tests/test_suppression_job_links.py
  - tests/test_suppression_catalog_coverage.py
related:
  - architecture/proxy-model.md
  - architecture/catalog-schema.md
  - architecture/hub.md
---

# People opt-out list

A person who asked not to be looked up is refused on the people tools. The switch is
`TREG_SUPPRESSION_ENABLED`; it is off by default, and off means no change at all. The check reads
**what is asked**. What comes back is checked only in enforce mode (`TREG_SUPPRESSION_ANSWER_MODE`,
"Enforce mode" below), off by default.

## What is stored

One `PeopleSuppression` row per identifier: an email, a phone or a LinkedIn slug. The row holds only
HMAC digests of the normalized identifier (an email in NFC and lowercase, its domain in punycode
(`exämple.com` and `xn--exmple-cua.com` are one), without its `+tag`, and on Gmail
without dots and with `googlemail.com` read as `gmail.com`; a LinkedIn slug lowercase without a
leading `@`; a phone's keys, below), keyed by `TREG_SUPPRESSION_KEY`, never the identifier. An
email or a slug has one digest, in `digest`; an email outside ASCII also keeps its older form
(lowercase, the domain as written) in `extra_digests`. A row added before NFC and punycode holds only
that older form, which the call path never reads, so it blocks nobody and `check` reports it as not
blocked: after this release staff add each such email once more (alone or in a request). The add
puts the current digest into `extra_digests` of every row stored under the older form, in any
request; `check` and a single add then find that row by any spelling of the email (punycode too),
and the add returns it instead of making a second one. `(kind, digest, request_id)`
is unique. The key is
used for nothing else. Only `application/suppression.py` writes the table, through the staff routes
`/admin/suppression*` (add, add a request, check, list, remove an entry, remove a request). The pure rules (normalize, digest, find
identifiers in a request, the key check) are in `domain/suppression`.

**One opt-out request.** `POST /admin/suppression/request` adds every value of one request (at most
`REQUEST_MAX`) in one transaction, every value or none, under one new `request_id`
(`secrets.token_urlsafe(24)`: random, holds nothing about the person) and answers it with the
entries. The same value twice in one request is one entry. A value two requests listed is one row per
request, so removing one person's request leaves the other's value blocked. An entry added alone
(`POST /admin/suppression`) and the key-check row have the empty `request_id`, so two such rows for
one value still collide, as before. Staff check answers every entry of a value (`entries`, the one
added alone first, each with its `request_id`; `entry` is the first), so any one value the person
gives finds the request. `DELETE /admin/suppression/request/{request_id}` removes every entry of that
request and nothing else: never an entry added alone, never the key-check row. The call path loads
every digest of every row into one set, so a value stays blocked while any row for it remains.

**Undoing an opt-out is a staff act.** The request id alone never removes anything for a person: there
is no self-serve form. Staff remove a request only after proof that the asker is the person (for
example a reply from an email the request listed), and check by hand a value another request also
listed before removing an entry added alone. Removing one entry by its id (the older staff path) leaves a value
blocked while another request's or an entry added alone remains (the safe direction), so an opt back in
uses the request removal.

**The list cannot be re-keyed in place.** A changed key makes every stored digest stop matching,
and the list holds only digests, so treg cannot rewrite it under a new key. A new key means emptying
the list and loading it again (the steps below) from the source list (the identifiers and why each
was added), kept in a safe place outside treg; without it the list cannot be rebuilt.

**The key-check row.** One row of kind `keycheck` holds, in `extra_digests`, the digest of a fixed
public value (`KEYCHECK_VALUE`, under the kind `keycheck`) with the list's key. Its `digest` column
holds the word `keycheck`, so `(kind, digest, request_id)` uniqueness allows one such row whatever the key. It
names no one; it proves which key wrote the list. It is not an entry: the staff list hides it and
never counts it, a delete by its id answers 404, staff check accepts only `email`, `phone` and
`linkedin`, and the call path never puts it in the matching set. `domain.suppression.key_check_state`
is the one comparison, used by staff and by the call path. The states, and what refuses:

| `key_check` | Meaning | With entries | With no entries |
|---|---|---|---|
| `ok` | the row was written with the key in use | trusted | trusted |
| `mismatch` | the row was written with another key | refused | nothing refuses |
| `missing` | no row | refused | nothing refuses |
| `unconfigured` | no key set | refused | refused |

Refused means: people tools answer 503 `suppression_unavailable`, staff add refuses 503
`key_mismatch` (row from another key) or `key_check_missing` (no row), staff check refuses the same,
and nothing is written. An empty list cannot miss anyone, so its row never blocks; the staff list
still reports `mismatch` or `missing` for it. The add to an empty list writes the row for the key in
use, replacing one from another key, in the same transaction as the entry.

Adds run one at a time: each takes a PostgreSQL advisory lock before it reads the key state and
holds it until its transaction ends, whatever state it reads. So while servers with different keys
overlap during a key change, an add that read `ok` on an empty list commits before an add with
another key reads the list; that one then finds an entry and refuses `key_mismatch`. Removal takes no
lock: it can only empty the list, and the next add reads that under the lock. SQLite has no advisory
locks. There, and against a server from before the lock, two guards remain. Two first adds meet on
the row's uniqueness: the later one retries once, and a second conflict refuses 409 `conflict`. After
writing the row, the add counts the entries again and, when one came in meanwhile, rolls back and
refuses with the state it read. The row is written only while the
list has no entries, so a list whose entries predate the row stays refused until it is rebuilt.

**A new key, or recovering from `mismatch` or `missing`:** remove every entry through
`DELETE /admin/suppression/{id}` (removal needs no key check), set the key, then add every entry
again from the source list. The first add replaces the key-check row; the staff list then says
`ok`. Changing `KEYCHECK_VALUE` makes every existing list fail its check.

A phone is added only with its country code (`+` or `00`) and is parsed with the `phonenumbers`
library (`application.suppression.phone_keys`; the `[server]` extra, loaded only there; the request
check never uses it). Digits of any script are read as ASCII digits first. It is refused when the
library cannot parse it, when it is not a possible number for its country, when it is possible only
dialled inside its own area (`+1 555 0123`, which would refuse every `555 0123`), or when its
national number is shorter than the seven digits the request check reads. It is stored under three digit keys, equal ones once: the country code with the
national significant number (`33612345678`, the row's `digest`, so an entry is unique by it), the
national significant number (`612345678`; an Italian landline keeps its leading `0`), and the
digits of the library's national format, which carry the country's trunk prefix (`0612345678`;
Russia's `8 912 ...` gives `89123456789`). The last two go in `extra_digests`, space-separated.
Each worker loads every digest of every row; removing an entry removes all its keys with the row.
Staff check looks a phone up the way it is added, by its full number.

A staff add of a phone answers `warnings`, a list of codes, and `advice` (list only a phone that
belongs to one person, never an office line); every add answers `warnings`, empty when none applies.
`landline`: the library types the number `FIXED_LINE`. `not_personal`: it types it `TOLL_FREE`, `UAN`
or `PREMIUM_RATE`. `not_valid`: the number is possible, so it is accepted, but the library does not
call it valid (a typo, or a range it does not know yet). Where the library cannot tell a mobile from
a landline (USA, Canada) there is no `landline`. A warning never refuses an add, and the value is
never echoed.

## In memory, and failing closed

Each worker holds the digests in memory and reloads them every `suppression_refresh_s` (60 s). The
list is checked with no database read on the call path. A reload reads the primary on a connection
of its own, opened outside every pool and closed after (`own_connection_session`: 5 s to connect,
5 s statement timeout), so an exhausted API pool does not stop it. A failed reload keeps the last
list. The list changes rarely and an opt-out is handled in days, so a list is trusted for
`suppression_max_age_s` (45 min) after its last load.

Ready: with the switch on, a worker is not ready until a load is trusted (the list read, the key
set, and the key-check row vouching for it). Until then `GET /meta`, the hosting health check,
answers 503 with its usual body, so a deploy with a missing or wrong key, or that cannot read the
list, never takes traffic. Once trusted, a worker stays ready: a later failure refuses people tools
(below) but does not take the whole site out of service.

Fail closed, the last line: with the switch on, a people tool refuses 503 `suppression_unavailable`
when the list is not loaded, when no reload has succeeded for `suppression_max_age_s`, when
`TREG_SUPPRESSION_KEY` is unset, or when the key-check row refuses the list (the table above). Each
load compares the row with the key in use; a refused list logs one error per load (never the key),
which says whether the key is not set, does not match, or the row is missing, and the list is
treated as not loaded, so people tools refuse and `optout_seen` is never set until a load is
trusted again. Other tools are untouched. While it refuses, each worker logs
`event=suppression_unavailable reason=<no_key|not_loaded|key_refused|too_old> refused=<count>` at
most once a minute, for an operator's alert.

## Which calls are checked

- A catalog row with `people_data: true` (the label, [catalog-schema](catalog-schema.md)), on every
  key, treg's or the team's own. The validator fails a row whose example answer shows a person but
  is not labelled, and a bare LinkedIn slug parameter the check would not read;
  `tests/test_suppression_catalog_coverage.py` puts a made-up listed person in each identity input
  of every labelled row and in its example answer, and fails when the request check or the answer
  prefilter misses them.
- An own tool or a full-URL call is matched to the vendor's catalog row by host and path; that
  row's label decides. Removal and data-subject-request rows are labelled `false`, so they are
  never blocked. A path that matches no row on a people vendor host is checked (host only): its
  query and path always, its body when treg can read it. An unknown host is not checked. Legacy base URLs of a vendor count as that vendor.
- A routed call (`treg.<capability>`) is checked twice: its own request against the routed row's
  label (true when its capability or any child it can route to is labelled) before any child is tried, then each child on its own row. Hub steps and the route-verify
  child are ordinary calls, so each is checked as itself. An idempotent replay of a catalog tool is
  checked again.
- Other tools are never refused. A listed identifier in their query or path only sets
  `optout_seen: true` on the `tool_called` event (tool id, never the identifier).

## What is read

What is sent: the query values and the path, the caller's and those of the resolved upstream URL (a
tool's base URL may hold part of the row's path or a query of its own), and the body (JSON walked, a
form decoded, otherwise text). A query or form pair whose raw text holds a `+` is read twice, as a
space and as a literal `+` (`jane+work@acme.com`). Because a `+` before an address may be a space,
an email whose local part holds a `+` is also read from after each `+` (`find+jane.doe+work@acme.com`
is read as `jane.doe+work@acme.com` and `work@acme.com` too). A repeated JSON key keeps every value, and every object key that may hold an identifier is read as a value under its object's path, never as a bare LinkedIn name (`key_may_name`: an `@`, a `/in/` path, a JSON escape, a `%` or a `&`, seven or more digits, or JSON text, all one pattern; one search over an object's keys first, so most objects cost one pattern run; a reader that learns a new
spelling, such as `%40`, `&#64;` or a %-coded LinkedIn URL, must widen `key_may_name` with it, and
`test_a_skipped_key_never_holds_an_identifier` fails until it does). Any value that is
itself JSON (a query parameter holding a search query, a JSON string inside a JSON body) is walked
the same way, its keys added to the field path, up to three levels deep; text that is not JSON has
its JSON escapes (`\u002e`, `\/`) undone first. A body is decoded by its byte order mark (UTF-8,
UTF-16 or UTF-32), else as UTF-8. Emails, phones and LinkedIn profile paths (`linkedin.com/in/`,
`linkedin.com/mwlite/in/`, or `/in/<slug>` starting a value or a word) are found in any value, as
written and, where the value is `encoded`, once more with its %-encoding and HTML character
references undone together, layer by layer, up to six rounds (`decoded`). A value is `encoded` when
it holds an `@`, a `+` before a digit, a slash of `/in/` or a letter outside ASCII written as a
%-code (any depth) or a reference (`%40`, `%2540`, `&#64;` or `&#64` without `;`, `&#x40;`,
`&commat;` in any case, `%2F`, `&#47;`, `&sol;`, `%2B`, `&#43;`, `%C3%A9`); a `linkedin.com`
followed closely by a `%` or `&` (one slash or the `in` encoded, `linkedin.com/%69n/`); a %-code or
reference in the local part or domain beside a plain `@` (`jane%2Bwork@`, `jane@example%2Ecom`); or
a second layer (`&amp;#64;`, `%26%2364%3B`, `&#37;40`). The references for `@`, `/` and `+` are
read also without their `;`, where `html.unescape` would read `&#x40example` as one hex number. Only
those values are read again, so a page of plain URLs costs no second read. An
address with letters outside ASCII (`jané@exämple.com`, `王小明@example.com`) is read by a second
pattern that runs only on text that is not ASCII, after NFC, so a letter written in two parts is one
letter. The answer check reads the same way. A
bare value is read as a LinkedIn slug only on a checked row, and only under a LinkedIn identity
field; there `@handle`, a profile path without its leading `/` (`in/jane-doe`), a slug followed by
a query or fragment (`jane-doe?trk=x`), and a list split on `,`, `;`, `|` or whitespace are read too. The identity fields are: a name with `linkedin` in it, on a
LinkedIn tool a name in `SLUG_WORDS` (`identifier`, `publicIdentifier`, `profileIdentifier`, `profile`, `profileUrl`,
`profileUrlOrUrn`, `username`, `handle`, `urn`, `slug`; compared lowercase without `-` and `_`, on
every segment of a JSON key path, so `profileIdentifier.value` counts), a field the endpoint's
routing adapter fills from `linkedin_url` or `linkedin_handle`, a parameter the row declares
`linkedin: true` (`catalog-schema.md`; in any body shape, a nested one by its dotted path, an array's
items adding no segment), or a path segment the
row's path template names that way (`/collect/{identifier}`). Off a checked row, only a `linkedin` name
counts. Like the adapter's, a declared field counts under its name wherever it appears in that row's
request, and in its answer (`slug_fields`, which the answer rule and rehearse read too).

**A LinkedIn tool** is a row whose `platform` is `linkedin` (`domain.suppression.linkedin_tool`).
Every catalog row has a platform, the routed `treg.linkedin.*` rows included, so this needs no list
of providers. Elsewhere a generic name means the tool's own platform (an Instagram `username`, an X
`handle`), and a value there is never read as a LinkedIn slug, so it cannot refuse someone whose
LinkedIn slug is the same word. A row on another platform that takes a LinkedIn profile under a
generic name declares that parameter `linkedin: true` (an object's member by `properties`,
such as `profileIdentifier.value`). A full LinkedIn URL is read in any field on every checked row.
An own tool or full-URL call that matches no row is a LinkedIn tool when every people row on its host
is one, or when its URL path holds `linkedin`.
A phone is read with no library, from runs of digits and the separators people write between
them. Digits of any script (Arabic-Indic `٤١٥`, fullwidth `４１５`) are read as ASCII digits first. An
ISO date or timestamp (`2026-12-03`, `2026/12/03`, `2026-12-03T10:15:00.123+02:00`, a space in
place of the `T`; hours 00-23, minutes and seconds 00-59) is not read as a phone when no more digits
follow it in the same run; `2025-12-12 34` and `2025-12-12T34` are read as a phone. A run of 7 to 15 digits (18 after a leading `00` or
`011`) is read as one number in several forms: all its digits as written, without a leading `00`
or `011`, without a leading `0`, without a `(0)` written after the country code (`+33 (0)6 ...`),
without its last space-separated group, which may be an extension with no marker
(`415 555 0123 12`), and, after a `+`, `00` or `011`, without a trunk `0` written after the country
code with no brackets (`+33 06 ...`). The scan does not know how long the country code is, so it
drops a `0` found at the second, third or fourth digit after the prefix. So the international spelling meets the first key, a local spelling
with its trunk prefix the third, and one without it, or a phone sent in its own field beside a
`country_code` field, the second. A run with more digits than one number is read in pieces, as
written: each space-separated group alone and joined with up to three neighbours. A run holding a
`/` is read whole and each side of every `/` alone (`0612345678/0698765432`, `415/555-0123`).
The distinct values of the query and path, or of the body, are read together in one pass (joined
by a separator that ends every pattern; values read as bare LinkedIn slugs in a second pass), so a
body of many short values costs one scan, not one per value; each distinct
identifier found is digested once. Only an exact digest match refuses. A whole-number JSON float is read as an integer. A request larger than
`INLINE_SCAN_MAX` (64 KiB) is scanned, and its identifiers digested, in a thread, and the call commits its session first so it
holds no database connection while the scan runs.

A body over `suppression_request_max_bytes` (8 MiB by default) is refused 413
`suppression_body_too_large`, and the message names the configured limit. The check reads no more
than that. A call with an `Idempotency-Key` reads its body for the label's fingerprint before the
target is resolved: when the target is a catalog id, `<provider>/<path>` or a full URL, the check
knows the row then, and that read is the same bounded read, refused before the label is claimed. A
compressed body is refused 415 `suppression_body_compressed`. So is a body that has no byte order mark
and is not valid UTF-8, or holds a NUL byte (UTF-16 or UTF-32 sent without a mark): treg cannot
read its identifiers, so it is never sent. A host-only call (a path no catalog row matches) is the
exception: a body over the limit, compressed or unreadable is sent on unscanned, since such a path
is not a known people lookup and uploads to it are binary; its query and path are still checked.
Only a body whose read stopped part way (no declared length, over the limit) is refused 413 there,
because the rest can no longer be sent. A listed person is refused 451 `opted_out`. On a catalog, own-tool or routed call all four come before any
hold, token refresh, archive serve or provider call: nothing is charged, the provider is not
called, and the member's daily call slot is given back. A hub run has already taken its price hold
when a step is refused; the stop releases it, so nothing is charged there either.

## A refused request leaves no trace of the person

treg's own records of a refused call: the callrecord path is the provider origin only, with no
`params_hash` and no `error_request`, and a catalog or own-tool refusal emits no call event. A
refused routed call still emits its one call event, with the identity and output left empty. A hub
steps run stopped on these kinds keeps no inputs and no step `error` in its trace, and does not
count against the maker's tool health, run log, reliability or sales numbers. A step marked
`allow_fail` does not stop the run: the run goes on, can end `ok`, and keeps its inputs like any
other run.

## The row rule for an answer

`domain/suppression/answers.py` says which rows to remove from an answer so that a listed person is
not in it, or why the answer would have to be withheld whole. It reads structure only, never a
vendor's field path. Rehearse and observe modes (below) only count what it would do; enforce mode
acts on it.

**What is read.** An email or a LinkedIn profile URL in any value. A bare LinkedIn name only as one
word under an identity field, with no organisation key above it; as in the request check, a generic
identity name (`SLUG_WORDS` and `vanity`) is one only in a LinkedIn tool's answer. A phone in any form when a key on
its path names one (`phone`, `mobile`, `fax`, `tel`, ...), when a `type`, `kind` or `label` beside it
does, when the tool's capability contains `.phone`, or when the answer is not JSON; elsewhere only a
number written as a phone: after a phone word (`Tel:415...`), with a `+`, in groups, or in a sentence.
Any other number that stands alone, or is in a URL, is not read there, because answers are full of ids
and links. Every JSON object key that may hold an identifier (the same `key_may_name` test as the request
check) is read as a value under its object's key path: never as a bare
LinkedIn name, and for phones where its object's values are. So `{"jane@example.com": {...}}` names Jane.

**Which row.** The item of the outermost list of similar objects that holds the value. The outermost,
because its mistake removes too much; a nearer list may hold the parts of one person, and a person
left without their email cannot be seen by a second scan. Every row that holds the value goes. An
object of two or more members, each keyed by an email, a LinkedIn profile URL or a phone written as one
(with `+`, brackets, spaced groups, or dashed or dotted groups ending in four digits; never a date, an
id or a bare run of digits), whose values are similar objects, is such a list too: its member is the
row, removed with its key. A key is judged as it reads decoded, so `jane%40example.com` is an email
key. A listed key whose object is not such a list (one member, or members that are not similar
objects) has no row, and the answer is withheld (`no_row`).

**When not to cut.** `answers.remove` is the whole rule: it finds the rows, removes them with every other
byte kept, and reads the result again. Each of these withholds the whole answer:

| Reason | When |
|---|---|
| `no_row` | a listed value is in no such list (one person, a map keyed by an opaque id, a list of plain emails outside the company-tool case below, text) |
| `no_name` | the row names no person and no other row of its list does, or it is under a key that names an organisation, a place or a job |
| `one_person` | an object above the list, or beside it, names a person; or every row is named only by its subject, and all by the same names; or every row holds a listed value and all name the same person |
| `other_person` | the value is in an object inside the row that names someone else (`referred_by`) |
| `repeated_key` | a key on the way to the value is repeated, so the position is not certain |
| `too_deep` | the answer is nested more than 40 levels; checked first, whoever it names |
| `too_much_work` | the scan passed `WORK_MAX` steps, counted and not timed, so load does not change the result |
| `every_row` | no row would be left and the rows do not all name the same person, or a company tool's plain list would be left empty |
| `still_there` | a listed value is in the answer after the cut |
| `left_over` | something else of a removed row is in the answer after the cut |

**A plain list on a company tool.** `remove(..., plain_lists=True)`, which the caller sets only for an
endpoint whose `capability` starts with `companies.` (`call/suppression.looks_up_companies`), first tries
one more case: the answer names no person (no object anywhere in it, in any list, has a name by the wider
test below, so a company's own `name` counts too) and every listed value found is an item of a JSON list
whose items are all plain strings and that is not itself an item of a list (a table's row of cells is one
record, not a list of values). Then only those items go, from every such list, and the leftover check
runs for the listed values; a cut that would leave such a list empty withholds as `every_row`.
`Removal.values` counts the items taken out (one email in `emails` and `valid_emails` is 2) and `rows`
stays 0. When either condition fails the row rule runs as above. Other tools do not get it: there a plain
list of emails with no name is mostly one person's, and cutting one would leave the others.

**The name test** (`names.py`). A row is a person when it, or an object inside it, has a field whose
name is `full_name`, `first_name`, `last_name`, `display_name` or `person_name`, alone or after only
`profile` or `contact` (`contact_full_name`, `profileFullName`; not `page_display_name`, `legal_full_name`
or `owner_full_name`), or a `name` or `author` of two words. A
value with a contact label in it (`Work`, `Home`, `Mobile`) is no name, and neither is a company's, a
place's or a job's. A row that fails the test is still cut when at least two other rows of its list pass
it and name different people: in a list of people, a nameless row is one of them. One named row is not
enough, because a person's own contact entries may name only that person once. Above and beside the list the test is wider (`given_name`,
`name: {first, last}`, one word, an object under `account` or alone in its list), because there a match
withholds; a plain `name` under `team`, `source` or the like is still no person there.

A row that names no one this way is still a person when it holds its subject: a list in it (or in an
object inside it) under a key with `entity`, `entities`, `person`, `persons`, `people`, `profile`,
`profiles`, `subject` or `record` as a word, that holds exactly one object that says `type: person` (key
and value in any case) and names a person by the same test. The list's key must not name an
organisation, a place or a job, nor hold `account`. A list of two or more is never opened; nor is one
without `type: person`, where one person's contact entries that each cite a named source would each be a
row, nor one under another key (`verified_by`), where the person is not the row's own. When every item
of the list is a person only through its subject, and all subjects have the same names, the items are
one person's entries and the answer is withheld (`one_person`).

**The leftover check.** Cutting one row is right only if no identifier of that person stays in the
answer. So the listed values, and what surely is the removed person's own, are searched in the whole
kept answer, its JSON keys included, and any hit withholds. A name is not searched: two people may share
a name, and the list holds only emails, phones and LinkedIn names. `left` says which kinds were found:

- `phone`: by the keys staff add would list it under, so `+1 415 555 0100` meets `(0415) 555 0100`. Only
  a phone under a phone key is searched for, never a date, an id, an amount or a coordinate.
- `email` and `linkedin`, the handle alone too.

Colleagues share a company phone and a generic email. So an identifier under a field of the row that has
`company`, `school`, `employer`, `organization`, `industry`, `institution`, `university`, `location` or
`place` as a whole word, or a home page's email, is not searched for. A home page's email field is one
whose words say `home` and `page` (or `homepage`) and `email`, `emails`, `mail` or `mails`, with no other
word but `address` or `addresses` (`home_page_email`, `homePageEmails`; not `homepage_url_email_count`).
`home_email` and `home_phone` are the person's own. `skipped` counts, by kind, the values left out this
way that the kept answer also holds: each would have withheld. The listed value itself is searched in
every field.

**Known limits of the rule:**

- A list of one person's contact entries that look like people (`Paris desk`, or a label the name test
  does not know, such as `HQ`), with the person named nowhere or only in another list of two or more:
  one entry goes, the person stays.
- The same when the person is named under a key the name test does not know.
- An unnamed one-person answer whose entries each hold a subject list with another spelling of the
  name (`Jane Doe`, `Janie Doe`) is taken for a list of people: one entry goes, the person stays.
- The removed person named again elsewhere (another list, a note) with none of their identifiers stays.
- Values not on the list: a person's row that holds only values not on the list stays, even when it
  names them (two rows of Jane, one listed email; or a nameless row with the listed email cut beside
  Jane's named row with another email). Only listing all of a person's values closes it.
- An identifier written in words (`jane [at] example [dot] com`), or in an encoding other than %-codes
  and HTML character references (base64, a fullwidth `＠`).
- People in a map keyed by an opaque id: there is no list to take a row from, so the answer is withheld.
- An identifier in an object key in another spelling than a value would have (a bare LinkedIn name as a
  key) is not read.
- A phone written as a bare run of digits in an object key (`{"4155550100": {...}}`) is not read as a
  phone unless the path or the tool says phone: such keys are mostly numeric ids. A person listed only
  by that phone, filed under it, stays.
- A copy of the person tied to them only by a value under a company or place field, or by a phone that
  stands under no phone key in the removed row.
- On a company tool's plain lists, the listed email goes from every list that holds it, but the same
  person's phone in a list beside it (`emails` and `phones` of one company) stays: nothing ties the two
  lists' items together.
- A person listed by one value whose private email, not on the list, stands in a home page email field
  of a colleague's row: it stays in that row. A listed value never stays.
- A removed phone written without its country is searched for in its national forms only as a US or a
  UK number (`application/phone_keys.py`); another country's national spelling in the kept answer is
  not found.
- Colleagues who share a phone or an email under no such key (`hq_phone`) are withheld.
- A person whose name is a contact label (`Main`, `Home`) is never a row, so the answer is withheld.

## Rehearse mode

`TREG_SUPPRESSION_ANSWER_MODE=rehearse` (default `off`) tries the row rule on
`TREG_SUPPRESSION_REHEARSE_PERCENT` of the 2xx answers of people tools, on every key, and only counts.
It needs no list, no key and no `TREG_SUPPRESSION_ENABLED`, and it changes no answer and refuses no
call. When the list is trusted it also runs the prefilter (below) against it; it does not test the key.

`suppression_rehearse.sample` runs once, in `execute_call`, after the response is ready. An answer
treg already holds whole is scanned in a background thread: one email, LinkedIn name or phone in it,
picked at random, is taken as listed, then `answers.remove` runs. Only what surely is
one person's is picked (`sure_identifiers` with `own_only`): a phone under a phone key, never a date, an
id or a file name that merely reads like one, and never a value under a field colleagues share (the
leftover check's company, place and home page email fields), because many rows share those. Only the
keys inside the value's row are judged: those below the outermost list of similar objects on its path,
else below the innermost list, else all of them. So a list wrapped in a `company` object is still
rehearsed. A phone is taken under every key staff
add would store (`application/phone_keys.py`, shared with it); with one key, the second scan would miss
the same phone written another way. Read with no country, a number is tried with a country code, then
as a US and a UK number; one that fits none is listed as it was read.

Before that, the prefilter is the fast pass enforce will run first: `answers.identifiers` reads every
value the row rule can ask `listed` about (the same `_Reader`, so never fewer), and each one, a phone also
under every key `keys_of_digits` gives it, is digested and looked up with `call/suppression.is_listed`,
the request check's own lookup, until the first listed one. No hit means enforce would skip the row rule.
It reads the list from `trusted_list()`, which starts no reload and is None under the same conditions as
`seen_elsewhere`; then nothing is looked up. In rehearse the row rule runs either way, so its own counts
stay comparable.

One scan runs at a time per process, in its own thread, and only on an answer of at most 1 MiB: a scan
holds Python's interpreter lock while it parses, which pauses the event loop. Its task starts with an
empty context, so it keeps no reference to the call's opened credentials. While one runs, others
are counted `skipped` and not kept. A streamed or spooled answer is never read or buffered, so a team's
own tool is only counted. An overflow answer and an idempotent replay are not rehearsed. A routed or
hub call is rehearsed through its child calls, not its own reply.

Each one is an `optout_answer_rehearsed` event under the server's own id, with the endpoint id, the
answer's size, the scan time and a `result`. A scan that ran reports `ms`, the clock time from its start
to its end, waits included, and `cpu_ms`, the CPU time of its own thread (`time.thread_time`); a scan
that failed (`error`) has `ms` only. A scan that read the answer also reports `prefilter_state`: `ok`,
or `no_list` with no trusted list. With `ok` come `prefilter_hit`, whether a value is listed;
`prefilter_values`, how many lookups ran; and `prefilter_ms`, the prefilter's clock time, which `ms`
and `cpu_ms` include:

| Result | Also |
|---|---|
| `would_cut` | `rows`: how many; `skipped_shared`: the leftover check's `skipped` |
| `would_cut_value` | a company tool's plain list (above); `values`: how many items |
| `would_withhold` | `reason`: the table above; for `left_over`, each kind found in `left_over`, and `skipped_shared` |
| `no_identifier` | |
| `not_whole` | `over_limit`: whether it declares more than 8 MiB; `unknown` with no length or when compressed |
| `too_large` | `answer_bytes` is the size once decoded; nothing is scanned |
| `unreadable` | not text, another compression, or over 8 MiB once decoded |
| `skipped` | another scan was running |
| `error` | the scan failed; its text is kept nowhere |

`skipped_phones` counts the values that hold a valid phone number the narrower reading does not read,
by a fixed field category. A number written without its country is counted only when it is valid as a
US or a UK number, so other countries' national numbers are missing from that count. After 1000 numbers
are tried, each value left is counted under `not_tried` instead of a category. No event or log holds a value, a key of the answer or a team.

## Observe mode

`TREG_SUPPRESSION_ANSWER_MODE=observe` checks every 2xx answer of a people tool against the real list
and counts what enforce would do. It changes no answer and refuses no call: the bytes, the headers,
the charge and the archive entry are those of mode `off`. It is a mode of its own, not a companion
of rehearse: the two share one scan slot, so a rehearsal would take an observation's turn, and
observe already runs the real prefilter on every answer, which rehearse only samples.

`suppression_observe.observe` runs once, in `execute_call`, after the response is ready, on the
answers rehearse would read (`suppression_rehearse.held`: a people tool's 2xx answer that is not
media, on every key). It needs `TREG_SUPPRESSION_ENABLED` and a trusted list (`trusted_list()`, read
when the call ends, never reloaded); without one nothing is scanned and the answer is counted
`skipped`. The scan uses rehearse's thread, its one-at-a-time limit and its 1 MiB limit, and holds no
database connection. A streamed or spooled answer is never read or buffered: observe wraps its
stream (`_measured`), passes every chunk on unchanged, and when the stream ends counts it `not_whole`
with its size as it came over the wire (what enforce would have to hold) and `hold_ms`, the time spent
waiting for the provider after its first chunk (how much later the caller would get the first byte if
enforce held it; the time a chunk spends going to a slow caller is not counted);
a stream that fails or is dropped part way is counted with reason `cut_short` and what had passed.

The judgement is `suppression_scan.judge`, the same function enforce mode acts on, so the two cannot
drift apart. The scan decodes the answer, then looks up every value `answers.identifiers` reads, a phone under
each key `keys_of_digits` gives it, with `call/suppression.is_listed`. Each listed value is kept with
every reading of it in the answer. With none, the result is `no_hit` and the row rule does not run.
Otherwise `answers.remove` runs with those readings as the list (on a company tool with plain lists,
as enforce would), and `answers.rows_holding` counts, for each listed value, the rows that hold it:
items of the outermost list of similar objects, or members of an object keyed by identifiers, with no
name test. It reads the answer once for all listed values, so many listed people in one answer cost one pass.

Each result is an `optout_answer_observed` event under the server's own id, with the endpoint id and
`count`:

| Result | Sent | Also |
|---|---|---|
| `would_cut` | one by one | `rows` |
| `would_cut_value` | one by one | `values`: plain list items (above) |
| `would_withhold` | one by one | `reason`: the row rule's table; `left_over` for that reason |
| `would_pass` | one by one | a value was listed but enforce would find no position to act on |
| `error` | one by one | the scan failed; its text is kept nowhere |
| `no_hit` | per minute | |
| `not_whole` | per minute | `over_limit`: whether the bytes that passed were more than 8 MiB; `reason` `cut_short`; `hold_ms` |
| `skipped` | per minute | `reason`: `off` (switch off), `no_list` (not trusted) or `busy` (a scan was running) |
| `too_large`, `unreadable` | per minute | as in rehearse |

A scan reports `answer_bytes`, `prefilter_ms` (the lookups' clock time) and `cpu_ms` (its own
thread's CPU time). The common results are summed per process, per endpoint, result, reason and
`over_limit`, and sent as one event with `count`, the sums of `answer_bytes`, `prefilter_ms`,
`cpu_ms` and `hold_ms`, and `answer_bytes_max`, `cpu_ms_max` and `hold_ms_max`, when the first result after a minute arrives; a process that stops loses
what it had not sent. So `count` summed over the events is the number of answers, whichever way they
were sent.

**The shared-value alarm.** A listed value in more than `SHARED_ROWS` (3) rows of one answer sends
`optout_shared_value` with the endpoint id and `rows`, the count of rows: a value many people share,
such as an office phone, was likely listed by mistake. Rehearse never sends it, because its listed
value is made up.

No event or log holds a value, a digest, a key of the answer or a team.

## Enforce mode

`TREG_SUPPRESSION_ANSWER_MODE=enforce` checks every 2xx answer of a people tool against the list
before the caller gets any byte of it, on every key. It needs `TREG_SUPPRESSION_ENABLED`; a list
that is not trusted (`trusted_list()` None) refuses 503 `suppression_unavailable`, as the request
check does. Modes `off`, `rehearse` and `observe` are unchanged by it.

`suppression_answer.check_answer` reads `suppression_scan.judge`, observe's judgement, and acts on it:

| Answer | The caller gets | Price |
|---|---|---|
| No listed value (`no_hit`) | The answer unchanged, the same bytes and encoding | Normal |
| Listed people in rows of a list of people (`would_cut`), or a company tool's plain list items (`would_cut_value`) | The answer without those rows or items, every other byte as sent, as UTF-8 with no `Content-Encoding`; `X-Treg-Opted-Out-Rows: <n>`, the rows (or items) that went | Normal: settled from the provider's own answer |
| Any other answer that holds a listed value (`would_withhold`, for any reason of the row rule's table, and `would_pass`: a listed value with no position to act on) | 451 `opted_out_answer` | 0 |
| Not text, compressed in a way treg cannot open, or over 8 MiB once decoded | 502 `suppression_answer_unreadable` | 0 |
| The check ran past `suppression_answer_timeout_s` (10 s), or failed | 503 `suppression_answer_timeout`, `Retry-After: 5` | 0 |

Media (`image/`, `audio/`, `video/`) passes unread. The texts say who was charged: on treg's key
"treg withheld the whole answer and did not charge you. Do not ask another provider for the same
person."; on a team's own key or tool "treg did not charge you, but this call used your own key, so
your provider may have." `opted_out_answer` is one of `SUPPRESSION_REFUSALS`, so a hub steps run
stops on it and a routed call ends on it, as for a refused request; the other two are not.

**Totals and paging.** treg rewrites no total, count or paging key. After a cut, `total: 100` can
come with 99 rows, and a page can be shorter than the page size without being the last page: follow
the provider's own `next`, `cursor` or `has_more`. A caller that adds up row counts to find the next
offset can see a row twice; it should step by the page size.

**Where it is checked.**

- A fresh answer on treg's key: right after `_read_evidence` has it whole, before result ownership,
  managed resources, the archive's recorder and the settle. A refusal is a `CallFailure` raised inside
  the call's main `try`, so the existing failure path releases the hold, once. A cut answer is settled,
  classified and audited from the provider's own bytes; it replaces the body just before the
  credential mask, so the caller, the idempotent replay store and the task record get only the cut
  bytes. The call event's answer is left out (`answer_body=None`) and the archive records nothing.
  A metered answer relayed from disk (`spooled_response`) cannot be read, so it is withheld 502; no
  people row declares it.
- A fresh answer on a team's own key or own tool: in enforce mode only, the request asks for the
  encodings treg can open (`readable_encodings_only`) and the answer is read whole up to 8 MiB
  (`_read_whole_if_small`), so it no longer streams; one past the bound is withheld 502. A clean one
  then goes on through the usual own-key steps (masking, the archive); a cut one is never archived.
- An archive hit, on any key, each time it is served: the list changes. A cut hit is cut; a refused
  hit releases the hold and never falls through to the provider. When an entry leaves the list, the
  same hit shows the row again.
- An idempotent replay, each time: cut or refused, with no money moved. A cut answer kept for replay
  leaves its count in the shared store (`remember_removed`, keyed by call ref, for the replay window),
  so its replays carry `X-Treg-Opted-Out-Rows` with the rows cut then plus any cut now; with the store
  down, a replay has no header for the earlier rows.
- `GET /calls/{id}/result` (`call_history.result`, through `check_stored`), after the session is
  closed: the stored request is checked too. A cut answer shows the cut bytes and `opted_out_rows`;
  one that names a listed person is `stored: false` with the note "withheld: this answer names a
  person who asked not to have their contact details shared through treg", and no request or answer.
  An answer that cannot be checked now is withheld with a note saying to try again.
- The review judge (`review_answers.answer_of`): an answer or question that names a listed person is
  `ABSENT`, so nothing is sent; one that cannot be checked now is `UNREADABLE`. That process loads the
  list once itself when it has none.
- An overflow answer (treg's own account failed and an aggregator served the same endpoint): the
  aggregator's answer is checked like a fresh one on treg's key, before the child's settle. A cut
  answer settles the child from the aggregator's own bytes and carries `X-Treg-Opted-Out-Rows`. A
  withheld one releases the child hold (the parent's was released when the direct attempt failed;
  if the provider billed that attempt, its charge stands and the 451 says so instead of "did not
  charge you"),
  the aggregator's spend is still recorded once by its budget claim, it counts toward the pause
  below (treg paid), and the child's audit row keeps no `params_hash`. That refusal stands on every
  overflow road, also where a refused overflow would otherwise give the provider's rate-limit
  answer. Shadow mode answers nothing, so it checks nothing.
- A routed call: each child is cut or withheld inside its own call. An `opted_out_answer` from any
  child (a waterfall attempt, the route-verify check or its name lookup, an upgrade) ends the whole
  routed call with that refusal, even when an earlier child's answer was kept, and no further
  provider is asked. The router's children leave their holds open until the end, a child served
  through overflow included, so every one of them is released: the caller is charged nothing. In enforce mode an upgrade's holds wait with the
  find's for the same reason (outside it they settle when the upgrade answers). The parent's answer
  carries `X-Treg-Opted-Out-Rows` with the sum of its children's, nested routed calls included.
- The route-verify check, its name lookup and an upgrade ask with a value another child's answer
  gave. In enforce mode, when one of them is refused `opted_out` (its request names a listed person)
  or `opted_out_answer`, the routed call ends 451 `opted_out_answer`, free, instead of returning the
  find with `_treg.verification.reason: not_allowed` or `checker_failed`. Outside enforce mode the
  find is returned as before.
- A hub steps run stops on `opted_out_answer` like a refused request ("A refused request leaves no
  trace" above); earlier steps stay charged. A script can build a value from parts, so its final
  output is checked before its price is taken: any listed person in it, cut or not, stops the run
  451 `opted_out_answer` (a 502 or 503 when it cannot be checked). The price hold is released, the
  steps that ran stay charged, and the run is kept as `stopped` with no inputs, output, log or step
  `error`, so it does not count against the maker. With the list not trusted, a script that asked a
  people catalog tool stops 503 `suppression_unavailable`; one that did not passes unchecked.
- `/mcp/`'s call result shows the header's count as `opted_out_rows`. `/mcp/v2/` does not change.
- An async job's result, on every road it reaches a reader by (below, "Async jobs").

`X-Treg-Opted-Out-Rows` passes through `/table/`, which keeps every `X-Treg-` header.

**Async jobs.** A job's result is checked wherever it is read. The catalog makes sure the row that
reads it is labelled: an async `people_data` row's poll and result rows are `people_data` too
([catalog-schema](catalog-schema.md)).

- A caller's poll of a job charged when it finishes (an owned poll, `/call/` or `GET /tasks/`): the
  poll's answer is checked before the task's settle. A cut result settles the task from the
  provider's own answer; the caller and the task's archived terminal answer get only the cut
  bytes, and the terminal call event carries no answer. A withheld one releases the task's hold
  (task `released`, ledger reason `async_task_opted_out`), once: `_finish` locks the task row and
  needs it pending, so a racing worker or second poll changes nothing. Its 451 reads "The result
  names a person ... treg withheld the whole result and did not charge you." An unreadable result
  releases the task too; a check that ran out of time leaves it pending for the next poll.
- A job already charged: a task the worker settled before the person was listed, or a job settled
  when it was submitted (a poll or result read that its ownership record ties to a call with no
  pending task). Balances have no refund entry, so it stays charged and only a grant can correct
  it; the 451 says "This job was charged when it started (or finished), and treg cannot undo that
  charge here. Quote this call's id to treg support." and carries `job_call_id`, the call that
  started the job. A free read of a job whose starting call is unknown says "already charged".
- The worker (`asynctasks._process`) checks each 2xx poll before it classifies it, against the
  poll row (else the task's own row). A cut result settles as normal and the archive keeps the cut
  bytes; a withheld or unreadable one releases the task (`opted_out`), so the archive never holds a
  listed person. With the list not trusted, or the check out of time, the task backs off like a
  failed poll and waits: it is never settled or archived unchecked, and after its window it is
  released as timed out. Each worker run reads the list once before its first poll.
- A free result download (`streamable_free_result`) of a people row is read whole up to 8 MiB and
  checked, never streamed; past 8 MiB it fails uncharged, as any metered answer does. It is still
  never archived.
- A routed call that waits for an async child: the child's finished poll does not settle the task.
  Its hold waits in the router's `pending` list (`asynctasks.JobHold`) with the price the poll
  showed, and is settled when the routed call answers and released when it fails, as for its other
  children. A child's own withheld result that released its task (`opted_out_answer`, or
  `suppression_answer_unreadable`) ends the routed call (`async_bridge` raises it); a check timeout
  leaves the task pending, so the wait goes on. A task
  still pending when the routed call ends goes to the worker, which first polls it
  `ROUTED_HOLD_S` after submission, so it does not settle a task its routed call may still release.
- `GET /calls/{id}/result` of a settled task checks its archived terminal answer as it does an
  archived one; a task released for a withheld result says "withheld".
- `GET /calls/{id}/result` and the activity view (`asynctasks.views_for`) of a settled task read
  its archived terminal answer as the worker reads a poll: checked as the task's poll row (else its
  own row), with the direct result links below replaced. One that cannot be shown shows no result
  link and no fetch command; `/calls/{id}/result` says "withheld".
- Each job withheld on treg's key sends `optout_answer_job` (endpoint id, road `poll`, `fetch` or
  `worker`, `paid_before`). A release counts toward the pause below once per job; the worker and
  owned polls remember no question (the poll is free and the job's question is not known there).

**Direct result links.** A job's status answer can carry a link to its result file on the
provider's own server (a signed URL): the caller opens it without treg, so treg never checks that
file. A row says where its answers hold such links with `result_links: {paths, read_with}`
([catalog-schema](catalog-schema.md)). In enforce mode, every string at those paths (through any
list on the way) is replaced, every other byte as sent, by a note
(`domain/suppression/links.note`): "treg removed this link: this job's result can name people, and
treg checks people data only when it comes through treg. Read it with `<read_with>`." This runs on
every road the answer is checked on (a fresh answer on any key, an owned poll, the worker, a
replay, an archive hit, overflow, `/calls/{id}/result`, the activity view), after the row rule, and
whether or not a listed person was found. Nothing in it names a person, so it adds no
`X-Treg-Opted-Out-Rows` and moves no money: the answer is settled from the provider's own bytes as
any changed answer is, and is not archived as a fresh answer; a task's archived terminal answer
keeps the note in place of the link.

The links stay only when treg knows the job was started by a catalog row that is not `people_data`
(`suppression_answer.links_open`). treg learns that from its own records of the call that started
the job: on treg's key the job's ownership record (`resource_ownership`, `AsyncResourceRecord`) names
that call, whose `AsyncTaskRecord` or `CallTask` names its row (`resolve._job_endpoint`, read only on
a row that declares `result_links`); the worker, the activity view and `/calls/{id}/result` read it
from the task itself. Everywhere else, so on a team's own key, on a replay, on an archive hit and on
overflow, the job is unknown and its links are replaced. A list of jobs names no one job in its
request, so every link in it is replaced. A job whose starting row was later retired
still counts as that row. The provider's own description of the job (a `kind` field) is never read.

**Where the scan runs.** A scan holds Python's interpreter lock while it parses, which pauses every
other call of the worker. The road is chosen by the answer's decoded size (a compressed answer is
decoded first, in a thread, since zlib lets go of the lock):

- up to `INLINE_SCAN_MAX` (64 KiB): on the event loop, as the request check does;
- up to 1 MiB: on the one scan thread rehearse and observe use (one at a time per worker). A thread
  cannot be stopped: past the time limit the answer is withheld and the scan finishes on its own,
  bounded by the row rule's `WORK_MAX`;
- above that, up to 8 MiB: in a separate process, so the worker's other calls go on. Each scan is a
  new process forked from a fork server that has the scan's modules loaded (`forkserver`, never a fork
  of the server, which runs threads and holds connections), and at most
  `suppression_answer_processes` (2) run at once per worker; others wait their turn inside the time
  limit. The process gets the answer, the list's key and digests, and sends back the judgement; it is
  killed at the deadline or when the call is cancelled, and a process that dies withholds the answer.
  Memory is bounded by the number of scan processes times one 8 MiB answer's scan. The fork server
  imports the server's main module the way `multiprocessing` does, so that module must stay safe to
  import.

The check holds no database connection: the call ends its database phase before the relay, and a
replay commits before it.

**Limits on refusals treg pays for** (`suppression_paid`), on treg's key only:

- Each worker remembers a question (team, endpoint, `params_hash`) whose answer was withheld as
  `opted_out_answer` for an hour, and answers the same question 451 before the hold and before the
  provider is called. A list reload that loses an entry (`list_shrinks`) forgets every one.
- Every answer withheld on treg's key counts against the team in the shared store:
  `opted_out_answer`, and also `suppression_answer_timeout` and `suppression_answer_unreadable`,
  because treg paid for those too and a caller retries them; only `opted_out_answer` is remembered.
  Past `suppression_paid_refusals_per_hour` (20) in an hour, the team's calls to people tools on
  treg's key answer 429 `suppression_refusal_limit` for an hour: "Too many answers for this team
  were withheld for the people opt-out, and treg paid for them. People tools on treg's key are paused
  for up to an hour. Your own keys still work." With the store down the count and the pause are this
  worker's.
- Own-key calls are never remembered, counted or paused, and other tools are untouched.

Each answer that holds a listed value sends `optout_answer_enforced` (endpoint id, result, reason,
rows or values, own key or not); the shared-value alarm (`optout_shared_value`) works as in observe.
No event or log holds a value, a digest, a key of the answer or a team. A withheld answer's call
record keeps only the provider's origin as its path, no `params_hash`, no error request and the
error response `treg: <kind>`, and no call event is sent for it.

## Known limits

- Python `re` with bounded patterns and timing tests, not RE2.
- A phone's national keys hold no country, so a listed number also refuses an equal run of digits
  meant for another country (`612345678` in Spain matches a listed `+33 6 12 34 56 78`). Each
  request form is one more chance to match too: a run read without its last group or its leading
  `0`, or without a `0` after its country code, refuses when that shorter number is listed.
- A phone written with letters (`1-800-FLOWERS`) is not read, nor one split over more than four
  groups inside a run that holds several numbers. An extension is read only as the last group of
  the run (`415 555 0123 12`) or after a letter marker (`x12`, `ext. 12`).
- An email whose local part holds a `+` is also read from after each `+`, so `bob+jane@acme.com`
  is refused when `jane@acme.com` is listed.
- Only `00` and `011` are stripped as dial-out codes; others (`0011` from Australia, `010` from
  Japan) are not, so a number written after one is not matched.
- The old Mexican mobile forms (`+52 1 ...`, `01`, `044`) and Argentine ones (`15`, the `9` after
  `+54`) are not matched to the number listed without them.
- A long row of numbers split only by spaces can lose a number: a run is about 40 characters at most,
  so a number cut by the end of a run is read only in part.
- A field with `linkedin` in its name is split on whitespace as a list of slugs, so each word of
  free text in it is read as a handle and refuses when it equals a listed slug.
- A numeric value of 7 to 15 digits is read as a phone. It refuses only if it equals a listed
  number.
- A number written exactly as an ISO date or timestamp (`2026-12-03`, `2026-12-03 10:15:00`) is not
  read as a phone, even when its digits equal a listed number.
- The slowest bodies at the 8 MiB limit (millions of distinct phone forms or tagged form emails) take
  about 2 to 5 s of CPU on a laptop for the scan and digests, more on a slower machine; the timing
  tests allow 8 s.
- A team's own tool called by name (`<tool>/<path>`) with an `Idempotency-Key` has its whole body
  read for the label before the check knows its row, so an over-limit body is read in full and then
  refused 413. A same-named own tool shadowing a people catalog id gets that row's size rule on the
  label's read.

## Not yet

- **A lookup by name is never refused.** Only an email, a phone or a LinkedIn slug is matched. A
  find by name and company or domain (the main input of the email and phone finders) goes through
  for a listed person, and its answer is returned.
- **The answer is checked only in enforce mode.** Without it, a first answer that lists a person
  still reaches the caller, and a later lookup is refused only when it names that person's email,
  phone or LinkedIn slug.
- **A job charged when it was submitted cannot be refunded** when its result is withheld: there is
  no refund entry. The team asks for a grant.
- **A company job's direct link is replaced where treg cannot place the job**: on a team's own key
  (no ownership record), on an idempotent replay, on overflow and in a list of jobs. Its
  through-treg result tool still reads it.
- A row whose answer carries a job's direct link but declares no `result_links` keeps it; only
  declared rows are read.
- **Outside enforce mode, route-verify knows and still answers.** When a find's answer carries a
  listed email, the verification child is refused, but the find's answer is still returned 200
  with `_treg.verification.reason: not_allowed`.
- **Overflow keeps the direct attempt's record.** The direct attempt's call record and event are
  written before the aggregator is asked, so an overflow answer withheld later leaves them as for
  any failed attempt (its `params_hash` too); only the overflow child's row forgets the request.
- Hashed identifiers (such as an email hash sent to an audience endpoint) are not matched.
- An email in an SQL or LIKE string is read without its quotes and leading `%`, but a pattern
  that changes the address itself (`jane.d%@acme.com`, `_ane.doe@acme.com`) is not matched.
- A LinkedIn member URN (`urn:li:...`) is not read as a slug; only the public profile handle is.
- Identifiers in request headers are not read. What treg adds itself is
  not read either: the injected credential, the ceiling parameter and the provider's fixed headers.
- Without enforce, archive answers, saved results and async results are not checked.
- An own-tool or full-URL replay is not checked again, and neither is a hub tool's replay.
- An unknown host is not checked.
- A hub script gets the 451 as data and its run keeps its inputs. Any caller can learn that a person
  is opted out from a 451 anyway, and a maker sees every run's inputs by design.
