"""A harness turn in a real DBOS workflow, on a SQLite system database. No Postgres is needed."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from dbos import DBOS, DBOSConfig, SetWorkflowID
from dbos._error import DBOSAwaitedWorkflowCancelledError
from pydantic_ai_harness.step_persistence import InMemoryStepStore
from support.fake_hosts import install, read_capture
from support.fake_store import FakeProductStore

import agentman.harness.runner as harness_runner
import agentman.runtime as runtime
from agentman.harness import HarnessPlan
from agentman.processes import group_alive


@pytest.fixture
def dbos_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """Launch DBOS on SQLite. DBOS keeps the event loop of its first call, so one test uses one launch."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(harness_runner, "STOP_GRACE_SECONDS", 0.3)
    state: dict[str, Any] = {"product": FakeProductStore(), "events": []}

    async def handler(ctx: Any, events: Any) -> None:
        async for event in events:
            state["events"].append((ctx.run_id, DBOS.step_id, event))

    runtime.configure_runtime(
        step_store=InMemoryStepStore(), product_store=state["product"], event_stream_handler=handler
    )
    DBOS(config=DBOSConfig(name="harness-test", system_database_url=f"sqlite:///{tmp_path}/dbos.sqlite"))
    DBOS.launch()
    try:
        yield state
    finally:
        DBOS.destroy()
        runtime._runtime = None


def _turn(root: Path, behavior: dict[str, Any], timeout: int = 60) -> runtime.Turn:
    bins = install(root / "bin", behavior)
    plan = HarnessPlan(host="claude", bin=bins["claude"], cwd=str(root), timeout_seconds=timeout)
    return runtime.Turn(
        workspace=str(root),
        thread_id="thread-1",
        agent_spec={},
        agent_name="agent",
        model="harness:claude",
        prompt="hello",
        harness=plan.model_dump(mode="json"),
    )


async def test_a_harness_turn_runs_and_is_preempted_as_a_workflow(dbos_runtime: dict[str, Any], tmp_path: Path) -> None:
    # A turn that completes.
    with SetWorkflowID("run-ok"):
        handle = await DBOS.start_workflow_async(runtime.execute, _turn(tmp_path / "ok", {"reply": "from the host"}))
    result = await handle.get_result()

    assert result.output == "from the host"
    run = dbos_runtime["product"].runs["run-ok"]
    assert run.status == "completed"
    assert run.run_metadata["harness"]["exit_code"] == 0
    frames = [item for item in dbos_runtime["events"] if item[0] == "run-ok"]
    assert len(frames) == 1
    assert frames[0][1] is not None, "the frame is sent inside the DBOS step, so its ordinal is stable"
    assert frames[0][2].delta.content_delta == "from the host"

    # A workflow cancel preempts the host step and stops a host that ignores SIGTERM.
    capture = tmp_path / "capture.json"
    turn = _turn(tmp_path / "cancel", {"capture": str(capture), "sleep": 60, "ignore_sigterm": True})
    with SetWorkflowID("run-cancel"):
        handle = await DBOS.start_workflow_async(runtime.execute, turn)
    for _ in range(100):
        if capture.exists():
            break
        await asyncio.sleep(0.1)
    pid = read_capture(capture)["pid"]
    assert group_alive(pid)

    await DBOS.cancel_workflow_async("run-cancel")
    with pytest.raises(DBOSAwaitedWorkflowCancelledError):
        await handle.get_result()

    assert not group_alive(pid)
    run = dbos_runtime["product"].runs["run-cancel"]
    assert run.status == "cancelled"
    assert run.run_metadata["harness"]["backend"] == "claude"
