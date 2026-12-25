"""Test configuration for local src-layout imports."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"

if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

# The config dir the test run inherited, e.g. the one a developer exports for
# everyday use. Trust records must never land there.
_INHERITED_CONFIG_DIR = os.environ.get("VP_CONFIG_DIR")


@pytest.fixture
def trust_project_config(monkeypatch, tmp_path_factory):
    """Return a function that trusts a project, as `vp config trust --yes` does.

    A project's `.vibepod/config.yaml` applies its image, env, mount, proxy and
    other sensitive keys, and its overlay is built, only once trusted; tests of
    those trust the project after writing it. Pass the config file or the
    project directory. Unless the test set its own `VP_CONFIG_DIR`, the trust
    goes to a temporary config dir, never to the user's, even when the test run
    inherited one from the environment.
    """
    from vibepod.core import overlay, project_trust
    from vibepod.core.config import get_config_root

    current = os.environ.get("VP_CONFIG_DIR")
    if not current or current == _INHERITED_CONFIG_DIR:
        monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path_factory.mktemp("vp-config")))

    def _trust(path: Path) -> None:
        project_dir = path if path.is_dir() else path.parent.parent
        config = project_dir / ".vibepod" / "config.yaml"
        project_trust.trust(
            get_config_root(),
            project_dir,
            config.read_bytes() if config.is_file() else None,
            overlays=[context.digest for context in overlay.overlay_contexts(project_dir)],
        )

    return _trust


@pytest.fixture(autouse=True)
def _reset_console_routing():
    """Undo `route_to_stderr()` (flipped by `vp run --acp`) after each test.

    The console is one shared module object; without this, stdout assertions
    in tests that run after an ACP test become order-dependent.
    """
    from vibepod.utils import console as console_mod

    console = console_mod.console
    was_stderr = console.stderr
    yield
    console_mod.console = console
    console.stderr = was_stderr


@pytest.fixture(autouse=True)
def _no_selinux_relabel(monkeypatch):
    """Pin bind modes to the plain `rw`/`ro` form so bind assertions are hermetic.

    On an enforcing SELinux host every bind would otherwise gain a `,z`
    suffix (or print the opt-in hint), which would make the suite pass or fail
    by host policy and the user's environment. `test_docker.py` points the
    probe at a real file to cover that path.
    """
    from vibepod.core import docker as docker_mod

    monkeypatch.setattr(docker_mod, "_SELINUX_ENFORCE_PATH", "/nonexistent/selinux/enforce")
    monkeypatch.setattr(docker_mod, "_selinux_notices", docker_mod._SelinuxNotices())
    monkeypatch.delenv("VP_SELINUX_RELABEL", raising=False)


@pytest.fixture(autouse=True)
def _no_ambient_herdr_env(monkeypatch):
    """Strip herdr pane env so tests are hermetic.

    Running the suite inside a herdr pane (e.g. an agent container started
    by `vp run` in herdr) would otherwise activate the wiring — including
    the HERDR_AGENT re-exec, which would exec pytest itself.
    """
    for key in list(os.environ):
        if key.startswith("HERDR_"):
            monkeypatch.delenv(key, raising=False)
