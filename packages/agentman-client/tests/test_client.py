"""Hermetic tests for the client's bounded fan-out collection."""

from __future__ import annotations

import asyncio
import json
import warnings
from collections.abc import AsyncGenerator
from contextlib import aclosing
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from agentman.client import Client, DaemonError, ThreadChoiceFallbackWarning, TurnIds, TurnOutcome, TurnStreamError
from agentman.protocol import (
    HarnessOptions,
    NewThreadRequest,
    RunInfo,
    RunMetadata,
    StatusView,
    StreamEnvelope,
    ThreadInfo,
    TurnRequest,
    TurnResponse,
)


def test_stream_turns_preserves_input_order_and_bounds_in_flight_requests() -> None:
    state = {"active": 0, "max_active": 0}

    class FakeClient(Client):
        async def stream_turn(self, request: TurnRequest) -> AsyncGenerator[StreamEnvelope]:
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
            try:
                await asyncio.sleep(0.01 * (4 - int(request.prompt)))
                response = TurnResponse(
                    run_id=f"run-{request.prompt}",
                    thread_id=request.thread_id,
                    output=f"output-{request.prompt}",
                )
                yield StreamEnvelope(
                    run_id=response.run_id,
                    request_ordinal=-1,
                    event_ordinal=-1,
                    kind="turn_result",
                    event=response.model_dump(mode="json"),
                    final=True,
                )
            finally:
                state["active"] -= 1

    client = FakeClient.__new__(FakeClient)
    requests = [
        TurnRequest(workspace="/repo", thread_id="thread", model="mock", prompt=str(index)) for index in range(4)
    ]

    outcomes = asyncio.run(client.stream_turns(requests, concurrency=2))

    assert [outcome.index for outcome in outcomes] == [0, 1, 2, 3]
    assert [outcome.response.output for outcome in outcomes if outcome.response is not None] == [
        "output-0",
        "output-1",
        "output-2",
        "output-3",
    ]
    assert state["max_active"] == 2


def test_stream_turns_maps_terminal_error_frame_to_finding() -> None:
    class FakeClient(Client):
        async def stream_turn(self, request: TurnRequest) -> AsyncGenerator[StreamEnvelope]:
            yield StreamEnvelope(
                run_id="run-1",
                request_ordinal=-1,
                event_ordinal=-1,
                kind="turn_error",
                event={"error": "turn failed; inspect the durable run record"},
                final=True,
            )

    client = FakeClient.__new__(FakeClient)
    request = TurnRequest(workspace="/repo", thread_id="thread", model="mock", prompt="hello")
    outcome = asyncio.run(client.stream_turns([request], concurrency=1))[0]

    assert outcome.response is None
    assert isinstance(outcome.error, TurnStreamError)
    assert str(outcome.error) == "turn failed; inspect the durable run record"


def test_capabilities_reads_cancel_support_from_health() -> None:
    class FakeClient(Client):
        async def _get(self, path: str, params: dict[str, str] | None = None) -> object:
            assert path == "/v1/health"
            assert params is None
            return {"status": "ok", "capabilities": ["cancel", 2]}

    client = FakeClient.__new__(FakeClient)

    assert asyncio.run(client.capabilities()) == ["cancel"]


def test_cancel_run_posts_workspace_and_parses_response() -> None:
    class FakeClient(Client):
        async def _post(self, path: str, payload: object) -> object:
            assert path == "/v1/runs/run-1/cancel"
            assert payload == {"workspace": "/repo"}
            return {"run_id": "run-1", "status": "cancelled", "cancelled": True}

    client = FakeClient.__new__(FakeClient)

    response = asyncio.run(client.cancel_run("run-1", workspace="/repo"))

    assert response.run_id == "run-1"
    assert response.status == "cancelled"
    assert response.cancelled


def _final_error_frame() -> StreamEnvelope:
    return StreamEnvelope(
        run_id="run-1",
        request_ordinal=-1,
        event_ordinal=-1,
        kind="turn_error",
        event={"error": "turn cancelled"},
        final=True,
    )


def _delta_frame(ordinal: int) -> StreamEnvelope:
    return StreamEnvelope(
        run_id="run-1",
        request_ordinal=0,
        event_ordinal=ordinal,
        kind="model_event",
        event={"event_kind": "part_delta"},
        final=False,
    )


def test_turn_stream_has_no_read_timeout_but_unary_calls_keep_one() -> None:
    seen: dict[str, dict[str, float | None]] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen[request.url.path] = dict(request.extensions["timeout"])
        if request.url.path == "/v1/turns":
            return httpx.Response(200, text="")
        return httpx.Response(200, json={"status": "ok"})

    async def scenario() -> None:
        client = Client("/tmp/agentman-test.sock", timeout=12.0)
        await client._client.aclose()
        client._client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://agentman", timeout=12.0
        )
        async with client:
            await client.capabilities()
            request = TurnRequest(workspace="/repo", thread_id="thread", model="mock", prompt="hello")
            async with aclosing(client.stream_turn(request)) as stream:
                async for _ in stream:
                    pass

    asyncio.run(scenario())

    assert seen["/v1/health"]["read"] == 12.0
    assert seen["/v1/turns"]["read"] is None
    assert seen["/v1/turns"]["connect"] == 12.0
    assert seen["/v1/turns"]["write"] == 12.0
    assert seen["/v1/turns"]["pool"] == 12.0


def test_stream_turn_closes_the_inner_generators_when_the_consumer_stops() -> None:
    closed: list[str] = []

    class ChainClient(Client):
        async def _raw_stream(self, request: TurnRequest) -> AsyncGenerator[StreamEnvelope]:
            try:
                yield _delta_frame(0)
                yield _delta_frame(1)
            finally:
                closed.append("raw")

    async def scenario() -> None:
        client = ChainClient.__new__(ChainClient)
        request = TurnRequest(workspace="/repo", thread_id="thread", model="mock", prompt="hello")
        async with aclosing(client.stream_turn(request)) as stream:
            async for _ in stream:
                break
        # No event-loop turn has run, so the garbage collector cannot have closed it.
        assert closed == ["raw"]

    asyncio.run(scenario())


def test_stream_turns_closes_the_stream_after_a_final_turn_error() -> None:
    closed: list[str] = []

    class ChainClient(Client):
        async def _raw_stream(self, request: TurnRequest) -> AsyncGenerator[StreamEnvelope]:
            try:
                yield _final_error_frame()
                yield _delta_frame(1)
            finally:
                closed.append("raw")

    async def scenario() -> None:
        client = ChainClient.__new__(ChainClient)
        request = TurnRequest(workspace="/repo", thread_id="thread", model="mock", prompt="hello")
        outcome = (await client.stream_turns([request], concurrency=1))[0]
        assert isinstance(outcome.error, TurnStreamError)
        assert closed == ["raw"]

    asyncio.run(scenario())


_RUN_PAYLOAD = {
    "id": "run-1",
    "thread_id": "thread-1",
    "workspace": "/repo",
    "agent": "reviewer",
    "model": "mock:model",
    "status": "running",
    "prompt": "review",
    "created_at": "2026-01-01T00:00:00Z",
    "updated_at": "2026-01-01T00:00:00Z",
}


def test_client_ignores_unknown_fields_in_a_run_info_payload() -> None:
    payload = {**_RUN_PAYLOAD, "future_field": 1, "run_metadata": {"future_field": True}, "error": None}

    class FakeClient(Client):
        async def _get(self, path: str, params: dict[str, str] | None = None) -> object:
            return payload

    client = FakeClient.__new__(FakeClient)
    info = asyncio.run(client.get_run("run-1"))

    assert info == RunInfo.model_validate(_RUN_PAYLOAD)


def test_client_ignores_unknown_fields_in_a_status_view_payload() -> None:
    payload = {
        "future_field": "x",
        "latest_run": {**_RUN_PAYLOAD, "future_field": 1},
        "unresolved_effects": [
            {
                "run_id": "run-1",
                "tool_call_id": "call-1",
                "tool_name": "write",
                "status": "started",
                "started_at": "2026-01-01T00:00:00Z",
                "future_field": 1,
            }
        ],
    }

    view = StatusView.model_validate(payload)

    assert view.latest_run is not None
    assert view.latest_run.id == "run-1"
    assert view.unresolved_effects[0].tool_name == "write"


def _frame(kind: str, run_id: str, ordinal: int, *, final: bool = False, event: dict[str, object] | None = None) -> str:
    envelope = StreamEnvelope(
        run_id=run_id, request_ordinal=ordinal, event_ordinal=ordinal, kind=kind, event=event or {}, final=final
    )
    return f"event: {kind}\ndata: {envelope.model_dump_json()}\n\n"


def _mock_client(handler: object) -> Client:
    client = Client("/tmp/agentman-test.sock")
    client._client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),  # type: ignore[arg-type]
        base_url="http://agentman",
    )
    return client


def test_stream_turn_refuses_a_run_id_when_the_daemon_lacks_the_capability() -> None:
    posted: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/health":
            return httpx.Response(200, json={"status": "ok", "capabilities": ["cancel"]})
        posted.append(request)
        return httpx.Response(200, text="")

    async def scenario() -> None:
        async with _mock_client(handler) as client:
            request = TurnRequest(workspace="/repo", thread_id="t", model="mock", prompt="hi", run_id="folio-1")
            async with aclosing(client.stream_turn(request)) as stream:
                async for _ in stream:
                    pass

    with pytest.raises(DaemonError, match="client run id"):
        asyncio.run(scenario())
    assert posted == []


def test_stream_turn_sends_the_run_id_only_when_set_and_passes_run_started_through() -> None:
    bodies: list[dict[str, object]] = []
    health_calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/health":
            health_calls.append(1)
            return httpx.Response(200, json={"status": "ok", "capabilities": ["cancel", "client-run-id"]})
        body = json.loads(request.content)
        bodies.append(body)
        run_id = body.get("run_id", "generated")
        text = _frame("run_started", run_id, 0, event={"run_id": run_id}) + _frame(
            "turn_result", run_id, -1, final=True, event={"run_id": run_id, "thread_id": "t"}
        )
        return httpx.Response(200, text=text)

    async def collect(client: Client, request: TurnRequest) -> list[str]:
        async with aclosing(client.stream_turn(request)) as stream:
            return [envelope.kind async for envelope in stream]

    async def scenario() -> tuple[list[str], list[str]]:
        async with _mock_client(handler) as client:
            chosen = await collect(
                client, TurnRequest(workspace="/repo", thread_id="t", model="mock", prompt="hi", run_id="folio-1")
            )
            default = await collect(client, TurnRequest(workspace="/repo", thread_id="t", model="mock", prompt="hi"))
            return chosen, default

    chosen, default = asyncio.run(scenario())

    assert chosen == default == ["run_started", "turn_result"]
    assert bodies[0]["run_id"] == "folio-1"
    assert "run_id" not in bodies[1], "an older daemon rejects an unknown request field"
    assert len(health_calls) == 1, "the client reads the capabilities once"


def _harness_bodies(capabilities: list[str], options: HarnessOptions) -> list[dict[str, object]]:
    bodies: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/health":
            return httpx.Response(200, json={"status": "ok", "capabilities": capabilities})
        bodies.append(json.loads(request.content))
        text = _frame("turn_result", "r", -1, final=True, event={"run_id": "r", "thread_id": "t"})
        return httpx.Response(200, text=text)

    async def scenario() -> None:
        async with _mock_client(handler) as client:
            request = TurnRequest(workspace="/repo", thread_id="t", model="harness:pi", prompt="hi", harness=options)
            async with aclosing(client.stream_turn(request)) as stream:
                async for _ in stream:
                    pass

    asyncio.run(scenario())
    return bodies


def test_confine_is_sent_only_when_it_is_on() -> None:
    capabilities = ["harness-backends", "harness-confine"]
    (off,) = _harness_bodies(capabilities, HarnessOptions(mode="read-only"))
    (on,) = _harness_bodies(capabilities, HarnessOptions(confine=True))
    assert "confine" not in off["harness"], "an older daemon rejects an unknown request field"  # type: ignore[operator]
    assert on["harness"]["confine"] is True  # type: ignore[index]


def test_confine_without_the_capability_raises_before_any_post() -> None:
    with pytest.raises(DaemonError, match="harness-confine.*cannot confine") as error:
        _harness_bodies(["harness-backends"], HarnessOptions(confine=True))
    assert error.value.status_code == 409


def test_turn_request_needs_exactly_one_of_thread_id_and_thread() -> None:
    base = {"workspace": "/repo", "model": "mock", "prompt": "hi"}
    assert TurnRequest(**base, thread_id="t").thread is None
    assert TurnRequest(**base, thread="new").thread_id is None
    assert TurnRequest(**base, thread="ephemeral").thread == "ephemeral"
    with pytest.raises(ValidationError, match="exactly one"):
        TurnRequest(**base)
    with pytest.raises(ValidationError, match="exactly one"):
        TurnRequest(**base, thread_id="t", thread="new")
    with pytest.raises(ValidationError):
        TurnRequest(**base, thread="current")  # type: ignore[arg-type]


def test_thread_fields_default_to_off_on_thread_models() -> None:
    assert NewThreadRequest(workspace="/repo").ephemeral is False
    info = ThreadInfo.model_validate(
        {
            "id": "i",
            "workspace": "/repo",
            "name": "n",
            "created_at": "2026-11-28T00:00:00Z",
            "updated_at": "2026-11-28T00:00:00Z",
            "short_id": "s",
        }
    )
    assert info.ephemeral is False


def test_stream_turn_omits_null_thread_fields_from_the_wire() -> None:
    bodies: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/health":
            return httpx.Response(200, json={"status": "ok", "capabilities": ["cancel", "thread-choice"]})
        bodies.append(json.loads(request.content))
        text = _frame("run_started", "r", 0, event={"run_id": "r"}) + _frame(
            "turn_result", "r", -1, final=True, event={"run_id": "r", "thread_id": "t"}
        )
        return httpx.Response(200, text=text)

    async def collect(client: Client, request: TurnRequest) -> None:
        async with aclosing(client.stream_turn(request)) as stream:
            async for _ in stream:
                pass

    async def scenario() -> None:
        async with _mock_client(handler) as client:
            await collect(client, TurnRequest(workspace="/repo", thread_id="t", model="mock", prompt="hi"))
            await collect(client, TurnRequest(workspace="/repo", thread="ephemeral", model="mock", prompt="hi"))

    asyncio.run(scenario())

    assert bodies[0]["thread_id"] == "t"
    assert "thread" not in bodies[0], "an older daemon rejects an unknown request field"
    assert bodies[1]["thread"] == "ephemeral"
    assert "thread_id" not in bodies[1]


_THREAD = {
    "id": "made-1",
    "workspace": "/repo",
    "name": "n",
    "created_at": "2026-11-28T00:00:00Z",
    "updated_at": "2026-11-28T00:00:00Z",
    "short_id": "s",
}


def _result_frame(run_id: str, thread_id: str, output: object) -> StreamEnvelope:
    response = TurnResponse(run_id=run_id, thread_id=thread_id, output=output)
    return StreamEnvelope(
        run_id=run_id,
        request_ordinal=-1,
        event_ordinal=-1,
        kind="turn_result",
        event=response.model_dump(mode="json"),
        final=True,
    )


def _started_frame(run_id: str, thread_id: str | None) -> StreamEnvelope:
    event = {"run_id": run_id} if thread_id is None else {"run_id": run_id, "thread_id": thread_id}
    return StreamEnvelope(run_id=run_id, request_ordinal=0, event_ordinal=0, kind="run_started", event=event)


def _text_frame(ordinal: int, text: str) -> StreamEnvelope:
    return StreamEnvelope(
        run_id="r",
        request_ordinal=ordinal,
        event_ordinal=ordinal,
        kind="model_event",
        event={"event_kind": "part_delta", "delta": {"part_delta_kind": "text", "content_delta": text}},
    )


def test_thread_fields_for_each_choice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    created: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        created.append(json.loads(request.content))
        return httpx.Response(200, json=_THREAD)

    async def scenario() -> list[dict[str, str]]:
        async with _mock_client(handler) as client:
            return [
                await client.thread_fields("/repo", "new"),
                await client.thread_fields("/repo", "ephemeral"),
                await client.thread_fields("/repo", "abc123"),
                # The library does not write the pointer for `new`, so `current` creates a thread.
                await client.thread_fields("/repo", "current"),
                await client.thread_fields("/repo", "current"),
            ]

    fields = asyncio.run(scenario())

    assert fields == [
        {"thread": "new"},
        {"thread": "ephemeral"},
        {"thread_id": "abc123"},
        {"thread_id": "made-1"},
        {"thread_id": "made-1"},
    ]
    assert len(created) == 1, "only the first `current` creates a thread"
    assert json.loads((tmp_path / "agentman" / "current.json").read_text()) == {"/repo": "made-1"}


def test_set_current_writes_the_pointer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    client = Client.__new__(Client)

    client.set_current("/repo", "t-9")

    assert asyncio.run(client.thread_fields("/repo", "current")) == {"thread_id": "t-9"}


def test_run_turn_calls_on_delta_for_text_and_returns_the_result() -> None:
    class FakeClient(Client):
        async def stream_turn(self, request: TurnRequest) -> AsyncGenerator[StreamEnvelope]:
            yield _started_frame("r", "t")
            yield _text_frame(1, "he")
            yield StreamEnvelope(
                run_id="r",
                request_ordinal=2,
                event_ordinal=2,
                kind="model_event",
                event={"event_kind": "part_start", "part": {"part_kind": "text", "content": "llo"}},
            )
            yield StreamEnvelope(
                run_id="r", request_ordinal=3, event_ordinal=3, kind="model_event", event={"event_kind": "other"}
            )
            yield _result_frame("r", "t", "hello")

    client = FakeClient.__new__(FakeClient)
    seen: list[str] = []
    request = TurnRequest(workspace="/repo", thread_id="t", model="mock", prompt="hi")

    response = asyncio.run(client.run_turn(request, seen.append))
    silent = asyncio.run(client.run_turn(request))

    assert seen == ["he", "llo"]
    assert response.output == silent.output == "hello"


def test_run_turn_raises_on_a_turn_error_frame() -> None:
    class FakeClient(Client):
        async def stream_turn(self, request: TurnRequest) -> AsyncGenerator[StreamEnvelope]:
            yield _final_error_frame()

    client = FakeClient.__new__(FakeClient)
    request = TurnRequest(workspace="/repo", thread_id="t", model="mock", prompt="hi")

    with pytest.raises(TurnStreamError):
        asyncio.run(client.run_turn(request))


def test_stream_turns_keeps_input_order_and_the_index_of_a_failed_input() -> None:
    class FakeClient(Client):
        async def stream_turn(self, request: TurnRequest) -> AsyncGenerator[StreamEnvelope]:
            number = int(request.prompt)
            # The first input finishes last.
            await asyncio.sleep(0.03 * (3 - number))
            yield _started_frame(f"run-{number}", f"thread-{number}")
            if number == 1:
                yield StreamEnvelope(
                    run_id="run-1",
                    request_ordinal=-1,
                    event_ordinal=-1,
                    kind="turn_error",
                    event={"error": "boom"},
                    final=True,
                )
                return
            yield _result_frame(f"run-{number}", f"thread-{number}", {"n": number})

    client = FakeClient.__new__(FakeClient)
    requests = [TurnRequest(workspace="/repo", thread="ephemeral", model="mock", prompt=str(n)) for n in range(3)]

    outcomes = asyncio.run(client.stream_turns(requests, concurrency=3))
    records = [outcome.as_record(f"in-{outcome.index}") for outcome in outcomes]

    assert records == [
        {"index": 0, "input": "in-0", "ok": True, "result": {"n": 0}, "run_id": "run-0", "thread_id": "thread-0"},
        {"index": 1, "input": "in-1", "ok": False, "error": "boom", "run_id": "run-1", "thread_id": "thread-1"},
        {"index": 2, "input": "in-2", "ok": True, "result": {"n": 2}, "run_id": "run-2", "thread_id": "thread-2"},
    ]


def test_turn_outcome_takes_the_ids_from_the_final_frame_and_allows_unknown_ids() -> None:
    class FakeClient(Client):
        async def stream_turn(self, request: TurnRequest) -> AsyncGenerator[StreamEnvelope]:
            yield _started_frame("r", None)
            yield _result_frame("r", "t-final", "out")

    client = FakeClient.__new__(FakeClient)
    request = TurnRequest(workspace="/repo", thread="new", model="mock", prompt="x")

    [outcome] = asyncio.run(client.stream_turns([request], concurrency=1))

    assert (outcome.run_id, outcome.thread_id) == ("r", "t-final")
    unknown = TurnOutcome(index=3, error=RuntimeError("bad"))
    assert unknown.as_record("q") == {
        "index": 3,
        "input": "q",
        "ok": False,
        "error": "bad",
        "run_id": None,
        "thread_id": None,
    }


_OLD_THREAD_FIELDS = {"workspace", "name"}
_OLD_TURN_FIELDS = set(TurnRequest.model_fields) - {"thread", "harness", "metadata", "run_id"}


def _old_daemon_handler(bodies: list[dict[str, object]], threads: list[int]) -> object:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/health":
            return httpx.Response(200, json={"status": "ok", "capabilities": ["cancel"]})
        body = json.loads(request.content)
        # An older daemon rejects any field that it does not know.
        unknown = set(body) - (_OLD_THREAD_FIELDS if request.url.path == "/v1/threads" else _OLD_TURN_FIELDS)
        if unknown:
            return httpx.Response(422, json={"detail": f"unknown fields {sorted(unknown)}"})
        if request.url.path == "/v1/threads":
            threads.append(1)
            return httpx.Response(200, json=_THREAD)
        bodies.append(body)
        text = _frame("run_started", "r", 0, event={"run_id": "r"}) + _frame(
            "turn_result", "r", -1, final=True, event={"run_id": "r", "thread_id": "made-1", "output": "ok"}
        )
        return httpx.Response(200, text=text)

    return handler


def test_thread_choice_falls_back_to_a_new_thread_on_a_daemon_without_the_capability() -> None:
    bodies: list[dict[str, object]] = []
    threads: list[int] = []

    async def scenario() -> list[TurnResponse]:
        async with _mock_client(_old_daemon_handler(bodies, threads)) as client:
            requests = [
                TurnRequest(workspace="/repo", thread="new", model="mock", prompt="a"),
                TurnRequest(workspace="/repo", thread="ephemeral", model="mock", prompt="b"),
                TurnRequest(workspace="/repo", thread="ephemeral", model="mock", prompt="c"),
            ]
            return [await client.run_turn(request) for request in requests]

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        responses = asyncio.run(scenario())

    assert [response.output for response in responses] == ["ok", "ok", "ok"]
    assert len(threads) == 3
    assert all(body["thread_id"] == "made-1" and "thread" not in body for body in bodies)
    fallback = [item for item in caught if issubclass(item.category, ThreadChoiceFallbackWarning)]
    assert len(fallback) == 1, "the warning is for the ephemeral choice and appears once for each client"


def test_new_thread_sends_no_ephemeral_key_by_default_and_works_on_an_old_daemon() -> None:
    threads: list[int] = []

    async def scenario() -> ThreadInfo:
        async with _mock_client(_old_daemon_handler([], threads)) as client:
            return await client.new_thread(workspace="/repo", name=None)

    thread = asyncio.run(scenario())

    assert thread.id == "made-1"
    assert threads == [1], "the old daemon accepted the body"


def test_new_thread_sends_ephemeral_true_only_when_the_daemon_lists_the_capability() -> None:
    bodies: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/health":
            return httpx.Response(200, json={"status": "ok", "capabilities": ["thread-choice"]})
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json=_THREAD)

    async def scenario() -> None:
        async with _mock_client(handler) as client:
            await client.new_thread(workspace="/repo")
            await client.new_thread(workspace="/repo", ephemeral=True)

    asyncio.run(scenario())

    assert "ephemeral" not in bodies[0]
    assert bodies[1]["ephemeral"] is True


def test_new_thread_refuses_an_ephemeral_thread_on_a_daemon_without_the_capability() -> None:
    threads: list[int] = []

    async def scenario() -> None:
        async with _mock_client(_old_daemon_handler([], threads)) as client:
            await client.new_thread(workspace="/repo", ephemeral=True)

    with pytest.raises(DaemonError, match="ephemeral"):
        asyncio.run(scenario())
    assert threads == []


def test_run_turn_fills_the_ids_before_a_failure() -> None:
    class FakeClient(Client):
        async def stream_turn(self, request: TurnRequest) -> AsyncGenerator[StreamEnvelope]:
            yield _started_frame("r", "t")
            yield StreamEnvelope(
                run_id="r", request_ordinal=1, event_ordinal=1, kind="turn_error", event={"error": "boom"}, final=True
            )

    client = FakeClient.__new__(FakeClient)
    request = TurnRequest(workspace="/repo", thread="new", model="mock", prompt="x")
    ids = TurnIds()

    with pytest.raises(TurnStreamError, match="boom"):
        asyncio.run(client.run_turn(request, ids=ids))

    assert (ids.run_id, ids.thread_id) == ("r", "t")


def test_list_threads_sends_include_ephemeral_only_when_true() -> None:
    queries: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        queries.append(dict(request.url.params))
        return httpx.Response(200, json={"threads": [_THREAD]})

    async def scenario() -> None:
        async with _mock_client(handler) as client:
            await client.list_threads(workspace="/repo")
            await client.list_threads(workspace="/repo", include_ephemeral=True)

    asyncio.run(scenario())

    assert queries == [{"workspace": "/repo"}, {"workspace": "/repo", "include_ephemeral": "true"}]


def test_stream_turn_refuses_harness_options_when_the_daemon_lacks_the_capability() -> None:
    posted: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/health":
            return httpx.Response(200, json={"status": "ok", "capabilities": ["cancel", "client-run-id"]})
        posted.append(request)
        return httpx.Response(200, text="")

    async def scenario() -> None:
        async with _mock_client(handler) as client:
            request = TurnRequest(
                workspace="/repo", thread_id="t", model="harness:claude", prompt="hi", harness=HarnessOptions()
            )
            async with aclosing(client.stream_turn(request)) as stream:
                async for _ in stream:
                    pass

    with pytest.raises(DaemonError, match="harness-backends"):
        asyncio.run(scenario())
    assert posted == []


def test_stream_turn_sends_harness_options_only_when_set() -> None:
    bodies: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/health":
            return httpx.Response(200, json={"status": "ok", "capabilities": ["cancel", "harness-backends"]})
        body = json.loads(request.content)
        bodies.append(body)
        text = _frame("turn_result", "r", -1, final=True, event={"run_id": "r", "thread_id": "t"})
        return httpx.Response(200, text=text)

    async def scenario() -> None:
        async with _mock_client(handler) as client:
            for options in (HarnessOptions(mode="read-only", extra_args=["--x"]), None):
                request = TurnRequest(
                    workspace="/repo", thread_id="t", model="harness:pi", prompt="hi", harness=options
                )
                async with aclosing(client.stream_turn(request)) as stream:
                    async for _ in stream:
                        pass

    asyncio.run(scenario())
    assert bodies[0]["harness"] == {
        "cwd": None,
        "timeout_seconds": 900,
        "mode": "read-only",
        "allowed_tools": None,
        "extra_args": ["--x"],
    }
    assert "harness" not in bodies[1], "an older daemon rejects an unknown request field"


def test_harness_backends_reads_the_health_field() -> None:
    rows = [{"name": "claude", "version": "2.1.291", "available": True}]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "ok", "capabilities": [], "harness_backends": rows})

    async def scenario() -> list[dict[str, object]]:
        async with _mock_client(handler) as client:
            return await client.harness_backends()

    assert asyncio.run(scenario()) == rows


def test_harness_backends_is_empty_for_an_older_daemon() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "ok", "capabilities": []})

    async def scenario() -> list[dict[str, object]]:
        async with _mock_client(handler) as client:
            return await client.harness_backends()

    assert asyncio.run(scenario()) == []


def test_harness_options_validate_the_limits() -> None:
    assert HarnessOptions().timeout_seconds == 900
    with pytest.raises(ValidationError):
        HarnessOptions(extra_args=["x"] * 17)
    with pytest.raises(ValidationError):
        HarnessOptions(mode="admin")  # ty: ignore[invalid-argument-type]
    with pytest.raises(ValidationError):
        HarnessOptions(timeout_seconds=0)
    with pytest.raises(ValidationError):
        HarnessOptions(unknown=1)  # ty: ignore[unknown-argument]


def test_run_metadata_reads_the_harness_record_and_ignores_unknown_fields() -> None:
    metadata = RunMetadata.model_validate(
        {"harness": {"backend": "codex", "argv": ["codex", "exec"], "exit_code": 0, "future": 1}}
    )
    assert metadata.harness is not None
    assert (metadata.harness.backend, metadata.harness.argv, metadata.harness.timed_out) == (
        "codex",
        ["codex", "exec"],
        False,
    )
    assert RunMetadata().harness is None
