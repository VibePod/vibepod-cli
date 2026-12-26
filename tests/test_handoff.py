"""The report of changed files that host programs run (core/handoff.py)."""

from __future__ import annotations

import inspect
import os
from pathlib import Path

import pytest

from vibepod.commands import run as run_cmd
from vibepod.core import handoff


def _write(root: Path, name: str, text: str = "x") -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.mark.parametrize(
    ("name", "runner"),
    [
        (".git/config", "git"),
        (".git/hooks/post-checkout", "git"),
        ("vendored/lib/.git/config", "git"),
        ("vendored/lib/.git/hooks/pre-commit", "git"),
        # A pointer in place of the directory sends git to other settings.
        ("vendored/lib/.git", "git"),
        (".git", "git"),
        (".vscode/tasks.json", "editors"),
        (".claude/settings.json", "agents on the host"),
        (".vibepod/overlay/Dockerfile", "the next vp run"),
        (".venv/bin/python", "virtual environments"),
        ("package.json", "builds and scripts"),
        (".github/workflows/ci.yml", "CI"),
    ],
)
def test_new_and_changed_files_are_named_with_what_runs_them(
    tmp_path: Path,
    name: str,
    runner: str,
) -> None:
    before = handoff.snapshot(tmp_path)
    _write(tmp_path, name)
    created = handoff.snapshot(tmp_path)
    assert handoff.changes(before, created) == {runner: [f"{name} (new)"]}
    _write(tmp_path, name, "y")
    assert handoff.changes(created, handoff.snapshot(tmp_path)) == {runner: [name]}


def test_ordinary_work_is_not_reported(tmp_path: Path, capsys) -> None:
    _write(tmp_path, "package.json")
    before = handoff.snapshot(tmp_path)
    _write(tmp_path, "src/app.py")
    _write(tmp_path, "node_modules/x/.git/config")
    (tmp_path / "package.json").touch()

    assert handoff.report(tmp_path, before) is False
    assert capsys.readouterr().out == ""


@pytest.mark.skipif(os.name == "nt", reason="needs POSIX links and modes")
def test_links_and_the_executable_bit_count_but_links_are_not_followed(tmp_path: Path) -> None:
    secret = tmp_path / "secret"
    secret.write_text("s", encoding="utf-8")
    workspace = tmp_path / "w"
    _write(workspace, ".git/hooks/pre-commit")
    before = handoff.snapshot(workspace)

    (workspace / ".git/hooks/pre-commit").chmod(0o755)
    # The files behind a linked directory are not looked at, only the link is named.
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "python").write_text("x", encoding="utf-8")
    (workspace / ".venv").symlink_to(tmp_path)
    (workspace / ".envrc").symlink_to(secret)
    after = handoff.snapshot(workspace)

    assert handoff.changes(before, after) == {
        "git": [".git/hooks/pre-commit"],
        "editors": [".envrc (new)"],
        "virtual environments": [".venv (new)"],
    }
    assert after[".envrc"][1] == f"link:{secret}"


def test_names_cannot_control_the_terminal(tmp_path: Path, capsys) -> None:
    before = handoff.snapshot(tmp_path)
    _write(tmp_path, ".vscode/a\x1b[2K[red]b.json")
    assert handoff.report(tmp_path, before) is True
    out = capsys.readouterr().out
    assert "\x1b[2K" not in out
    assert "[red]" in out


def test_long_lists_are_cut(tmp_path: Path, capsys) -> None:
    before = handoff.snapshot(tmp_path)
    for number in range(20):
        _write(tmp_path, f".github/workflows/{number:02}.yml")
    handoff.report(tmp_path, before)
    assert "and 8 more" in " ".join(capsys.readouterr().out.split())


def test_filling_one_directory_does_not_hide_other_changes(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(handoff, "_MAX_FILES", 5)
    before = handoff.snapshot(tmp_path)
    for number in range(9):
        _write(tmp_path, f".git/hooks/{number}")
    _write(tmp_path, ".vscode/tasks.json")

    found = handoff.changes(before, handoff.snapshot(tmp_path))

    assert found["editors"] == [".vscode/tasks.json (new)"]
    assert ".git/hooks/ (too many to check them all)" in found["git"]


@pytest.mark.skipif(os.name == "nt", reason="needs a ctime that changes")
def test_a_large_file_with_its_time_set_back_is_still_named(tmp_path: Path) -> None:
    _write(tmp_path, "gradlew", "a" * (handoff._MAX_BYTES + 1))
    file = tmp_path / "gradlew"
    info = file.stat()
    before = handoff.snapshot(tmp_path)
    _write(tmp_path, "gradlew", "b" * (handoff._MAX_BYTES + 1))
    os.utime(file, ns=(info.st_atime_ns, info.st_mtime_ns))
    assert handoff.changes(before, handoff.snapshot(tmp_path)) == {
        "builds and scripts": ["gradlew"],
    }


def test_checkouts_of_claude_code_are_not_listed(tmp_path: Path) -> None:
    before = handoff.snapshot(tmp_path)
    _write(tmp_path, ".claude/worktrees/a/src/app.py")
    assert handoff.changes(before, handoff.snapshot(tmp_path)) == {}


def test_the_files_are_recorded_before_the_agent_runs() -> None:
    source = inspect.getsource(run_cmd.run)
    assert source.index("handoff.snapshot(") < source.index("manager.run_agent(")
