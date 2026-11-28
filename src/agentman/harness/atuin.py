"""Find the Atuin thread of a native host session (ADR 0003, decision D12).

The lookup is best effort. It never raises. A missing program, a non-zero exit,
a timeout, or an answer with no thread gives ``None``, and the run goes on.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
from collections.abc import Mapping
from contextlib import suppress
from typing import Any

from agentman.processes import stop_process_groups

logger = logging.getLogger(__name__)

ATUIN_TIMEOUT_SECONDS = 5.0
"""The time one lookup gets."""

_OUTPUT_LIMIT = 1024 * 1024
# A native session id is a UUID or a short token. A leading dash would read as a flag.
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")
_PASS_NAMES = ("PATH", "HOME", "LANG")
_PASS_PREFIXES = ("XDG_", "LC_", "ATUIN_")


def _atuin_env(environ: Mapping[str, str]) -> dict[str, str]:
    return {name: value for name, value in environ.items() if name in _PASS_NAMES or name.startswith(_PASS_PREFIXES)}


async def find_atuin_thread_id(
    native_session_id: str, *, environ: Mapping[str, str], timeout: float = ATUIN_TIMEOUT_SECONDS
) -> str | None:
    """Return ``session.atuin_id`` of the Atuin thread that holds ``native_session_id``, or ``None``.

    The function runs ``atuin threads show <id> --style json`` with an argv list
    and no shell. It finds ``atuin`` on the ``PATH`` of ``environ``.
    """
    try:
        return await _lookup(native_session_id, environ, timeout)
    except Exception:
        logger.warning("the Atuin lookup failed; the run keeps no Atuin link", exc_info=True)
        return None


async def _lookup(native_session_id: str, environ: Mapping[str, str], timeout: float) -> str | None:
    if not _SAFE_ID.match(native_session_id):
        return None
    program = shutil.which("atuin", path=environ.get("PATH"))
    if program is None:
        return None
    process = await asyncio.create_subprocess_exec(
        program,
        "threads",
        "show",
        native_session_id,
        "--style",
        "json",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=_atuin_env(environ),
        start_new_session=True,
    )
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout)
    except TimeoutError:
        await _stop(process)
        return None
    except BaseException:
        # The caller cancelled the lookup. Stop the group so no process stays behind.
        await _stop(process)
        raise
    if process.returncode != 0 or len(stdout) > _OUTPUT_LIMIT:
        return None
    return _atuin_id(stdout.decode("utf-8", "replace"), native_session_id)


async def _stop(process: asyncio.subprocess.Process) -> None:
    with suppress(Exception):
        await asyncio.shield(stop_process_groups([process.pid]))
    with suppress(Exception):
        await process.wait()


def _atuin_id(text: str, native_session_id: str) -> str | None:
    try:
        data: Any = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    session = data.get("session")
    if not isinstance(session, dict):
        return None
    atuin_id = session.get("atuin_id")
    if not isinstance(atuin_id, str) or not atuin_id:
        return None
    # ``show`` accepts a unique prefix. Take the thread only when it holds this session.
    if session.get("session_id") != native_session_id:
        return None
    return atuin_id


__all__ = ["ATUIN_TIMEOUT_SECONDS", "find_atuin_thread_id"]
