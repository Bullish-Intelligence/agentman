---
title: "Troubleshooting"
description: "Check common setup, model, protocol, and recovery failures."
weight: 60
draft: false
---

Use the command output and daemon state to identify the failing boundary. Agentman uses exit code `2` for infrastructure or configuration errors and code `1` for a run finding.

## The CLI cannot connect

**Symptom:** the command reports that the socket is missing or the connection failed.

1. Run `devenv shell -- agentman config` from the workspace.
2. Confirm that `socket` points to a writable runtime path.
3. Start `devenv shell -- agentman serve` in another terminal.
4. Check that the package and protocol versions match with `agentman version`.

The development client does not start the daemon automatically.

## Migration cannot connect to PostgreSQL

**Symptom:** `agentman migrate` cannot reach the configured database.

1. Start the project service with `devenv up -d`.
2. Check that the URL uses `127.0.0.1:5433` for the project service.
3. Confirm the database role and URL in global config.
4. Run `devenv shell -- agentman migrate` again.

The project service does not use the unrelated Postgres instance on port `5432`.

## The daemon refuses a model

**Symptom:** a turn fails before it creates a run.

Check the model prefix and provider requirements. Hosted prefixes require a key in the daemon environment. Inferference requires a known resident model. A typed inferference request also requires `SCHEMA` support. Use [model setup]({{< relref "guides/models.md" >}}).

## Typed output fails validation

**Symptom:** the CLI reports a finding after the model returns output.

Check the Python output type and the returned fields. The repository interpreter validates the result. The daemon does not import the output type.

## Resume is refused

**Symptom:** the daemon rejects `agentman resume`.

Read the refusal and inspect `agentman status`. The run may be unknown, terminal, attached to another workspace, or have an unresolved effect. The policy does not replay an unknown side effect.

## A turn fails or the stream ends

Use `agentman status` and `agentman show` to inspect durable state. A failed turn may have recorded tool or model work. Do not assume the side effect did not occur. The journal, not the live stream, is authoritative.
