"""Process-isolated proof of ADR 0003 decision D16 and project 013 criterion 15.

A daemon process starts a harness turn and is killed while the fake host runs.
A second process boots DBOS, and DBOS recovers the workflow. The step must not
start the host again. The run ends ``failed`` with the reason
``harness_interrupted``, and the ``harness.exec`` effect stays unresolved.

Set ``AGENTMAN_RUN_INTEGRATION=1`` to run it. It needs Postgres.
"""

from __future__ import annotations

import asyncio
import os
import signal
import time
import uuid
from multiprocessing import get_context
from pathlib import Path
from queue import Empty
from typing import Any, Protocol

import pytest
from support.fake_hosts import install

from agentman.persistence.engine import create_engine
from agentman.persistence.inspect import Journal
from agentman.persistence.step_store import PostgresStepStore
from agentman.persistence.store import RUN_ACTIVE, Store
from agentman.processes import group_alive
from agentman.recovery import ResumeRefused, authorize_resume
from agentman.status import compose_status

pytestmark = pytest.mark.integration

RECOVERY_TIMEOUT_SECONDS = 60.0
START_TIMEOUT_SECONDS = 30.0


class _ResultQueue(Protocol):
    def put(self, item: dict[str, Any]) -> None: ...


def _child(
    mode: str, database_url: str, bin_path: str, workspace: str, thread_id: str, run_id: str, result_queue: Any
) -> None:
    try:
        asyncio.run(_child_async(mode, database_url, bin_path, workspace, thread_id, run_id, result_queue))
    except Exception as error:  # pragma: no cover - surfaced in the parent assertion
        import traceback

        result_queue.put({"error": repr(error), "trace": traceback.format_exc()})


async def _child_async(
    mode: str, database_url: str, bin_path: str, workspace: str, thread_id: str, run_id: str, result_queue: _ResultQueue
) -> None:
    from dbos import DBOS, DBOSConfig, SetWorkflowID

    from agentman.harness import HarnessPlan
    from agentman.runtime import Turn, configure_runtime, execute

    engine = create_engine(database_url)
    store = Store(engine)
    configure_runtime(step_store=PostgresStepStore(engine), product_store=store)
    DBOS(config=DBOSConfig(name="agentman", system_database_url=database_url, dbos_system_schema="dbos"))
    DBOS.launch()
    try:
        if mode == "start":
            plan = HarnessPlan(host="claude", bin=bin_path, cwd=workspace, timeout_seconds=120)
            turn = Turn(
                workspace=workspace,
                thread_id=thread_id,
                agent_spec={},
                agent_name="harness-crash",
                model="harness:claude",
                prompt="hello",
                harness=plan.model_dump(mode="json"),
            )
            with SetWorkflowID(run_id):
                await DBOS.start_workflow_async(execute, turn)
            result_queue.put({"started": True})
            # Wait for the parent to kill this process while the host runs.
            while True:
                await asyncio.sleep(0.1)
        else:
            # DBOS recovers the pending workflow at launch. Wait for the run to end.
            deadline = time.monotonic() + RECOVERY_TIMEOUT_SECONDS
            while time.monotonic() < deadline:
                run = await store.get_run(run_id)
                if run is not None and run.status not in RUN_ACTIVE:
                    result_queue.put({"ok": True, "status": run.status})
                    return
                await asyncio.sleep(0.2)
            result_queue.put({"error": "the recovered run did not end"})
    finally:
        await engine.dispose()
        DBOS.destroy()


def _spawn(mode: str, database_url: str, bin_path: str, workspace: str, thread_id: str, run_id: str) -> tuple[Any, Any]:
    context = get_context("spawn")
    queue = context.Queue()
    process = context.Process(target=_child, args=(mode, database_url, bin_path, workspace, thread_id, run_id, queue))
    process.start()
    return process, queue


def _get(queue: Any, timeout: float) -> dict[str, Any]:
    try:
        return queue.get(timeout=timeout)
    except Empty as error:
        raise AssertionError("the child sent no message in time") from error


async def _create_thread(database_url: str, workspace: str) -> str:
    engine = create_engine(database_url)
    try:
        return (await Store(engine).create_thread(workspace=workspace, name="harness-crash")).id
    finally:
        await engine.dispose()


async def _inspect(database_url: str, thread_id: str, run_id: str) -> dict[str, Any]:
    engine = create_engine(database_url)
    try:
        store, steps = Store(engine), PostgresStepStore(engine)
        run = await store.get_run(run_id)
        status = await compose_status(store=store, journal=Journal(engine), workspace="", thread_id=thread_id)
        refusal = ""
        try:
            await authorize_resume(store=store, journal=Journal(engine), run_id=run_id)
        except ResumeRefused as error:
            refusal = str(error)
        return {
            "run": run,
            "effect": await steps.get_tool_effect(run_id=run_id, tool_call_id="harness.exec"),
            "status": status,
            "refusal": refusal,
        }
    finally:
        await engine.dispose()


def test_a_restart_during_a_harness_turn_never_starts_the_host_again(
    database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    workspace = tmp_path / "work"
    workspace.mkdir()
    log = tmp_path / "starts.log"
    bins = install(tmp_path / "bin", {"sleep": 120, "log": str(log)})
    thread_id = asyncio.run(_create_thread(database_url, str(workspace)))
    run_id = f"harness-crash-{uuid.uuid4().hex[:12]}"

    starter, start_queue = _spawn("start", database_url, bins["claude"], str(workspace), thread_id, run_id)
    host_pid = None
    try:
        assert _get(start_queue, START_TIMEOUT_SECONDS).get("started") is True
        deadline = time.monotonic() + START_TIMEOUT_SECONDS
        while not (log.exists() and log.read_text().strip()):
            assert time.monotonic() < deadline, "the host did not start"
            time.sleep(0.05)
        host_pid = int(log.read_text().split()[0])
        # The daemon dies while the host runs. The host has its own session, so it lives on.
        starter.kill()
        starter.join(timeout=10)

        recoverer, recover_queue = _spawn("recover", database_url, bins["claude"], str(workspace), thread_id, run_id)
        try:
            result = _get(recover_queue, RECOVERY_TIMEOUT_SECONDS + 10)
            assert "error" not in result, result
            assert result["status"] == "failed"
        finally:
            recoverer.join(timeout=30)
            if recoverer.is_alive():
                recoverer.kill()

        found = asyncio.run(_inspect(database_url, thread_id, run_id))
        run = found["run"]
        assert run.status == "failed"
        assert run.error is not None and run.error["reason"] == "harness_interrupted"
        assert run.run_metadata["harness"]["exit_code"] is None
        assert found["effect"] is not None and found["effect"].status == "started"
        unresolved = found["status"].unresolved_effects
        assert [(effect.run_id, effect.tool_name, effect.status) for effect in unresolved] == [
            (run_id, "harness.exec", "started")
        ]
        assert "cannot resume" in found["refusal"]
        # One start line only: the recovery did not start a second host.
        assert log.read_text().split() == [str(host_pid)]
        # The first host was not adopted and not stopped by the restart.
        assert group_alive(host_pid)
    finally:
        if starter.is_alive():
            starter.kill()
            starter.join(timeout=10)
        if host_pid is not None:
            try:
                os.killpg(host_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
