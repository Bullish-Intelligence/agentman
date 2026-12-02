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
The default is `current`. For `pipe --each`, the default is `ephemeral`.
The CLI sends any other value as a thread id. The daemon answers `404` for an
unknown id, and the command exits with code `2`. A name or a short id is not an id.
`--ephemeral` is shorthand for `--thread ephemeral`.
`--ephemeral` with `--thread` exits code `3`.
`--thread new` creates a fresh thread and makes it current. The CLI writes the
pointer when the daemon returns the turn result.
`--ephemeral` creates a fresh thread that `ls` hides, and never writes the pointer.
Output options:

- No `--format`: the live text stream.
- `--json` without `--format`: the validated output only, with no stream. The
  output is one JSON value for each successful input. A failed input prints
  nothing. This is the old output, unchanged.
- `--format text`: only the final answer, then a newline. A string prints as is.
  A typed output prints as compact JSON on one line. The command prints no
  delta and no `[N]`. A failed input prints nothing on stdout.
- `--format jsonl`: one record for each input, in input order, failures included.
  A record has `index` (from `0`), `input` (the prompt text without the
  preamble), `ok`, `result` or `error`, `run_id`, and `thread_id`. A single turn
  has index `0`. `run_id` and `thread_id` are `null` when the stream did not
  name them. A failed turn keeps the ids that the stream named.
- `--format json`: for one turn, the validated output as one JSON value. With
  `--each`, one JSON array in input order. A failed input is `null`. Empty
  input gives `[]`.
- `--json` with `--format json` is allowed. `--json` with `--format text` or
  `--format jsonl` exits code `3`. An unknown `--format` value exits code `3`.
- In every format, errors go to stderr and exit codes keep their meaning. Stdout
  holds only the data of the format.

`--max-transport-retries` sets the transport retry limit for one run. Zero
allows one initial request and no transport retry. The option applies only to
`inferference:` models. Omit it to keep the provider default.
`send` and `pipe` also accept `--harness-mode read-only|write`,
`--harness-timeout SECONDS`, `--harness-cwd PATH`, `--harness-confine`, and a repeatable
`--harness-tool NAME`. They apply only to a `harness:<host>` model. With any
other model, the command exits with code `3`. See
[Harness backends](#harness-backends).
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
| `ls` | `[--all]` | Lists the threads of the resolved workspace. Without `--all`, ephemeral threads are hidden. With `--all`, the CLI sends `include_ephemeral=true`. |
| `show` | `[THREAD]` | With no argument, renders the current thread. With an argument, `THREAD` is a full thread id (32 lowercase hex digits) or a thread name. `show` reads a matching id first, and it works for ephemeral threads. An id of another workspace exits with `2` and the text `cannot show <id>: belongs to a different workspace`. A value that is not a known id resolves as a name. A short id is not accepted. |
| `status` | none | Reads the local current-thread pointer and prints status, including the `origin` and `labels` of the latest run when it has them. With no pointer it prints `no current thread` and exits successfully. |
| `resume` | `RUN_ID [--yes]` | Fetches the run, verifies its workspace, prints status, optionally confirms, and delegates resumption to DBOS. |
| `cancel` | `[RUN_ID] [--thread NAME] [--all-running]` | Requires exactly one selector. A run id selects one run. `--thread` selects running and `cancel_requested` runs in the named thread. `--all-running` selects running and `cancel_requested` runs in every thread of the workspace, ephemeral threads included (it sends `include_ephemeral=true`). A cancel waits while the daemon stops the shell commands of the run, up to about 4 seconds. A run whose tool process survives SIGKILL prints `not cancelled <run-id>: a tool process still runs` and counts as a finding. A selector can pick several runs. The command tries every run, even after an error, and prints each error on stderr. The exit code is `2` if any run failed with an error, else `1` if any run was already final, else `0`. |
| `config` | none | Prints resolved values and provenance, including inferference's resolved router URL when applicable. |
| `send` | `MESSAGE [--agent NAME] [--model MODEL] [--max-transport-retries N] [--run-id ID] [--thread TEXT] [--ephemeral] [--origin TEXT] [--label TEXT]... [--harness-mode MODE] [--harness-timeout N] [--harness-cwd PATH] [--harness-tool NAME]... [--harness-confine] [--format text\|jsonl\|json] [--json]` | Runs one turn. The default thread choice is `current`. If the workspace has no current thread, the client creates an unnamed thread and writes the pointer. `--thread new` creates a fresh thread and writes the pointer when the daemon returns the turn result. `--ephemeral` creates a fresh thread and does not write the pointer. `--thread ID` runs in that thread and does not change the pointer. `--run-id` sets the run id. The daemon refuses an id that exists. |
| `pipe` | `[PREAMBLE] [--agent NAME] [--model MODEL] [--max-transport-retries N] [--thread TEXT] [--ephemeral] [--shared-thread] [--origin TEXT] [--label TEXT]... [--harness-mode MODE] [--harness-timeout N] [--harness-cwd PATH] [--harness-tool NAME]... [--harness-confine] [--format text\|jsonl\|json] [--json] [--each]` | Reads all stdin. Without `--each`, stdin is one turn; with it, each physical line is an independent ordinary run. Without `--shared-thread`, each line runs on its own ephemeral thread by default. `--thread new` gives each line its own normal thread and writes no pointer. `--thread current` or `--thread ID` runs all lines in that one thread. `--shared-thread` runs all lines in one thread: the current thread, or the one that `--thread current` or `--thread ID` names. `--thread new`, `--thread ephemeral`, or `--ephemeral` with `--shared-thread` exits code `3`. `--shared-thread` without `--each` exits code `3`. Without `--each`, `pipe` uses the thread choice of `send`. |

For the pinned OpenAI software development kit (SDK), the omitted local-provider
default is two retries. The SDK allows at most `N + 1` physical attempts for
one logical model request. The SDK retries only eligible failures. Agent-level
output and tool retries remain separate. Each new logical request gets its own
transport retry limit. Agentman does not fall back to another provider or
model.

An explicit retry limit with a hosted model or a harness model returns an
error before the daemon starts a run. Run records expose the requested and effective limits,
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
discovers inferference's `n_parallel` value. With no `-j`, an inferference
model uses the same discovery, and any other model uses the bound `4`. A bare
`-j` with another model exits with code `2`: pass `-j N`.

For `pipe --each`, a trailing newline does not create an extra input, blank
physical lines are inputs, results are emitted in input order, and a failed
input is reported by its one-based input index. Without `--format` and `--json`,
the output of an input is `[N]` on one line, then the answer. With `--json`
alone, the output is one validated JSON value per successful input. The
`--format` values are in the option list above.

## CLI error table

| Situation | Result |
| --- | --- |
| Unknown command, unknown option, multiple preambles, repeated `-j`, or a non-positive job count | Error on stderr, exit code `3` |
| `-j`/ `--jobs` without `--each` | Error on stderr, exit code `3` |
| `--ephemeral` with `--thread` | Error on stderr, exit code `3` |
| `--json` with `--format text` or `--format jsonl` | Error on stderr, exit code `3` |
| `--format` with a value other than `text`, `jsonl`, or `json` | Error on stderr, exit code `3` |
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
| A `--harness-*` option with a model that does not start with `harness:` | Error on stderr, exit code `3` |
| `--harness-mode` with a value other than `read-only` or `write`, or `--harness-timeout` below `1` | Error on stderr, exit code `3` |
| The daemon answers `422` for a model string or a harness option (see [Daemon refusals](#daemon-refusals-before-a-run)) | Error on stderr, exit code `2`. The daemon creates no run and no thread |
| The daemon lacks the `harness-backends` capability and the request has `harness` options | Error on stderr, exit code `2` |
| `send` or `pipe` (one turn): output fails validation, daemon reports `turn_error`, or stream ends without result | Error on stderr as `error: <message>`, exit code `1`. With `--format jsonl`, stdout also holds the `ok: false` record |
| `pipe --each` with one or more failed inputs | Failures listed by index on stderr as `input N: message`. Stdout shows a failed input as an `ok: false` record (`jsonl`), `null` (`json`), or not at all (`text`, `--json`, no format). Exit code `1`, or `2` if any failure is an infrastructure or configuration failure |
| `send --thread ID` or `--thread NAME` names no thread | The daemon answers `404`. Error on stderr, exit code `2` |
| `show THREAD` names a thread of another workspace | Error `cannot show <id>: belongs to a different workspace` on stderr, exit code `2` |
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
`--thread new` gives each line its own normal thread. The CLI writes no pointer.
`--shared-thread` runs all lines in one thread: the current thread, or the one
that `--thread current` or `--thread ID` names. `--thread current` and
`--thread ID` also share one thread without `--shared-thread`.

- `-j N` / `--jobs N` sets a positive client-side concurrency bound.
- `-j` / `--jobs` without a value discovers `n_parallel` for an inferference
  model. With another model, it exits with code `2`.
- With no `-j`, an inferference model uses the discovered `n_parallel`. Any other
  model uses the bound `4`.
- Results print in input order. A failed input produces an error on stderr.
- No `--format`: `[N]` on one line, then the answer, for each successful input.
- `--json` without `--format`: one validated JSON value per successful input.
- `--format text`: one answer per successful input, each followed by a newline. Failed inputs print nothing.
- `--format jsonl`: one record per input, failures included. See the record fields above.
- `--format json`: one JSON array in input order. A failed input is `null`.
  Empty input gives `[]`.
- Errors go to stderr as `input N: message` (N counts from 1).
- Empty input runs no turn. It prints `[]` with `--format json`, and nothing
  otherwise. The exit code is `0`.

Fan-out creates ordinary runs. Without `--shared-thread`, each line uses an ephemeral thread.
It does not create a durable batch object and does not change daemon scheduling.

## Model strings

`--model` and the `model` config key take one model string. The daemon
accepts these prefixes and no others:

| Prefix | Executor | Key or login |
| --- | --- | --- |
| `inferference:<name>` | The local router, through pydantic-ai | `router_key_env` (optional) |
| `anthropic:<model>` | Anthropic, through pydantic-ai | `ANTHROPIC_API_KEY` |
| `openai:<model>` | The OpenAI Responses API, through pydantic-ai | `OPENAI_API_KEY` |
| `google-gla:<model>` | The Google Gemini API, through pydantic-ai | `GOOGLE_API_KEY`, or the legacy `GEMINI_API_KEY` |
| `harness:<host>[:<model>]` | A host program: `claude`, `codex`, or `pi` | The login of the host |

An unknown prefix is a refusal. Before this change, the daemon passed any other
string to pydantic-ai. It now answers `422`.

### Hosted models

A hosted model runs through pydantic-ai as a normal turn. It gets the run row,
the journal, usage, typed output, and cancel, like a local model. These rules
are specific to hosted models:

- The daemon reads each key from its own process environment. A spec, a request,
  a config file, a record, a log line, and an error text never hold a key.
- An empty variable counts as missing.
- Set the variable in the environment of the daemon. For a systemd service, use
  an `EnvironmentFile=` with mode `0600`. Restart the daemon after a change.
- For `google-gla:`, the daemon reads `GOOGLE_API_KEY` first, then
  `GEMINI_API_KEY`. pydantic-ai 2 has no `google-gla` provider, so the daemon
  passes `google:<model>` to it. The run row keeps the string you sent.
- `openai:` uses the OpenAI Responses API. The `inferference:` path still uses
  chat completions.
- `openai:` and the router key must not share a variable. The default of
  `router_key_env` is `OPENAI_API_KEY`. The daemon refuses `openai:` while
  `router_key_env` is `OPENAI_API_KEY`, whether or not a router is in use. Set
  `router_key_env: INFERFERENCE_API_KEY` (or another name) in the global config,
  and put the router key in that variable.
- Typed output uses the default structured output mode of the provider. The
  daemon builds the output type from the JSON Schema, as for every model.
- `--max-transport-retries` is refused for a hosted model.
- `physical_model_request_count`, `chat_requests`, and
  `effective_max_transport_retries` are `null` for a hosted model. Only the
  `inferference:` path counts transport requests.
- Pin: `anthropic<2`. See [Development](development.md#dependency-changes).
- The automated tests use a fake provider server. They need no network and no key.

### Daemon refusals before a run

The daemon answers `422` with an `ErrorResponse` body before it creates a run
or a thread. The CLI exits with code `2`. Each text below is exact, with the
placeholders filled.

| Cause | Text |
| --- | --- |
| Unknown prefix | ``unknown model '<model>'; the model must start with one of: anthropic:, openai:, google-gla:, inferference:, harness:`` |
| No key in the daemon environment | ``cannot run '<model>': the daemon environment has no `<VARIABLE>`; set it and restart the daemon`` |
| `openai:` while `router_key_env` is `OPENAI_API_KEY` | ``cannot run '<model>': the setting `router_key_env` is `OPENAI_API_KEY`, so the router and OpenAI would share one key variable; set `router_key_env` to another name, for example `INFERFERENCE_API_KEY` `` |
| `max_transport_retries` with a hosted model | ``provider for '<model>' cannot enforce `max_transport_retries`; the setting is supported for inferference models`` |

The `max_transport_retries` check runs before the key check. For a harness
model, the harness refusals below apply instead.

## Harness backends

A harness backend runs one turn on a host program: Claude Code (`claude -p`),
Codex (`codex exec`), or Pi (`pi -p`). The model string selects it:
`harness:claude`, `harness:codex`, or `harness:pi`. [ADR 0003](adr/0003-harness-turn-executor.md)
holds the decision. The turn is synchronous. The caller waits on the stream, and
the run id is the only id. Detached jobs, approval waits, spend limits, isolated
worktrees, resume of a host session, and a stored host event stream are not part
of it. They stay in [ADR 0002](adr/0002-external-coding-agent-jobs.md).

An optional host model follows the host name: `harness:claude:<model>`. The
daemon passes it to the host `--model` flag. Without it, Claude and Codex use
their own host default. `harness:pi` uses `deepseek/deepseek-flash`: the daemon
passes `--model deepseek/deepseek-flash`, and the run record shows it.
`harness:pi:<model>` replaces that default. The host model cannot be empty, start
with `-`, or hold a NUL character.

```sh
agentman send --model harness:claude --harness-cwd src "Explain this module."
agentman send --model harness:codex:<model> --harness-timeout 300 "List the TODO comments."
```

### Request options

`TurnRequest.harness` is an optional `HarnessOptions` object. Without it, every
field has its default. The daemon refuses a `harness` object on a model that is
not a harness model.

| Field | Type | Default | Meaning |
| --- | --- | --- | --- |
| `cwd` | string or `null` | the request workspace | The host working folder. It must be a folder inside the workspace. The daemon resolves symbolic links first |
| `timeout_seconds` | integer, at least `1` | `900` | The time the host gets. The daemon cuts a value above `3600` to `3600` |
| `mode` | `read-only` or `write` | `read-only` | The access mode. `write` needs the global key `harness_allow_write` |
| `allowed_tools` | list of strings or `null` | `null` | Claude `--allowedTools`. Pi `--tools`. Codex has no tool flag |
| `extra_args` | list of strings, at most 16 | `[]` | Argv words that the daemon adds after the flags it sets |
| `confine` | boolean | `false` | Run the host inside `bwrap`. See [Confinement](#confinement). The CLI flag is `--harness-confine` |

`allowed_tools` names cannot be empty, start with `-`, or hold a comma or a NUL
character. An empty list is refused. `extra_args` words cannot hold a NUL
character. The daemon refuses a word that starts with `-` and repeats a flag that
it sets for the host (the part before `=` counts). The list is `own_flags` in
`src/agentman/harness/hosts.py`. The CLI has no option for `extra_args`. Use the
client.

The CLI options map to these fields: `--harness-mode` to `mode`,
`--harness-timeout` to `timeout_seconds`, `--harness-cwd` to `cwd`, and the
repeatable `--harness-tool` to `allowed_tools`. The CLI resolves `--harness-cwd`
against its own current folder and sends an absolute path. `pipe --each` sends the
same options with every line. With no `-j`, it uses the bound `4`. A bare `-j`
with a harness model exits with code `2`: pass `-j N`.

### Confinement

`confine: true` runs the host inside `bwrap` (bubblewrap). Pi has no check on the
paths that its tools read, so a prompt rule is the only other limit. Confinement
is a hard limit. Only Pi supports it today. The daemon refuses `confine` for
Claude and Codex.

The sandbox holds only these parts:

- The Nix store (`/nix/store` only, not the rest of `/nix`) and the system folders
  that the host needs to run (`/bin`, `/usr`, `/lib`, `/lib64`, `/etc/static/ssl`, the certificate
  folders, `resolv.conf`, `hosts`, and `nsswitch.conf`), read-only. A path that
  does not exist is skipped. `/run`, `/nix/var`, and the home folder are absent.
- The host program, by its real path, when it is not in one of those folders.
- A new, empty home folder and `/tmp`. Nothing from the real home folder reaches
  the host.
- `cwd`, at its real path. It is read-write when `mode` is `write`, and
  read-only otherwise.
- The prompt file of the turn, read-only.
- A minimal Pi config folder for the run, read-write. The daemon sets
  `PI_CODING_AGENT_DIR` to it and removes it after the run. It holds a
  `models.json` with one provider: the part of the host model before the `/`
  (`deepseek` for the default model). The other providers of the real
  `models.json` stay out. A provider that the file does not list is a built-in
  one, and then the folder is empty.
- The network, because the host calls a model API.

**The key.** The sandbox has no `cat` and no key file. Pi reads its key from
`models.json`, often as a command such as
`!cat /run/secrets/deepseek-api-key 2>/dev/null || cat ~/.config/pi/deepseek-api-key`.
The daemon runs that command outside the sandbox, before the turn. It runs it
with `/bin/sh -c`, with no input, and it waits up to 10 seconds, as Pi does. It trims the
output. The copy of the provider entry in the run folder then names an
environment variable instead of the command, as `${DEEPSEEK_API_KEY}` for
`deepseek` (the provider name in upper case, then `_API_KEY`). This is the Pi 1.x
form: Pi 1.x reads a bare name as a literal. A `!command` header value
gets the variable `AGENTMAN_<PROVIDER>_HEADER_<NAME>` in the same way. The
daemon sets these variables for the host only. If a command fails, prints no key,
or does not end, the turn fails before the host starts. The error names the
provider and the command, never its output. An `apiKey` that is not a `!command`
(a literal, or a variable name) stays as it is.

**Limits.** Confinement limits the filesystem only. The key and the network stay
reachable inside the sandbox: the host has the key in its environment, and it
can open any network connection that the daemon user can open. The design
assumes that the caller writes the prompts. A prompt injection from scraped text
can still send the key out. Do not rely on `confine` against a hostile prompt.

A confined Pi turn also gets `DEEPSEEK_API_KEY` from the daemon environment, when
the daemon has it and the provider entry has no key command. An unconfined Pi
turn does not get it. The daemon scrubs the key values from the host text that
it stores, and it never prints them. The argv in the run record shows the sandbox
mounts with placeholders for the per-run files. It holds no key file and no key
value.

The daemon starts the sandbox with the `bwrap` that it finds on its `PATH`, or
at the absolute path in the global key `bwrap_bin`. A turn with `confine: true`
and no `bwrap` is refused with `422`. The daemon never runs the host unconfined.
A key `bwrap_bin` that names a file that is not executable counts as no `bwrap`.
The daemon lists the `harness-confine` capability when it lists
`harness-backends` and found `bwrap`. The client sends `confine` only when it is
`true`, and raises `DaemonError` with status `409` before the request when the
daemon lacks the capability. An older daemon rejects the field with `422`.

The daemon starts `bwrap` with `--new-session`, so the host has no controlling
terminal. When the daemon starts, it removes the per-run files (`*.agent`,
`*.prompt`, `*.schema.json`) that a stopped daemon left in its harness state
folder.

The sandbox needs unprivileged user namespaces on the daemon machine. When the
kernel refuses them, the host fails to start and the run fails with the
`bwrap` message. The system unit of the daemon must not set
`RestrictNamespaces=yes`.

### What the daemon starts

The daemon starts the host with an argv list and no shell. It sets the process
working folder to `cwd`, and the process leads its own session. The program name
comes from a fixed table. A request cannot name a program. The daemon finds the
program on its `PATH`, or at the absolute path in `harness_bin.<name>`.

The prompt stays off argv. The daemon renders one text: the `instructions` of the
agent spec, a line `---`, and the prompt. A harness turn uses only the
`instructions` field of the spec, as a string or a list of strings. It ignores
`tools` and every other field. Claude and Codex read the text from stdin. Pi
reads it from a per-run file that the argv names with `@`. For a typed agent, the
daemon appends the JSON Schema to the Pi text, because Pi has no schema flag.

`<uuid>` is a UUID that the daemon derives from the run id, so a replay of the
run gets the same one. Brackets mark optional parts.

| Host | Mode | Argv |
| --- | --- | --- |
| Claude | `read-only` | `claude -p --output-format json --session-id <uuid> --restricted --permission-mode dontAsk --permission-prompts none [--model M] [--allowedTools T] [--json-schema S] [extra_args]`; the prompt is on stdin |
| Claude | `write` | `claude -p --output-format json --session-id <uuid> --permission-mode acceptEdits --permission-prompts none [--model M] [--allowedTools T] [--json-schema S] [extra_args]`; the prompt is on stdin |
| Codex | `read-only` | `codex exec --json --skip-git-repo-check -C <cwd> -s read-only [-m M] [--output-schema F] [extra_args] -`; the prompt is on stdin |
| Codex | `write` | `codex exec --json --skip-git-repo-check -C <cwd> -s workspace-write [-m M] [--output-schema F] [extra_args] -`; the prompt is on stdin |
| Pi | `read-only` | `pi -p --mode json --session-id <uuid> --tools <T> --model M [extra_args] @<prompt-file>`; `T` is `read,grep,find,ls` unless `allowed_tools` is set. `M` is `deepseek/deepseek-flash` unless the model string names one |
| Pi | `write` | `pi -p --mode json --session-id <uuid> [--tools T] --model M [extra_args] @<prompt-file>`; `M` is as in `read-only` |

- The daemon joins `allowed_tools` with commas.
- Pi in `read-only` mode accepts only `read`, `grep`, `find`, and `ls` in
  `allowed_tools`.
- Claude `read-only` uses `--restricted`, which removes the tools that run code.
  With `dontAsk`, it denies each edit. Claude `write` uses `acceptEdits`, so file
  edits pass, and other commands need `allowed_tools`. `--permission-prompts none`
  makes each unresolved request a denial, because no person answers it.
- No host runs with `--no-session-persistence`, `--ephemeral`, or `--no-session`.
  The host keeps its own record of the session.
- A `write` turn can change files with the rights of the daemon user. The caller
  owns the isolation of the work tree. Agentman creates no worktree.

The daemon writes two kinds of per-run file, in `$XDG_STATE_HOME/agentman/harness/`
(`~/.local/state/agentman/harness/` when the variable is unset): the Pi prompt file
and the Codex schema file. The folder has mode `0700` and the files have mode
`0600`. The daemon removes each file when the host ends.

### Child environment and host logins

The host process gets only these variables from the daemon environment:

- `PATH`, `LANG`, every `XDG_*` variable, and every `LC_*` variable;
- `HOME`, set to the real home folder of the daemon user;
- the key variable of the host: `ANTHROPIC_API_KEY` for Claude and
  `CODEX_API_KEY` for Codex. Pi gets no key variable, because its provider
  variables can hold the router key. Pi uses its login; and
- the config variables of the host: `CLAUDE_CONFIG_DIR` for Claude, `CODEX_HOME`
  for Codex, and `PI_CODING_AGENT_DIR` and `PI_CODING_AGENT_SESSION_DIR` for Pi.

The child never gets the router key (the variable that `router_key_env` names) or
the database URL. It never gets the key variable of another host.

The host logins live in the real `HOME`. The daemon must therefore run as the
user that logged in to the hosts. A user service works. A service user with its
own empty `HOME` does not.

The daemon replaces each key value of the host key variables and of the router
key with `[redacted]` in the host text that it stores. It leaves out a value of
fewer than 8 characters.

### Output and record

The daemon reads the output of the host and records one turn.

| Host | Final message | Session id | Usage |
| --- | --- | --- | --- |
| Claude | `result` of the one JSON object. `structured_output` is the typed output when present | The `<uuid>` the daemon passed | `usage` of the object (input, output, cache read, cache creation tokens). `total_cost_usd` is the reported cost |
| Codex | The last `item.completed` event with item type `agent_message` | `thread_id` of the `thread.started` event | `usage` of the `turn.completed` event. Codex reports no cost |
| Pi | The last assistant `message_end` event, else the assistant messages of `agent_end` | The `<uuid>` the daemon passed | The sum of the `usage` of each assistant `message_end` event, and the sum of its `cost.total` |

The parsers ignore unknown fields and unknown lines. A field that the host does
not print stays empty. The daemon never guesses a count.

- `messages_json` holds one synthetic request and response pair. The request holds
  the rendered text that the host read. The response holds the final message,
  `provider_name` `harness:<host>`, the host model when you set one, and the
  session id as the provider response id. `show` renders it with no new code.
- `usage` holds the reported tokens, with `requests: 1`. It is `null` when the
  host reports none.
- `output_json` holds the final text. For a typed agent, it holds the parsed
  value: `structured_output` for Claude when present, else the final message
  parsed as JSON. The daemon does not strip code fences or repair JSON. A final
  message that is not JSON ends the run `failed`, and the error keeps the start
  of the text. The client validates the value, as for every model.
- `run_metadata.harness` is a `HarnessRecord`. Its fields are `backend` (the host
  name), `host_version`, `argv`, `cwd`, `mode`, `exit_code`, `duration_ms`,
  `native_session_id`, `atuin_thread_id`, `timed_out`, and `reported_cost_usd`.
  `argv` omits the prompt. A temporary file shows as `<prompt-file>` or
  `<schema-file>`. For a harness turn, `provider_fallback` is `false`, and
  `physical_model_request_count` and `chat_requests` are `null`.
- The daemon sends the final message as one text delta frame, after the host ends
  with success. A failed run sends no text frame.
- A harness turn starts a new host session each time. It does not read the thread
  history. A later turn that is not a harness turn sees the synthetic messages.
  This holds when the latest run of the thread is a harness turn that stored them.

### Failure, timeout, and cancel

A host failure is a run failure, not a crash. The error text is at most 4000
characters. The daemon keeps the end of the host text, and for a non-JSON final
message it keeps the start.

| Event | Run status | `error.reason` | Message starts with |
| --- | --- | --- | --- |
| The host runs longer than `timeout_seconds` | `failed` | `deadline_exceeded` | ``the host ran longer than N s and the daemon stopped it`` |
| The host prints more than 8 MiB on stdout | `failed` | `exception` | ``the host printed more than 8388608 bytes`` |
| The host exits with a code other than `0` | `failed` | `exception` | ``the host exited with code N`` and the end of stderr |
| The host exits with `0` and reports an error in its output | `failed` | `exception` | ``the host reported an error`` |
| The host prints no final message | `failed` | `exception` | ``the host printed no final message`` |
| A typed final message is not JSON | `failed` | `exception` | ``the final message is not JSON`` |
| The program cannot start | `failed` | `exception` | ``the daemon could not start the host`` |
| The daemon stops while the host runs | `failed` | `harness_interrupted` | ``the daemon stopped while the host ran, so the daemon did not start the host again`` |
| A cancel | `cancelled` | `cancel_requested` | |
| A client disconnect | `cancelled` | `client_disconnected` | |

A timeout, an output over the cap, a cancel, and a disconnect stop the whole
process group of the host: SIGTERM, then SIGKILL after 2 seconds, then a wait of
up to 2 seconds. A group that still has members after the host exits stops the
same way. A child that ignores SIGTERM therefore dies too. `agentman cancel`
works as for a shell command. A group that survives SIGKILL keeps the run
`cancel_requested`, and the final frame lists it in `live_tool_processes`.

The daemon records the effect `harness.exec` for each run. It is `started` before
the host starts, and `completed` or `failed` after it ends. A daemon restart
while the host runs leaves the effect `started`. DBOS recovers the workflow. The
step finds the effect and returns the interrupted outcome. It never starts the
host a second time, because the host can have changed files. `status` lists the
effect as unresolved. `resume` refuses the run. See
[Persistence and recovery](persistence-and-recovery.md#harness-turns).

### Atuin link

Atuin keeps its own thread id. The Atuin thread record holds the native session id
of the host. After the host ends, the daemon makes one best-effort lookup:
`atuin threads show <native-session-id> --style json`, with an argv list, no
shell, and a 5 second limit. It finds `atuin` on the `PATH` of the daemon. It
stores `session.atuin_id` as `atuin_thread_id` only when `session.session_id`
equals the native session id. The lookup runs for a failed run too, when a native
session id exists. A missing `atuin` program, a failed lookup, or no thread leaves
the field empty. It never fails the run.

### Discovery

The daemon finds each host when it answers a health request. `GET /v1/health`
carries the additive field `harness_backends`: one row for each of `claude`,
`codex`, and `pi`, with the keys `name`, `version`, and `available`. The version
is the first version token of `<program> --version`. A missing host has
`available: false` and a `null` version. The daemon lists the `harness-backends`
capability only when at least one host is available. A key `harness_bin.<name>`
that names a file that is not executable makes that host unavailable. The daemon
does not fall back to the `PATH`.

### Workspace refusal

The daemon answers `422` with `workspace does not exist: <path>` when the request
workspace is not an existing folder. It creates no run and no thread, and it does
not create the folder.

### Harness refusals

The daemon answers `422` before it creates a run or a thread. The CLI exits with
code `2`.

| Cause | Text |
| --- | --- |
| `harness` options with a model that is not a harness model | ``` `harness` options need a `harness:<host>` model, not '<model>' ``` |
| Unknown host | ``unknown harness host '<name>'; known hosts: claude, codex, pi`` |
| Invalid host model | ``the host model in '<model>' is not valid`` |
| `max_transport_retries` set | ``a harness model cannot enforce `max_transport_retries`; send the turn without it`` |
| Host not found | ``the harness host '<name>' is not available: no executable found; install it on the daemon PATH or set `harness_bin.<name>` in the global config`` |
| `mode: write` while `harness_allow_write` is off | ``` `mode: write` is off; set `harness_allow_write: true` in the global config to allow it ``` |
| `allowed_tools` for Codex | ``the host 'codex' has no tool list flag, so `allowed_tools` is not allowed`` |
| Empty `allowed_tools` | ``` `allowed_tools` is empty; name at least one tool or omit it ``` |
| Invalid tool name | ``the tool name '<tool>' is not valid`` |
| Pi `read-only` with a tool outside `read`, `grep`, `find`, `ls` | ``Pi in read-only mode allows only read, grep, find, ls; refused: <tools>`` |
| `extra_args` repeats a flag of the daemon | ``` `extra_args` repeats the flag '<flag>', which the daemon sets for <host> ``` |
| NUL character in an `extra_args` word | ``an `extra_args` word holds a NUL character`` |
| NUL character in `cwd` | ``` `cwd` holds a NUL character ``` |
| `confine` with no `bwrap` | ``` `confine` needs bwrap, and the daemon found none; install bubblewrap on the daemon PATH or set `bwrap_bin` in the global config ``` |
| `confine` for Claude or Codex | ``` `confine` is not supported for the host '<name>'; use a host that supports it: pi ``` |
| `cwd` outside the workspace | ``` `cwd` is outside the request workspace ``` |
| `cwd` is not a folder | ``` `cwd` is not a folder ``` |

More than 16 `extra_args` words, or a `timeout_seconds` below `1`, fail request
validation and also answer `422`.

A client that sends `harness` checks the capability first. When the daemon does
not list `harness-backends`, `Client.stream_turn` raises `DaemonError` with status
`409`. The text starts with ``the daemon does not list the 'harness-backends'
capability``. The CLI exits with code `2`.

### What is not live-verified

The argv, the output shapes, and the flags come from the installed help texts
(Claude Code 2.1.291, Codex 0.160.1, Pi 1.0.4) and from the vendor documentation.
A live check on 2026-11-28 verified these facts: the Claude JSON shape,
`--json-schema`, the stdin prompt, `--restricted` with `dontAsk`, the Pi `@file`
argument with `-p`, the Pi JSON shape, the schema in the Pi prompt, the Codex
JSONL events and session id, the Codex typed success path (strict
`--output-schema`, result, and usage), and the Atuin lookup by native id. The
Atuin link is verified inside a daemon run that keeps the real
`XDG_RUNTIME_DIR`.

These facts are not verified live:

- the host exit codes for a failure, other than Codex exit 1; and
- the denial of an edit in read-only mode.

The daemon makes the schema strict for Codex only, because the OpenAI strict
mode needs `additionalProperties: false` and all keys in `required` on every
object. A model with optional fields is all-required for Codex. The client still
validates the value against the real type.

A host that changes a flag or a shape can break a turn. The host version is in
`run_metadata.harness.host_version`. A fix needs a code change, or a flag in
`extra_args`.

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
| `model` | global and repository | Default model string (see [Model strings](#model-strings)) | unset |
| `database_url` | global only | Daemon and migration database URL | unset, except `AGENTMAN_DATABASE_URL` |
| `socket` | global only | Unix socket path | `$XDG_RUNTIME_DIR/agentman.sock` or `/run/user/<uid>/agentman.sock` |
| `router_url` | global only | Optional inferference endpoint override | inferference placement resolution |
| `router_key_env` | global only | Name of the environment variable that holds the router API key | `OPENAI_API_KEY` |
| `harness_allow_write` | global only | `true` lets a harness turn run in `write` mode. YAML `true` and `false` are allowed | `false` |
| `bwrap_bin` | global only | Absolute path of `bwrap`, for `confine`. Without it, the daemon searches its `PATH`. A relative path is a configuration error | unset |
| `harness_bin.claude`, `harness_bin.codex`, `harness_bin.pi` | global only | Absolute path of the host program. Without it, the daemon searches its `PATH`. A relative path is a configuration error | unset |

The repository file may contain only `agent` and `model`. Putting a global-only
key in it is a configuration error. Each `harness_bin.<host>` key is one flat
key name, with a dot. `agentman config` prints source provenance;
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

To use an `openai:` model, set `router_key_env` to another name, for example
`INFERFERENCE_API_KEY`. The daemon refuses `openai:` while the name is
`OPENAI_API_KEY`. A harness host never gets this variable.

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

The `--thread new` option writes the pointer when the daemon returns the turn result.
The `--thread new` option on `--each` never writes the pointer. Each line uses its own thread.
The `--ephemeral` option and the `--thread ephemeral` option never write the pointer.
The `--thread` option with a thread id does not change the pointer.
With `--thread current` and no pointer, the client creates an unnamed thread and writes the pointer.
The pointer code is in `agentman.discovery` (`read_current_thread`, `write_current_thread`).
`Client.set_current(workspace, thread_id)` writes it. `Client.thread_fields(workspace, choice)`
turns a thread choice into the `thread_id` or `thread` field of a `TurnRequest`.
Use `agentman new NAME` to create a named thread and write the pointer.

## Exit codes

The CLI contract is stable and should be treated as an API:

| Code | Meaning | Examples |
| ---: | --- | --- |
| `0` | Success | Turn completed and output validated |
| `1` | Finding | Output failed client validation; stream ended without a result |
| `2` | Infrastructure/configuration | Socket absent, database/router unavailable, unreadable config |
| `3` | Usage | Unknown command, malformed flag, invalid fan-out job count, `--ephemeral` with `--thread`, `--shared-thread` without `--each`, a bad `--format` value or `--json` combination |

Callers should not blindly retry code `1`: the infrastructure may have worked
and the model result may simply not satisfy the requested type.

## Unix-socket HTTP API

The client uses HTTP over the configured Unix socket. The protocol version is
`4`. `agentman version` prints both the package version and protocol version;
`GET /v1/health` reports the same values. The daemon currently exposes:

| Method and path | Request | Response |
| --- | --- | --- |
| `GET /v1/health` | none | status, package version, protocol version, capabilities, and `harness_backends` |
| `POST /v1/turns` | `TurnRequest` JSON | SSE `StreamEnvelope` frames and one final `turn_result` or `turn_error` frame |
| `POST /v1/threads` | workspace, optional name, and optional `ephemeral` (default `false`) | `ThreadInfo` |
| `GET /v1/threads?workspace=...&include_ephemeral=true` | query parameters; `include_ephemeral=true` adds ephemeral threads, and any other value hides them | `ThreadList` |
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

The daemon lists these capabilities: `cancel`, `client-run-id`, `run-metadata`, and `thread-choice`.
It also lists `harness-backends` when it found at least one harness host program,
and `harness-confine` when it also found `bwrap`.
The health response also carries `harness_backends`, a list of
`{"name", "version", "available"}` rows, one for each host. Both are additive, so
the protocol version stays `4`.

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

`TurnRequest.harness` is optional. It holds a `HarnessOptions` object: `cwd`,
`timeout_seconds`, `mode`, `allowed_tools`, `extra_args`, and `confine`. The daemon answers
`422` when the model is not a harness model, or when an option is refused. See
[Harness backends](#harness-backends). A client sends the field only when the
daemon lists the `harness-backends` capability. `Client.stream_turn` raises
`DaemonError` when it does not. `RunMetadata.harness` is a `HarnessRecord`. It is
set only for a harness turn, and a client reads a missing field as `null`.
`Client.harness_backends()` returns the `harness_backends` rows of the health
response. It returns an empty list for a daemon that predates the field.

`RunInfo` carries the run status (`running`, `cancel_requested`, `completed`,
`failed`, or `cancelled`), the usage known so far, and `error`.
`cancel_requested` is not final. It means a cancel is in progress: the daemon is
stopping the tool processes of the run. `error` is null unless the run ended
without a result or a cancel is in progress. Then it names the `reason` (`exception`,
`cancel_requested`, `client_disconnected`, `workflow_cancelled`, `deadline_exceeded`,
or `harness_interrupted`) and the exception `type` and `message` when one exists.
`deadline_exceeded` and `harness_interrupted` occur only for a harness turn.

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

`TurnRequest.thread_id` is optional. `TurnRequest.thread` is optional and takes
`"new"` or `"ephemeral"`. Set exactly one of the two. A request with both or
with neither returns `422` and starts nothing. A `thread_id` that no thread uses
returns `404`. With `thread`, the daemon creates an unnamed thread in the
request workspace. A `new` thread is a normal thread. An `ephemeral` thread has
the flag `ThreadInfo.ephemeral`, and `GET /v1/threads` hides it unless the query
has `include_ephemeral=true`. Every other route treats it as a normal thread.
The daemon returns the id of the created thread in the `run_started` frame and
in `TurnResponse.thread_id`.

The daemon creates the thread only after every refusal check has passed. These
checks are the thread id, the harness request, the model, and the run id. A
refused request therefore leaves no thread. A turn that fails after the daemon
created the thread keeps the thread.

A client sends `thread` only when `GET /v1/health` lists the `thread-choice`
capability. For a daemon that lacks it, `Client.stream_turn` creates a thread
with `POST /v1/threads` and sends its id as `thread_id`. The body has no `ephemeral`
key, because an older daemon rejects an unknown field. An `ephemeral` request
then gets a normal thread that `ls` lists. The client issues
`ThreadChoiceFallbackWarning` once for each `Client`, for an `ephemeral`
request only. A `new` request gets no warning. The CLI prints the warning on
stderr, and the exit code does not change:

```text
warning: the daemon does not list the 'thread-choice' capability, so an ephemeral thread is a normal new thread and stays listed
```

The client library does not print.

`agentman-client` offers the same choices without the CLI. `Client.run_turn(request)`
drains a stream and returns the `TurnResponse`. It raises `TurnStreamError` when
the stream has no result. Pass `ids=TurnIds()` to read the run id and thread id
that the stream named, also after a failure. `Client.stream_turns(requests, concurrency=N)` returns
one `TurnOutcome` for each request, in input order. `TurnOutcome.as_record(input_text)`
returns the `jsonl` record. Its `result` is the raw output: the caller validates
it. `Client.list_threads(workspace=..., include_ephemeral=True)` lists ephemeral
threads too. `Client.new_thread(workspace=..., ephemeral=True)` creates an ephemeral
thread. It sends `ephemeral` only when true, and it raises `DaemonError` when the
daemon does not list `thread-choice`.

The turn response carries the run id in the header `x-agentman-run-id`. SSE frames carry the protocol version, run id,
request and event ordinals, event kind, event payload, and a final-result flag. The event
ordinal is one sequence for the whole run. Clients must deduplicate replayed frames by
`(run_id, event_ordinal)`. The final frame has ordinal `-1`.

The first frame of every stream has kind `run_started`. It is a non-final frame
with request and event ordinal `0`, and its event is `{"run_id": "<id>", "thread_id": "<id>"}`.
The `thread_id` is the thread of the turn, whether the request named it or the
daemon created it. The daemon sends the frame before the workflow starts, so a
client can cancel by id and see the thread id. Ordinal `0` belongs to this frame alone. The CLI and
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
- A repository config containing `database_url`, `socket`, `router_url`, `router_key_env`,
  `harness_allow_write`, or a `harness_bin.<host>` key is invalid by design.
- A model string with an unknown prefix, a hosted model with no key, and a refused
  harness option return HTTP `422`. See [Model strings](#model-strings).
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
