# ADR 0003: Harness turn executor

Date: 2026-11-28  
Status: Accepted

## Context

[ADR 0002](0002-external-coding-agent-jobs.md) asks for detached coding-agent
jobs with a job id, an isolated workspace, an approval wait, a spend limit, and
a stored event stream. It stays Proposed. It has open requirements and
authorizes no adapter.

A shell tool needs a smaller part: run one turn on Claude Code, Codex, or Pi,
wait for the result, and record it like any other turn. The caller picks the
executor with the model string `harness:claude`, `harness:codex`, or
`harness:pi`. This ADR accepts that synchronous part. Project 013 builds it.

The argv and output facts below come from the installed help texts (Claude
Code 2.1.291, Codex 0.160.1, Pi 1.0.4) and from the vendor documentation.
Project 013 `EVIDENCE.md` lists what is verified and what is not. The live
check of phase 2 confirms the unverified items. A failed check changes this
ADR.

## Decision

1. **A turn, not a job.** The caller waits on the stream. The run id is the
   only id. The turn ends when the host process ends.
2. **One process, no shell.** The daemon starts the host with an argv list. The
   program name comes from a fixed table. The request cannot name a program.
   The daemon sets the process working directory to the request `cwd`.
3. **The daemon runs as the user.** The child gets a small environment
   allowlist and the real `HOME`, so the host logins work. The child never gets
   the router key or the database URL.
4. **The prompt stays off argv.** The daemon renders the agent instructions, a
   line `---`, and the prompt as one text.
   - Claude and Codex read it from stdin.
   - Pi reads it from an `@file` argument. The file is per run, mode 0600, in
     the daemon state directory. The daemon removes it at the end.
   - A live check (2026-11-28, Pi 1.0.4) shows that Pi `-p` accepts an `@file`
     alone. The daemon has no argv-word fallback.
5. **Native persistence stays on.** No host runs with `--no-session-persistence`,
   `--ephemeral`, or `--no-session`, so the native record exists. Claude and Pi
   get a UUID from the daemon through `--session-id`, so the id is known before
   the start. For Codex, the daemon reads the id from the `thread.started`
   event. The daemon stores it as `native_session_id`.
6. **Mode maps to host flags.** `read-only` is the default. `write` needs the
   global config key `harness_allow_write`, default false. Without it, a `write`
   request answers 422.
7. **Tool lists.** `allowed_tools` maps to Claude `--allowedTools` and to Pi
   `--tools`. Codex has no tool flag, so the daemon answers 422 for
   `allowed_tools` on Codex. In `read-only` mode on Pi, a word outside `read`,
   `grep`, `find`, `ls` answers 422.
8. **Typed output.** Claude gets `--json-schema` with the inline schema. Codex
   gets `--output-schema` with a per-run file that the daemon removes at the end.
   The daemon makes the Codex schema strict before it writes the file: every
   object gets `additionalProperties: false` and all its keys in `required`.
   Pi has no schema flag, so the daemon appends the schema to the prompt. The
   daemon parses the final message as JSON, with no repair. A parse failure ends
   the run `failed`. The client validates the value.
9. **Host model.** `harness:<host>:<model>` maps to the host `--model` flag. With
   no model, the host default applies, except for Pi. `harness:pi` passes
   `--model deepseek/deepseek-flash` (user decision, 2026-11-28).
10. **`extra_args`.** The request may append up to 16 argv words. The daemon
    refuses a word that repeats a flag it set.

### Argv per host and mode

`<cwd>` is the process working directory, not an argv word, except for Codex.
Brackets mark optional parts.

| Host | Mode | Argv |
| --- | --- | --- |
| Claude | read-only | `claude -p --output-format json --session-id <uuid> --restricted --permission-mode dontAsk --permission-prompts none [--model M] [--allowedTools T] [--json-schema S]`; prompt on stdin |
| Claude | write | `claude -p --output-format json --session-id <uuid> --permission-mode acceptEdits --permission-prompts none [--model M] [--allowedTools T] [--json-schema S]`; prompt on stdin |
| Codex | read-only | `codex exec --json --skip-git-repo-check -C <cwd> -s read-only [-m M] [--output-schema F] -`; prompt on stdin |
| Codex | write | `codex exec --json --skip-git-repo-check -C <cwd> -s workspace-write [-m M] [--output-schema F] -`; prompt on stdin |
| Pi | read-only | `pi -p --mode json --session-id <uuid> --tools read,grep,find,ls --model M @<prompt-file>` |
| Pi | write | `pi -p --mode json --session-id <uuid> [--tools T] --model M @<prompt-file>` |

Claude read-only uses `--restricted` with `dontAsk`: `--restricted` removes the
tools that run code and confines file tools to the working directory, and
`dontAsk` denies each edit because nobody answers a prompt. Claude write uses
`acceptEdits`, so file edits pass and other commands need `allowed_tools`.
`--permission-prompts none` makes every unresolved request a denial, not a wait.

### Output and record

| Host | Final message | Session id | Usage |
| --- | --- | --- | --- |
| Claude | `result` in the one JSON object; `structured_output` when a schema is set | `session_id` (also known in advance) | `usage`, `total_cost_usd` |
| Codex | last `item.completed` event with item type `agent_message` | `thread_id` of `thread.started` | `usage` of `turn.completed` |
| Pi | last assistant `message_end` event (or `agent_end.messages`) | known in advance; also `id` of the `session` header | `usage` of the assistant message |

The daemon records the turn as in project 013 decision D13: one synthetic
request and response pair, usage only when the host reports it, and a `harness`
object in the run metadata (backend, host version, argv without the prompt,
cwd, mode, exit code, duration, `native_session_id`, `timed_out`, reported
cost). A host exit code other than 0 ends the run `failed` with the end of
stderr. A timeout or cancel stops the process group (SIGTERM, 2 s, SIGKILL). A
restart before the host ends leaves an unresolved `harness.exec` effect, and
the daemon never starts the host again.

### Atuin link

Atuin keeps its own thread id, which does not equal the native session id. The
Atuin thread record carries the native id in the `session_id` field, and
`atuin threads show <native-id> --style json` finds the thread. After a run, the
daemon makes one best-effort lookup by the native id. It stores
`atuin_thread_id` when the lookup finds one thread. A failed lookup leaves the
field empty and never fails the run.

## Consequences

- A caller can use a hosted coding agent through the same request, record, and
  cancel rules as every other turn. `sl` needs no CLI.
- The three hosts change their flags often. Pure argv builders with golden
  tests, the host version in the record, and `extra_args` limit the damage.
- A harness turn starts a new native session each time. It does not read thread
  history.
- Pi differs from the others: a prompt file on disk and no schema flag. The daemon owns the file lifecycle.
- The daemon needs the host logins in the real `HOME`. The daemon must run as
  the user, not as a service user.
- A `write` turn can change files with the daemon user rights. The caller owns
  the isolation of the work tree.
- The recorded record omits the host event stream. A coverage question about
  host actions needs the host native record.

## What stays in ADR 0002

Detached jobs and a job id apart from the run id. Approval allowlist and wait.
Spend limits. Isolated workspaces and worktrees. Resume of a native session.
The stored, redacted host event stream and its four open requirements. A
Zellij view. ADR 0002 stays Proposed. Its adapters can reuse the argv builders
of this ADR.
