---
title: People suppression - people treg never returns
status: building
sources:
  - src/treg/domain/suppression/__init__.py
  - src/treg/application/call/suppression.py
  - src/treg/application/suppression.py
  - src/treg/routers/suppression.py
  - src/treg/api.py
  - src/treg/application/call/service.py
  - src/treg/application/call/route.py
  - src/treg/application/call/types.py
  - src/treg/application/call/overflow.py
  - src/treg/application/review_answers.py
  - src/treg/models.py
  - src/treg/config.py
  - src/treg/bootstrap.py
  - src/treg/alembic/versions/0145_peoplesuppression.py
  - tests/test_suppression_domain.py
  - tests/test_suppression_call.py
  - tests/test_suppression_staff.py
related:
  - architecture/archive.md
  - architecture/proxy-model.md
---

# People suppression

A person who asks treg never to return their contact details is put on the opt-out list. From
then on no call through treg returns them: not a live answer, not an archived one, on any surface
(web, API, MCP, `/table/`, hub steps) and on every key, a team's own included.

## The list

`PeopleSuppression` holds one row per identifier: an email, a phone number or a LinkedIn profile
slug. A row keeps only the HMAC-SHA256 of the identifier's normalized form
(`domain.suppression.normalize`), keyed by `TREG_SUPPRESSION_KEY`, a secret used for nothing else.
The address itself is never stored, so the list can confirm a given person but cannot be read
back as a list of people. A row also keeps why (a note that may not contain an email or phone),
who added it, when the person asked, and when it was added. Rows do not expire.

Normalizing makes spellings meet: an email is lowercased and loses its `+tag` (and its dots on
Gmail); a phone keeps its last ten digits, so `+1 415 ...`, `(415) ...` and `415.` agree; a
LinkedIn URL becomes its `/in/` slug, and so does a bare handle in a field named for LinkedIn
(`linkedin_public_identifier`, `linkedin_handle`) or in a field the catalog describes as taking a
LinkedIn profile (Coresignal's `identifier`). On a checked endpoint every segment of the target
path is read as a possible profile slug too, since a vendor path such as `/collect/<slug>` names
no field.

## On the call path

Each worker holds the digests in memory (`application/call/suppression.py`). A background task
reloads them every `TREG_SUPPRESSION_REFRESH_S` (60 s) with one short read, people calls or not,
so a call never reads the database for them and holds no connection for them; a new row is live
everywhere within one interval. A worker reads the list once before it serves. A failed reload
keeps the last list for up to three intervals; past that the worker fails closed (below).

Only endpoints that can name a person are checked (`domain.suppression.applies`: a `people.*`,
`linkedin.profile.*` or company-followers capability, a `.people.` id, a `people`, `contacts`,
`person` or `lead` domain, company contacts and employees, people search, or a contact, lead or
creator-enrichment endpoint named in its id or capability; plus the poll endpoint that collects a
checked endpoint's async result). A call to a team's own tool or a full URL is checked by where
it goes: as the catalog row on that URL when there is one, else as a people endpoint when its
host serves any checked endpoint (its request only: an own-key answer streams). Checked only
while `TREG_SUPPRESSION_ENABLED` is on and the list is not empty.

- **Request.** After the caller's body is read and before admission, any hold or a provider trip:
  an email, phone or LinkedIn profile in the query (decoded, and raw, where a literal `+` would
  otherwise read as a space), body (as sent; form-decoded when it carries `%` escapes; opened
  when gzip or zlib; decoded as UTF-16 or UTF-32 when it holds NUL bytes) or URL path that is on
  the list refuses the call
  with 451 `opted_out`. Nothing is sent and nothing is charged. The request is not kept as error
  evidence. A body over `TREG_SUPPRESSION_REQUEST_MAX_BYTES` (1 MiB) on a checked endpoint is
  refused unscanned with 413 `suppression_body_too_large`, whether the list is empty or not; a
  declared `Content-Length` over it is refused before the body is read, and so is a gzip or zlib
  body that will not open within the scan bound (never read compressed).
- **Answer.** An archive hit is checked as it is read; a live answer is checked as soon as treg
  has read it whole (every metered answer, an overflow child's answer, and an own-key answer read
  for the archive), before it is archived, settled or used. A free answer that would stream to the
  caller unread is read whole first on a checked endpoint. An email, phone or LinkedIn profile on
  the list refuses the whole answer with 451 `opted_out`: the hold is released in full, the answer
  is not archived, and treg bears the provider's cost. An answer is never altered. A compressed answer (gzip or deflate) is searched decoded, within the same
  bound as credential masking; one that cannot be decoded whole is refused with 503.
- **Paid refusals.** An answer refused after treg paid the provider is remembered per worker, in
  memory: the same request (endpoint, query and body, by `params_hash`) from the same team is
  refused before the provider is asked for `TREG_SUPPRESSION_REPEAT_TTL_S` (1 h), and a team with
  `TREG_SUPPRESSION_PAID_REFUSALS_PER_HOUR` (30) such refusals in the last hour gets 429
  `suppression_refusal_limit` on checked calls on treg's key until the oldest ages out. A change
  to the list forgets the remembered requests. Own-key calls cost treg nothing and are not counted.
  The request refusal says nothing was sent; the answer refusal says treg withheld the provider's
  answer.
- **Idempotent replays** are checked like a live call before the stored answer is returned: the
  request, and the stored answer, unless the target is a catalog endpoint that cannot name a
  person (a hub or team tool's stored answer may carry what its steps returned).
- **Stored results.** `GET /calls/{id}/result` (and MCP's `call_result`, which reads it) withholds
  the stored request and answer of a checked endpoint, or of a team or hub tool, when either names
  a person on the list, or when the list cannot be read, and says so in `note`; the call's other
  fields stay. The review judge (`application/review_answers.py`), a model outside treg, never
  reads such a call: its stored request and answer are checked the same way.
- **Routed calls** stop at the first `opted_out` child; no other provider is asked about the person.
- **Fail closed.** With the feature on, a worker that has not read the list yet, whose list no
  reload has replaced for three intervals, or that has no key, refuses checked endpoints with 503 `suppression_unavailable`, not charged. Other endpoints are
  untouched.

**Cost.** Every pattern runs in linear time on any input: a caller writes the request, so no shape
of text may hold a worker (`tests/test_suppression_domain.py` times each against hostile 1 MB
inputs). Only the kinds the list holds are looked for (an email-only list never reads phones),
and an answer is read as text only. A JSON request body is also read as JSON for LinkedIn fields, so a list of any length or
spacing is read item by item. A scan over 64 KiB, or of a compressed body, runs in a thread so the event loop keeps
serving other calls (Python's regex holds the GIL, so the loop slows during a large scan rather
than stopping); a request scan in a thread holds no database connection.

An own-key answer that streams to the caller unread (one too large for the archive's buffer, or
on an endpoint the archive does not record) is covered by the request check only.

## Staff

`application/suppression.py` is the table's only writer, reached through superadmin routes on the
admin port: `POST /admin/suppression` (`kind`, `value`, `note`, `request_received_at`; adding an
identifier already there returns its entry), `POST /admin/suppression/check` (is this email, phone
or profile on the list, and since when), `GET /admin/suppression` (newest first: reference
`SUP-<id>`, kind, note, who and when, never the value) and `DELETE /admin/suppression/{id}` for a
mistaken add. A value is never echoed back. Staff adds need no email proof; the note records why.
A change reaches every worker within one refresh interval.

## Not yet

Removing one person's row from a list answer instead of refusing it (today a search whose answer
names one person on the list is refused whole), and a public opt-out page. The paid-refusal memory is
per worker, so each worker may pay once for the same request; the async worker (`application/asynctasks.py`) settles a finished job before its poll is checked.
Replacing `TREG_SUPPRESSION_KEY` silently empties the list (rows keep the old key's digests).
Erasing what the archive already holds is separate (the archive's erasure tools); suppression
only stops it being served.
