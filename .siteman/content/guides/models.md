---
title: "Choose a model provider"
description: "Configure inferference, hosted providers, or a local harness host."
weight: 30
draft: false
---

The model prefix selects the runtime path. Configure secrets in the daemon environment, not in agent specs or repository config.

## Use inferference

Set a model such as `inferference:<model>` in `.agentman/agentman.yaml`. Replace `<model>` with a resident model or supported alias. The daemon resolves aliases through the router. Typed output requires the router's `SCHEMA` capability. The default string output does not require it.

If placement resolution cannot find the router, set the global `router_url`. Set `router_key_env` to the environment variable that holds a required router key. The default variable name is `OPENAI_API_KEY`.

## Use a hosted provider

Supported prefixes include `anthropic:`, `openai:`, and `google-gla:`. Give the daemon the provider key through its environment:

| Prefix | Environment variable |
| --- | --- |
| `anthropic:` | `ANTHROPIC_API_KEY` |
| `openai:` | `OPENAI_API_KEY` |
| `google-gla:` | `GOOGLE_API_KEY` or legacy `GEMINI_API_KEY` |

The daemon refuses a missing key or unknown prefix before it creates a run. It does not log keys or include them in errors. `--max-transport-retries` applies only to inferference models.

## Use a harness host

The supported harness names are `harness:claude`, `harness:codex`, and `harness:pi`. The matching program must be installed and logged in for the daemon user. The daemon runs one synchronous host turn. It does not store the host event stream.

The default harness mode is read-only. Write mode requires `harness_allow_write: true` in the global config and runs with the daemon user's filesystem rights. Set `harness_bin.<host>` only to an absolute path. See the [harness reference](https://github.com/Bullish-Intelligence/agentman/blob/main/docs/reference.md#harness-backends) for per-host limits.

## Diagnose model failures

- An unknown model prefix or missing hosted key produces a refusal before a run starts.
- A router capability failure returns an unavailable service error.
- A typed inferference request can fail when the model lacks `SCHEMA` support.
- A harness request fails when the host is absent, the mode is refused, or an option does not match the selected backend.
