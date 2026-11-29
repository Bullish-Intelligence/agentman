---
title: "Quickstart"
description: "Start the local PostgreSQL service, configure agentman, and run a first turn."
weight: 10
draft: false
---

Use this guide to run agentman from a Linux checkout. It starts the repository's PostgreSQL service and a foreground daemon.

## Prerequisites

- Clone the agentman repository.
- Install devenv and Nix.
- Use a Python version accepted by the project, Python 3.13 or newer.
- Choose an available model provider. This guide uses `inferference:<model>`.
- Ensure that the daemon has a writable Unix runtime directory.

The project devenv starts PostgreSQL on `127.0.0.1:5433`. It creates the `agentman` database. Do not use the separate service on port `5432` for this guide.

## Enter devenv and start PostgreSQL

Run these commands from the repository root. Open a second terminal for the daemon and client commands.

```sh
devenv shell
uv sync --all-extras
devenv up -d
```

The first command opens the pinned environment. The second installs the application and development dependencies from `uv.lock`. The third starts the project services.

## Configure the daemon

Create `$XDG_CONFIG_HOME/agentman/agentman.yaml`. If `XDG_CONFIG_HOME` is unset, use `~/.config/agentman/agentman.yaml`.

```yaml
database_url: postgresql+asyncpg://<role>@127.0.0.1:5433/agentman
socket: /run/user/<uid>/agentman.sock
```

Replace `<role>` with a Postgres role that can create and use the application schemas. Replace `<uid>` with the current user id. Do not commit this file or its credentials.

Check the resolved configuration:

```sh
devenv shell -- agentman config
```

The CLI prints each value with its source. The socket defaults to `$XDG_RUNTIME_DIR/agentman.sock`; it falls back to `/run/user/<uid>/agentman.sock` when that directory exists.

## Apply database migrations

Run migrations once before starting the daemon:

```sh
devenv shell -- agentman migrate
```

The command creates the `agentman` and `step_persistence` schemas. DBOS creates and owns its tables in the same database. The daemon does not create tables while handling requests.

## Start the daemon

Run this command in the second terminal and keep it open:

```sh
devenv shell -- agentman serve
```

The daemon runs in the foreground and listens on the configured Unix socket. The development client does not start a missing daemon automatically.

## Define a typed agent

In the repository root, create `.agentman/agentman.yaml`:

```yaml
agent: reviewer
model: inferference:<model>
```

Replace `<model>` with a resident model name that your inferference router reports. Repository configuration can set only `agent` and `model`.

Create `.agentman/reviewer.yaml`:

```yaml
name: reviewer
instructions: Review the supplied change and report concrete findings.
output: models:Review
```

Create `.agentman/models.py`:

```python
from pydantic import BaseModel


class Review(BaseModel):
    summary: str
    findings: list[str]
```

The client resolves `models:Review` in the repository interpreter. The daemon receives the generated JSON Schema. It does not import `models.py`.

## Run the first turn

Create a named thread and send a request from the repository root:

```sh
devenv shell -- agentman new review
devenv shell -- agentman send --json "Review the current working tree."
```

The second command prints validated JSON. `agentman status` shows the current thread and latest run. `agentman ls` lists the workspace's threads.

## If a step fails

- If `agentman config` reports a missing database URL, add `database_url` to the global file.
- If migration fails to connect, confirm that devenv PostgreSQL runs on port `5433` and that the role can access the database.
- If a client command reports a missing socket, start `agentman serve` in the second terminal.
- If the model is unknown, query the router for a resident model name and update `.agentman/agentman.yaml`.
- If typed output fails validation, check the model's returned fields against `.agentman/models.py`.

For hosted providers and harness hosts, see [model setup]({{< relref "guides/models.md" >}}). The existing [getting started document](https://github.com/Bullish-Intelligence/agentman/blob/main/docs/getting-started.md) covers the broader development path.
