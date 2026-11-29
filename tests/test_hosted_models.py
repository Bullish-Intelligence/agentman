"""Hosted models: the pre-workflow model check and full turns over a fake provider.

No test uses the network or a real key. A fake server answers each provider
wire protocol, and the provider SDKs read its address from the environment.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic_ai_harness.step_persistence import InMemoryStepStore
from support.fake_store import FakeProductStore
from support.hosted_providers import FakeHosted
from support.openai_transport import serve_openai_mock

import agentman.daemon as daemon
import agentman.model as model_module
from agentman.config import Config, Value
from agentman.daemon import AgentmanApp
from agentman.model import (
    KNOWN_PREFIXES,
    ModelResolutionError,
    build_model,
    check_model_string,
)
from agentman.protocol import TurnRequest
from agentman.runtime import Turn, reset_agent_cache, run_turn

SENTINEL = "sk-sentinel-7f3a9c1e5b"
SCHEMA = {
    "type": "object",
    "properties": {"title": {"type": "string"}, "rating": {"type": "integer"}},
    "required": ["title", "rating"],
}
HOSTED = [
    ("anthropic:claude-test", "ANTHROPIC_API_KEY"),
    ("openai:gpt-test", "OPENAI_API_KEY"),
    ("google-gla:gemini-test", "GOOGLE_API_KEY"),
]
KEY_VARIABLES = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY")


@pytest.fixture(autouse=True)
def _no_provider_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(model_module, "KNOWN_PREFIXES", KNOWN_PREFIXES)  # undo the conftest `mock:` entry
    for name in KEY_VARIABLES:
        monkeypatch.delenv(name, raising=False)


# -- check_model_string -----------------------------------------------------------


@pytest.mark.parametrize("model", ["inferference:alias", "harness:claude", "harness:claude:opus"])
def test_check_accepts_the_router_and_harness_prefixes_without_a_key(model: str) -> None:
    check_model_string(model, environ={})


@pytest.mark.parametrize("model", ["mistral:large", "gpt-5", "test", "google:gemini", ""])
def test_check_refuses_an_unknown_prefix_and_lists_the_known_ones(model: str) -> None:
    with pytest.raises(ModelResolutionError) as error:
        check_model_string(model, environ={"ANTHROPIC_API_KEY": "x"})
    assert str(error.value) == (
        f"unknown model {model!r}; the model must start with one of: "
        "anthropic:, openai:, google-gla:, inferference:, harness:"
    )
    assert all(prefix in str(error.value) for prefix in KNOWN_PREFIXES)


@pytest.mark.parametrize(("model", "variable"), HOSTED)
def test_check_names_the_missing_key_variable(model: str, variable: str) -> None:
    with pytest.raises(ModelResolutionError) as error:
        check_model_string(model, router_key_env="ROUTER_KEY", environ={})
    assert str(error.value) == (
        f"cannot run {model!r}: the daemon environment has no `{variable}`; set it and restart the daemon"
    )


@pytest.mark.parametrize(("model", "variable"), HOSTED)
def test_check_treats_an_empty_key_as_missing_and_accepts_a_set_key(model: str, variable: str) -> None:
    with pytest.raises(ModelResolutionError):
        check_model_string(model, router_key_env="ROUTER_KEY", environ={variable: ""})
    check_model_string(model, router_key_env="ROUTER_KEY", environ={variable: SENTINEL})


def test_check_accepts_the_legacy_google_key_variable() -> None:
    check_model_string("google-gla:gemini-test", environ={"GEMINI_API_KEY": SENTINEL})


@pytest.mark.parametrize("router_key_env", [None, "OPENAI_API_KEY"])
def test_check_refuses_openai_while_the_router_key_uses_the_openai_variable(router_key_env: str | None) -> None:
    with pytest.raises(ModelResolutionError) as error:
        check_model_string("openai:gpt-test", router_key_env=router_key_env, environ={"OPENAI_API_KEY": SENTINEL})
    assert str(error.value) == (
        "cannot run 'openai:gpt-test': the setting `router_key_env` is `OPENAI_API_KEY`, "
        "so the router and OpenAI would share one key variable; "
        "set `router_key_env` to another name, for example `INFERFERENCE_API_KEY`"
    )
    assert SENTINEL not in str(error.value)


def test_check_accepts_openai_when_the_router_key_uses_another_variable() -> None:
    check_model_string("openai:gpt-test", router_key_env="INFERFERENCE_API_KEY", environ={"OPENAI_API_KEY": SENTINEL})


def test_the_router_key_setting_does_not_limit_the_other_providers() -> None:
    check_model_string("anthropic:claude-test", router_key_env="OPENAI_API_KEY", environ={"ANTHROPIC_API_KEY": "x"})


def test_build_model_maps_google_gla_to_the_pydantic_ai_google_provider() -> None:
    kwargs: dict[str, Any] = {"router_url": None, "n_ctx": None}
    assert build_model("google-gla:gemini-test", **kwargs) == "google:gemini-test"
    assert build_model("anthropic:claude-test", **kwargs) == "anthropic:claude-test"
    assert build_model("openai:gpt-test", **kwargs) == "openai:gpt-test"


@pytest.mark.parametrize(("model", "_variable"), HOSTED)
def test_max_transport_retries_stays_refused_for_a_hosted_model(model: str, _variable: str) -> None:
    with pytest.raises(ModelResolutionError, match="cannot enforce `max_transport_retries`"):
        build_model(model, router_url=None, n_ctx=None, max_transport_retries=1)


# -- the daemon refuses before any record exists -----------------------------------


class _Store:
    """A store that fails when the daemon writes a thread or a run."""

    async def get_thread(self, thread_id: str) -> object:
        raise AssertionError("the model check must run before a thread lookup matters")

    async def create_thread(self, **_: Any) -> object:
        raise AssertionError("a refused request must create no thread")

    async def create_run(self, **_: Any) -> object:
        raise AssertionError("a refused request must create no run")

    async def get_run(self, run_id: str) -> None:
        return None


def _app(**config: Any) -> AgentmanApp:
    app = AgentmanApp(
        Config(
            agent=Value(None, "default"),
            model=Value(None, "default"),
            database_url=Value("postgresql://unused", "test"),
            socket=Value("/tmp/agentman-test.sock", "test"),
            router_url=Value("http://router.test/v1", "test"),
            **config,
        )
    )
    app.store = cast(Any, _Store())
    return app


def _post_turn(
    app: AgentmanApp, model: str, monkeypatch: pytest.MonkeyPatch, *, workspace: str = "/repo"
) -> tuple[int, dict[str, Any]]:
    """Post a turn that asks for a new thread. Return the status and the JSON body."""
    started: list[object] = []

    class _DBOS:
        @staticmethod
        async def start_workflow_async(*args: object) -> object:
            started.append(args)
            raise AssertionError("a refused request must not start a workflow")

    monkeypatch.setattr(daemon, "DBOS", _DBOS)
    request = TurnRequest(workspace=workspace, thread="new", model=model, prompt="hello", run_id="run-1")  # ty: ignore[invalid-argument-type]
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": request.model_dump_json().encode(), "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {"type": "http", "method": "POST", "path": "/v1/turns", "query_string": b"", "headers": []}
    asyncio.run(app._http(scope, receive, send))
    assert started == []
    status = sent[0]["status"]
    return status, json.loads(sent[1]["body"])


@pytest.mark.real_workspace
def test_a_deleted_workspace_answers_422_and_creates_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", SENTINEL)
    gone = tmp_path / "gone"
    status, body = _post_turn(_app(), "anthropic:claude-test", monkeypatch, workspace=str(gone))
    assert status == 422
    assert body["error"] == f"workspace does not exist: {gone}"
    assert not gone.exists()


def test_an_unknown_prefix_answers_422_with_the_known_list(monkeypatch: pytest.MonkeyPatch) -> None:
    status, body = _post_turn(_app(), "mistral:large", monkeypatch)
    assert status == 422
    assert body["error"] == (
        "unknown model 'mistral:large'; the model must start with one of: "
        "anthropic:, openai:, google-gla:, inferference:, harness:"
    )


@pytest.mark.parametrize(("model", "variable"), HOSTED)
def test_a_hosted_model_with_no_key_answers_422_and_creates_nothing(
    model: str, variable: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app(router_key_env=Value("ROUTER_KEY", "test"))
    status, body = _post_turn(app, model, monkeypatch)
    assert status == 422
    assert f"`{variable}`" in body["error"]


def test_openai_is_refused_with_the_default_router_key_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", SENTINEL)
    status, body = _post_turn(_app(), "openai:gpt-test", monkeypatch)
    assert status == 422
    assert "router_key_env" in body["error"]
    assert "INFERFERENCE_API_KEY" in body["error"]


def test_a_422_body_never_holds_a_key_value(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in KEY_VARIABLES:
        monkeypatch.setenv(name, SENTINEL)
    monkeypatch.setenv("ROUTER_KEY", SENTINEL)
    bodies = [
        _post_turn(_app(), "openai:gpt-test", monkeypatch),  # refused: the shared variable
        _post_turn(_app(), "mistral:large", monkeypatch),  # refused: unknown prefix
    ]
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    bodies.append(_post_turn(_app(), "anthropic:claude-test", monkeypatch))  # refused: no key
    assert [status for status, _ in bodies] == [422, 422, 422]
    assert all(SENTINEL not in json.dumps(body) for _, body in bodies)


def test_a_hosted_model_with_a_key_passes_the_check_and_reaches_the_workflow(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", SENTINEL)

    async def resolve() -> tuple[str, str | None, int | None]:
        request = TurnRequest(workspace="/repo", thread="new", model="anthropic:claude-test", prompt="hello")  # ty: ignore[invalid-argument-type]
        return await _app()._resolve_turn_model(request)

    assert asyncio.run(resolve()) == ("anthropic:claude-test", "http://router.test/v1", None)


# -- completed turns over the fake provider ----------------------------------------


@pytest.fixture
def fake() -> Iterator[tuple[FakeHosted, str]]:
    hosted = FakeHosted()
    with serve_openai_mock(cast(Any, hosted)) as port:
        yield hosted, f"http://127.0.0.1:{port}"


@pytest.fixture(autouse=True)
def _fresh_agent_cache() -> Iterator[None]:
    reset_agent_cache()
    yield
    reset_agent_cache()


def _point_sdks_at(monkeypatch: pytest.MonkeyPatch, base: str) -> None:
    monkeypatch.setenv("OPENAI_BASE_URL", f"{base}/v1")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", base)
    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", base)
    for name in KEY_VARIABLES:
        monkeypatch.setenv(name, SENTINEL)


def _turn(thread_id: str, model: str, *, typed: bool = False) -> Turn:
    return Turn(
        workspace="/repo",
        thread_id=thread_id,
        agent_spec={"instructions": "be brief"},
        agent_name="hosted",
        model=model,
        prompt="say hello",
        output_schema=SCHEMA if typed else None,
        output_type="models:Summary" if typed else None,
    )


@pytest.mark.parametrize(("model", "_variable"), HOSTED)
async def test_a_hosted_turn_completes_and_is_recorded(
    model: str, _variable: str, fake: tuple[FakeHosted, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    hosted, base = fake
    _point_sdks_at(monkeypatch, base)
    product = FakeProductStore()
    thread = await product.create_thread(workspace="/repo", name="t")

    result = await run_turn(
        _turn(thread.id, model), step_store=InMemoryStepStore(), product_store=product, run_id="run-1"
    )

    assert result.output == "hello from the fake"
    run = await product.get_run("run-1")
    assert run is not None and run.status == "completed"
    assert run.model == model
    assert run.usage is not None and run.usage["requests"] == 1
    assert run.usage["input_tokens"] == 7 and run.usage["output_tokens"] == 3
    assert run.run_metadata["physical_model_request_count"] is None
    assert run.run_metadata["provider_fallback"] is False
    assert len(hosted.requests) == 1


@pytest.mark.parametrize(("model", "_variable"), HOSTED)
async def test_a_hosted_turn_returns_typed_output(
    model: str, _variable: str, fake: tuple[FakeHosted, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    hosted, base = fake
    _point_sdks_at(monkeypatch, base)
    product = FakeProductStore()
    thread = await product.create_thread(workspace="/repo", name="t")

    result = await run_turn(
        _turn(thread.id, model, typed=True), step_store=InMemoryStepStore(), product_store=product, run_id="run-1"
    )

    assert result.output == {"title": "hello", "rating": 4}
    assert result.output_type == "models:Summary"
    run = await product.get_run("run-1")
    assert run is not None and run.status == "completed" and run.output_json == {"title": "hello", "rating": 4}
    # The daemon sets no profile for a hosted model: the schema goes in the tool, not a native format.
    assert "response_format" not in json.dumps(hosted.requests[0][1])


@pytest.mark.parametrize(("model", "variable"), HOSTED)
async def test_the_key_goes_to_the_provider_and_nowhere_else(
    model: str,
    variable: str,
    fake: tuple[FakeHosted, str],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    hosted, base = fake
    _point_sdks_at(monkeypatch, base)
    product = FakeProductStore()
    step_store = InMemoryStepStore()
    thread = await product.create_thread(workspace="/repo", name="t")
    caplog.set_level(logging.DEBUG)

    await run_turn(_turn(thread.id, model, typed=True), step_store=step_store, product_store=product, run_id="run-1")

    # The provider receives the key. This proves the sentinel was in use.
    headers = hosted.requests[0][2]
    assert SENTINEL in " ".join(headers.values())
    run = await product.get_run("run-1")
    assert run is not None
    assert SENTINEL not in repr(run)
    assert SENTINEL not in repr(vars(step_store))
    assert SENTINEL not in repr(vars(product))
    assert SENTINEL not in caplog.text


# -- cancel ------------------------------------------------------------------------


@pytest.mark.parametrize(("model", "_variable"), HOSTED)
async def test_a_cancel_preempts_a_hosted_model_request(
    model: str, _variable: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hosted model step is preemptible: a cancel ends it at once, not after the 30 s reply."""
    hosted = FakeHosted(delay=30.0)
    with serve_openai_mock(cast(Any, hosted)) as port:
        _point_sdks_at(monkeypatch, f"http://127.0.0.1:{port}")
        product = FakeProductStore()
        thread = await product.create_thread(workspace="/repo", name="t")
        task = asyncio.create_task(
            run_turn(_turn(thread.id, model), step_store=InMemoryStepStore(), product_store=product, run_id="run-1")
        )
        for _ in range(200):
            if hosted.requests:
                break
            await asyncio.sleep(0.025)
        assert hosted.requests, "the turn never reached the fake provider"
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=5)
        assert done, "the cancel did not stop the hosted request"
        assert task.cancelled()
