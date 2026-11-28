"""The stdout text of ``send`` and ``pipe``. One path serves every output mode.

A record is the dict that ``TurnOutcome.as_record`` returns, after the CLI
replaces ``result`` with the validated output. Records are in input order.

Modes:

- ``text``, ``jsonl``, ``json``: the three ``--format`` values.
- ``legacy``: the output of ``--json`` without ``--format``.
- ``live``: the output of ``pipe --each`` with no output option.
"""

from __future__ import annotations

import json
from typing import Any

FORMATS = ("text", "jsonl", "json")
LEGACY = "legacy"
LIVE = "live"


def render(mode: str, records: list[dict[str, Any]], *, each: bool) -> str:
    """Return the stdout text for the records of one turn or one fan-out."""
    done = [record for record in records if record["ok"]]
    if mode == "text":
        return "".join(f"{_text(record['result'])}\n" for record in done)
    if mode == "jsonl":
        return "".join(f"{json.dumps(record)}\n" for record in records)
    if mode == "json":
        if each:
            return f"{json.dumps([record['result'] if record['ok'] else None for record in records])}\n"
        return "".join(f"{json.dumps(record['result'])}\n" for record in done)
    if mode == LEGACY:
        return "".join(f"{json.dumps(record['result'])}\n" for record in done)
    if mode == LIVE:
        return "".join(f"[{record['index'] + 1}]\n{_plain(record['result'])}\n" for record in done)
    raise ValueError(f"unknown output mode {mode!r}")


def _plain(result: Any) -> str:
    return result if isinstance(result, str) else json.dumps(result)


def _text(result: Any) -> str:
    return result if isinstance(result, str) else json.dumps(result, separators=(",", ":"))
