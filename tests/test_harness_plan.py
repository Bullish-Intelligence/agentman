"""The pre-workflow checks of a harness request, the health listing, and the daemon routes."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from support.fake_hosts import install

import agentman.daemon as daemon
from agentman.config import Config, Value
from agentman.daemon import AgentmanApp, _HttpError
from agentman.harness import HarnessHosts, HarnessRefused, plan_harness
from agentman.harness.runner import recorded_argv
from agentman.protocol import HarnessOptions, TurnRequest


def _config(*, write: bool = False, bins: dict[str, str] | None = None) -> Config:
    bins = bins or {}
    return Config(
        agent=Value(None, "default"),
        model=Value(None, "default"),
        database_url=Value("postgresql://unused", "test"),
        socket=Value("/tmp/agentman-test.sock", "test"),
        router_url=Value(None, "default"),
        harness_allow_write=Value("true" if write else "false", "test"),
        harness_bin_claude=Value(bins.get("claude"), "test"),
        harness_bin_codex=Value(bins.get("codex"), "test"),
        harness_bin_pi=Value(bins.get("pi"), "test"),
    )


@pytest.fixture
def bins(tmp_path: Path) -> dict[str, str]:
    return install(tmp_path / "bin")


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "work"
    (path / "sub").mkdir(parents=True)
    return path


def _request(workspace: Path, model: str = "harness:claude", **options: Any) -> TurnRequest:
    return TurnRequest(
        workspace=str(workspace),
        thread="new",
        model=model,
        prompt="hi",
        harness=HarnessOptions(**options) if options else None,
    )


async def _plan(request: TurnRequest, bins: dict[str, str], *, write: bool = False):
    return await plan_harness(
        request, config=_config(write=write, bins=bins), hosts=HarnessHosts(bins, environ={"PATH": ""})
    )


async def test_a_plain_harness_model_resolves_to_a_read_only_plan(workspace: Path, bins: dict[str, str]) -> None:
    plan = await _plan(_request(workspace, "harness:claude:opus"), bins)
    assert plan is not None
    assert (plan.host, plan.host_model, plan.mode, plan.timeout_seconds) == ("claude", "opus", "read-only", 900)
    assert plan.cwd == str(workspace.resolve())
    assert plan.bin == bins["claude"]
    assert plan.host_version == "2.1.291"


async def test_a_model_that_is_not_a_harness_model_has_no_plan(workspace: Path, bins: dict[str, str]) -> None:
    assert await _plan(_request(workspace, "inferference:x"), bins) is None


async def test_the_host_model_keeps_its_own_colons(workspace: Path, bins: dict[str, str]) -> None:
    plan = await _plan(_request(workspace, "harness:pi:openai:gpt-x"), bins)
    assert plan is not None and (plan.host, plan.host_model) == ("pi", "openai:gpt-x")


async def test_pi_without_a_model_defaults_to_deepseek_flash(workspace: Path, bins: dict[str, str]) -> None:
    plan = await _plan(_request(workspace, "harness:pi"), bins)
    assert plan is not None and plan.host_model == "deepseek/deepseek-flash"
    argv = recorded_argv(plan, run_id="run-1", schema=None)
    assert argv[argv.index("--model") + 1] == "deepseek/deepseek-flash"


async def test_a_pi_model_overrides_the_default(workspace: Path, bins: dict[str, str]) -> None:
    plan = await _plan(_request(workspace, "harness:pi:openai/gpt-x"), bins)
    assert plan is not None and plan.host_model == "openai/gpt-x"
    argv = recorded_argv(plan, run_id="run-1", schema=None)
    assert argv.count("--model") == 1 and argv[argv.index("--model") + 1] == "openai/gpt-x"


async def test_claude_and_codex_keep_the_host_default_model(workspace: Path, bins: dict[str, str]) -> None:
    for host, flag in (("claude", "--model"), ("codex", "-m")):
        plan = await _plan(_request(workspace, f"harness:{host}"), bins)
        assert plan is not None and plan.host_model is None
        assert flag not in recorded_argv(plan, run_id="run-1", schema=None)


async def test_the_timeout_is_capped_at_3600(workspace: Path, bins: dict[str, str]) -> None:
    plan = await _plan(_request(workspace, timeout_seconds=99999), bins)
    assert plan is not None and plan.timeout_seconds == 3600


@pytest.mark.parametrize(("cwd", "inside"), [("sub", True), ("{ws}/sub", True), ("sub/..", False), (".", False)])
async def test_cwd_inside_the_workspace_is_accepted(
    cwd: str, inside: bool, workspace: Path, bins: dict[str, str]
) -> None:
    plan = await _plan(_request(workspace, "harness:codex", cwd=cwd.format(ws=workspace)), bins)
    assert plan is not None
    assert plan.cwd == str((workspace / "sub" if inside else workspace).resolve())


async def test_a_symlink_that_leaves_the_workspace_is_refused(
    workspace: Path, bins: dict[str, str], tmp_path: Path
) -> None:
    (tmp_path / "outside").mkdir()
    (workspace / "link").symlink_to(tmp_path / "outside")
    with pytest.raises(HarnessRefused, match="outside the request workspace"):
        await _plan(_request(workspace, cwd="link"), bins)


@pytest.mark.parametrize(
    ("make", "message"),
    [
        (lambda w: _request(w, "harness:nope"), "unknown harness host"),
        (lambda w: _request(w, "harness:claude:"), "not valid"),
        (lambda w: _request(w, "harness:claude:--evil"), "not valid"),
        (lambda w: _request(w, "inferference:x", mode="read-only"), "need a `harness:<host>` model"),
        (lambda w: _request(w, cwd="/etc"), "outside the request workspace"),
        (lambda w: _request(w, cwd="../elsewhere"), "outside the request workspace"),
        (lambda w: _request(w, cwd="missing"), "not a folder"),
        (lambda w: _request(w, mode="write"), "harness_allow_write"),
        (lambda w: _request(w, "harness:codex", allowed_tools=["read"]), "no tool list flag"),
        (lambda w: _request(w, "harness:pi", allowed_tools=["read", "bash"]), "allows only read, grep, find, ls"),
        (lambda w: _request(w, allowed_tools=[]), "is empty"),
        (lambda w: _request(w, allowed_tools=["a,b"]), "not valid"),
        (lambda w: _request(w, extra_args=["--output-format=text"]), "repeats the flag '--output-format'"),
        (lambda w: _request(w, extra_args=["-p"]), "repeats the flag '-p'"),
        (lambda w: _request(w, extra_args=["--permission-mode", "plan"]), "repeats the flag '--permission-mode'"),
        (lambda w: _request(w, "harness:codex", extra_args=["-s", "danger-full-access"]), "repeats the flag '-s'"),
        (lambda w: _request(w, "harness:codex", extra_args=["--cd=/"]), "repeats the flag '--cd'"),
        (lambda w: _request(w, "harness:pi", extra_args=["--tools", "bash"]), "repeats the flag '--tools'"),
        (lambda w: _request(w, extra_args=["a\0b"]), "NUL"),
    ],
)
async def test_a_refused_request_raises(make: Any, message: str, workspace: Path, bins: dict[str, str]) -> None:
    with pytest.raises(HarnessRefused, match=message):
        await _plan(make(workspace), bins)


async def test_max_transport_retries_is_refused(workspace: Path, bins: dict[str, str]) -> None:
    request = _request(workspace).model_copy(update={"max_transport_retries": 1})
    with pytest.raises(HarnessRefused, match="max_transport_retries"):
        await _plan(request, bins)


async def test_write_mode_needs_the_config_key(workspace: Path, bins: dict[str, str]) -> None:
    plan = await _plan(_request(workspace, mode="write"), bins, write=True)
    assert plan is not None and plan.mode == "write"


async def test_pi_read_only_accepts_the_read_only_tools_and_write_accepts_any(
    workspace: Path, bins: dict[str, str]
) -> None:
    plan = await _plan(_request(workspace, "harness:pi", allowed_tools=["read", "ls"]), bins)
    assert plan is not None and plan.allowed_tools == ["read", "ls"]
    plan = await _plan(_request(workspace, "harness:pi", mode="write", allowed_tools=["bash"]), bins, write=True)
    assert plan is not None and plan.allowed_tools == ["bash"]


async def test_an_extra_arg_that_is_not_a_repeated_flag_passes(workspace: Path, bins: dict[str, str]) -> None:
    words = ["--verbose", "--allowed-dirs=/x", "value", "-c", "a=b"]
    plan = await _plan(_request(workspace, "harness:codex", extra_args=words), bins)
    assert plan is not None and plan.extra_args == words


async def test_an_unavailable_host_is_refused_with_the_config_key(workspace: Path, tmp_path: Path) -> None:
    hosts = HarnessHosts({"claude": str(tmp_path / "missing")}, environ={"PATH": ""})
    with pytest.raises(HarnessRefused, match=r"not available.*harness_bin\.claude"):
        await plan_harness(_request(workspace), config=_config(), hosts=hosts)


async def test_a_host_found_on_path_is_available(workspace: Path, bins: dict[str, str], tmp_path: Path) -> None:
    hosts = HarnessHosts({}, environ={"PATH": str(tmp_path / "bin")})
    plan = await plan_harness(_request(workspace, "harness:pi"), config=_config(), hosts=hosts)
    assert plan is not None and plan.bin == bins["pi"]


# -- health and daemon routes ---------------------------------------------------


def _app(bins: dict[str, str] | None = None, *, write: bool = False) -> AgentmanApp:
    app = AgentmanApp(_config(write=write, bins=bins))
    app.hosts = HarnessHosts(bins or {}, environ={"PATH": ""})
    return app


async def _health(app: AgentmanApp) -> dict[str, Any]:
    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await app._route("GET", "/v1/health", {}, b"", None, send)
    return json.loads(sent[-1]["body"])


async def test_health_lists_the_hosts_it_found(bins: dict[str, str], tmp_path: Path) -> None:
    only_pi = {"pi": bins["pi"], "claude": str(tmp_path / "missing")}
    payload = await _health(_app(only_pi))
    rows = {row["name"]: row for row in payload["harness_backends"]}
    assert rows["pi"] == {"name": "pi", "version": "1.0.4", "available": True}
    assert rows["claude"] == {"name": "claude", "version": None, "available": False}
    assert rows["codex"]["available"] is False
    assert "harness-backends" in payload["capabilities"]


async def test_health_omits_the_capability_when_no_host_is_found() -> None:
    payload = await _health(_app())
    assert "harness-backends" not in payload["capabilities"]
    assert [row["available"] for row in payload["harness_backends"]] == [False, False, False]


class _NoWrites:
    """A store that fails the test when the daemon writes a thread or a run."""

    async def get_thread(self, thread_id: str) -> None:
        raise AssertionError("no thread lookup")

    async def create_thread(self, **_: Any) -> None:
        raise AssertionError("a refused request must create no thread")

    async def create_run(self, **_: Any) -> None:
        raise AssertionError("a refused request must create no run")

    async def get_run(self, run_id: str) -> None:
        return None


@pytest.mark.parametrize(
    ("model", "options", "message"),
    [
        ("harness:nope", {}, "unknown harness host"),
        ("harness:claude", {"mode": "write"}, "harness_allow_write"),
        ("harness:codex", {"allowed_tools": ["read"]}, "no tool list flag"),
        ("harness:claude", {"cwd": "/"}, "outside the request workspace"),
        ("inferference:x", {"mode": "read-only"}, "need a `harness:<host>` model"),
    ],
)
def test_a_refused_harness_turn_answers_422_before_any_thread_or_run(
    monkeypatch: pytest.MonkeyPatch,
    bins: dict[str, str],
    workspace: Path,
    model: str,
    options: dict[str, Any],
    message: str,
) -> None:
    app = _app(bins)
    app.store = _NoWrites()  # ty: ignore[invalid-assignment]

    class _DBOS:
        @staticmethod
        async def start_workflow_async(*_: Any) -> Any:
            raise AssertionError("a refused request must not start a workflow")

    monkeypatch.setattr(daemon, "DBOS", _DBOS)
    request = _request(workspace, model, **options)

    async def exercise() -> None:
        async def send(_: Any) -> None:
            raise AssertionError("a refused request must not start a response")

        async def receive() -> dict[str, Any]:
            await asyncio.Future()
            return {}

        with pytest.raises(_HttpError, match=message) as error:
            await app._handle_turn(request.model_dump_json().encode(), receive, send)
        assert error.value.status == 422

    asyncio.run(exercise())


def test_max_transport_retries_on_a_harness_turn_answers_422(
    monkeypatch: pytest.MonkeyPatch, bins: dict[str, str], workspace: Path
) -> None:
    app = _app(bins)
    app.store = _NoWrites()  # ty: ignore[invalid-assignment]
    request = _request(workspace).model_copy(update={"max_transport_retries": 0})

    async def exercise() -> None:
        with pytest.raises(_HttpError, match="max_transport_retries") as error:
            await app._handle_turn(request.model_dump_json().encode(), None, None)
        assert error.value.status == 422

    asyncio.run(exercise())


def test_too_many_extra_args_answers_422_from_the_request_model(bins: dict[str, str], workspace: Path) -> None:
    app = _app(bins)
    body = {
        "workspace": str(workspace),
        "thread": "new",
        "model": "harness:claude",
        "prompt": "x",
        "harness": {"extra_args": ["a"] * 17},
    }
    sent: list[dict[str, Any]] = []

    async def exercise() -> None:
        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": json.dumps(body).encode(), "more_body": False}

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        await app._http({"method": "POST", "path": "/v1/turns", "query_string": b""}, receive, send)

    asyncio.run(exercise())
    assert sent[0]["status"] == 422


def test_an_accepted_harness_turn_hands_the_plan_to_the_workflow(
    monkeypatch: pytest.MonkeyPatch, bins: dict[str, str], workspace: Path
) -> None:
    app = _app(bins)
    started: list[Any] = []

    class _Store(_NoWrites):
        async def create_thread(self, **fields: Any) -> Any:
            return SimpleNamespace(id="thread-1", **fields)

    class _Handle:
        async def get_result(self) -> Any:
            return SimpleNamespace(
                run_id="run-1",
                thread_id="thread-1",
                output="ok",
                output_type=None,
                messages=[],
                usage=None,
                run_metadata={},
            )

    class _DBOS:
        @staticmethod
        async def get_workflow_status_async(run_id: str) -> None:
            return None

        @staticmethod
        async def start_workflow_async(_: object, turn: Any) -> _Handle:
            started.append(turn)
            return _Handle()

    monkeypatch.setattr(daemon, "DBOS", _DBOS)
    app.store = _Store()  # ty: ignore[invalid-assignment]
    request = _request(workspace, "harness:pi:m1", extra_args=["--x"]).model_copy(update={"run_id": "run-1"})

    async def exercise() -> None:
        async def send(_: Any) -> None:
            return None

        async def receive() -> dict[str, Any]:
            await asyncio.Future()
            return {}

        await app._handle_turn(request.model_dump_json().encode(), receive, send)

    asyncio.run(exercise())
    turn = started[0]
    assert turn.model == "harness:pi:m1"
    assert turn.harness["host"] == "pi" and turn.harness["host_model"] == "m1"
    assert turn.harness["extra_args"] == ["--x"] and turn.harness["bin"] == bins["pi"]
    assert turn.max_transport_retries is None
