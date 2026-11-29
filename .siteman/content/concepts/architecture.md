---
title: "Architecture"
description: "How clients, the Unix-socket daemon, DBOS, and PostgreSQL divide work."
weight: 10
draft: false
---

agentman has a client process and a daemon process. The client resolves repository-specific values. The daemon owns PostgreSQL and executes one durable workflow per run.

## Request path

1. The client resolves the workspace, config, agent specification, output type, model, and thread choice.
2. The repository interpreter creates JSON Schema for typed output.
3. The client sends JSON over HTTP on the Unix socket. It sends the schema, not a repository Python object.
4. The daemon validates the request and starts one DBOS workflow.
5. The workflow runs a pydantic-ai agent or one harness host process.
6. The daemon writes product state and journal events to PostgreSQL. It streams live events to the client.
7. The client validates the final output in the repository interpreter.

## Identity and ownership

| Record | Owner | Meaning |
| --- | --- | --- |
| Agent | Client/spec loader | Instructions, output type, and optional tools. |
| Thread | PostgreSQL product store | Conversation identity within one resolved workspace. |
| Run | DBOS and agentman stores | One turn. The DBOS workflow id is the canonical run id. |
| Journal event | `step_persistence` | Durable model, tool, snapshot, and message evidence. |
| SSE frame | Live daemon connection | Temporary presentation of run events. |

The daemon is the only PostgreSQL client. Even CLI thread and status reads go through the socket.

## Model boundaries

The daemon supports inferference, hosted provider, and harness model paths. For inferference, the daemon resolves router capabilities and model aliases. Hosted provider keys come from the daemon process environment. Harness models execute a single host program as one DBOS step.

The harness path does not read thread history and does not store the host event stream. The final response and selected metadata are recorded. See [provider setup]({{< relref "../guides/models.md" >}}).

## Concurrency

The daemon does not put turns behind a shared queue, lock, or exclusive connection. `pipe --each -j N` bounds only the client invocation that started it. It creates ordinary independent runs.

The [architecture source](https://github.com/Bullish-Intelligence/agentman/blob/main/docs/architecture.md) documents model resolution, process ownership, and streaming details.
