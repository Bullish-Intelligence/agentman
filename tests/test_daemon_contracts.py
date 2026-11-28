"""Focused daemon tests for resume, model, and stream boundaries."""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from dbos._context import get_local_dbos_context
from dbos._error import DBOSAwaitedWorkflowCancelledError
from inferference import ConstraintKind, ModelInfo
from pydantic import ValidationError
from pydantic_ai_harness.step_persistence import ToolEffectRecord
from pydantic_ai_harness.step_persistence.recovery import RecoveryInspection

import agentman.daemon as daemon
from agentman.config import Config, Value
from agentman.daemon import AgentmanApp, _HttpError
from agentman.harness import HarnessHosts
from agentman.persistence.store import RUN_ACTIVE, RUN_TERMINAL, Run, Thread
from agentman.protocol import CAPABILITIES, PROTOCOL_VERSION, ErrorResponse, StreamEnvelope, TurnRequest


def _app() -> AgentmanApp:
    app = AgentmanApp(
        Config(
            agent=Value(None, "default"),
            model=Value(None, "default"),
            database_url=Value("postgresql://unused", "test"),
            socket=Value("/tmp/agentman-test.sock", "test"),
            router_url=Value("http://router.test/v1", "test"),
        )
    )
    # No host program: the result does not depend on the programs of the machine.
    app.hosts = HarnessHosts({}, environ={"PATH": ""})
    return app


async def _wait_forever_receive() -> dict[str, Any]:
    await asyncio.Future()
    raise AssertionError("the receive task should be cancelled")


def _run(
    workspace: str,
    status: str = "running",
    error: dict[str, Any] | None = None,
) -> Run:
    now = datetime.now(UTC)
    return Run(
        id="run-1",
        thread_id="thread-1",
        workspace=workspace,
        agent="reviewer",
        model="mock:model",
        status=status,
        prompt="review",
        output_json=None,
        output_type=None,
        messages_json=None,
        usage=None,
        created_at=now,
        updated_at=now,
        error=error,
    )


class _Store:
    def __init__(self, run: Run | None = None) -> None:
        self.run = run

    async def get_run(self, run_id: str) -> Run | None:
        return self.run if self.run is not None and run_id == self.run.id else None

    async def get_thread(self, thread_id: str) -> object:
        return SimpleNamespace(id=thread_id)


class _CancelStore(_Store):
    """A store with a run row. ``hidden`` hides the row until the workflow starts.

    The real workflow writes the row in its first step, so a new run has none
    when the daemon checks for a duplicate id.
    """

    def __init__(self, run: Run, *, hidden: bool = False) -> None:
        super().__init__(run)
        self.updates: list[dict[str, Any]] = []
        self.statuses: list[str] = []
        self.hidden = hidden

    def reveal(self) -> None:
        self.hidden = False

    async def get_run(self, run_id: str) -> Run | None:
        if self.hidden:
            return None
        return self.run if self.run is not None and self.run.id == run_id else None

    async def update_run(self, run_id: str, **fields: Any) -> None:
        assert self.run is not None and self.run.id == run_id
        self.updates.append(dict(fields))
        self.run = replace(self.run, **fields)

    async def finish_run(self, run_id: str, *, only_from: frozenset[str] = RUN_ACTIVE, **fields: Any) -> bool:
        assert self.run is not None and self.run.id == run_id
        assert fields["status"] in RUN_TERMINAL
        if self.run.status not in only_from:
            return False
        self.updates.append(dict(fields))
        self.run = replace(self.run, **fields)
        return True

    async def request_cancel(self, run_id: str, *, error: dict[str, Any]) -> bool:
        assert self.run is not None and self.run.id == run_id
        if self.run.status != "running":
            return False
        self.statuses.append("cancel_requested")
        self.run = replace(self.run, status="cancel_requested", error=error)
        return True

    async def reopen_run(self, run_id: str) -> bool:
        assert self.run is not None and self.run.id == run_id
        if self.run.status != "cancel_requested":
            return False
        self.statuses.append("running")
        self.run = replace(self.run, status="running", error=None)
        return True

    async def list_runs_by_status(self, status: str) -> list[Run]:
        return [self.run] if self.run is not None and self.run.status == status else []


def _dbos(
    *,
    workflow_status: str | None = "CANCELLED",
    cancelled: list[str] | None = None,
    resumed: list[str] | None = None,
    handle: Any = None,
    cancel_error: Exception | None = None,
) -> type:
    """Build a stand-in for the ``DBOS`` class that records its calls."""

    class _DBOS:
        @staticmethod
        async def cancel_workflow_async(run_id: str) -> None:
            if cancelled is not None:
                cancelled.append(run_id)
            if cancel_error is not None:
                raise cancel_error

        @staticmethod
        async def get_workflow_status_async(run_id: str) -> SimpleNamespace | None:
            return None if workflow_status is None else SimpleNamespace(status=workflow_status)

        @staticmethod
        async def resume_workflow_async(run_id: str) -> Any:
            if resumed is not None:
                resumed.append(run_id)
            return handle

    return _DBOS


class _EmptyStepStore:
    async def latest_snapshot(self, *, run_id: str, include_interrupted: bool) -> None:
        return None


class _Journal:
    def __init__(self, effects: tuple[ToolEffectRecord, ...] = ()) -> None:
        self.effects = effects

    async def recovery(self, *, run_id: str) -> RecoveryInspection:
        return RecoveryInspection(
            latest=None,
            settled=None,
            unresolved=self.effects,
            completed_tools=(),
            failed_tools=(),
        )


def _effect(summary: str | None) -> ToolEffectRecord:
    return ToolEffectRecord(
        run_id="run-1",
        tool_call_id="call-1",
        tool_name="write_file",
        status="started",
        effect_summary=summary,
    )


@pytest.mark.parametrize(
    ("run", "workspace", "effects", "expected"),
    [
        (None, "/repo", (), "not an agentman run"),
        (_run("/repo", "completed"), "/repo", (), "already terminal"),
        (_run("/missing"), "/missing", (), "workspace does not exist"),
        (_run("/repo"), "/repo", (_effect(None),), "unknown_after_crash"),
        (_run("/stored"), "/requested", (), "different workspace"),
    ],
)
def test_resume_api_refusals_use_http_409(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    run: Run | None,
    workspace: str,
    effects: tuple[ToolEffectRecord, ...],
    expected: str,
) -> None:
    if expected == "workspace does not exist":
        run = _run(str(tmp_path / "gone"))
        workspace = run.workspace
    if expected == "unknown_after_crash":
        run = _run(str(tmp_path))
        workspace = run.workspace
    if run is None:
        store = _Store()
    elif expected == "different workspace":
        store = _Store(run)
    else:
        store = _Store(run)

    app = _app()
    app.store = cast(Any, store)
    app.journal = cast(Any, _Journal(effects))
    monkeypatch.setattr(daemon, "DBOS", _dbos(workflow_status="PENDING"))

    async def exercise() -> None:
        async def send(_: Any) -> None:
            raise AssertionError("a refused resume must not send a success response")

        payload = json.dumps({"workspace": workspace, "run_id": "run-1"}).encode()
        with pytest.raises(_HttpError, match=expected) as error:
            await app._handle_resume(payload, send)
        assert error.value.status == 409
        if expected == "different workspace":
            assert "/stored" not in error.value.message
            assert "/requested" not in error.value.message

    asyncio.run(exercise())


def test_resume_api_reconciles_file_evidence_before_dbos(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    target = tmp_path / "file.txt"
    target.write_text("after")
    summary = json.dumps(
        {
            "path": str(target),
            "pre_image": hashlib.sha256(b"before").hexdigest(),
            "post_image": hashlib.sha256(b"after").hexdigest(),
        }
    )
    app = _app()
    app.store = cast(Any, _Store(_run(str(tmp_path))))
    app.journal = cast(Any, _Journal((_effect(summary),)))
    resumed: list[str] = []

    class _Handle:
        async def get_result(self) -> None:
            return None

    monkeypatch.setattr(daemon, "DBOS", _dbos(workflow_status="PENDING", resumed=resumed, handle=_Handle()))

    async def exercise() -> list[dict[str, Any]]:
        sent: list[dict[str, Any]] = []

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        await app._handle_resume(
            json.dumps({"workspace": str(tmp_path), "run_id": "run-1"}).encode(),
            send,
        )
        return sent

    sent = asyncio.run(exercise())
    assert resumed == ["run-1"]
    assert sent[0]["status"] == 200
    assert json.loads(sent[1]["body"]) == {"run_id": "run-1"}


class _Capabilities:
    def __init__(self, *, models: tuple[str, ...] = ("resident",), schema: bool = True) -> None:
        self.models = {name: ModelInfo(name=name, n_ctx=8192) for name in models}
        self.schema = schema

    def supports(self, kind: ConstraintKind) -> bool:
        return self.schema and kind == ConstraintKind.SCHEMA

    def resolve_model_field(self, reference: str) -> str:
        if reference == "alias":
            return "resident"
        if reference in self.models:
            return reference
        raise ValueError(f"unknown model {reference!r}")

    def model(self, name: str) -> ModelInfo | None:
        return self.models.get(name)


def _turn_request(
    *,
    model: str = "inferference:alias",
    schema: dict[str, Any] | None = None,
    max_transport_retries: int | None = None,
    run_id: str | None = "run-1",
) -> TurnRequest:
    return TurnRequest(
        workspace="/repo",
        thread_id="thread-1",
        model=model,
        prompt="hello",
        output_schema=schema,
        max_transport_retries=max_transport_retries,
        run_id=run_id,
    )


def _frames_after_run_started(sent: list[dict[str, Any]]) -> list[str]:
    """Return the SSE frames after the first one, which must be ``run_started``."""
    frames = [message["body"].decode() for message in sent if message.get("more_body")]
    assert frames[0].startswith("event: run_started\n")
    return frames[1:]


def _types_without_run_started(sent: list[dict[str, Any]]) -> list[str]:
    """Return the ASGI message types, without the ``run_started`` frame.

    A disconnect can come before or after the daemon sends that frame.
    """
    return [message["type"] for message in sent if not message.get("body", b"").startswith(b"event: run_started\n")]


def test_turn_request_rejects_negative_transport_retries() -> None:
    with pytest.raises(ValidationError):
        _turn_request(max_transport_retries=-1)


def test_daemon_resolves_model_alias_and_context_window(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app()
    capabilities = _Capabilities()

    async def get_capabilities() -> _Capabilities:
        return capabilities

    monkeypatch.setattr(app, "_capabilities", get_capabilities)
    model, router_url, n_ctx = asyncio.run(app._resolve_turn_model(_turn_request(schema={"type": "object"})))

    assert model == "inferference:resident"
    assert router_url == "http://router.test/v1"
    assert n_ctx == 8192


def test_unsupported_transport_retry_limit_fails_before_workflow_or_capability_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app()
    app.store = cast(Any, _Store())
    started: list[object] = []

    async def fail_capabilities() -> object:
        raise AssertionError("an unsupported provider must fail before model resolution")

    class _DBOS:
        @staticmethod
        async def start_workflow_async(*args: object) -> object:
            started.append(args)
            raise AssertionError("an unsupported provider must fail before a workflow starts")

    monkeypatch.setattr(app, "_capabilities", fail_capabilities)
    monkeypatch.setattr(daemon, "DBOS", _DBOS)

    async def exercise() -> None:
        async def send(_: Any) -> None:
            raise AssertionError("the rejected request must not start an SSE response")

        request = _turn_request(model="anthropic:claude", max_transport_retries=0)
        with pytest.raises(_HttpError, match="cannot enforce `max_transport_retries`") as error:
            await app._handle_turn(request.model_dump_json().encode(), _wait_forever_receive, send)
        assert error.value.status == 422

    asyncio.run(exercise())
    assert started == []


@pytest.mark.parametrize(
    ("turn_request", "capabilities", "expected"),
    [
        (_turn_request(model="inferference:missing"), _Capabilities(), "unknown model"),
        (
            _turn_request(schema={"type": "object"}),
            _Capabilities(schema=False),
            "SCHEMA constraint",
        ),
    ],
)
def test_daemon_rejects_unknown_models_and_unenforced_typed_output(
    turn_request: TurnRequest,
    capabilities: _Capabilities,
    expected: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app()

    async def get_capabilities() -> _Capabilities:
        return capabilities

    monkeypatch.setattr(app, "_capabilities", get_capabilities)
    with pytest.raises(_HttpError, match=expected) as error:
        asyncio.run(app._resolve_turn_model(turn_request))
    assert error.value.status == 422


def test_default_string_inferference_turn_does_not_require_schema_capability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app()

    async def get_capabilities() -> _Capabilities:
        return _Capabilities(schema=False)

    monkeypatch.setattr(app, "_capabilities", get_capabilities)
    resolved = asyncio.run(app._resolve_turn_model(_turn_request(schema=None)))
    assert resolved == ("inferference:resident", "http://router.test/v1", 8192)


def test_capabilities_resolve_router_for_a_repository_model(monkeypatch: pytest.MonkeyPatch) -> None:
    import inferference

    app = _app()
    app.router_url = None
    clients: list[str] = []

    class _Client:
        def __init__(self, url: str, *, api_key: str | None = None) -> None:
            clients.append(url)

        async def capabilities(self) -> _Capabilities:
            return _Capabilities()

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(inferference, "resolve_router_url", lambda: "http://resolved.test/v1")
    monkeypatch.setattr(daemon, "InferferenceClient", _Client)
    asyncio.run(app._capabilities())
    assert app.router_url == "http://resolved.test/v1"
    assert clients == ["http://resolved.test/v1"]


class _KeyClient:
    keys: list[str | None] = []

    def __init__(self, url: str, *, api_key: str | None = None) -> None:
        self.keys.append(api_key)

    async def capabilities(self) -> _Capabilities:
        return _Capabilities()

    async def aclose(self) -> None:
        return None


def test_capabilities_send_the_key_from_the_default_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    _KeyClient.keys = []
    monkeypatch.setenv("OPENAI_API_KEY", "secret-default")
    monkeypatch.setattr(daemon, "InferferenceClient", _KeyClient)
    asyncio.run(_app()._capabilities())
    assert _KeyClient.keys == ["secret-default"]


def test_capabilities_send_the_key_from_the_configured_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    _KeyClient.keys = []
    monkeypatch.setenv("OPENAI_API_KEY", "wrong")
    monkeypatch.setenv("MY_ROUTER_KEY", "secret-named")
    monkeypatch.setattr(daemon, "InferferenceClient", _KeyClient)
    app = _app()
    app.config = replace(app.config, router_key_env=Value("MY_ROUTER_KEY", "test"))
    asyncio.run(app._capabilities())
    assert _KeyClient.keys == ["secret-named"]


def test_capabilities_send_no_key_when_the_variable_is_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    _KeyClient.keys = []
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(daemon, "InferferenceClient", _KeyClient)
    asyncio.run(_app()._capabilities())
    assert _KeyClient.keys == [None]


def test_the_key_never_reaches_the_log_or_the_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    class _Failing(_KeyClient):
        async def capabilities(self) -> _Capabilities:
            raise RuntimeError("router said no")

    monkeypatch.setenv("OPENAI_API_KEY", "secret-leak-check")
    monkeypatch.setattr(daemon, "InferferenceClient", _Failing)
    app = _app()
    with caplog.at_level("DEBUG"), pytest.raises(_HttpError) as error:
        asyncio.run(app._resolve_turn_model(_turn_request(schema=None)))
    assert "secret-leak-check" not in str(error.value)
    assert "secret-leak-check" not in caplog.text
    assert "secret-leak-check" not in repr(app.config)


def test_failed_workflow_emits_terminal_error_without_exception_details(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app()
    app.store = cast(Any, _Store())

    class _Handle:
        def get_workflow_id(self) -> str:
            return "run-1"

        async def get_result(self) -> object:
            raise RuntimeError("private model response")

    class _DBOS:
        @staticmethod
        async def get_workflow_status_async(run_id: str) -> None:
            return None

        @staticmethod
        async def start_workflow_async(*_: object) -> _Handle:
            return _Handle()

    monkeypatch.setattr(daemon, "DBOS", _DBOS)
    sent: list[dict[str, Any]] = []

    async def exercise() -> None:
        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        await app._handle_turn(
            _turn_request(model="mock:model").model_dump_json().encode(), _wait_forever_receive, send
        )

    asyncio.run(exercise())
    frames = _frames_after_run_started(sent)
    assert len(frames) == 1
    assert "event: turn_error" in frames[0]
    assert '"final":true' in frames[0]
    assert "inspect the durable run record" in frames[0]
    assert "private model response" not in frames[0]


def test_turn_handler_cancels_the_run_on_disconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app()
    store = _CancelStore(_run("/repo"), hidden=True)
    app.store = cast(Any, store)
    app.step_store = cast(Any, _EmptyStepStore())
    cancelled: list[str] = []
    cancellation_requested = asyncio.Event()
    started = False

    class _Handle:
        def get_workflow_id(self) -> str:
            return "run-1"

        async def get_result(self) -> object:
            await cancellation_requested.wait()
            raise DBOSAwaitedWorkflowCancelledError("run-1")

    class _DBOS:
        @staticmethod
        async def start_workflow_async(*_: object) -> _Handle:
            nonlocal started
            started = True
            store.reveal()
            return _Handle()

        @staticmethod
        async def cancel_workflow_async(run_id: str) -> None:
            cancelled.append(run_id)
            cancellation_requested.set()

        @staticmethod
        async def get_workflow_status_async(run_id: str) -> SimpleNamespace | None:
            return SimpleNamespace(status="CANCELLED") if started else None

    monkeypatch.setattr(daemon, "DBOS", _DBOS)
    sent: list[dict[str, Any]] = []
    disconnected = False

    async def exercise() -> None:
        nonlocal disconnected
        request = _turn_request(model="mock:model")
        messages = iter(
            (
                {"type": "http.request", "body": request.model_dump_json().encode(), "more_body": False},
                {"type": "http.disconnect"},
            )
        )

        async def receive() -> dict[str, Any]:
            nonlocal disconnected
            message = next(messages)
            if message["type"] == "http.disconnect":
                disconnected = True
            return message

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        await app._http({"method": "POST", "path": "/v1/turns", "query_string": b""}, receive, send)

    asyncio.run(exercise())
    assert cancelled == ["run-1"]
    assert disconnected
    assert store.run.status == "cancelled"
    assert store.run.error == {"reason": "client_disconnected", "type": None, "message": None}
    assert store.updates[0]["usage"]["requests"] == 0
    assert _types_without_run_started(sent) == ["http.response.start"]
    assert app.registry._queues == {}


def test_turn_handler_sends_turn_error_with_the_cancel_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app()
    store = _CancelStore(
        _run(
            workspace="/repo",
            status="cancelled",
            error={"reason": "cancel_requested", "type": None, "message": None},
        ),
        hidden=True,
    )
    app.store = cast(Any, store)

    class _Handle:
        def get_workflow_id(self) -> str:
            return "run-1"

        async def get_result(self) -> object:
            raise DBOSAwaitedWorkflowCancelledError("run-1")

    class _DBOS:
        @staticmethod
        async def get_workflow_status_async(run_id: str) -> None:
            return None

        @staticmethod
        async def start_workflow_async(*_: object) -> _Handle:
            store.reveal()
            return _Handle()

    monkeypatch.setattr(daemon, "DBOS", _DBOS)
    sent: list[dict[str, Any]] = []

    async def exercise() -> None:
        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        await app._handle_turn(
            _turn_request(model="mock:model").model_dump_json().encode(), _wait_forever_receive, send
        )

    asyncio.run(exercise())
    frames = _frames_after_run_started(sent)
    assert len(frames) == 1
    assert "event: turn_error" in frames[0]
    assert '"error":"turn cancelled"' in frames[0]
    assert '"reason":"cancel_requested"' in frames[0]
    assert '"run_id":"run-1"' in frames[0]
    assert '"final":true' in frames[0]


def test_health_lists_cancel_capability() -> None:
    app = _app()
    sent: list[dict[str, Any]] = []

    async def exercise() -> None:
        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        await app._route("GET", "/v1/health", {}, b"", _wait_forever_receive, send)

    asyncio.run(exercise())
    payload = json.loads(sent[-1]["body"])
    assert payload["capabilities"] == list(CAPABILITIES)
    assert "cancel" in payload["capabilities"]
    assert "thread-choice" in payload["capabilities"]
    assert payload["protocol"] == PROTOCOL_VERSION


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/v1/turns", {"workspace": "/repo", "thread_id": "t", "model": "m", "prompt": "p", "unknown": 1}),
        ("/v1/turns", {"workspace": "/repo", "thread_id": "t", "model": "m", "prompt": 7}),
        ("/v1/turns", {"workspace": "/repo"}),
        ("/v1/turns", {"workspace": "/repo", "model": "m", "prompt": "p"}),
        ("/v1/turns", {"workspace": "/repo", "thread_id": "t", "thread": "new", "model": "m", "prompt": "p"}),
        ("/v1/turns", {"workspace": "/repo", "thread": "other", "model": "m", "prompt": "p"}),
        ("/v1/threads", {"workspace": "/repo", "unknown": 1}),
        ("/v1/threads/resolve", {"workspace": "/repo", "name": 3}),
        ("/v1/status", {"workspace": "/repo", "unknown": 1}),
        ("/v1/resume", {"workspace": "/repo", "run_id": "r", "unknown": 1}),
        ("/v1/runs/run-1/cancel", {"workspace": "/repo", "unknown": 1}),
    ],
)
def test_invalid_request_bodies_return_422_with_an_error_response(path: str, body: dict[str, Any]) -> None:
    app = _app()
    sent: list[dict[str, Any]] = []

    async def exercise() -> None:
        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": json.dumps(body).encode(), "more_body": False}

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        await app._http({"method": "POST", "path": path, "query_string": b""}, receive, send)

    asyncio.run(exercise())
    assert sent[0]["status"] == 422
    error = ErrorResponse.model_validate_json(sent[1]["body"])
    assert error.error == "invalid request body"
    assert error.detail


class _ThreadStore(_Store):
    """A store that keeps the threads the daemon creates."""

    def __init__(self) -> None:
        super().__init__()
        self.threads: dict[str, Thread] = {}

    async def get_thread(self, thread_id: str) -> Thread | None:
        return self.threads.get(thread_id)

    async def create_thread(self, *, workspace: str, name: str | None = None, ephemeral: bool = False) -> Thread:
        now = datetime.now(UTC)
        thread = Thread(
            id=f"thread-{len(self.threads) + 1}",
            workspace=workspace,
            name=name or "",
            created_at=now,
            updated_at=now,
            ephemeral=ephemeral,
        )
        self.threads[thread.id] = thread
        return thread

    async def list_threads(self, *, workspace: str, include_ephemeral: bool = False) -> list[Thread]:
        return [
            thread
            for thread in self.threads.values()
            if thread.workspace == workspace and (include_ephemeral or not thread.ephemeral)
        ]

    async def list_runs(self, *, thread_id: str) -> list[Run]:
        return []


def _fresh_thread_request(thread: str, *, run_id: str | None = "run-1", model: str = "mock:model") -> TurnRequest:
    return TurnRequest(workspace="/repo", thread=thread, model=model, prompt="hello", run_id=run_id)  # ty: ignore[invalid-argument-type]


def _drive_turn(
    app: AgentmanApp, monkeypatch: pytest.MonkeyPatch, request: TurnRequest, started: list[Any] | None = None
) -> list[dict[str, Any]]:
    """Run ``_handle_turn`` with a workflow that returns at once. Return the sent messages."""

    class _Handle:
        async def get_result(self) -> SimpleNamespace:
            return SimpleNamespace(
                run_id=request.run_id,
                thread_id=started[0].thread_id if started else "",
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
            assert started is not None
            started.append(turn)
            return _Handle()

    monkeypatch.setattr(daemon, "DBOS", _DBOS)
    sent: list[dict[str, Any]] = []

    async def exercise() -> None:
        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        await app._handle_turn(request.model_dump_json().encode(), _wait_forever_receive, send)

    asyncio.run(exercise())
    return sent


def _data(frame: str) -> dict[str, Any]:
    return json.loads(next(line for line in frame.splitlines() if line.startswith("data: "))[len("data: ") :])


@pytest.mark.parametrize(("choice", "ephemeral"), [("new", False), ("ephemeral", True)])
def test_a_thread_choice_creates_the_thread_in_the_request_workspace(
    monkeypatch: pytest.MonkeyPatch, choice: str, ephemeral: bool
) -> None:
    app = _app()
    store = _ThreadStore()
    app.store = cast(Any, store)
    started: list[Any] = []
    sent = _drive_turn(app, monkeypatch, _fresh_thread_request(choice), started)

    assert list(store.threads) == ["thread-1"]
    thread = store.threads["thread-1"]
    assert (thread.workspace, thread.ephemeral) == ("/repo", ephemeral)
    assert started[0].thread_id == "thread-1"
    frames = [message["body"].decode() for message in sent if message.get("more_body")]
    assert frames[0].startswith("event: run_started\n")
    assert _data(frames[0])["event"] == {"run_id": "run-1", "thread_id": "thread-1"}
    assert _data(frames[-1])["event"]["thread_id"] == "thread-1"


def test_run_started_carries_the_thread_id_of_an_explicit_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app()
    store = _ThreadStore()
    app.store = cast(Any, store)
    asyncio.run(store.create_thread(workspace="/repo"))
    started: list[Any] = []
    request = TurnRequest(workspace="/repo", thread_id="thread-1", model="mock:model", prompt="hello", run_id="run-1")
    sent = _drive_turn(app, monkeypatch, request, started)

    frames = [message["body"].decode() for message in sent if message.get("more_body")]
    assert _data(frames[0])["event"] == {"run_id": "run-1", "thread_id": "thread-1"}
    assert list(store.threads) == ["thread-1"]


def test_a_refused_turn_creates_no_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app()
    store = _ThreadStore()
    app.store = cast(Any, store)

    async def get_capabilities() -> _Capabilities:
        return _Capabilities()

    monkeypatch.setattr(app, "_capabilities", get_capabilities)

    class _DBOS:
        @staticmethod
        async def get_workflow_status_async(run_id: str) -> SimpleNamespace | None:
            return SimpleNamespace(status="SUCCESS") if run_id == "taken" else None

        @staticmethod
        async def start_workflow_async(*_: object) -> object:
            raise AssertionError("a refused turn must not start a workflow")

    monkeypatch.setattr(daemon, "DBOS", _DBOS)
    cases = [
        (_fresh_thread_request("new", model="inferference:missing"), 422),
        (_fresh_thread_request("ephemeral", run_id="reserved"), 409),
        (_fresh_thread_request("ephemeral", run_id="taken"), 409),
        (_fresh_thread_request("new", model="anthropic:claude").model_copy(update={"max_transport_retries": 0}), 422),
    ]

    async def exercise() -> None:
        async def send(_: Any) -> None:
            raise AssertionError("a refused turn must not start a response")

        assert app.registry.reserve("reserved") is not None
        for request, status in cases:
            with pytest.raises(_HttpError) as error:
                await app._handle_turn(request.model_dump_json().encode(), _wait_forever_receive, send)
            assert error.value.status == status

    asyncio.run(exercise())
    assert store.threads == {}


def test_a_turn_with_a_thread_id_that_does_not_exist_returns_404_and_creates_no_thread() -> None:
    app = _app()
    store = _ThreadStore()
    app.store = cast(Any, store)

    async def exercise() -> None:
        async def send(_: Any) -> None:
            raise AssertionError("a refused turn must not start a response")

        request = TurnRequest(workspace="/repo", thread_id="nope", model="mock:model", prompt="hello")
        with pytest.raises(_HttpError) as error:
            await app._handle_turn(request.model_dump_json().encode(), _wait_forever_receive, send)
        assert error.value.status == 404

    asyncio.run(exercise())
    assert store.threads == {}


def test_the_thread_list_hides_ephemeral_threads_unless_asked() -> None:
    app = _app()
    store = _ThreadStore()
    app.store = cast(Any, store)

    async def call(method: str, path: str, query: dict[str, str], body: bytes = b"") -> dict[str, Any]:
        sent: list[dict[str, Any]] = []

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        await app._route(method, path, query, body, _wait_forever_receive, send)
        return json.loads(sent[-1]["body"])

    async def exercise() -> None:
        shown = await call("POST", "/v1/threads", {}, b'{"workspace": "/repo", "name": "kept"}')
        hidden = await call("POST", "/v1/threads", {}, b'{"workspace": "/repo", "ephemeral": true}')
        assert (shown["ephemeral"], hidden["ephemeral"]) == (False, True)
        base = {"workspace": "/repo"}
        listed = await call("GET", "/v1/threads", base)
        assert [thread["id"] for thread in listed["threads"]] == [shown["id"]]
        listed = await call("GET", "/v1/threads", {**base, "include_ephemeral": "false"})
        assert [thread["id"] for thread in listed["threads"]] == [shown["id"]]
        listed = await call("GET", "/v1/threads", {**base, "include_ephemeral": "true"})
        assert {thread["id"]: thread["ephemeral"] for thread in listed["threads"]} == {
            shown["id"]: False,
            hidden["id"]: True,
        }

    asyncio.run(exercise())


def test_a_request_body_that_is_not_json_returns_422() -> None:
    app = _app()
    sent: list[dict[str, Any]] = []

    async def exercise() -> None:
        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b"not json", "more_body": False}

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        await app._http({"method": "POST", "path": "/v1/turns", "query_string": b""}, receive, send)

    asyncio.run(exercise())
    assert sent[0]["status"] == 422


@pytest.mark.parametrize(
    ("run_id", "workspace", "expected_status", "expected_message"),
    [
        ("missing", "/repo", 404, "no run"),
        ("run-1", "/other", 409, "different workspace"),
    ],
)
def test_cancel_route_refuses_unknown_runs_and_other_workspaces(
    run_id: str,
    workspace: str,
    expected_status: int,
    expected_message: str,
) -> None:
    app = _app()
    app.store = cast(Any, _CancelStore(_run("/repo")))

    async def exercise() -> None:
        async def send(_: Any) -> None:
            raise AssertionError("a refused cancel must not send a response")

        with pytest.raises(_HttpError, match=expected_message) as error:
            await app._route(
                "POST",
                f"/v1/runs/{run_id}/cancel",
                {},
                json.dumps({"workspace": workspace}).encode(),
                _wait_forever_receive,
                send,
            )
        assert error.value.status == expected_status

    asyncio.run(exercise())


def test_cancel_route_returns_false_for_a_terminal_run() -> None:
    app = _app()
    app.store = cast(Any, _CancelStore(_run("/repo", status="completed")))
    sent: list[dict[str, Any]] = []

    async def exercise() -> None:
        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        await app._route(
            "POST",
            "/v1/runs/run-1/cancel",
            {},
            b'{"workspace":"/repo"}',
            _wait_forever_receive,
            send,
        )

    asyncio.run(exercise())
    assert json.loads(sent[-1]["body"]) == {"run_id": "run-1", "status": "completed", "cancelled": False}


def test_cancel_route_marks_a_running_run_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app()
    store = _CancelStore(_run("/repo"))
    app.store = cast(Any, store)
    app.step_store = cast(Any, _EmptyStepStore())
    cancelled: list[str] = []

    class _DBOS:
        @staticmethod
        async def cancel_workflow_async(run_id: str) -> None:
            cancelled.append(run_id)

        @staticmethod
        async def get_workflow_status_async(run_id: str) -> SimpleNamespace:
            return SimpleNamespace(status="CANCELLED")

    monkeypatch.setattr(daemon, "DBOS", _DBOS)
    sent: list[dict[str, Any]] = []

    async def exercise() -> None:
        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        await app._route(
            "POST",
            "/v1/runs/run-1/cancel",
            {},
            b'{"workspace":"/repo"}',
            _wait_forever_receive,
            send,
        )

    asyncio.run(exercise())
    assert cancelled == ["run-1"]
    assert store.run.status == "cancelled"
    assert store.run.error is not None and store.run.error["reason"] == "cancel_requested"
    assert json.loads(sent[-1]["body"]) == {"run_id": "run-1", "status": "cancelled", "cancelled": True}


# -- disconnect, final-status races, and resume after a cancel -----------------


class _PendingHandle:
    """A workflow handle whose result ends when the cancel arrives."""

    def __init__(self, outcome: BaseException | None = None) -> None:
        self.cancelled = asyncio.Event()
        self.outcome = outcome if outcome is not None else DBOSAwaitedWorkflowCancelledError("run-1")

    def get_workflow_id(self) -> str:
        return "run-1"

    async def get_result(self) -> object:
        await self.cancelled.wait()
        raise self.outcome


def _disconnect_turn(
    monkeypatch: pytest.MonkeyPatch,
    app: AgentmanApp,
    *,
    handle: _PendingHandle,
    cancel_error: Exception | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Run a turn whose client disconnects at once. Return the DBOS cancels and the sent messages."""
    cancelled: list[str] = []
    base = _dbos(cancelled=cancelled, cancel_error=cancel_error)

    started = False

    class _DBOS(base):  # type: ignore[valid-type, misc]
        @staticmethod
        async def get_workflow_status_async(run_id: str) -> SimpleNamespace | None:
            return await base.get_workflow_status_async(run_id) if started else None

        @staticmethod
        async def start_workflow_async(*_: object) -> _PendingHandle:
            nonlocal started
            started = True
            reveal = getattr(app.store, "reveal", None)
            if reveal is not None:
                reveal()
            return handle

        @staticmethod
        async def cancel_workflow_async(run_id: str) -> None:
            await base.cancel_workflow_async(run_id)
            handle.cancelled.set()

    monkeypatch.setattr(daemon, "DBOS", _DBOS)
    sent: list[dict[str, Any]] = []

    async def exercise() -> None:
        async def receive() -> dict[str, Any]:
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        # A raise here means the handler leaked an error after the response started.
        await app._handle_turn(_turn_request(model="mock:model").model_dump_json().encode(), receive, send)

    asyncio.run(exercise())
    return cancelled, sent


def test_disconnect_before_the_run_row_exists_still_cancels_the_workflow(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app()
    app.store = cast(Any, _Store())
    cancelled, sent = _disconnect_turn(monkeypatch, app, handle=_PendingHandle())
    assert cancelled == ["run-1"]
    assert _types_without_run_started(sent) == ["http.response.start"]
    assert app.registry._queues == {}


def test_disconnect_survives_a_store_error_and_still_cancels_the_workflow(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    class _BrokenStore(_Store):
        """The database fails after the workflow starts."""

        broken = False

        def reveal(self) -> None:
            self.broken = True

        async def get_run(self, run_id: str) -> Run | None:
            if self.broken:
                raise RuntimeError("the database is down")
            return None

    app = _app()
    app.store = cast(Any, _BrokenStore())
    cancelled, sent = _disconnect_turn(monkeypatch, app, handle=_PendingHandle())
    assert cancelled == ["run-1"]
    assert _types_without_run_started(sent) == ["http.response.start"]
    assert "the database is down" in caplog.text


def test_disconnect_survives_a_dbos_cancel_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    app = _app()
    app.store = cast(Any, _CancelStore(_run("/repo"), hidden=True))
    cancelled, sent = _disconnect_turn(
        monkeypatch, app, handle=_PendingHandle(), cancel_error=RuntimeError("DBOS is down")
    )
    assert cancelled == ["run-1"]
    assert _types_without_run_started(sent) == ["http.response.start"]
    assert "DBOS is down" in caplog.text


def test_disconnect_logs_an_unexpected_workflow_error_and_does_not_raise(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    app = _app()
    app.store = cast(Any, _Store())
    _, sent = _disconnect_turn(monkeypatch, app, handle=_PendingHandle(RuntimeError("workflow exploded")))
    assert _types_without_run_started(sent) == ["http.response.start"]
    assert "workflow exploded" in caplog.text


class _RacingStore(_CancelStore):
    """A store where the workflow unwind writes the final status first."""

    def __init__(self, run: Run, *, rival_status: str, rival_reason: str | None = None) -> None:
        super().__init__(run)
        self.rival_status = rival_status
        self.rival_reason = rival_reason

    async def finish_run(self, run_id: str, **fields: Any) -> bool:
        assert self.run is not None
        error = {"reason": self.rival_reason, "type": None, "message": None} if self.rival_reason else None
        self.run = replace(self.run, status=self.rival_status, error=error)
        return False


async def _cancel(app: AgentmanApp, *, reason: str = "cancel_requested") -> dict[str, Any]:
    return await app.cancel_run("run-1", workspace="/repo", reason=reason)


def test_cancel_reports_cancelled_when_the_unwind_wrote_the_status_first(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app()
    store = _RacingStore(_run("/repo"), rival_status="cancelled", rival_reason="workflow_cancelled")
    app.store = cast(Any, store)
    app.step_store = cast(Any, _EmptyStepStore())
    monkeypatch.setattr(daemon, "DBOS", _dbos(cancelled=[]))

    result = asyncio.run(_cancel(app))
    assert result == {"run_id": "run-1", "status": "cancelled", "cancelled": True}
    assert store.run is not None and store.run.error is not None
    assert store.run.error["reason"] == "workflow_cancelled", "the first writer keeps its reason"


@pytest.mark.parametrize("rival_status", ["completed", "failed"])
def test_cancel_reports_false_when_the_run_ended_another_way_first(
    monkeypatch: pytest.MonkeyPatch, rival_status: str
) -> None:
    app = _app()
    store = _RacingStore(_run("/repo"), rival_status=rival_status)
    app.store = cast(Any, store)
    app.step_store = cast(Any, _EmptyStepStore())
    monkeypatch.setattr(daemon, "DBOS", _dbos(cancelled=[]))

    result = asyncio.run(_cancel(app))
    assert result == {"run_id": "run-1", "status": rival_status, "cancelled": False}


def test_cancel_never_rewrites_a_completed_run(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app()
    store = _CancelStore(_run("/repo", status="completed"))
    app.store = cast(Any, store)
    cancelled: list[str] = []
    monkeypatch.setattr(daemon, "DBOS", _dbos(cancelled=cancelled))

    result = asyncio.run(_cancel(app))
    assert result == {"run_id": "run-1", "status": "completed", "cancelled": False}
    assert cancelled == [] and store.updates == []


def test_concurrent_cancels_keep_the_reason_of_the_first_writer(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app()
    store = _CancelStore(_run("/repo"))
    app.store = cast(Any, store)
    app.step_store = cast(Any, _EmptyStepStore())
    monkeypatch.setattr(daemon, "DBOS", _dbos(cancelled=[]))

    async def exercise() -> list[dict[str, Any]]:
        return list(
            await asyncio.gather(
                _cancel(app, reason="cancel_requested"),
                _cancel(app, reason="client_disconnected"),
            )
        )

    results = asyncio.run(exercise())
    assert [result["status"] for result in results] == ["cancelled", "cancelled"]
    assert len(store.updates) == 1, "only the first writer changes the row"
    assert store.run is not None and store.run.error is not None
    assert store.run.error["reason"] == "cancel_requested"


def test_stream_sends_turn_result_when_a_cancel_met_a_completed_run(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app()
    completed = replace(
        _run("/repo", status="completed"),
        output_json={"title": "done"},
        output_type="models:Summary",
        messages_json=[{"kind": "request"}],
        usage={"requests": 1},
        run_metadata={"logical_turn_count": 1},
    )
    store = _CancelStore(completed, hidden=True)
    app.store = cast(Any, store)

    class _Handle:
        def get_workflow_id(self) -> str:
            return "run-1"

        async def get_result(self) -> object:
            raise DBOSAwaitedWorkflowCancelledError("run-1")

    class _DBOS:
        @staticmethod
        async def get_workflow_status_async(run_id: str) -> None:
            return None

        @staticmethod
        async def start_workflow_async(*_: object) -> _Handle:
            store.reveal()
            return _Handle()

    monkeypatch.setattr(daemon, "DBOS", _DBOS)
    sent: list[dict[str, Any]] = []

    async def exercise() -> None:
        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        await app._handle_turn(
            _turn_request(model="mock:model").model_dump_json().encode(), _wait_forever_receive, send
        )

    asyncio.run(exercise())
    frames = _frames_after_run_started(sent)
    assert len(frames) == 1
    assert "event: turn_result" in frames[0]
    assert "turn_error" not in frames[0]
    payload = json.loads(frames[0].split("data: ", 1)[1])
    assert payload["final"] is True
    assert payload["event"]["output"] == {"title": "done"}
    assert payload["event"]["usage"] == {"requests": 1}
    assert payload["event"]["thread_id"] == "thread-1"


def test_resume_of_a_run_cancelled_during_the_resume_returns_409(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    app = _app()
    app.store = cast(Any, _Store(_run(str(tmp_path))))
    app.journal = cast(Any, _Journal())

    class _Handle:
        async def get_result(self) -> None:
            raise DBOSAwaitedWorkflowCancelledError("run-1")

    monkeypatch.setattr(daemon, "DBOS", _dbos(workflow_status="PENDING", resumed=[], handle=_Handle()))

    async def exercise() -> None:
        async def send(_: Any) -> None:
            raise AssertionError("a cancelled resume must not send a success response")

        payload = json.dumps({"workspace": str(tmp_path), "run_id": "run-1"}).encode()
        with pytest.raises(_HttpError, match="was cancelled") as error:
            await app._handle_resume(payload, send)
        assert error.value.status == 409

    asyncio.run(exercise())


def test_resume_refuses_a_run_that_dbos_cancelled_and_repairs_the_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A crash between the DBOS cancel and the row write leaves ``running`` on the row."""
    app = _app()
    store = _CancelStore(_run(str(tmp_path)))
    app.store = cast(Any, store)
    app.step_store = cast(Any, _EmptyStepStore())
    app.journal = cast(Any, _Journal())
    resumed: list[str] = []
    monkeypatch.setattr(daemon, "DBOS", _dbos(workflow_status="CANCELLED", resumed=resumed))

    async def exercise() -> None:
        async def send(_: Any) -> None:
            raise AssertionError("a refused resume must not send a success response")

        payload = json.dumps({"workspace": str(tmp_path), "run_id": "run-1"}).encode()
        with pytest.raises(_HttpError, match="workflow was cancelled") as error:
            await app._handle_resume(payload, send)
        assert error.value.status == 409

    asyncio.run(exercise())
    assert resumed == []
    assert store.run is not None and store.run.status == "cancelled"
    assert store.run.error is not None and store.run.error["reason"] == "workflow_cancelled"


# -- run id, run_started, and early events ------------------------------------


def _assigned_workflow_id() -> str:
    """Return the id that ``SetWorkflowID`` assigned to the next workflow."""
    context = get_local_dbos_context()
    assert context is not None, "start_workflow_async ran outside SetWorkflowID"
    return context.id_assigned_for_next_workflow


def _early_event(run_id: str) -> StreamEnvelope:
    return StreamEnvelope(run_id=run_id, request_ordinal=1, event_ordinal=1, kind="part_start", event={"early": True})


class _ResultHandle:
    def __init__(self, run_id: str) -> None:
        self.run_id = run_id

    def get_workflow_id(self) -> str:
        return self.run_id

    async def get_result(self) -> object:
        # Let the drain task send what the queue holds before the result ends the stream.
        await asyncio.sleep(0.01)
        return SimpleNamespace(
            run_id=self.run_id,
            thread_id="thread-1",
            output="done",
            output_type="str",
            messages=[],
            usage=None,
            run_metadata={},
        )


def _stream_turn(
    monkeypatch: pytest.MonkeyPatch, app: AgentmanApp, request: TurnRequest, *, publish_early: bool
) -> tuple[list[dict[str, Any]], list[str]]:
    """Stream one turn through a fake DBOS. Return the sent messages and the started ids.

    With ``publish_early``, the fake workflow start publishes an event for the
    run and yields. A subscriber that registers after the start misses it.
    """
    started: list[str] = []

    class _DBOS:
        @staticmethod
        async def get_workflow_status_async(run_id: str) -> None:
            return None

        @staticmethod
        async def start_workflow_async(*_: object) -> _ResultHandle:
            run_id = _assigned_workflow_id()
            started.append(run_id)
            if publish_early:
                app.registry.publish(run_id, _early_event(run_id))
                await asyncio.sleep(0)
            return _ResultHandle(run_id)

    monkeypatch.setattr(daemon, "DBOS", _DBOS)
    sent: list[dict[str, Any]] = []

    async def exercise() -> None:
        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        await app._handle_turn(request.model_dump_json().encode(), _wait_forever_receive, send)

    asyncio.run(exercise())
    return sent, started


def _sse_frames(sent: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [json.loads(message["body"].decode().split("data: ", 1)[1]) for message in sent if message.get("more_body")]


def test_an_event_published_at_workflow_start_reaches_the_client(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app()
    app.store = cast(Any, _Store())
    sent, _ = _stream_turn(monkeypatch, app, _turn_request(model="mock:model"), publish_early=True)
    frames = _sse_frames(sent)
    assert [frame["kind"] for frame in frames] == ["run_started", "part_start", "turn_result"]
    assert frames[1]["event"] == {"early": True}
    assert app.registry._queues == {}


def test_every_stream_starts_with_run_started_and_names_the_id_in_a_header(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app()
    app.store = cast(Any, _Store())
    sent, started = _stream_turn(monkeypatch, app, _turn_request(model="mock:model", run_id=None), publish_early=False)
    first = _sse_frames(sent)[0]
    run_id = started[0]
    assert str(uuid.UUID(run_id)) == run_id, "the daemon makes a UUID when the client sends no id"
    assert first["kind"] == "run_started"
    assert first["run_id"] == run_id
    assert first["event"] == {"run_id": run_id, "thread_id": "thread-1"}
    assert (first["request_ordinal"], first["event_ordinal"], first["final"]) == (0, 0, False)
    assert (b"x-agentman-run-id", run_id.encode()) in sent[0]["headers"]
    assert _sse_frames(sent)[-1]["run_id"] == run_id


def test_a_client_run_id_becomes_the_run_id(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app()
    app.store = cast(Any, _Store())
    sent, started = _stream_turn(
        monkeypatch, app, _turn_request(model="mock:model", run_id="folio.run-7_a"), publish_early=False
    )
    assert started == ["folio.run-7_a"]
    assert [frame["run_id"] for frame in _sse_frames(sent)] == ["folio.run-7_a", "folio.run-7_a"]


def _post_turn(app: AgentmanApp, body: bytes) -> list[dict[str, Any]]:
    sent: list[dict[str, Any]] = []

    async def exercise() -> None:
        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        await app._http({"method": "POST", "path": "/v1/turns", "query_string": b""}, receive, send)

    asyncio.run(exercise())
    return sent


def _refusing_dbos(monkeypatch: pytest.MonkeyPatch, *, status: str | None = None) -> list[str]:
    """Install a fake DBOS that records each workflow start. ``status`` is the existing workflow."""
    started: list[str] = []

    class _DBOS:
        @staticmethod
        async def get_workflow_status_async(run_id: str) -> SimpleNamespace | None:
            return None if status is None else SimpleNamespace(status=status)

        @staticmethod
        async def start_workflow_async(*_: object) -> None:
            started.append(_assigned_workflow_id())
            raise AssertionError("a refused turn must not start a workflow")

    monkeypatch.setattr(daemon, "DBOS", _DBOS)
    return started


def test_a_run_id_in_the_registry_returns_409_and_keeps_the_first_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app()
    app.store = cast(Any, _Store())
    started = _refusing_dbos(monkeypatch)

    async def exercise() -> list[dict[str, Any]]:
        first = app.registry.reserve("run-1")
        assert first is not None
        assert app.registry.reserve("run-1") is None
        sent: list[dict[str, Any]] = []

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        body = _turn_request(model="mock:model").model_dump_json().encode()
        with pytest.raises(_HttpError) as refused:
            await app._handle_turn(body, _wait_forever_receive, send)
        assert refused.value.status == 409
        assert "run-1" in app.registry._queues, "the refused request keeps the first subscriber"
        return sent

    assert asyncio.run(exercise()) == []
    assert started == []


@pytest.mark.parametrize("existing", ["row", "workflow"])
def test_a_run_id_of_an_existing_run_returns_409(monkeypatch: pytest.MonkeyPatch, existing: str) -> None:
    app = _app()
    app.store = cast(Any, _Store(_run("/repo", status="completed") if existing == "row" else None))
    started = _refusing_dbos(monkeypatch, status="SUCCESS" if existing == "workflow" else None)

    sent = _post_turn(app, _turn_request(model="mock:model").model_dump_json().encode())

    assert sent[0]["status"] == 409
    assert "already exists" in json.loads(sent[1]["body"])["error"]
    assert started == []
    assert app.registry._queues == {}
    assert app._live == {}


@pytest.mark.parametrize("bad", ["", " ", "has space", "../escape", "x" * 65, "a/b", "naïve"])
def test_a_malformed_run_id_returns_422_and_starts_nothing(monkeypatch: pytest.MonkeyPatch, bad: str) -> None:
    app = _app()
    app.store = cast(Any, _Store())
    started = _refusing_dbos(monkeypatch)
    body = json.dumps(
        {"workspace": "/repo", "thread_id": "thread-1", "model": "mock:model", "prompt": "hello", "run_id": bad}
    ).encode()

    sent = _post_turn(app, body)

    assert sent[0]["status"] == 422
    assert "run_id" in json.loads(sent[1]["body"])["detail"]
    assert started == []
    assert app.registry._queues == {}


def test_health_lists_the_client_run_id_capability() -> None:
    assert "client-run-id" in CAPABILITIES


class _RowStore:
    """A store that keeps rows in memory. The workflow create step never ran."""

    def __init__(self) -> None:
        self.rows: dict[str, Run] = {}

    async def get_run(self, run_id: str) -> Run | None:
        return self.rows.get(run_id)

    async def get_thread(self, thread_id: str) -> object:
        return SimpleNamespace(id=thread_id)

    async def create_run(self, *, run_id: str, **fields: Any) -> Run:
        now = datetime.now(UTC)
        row = Run(
            id=run_id,
            output_json=None,
            output_type=None,
            messages_json=None,
            usage=None,
            created_at=now,
            updated_at=now,
            **fields,
        )
        self.rows[run_id] = row
        return row

    async def finish_run(self, run_id: str, **fields: Any) -> bool:
        row = self.rows.get(run_id)
        if row is None or row.status != "running":
            return False
        self.rows[run_id] = replace(row, **fields)
        return True


def test_cancel_by_id_right_after_run_started_ends_with_cancel_requested(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app()
    store = _RowStore()
    app.store = cast(Any, store)
    app.step_store = cast(Any, _EmptyStepStore())
    cancelled: list[str] = []
    release_start = asyncio.Event()
    workflow_cancelled = asyncio.Event()
    started = False

    class _Handle:
        def get_workflow_id(self) -> str:
            return "run-1"

        async def get_result(self) -> object:
            await workflow_cancelled.wait()
            raise DBOSAwaitedWorkflowCancelledError("run-1")

    class _DBOS:
        @staticmethod
        async def get_workflow_status_async(run_id: str) -> SimpleNamespace | None:
            return SimpleNamespace(status="CANCELLED") if workflow_cancelled.is_set() else None

        @staticmethod
        async def start_workflow_async(*_: object) -> _Handle:
            nonlocal started
            await release_start.wait()
            started = True
            return _Handle()

        @staticmethod
        async def cancel_workflow_async(run_id: str) -> None:
            assert started, "DBOS cannot cancel a workflow that was not started"
            cancelled.append(run_id)
            workflow_cancelled.set()

    monkeypatch.setattr(daemon, "DBOS", _DBOS)
    sent: list[dict[str, Any]] = []

    async def exercise() -> dict[str, Any]:
        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        turn = asyncio.create_task(
            app._handle_turn(_turn_request(model="mock:model").model_dump_json().encode(), _wait_forever_receive, send)
        )
        # Wait for run_started. The workflow has not started, and its row does not exist.
        while not any(message.get("more_body") for message in sent):
            await asyncio.sleep(0)
        assert store.rows == {}
        cancel = asyncio.create_task(app.cancel_run("run-1", workspace="/repo", reason="cancel_requested"))
        await asyncio.sleep(0.01)
        assert cancelled == [], "the cancel waits for the workflow start"
        release_start.set()
        result = await cancel
        await turn
        return result

    result = asyncio.run(exercise())

    assert result == {"run_id": "run-1", "status": "cancelled", "cancelled": True}
    assert cancelled == ["run-1"]
    frames = _sse_frames(sent)
    assert [frame["kind"] for frame in frames] == ["run_started", "turn_error"]
    assert frames[1]["event"]["reason"] == "cancel_requested"
    row = store.rows["run-1"]
    assert row.status == "cancelled"
    assert row.error == {"reason": "cancel_requested", "type": None, "message": None}
    assert (row.thread_id, row.workspace, row.prompt) == ("thread-1", "/repo", "hello")
    assert app._live == {}


def test_cancel_of_an_unknown_live_run_still_returns_404_and_checks_the_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app()
    app.store = cast(Any, _RowStore())
    monkeypatch.setattr(daemon, "DBOS", _dbos(cancelled=[]))
    with pytest.raises(_HttpError) as unknown:
        asyncio.run(_cancel(app))
    assert unknown.value.status == 404

    async def other_workspace() -> None:
        live = daemon._LiveRun(workspace="/other", thread_id="t", agent="", model="m", prompt="p")
        live.started.set()
        app._live["run-1"] = live
        await app.cancel_run("run-1", workspace="/repo", reason="cancel_requested")

    with pytest.raises(_HttpError) as refused:
        asyncio.run(other_workspace())
    assert refused.value.status == 409
