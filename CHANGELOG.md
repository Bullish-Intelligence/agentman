# Changelog

agentman ships two distributions at one version: `agentman` (the daemon and the
CLI) and `agentman-client` (the client, the protocol models, and the spec
loader).

## Unreleased

### Threads

- Add `--thread` option to `send` and `pipe`: choose `new`, `current`, or a
  thread id.
- Add `--ephemeral` option: create a fresh thread and do not write the pointer
  file.
- Add `thread` field to `TurnRequest` for `new` or `ephemeral` thread creation on
  the wire.
- Add `thread.ephemeral` column to the `agentman.thread` table.
- Add `thread-choice` capability to the daemon health response.
- Add `include_ephemeral` query parameter to `GET /v1/threads`.
- Include `thread_id` in `run_started` events: `{"run_id": "...", "thread_id": "..."}`.
- Hide ephemeral threads from `agentman ls` by default. Use `--all` to show them.

### Output

- Add `--format` option to `send` and `pipe`: choose `text`, `jsonl`, or `json`.
- Add `--json` as shorthand for `--format json`.
- Text format buffers deltas and prints only the final answer.
- JSON Lines format (`jsonl`) emits one JSON object per input with
  `{"index": N, "input": "...", "ok": true|false, "result": ... or "error": "..."}`.
- Errors go to stderr in all formats; stdout holds only the format data.

### Behavior change

- **Breaking change in 0.1.x (not 0.2.0 or later).** `pipe --each` now creates one
  ephemeral thread per input line by default. The old behavior (one thread for all
  lines) requires `--shared-thread`. Each line is now independent and concurrent,
  not reading history of earlier lines run in the same thread.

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
