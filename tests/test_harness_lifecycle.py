"""The harness lifecycle: timeout, cancel, disconnect, the effect, recovery, and the Atuin link.

Every test uses the fake host. No test calls a real host or a real Atuin.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import stat
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from dbos import DBOS, DBOSConfig
from pydantic_ai_harness.step_persistence import InMemoryStepStore, ToolEffectRecord
from pydantic_ai_harness.step_persistence.recovery import RecoveryInspection
from support.fake_hosts import install, read_capture
from support.fake_store import FakeProductStore
from test_harness_plan import _config

import agentman.harness.runner as harness_runner
import agentman.runtime as runtime
from agentman import processes
from agentman.daemon import AgentmanApp, make_event_handler
from agentman.harness import HarnessHosts, HarnessPlan
from agentman.harness.atuin import find_atuin_thread_id
from agentman.harness.runner import session_id_for
from agentman.processes import group_alive
from agentman.protocol import HarnessOptions, TurnRequest
from agentman.recovery import ResumeRefused, authorize_resume
from agentman.runtime import HARNESS_EFFECT, Turn, run_turn

SECRET = "sk-router-123456"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(harness_runner, "STOP_GRACE_SECONDS", 0.3)
    monkeypatch.setattr(runtime, "_runtime", None)
    # The test PATH holds the few programs that the fake scripts use. The real Atuin stays out.
    path = tmp_path / "path"
    path.mkdir()
    for name in ("sleep", "touch"):
        (path / name).symlink_to(shutil.which(name) or name)
    monkeypatch.setenv("PATH", str(path))


async def _wait_for(predicate: Callable[[], bool], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "the condition did not hold in time"
        await asyncio.sleep(0.02)


def _no_running_member(pgid: int) -> bool:
    return processes._has_running_member(pgid) is not True and not group_alive(pgid)


def _turn(tmp_path: Path, behavior: dict[str, Any], *, timeout: int = 30, host: str = "claude") -> Turn:
    bins = install(tmp_path / "bin", behavior)
    plan = HarnessPlan(host=host, bin=bins[host], cwd=str(tmp_path), timeout_seconds=timeout)  # ty: ignore[invalid-argument-type]
    return Turn(
        workspace=str(tmp_path),
        thread_id="thread-1",
        agent_spec={},
        agent_name="agent",
        model=f"harness:{host}",
        prompt="hello",
        harness=plan.model_dump(mode="json"),
    )


# -- timeout (criterion 12) --------------------------------------------------------


async def test_a_timeout_kills_the_whole_group_and_keeps_the_partial_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", SECRET)
    runtime.configure_runtime(
        step_store=InMemoryStepStore(), product_store=FakeProductStore(), router_key_env="OPENAI_API_KEY"
    )
    capture = tmp_path / "capture.json"
    behavior = {
        "sleep": 60,
        "ignore_sigterm": True,
        "child": True,
        "capture": str(capture),
        # More than the limit of the error text, with a key value and a marker at the end.
        "early": "x" * 6000 + f" {SECRET} partial-marker",
    }
    product, steps = FakeProductStore(), InMemoryStepStore()
    with pytest.raises(runtime.HarnessFailed):
        await run_turn(_turn(tmp_path, behavior, timeout=1), step_store=steps, product_store=product, run_id="run-1")

    record = read_capture(capture)
    assert _no_running_member(record["pid"])
    assert processes._has_running_member(record["pid"]) is not True
    run = product.runs["run-1"]
    assert run.status == "failed"
    assert run.error is not None and run.error["reason"] == "deadline_exceeded"
    message = run.error["message"]
    assert message.endswith("partial-marker") and len(message) <= 4000
    assert SECRET not in message and "[redacted]" in message
    assert run.run_metadata["harness"]["timed_out"] is True
    effect = await steps.get_tool_effect(run_id="run-1", tool_call_id=HARNESS_EFFECT)
    assert effect is not None and effect.status == "failed"


# -- the effect (D16) ---------------------------------------------------------------


async def test_the_effect_is_started_before_the_host_and_completed_after_it(tmp_path: Path) -> None:
    capture = tmp_path / "capture.json"
    product, steps = FakeProductStore(), InMemoryStepStore()
    task = asyncio.create_task(
        run_turn(
            _turn(tmp_path, {"capture": str(capture), "sleep": 1}), step_store=steps, product_store=product, run_id="r1"
        )
    )
    await _wait_for(capture.exists)
    effect = await steps.get_tool_effect(run_id="r1", tool_call_id=HARNESS_EFFECT)
    assert effect is not None and effect.status == "started" and effect.tool_name == "harness.exec"
    assert [item.status for item in await steps.list_unresolved_tool_effects(run_id="r1")] == ["started"]

    await task
    effect = await steps.get_tool_effect(run_id="r1", tool_call_id=HARNESS_EFFECT)
    assert effect is not None and effect.status == "completed" and effect.ended_at is not None
    assert json.loads(effect.effect_summary or "{}")["exit_code"] == 0
    assert await steps.list_unresolved_tool_effects(run_id="r1") == []


async def test_a_host_that_fails_ends_the_effect_failed(tmp_path: Path) -> None:
    steps = InMemoryStepStore()
    with pytest.raises(runtime.HarnessFailed):
        await run_turn(
            _turn(tmp_path, {"exit_code": 3}), step_store=steps, product_store=FakeProductStore(), run_id="r1"
        )
    effect = await steps.get_tool_effect(run_id="r1", tool_call_id=HARNESS_EFFECT)
    assert effect is not None and effect.status == "failed"
    assert await steps.list_unresolved_tool_effects(run_id="r1") == []


async def test_a_second_run_of_the_step_does_not_start_the_host_again(tmp_path: Path) -> None:
    """DBOS runs the step again after a restart. The effect from the first run says the host started."""
    log = tmp_path / "starts.log"
    steps = InMemoryStepStore()
    product = FakeProductStore()
    await steps.record_tool_effect(
        ToolEffectRecord(
            tool_call_id=HARNESS_EFFECT,
            tool_name=HARNESS_EFFECT,
            run_id="r1",
            status="started",
            effect_summary=json.dumps({"host": "claude", "cwd": str(tmp_path)}),
        )
    )
    with pytest.raises(runtime.HarnessFailed):
        await run_turn(_turn(tmp_path, {"log": str(log)}), step_store=steps, product_store=product, run_id="r1")

    assert not log.exists(), "no host process started"
    run = product.runs["r1"]
    assert run.status == "failed"
    assert run.error is not None and run.error["reason"] == "harness_interrupted"
    assert "did not start the host again" in run.error["message"]
    metadata = run.run_metadata["harness"]
    assert metadata["exit_code"] is None and metadata["backend"] == "claude"
    effect = await steps.get_tool_effect(run_id="r1", tool_call_id=HARNESS_EFFECT)
    assert effect is not None and effect.status == "started", "the effect stays unresolved"
    assert [item.tool_name for item in await steps.list_unresolved_tool_effects(run_id="r1")] == [HARNESS_EFFECT]


async def test_resume_refuses_a_run_with_an_unresolved_harness_effect(tmp_path: Path) -> None:
    effect = ToolEffectRecord(
        tool_call_id=HARNESS_EFFECT,
        tool_name=HARNESS_EFFECT,
        run_id="r1",
        status="started",
        effect_summary=json.dumps({"host": "claude", "cwd": str(tmp_path)}),
    )

    class _Store:
        async def get_run(self, run_id: str) -> Any:
            return SimpleNamespace(workspace=str(tmp_path), status="running")

    class _Journal:
        async def recovery(self, *, run_id: str) -> RecoveryInspection:
            return RecoveryInspection(
                latest=None, settled=None, unresolved=(effect,), completed_tools=(), failed_tools=()
            )

    with pytest.raises(ResumeRefused, match="harness.exec"):
        await authorize_resume(store=_Store(), journal=_Journal(), run_id="r1")


# -- cancel and disconnect (criterion 13) -------------------------------------------


@pytest.fixture
def daemon_stack(tmp_path: Path) -> Iterator[Callable[[dict[str, Any]], dict[str, Any]]]:
    """Build the daemon app on a real DBOS with a SQLite system database. One test uses one launch."""
    launched: list[bool] = []

    def build(behavior: dict[str, Any]) -> dict[str, Any]:
        bins = install(tmp_path / "bin", behavior)
        app = AgentmanApp(_config(bins=bins))
        app.hosts = HarnessHosts(bins, environ={"PATH": ""})
        app.tool_stop_grace = 0.3
        app.store = FakeProductStore()  # ty: ignore[invalid-assignment]
        app.step_store = InMemoryStepStore()  # ty: ignore[invalid-assignment]
        runtime.configure_runtime(
            step_store=app.step_store,
            product_store=app.store,
            event_stream_handler=make_event_handler(app.registry, app.tools),
            processes=app.tools,
        )
        DBOS(config=DBOSConfig(name="harness-lifecycle", system_database_url=f"sqlite:///{tmp_path}/dbos.sqlite"))
        DBOS.launch()
        launched.append(True)
        return {"app": app}

    yield build
    if launched:
        DBOS.destroy()
    runtime._runtime = None


async def _start_turn(app: AgentmanApp, tmp_path: Path, run_id: str) -> dict[str, Any]:
    workspace = tmp_path / "work"
    workspace.mkdir(exist_ok=True)
    request = TurnRequest(
        workspace=str(workspace),
        thread="new",
        model="harness:claude",
        prompt="hello",
        run_id=run_id,
        harness=HarnessOptions(timeout_seconds=60),
    )
    sent: list[dict[str, Any]] = []
    disconnect = asyncio.Event()

    async def receive() -> dict[str, Any]:
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    task = asyncio.create_task(app._handle_turn(request.model_dump_json().encode(), receive, send))
    return {"task": task, "sent": sent, "disconnect": disconnect, "workspace": str(workspace)}


def _frames(sent: list[dict[str, Any]]) -> list[dict[str, Any]]:
    bodies = [message["body"].decode() for message in sent if message.get("more_body")]
    return [json.loads(body.split("data: ", 1)[1]) for body in bodies if "data: " in body]


async def test_a_daemon_cancel_stops_the_host_group_and_ends_the_run_cancelled(
    daemon_stack: Callable[[dict[str, Any]], dict[str, Any]], tmp_path: Path
) -> None:
    capture = tmp_path / "capture.json"
    app = daemon_stack({"sleep": 60, "ignore_sigterm": True, "child": True, "capture": str(capture)})["app"]
    turn = await _start_turn(app, tmp_path, "run-cancel")
    await _wait_for(capture.exists)
    pid = read_capture(capture)["pid"]
    assert group_alive(pid)
    assert app.tools.snapshot("run-cancel") == {HARNESS_EFFECT: pid}, "the daemon tracks the host group"

    result = await app.cancel_run("run-cancel", workspace=turn["workspace"], reason="cancel_requested")
    await asyncio.wait_for(turn["task"], timeout=20)

    assert result["cancelled"] is True and result["status"] == "cancelled"
    assert _no_running_member(pid)
    run = app.store.runs["run-cancel"]  # ty: ignore[unresolved-attribute]
    assert run.status == "cancelled"
    assert run.error is not None and run.error["reason"] == "cancel_requested"
    final = _frames(turn["sent"])[-1]
    assert final["kind"] == "turn_error"
    assert final["event"]["reason"] == "cancel_requested"
    assert final["event"]["live_tool_processes"] == []
    assert app.tools.snapshot("run-cancel") == {}
    effect = await app.step_store.get_tool_effect(run_id="run-cancel", tool_call_id=HARNESS_EFFECT)  # ty: ignore[unresolved-attribute]
    assert effect is not None and effect.status == "failed", "a cancel leaves no unresolved effect"


async def test_a_client_disconnect_stops_the_host_group_and_ends_the_run_cancelled(
    daemon_stack: Callable[[dict[str, Any]], dict[str, Any]], tmp_path: Path
) -> None:
    capture = tmp_path / "capture.json"
    app = daemon_stack({"sleep": 60, "ignore_sigterm": True, "child": True, "capture": str(capture)})["app"]
    turn = await _start_turn(app, tmp_path, "run-gone")
    await _wait_for(capture.exists)
    pid = read_capture(capture)["pid"]

    turn["disconnect"].set()
    await asyncio.wait_for(turn["task"], timeout=20)

    assert _no_running_member(pid)
    run = app.store.runs["run-gone"]  # ty: ignore[unresolved-attribute]
    assert run.status == "cancelled"
    assert run.error is not None and run.error["reason"] == "client_disconnected"
    assert app.tools.snapshot("run-gone") == {}


# -- the Atuin link (D12, criterion 18) ---------------------------------------------


def _fake_atuin(directory: Path, body: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    script = directory / "atuin"
    script.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def _atuin_dir(tmp_path: Path) -> Path:
    return tmp_path / "fake-atuin"


def _use_atuin(monkeypatch: pytest.MonkeyPatch, directory: Path) -> None:
    monkeypatch.setenv("PATH", f"{directory}:{os.environ['PATH']}")


MATCH = (
    'printf "%s\\n" "$@" > "$ATUIN_FAKE_ARGV"\n'
    'printf \'{"session":{"session_id":"%s","atuin_id":"01a21f135c777be38dfd9d8542fab781"}}\' "$3"'
)


async def test_a_matching_atuin_thread_gives_its_id_to_the_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    argv_file = tmp_path / "atuin-argv"
    monkeypatch.setenv("ATUIN_FAKE_ARGV", str(argv_file))
    _fake_atuin(_atuin_dir(tmp_path), MATCH)
    _use_atuin(monkeypatch, _atuin_dir(tmp_path))
    product = FakeProductStore()
    await run_turn(_turn(tmp_path, {}), step_store=InMemoryStepStore(), product_store=product, run_id="r1")

    assert product.runs["r1"].run_metadata["harness"]["atuin_thread_id"] == "01a21f135c777be38dfd9d8542fab781"
    native = product.runs["r1"].run_metadata["harness"]["native_session_id"]
    assert native == session_id_for("r1")
    assert argv_file.read_text().split() == ["threads", "show", native, "--style", "json"]


async def test_the_lookup_also_runs_after_a_failed_host_that_has_a_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ATUIN_FAKE_ARGV", str(tmp_path / "argv"))
    _fake_atuin(_atuin_dir(tmp_path), MATCH)
    _use_atuin(monkeypatch, _atuin_dir(tmp_path))
    product = FakeProductStore()
    with pytest.raises(runtime.HarnessFailed):
        await run_turn(
            _turn(tmp_path, {"exit_code": 2}), step_store=InMemoryStepStore(), product_store=product, run_id="r1"
        )
    assert product.runs["r1"].status == "failed"
    assert product.runs["r1"].run_metadata["harness"]["atuin_thread_id"] == "01a21f135c777be38dfd9d8542fab781"


@pytest.mark.parametrize(
    "body",
    [
        "echo 'no thread' >&2; exit 1",
        "printf '{}'",
        "printf 'not json'",
        'printf \'{"session":{"session_id":"another-session","atuin_id":"zzz"}}\'',
        'printf \'{"session":{"session_id":"%s"}}\' "$3"',
    ],
    ids=["non-zero-exit", "no-session", "not-json", "other-session", "no-atuin-id"],
)
async def test_no_match_leaves_the_link_empty_and_the_run_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    _fake_atuin(_atuin_dir(tmp_path), body)
    _use_atuin(monkeypatch, _atuin_dir(tmp_path))
    product = FakeProductStore()
    result = await run_turn(_turn(tmp_path, {}), step_store=InMemoryStepStore(), product_store=product, run_id="r1")

    assert result.output == "fake reply"
    assert product.runs["r1"].status == "completed"
    assert product.runs["r1"].run_metadata["harness"]["atuin_thread_id"] is None


async def test_a_missing_atuin_program_leaves_the_link_empty(tmp_path: Path) -> None:
    product = FakeProductStore()
    await run_turn(_turn(tmp_path, {}), step_store=InMemoryStepStore(), product_store=product, run_id="r1")
    assert product.runs["r1"].status == "completed"
    assert product.runs["r1"].run_metadata["harness"]["atuin_thread_id"] is None


async def test_a_slow_atuin_times_out_and_leaves_no_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pid_file = tmp_path / "atuin-pid"
    _fake_atuin(_atuin_dir(tmp_path), f'echo $$ > "{pid_file}"; sleep 30')
    environ = {"PATH": f"{_atuin_dir(tmp_path)}:{os.environ['PATH']}"}
    started = time.monotonic()
    found = await find_atuin_thread_id("native-1", environ=environ, timeout=0.5)

    assert found is None
    assert time.monotonic() - started < 5
    assert _no_running_member(int(pid_file.read_text()))


async def test_an_id_that_looks_like_a_flag_is_never_sent_to_atuin(tmp_path: Path) -> None:
    marker = tmp_path / "ran"
    _fake_atuin(_atuin_dir(tmp_path), f'touch "{marker}"')
    environ = {"PATH": f"{_atuin_dir(tmp_path)}:{os.environ['PATH']}"}
    assert await find_atuin_thread_id("--style", environ=environ) is None
    assert not marker.exists()
