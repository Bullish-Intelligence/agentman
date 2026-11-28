"""Install the fake harness host as the three host programs.

Each program is a small shell script. It sets ``FAKE_HOST`` and runs
``fake_host.py`` with the host name. A test points the daemon at the scripts
with the ``harness_bin.<name>`` config keys.
"""

from __future__ import annotations

import json
import shlex
import stat
import sys
from pathlib import Path
from typing import Any

FAKE_HOST = Path(__file__).with_name("fake_host.py")
NAMES = ("claude", "codex", "pi")


def install(directory: Path, behavior: dict[str, Any] | None = None) -> dict[str, str]:
    """Write one script for each host into ``directory``. Return ``name -> absolute path``."""
    directory.mkdir(parents=True, exist_ok=True)
    paths: dict[str, str] = {}
    for name in NAMES:
        script = directory / name
        script.write_text(
            "#!/bin/sh\n"
            f"export FAKE_HOST={shlex.quote(json.dumps(behavior or {}))}\n"
            f'exec {shlex.quote(sys.executable)} {shlex.quote(str(FAKE_HOST))} {name} "$@"\n',
            encoding="utf-8",
        )
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        paths[name] = str(script)
    return paths


def read_capture(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))
