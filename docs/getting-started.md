# Getting started

This guide describes the current repository development path. It assumes a
Linux environment with `devenv` and a local Postgres cluster. The machine-wide
systemd installation is configured outside this repository; its acceptance
procedure is in the [development guide](development.md).

## Prerequisites

- a checkout of this repository;
- `devenv`;
- a Python version accepted by `pyproject.toml` (`>=3.13`);
- a running inferference router if using `inferference:<name>` models;
- an API key in the daemon environment if using `anthropic:`, `openai:`, or
  `google-gla:` models;
- an installed and logged-in `claude`, `codex`, or `pi` program if using
  `harness:<host>` models; and
- a writable Unix runtime directory for the daemon socket.

The project devenv defines a private Postgres service on `127.0.0.1:5433` with
an `agentman` database. Do not use the unrelated system Postgres cluster on
port 5432 for the default development instructions.

## Enter the environment

Run project commands through the devenv shell:

```sh
devenv shell
```

Start the project services in another terminal or as a background devenv
process:

```sh
devenv up
```

The shell provides the pinned Python environment and the repository’s manager
toolchain. Bare `python`, `pytest`, `uv`, or `ruff` commands are not the
repository workflow.

## Configure the daemon

The daemon needs a global database URL. Create
`$XDG_CONFIG_HOME/agentman/agentman.yaml`, or
`~/.config/agentman/agentman.yaml` when `XDG_CONFIG_HOME` is unset:

```yaml
database_url: postgresql+asyncpg://<role>@127.0.0.1:5433/agentman
socket: /run/user/<uid>/agentman.sock
# Optional when inferference cannot resolve its own placement:
# router_url: http://127.0.0.1:<port>
# Optional: the environment variable that holds the router API key.
# The default is OPENAI_API_KEY. Never put the key itself in this file.
# router_key_env: OPENAI_API_KEY
# Optional: let a harness turn run in write mode. The default is false.
# harness_allow_write: true
# Optional: the absolute path of a harness host. The default is a PATH search.
# harness_bin.claude: /usr/local/bin/claude
# Optional: the absolute path of bwrap, for a confined harness turn. The default is a PATH search.
# bwrap_bin: /usr/bin/bwrap
```

`database_url`, `socket`, `router_url`, `router_key_env`, `harness_allow_write`,
`bwrap_bin`, and the `harness_bin.<host>` keys are global-only keys. They must not
be placed in a repository’s tracked `.agentman/agentman.yaml`. For one-off
migrations or test environments, `AGENTMAN_DATABASE_URL` may provide the
database URL when no higher-precedence config value exists.

Check the resolved values and provenance:

```sh
agentman config
```

The socket defaults to `$XDG_RUNTIME_DIR/agentman.sock`, with
`/run/user/<uid>/agentman.sock` as the fallback when that directory exists.

## Apply migrations

Database tables are created by the explicit migration command, not by the
daemon while serving requests:

```sh
agentman migrate
```

The migration creates the `agentman` and `step_persistence` schemas. DBOS owns
its own tables in the same Postgres database. See
[Persistence and recovery](persistence-and-recovery.md) for the ownership
model.

## Start the development daemon

Run the daemon in the foreground:

```sh
agentman serve
```

The command binds the configured Unix socket. It does not daemonize itself.
When the socket is absent, client commands report that `agentman serve` must
be running. There is no spawn-if-absent client fallback in the current
development path.

The code also accepts a systemd-passed descriptor:

```sh
agentman serve --systemd-socket
```

Use this only when a socket unit has supplied exactly one listening descriptor;
it is not a replacement for the foreground development command.

## Define a repository agent

Create a `.agentman/` directory at the resolved repository root. A minimal
configuration is:

```yaml
# .agentman/agentman.yaml
agent: reviewer
model: inferference:qwen-coder
```

Create a matching `.agentman/reviewer.yaml`:

```yaml
name: reviewer
instructions: Review the supplied change carefully and report concrete findings.
output: models:Review
```

The `output:` value is an agentman extension. The module path is resolved
relative to the directory containing the spec, in the repository’s own Python
interpreter. For the example, `.agentman/models.py` could contain:

```python
from pydantic import BaseModel


class Review(BaseModel):
    summary: str
    findings: list[str]
```

The default output type is `str`; omitting `output:` does not create an
untyped execution path. To opt into the current workspace-scoped harness
tools, add:

```yaml
tools: coder
```

`coder` includes file tools and an unrestricted shell. Treat enabling it as a
privileged choice: commands execute with the daemon user’s permissions in the
workspace named by the request.

## Run a first turn

Create and select a thread:

```sh
agentman new review
```

Send a message with streaming output:

```sh
agentman send "Review the current working tree."
```

Use `--json` to suppress the live text stream and print the validated output:

```sh
agentman send --json "Return a structured review of the current working tree."
```

The client automatically creates an unnamed current thread if a turn is sent
before `agentman new`. Explicit thread creation is easier to inspect and share
in scripts.

Pipe one message from standard input:

```sh
git diff | agentman pipe "Review this change"
```

Set transport retries for one run:

```sh
agentman send --max-transport-retries 0 "Return one proposal."
```

The setting applies to `inferference:` models. Zero permits one initial
request and no transport retry. It does not disable Pydantic AI output or tool
retries. Set `retries: 0` in the agent specification to control those retries.

Choose the run id of a turn, so that another program can cancel it by id:

```sh
agentman send --run-id review-42 "Review the current working tree."
```

The id uses letters, digits, `.`, `_`, and `-`, and has at most 64 characters.
The daemon refuses an id that a run already uses.

Record who started a run and attach labels:

```sh
agentman send --origin devman:inbox --label triage --label weekly "Sort this."
```

`--origin` takes one text value. `--label` can repeat. `agentman status` shows
both for the latest run. The daemon stores them and never acts on them. Both
options also work with `pipe`. The daemon must list the `run-metadata`
capability. Upgrade the daemon when the command reports a missing capability.

Fan out one independent run per input line:

```sh
printf '%s\n' one two three | agentman pipe --each "Classify this item"
```

By default, each line runs on its own ephemeral thread. `agentman ls` hides
these threads. Use `--shared-thread` to run all lines in the current thread
instead. `--thread new` gives each line its own normal thread.

Use `-j N` or `--jobs N` to set the client-side in-flight bound. With an
inferference model, `-j` without a value discovers the model’s advertised
`n_parallel` value. With no `-j`, an inferference model uses the same value, and
any other model uses the bound 4. A bare `-j` with another model exits with
code 2.
The bound only limits requests from this invocation; it does not serialize the
daemon or DBOS runtime.

Emit one JSON object per line instead of text output:

```sh
printf '%s\n' one two three | agentman pipe --each --format jsonl "Classify this item"
```

Each line is a record with `{"index": N, "input": "...", "ok": true|false, "result": ... or "error": "...", "run_id": "...", "thread_id": "..."}`.
`index` counts from 0. A failed input keeps its record and its index. The error
also goes to stderr as `input N: message`.

Use `--format text` for one answer per line, with no `[N]` prefix and no stream.
Use `--format json` for one JSON array in input order, with `null` for a failed
input. The same options work on `send` and `pipe` without `--each`: they print
one answer, one record, or one JSON value.

Run a turn on a fresh thread. `--thread new` makes the thread current.
`--ephemeral` hides the thread from `agentman ls` and does not change the
current thread:

```sh
agentman send --thread new "Start a new topic"
agentman send --ephemeral "One-off analysis"
```

`--thread` also takes `current` (the default) or a full thread id. A name or a
short id is not accepted.

## Use a hosted model or a harness backend

A hosted model needs a key in the environment of the daemon. The daemon never
reads a key from a config file or a request. For a systemd service, put the
variable in a file with mode `0600` and name it with `EnvironmentFile=`:

```sh
# the file that EnvironmentFile= names
ANTHROPIC_API_KEY=<key>
```

The variables are `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, and `GOOGLE_API_KEY` (or
the legacy `GEMINI_API_KEY`). Restart the daemon after you change one. Then run a
turn:

```sh
agentman send --model anthropic:<model> "Summarize this repository."
```

For an `openai:` model, first set `router_key_env` to another name, for example
`INFERFERENCE_API_KEY`. The daemon refuses `openai:` while `router_key_env` is
`OPENAI_API_KEY`. A missing key, an unknown prefix, and this conflict each answer
with an error before the run starts, and the command exits with code `2`.

A harness backend runs one turn on Claude Code, Codex, or Pi. The daemon must run
as the user who logged in to the host, because the host reads its login from the
real home folder. Check which hosts the daemon found:

```sh
curl --unix-socket "$XDG_RUNTIME_DIR/agentman.sock" http://agentman/v1/health
```

The `harness_backends` field lists each host with `available` and its version.
Then run a read-only turn, with a time limit and a working folder:

```sh
agentman send --model harness:claude --harness-timeout 300 --harness-cwd src \
  "Explain what this folder does."
```

The default mode is `read-only`. To let the host edit files, set
`harness_allow_write: true` in the global config and add `--harness-mode write`.
A `write` turn changes files with the rights of the daemon user, and agentman
creates no worktree. Use `--harness-tool NAME` (repeatable) for a tool list. Codex
has no tool list, so the daemon refuses it there. Add `--harness-confine` to run a
Pi host inside `bwrap`, so it sees only its working folder
(see [Confinement](reference.md#confinement)).

The same call from Python, without the CLI:

```python
from agentman.client import Client
from agentman.protocol import HarnessOptions, TurnRequest

request = TurnRequest(
    workspace="/path/to/repo",
    thread="ephemeral",
    model="harness:codex",
    prompt="List the TODO comments.",
    harness=HarnessOptions(timeout_seconds=300, mode="read-only"),
)
async with Client("/run/user/<uid>/agentman.sock") as client:
    response = await client.run_turn(request)
```

The host runs once for the turn. The record holds the final message and the usage
when the host reports it. It also holds `run_metadata.harness`: the argv without
the prompt, the exit code, the duration, and the host session id. A host that fails
ends the run `failed`. A timeout ends it `failed` with the reason `deadline_exceeded`.
`agentman cancel` stops the host and every child it started. See
[Harness backends](reference.md#harness-backends) for every option and refusal.

## Inspect the record

```sh
agentman ls
agentman ls --all
agentman status
agentman show
agentman show <thread-id>
```

`ls` hides ephemeral threads. `ls --all` lists them. `show` takes a full thread
id (32 lowercase hex digits) or a thread name. It works for an ephemeral thread.

`show` renders the latest thread message history as Markdown on demand. The
rendered Markdown is not stored and is not a second message format.

`status` reports the latest run, retry limits, physical request count, event
and snapshot counts, message storage size, and unresolved tool effects across
the thread. An unresolved effect is
shown as `unknown_after_crash` when the journal says a tool started but does
not contain enough evidence to prove its outcome.

## Resume behavior

Inspect before resuming:

```sh
agentman status
agentman resume <run-id>
```

The CLI prints the status view before asking for confirmation. `--yes` skips
only that confirmation:

```sh
agentman resume --yes <run-id>
```

Resume is refused for terminal runs, missing workspaces, unknown run ids, or
unresolved effects whose current filesystem state cannot be reconciled with
the recorded evidence. agentman delegates workflow resumption to DBOS and
does not replay tools itself. Both the CLI preflight and the daemon verify that
the request workspace matches the workspace stored on the run.

## Stop a turn

Cancel one run by id:

```sh
agentman cancel <run-id>
```

Use `--thread NAME` to cancel running turns in one named thread. Use
`--all-running` to cancel every running turn in the current workspace, ephemeral
threads included. These
selectors try every run. The exit code is `2` if any run failed with an error,
else `1` if any run was already final, else `0`. A client disconnect also
cancels its running turn.

A cancel also stops the shell command that the turn runs. The command gets
SIGTERM, and SIGKILL after 2 seconds. The command waits for this, so `cancel`
can take about 2 seconds. A run whose tool process survives shows the status
`cancel_requested`; run `agentman cancel` again.
