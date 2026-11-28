# CLI and configuration reference

## Command summary

All commands run against the workspace resolved from the current directory.
Inside a Git repository, the workspace is the resolved repository root; outside
one, it is the resolved current directory.

| Command | Purpose |
| --- | --- |
| `agentman serve` | Run the daemon in the foreground |
| `agentman serve --systemd-socket` | Run from one systemd-passed listening descriptor |
| `agentman migrate` | Apply packaged Alembic migrations |
| `agentman version` | Print package and socket-protocol versions |
| `agentman new [NAME]` | Create a thread, make it current, and switch to it |
| `agentman use NAME` | Select the most recently updated named thread |
| `agentman ls [--all]` | List threads in the current workspace |
| `agentman show [THREAD]` | Render a thread as Markdown; THREAD is a full thread id or a name; omitted means current |
| `agentman status` | Show current thread/run state and unresolved effects |
| `agentman resume RUN_ID [--yes]` | Inspect, confirm, and resume a DBOS workflow |
| `agentman cancel [RUN_ID] [--thread NAME] [--all-running]` | Cancel one or more running turns |
| `agentman config` | Print resolved values and their sources |
| `agentman send MESSAGE` | Run one turn |
| `agentman pipe [PREAMBLE]` | Read one turn from stdin |
| `agentman pipe --each [PREAMBLE]` | Run one independent turn per stdin line |

`send` and `pipe` accept `--agent NAME`, `--model MODEL`,
`--max-transport-retries N`, `--thread TEXT`, `--ephemeral`,
`--origin TEXT`, a repeatable `--label TEXT`, `--format text|jsonl|json`,
and `--json`.
`--thread` takes `new`, `current`, `ephemeral`, or a full thread id.
`--ephemeral` is shorthand for `--thread ephemeral`.
`--json` without `--format` keeps the old output exactly (one result per successful input).
`--json` with `--format text` or `--format jsonl` exits code `3`.
`--json` with `--format json` is allowed.
`--format text` prints only the final answer, as text (string as-is, typed as compact JSON).
`--format jsonl` emits one record per input, with `ok`, `result`|`error`, `run_id`, and `thread_id`.
`--format json` emits one result per successful input (one value for single turn; one array on `--each`, null for failed input).
`--format` omitted keeps the live text stream.
`--thread new` creates a fresh thread and writes the pointer only when the response names a thread.
`--ephemeral` creates a fresh thread and never writes the pointer.
`--ephemeral` with `--thread` exits code `3`.
`--max-transport-retries` sets the transport retry limit for one run. Zero
allows one initial request and no transport retry. The option applies only to
`inferference:` models. Omit it to keep the provider default.
`send` also accepts `--run-id ID`. The daemon uses the id as the run id.
`--origin` and `--label` attach run metadata (see `TurnRequest.metadata`). With
neither option, the client sends no metadata. A daemon without the
`run-metadata` capability makes the command fail with exit code `2`.

## Exact command behavior

| Command | Arguments and options | Behavior |
| --- | --- | --- |
| `serve` | `[--systemd-socket]` | Starts the daemon in the foreground. The systemd form requires exactly one passed listening descriptor. |
| `migrate` | none | Applies packaged migrations; the daemon does not migrate during request handling. |
| `version` | none | Prints the installed package version and socket-protocol version. |
| `new` | `[NAME]` | Creates a thread, writes its id to the local current-thread file, and prints its short id and name. |
| `use` | `NAME` | Selects the most recently updated thread with that name and writes its id locally. |
| `ls` | `[--all]` | Lists all threads in the resolved workspace. Without `--all`, ephemeral threads are hidden. |
| `show` | `[THREAD]` | With no argument, renders the current thread. With an argument, `THREAD` is a full thread id (32 lowercase hex digits) or a thread name. `show` reads a matching id first, and it works for ephemeral threads. An id of another workspace exits with `2` and the text `cannot show <id>: belongs to a different workspace`. A value that is not a known id resolves as a name. A short id is not accepted. |
| `status` | none | Reads the local current-thread pointer and prints status, including the `origin` and `labels` of the latest run when it has them. With no pointer it prints `no current thread` and exits successfully. |
| `resume` | `RUN_ID [--yes]` | Fetches the run, verifies its workspace, prints status, optionally confirms, and delegates resumption to DBOS. |
| `cancel` | `[RUN_ID] [--thread NAME] [--all-running]` | Requires exactly one selector. A run id selects one run. `--thread` selects running and `cancel_requested` runs in the named thread. `--all-running` selects running and `cancel_requested` runs in every workspace thread. A cancel waits while the daemon stops the shell commands of the run, up to about 4 seconds. A run whose tool process survives SIGKILL prints `not cancelled <run-id>: a tool process still runs` and counts as a finding. A selector can pick several runs. The command tries every run, even after an error, and prints each error on stderr. The exit code is `2` if any run failed with an error, else `1` if any run was already final, else `0`. |
| `config` | none | Prints resolved values and provenance, including inferference's resolved router URL when applicable. |
| `send` | `MESSAGE [--agent NAME] [--model MODEL] [--max-transport-retries N] [--run-id ID] [--thread TEXT] [--ephemeral] [--origin TEXT] [--label TEXT]... [--format text\|jsonl\|json] [--json]` | Runs one turn. If no current thread exists, `--thread` is omitted, the client creates an unnamed current thread. `--thread new` creates a fresh thread and writes the pointer only when the daemon names a thread. `--ephemeral` creates a fresh thread and does not write the pointer. `--run-id` sets the run id. The daemon refuses an id that exists. |
| `pipe` | `[PREAMBLE] [--agent NAME] [--model MODEL] [--max-transport-retries N] [--thread TEXT] [--ephemeral] [--shared-thread] [--origin TEXT] [--label TEXT]... [--format text\|jsonl\|json] [--json] [--each]` | Reads all stdin. Without `--each`, stdin is one turn; with it, each physical line is an independent ordinary run. Without `--shared-thread`, each line runs on `--thread ephemeral` by default. `--shared-thread` runs all lines in one thread (the same thread for every line). `--thread new` or `--thread ephemeral` with `--shared-thread` exits code `3`. `--shared-thread` without `--each` exits code `3`. |

For the pinned OpenAI software development kit (SDK), the omitted local-provider
default is two retries. The SDK allows at most `N + 1` physical attempts for
one logical model request. The SDK retries only eligible failures. Agent-level
output and tool retries remain separate. Each new logical request gets its own
transport retry limit. Agentman does not fall back to another provider or
model.

An explicit retry limit with another provider returns an error before the
daemon starts a run. Run records expose the requested and effective limits,
the fallback state, the logical turn count, and the physical request count.
The physical count is null when the selected provider does not expose an
instrumented transport path. `RunMetadata.chat_requests` is a list of
`ChatRequestRecord` values, one for each physical chat-completion request. It
is null in the same case, and for a daemon that predates the field. This is an
additive response field: the protocol version stays `4`, a client ignores
unknown fields, and a client reads a missing field as null.

`pipe` accepts the optional-value forms `-j`, `-jN`, `--jobs`,
`--jobs=N`, and `--jobs N`. The option may appear once and requires
`--each`. A positive value sets the client-side in-flight bound; no value
discovers inferference's `n_parallel` value. A non-inferference model must use
an explicit value.

For `pipe --each`, a trailing newline does not create an extra input, blank
physical lines are inputs, results are emitted in input order, and a failed
input is reported by its one-based input index. Text output is prefixed with
`[N]`; JSON output emits one validated JSON value per successful input.

## CLI error table

| Situation | Result |
| --- | --- |
| Unknown command, unknown option, multiple preambles, repeated `-j`, or a non-positive job count | Error on stderr, exit code `3` |
| `-j`/ `--jobs` without `--each` | Error on stderr, exit code `3` |
| `--ephemeral` with `--thread` | Error on stderr, exit code `3` |
| `--json` with `--format text` or `--format jsonl` | Error on stderr, exit code `3` |
| `--shared-thread` without `--each` | Error on stderr, exit code `3` |
| `--shared-thread` with `--thread new`, `--thread ephemeral`, or `--ephemeral` | Error on stderr, exit code `3` |
| `cancel` has no selector or more than one selector | Error on stderr, exit code `3` |
| Missing socket, invalid config/spec, schema-import failure, unavailable database/router, or daemon HTTP error | Error on stderr, exit code `2` |
| The connection to the daemon fails during a call (for example a daemon restart during a turn stream) | Error on stderr, exit code `2` |
| The daemon sends a response this client cannot read (a protocol skew) | Error on stderr that says to upgrade the client and daemon together, exit code `2` |
| Daemon health has no `cancel` capability | Error on stderr, exit code `2` |
| `pipe --each` with no `-j` and a non-inferference model | Use bound `4` (DEFAULT_EACH_JOBS); no error |
| `pipe --each` with bare `-j` (no value) and cannot discover parallelism | Error on stderr, exit code `2` |
| An explicit transport retry limit uses a non-inferference model | Error before the run starts, exit code `2` |
| `send` or `pipe` (one turn): output fails validation, daemon reports `turn_error`, or stream ends without result | Error on stderr as `error: <message>`, exit code `1` |
| `pipe --each` with one or more failed inputs | Records for all inputs on stdout, failures listed by index on stderr as `input N: message`, exit code `1` (or `2` if config failure) |
| `status` has no current thread | Prints `no current thread`, exit code `0` |
| `cancel --thread` or `cancel --all-running` finds no running run | Prints `no running run`, exit code `0` |
| `cancel RUN_ID` finds a terminal run | Prints `not cancelled <run-id>: already <status>`, exit code `1` |
| `cancel --thread` or `cancel --all-running` cannot cancel one run because of an error | Prints the error on stderr, tries the remaining runs, exit code `2` |
| `cancel --thread` or `cancel --all-running` finds a terminal run and no error | Prints `not cancelled <run-id>: already <status>` for it, exit code `1` |

## `pipe --each`

Examples:

```sh
printf '%s\n' alpha beta | agentman pipe --each
printf '%s\n' alpha beta | agentman pipe --each -j 2
printf '%s\n' alpha beta | agentman pipe --each -j
printf '%s\n' alpha beta | agentman pipe --each --json "Classify this"
printf '%s\n' alpha beta | agentman pipe --each --format jsonl "Classify this"
printf '%s\n' alpha beta | agentman pipe --each --shared-thread "Classify this"
```

Each physical stdin line is one prompt. A trailing newline does not create an
extra record. A preamble is prepended to each line. Blank lines are records
when they are present as physical lines.

By default, each line runs on its own ephemeral thread. The threads do not appear in
`agentman ls`. Use `agentman ls --all` to see ephemeral threads.
`--shared-thread` runs all lines in one thread (the same for every line, default current).

- `-j N` / `--jobs N` sets a positive client-side concurrency bound.
- `-j` / `--jobs` without a value discovers `n_parallel` for an inferference
  model.
- With no `-j` and a non-inferference model, the bound is `4`.
- Results print in input order. A failed input produces a record on stdout and an error on stderr.
- `--format text`: one successful result per input, one line each; failed inputs skipped.
- `--format jsonl`: one record per input, with `{"ok": true, "result": ...}` or `{"ok": false, "error": "..."}`, `run_id`, and `thread_id`.
- `--format json`: one array of results; successful results as values, failed as `null`.
- `--json` without `--format`: one result per successful input (old behavior).
- Errors go to stderr as `input N: message` (N counts from 1).

Fan-out creates ordinary runs. Without `--shared-thread`, each line uses an ephemeral thread.
It does not create a durable batch object and does not change daemon scheduling.

## Configuration files

The configuration filename is `agentman.yaml` in two possible directories:

```text
$XDG_CONFIG_HOME/agentman/agentman.yaml   global
~/.config/agentman/agentman.yaml          global fallback
<workspace>/.agentman/agentman.yaml       repository
```

The schema is flat. Precedence is:

```text
CLI flag → repository config → global config → built-in default
```

| Key | Allowed scope | Meaning | Default |
| --- | --- | --- | --- |
| `agent` | global and repository | Default agent spec name | `default` |
| `model` | global and repository | Default pydantic-ai model string | unset |
| `database_url` | global only | Daemon and migration database URL | unset, except `AGENTMAN_DATABASE_URL` |
| `socket` | global only | Unix socket path | `$XDG_RUNTIME_DIR/agentman.sock` or `/run/user/<uid>/agentman.sock` |
| `router_url` | global only | Optional inferference endpoint override | inferference placement resolution |
| `router_key_env` | global only | Name of the environment variable that holds the router API key | `OPENAI_API_KEY` |

The repository file may contain only `agent` and `model`. Putting a global-only
key in it is a configuration error. `agentman config` prints source provenance;
when `router_url` is unset it also displays the URL inferference resolves.

### Router API key

A router can require an API key. The daemon sends the key as
`Authorization: Bearer <key>` on every router request: the capability probe and
the chat requests. The CLI sends it when `pipe --each` discovers parallelism.

The config file never holds the key. `router_key_env` names the environment
variable that holds it. The default is `OPENAI_API_KEY`, which the chat model
client already reads. Put the variable in the environment of the daemon, for
example with a systemd `EnvironmentFile=` that has mode `0600`.

When the variable is unset or empty, agentman sends no `Authorization` header.
A router that needs no key works unchanged. agentman never logs the key and
never puts it in an error message. `agentman config` shows the variable name,
not its value.

## Agent specifications

Agent files are `.yaml` or `.yml` files in `.agentman/` or the global agentman
directory. The filename stem is the fallback agent name. Repository specs
shadow global specs with the same name.

The underlying mapping is a pydantic-ai `AgentSpec`. agentman removes these
two extensions before passing the mapping to pydantic-ai:

```yaml
name: reviewer
instructions: Review carefully.
output: models:Review
tools: coder
```

`output:` accepts either the literal `str` or a `module:Attribute` reference.
The module is resolved relative to the spec directory in the repository’s
interpreter. `tools:` currently accepts only `coder`; omitting it means no
tools.

Every agent has an output type. If `output:` is absent, the type is `str`.

## Thread and current-state files

The current thread pointer is stored locally at:

```text
$XDG_STATE_HOME/agentman/current.json
~/.local/state/agentman/current.json   fallback
```

The file maps workspace paths to thread ids. It is a convenience pointer, not
the durable thread identity; the authoritative thread and run records are in
Postgres.

The file is a JSON object with workspace paths as keys and thread ids as values:

```json
{
  "/home/user/project": "thread-id-here",
  "/home/user/another": "another-thread-id"
}
```

The `--thread new` option writes the pointer only when the response names a thread (the daemon always names it; the client writes the pointer).
The `--thread new` option on `--each` never writes the pointer; each line uses a fresh thread.
The `--ephemeral` option creates a thread and never writes the pointer.
The `--thread` option with a known id does not change the pointer.
Use `agentman new NAME` to create a named thread and write the pointer.

## Exit codes

The CLI contract is stable and should be treated as an API:

| Code | Meaning | Examples |
| ---: | --- | --- |
| `0` | Success | Turn completed and output validated |
| `1` | Finding | Output failed client validation; stream ended without a result |
| `2` | Infrastructure/configuration | Socket absent, database/router unavailable, unreadable config |
| `3` | Usage | Unknown command, malformed flag, invalid fan-out job count |

Callers should not blindly retry code `1`: the infrastructure may have worked
and the model result may simply not satisfy the requested type.

## Unix-socket HTTP API

The client uses HTTP over the configured Unix socket. The protocol version is
`4`. `agentman version` prints both the package version and protocol version;
`GET /v1/health` reports the same values. The daemon currently exposes:

| Method and path | Request | Response |
| --- | --- | --- |
| `GET /v1/health` | none | status, package version, protocol version, and capabilities |
| `POST /v1/turns` | `TurnRequest` JSON | SSE `StreamEnvelope` frames and one final `turn_result` or `turn_error` frame |
| `POST /v1/threads` | workspace and optional name | `ThreadInfo` |
| `GET /v1/threads?workspace=...&include_ephemeral=true` | query parameters | `ThreadList` |
| `POST /v1/threads/resolve` | workspace and name | `ThreadInfo` |
| `GET /v1/threads/<id>` | path id | `ThreadView` |
| `GET /v1/runs/<id>` | path id | `RunInfo` |
| `POST /v1/status` | workspace plus thread id or name | `StatusView` |
| `POST /v1/resume` | workspace and run id | `ResumeResponse` |
| `POST /v1/runs/<id>/cancel` | workspace | `CancelResponse` |

### Compatibility rule

- An additive change gets no version bump. Examples: a new optional request
  field, a new response field, a new event kind, a new non-final frame, a new
  status value, a new endpoint.
- The daemon lists each additive request feature in the `capabilities` list of
  `GET /v1/health`. A client sends a new optional request field only when the
  daemon lists its capability. `Client.capabilities()` returns the list.
- A breaking change bumps the protocol version. Examples: a removed or renamed
  field, a changed meaning, a new required field. The client rejects a daemon
  with another version.
- Clients ignore unknown response fields. The daemon rejects unknown request
  fields, and request fields of the wrong type, with `422` and an
  `ErrorResponse` body.

The daemon lists these capabilities: `cancel`, `client-run-id`, and `thread-choice`.

Protocol 4 sets this rule. Protocol 3 clients and daemons are incompatible with
protocol 4. Upgrade the client and daemon together once.

The cancel route answers `404` for an unknown run. It answers `409` for a run
in another workspace, and for a run that DBOS could not cancel. A cancel that
arrives after `run_started` and before the run row exists still finds the run.
The daemon writes the run row with status `cancel_requested`, cancels the
workflow, and stops the shell commands of the run. It sends SIGTERM to each
process group that the run started and did not finish. After a grace time of 2
seconds, it sends SIGKILL to each group that remains, and waits up to 2 more
seconds. Then it writes the status `cancelled` and the reason `cancel_requested`.
The cancel route answers after these steps, so a request can take about 4
seconds. If a group survives SIGKILL, the run stays `cancel_requested` and the
route answers `cancelled: false` with `status: "cancel_requested"`. A second
cancel tries again. A daemon restart loses the list of shell commands, so a
cancel after a restart cannot stop a command that the old daemon started.

`RunInfo` carries the run status (`running`, `cancel_requested`, `completed`,
`failed`, or `cancelled`), the usage known so far, and `error`.
`cancel_requested` is not final. It means a cancel is in progress: the daemon is
stopping the tool processes of the run. `error` is null unless the run ended
without a result or a cancel is in progress. Then it names the `reason` (`exception`,
`cancel_requested`, `client_disconnected`, or `workflow_cancelled`) and the
exception `type` and `message` when one exists.

Run metadata lets a caller say who started a run and why.
`TurnRequest.metadata` is optional. It is a JSON object. Two keys are reserved:

| Key | Type | Meaning |
| --- | --- | --- |
| `origin` | string | Who started the run, for example `user` or `devman:inbox` |
| `labels` | list of strings | Free tags, for example for a filter in a user interface |

Other keys are allowed and have any JSON value. The daemon rejects a request
with `422`, before it creates a run, when `origin` is not a string, when
`labels` is not a list of strings, or when the metadata is larger than 8 KiB
(8192 bytes) of compact JSON. Compact JSON has no space after `,` and `:`. The
limit is `MAX_METADATA_BYTES` in `protocol.py`.

The daemon stores the value in `agentman.run.caller_metadata`. It never acts on
it. `RunInfo.metadata` returns the stored object, and it is `{}` for a run
without metadata. `GET /v1/runs/<id>`, `StatusView.latest_run`, and
`ThreadView.runs` all carry it. `RunInfo.run_metadata` is a separate field. It
holds the retry facts and does not hold caller data.

This feature is additive, so the protocol version stays `4`. The daemon lists
the capability `run-metadata`. `Client.stream_turn` raises a `DaemonError` that
names the capability when the request has metadata and the daemon does not list
it. The client does not drop the metadata.

Turn history is not sent as a `messages` field. The daemon loads it by thread
id from the journal. `TurnRequest.max_transport_retries` is optional and must
be non-negative when present.

`TurnRequest.run_id` is optional. It must match `^[A-Za-z0-9._-]{1,64}$`. The
daemon uses it as the run id, which is the DBOS workflow id. A malformed id
returns `422` and starts nothing. An id that a live stream, a run row, or a DBOS
workflow already uses returns `409` and starts nothing. When the field is absent,
the daemon makes a UUID. A client sends the field only when `GET /v1/health`
lists the `client-run-id` capability. `Client.stream_turn` raises `DaemonError`
when the daemon lacks it, and it omits the field when it is not set.

The turn response carries the run id in the header `x-agentman-run-id`. SSE frames carry the protocol version, run id,
request and event ordinals, event kind, event payload, and a final-result flag. The event
ordinal is one sequence for the whole run. Clients must deduplicate replayed frames by
`(run_id, event_ordinal)`. The final frame has ordinal `-1`.

The first frame of every stream has kind `run_started`. It is a non-final frame
with request and event ordinal `0`, and its event is `{"run_id": "<id>", "thread_id": "<id>"}`.
The daemon sends it before the workflow starts, so a client can cancel by id and
see the thread id. Ordinal `0` belongs to this frame alone. The CLI and
`Client.run_turn` skip it.

### SSE delivery and failure semantics

SSE is a live presentation stream, not the durable record. The wire format is:

```text
event: <envelope.kind>
data: <JSON StreamEnvelope>

```

The daemon keeps subscriber queues only for live connections. It registers the
request's subscriber before it starts the DBOS workflow, so the workflow cannot
publish to a missing subscriber. It does not replay missed events from Postgres
into a later subscriber. The journal and stored snapshots are authoritative.

DBOS replay can cause an event to be observed more than once. The request and
event ordinal makes those duplicates removable by the client. Inside a DBOS step the ordinal
is the DBOS step id shifted left by 20 bits, plus the index of the event in the step, so a
replayed step yields the same ordinals. Outside a DBOS step, the daemon counts events for
the run, from 1. This is
different from dropped events: deduplication removes repeated delivery, but it
cannot reconstruct a frame that was emitted before subscription or after the
subscriber disappeared.

On success, the daemon drains live event frames and then emits one final
`turn_result` envelope. If the workflow raises, it emits a final `turn_error`
frame with a generic message. The CLI reports that as a finding (exit code
`1`); callers should inspect `status` and the durable run record rather than
treating a failed turn as proof that no work occurred. A cancellation also ends
with `turn_error`. Its event contains `error: "turn cancelled"`, the cancel
reason, the run id, and `live_tool_processes`. `live_tool_processes` is a list
of the process ids of shell commands that still run. The daemon sends the final
frame after it stopped the tool processes, so an empty list tells the client that
no tool process still runs. An old client ignores the key. A connected client
receives that final frame. The
daemon records the cancellation reason on the run and closes the model stream.
A disconnected client receives no more frames. The daemon cancels its workflow
and removes the subscriber and local wait tasks. A client that closes the
stream, for any reason, therefore cancels the turn. The reason is
`client_disconnected`.

The client sets no read timeout on a turn stream. A turn can send no data for a
long time, for example during a long tool call, and a read timeout would close
the stream and cancel the turn. Other calls keep the 300 second timeout. The
CLI exits with code `2` when the connection to the daemon fails during a
stream.

## Important errors

- A missing socket means the foreground daemon is not running in development.
- A repository config containing `database_url`, `socket`, `router_url`, or `router_key_env` is
  invalid by design.
- A missing `output` type module or invalid result is a client-side finding or
  configuration error, not a daemon-side import problem.
- Inferference aliases are normalized by the shared capability resolver.
  Unknown models return HTTP `422`. Router/capability failures return HTTP
  `503`. `SCHEMA` is required only when the request includes an output schema;
  the default `str` output does not require it.
- Resume refusals are HTTP `409` responses and CLI exit code `2`. They cover
  unknown runs, terminal runs, missing workspaces, unreconciled effects, and
  requests whose workspace does not match the stored run. Both CLI and daemon
  workspace mismatch messages avoid disclosing the stored path.
