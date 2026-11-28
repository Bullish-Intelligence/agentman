"""Parse the JSON output of each host. Tolerate unknown fields and unknown lines.

The shapes come from project 013 ``EVIDENCE.md``. A live check of each host
confirms them. A field that is absent gives ``None``, never a guess.

- Claude prints one JSON object (``--output-format json``).
- Codex prints JSON Lines (``--json``).
- Pi prints JSON Lines (``--mode json``).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

_NO_VALUE: Any = object()
"""Marks a structured output that the host did not give."""


@dataclass
class HostOutput:
    """What the daemon reads from the output of a host."""

    final_text: str | None = None
    structured: Any = _NO_VALUE
    session_id: str | None = None
    # Reported token counts: input, output, cache_read, cache_write. ``None`` when the host reports none.
    usage: dict[str, int] | None = None
    cost_usd: float | None = None
    # The error text that the host printed inside its output, for a run that failed.
    error: str | None = None

    @property
    def has_structured(self) -> bool:
        return self.structured is not _NO_VALUE


def parse_output(host: str, stdout: str) -> HostOutput:
    """Parse the stdout of ``host``."""
    if host == "claude":
        return _parse_claude(stdout)
    if host == "codex":
        return _parse_codex(stdout)
    if host == "pi":
        return _parse_pi(stdout)
    raise ValueError(f"unknown harness host {host!r}")


def _parse_claude(stdout: str) -> HostOutput:
    result = _last_object(stdout, key="type", value="result") or _last_object(stdout)
    if result is None:
        return HostOutput()
    output = HostOutput(session_id=_text(result.get("session_id")), cost_usd=_number(result.get("total_cost_usd")))
    text = result.get("result")
    if isinstance(text, str):
        output.final_text = text
    if "structured_output" in result and result["structured_output"] is not None:
        output.structured = result["structured_output"]
        if output.final_text is None:
            output.final_text = json.dumps(output.structured)
    usage = result.get("usage")
    if isinstance(usage, dict):
        output.usage = _usage(
            usage.get("input_tokens"),
            usage.get("output_tokens"),
            usage.get("cache_read_input_tokens"),
            usage.get("cache_creation_input_tokens"),
        )
    if result.get("is_error") is True:
        output.error = output.final_text or _text(result.get("subtype")) or "the host reported an error"
    return output


def _parse_codex(stdout: str) -> HostOutput:
    output = HostOutput()
    for event in _objects(stdout):
        kind = event.get("type")
        if kind == "thread.started":
            output.session_id = _text(event.get("thread_id")) or output.session_id
        elif kind == "item.completed":
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                output.final_text = item["text"]
        elif kind == "turn.completed":
            usage = event.get("usage")
            if isinstance(usage, dict):
                output.usage = _usage(
                    usage.get("input_tokens"), usage.get("output_tokens"), usage.get("cached_input_tokens"), None
                )
        elif kind in ("turn.failed", "error"):
            output.error = _error_text(event) or output.error or "the host reported an error"
    return output


def _parse_pi(stdout: str) -> HostOutput:
    output = HostOutput()
    from_end: str | None = None
    totals: dict[str, int] = {}
    cost = 0.0
    saw_cost = False
    for event in _objects(stdout):
        kind = event.get("type")
        if kind == "session":
            output.session_id = _text(event.get("id")) or output.session_id
        elif kind == "message_end":
            message = event.get("message")
            if not (isinstance(message, dict) and message.get("role") == "assistant"):
                continue
            text = _pi_text(message)
            if text is not None:
                output.final_text = text
            if message.get("stopReason") == "error":
                output.error = _text(message.get("errorMessage")) or "the host reported an error"
            usage = message.get("usage")
            if isinstance(usage, dict):
                counts = _usage(
                    usage.get("input"), usage.get("output"), usage.get("cacheRead"), usage.get("cacheWrite")
                )
                for name, value in (counts or {}).items():
                    totals[name] = totals.get(name, 0) + value
                price = usage.get("cost")
                total = _number(price.get("total")) if isinstance(price, dict) else None
                if total is not None:
                    cost += total
                    saw_cost = True
        elif kind == "agent_end":
            messages = event.get("messages")
            if isinstance(messages, list):
                for message in messages:
                    if isinstance(message, dict) and message.get("role") == "assistant":
                        from_end = _pi_text(message) or from_end
    if output.final_text is None:
        output.final_text = from_end
    output.usage = totals or None
    output.cost_usd = cost if saw_cost else None
    return output


def _pi_text(message: dict[str, Any]) -> str | None:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        words = [
            block["text"]
            for block in content
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
        ]
        return "".join(words) if words else None
    return None


def _error_text(event: dict[str, Any]) -> str | None:
    error = event.get("error")
    if isinstance(error, dict):
        return _text(error.get("message"))
    return _text(error) or _text(event.get("message"))


def _objects(stdout: str) -> list[dict[str, Any]]:
    """Return each line that is a JSON object. Skip every other line."""
    found: list[dict[str, Any]] = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            found.append(value)
    return found


def _last_object(stdout: str, *, key: str | None = None, value: str | None = None) -> dict[str, Any] | None:
    """Return the last JSON object of the output.

    The output is one JSON value, which can span lines. When it is not, the
    function reads the lines, so a host that prints a warning first still works.
    """
    try:
        whole = json.loads(stdout)
    except ValueError:
        whole = None
    candidates = [whole] if isinstance(whole, dict) else _objects(stdout)
    for candidate in reversed(candidates):
        if key is None or candidate.get(key) == value:
            return candidate
    return None


def _usage(input_tokens: Any, output_tokens: Any, cache_read: Any, cache_write: Any) -> dict[str, int] | None:
    counts = {
        "input": _count(input_tokens),
        "output": _count(output_tokens),
        "cache_read": _count(cache_read),
        "cache_write": _count(cache_write),
    }
    if all(value is None for value in counts.values()):
        return None
    return {name: value or 0 for name, value in counts.items()}


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


__all__ = ["HostOutput", "parse_output"]
