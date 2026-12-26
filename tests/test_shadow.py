"""Secret files of the project stay out of the container (core/shadow.py)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from vibepod.core import shadow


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
    subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
    subprocess.run(["git", "add", ".env.test"], cwd=workspace, check=True)

    assert _hidden(workspace) == [".env"]

    out = " ".join(capsys.readouterr().out.split())
    assert "because git tracks them: .env.test" in out
    assert "because they are links: .env.link" in out


def test_a_path_the_user_mounts_is_left_alone(workspace: Path) -> None:
    _write(workspace, ".env")
    assert _hidden(workspace, taken=["/workspace/.env"]) == []


def test_nothing_is_mounted_into_a_directory_the_user_mounts(workspace: Path) -> None:
    _write(workspace, "app/.env", "apps/.env")
    assert _hidden(workspace, taken=["/workspace/app/"]) == ["apps/.env"]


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
