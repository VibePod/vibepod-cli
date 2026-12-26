"""Tests for the claude long-lived token storage + injection."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
import typer

from vibepod.commands import run as run_cmd


def test_read_missing_token(tmp_path: Path) -> None:
    assert run_cmd._read_claude_stored_token(tmp_path) is None


def test_write_and_read_token(tmp_path: Path) -> None:
    path = run_cmd._write_claude_stored_token(tmp_path, "  sk-ant-oat01-abc_1-23  \n")
    assert path == tmp_path / "oauth-token"
    assert path.read_text(encoding="utf-8") == "sk-ant-oat01-abc_1-23\n"
    if os.name == "posix":
        assert oct(path.stat().st_mode)[-3:] == "600"
    assert run_cmd._read_claude_stored_token(tmp_path) == "sk-ant-oat01-abc_1-23"


def test_empty_token_file_is_none(tmp_path: Path) -> None:
    (tmp_path / "oauth-token").write_text("   \n", encoding="utf-8")
    assert run_cmd._read_claude_stored_token(tmp_path) is None


def test_token_filename_matches_doctor(tmp_path: Path) -> None:
    """The filename written by run.py must match what doctor.py inspects."""
    path = run_cmd._write_claude_stored_token(tmp_path, "sk-ant-oat01-abc")
    # doctor.py reads `<config_dir>/oauth-token` directly
    assert path.name == "oauth-token"


@pytest.mark.skipif(
    os.name != "posix",
    reason="POSIX permissions not available",
)
def test_write_token_permissions_ignore_umask(tmp_path: Path) -> None:
    old_umask = os.umask(0o177)
    try:
        path = run_cmd._write_claude_stored_token(tmp_path, "sk-umask-test")
    finally:
        os.umask(old_umask)
    assert oct(path.stat().st_mode)[-3:] == "600"


def test_a_planted_link_never_reaches_the_container(tmp_path: Path, capsys) -> None:
    """`ln -s ~/.ssh/id_ed25519 /claude/oauth-token` must not hand the key to the next run."""
    key = tmp_path / "id_ed25519"
    key.write_text("sk-ant-oat01-even-if-it-looked-right\n", encoding="utf-8")
    config_dir = tmp_path / "claude"
    config_dir.mkdir()
    (config_dir / "oauth-token").symlink_to(key)

    assert run_cmd._read_claude_stored_token(config_dir) is None
    assert "Not using the stored claude token" in " ".join(capsys.readouterr().out.split())


def test_saving_a_token_replaces_a_planted_link(tmp_path: Path) -> None:
    victim = tmp_path / "victim"
    victim.write_text("keep me", encoding="utf-8")
    config_dir = tmp_path / "claude"
    config_dir.mkdir()
    (config_dir / "oauth-token").symlink_to(victim)

    path = run_cmd._write_claude_stored_token(config_dir, "sk-ant-oat01-new")

    assert victim.read_text(encoding="utf-8") == "keep me"
    assert not path.is_symlink()
    assert run_cmd._read_claude_stored_token(config_dir) == "sk-ant-oat01-new"


@pytest.mark.parametrize(
    "content",
    ["-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n", "sk-ant-oat01-a\nsecond line", "\xff" * 9000],
)
def test_content_that_is_no_token_is_not_used(tmp_path: Path, content: str) -> None:
    (tmp_path / "oauth-token").write_text(content, encoding="utf-8")
    assert run_cmd._read_claude_stored_token(tmp_path) is None


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_a_named_pipe_does_not_hang_the_launch(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / "oauth-token")
    assert run_cmd._read_claude_stored_token(tmp_path) is None


def test_a_pasted_non_token_is_not_saved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_cmd, "_read_masked_line", lambda prompt: "hunter2")
    with pytest.raises(typer.Exit):
        run_cmd._capture_claude_setup_token(tmp_path)
    assert not (tmp_path / "oauth-token").exists()


def test_every_token_that_is_accepted_can_be_read_back(tmp_path: Path) -> None:
    longest = "sk-ant-oat" + "a" * 4085
    assert run_cmd._is_claude_token(longest)
    run_cmd._write_claude_stored_token(tmp_path, longest)
    assert run_cmd._read_claude_stored_token(tmp_path) == longest
    assert not run_cmd._is_claude_token(longest + "a")


@pytest.mark.skipif(os.name == "nt", reason="needs POSIX modes")
def test_the_token_is_readable_whatever_the_umask(tmp_path: Path) -> None:
    before = os.umask(0o777)
    try:
        path = run_cmd._write_claude_stored_token(tmp_path, "sk-ant-oat01-x")
    finally:
        os.umask(before)
    assert path.stat().st_mode & 0o777 == 0o600
