"""The report of changed files that host programs run (core/handoff.py)."""

from __future__ import annotations

import inspect
import os
import shutil
from pathlib import Path

import pytest

from vibepod.commands import run as run_cmd
from vibepod.core import handoff

posix_only = pytest.mark.skipif(os.name == "nt", reason="needs POSIX links, modes or names")


def _write(root: Path, name: str, text: str = "x") -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _since(before: handoff.Snapshot, workspace: Path) -> dict[str, list[str]]:
    found = handoff.changes(before, handoff.snapshot(workspace))
    return {
        runner: [f"{path} ({happened})" for path, happened in paths]
        for runner, paths in found.items()
    }


@pytest.mark.parametrize(
    ("name", "runner"),
    [
        (".git/config", "git"),
        (".git/hooks/post-checkout", "git"),
        ("vendored/lib/.git/config", "git in subdirectories"),
        ("vendored/lib/.git/hooks/pre-commit", "git in subdirectories"),
        # A pointer in place of the directory sends git to other settings.
        ("vendored/lib/.git", "git in subdirectories"),
        (".git", "git"),
        (".vscode/tasks.json", "editors"),
        (".claude/settings.json", "agents on the host"),
        (".vibepod/overlay/Dockerfile", "the next vp run"),
        (".venv/bin/python", "virtual environments"),
        ("package.json", "builds and scripts"),
        ("packages/a/package.json", "builds in subdirectories"),
        ("tests/unit/conftest.py", "builds in subdirectories"),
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
    assert _since(before, tmp_path) == {runner: [f"{name} (new)"]}
    _write(tmp_path, name, "y")
    assert _since(created, tmp_path) == {runner: [f"{name} (changed)"]}


def test_ordinary_work_is_not_reported(tmp_path: Path, capsys) -> None:
    _write(tmp_path, "package.json")
    _write(tmp_path, ".venv/bin/tool")
    _write(tmp_path, "packages/a/package.json")
    _write(tmp_path, "vendored/lib/.git/config")
    before = handoff.snapshot(tmp_path)
    _write(tmp_path, "src/app.py")
    _write(tmp_path, "node_modules/x/.git/config")
    _write(tmp_path, "node_modules/x/package.json")
    _write(tmp_path, ".git/hooks/pre-commit.sample")
    (tmp_path / "package.json").touch()
    for name in (".venv", "packages", "vendored"):
        shutil.rmtree(tmp_path / name)

    assert handoff.report(tmp_path, before) is False
    assert capsys.readouterr().out == ""


def test_removed_files_are_named_as_they_may_have_protected_something(tmp_path: Path) -> None:
    _write(tmp_path, ".npmrc", "ignore-scripts=true")
    _write(tmp_path, ".git/hooks/pre-push")
    before = handoff.snapshot(tmp_path)
    (tmp_path / ".npmrc").unlink()
    shutil.rmtree(tmp_path / ".git" / "hooks")
    assert _since(before, tmp_path) == {
        "git": [".git/hooks/pre-push (removed)"],
        "builds and scripts": [".npmrc (removed)"],
    }


@posix_only
def test_links_and_the_executable_bit_count(tmp_path: Path) -> None:
    secret = tmp_path / "secret"
    secret.write_text("s", encoding="utf-8")
    workspace = tmp_path / "w"
    _write(workspace, ".git/hooks/pre-commit")
    before = handoff.snapshot(workspace)

    (workspace / ".git/hooks/pre-commit").chmod(0o755)
    # Links out of the workspace are named. What is behind them is not looked at.
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "python").write_text("x", encoding="utf-8")
    (workspace / ".venv").symlink_to(tmp_path)
    (workspace / ".envrc").symlink_to(secret)
    (workspace / ".claude").symlink_to(tmp_path)
    after = handoff.snapshot(workspace)

    assert _since(before, workspace) == {
        "git": [".git/hooks/pre-commit (changed)"],
        "editors": [".envrc (new)"],
        "agents on the host": [".claude (new)"],
        "virtual environments": [".venv (new)"],
    }
    secret.write_text("other", encoding="utf-8")
    assert _since(after, workspace) == {}


@posix_only
def test_files_behind_links_inside_the_workspace_are_looked_at(tmp_path: Path) -> None:
    _write(tmp_path, "env/bin/python")
    _write(tmp_path, ".agents/skills/a/run.sh")
    _write(tmp_path, "tools/envrc")
    (tmp_path / ".venv").symlink_to("env")
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "skills").symlink_to("../.agents/skills")
    (tmp_path / ".envrc").symlink_to("tools/envrc")
    before = handoff.snapshot(tmp_path)
    assert _since(before, tmp_path) == {}

    for name in ("env/bin/python", ".agents/skills/a/run.sh", "tools/envrc"):
        _write(tmp_path, name, "y")

    assert _since(before, tmp_path) == {
        "editors": [".envrc (changed)"],
        "agents on the host": [".claude/skills/a/run.sh (changed)"],
        "virtual environments": [".venv/bin/python (changed)"],
    }


@posix_only
def test_links_in_circles_and_to_the_whole_project_come_to_an_end(tmp_path: Path) -> None:
    before = handoff.snapshot(tmp_path)
    _write(tmp_path, "src/app.py")
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "all").symlink_to("..")
    (tmp_path / ".claude" / "self").symlink_to("self")
    (tmp_path / ".claude" / "a").mkdir()
    (tmp_path / ".claude" / "a" / "up").symlink_to("..")
    (tmp_path / ".vscode").symlink_to(".zed")
    (tmp_path / ".zed").symlink_to(".vscode")
    found = _since(before, tmp_path)
    assert found.pop("editors")[:2] == [".vscode (new)", ".zed (new)"]
    assert found == {
        "agents on the host": [
            ".claude/all (new)",
            ".claude/self (new)",
            ".claude/a/up (new)",
        ],
    }


@pytest.mark.parametrize("name", ["lib", "."])
def test_the_git_directory_of_a_submodule_or_worktree_counts(tmp_path: Path, name: str) -> None:
    _write(tmp_path, f"{name}/.git", f"gitdir: {'../' if name == 'lib' else ''}store/x\n")
    before = handoff.snapshot(tmp_path)
    _write(tmp_path, "store/x/config")
    _write(tmp_path, "store/x/hooks/post-merge")
    runner = "git in subdirectories" if name == "lib" else "git"
    assert _since(before, tmp_path) == {
        runner: ["store/x/config (new)", "store/x/hooks/post-merge (new)"],
    }


@pytest.mark.parametrize("text", ["gitdir: ../../..\n", "gitdir: a\0b\n", "gitdir: ", "x", ""])
def test_a_strange_git_file_is_only_named(tmp_path: Path, text: str) -> None:
    workspace = tmp_path / "w"
    workspace.mkdir()
    before = handoff.snapshot(workspace)
    _write(workspace, "lib/.git", text)
    assert _since(before, workspace) == {"git in subdirectories": ["lib/.git (new)"]}


@pytest.mark.skipif(
    os.name == "nt" or getattr(os, "geteuid", lambda: 0)() == 0,
    reason="needs a user whom modes keep out",
)
def test_what_cannot_be_read_is_named_and_does_not_stop_the_run(tmp_path: Path) -> None:
    _write(tmp_path, ".github/workflows/ci.yml")
    _write(tmp_path, "data/x")
    _write(tmp_path, "src/x")
    _write(tmp_path, ".envrc")
    (tmp_path / "data").chmod(0)
    before = handoff.snapshot(tmp_path)
    (tmp_path / ".github").chmod(0)
    (tmp_path / "src").chmod(0)
    (tmp_path / ".envrc").chmod(0o100)
    try:
        found = _since(before, tmp_path)
    finally:
        for name in ("data", "src", ".github"):
            (tmp_path / name).chmod(0o755)
    assert found == {
        "editors": [".envrc (changed)"],
        # Not "removed": nobody knows.
        "CI": [
            ".github/actions/ (cannot be read)",
            ".github/workflows/ (cannot be read)",
        ],
        # Nor "data", which was no better before.
        "not checked": [".github/ (cannot be read)", "src/ (cannot be read)"],
    }


def test_a_problem_does_not_hide_how_the_session_ended(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    def fails(workspace: Path) -> handoff.Snapshot:
        raise ValueError("[/red]")

    monkeypatch.setattr(handoff, "snapshot", fails)
    assert handoff.report(tmp_path, {}) is True
    assert "Could not list" in capsys.readouterr().out


@posix_only
def test_names_cannot_control_the_terminal(tmp_path: Path, capsys) -> None:
    before = handoff.snapshot(tmp_path)
    _write(tmp_path, ".vscode/a\x1b[2K[red]b:bomb:.json")
    assert handoff.report(tmp_path, before) is True
    out = capsys.readouterr().out
    assert "\x1b[2K" not in out
    assert "[red]b:bomb:" in out


def test_long_lists_are_cut_and_say_where_the_rest_is(tmp_path: Path, capsys) -> None:
    before = handoff.snapshot(tmp_path)
    for number in range(20):
        _write(tmp_path, f".github/workflows/{number:02}.yml")
    handoff.report(tmp_path, before)
    assert "and 8 more in .github/workflows/" in " ".join(capsys.readouterr().out.split())


def test_a_crowd_of_files_does_not_hide_the_ones_that_run(tmp_path: Path, capsys) -> None:
    before = handoff.snapshot(tmp_path)
    for number in range(60):
        _write(tmp_path, f".git/hooks/a{number:02}")
        _write(tmp_path, f".vscode/a{number:02}/settings.json")
    _write(tmp_path, ".git/hooks/post-checkout")
    _write(tmp_path, ".vscode/tasks.json")
    _write(tmp_path, ".envrc")
    handoff.report(tmp_path, before)
    out = " ".join(capsys.readouterr().out.split())
    for name in (".git/hooks/post-checkout", ".vscode/tasks.json", ".envrc"):
        assert f"{name} (new)" in out
    assert "more in .git/hooks/" in out


def test_filling_one_directory_does_not_hide_other_changes(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(handoff, "_MAX_FILES", 5)
    _write(tmp_path, ".git/hooks/zz")
    before = handoff.snapshot(tmp_path)
    for number in range(9):
        _write(tmp_path, f".git/hooks/{number}")
    _write(tmp_path, ".git/hooks/pre-push")
    _write(tmp_path, ".vscode/tasks.json")

    found = _since(before, tmp_path)

    assert found["editors"] == [".vscode/tasks.json (new)"]
    assert found["git"][:2] == [
        ".git/hooks/ (too many to check them all)",
        ".git/hooks/pre-push (new)",
    ]
    # It is still there, only out of sight.
    assert ".git/hooks/zz (removed)" not in found["git"]


@pytest.mark.skipif(os.name == "nt", reason="needs a ctime that changes")
def test_a_large_file_with_its_time_set_back_is_still_named(tmp_path: Path) -> None:
    _write(tmp_path, "gradlew", "a" * (handoff._MAX_BYTES + 1))
    file = tmp_path / "gradlew"
    info = file.stat()
    before = handoff.snapshot(tmp_path)
    _write(tmp_path, "gradlew", "b" * (handoff._MAX_BYTES + 1))
    os.utime(file, ns=(info.st_atime_ns, info.st_mtime_ns))
    assert _since(before, tmp_path) == {"builds and scripts": ["gradlew (changed)"]}


def test_checkouts_of_claude_code_are_not_listed(tmp_path: Path) -> None:
    before = handoff.snapshot(tmp_path)
    _write(tmp_path, ".claude/worktrees/a/src/app.py")
    _write(tmp_path, ".claude/worktrees/a/package.json")
    assert _since(before, tmp_path) == {}


def test_the_files_are_recorded_before_the_agent_runs() -> None:
    source = inspect.getsource(run_cmd.run)
    assert source.index("handoff.snapshot(") < source.index("manager.run_agent(")
