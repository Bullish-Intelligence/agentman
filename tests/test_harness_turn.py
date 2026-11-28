"""A harness turn through ``run_turn``: the record, the failures, and the thread history."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from dbos._error import DBOSWorkflowCancelledError
from pydantic_ai.messages import ModelMessagesTypeAdapter, ModelRequest, ModelResponse, TextPart
from pydantic_ai_harness.step_persistence import InMemoryStepStore
from support.fake_hosts import install, read_capture
from support.fake_store import FakeProductStore

import agentman.harness.runner as harness_runner
import agentman.runtime as runtime
from agentman.harness import HarnessPlan
from agentman.protocol import RunMetadata
from agentman.runtime import Turn, load_history, run_turn
from agentman.status import thread_messages

PROMPT = "please summarise the confidential plan"
SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}}


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(harness_runner, "STOP_GRACE_SECONDS", 0.3)
    monkeypatch.setattr(runtime, "_runtime", None)


def _turn(tmp_path: Path, host: str = "claude", behavior: dict[str, Any] | None = None, **fields: Any) -> Turn:
    bins = install(tmp_path / "bin", behavior)
    plan = HarnessPlan(
        host=host, host_model="m1", bin=bins[host], host_version="9.9.9", cwd=str(tmp_path), timeout_seconds=30
    )
    values: dict[str, Any] = {
        "workspace": str(tmp_path),
        "thread_id": "thread-1",
        "agent_spec": {"instructions": "be brief"},
        "agent_name": "summary",
        "model": f"harness:{host}:m1",
        "prompt": PROMPT,
        "harness": plan.model_dump(mode="json"),
    }
    values.update(fields)
    return Turn(**values)


async def _go(turn: Turn, product: FakeProductStore | None = None, run_id: str = "run-1"):
    product = product or FakeProductStore()
    steps = InMemoryStepStore()
    try:
        result = await run_turn(turn, step_store=steps, product_store=product, run_id=run_id)
    except Exception:
        return None, product, steps
    return result, product, steps


@pytest.mark.parametrize("host", ["claude", "codex", "pi"])
async def test_a_completed_turn_has_the_d13_record(tmp_path: Path, host: str) -> None:
    result, product, _ = await _go(_turn(tmp_path, host))

    assert result is not None
    run = product.runs["run-1"]
    assert run.status == "completed"
    assert run.output_json == "fake reply" and result.output == "fake reply"
    assert run.model == f"harness:{host}:m1" and run.agent == "summary"

    request, response = ModelMessagesTypeAdapter.validate_python(run.messages_json)
    assert isinstance(request, ModelRequest) and isinstance(response, ModelResponse)
    assert request.parts[0].content == f"be brief\n---\n{PROMPT}"
    assert [part.content for part in response.parts if isinstance(part, TextPart)] == ["fake reply"]
    assert response.provider_name == f"harness:{host}"
    assert response.model_name == "m1"
    assert response.provider_response_id

    assert run.usage is not None and run.usage["requests"] == 1 and run.usage["output_tokens"] > 0

    metadata = RunMetadata.model_validate(run.run_metadata)
    record = metadata.harness
    assert record is not None
    assert record.backend == host and record.host_version == "9.9.9" and record.mode == "read-only"
    assert record.cwd == str(tmp_path) and record.exit_code == 0 and record.timed_out is False
    assert record.duration_ms is not None and record.duration_ms >= 0
    assert record.atuin_thread_id is None
    assert record.native_session_id == response.provider_response_id
    assert record.argv[0].endswith(host)
    assert metadata.provider_fallback is False and metadata.physical_model_request_count is None


async def test_the_prompt_is_absent_from_the_stored_metadata_and_argv(tmp_path: Path) -> None:
    for host in ("claude", "codex", "pi"):
        _, product, _ = await _go(_turn(tmp_path / host, host), run_id=f"run-{host}")
        run = product.runs[f"run-{host}"]
        text = json.dumps(run.run_metadata)
        assert PROMPT not in text and "be brief" not in text
        assert not any(PROMPT in word for word in run.run_metadata["harness"]["argv"])


async def test_usage_is_none_when_the_host_reports_none(tmp_path: Path) -> None:
    result, product, _ = await _go(_turn(tmp_path, "codex", {"usage": False}))
    assert result is not None and result.usage is None
    assert product.runs["run-1"].usage is None
    assert product.runs["run-1"].run_metadata["harness"]["reported_cost_usd"] is None


async def test_reported_cost_is_recorded(tmp_path: Path) -> None:
    _, product, _ = await _go(_turn(tmp_path, "claude"))
    assert product.runs["run-1"].run_metadata["harness"]["reported_cost_usd"] == pytest.approx(0.0123)


@pytest.mark.parametrize("host", ["claude", "codex", "pi"])
async def test_typed_output_passes(tmp_path: Path, host: str) -> None:
    turn = _turn(tmp_path, host, {"reply": '{"n": 5}'}, output_schema=SCHEMA, output_type="models:Count")
    result, product, _ = await _go(turn)
    assert result is not None
    assert result.output == {"n": 5}
    assert product.runs["run-1"].output_json == {"n": 5}
    assert product.runs["run-1"].output_type == "models:Count"


@pytest.mark.parametrize("host", ["claude", "codex", "pi"])
async def test_typed_output_that_is_not_json_fails_with_the_text_kept(tmp_path: Path, host: str) -> None:
    turn = _turn(tmp_path, host, {"reply": "Sure! Here it is: 5"}, output_schema=SCHEMA)
    result, product, _ = await _go(turn)
    run = product.runs["run-1"]
    assert result is None
    assert run.status == "failed"
    assert run.error is not None and run.error["reason"] == "exception" and run.error["type"] == "HarnessFailed"
    assert "Sure! Here it is: 5" in run.error["message"]
    assert run.run_metadata["harness"]["exit_code"] == 0


async def test_a_non_zero_exit_fails_the_run_with_the_exit_code_and_stderr(tmp_path: Path) -> None:
    result, product, _ = await _go(_turn(tmp_path, "codex", {"exit_code": 4, "stderr": "no login found"}))
    run = product.runs["run-1"]
    assert result is None and run.status == "failed"
    assert run.error is not None and run.error["reason"] == "exception"
    assert run.error["message"] == "the host exited with code 4: no login found"
    assert run.run_metadata["harness"]["exit_code"] == 4
    assert run.output_json is None and run.messages_json is None


async def test_a_timeout_fails_the_run_with_deadline_exceeded(tmp_path: Path) -> None:
    turn = _turn(tmp_path, "claude", {"sleep": 60})
    assert turn.harness is not None
    turn = Turn(**{**turn.__dict__, "harness": {**turn.harness, "timeout_seconds": 1}})
    result, product, _ = await _go(turn)
    run = product.runs["run-1"]
    assert result is None and run.status == "failed"
    assert run.error is not None and run.error["reason"] == "deadline_exceeded"
    assert run.run_metadata["harness"]["timed_out"] is True


async def test_a_workflow_cancel_during_the_host_step_records_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def cancelled(*_: Any, **__: Any) -> Any:
        raise DBOSWorkflowCancelledError("cancelled")

    monkeypatch.setattr(runtime, "_harness_exec_step", cancelled)
    product = FakeProductStore()
    with pytest.raises(DBOSWorkflowCancelledError):
        await run_turn(_turn(tmp_path), step_store=InMemoryStepStore(), product_store=product, run_id="run-1")
    run = product.runs["run-1"]
    assert run.status == "cancelled"
    assert run.error is not None and run.error["reason"] == "workflow_cancelled"
    assert run.run_metadata["harness"]["backend"] == "claude"


async def test_a_harness_turn_does_not_read_the_thread_history(tmp_path: Path) -> None:
    capture = tmp_path / "capture.json"
    product = FakeProductStore()
    steps = InMemoryStepStore()
    first = _turn(tmp_path, "claude", {"capture": str(capture), "reply": "first answer"}, prompt="first question")
    await run_turn(first, step_store=steps, product_store=product, run_id="run-1")
    second = _turn(tmp_path, "claude", {"capture": str(capture)}, prompt="second question")
    await run_turn(second, step_store=steps, product_store=product, run_id="run-2")

    stdin = read_capture(capture)["stdin"]
    assert "second question" in stdin
    assert "first question" not in stdin and "first answer" not in stdin


async def test_show_and_a_later_model_turn_see_the_synthetic_messages(tmp_path: Path) -> None:
    result, product, steps = await _go(_turn(tmp_path, "pi", {"reply": "pi says hi"}))
    assert result is not None

    runs = await product.list_runs(thread_id="thread-1")
    shown = await thread_messages(steps, runs)
    assert [message["kind"] for message in shown] == ["request", "response"]
    assert shown[1]["provider_name"] == "harness:pi"

    history = await load_history(steps, product, "thread-1", exclude_run_id="run-2")
    assert history is not None
    last = history[-1]
    assert isinstance(last, ModelResponse)
    assert [part.content for part in last.parts if isinstance(part, TextPart)] == ["pi says hi"]


async def test_the_final_message_is_sent_as_one_text_delta_frame(tmp_path: Path) -> None:
    seen: list[tuple[Any, list[Any]]] = []

    async def handler(ctx: Any, events: Any) -> None:
        seen.append((ctx, [event async for event in events]))

    runtime.configure_runtime(
        step_store=InMemoryStepStore(), product_store=FakeProductStore(), event_stream_handler=handler
    )
    result, _, _ = await _go(_turn(tmp_path, "codex", {"reply": "streamed text"}))

    assert result is not None
    assert len(seen) == 1
    ctx, events = seen[0]
    assert ctx.run_id == "run-1"
    assert len(events) == 1
    assert events[0].event_kind == "part_delta" and events[0].delta.content_delta == "streamed text"
    runtime._runtime = None


async def test_a_failed_turn_sends_no_text_frame(tmp_path: Path) -> None:
    seen: list[Any] = []

    async def handler(ctx: Any, events: Any) -> None:
        seen.extend([event async for event in events])

    runtime.configure_runtime(
        step_store=InMemoryStepStore(), product_store=FakeProductStore(), event_stream_handler=handler
    )
    await _go(_turn(tmp_path, "codex", {"exit_code": 1}))
    assert seen == []
    runtime._runtime = None


async def test_the_router_key_is_not_in_the_child_environment_of_a_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    capture = tmp_path / "capture.json"
    monkeypatch.setenv("OPENAI_API_KEY", "sk-router-123456")
    monkeypatch.setenv("AGENTMAN_DATABASE_URL", "postgresql://u:p@db/x")
    monkeypatch.setenv("CODEX_API_KEY", "sk-codex-123456")
    runtime.configure_runtime(
        step_store=InMemoryStepStore(), product_store=FakeProductStore(), router_key_env="OPENAI_API_KEY"
    )
    result, _, _ = await _go(_turn(tmp_path, "codex", {"capture": str(capture), "stderr": "sk-router-123456"}))

    assert result is not None
    env = read_capture(capture)["env"]
    assert "OPENAI_API_KEY" not in env and "AGENTMAN_DATABASE_URL" not in env
    assert env["CODEX_API_KEY"] == "sk-codex-123456"
    runtime._runtime = None
