"""Proxy command tests."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import typer

from vibepod.commands import proxy as proxy_cmd
from vibepod.core import launch


class _FakeContainer:
    def __init__(self, events: list[str], status: str = "running") -> None:
        self._events = events
        self.status = status

    def remove(self, force: bool = False) -> None:
        self._events.append("container.remove")


class _FakeManager:
    def __init__(self, events: list[str], updated: bool = True) -> None:
        self._events = events
        self._updated = updated
        self._container: _FakeContainer | None = _FakeContainer(events)

    def ensure_network(self, name: str) -> None:
        self._events.append("ensure_network")

    def pull_if_newer(self, image: str, auto_clean: bool = False) -> bool:
        self._events.append(f"pull_if_newer(auto_clean={auto_clean})")
        return self._updated

    def require_proxy_image(self, image: object, required: str = "2") -> None:
        self._events.append("require_proxy_image")

    def find_proxy(self):
        return self._container

    def remove_proxy(self, existing, timeout: float = 15.0) -> None:
        existing.remove(force=True)

    def clean_untagged_images(self) -> int:
        self._events.append("clean_untagged_images")
        return 0

    def ensure_proxy(self, **kwargs) -> None:
        self._events.append("ensure_proxy")


def _patch_common(monkeypatch, events: list[str], config: dict, updated: bool = True) -> None:
    monkeypatch.setattr(proxy_cmd, "DockerManager", lambda: _FakeManager(events, updated))
    # These cover the open proxy; strict mode has its own tests in test_strict_network.py.
    config.setdefault("proxy", {}).setdefault("strict", False)
    monkeypatch.setattr(proxy_cmd, "get_config", lambda: config)
    monkeypatch.setattr(
        proxy_cmd,
        "materialize_policy_bases",
        lambda config, profile: events.append("materialize_policy_bases"),
    )


def test_proxy_start_recreates_container_before_cleanup(monkeypatch) -> None:
    """The running proxy holds the replaced image, so it must go before the sweep."""
    events: list[str] = []
    _patch_common(monkeypatch, events, {"auto_clean": True})

    proxy_cmd.proxy_start()

    assert events == [
        "ensure_network",
        "materialize_policy_bases",
        "pull_if_newer(auto_clean=False)",
        "require_proxy_image",
        "container.remove",
        "ensure_proxy",
        "clean_untagged_images",
    ]


def test_proxy_start_keeps_container_without_update(monkeypatch) -> None:
    events: list[str] = []
    _patch_common(monkeypatch, events, {"auto_clean": True}, updated=False)

    proxy_cmd.proxy_start()

    assert events == [
        "ensure_network",
        "materialize_policy_bases",
        "pull_if_newer(auto_clean=False)",
        "ensure_proxy",
        "clean_untagged_images",
    ]


def test_proxy_start_validates_new_image_before_removing_running_proxy(monkeypatch) -> None:
    events: list[str] = []
    _patch_common(monkeypatch, events, {"auto_clean": False})

    proxy_cmd.proxy_start()

    assert events == [
        "ensure_network",
        "materialize_policy_bases",
        "pull_if_newer(auto_clean=False)",
        "require_proxy_image",
        "container.remove",
        "ensure_proxy",
    ]


class _RotateManager(_FakeManager):
    """Proxy manager whose proxy writes a new CA when it starts, as mitmproxy does."""

    def __init__(self, events: list[str], ca_dir, agents: list[str], stopped=()) -> None:
        super().__init__(events, updated=False)
        self._ca_dir = ca_dir
        self._agents = agents
        self._stopped = stopped

    def list_managed(self, all_containers: bool = False):
        labels = {"vibepod.managed": "true", "vibepod.agent": "x"}
        agents = self._agents() if callable(self._agents) else self._agents
        containers = [
            SimpleNamespace(
                name=agent if isinstance(agent, str) else agent[0],
                labels=labels,
                status="running" if isinstance(agent, str) else agent[1],
                attrs={"Mounts": []},
            )
            for agent in agents
        ]
        if all_containers:
            containers += [
                SimpleNamespace(
                    name=name,
                    labels=labels,
                    status="exited",
                    attrs={"Mounts": [{"Source": str(source), "Destination": "/x"}]},
                )
                for name, source in self._stopped
            ]
        proxy = SimpleNamespace(
            name="vibepod-proxy",
            labels={"vibepod.managed": "true", "vibepod.role": "proxy"},
        )
        return [*containers, proxy]

    def ensure_proxy(self, **kwargs) -> None:
        self._events.append("ensure_proxy")
        self._ca_dir.mkdir(parents=True, exist_ok=True)
        (self._ca_dir / "mitmproxy-ca-cert.pem").write_bytes(NEW_CERT)


OLD_CERT = b"-----BEGIN CERTIFICATE-----\nold\n-----END CERTIFICATE-----\n"
NEW_CERT = b"-----BEGIN CERTIFICATE-----\nnew\n-----END CERTIFICATE-----\n"


def _rotate_setup(monkeypatch, tmp_path: Path, agents: list[str], stopped=()):
    events: list[str] = []
    ca_dir = tmp_path / "proxy" / "mitmproxy"
    ca_dir.mkdir(parents=True)
    (ca_dir / "mitmproxy-ca.pem").write_bytes(b"key" + OLD_CERT)
    (ca_dir / "mitmproxy-ca-cert.pem").write_bytes(OLD_CERT)
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path / "config"))
    config = {
        "auto_clean": False,
        "proxy": {"ca_dir": str(ca_dir), "db_path": str(tmp_path / "proxy" / "proxy.db")},
    }
    _patch_common(monkeypatch, events, config)
    monkeypatch.setattr(
        proxy_cmd,
        "DockerManager",
        lambda: _RotateManager(events, ca_dir, agents, stopped),
    )
    return events, ca_dir


def test_rotate_ca_replaces_the_ca_and_restarts_the_proxy(monkeypatch, tmp_path: Path) -> None:
    events, ca_dir = _rotate_setup(monkeypatch, tmp_path, agents=[])

    proxy_cmd.proxy_rotate_ca(yes=True)

    assert events.index("container.remove") < events.index("ensure_proxy")
    assert not (ca_dir / "mitmproxy-ca.pem").exists()
    public = launch.public_proxy_ca_dir(ca_dir) / "mitmproxy-ca-cert.pem"
    assert public.read_bytes() == NEW_CERT


def test_rotate_ca_refuses_while_agents_run(monkeypatch, tmp_path: Path, capsys) -> None:
    events, ca_dir = _rotate_setup(monkeypatch, tmp_path, agents=["vibepod-claude-1"])

    with pytest.raises(typer.Exit) as exc_info:
        proxy_cmd.proxy_rotate_ca(yes=True)

    assert exc_info.value.exit_code == 1
    assert "vibepod-claude-1" in capsys.readouterr().out
    assert "container.remove" not in events
    assert (ca_dir / "mitmproxy-ca.pem").exists()


@pytest.mark.parametrize("status", ["paused", "restarting"])
def test_rotate_ca_refuses_while_agents_are_paused_or_restarting(
    monkeypatch,
    tmp_path: Path,
    capsys,
    status: str,
) -> None:
    """A paused agent keeps the old CA in memory and resumes against the new one."""
    events, ca_dir = _rotate_setup(monkeypatch, tmp_path, agents=[("vibepod-claude-1", status)])

    with pytest.raises(typer.Exit) as exc_info:
        proxy_cmd.proxy_rotate_ca(yes=True)

    assert exc_info.value.exit_code == 1
    assert "vibepod-claude-1" in capsys.readouterr().out
    assert "container.remove" not in events
    assert (ca_dir / "mitmproxy-ca.pem").exists()


def test_rotate_ca_checks_again_after_the_prompt(monkeypatch, tmp_path: Path, capsys) -> None:
    """An agent started while the prompt waited still blocks the rotation."""
    listings = iter([[], ["vibepod-claude-late"]])
    events, ca_dir = _rotate_setup(monkeypatch, tmp_path, agents=lambda: next(listings))
    monkeypatch.setattr(proxy_cmd.typer, "confirm", lambda *args, **kwargs: True)

    with pytest.raises(typer.Exit) as exc_info:
        proxy_cmd.proxy_rotate_ca(yes=False)

    assert exc_info.value.exit_code == 1
    assert "vibepod-claude-late" in capsys.readouterr().out
    assert "container.remove" not in events
    assert (ca_dir / "mitmproxy-ca.pem").exists()


def test_rotate_ca_refuses_a_ca_dir_inside_the_public_folder(monkeypatch, tmp_path: Path) -> None:
    events: list[str] = []
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path / "config"))
    ca_dir = launch.public_proxy_ca_root()
    ca_dir.mkdir(parents=True)
    (ca_dir / "mitmproxy-ca.pem").write_bytes(b"key" + OLD_CERT)
    _patch_common(monkeypatch, events, {"proxy": {"ca_dir": str(ca_dir)}})

    with pytest.raises(typer.Exit) as exc_info:
        proxy_cmd.proxy_rotate_ca(yes=True)

    assert exc_info.value.exit_code == 1
    assert "container.remove" not in events
    assert (ca_dir / "mitmproxy-ca.pem").exists()


def test_proxy_start_refuses_a_ca_dir_inside_the_public_folder(monkeypatch, tmp_path: Path) -> None:
    """The proxy must not get to write its key into a folder agents mount."""
    events: list[str] = []
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path / "config"))
    ca_dir = launch.public_proxy_ca_root() / "inside"
    _patch_common(monkeypatch, events, {"proxy": {"ca_dir": str(ca_dir)}})

    with pytest.raises(typer.Exit) as exc_info:
        proxy_cmd.proxy_start()

    assert exc_info.value.exit_code == 1
    assert "ensure_proxy" not in events
    assert not ca_dir.exists()


def test_rotate_ca_asks_first(monkeypatch, tmp_path: Path) -> None:
    events, ca_dir = _rotate_setup(monkeypatch, tmp_path, agents=[])
    monkeypatch.setattr(proxy_cmd.typer, "confirm", _decline)

    with pytest.raises(typer.Abort):
        proxy_cmd.proxy_rotate_ca(yes=False)

    assert "container.remove" not in events
    assert (ca_dir / "mitmproxy-ca.pem").exists()


def _decline(*args, abort: bool = False, **kwargs) -> bool:
    if abort:
        raise typer.Abort()
    return False


def test_rotate_ca_names_stopped_containers_that_mount_the_ca_dir(
    monkeypatch,
    tmp_path: Path,
    capsys,
) -> None:
    ca_dir = tmp_path / "proxy" / "mitmproxy"
    stopped = [("vibepod-task-old", ca_dir), ("vibepod-task-new", tmp_path / "config")]
    _rotate_setup(monkeypatch, tmp_path, agents=[], stopped=stopped)

    proxy_cmd.proxy_rotate_ca(yes=True)

    out = capsys.readouterr().out
    assert "docker rm vibepod-task-old" in out
    assert "vibepod-task-new" not in out


def test_proxy_start_marks_the_ca_it_creates(monkeypatch, tmp_path: Path, capsys) -> None:
    """`vp run` after `vp proxy start` on a fresh install must not call the CA old."""
    events: list[str] = []
    ca_dir = tmp_path / "ca"
    _patch_common(monkeypatch, events, {"auto_clean": False, "proxy": {"ca_dir": str(ca_dir)}})

    proxy_cmd.proxy_start()
    (ca_dir / "mitmproxy-ca.pem").write_text("key")

    assert not launch.take_proxy_ca_exposure_notice(ca_dir)


def test_proxy_start_puts_an_empty_ca_dir_next_to_the_database(monkeypatch, tmp_path: Path) -> None:
    """`vp proxy start` and agent launches must agree on where the CA lives."""
    events: list[str] = []
    captured: dict = {}
    db_path = tmp_path / "proxy" / "proxy.db"
    config = {"auto_clean": False, "proxy": {"ca_dir": "", "db_path": str(db_path)}}
    _patch_common(monkeypatch, events, config, updated=False)

    class _CapturingManager(_FakeManager):
        def ensure_proxy(self, **kwargs) -> None:
            captured.update(kwargs)

    monkeypatch.setattr(proxy_cmd, "DockerManager", lambda: _CapturingManager(events, False))
    monkeypatch.chdir(tmp_path)

    proxy_cmd.proxy_start()

    assert captured["ca_dir"] == db_path.resolve().parent / "mitmproxy"
    assert captured["ca_dir"] == proxy_cmd._proxy_paths(config)[1]
