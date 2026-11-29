---
title: "Client and socket protocol"
description: "Client package boundary, Unix-socket API, and protocol compatibility."
weight: 30
draft: false
---

The `agentman-client` distribution contains the Unix-socket client, protocol models, config, discovery, and provider-neutral spec loader. It has no server dependencies. The `agentman` distribution contains the daemon, runtime, migrations, and CLI.

## Unix-socket API

The client sends HTTP over the configured Unix socket. Protocol version `4` exposes these routes:

| Method and path | Purpose |
| --- | --- |
| `GET /v1/health` | Report status, versions, capabilities, and harness availability. |
| `POST /v1/turns` | Start a turn and stream server-sent event envelopes. |
| `POST /v1/threads` | Create a thread. |
| `GET /v1/threads` | List threads for a workspace. |
| `POST /v1/threads/resolve` | Resolve a named thread. |
| `GET /v1/threads/{id}` | Read a thread view. |
| `GET /v1/runs/{id}` | Read a run record. |
| `POST /v1/status` | Read current thread/run status and effects. |
| `POST /v1/resume` | Request policy-checked DBOS resumption. |
| `POST /v1/runs/{id}/cancel` | Request cancellation. |

## Compatibility

The daemon advertises optional request features in `GET /v1/health`. A client sends a new optional field only when its capability is present. Clients ignore unknown response fields. The daemon rejects unknown request fields.

Additive response fields and optional request features do not change the protocol version. A breaking request change increments `PROTOCOL_VERSION`. Upgrade the client and daemon together when their versions differ.

The stream is a live view. The journal remains authoritative. Clients can deduplicate repeated events by `(run_id, event_ordinal)`, but they cannot restore an event that was never delivered. A client disconnect cancels its turn.

See the [protocol reference](https://github.com/Bullish-Intelligence/agentman/blob/main/docs/reference.md#unix-socket-http-api) for request fields and refusal behavior.
