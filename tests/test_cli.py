"""The CLI surface that does not need a daemon."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import typer
from pydantic import ValidationError
from typer.testing import CliRunner

import agentman.cli as cli
from agentman.cli import app
from agentman.client import Client, DaemonError, ThreadChoiceFallbackWarning, TurnOutcome, TurnStreamError
from agentman.config import CONFIG_FILENAME, Config, ConfigError, Value
from agentman.discovery import Directories
from agentman.model import ModelResolutionError
from agentman.protocol import PROTOCOL_VERSION, CancelRequest, TurnResponse
from agentman.schema import OutputValidationError


def test_config_prints_every_value_and_its_source(tmp_path: Path, monkeypatch) -> None:
    config_home = tmp_path / "config"
    (config_home / "agentman").mkdir(parents=True)
    (config_home / "agentman" / CONFIG_FILENAME).write_text(
        "database_url: postgresql://db\nmodel: inferference:gemma\n"
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(app, ["config"])

    assert result.exit_code == 0, result.output
    assert "database_url = postgresql://db" in result.output
    assert "model = inferference:gemma" in result.output
    assert "agent = default" in result.output
    assert str(config_home / "agentman" / CONFIG_FILENAME) in result.output


def test_version_reports_package_and_protocol_versions() -> None:
    from agentman import __version__

    result = CliRunner().invoke(app, ["version"])

    assert result.exit_code == 0, result.output
    assert result.output.strip() == f"agentman {__version__} (protocol {PROTOCOL_VERSION})"


@pytest.mark.parametrize("unknown", [True, False])
def test_resume_preflight_uses_non_sensitive_refusal_text(
    monkeypatch: pytest.MonkeyPatch,
    unknown: bool,
) -> None:
    context, _ = _fanout_test_setup()

    class FakeClient:
        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def get_run(self, run_id: str):
            if unknown:
                raise DaemonError("raw HTTP 404 detail", status_code=404)
            return SimpleNamespace(workspace="/private/repository/path", thread_id="thread-1")

        async def status(self, **_: object):
            raise AssertionError("a refused preflight must not inspect or resume the run")

    monkeypatch.setattr(cli, "_context", lambda **_: context)
    monkeypatch.setattr(cli, "_client", lambda _: FakeClient())
    result = CliRunner().invoke(app, ["resume", "run-unknown", "--yes"])

    assert result.exit_code == cli.EXIT_CONFIG, result.output
    assert "cannot resume run-unknown" in result.output
    expected = "not an agentman run" if unknown else "different workspace"
    assert expected in result.output
    assert "/private/repository/path" not in result.output
    assert "raw HTTP" not in result.output


def test_config_prints_the_router_url_inferference_resolves(tmp_path: Path, monkeypatch) -> None:
    """F10: an unset router_url must not read as `(unset)`."""
    import inferference

    config_home = tmp_path / "config"
    (config_home / "agentman").mkdir(parents=True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(inferference, "resolve_router_url", lambda: "http://127.0.0.1:9999/v1")

    result = CliRunner().invoke(app, ["config"])

    assert result.exit_code == 0, result.output
    assert "router_url = http://127.0.0.1:9999/v1" in result.output
    assert "resolved from inferference" in result.output


def test_config_reports_an_unresolved_router_url(tmp_path: Path, monkeypatch) -> None:
    import inferference

    config_home = tmp_path / "config"
    (config_home / "agentman").mkdir(parents=True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.chdir(tmp_path)

    def explode() -> str:
        raise inferference.ConfigError("no placement at /nowhere/placement.yaml")

    monkeypatch.setattr(inferference, "resolve_router_url", explode)

    result = CliRunner().invoke(app, ["config"])

    assert result.exit_code == 0, result.output
    assert "router_url = (unresolved: no placement at /nowhere/placement.yaml)" in result.output


def test_config_explicit_router_url_does_not_consult_inferference(tmp_path: Path, monkeypatch) -> None:
    import inferference

    config_home = tmp_path / "config"
    (config_home / "agentman").mkdir(parents=True)
    (config_home / "agentman" / CONFIG_FILENAME).write_text("router_url: http://explicit.test/v1\n")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.chdir(tmp_path)

    def explode() -> str:
        raise AssertionError("explicit router_url must win")

    monkeypatch.setattr(inferference, "resolve_router_url", explode)

    result = CliRunner().invoke(app, ["config"])

    assert result.exit_code == 0, result.output
    assert "router_url = http://explicit.test/v1" in result.output


def test_migrate_uses_global_database_configuration(tmp_path: Path, monkeypatch) -> None:
    config_home = tmp_path / "config"
    global_dir = config_home / "agentman"
    global_dir.mkdir(parents=True)
    (global_dir / CONFIG_FILENAME).write_text("database_url: postgresql://db\n")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))

    seen: list[str | None] = []

    def migrate(config: Config) -> None:
        seen.append(config.database_url.value)

    monkeypatch.setattr("agentman.daemon.migrate_database", migrate)
    result = CliRunner().invoke(app, ["migrate"])

    assert result.exit_code == cli.EXIT_OK, result.output
    assert seen == ["postgresql://db"]


@pytest.mark.parametrize("args", [["send", "--not-a-real-option", "hello"], ["send"]])
def test_cli_usage_errors_use_exit_code_three(args: list[str]) -> None:
    result = CliRunner().invoke(app, args)

    assert result.exit_code == cli.EXIT_USAGE, result.output


def test_cli_success_uses_exit_code_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    async def succeed(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(cli, "_one_turn", succeed)

    result = CliRunner().invoke(app, ["send", "hello"])

    assert result.exit_code == cli.EXIT_OK, result.output


def test_send_reports_turn_error_after_client_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    context, setup = _fanout_test_setup()
    client_closed = False
    failures: list[tuple[str, int, bool]] = []

    class FakeClient:
        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, *_: object) -> None:
            nonlocal client_closed
            client_closed = True

        async def thread_fields(self, workspace: str, choice: str) -> dict[str, str]:
            return {"thread_id": "thread-1"}

        async def run_turn(self, request: object, on_delta: object = None, ids: object = None) -> TurnResponse:
            raise TurnStreamError("turn cancelled")

    def fail(message: str, code: int = cli.EXIT_CONFIG) -> None:
        failures.append((message, code, client_closed))
        raise typer.Exit(code)

    monkeypatch.setattr(cli, "_context", lambda **_: context)
    monkeypatch.setattr(cli, "_prepare_turn", lambda _: setup)
    monkeypatch.setattr(cli, "_turn_request", lambda *_, **__: object())
    monkeypatch.setattr(cli, "_client", lambda _: FakeClient())
    monkeypatch.setattr(cli, "_fail", fail)

    with pytest.raises(typer.Exit) as error:
        asyncio.run(cli._one_turn("hello", agent=None, model=None, mode="live"))

    assert error.value.exit_code == cli.EXIT_FINDING
    assert failures == [("turn cancelled", cli.EXIT_FINDING, True)]


def test_cli_configuration_failure_uses_exit_code_two(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(*args: object, **kwargs: object) -> None:
        raise ConfigError("invalid configuration")

    monkeypatch.setattr(cli, "_one_turn", fail)

    result = CliRunner().invoke(app, ["send", "hello"])

    assert result.exit_code == cli.EXIT_CONFIG, result.output
    assert "invalid configuration" in result.output


def test_cli_missing_daemon_is_configuration_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(*args: object, **kwargs: object) -> None:
        from agentman.client import DaemonNotRunning

        raise DaemonNotRunning("cannot connect; start `agentman serve`")

    monkeypatch.setattr(cli, "_one_turn", fail)

    result = CliRunner().invoke(app, ["send", "hello"])

    assert result.exit_code == cli.EXIT_CONFIG, result.output
    assert "start `agentman serve`" in result.output


def test_send_passes_transport_retry_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int | None] = []
    run_ids: list[str | None] = []

    async def fake_one_turn(
        message: str,
        *,
        agent: object,
        model: object,
        mode: object,
        thread: object,
        max_transport_retries: int | None,
        run_id: str | None = None,
        metadata: object = None,
        harness: object = None,
    ) -> None:
        calls.append(max_transport_retries)
        run_ids.append(run_id)

    monkeypatch.setattr(cli, "_one_turn", fake_one_turn)
    result = CliRunner().invoke(app, ["send", "hello", "--max-transport-retries", "0"])

    assert result.exit_code == 0, result.output
    assert calls == [0]
    assert run_ids == [None]

    result = CliRunner().invoke(app, ["send", "hello", "--run-id", "folio-1"])

    assert result.exit_code == 0, result.output
    assert run_ids == [None, "folio-1"]


def test_send_rejects_negative_transport_retry_limit() -> None:
    result = CliRunner().invoke(app, ["send", "hello", "--max-transport-retries", "-1"])

    assert result.exit_code == 3


def test_pipe_each_parses_explicit_and_no_value_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []

    async def fake_fan_out(records: list[str], **kwargs: object) -> None:
        calls.append({"records": records, **kwargs})

    monkeypatch.setattr(cli, "_fan_out", fake_fan_out)

    explicit = CliRunner().invoke(
        app,
        ["pipe", "--each", "-j", "2", "--max-transport-retries", "0"],
        input="one\n\n",
    )
    automatic = CliRunner().invoke(app, ["pipe", "--each", "-j"], input="one\n")

    assert explicit.exit_code == 0, explicit.output
    assert automatic.exit_code == 0, automatic.output
    assert calls[0]["jobs"] == 2
    assert calls[0]["max_transport_retries"] == 0
    assert calls[0]["records"] == ["one", ""]
    assert calls[1]["jobs"] is None
    assert calls[1]["records"] == ["one"]


@pytest.mark.parametrize("raw", ["0", "-1", "not-an-integer"])
def test_pipe_each_rejects_invalid_jobs(raw: str) -> None:
    result = CliRunner().invoke(app, ["pipe", "--each", "-j", raw], input="line\n")

    assert result.exit_code == 3
    assert "job count must be a positive integer" in result.output


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", []),
        ("one\n", ["one"]),
        ("\n", [""]),
        ("one\n\ntwo", ["one", "", "two"]),
    ],
)
def test_pipe_each_splits_physical_records(text: str, expected: list[str]) -> None:
    assert cli._split_pipe_records(text) == expected


def test_pipe_without_each_keeps_the_single_turn_path(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, object, object, object, int | None]] = []

    async def fake_one_turn(
        message: str,
        *,
        agent: object,
        model: object,
        mode: object,
        thread: object,
        input_text: object,
        max_transport_retries: int | None,
        metadata: object = None,
        harness: object = None,
    ) -> None:
        calls.append((message, agent, model, mode, max_transport_retries))

    monkeypatch.setattr(cli, "_one_turn", fake_one_turn)
    result = CliRunner().invoke(
        app,
        ["pipe", "summarize", "--json", "--max-transport-retries", "0"],
        input="payload\n",
    )

    assert result.exit_code == 0, result.output
    assert calls == [("summarize\n\npayload\n", None, None, "legacy", 0)]


def test_pipe_preamble_is_applied_to_each_record() -> None:
    assert cli._compose_pipe_message("review", "first") == "review\n\nfirst"
    assert cli._compose_pipe_message("review", "") == "review\n\n"


def _fanout_test_setup(*, typed: bool = False, model: str = "inferference:alias") -> tuple[cli.Context, cli._TurnSetup]:
    context = cli.Context(
        config=Config(
            agent=Value("worker", "test"),
            model=Value(model, "test"),
            database_url=Value(None, "test"),
            socket=Value("/tmp/agentman.sock", "test"),
            router_url=Value(None, "test"),
        ),
        directories=Directories(workspace=Path("/repo"), repo=None, global_=None),
        workspace="/repo",
    )
    spec = SimpleNamespace(
        agent=SimpleNamespace(model_dump=lambda **_: {"instructions": "test"}),
        tools=None,
        name="worker",
    )
    setup = cli._TurnSetup(
        context=context,
        agent_name="worker",
        model=model,
        spec=spec,
        output_ref=SimpleNamespace(target="models:Answer") if typed else None,
        output_schema={} if typed else None,
        output_type="models:Answer" if typed else "str",
    )
    return context, setup


def test_turn_request_carries_explicit_transport_retry_limit() -> None:
    _, setup = _fanout_test_setup()

    request = cli._turn_request(
        setup,
        thread_fields={"thread_id": "thread-1"},
        prompt="hello",
        max_transport_retries=0,
    )

    assert request.max_transport_retries == 0
    assert request.thread_id == "thread-1"


def test_pipe_each_no_value_jobs_uses_default_through_the_cli_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context, setup = _fanout_test_setup()
    parallelism_calls: list[tuple[str, int | None, str | None]] = []

    async def fake_parallelism(
        model: str, *, jobs: int | None, router_url: str | None, api_key: str | None = None
    ) -> int:
        parallelism_calls.append((model, jobs, router_url))
        return 2

    class FakeClient:
        def __init__(self) -> None:
            self.requests = []

        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def thread_fields(self, workspace: str, choice: str) -> dict[str, str]:
            return {"thread_id": "thread-1"}

        async def stream_turns(self, requests, *, concurrency: int) -> list[TurnOutcome]:
            self.requests.extend(requests)
            return [
                TurnOutcome(
                    index=index,
                    response=TurnResponse(run_id=f"run-{index}", thread_id=request.thread_id, output=f"output-{index}"),
                )
                for index, request in enumerate(requests)
            ]

    client = FakeClient()
    monkeypatch.setattr(cli, "_context", lambda **_: context)
    monkeypatch.setattr(cli, "_prepare_turn", lambda _: setup)
    monkeypatch.setattr(cli, "_client", lambda _: client)
    monkeypatch.setattr(cli, "resolve_parallelism", fake_parallelism)

    result = CliRunner().invoke(app, ["pipe", "--each", "review", "-j"], input="alpha\n\nbeta\n")

    assert result.exit_code == 0, result.output
    assert parallelism_calls == [("inferference:alias", None, None)]
    assert [request.prompt for request in client.requests] == [
        "review\n\nalpha",
        "review\n\n",
        "review\n\nbeta",
    ]
    assert [request.thread_id for request in client.requests] == ["thread-1"] * 3
    assert result.output.splitlines() == ["[1]", "output-0", "[2]", "output-1", "[3]", "output-2"]


def test_pipe_each_model_resolution_failure_is_config_error_before_any_work(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    context, setup = _fanout_test_setup()
    client_calls: list[str] = []

    async def fail_parallelism(*args: object, **kwargs: object) -> int:
        raise ModelResolutionError("capability lookup failed")

    def fail_client(_: cli.Context) -> object:
        client_calls.append("client")
        raise AssertionError("the daemon client must not open after default resolution fails")

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(cli, "_context", lambda **_: context)
    monkeypatch.setattr(cli, "_prepare_turn", lambda _: setup)
    monkeypatch.setattr(cli, "_client", fail_client)
    monkeypatch.setattr(cli, "resolve_parallelism", fail_parallelism)

    result = CliRunner().invoke(app, ["pipe", "--each", "-j"], input="alpha\nbeta\n")

    assert result.exit_code == cli.EXIT_CONFIG, result.output
    assert "capability lookup failed" in result.output
    assert client_calls == []
    assert not (tmp_path / "state" / "agentman" / "current.json").exists()


def test_pipe_each_keeps_successes_and_reports_indexed_validation_and_stream_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context, setup = _fanout_test_setup(typed=True)

    class FakeClient:
        def __init__(self) -> None:
            self.requests = []

        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def thread_fields(self, workspace: str, choice: str) -> dict[str, str]:
            return {"thread": choice}

        async def stream_turns(self, requests, *, concurrency: int) -> list[TurnOutcome]:
            self.requests.extend(requests)
            return [
                TurnOutcome(
                    index=0,
                    response=TurnResponse(run_id="run-0", thread_id="thread-1", output={"value": "zero"}),
                ),
                TurnOutcome(index=1, response=TurnResponse(run_id="run-1", thread_id="thread-1", output={"bad": True})),
                TurnOutcome(index=2, error=DaemonError("daemon failed")),
                TurnOutcome(
                    index=3,
                    response=TurnResponse(run_id="run-3", thread_id="thread-1", output={"value": "three"}),
                ),
            ]

    def validate_one_line(reference: object, payload: str, *, workspace: Path) -> str:
        value = json.loads(payload)
        if "value" not in value:
            raise OutputValidationError("missing value")
        return payload

    client = FakeClient()
    monkeypatch.setattr(cli, "_context", lambda **_: context)
    monkeypatch.setattr(cli, "_prepare_turn", lambda _: setup)
    monkeypatch.setattr(cli, "_client", lambda _: client)
    monkeypatch.setattr(cli, "validate_output", validate_one_line)

    result = CliRunner().invoke(app, ["pipe", "--each", "-j", "4", "--json"], input="one\ntwo\nthree\nfour\n")

    assert result.exit_code == cli.EXIT_FINDING, result.output
    assert [json.loads(line) for line in result.output.splitlines() if line.startswith("{")] == [
        {"value": "zero"},
        {"value": "three"},
    ]
    assert "input 2: output failed validation: missing value" in result.output
    assert "input 3: daemon failed" in result.output
    assert len(client.requests) == 4


def test_status_prints_the_usage_and_end_reason_of_a_cancelled_run(capsys) -> None:
    from datetime import UTC, datetime

    from agentman.protocol import RunError, RunInfo, StatusView, ThreadInfo

    now = datetime.now(UTC)
    view = StatusView(
        thread=ThreadInfo(
            id="t" * 32, workspace="/repo", name="topic", created_at=now, updated_at=now, short_id="tttttttt"
        ),
        latest_run=RunInfo(
            id="run-1",
            thread_id="t" * 32,
            workspace="/repo",
            agent="topic",
            model="openai:slow",
            status="cancelled",
            prompt="p",
            usage={"requests": 1, "input_tokens": 120, "output_tokens": 30},
            error=RunError(reason="cancel_requested"),
            created_at=now,
            updated_at=now,
        ),
    )

    cli._print_status_view(view)

    output = capsys.readouterr().out
    assert "run run-1  cancelled  topic  openai:slow" in output
    assert "usage requests 1  input tokens 120  output tokens 30" in output
    assert "ended cancel_requested\n" in output


def test_cancel_accepts_a_run_id(monkeypatch: pytest.MonkeyPatch) -> None:
    context, _ = _fanout_test_setup()
    calls: list[tuple[str, str]] = []

    class FakeClient:
        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def capabilities(self) -> list[str]:
            return ["cancel"]

        async def cancel_run(self, run_id: str, *, workspace: str) -> SimpleNamespace:
            calls.append((run_id, workspace))
            return SimpleNamespace(run_id=run_id, status="cancelled", cancelled=True)

    monkeypatch.setattr(cli, "_context", lambda **_: context)
    monkeypatch.setattr(cli, "_client", lambda _: FakeClient())

    result = CliRunner().invoke(app, ["cancel", "run-1"])

    assert result.exit_code == 0, result.output
    assert result.output.strip() == "cancelled run-1"
    assert calls == [("run-1", "/repo")]


def test_cancel_resolves_a_thread_and_only_cancels_running_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    context, _ = _fanout_test_setup()
    calls: list[str] = []

    class FakeClient:
        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def capabilities(self) -> list[str]:
            return ["cancel"]

        async def resolve_thread(self, *, workspace: str, name: str) -> SimpleNamespace:
            assert (workspace, name) == ("/repo", "review")
            return SimpleNamespace(id="thread-1")

        async def get_thread(self, thread_id: str) -> SimpleNamespace:
            assert thread_id == "thread-1"
            return SimpleNamespace(
                runs=[
                    SimpleNamespace(id="run-running", status="running"),
                    SimpleNamespace(id="run-done", status="completed"),
                ]
            )

        async def cancel_run(self, run_id: str, *, workspace: str) -> SimpleNamespace:
            assert workspace == "/repo"
            calls.append(run_id)
            return SimpleNamespace(run_id=run_id, status="cancelled", cancelled=True)

    monkeypatch.setattr(cli, "_context", lambda **_: context)
    monkeypatch.setattr(cli, "_client", lambda _: FakeClient())

    result = CliRunner().invoke(app, ["cancel", "--thread", "review"])

    assert result.exit_code == 0, result.output
    assert result.output.strip() == "cancelled run-running"
    assert calls == ["run-running"]


def test_cancel_all_running_reaches_a_run_in_an_ephemeral_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    context, _ = _fanout_test_setup()
    calls: list[str] = []

    class FakeClient:
        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def capabilities(self) -> list[str]:
            return ["cancel"]

        async def list_threads(self, *, workspace: str, include_ephemeral: bool = False) -> list[SimpleNamespace]:
            assert workspace == "/repo"
            threads = [SimpleNamespace(id="thread-1"), SimpleNamespace(id="thread-2")]
            if include_ephemeral:
                threads.append(SimpleNamespace(id="thread-eph"))
            return threads

        async def get_thread(self, thread_id: str) -> SimpleNamespace:
            runs = {
                "thread-1": [SimpleNamespace(id="run-1", status="running")],
                "thread-2": [SimpleNamespace(id="run-2", status="failed")],
                "thread-eph": [SimpleNamespace(id="run-eph", status="running")],
            }
            return SimpleNamespace(runs=runs[thread_id])

        async def cancel_run(self, run_id: str, *, workspace: str) -> SimpleNamespace:
            assert workspace == "/repo"
            calls.append(run_id)
            return SimpleNamespace(run_id=run_id, status="cancelled", cancelled=True)

    monkeypatch.setattr(cli, "_context", lambda **_: context)
    monkeypatch.setattr(cli, "_client", lambda _: FakeClient())

    result = CliRunner().invoke(app, ["cancel", "--all-running"])

    assert result.exit_code == 0, result.output
    assert result.output.strip() == "cancelled run-1\ncancelled run-eph"
    assert calls == ["run-1", "run-eph"]


def test_cancel_reports_when_no_run_is_running(monkeypatch: pytest.MonkeyPatch) -> None:
    context, _ = _fanout_test_setup()

    class FakeClient:
        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def capabilities(self) -> list[str]:
            return ["cancel"]

        async def list_threads(self, *, workspace: str, include_ephemeral: bool = False) -> list[SimpleNamespace]:
            return [SimpleNamespace(id="thread-1")]

        async def get_thread(self, thread_id: str) -> SimpleNamespace:
            return SimpleNamespace(runs=[SimpleNamespace(id="run-1", status="completed")])

    monkeypatch.setattr(cli, "_context", lambda **_: context)
    monkeypatch.setattr(cli, "_client", lambda _: FakeClient())

    result = CliRunner().invoke(app, ["cancel", "--all-running"])

    assert result.exit_code == 0, result.output
    assert result.output.strip() == "no running run"


def test_cancel_reports_an_already_ended_named_run_as_a_finding(monkeypatch: pytest.MonkeyPatch) -> None:
    context, _ = _fanout_test_setup()

    class FakeClient:
        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def capabilities(self) -> list[str]:
            return ["cancel"]

        async def cancel_run(self, run_id: str, *, workspace: str) -> SimpleNamespace:
            return SimpleNamespace(run_id=run_id, status="completed", cancelled=False)

    monkeypatch.setattr(cli, "_context", lambda **_: context)
    monkeypatch.setattr(cli, "_client", lambda _: FakeClient())

    result = CliRunner().invoke(app, ["cancel", "run-1"])

    assert result.exit_code == cli.EXIT_FINDING, result.output
    assert result.output.strip() == "not cancelled run-1: already completed"


def test_cancel_refuses_an_old_daemon_without_the_capability(monkeypatch: pytest.MonkeyPatch) -> None:
    context, _ = _fanout_test_setup()

    class FakeClient:
        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def capabilities(self) -> list[str]:
            return []

    monkeypatch.setattr(cli, "_context", lambda **_: context)
    monkeypatch.setattr(cli, "_client", lambda _: FakeClient())

    result = CliRunner().invoke(app, ["cancel", "run-1"])

    assert result.exit_code == cli.EXIT_CONFIG, result.output
    assert "daemon does not support cancel" in result.output


@pytest.mark.parametrize("arguments", [[], ["run-1", "--all-running"]])
def test_cancel_requires_exactly_one_selector(arguments: list[str]) -> None:
    result = CliRunner().invoke(app, ["cancel", *arguments])

    assert result.exit_code == cli.EXIT_USAGE, result.output
    assert "exactly one" in result.output


def _cancel_client(*, runs: list[tuple[str, str]], results: dict[str, object]) -> object:
    """Build a fake client. ``runs`` are (run id, status); a result may be an exception."""

    class FakeClient:
        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def capabilities(self) -> list[str]:
            return ["cancel"]

        async def list_threads(self, *, workspace: str, include_ephemeral: bool = False) -> list[SimpleNamespace]:
            return [SimpleNamespace(id="thread-1")]

        async def get_thread(self, thread_id: str) -> SimpleNamespace:
            return SimpleNamespace(runs=[SimpleNamespace(id=run, status=status) for run, status in runs])

        async def cancel_run(self, run_id: str, *, workspace: str) -> SimpleNamespace:
            result = results[run_id]
            if isinstance(result, Exception):
                raise result
            return SimpleNamespace(run_id=run_id, status=result, cancelled=result == "cancelled")

    return FakeClient()


def test_cancel_all_running_continues_after_an_error_and_exits_two(monkeypatch: pytest.MonkeyPatch) -> None:
    context, _ = _fanout_test_setup()
    fake = _cancel_client(
        runs=[("run-1", "running"), ("run-2", "running"), ("run-3", "running")],
        results={
            "run-1": "cancelled",
            "run-2": DaemonError("daemon returned 409: not cancellable", status_code=409),
            "run-3": "completed",
        },
    )
    monkeypatch.setattr(cli, "_context", lambda **_: context)
    monkeypatch.setattr(cli, "_client", lambda _: fake)

    result = CliRunner().invoke(app, ["cancel", "--all-running"])

    assert result.exit_code == cli.EXIT_CONFIG, result.output
    assert "cancelled run-1" in result.output
    assert "error: cancel run-2: daemon returned 409: not cancellable" in result.output
    assert "not cancelled run-3: already completed" in result.output


def test_cancel_thread_exits_one_when_a_run_was_already_final(monkeypatch: pytest.MonkeyPatch) -> None:
    context, _ = _fanout_test_setup()
    fake = _cancel_client(
        runs=[("run-1", "running"), ("run-2", "running")],
        results={"run-1": "cancelled", "run-2": "completed"},
    )
    fake.resolve_thread = lambda **_: asyncio.sleep(0, result=SimpleNamespace(id="thread-1"))
    monkeypatch.setattr(cli, "_context", lambda **_: context)
    monkeypatch.setattr(cli, "_client", lambda _: fake)

    result = CliRunner().invoke(app, ["cancel", "--thread", "review"])

    assert result.exit_code == cli.EXIT_FINDING, result.output
    assert "cancelled run-1" in result.output
    assert "not cancelled run-2: already completed" in result.output


def test_cancel_all_running_exits_zero_when_every_run_is_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    context, _ = _fanout_test_setup()
    fake = _cancel_client(
        runs=[("run-1", "running"), ("run-2", "running")],
        results={"run-1": "cancelled", "run-2": "cancelled"},
    )
    monkeypatch.setattr(cli, "_context", lambda **_: context)
    monkeypatch.setattr(cli, "_client", lambda _: fake)

    result = CliRunner().invoke(app, ["cancel", "--all-running"])

    assert result.exit_code == 0, result.output


def test_cancel_one_run_id_still_stops_on_a_daemon_error(monkeypatch: pytest.MonkeyPatch) -> None:
    context, _ = _fanout_test_setup()
    fake = _cancel_client(runs=[], results={"run-1": DaemonError("daemon returned 404: unknown run", status_code=404)})
    monkeypatch.setattr(cli, "_context", lambda **_: context)
    monkeypatch.setattr(cli, "_client", lambda _: fake)

    result = CliRunner().invoke(app, ["cancel", "run-1"])

    assert result.exit_code == cli.EXIT_CONFIG, result.output
    assert "daemon returned 404: unknown run" in result.output


def test_cancel_all_running_maps_a_lost_connection_to_exit_two(monkeypatch: pytest.MonkeyPatch) -> None:
    context, _ = _fanout_test_setup()
    fake = _cancel_client(
        runs=[("run-1", "running"), ("run-2", "running")],
        results={"run-1": httpx.ReadError("boom"), "run-2": "cancelled"},
    )
    monkeypatch.setattr(cli, "_context", lambda **_: context)
    monkeypatch.setattr(cli, "_client", lambda _: fake)

    result = CliRunner().invoke(app, ["cancel", "--all-running"])

    assert result.exit_code == cli.EXIT_CONFIG, result.output
    assert "error: cancel run-1: lost the connection to the daemon" in result.output
    assert "cancelled run-2" in result.output


def _invalid_cancel_response() -> ValidationError:
    try:
        CancelRequest.model_validate({"workspace": "/repo", "unknown_field": 1})
    except ValidationError as error:
        return error
    raise AssertionError("the model accepted an extra field")


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (httpx.ReadTimeout(""), "lost the connection to the daemon (ReadTimeout)"),
        (httpx.RemoteProtocolError("server disconnected"), "lost the connection to the daemon (server disconnected)"),
        (httpx.ReadError("reset"), "lost the connection to the daemon (reset)"),
    ],
)
def test_call_maps_transport_errors_to_exit_two(error: Exception, expected: str, capsys) -> None:
    async def fail() -> None:
        raise error

    with pytest.raises(typer.Exit) as exit_info:
        cli._call(fail)

    assert exit_info.value.exit_code == cli.EXIT_CONFIG
    assert expected in capsys.readouterr().err


def test_call_maps_a_protocol_skew_to_exit_two(capsys) -> None:
    error = _invalid_cancel_response()

    async def fail() -> None:
        raise error

    with pytest.raises(typer.Exit) as exit_info:
        cli._call(fail)

    assert exit_info.value.exit_code == cli.EXIT_CONFIG
    assert "upgrade the client and daemon together" in capsys.readouterr().err


def test_send_lets_a_broken_pipe_in_the_live_output_escape(monkeypatch: pytest.MonkeyPatch) -> None:
    context, setup = _fanout_test_setup()

    class FakeClient:
        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def thread_fields(self, workspace: str, choice: str) -> dict[str, str]:
            return {"thread_id": "thread-1"}

        async def run_turn(self, request: object, on_delta: object = None, ids: object = None) -> TurnResponse:
            assert callable(on_delta)
            on_delta("text")
            raise AssertionError("unreachable")

    def broken_pipe(_: object) -> None:
        raise BrokenPipeError

    monkeypatch.setattr(cli, "_context", lambda **_: context)
    monkeypatch.setattr(cli, "_prepare_turn", lambda _: setup)
    monkeypatch.setattr(cli, "_turn_request", lambda *_, **__: object())
    monkeypatch.setattr(cli, "_client", lambda _: FakeClient())
    monkeypatch.setattr(cli, "_print_text", broken_pipe)

    with pytest.raises(BrokenPipeError):
        asyncio.run(cli._one_turn("hello", agent=None, model=None, mode="live"))


def test_status_prints_the_origin_and_labels_of_a_run(capsys) -> None:
    from datetime import UTC, datetime

    from agentman.protocol import RunInfo, StatusView, ThreadInfo

    now = datetime.now(UTC)
    view = StatusView(
        thread=ThreadInfo(
            id="t" * 32, workspace="/repo", name="topic", created_at=now, updated_at=now, short_id="tttttttt"
        ),
        latest_run=RunInfo(
            id="run-1",
            thread_id="t" * 32,
            workspace="/repo",
            agent="topic",
            model="openai:slow",
            status="completed",
            prompt="p",
            metadata={"origin": "devman:inbox", "labels": ["a", "b"]},
            created_at=now,
            updated_at=now,
        ),
    )

    cli._print_status_view(view)

    output = capsys.readouterr().out
    assert "origin devman:inbox\n" in output
    assert "labels a, b\n" in output


def test_status_omits_origin_and_labels_when_a_run_has_none(capsys) -> None:
    from datetime import UTC, datetime

    from agentman.protocol import RunInfo, StatusView, ThreadInfo

    now = datetime.now(UTC)
    view = StatusView(
        thread=ThreadInfo(
            id="t" * 32, workspace="/repo", name="topic", created_at=now, updated_at=now, short_id="tttttttt"
        ),
        latest_run=RunInfo(
            id="run-1",
            thread_id="t" * 32,
            workspace="/repo",
            agent="topic",
            model="openai:slow",
            status="completed",
            prompt="p",
            created_at=now,
            updated_at=now,
        ),
    )

    cli._print_status_view(view)

    output = capsys.readouterr().out
    assert "origin" not in output
    assert "labels" not in output


def test_send_builds_metadata_from_origin_and_label_options(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[object] = []

    async def fake_one_turn(message: str, *, metadata: object = None, **_: object) -> None:
        calls.append(metadata)

    monkeypatch.setattr(cli, "_one_turn", fake_one_turn)
    result = CliRunner().invoke(app, ["send", "hello", "--origin", "user", "--label", "a", "--label", "b"])

    assert result.exit_code == 0, result.output
    assert calls == [{"origin": "user", "labels": ["a", "b"]}]


def test_send_without_options_sends_no_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[object] = []

    async def fake_one_turn(message: str, *, metadata: object = None, **_: object) -> None:
        calls.append(metadata)

    monkeypatch.setattr(cli, "_one_turn", fake_one_turn)
    result = CliRunner().invoke(app, ["send", "hello"])

    assert result.exit_code == 0, result.output
    assert calls == [None]


def test_pipe_passes_metadata_to_each_path(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[object] = []

    async def fake_one_turn(message: str, *, metadata: object = None, **_: object) -> None:
        calls.append(metadata)

    async def fake_fan_out(records: list[str], *, metadata: object = None, **_: object) -> None:
        calls.append(metadata)

    monkeypatch.setattr(cli, "_one_turn", fake_one_turn)
    monkeypatch.setattr(cli, "_fan_out", fake_fan_out)
    single = CliRunner().invoke(app, ["pipe", "--label", "x"], input="payload\n")
    each = CliRunner().invoke(app, ["pipe", "--each", "--origin", "job"], input="one\n")

    assert single.exit_code == 0, single.output
    assert each.exit_code == 0, each.output
    assert calls == [{"labels": ["x"]}, {"origin": "job"}]


def test_send_rejects_metadata_above_the_size_limit() -> None:
    result = CliRunner().invoke(app, ["send", "hello", "--label", "x" * 9000])

    assert result.exit_code == 3
    assert "limit" in result.output


# -- thread choice and output format -------------------------------------------


class _TurnClient(Client):
    """A client with no daemon. It answers each turn at once, or after a delay."""

    def __init__(self, *, fail: tuple[str, ...] = (), delays: dict[str, float] | None = None) -> None:
        super().__init__("/tmp/agentman-test.sock")
        self.fail = fail
        self.delays = delays or {}
        self.requests: list[object] = []
        self.created = 0
        self.concurrency: int | None = None
        self.listed: list[bool] = []

    async def new_thread(self, *, workspace: str, name: str | None = None):
        self.created += 1
        return SimpleNamespace(id=f"made-{self.created}")

    async def list_threads(self, *, workspace: str, include_ephemeral: bool = False) -> list[object]:
        self.listed.append(include_ephemeral)
        return []

    async def stream_turns(self, requests, *, concurrency: int):
        self.concurrency = concurrency
        return await super().stream_turns(requests, concurrency=concurrency)

    async def _drain(self, request, on_delta, ids):
        self.requests.append(request)
        await asyncio.sleep(self.delays.get(request.prompt, 0))
        if request.thread_id == "missing":
            raise DaemonError("daemon returned 404: no such thread", status_code=404)
        if request.prompt in self.fail:
            raise TurnStreamError(f"failed {request.prompt}")
        if on_delta is not None:
            on_delta("hel")
            on_delta("lo")
        thread_id = request.thread_id or f"{request.thread}-{len(self.requests)}"
        ids.run_id = f"run-{request.prompt}"
        ids.thread_id = thread_id
        return TurnResponse(run_id=ids.run_id, thread_id=thread_id, output=f"answer {request.prompt}")


@pytest.fixture
def turn_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Patch the CLI to use `_TurnClient`. Use a private state folder for the pointer."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    client = _TurnClient()
    context, setup = _fanout_test_setup(model="local:model")
    monkeypatch.setattr(cli, "_context", lambda **_: context)
    monkeypatch.setattr(cli, "_prepare_turn", lambda _: setup)
    monkeypatch.setattr(cli, "_client", lambda _: client)
    return client


def _pointer() -> str | None:
    from agentman.discovery import read_current_thread

    return read_current_thread("/repo")


@pytest.mark.parametrize(
    "args",
    [
        ["send", "x", "--ephemeral", "--thread", "new"],
        ["pipe", "--ephemeral", "--thread", "current"],
        ["pipe", "--each", "--ephemeral", "--thread", "current"],
        ["pipe", "--shared-thread"],
        ["pipe", "--each", "--shared-thread", "--ephemeral"],
        ["pipe", "--each", "--shared-thread", "--thread", "new"],
        ["send", "x", "--json", "--format", "text"],
        ["send", "x", "--json", "--format", "jsonl"],
        ["pipe", "--each", "--json", "--format", "text"],
        ["send", "x", "--format", "xml"],
    ],
)
def test_thread_and_format_conflicts_exit_with_usage_code(args: list[str], turn_env: _TurnClient) -> None:
    result = CliRunner().invoke(app, args, input="a\n")

    assert result.exit_code == cli.EXIT_USAGE, result.output
    assert turn_env.requests == []


def test_send_thread_new_makes_the_new_thread_current(turn_env: _TurnClient) -> None:
    result = CliRunner().invoke(app, ["send", "x", "--thread", "new"])

    assert result.exit_code == 0, result.output
    assert [(r.thread, r.thread_id) for r in turn_env.requests] == [("new", None)]
    assert _pointer() == "new-1"


def test_a_failed_single_turn_record_keeps_the_ids_that_the_stream_named(turn_env: _TurnClient) -> None:
    async def drain(request, on_delta, ids):
        ids.run_id = "run-9"
        ids.thread_id = "thread-9"
        raise TurnStreamError("the stream broke")

    turn_env._drain = drain  # type: ignore[method-assign]

    result = CliRunner().invoke(app, ["send", "x", "--format", "jsonl"])

    assert result.exit_code != 0, result.output
    record = json.loads(result.stdout)
    assert record["ok"] is False
    assert (record["run_id"], record["thread_id"]) == ("run-9", "thread-9")


def test_send_ephemeral_does_not_write_the_pointer(turn_env: _TurnClient) -> None:
    result = CliRunner().invoke(app, ["send", "x", "--ephemeral"])

    assert result.exit_code == 0, result.output
    assert [(r.thread, r.thread_id) for r in turn_env.requests] == [("ephemeral", None)]
    assert _pointer() is None


def test_send_defaults_to_the_current_thread(turn_env: _TurnClient) -> None:
    first = CliRunner().invoke(app, ["send", "x"])
    second = CliRunner().invoke(app, ["send", "y"])

    assert first.exit_code == second.exit_code == 0
    assert [(r.thread, r.thread_id) for r in turn_env.requests] == [(None, "made-1")] * 2
    assert turn_env.created == 1


def test_send_thread_id_uses_that_thread_and_keeps_the_pointer(turn_env: _TurnClient) -> None:
    result = CliRunner().invoke(app, ["send", "x", "--thread", "thread-9"])

    assert result.exit_code == 0, result.output
    assert [r.thread_id for r in turn_env.requests] == ["thread-9"]
    assert _pointer() is None


def test_send_unknown_thread_id_is_a_configuration_failure(turn_env: _TurnClient) -> None:
    result = CliRunner().invoke(app, ["send", "x", "--thread", "missing"])

    assert result.exit_code == cli.EXIT_CONFIG, result.output
    assert "no such thread" in result.stderr
    assert result.stdout == ""


def test_pipe_each_gives_each_line_its_own_ephemeral_thread(turn_env: _TurnClient) -> None:
    result = CliRunner().invoke(app, ["pipe", "--each"], input="a\nb\nc\n")

    assert result.exit_code == 0, result.output
    assert [(r.thread, r.thread_id) for r in turn_env.requests] == [("ephemeral", None)] * 3
    assert turn_env.created == 0
    assert _pointer() is None


def test_pipe_each_shared_thread_uses_the_current_thread_once(turn_env: _TurnClient) -> None:
    result = CliRunner().invoke(app, ["pipe", "--each", "--shared-thread"], input="a\nb\nc\n")

    assert result.exit_code == 0, result.output
    assert [r.thread_id for r in turn_env.requests] == ["made-1"] * 3
    assert turn_env.created == 1


@pytest.mark.parametrize("flags", [["--thread", "current"], ["--thread", "thread-9"]])
def test_pipe_each_current_or_id_implies_a_shared_thread(flags: list[str], turn_env: _TurnClient) -> None:
    result = CliRunner().invoke(app, ["pipe", "--each", *flags], input="a\nb\n")

    assert result.exit_code == 0, result.output
    assert len({r.thread_id for r in turn_env.requests}) == 1
    assert all(r.thread is None for r in turn_env.requests)


def test_pipe_each_thread_new_makes_one_new_thread_per_line_and_no_pointer(turn_env: _TurnClient) -> None:
    result = CliRunner().invoke(app, ["pipe", "--each", "--thread", "new"], input="a\nb\n")

    assert result.exit_code == 0, result.output
    assert [(r.thread, r.thread_id) for r in turn_env.requests] == [("new", None)] * 2
    assert _pointer() is None


def test_pipe_thread_new_makes_the_new_thread_current(turn_env: _TurnClient) -> None:
    result = CliRunner().invoke(app, ["pipe", "--thread", "new"], input="a\n")

    assert result.exit_code == 0, result.output
    assert _pointer() == "new-1"


def test_pipe_each_without_jobs_uses_four_for_a_model_with_no_discoverable_bound(turn_env: _TurnClient) -> None:
    result = CliRunner().invoke(app, ["pipe", "--each"], input="a\n")

    assert result.exit_code == 0, result.output
    assert turn_env.concurrency == 4


def test_pipe_each_bare_jobs_still_needs_a_discoverable_bound(turn_env: _TurnClient) -> None:
    result = CliRunner().invoke(app, ["pipe", "--each", "-j"], input="a\n")

    assert result.exit_code == cli.EXIT_CONFIG, result.output
    assert "explicit `-j N`" in result.stderr
    assert turn_env.requests == []


def test_format_text_prints_the_final_answer_only(turn_env: _TurnClient) -> None:
    result = CliRunner().invoke(app, ["send", "x", "--format", "text"])

    assert result.exit_code == 0, result.output
    assert result.stdout == "answer x\n"


def test_format_text_each_keeps_input_order_when_turns_finish_out_of_order(turn_env: _TurnClient) -> None:
    turn_env.delays = {"a": 0.15, "b": 0.05, "c": 0.0}

    result = CliRunner().invoke(app, ["pipe", "--each", "--format", "text", "-j", "3"], input="a\nb\nc\n")

    assert result.exit_code == 0, result.output
    assert result.stdout == "answer a\nanswer b\nanswer c\n"


def test_format_text_each_prints_nothing_for_a_failed_input(turn_env: _TurnClient) -> None:
    turn_env.fail = ("b",)

    result = CliRunner().invoke(app, ["pipe", "--each", "--format", "text"], input="a\nb\nc\n")

    assert result.exit_code == cli.EXIT_FINDING
    assert result.stdout == "answer a\nanswer c\n"
    assert result.stderr == "input 2: failed b\n"


def test_format_jsonl_failure_keeps_its_index_and_errors_stay_on_stderr(turn_env: _TurnClient) -> None:
    turn_env.fail = ("pre\n\nb",)

    result = CliRunner().invoke(app, ["pipe", "--each", "--format", "jsonl", "pre"], input="a\nb\nc\n")

    assert result.exit_code == cli.EXIT_FINDING
    records = [json.loads(line) for line in result.stdout.splitlines()]
    assert [(r["index"], r["input"], r["ok"]) for r in records] == [(0, "a", True), (1, "b", False), (2, "c", True)]
    assert records[0]["result"] == "answer pre\n\na"
    assert records[1]["error"] == "failed pre\n\nb"
    assert "result" not in records[1]
    assert result.stderr == "input 2: failed pre\n\nb\n"


def test_format_jsonl_one_turn_uses_index_zero_and_the_input_without_the_preamble(turn_env: _TurnClient) -> None:
    result = CliRunner().invoke(app, ["pipe", "--format", "jsonl", "pre"], input="body\n")

    assert result.exit_code == 0, result.output
    record = json.loads(result.stdout)
    assert (record["index"], record["input"], record["ok"]) == (0, "body\n", True)
    assert record["thread_id"] == "made-1"


def test_format_jsonl_one_turn_failure_prints_a_record_and_the_message_on_stderr(turn_env: _TurnClient) -> None:
    turn_env.fail = ("x",)

    result = CliRunner().invoke(app, ["send", "x", "--format", "jsonl"])

    assert result.exit_code == cli.EXIT_FINDING
    assert json.loads(result.stdout)["ok"] is False
    assert "failed x" in result.stderr


def test_format_json_each_is_one_array_with_null_for_a_failed_input(turn_env: _TurnClient) -> None:
    turn_env.fail = ("b",)

    result = CliRunner().invoke(app, ["pipe", "--each", "--format", "json"], input="a\nb\nc\n")

    assert result.exit_code == cli.EXIT_FINDING
    assert json.loads(result.stdout) == ["answer a", None, "answer c"]


def test_format_json_each_with_no_input_is_an_empty_array(turn_env: _TurnClient) -> None:
    result = CliRunner().invoke(app, ["pipe", "--each", "--format", "json"], input="")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == []


def test_json_with_format_json_is_allowed(turn_env: _TurnClient) -> None:
    result = CliRunner().invoke(app, ["send", "x", "--json", "--format", "json"])

    assert result.exit_code == 0, result.output
    assert result.stdout == '"answer x"\n'


def test_json_alone_keeps_the_old_output_for_one_turn_and_for_each(turn_env: _TurnClient) -> None:
    turn_env.fail = ("b",)

    one = CliRunner().invoke(app, ["send", "x", "--json"])
    each = CliRunner().invoke(app, ["pipe", "--each", "--json"], input="a\nb\nc\n")

    assert one.stdout == '"answer x"\n'
    assert each.stdout == '"answer a"\n"answer c"\n'
    assert each.stderr == "input 2: failed b\n"


def test_live_output_keeps_the_stream_and_the_index_markers(turn_env: _TurnClient) -> None:
    one = CliRunner().invoke(app, ["send", "x"])
    each = CliRunner().invoke(app, ["pipe", "--each"], input="a\nb\n")

    assert one.stdout == "hello\n"
    assert each.stdout == "[1]\nanswer a\n[2]\nanswer b\n"


def test_a_typed_output_prints_as_compact_json_in_text_format() -> None:
    from agentman import turn_output

    record = {"index": 0, "input": "x", "ok": True, "result": {"a": 1, "b": [1, 2]}}

    assert turn_output.render("text", [record], each=False) == '{"a":1,"b":[1,2]}\n'


def test_a_validation_failure_is_a_failed_input_in_jsonl(
    turn_env: _TurnClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, setup = _fanout_test_setup(typed=True, model="local:model")

    def reject(reference: object, payload: str, *, workspace: Path) -> str:
        raise OutputValidationError("missing value")

    monkeypatch.setattr(cli, "_prepare_turn", lambda _: setup)
    monkeypatch.setattr(cli, "validate_output", reject)

    result = CliRunner().invoke(app, ["send", "x", "--format", "jsonl"])

    assert result.exit_code == cli.EXIT_FINDING
    record = json.loads(result.stdout)
    assert (record["ok"], record["error"]) == (False, "output failed validation: missing value")
    assert "output failed validation" in result.stderr


def test_ls_all_lists_ephemeral_threads_and_plain_ls_hides_them(turn_env: _TurnClient) -> None:
    CliRunner().invoke(app, ["ls"])
    CliRunner().invoke(app, ["ls", "--all"])

    assert turn_env.listed == [False, True]


def test_the_fallback_warning_is_one_stderr_line_and_keeps_the_exit_code(capsys) -> None:
    import warnings

    async def run() -> None:
        warnings.warn("the thread stays listed", ThreadChoiceFallbackWarning, stacklevel=1)

    cli._call(run)

    assert capsys.readouterr().err == "warning: the thread stays listed\n"


# -- show by id ------------------------------------------------------------------

_SHOW_ID = "0123456789abcdef0123456789abcdef"
_SHOW_MESSAGES = [{"kind": "request", "parts": [{"part_kind": "user-prompt", "content": "hello"}]}]


class _ShowClient:
    """A client with one thread. `get_thread` answers 404 for any other id."""

    def __init__(self, *, workspace: str = "/repo", ephemeral: bool = False) -> None:
        self.workspace = workspace
        self.ephemeral = ephemeral
        self.resolved: list[str] = []

    async def __aenter__(self) -> _ShowClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def get_thread(self, thread_id: str) -> SimpleNamespace:
        if thread_id != _SHOW_ID:
            raise DaemonError(f"daemon returned 404: no thread {thread_id!r}", status_code=404)
        thread = SimpleNamespace(id=_SHOW_ID, workspace=self.workspace, ephemeral=self.ephemeral)
        return SimpleNamespace(thread=thread, messages=_SHOW_MESSAGES)

    async def resolve_thread(self, *, workspace: str, name: str) -> SimpleNamespace:
        self.resolved.append(name)
        if name != "work":
            raise DaemonError(f"daemon returned 404: no thread named {name!r} in {workspace}", status_code=404)
        return SimpleNamespace(id=_SHOW_ID)


@pytest.fixture
def show_env(monkeypatch: pytest.MonkeyPatch):
    def install(client: _ShowClient) -> _ShowClient:
        context, _ = _fanout_test_setup()
        monkeypatch.setattr(cli, "_context", lambda **_: context)
        monkeypatch.setattr(cli, "_client", lambda _: client)
        monkeypatch.setattr(cli, "render_thread", lambda messages: f"rendered {len(messages)}\n")
        return client

    return install


@pytest.mark.parametrize("ephemeral", [False, True])
def test_show_renders_a_thread_by_full_id(show_env, ephemeral: bool) -> None:
    client = show_env(_ShowClient(ephemeral=ephemeral))

    result = CliRunner().invoke(app, ["show", _SHOW_ID])

    assert result.exit_code == 0, result.output
    assert result.stdout == "rendered 1\n"
    assert client.resolved == []


def test_show_by_name_still_resolves_the_name(show_env) -> None:
    client = show_env(_ShowClient())

    result = CliRunner().invoke(app, ["show", "work"])

    assert result.exit_code == 0, result.output
    assert result.stdout == "rendered 1\n"
    assert client.resolved == ["work"]


def test_show_unknown_id_falls_back_to_the_name_error(show_env) -> None:
    unknown = "f" * 32
    client = show_env(_ShowClient())

    result = CliRunner().invoke(app, ["show", unknown])

    assert result.exit_code == cli.EXIT_CONFIG, result.output
    assert f"no thread named {unknown!r}" in result.stderr
    assert client.resolved == [unknown]


def test_show_does_not_accept_a_short_id(show_env) -> None:
    client = show_env(_ShowClient())

    result = CliRunner().invoke(app, ["show", _SHOW_ID[:8]])

    assert result.exit_code == cli.EXIT_CONFIG, result.output
    assert client.resolved == [_SHOW_ID[:8]]


def test_show_refuses_an_id_of_another_workspace_without_the_path(show_env) -> None:
    show_env(_ShowClient(workspace="/private/other/path"))

    result = CliRunner().invoke(app, ["show", _SHOW_ID])

    assert result.exit_code == cli.EXIT_CONFIG, result.output
    assert f"cannot show {_SHOW_ID}: belongs to a different workspace" in result.stderr
    assert "/private/other/path" not in result.output
    assert result.stdout == ""


# -- harness options -----------------------------------------------------------


@pytest.fixture
def harness_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Patch the CLI to use `_TurnClient` with the model `harness:claude`."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    client = _TurnClient()
    context, setup = _fanout_test_setup(model="harness:claude")
    monkeypatch.setattr(cli, "_context", lambda **_: context)
    monkeypatch.setattr(cli, "_prepare_turn", lambda _: setup)
    monkeypatch.setattr(cli, "_client", lambda _: client)
    return client


@pytest.mark.parametrize("command", [["send", "x"], ["pipe"], ["pipe", "--each"]])
def test_no_harness_option_sends_no_harness_field(command: list[str], harness_env: _TurnClient) -> None:
    result = CliRunner().invoke(app, command, input="a\n")

    assert result.exit_code == 0, result.output
    assert harness_env.requests
    assert all(request.harness is None for request in harness_env.requests)


def test_send_maps_each_harness_option_to_its_field(
    harness_env: _TurnClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    args = ["--harness-mode", "write", "--harness-timeout", "120", "--harness-cwd", "sub/dir"]
    args += ["--harness-tool", "Read", "--harness-tool", "Grep"]
    result = CliRunner().invoke(app, ["send", "x", *args])

    assert result.exit_code == 0, result.output
    (request,) = harness_env.requests
    assert request.harness is not None
    assert request.harness.mode == "write"
    assert request.harness.timeout_seconds == 120
    assert request.harness.cwd == str(tmp_path / "sub" / "dir")
    assert request.harness.allowed_tools == ["Read", "Grep"]
    assert request.harness.extra_args == []


def test_harness_confine_flag_sets_confine(harness_env: _TurnClient) -> None:
    result = CliRunner().invoke(app, ["send", "x", "--harness-confine"])

    assert result.exit_code == 0, result.output
    (request,) = harness_env.requests
    assert request.harness is not None and request.harness.confine is True


@pytest.mark.parametrize(
    ("args", "field", "value"),
    [
        (["--harness-mode", "read-only"], "mode", "read-only"),
        (["--harness-timeout", "30"], "timeout_seconds", 30),
        (["--harness-tool", "Read"], "allowed_tools", ["Read"]),
    ],
)
def test_one_harness_option_leaves_the_other_fields_at_their_defaults(
    args: list[str], field: str, value: object, harness_env: _TurnClient
) -> None:
    result = CliRunner().invoke(app, ["send", "x", *args])

    assert result.exit_code == 0, result.output
    options = harness_env.requests[0].harness
    assert options is not None
    assert getattr(options, field) == value
    defaults = {"mode": "read-only", "timeout_seconds": 900, "allowed_tools": None, "cwd": None}
    assert {k: getattr(options, k) for k in defaults if k != field} == {k: v for k, v in defaults.items() if k != field}


def test_harness_cwd_keeps_an_absolute_path(harness_env: _TurnClient, tmp_path: Path) -> None:
    result = CliRunner().invoke(app, ["send", "x", "--harness-cwd", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert harness_env.requests[0].harness.cwd == str(tmp_path)


def test_pipe_sends_the_harness_options(harness_env: _TurnClient) -> None:
    result = CliRunner().invoke(app, ["pipe", "--harness-mode", "write", "--harness-tool", "Read"], input="a\n")

    assert result.exit_code == 0, result.output
    (request,) = harness_env.requests
    assert (request.harness.mode, request.harness.allowed_tools) == ("write", ["Read"])


def test_pipe_each_sends_the_same_harness_options_on_every_request(harness_env: _TurnClient) -> None:
    args = ["pipe", "--each", "--harness-timeout", "60", "--harness-tool", "Read"]
    result = CliRunner().invoke(app, args, input="a\nb\nc\n")

    assert result.exit_code == 0, result.output
    assert len(harness_env.requests) == 3
    assert {request.harness.model_dump_json() for request in harness_env.requests} == {
        harness_env.requests[0].harness.model_dump_json()
    }
    assert all(r.harness.timeout_seconds == 60 and r.harness.allowed_tools == ["Read"] for r in harness_env.requests)


@pytest.mark.parametrize(
    "args",
    [
        ["send", "x", "--harness-mode", "write"],
        ["send", "x", "--harness-timeout", "5"],
        ["send", "x", "--harness-cwd", "."],
        ["send", "x", "--harness-tool", "Read"],
        ["pipe", "--harness-mode", "write"],
        ["pipe", "--each", "--harness-tool", "Read"],
    ],
)
def test_a_harness_option_with_another_model_is_a_usage_error(args: list[str], turn_env: _TurnClient) -> None:
    result = CliRunner().invoke(app, args, input="a\n")

    assert result.exit_code == cli.EXIT_USAGE, result.output
    assert "harness:" in result.stderr
    assert turn_env.requests == []


@pytest.mark.parametrize(
    "args",
    [
        ["send", "x", "--harness-mode", "full"],
        ["send", "x", "--harness-timeout", "0"],
        ["send", "x", "--harness-timeout", "soon"],
    ],
)
def test_a_bad_harness_value_is_a_usage_error(args: list[str], harness_env: _TurnClient) -> None:
    result = CliRunner().invoke(app, args)

    assert result.exit_code == cli.EXIT_USAGE, result.output
    assert harness_env.requests == []


@pytest.mark.parametrize("model", ["harness:claude", "harness:codex:gpt-5", "harness:claude:opus"])
def test_a_harness_model_string_needs_no_other_option(
    model: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    client = _TurnClient()
    context, setup = _fanout_test_setup(model=model)
    monkeypatch.setattr(cli, "_context", lambda **_: context)
    monkeypatch.setattr(cli, "_prepare_turn", lambda _: setup)
    monkeypatch.setattr(cli, "_client", lambda _: client)

    result = CliRunner().invoke(app, ["send", "x", "--model", model])

    assert result.exit_code == 0, result.output
    assert [(r.model, r.harness) for r in client.requests] == [(model, None)]


def test_the_model_config_key_accepts_a_harness_string(tmp_path: Path) -> None:
    from agentman.config import load_config

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / CONFIG_FILENAME).write_text("model: harness:claude:opus\n", encoding="utf-8")

    config = load_config(cli={}, repo_dir=repo, global_dir=tmp_path / "global")

    assert config.model.value == "harness:claude:opus"


def test_a_daemon_without_the_capability_is_a_configuration_failure(
    harness_env: _TurnClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def capabilities() -> list[str]:
        return ["client-run-id"]

    async def drain(request, on_delta, ids):
        # Run the real client check. It refuses before any network call.
        async for _ in harness_env._raw_stream(request):
            pass

    monkeypatch.setattr(harness_env, "capabilities", capabilities)
    monkeypatch.setattr(harness_env, "_drain", drain)
    result = CliRunner().invoke(app, ["send", "x", "--harness-mode", "write"])

    assert result.exit_code == cli.EXIT_CONFIG, result.output
    assert "harness-backends" in result.stderr


def test_a_daemon_422_for_a_harness_request_stays_exit_two(
    harness_env: _TurnClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refuse(request, on_delta, ids):
        raise DaemonError("daemon returned 422: write needs harness_allow_write", status_code=422)

    monkeypatch.setattr(harness_env, "_drain", refuse)
    result = CliRunner().invoke(app, ["send", "x", "--harness-mode", "write"])

    assert result.exit_code == cli.EXIT_CONFIG, result.output
    assert "harness_allow_write" in result.stderr
