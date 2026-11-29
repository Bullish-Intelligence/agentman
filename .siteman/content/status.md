---
title: "Status and scope"
description: "Current implementation boundaries and the work that remains proposed or unverified."
weight: 70
draft: false
---

This page describes the current repository evidence. An implemented feature is not proof of a machine-wide or production deployment.

## Implemented behavior

| Area | Current state | Boundary |
| --- | --- | --- |
| CLI and daemon | Implemented and covered by tests. | Development runs the daemon in the foreground. |
| Typed agents | Implemented. | The client resolves and validates Python output types. |
| Threads and runs | Persisted in PostgreSQL. | Thread names label; ids identify. |
| Run journal | Records events, snapshots, messages, and supported tool effects. | Server-sent events are only a live view. |
| Recovery | Applies a policy to stored workflow and effect facts. | Unknown side effects are not replayed automatically. |
| Cancellation | Stops model work and running shell process groups. | A daemon restart loses its process list. |
| Hosted models | Supported for Anthropic, OpenAI, and Google prefixes. | Live provider behavior depends on each provider and key. |
| Harness models | Supported for Claude Code, Codex, and Pi. | One synchronous host turn runs per agentman run. |
| Systemd socket handoff | Implemented and tested in daemon code. | Machine unit activation is configured outside this repository. |

## Recovery limits

Recording does not mean that every external effect happens exactly once. A harness crash can leave file changes that the daemon cannot inspect. A client disconnect cancels the turn. A resumed workflow can still be refused when an effect is unresolved.

`coder` tools include an unrestricted shell. Commands run with the daemon user's rights. The daemon's Unix socket is the access boundary.

## Proposed work

Detached coding-agent jobs remain proposed in [ADR 0002](https://github.com/Bullish-Intelligence/agentman/blob/main/docs/adr/0002-external-coding-agent-jobs.md). A job id, approval waits, spend limits, isolated worktrees, and a stored host event stream are not current harness features.

The [overview](https://github.com/Bullish-Intelligence/agentman/blob/main/docs/overview.md) and [roadmap](https://github.com/Bullish-Intelligence/agentman/blob/main/docs/roadmap.md) distinguish code support from operational acceptance and track open work.
