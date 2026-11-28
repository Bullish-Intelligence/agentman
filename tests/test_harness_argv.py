"""The argv builders, the prompt text, and the output parsers of the harness hosts."""

from __future__ import annotations

import json

import pytest

from agentman.harness.argv import claude_argv, codex_argv, pi_argv, strict_schema
from agentman.harness.hosts import agent_instructions, child_env, parse_version, render_prompt, scrub, secret_values
from agentman.harness.output import parse_output

SESSION = "11111111-2222-3333-4444-555555555555"
SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}}
SCHEMA_JSON = '{"type":"object","properties":{"n":{"type":"integer"}}}'


def test_claude_read_only_golden() -> None:
    assert claude_argv("claude", mode="read-only", session_id=SESSION) == [
        "claude",
        "-p",
        "--output-format",
        "json",
        "--session-id",
        SESSION,
        "--restricted",
        "--permission-mode",
        "dontAsk",
        "--permission-prompts",
        "none",
    ]


def test_claude_read_only_with_model_tools_schema_and_extra_golden() -> None:
    argv = claude_argv(
        "claude",
        mode="read-only",
        session_id=SESSION,
        model="opus",
        allowed_tools=["Read", "Grep"],
        schema=SCHEMA,
        extra_args=["--verbose"],
    )
    assert argv == [
        "claude",
        "-p",
        "--output-format",
        "json",
        "--session-id",
        SESSION,
        "--restricted",
        "--permission-mode",
        "dontAsk",
        "--permission-prompts",
        "none",
        "--model",
        "opus",
        "--allowedTools",
        "Read,Grep",
        "--json-schema",
        SCHEMA_JSON,
        "--verbose",
    ]


def test_claude_write_golden() -> None:
    assert claude_argv("claude", mode="write", session_id=SESSION) == [
        "claude",
        "-p",
        "--output-format",
        "json",
        "--session-id",
        SESSION,
        "--permission-mode",
        "acceptEdits",
        "--permission-prompts",
        "none",
    ]
    full = claude_argv("claude", mode="write", session_id=SESSION, model="m", allowed_tools=["Edit"], schema=SCHEMA)
    assert "--restricted" not in full
    assert full[-6:] == ["--model", "m", "--allowedTools", "Edit", "--json-schema", SCHEMA_JSON]


def test_codex_read_only_golden() -> None:
    assert codex_argv("codex", mode="read-only", cwd="/w") == [
        "codex",
        "exec",
        "--json",
        "--skip-git-repo-check",
        "-C",
        "/w",
        "-s",
        "read-only",
        "-",
    ]


def test_codex_write_with_model_and_schema_golden() -> None:
    argv = codex_argv(
        "codex", mode="write", cwd="/w", model="gpt-x", schema_file="<schema-file>", extra_args=["-c", "a=b"]
    )
    assert argv == [
        "codex",
        "exec",
        "--json",
        "--skip-git-repo-check",
        "-C",
        "/w",
        "-s",
        "workspace-write",
        "-m",
        "gpt-x",
        "--output-schema",
        "<schema-file>",
        "-c",
        "a=b",
        "-",
    ]


def test_pi_read_only_golden() -> None:
    assert pi_argv("pi", mode="read-only", session_id=SESSION, prompt_file="/p") == [
        "pi",
        "-p",
        "--mode",
        "json",
        "--session-id",
        SESSION,
        "--tools",
        "read,grep,find,ls",
        "@/p",
    ]
    narrowed = pi_argv("pi", mode="read-only", session_id=SESSION, prompt_file="/p", allowed_tools=["read"], model="m")
    assert narrowed[6:] == ["--tools", "read", "--model", "m", "@/p"]


def test_pi_write_golden() -> None:
    assert pi_argv("pi", mode="write", session_id=SESSION, prompt_file="/p") == [
        "pi",
        "-p",
        "--mode",
        "json",
        "--session-id",
        SESSION,
        "@/p",
    ]
    argv = pi_argv(
        "pi",
        mode="write",
        session_id=SESSION,
        prompt_file="/p",
        allowed_tools=["read", "bash"],
        model="m",
        extra_args=["-x"],
    )
    assert argv[6:] == ["--tools", "read,bash", "--model", "m", "-x", "@/p"]


def test_render_prompt_puts_instructions_a_rule_and_the_prompt_in_order() -> None:
    assert render_prompt("be brief", "hello") == "be brief\n---\nhello"
    assert render_prompt(None, "hello") == "hello"


def test_render_prompt_appends_the_schema_when_asked() -> None:
    text = render_prompt("be brief", "hello", schema=SCHEMA)
    assert text.startswith("be brief\n---\nhello\n\n---\n")
    assert text.endswith(SCHEMA_JSON)


def test_agent_instructions_reads_a_string_or_a_list() -> None:
    assert agent_instructions({"instructions": "a"}) == "a"
    assert agent_instructions({"instructions": ["a", "b"]}) == "a\n\nb"
    assert agent_instructions({}) is None


def test_child_env_keeps_only_the_allowlist() -> None:
    environ = {
        "PATH": "/bin",
        "HOME": "/home/u",
        "LANG": "C",
        "XDG_STATE_HOME": "/s",
        "LC_ALL": "C",
        "ANTHROPIC_API_KEY": "claude-key",
        "CODEX_API_KEY": "codex-key",
        "OPENAI_API_KEY": "router-key",
        "CODEX_HOME": "/c",
        "PI_CODING_AGENT_DIR": "/p",
        "CLAUDE_CONFIG_DIR": "/cc",
        "AGENTMAN_DATABASE_URL": "postgresql://secret",
        "OTHER": "x",
    }
    from agentman.harness.hosts import HOSTS

    codex = child_env(HOSTS["codex"], environ, router_key_env="OPENAI_API_KEY")
    assert codex == {
        "PATH": "/bin",
        "HOME": "/home/u",
        "LANG": "C",
        "XDG_STATE_HOME": "/s",
        "LC_ALL": "C",
        "CODEX_API_KEY": "codex-key",
        "CODEX_HOME": "/c",
    }
    claude = child_env(HOSTS["claude"], environ, router_key_env="OPENAI_API_KEY")
    assert claude["ANTHROPIC_API_KEY"] == "claude-key"
    assert claude["CLAUDE_CONFIG_DIR"] == "/cc"
    assert "CODEX_API_KEY" not in claude and "PI_CODING_AGENT_DIR" not in claude
    pi = child_env(HOSTS["pi"], environ, router_key_env="OPENAI_API_KEY")
    assert pi["PI_CODING_AGENT_DIR"] == "/p"
    assert not {"ANTHROPIC_API_KEY", "CODEX_API_KEY", "OPENAI_API_KEY", "AGENTMAN_DATABASE_URL"} & set(pi)


def test_the_router_key_never_reaches_a_host_even_when_it_is_a_host_key_variable() -> None:
    from agentman.harness.hosts import HOSTS

    env = child_env(
        HOSTS["claude"], {"PATH": "/bin", "ANTHROPIC_API_KEY": "router-key"}, router_key_env="ANTHROPIC_API_KEY"
    )
    assert "ANTHROPIC_API_KEY" not in env


def test_secret_values_and_scrub() -> None:
    environ = {"ANTHROPIC_API_KEY": "sk-claude-secret", "OPENAI_API_KEY": "sk-router-secret", "CODEX_API_KEY": "short"}
    secrets = secret_values(environ, router_key_env="OPENAI_API_KEY")
    assert sorted(secrets) == ["sk-claude-secret", "sk-router-secret"]
    assert scrub("a sk-claude-secret b sk-router-secret", secrets) == "a [redacted] b [redacted]"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2.1.291 (Claude Code)\n", "2.1.291"),
        ("codex-cli 0.160.1\n", "0.160.1"),
        ("1.0.4", "1.0.4"),
        ("\nweird\n", "weird"),
    ],
)
def test_parse_version(text: str, expected: str) -> None:
    assert parse_version(text) == expected
    assert parse_version("") is None


def test_parse_claude_result_object() -> None:
    stdout = json.dumps(
        {
            "type": "result",
            "is_error": False,
            "result": "hi",
            "structured_output": {"n": 1},
            "session_id": "s1",
            "total_cost_usd": 0.5,
            "usage": {
                "input_tokens": 1,
                "output_tokens": 2,
                "cache_read_input_tokens": 3,
                "cache_creation_input_tokens": 4,
            },
            "new_field": 1,
        }
    )
    output = parse_output("claude", stdout)
    assert (output.final_text, output.session_id, output.cost_usd) == ("hi", "s1", 0.5)
    assert output.structured == {"n": 1}
    assert output.usage == {"input": 1, "output": 2, "cache_read": 3, "cache_write": 4}


def test_parse_claude_error_result_and_garbage() -> None:
    output = parse_output("claude", json.dumps({"type": "result", "is_error": True, "result": "not logged in"}))
    assert output.error == "not logged in"
    garbage = parse_output("claude", "not json at all")
    assert garbage.final_text is None and garbage.usage is None


def test_parse_codex_events_and_unknown_lines() -> None:
    lines = [
        "warning: not json",
        json.dumps({"type": "thread.started", "thread_id": "t1"}),
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "first"}}),
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "last"}}),
        json.dumps({"type": "mystery"}),
        json.dumps(
            {"type": "turn.completed", "usage": {"input_tokens": 5, "cached_input_tokens": 2, "output_tokens": 3}}
        ),
    ]
    output = parse_output("codex", "\n".join(lines))
    assert (output.final_text, output.session_id) == ("last", "t1")
    assert output.usage == {"input": 5, "output": 3, "cache_read": 2, "cache_write": 0}
    failed = parse_output("codex", json.dumps({"type": "turn.failed", "error": {"message": "boom"}}))
    assert failed.error == "boom"


def test_parse_pi_events_sum_usage_and_take_the_last_message() -> None:
    def end(text: str, tokens: int) -> str:
        message = {
            "role": "assistant",
            "content": [{"type": "text", "text": text}],
            "usage": {"input": tokens, "output": 1},
        }
        return json.dumps({"type": "message_end", "message": message})

    stdout = "\n".join([json.dumps({"type": "session", "id": "sid"}), end("one", 10), end("two", 20)])
    output = parse_output("pi", stdout)
    assert (output.final_text, output.session_id) == ("two", "sid")
    assert output.usage == {"input": 30, "output": 2, "cache_read": 0, "cache_write": 0}


def test_parse_pi_falls_back_to_agent_end() -> None:
    message = {"role": "assistant", "content": "plain"}
    output = parse_output("pi", json.dumps({"type": "agent_end", "messages": [message]}))
    assert output.final_text == "plain"


def test_strict_schema_flat_model() -> None:
    schema = {
        "properties": {"word": {"type": "string"}, "n": {"type": "integer", "default": 1}},
        "required": ["word"],
        "title": "Word",
        "type": "object",
    }
    assert strict_schema(schema) == {
        "properties": {"word": {"type": "string"}, "n": {"type": "integer", "default": 1}},
        "required": ["word", "n"],
        "title": "Word",
        "type": "object",
        "additionalProperties": False,
    }
    assert "additionalProperties" not in schema and schema["required"] == ["word"]


def test_strict_schema_nested_model_in_defs() -> None:
    schema = {
        "$defs": {"Inner": {"properties": {"x": {"type": "integer"}}, "type": "object"}},
        "properties": {"inner": {"$ref": "#/$defs/Inner"}},
        "required": ["inner"],
        "type": "object",
    }
    assert strict_schema(schema) == {
        "$defs": {
            "Inner": {
                "properties": {"x": {"type": "integer"}},
                "type": "object",
                "additionalProperties": False,
                "required": ["x"],
            }
        },
        "properties": {"inner": {"$ref": "#/$defs/Inner"}},
        "required": ["inner"],
        "type": "object",
        "additionalProperties": False,
    }


def test_strict_schema_list_of_objects() -> None:
    schema = {
        "properties": {"rows": {"items": {"properties": {"a": {"type": "string"}}, "type": "object"}, "type": "array"}},
        "type": "object",
    }
    assert strict_schema(schema) == {
        "properties": {
            "rows": {
                "items": {
                    "properties": {"a": {"type": "string"}},
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["a"],
                },
                "type": "array",
            }
        },
        "type": "object",
        "additionalProperties": False,
        "required": ["rows"],
    }


def test_strict_schema_any_of() -> None:
    schema = {
        "properties": {"v": {"anyOf": [{"properties": {"a": {"type": "string"}}, "type": "object"}, {"type": "null"}]}},
        "type": "object",
    }
    assert strict_schema(schema) == {
        "properties": {
            "v": {
                "anyOf": [
                    {
                        "properties": {"a": {"type": "string"}},
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["a"],
                    },
                    {"type": "null"},
                ]
            }
        },
        "type": "object",
        "additionalProperties": False,
        "required": ["v"],
    }
