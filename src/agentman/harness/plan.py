"""Check a harness request before the workflow starts, and resolve it to a plan.

Every refusal here becomes a 422 before any run row or thread exists. The plan
is plain data: the DBOS workflow records it as part of the turn.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path

from pydantic import BaseModel

from agentman.config import Config
from agentman.harness.argv import PI_READ_ONLY_TOOLS, flag_of
from agentman.harness.confine import confine_refusal
from agentman.harness.hosts import HOSTS, HarnessHosts, split_model
from agentman.protocol import (
    DEFAULT_HARNESS_TIMEOUT_SECONDS,
    HARNESS_MODEL_PREFIX,
    MAX_HARNESS_TIMEOUT_SECONDS,
    TurnRequest,
)


class HarnessRefused(Exception):
    """The request cannot run on a harness host. The daemon answers 422."""


class HarnessPlan(BaseModel):
    """A harness turn after the daemon checked it."""

    host: str
    host_model: str | None = None
    bin: str
    host_version: str | None = None
    cwd: str
    mode: str = "read-only"
    timeout_seconds: int
    allowed_tools: list[str] | None = None
    extra_args: list[str] = []
    # The absolute path of ``bwrap`` for a confined turn, else ``None``.
    bwrap: str | None = None

    @property
    def confine(self) -> bool:
        return self.bwrap is not None


async def plan_harness(request: TurnRequest, *, config: Config, hosts: HarnessHosts) -> HarnessPlan | None:
    """Return the plan of a harness turn, or ``None`` for a model that is not a harness model.

    Raise :class:`HarnessRefused` for a request that cannot run.
    """
    if not request.model.startswith(HARNESS_MODEL_PREFIX):
        if request.harness is not None:
            raise HarnessRefused(f"`harness` options need a `harness:<host>` model, not {request.model!r}")
        return None

    name, host_model = split_model(request.model)
    if name not in HOSTS:
        raise HarnessRefused(f"unknown harness host {name!r}; known hosts: {', '.join(HOSTS)}")
    if host_model is not None and (not host_model or host_model.startswith("-") or "\0" in host_model):
        raise HarnessRefused(f"the host model in {request.model!r} is not valid")
    if request.max_transport_retries is not None:
        raise HarnessRefused("a harness model cannot enforce `max_transport_retries`; send the turn without it")

    status = await hosts.status(name)
    if not status.available or status.path is None:
        raise HarnessRefused(
            f"the harness host {name!r} is not available: no executable found; "
            f"install it on the daemon PATH or set `harness_bin.{name}` in the global config"
        )

    options = request.harness
    bwrap = hosts.locate_bwrap() if options is not None and options.confine else None
    if options is not None and options.confine:
        refusal = confine_refusal(name, bwrap)
        if refusal is not None:
            raise HarnessRefused(refusal)
    mode = options.mode if options is not None else "read-only"
    if mode == "write" and not config.harness_write_allowed:
        raise HarnessRefused("`mode: write` is off; set `harness_allow_write: true` in the global config to allow it")

    allowed_tools = options.allowed_tools if options is not None else None
    extra_args = list(options.extra_args) if options is not None else []
    _check_tools(name, mode, allowed_tools)
    _check_extra_args(name, extra_args)
    timeout = options.timeout_seconds if options is not None else DEFAULT_HARNESS_TIMEOUT_SECONDS
    return HarnessPlan(
        host=name,
        host_model=host_model if host_model is not None else HOSTS[name].default_model,
        bin=status.path,
        host_version=status.version,
        cwd=_resolve_cwd(request.workspace, options.cwd if options is not None else None),
        mode=mode,
        timeout_seconds=min(timeout, MAX_HARNESS_TIMEOUT_SECONDS),
        allowed_tools=allowed_tools,
        extra_args=extra_args,
        bwrap=bwrap,
    )


def _check_tools(name: str, mode: str, allowed_tools: list[str] | None) -> None:
    if allowed_tools is None:
        return
    if not HOSTS[name].tool_flag:
        raise HarnessRefused(f"the host {name!r} has no tool list flag, so `allowed_tools` is not allowed")
    if not allowed_tools:
        raise HarnessRefused("`allowed_tools` is empty; name at least one tool or omit it")
    for tool in allowed_tools:
        if not tool or tool.startswith("-") or "," in tool or "\0" in tool:
            raise HarnessRefused(f"the tool name {tool!r} is not valid")
    if name == "pi" and mode == "read-only":
        outside = [tool for tool in allowed_tools if tool not in PI_READ_ONLY_TOOLS]
        if outside:
            raise HarnessRefused(
                f"Pi in read-only mode allows only {', '.join(PI_READ_ONLY_TOOLS)}; refused: {', '.join(outside)}"
            )


def _check_extra_args(name: str, words: Sequence[str]) -> None:
    own = HOSTS[name].own_flags
    for word in words:
        if "\0" in word:
            raise HarnessRefused("an `extra_args` word holds a NUL character")
        if word.startswith("-") and flag_of(word) in own:
            raise HarnessRefused(f"`extra_args` repeats the flag {flag_of(word)!r}, which the daemon sets for {name}")


def _resolve_cwd(workspace: str, cwd: str | None) -> str:
    """Return the real path of the host working folder. It must be a folder inside the workspace."""
    root = Path(os.path.realpath(workspace))
    if cwd is not None and "\0" in cwd:
        raise HarnessRefused("`cwd` holds a NUL character")
    target = Path(os.path.realpath(root / cwd)) if cwd is not None else root
    if not target.is_relative_to(root):
        raise HarnessRefused("`cwd` is outside the request workspace")
    if not target.is_dir():
        raise HarnessRefused("`cwd` is not a folder")
    return str(target)


__all__ = ["HarnessPlan", "HarnessRefused", "plan_harness"]
