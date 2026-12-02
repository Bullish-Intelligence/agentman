"""The socket client. Drains SSE for ``send`` and ``pipe``.

The normal development path uses a foreground ``agentman serve`` process. The
daemon also supports systemd socket activation, but there is still no
spawn-if-absent fallback in the client: a missing socket reports a clear
message naming the foreground command.
"""

from __future__ import annotations

import asyncio
import warnings
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import aclosing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from agentman.discovery import read_current_thread, write_current_thread
from agentman.protocol import (
    HARNESS_CAPABILITY,
    HARNESS_CONFINE_CAPABILITY,
    PROTOCOL_VERSION,
    CancelRequest,
    CancelResponse,
    NewThreadRequest,
    ResumeRequest,
    ResumeResponse,
    RunInfo,
    StatusRequest,
    StatusView,
    StreamEnvelope,
    ThreadInfo,
    ThreadList,
    ThreadRef,
    ThreadView,
    TurnRequest,
    TurnResponse,
)


class DaemonNotRunning(Exception):
    """The socket is absent, so ``agentman serve`` is not running."""


class DaemonError(Exception):
    """The daemon answered with an error.

    ``status_code`` lets the CLI distinguish an HTTP configuration/infrastructure
    failure from a result finding without changing the daemon protocol.
    """

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class TurnStreamError(Exception):
    """The daemon completed a turn stream without a turn result."""


class ThreadChoiceFallbackWarning(UserWarning):
    """The daemon cannot hide an ephemeral thread, so the turn uses a normal new thread."""


@dataclass(frozen=True)
class TurnOutcome:
    """One collected turn result, kept in input order by ``stream_turns``.

    ``run_id`` and ``thread_id`` are ``None`` when the stream did not name them.
    """

    index: int
    response: TurnResponse | None = None
    error: Exception | None = None
    run_id: str | None = None
    thread_id: str | None = None

    def as_record(self, input_text: str) -> dict[str, Any]:
        """Return the output record of this turn. ``result`` is the raw output, not validated."""
        record: dict[str, Any] = {"index": self.index, "input": input_text}
        if self.response is not None and self.error is None:
            record.update(ok=True, result=self.response.output)
        else:
            record.update(ok=False, error=str(self.error) if self.error is not None else "the turn has no result")
        record.update(run_id=self.run_id, thread_id=self.thread_id)
        return record


@dataclass
class TurnIds:
    """The ids that a stream names. ``run_turn`` fills them, even when the turn fails."""

    run_id: str | None = None
    thread_id: str | None = None


# A thread choice is "current", "new", "ephemeral", or a full thread id.
ThreadChoice = str

METADATA_CAPABILITY = "run-metadata"
THREAD_CHOICE_CAPABILITY = "thread-choice"


class Client:
    """An async client over the daemon's Unix socket."""

    # The daemon capabilities, read once from the health endpoint.
    _capability_cache: list[str] | None = None
    # The fallback warning appears once for each client.
    _fallback_warned = False

    def __init__(self, socket_path: str | Path, *, timeout: float = 300.0) -> None:
        self.socket_path = str(socket_path)
        transport = httpx.AsyncHTTPTransport(uds=self.socket_path)
        self._client = httpx.AsyncClient(transport=transport, base_url="http://agentman", timeout=timeout)
        # A turn can stay silent for a long time. A read timeout would close the
        # stream, and the daemon cancels a turn when its client disconnects.
        self._stream_timeout = httpx.Timeout(timeout, read=None)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> Client:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    # -- reads -----------------------------------------------------------------

    async def health(self) -> bool:
        try:
            response = await self._client.get("/v1/health")
        except httpx.TransportError:
            return False
        return response.status_code == httpx.codes.OK

    async def capabilities(self) -> list[str]:
        """Return the capabilities the daemon lists. The client reads them once and keeps them."""
        if self._capability_cache is None:
            self._capability_cache = await self._read_capabilities()
        return list(self._capability_cache)

    async def harness_backends(self) -> list[dict[str, Any]]:
        """Return the harness hosts that the daemon reports, as ``{name, version, available}`` rows.

        An older daemon reports none, so the list is empty.
        """
        payload = await self._get("/v1/health")
        rows = payload.get("harness_backends") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            return []
        return [row for row in rows if isinstance(row, dict)]

    async def _read_capabilities(self) -> list[str]:
        payload = await self._get("/v1/health")
        if not isinstance(payload, dict):
            return []
        capabilities = payload.get("capabilities")
        if not isinstance(capabilities, list):
            return []
        return [value for value in capabilities if isinstance(value, str)]

    async def new_thread(self, *, workspace: str, name: str | None = None, ephemeral: bool = False) -> ThreadInfo:
        """Create a thread.

        An older daemon rejects an unknown request field, so the body has no
        ``ephemeral`` key unless it is true. An ephemeral thread needs the
        ``thread-choice`` capability. Without it, this method raises ``DaemonError``.
        """
        if ephemeral and THREAD_CHOICE_CAPABILITY not in await self.capabilities():
            raise DaemonError(
                f"the daemon does not list the {THREAD_CHOICE_CAPABILITY!r} capability, "
                "so it cannot create an ephemeral thread; upgrade the daemon or create a normal thread",
                status_code=409,
            )
        body = NewThreadRequest(workspace=workspace, name=name, ephemeral=ephemeral).model_dump(mode="json")
        if not ephemeral:
            del body["ephemeral"]
        payload = await self._post("/v1/threads", body)
        return ThreadInfo.model_validate(payload)

    async def list_threads(self, *, workspace: str, include_ephemeral: bool = False) -> list[ThreadInfo]:
        params = {"workspace": workspace}
        if include_ephemeral:
            # An older daemon does not know this parameter, so send it only when set.
            params["include_ephemeral"] = "true"
        payload = await self._get("/v1/threads", params=params)
        return ThreadList.model_validate(payload).threads

    async def resolve_thread(self, *, workspace: str, name: str) -> ThreadInfo:
        request = ThreadRef(workspace=workspace, name=name)
        payload = await self._post("/v1/threads/resolve", request.model_dump(mode="json"))
        return ThreadInfo.model_validate(payload)

    async def get_thread(self, thread_id: str) -> ThreadView:
        payload = await self._get(f"/v1/threads/{thread_id}")
        return ThreadView.model_validate(payload)

    async def get_run(self, run_id: str) -> RunInfo:
        payload = await self._get(f"/v1/runs/{run_id}")
        return RunInfo.model_validate(payload)

    async def status(self, *, workspace: str, thread_id: str | None = None, name: str | None = None) -> StatusView:
        payload = await self._post(
            "/v1/status",
            StatusRequest(workspace=workspace, thread_id=thread_id, name=name).model_dump(mode="json"),
        )
        return StatusView.model_validate(payload)

    async def resume(self, *, workspace: str, run_id: str) -> ResumeResponse:
        payload = await self._post(
            "/v1/resume", ResumeRequest(workspace=workspace, run_id=run_id).model_dump(mode="json")
        )
        return ResumeResponse.model_validate(payload)

    async def cancel_run(self, run_id: str, *, workspace: str) -> CancelResponse:
        payload = await self._post(
            f"/v1/runs/{run_id}/cancel",
            CancelRequest(workspace=workspace).model_dump(mode="json"),
        )
        return CancelResponse.model_validate(payload)

    # -- the turn --------------------------------------------------------------

    async def thread_fields(self, workspace: str, choice: ThreadChoice) -> dict[str, str]:
        """Return the thread fields of a ``TurnRequest`` for a thread choice.

        ``current`` reads the pointer of the workspace. With no pointer, it
        creates an unnamed thread and writes the pointer. ``new`` and
        ``ephemeral`` go to the daemon, and the library does not write the
        pointer for them. Use ``set_current`` for that. Any other value is a
        thread id.
        """
        if choice == "current":
            thread_id = read_current_thread(workspace)
            if thread_id is None:
                thread_id = (await self.new_thread(workspace=workspace, name=None)).id
                write_current_thread(workspace, thread_id)
            return {"thread_id": thread_id}
        if choice in ("new", "ephemeral"):
            return {"thread": choice}
        return {"thread_id": choice}

    def set_current(self, workspace: str, thread_id: str) -> None:
        """Make a thread the current thread of a workspace."""
        write_current_thread(workspace, thread_id)

    async def run_turn(
        self,
        request: TurnRequest,
        on_delta: Callable[[str], None] | None = None,
        ids: TurnIds | None = None,
    ) -> TurnResponse:
        """Run one turn and return its result.

        Call ``on_delta`` with each text delta when it is given. Raise
        ``TurnStreamError`` when the stream ends without a result. Pass a
        ``TurnIds`` to read the run id and thread id that the stream named,
        also after a failure.
        """
        return await self._drain(request, on_delta, ids if ids is not None else TurnIds())

    async def _drain(self, request: TurnRequest, on_delta: Callable[[str], None] | None, ids: TurnIds) -> TurnResponse:
        final: TurnResponse | None = None
        async with aclosing(self.stream_turn(request)) as stream:
            async for envelope in stream:
                if envelope.kind == "turn_error":
                    message = envelope.event.get("error")
                    raise TurnStreamError(message if isinstance(message, str) else "the daemon reported a failed turn")
                if envelope.kind == "run_started":
                    ids.run_id = envelope.run_id
                    thread_id = envelope.event.get("thread_id")
                    if isinstance(thread_id, str):
                        ids.thread_id = thread_id
                elif not envelope.final:
                    text = _text_delta(envelope)
                    if text and on_delta is not None:
                        on_delta(text)
                elif envelope.kind == "turn_result":
                    final = TurnResponse.model_validate(envelope.event)
                else:
                    raise TurnStreamError(f"the daemon sent unknown final frame {envelope.kind!r}")
        if final is None:
            raise TurnStreamError("the daemon ended the stream without a result")
        ids.run_id = final.run_id
        ids.thread_id = ids.thread_id or final.thread_id
        return final

    async def stream_turn(self, request: TurnRequest) -> AsyncGenerator[StreamEnvelope]:
        """Stream the frames of one turn.

        The first frame has kind ``run_started`` and carries the run id. Set
        ``request.run_id`` to choose the id. The daemon must list the
        ``client-run-id`` capability, or this method raises ``DaemonError``.
        """
        async with aclosing(self._raw_stream(request)) as raw, aclosing(_deduplicate(raw)) as unique:
            async for envelope in unique:
                yield envelope

    async def stream_turns(self, requests: list[TurnRequest], *, concurrency: int) -> list[TurnOutcome]:
        """Collect several normal turn streams with a local in-flight bound.

        The semaphore belongs to this invocation and only gates socket requests
        created here. It never crosses the daemon boundary or wraps runtime
        execution.
        """
        if concurrency <= 0:
            raise ValueError("concurrency must be positive")
        limiter = asyncio.Semaphore(concurrency)

        async def one(index: int, request: TurnRequest) -> TurnOutcome:
            ids = TurnIds(thread_id=request.thread_id)
            async with limiter:
                try:
                    response = await self._drain(request, None, ids)
                except Exception as error:
                    return TurnOutcome(index=index, error=error, run_id=ids.run_id, thread_id=ids.thread_id)
                return TurnOutcome(index=index, response=response, run_id=ids.run_id, thread_id=ids.thread_id)

        return list(await asyncio.gather(*(one(index, request) for index, request in enumerate(requests))))

    async def _raw_stream(self, request: TurnRequest) -> AsyncGenerator[StreamEnvelope]:
        if request.run_id is not None and "client-run-id" not in await self.capabilities():
            raise DaemonError(
                "the daemon does not support a client run id; upgrade the daemon or send no run_id",
                status_code=409,
            )
        if request.metadata is not None and METADATA_CAPABILITY not in await self.capabilities():
            raise DaemonError(
                f"the daemon does not list the {METADATA_CAPABILITY!r} capability, so it cannot store run metadata; "
                "upgrade the daemon or send the turn without metadata",
                status_code=409,
            )
        if request.harness is not None and HARNESS_CAPABILITY not in await self.capabilities():
            raise DaemonError(
                f"the daemon does not list the {HARNESS_CAPABILITY!r} capability, so it cannot run a harness turn; "
                "upgrade the daemon, install a host program, or send the turn without `harness`",
                status_code=409,
            )
        if (
            request.harness is not None
            and request.harness.confine
            and HARNESS_CONFINE_CAPABILITY not in await self.capabilities()
        ):
            raise DaemonError(
                f"the daemon does not list the {HARNESS_CONFINE_CAPABILITY!r} capability, so it cannot confine a "
                "harness turn; upgrade the daemon, install bwrap on the daemon PATH, or send the turn without "
                "`confine`",
                status_code=409,
            )
        if request.thread is not None and THREAD_CHOICE_CAPABILITY not in await self.capabilities():
            request = await self._thread_choice_fallback(request)
        data = request.model_dump(mode="json")
        # An older daemon rejects an unknown request field, even a null one.
        for name in ("run_id", "thread_id", "thread", "metadata", "harness"):
            if data[name] is None:
                del data[name]
        # The same holds for `confine`: send it only when it is on.
        if data.get("harness") is not None and not data["harness"].get("confine"):
            data["harness"].pop("confine", None)
        try:
            async with self._client.stream("POST", "/v1/turns", json=data, timeout=self._stream_timeout) as response:
                if response.status_code != httpx.codes.OK:
                    body = (await response.aread()).decode()
                    raise DaemonError(
                        f"daemon returned {response.status_code}: {body}", status_code=response.status_code
                    )
                buffer = ""
                async for chunk in response.aiter_text():
                    buffer += chunk
                    while "\n\n" in buffer:
                        frame, buffer = buffer.split("\n\n", 1)
                        envelope = _parse_frame(frame)
                        if envelope is not None:
                            yield envelope
        except httpx.ConnectError as error:
            raise DaemonNotRunning(f"cannot connect to {self.socket_path}; start `agentman serve`") from error

    async def _thread_choice_fallback(self, request: TurnRequest) -> TurnRequest:
        """Create the thread here, for a daemon that does not list ``thread-choice``."""
        if request.thread == "ephemeral" and not self._fallback_warned:
            self._fallback_warned = True
            warnings.warn(
                f"the daemon does not list the {THREAD_CHOICE_CAPABILITY!r} capability, "
                "so an ephemeral thread is a normal new thread and stays listed",
                ThreadChoiceFallbackWarning,
                stacklevel=2,
            )
        thread = await self.new_thread(workspace=request.workspace, name=None)
        return request.model_copy(update={"thread": None, "thread_id": thread.id})

    # -- transport -------------------------------------------------------------

    async def _get(self, path: str, params: dict[str, str] | None = None) -> object:
        try:
            response = await self._client.get(path, params=params)
        except httpx.ConnectError as error:
            raise DaemonNotRunning(f"cannot connect to {self.socket_path}; start `agentman serve`") from error
        return _decode(response)

    async def _post(self, path: str, payload: object) -> object:
        try:
            response = await self._client.post(path, json=payload)
        except httpx.ConnectError as error:
            raise DaemonNotRunning(f"cannot connect to {self.socket_path}; start `agentman serve`") from error
        return _decode(response)


def _decode(response: httpx.Response) -> object:
    if response.status_code != httpx.codes.OK:
        raise DaemonError(f"daemon returned {response.status_code}: {response.text}", status_code=response.status_code)
    return response.json()


def _text_delta(envelope: StreamEnvelope) -> str | None:
    """Return the text of a text part event, or ``None`` for any other event."""
    event = envelope.event
    kind = event.get("event_kind")
    if kind == "part_delta":
        delta = event.get("delta", {})
        if delta.get("part_delta_kind") == "text":
            return delta.get("content_delta") or None
    elif kind == "part_start":
        part = event.get("part", {})
        if part.get("part_kind") == "text":
            return part.get("content") or None
    return None


def _parse_frame(frame: str) -> StreamEnvelope | None:
    # Split on "\n" only. str.splitlines() also cuts at U+2028, U+2029, U+0085
    # and other control characters. Those can occur inside the JSON text.
    for raw_line in frame.split("\n"):
        line = raw_line.removesuffix("\r")
        if line.startswith("data: "):
            envelope = StreamEnvelope.model_validate_json(line[len("data: ") :])
            if envelope.protocol != PROTOCOL_VERSION:
                raise DaemonError(
                    f"daemon protocol {envelope.protocol} is incompatible with client protocol {PROTOCOL_VERSION}",
                    status_code=409,
                )
            return envelope
    return None


async def _deduplicate(
    source: AsyncIterator[StreamEnvelope],
) -> AsyncGenerator[StreamEnvelope]:
    """Drop repeated frames on ``(run_id, event ordinal)``.

    The event ordinal is one sequence for the whole run, so it alone names an
    event. DBOS may re-execute a step after a crash, so events can repeat. A
    replayed step yields the same ordinals, and this function drops the copies.
    The ``run_started`` frame has ordinal ``0``. The final frame has ordinal
    ``-1``. Only one final frame exists per turn.
    The record is authoritative and complete either way.
    """
    seen: set[tuple[str, int]] = set()
    async for envelope in source:
        key = (envelope.run_id, envelope.event_ordinal)
        if key in seen:
            continue
        seen.add(key)
        yield envelope


__all__ = [
    "THREAD_CHOICE_CAPABILITY",
    "Client",
    "DaemonError",
    "DaemonNotRunning",
    "ThreadChoice",
    "ThreadChoiceFallbackWarning",
    "TurnOutcome",
    "TurnStreamError",
]
