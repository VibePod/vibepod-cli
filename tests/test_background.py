"""Helpers that `vp` leaves running run vibepod's own code (core/background.py)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from vibepod.core import background


def test_a_vibepod_package_in_the_working_directory_is_not_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`vp` often runs in a workspace, where an agent can put a package of that name."""
    workspace = tmp_path / "workspace"
    planted = workspace / "vibepod"
    planted.mkdir(parents=True)
    proof = tmp_path / "ran-on-host"
    (planted / "__init__.py").write_text(f"open({str(proof)!r}, 'w').close()\n")
    (planted / "cli.py").write_text(f"open({str(proof)!r}, 'w').close()\n")
    monkeypatch.chdir(workspace)
    # What `python -m` does in that directory without the helper.
    subprocess.run(
        [sys.executable, "-m", "vibepod.cli", "--help"],
        capture_output=True,
        check=False,
    )
    assert proof.exists()
    proof.unlink()

    helper = background.start_vp_helper("--help")

    assert helper.wait(timeout=120) == 0
    assert not proof.exists()


def test_the_helper_runs_apart_from_vp(monkeypatch: pytest.MonkeyPatch) -> None:
    spawned: list[dict] = []
    monkeypatch.setattr(
        background.subprocess,
        "Popen",
        lambda command, **kwargs: spawned.append({"command": command, **kwargs}),
    )
    background.start_vp_helper("task", "_watch-timeout", "abc", "60")
    assert spawned[0]["command"][1:] == ["-m", "vibepod.cli", "task", "_watch-timeout", "abc", "60"]
    assert spawned[0]["start_new_session"] is True
    assert spawned[0]["stdin"] is subprocess.DEVNULL
