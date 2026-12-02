"""Start one host process, read its output, and stop its process group.

``run_host`` is the process part: no shell, a pipe for stdin, a process group of
its own, a cap on the stdout size, and a timeout. ``execute_harness`` is the turn
part: it builds the argv, writes the temporary files, runs the host, and reads
the final message.

The stop code is the code of the ``Coder`` shell stop (``agentman.processes``):
SIGTERM, a grace time, then SIGKILL.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from agentman.harness.argv import (
    PROMPT_FILE_PLACEHOLDER,
    SCHEMA_FILE_PLACEHOLDER,
    claude_argv,
    codex_argv,
    pi_argv,
    strict_schema,
)
from agentman.harness.confine import (
    ConfineSetup,
    KeyCommandError,
    confine_argv,
    confined_env,
    default_setup,
    prepare_pi_agent_dir,
)
from agentman.harness.hosts import HOSTS, child_env, real_home, render_prompt, scrub, secret_values
from agentman.harness.output import HostOutput, parse_output
from agentman.harness.plan import HarnessPlan
from agentman.processes import TOOL_KILL_WAIT_SECONDS, TOOL_STOP_GRACE_SECONDS, group_alive, stop_process_groups

STDOUT_CAP_BYTES = 8 * 1024 * 1024
"""The most stdout the daemon reads. A host that prints more fails the run."""

STDERR_KEEP_BYTES = 64 * 1024
"""The daemon keeps the end of stderr, up to this size."""

ERROR_TAIL_CHARS = 4000
"""The longest piece of host text that an error message keeps."""

# The stop times. A test sets shorter times. The values are in seconds.
STOP_GRACE_SECONDS = TOOL_STOP_GRACE_SECONDS
STOP_KILL_WAIT_SECONDS = TOOL_KILL_WAIT_SECONDS
_DRAIN_SECONDS = 2.0

# Failure kinds. The run error reason of ``timeout`` is ``deadline_exceeded``. Every other kind is ``exception``.
FAIL_START = "start"
FAIL_TIMEOUT = "timeout"
FAIL_OVERFLOW = "overflow"
FAIL_EXIT = "exit"
FAIL_HOST = "host_error"
FAIL_NO_OUTPUT = "no_output"
FAIL_PARSE = "parse"
FAIL_INTERRUPTED = "interrupted"

_SESSION_NAMESPACE = uuid.UUID("2f1d6a46-5c0e-5e63-9b0f-6d3d5f8a1c10")


def harness_state_dir() -> Path:
    """Return the daemon state folder for per-run host files. Make it, mode 0700."""
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    path = Path(base) / "agentman" / "harness"
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o700)
    return path


def clean_state_dir(directory: Path | None = None) -> int:
    """Remove the per-run files that a stopped daemon left behind. Return how many it removed.

    A run removes its prompt file, schema file, and config folder when it ends.
    A crash or a kill skips that step. The daemon calls this at start, before any
    run: a leftover file can hold a prompt.
    """
    base = directory or harness_state_dir()
    removed = 0
    for pattern in ("*.agent", "*.prompt", "*.schema.json"):
        for path in base.glob(pattern):
            with suppress(OSError):
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                else:
                    path.unlink()
                removed += 1
    return removed


def session_id_for(run_id: str) -> str:
    """Return the session UUID of a run. The same run id always gives the same UUID."""
    return str(uuid.uuid5(_SESSION_NAMESPACE, run_id))


class HarnessFailure(BaseModel):
    kind: str
    message: str


class HarnessOutcome(BaseModel):
    """The result of one host run. It is plain data that DBOS can record."""

    argv: list[str]
    exit_code: int | None = None
    duration_ms: int = 0
    timed_out: bool = False
    native_session_id: str | None = None
    final_text: str | None = None
    output: Any = None
    usage: dict[str, int] | None = None
    cost_usd: float | None = None
    failure: HarnessFailure | None = None


@dataclass
class ProcessResult:
    exit_code: int | None
    stdout: bytes
    stderr_tail: bytes
    duration_ms: int
    timed_out: bool = False
    overflow: bool = False


async def run_host(
    argv: list[str],
    *,
    cwd: str,
    env: Mapping[str, str],
    stdin_text: str | None,
    timeout: float,
    stdout_cap: int | None = None,
    on_start: Callable[[int], None] | None = None,
    on_end: Callable[[int], None] | None = None,
    own_session: bool = True,
) -> ProcessResult:
    """Run ``argv`` with no shell and wait for it.

    The process leads its own session, so its pid is its process group id. With
    ``own_session=False`` the process leads its own process group in the session of
    the daemon. A ``bwrap --new-session`` host needs this: bwrap starts the new
    session in its child, and stopping the bwrap group ends the sandbox
    (``--die-with-parent``). The
    function stops the group on a timeout, on an output over the cap, and when
    the caller cancels it. A group that has members after the host exits stops
    too.

    ``on_start`` gets the group id after the process starts. ``on_end`` gets it
    when the stop has ended, so the group is gone unless it survived SIGKILL. The
    stdout that the function read before a stop stays in the result.
    """
    started = time.monotonic()
    process = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE if stdin_text is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=cwd,
        env=dict(env),
        start_new_session=own_session,
        process_group=None if own_session else 0,
    )
    pgid = process.pid
    if on_start is not None:
        on_start(pgid)
    try:
        return await _watch(
            process,
            started=started,
            timeout=timeout,
            stdout_cap=STDOUT_CAP_BYTES if stdout_cap is None else stdout_cap,
            stdin_text=stdin_text,
        )
    finally:
        if on_end is not None:
            on_end(pgid)


async def _watch(
    process: asyncio.subprocess.Process, *, started: float, timeout: float, stdout_cap: int, stdin_text: str | None
) -> ProcessResult:
    pgid = process.pid
    assert process.stdout is not None and process.stderr is not None
    out_sink, err_sink = bytearray(), bytearray()
    out_task = asyncio.create_task(_read_capped(process.stdout, stdout_cap, out_sink))
    err_task = asyncio.create_task(_read_tail(process.stderr, STDERR_KEEP_BYTES, err_sink))
    exit_task = asyncio.create_task(process.wait())
    tasks = [out_task, err_task, exit_task]
    if stdin_text is not None:
        assert process.stdin is not None
        tasks.append(asyncio.create_task(_feed(process.stdin, stdin_text.encode())))
    timed_out = overflow = False
    try:
        deadline = started + timeout
        watch: set[asyncio.Task[Any]] = {exit_task, out_task}
        while not exit_task.done():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            done, _ = await asyncio.wait(watch, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
            if not done:
                timed_out = True
                break
            if out_task in done:
                if out_task.result():
                    overflow = True
                    break
                watch.discard(out_task)
        if timed_out or overflow or group_alive(pgid):
            await _stop_group(pgid)
        await process.wait()
        # A reader that stays open after the stop leaves what it read in its sink.
        await _finish(out_task)
        await _finish(err_task)
    except BaseException:
        await _stop_group(pgid)
        with suppress(Exception):
            await process.wait()
        raise
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return ProcessResult(
        exit_code=process.returncode,
        stdout=bytes(out_sink),
        stderr_tail=bytes(err_sink[-STDERR_KEEP_BYTES:]),
        duration_ms=int((time.monotonic() - started) * 1000),
        timed_out=timed_out,
        overflow=overflow or _overflowed(out_task),
    )


async def _stop_group(pgid: int) -> None:
    await asyncio.shield(stop_process_groups([pgid], grace=STOP_GRACE_SECONDS, kill_wait=STOP_KILL_WAIT_SECONDS))


async def _finish(task: asyncio.Task[Any]) -> None:
    """Give a reader task a short time after the stop. A reader that stays open is not an error."""
    with suppress(Exception):
        await asyncio.wait_for(asyncio.shield(task), _DRAIN_SECONDS)


def _overflowed(task: asyncio.Task[Any]) -> bool:
    return task.done() and not task.cancelled() and task.exception() is None and bool(task.result())


async def _read_capped(stream: asyncio.StreamReader, cap: int, sink: bytearray) -> bool:
    """Read the stream into ``sink``. Return ``True`` when the output went over ``cap``."""
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            return False
        if len(sink) + len(chunk) > cap:
            return True
        sink.extend(chunk)


async def _read_tail(stream: asyncio.StreamReader, keep: int, sink: bytearray) -> bool:
    """Read the stream into ``sink``. The sink keeps about the last ``keep`` bytes."""
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            return False
        sink.extend(chunk)
        if len(sink) > 2 * keep:
            del sink[:-keep]


async def _feed(stream: asyncio.StreamWriter, data: bytes) -> None:
    """Write the prompt to stdin and close it. A host that exits early is not an error."""
    try:
        stream.write(data)
        await stream.drain()
    except (BrokenPipeError, ConnectionResetError):
        return
    finally:
        with suppress(Exception):
            stream.close()


def host_prompt(host: str, instructions: str | None, prompt: str, schema: dict[str, Any] | None) -> str:
    """Return the text the host reads. Pi has no schema flag, so its text carries the schema."""
    return render_prompt(instructions, prompt, schema=schema if host == "pi" else None)


async def execute_harness(
    plan: HarnessPlan,
    *,
    run_id: str,
    instructions: str | None,
    prompt: str,
    output_schema: dict[str, Any] | None,
    environ: Mapping[str, str],
    router_key_env: str | None,
    state_dir: Path | None = None,
    publish: Callable[[str], Awaitable[None]] | None = None,
    on_start: Callable[[int], None] | None = None,
    on_end: Callable[[int], None] | None = None,
) -> HarnessOutcome:
    """Run one host turn and return the outcome. A host failure is an outcome, not an exception.

    ``publish`` gets the final message of a run that succeeded. ``on_start`` and
    ``on_end`` get the process group id of the host, as in ``run_host``.
    """
    host = HOSTS[plan.host]
    text = host_prompt(plan.host, instructions, prompt, output_schema)
    session_id = session_id_for(run_id) if plan.host in ("claude", "pi") else None
    files: list[Path] = []
    try:
        prompt_file = schema_file = None
        setup: ConfineSetup | None = None
        key_env: dict[str, str] = {}
        if plan.host == "pi":
            prompt_file = _write_private(state_dir or harness_state_dir(), f"{run_id}.prompt", text)
            files.append(prompt_file)
        if plan.host == "codex" and output_schema is not None:
            schema_file = _write_private(
                state_dir or harness_state_dir(), f"{run_id}.schema.json", json.dumps(strict_schema(output_schema))
            )
            files.append(schema_file)
        if plan.confine:
            agent_dir = (state_dir or harness_state_dir()) / f"{run_id}.agent"
            files.append(agent_dir)
            try:
                key_env = await asyncio.to_thread(
                    prepare_pi_agent_dir, agent_dir, host_model=plan.host_model, environ=environ
                )
            except KeyCommandError as error:
                failure = HarnessFailure(kind=FAIL_START, message=f"the daemon could not get the host key: {error}")
                return HarnessOutcome(argv=recorded_argv(plan, run_id=run_id, schema=output_schema), failure=failure)
            setup = ConfineSetup(
                agent_dir=str(agent_dir),
                home=real_home(environ),
                prompt_file=str(prompt_file) if prompt_file is not None else None,
            )
        argv = build_argv(
            plan,
            session_id=session_id,
            schema=output_schema,
            prompt_file=prompt_file,
            schema_file=schema_file,
            setup=setup,
        )
        recorded = recorded_argv(plan, run_id=run_id, schema=output_schema)
        secrets = secret_values(environ, router_key_env=router_key_env)
        secrets = sorted({*secrets, *(value for value in key_env.values() if len(value) >= 8)}, key=len, reverse=True)
        env = child_env(host, environ, router_key_env=router_key_env, confined=plan.confine)
        if setup is not None:
            env = {**confined_env(env, agent_dir=setup.agent_dir, home=setup.home), **key_env}
        try:
            result = await run_host(
                argv,
                cwd=plan.cwd,
                env=env,
                stdin_text=text if plan.host in ("claude", "codex") else None,
                timeout=plan.timeout_seconds,
                on_start=on_start,
                on_end=on_end,
                own_session=not plan.confine,
            )
        except OSError as error:
            message = scrub(f"the daemon could not start the host: {error.strerror or type(error).__name__}", secrets)
            return HarnessOutcome(argv=recorded, failure=HarnessFailure(kind=FAIL_START, message=message))
    finally:
        for path in files:
            with suppress(OSError):
                if path.is_dir():
                    shutil.rmtree(path)
                else:
                    path.unlink()
    outcome = _outcome(plan, recorded, session_id, result, output_schema, secrets)
    if outcome.failure is None and publish is not None and outcome.final_text is not None:
        await publish(outcome.final_text)
    return outcome


def build_argv(
    plan: HarnessPlan,
    *,
    session_id: str | None,
    schema: dict[str, Any] | None,
    prompt_file: str | Path | None,
    schema_file: str | Path | None,
    setup: ConfineSetup | None = None,
) -> list[str]:
    """Return the argv of a plan. The paths of the temporary files come from the caller.

    A confined plan gets the ``bwrap`` argv around the host argv. ``setup`` holds the
    per-run paths of the sandbox. Without it, the argv holds placeholders.
    """
    argv = _host_argv(plan, session_id=session_id, schema=schema, prompt_file=prompt_file, schema_file=schema_file)
    if plan.bwrap is None:
        return argv
    setup = setup or default_setup()
    return confine_argv(plan.bwrap, program_argv=argv, cwd=plan.cwd, writable=plan.mode == "write", setup=setup)


def _host_argv(
    plan: HarnessPlan,
    *,
    session_id: str | None,
    schema: dict[str, Any] | None,
    prompt_file: str | Path | None,
    schema_file: str | Path | None,
) -> list[str]:
    common: dict[str, Any] = {"mode": plan.mode, "model": plan.host_model, "extra_args": plan.extra_args}
    if plan.host == "claude":
        assert session_id is not None
        return claude_argv(plan.bin, session_id=session_id, allowed_tools=plan.allowed_tools, schema=schema, **common)
    if plan.host == "codex":
        return codex_argv(plan.bin, cwd=plan.cwd, schema_file=str(schema_file) if schema_file else None, **common)
    assert session_id is not None and prompt_file is not None
    return pi_argv(
        plan.bin, session_id=session_id, prompt_file=str(prompt_file), allowed_tools=plan.allowed_tools, **common
    )


def recorded_argv(plan: HarnessPlan, *, run_id: str, schema: dict[str, Any] | None) -> list[str]:
    """Return the argv for the run record: the real argv with a placeholder for each temporary file.

    A confined run also shows the sandbox mounts. The record holds no key and no key file.
    """
    session_id = session_id_for(run_id) if plan.host in ("claude", "pi") else None
    setup = None
    if plan.confine:
        setup = ConfineSetup(
            agent_dir=default_setup().agent_dir,
            home=default_setup().home,
            prompt_file=PROMPT_FILE_PLACEHOLDER if plan.host == "pi" else None,
        )
    return build_argv(
        plan,
        session_id=session_id,
        schema=schema,
        prompt_file=PROMPT_FILE_PLACEHOLDER if plan.host == "pi" else None,
        schema_file=SCHEMA_FILE_PLACEHOLDER if plan.host == "codex" and schema is not None else None,
        setup=setup,
    )


def _write_private(directory: Path, name: str, text: str) -> Path:
    """Write ``text`` to a new file with mode 0600 and return its path."""
    path = directory / name
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)
    path.chmod(0o600)
    return path


def _outcome(
    plan: HarnessPlan,
    argv: list[str],
    session_id: str | None,
    result: ProcessResult,
    schema: dict[str, Any] | None,
    secrets: list[str],
) -> HarnessOutcome:
    stdout = scrub(result.stdout.decode("utf-8", "replace"), secrets)
    stderr = scrub(result.stderr_tail.decode("utf-8", "replace"), secrets)
    parsed = parse_output(plan.host, stdout)
    outcome = HarnessOutcome(
        argv=argv,
        exit_code=result.exit_code,
        duration_ms=result.duration_ms,
        timed_out=result.timed_out,
        native_session_id=session_id or parsed.session_id,
        final_text=parsed.final_text,
        usage=parsed.usage,
        cost_usd=parsed.cost_usd,
    )
    outcome.failure = _failure(plan, result, parsed, stdout, stderr, schema, outcome)
    return outcome


def _failure(
    plan: HarnessPlan,
    result: ProcessResult,
    parsed: HostOutput,
    stdout: str,
    stderr: str,
    schema: dict[str, Any] | None,
    outcome: HarnessOutcome,
) -> HarnessFailure | None:
    if result.timed_out:
        return HarnessFailure(
            kind=FAIL_TIMEOUT,
            message=_fit(
                f"the host ran longer than {plan.timeout_seconds} s and the daemon stopped it", stdout.strip()
            ),
        )
    if result.overflow:
        return HarnessFailure(kind=FAIL_OVERFLOW, message=f"the host printed more than {STDOUT_CAP_BYTES} bytes")
    if result.exit_code != 0:
        detail = stderr.strip() or parsed.error or stdout.strip()
        return HarnessFailure(kind=FAIL_EXIT, message=_fit(f"the host exited with code {result.exit_code}", detail))
    if parsed.error is not None:
        return HarnessFailure(kind=FAIL_HOST, message=_fit("the host reported an error", parsed.error))
    if parsed.final_text is None and not parsed.has_structured:
        return HarnessFailure(kind=FAIL_NO_OUTPUT, message=_fit("the host printed no final message", stdout))
    if schema is None:
        outcome.output = parsed.final_text
        return None
    if parsed.has_structured:
        outcome.output = parsed.structured
        return None
    try:
        outcome.output = json.loads(parsed.final_text or "")
    except ValueError:
        return HarnessFailure(
            kind=FAIL_PARSE, message=_fit("the final message is not JSON", parsed.final_text or "", keep_start=True)
        )
    return None


def _fit(prefix: str, detail: str = "", *, keep_start: bool = False) -> str:
    """Join a short message and some host text. The result is at most ``ERROR_TAIL_CHARS`` long.

    The text keeps its end, or its start with ``keep_start``.
    """
    if not detail:
        return prefix
    room = ERROR_TAIL_CHARS - len(prefix) - 2
    return f"{prefix}: {detail[:room] if keep_start else detail[-room:]}"


__all__ = [
    "ERROR_TAIL_CHARS",
    "FAIL_EXIT",
    "FAIL_HOST",
    "FAIL_INTERRUPTED",
    "FAIL_NO_OUTPUT",
    "FAIL_OVERFLOW",
    "FAIL_PARSE",
    "FAIL_START",
    "FAIL_TIMEOUT",
    "HarnessFailure",
    "HarnessOutcome",
    "ProcessResult",
    "STDOUT_CAP_BYTES",
    "build_argv",
    "clean_state_dir",
    "execute_harness",
    "harness_state_dir",
    "host_prompt",
    "recorded_argv",
    "run_host",
    "session_id_for",
]
