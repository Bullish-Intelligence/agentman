"""A fake harness host for tests. It never calls a model.

Run it as ``python fake_host.py <shape> [host argv...]``. ``shape`` is ``claude``,
``codex``, or ``pi``. The script prints the output shape of that host. The
environment variable ``FAKE_HOST`` holds a JSON object that sets the behavior:

- ``reply``: the final message. Default ``"fake reply"``.
- ``session``: the session id that Codex reports. Default ``"codex-session-1"``.
- ``usage``: print token counts. Default ``true``.
- ``sleep``: seconds to sleep before the output.
- ``ignore_sigterm``: ignore SIGTERM.
- ``exit_code``: the exit code. Default 0.
- ``non_json``: print a plain text line, not the host shape.
- ``stderr``: text for stderr.
- ``capture``: a path. The script writes its argv, stdin, cwd, env, and prompt file there.
- ``child``: start a child in the same group that ignores SIGTERM. Its pid is in the capture.
- ``huge``: print this many bytes of filler before the output.
- ``early``: text for stdout, printed and flushed before the sleep.
- ``log``: a path. The script appends one line with its pid, so a test can count starts.

``--version`` prints a version line and exits 0.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time

VERSIONS = {"claude": "2.1.291 (Claude Code)", "codex": "codex-cli 0.160.1", "pi": "1.0.4"}


def main() -> int:
    shape, argv = sys.argv[1], sys.argv[2:]
    behavior = json.loads(os.environ.get("FAKE_HOST", "{}"))
    if "--version" in argv:
        print(VERSIONS[shape])
        return 0
    if behavior.get("ignore_sigterm"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    stdin_text = "" if shape == "pi" else sys.stdin.read()
    child_pid = None
    if behavior.get("child"):
        child = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(600)",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        child_pid = child.pid
    if behavior.get("capture"):
        _capture(behavior["capture"], shape, argv, stdin_text, child_pid)
    if behavior.get("log"):
        with open(behavior["log"], "a", encoding="utf-8") as handle:
            handle.write(f"{os.getpid()}\n")
    if behavior.get("stderr"):
        print(behavior["stderr"], file=sys.stderr, flush=True)
    if behavior.get("early"):
        print(behavior["early"], flush=True)
    time.sleep(float(behavior.get("sleep", 0)))
    if behavior.get("huge"):
        sys.stdout.write("x" * int(behavior["huge"]))
        sys.stdout.flush()
    reply = behavior.get("reply", "fake reply")
    if behavior.get("non_json"):
        print(reply)
    else:
        _PRINT[shape](argv, reply, behavior)
    return int(behavior.get("exit_code", 0))


def _capture(path: str, shape: str, argv: list[str], stdin_text: str, child_pid: int | None) -> None:
    record: dict[str, object] = {
        "argv": argv,
        "stdin": stdin_text,
        "cwd": os.getcwd(),
        "env": dict(os.environ),
        "pid": os.getpid(),
        "child_pid": child_pid,
    }
    last = argv[-1] if argv else ""
    if shape == "pi" and last.startswith("@"):
        record["prompt_file"] = last[1:]
        record["prompt_file_text"] = open(last[1:], encoding="utf-8").read()
        record["prompt_file_mode"] = oct(os.stat(last[1:]).st_mode & 0o777)
    if "--output-schema" in argv:
        schema_path = argv[argv.index("--output-schema") + 1]
        record["schema_file"] = schema_path
        record["schema_file_text"] = open(schema_path, encoding="utf-8").read()
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(record, handle)


def _usage(behavior: dict[str, object]) -> bool:
    return bool(behavior.get("usage", True))


def _claude(argv: list[str], reply: str, behavior: dict[str, object]) -> None:
    result: dict[str, object] = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": reply,
        "session_id": argv[argv.index("--session-id") + 1],
        "duration_ms": 12,
        "num_turns": 1,
        "unknown_field": {"ignored": True},
    }
    if "--json-schema" in argv:
        try:
            result["structured_output"] = json.loads(reply)
        except ValueError:
            pass
    if _usage(behavior):
        result["total_cost_usd"] = 0.0123
        result["usage"] = {
            "input_tokens": 11,
            "output_tokens": 7,
            "cache_creation_input_tokens": 2,
            "cache_read_input_tokens": 3,
        }
    print(json.dumps(result))


def _codex(argv: list[str], reply: str, behavior: dict[str, object]) -> None:
    session = str(behavior.get("session", "codex-session-1"))
    events: list[dict[str, object]] = [
        {"type": "thread.started", "thread_id": session},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"id": "item_0", "type": "reasoning", "text": "thinking"}},
        {"type": "item.completed", "item": {"id": "item_1", "type": "agent_message", "text": reply}},
    ]
    done: dict[str, object] = {"type": "turn.completed"}
    if _usage(behavior):
        done["usage"] = {
            "input_tokens": 21,
            "cached_input_tokens": 5,
            "output_tokens": 9,
            "reasoning_output_tokens": 4,
        }
    events.append(done)
    for event in events:
        print(json.dumps(event))


def _pi(argv: list[str], reply: str, behavior: dict[str, object]) -> None:
    session = argv[argv.index("--session-id") + 1]
    message: dict[str, object] = {
        "role": "assistant",
        "content": [{"type": "thinking", "thinking": "hmm"}, {"type": "text", "text": reply}],
        "stopReason": "stop",
    }
    if _usage(behavior):
        message["usage"] = {
            "input": 31,
            "output": 13,
            "cacheRead": 6,
            "cacheWrite": 1,
            "totalTokens": 51,
            "cost": {"total": 0.002},
        }
    events: list[dict[str, object]] = [
        {"type": "session", "version": 3, "id": session, "cwd": os.getcwd()},
        {"type": "agent_start"},
        {"type": "message_start", "message": {"role": "assistant", "content": []}},
        {"type": "message_end", "message": message},
        {"type": "agent_end", "messages": [message]},
    ]
    for event in events:
        print(json.dumps(event))


_PRINT = {"claude": _claude, "codex": _codex, "pi": _pi}

if __name__ == "__main__":
    sys.exit(main())
