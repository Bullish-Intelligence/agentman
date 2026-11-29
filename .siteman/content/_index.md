---
title: "agentman"
description: "A durable CLI and daemon for typed agents."
---

Run typed agents while keeping a durable record of each run. agentman records model events, snapshots, messages, and supported tool effects.

The CLI sends requests to a Unix-socket daemon. The daemon stores records in PostgreSQL and runs each turn as a DBOS workflow. The client validates typed output in the repository's Python environment.

## Start with a task

{{< cards >}}
{{< card title="Run your first turn" href="quickstart/" >}}
Set up the local environment, configure the daemon, and send a typed request.
{{< /card >}}
{{< card title="Configure an agent" href="guides/agent-specs/" >}}
Choose instructions, an output type, and optional workspace tools.
{{< /card >}}
{{< card title="Use the CLI" href="reference/cli/" >}}
Find command syntax, output formats, exit codes, and stream behavior.
{{< /card >}}
{{< card title="Understand recovery" href="concepts/durability/" >}}
Learn what the journal records and when agentman refuses to resume a run.
{{< /card >}}
{{< /cards >}}

## What agentman records

Each accepted turn has one run identity across the CLI, pydantic-ai or harness execution, DBOS, and the journal. The journal is the durable source of truth. Server-sent events (SSE) provide a live view and can disconnect.

agentman does not promise exactly-once execution. It does not replay an unknown side effect after a crash. It records evidence and applies a refusal policy before recovery.

## Choose a reading path

- **Users:** read the [quickstart]({{< relref "quickstart.md" >}}), then the [CLI reference]({{< relref "reference/cli.md" >}}).
- **Operators:** read [daemon setup]({{< relref "guides/daemon.md" >}}) and [troubleshooting]({{< relref "troubleshooting.md" >}}).
- **Integrators:** read [agent specs]({{< relref "guides/agent-specs.md" >}}), [configuration]({{< relref "reference/configuration.md" >}}), and the [socket API]({{< relref "reference/protocol.md" >}}).
- **Contributors:** read [architecture]({{< relref "concepts/architecture.md" >}}), [persistence and recovery]({{< relref "concepts/durability.md" >}}), and [development]({{< relref "development.md" >}}).
- **Maintainers:** read [current status]({{< relref "status.md" >}}) and the detailed [roadmap](https://github.com/Bullish-Intelligence/agentman/blob/main/docs/roadmap.md).

The repository also keeps detailed [product and operations documentation](https://github.com/Bullish-Intelligence/agentman/tree/main/docs). That set records current status, proposed work, and the evidence for each boundary.
