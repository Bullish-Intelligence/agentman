---
title: "Configuration reference"
description: "Config file locations, keys, precedence, and validation rules."
weight: 20
draft: false
---

The YAML file name is `agentman.yaml`. Global config controls the daemon. Repository config selects default agent and model values.

## File locations

```text
$XDG_CONFIG_HOME/agentman/agentman.yaml   global
~/.config/agentman/agentman.yaml          global fallback
<workspace>/.agentman/agentman.yaml       repository
```

The client searches the global XDG location first. Repository config is resolved from the workspace root.

## Precedence

```text
CLI flag → repository config → global config → built-in default
```

`agentman config` prints resolved values and their provenance. If `router_url` is unset, it can print the URL that inferference resolves.

## Keys

| Key | Scope | Default and constraints |
| --- | --- | --- |
| `agent` | Global and repository | `default`; names an agent specification. |
| `model` | Global and repository | Unset; accepts a supported model prefix and model name. |
| `database_url` | Global only | Required by daemon and migrations; `AGENTMAN_DATABASE_URL` can supply it for one-off use. |
| `socket` | Global only | `$XDG_RUNTIME_DIR/agentman.sock`, or `/run/user/<uid>/agentman.sock`. |
| `router_url` | Global only | Optional inferference endpoint override. |
| `router_key_env` | Global only | `OPENAI_API_KEY`; names the environment variable holding the key. |
| `harness_allow_write` | Global only | `false`; only boolean values are valid. |
| `harness_bin.claude`, `harness_bin.codex`, `harness_bin.pi` | Global only | Unset; values must be absolute paths. Otherwise, the daemon searches its `PATH`. |

The repository file accepts only `agent` and `model`. A global-only key in repository config is a configuration error. Never put API key values in either YAML file.

## Current thread state

The client stores a convenience pointer in `$XDG_STATE_HOME/agentman/current.json`, or `~/.local/state/agentman/current.json` when unset. The durable thread record stays in PostgreSQL. See [threads and runs]({{< relref "../guides/runs-and-threads.md" >}}).
