# Changelog

agentman ships two distributions at one version: `agentman` (the daemon and the
CLI) and `agentman-client` (the client, the protocol models, and the spec
loader).

## Unreleased

## 0.3.1 — 2026-12-02

### Fixes

- A confined Pi turn no longer fails with `cat: command not found`. The sandbox
  has no `cat`, so the daemon now runs the key command of the Pi provider
  (`apiKey: "!cat ..."`, and `!command` header values) outside the sandbox,
  before the turn. It passes the value to the host as an environment variable
  (`DEEPSEEK_API_KEY` for DeepSeek), and the per-run `models.json` names that
  variable as `${DEEPSEEK_API_KEY}` (the Pi 1.x form). This works with no key variable in the daemon environment.
- The sandbox no longer binds the key files.
- A key command that fails, prints no key, or runs over 10 seconds fails the turn
  before the host starts. The error names the provider and the command, never its
  output. The daemon scrubs the key from the host text that it stores.

## 0.3.0 — 2026-12-02

### Features

- Add the harness option `confine` (`HarnessOptions.confine`, CLI
  `--harness-confine`). A confined Pi turn runs inside `bwrap`. The host sees the
  Nix store, the files it needs to run, a minimal config with one provider, and
  `cwd` only: read-write in `write` mode and read-only otherwise. It keeps the
  network. It gets no other part of the home folder.
- Add the global config key `bwrap_bin`. Without it, the daemon finds `bwrap` on
  its `PATH`.
- The daemon refuses a confined turn with `422` when it has no `bwrap`, and when
  the host is Claude or Codex. It never runs the host unconfined.
- Add the health capability `harness-confine`. The client raises `DaemonError`
  (status `409`) for `confine: true` when the daemon lacks it, and omits
  `confine` from the request when it is `false`.
- A confined Pi turn gets `DEEPSEEK_API_KEY` from the daemon environment.
- Confinement limits the filesystem only. The key and the network stay reachable
  inside the sandbox. The sandbox binds `/nix/store` only, uses `--new-session`,
  and has no `/run` or `/nix/var`.
- The daemon removes the per-run host files of a stopped daemon when it starts.

## 0.2.3 — 2026-12-01

### Fixes

- Fix the client stream parser. It split each SSE frame with `str.splitlines()`.
  That call also breaks at U+2028, U+2029, U+0085 and some control characters.
  A text delta that held one of them cut the `data:` line, and the client failed
  with `Invalid JSON: EOF while parsing a string`. The client now splits on
  newline only and strips a trailing carriage return from each line.
- Escape U+2028, U+2029 and U+0085 in the JSON of each SSE frame. The JSON has
  the same meaning. Older clients now read these frames too.

## 0.2.2 — 2026-11-29

### Documentation

- Add a siteman documentation site under `.siteman/`, with a GitHub Pages
  deploy workflow. The site builds from the pinned siteman module.
- Update the siteman pin to v0.3.0.

## 0.2.1 — 2026-11-28

### Fixes

- Bound the agent cache to 64 entries and evict the least recently used one. A
  caller that used a new workspace for each run made the daemon grow without
  bound.
- Refuse a turn whose workspace is not an existing folder. The daemon answers
  `422` and creates no run, no thread, and no folder.

## 0.2.0 — 2026-11-28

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

### Hosted models

- Add the model strings `anthropic:<model>`, `openai:<model>`, and
  `google-gla:<model>`. They run through pydantic-ai as normal turns, with the
  same run row, journal, usage, typed output, and cancel as a local turn.
- The daemon reads each key from its own environment only: `ANTHROPIC_API_KEY`,
  `OPENAI_API_KEY`, and `GOOGLE_API_KEY` (or the legacy `GEMINI_API_KEY`). An empty
  value counts as missing. A key never appears in a spec, a request, a record, a log
  line, or an error text. Put the keys in a systemd `EnvironmentFile=` with mode
  `0600`.
- The daemon answers `422` before it creates a run or a thread. This happens for an
  unknown prefix, a missing key, and `max_transport_retries` with a hosted model.
  The first text lists the known prefixes. The second names the variable.
- The daemon refuses `openai:` while `router_key_env` is `OPENAI_API_KEY`, because
  the router and OpenAI would share one variable. Set `router_key_env` to another
  name, for example `INFERFERENCE_API_KEY`.
- `openai:` uses the OpenAI Responses API. `google-gla:<model>` becomes
  `google:<model>` in pydantic-ai, which has no `google-gla` provider. The run
  keeps the original string.
- Add the `openai`, `anthropic`, and `google` extras of `pydantic-ai-slim` to the
  main dependencies of `agentman`. Cap `anthropic<2`, because anthropic 2 breaks
  every request in pydantic-ai 2.45.
- **Breaking change in 0.1.x.** The daemon now refuses a model string with an
  unknown prefix. Before, it passed any string to pydantic-ai.

### Harness backends

- Add the model strings `harness:claude`, `harness:codex`, and `harness:pi`, with
  an optional host model (`harness:claude:<model>`). One turn runs on Claude Code
  (`claude -p`), Codex (`codex exec`), or Pi (`pi -p`). The turn is synchronous,
  and the run id is the only id. `harness:pi` with no host model passes
  `--model deepseek/deepseek-flash`; Claude and Codex keep the host default. See
  ADR 0003.
- The daemon starts the host with an argv list and no shell, in the working
  folder of the request. The prompt goes on stdin (Claude, Codex) or in a per-run
  file (Pi). The request cannot name a program. The program comes from a fixed
  table, from `harness_bin.<name>` or the daemon `PATH`.
- The child gets an allowlisted environment and the real `HOME`. It never gets the
  router key or the database URL. Pi gets no key variable. The daemon must run as
  the user who logged in to the hosts.
- Add `TurnRequest.harness` (`HarnessOptions`): `cwd` (inside the workspace),
  `timeout_seconds` (default 900, cut to 3600), `mode` (`read-only` by default, or
  `write`), `allowed_tools`, and `extra_args` (at most 16). The daemon refuses a
  `harness` object on a model that is not a harness model.
- Add the global config keys `harness_allow_write` (default `false`; `mode: write`
  needs it) and `harness_bin.claude`, `harness_bin.codex`, and `harness_bin.pi`
  (absolute paths).
- Add `--harness-mode`, `--harness-timeout`, `--harness-cwd`, and a repeatable
  `--harness-tool` to `send` and `pipe`. With a model that is not a harness model,
  they exit with code 3. A daemon refusal exits with code 2.
- Add `harness_backends` to the health response (`name`, `version`, `available` for
  each host) and the `harness-backends` capability, which appears when at least one
  host exists. Add `Client.harness_backends()`. `Client.stream_turn` raises
  `DaemonError` when the request has `harness` and the daemon lacks the capability.
  The protocol version stays `4`.
- Add `RunMetadata.harness` (`HarnessRecord`): `backend`, `host_version`, `argv`
  without the prompt, `cwd`, `mode`, `exit_code`, `duration_ms`,
  `native_session_id`, `atuin_thread_id`, `timed_out`, and `reported_cost_usd`.
- A harness turn records one synthetic request and response pair, and usage only
  when the host reports it. It reads no thread history and sends the final message
  as one text frame. Typed output uses `--json-schema` (Claude) and
  `--output-schema` (Codex). The daemon makes the Codex schema strict first: each
  object gets `additionalProperties: false` and all its keys in `required`. Pi gets
  the schema in its prompt. The daemon parses the final message as JSON, with no
  repair.
- A timeout ends the run `failed` with the reason `deadline_exceeded`. A cancel or
  a client disconnect stops the whole process group of the host. A non-zero exit
  ends the run `failed` with the end of stderr.
- The daemon records the effect `harness.exec`. A daemon restart while the host
  runs ends the run `failed` with the reason `harness_interrupted`. The daemon never
  starts the host again, and `resume` refuses the run.
- After a run, the daemon looks up the Atuin thread of the host session with
  `atuin threads show` and stores `atuin_thread_id` when it finds one. A failed
  lookup never fails the run.
- Not verified against a real host: Pi `@file` with `-p`, the host exit codes, the
  exact JSON shapes, and Claude `--restricted` with `dontAsk`. The tests use a fake
  host.
- Detached jobs, approval waits, spend limits, isolated worktrees, resume of a
  host session, and a stored host event stream stay in ADR 0002.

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
