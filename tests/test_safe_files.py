"""Host-side files must not lead through links that an agent planted (core/safe_files.py)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from vibepod.commands import run as run_cmd
from vibepod.core import docker as docker_mod
from vibepod.core import launch, safe_files


def _fake_xauth(monkeypatch) -> None:
    monkeypatch.setattr(launch.shutil, "which", lambda name: "/usr/bin/xauth")
    monkeypatch.setattr(
        launch.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="0100 0004 x\n", stderr=""),
    )


@pytest.mark.skipif(os.name == "nt", reason="needs POSIX links and modes")
def test_the_x11_cookie_never_goes_through_the_agents_folder(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path / "root"))
    exits: list = []
    monkeypatch.setattr(safe_files.atexit, "register", lambda *a, **kw: exits.append((*a, kw)))
    _fake_xauth(monkeypatch)
    # Where earlier versions wrote the cookie, the agent left a link to a host file.
    config_dir = tmp_path / "root" / "agents" / "claude"
    config_dir.mkdir(parents=True)
    victim = tmp_path / "victim"
    victim.write_text("keep me", encoding="utf-8")
    (config_dir / "Xauthority").symlink_to(victim)

    first = launch.prepare_x11_auth(":0", launch.x11_auth_dir(config_dir))
    second = launch.prepare_x11_auth(":0", launch.x11_auth_dir(config_dir))

    assert victim.read_text(encoding="utf-8") == "keep me"
    assert not os.path.lexists(config_dir / "Xauthority")
    assert first is not None and second is not None and first != second
    assert config_dir not in first.parents
    assert first.parent.stat().st_mode & 0o777 == 0o700
    assert first.stat().st_mode & 0o777 == 0o600
    remove, path, options = exits[0]
    remove(path, **options)
    assert not first.exists()
    assert second.exists()


def test_a_directory_in_place_of_the_old_cookie_does_not_stop_the_launch(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path / "root"))
    (tmp_path / "Xauthority").mkdir()
    assert launch.x11_auth_dir(tmp_path).is_dir()


@pytest.mark.skipif(os.name == "nt", reason="needs POSIX links")
def test_prepare_x11_auth_does_not_write_through_a_link(monkeypatch, tmp_path: Path) -> None:
    _fake_xauth(monkeypatch)
    victim = tmp_path / "victim"
    victim.write_text("keep me", encoding="utf-8")
    (tmp_path / "Xauthority").symlink_to(victim)
    assert launch.prepare_x11_auth(":0", tmp_path) is None
    assert victim.read_text(encoding="utf-8") == "keep me"


@pytest.mark.skipif(os.name == "nt", reason="needs POSIX paths")
def test_the_cookie_is_labeled_for_the_container(monkeypatch, tmp_path: Path) -> None:
    enforce = tmp_path / "enforce"
    enforce.write_text("1\n")
    monkeypatch.setattr(docker_mod, "_SELINUX_ENFORCE_PATH", str(enforce))
    monkeypatch.setenv("VP_SELINUX_RELABEL", "true")
    volumes, _ = launch.x11_volumes_and_env(":0", tmp_path / "Xauthority")
    # Only VibePod's own file: the socket belongs to the X server.
    assert [mode for _, _, mode in volumes] == ["rw", "ro,z"]


def test_no_place_for_the_cookie_does_not_stop_the_launch(monkeypatch, tmp_path: Path) -> None:
    launched: dict[str, Any] = {}

    class _Engine:
        def __getattr__(self, name: str) -> Any:
            return lambda *args, **kwargs: None

        def networks_with_running_containers(self) -> list[str]:
            return []

        def run_agent(self, **kwargs: Any) -> Any:
            launched.update(kwargs)
            raise SystemExit(99)

    def no_place(config_dir: Path) -> Path:
        raise PermissionError("read-only")

    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path / "vp"))
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(run_cmd, "_x11_auth_dir", no_place)
    monkeypatch.setattr(run_cmd, "DockerManager", _Engine)
    monkeypatch.setattr(run_cmd, "is_dir_allowed", lambda path: True)
    config = {
        "agents": {"claude": {"env": {}, "init": []}},
        "proxy": {"enabled": False, "strict": False},
        "logging": {"enabled": False},
        "network": "n",
    }
    monkeypatch.setattr(run_cmd, "get_config", lambda: config)
    with pytest.raises(SystemExit, match="99"):
        run_cmd.run(agent="claude", workspace=tmp_path, detach=True, paste_images=True)
    assert launched["env"]["DISPLAY"] == ":0"
    assert "XAUTHORITY" not in launched["env"]
