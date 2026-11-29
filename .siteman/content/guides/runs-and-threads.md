---
title: "Manage threads and runs"
description: "Create threads, inspect durable run state, cancel turns, and use line fan-out."
weight: 40
draft: false
---

Threads group related turns in one resolved workspace. A run is one turn. The run id is also the DBOS workflow id.

## Create and inspect a thread

Run commands from the workspace:

```sh
devenv shell -- agentman new review
devenv shell -- agentman ls
devenv shell -- agentman show review
devenv shell -- agentman status
```

`new` creates a named thread and makes it current. `ls` hides ephemeral threads unless you pass `--all`. `show` renders a thread as Markdown. `status` reports the current thread, latest run, and unresolved effects.

## Cancel a run

Give a turn a known run id, then select that id when canceling:

```sh
devenv shell -- agentman send --run-id review-42 "Review the current working tree."
devenv shell -- agentman cancel review-42
```

The commands use separate terminals while the turn is running. Cancellation stops model work and active shell process groups. A process that survives the kill timeout leaves the run in `cancel_requested`; inspect it with `agentman status` or the run API.

## Fan out one run per input line

Run from the workspace and provide a line for each request:

```sh
printf '%s\n' alpha beta gamma | devenv shell -- agentman pipe --each -j 2 "Classify this item"
```

The `-j 2` value limits concurrent turns from this client invocation. Each line is an ordinary run. The default uses one ephemeral thread per line. Output follows input order.

Use `--format jsonl` to keep one result record for every input, including failures:

```sh
printf '%s\n' alpha beta | devenv shell -- agentman pipe --each --format jsonl "Classify this item"
```

The bound applies only to the command invocation. The daemon does not serialize requests. See [CLI output modes]({{< relref "/reference/cli.md" >}}) for output and exit behavior.
