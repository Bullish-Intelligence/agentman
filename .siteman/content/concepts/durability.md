---
title: "Persistence and recovery"
description: "What agentman records, how it handles crashes, and when it refuses resume."
weight: 20
draft: false
---

The journal is the durable source of truth for model messages, snapshots, events, and supported tool effects. Server-sent events are a live view. A successful stream does not replace the journal.

## What a recorded turn means

For an accepted turn, agentman records a canonical run id and its durable lifecycle across the product run store and `step_persistence` journal. Stored evidence can include messages, snapshots, output, model/tool events, and supported file effects.

Recorded does not mean that every physical model or tool operation runs exactly once. A crash can occur after an external effect and before agentman records its completion.

## File effects and unknown effects

The `coder` tools record before-and-after hashes for supported `write_file` and `edit_file` operations. This evidence can show whether a file matches the known before or after state. It does not make a shell command transaction-safe.

The recovery policy refuses to replay an unresolved effect when the evidence is unknown or insufficient. It does not silently rerun arbitrary shell or filesystem work.

## Resume behavior

`agentman resume RUN_ID` asks the daemon to inspect and resume a DBOS workflow. The daemon checks the run, workspace, terminal state, and unresolved effects. It refuses requests that do not meet policy. Use `--yes` to skip the CLI confirmation prompt after inspection.

Inspect current state before retrying a failed operation:

```sh
devenv shell -- agentman status
devenv shell -- agentman show
```

An SSE disconnect cancels the turn. A daemon restart during a harness turn ends it as `harness_interrupted`; the daemon does not rerun a host that may have changed files.

The full [persistence and recovery reference](https://github.com/Bullish-Intelligence/agentman/blob/main/docs/persistence-and-recovery.md) includes crash windows and refusal details.
