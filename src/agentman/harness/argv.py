"""Pure argv builders, one for each host. The tests hold the golden argv of each.

The argv never holds the prompt. Claude and Codex read it from stdin. Pi reads
it from an ``@file`` argument. The table is in ADR 0003.
"""

from __future__ import annotations

import json
from typing import Any

PROMPT_FILE_PLACEHOLDER = "<prompt-file>"
SCHEMA_FILE_PLACEHOLDER = "<schema-file>"

PI_READ_ONLY_TOOLS = ("read", "grep", "find", "ls")
"""The Pi tools that a read-only turn may use."""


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
