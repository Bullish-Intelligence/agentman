"""The host runner, with the fake host. No real host runs."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import pytest
from support.fake_hosts import install, read_capture

import agentman.harness.runner as runner
from agentman.harness import HarnessOutcome, HarnessPlan, execute_harness
from agentman.harness.runner import FAIL_EXIT, FAIL_NO_OUTPUT, FAIL_OVERFLOW, FAIL_PARSE, FAIL_START, FAIL_TIMEOUT
from agentman.processes import group_alive

PROMPT = "secret prompt words"
SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}}


@pytest.fixture(autouse=True)
def _fast_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner, "STOP_GRACE_SECONDS", 0.3)
    monkeypatch.setattr(runner, "STOP_KILL_WAIT_SECONDS", 2.0)


def _plan(tmp_path: Path, host: str, behavior: dict[str, Any] | None = None, **fields: Any) -> HarnessPlan:
    bins = install(tmp_path / "bin", behavior)
    values: dict[str, Any] = {"host": host, "bin": bins[host], "cwd": str(tmp_path), "timeout_seconds": 30}
    values.update(fields)
    return HarnessPlan(**values)


async def _run(
    plan: HarnessPlan,
    tmp_path: Path,
    *,
    schema: dict[str, Any] | None = None,
    environ: dict[str, str] | None = None,
    instructions: str | None = "be brief",
) -> HarnessOutcome:
    return await execute_harness(
        plan,
        run_id="run-1",
        instructions=instructions,
        prompt=PROMPT,
        output_schema=schema,
        environ=environ or {"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
        router_key_env=None,
        state_dir=_state(tmp_path),
    )


def _state(tmp_path: Path) -> Path:
    path = tmp_path / "state"
    path.mkdir(exist_ok=True)
    return path


@pytest.mark.parametrize("host", ["claude", "codex"])
async def test_prompt_goes_on_stdin_and_never_on_argv(tmp_path: Path, host: str) -> None:
    capture = tmp_path / "capture.json"
    plan = _plan(tmp_path, host, {"capture": str(capture)})
    outcome = await _run(plan, tmp_path)

    seen = read_capture(capture)
    assert seen["stdin"] == f"be brief\n---\n{PROMPT}"
    assert not any(PROMPT in word or "be brief" in word for word in seen["argv"] + outcome.argv)
    assert outcome.failure is None
    assert outcome.final_text == "fake reply"


async def test_pi_reads_the_prompt_from_a_private_file_that_the_daemon_removes(tmp_path: Path) -> None:
    capture = tmp_path / "capture.json"
    plan = _plan(tmp_path, "pi", {"capture": str(capture)})
    outcome = await _run(plan, tmp_path)

    seen = read_capture(capture)
    assert seen["prompt_file_text"] == f"be brief\n---\n{PROMPT}"
    assert seen["prompt_file_mode"] == "0o600"
    assert not any(PROMPT in word for word in seen["argv"] + outcome.argv)
    assert seen["argv"][-1].startswith("@") and outcome.argv[-1] == "@<prompt-file>"
    assert not Path(seen["prompt_file"]).exists()
    assert list(_state(tmp_path).iterdir()) == []


async def test_codex_schema_file_is_private_and_removed(tmp_path: Path) -> None:
    capture = tmp_path / "capture.json"
    plan = _plan(tmp_path, "codex", {"capture": str(capture), "reply": '{"n": 3}'})
    outcome = await _run(plan, tmp_path, schema=SCHEMA)

    seen = read_capture(capture)
    assert json.loads(seen["schema_file_text"]) == {**SCHEMA, "additionalProperties": False, "required": ["n"]}
    assert "<schema-file>" in outcome.argv and seen["schema_file"] not in outcome.argv
    assert list(_state(tmp_path).iterdir()) == []
    assert outcome.output == {"n": 3}


@pytest.mark.parametrize("host", ["claude", "codex", "pi"])
async def test_shell_metacharacters_in_cwd_and_extra_args_do_nothing(tmp_path: Path, host: str) -> None:
    cwd = tmp_path / "a b;touch pwned1$(touch pwned2)`touch pwned3`"
    cwd.mkdir()
    capture = tmp_path / "capture.json"
    words = [";touch pwned4", "$(touch pwned5)", "`touch pwned6`", "a && touch pwned7", "| touch pwned8"]
    plan = _plan(tmp_path, host, {"capture": str(capture)}, cwd=str(cwd), extra_args=words)
    outcome = await _run(plan, tmp_path)

    assert outcome.failure is None
    seen = read_capture(capture)
    assert seen["cwd"] == str(cwd)
    assert all(word in seen["argv"] for word in words)
    assert not [path for path in (tmp_path, cwd, Path.cwd()) for found in path.glob("pwned*")]


@pytest.mark.parametrize("host", ["claude", "codex", "pi"])
async def test_the_child_environment_is_scrubbed(tmp_path: Path, host: str) -> None:
    capture = tmp_path / "capture.json"
    environ = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "LANG": "C",
        "XDG_STATE_HOME": "/x",
        "ANTHROPIC_API_KEY": "sk-anthropic-1234",
        "CODEX_API_KEY": "sk-codex-123456",
        "OPENAI_API_KEY": "sk-router-123456",
        "AGENTMAN_DATABASE_URL": "postgresql://user:pw@db/x",
        "CODEX_HOME": "/codex",
        "PI_CODING_AGENT_DIR": "/pi",
        "CLAUDE_CONFIG_DIR": "/claude",
        "UNRELATED": "1",
    }
    plan = _plan(tmp_path, host, {"capture": str(capture)})
    result = await execute_harness(
        plan,
        run_id="run-1",
        instructions=None,
        prompt=PROMPT,
        output_schema=None,
        environ=environ,
        router_key_env="OPENAI_API_KEY",
        state_dir=_state(tmp_path),
    )
    assert result.failure is None
    env = read_capture(capture)["env"]
    own = {"claude": "ANTHROPIC_API_KEY", "codex": "CODEX_API_KEY"}.get(host)
    own_config = {"claude": "CLAUDE_CONFIG_DIR", "codex": "CODEX_HOME", "pi": "PI_CODING_AGENT_DIR"}[host]
    assert env["HOME"] == str(tmp_path) and env["XDG_STATE_HOME"] == "/x"
    assert own_config in env
    if own:
        assert own in env
    forbidden = {"OPENAI_API_KEY", "AGENTMAN_DATABASE_URL", "UNRELATED", "ANTHROPIC_API_KEY", "CODEX_API_KEY"} - {own}
    assert not forbidden & set(env)
    other_config = {"CODEX_HOME", "PI_CODING_AGENT_DIR", "CLAUDE_CONFIG_DIR"} - {own_config}
    assert not other_config & set(env)


@pytest.mark.parametrize(
    ("host", "session"),
    [("claude", None), ("codex", "codex-session-1"), ("pi", None)],
)
async def test_the_outcome_holds_session_usage_and_cost(tmp_path: Path, host: str, session: str | None) -> None:
    outcome = await _run(_plan(tmp_path, host), tmp_path)

    assert outcome.exit_code == 0 and outcome.failure is None
    expected = session or runner.session_id_for("run-1")
    assert outcome.native_session_id == expected
    assert outcome.usage is not None and outcome.usage["output"] > 0
    assert (outcome.cost_usd is not None) == (host in ("claude", "pi"))
    assert outcome.output == "fake reply"


async def test_a_host_that_reports_no_usage_gives_none(tmp_path: Path) -> None:
    outcome = await _run(_plan(tmp_path, "codex", {"usage": False}), tmp_path)
    assert outcome.failure is None
    assert outcome.usage is None and outcome.cost_usd is None


@pytest.mark.parametrize("host", ["claude", "codex", "pi"])
async def test_typed_output_passes_when_the_final_message_is_json(tmp_path: Path, host: str) -> None:
    outcome = await _run(_plan(tmp_path, host, {"reply": '{"n": 7}'}), tmp_path, schema=SCHEMA)
    assert outcome.failure is None
    assert outcome.output == {"n": 7}


@pytest.mark.parametrize("host", ["claude", "codex", "pi"])
async def test_typed_output_fails_when_the_final_message_is_not_json(tmp_path: Path, host: str) -> None:
    reply = '```json\n{"n": 7}\n```'
    outcome = await _run(_plan(tmp_path, host, {"reply": reply}), tmp_path, schema=SCHEMA)
    assert outcome.failure is not None and outcome.failure.kind == FAIL_PARSE
    assert reply in outcome.failure.message
    assert outcome.exit_code == 0


async def test_claude_gets_the_schema_inline_and_pi_gets_it_in_the_prompt(tmp_path: Path) -> None:
    claude_capture = tmp_path / "claude.json"
    claude = await _run(
        _plan(tmp_path, "claude", {"capture": str(claude_capture), "reply": "{}"}), tmp_path, schema=SCHEMA
    )
    argv = read_capture(claude_capture)["argv"]
    assert argv[argv.index("--json-schema") + 1] == json.dumps(SCHEMA, separators=(",", ":"))
    assert claude.failure is None

    pi_capture = tmp_path / "pi.json"
    await _run(_plan(tmp_path / "p", "pi", {"capture": str(pi_capture), "reply": "{}"}), tmp_path, schema=SCHEMA)
    assert json.dumps(SCHEMA, separators=(",", ":")) in read_capture(pi_capture)["prompt_file_text"]


async def test_a_non_zero_exit_fails_with_the_end_of_stderr_and_no_key(tmp_path: Path) -> None:
    noise = "line\n" * 2000
    stderr = f"{noise}login failed for sk-anthropic-1234 and sk-router-123456"
    plan = _plan(tmp_path, "claude", {"exit_code": 3, "stderr": stderr})
    environ = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "ANTHROPIC_API_KEY": "sk-anthropic-1234",
        "OPENAI_API_KEY": "sk-router-123456",
    }
    outcome = await execute_harness(
        plan,
        run_id="run-1",
        instructions=None,
        prompt=PROMPT,
        output_schema=None,
        environ=environ,
        router_key_env="OPENAI_API_KEY",
        state_dir=_state(tmp_path),
    )
    assert outcome.exit_code == 3
    assert outcome.failure is not None and outcome.failure.kind == FAIL_EXIT
    message = outcome.failure.message
    assert message.startswith("the host exited with code 3: ")
    assert len(message) <= runner.ERROR_TAIL_CHARS
    assert "login failed for [redacted] and [redacted]" in message
    assert "sk-anthropic-1234" not in message and "sk-router-123456" not in message


async def test_non_json_output_with_exit_zero_fails(tmp_path: Path) -> None:
    for host in ("claude", "codex", "pi"):
        outcome = await _run(_plan(tmp_path / host, host, {"non_json": True, "reply": "plain words"}), tmp_path)
        assert outcome.failure is not None and outcome.failure.kind == FAIL_NO_OUTPUT, host
        assert "plain words" in outcome.failure.message


async def test_a_host_that_cannot_start_is_a_failure_not_an_exception(tmp_path: Path) -> None:
    plan = _plan(tmp_path, "claude", bin="/nonexistent/claude")
    outcome = await _run(plan, tmp_path)
    assert outcome.failure is not None and outcome.failure.kind == FAIL_START
    assert outcome.exit_code is None


def _alive(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat[stat.rfind(")") + 2 :].split()[0] not in ("Z", "X")


async def test_a_timeout_stops_the_whole_process_group_including_a_child_that_ignores_sigterm(tmp_path: Path) -> None:
    capture = tmp_path / "capture.json"
    behavior = {"capture": str(capture), "sleep": 60, "ignore_sigterm": True, "child": True}
    plan = _plan(tmp_path, "codex", behavior, timeout_seconds=1)
    outcome = await _run(plan, tmp_path)

    assert outcome.timed_out is True
    assert outcome.failure is not None and outcome.failure.kind == FAIL_TIMEOUT
    assert outcome.duration_ms < 10_000
    seen = read_capture(capture)
    assert not group_alive(seen["pid"])
    for _ in range(50):
        if not _alive(seen["child_pid"]):
            break
        await asyncio.sleep(0.1)
    assert not _alive(seen["child_pid"])


async def test_cancel_stops_the_process_group(tmp_path: Path) -> None:
    capture = tmp_path / "capture.json"
    plan = _plan(tmp_path, "claude", {"capture": str(capture), "sleep": 60, "ignore_sigterm": True})
    task = asyncio.create_task(_run(plan, tmp_path))
    for _ in range(100):
        if capture.exists():
            break
        await asyncio.sleep(0.1)
    pid = read_capture(capture)["pid"]
    assert group_alive(pid)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not group_alive(pid)


async def test_output_over_the_cap_fails_and_stops_the_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner, "STDOUT_CAP_BYTES", 1024)
    capture = tmp_path / "capture.json"
    plan = _plan(tmp_path, "codex", {"capture": str(capture), "huge": 100_000, "sleep": 0})
    outcome = await _run(plan, tmp_path)
    assert outcome.failure is not None and outcome.failure.kind == FAIL_OVERFLOW
    assert not group_alive(read_capture(capture)["pid"])
