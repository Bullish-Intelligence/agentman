"""``execute()`` and the DBOS workflow.

One function, always wrapped as a DBOS workflow. The run id is the DBOS workflow
id, read at the top of the workflow and passed unchanged into pydantic-ai, into
``StepPersistence``, and into ``agentman.run``:

    agentman run id = pydantic-ai run id = StepPersistence run_id = DBOS workflow id

**agentman never serialises model calls.** No DBOS queue is registered on the
interactive path, there is no lock around ``execute()``, and there is no shared
exclusive connection. Postgres provides the concurrency boundary; agentman adds
none.

The product index is a durable boundary (F1). ``create_run``, ``update_run``,
``touch_thread`` and the history load are module-level ``@DBOS.step`` wrappers.
DBOS re-executes the workflow body on recovery and memoizes only steps, so a
plain ''INSERT'' in the body would raise a duplicate-key error on replay. A step
runs inline outside a workflow, so the injected test stores keep working.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from collections import OrderedDict
from contextlib import suppress
from dataclasses import asdict, dataclass, field, is_dataclass
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, Protocol

from dbos import DBOS
from dbos._error import DBOSWorkflowCancelledError
from pydantic import BaseModel
from pydantic_ai import Agent
from pydantic_ai.agent.abstract import EventStreamHandler
from pydantic_ai.messages import (
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    PartDeltaEvent,
    TextPart,
    TextPartDelta,
    UserPromptPart,
)
from pydantic_ai.models import Model
from pydantic_ai.usage import RequestUsage, RunUsage
from pydantic_ai_harness.step_persistence import StepStore, ToolEffectRecord, continue_run

from agentman.agent import build_agent, turn_capabilities
from agentman.harness import (
    HarnessOutcome,
    HarnessPlan,
    agent_instructions,
    execute_harness,
    host_prompt,
    recorded_argv,
)
from agentman.harness.atuin import find_atuin_thread_id
from agentman.harness.runner import FAIL_INTERRUPTED, FAIL_TIMEOUT, HarnessFailure, session_id_for
from agentman.model import (
    DEFAULT_MAX_TRANSPORT_RETRIES,
    ModelResolutionError,
    TransportRequestCounter,
    bind_transport_request_counter,
    build_model,
    router_api_key,
)
from agentman.model import PREFIX as MODEL_PREFIX
from agentman.persistence.store import (
    RUN_CANCEL_REQUESTED,
    RUN_CANCELLED,
    RUN_COMPLETED,
    RUN_FAILED,
    RUN_RUNNING,
    RUN_TERMINAL,
)
from agentman.processes import ToolProcesses, group_alive
from agentman.protocol import HarnessRecord, RunError, RunMetadata

logger = logging.getLogger(__name__)


class ProductStore(Protocol):
    """The thread and run surface ``run_turn`` uses.

    ``Store`` implements it against Postgres; tests implement it in memory.
    """

    async def create_run(
        self,
        *,
        run_id: str,
        thread_id: str,
        workspace: str,
        agent: str,
        model: str,
        prompt: str,
        run_metadata: dict[str, Any],
        caller_metadata: dict[str, Any] | None = None,
        status: str = "running",
    ) -> Any: ...  # pragma: no cover

    async def update_run(self, run_id: str, **fields: Any) -> None: ...  # pragma: no cover

    async def finish_run(self, run_id: str, **fields: Any) -> bool: ...  # pragma: no cover

    async def get_run(self, run_id: str) -> Any | None: ...  # pragma: no cover

    async def list_runs(self, *, thread_id: str) -> list[Any]: ...  # pragma: no cover

    async def touch_thread(self, thread_id: str) -> None: ...  # pragma: no cover


@dataclass(frozen=True)
class Turn:
    """Everything one turn needs, as plain data a DBOS workflow can record."""

    workspace: str
    thread_id: str
    agent_spec: dict[str, Any]
    agent_name: str | None
    model: str
    prompt: str
    tools: str | None = None
    output_schema: dict[str, Any] | None = None
    output_type: str | None = None
    router_url: str | None = None
    n_ctx: int | None = None
    max_transport_retries: int | None = None
    metadata: dict[str, Any] | None = None
    harness: dict[str, Any] | None = None
    """The checked plan of a harness turn (``HarnessPlan`` as a dict). ``None`` for every other turn."""


@dataclass(frozen=True)
class TurnResult:
    """The recorded outcome of one turn."""

    run_id: str
    thread_id: str
    output: Any
    output_type: str | None
    messages: list[dict[str, Any]]
    usage: dict[str, Any] | None
    run_metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class Runtime:
    """The daemon-owned collaborators a workflow body needs."""

    step_store: StepStore
    product_store: ProductStore
    event_stream_handler: EventStreamHandler[Any] | None = None
    router_key_env: str | None = None
    """The name of the environment variable that holds the router API key."""
    processes: ToolProcesses | None = None
    """The daemon map of live process groups. A harness turn adds its host here, so a cancel can stop it."""


_runtime: Runtime | None = None


def configure_runtime(
    *,
    step_store: StepStore,
    product_store: ProductStore,
    event_stream_handler: EventStreamHandler[Any] | None = None,
    router_key_env: str | None = None,
    processes: ToolProcesses | None = None,
) -> None:
    """Install the collaborators the DBOS workflow body reads."""
    global _runtime
    reset_agent_cache()
    _runtime = Runtime(
        step_store=step_store,
        product_store=product_store,
        event_stream_handler=event_stream_handler,
        router_key_env=router_key_env,
        processes=processes,
    )


def runtime_configured() -> bool:
    return _runtime is not None


# -- the agent cache -----------------------------------------------------------
#
# Building a fresh Agent re-registers every DBOS step name (finding F8). The
# capabilities are run-agnostic within one agent shape. The cache key includes
# the workspace, tool declaration, model inputs, output schema, and
# collaborators by identity, so a different workspace or runtime never reuses a
# stale agent.

AGENT_CACHE_MAX = 64
"""The most agents the cache keeps. A caller that uses a new workspace for each run would grow it without bound."""

_agent_cache: OrderedDict[tuple[Any, ...], Agent[Any, Any]] = OrderedDict()


def reset_agent_cache() -> None:
    """Drop every cached agent."""
    _agent_cache.clear()


def _agent_cache_key(
    turn: Turn,
    *,
    step_store: StepStore,
    event_stream_handler: EventStreamHandler[Any] | None,
) -> tuple[Any, ...]:
    shape = _agent_shape_key(turn)
    return (
        step_store,
        event_stream_handler,
        build_model,
        *shape,
    )


def _agent_shape_key(turn: Turn) -> tuple[Any, ...]:
    """Return the deterministic inputs that shape a cached agent.

    The first three cache-key entries are process-owned collaborators. They
    keep agents from crossing runtime configurations, but cannot be part of a
    DBOS operation name because their identities change across processes.
    """
    return (
        turn.workspace,
        turn.tools,
        json.dumps(turn.agent_spec, sort_keys=True),
        json.dumps(turn.output_schema, sort_keys=True),
        turn.agent_name,
        turn.model,
        turn.router_url,
        turn.n_ctx,
        turn.max_transport_retries,
    )


def _durability_name(turn: Turn) -> str:
    """Name DBOS operations from the stable, semantic cache-key shape."""
    payload = json.dumps(_agent_shape_key(turn), sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(payload.encode()).hexdigest()[:16]
    return f"agentman_{digest}"


def _build_agent_for_turn(
    turn: Turn,
    *,
    step_store: StepStore,
    event_stream_handler: EventStreamHandler[Any] | None,
    model: Model | str,
) -> Agent[Any, Any]:
    capabilities = turn_capabilities(
        store=step_store,
        agent_name=turn.agent_name,
        event_stream_handler=event_stream_handler,
        workspace=turn.workspace,
        tools=turn.tools,
        durability_name=_durability_name(turn),
    )
    return build_agent(
        spec=turn.agent_spec,
        model=model,
        output_schema=turn.output_schema,
        capabilities=capabilities,
        name=turn.agent_name,
    )


def agent_for_turn(
    turn: Turn,
    *,
    step_store: StepStore,
    event_stream_handler: EventStreamHandler[Any] | None,
) -> Agent[Any, Any]:
    """Return the cached agent for the complete shape of this turn."""
    key = _agent_cache_key(turn, step_store=step_store, event_stream_handler=event_stream_handler)
    agent = _agent_cache.get(key)
    if agent is not None:
        _agent_cache.move_to_end(key)
    else:
        model = build_model(
            turn.model,
            router_url=turn.router_url,
            n_ctx=turn.n_ctx,
            max_transport_retries=turn.max_transport_retries,
            api_key=router_api_key(_runtime.router_key_env if _runtime is not None else None),
        )
        agent = _build_agent_for_turn(
            turn, step_store=step_store, event_stream_handler=event_stream_handler, model=model
        )
        _agent_cache[key] = agent
        while len(_agent_cache) > AGENT_CACHE_MAX:
            _agent_cache.popitem(last=False)
    return agent


# -- durable boundary ----------------------------------------------------------
#
# The wrappers take the store and plain arguments. DBOS does not serialise step
# arguments, it passes them to the function; only the step output is recorded.
# Outside a workflow each wrapper runs inline, so tests that inject a store keep
# working unchanged.


@DBOS.step(name="agentman.create_run")
async def _create_run_step(
    product_store: ProductStore,
    *,
    run_id: str,
    thread_id: str,
    workspace: str,
    agent: str,
    model: str,
    prompt: str,
    run_metadata: dict[str, Any] | None = None,
    caller_metadata: dict[str, Any] | None = None,
) -> None:
    """Insert the product run row exactly once, even across recovery."""
    await product_store.create_run(
        run_id=run_id,
        thread_id=thread_id,
        workspace=workspace,
        agent=agent,
        model=model,
        prompt=prompt,
        run_metadata=run_metadata or {},
        caller_metadata=caller_metadata or {},
    )


@DBOS.step(name="agentman.update_run")
async def _update_run_step(product_store: ProductStore, run_id: str, fields: dict[str, Any]) -> None:
    """Update the product run row exactly once, even across recovery.

    A write to a final status is conditional: it changes the row only while the
    run is ``running``. The first writer of a final status wins.
    """
    if fields.get("status") in RUN_TERMINAL:
        await product_store.finish_run(run_id, **fields)
    else:
        await product_store.update_run(run_id, **fields)


@DBOS.step(name="agentman.touch_thread")
async def _touch_thread_step(product_store: ProductStore, thread_id: str) -> None:
    """Touch the thread's ``updated_at`` exactly once, even across recovery."""
    await product_store.touch_thread(thread_id)


@DBOS.step(name="agentman.load_history")
async def _load_history_step(
    step_store: StepStore,
    product_store: ProductStore,
    thread_id: str,
    exclude_run_id: str | None = None,
) -> list[ModelMessage] | None:
    """Load the thread history exactly once, even across recovery."""
    return await load_history(step_store, product_store, thread_id, exclude_run_id=exclude_run_id)


ERROR_MESSAGE_LIMIT = 4000
"""The longest exception text a run row keeps, in characters."""


def _error_text(error: BaseException) -> str:
    """Return the message of ``error`` in a form Postgres JSONB accepts.

    JSONB rejects the NUL character and unpaired surrogates. One rejected value
    fails the whole update, so the run would stay ``running``. This function
    removes NUL and replaces each unpaired surrogate with ``?``.
    """
    text = str(error).replace("\x00", "")
    text = text.encode("utf-8", "replace").decode("utf-8")
    return text[:ERROR_MESSAGE_LIMIT]


def exception_error(error: BaseException) -> dict[str, Any]:
    """Return the ``run.error`` value for a run that ended with ``error``."""
    return RunError(
        reason="exception",
        type=type(error).__name__,
        message=_error_text(error),
    ).model_dump(mode="json")


def workflow_cancelled_error(error: BaseException) -> dict[str, Any]:
    """Return the run error value for a DBOS cancellation without an agentman request."""
    return RunError(
        reason="workflow_cancelled",
        type=type(error).__name__,
        message=_error_text(error),
    ).model_dump(mode="json")


async def usage_so_far(step_store: StepStore, run_id: str) -> dict[str, Any] | None:
    """Return the usage of the model responses the journal holds for ``run_id``.

    A run that ends without a result has no pydantic-ai usage object. The
    latest snapshot holds every response that completed, so the sum is the
    usage known so far. A request that did not complete reports no usage: the
    server sends usage only in the last stream chunk. The read is best effort
    and returns ``None`` when the journal cannot be read.
    """
    try:
        snapshot = await step_store.latest_snapshot(run_id=run_id, include_interrupted=True)
    except Exception:
        logger.exception("could not read the usage of run %s", run_id)
        return None
    usage = RunUsage()
    if snapshot is not None:
        for message in snapshot.messages:
            if isinstance(message, ModelResponse) and message.run_id == run_id:
                usage.requests += 1
                usage.incr(message.usage)
    return _usage_dict(usage)


async def _record_cancel(
    product_store: ProductStore,
    run_id: str,
    *,
    metadata: dict[str, Any],
    usage: dict[str, Any] | None,
    error: dict[str, Any],
) -> None:
    """Record ``cancelled`` after DBOS cancelled the workflow.

    The write is outside a DBOS step, because a cancelled workflow cannot run
    one. The write is conditional: the first writer of a final status wins.
    When another writer won, this function keeps that status:

    - A ``completed`` row keeps its usage and metadata. The cancel may have
      stopped the workflow before it touched the thread, so this function
      touches the thread.
    - A ``cancelled`` row keeps its reason. This function adds the usage and
      the metadata that the first writer did not know.
    - A ``cancel_requested`` row keeps its status. The daemon is stopping the
      shell processes of the run, and it writes ``cancelled`` after they are
      gone. This function adds the usage and the metadata.
    """
    try:
        won = await product_store.finish_run(
            run_id,
            only_from=frozenset({RUN_RUNNING}),
            status=RUN_CANCELLED,
            usage=usage,
            run_metadata=metadata,
            error=error,
        )
        if won:
            return
        run = await product_store.get_run(run_id)
        if run is None:
            return
        if run.status == RUN_COMPLETED:
            await product_store.touch_thread(run.thread_id)
        elif run.status in {RUN_CANCELLED, RUN_CANCEL_REQUESTED}:
            await product_store.update_run(run_id, usage=usage, run_metadata=metadata)
    except Exception:
        logger.exception("could not record run %s after DBOS cancellation", run_id)


async def _record_failure(
    product_store: ProductStore,
    run_id: str,
    run_metadata: dict[str, Any],
    *,
    usage: dict[str, Any] | None,
    error: dict[str, Any],
) -> None:
    """Record ``failed`` without ever replacing the error that caused it.

    The recording is a Postgres write, and Postgres is often the reason the turn
    failed. A raise here would reach the caller in place of the original
    exception, which is the failure F1 exists to prevent. So the failure to
    record is logged and swallowed; the original exception continues to
    propagate.

    If the full write fails, the function writes the status alone. Then a bad
    value in ``error`` cannot leave the run ``running``.

    If DBOS cancelled the workflow, the recording step raises the cancellation.
    The function then records ``cancelled`` with the original error type and
    message, and raises the cancellation again, so DBOS sees a cancelled
    workflow.
    """
    try:
        await _update_run_step(
            product_store,
            run_id,
            {"status": RUN_FAILED, "run_metadata": run_metadata, "usage": usage, "error": error},
        )
        return
    except DBOSWorkflowCancelledError:
        logger.warning("run %s failed after DBOS cancelled the workflow; recording it as cancelled", run_id)
        await _record_cancel(
            product_store,
            run_id,
            metadata=run_metadata,
            usage=usage,
            error={**error, "reason": "workflow_cancelled"},
        )
        raise
    except Exception:
        logger.exception("could not record run %s as failed", run_id)
    try:
        await _update_run_step(product_store, run_id, {"status": RUN_FAILED})
    except DBOSWorkflowCancelledError:
        raise
    except Exception:
        logger.exception("could not record the status of run %s as failed", run_id)


def _cancel_leaf(group: BaseExceptionGroup[BaseException]) -> DBOSWorkflowCancelledError | None:
    """Return one cancellation when every leaf of ``group`` is a DBOS cancellation."""
    cancelled, rest = group.split(DBOSWorkflowCancelledError)
    if cancelled is None or rest is not None:
        return None
    leaf: BaseException = cancelled
    while isinstance(leaf, BaseExceptionGroup):
        leaf = leaf.exceptions[0]
    return leaf if isinstance(leaf, DBOSWorkflowCancelledError) else None


async def run_turn(
    turn: Turn,
    *,
    step_store: StepStore,
    product_store: ProductStore,
    run_id: str,
    event_stream_handler: EventStreamHandler[Any] | None = None,
    model: Model | str | None = None,
) -> TurnResult:
    """Run one turn and record it.

    ``model`` lets a test inject a model built against an in-process transport.
    The workflow body passes ``None``, and the agent comes from the cache keyed
    by the workspace, tools, spec, model inputs, output schema, and runtime
    collaborators.
    """
    if turn.harness is not None:
        return await run_harness_turn(
            turn,
            step_store=step_store,
            product_store=product_store,
            run_id=run_id,
        )
    if turn.max_transport_retries is not None and not turn.model.startswith(MODEL_PREFIX):
        raise ModelResolutionError(
            f"provider for {turn.model!r} cannot enforce `max_transport_retries`; "
            "the setting is supported for inferference models"
        )
    agent = (
        _build_agent_for_turn(turn, step_store=step_store, event_stream_handler=event_stream_handler, model=model)
        if model is not None
        else agent_for_turn(turn, step_store=step_store, event_stream_handler=event_stream_handler)
    )
    initial_metadata = _run_metadata(turn, counter=None)
    await _create_run_step(
        product_store,
        run_id=run_id,
        thread_id=turn.thread_id,
        workspace=turn.workspace,
        agent=turn.agent_name or "",
        model=turn.model,
        prompt=turn.prompt,
        run_metadata=initial_metadata,
        caller_metadata=turn.metadata or {},
    )
    track_physical_requests = model is None and turn.model.startswith(MODEL_PREFIX)
    request_counter = TransportRequestCounter() if track_physical_requests else None
    try:
        history = await _load_history_step(step_store, product_store, turn.thread_id, run_id)
        with bind_transport_request_counter(request_counter):
            result = await agent.run(
                turn.prompt,
                message_history=history,
                conversation_id=turn.thread_id,
                run_id=run_id,
            )
        messages = ModelMessagesTypeAdapter.dump_python(result.all_messages(), mode="json")
        usage = _usage_dict(result.usage)
        output = _jsonable(result.output)
        metadata = _run_metadata(
            turn,
            counter=request_counter,
        )
        await _update_run_step(
            product_store,
            run_id,
            {
                "status": RUN_COMPLETED,
                "output_json": output,
                "output_type": turn.output_type,
                "messages_json": messages,
                "usage": usage,
                "run_metadata": metadata,
            },
        )
        await _touch_thread_step(product_store, turn.thread_id)
        return TurnResult(
            run_id=run_id,
            thread_id=turn.thread_id,
            output=output,
            output_type=turn.output_type,
            messages=messages,
            usage=usage,
            run_metadata=metadata,
        )
    except DBOSWorkflowCancelledError as error:
        await _record_cancel(
            product_store,
            run_id,
            metadata=_run_metadata(
                turn,
                counter=request_counter,
            ),
            usage=await usage_so_far(step_store, run_id),
            error=workflow_cancelled_error(error),
        )
        raise
    except Exception as error:
        metadata = _run_metadata(
            turn,
            counter=request_counter,
        )
        await _record_failure(
            product_store,
            run_id,
            metadata,
            usage=await usage_so_far(step_store, run_id),
            error=exception_error(error),
        )
        raise
    except BaseExceptionGroup as group:
        # pydantic-ai joins parallel tool tasks. Two cancellations at once reach
        # this function as one group, not as one cancellation.
        cancelled = _cancel_leaf(group)
        if cancelled is None:
            raise
        await _record_cancel(
            product_store,
            run_id,
            metadata=_run_metadata(
                turn,
                counter=request_counter,
            ),
            usage=await usage_so_far(step_store, run_id),
            error=workflow_cancelled_error(cancelled),
        )
        raise DBOSWorkflowCancelledError(str(cancelled)) from group


# -- harness turn --------------------------------------------------------------
#
# A harness turn runs one host program (Claude Code, Codex, or Pi) as one DBOS
# step. It builds no agent and reads no thread history (ADR 0003, decision D14).


class HarnessFailed(Exception):
    """The host run ended without a result. ``kind`` is a ``FAIL_*`` name of the runner."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind

    @property
    def reason(self) -> str:
        if self.kind == FAIL_TIMEOUT:
            return "deadline_exceeded"
        return "harness_interrupted" if self.kind == FAIL_INTERRUPTED else "exception"


def harness_error(error: HarnessFailed) -> dict[str, Any]:
    """Return the ``run.error`` value for a host run that failed."""
    return RunError(reason=error.reason, type=type(error).__name__, message=_error_text(error)).model_dump(mode="json")


async def _publish_final_text(run_id: str, text: str) -> None:
    """Send the final message of the host as one text delta frame."""
    handler = _runtime.event_stream_handler if _runtime is not None else None
    if handler is None:
        return

    async def events() -> Any:
        yield PartDeltaEvent(index=0, delta=TextPartDelta(content_delta=text))

    await handler(SimpleNamespace(run_id=run_id, run_step=1), events())  # ty: ignore[invalid-argument-type]


HARNESS_EFFECT = "harness.exec"
"""The name and the call id of the effect record of a host run. A run has at most one."""


async def _write_effect(
    store: StepStore, run_id: str, plan: HarnessPlan, status: str, started_at: datetime, **summary: Any
) -> None:
    await store.record_tool_effect(
        ToolEffectRecord(
            tool_call_id=HARNESS_EFFECT,
            tool_name=HARNESS_EFFECT,
            run_id=run_id,
            status=status,  # ty: ignore[invalid-argument-type]
            started_at=started_at,
            ended_at=None if status == "started" else datetime.now(UTC),
            effect_summary=json.dumps({"host": plan.host, "cwd": plan.cwd, **summary}, sort_keys=True),
        )
    )


def _interrupted_outcome(plan: HarnessPlan, run_id: str, schema: dict[str, Any] | None) -> HarnessOutcome:
    """Return the outcome of a step that DBOS ran again after the host had started."""
    message = (
        "the daemon stopped while the host ran, so the daemon did not start the host again; "
        f"the host may have changed files in {plan.cwd}"
    )
    return HarnessOutcome(
        argv=recorded_argv(plan, run_id=run_id, schema=schema),
        native_session_id=session_id_for(run_id) if plan.host in ("claude", "pi") else None,
        failure=HarnessFailure(kind=FAIL_INTERRUPTED, message=message),
    )


@DBOS.step(name="agentman.harness_exec", preemptible=True)
async def _harness_exec_step(
    plan: dict[str, Any],
    *,
    run_id: str,
    instructions: str | None,
    prompt: str,
    output_schema: dict[str, Any] | None,
    step_store: StepStore,
) -> dict[str, Any]:
    """Run the host once. The outcome is the step result, so DBOS records it.

    DBOS cancels this step when the workflow is cancelled, and ``run_host`` stops
    the process group when its task is cancelled.

    The step records the effect ``harness.exec`` as ``started`` before the host
    starts. It ends the effect as ``completed`` or ``failed``. DBOS runs this body
    again after a restart in the middle of the host run. The step then finds the
    effect and returns an ``interrupted`` outcome. It never starts the host twice,
    because the host may have changed files. The effect stays ``started``, so
    ``status`` lists it.
    """
    parsed = HarnessPlan.model_validate(plan)
    if await step_store.get_tool_effect(run_id=run_id, tool_call_id=HARNESS_EFFECT) is not None:
        return _interrupted_outcome(parsed, run_id, output_schema).model_dump(mode="json")
    started_at = datetime.now(UTC)
    await _write_effect(step_store, run_id, parsed, "started", started_at)
    processes = _runtime.processes if _runtime is not None else None

    def track(pgid: int) -> None:
        if processes is not None:
            processes.add(run_id, HARNESS_EFFECT, pgid)

    def untrack(pgid: int) -> None:
        # A group that survived SIGKILL stays in the map. The daemon reports it on a cancel.
        if processes is not None and not group_alive(pgid):
            processes.remove(run_id, HARNESS_EFFECT)

    try:
        outcome = await execute_harness(
            parsed,
            run_id=run_id,
            instructions=instructions,
            prompt=prompt,
            output_schema=output_schema,
            environ=os.environ,
            router_key_env=_runtime.router_key_env if _runtime is not None else None,
            publish=lambda text: _publish_final_text(run_id, text),
            on_start=track,
            on_end=untrack,
        )
    except BaseException:
        # A cancel or an error. The host is gone, because the runner stopped its group.
        with suppress(Exception):
            await _write_effect(step_store, run_id, parsed, "failed", started_at)
        raise
    try:
        status = "failed" if outcome.failure is not None else "completed"
        await _write_effect(step_store, run_id, parsed, status, started_at, exit_code=outcome.exit_code)
    except Exception:
        # The effect stays ``started``. That is the safe state.
        logger.exception("could not finish the harness.exec effect of run %s", run_id)
    return outcome.model_dump(mode="json")


def _harness_usage(outcome: HarnessOutcome | None) -> dict[str, Any] | None:
    """Return the usage the host reported, or ``None``. The daemon never guesses a count."""
    if outcome is None or outcome.usage is None:
        return None
    return _usage_dict(
        RunUsage(
            requests=1,
            input_tokens=outcome.usage.get("input", 0),
            output_tokens=outcome.usage.get("output", 0),
            cache_read_tokens=outcome.usage.get("cache_read", 0),
            cache_write_tokens=outcome.usage.get("cache_write", 0),
        )
    )


def _harness_metadata(
    turn: Turn,
    plan: HarnessPlan,
    outcome: HarnessOutcome | None,
    *,
    run_id: str,
    atuin_thread_id: str | None = None,
) -> dict[str, Any]:
    """Return the run metadata of a harness turn. Without an outcome it describes the planned run."""
    record = HarnessRecord(
        backend=plan.host,
        host_version=plan.host_version,
        argv=outcome.argv if outcome is not None else recorded_argv(plan, run_id=run_id, schema=turn.output_schema),
        cwd=plan.cwd,
        mode=plan.mode,
        exit_code=outcome.exit_code if outcome is not None else None,
        duration_ms=outcome.duration_ms if outcome is not None else None,
        native_session_id=outcome.native_session_id if outcome is not None else None,
        atuin_thread_id=atuin_thread_id,
        timed_out=outcome.timed_out if outcome is not None else False,
        reported_cost_usd=outcome.cost_usd if outcome is not None else None,
    )
    return RunMetadata(
        provider_fallback=False,
        logical_turn_count=1,
        physical_model_request_count=None,
        chat_requests=None,
        harness=record,
    ).model_dump(mode="json")


def _harness_messages(
    turn: Turn, plan: HarnessPlan, outcome: HarnessOutcome, *, run_id: str, text: str
) -> list[dict[str, Any]]:
    """Return one synthetic request and response pair, so ``show`` and thread history work unchanged."""
    usage = outcome.usage or {}
    request = ModelRequest(parts=[UserPromptPart(content=text)], run_id=run_id, conversation_id=turn.thread_id)
    response = ModelResponse(
        parts=[TextPart(content=outcome.final_text or "")],
        usage=RequestUsage(
            input_tokens=usage.get("input", 0),
            output_tokens=usage.get("output", 0),
            cache_read_tokens=usage.get("cache_read", 0),
            cache_write_tokens=usage.get("cache_write", 0),
        ),
        model_name=plan.host_model,
        provider_name=f"harness:{plan.host}",
        provider_response_id=outcome.native_session_id,
        finish_reason="stop",
        run_id=run_id,
        conversation_id=turn.thread_id,
    )
    return ModelMessagesTypeAdapter.dump_python([request, response], mode="json")


async def run_harness_turn(
    turn: Turn,
    *,
    step_store: StepStore,
    product_store: ProductStore,
    run_id: str,
) -> TurnResult:
    """Run one turn on a harness host and record it.

    The record has one synthetic request and response pair, the usage when the
    host reports it, and the ``harness`` object in the run metadata.
    """
    assert turn.harness is not None
    plan = HarnessPlan.model_validate(turn.harness)
    instructions = agent_instructions(turn.agent_spec)
    await _create_run_step(
        product_store,
        run_id=run_id,
        thread_id=turn.thread_id,
        workspace=turn.workspace,
        agent=turn.agent_name or "",
        model=turn.model,
        prompt=turn.prompt,
        run_metadata=_harness_metadata(turn, plan, None, run_id=run_id),
        caller_metadata=turn.metadata or {},
    )
    outcome: HarnessOutcome | None = None
    atuin_id: str | None = None
    try:
        outcome = HarnessOutcome.model_validate(
            await _harness_exec_step(
                turn.harness,
                run_id=run_id,
                instructions=instructions,
                prompt=turn.prompt,
                output_schema=turn.output_schema,
                step_store=step_store,
            )
        )
        if outcome.native_session_id is not None:
            atuin_id = await find_atuin_thread_id(outcome.native_session_id, environ=os.environ)
        if outcome.failure is not None:
            raise HarnessFailed(outcome.failure.kind, outcome.failure.message)
        metadata = _harness_metadata(turn, plan, outcome, run_id=run_id, atuin_thread_id=atuin_id)
        messages = _harness_messages(
            turn,
            plan,
            outcome,
            run_id=run_id,
            text=host_prompt(plan.host, instructions, turn.prompt, turn.output_schema),
        )
        usage = _harness_usage(outcome)
        output = _jsonable(outcome.output)
        await _update_run_step(
            product_store,
            run_id,
            {
                "status": RUN_COMPLETED,
                "output_json": output,
                "output_type": turn.output_type,
                "messages_json": messages,
                "usage": usage,
                "run_metadata": metadata,
            },
        )
        await _touch_thread_step(product_store, turn.thread_id)
        return TurnResult(
            run_id=run_id,
            thread_id=turn.thread_id,
            output=output,
            output_type=turn.output_type,
            messages=messages,
            usage=usage,
            run_metadata=metadata,
        )
    except DBOSWorkflowCancelledError as error:
        await _record_cancel(
            product_store,
            run_id,
            metadata=_harness_metadata(turn, plan, outcome, run_id=run_id, atuin_thread_id=atuin_id),
            usage=None,
            error=workflow_cancelled_error(error),
        )
        raise
    except Exception as error:
        await _record_failure(
            product_store,
            run_id,
            _harness_metadata(turn, plan, outcome, run_id=run_id, atuin_thread_id=atuin_id),
            usage=_harness_usage(outcome),
            error=harness_error(error) if isinstance(error, HarnessFailed) else exception_error(error),
        )
        raise


def _run_metadata(turn: Turn, *, counter: TransportRequestCounter | None) -> dict[str, Any]:
    effective_retries = None
    if turn.model.startswith(MODEL_PREFIX):
        effective_retries = (
            turn.max_transport_retries if turn.max_transport_retries is not None else DEFAULT_MAX_TRANSPORT_RETRIES
        )
    return RunMetadata(
        requested_max_transport_retries=turn.max_transport_retries,
        effective_max_transport_retries=effective_retries,
        provider_fallback=False,
        logical_turn_count=1,
        physical_model_request_count=counter.count if counter is not None else None,
        chat_requests=list(counter.requests) if counter is not None else None,
    ).model_dump(mode="json", exclude={"harness"})


async def load_history(
    step_store: StepStore,
    product_store: ProductStore,
    thread_id: str,
    *,
    exclude_run_id: str | None = None,
) -> list[ModelMessage] | None:
    """Load a thread's history, preferring the harness snapshot.

    The snapshot is the record harness itself maintains. ``messages_json`` on the
    product run is only a fallback for a thread whose runs produced no snapshot.

    ``exclude_run_id`` keeps the current run's own snapshot out of its history.
    pydantic-ai raises ``UserError`` when a ``run_id`` already appears on
    ``message_history``, and a replayed body must not feed itself back in.
    """
    # A harness turn has no snapshot. Its synthetic messages are the newest history.
    latest = [prior for prior in await product_store.list_runs(thread_id=thread_id) if prior.id != exclude_run_id]
    if latest and latest[-1].model.startswith("harness:") and latest[-1].messages_json:
        return ModelMessagesTypeAdapter.validate_python(latest[-1].messages_json)
    records = await step_store.list_runs(conversation_id=thread_id)
    for record in reversed(records):
        if exclude_run_id is not None and record.run_id == exclude_run_id:
            continue
        try:
            return await continue_run(step_store, run_id=record.run_id)
        except LookupError:
            continue
    runs = await product_store.list_runs(thread_id=thread_id)
    for prior in reversed(runs):
        if exclude_run_id is not None and prior.id == exclude_run_id:
            continue
        if prior.messages_json:
            return ModelMessagesTypeAdapter.validate_python(prior.messages_json)
    return None


@DBOS.workflow()
async def execute(turn: Turn) -> TurnResult:
    """Run one turn as a DBOS workflow.

    The workflow id is the run id. No queue, no lock, no shared connection.
    """
    if _runtime is None:
        raise RuntimeError("runtime is not configured; call configure_runtime() first")
    run_id = DBOS.workflow_id
    if not run_id:
        raise RuntimeError("execute() ran outside a DBOS workflow")
    return await run_turn(
        turn,
        step_store=_runtime.step_store,
        product_store=_runtime.product_store,
        run_id=run_id,
        event_stream_handler=_runtime.event_stream_handler,
    )


def _usage_dict(usage: Any) -> dict[str, Any] | None:
    if usage is None:
        return None
    if isinstance(usage, BaseModel):
        return usage.model_dump(mode="json")
    if is_dataclass(usage) and not isinstance(usage, type):
        return asdict(usage)
    return None


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_jsonable(item) for item in value]
    return str(value)


__all__ = [
    "Runtime",
    "ProductStore",
    "Turn",
    "TurnResult",
    "agent_for_turn",
    "configure_runtime",
    "exception_error",
    "HarnessFailed",
    "execute",
    "harness_error",
    "load_history",
    "reset_agent_cache",
    "run_harness_turn",
    "run_turn",
    "runtime_configured",
    "usage_so_far",
]
