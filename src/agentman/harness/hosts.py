"""The harness hosts: a fixed table, discovery, the child environment, and the prompt text.

The program name comes from this table. The request cannot name a program. The
daemon finds the program on its ``PATH``, or at the absolute path of the global
config key ``harness_bin.<name>``.
"""

from __future__ import annotations

import asyncio
import json
import os
import pwd
import re
import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agentman.processes import stop_process_groups

VERSION_TIMEOUT_SECONDS = 10.0
"""The time a ``--version`` probe gets."""

_VERSION_LIMIT = 200


@dataclass(frozen=True)
class HostSpec:
    """The fixed facts of one host program."""

    name: str
    program: str
    # Environment variables that hold a key of this host. No other key variable reaches the child.
    key_vars: tuple[str, ...]
    # Environment variables that point at the config or session folders of this host.
    config_vars: tuple[str, ...]
    # Flags that the daemon sets. An ``extra_args`` word may not repeat one.
    own_flags: frozenset[str]
    # ``True`` when the host has a flag for a tool list.
    tool_flag: bool
    # The model that the daemon passes when the request names none. ``None`` keeps the host default.
    default_model: str | None = None
    # ``True`` when the daemon can run this host inside ``bwrap`` (``HarnessOptions.confine``).
    can_confine: bool = False
    # Key variables that reach the host only in a confined turn, because the host
    # cannot read its login from a config file there.
    confine_vars: tuple[str, ...] = ()


PI_DEFAULT_MODEL = "deepseek/deepseek-flash"
"""The Pi model that ``harness:pi`` uses when the request names no host model."""

# Pi reads its login from ``PI_CODING_AGENT_DIR``. It gets no key variable, because
# its provider key variables (``OPENAI_API_KEY`` and others) can hold the router key.
HOSTS: dict[str, HostSpec] = {
    "claude": HostSpec(
        name="claude",
        program="claude",
        key_vars=("ANTHROPIC_API_KEY",),
        config_vars=("CLAUDE_CONFIG_DIR",),
        own_flags=frozenset(
            {
                "-p",
                "--print",
                "--output-format",
                "--input-format",
                "--session-id",
                "--resume",
                "--continue",
                "--no-session-persistence",
                "--restricted",
                "--permission-mode",
                "--permission-prompts",
                "--dangerously-skip-permissions",
                "--allow-dangerously-skip-permissions",
                "--model",
                "--allowedTools",
                "--json-schema",
            }
        ),
        tool_flag=True,
    ),
    "codex": HostSpec(
        name="codex",
        program="codex",
        key_vars=("CODEX_API_KEY",),
        config_vars=("CODEX_HOME",),
        own_flags=frozenset(
            {
                "--json",
                "--skip-git-repo-check",
                "-C",
                "--cd",
                "-s",
                "--sandbox",
                "--full-auto",
                "--dangerously-bypass-approvals-and-sandbox",
                "-m",
                "--model",
                "--output-schema",
                "-o",
                "--output-last-message",
                "--ephemeral",
            }
        ),
        tool_flag=False,
    ),
    "pi": HostSpec(
        name="pi",
        program="pi",
        key_vars=(),
        config_vars=("PI_CODING_AGENT_DIR", "PI_CODING_AGENT_SESSION_DIR"),
        own_flags=frozenset(
            {
                "-p",
                "--print",
                "--mode",
                "--session-id",
                "--session",
                "--session-dir",
                "--no-session",
                "--tools",
                "-t",
                "--no-tools",
                "--model",
            }
        ),
        tool_flag=True,
        default_model=PI_DEFAULT_MODEL,
        can_confine=True,
        confine_vars=("DEEPSEEK_API_KEY",),
    ),
}

_PASS_NAMES = ("PATH", "HOME", "LANG")
_PASS_PREFIXES = ("XDG_", "LC_")


def split_model(model: str) -> tuple[str, str | None]:
    """Split ``harness:<host>[:<model>]`` into the host name and the optional host model."""
    rest = model.removeprefix("harness:")
    host, separator, host_model = rest.partition(":")
    return host, (host_model if separator else None)


def real_home(environ: Mapping[str, str]) -> str:
    """Return the home folder of the daemon user. The host logins live there."""
    home = environ.get("HOME")
    if home:
        return home
    return pwd.getpwuid(os.getuid()).pw_dir


def child_env(
    host: HostSpec, environ: Mapping[str, str], *, router_key_env: str | None = None, confined: bool = False
) -> dict[str, str]:
    """Return the environment of a host process.

    The child gets ``PATH``, the real ``HOME``, ``LANG``, the ``XDG_*`` and
    ``LC_*`` variables, the key variables of this host, and the config variables
    of this host. It never gets the router key, the database URL, or the key of
    another host. A confined turn also gets the ``confine_vars`` of this host.
    """
    allowed = set(_PASS_NAMES) | set(host.key_vars) | set(host.config_vars)
    if confined:
        allowed |= set(host.confine_vars)
    env = {
        name: value
        for name, value in environ.items()
        if (name in allowed or name.startswith(_PASS_PREFIXES)) and name != router_key_env
    }
    env["HOME"] = real_home(environ)
    env.setdefault("PATH", "/usr/bin:/bin")
    return env


def secret_values(environ: Mapping[str, str], *, router_key_env: str | None = None) -> list[str]:
    """Return the key values that the daemon scrubs from the host text it stores.

    These are the values of every host key variable (confined ones too) and of the router key. A
    short value is left out: it would match ordinary text.
    """
    names = {name for spec in HOSTS.values() for name in spec.key_vars + spec.confine_vars}
    if router_key_env:
        names.add(router_key_env)
    values = {environ[name] for name in names if environ.get(name)}
    return sorted((value for value in values if len(value) >= 8), key=len, reverse=True)


def scrub(text: str, secrets: list[str]) -> str:
    """Replace each secret value in ``text``."""
    for secret in secrets:
        text = text.replace(secret, "[redacted]")
    return text


def render_prompt(instructions: str | None, prompt: str, *, schema: dict[str, Any] | None = None) -> str:
    """Return the text that a host reads: the instructions, a ``---`` line, then the prompt.

    A ``schema`` is for a host with no schema flag. The text then ends with an
    instruction to answer with one JSON value of that schema.
    """
    parts = [f"{instructions}\n---\n{prompt}" if instructions else prompt]
    if schema is not None:
        parts.append(
            "---\nAnswer with one JSON value only. Print no other text. "
            f"The value must match this JSON Schema:\n{json.dumps(schema, separators=(',', ':'))}"
        )
    return "\n\n".join(parts)


def agent_instructions(agent_spec: Mapping[str, Any]) -> str | None:
    """Return the instruction text of an agent spec, or ``None`` when it has none."""
    value = agent_spec.get("instructions")
    if isinstance(value, str):
        return value or None
    if isinstance(value, list):
        words = [item for item in value if isinstance(item, str) and item]
        return "\n\n".join(words) or None
    return None


@dataclass(frozen=True)
class HostStatus:
    """What discovery knows about one host."""

    name: str
    path: str | None
    version: str | None
    available: bool

    def health(self) -> dict[str, Any]:
        return {"name": self.name, "version": self.version, "available": self.available}


class HarnessHosts:
    """Find the host programs and read their versions.

    A version probe runs ``<program> --version``, never with a prompt. The result
    is cached by the path, the size, and the change time of the program, so a
    health request is cheap after the first one.
    """

    def __init__(
        self,
        bin_overrides: Mapping[str, str | None],
        environ: Mapping[str, str] | None = None,
        *,
        bwrap_bin: str | None = None,
    ) -> None:
        self._overrides = {name: path for name, path in bin_overrides.items() if path}
        self._bwrap_bin = bwrap_bin
        self._environ = environ if environ is not None else os.environ
        self._versions: dict[tuple[str, int, int], str | None] = {}

    def locate(self, name: str) -> str | None:
        """Return the absolute path of a host program, or ``None`` when it is missing."""
        override = self._overrides.get(name)
        if override is not None:
            return override if os.access(override, os.X_OK) and Path(override).is_file() else None
        return shutil.which(HOSTS[name].program, path=self._environ.get("PATH"))

    def locate_bwrap(self) -> str | None:
        """Return the absolute path of ``bwrap``, or ``None`` when it is missing.

        The global key ``bwrap_bin`` wins. A key that names a file that is not
        executable gives ``None``: the daemon does not fall back to the ``PATH``.
        """
        if self._bwrap_bin is not None:
            path = self._bwrap_bin
            return path if os.access(path, os.X_OK) and Path(path).is_file() else None
        return shutil.which("bwrap", path=self._environ.get("PATH"))

    async def status(self, name: str) -> HostStatus:
        path = self.locate(name)
        if path is None:
            return HostStatus(name=name, path=None, version=None, available=False)
        return HostStatus(name=name, path=path, version=await self._version(name, path), available=True)

    async def probe(self) -> list[HostStatus]:
        return list(await asyncio.gather(*(self.status(name) for name in HOSTS)))

    async def _version(self, name: str, path: str) -> str | None:
        try:
            info = os.stat(path)
        except OSError:
            return None
        key = (path, info.st_size, info.st_mtime_ns)
        if key not in self._versions:
            self._versions[key] = await _read_version(name, path, self._environ)
        return self._versions[key]


async def _read_version(name: str, path: str, environ: Mapping[str, str]) -> str | None:
    try:
        process = await asyncio.create_subprocess_exec(
            path,
            "--version",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=child_env(HOSTS[name], environ),
            start_new_session=True,
        )
    except OSError:
        return None
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), VERSION_TIMEOUT_SECONDS)
    except TimeoutError:
        await stop_process_groups([process.pid])
        await process.wait()
        return None
    if process.returncode != 0:
        return None
    return parse_version(stdout.decode("utf-8", "replace"))


def parse_version(text: str) -> str | None:
    """Return the version token of the first line of ``--version`` output, else that line."""
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        match = re.search(r"\d+\.\d+\.\d+[\w.+-]*", line)
        return (match.group(0) if match else line)[:_VERSION_LIMIT]
    return None


__all__ = [
    "HOSTS",
    "PI_DEFAULT_MODEL",
    "HarnessHosts",
    "HostSpec",
    "HostStatus",
    "agent_instructions",
    "child_env",
    "parse_version",
    "real_home",
    "render_prompt",
    "scrub",
    "secret_values",
    "split_model",
]
