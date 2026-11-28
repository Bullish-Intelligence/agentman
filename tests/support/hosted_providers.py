"""A fake hosted-provider server for wire tests.

One ASGI app answers the OpenAI Responses API, the Anthropic Messages API, and
the Gemini ``generateContent`` API. It needs no network and no real key. A test
points the provider SDKs at it with ``OPENAI_BASE_URL``, ``ANTHROPIC_BASE_URL``,
and ``GOOGLE_GEMINI_BASE_URL``.

A request that carries the ``final_result`` tool is a typed-output request. The
fake answers it with a call of that tool. Any other request gets plain text.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import MutableMapping
from typing import Any

from support.openai_transport import _send_json

TOOL = "final_result"


class FakeHosted:
    """Answer hosted-provider requests and keep each request for assertions."""

    def __init__(self, *, text: str = "hello from the fake", output: dict[str, Any] | None = None, delay: float = 0.0):
        self.text = text
        self.output = output if output is not None else {"title": "hello", "rating": 4}
        self.delay = delay
        self.requests: list[tuple[str, dict[str, Any], dict[str, str]]] = []

    async def __call__(self, scope: MutableMapping[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return
        body = b""
        while True:
            event = await receive()
            body += event.get("body", b"")
            if not event.get("more_body", False):
                break
        request = json.loads(body) if body else {}
        path = str(scope["path"])
        headers = {key.decode().lower(): value.decode() for key, value in scope["headers"]}
        self.requests.append((path, request, headers))
        if self.delay:
            await asyncio.sleep(self.delay)
        typed = TOOL in json.dumps(request.get("tools", []))
        if path.endswith("/responses"):
            payload = self._openai(request, typed)
        elif path.endswith("/messages"):
            payload = self._anthropic(request, typed)
        elif path.endswith(":generateContent"):
            payload = self._google(typed)
        else:
            await _send_json(send, 404, {"error": {"message": f"no route {path}"}})
            return
        await _send_json(send, 200, payload)

    def _openai(self, request: dict[str, Any], typed: bool) -> dict[str, Any]:
        if typed:
            item: dict[str, Any] = {
                "type": "function_call",
                "id": "fc_1",
                "call_id": "call_1",
                "name": TOOL,
                "arguments": json.dumps(self.output),
                "status": "completed",
            }
        else:
            item = {
                "type": "message",
                "id": "msg_1",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": self.text, "annotations": []}],
            }
        return {
            "id": "resp_1",
            "object": "response",
            "created_at": 0,
            "model": request.get("model", "fake"),
            "status": "completed",
            "output": [item],
            "parallel_tool_calls": True,
            "tool_choice": "auto",
            "tools": [],
            "usage": {
                "input_tokens": 7,
                "output_tokens": 3,
                "total_tokens": 10,
                "input_tokens_details": {"cached_tokens": 0},
                "output_tokens_details": {"reasoning_tokens": 0},
            },
        }

    def _anthropic(self, request: dict[str, Any], typed: bool) -> dict[str, Any]:
        if typed:
            content: list[dict[str, Any]] = [{"type": "tool_use", "id": "toolu_1", "name": TOOL, "input": self.output}]
        else:
            content = [{"type": "text", "text": self.text}]
        return {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": request.get("model", "fake"),
            "content": content,
            "stop_reason": "tool_use" if typed else "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 7, "output_tokens": 3},
        }

    def _google(self, typed: bool) -> dict[str, Any]:
        part: dict[str, Any] = {"functionCall": {"name": TOOL, "args": self.output}} if typed else {"text": self.text}
        return {
            "candidates": [{"content": {"role": "model", "parts": [part]}, "finishReason": "STOP", "index": 0}],
            "usageMetadata": {"promptTokenCount": 7, "candidatesTokenCount": 3, "totalTokenCount": 10},
            "modelVersion": "fake",
        }
