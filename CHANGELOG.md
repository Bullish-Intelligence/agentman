# Changelog

agentman ships two distributions at one version: `agentman` (the daemon and the
CLI) and `agentman-client` (the client, the protocol models, and the spec
loader).

## Unreleased

### Threads

- Add `--thread` to `send` and `pipe`. It takes `new`, `current`, `ephemeral`,
  or a full thread id. The default is `current`. `--thread new` makes the new
  thread current.
- Add `--ephemeral`, the same as `--thread ephemeral`. It creates a fresh thread
  that `ls` hides and never writes the current-thread pointer. `--ephemeral` with
  `--thread` exits with code 3.
- Add `thread` to `TurnRequest` (`"new"` or `"ephemeral"`). `thread_id` is now
  optional. Set exactly one of the two, or the daemon answers `422`. The daemon
  creates the thread after every refusal check, so a refused request leaves no
  thread. This is an additive change: the protocol version stays `4`.
- Add the `thread-choice` capability to the health response. A client sends
  `thread` only when the daemon lists it. For an older daemon, the client creates
  the thread first and sends `thread_id`. For `ephemeral`, it issues
  `ThreadChoiceFallbackWarning`, and the CLI prints a warning on stderr.
- `Client.new_thread` sends `ephemeral` only when it is true, and only when the
  daemon lists `thread-choice`. `Client.stream_turn` sends no null `metadata`.
  An older daemon accepts both requests.
- `agentman cancel --all-running` also cancels runs in ephemeral threads.
- Add the `agentman.thread.ephemeral` column (migration `0005`), `ThreadInfo.ephemeral`,
  and `ephemeral` in `POST /v1/threads`. Run `agentman migrate` to apply it.
- Add the `include_ephemeral` query parameter to `GET /v1/threads`, and
  `agentman ls --all`. `agentman ls` hides ephemeral threads.
- Send `{"run_id": "...", "thread_id": "..."}` in the `run_started` frame of every
  turn.
- Let `agentman show THREAD` take a full thread id (32 lowercase hex digits) or a
  thread name. It exits with code 2 for a thread of another workspace.
- Move the current-thread pointer code to `agentman.discovery`. The file path and
  format do not change.

### Output

- Add `--format text|jsonl|json` to `send` and `pipe`. Without it, the output is
  the live stream. An unknown value exits with code 3.
- `--format text` prints only the final answer. A typed output prints as compact
  JSON on one line.
- `--format jsonl` prints one record for each input:
  `{"index": N, "input": "...", "ok": true|false, "result": ... or "error": "...", "run_id": ..., "thread_id": ...}`.
- `--format json` prints the validated output. With `--each`, it prints one JSON
  array in input order, with `null` for a failed input and `[]` for empty input.
- `--json` without `--format` keeps its old output. `--json` with `--format text`
  or `--format jsonl` exits with code 3.
- Errors go to stderr in every format.

### Client

- Add `Client.run_turn`, `Client.thread_fields`, `Client.set_current`,
  `TurnOutcome.as_record`, and the `include_ephemeral` argument of
  `Client.list_threads`.

### Behavior change

- **Breaking change in 0.1.x.** `pipe --each` now runs each input line on its own
  ephemeral thread by default. Before, all lines ran in the current thread at the
  same time. Use `--shared-thread` for the old behavior. `--thread current` or
  `--thread ID` also shares one thread. `--thread new` gives each line a normal thread.
- `pipe --each` with no `-j` and a model that is not an inferference model now
  uses the bound 4. Before, the command exited with code 2. A bare `-j` with such
  a model still exits with code 2.

## 0.1.1 — 2026-11-22

### Runs

- Record the facts of each outgoing chat-completion request in
  `RunMetadata.chat_requests`: the model, the output-length fields as sent, the
  body size, the body SHA-256, the URL host and path, and the time. A record
  never holds the prompt or a credential. The field is optional, so older
  clients and older daemons still work. The protocol version stays `4`.

## 0.1.0 — 2026-11-21

This release breaks the socket protocol. Protocol 4 does not work with
protocol-3 clients. Upgrade `agentman` and `agentman-client` together.

### Packaging

- Add the `agentman-client` distribution. It holds `agentman.client`,
  `agentman.protocol`, `agentman.config`, `agentman.discovery`, and
  `structured_agents`. It installs none of DBOS, SQLAlchemy, asyncpg, psycopg,
  Alembic, uvicorn, `pydantic-ai-harness`, or `inferference`.
- The `agentman` distribution now depends on `agentman-client` at the same
  version. Both install into one `agentman` package. No import path, command,
  or option changes.
- The repository is a uv workspace. A downstream uv2nix build of `agentman`
  also resolves the `agentman-client` workspace member from `uv.lock`.
- A client-only program can depend on `agentman-client` from git with
  `subdirectory = "packages/agentman-client"`.
- Add an import-linter contract: the client modules must not import server
  modules or server packages.
- Add a gated packaging test (`AGENTMAN_RUN_PACKAGING=1`) and a test that both
  distributions state one version.

### Protocol and runs

- Move the socket protocol to version 4, with a compatibility rule.
- Make the event ordinal one sequence for each run.
- Emit `run_started`, and let a client choose the run id.
- Let a caller attach metadata to a run.
- Stop the shell commands of a run when it is cancelled.
