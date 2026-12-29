---
title: Async tasks - `/tasks/{call_id}` follows the task an async call started
status: building
sources:
  - src/treg/application/tasks.py
  - src/treg/routers/tasks.py
  - src/treg/application/asynctasks.py
  - src/treg/alembic/versions/0098_call_task.py
  - cli/internal/commands/await.go
  - tests/test_tasks.py
  - tests/cli_go/test_await_parity.py
related:
  - architecture/catalog.md
  - architecture/money.md
  - architecture/proxy-model.md
  - architecture/table.md
  - interface/api.md
  - interface/cli.md
---

# Async tasks

An async catalog call answers with a provider task, not a result ([catalog](catalog.md), "Async
descriptors"). `/tasks/{call_id}` lets a client follow that task by the call id it already holds
(`X-Treg-Call-Id`) while the registry does the reading: the descriptor is interpreted only by
`domain.asynctasks`, server-side, so a client in another language never ports it. The Go CLI's
`call --await` is built on it; the frozen Python CLI still reads `X-Treg-Async` and polls `/call/`.
`poll_view` recognizes an exact descriptor `pending_response` HTTP envelope as pending for these
clients; an unrelated non-2xx remains a poll failure.

## The record

`CallTask` is written by the call runtime when it relays an async answer: a root call (a call ref
with no `:`; a routed child's task is named by its parent) to a catalog endpoint with an async
descriptor, status 2xx. One writer module, `application.asynctasks` (`remember_relayed_task` for an
answer treg relayed, `remember_routed_task` for a routed pending one), on its own short session
after the answer is read whole, so no connection is held while the provider is talking.

- **treg's key.** The body settlement already read (overflow-served and spooled answers excepted),
  as the caller receives it ([proxy-model](proxy-model.md), "The provider's reported charge").
- **A team's own key.** The answer is read whole up to `_TASK_ANSWER_MAX` (gzip or deflate decoded
  for reading only) and relayed byte for byte, save, on a row marked `echoes_credential`, a
  credential it quotes, which is masked for the caller and the record alike
  ([proxy-model](proxy-model.md), "Answers that quote a credential"); a larger one streams
  untouched and gets no record.
- **A routed pending answer** (202). The parent's call id names the child's task: its endpoint,
  descriptor and task id. There is no digest, because that body is treg's own envelope.

A row keeps the team, the caller's tags (the pin snapshot), the endpoint, the descriptor frozen as
it was, the task id and poll URL as `extract_submission` reads them (none when the answer names no
task, fails the row's `expect`, or is `answered_on_submission`), the SHA-256 of the bytes relayed, and the time. A failed write is logged; the answer goes
out either way and `/tasks/` will not find it. Team deletion deletes the rows; nothing else does.

## Reading it

Both methods find the row by call id within the caller's team and pin (`pinned_tag_predicates`);
anyone else gets 404 `task_not_found` with `X-Treg-Error: 1`, the answer an unknown id gets. A
request with `X-Treg-End-User` finds only a task that an answer gave to that end user.
For a restricted caller both methods also check current access to the poll before returning
task details. Loss of access hides the task with the same 404. A routed pending task keeps
the child's descriptor under the parent call ID. The catalog links its readers back to
the starter and its routed tools, so a route grant can follow the job without granting a
direct call to the starter.

- **`POST /tasks/{call_id}`**, body the call's answer as received: no provider call. The body must
  hash to the recorded digest (409 `submission_mismatch`), so what is read is what treg relayed. It
  says what the submission is: not JSON, naming no task, already finished
  (`terminal_on_submission`, or `answered_on_submission` with no job started, read as the
  terminal answer) or a pending task.
- **`GET /tasks/{call_id}`** makes one poll: 409 `task_not_pollable` when the answer named no task,
  and `state: error` `expired` with no poll once the descriptor's `max_age` has passed since the
  call. `application.tasks.look` shares this lookup and poll with Team MCP. It passes a typed
  `CallInput` to `application.call.run.run_call`. Static polls select the catalog endpoint even
  when a team tool has the same name. The team's own key still takes precedence. Dynamic URLs
  use normal team tool resolution. HTTP polls forward the caller's
  headers, minus the look's own body and transport headers and its `Idempotency-Key` (a replay
  key would answer every later poll with the first one's answer), asking for identity encoding,
  because the answer must be read. Gates, credential, hold, settle, audit row and owned-poll settlement are
  exactly a `/call/` poll's; `application.tasks` cannot hold, charge or refund. A poll treg itself
  refuses is recorded by `run_call` and reported as the poll's answer. The HTTP adapter calls
  `note_call_exit` to mark it audited. The poll's answer is read up to 8 MiB. `cost_micro`
  comes from call accounting, with zero for a free owned poll and null on the team's own key.

## The answer

Every key is always present (`null` when it does not apply), so the shape is stable.

| Key | Meaning |
|---|---|
| `state` | `pending`, `succeeded`, `failed` or `error` |
| `task_id`, `task_shown` | the provider's id, and the same made safe to print (`asynctasks.shown`) |
| `status`, `status_shown` | the descriptor's status word as text (`"None"` when absent), raw and safe to print |
| `warning` | a status the descriptor does not list as progress |
| `billed` | on `failed`: a `billed_failure` word, settled rather than released |
| `response` | the answer read: `source` (`poll` or `submission`), `http_status`, `content_type`, `body` as text, the poll's `call_id`, `cost_micro` |
| `result`, `result_text`, `result_url` | a path-mode result, how it prints, its first URL |
| `fetch`, `fetch_command`, `ttl_note` | the retrieval object (`endpoint`, `name`, `value`), the equivalent CLI command and how long the result lives |
| `resume` | the `treg call` line that polls the task by hand |
| `retry_after`, `max_wait` | the next delay in seconds (defaults to the descriptor's `interval`) and the most a waiter waits (`max_age`) |
| `error` | `kind`, `message`, `http_status`, `retryable`, `by` (`provider` or `treg`) |

In the people opt-out's enforce mode the poll's answer is checked like any people answer
([suppression](suppression.md#enforce-mode), "Async jobs"): a cut result settles as normal and the
view shows the cut bytes; a withheld one is the poll's 451, reported as `poll_failed` with
`retryable: false`, and releases the task when it was still pending. The worker checks each poll
the same way before it classifies it, reads the list once per run before its first poll, and
leaves a task pending (backing off) while the list is not trusted. A direct result link the poll
row declares (`result_links`) is a note there unless a known non-people row started the job, so
`result_url` is `null` and `result` holds the note.

Error kinds: `submission_not_json`, `submission_rejected` (no task id, a poll URL off the
allow-list, or an id beside an answer that fails the row's `expect`, for which treg recorded no
ownership to poll by), `result_not_retrievable` (a fetch-mode success without the value to fetch by),
`poll_failed`, `poll_not_json`, `poll_too_large`, `expired`. `Retry-After` (whole seconds) is set
on `pending` and retryable failures. A positive provider `Retry-After` or treg refusal delay
overrides the descriptor interval. Cap and quota refusals carry the reset delay when known,
with `retryable: false` and no retry header. Answers are `Cache-Control: no-store`.

## Team MCP

`task_status(call_id=...)` calls `application.tasks.look` directly under the same team, pin
and end-user checks. Static catalog poll receipts advertise it with the submission's call ID,
including the parent ID for routed calls. A check counts against daily call limits and can
settle the original hold. `poll_cost_usd` reports only a nonzero charge for the poll itself.
With `wait_seconds` (0-30, default 0), the first check is immediate. The server repeats a
pending check only when `TaskLook` confirms a free owned poll. A missing `poll_cost_usd`
alone cannot prove that, since providers can bill a team's own key. Each repeat resolves
the credential again and requires `MarketplaceCall.free_owned_poll` before relay, even if
the team connected a key during the wait. Each look closes its sessions and response
before sleeping. The wait budget includes lookup time and leaves in-flight polls to finish.
Ending the wait leaves a pending submission's hold with the normal async worker.

If an artifact exceeds the response budget, `result_omitted` and the hint describe recovery.
A deferred task on treg's key stores its terminal answer under the owning call ID, which
can be a routed child. An own-key task needs an artifact pointer or the full poll response.
See [MCP](mcp-oauth.md#team-mcp-at-mcp) for annotations and `mcp_task_status_called`.

## The Go CLI

`call --await` submits through `/call/` as before. Without `X-Treg-Async` it prints the plain
answer; on a 4xx/5xx it prints it the way the Python CLI's `_show` does. Otherwise it POSTs the
answer once, prints the task and resume lines, then GETs every `retry_after`, with the Python CLI's
loop: the timeout is the smaller of `--timeout` and `max_wait`, checked before each sleep; five
consecutive 5xx or network failures back off and then stop. Stdout is only the terminal answer.
Exit codes: 0 success, 1 a submission or result treg cannot read, 2 a provider terminal failure, 3
timeout, interruption (Ctrl-C prints the resume line) or a recoverable polling failure. A registry
without the endpoint exits 1 saying so.

Where it differs from the Python CLI: a routed pending answer is followed to its end (the Python
CLI cannot read the routed descriptor and exits 1); `max_age` is counted from the call, as the
registry counts it, so the last poll the Python CLI made past the window is not made; a network
error's wording is Go's; and the CLI never reads `X-Treg-Async` itself, so a malformed header is
not its error.

`/call/` returns exactly what it returned before (AGENTS.md, non-negotiable 4): the record is read
from the answer, never written into it.
