"""Run a host inside ``bwrap`` (bubblewrap), so it sees only its working folder.

``HarnessOptions.confine`` turns this on. The sandbox has these parts:

- ``/nix/store`` and the system folders the host needs to run, read-only.
- A new, empty home folder and ``/tmp``. Nothing from the real home reaches the host.
- The working folder (``cwd``): read-write in ``write`` mode, read-only otherwise.
- The prompt file of the turn, read-only.
- A minimal config folder of the host, read-write. For Pi it holds one provider.
- The network and the key, because the host calls a model API. Confinement limits the filesystem only.

The sandbox has no key file and no ``cat``. The daemon runs the key command of the
Pi provider (``apiKey: "!cat ..."``) outside the sandbox, before the turn. It
passes the value to the host as an environment variable, and the config of the
host names that variable. The daemon never logs, prints, or records a key value.
The daemon builds the argv as a list, so no shell reads a path.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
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


KEY_COMMAND_TIMEOUT_SECONDS = 10.0
_ENV_PASS_NAMES = ("PATH", "HOME", "LANG")


class KeyCommandError(Exception):
    """A key command of the host config did not give a key. The text names the command, never its output."""


def prepare_pi_agent_dir(
    directory: Path, *, host_model: str | None, environ: Mapping[str, str], timeout: float = KEY_COMMAND_TIMEOUT_SECONDS
) -> dict[str, str]:
    """Write the minimal Pi config into ``directory``. Return the key variables of the host.

    The host model ``<provider>/<model>`` names one provider. The file
    ``models.json`` of the real Pi folder is read, and only that provider entry
    is copied. The other providers, with their keys, stay out of the sandbox.

    A ``!command`` value (the ``apiKey`` and the header values) cannot run in the
    sandbox. The daemon runs it here, outside, and the copied entry names an
    environment variable instead, as ``${NAME}`` (the Pi 1.x form). The result maps each variable name to its value.
    It raises ``KeyCommandError`` when a command gives no key.

    A provider that the file does not list is a built-in one: it needs the key
    variable, and the folder gets no ``models.json``.
    """
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    provider = host_model.split("/", 1)[0] if host_model and "/" in host_model else None
    if provider is None:
        return {}
    home = real_home(environ)
    source = Path(environ.get("PI_CODING_AGENT_DIR") or Path(home) / ".pi" / "agent") / "models.json"
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    providers = data.get("providers") if isinstance(data, dict) else None
    entry = providers.get(provider) if isinstance(providers, dict) else None
    if not isinstance(entry, dict):
        return {}
    entry = dict(entry)
    key_env: dict[str, str] = {}
    base = re.sub(r"[^A-Za-z0-9]", "_", provider).upper()
    if _is_command(entry.get("apiKey")):
        name = f"{base}_API_KEY"
        key_env[name] = _run_key_command(provider, entry["apiKey"][1:], environ, timeout)
        entry["apiKey"] = "${" + name + "}"
    headers = entry.get("headers")
    if isinstance(headers, dict):
        headers = dict(headers)
        for header, value in list(headers.items()):
            if _is_command(value):
                name = f"AGENTMAN_{base}_HEADER_{re.sub(r'[^A-Za-z0-9]', '_', str(header)).upper()}"
                key_env[name] = _run_key_command(provider, value[1:], environ, timeout)
                headers[header] = "${" + name + "}"
        entry["headers"] = headers
    target = directory / "models.json"
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump({"providers": {provider: entry}}, handle)
    return key_env


def _is_command(value: object) -> bool:
    return isinstance(value, str) and value.startswith("!") and len(value) > 1


def _run_key_command(provider: str, command: str, environ: Mapping[str, str], timeout: float) -> str:
    """Run a key command the way Pi does: ``sh -c`` with no input. Return its trimmed output.

    The error text names the command and the reason. It never holds the output.
    """
    where = f"the key command of the provider {provider!r} (`{command}`)"
    env = {name: environ[name] for name in _ENV_PASS_NAMES if name in environ}
    env["HOME"] = real_home(environ)
    env.setdefault("PATH", "/usr/bin:/bin")
    try:
        process = subprocess.Popen(
            ["/bin/sh", "-c", command],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            cwd=env["HOME"] if os.path.isdir(env["HOME"]) else "/",
            start_new_session=True,
        )
    except OSError as error:
        raise KeyCommandError(f"{where} did not start: {error.strerror or type(error).__name__}") from None
    try:
        output, _ = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            process.kill()
        process.communicate()
        raise KeyCommandError(f"{where} did not end in {timeout:g} seconds") from None
    if process.returncode != 0:
        raise KeyCommandError(f"{where} failed with exit code {process.returncode}")
    key = output.decode("utf-8", errors="replace").strip()
    if not key:
        raise KeyCommandError(f"{where} printed no key")
    return key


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
    "KeyCommandError",
    "SYSTEM_PATHS",
    "confine_argv",
    "confine_refusal",
    "confined_env",
    "default_setup",
    "prepare_pi_agent_dir",
]
