"""SSE frames that carry U+2028, U+2029 or U+0085 in the text.

``str.splitlines()`` cuts a line at these characters. A client that used it
cut the ``data:`` line inside a JSON string, and validation failed with
``Invalid JSON: EOF while parsing a string``.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import aclosing

import httpx
import pytest

from agentman.client import Client, _parse_frame
from agentman.daemon import _sse_frame
from agentman.protocol import StreamEnvelope, TurnRequest

LINE_BREAKS = ["\u2028", "\u2029", "\u0085"]
TEXT = "before \u2028 middle \u2029 after \u0085 end"


def _envelope(text: str, ordinal: int = 0, *, final: bool = False) -> StreamEnvelope:
    return StreamEnvelope(
        run_id="run-1",
        request_ordinal=0,
        event_ordinal=ordinal,
        kind="model_event",
        event={"event_kind": "part_delta", "delta": {"part_delta_kind": "text", "content_delta": text}},
        final=final,
    )


def _text(envelope: StreamEnvelope) -> str:
    return str(envelope.event["delta"]["content_delta"])  # type: ignore[index]


def _raw_frame(envelope: StreamEnvelope) -> str:
    """Build a frame the way an older daemon did, with the characters raw."""
    return f"event: {envelope.kind}\ndata: {envelope.model_dump_json()}\n\n"


@pytest.mark.parametrize("char", LINE_BREAKS)
def test_the_server_frame_has_no_raw_line_break_characters(char: str) -> None:
    frame = _sse_frame(_envelope(f"a{char}b")).decode()
    for raw in LINE_BREAKS:
        assert raw not in frame
    assert frame.count("\n") == 3


@pytest.mark.parametrize("char", LINE_BREAKS)
def test_the_server_frame_round_trips_through_parse_frame(char: str) -> None:
    envelope = _envelope(f"a{char}b")
    frame = _sse_frame(envelope).decode().removesuffix("\n\n")
    parsed = _parse_frame(frame)
    assert parsed == envelope
    assert _text(parsed) == f"a{char}b"


def test_the_server_frame_json_has_the_same_meaning() -> None:
    envelope = _envelope(TEXT)
    data = _sse_frame(envelope).decode().split("\n")[1].removeprefix("data: ")
    assert json.loads(data) == json.loads(envelope.model_dump_json())


@pytest.mark.parametrize("char", LINE_BREAKS)
def test_parse_frame_reads_a_frame_with_raw_characters(char: str) -> None:
    envelope = _envelope(f"a{char}b")
    parsed = _parse_frame(_raw_frame(envelope).removesuffix("\n\n"))
    assert parsed == envelope


def test_parse_frame_strips_a_carriage_return_at_the_line_end() -> None:
    envelope = _envelope("x")
    parsed = _parse_frame(f"event: model_event\r\ndata: {envelope.model_dump_json()}\r\n")
    assert parsed == envelope


async def _chunks(frames: list[str]) -> AsyncIterator[bytes]:
    """Yield the frames as bytes, cut before and after each special character."""
    text = "".join(frames)
    pieces: list[str] = []
    current = ""
    for char in text:
        if char in LINE_BREAKS:
            pieces.extend([current, char])
            current = ""
        else:
            current += char
    pieces.append(current)
    for piece in pieces:
        if piece:
            yield piece.encode()


@pytest.mark.parametrize("escaped", [True, False])
def test_stream_turn_reads_frames_split_at_the_character(escaped: bool) -> None:
    envelopes = [_envelope(TEXT, 0), _envelope(TEXT, 1, final=True)]
    frames = [(_sse_frame(e).decode() if escaped else _raw_frame(e)) for e in envelopes]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/health":
            return httpx.Response(200, json={"status": "ok", "capabilities": []})
        return httpx.Response(200, content=_chunks(frames))

    async def scenario() -> list[StreamEnvelope]:
        client = Client("/tmp/agentman-test.sock")
        client._client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler),  # type: ignore[arg-type]
            base_url="http://agentman",
        )
        async with client:
            request = TurnRequest(workspace="/repo", thread_id="t", model="mock", prompt="hi")
            async with aclosing(client.stream_turn(request)) as stream:
                return [envelope async for envelope in stream]

    received = asyncio.run(scenario())
    assert [_text(e) for e in received] == [TEXT, TEXT]
