"""Harness confinement: the plan, the ``bwrap`` argv, the minimal host config, and a real sandbox."""

from __future__ import annotations

import asyncio
import json
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
from support.fake_hosts import install

from agentman.config import Config, Value
from agentman.harness import HarnessHosts, HarnessPlan, HarnessRefused, execute_harness, plan_harness, recorded_argv
from agentman.harness.confine import ConfineSetup, confine_argv, confined_env, prepare_pi_agent_dir
from agentman.harness.hosts import HOSTS, child_env, secret_values
from agentman.harness.runner import build_argv, clean_state_dir
from agentman.processes import group_alive
from agentman.protocol import HarnessOptions, TurnRequest

FAKE_BWRAP = "/opt/fake/bin/bwrap"
KEY = "sk-test-0123456789abcdef"


def _config(*, write: bool = False) -> Config:
    return Config(
        agent=Value(None, "default"),
        model=Value(None, "default"),
        database_url=Value("postgresql://unused", "test"),
        socket=Value("/tmp/agentman-test.sock", "test"),
        router_url=Value(None, "default"),
        harness_allow_write=Value("true" if write else "false", "test"),
    )


def _request(workspace: Path, model: str = "harness:pi", **options: Any) -> TurnRequest:
    return TurnRequest(
        workspace=str(workspace), thread="new", model=model, prompt="hi", harness=HarnessOptions(**options)
    )


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "work"
    (path / "sub").mkdir(parents=True)
    return path


@pytest.fixture
def bins(tmp_path: Path) -> dict[str, str]:
    return install(tmp_path / "bin")


@pytest.fixture
def fake_bwrap(tmp_path: Path) -> str:
    path = tmp_path / "tools" / "bwrap"
    path.parent.mkdir()
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


# -- the plan -------------------------------------------------------------------


async def test_a_confined_turn_resolves_to_a_plan_with_the_bwrap_path(
    workspace: Path, bins: dict[str, str], fake_bwrap: str
) -> None:
    hosts = HarnessHosts(bins, environ={"PATH": ""}, bwrap_bin=fake_bwrap)
    plan = await plan_harness(_request(workspace, confine=True, cwd="sub"), config=_config(), hosts=hosts)
    assert plan is not None
    assert plan.bwrap == fake_bwrap and plan.confine is True
    assert plan.cwd == str((workspace / "sub").resolve())


async def test_an_unconfined_turn_has_no_bwrap(workspace: Path, bins: dict[str, str], fake_bwrap: str) -> None:
    hosts = HarnessHosts(bins, environ={"PATH": ""}, bwrap_bin=fake_bwrap)
    plan = await plan_harness(_request(workspace, mode="read-only"), config=_config(), hosts=hosts)
    assert plan is not None and plan.bwrap is None and plan.confine is False


async def test_bwrap_is_found_on_the_daemon_path(workspace: Path, bins: dict[str, str], fake_bwrap: str) -> None:
    hosts = HarnessHosts(bins, environ={"PATH": str(Path(fake_bwrap).parent)})
    plan = await plan_harness(_request(workspace, confine=True), config=_config(), hosts=hosts)
    assert plan is not None and plan.bwrap == fake_bwrap


async def test_a_confined_turn_without_bwrap_is_refused_with_the_contract_text(
    workspace: Path, bins: dict[str, str]
) -> None:
    hosts = HarnessHosts(bins, environ={"PATH": ""})
    with pytest.raises(HarnessRefused) as error:
        await plan_harness(_request(workspace, confine=True), config=_config(), hosts=hosts)
    assert str(error.value) == (
        "`confine` needs bwrap, and the daemon found none; "
        "install bubblewrap on the daemon PATH or set `bwrap_bin` in the global config"
    )


async def test_a_bwrap_bin_that_is_not_executable_is_refused_and_the_path_is_not_searched(
    workspace: Path, bins: dict[str, str], fake_bwrap: str, tmp_path: Path
) -> None:
    hosts = HarnessHosts(bins, environ={"PATH": str(Path(fake_bwrap).parent)}, bwrap_bin=str(tmp_path / "missing"))
    with pytest.raises(HarnessRefused, match="`confine` needs bwrap"):
        await plan_harness(_request(workspace, confine=True), config=_config(), hosts=hosts)


@pytest.mark.parametrize("model", ["harness:claude", "harness:codex"])
async def test_confine_is_refused_for_a_host_that_has_no_confinement(
    model: str, workspace: Path, bins: dict[str, str], fake_bwrap: str
) -> None:
    hosts = HarnessHosts(bins, environ={"PATH": ""}, bwrap_bin=fake_bwrap)
    host = model.split(":")[1]
    with pytest.raises(HarnessRefused, match=rf"`confine` is not supported for the host '{host}'.*pi"):
        await plan_harness(_request(workspace, model, confine=True), config=_config(), hosts=hosts)


async def test_write_mode_still_needs_the_config_key_when_confined(
    workspace: Path, bins: dict[str, str], fake_bwrap: str
) -> None:
    hosts = HarnessHosts(bins, environ={"PATH": ""}, bwrap_bin=fake_bwrap)
    with pytest.raises(HarnessRefused, match="harness_allow_write"):
        await plan_harness(_request(workspace, confine=True, mode="write"), config=_config(), hosts=hosts)
    plan = await plan_harness(_request(workspace, confine=True, mode="write"), config=_config(write=True), hosts=hosts)
    assert plan is not None and plan.mode == "write" and plan.confine


def test_confine_defaults_to_off_and_rejects_a_non_boolean() -> None:
    assert HarnessOptions().confine is False
    assert HarnessOptions(confine=True).confine is True
    with pytest.raises(ValueError):
        HarnessOptions(confine="maybe")  # type: ignore[arg-type]


# -- the argv -------------------------------------------------------------------


def _setup(**fields: Any) -> ConfineSetup:
    values: dict[str, Any] = {"agent_dir": "/state/run.agent", "home": "/home/u", "prompt_file": "/state/run.prompt"}
    values.update(fields)
    return ConfineSetup(**values)


def _binds(argv: list[str], flag: str) -> list[tuple[str, str]]:
    return [(argv[i + 1], argv[i + 2]) for i, word in enumerate(argv) if word == flag]


def test_the_argv_wraps_the_host_and_ends_with_it() -> None:
    argv = confine_argv(
        FAKE_BWRAP,
        program_argv=["/nix/store/x-pi/bin/pi", "-p", "@/state/run.prompt"],
        cwd="/work/notes",
        writable=False,
        setup=_setup(),
    )
    assert argv[0] == FAKE_BWRAP
    assert argv[argv.index("--") + 1 :] == ["/nix/store/x-pi/bin/pi", "-p", "@/state/run.prompt"]
    assert "--unshare-all" in argv and "--share-net" in argv and "--die-with-parent" in argv
    assert argv[argv.index("--chdir") + 1] == "/work/notes"


def test_only_the_nix_store_is_bound_not_all_of_nix_and_the_session_is_new() -> None:
    argv = confine_argv(FAKE_BWRAP, program_argv=["/nix/store/x/pi"], cwd="/w", writable=False, setup=_setup())
    sources = [src for flag in ("--bind", "--ro-bind", "--ro-bind-try") for src, _ in _binds(argv, flag)]
    assert "/nix/store" in sources
    for path in ("/nix", "/nix/var", "/run", "/run/current-system", "/etc/static", "/home", "/"):
        assert path not in sources
    assert "--new-session" in argv


def test_the_working_folder_is_read_only_by_default_and_read_write_in_write_mode() -> None:
    kwargs: dict[str, Any] = {"program_argv": ["/nix/store/x/pi"], "cwd": "/work/notes", "setup": _setup()}
    read_only = confine_argv(FAKE_BWRAP, writable=False, **kwargs)
    write = confine_argv(FAKE_BWRAP, writable=True, **kwargs)
    assert ("/work/notes", "/work/notes") in _binds(read_only, "--ro-bind")
    assert ("/work/notes", "/work/notes") not in _binds(read_only, "--bind")
    assert ("/work/notes", "/work/notes") in _binds(write, "--bind")
    assert ("/work/notes", "/work/notes") not in _binds(write, "--ro-bind")


def test_the_home_folder_is_empty_and_only_the_named_paths_are_bound() -> None:
    argv = confine_argv(
        FAKE_BWRAP,
        program_argv=["/nix/store/x/pi"],
        cwd="/home/u/vault/notes",
        writable=True,
        setup=_setup(key_files=("/run/secrets/deepseek-api-key",)),
    )
    tmpfs = [argv[i + 1] for i, word in enumerate(argv) if word == "--tmpfs"]
    assert tmpfs == ["/tmp", "/home/u"]
    sources = [src for flag in ("--bind", "--ro-bind", "--ro-bind-try") for src, _ in _binds(argv, flag)]
    assert "/home/u" not in sources and "/home" not in sources and "/" not in sources
    # Every bind source under the home folder is a path that the caller named.
    under_home = sorted(src for src in sources if src.startswith("/home/u"))
    assert under_home == ["/home/u/vault/notes"]
    assert ("/run/secrets/deepseek-api-key",) * 2 in _binds(argv, "--ro-bind")
    assert ("/state/run.prompt",) * 2 in _binds(argv, "--ro-bind")
    assert ("/state/run.agent",) * 2 in _binds(argv, "--bind")


def test_the_empty_home_comes_before_the_working_folder_and_the_working_folder_before_the_run_files() -> None:
    argv = confine_argv(
        FAKE_BWRAP, program_argv=["/nix/store/x/pi"], cwd="/home/u/work", writable=False, setup=_setup()
    )
    home = argv.index("/home/u")
    work = argv.index("/home/u/work")
    prompt = argv.index("/state/run.prompt")
    agent = argv.index("/state/run.agent")
    assert home < work < prompt < agent


def test_a_program_outside_the_system_folders_is_bound_by_its_real_path(tmp_path: Path) -> None:
    real = tmp_path / "real" / "pi"
    real.parent.mkdir()
    real.write_text("#!/bin/sh\n", encoding="utf-8")
    link = tmp_path / "link"
    link.symlink_to(real)
    argv = confine_argv(FAKE_BWRAP, program_argv=[str(link)], cwd="/w", writable=False, setup=_setup())
    assert (str(real), str(real)) in _binds(argv, "--ro-bind")
    assert argv[-1] == str(real)


def test_a_program_in_the_nix_store_needs_no_extra_bind() -> None:
    argv = confine_argv(FAKE_BWRAP, program_argv=["/nix/store/x-pi/bin/pi"], cwd="/w", writable=False, setup=_setup())
    assert ("/nix/store/x-pi/bin/pi",) * 2 not in _binds(argv, "--ro-bind")


def _plan(bin: str, **fields: Any) -> HarnessPlan:
    values: dict[str, Any] = {
        "host": "pi",
        "host_model": "deepseek/deepseek-flash",
        "bin": bin,
        "cwd": "/work/notes",
        "timeout_seconds": 30,
    }
    values.update(fields)
    return HarnessPlan(**values)


def test_the_run_record_shows_the_sandbox_with_placeholders_and_no_key_value() -> None:
    plan = _plan("/nix/store/x-pi/bin/pi", bwrap=FAKE_BWRAP, mode="write")
    argv = recorded_argv(plan, run_id="run-1", schema=None, key_files=("/run/secrets/deepseek-api-key",))
    assert argv[0] == FAKE_BWRAP
    assert "<agent-dir>" in argv and "<prompt-file>" in argv and argv[-1] == "@<prompt-file>"
    assert "/run/secrets/deepseek-api-key" in argv
    assert ("/work/notes", "/work/notes") in _binds(argv, "--bind")


def test_an_unconfined_plan_keeps_the_plain_host_argv() -> None:
    plan = _plan("/nix/store/x-pi/bin/pi")
    argv = recorded_argv(plan, run_id="run-1", schema=None)
    assert argv[0] == "/nix/store/x-pi/bin/pi" and "bwrap" not in " ".join(argv)
    real = build_argv(plan, session_id="s", schema=None, prompt_file="/p", schema_file=None)
    assert real[0] == "/nix/store/x-pi/bin/pi"


# -- the host config and the environment -----------------------------------------


def _pi_home(tmp_path: Path, *, key_file: Path) -> dict[str, str]:
    agent = tmp_path / "home" / ".pi" / "agent"
    agent.mkdir(parents=True)
    models = {
        "providers": {
            "deepseek": {"api": "openai-completions", "apiKey": f"!cat {key_file} 2>/dev/null || cat ~/.config/none"},
            "other": {"apiKey": "!cat /run/secrets/other-key", "headers": {"x": "!cat /etc/hostname"}},
        }
    }
    (agent / "models.json").write_text(json.dumps(models), encoding="utf-8")
    (agent / "auth.json").write_text('{"other": "SECRET-LOGIN"}', encoding="utf-8")
    return {"HOME": str(tmp_path / "home")}


def test_the_minimal_pi_config_holds_only_the_provider_of_the_host_model(tmp_path: Path) -> None:
    key_file = tmp_path / "deepseek.key"
    key_file.write_text(KEY, encoding="utf-8")
    environ = _pi_home(tmp_path, key_file=key_file)
    directory = tmp_path / "agent"
    key_files = prepare_pi_agent_dir(directory, host_model="deepseek/deepseek-flash", environ=environ)

    models = json.loads((directory / "models.json").read_text(encoding="utf-8"))
    assert list(models["providers"]) == ["deepseek"]
    assert key_files == (str(key_file),)
    assert [path.name for path in directory.iterdir()] == ["models.json"]
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE((directory / "models.json").stat().st_mode) == 0o600
    assert "other" not in (directory / "models.json").read_text(encoding="utf-8")


def test_header_commands_of_the_kept_provider_name_key_files_too(tmp_path: Path) -> None:
    environ = _pi_home(tmp_path, key_file=tmp_path / "missing.key")
    key_files = prepare_pi_agent_dir(tmp_path / "agent", host_model="other/x", environ=environ)
    assert "/etc/hostname" in key_files and "/run/secrets/other-key" not in key_files


@pytest.mark.parametrize("model", ["deepseek", None, "builtin/model"])
def test_a_host_model_with_no_listed_provider_gets_an_empty_config_folder(tmp_path: Path, model: str | None) -> None:
    environ = _pi_home(tmp_path, key_file=tmp_path / "k")
    directory = tmp_path / "agent"
    assert prepare_pi_agent_dir(directory, host_model=model, environ=environ) == ()
    assert list(directory.iterdir()) == []


def test_a_broken_models_file_gives_an_empty_config_folder(tmp_path: Path) -> None:
    environ = _pi_home(tmp_path, key_file=tmp_path / "k")
    (tmp_path / "home" / ".pi" / "agent" / "models.json").write_text("{not json", encoding="utf-8")
    assert prepare_pi_agent_dir(tmp_path / "agent", host_model="deepseek/x", environ=environ) == ()


def test_the_key_variable_reaches_a_confined_host_only(tmp_path: Path) -> None:
    environ = {"PATH": "/bin", "HOME": "/home/u", "DEEPSEEK_API_KEY": KEY, "OPENAI_API_KEY": "router-key-value"}
    assert "DEEPSEEK_API_KEY" not in child_env(HOSTS["pi"], environ, router_key_env="OPENAI_API_KEY")
    confined = child_env(HOSTS["pi"], environ, router_key_env="OPENAI_API_KEY", confined=True)
    assert confined["DEEPSEEK_API_KEY"] == KEY and "OPENAI_API_KEY" not in confined


def test_the_confined_env_points_pi_at_the_minimal_folder_and_drops_the_session_folder() -> None:
    env = {
        "PATH": "/bin",
        "HOME": "/home/u",
        "PI_CODING_AGENT_DIR": "/home/u/.pi/agent",
        "PI_CODING_AGENT_SESSION_DIR": "/s",
    }
    result = confined_env(env, agent_dir="/state/run.agent", home="/home/u")
    assert result["PI_CODING_AGENT_DIR"] == "/state/run.agent"
    assert "PI_CODING_AGENT_SESSION_DIR" not in result


def test_the_scrub_list_holds_the_confined_key() -> None:
    assert secret_values({"DEEPSEEK_API_KEY": KEY}) == [KEY]


# -- the health listing ----------------------------------------------------------


async def _capabilities(hosts: HarnessHosts) -> list[str]:
    from agentman.daemon import AgentmanApp

    app = AgentmanApp(_config())
    app.hosts = hosts
    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await app._route("GET", "/v1/health", {}, b"", None, send)
    return json.loads(sent[-1]["body"])["capabilities"]


async def test_health_lists_harness_confine_only_when_bwrap_is_found(bins: dict[str, str], fake_bwrap: str) -> None:
    with_bwrap = await _capabilities(HarnessHosts(bins, environ={"PATH": ""}, bwrap_bin=fake_bwrap))
    without = await _capabilities(HarnessHosts(bins, environ={"PATH": ""}))
    no_host = await _capabilities(HarnessHosts({}, environ={"PATH": ""}, bwrap_bin=fake_bwrap))
    assert "harness-confine" in with_bwrap and "harness-confine" not in without
    assert "harness-confine" not in no_host


# -- a real sandbox --------------------------------------------------------------


def _bwrap_works() -> str | None:
    path = shutil.which("bwrap")
    if path is None:
        return None
    try:
        done = subprocess.run(
            [path, "--unshare-all", "--ro-bind", "/", "/", "--", "/bin/sh", "-c", "true"],
            capture_output=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return path if done.returncode == 0 else None


BWRAP = _bwrap_works()

STUB = """#!/bin/sh
# A stub Pi. It uses only shell built-ins, so it runs in the sandbox.
outside=%(outside)s
secret=%(secret)s
if read -r _ < "$PWD/inside.txt" 2>/dev/null; then inside=readable; else inside=denied; fi
if read -r _ < "$PWD/link-to-outside" 2>/dev/null; then link=readable; else link=denied; fi
if [ -e /nix/var ]; then nixvar=present; else nixvar=absent; fi
if [ -e /run/current-system ]; then run=present; else run=absent; fi
if read -r _ < "$outside" 2>/dev/null; then out=readable; else out=denied; fi
if read -r _ < "$secret" 2>/dev/null; then home=readable; else home=denied; fi
if printf 'written' > "$PWD/written.txt" 2>/dev/null; then wrote=ok; else wrote=denied; fi
if [ -e "$PI_CODING_AGENT_DIR/models.json" ]; then models=present; else models=none; fi
if [ -n "$DEEPSEEK_API_KEY" ]; then key=set; else key=unset; fi
text="inside=$inside outside=$out link=$link nixvar=$nixvar run=$run home=$home write=$wrote models=$models key=$key"
block='"content":[{"type":"text","text":"%%s"}],"stopReason":"stop"'
msg=$(printf "$block" "$text")
printf '{"type":"message_end","message":{"role":"assistant",%%s}}\\n' "$msg"
printf '{"type":"agent_end","messages":[{"role":"assistant",%%s}]}\\n' "$msg"
"""


@pytest.mark.skipif(BWRAP is None, reason="bwrap is missing or cannot make a user namespace here")
@pytest.mark.parametrize(("mode", "wrote"), [("read-only", "denied"), ("write", "ok")])
async def test_a_stub_host_in_the_sandbox_cannot_read_outside_its_folder(tmp_path: Path, mode: str, wrote: str) -> None:
    assert BWRAP is not None
    home = tmp_path / "home"
    (home / ".config").mkdir(parents=True)
    secret = home / ".config" / "secret.txt"
    secret.write_text("home secret\n", encoding="utf-8")
    key_file = tmp_path / "deepseek.key"
    key_file.write_text(KEY, encoding="utf-8")
    pi_dir = home / ".pi" / "agent"
    pi_dir.mkdir(parents=True)
    models = {"providers": {"deepseek": {"apiKey": f"!cat {key_file}"}, "other": {"apiKey": "x"}}}
    (pi_dir / "models.json").write_text(json.dumps(models), encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside secret\n", encoding="utf-8")
    work = tmp_path / "work"
    work.mkdir()
    (work / "inside.txt").write_text("inside\n", encoding="utf-8")
    (work / "link-to-outside").symlink_to(outside)
    stub = tmp_path / "bin" / "pi"
    stub.parent.mkdir()
    stub.write_text(STUB % {"outside": json.dumps(str(outside)), "secret": json.dumps(str(secret))}, encoding="utf-8")
    stub.chmod(0o755)
    state = tmp_path / "state"
    state.mkdir()

    plan = HarnessPlan(
        host="pi",
        host_model="deepseek/deepseek-flash",
        bin=str(stub),
        cwd=str(work),
        mode=mode,
        timeout_seconds=60,
        bwrap=BWRAP,
    )
    outcome = await execute_harness(
        plan,
        run_id="run-1",
        instructions=None,
        prompt="hi",
        output_schema=None,
        environ={"PATH": "/bin", "HOME": str(home), "DEEPSEEK_API_KEY": KEY},
        router_key_env=None,
        state_dir=state,
    )

    assert outcome.failure is None, outcome.failure
    expected = "inside=readable outside=denied link=denied nixvar=absent run=absent home=denied"
    assert outcome.final_text == f"{expected} write={wrote} models=present key=set"
    assert (work / "written.txt").exists() is (wrote == "ok")
    assert (work / "inside.txt").read_text(encoding="utf-8") == "inside\n"
    assert list(state.iterdir()) == [], "the daemon removes the prompt file and the config folder"
    assert KEY not in json.dumps(outcome.model_dump())


@pytest.mark.skipif(BWRAP is None, reason="bwrap is missing or cannot make a user namespace here")
async def test_the_unconfined_stub_reads_outside_so_the_check_has_teeth(tmp_path: Path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("outside secret\n", encoding="utf-8")
    stub = tmp_path / "pi"
    stub.write_text(STUB % {"outside": json.dumps(str(outside)), "secret": json.dumps(str(outside))}, encoding="utf-8")
    stub.chmod(0o755)
    work = tmp_path / "work"
    work.mkdir()
    (work / "inside.txt").write_text("inside\n", encoding="utf-8")
    state = tmp_path / "state"
    state.mkdir()
    plan = HarnessPlan(host="pi", bin=str(stub), cwd=str(work), mode="read-only", timeout_seconds=60)
    outcome = await execute_harness(
        plan,
        run_id="run-2",
        instructions=None,
        prompt="hi",
        output_schema=None,
        environ={"PATH": "/bin", "HOME": str(tmp_path)},
        router_key_env=None,
        state_dir=state,
    )
    assert outcome.final_text is not None and "outside=readable" in outcome.final_text


@pytest.mark.skipif(BWRAP is None, reason="bwrap is missing or cannot make a user namespace here")
async def test_a_timeout_stops_a_confined_host_and_leaves_no_process(tmp_path: Path) -> None:
    assert BWRAP is not None
    stub = tmp_path / "pi"
    stub.write_text("#!/bin/sh\nwhile :; do :; done\n", encoding="utf-8")
    stub.chmod(0o755)
    work = tmp_path / "work"
    work.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    groups: list[int] = []
    plan = HarnessPlan(host="pi", host_model="deepseek/x", bin=str(stub), cwd=str(work), timeout_seconds=1, bwrap=BWRAP)
    outcome = await execute_harness(
        plan,
        run_id="run-4",
        instructions=None,
        prompt="hi",
        output_schema=None,
        environ={"PATH": "/bin", "HOME": str(tmp_path)},
        router_key_env=None,
        state_dir=state,
        on_start=groups.append,
    )
    assert outcome.timed_out and outcome.failure is not None and outcome.failure.kind == "timeout"
    assert not group_alive(groups[0])
    assert list(state.iterdir()) == []


def test_the_daemon_start_removes_the_files_of_a_run_that_did_not_end(tmp_path: Path) -> None:
    (tmp_path / "run-1.agent").mkdir()
    (tmp_path / "run-1.agent" / "models.json").write_text("{}", encoding="utf-8")
    (tmp_path / "run-1.prompt").write_text("a prompt", encoding="utf-8")
    (tmp_path / "run-1.schema.json").write_text("{}", encoding="utf-8")
    (tmp_path / "keep.txt").write_text("other", encoding="utf-8")
    assert clean_state_dir(tmp_path) == 3
    assert [path.name for path in tmp_path.iterdir()] == ["keep.txt"]


async def test_a_failed_start_of_bwrap_is_a_start_failure_and_removes_the_files(tmp_path: Path) -> None:
    plan = HarnessPlan(
        host="pi",
        host_model="deepseek/deepseek-flash",
        bin="/nix/store/x/pi",
        cwd=str(tmp_path),
        timeout_seconds=30,
        bwrap=str(tmp_path / "no-such-bwrap"),
    )
    state = tmp_path / "state"
    state.mkdir()
    outcome = await execute_harness(
        plan,
        run_id="run-3",
        instructions=None,
        prompt="hi",
        output_schema=None,
        environ={"PATH": "/bin", "HOME": str(tmp_path)},
        router_key_env=None,
        state_dir=state,
    )
    assert outcome.failure is not None and outcome.failure.kind == "start"
    assert list(state.iterdir()) == []
    assert asyncio.get_running_loop() is not None
