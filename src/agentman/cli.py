"""Typer commands. The client resolves config and owns the Python types.

``send`` and ``pipe`` are two verbs over one function. The only difference is
where the message text comes from. Both accept ``--agent``, ``--model``,
``--thread``, ``--ephemeral``, ``--format`` and ``--json``. They also accept the
``--harness-*`` options for a ``harness:<host>`` model.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, NoReturn

import httpx
import typer
from pydantic import ValidationError
from typer.core import TyperCommand, TyperGroup, _click

from agentman import __version__, turn_output
from agentman.client import (
    Client,
    DaemonError,
    DaemonNotRunning,
    ThreadChoiceFallbackWarning,
    TurnIds,
    TurnOutcome,
    TurnStreamError,
)
from agentman.config import Config, ConfigError, load_config, provenance
from agentman.discovery import (
    Directories,
    global_directory,
    read_current_thread,
    resolve_directories,
    resolve_workspace,
    write_current_thread,
)
from agentman.model import PREFIX, ModelResolutionError, resolve_parallelism, router_api_key
from agentman.protocol import (
    HARNESS_MODEL_PREFIX,
    PROTOCOL_VERSION,
    HarnessOptions,
    TurnRequest,
    TurnResponse,
    validate_metadata,
)
from agentman.render import render_thread
from agentman.schema import OutputValidationError, SchemaError, schema_out, validate_output
from structured_agents import SpecError, discover_specs, load_spec

EXIT_OK = 0
EXIT_FINDING = 1
EXIT_CONFIG = 2
EXIT_USAGE = 3

# `pipe --each` uses this bound when no `-j` is given and the model has no discoverable bound.
DEFAULT_EACH_JOBS = 4

# A full thread id: 32 lowercase hex digits. A short id or a prefix is not an id.
_THREAD_ID = re.compile(r"[0-9a-f]{32}")

# The run states that `cancel` selects. A `cancel_requested` run can need a second cancel.
_CANCELLABLE = frozenset({"running", "cancel_requested"})


class _UsageExitCommand(TyperCommand):
    """Make Click/Typer argument failures use agentman's exit contract."""

    def parse_args(self, ctx: _click.Context, args: list[str]) -> list[str]:
        try:
            return super().parse_args(ctx, args)
        except _click.exceptions.UsageError as error:
            error.exit_code = EXIT_USAGE
            raise


class _UsageExitGroup(TyperGroup):
    """Apply the usage exit code to both subcommand and group parsing."""

    def parse_args(self, ctx: _click.Context, args: list[str]) -> list[str]:
        try:
            return super().parse_args(ctx, args)
        except _click.exceptions.UsageError as error:
            error.exit_code = EXIT_USAGE
            raise

    def get_command(self, ctx: _click.Context, cmd_name: str) -> _click.Command | None:
        command = super().get_command(ctx, cmd_name)
        if command is not None and not isinstance(command, _UsageExitCommand):
            command.__class__ = _UsageExitCommand
        return command


app = typer.Typer(cls=_UsageExitGroup, add_completion=False, help="Talk to typed agents; every call is recorded.")


@app.command()
def version() -> None:
    """Print the package and socket-protocol versions."""
    typer.echo(f"agentman {__version__} (protocol {PROTOCOL_VERSION})")


@dataclass
class Context:
    """Resolved, repo-facing state for one CLI invocation."""

    config: Config
    directories: Directories
    workspace: str


@dataclass(frozen=True)
class _TurnSetup:
    """Repo-facing request data shared by one turn or a fan-out."""

    context: Context
    agent_name: str
    model: str
    spec: Any
    output_ref: Any
    output_schema: dict[str, Any] | None
    output_type: str


@dataclass(frozen=True)
class _PipeArguments:
    preamble: str | None
    jobs: int | None
    jobs_seen: bool


class PipeUsageError(ValueError):
    """The optional fan-out arguments are malformed."""


def _context(*, agent: str | None = None, model: str | None = None) -> Context:
    workspace = resolve_workspace()
    directories = resolve_directories(workspace)
    config = load_config(
        cli={"agent": agent, "model": model},
        repo_dir=directories.repo,
        global_dir=directories.global_,
    )
    return Context(config=config, directories=directories, workspace=str(workspace))


def _client(context: Context) -> Client:
    socket_path = context.config.socket.value
    if not socket_path:
        raise typer.BadParameter("no socket configured; run `agentman config` to see why")
    return Client(socket_path)


def _fail(message: str, code: int = EXIT_CONFIG) -> NoReturn:
    typer.echo(f"error: {message}", err=True)
    raise typer.Exit(code)


# -- the daemon ----------------------------------------------------------------


@app.command()
def serve(
    systemd_socket: bool = typer.Option(False, "--systemd-socket", help="Use the listening fd passed by systemd."),
) -> None:
    """Run the daemon in the foreground (development only)."""
    from agentman.daemon import serve as run_server

    try:
        context = _context()
        run_server(context.config, systemd_socket=systemd_socket)
    except ConfigError as error:
        _fail(str(error))
    except Exception as error:  # uvicorn and DBOS raise several types
        _fail(str(error))


@app.command()
def migrate() -> None:
    """Apply the packaged database migrations before daemon startup."""
    from agentman.daemon import migrate_database

    try:
        global_dir = global_directory()
        config = load_config(global_dir=global_dir if global_dir.is_dir() else None)
        migrate_database(config)
    except ConfigError as error:
        _fail(str(error))
    except Exception as error:
        _fail(str(error))


# -- threads -------------------------------------------------------------------


@app.command()
def new(name: str | None = typer.Argument(None)) -> None:
    """Start a thread, make it current, and switch to it."""

    async def run() -> None:
        context = _context()
        async with _client(context) as client:
            thread = await client.new_thread(workspace=context.workspace, name=name)
        _write_current(context, thread.id)
        typer.echo(f"{thread.short_id}  {thread.name or '(unnamed)'}")

    _call(run)


@app.command()
def use(name: str) -> None:
    """Switch to the most recently updated thread with this name."""

    async def run() -> None:
        context = _context()
        async with _client(context) as client:
            thread = await client.resolve_thread(workspace=context.workspace, name=name)
        _write_current(context, thread.id)
        typer.echo(f"{thread.short_id}  {thread.name}")

    _call(run)


@app.command("ls")
def list_threads(
    all_threads: bool = typer.Option(False, "--all", help="Also list ephemeral threads."),
) -> None:
    """List the workspace's threads."""

    async def run() -> None:
        context = _context()
        async with _client(context) as client:
            threads = await client.list_threads(workspace=context.workspace, include_ephemeral=all_threads)
        colliding = _colliding_names(threads)
        for thread in threads:
            marker = ""
            if thread.name in colliding:
                marker = f"  #{thread.short_id}"
            typer.echo(f"{thread.short_id}  {thread.name or '(unnamed)'}{marker}  ({thread.runs} runs)")

    _call(run)


@app.command()
def show(thread: str | None = typer.Argument(None)) -> None:
    """Render a thread as Markdown to stdout. THREAD is a full thread id or a name."""

    async def run() -> None:
        context = _context()
        async with _client(context) as client:
            view = await _get_thread_by_id(client, context, thread) if thread is not None else None
            if view is None:
                thread_id = await _resolve_thread_id(client, context, thread)
                view = await client.get_thread(thread_id)
        typer.echo(render_thread(view.messages), nl=False)

    _call(run)


@app.command()
def status() -> None:
    """Thread and run state, plus unresolved tool effects."""

    async def run() -> None:
        context = _context()
        async with _client(context) as client:
            thread_id = _read_current(context)
            view = await client.status(workspace=context.workspace, thread_id=thread_id)
        _print_status_view(view)

    _call(run)


@app.command()
def resume(
    run_id: str = typer.Argument(...),
    yes: bool = typer.Option(False, "--yes", help="resume without confirmation"),
) -> None:
    """Inspect a run, then resume its DBOS workflow."""

    async def run() -> None:
        context = _context()
        async with _client(context) as client:
            try:
                target = await client.get_run(run_id)
            except DaemonError as error:
                if error.status_code == 404:
                    raise DaemonError(f"cannot resume {run_id}: not an agentman run", status_code=409) from error
                raise
            if target.workspace != context.workspace:
                _fail(f"cannot resume {run_id}: belongs to a different workspace")
            view = await client.status(workspace=context.workspace, thread_id=target.thread_id)
            _print_status_view(view)
            if not yes and not typer.confirm(f"Resume run {run_id}?"):
                return
            await client.resume(workspace=context.workspace, run_id=run_id)
        typer.echo(f"resumed {run_id}")

    _call(run)


@app.command()
def cancel(
    run_id: str | None = typer.Argument(None),
    thread_name: str | None = typer.Option(None, "--thread", help="Cancel running turns in this named thread."),
    all_running: bool = typer.Option(False, "--all-running", help="Cancel every running turn in this workspace."),
) -> None:
    """Cancel one running turn or select running turns by thread."""
    selectors = int(run_id is not None) + int(thread_name is not None) + int(all_running)
    if selectors != 1:
        _fail("provide exactly one of RUN_ID, --thread, or --all-running", EXIT_USAGE)

    async def run() -> None:
        context = _context()
        async with _client(context) as client:
            if "cancel" not in await client.capabilities():
                _fail("the daemon does not support cancel; upgrade the daemon", EXIT_CONFIG)

            selected: list[str]
            if run_id is not None:
                selected = [run_id]
            elif thread_name is not None:
                thread = await client.resolve_thread(workspace=context.workspace, name=thread_name)
                view = await client.get_thread(thread.id)
                selected = [item.id for item in view.runs if item.status in _CANCELLABLE]
            else:
                # `pipe --each` runs in ephemeral threads, so list those too.
                threads = await client.list_threads(workspace=context.workspace, include_ephemeral=True)
                selected = []
                for thread in threads:
                    view = await client.get_thread(thread.id)
                    selected.extend(item.id for item in view.runs if item.status in _CANCELLABLE)

            if not selected:
                typer.echo("no running run")
                return

            # A selector can pick several runs. Try each run, then report the
            # worst result: an error (2), a run that was already final (1), or ok.
            finding = False
            errored = False
            for selected_run_id in selected:
                try:
                    result = await client.cancel_run(selected_run_id, workspace=context.workspace)
                except _DAEMON_FAILURES as error:
                    if run_id is not None:
                        raise
                    typer.echo(f"error: cancel {selected_run_id}: {_daemon_failure_message(error)}", err=True)
                    errored = True
                    continue
                if result.cancelled:
                    typer.echo(f"cancelled {selected_run_id}")
                elif result.status == "cancel_requested":
                    typer.echo(f"not cancelled {selected_run_id}: a tool process still runs")
                    finding = True
                else:
                    typer.echo(f"not cancelled {selected_run_id}: already {result.status}")
                    finding = True
            if errored:
                raise typer.Exit(EXIT_CONFIG)
            if finding:
                raise typer.Exit(EXIT_FINDING)

    _call(run)


@app.command()
def config() -> None:
    """Print the resolved config and where each value came from."""
    try:
        context = _context()
    except ConfigError as error:
        _fail(str(error))
    for key, value, source in provenance(context.config):
        if key == "router_url" and value is None:
            # The daemon resolves the router URL from inferference's
            # `placement.yaml`. Show the resolved value so an operator does not
            # read `(unset)` while the daemon uses a real URL.
            typer.echo(f"{key} = {_resolved_router_url()}    # {source} (resolved from inferference)")
            continue
        shown = value if value is not None else "(unset)"
        typer.echo(f"{key} = {shown}    # {source}")


def _resolved_router_url() -> str:
    """Return the router URL inferference resolves, or the reason it cannot."""
    from inferference import ConfigError, resolve_router_url

    try:
        return resolve_router_url()
    except ConfigError as error:
        return f"(unresolved: {error})"


# -- turns ---------------------------------------------------------------------

_THREAD_HELP = "Run the turn in this thread: new, current, ephemeral, or a full thread id."
_EPHEMERAL_HELP = "Run the turn in a new thread that `ls` hides. Same as `--thread ephemeral`."
_FORMAT_HELP = "Print only the result, as text, jsonl, or json. Without it, print the live stream."
_JSON_HELP = "print the validated output and suppress the stream"
_HARNESS_MODE_HELP = (
    "Set the harness access mode: read-only or write. A harness model only. `write` needs `harness_allow_write`."
)
_HARNESS_TIMEOUT_HELP = "Give the harness host this many seconds. A harness model only. The daemon caps it at 3600."
_HARNESS_CONFINE_HELP = (
    "Run the harness host inside bwrap. It then sees only its working folder. A harness model only. "
    "The daemon refuses the turn when it has no bwrap."
)
_HARNESS_CWD_HELP = "Run the harness host in this folder. A harness model only. It must be inside the workspace."
_HARNESS_TOOL_HELP = "Allow this harness tool. A harness model only. Repeat for more. Codex has no tool list."


@app.command()
def send(
    message: str = typer.Argument(...),
    agent: str | None = typer.Option(None, "--agent"),
    model: str | None = typer.Option(None, "--model"),
    max_transport_retries: int | None = typer.Option(
        None,
        "--max-transport-retries",
        min=0,
        help="Set the local provider's transport retry limit for this run.",
    ),
    origin: str | None = typer.Option(None, "--origin", help="Record who started the run, for example `user`."),
    labels: Annotated[
        list[str] | None, typer.Option("--label", help="Add a label to the run. Repeat for more.")
    ] = None,
    json_output: bool = typer.Option(False, "--json", help=_JSON_HELP),
    output_format: str | None = typer.Option(None, "--format", help=_FORMAT_HELP),
    thread: str | None = typer.Option(None, "--thread", help=_THREAD_HELP),
    ephemeral: bool = typer.Option(False, "--ephemeral", help=_EPHEMERAL_HELP),
    harness_mode: str | None = typer.Option(None, "--harness-mode", help=_HARNESS_MODE_HELP),
    harness_timeout: int | None = typer.Option(None, "--harness-timeout", min=1, help=_HARNESS_TIMEOUT_HELP),
    harness_cwd: Annotated[Path | None, typer.Option("--harness-cwd", help=_HARNESS_CWD_HELP)] = None,
    harness_tools: Annotated[list[str] | None, typer.Option("--harness-tool", help=_HARNESS_TOOL_HELP)] = None,
    harness_confine: bool = typer.Option(False, "--harness-confine", help=_HARNESS_CONFINE_HELP),
    run_id: str | None = typer.Option(
        None,
        "--run-id",
        help="Use this run id. The daemon refuses an id that exists.",
    ),
) -> None:
    """One turn."""
    choice = _explicit_thread(thread, ephemeral) or "current"
    mode = _output_mode(output_format, json_output)
    metadata = _caller_metadata(origin, labels)
    harness = _harness_options(harness_mode, harness_timeout, harness_cwd, harness_tools, harness_confine)
    _call(
        lambda: _one_turn(
            message,
            agent=agent,
            model=model,
            mode=mode,
            thread=choice,
            max_transport_retries=max_transport_retries,
            run_id=run_id,
            metadata=metadata,
            harness=harness,
        )
    )


@app.command(context_settings={"allow_extra_args": True, "ignore_unknown_options": True})
def pipe(
    ctx: typer.Context,
    preamble: str | None = typer.Argument(None),
    agent: str | None = typer.Option(None, "--agent"),
    model: str | None = typer.Option(None, "--model"),
    max_transport_retries: int | None = typer.Option(
        None,
        "--max-transport-retries",
        min=0,
        help="Set the local provider's transport retry limit for each run.",
    ),
    origin: str | None = typer.Option(None, "--origin", help="Record who started the run, for example `user`."),
    labels: Annotated[
        list[str] | None, typer.Option("--label", help="Add a label to the run. Repeat for more.")
    ] = None,
    json_output: bool = typer.Option(False, "--json", help=_JSON_HELP),
    output_format: str | None = typer.Option(None, "--format", help=_FORMAT_HELP),
    thread: str | None = typer.Option(None, "--thread", help=_THREAD_HELP),
    ephemeral: bool = typer.Option(False, "--ephemeral", help=_EPHEMERAL_HELP),
    harness_mode: str | None = typer.Option(None, "--harness-mode", help=_HARNESS_MODE_HELP),
    harness_timeout: int | None = typer.Option(None, "--harness-timeout", min=1, help=_HARNESS_TIMEOUT_HELP),
    harness_cwd: Annotated[Path | None, typer.Option("--harness-cwd", help=_HARNESS_CWD_HELP)] = None,
    harness_tools: Annotated[list[str] | None, typer.Option("--harness-tool", help=_HARNESS_TOOL_HELP)] = None,
    harness_confine: bool = typer.Option(False, "--harness-confine", help=_HARNESS_CONFINE_HELP),
    each: bool = typer.Option(False, "--each", help="run one independent turn per stdin line"),
    shared_thread: bool = typer.Option(
        False, "--shared-thread", help="With --each, run every line in one thread, not one thread per line."
    ),
) -> None:
    """Read stdin as one turn, or fan out one turn per line with ``--each``."""
    # Typer/Click 8.5 does not expose an optional-value option through
    # Typer's public Option wrapper. Keep the actual command surface and parse
    # only the two deliberately optional-value spellings here.
    raw_args = ([preamble] if preamble is not None else []) + list(ctx.args)
    try:
        parsed = _parse_pipe_arguments(raw_args)
    except PipeUsageError as error:
        _fail(str(error), EXIT_USAGE)
    if parsed.jobs_seen and not each:
        _fail("-j/--jobs requires --each", EXIT_USAGE)
    if shared_thread and not each:
        _fail("--shared-thread requires --each", EXIT_USAGE)
    explicit = _explicit_thread(thread, ephemeral)
    mode = _output_mode(output_format, json_output)
    metadata = _caller_metadata(origin, labels)
    harness = _harness_options(harness_mode, harness_timeout, harness_cwd, harness_tools, harness_confine)
    choice, shared = _each_thread(explicit, shared_thread) if each else ("current", False)
    text = sys.stdin.read()
    if not each:
        message = f"{parsed.preamble}\n\n{text}" if parsed.preamble else text
        _call(
            lambda: _one_turn(
                message,
                agent=agent,
                model=model,
                mode=mode,
                thread=explicit or "current",
                input_text=text,
                max_transport_retries=max_transport_retries,
                metadata=metadata,
                harness=harness,
            )
        )
        return
    records = _split_pipe_records(text)
    _call(
        lambda: _fan_out(
            records,
            preamble=parsed.preamble,
            jobs=parsed.jobs,
            jobs_seen=parsed.jobs_seen,
            agent=agent,
            model=model,
            mode=mode,
            thread=choice,
            shared=shared,
            max_transport_retries=max_transport_retries,
            metadata=metadata,
            harness=harness,
        )
    )


def _explicit_thread(thread: str | None, ephemeral: bool) -> str | None:
    """Return the thread choice that the options name, or ``None`` when they name none."""
    if thread is not None and ephemeral:
        _fail("--ephemeral and --thread cannot be used together", EXIT_USAGE)
    return "ephemeral" if ephemeral else thread


def _each_thread(explicit: str | None, shared: bool) -> tuple[str, bool]:
    """Return the thread choice of a fan-out, and whether every line shares one thread."""
    if shared:
        if explicit in ("new", "ephemeral"):
            _fail("--shared-thread cannot use a new or ephemeral thread", EXIT_USAGE)
        return explicit or "current", True
    if explicit is None:
        return "ephemeral", False
    # `current` and a thread id name one thread, so every line shares it.
    return explicit, explicit not in ("new", "ephemeral")


def _harness_options(
    mode: str | None, timeout: int | None, cwd: Path | None, tools: list[str] | None, confine: bool = False
) -> HarnessOptions | None:
    """Build the harness options of the request. Return ``None`` when no option is set."""
    if mode is None and timeout is None and cwd is None and not tools and not confine:
        return None
    if mode is not None and mode not in ("read-only", "write"):
        _fail(f"unknown harness mode {mode!r}; use read-only or write", EXIT_USAGE)
    fields: dict[str, Any] = {}
    if mode is not None:
        fields["mode"] = mode
    if timeout is not None:
        fields["timeout_seconds"] = timeout
    if cwd is not None:
        # Resolve against the current directory. The daemon checks that it is inside the workspace.
        fields["cwd"] = os.path.abspath(cwd.expanduser())
    if tools:
        fields["allowed_tools"] = list(tools)
    if confine:
        fields["confine"] = True
    return HarnessOptions(**fields)


def _require_harness_model(model: str, harness: HarnessOptions | None) -> None:
    """Refuse a harness option with a model that is not a harness model."""
    if harness is not None and not model.startswith(HARNESS_MODEL_PREFIX):
        _fail(f"--harness-* options need a model that starts with `{HARNESS_MODEL_PREFIX}`, not {model!r}", EXIT_USAGE)


def _output_mode(output_format: str | None, json_output: bool) -> str:
    """Return the output mode of ``turn_output`` for the output options."""
    if output_format is not None and output_format not in turn_output.FORMATS:
        _fail(f"unknown format {output_format!r}; use text, jsonl, or json", EXIT_USAGE)
    if output_format is None:
        return turn_output.LEGACY if json_output else turn_output.LIVE
    if json_output and output_format != "json":
        _fail(f"--json cannot be used with --format {output_format}", EXIT_USAGE)
    return output_format


async def _one_turn(
    message: str,
    *,
    agent: str | None,
    model: str | None,
    mode: str,
    thread: str = "current",
    input_text: str | None = None,
    max_transport_retries: int | None = None,
    run_id: str | None = None,
    metadata: dict[str, Any] | None = None,
    harness: HarnessOptions | None = None,
) -> None:
    context = _context(agent=agent, model=model)
    setup = _prepare_turn(context)
    _require_harness_model(setup.model, harness)
    live = mode == turn_output.LIVE

    async with _client(context) as client:
        fields = await client.thread_fields(context.workspace, thread)
        request = _turn_request(
            setup,
            thread_fields=fields,
            prompt=message,
            max_transport_retries=max_transport_retries,
            run_id=run_id,
            metadata=metadata,
            harness=harness,
        )
        ids = TurnIds(thread_id=fields.get("thread_id"))
        try:
            response = await client.run_turn(request, on_delta=_print_text if live else None, ids=ids)
            outcome = TurnOutcome(index=0, response=response, run_id=response.run_id, thread_id=response.thread_id)
        except _TURN_FAILURES as error:
            outcome = TurnOutcome(index=0, error=error, run_id=ids.run_id, thread_id=ids.thread_id)
        if thread == "new" and outcome.thread_id is not None:
            client.set_current(context.workspace, outcome.thread_id)

    records, failures = _collect([outcome], [message if input_text is None else input_text], setup)
    if not live:
        _write_stdout(turn_output.render(mode, records, each=False))
    if failures:
        _, code, error_message = failures[0]
        _fail(error_message, code)
    if live:
        typer.echo()


async def _fan_out(
    records: list[str],
    *,
    preamble: str | None,
    jobs: int | None,
    jobs_seen: bool,
    agent: str | None,
    model: str | None,
    mode: str,
    thread: str,
    shared: bool,
    max_transport_retries: int | None = None,
    metadata: dict[str, Any] | None = None,
    harness: HarnessOptions | None = None,
) -> None:
    """Submit one ordinary turn request per physical stdin line."""
    if not records:
        if mode == "json":
            _write_stdout(turn_output.render(mode, [], each=True))
        return
    context = _context(agent=agent, model=model)
    setup = _prepare_turn(context)
    _require_harness_model(setup.model, harness)
    if jobs is None and not jobs_seen and not setup.model.startswith(PREFIX):
        concurrency = DEFAULT_EACH_JOBS
    else:
        concurrency = await resolve_parallelism(
            setup.model,
            jobs=jobs,
            router_url=context.config.router_url.value,
            api_key=router_api_key(context.config.router_key_env.value),
        )
    prompts = [_compose_pipe_message(preamble, record) for record in records]

    async with _client(context) as client:
        # A shared thread is one choice for every line. Any other choice is made once per line.
        shared_fields = await client.thread_fields(context.workspace, thread) if shared else None
        requests = [
            _turn_request(
                setup,
                thread_fields=shared_fields or await client.thread_fields(context.workspace, thread),
                prompt=prompt,
                max_transport_retries=max_transport_retries,
                metadata=metadata,
                harness=harness,
            )
            for prompt in prompts
        ]
        outcomes = await client.stream_turns(requests, concurrency=concurrency)

    results, failures = _collect(outcomes, records, setup)
    _write_stdout(turn_output.render(mode, results, each=True))
    for index, _, message in sorted(failures):
        typer.echo(f"input {index + 1}: {message}", err=True)
    if failures:
        code = EXIT_CONFIG if any(code == EXIT_CONFIG for _, code, _ in failures) else EXIT_FINDING
        raise typer.Exit(code)


def _collect(
    outcomes: list[TurnOutcome], inputs: list[str], setup: _TurnSetup
) -> tuple[list[dict[str, Any]], list[tuple[int, int, str]]]:
    """Validate the outcomes. Return the records in input order and the failures as (index, code, message)."""
    results: list[dict[str, Any]] = []
    failures: list[tuple[int, int, str]] = []
    for outcome in sorted(outcomes, key=lambda item: item.index):
        record = outcome.as_record(inputs[outcome.index])
        code, message = EXIT_FINDING, "the daemon ended the stream without a result"
        if outcome.error is not None:
            code, message = _fanout_error_code(outcome.error), _fanout_error_text(outcome.error)
        elif outcome.response is not None:
            try:
                record["result"] = _validated_output(outcome.response, setup)
            except OutputValidationError as error:
                code, message = EXIT_FINDING, f"output failed validation: {error}"
            except SchemaError as error:
                code, message = EXIT_CONFIG, str(error)
            else:
                results.append(record)
                continue
        results.append({**record, "ok": False, "error": message})
        results[-1].pop("result", None)
        failures.append((outcome.index, code, message))
    return results, failures


def _write_stdout(text: str) -> None:
    if text:
        typer.echo(text, nl=False)


def _prepare_turn(context: Context) -> _TurnSetup:
    agent_name = context.config.agent.value
    if not agent_name:
        _fail("no agent configured; set `agent:` in .agentman/agentman.yaml")
    model_string = context.config.model.value
    if not model_string:
        _fail("no model configured; set `model:` in .agentman/agentman.yaml or pass --model")
    spec = _load_agent(context, agent_name)
    output_ref = spec.output
    output_schema = None
    output_type = "str"
    if output_ref is not None:
        try:
            output_schema = schema_out(output_ref, workspace=Path(context.workspace))
        except SchemaError as error:
            _fail(str(error))
        output_type = output_ref.target
    return _TurnSetup(
        context=context,
        agent_name=agent_name,
        model=model_string,
        spec=spec,
        output_ref=output_ref,
        output_schema=output_schema,
        output_type=output_type,
    )


def _turn_request(
    setup: _TurnSetup,
    *,
    thread_fields: dict[str, Any],
    prompt: str,
    max_transport_retries: int | None = None,
    run_id: str | None = None,
    metadata: dict[str, Any] | None = None,
    harness: HarnessOptions | None = None,
) -> TurnRequest:
    return TurnRequest(
        workspace=setup.context.workspace,
        **thread_fields,
        agent_spec=setup.spec.agent.model_dump(mode="json", by_alias=True, exclude_defaults=False),
        tools=setup.spec.tools.value if setup.spec.tools is not None else None,
        agent_name=setup.spec.name,
        model=setup.model,
        prompt=prompt,
        output_schema=setup.output_schema,
        output_type=setup.output_type,
        max_transport_retries=max_transport_retries,
        run_id=run_id,
        metadata=metadata,
        harness=harness,
    )


def _caller_metadata(origin: str | None, labels: list[str] | None) -> dict[str, Any] | None:
    """Build the run metadata from the options. Return ``None`` when none is set."""
    metadata: dict[str, Any] = {}
    if origin is not None:
        metadata["origin"] = origin
    if labels:
        metadata["labels"] = list(labels)
    if not metadata:
        return None
    try:
        return validate_metadata(metadata)
    except ValueError as error:
        _fail(str(error), EXIT_USAGE)


def _validated_output(final: TurnResponse, setup: _TurnSetup) -> Any:
    output = final.output
    if setup.output_ref is not None and output is not None:
        canonical = validate_output(setup.output_ref, json.dumps(output), workspace=Path(setup.context.workspace))
        return json.loads(canonical)
    return output


def _compose_pipe_message(preamble: str | None, record: str) -> str:
    return f"{preamble}\n\n{record}" if preamble else record


def _split_pipe_records(text: str) -> list[str]:
    """Split physical stdin lines without making a trailing newline a record."""
    return text.splitlines()


def _parse_pipe_arguments(args: list[str]) -> _PipeArguments:
    preamble: str | None = None
    jobs: int | None = None
    jobs_seen = False
    positionals: list[str] = []
    index = 0
    while index < len(args):
        token = args[index]
        if token in ("-j", "--jobs"):
            if jobs_seen:
                raise PipeUsageError("-j/--jobs may be supplied only once")
            jobs_seen = True
            if index + 1 < len(args) and not _looks_like_option(args[index + 1]):
                jobs = _parse_job_count(args[index + 1])
                index += 2
            else:
                index += 1
            continue
        if token.startswith("--jobs="):
            if jobs_seen:
                raise PipeUsageError("-j/--jobs may be supplied only once")
            jobs_seen = True
            jobs = _parse_job_count(token.split("=", 1)[1])
            index += 1
            continue
        if token.startswith("-j") and token != "-j":
            if jobs_seen:
                raise PipeUsageError("-j/--jobs may be supplied only once")
            jobs_seen = True
            jobs = _parse_job_count(token[2:])
            index += 1
            continue
        if token.startswith("-"):
            raise PipeUsageError(f"unknown pipe option {token!r}")
        positionals.append(token)
        index += 1
    if len(positionals) > 1:
        raise PipeUsageError("pipe accepts at most one preamble")
    preamble = positionals[0] if positionals else None
    return _PipeArguments(preamble=preamble, jobs=jobs, jobs_seen=jobs_seen)


def _looks_like_option(token: str) -> bool:
    return token.startswith("-") and not token.lstrip("-").isdigit()


def _parse_job_count(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as error:
        raise PipeUsageError("job count must be a positive integer") from error
    if value <= 0:
        raise PipeUsageError("job count must be a positive integer")
    return value


def _fanout_error_code(error: Exception) -> int:
    if isinstance(error, TurnStreamError):
        return EXIT_FINDING
    if isinstance(error, DaemonNotRunning | ModelResolutionError):
        return EXIT_CONFIG
    if isinstance(error, DaemonError):
        return EXIT_CONFIG if error.status_code is not None else EXIT_FINDING
    return EXIT_CONFIG


def _fanout_error_text(error: Exception) -> str:
    if isinstance(error, httpx.TransportError | ValidationError):
        return _daemon_failure_message(error)
    return str(error)


def _print_text(text: str) -> None:
    typer.echo(text, nl=False)


def _print_status_view(view: Any) -> None:
    if view.thread is None:
        typer.echo("no current thread")
        return
    typer.echo(f"thread {view.thread.short_id}  {view.thread.name or '(unnamed)'}")
    if view.latest_run is None:
        typer.echo("no runs")
        return
    run = view.latest_run
    typer.echo(f"run {run.id}  {run.status}  {run.agent}  {run.model}")
    origin = run.metadata.get("origin")
    if origin is not None:
        typer.echo(f"origin {origin}")
    labels = run.metadata.get("labels")
    if labels:
        typer.echo(f"labels {', '.join(str(label) for label in labels)}")
    metadata = run.run_metadata
    requested = (
        str(metadata.requested_max_transport_retries)
        if metadata.requested_max_transport_retries is not None
        else "provider default"
    )
    effective = (
        str(metadata.effective_max_transport_retries)
        if metadata.effective_max_transport_retries is not None
        else "unknown"
    )
    physical = (
        str(metadata.physical_model_request_count) if metadata.physical_model_request_count is not None else "unknown"
    )
    fallback = "enabled" if metadata.provider_fallback else "disabled"
    typer.echo(f"transport retries requested {requested}  effective {effective}  physical requests {physical}")
    typer.echo(f"provider fallback {fallback}")
    if run.usage is not None:
        requests = run.usage.get("requests", "unknown")
        input_tokens = run.usage.get("input_tokens", "unknown")
        output_tokens = run.usage.get("output_tokens", "unknown")
        typer.echo(f"usage requests {requests}  input tokens {input_tokens}  output tokens {output_tokens}")
    if run.error is not None:
        detail = f"  {run.error.type}: {run.error.message}" if run.error.type is not None else ""
        typer.echo(f"ended {run.error.reason}{detail}")
    typer.echo(f"events {view.events}  snapshots {view.snapshots}")
    typer.echo(f"messages {view.message_rows} rows  {view.message_bytes} bytes")
    for effect in view.unresolved_effects:
        typer.echo(f"unresolved: {effect.run_id} {effect.tool_name} {effect.tool_call_id} ({effect.note})")


# -- helpers -------------------------------------------------------------------


def _call(coro_factory: Any) -> None:
    try:
        with warnings.catch_warnings():
            # The fallback warning is one stderr line. It does not change the exit code.
            warnings.simplefilter("always", ThreadChoiceFallbackWarning)
            show_other = warnings.showwarning

            def show(
                message: Warning | str,
                category: type[Warning],
                filename: str,
                lineno: int,
                file: Any = None,
                line: str | None = None,
            ) -> None:
                if issubclass(category, ThreadChoiceFallbackWarning):
                    typer.echo(f"warning: {message}", err=True)
                else:
                    show_other(message, category, filename, lineno, file, line)

            warnings.showwarning = show  # ty: ignore[invalid-assignment]
            asyncio.run(coro_factory())
    except ConfigError as error:
        _fail(str(error))
    except DaemonNotRunning as error:
        _fail(str(error))
    except DaemonError as error:
        _fail(str(error), EXIT_CONFIG if error.status_code is not None else EXIT_FINDING)
    except (httpx.TransportError, ValidationError) as error:
        _fail(_daemon_failure_message(error))
    except ModelResolutionError as error:
        _fail(str(error))
    except SpecError as error:
        _fail(str(error))
    except SchemaError as error:
        _fail(str(error))


# The failures that mean the daemon could not answer, or answered in a form
# this client cannot read.
_DAEMON_FAILURES = (DaemonNotRunning, DaemonError, httpx.TransportError, ValidationError)

# The failures of one turn that become a failed input, not a crash.
_TURN_FAILURES = (*_DAEMON_FAILURES, TurnStreamError)


def _daemon_failure_message(error: Exception) -> str:
    """Return the text for a failed daemon call."""
    if isinstance(error, httpx.TransportError):
        detail = str(error) or type(error).__name__
        return f"lost the connection to the daemon ({detail}); check that `agentman serve` is running"
    if isinstance(error, ValidationError):
        return "the daemon sent a response this client cannot read; upgrade the client and daemon together"
    return str(error)


def _load_agent(context: Context, name: str):
    specs = discover_specs(context.directories.precedence())
    path = specs.get(name)
    if path is None:
        _fail(f"no agent named {name!r}; known agents: {', '.join(sorted(specs)) or '(none)'}")
    return load_spec(path)


async def _get_thread_by_id(client: Client, context: Context, value: str) -> Any | None:
    """Return the view of the thread with this full id, or ``None`` when the value is not a known id."""
    if _THREAD_ID.fullmatch(value) is None:
        return None
    try:
        view = await client.get_thread(value)
    except DaemonError as error:
        if error.status_code == 404:
            return None
        raise
    if view.thread.workspace != context.workspace:
        _fail(f"cannot show {value}: belongs to a different workspace")
    return view


async def _resolve_thread_id(client: Client, context: Context, name: str | None) -> str:
    if name is not None:
        thread = await client.resolve_thread(workspace=context.workspace, name=name)
        return thread.id
    current = _read_current(context)
    if current is None:
        _fail("no current thread; run `agentman new` first")
    return current


def _colliding_names(threads: list[Any]) -> set[str]:
    seen: dict[str, int] = {}
    for thread in threads:
        seen[thread.name] = seen.get(thread.name, 0) + 1
    return {name for name, count in seen.items() if count > 1}


def _read_current(context: Context) -> str | None:
    return read_current_thread(context.workspace)


def _write_current(context: Context, thread_id: str) -> None:
    write_current_thread(context.workspace, thread_id)


def main() -> None:
    app()


if __name__ == "__main__":
    main()
