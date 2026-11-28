"""Phase A: workspace and directory resolution."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from agentman.discovery import (
    current_pointer_path,
    global_directory,
    read_current_thread,
    resolve_directories,
    resolve_workspace,
    write_current_thread,
)


def test_directory_without_git_resolves_to_itself(tmp_path: Path) -> None:
    resolved = resolve_workspace(tmp_path)
    assert resolved == tmp_path.resolve()


def test_symlinked_path_resolves_to_its_real_path(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    assert resolve_workspace(link) == real.resolve()


def test_repository_root_is_the_workspace(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    nested = tmp_path / "a" / "b"
    nested.mkdir(parents=True)
    assert resolve_workspace(nested) == tmp_path.resolve()


def test_two_worktrees_are_two_workspaces(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "file.txt").write_text("one")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.email=a@b.c", "-c", "user.name=t", "commit", "-m", "init"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    second = tmp_path / "second"
    subprocess.run(
        ["git", "worktree", "add", str(second)],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    first_workspace = resolve_workspace(repo)
    second_workspace = resolve_workspace(second)
    assert first_workspace != second_workspace
    assert first_workspace == repo.resolve()
    assert second_workspace == second.resolve()


def test_directories_report_which_exist(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_home = tmp_path / "config"
    (config_home / "agentman").mkdir(parents=True)
    (workspace / ".agentman").mkdir()

    directories = resolve_directories(workspace, xdg_config_home=config_home)
    assert directories.workspace == workspace.resolve()
    assert directories.repo == (workspace / ".agentman").resolve()
    assert directories.global_ == (config_home / "agentman").resolve()
    assert directories.precedence() == (directories.repo, directories.global_)


def test_missing_directories_are_none(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    directories = resolve_directories(workspace, xdg_config_home=tmp_path / "config")
    assert directories.repo is None
    assert directories.global_ is None
    assert directories.precedence() == ()


def test_global_directory_follows_xdg_config_home(tmp_path: Path) -> None:
    assert global_directory(tmp_path) == (tmp_path / "agentman").resolve()


def _init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True, capture_output=True)


def test_current_pointer_keeps_its_path_and_file_format(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))

    write_current_thread("/repo/a", "t-1")
    write_current_thread("/repo/b", "t-2")

    path = tmp_path / "state" / "agentman" / "current.json"
    assert current_pointer_path() == path
    # An indented JSON object that maps each workspace to a thread id, with a final newline.
    assert path.read_text(encoding="utf-8") == json.dumps({"/repo/a": "t-1", "/repo/b": "t-2"}, indent=2) + "\n"
    assert read_current_thread("/repo/a") == "t-1"
    assert read_current_thread("/repo/none") is None


def test_current_pointer_falls_back_to_the_home_state_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))

    assert current_pointer_path() == tmp_path / ".local" / "state" / "agentman" / "current.json"


def test_current_pointer_survives_a_corrupt_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    path = current_pointer_path()
    path.parent.mkdir(parents=True)
    path.write_text("not json", encoding="utf-8")

    assert read_current_thread("/repo") is None
    write_current_thread("/repo", "t-1")
    assert read_current_thread("/repo") == "t-1"
