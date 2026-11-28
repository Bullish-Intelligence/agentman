"""Pure argv builders, one for each host. The tests hold the golden argv of each.

The argv never holds the prompt. Claude and Codex read it from stdin. Pi reads
it from an ``@file`` argument. The table is in ADR 0003.
"""

from __future__ import annotations

import copy
import json
from typing import Any

PROMPT_FILE_PLACEHOLDER = "<prompt-file>"
SCHEMA_FILE_PLACEHOLDER = "<schema-file>"

PI_READ_ONLY_TOOLS = ("read", "grep", "find", "ls")
"""The Pi tools that a read-only turn may use."""


_SCHEMA_LISTS = ("anyOf", "oneOf", "allOf", "prefixItems")
_SCHEMA_MAPS = ("$defs", "definitions", "properties", "patternProperties")
_SCHEMA_ONE = ("items", "not", "if", "then", "else", "contains")


def strict_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of a JSON Schema that OpenAI strict structured output accepts.

    Codex sends the schema to the OpenAI API in strict mode. Strict mode needs
    ``additionalProperties: false`` on every object, and every key of
    ``properties`` in ``required``. This function sets both on each object schema,
    also inside ``$defs``, ``properties``, ``items``, and ``anyOf``. It does not
    change the argument.

    Limit: the function does not rewrite an optional field as a nullable union.
    A model with optional fields is all-required for Codex. The client still
    validates the value against the real type.
    """
    result = copy.deepcopy(schema)
    _make_strict(result)
    return result


def _make_strict(node: Any) -> None:
    if not isinstance(node, dict):
        return
    if node.get("type") == "object" or "properties" in node:
        properties = node.get("properties")
        node["additionalProperties"] = False
        node["required"] = list(properties) if isinstance(properties, dict) else []
    for key in _SCHEMA_MAPS:
        children = node.get(key)
        if isinstance(children, dict):
            for child in children.values():
                _make_strict(child)
    for key in _SCHEMA_LISTS:
        children = node.get(key)
        if isinstance(children, list):
            for child in children:
                _make_strict(child)
    for key in _SCHEMA_ONE:
        _make_strict(node.get(key))


def claude_argv(
    program: str,
    *,
    mode: str,
    session_id: str,
    model: str | None = None,
    allowed_tools: list[str] | None = None,
    schema: dict[str, Any] | None = None,
    extra_args: list[str] | None = None,
) -> list[str]:
    """Return the Claude Code argv. The prompt goes on stdin."""
    argv = [program, "-p", "--output-format", "json", "--session-id", session_id]
    if mode == "read-only":
        argv += ["--restricted", "--permission-mode", "dontAsk"]
    else:
        argv += ["--permission-mode", "acceptEdits"]
    argv += ["--permission-prompts", "none"]
    if model is not None:
        argv += ["--model", model]
    if allowed_tools:
        argv += ["--allowedTools", ",".join(allowed_tools)]
    if schema is not None:
        argv += ["--json-schema", json.dumps(schema, separators=(",", ":"))]
    return argv + list(extra_args or [])


def codex_argv(
    program: str,
    *,
    mode: str,
    cwd: str,
    model: str | None = None,
    schema_file: str | None = None,
    extra_args: list[str] | None = None,
) -> list[str]:
    """Return the Codex argv. The prompt goes on stdin, named by the final ``-``."""
    sandbox = "read-only" if mode == "read-only" else "workspace-write"
    argv = [program, "exec", "--json", "--skip-git-repo-check", "-C", cwd, "-s", sandbox]
    if model is not None:
        argv += ["-m", model]
    if schema_file is not None:
        argv += ["--output-schema", schema_file]
    return argv + list(extra_args or []) + ["-"]


def pi_argv(
    program: str,
    *,
    mode: str,
    session_id: str,
    prompt_file: str,
    model: str | None = None,
    allowed_tools: list[str] | None = None,
    extra_args: list[str] | None = None,
) -> list[str]:
    """Return the Pi argv. The prompt is in ``prompt_file``."""
    argv = [program, "-p", "--mode", "json", "--session-id", session_id]
    if mode == "read-only":
        argv += ["--tools", ",".join(allowed_tools or PI_READ_ONLY_TOOLS)]
    elif allowed_tools:
        argv += ["--tools", ",".join(allowed_tools)]
    if model is not None:
        argv += ["--model", model]
    return argv + list(extra_args or []) + [f"@{prompt_file}"]


def flag_of(word: str) -> str:
    """Return the flag name of an argv word: the part before ``=``."""
    return word.split("=", 1)[0] if word.startswith("-") else word


__all__ = [
    "PI_READ_ONLY_TOOLS",
    "PROMPT_FILE_PLACEHOLDER",
    "SCHEMA_FILE_PLACEHOLDER",
    "claude_argv",
    "codex_argv",
    "flag_of",
    "pi_argv",
]
