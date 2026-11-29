---
title: "Configure and run the daemon"
description: "Set global daemon configuration, apply migrations, and run the foreground service."
weight: 20
draft: false
---

The daemon owns the only PostgreSQL connection. The CLI reads and writes through its Unix socket.

## Configure global values

Create `$XDG_CONFIG_HOME/agentman/agentman.yaml`, or `~/.config/agentman/agentman.yaml` when `XDG_CONFIG_HOME` is unset:

```yaml
database_url: postgresql+asyncpg://<role>@127.0.0.1:5433/agentman
socket: /run/user/<uid>/agentman.sock
router_key_env: OPENAI_API_KEY
```

Replace `<role>` and `<uid>`. Keep credentials in environment variables. The config stores the name of the environment variable, not the API key value.

`database_url`, `socket`, `router_url`, `router_key_env`, `harness_allow_write`, and `harness_bin.<host>` are global-only keys. Repository config accepts only `agent` and `model`.

## Start the development service

Start the project database from the repository root:

```sh
devenv up -d
```

Apply migrations in another terminal:

```sh
devenv shell -- agentman migrate
```

Start the daemon in the foreground:

```sh
devenv shell -- agentman serve
```

Keep the process running while clients use the socket. The command does not daemonize itself.

## Check configuration and versions

Print effective values and their sources:

```sh
devenv shell -- agentman config
devenv shell -- agentman version
```

The package and socket protocol versions must match between client and daemon. For socket activation, `agentman serve --systemd-socket` requires exactly one listening descriptor from systemd. The repository does not activate the machine-wide service.
