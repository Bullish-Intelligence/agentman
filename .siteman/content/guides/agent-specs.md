---
title: "Define an agent"
description: "Create an agent specification with typed output and optional tools."
weight: 10
draft: false
---

An agent specification combines a pydantic-ai `AgentSpec` with agentman's `output` and `tools` fields. Store a repository specification in `.agentman/` or a global specification in the global agentman configuration directory.

## Create a specification

Create `.agentman/reviewer.yaml`:

```yaml
name: reviewer
instructions: Review the supplied change and report concrete findings.
output: models:Review
```

`name` identifies the agent. The file name provides the fallback name. `output` defaults to `str`. Set it to `module:Attribute` to use a Python output type.

## Add a Python output type

Create `.agentman/models.py`:

```python
from pydantic import BaseModel


class Review(BaseModel):
    summary: str
    findings: list[str]
```

The client imports the type in the repository interpreter, creates its JSON Schema, and validates the final result. The daemon receives the schema, not the Python type.

## Enable workspace tools

Add this field to the specification when the agent needs workspace tools:

```yaml
tools: coder
```

`coder` provides file tools and an unrestricted shell. Tool commands run with the daemon user's permissions. Enable it only when the workspace and daemon user are trusted.

## Select the specification

Set repository defaults in `.agentman/agentman.yaml`:

```yaml
agent: reviewer
model: inferference:<model>
```

Replace `<model>` with a model name available to the configured provider. A CLI `--agent` or `--model` value overrides the repository value. The full agent specification reference is in the [repository docs](https://github.com/Bullish-Intelligence/agentman/blob/main/docs/reference.md#agent-specifications).
