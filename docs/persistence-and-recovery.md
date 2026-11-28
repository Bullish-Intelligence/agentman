# Persistence and recovery

## Ownership model

There is one Postgres database and three ownership domains:

```text
Postgres database
├── DBOS-owned tables
│   └── workflow state, step history, workflow inputs/outputs
├── step_persistence.*
│   └── harness semantic journal and tool-effect ledger
└── agentman.*
    └── product-facing threads and runs
```

agentman shares the database and canonical identifiers, not persistence
abstractions. It never reads or writes DBOS private tables, never folds journal
rows into the product `run` table, and never attempts a cross-domain
transaction. Alembic owns `agentman.*` and `step_persistence.*`; DBOS owns its
schema.

Run:

```sh
agentman migrate
```

before serving requests. The request path does not create tables.

## Product index

### `agentman.thread`

Stores the user-facing conversation identity:

- generated id;
- resolved workspace;
- optional display name;
- boolean `ephemeral` flag (false for normal threads, true for ephemeral threads);
- creation/update timestamps.

Thread names are labels and are not unique. `agentman use <name>` selects the
most recently updated matching thread in the current workspace. If names
collide, `ls` shows a short id so the records remain distinguishable.
Migration `0005` adds the `ephemeral` column. It is `NOT NULL` and defaults to
false, so existing threads stay normal. The daemon sets it for a thread that it
creates for `TurnRequest.thread` `"ephemeral"`, or for `POST /v1/threads` with
`ephemeral: true`. An ephemeral thread keeps all its runs, journal rows, and
usage like any other thread. The list route hides it unless the request has
`include_ephemeral=true`, so `agentman ls` does not list it by default. Use
`agentman ls --all` to view it. `agentman show` works on it, and the daemon routes `GET /v1/threads/<id>` and `POST /v1/status` accept its id.

### `agentman.run`

Stores one turn’s product metadata:

- canonical run id;
- thread and workspace;
- agent and model labels;
- prompt;
- `running`, `cancel_requested`, `completed`, `failed`, or `cancelled` status;
- output JSON and output type;
- fallback `messages_json`;
- usage and timestamps;
- non-secret run metadata (`run_metadata`) with requested and effective
  transport retry limits, fallback state, logical turn count, and physical
  model request count;
- `error`, the reason a run ended without a result; and
- `caller_metadata`, the JSON object that the caller sent in
  `TurnRequest.metadata`, such as `origin` and `labels`. The column is
  `NOT NULL` and defaults to `{}`. The daemon writes it once, when it creates
  the row. It never acts on it. It is separate from the retry facts in
  `run_metadata`.

The product row is written through DBOS steps so recovery does not attempt a
second plain insert for the same workflow id. A failure to record `failed` is
logged without replacing the original turn exception.

A `failed` or `cancelled` run has no pydantic-ai usage object. The runtime
stores the usage known so far: the sum of the model responses of this run in
the latest journal snapshot. A model request that did not complete adds
nothing, because the server sends usage only in the last stream chunk.

`error` is null for a running or completed run. For a `cancel_requested` run it
holds the reason of the cancel. Otherwise it holds:

| Field | Value |
| --- | --- |
| `reason` | `exception`, `cancel_requested`, `client_disconnected`, or `workflow_cancelled` |
| `type` | The exception class name, or null |
| `message` | The exception text, at most 4000 characters, or null |

The runtime cleans the exception text before it stores it. Postgres JSONB
rejects the NUL character and unpaired surrogates, and one rejected value fails
the whole update. The runtime removes NUL and replaces each unpaired surrogate
with `?`. If the full `failed` write still fails, the runtime writes the status
alone, so the run does not stay `running`.

`completed`, `failed`, and `cancelled` are terminal. `resume` refuses a
terminal run. It also refuses a `cancel_requested` run.

`cancel_requested` is not terminal. The daemon writes it when a cancel starts.
The run then moves to `cancelled` after the daemon stopped the tool processes of
the run. If DBOS refuses the cancel, the daemon moves the row back to `running`.

### Final status

The first writer of a final status wins. A write to `completed`, `failed`, or
`cancelled` changes the row only while the status is `running` or
`cancel_requested`. The one exception is the workflow unwind after a DBOS
cancel: it writes `cancelled` only over `running`. It leaves `cancel_requested`
to the daemon, because shell processes of the run can still live. The check and
the write are one SQL statement, so two writers cannot both succeed. The writer
that loses keeps the row as it is. It never changes the status, the reason, the
output, or the usage.

These writers race:

- the workflow, when it records `completed` or `failed`;
- the workflow unwind, when DBOS cancels the workflow; and
- `cancel` and a client disconnect, in the daemon.

The races resolve as follows:

- A cancel that arrives after `completed` leaves the run `completed`. The
  unwind keeps the real usage and output, and it touches the thread, so the
  thread `updated_at` still moves. `cancel` reports `cancelled: false` with
  status `completed`. A stream that sees the cancellation re-reads the row and
  sends `turn_result` from it, not `turn_error`.
- If the unwind writes `cancelled` before the daemon does, the daemon keeps
  that reason. `cancel` reports `cancelled: true`, because the run was
  `running` when the request began and is `cancelled` at the end.
- If two cancels run at once, the first writer sets the reason. Both report
  `cancelled: true`.
- A run that was already final when the request began reports
  `cancelled: false` with its status.
- If a tool process survives SIGKILL, the run stays `cancel_requested` and
  `cancel` reports `cancelled: false` with that status.

A disconnect cancels the DBOS workflow without waiting for a run row, because
the workflow creates the row. The daemon writes `cancel_requested`, stops the
tool processes, and writes `cancelled` only if the row exists. It logs every
error on this path. The response has started, so the path never raises.

The daemon marks the effect record of each shell command that a cancel stopped
`failed`, with the summary `stopped by cancel`. The cancelled workflow cannot do
it, because DBOS refuses the step. `status` then does not list the command as an
unresolved effect.

A daemon restart loses the map of shell commands. At start, after DBOS launch,
the daemon settles each `cancel_requested` row, so a crash in the cancel window
does not leave the row for ever:

- If DBOS cancelled the workflow, or has no record of it, the daemon writes
  `cancelled` with the reason that the row holds.
- If DBOS still runs the workflow, the crash fell between the row write and the
  DBOS cancel. The daemon asks DBOS to cancel, then writes `cancelled`.
- If the workflow finished, the daemon leaves the row and logs a warning.

This repair cannot stop a shell command that the old daemon started. That
command can still change the workspace.

If a failure write meets a cancelled workflow, the runtime records the run as
`cancelled` with reason `workflow_cancelled`. It keeps the original error type
and message, and raises the cancellation again so DBOS sees a cancelled
workflow. If parallel tool tasks all raise a DBOS cancellation, pydantic-ai
joins them into one exception group. The runtime treats a group whose leaves
are all DBOS cancellations as one cancellation.

The DBOS model step stores captured stream events with DBOS serialization.
Agentman JSON-round-trips those events before they cross the step boundary.
This removes transient provider callbacks while preserving reasoning text and
the completed model response.

## Semantic journal

`step_persistence.*` mirrors the pydantic-ai harness `StepStore` contract:

- `runs` records journal runs and conversation ids;
- `events` records semantic step events with idempotency protection;
- `messages` stores content-addressed `ModelMessage` documents;
- `snapshots` stores ordered message-hash frontiers;
- `tool_effects` stores tool lifecycle and optional evidence; and
- `snapshot_idempotency_keys` keeps snapshot replay protection after pruning.

The Postgres adapter intentionally follows the upstream store semantics:

- registering a duplicate run is an error, not an upsert;
- duplicate idempotent events are suppressed;
- snapshot identity is a storage sequence, not a step index;
- tool effects upsert by `(run_id, tool_call_id)`; and
- each store method owns one short transaction.

### Content-addressed messages

A snapshot contains the ordered message history, but Postgres stores each
distinct message once per run by a SHA-256 content hash. The snapshot stores
the ordered hash array. This makes snapshots linear in the number of distinct
messages within a run instead of duplicating the entire history in every
snapshot row.

Deduplication is per run, not per thread. Each turn stores the history it saw,
so a long thread can produce quadratic message-row growth across its runs.
The status view exposes message-row count and byte size; no pruning policy is
enabled by default because the trace is the product and context limits are
expected to matter first.

## History loading

For a new turn, the runtime:

1. finds prior harness runs for the thread;
2. prefers the most recent usable harness snapshot;
3. excludes the current run id during replay;
4. falls back to the product run’s `messages_json` if no snapshot is usable;
5. passes the resulting `ModelMessage` list to pydantic-ai.

A harness turn (a `harness:<host>` model) reads no history and writes no
snapshot. When the latest earlier run of the thread is a harness turn with stored
messages, the next turn takes those messages as its history. See
[Harness turns](#harness-turns).

The fallback exists for resilience and is tested. Markdown rendering is a
view over this stored message representation, never an alternate history
format.

## Tool effects and evidence

`tools: coder` enables harness `Coder` rooted at the request workspace. For
the file operations agentman understands—`write_file` and `edit_file`—the
`FileEffectEvidence` capability records:

- the resolved target path;
- a pre-image SHA-256 hash; and
- a post-image SHA-256 hash when the tool returns.

The capability is ordered after `StepPersistence`, so the started effect row
exists before evidence is attached. Shell effects receive no generic evidence:
shell can mutate arbitrary state and cannot be reconciled safely by a generic
hash rule.

This is evidence, not an exactly-once guarantee. A filesystem write can still
land before the completion record is persisted. The evidence lets the recovery
policy distinguish some cases without pretending it can solve arbitrary side
effects.

## Harness turns

A `harness:<host>` turn runs one host program (Claude Code, Codex, or Pi) in one
DBOS step. See the [reference](reference.md#harness-backends) for the options and
[ADR 0003](adr/0003-harness-turn-executor.md) for the decision. This section
covers what the turn records and how recovery treats it.

### The record

- The product run row holds the model string, the prompt, the status, the output,
  and the usage. The run row is written before the host starts.
- `messages_json` holds one synthetic request and response pair. The request is the
  text that the host read: the instructions, a line `---`, and the prompt. The
  response is the final message, with the provider name `harness:<host>` and the
  native session id as the provider response id. `show` renders it like any
  turn.
- `usage` holds the tokens that the host reported, with `requests: 1`. It is
  `null` when the host reports none.
- `run_metadata.harness` holds the non-secret facts of the host run: `backend`,
  `host_version`, `argv` without the prompt, `cwd`, `mode`, `exit_code`,
  `duration_ms`, `native_session_id`, `atuin_thread_id`, `timed_out`, and
  `reported_cost_usd`. The daemon writes it when the run starts, with the
  planned values, and again when the run ends.
- The daemon stores no host event stream. The native record of the host (its own
  session) holds the host actions. A question about what the host did needs that
  record. `native_session_id` and `atuin_thread_id` link to it.
- The daemon scrubs the values of the host key variables and of the router key
  from the host text that it stores in an error.

A harness turn writes no snapshot and no `step_persistence` model events. The
journal holds the effect `harness.exec`.

### The `harness.exec` effect

Each harness run has at most one effect, with the tool name and the call id
`harness.exec`. The summary is JSON with the host, the working folder, and the exit
code when the host ended.

| Moment | Effect status |
| --- | --- |
| Before the host process starts | `started` |
| The host ended and the run has no failure | `completed` |
| The host ended with a failure, or a cancel or an error stopped the step | `failed` |
| A cancel stopped the host, and the effect was still `started` | `failed` |
| The daemon stopped while the host ran | `started`, never finished |

### Recovery and `harness_interrupted`

A daemon restart while the host runs leaves the effect `started`. When DBOS runs
the workflow again, the step finds an effect for the run, whatever its status. It
does not start the host a second time, because the host can have changed files. It
returns an interrupted outcome, and the run ends `failed` with the reason
`harness_interrupted`. The error message names the working folder.

- The effect stays `started`. `status` lists it as unresolved, and the note is
  `unknown_after_crash`. A later successful turn does not hide it.
- `resume` refuses the run. A `failed` run is terminal. Before the workflow runs
  again, the unresolved effect has no file evidence, so the recovery policy
  refuses it too.
- A host process that survived the restart in its own session is not adopted. The
  daemon cannot stop it, because a restart loses the process map.
- The daemon can stop after the host ended and the effect reads `completed`, but
  before DBOS saved the step result. The step then returns the interrupted outcome
  too. The daemon never runs the host twice.

### Timeout, cancel, and failure

A timeout ends the run `failed` with the reason `deadline_exceeded`. A cancel or a
client disconnect ends it `cancelled`. Both stop the process group of the host
(SIGTERM, then SIGKILL after 2 seconds) before the run row changes. Any other host
failure ends the run `failed` with the reason `exception`. The failure table is in
the [reference](reference.md#failure-timeout-and-cancel). `run_metadata.harness`
keeps the exit code, the duration, and `timed_out` for a failed run.

## Crash windows

The important states are:

| Crash point | Durable fact | Resume consequence |
| --- | --- | --- |
| Before the effect starts | No started effect | DBOS may resume ordinary unrecorded work |
| After `started`, before mutation | Effect started; current file matches pre-image | A known file effect may be reconciled as not landed |
| After mutation, before completion record | Effect started; current file matches post-image | A known file effect may be reconciled as landed; arbitrary or inconclusive effects remain refused |
| After completion record | Terminal effect record exists | DBOS replay uses the durable step result |
| A harness host runs | Effect `harness.exec` is `started` | The step never starts the host again. The run ends `failed` with `harness_interrupted`, and `resume` refuses it |

When a started effect cannot be reconciled, status preserves the harness state
and reports the product note `unknown_after_crash`. agentman does not invent a
fourth harness lifecycle state and does not silently run the tool again.

## `status`

`agentman status` composes:

- the current workspace thread;
- latest run metadata;
- requested and effective transport retry limits and physical request count;
- usage and the end reason of the latest run, when the row has them;
- event and snapshot counts for the latest run;
- message-row and byte statistics across the thread; and
- unresolved effects across every run in the thread.

This matters because a later successful turn must not hide an unresolved effect
from an earlier interrupted turn.

For the local OpenAI-compatible model path, the physical request count includes
each chat-completion HTTP attempt, including SDK retries. The count is null for
provider paths that do not expose this transport counter. Existing runs have
empty metadata and do not claim a retry count.

On the same path, `run_metadata.chat_requests` lists one record for each
attempt, in send order. A record holds the request `model`, `output_caps`, the
body size (`body_bytes`), the body SHA-256 (`body_sha256`), the URL `host` and
`path`, and the UTC time (`at`). `output_caps` holds each output-length field
that the body carries (`max_tokens`, `max_completion_tokens`,
`max_output_tokens`, `max_new_tokens`, `n_predict`) with its value as sent. A
record never holds the prompt, a header, or a URL credential. The list is null
when the run did not record requests.

## `resume`

The recovery path has a deliberately small policy boundary:

1. Verify that the run id is an agentman run.
2. Verify that the request workspace matches the workspace stored on the run.
3. Read the DBOS workflow status. If DBOS cancelled the workflow but the row
   says `running` or `cancel_requested`, a crash fell between the DBOS cancel
   and the row write. Record the row as `cancelled` with reason
   `workflow_cancelled` (a `cancel_requested` row keeps its own reason), and
   refuse. DBOS itself would restart a cancelled workflow.
4. Refuse terminal runs: `completed`, `failed`, and `cancelled`. Refuse a
   `cancel_requested` run, because a cancel is in progress.
5. Refuse a missing workspace.
6. Ask harness recovery inspection for unresolved effects.
7. Reconcile known file evidence against the current pre/post image.
8. Refuse absent, malformed, out-of-workspace, or inconclusive evidence.
9. Hand the canonical run id to `DBOS.resume_workflow_async`.

A cancel that arrives while the daemon waits for the resumed workflow returns
HTTP 409.

DBOS owns workflow resumption. Harness owns journal inspection. agentman owns
the policy that decides whether the recorded facts authorize resumption. The
workspace comparison is enforced in the daemon as well as preflighted by the
CLI, so a client cannot bypass workspace scoping by calling the socket API
directly.

## Operational cautions

- Keep the database available before starting the daemon.
- Treat the Unix socket as a security boundary. When `coder` is enabled, a
  caller that can access the socket can execute commands as the daemon user.
- Keep the daemon and DBOS version compatible with existing workflow records.
  The current dependency is DBOS 3.0.x; do not run incompatible old/new
  processes against the same application records without a migration plan.
- Back up Postgres as a unit. The product index, semantic journal, and DBOS
  state jointly explain a durable run.
- Alembic owns `agentman.*` and `step_persistence.*`; DBOS owns `dbos.*`.
  Do not manage DBOS tables with Agentman's Alembic migrations. A restore
  rehearsal must include all three schemas and confirm the product revision
  before starting the daemon.
