"""Run a host inside ``bwrap`` (bubblewrap), so it sees only its working folder.

``HarnessOptions.confine`` turns this on. The sandbox has these parts:

- ``/nix/store`` and the system folders the host needs to run, read-only.
- A new, empty home folder and ``/tmp``. Nothing from the real home reaches the host.
- The working folder (``cwd``): read-write in ``write`` mode, read-only otherwise.
- The prompt file of the turn, read-only.
- A minimal config folder of the host, read-write. For Pi it holds one provider.
- The key files that the Pi provider entry names, read-only.
- The network and the key, because the host calls a model API. Confinement limits the filesystem only.

Nothing here prints or stores a key. The daemon builds the argv as a list, so no
shell reads a path.
"""

from __future__ import annotations

import json
import os
import shlex
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from agentman.harness.hosts import HOSTS, real_home

# Read-only paths that the host needs to run. A path that does not exist is skipped.
SYSTEM_PATHS = (
    "/nix/store",
    "/bin",
    "/usr",
    "/lib",
    "/lib64",
    "/etc/ssl",
    "/etc/static/ssl",
    "/etc/ca-certificates",
    "/etc/pki",
    "/etc/resolv.conf",
    "/etc/hosts",
    "/etc/nsswitch.conf",
)

# The prefixes where a host program needs no extra bind, because ``SYSTEM_PATHS`` holds them.
_BOUND_PREFIXES = ("/nix/store/", "/bin/", "/usr/", "/lib/", "/lib64/")

AGENT_DIR_PLACEHOLDER = "<agent-dir>"


@dataclass(frozen=True)
class ConfineSetup:
    """The per-run inputs of the sandbox, next to the plan."""

    agent_dir: str
    home: str
    prompt_file: str | None = None
    key_files: tuple[str, ...] = field(default_factory=tuple)


def default_setup(*, environ: Mapping[str, str] | None = None) -> ConfineSetup:
    """Return a setup with placeholders, for the run record."""
    return ConfineSetup(agent_dir=AGENT_DIR_PLACEHOLDER, home=real_home(environ if environ is not None else os.environ))


def confine_argv(bwrap: str, *, program_argv: list[str], cwd: str, writable: bool, setup: ConfineSetup) -> list[str]:
    """Return the argv that runs ``program_argv`` inside ``bwrap``.

    The order matters. A later mount covers an earlier one. The empty home folder
    and ``/tmp`` come first, then ``cwd``, then the per-run files, which may sit
    inside ``cwd`` or inside the home folder.
    """
    argv = [bwrap, "--die-with-parent", "--new-session", "--unshare-all", "--share-net"]
    for path in SYSTEM_PATHS:
        argv += ["--ro-bind-try", path, path]
    argv += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", setup.home]
    argv += ["--bind" if writable else "--ro-bind", cwd, cwd, "--chdir", cwd]
    for path in setup.key_files:
        argv += ["--ro-bind", path, path]
    if setup.prompt_file is not None:
        argv += ["--ro-bind", setup.prompt_file, setup.prompt_file]
    argv += ["--bind", setup.agent_dir, setup.agent_dir]
    program = os.path.realpath(program_argv[0])
    if not program.startswith(_BOUND_PREFIXES):
        argv += ["--ro-bind", program, program]
    # Name the real path of the program: a link under the real home folder is not in the sandbox.
    return argv + ["--", program, *program_argv[1:]]


def confined_env(env: Mapping[str, str], *, agent_dir: str, home: str) -> dict[str, str]:
    """Return the host environment of a confined turn.

    The host reads its config from ``agent_dir`` only. A session folder variable
    of the daemon would point outside the sandbox, so it goes.
    """
    result = {name: value for name, value in env.items() if name != "PI_CODING_AGENT_SESSION_DIR"}
    result["PI_CODING_AGENT_DIR"] = agent_dir
    result["HOME"] = home
    return result


def prepare_pi_agent_dir(directory: Path, *, host_model: str | None, environ: Mapping[str, str]) -> tuple[str, ...]:
    """Write the minimal Pi config into ``directory``. Return the key files to bind.

    The host model ``<provider>/<model>`` names one provider. The file
    ``models.json`` of the real Pi folder is read, and only that provider entry
    is copied. The other providers, with their keys, stay out of the sandbox.
    A provider that the file does not list is a built-in one: it needs the key
    variable, and the folder gets no ``models.json``.
    """
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    provider = host_model.split("/", 1)[0] if host_model and "/" in host_model else None
    if provider is None:
        return ()
    home = real_home(environ)
    source = Path(environ.get("PI_CODING_AGENT_DIR") or Path(home) / ".pi" / "agent") / "models.json"
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    providers = data.get("providers") if isinstance(data, dict) else None
    entry = providers.get(provider) if isinstance(providers, dict) else None
    if not isinstance(entry, dict):
        return ()
    target = directory / "models.json"
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump({"providers": {provider: entry}}, handle)
    return _key_files(_command_values(entry), home)


def _command_values(entry: Mapping[str, object]) -> list[str]:
    """Return the ``!command`` values of a provider entry: its ``apiKey`` and its header values."""
    values: list[object] = [entry.get("apiKey")]
    headers = entry.get("headers")
    if isinstance(headers, dict):
        values += list(headers.values())
    return [value[1:] for value in values if isinstance(value, str) and value.startswith("!")]


def _key_files(commands: Iterable[str], home: str) -> tuple[str, ...]:
    """Return the existing files that the key commands name. Only a file is bound, never a folder."""
    found: dict[str, None] = {}
    for command in commands:
        try:
            words = shlex.split(command)
        except ValueError:
            continue
        for word in words:
            candidate = home + word[1:] if word.startswith("~/") else word
            if candidate.startswith("/") and os.path.isfile(candidate):
                found[candidate] = None
    return tuple(found)


def confine_refusal(host: str, bwrap: str | None) -> str | None:
    """Return the refusal text of a confined request, or ``None`` when the daemon can run it."""
    if not HOSTS[host].can_confine:
        known = ", ".join(name for name, spec in HOSTS.items() if spec.can_confine)
        return f"`confine` is not supported for the host {host!r}; use a host that supports it: {known}"
    if bwrap is None:
        return (
            "`confine` needs bwrap, and the daemon found none; "
            "install bubblewrap on the daemon PATH or set `bwrap_bin` in the global config"
        )
    return None


__all__ = [
    "AGENT_DIR_PLACEHOLDER",
    "ConfineSetup",
    "SYSTEM_PATHS",
    "confine_argv",
    "confine_refusal",
    "confined_env",
    "default_setup",
    "prepare_pi_agent_dir",
]
