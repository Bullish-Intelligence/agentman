---
title: "CLI reference"
description: "Public commands, common options, output modes, and exit codes."
weight: 10
draft: false
---

Run CLI commands from the workspace through devenv. The daemon must be available on the configured Unix socket.

## Commands

| Command | Purpose |
| --- | --- |
| `agentman serve` | Run the daemon in the foreground. |
| `agentman migrate` | Apply packaged database migrations. |
| `agentman version` | Print package and socket protocol versions. |
| `agentman new [NAME]` | Create and select a thread. |
| `agentman use NAME` | Select the most recently updated thread with that name. |
| `agentman ls [--all]` | List workspace threads. |
| `agentman show [THREAD]` | Render one thread as Markdown. |
| `agentman status` | Show current thread, latest run, and unresolved effects. |
| `agentman resume RUN_ID [--yes]` | Inspect and request DBOS workflow resumption. |
| `agentman cancel [RUN_ID]` | Cancel by run id, thread, or workspace selection. |
| `agentman config` | Print resolved config values and provenance. |
| `agentman send MESSAGE` | Run one turn. |
| `agentman pipe [PREAMBLE]` | Read one turn from standard input. |

Use `agentman --help` or `agentman COMMAND --help` for the installed command surface.

## Turn options

`send` and `pipe` accept `--agent NAME`, `--model MODEL`, `--thread CHOICE`, `--ephemeral`, `--origin VALUE`, repeatable `--label VALUE`, and `--format text|jsonl|json`.

`--thread` accepts `new`, `current`, `ephemeral`, or a full thread id. Its default is `current`; `pipe --each` defaults to one ephemeral thread per input. A CLI value overrides configuration.

`--max-transport-retries N` applies only to inferference models. Zero allows the initial request without a transport retry. Provider, output, and tool retry policies remain separate.

Harness turns also accept `--harness-mode`, `--harness-timeout`, `--harness-cwd`, and repeatable `--harness-tool`. These options require a `harness:<host>` model.

## Output modes

- The default prints the live text stream.
- `--json` prints validated output and suppresses the stream.
- `--format text` prints one final answer.
- `--format jsonl` prints a record per input, in input order. Failed inputs keep their ids and error.
- `--format json` prints one JSON value, or an ordered array for `pipe --each`. Failed entries are `null`.

`--json` cannot combine with `--format text` or `--format jsonl`. Invalid combinations return a usage error.

## `pipe --each`

`pipe --each` starts one ordinary run for each physical input line. A trailing newline does not add an input. Blank lines are inputs. `-j N` sets a positive client-side concurrency bound. Without `-j`, inferference uses its advertised parallelism and other models use a bound of four. A bare `-j` requires an inferference model.

Use `--shared-thread` to put all input lines in one thread. Do not combine it with `--thread new`, `--thread ephemeral`, or `--ephemeral`.

## Exit codes

| Code | Meaning |
| ---: | --- |
| `0` | Success. |
| `1` | A finding occurred, such as invalid model output or a failed turn. |
| `2` | Infrastructure, configuration, or daemon error. |
| `3` | Usage error, such as an unknown option or invalid option combination. |

Do not retry code `1` blindly. The model or tool may have performed work before the turn failed. The complete [CLI reference](https://github.com/Bullish-Intelligence/agentman/blob/main/docs/reference.md) documents command edge cases and socket endpoints.
