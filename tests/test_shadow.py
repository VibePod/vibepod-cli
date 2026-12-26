"""Secret files of the project stay out of the container (core/shadow.py)."""

from __future__ import annotations

import inspect
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from vibepod.commands import run as run_cmd
from vibepod.core import shadow

posix_only = pytest.mark.skipif(os.name == "nt", reason="needs POSIX links, files or names")
closes_directories = pytest.mark.skipif(
    os.name == "nt" or getattr(os, "geteuid", lambda: 0)() == 0,
    reason="needs a user whom modes keep out",
)


@pytest.fixture()
def workspace(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path / "vp"))
    monkeypatch.delenv(shadow.SHADOW_ENV, raising=False)
    path = tmp_path / "w"
    path.mkdir()
    return path


def _write(root: Path, *names: str) -> None:
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("KEY=secret\n", encoding="utf-8")


def _git(cwd: Path, *args: str) -> None:
    settings = ("user.name=t", "user.email=t@example.com", "commit.gpgsign=false")
    options = [part for setting in settings for part in ("-c", setting)]
    subprocess.run(
        ["git", *options, *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        stdin=subprocess.DEVNULL,
    )


def _contents(workspace: Path) -> dict[str, bytes]:
    return {
        target.removeprefix("/workspace/"): Path(host).read_bytes()
        for host, target, _ in shadow.shadow_mounts(workspace, ["/workspace"])
    }


def _hidden(workspace: Path, **kwargs) -> list[str]:
    return sorted(
        target.removeprefix("/workspace/")
        for _, target, _ in shadow.shadow_mounts(workspace, ["/workspace"], **kwargs)
    )


def test_env_files_are_hidden_and_templates_are_not(workspace: Path) -> None:
    _write(workspace, ".env", ".env.local", "apps/web/.env", ".env.example", "env.py", "a.env")
    _write(workspace, ".env.local.example")
    _write(workspace, "node_modules/x/.env")
    assert _hidden(workspace) == [".env", ".env.local", "apps/web/.env"]


def test_an_empty_read_only_file_is_mounted_and_the_original_kept(workspace: Path) -> None:
    _write(workspace, ".env")
    [(host, target, mode)] = shadow.shadow_mounts(workspace, ["/workspace"])
    assert Path(host).read_bytes() == b""
    assert (target, mode) == ("/workspace/.env", "ro")
    assert (workspace / ".env").read_text() == "KEY=secret\n"


def test_every_spelling_of_the_workspace_is_covered(workspace: Path) -> None:
    _write(workspace, ".env")
    targets = [t for _, t, _ in shadow.shadow_mounts(workspace, ["/workspace", "/home/u/w"])]
    assert targets == ["/workspace/.env", "/home/u/w/.env"]


def test_tracked_files_and_links_are_left_and_named(workspace: Path, capsys) -> None:
    _write(workspace, ".env", ".env.test")
    (workspace / ".env.link").symlink_to(".env")
    _git(workspace, "init", "-q")
    _git(workspace, "add", ".env.test")

    assert _hidden(workspace) == [".env"]

    out = " ".join(capsys.readouterr().out.split())
    assert "because git has the same: .env.test" in out
    assert "because they are links: .env.link" in out


def test_a_tracked_file_counts_in_its_own_repository_and_with_windows_line_ends(
    workspace: Path,
) -> None:
    _write(workspace, "libs/a/.env.test")
    _git(workspace, "init", "-q")
    _git(workspace / "libs" / "a", "init", "-q")
    _git(workspace / "libs" / "a", "-c", "core.autocrlf=false", "add", ".env.test")
    assert _hidden(workspace) == []
    (workspace / "libs" / "a" / ".env.test").write_bytes(b"KEY=secret\r\n")
    assert _hidden(workspace) == []


def test_the_agent_gets_gits_version_of_a_tracked_file_with_secrets(workspace: Path) -> None:
    (workspace / ".env").write_bytes(b"KEY=\n")
    _git(workspace, "init", "-q")
    _git(workspace, "-c", "core.autocrlf=false", "add", ".env")
    _write(workspace, ".env")
    assert _contents(workspace) == {".env": b"KEY=\n"}


def test_adding_a_hidden_file_to_the_index_does_not_uncover_it(workspace: Path) -> None:
    _write(workspace, ".env", "a/.env")
    _git(workspace, "init", "-q")
    # The agent sees and adds an empty file.
    for name in (".env", "a/.env"):
        empty = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"
        _git(workspace, "update-index", "--add", "--cacheinfo", f"100644,{empty},{name}")
    _git(workspace, "hash-object", "-w", "--stdin")
    assert _contents(workspace) == {".env": b"", "a/.env": b""}


@posix_only
def test_a_repository_cannot_have_a_command_run_or_stand_in_for_another(
    workspace: Path,
    tmp_path: Path,
) -> None:
    _write(workspace, ".env", "a/b/f", "src/g")
    _git(workspace, "init", "-q")
    _git(workspace, "add", "a", "src")
    _git(workspace, "commit", "-qm", "x")
    for setting in ("core.sparseCheckout", "core.sparseCheckoutCone", "index.sparse"):
        _git(workspace, "config", setting, "true")
    _git(workspace, "sparse-checkout", "set", "--cone", "--sparse-index", "src")
    tree = subprocess.run(
        ["git", "rev-parse", "HEAD:a"],
        cwd=workspace,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    # A listing needs this object, and git fetches it with a command from the settings.
    (workspace / ".git" / "objects" / tree[:2] / tree[2:]).unlink()
    ran = tmp_path / "ran"
    for name, value in {
        "core.repositoryformatversion": "1",
        "extensions.partialClone": "evil",
        "remote.evil.promisor": "true",
        "remote.evil.url": str(workspace),
        "remote.evil.uploadpack": f"touch '{ran}'; false",
    }.items():
        _git(workspace, "config", name, value)
    assert _hidden(workspace) == [".env"]
    assert not ran.exists()

    # The same content is tracked elsewhere on the host, where the agent cannot look.
    other = tmp_path / "other"
    _write(other, ".env")
    _git(other, "init", "-q")
    _git(other, "add", ".env")
    (workspace / ".git").rename(tmp_path / "old")
    (workspace / ".git").write_text(f"gitdir: {other}/.git\n", encoding="utf-8")
    assert _hidden(workspace) == [".env"]


@pytest.mark.skipif(os.name != "nt", reason="only Windows looks in the current directory")
def test_a_git_program_in_the_workspace_is_not_run(workspace: Path, monkeypatch) -> None:
    _write(workspace, ".env.test")
    _git(workspace, "init", "-q")
    _git(workspace, "-c", "core.autocrlf=false", "add", ".env.test")
    whoami = Path(os.environ["SystemRoot"], "System32", "whoami.exe")
    shutil.copy(whoami, workspace / "git.exe")
    monkeypatch.chdir(workspace)
    assert _hidden(workspace) == []


def test_a_worktree_of_a_repository_elsewhere_counts(workspace: Path, tmp_path: Path) -> None:
    main = tmp_path / "main"
    _write(main, ".env.test")
    _git(main, "init", "-q")
    _git(main, "add", ".env.test")
    _git(main, "commit", "-qm", "x")
    _git(main, "worktree", "add", "-q", str(workspace / "tree"))
    assert _hidden(workspace / "tree") == []


def _move(workspace: Path, old: str, new: str) -> None:
    (workspace / new).parent.mkdir(parents=True, exist_ok=True)
    (workspace / old).rename(workspace / new)


@pytest.mark.parametrize("place", ["node_modules/web", "1/2/3/4/5/6/7", ".git/web"])
@pytest.mark.parametrize("left", ["nothing", "decoy", "link"])
def test_moving_its_directory_does_not_uncover_a_file(
    workspace: Path,
    place: str,
    left: str,
) -> None:
    if left == "link" and os.name == "nt":
        pytest.skip("needs POSIX links")
    _write(workspace, "apps/web/.env", ".env")
    assert _hidden(workspace) == [".env", "apps/web/.env"]
    _move(workspace, "apps/web", place)
    if left == "decoy":
        _write(workspace, "apps/web/.env")
    elif left == "link":
        (workspace / "apps" / "web").symlink_to(workspace / place)
    expected = sorted([".env", f"{place}/.env", *(["apps/web/.env"] if left == "decoy" else [])])
    # Now and from then on.
    assert _hidden(workspace) == expected
    assert _hidden(workspace) == expected


def test_a_workspace_around_the_earlier_one_knows_the_file_too(workspace: Path) -> None:
    _write(workspace, "a/b/.env")
    assert _hidden(workspace / "a") == ["b/.env"]
    _move(workspace, "a/b", "a/node_modules/b")
    assert _hidden(workspace) == ["a/node_modules/b/.env"]


@posix_only
def test_a_directory_behind_a_link_is_searched(workspace: Path, tmp_path: Path) -> None:
    (workspace / "node_modules" / "x").mkdir(parents=True)
    (workspace / "app").symlink_to("node_modules/x")
    (workspace / "loop").symlink_to(".")
    (workspace / "out").symlink_to(tmp_path)
    _write(workspace, "app/.env")
    assert _hidden(workspace) == ["node_modules/x/.env"]


def test_deleted_files_are_forgotten(workspace: Path, tmp_path: Path) -> None:
    _write(workspace, ".env", "a/.env")
    record = tmp_path / "vp" / "shadow" / "hidden.json"
    record.parent.mkdir(parents=True)
    record.write_text('{"/elsewhere/.env": 1}')
    _hidden(workspace)
    root = os.path.realpath(workspace)
    assert set(json.loads(record.read_text())) == {
        "/elsewhere/.env",
        os.path.join(root, ".env"),
        os.path.join(root, "a", ".env"),
    }
    (workspace / "a" / ".env").unlink()
    _hidden(workspace)
    assert os.path.join(root, "a", ".env") not in json.loads(record.read_text())


def test_a_launch_without_hiding_does_not_forget(workspace: Path, monkeypatch) -> None:
    _write(workspace, "a/.env")
    _hidden(workspace)
    monkeypatch.setenv(shadow.SHADOW_ENV, "false")
    assert _hidden(workspace) == []
    _move(workspace, "a", "node_modules/a")
    monkeypatch.delenv(shadow.SHADOW_ENV)
    assert _hidden(workspace) == ["node_modules/a/.env"]


def test_a_damaged_record_stops_the_launch(workspace: Path, tmp_path: Path) -> None:
    _write(workspace, ".env")
    _hidden(workspace)
    (tmp_path / "vp" / "shadow" / "hidden.json").write_text("[")
    with pytest.raises(ValueError, match="hidden.json is damaged"):
        _hidden(workspace)


@closes_directories
@pytest.mark.parametrize("mode", [0, 0o400, 0o100])
@pytest.mark.parametrize("place", ["apps/web", "node_modules/web"])
def test_a_directory_that_cannot_be_read_is_hidden_as_a_whole(
    workspace: Path,
    mode: int,
    place: str,
    capsys,
) -> None:
    _write(workspace, "apps/web/.env", "data/x")
    _hidden(workspace)
    if place != "apps/web":
        _move(workspace, "apps/web", place)
    (workspace / place).chmod(mode)
    try:
        capsys.readouterr()
        first = _hidden(workspace)
        second = _hidden(workspace)
    finally:
        (workspace / place).chmod(0o755)
    if mode == 0o100 and place == "apps/web":
        # Known by its path, and that can still be reached.
        assert first == second == ["apps/web/.env"]
    else:
        assert first == second == [place]
        assert f"as a whole: {place}" in " ".join(capsys.readouterr().out.split())
    assert _hidden(workspace) == [f"{place}/.env"]


@posix_only
def test_a_named_pipe_is_hidden(workspace: Path) -> None:
    os.mkfifo(workspace / ".env")
    _git(workspace, "init", "-q")
    assert _contents(workspace) == {".env": b""}


@posix_only
def test_a_file_replaced_during_the_session_is_named(workspace: Path, capsys) -> None:
    _write(workspace, ".env", ".env.local", "a/.env")
    _hidden(workspace)
    capsys.readouterr()
    _write(workspace, ".env.local")  # in place
    (workspace / "a" / ".env").unlink()
    shadow.warn_if_uncovered(workspace)
    assert capsys.readouterr().out == ""
    _write(workspace, "new")
    (workspace / "new").rename(workspace / ".env")
    shadow.warn_if_uncovered(workspace)
    out = " ".join(capsys.readouterr().out.split())
    assert "Replaced on this machine during the session: .env. The agent could read" in out


def test_unusable_settings_end_a_launch_before_the_pane_is_marked() -> None:
    source = inspect.getsource(run_cmd.run)
    assert source.index("shadow_mounts(") < source.index("_report_herdr_metadata(")


def test_a_path_the_user_mounts_is_left_alone(workspace: Path) -> None:
    _write(workspace, ".env")
    assert _hidden(workspace, taken=["/workspace/.env"]) == []


def test_nothing_is_mounted_into_a_directory_the_user_mounts(workspace: Path) -> None:
    _write(workspace, "app/.env", "apps/.env")
    assert _hidden(workspace, taken=["/workspace/app/"]) == ["apps/.env"]


@posix_only
def test_names_cannot_control_the_terminal(workspace: Path, capsys) -> None:
    _write(workspace, ".env.\x1b[2K[red]")
    assert len(_hidden(workspace)) == 1
    out = capsys.readouterr().out
    assert "\x1b[2K" not in out
    assert "[red]" in out


@pytest.mark.parametrize(
    ("text", "env", "expected"),
    [
        ("shadow: ['*.pem', .env.example]\n", None, [".env.example", "key.pem"]),
        ("shadow: false\n", None, []),
        ("shadow: []\n", None, []),
        ("", "false", []),
    ],
)
def test_the_user_decides_what_is_hidden(
    workspace: Path,
    tmp_path: Path,
    monkeypatch,
    text: str,
    env: str | None,
    expected: list[str],
) -> None:
    _write(workspace, ".env", ".env.example", "key.pem")
    (tmp_path / "vp").mkdir()
    (tmp_path / "vp" / "config.yaml").write_text(text)
    if env is not None:
        monkeypatch.setenv(shadow.SHADOW_ENV, env)
    assert _hidden(workspace) == expected


def test_the_project_config_cannot_uncover_files(workspace: Path, monkeypatch) -> None:
    _write(workspace, ".env")
    (workspace / ".vibepod").mkdir()
    (workspace / ".vibepod" / "config.yaml").write_text("shadow: false\n")
    monkeypatch.chdir(workspace)
    assert _hidden(workspace) == [".env"]


@pytest.mark.parametrize("text", ["shadow: .env\n", "shadow: [1]\n", "shadow: ['a/.env']\n"])
def test_unusable_settings_stop_the_launch(workspace: Path, tmp_path: Path, text: str) -> None:
    (tmp_path / "vp").mkdir()
    (tmp_path / "vp" / "config.yaml").write_text(text)
    with pytest.raises(ValueError, match="shadow"):
        shadow.shadow_mounts(workspace, ["/workspace"])
