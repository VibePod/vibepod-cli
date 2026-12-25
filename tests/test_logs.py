"""Logs command tests."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import typer

from vibepod.commands import logs as logs_cmd


class _FakeContainer:
    def __init__(self, events: list[str]) -> None:
        self._events = events

    def remove(self, force: bool = False) -> None:
        self._events.append("container.remove")


class _FakeManager:
    def __init__(self, events: list[str], updated: bool = True) -> None:
        self._events = events
        self._updated = updated
        self._container = _FakeContainer(events)
        self._image_ids = iter(["old-id", "new-id"])

    def image_id(self, image: str) -> str | None:
        return next(self._image_ids)

    def pull_if_newer(self, image: str, auto_clean: bool = False) -> bool:
        self._events.append(f"pull_if_newer(auto_clean={auto_clean})")
        return self._updated

    def find_datasette(self):
        return self._container

    def clean_untagged_images(self) -> int:
        self._events.append("clean_untagged_images")
        return 0

    def ensure_datasette(self, **kwargs) -> None:
        self._events.append("ensure_datasette")
        self.datasette_kwargs = kwargs


def _patch_common(
    monkeypatch,
    events: list[str],
    config: dict,
    updated: bool = True,
) -> _FakeManager:
    manager = _FakeManager(events, updated)
    monkeypatch.setattr(logs_cmd, "DockerManager", lambda: manager)
    monkeypatch.setattr(logs_cmd, "get_config", lambda: config)
    monkeypatch.setattr(logs_cmd, "_wait_for_datasette", lambda url: True)
    return manager


def test_logs_start_cleans_images_after_container(monkeypatch) -> None:
    events: list[str] = []
    _patch_common(monkeypatch, events, {"auto_clean": True})

    logs_cmd.logs_start(port=None, no_open=True)

    assert events == [
        "pull_if_newer(auto_clean=False)",
        "container.remove",
        "clean_untagged_images",
        "ensure_datasette",
    ]


def test_logs_start_skips_image_cleanup_without_auto_clean(monkeypatch) -> None:
    events: list[str] = []
    _patch_common(monkeypatch, events, {"auto_clean": False})

    logs_cmd.logs_start(port=None, no_open=True)

    assert events == [
        "pull_if_newer(auto_clean=False)",
        "container.remove",
        "ensure_datasette",
    ]


def test_logs_start_cleans_leftovers_without_update(monkeypatch) -> None:
    """Leftovers from an earlier failed removal are swept even when nothing changed."""
    events: list[str] = []
    _patch_common(monkeypatch, events, {"auto_clean": True}, updated=False)

    logs_cmd.logs_start(port=None, no_open=True)

    assert events == [
        "pull_if_newer(auto_clean=False)",
        "clean_untagged_images",
        "ensure_datasette",
    ]


def test_logs_start_publishes_on_loopback_by_default(monkeypatch) -> None:
    events: list[str] = []
    warnings: list[str] = []
    manager = _patch_common(monkeypatch, events, {"auto_clean": False}, updated=False)
    monkeypatch.setattr(logs_cmd, "warning", warnings.append)

    logs_cmd.logs_start(port=None, no_open=True)

    assert manager.datasette_kwargs["host"] == "127.0.0.1"
    assert manager.datasette_kwargs["port"] == 8001
    assert warnings == []


def test_logs_start_warns_when_published_beyond_loopback(monkeypatch) -> None:
    events: list[str] = []
    warnings: list[str] = []
    manager = _patch_common(
        monkeypatch,
        events,
        {"auto_clean": False, "logging": {"ui_host": "127.0.0.1", "ui_port": 9001}},
        updated=False,
    )
    monkeypatch.setattr(logs_cmd, "warning", warnings.append)

    logs_cmd.logs_start(port=None, no_open=True, host="0.0.0.0")

    assert manager.datasette_kwargs["host"] == "0.0.0.0"
    assert manager.datasette_kwargs["port"] == 9001
    assert len(warnings) == 1
    assert "0.0.0.0" in warnings[0]


def test_logs_start_takes_the_host_from_config(monkeypatch) -> None:
    events: list[str] = []
    manager = _patch_common(
        monkeypatch,
        events,
        {"auto_clean": False, "logging": {"ui_host": "192.168.1.5"}},
        updated=False,
    )
    monkeypatch.setattr(logs_cmd, "warning", lambda msg: None)

    logs_cmd.logs_start(port=None, no_open=True)

    assert manager.datasette_kwargs["host"] == "192.168.1.5"


def test_ui_base_url() -> None:
    assert logs_cmd._ui_base_url("127.0.0.1", 8001) == "http://localhost:8001"
    assert logs_cmd._ui_base_url("0.0.0.0", 8001) == "http://localhost:8001"
    assert logs_cmd._ui_base_url("192.168.1.5", 9001) == "http://192.168.1.5:9001"
    assert logs_cmd._ui_base_url("fd00::5", 8001) == "http://[fd00::5]:8001"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, "127.0.0.1"),
        ("", "127.0.0.1"),
        ("  ", "127.0.0.1"),
        ("localhost", "127.0.0.1"),
        ("LOCALHOST", "127.0.0.1"),
        ("[::1]", "::1"),
        (" 0.0.0.0 ", "0.0.0.0"),
        ("fd00:0:0::5", "fd00::5"),
    ],
)
def test_ui_host_normalizes(value, expected) -> None:
    assert logs_cmd._ui_host(value) == expected


@pytest.mark.parametrize("value", ["example.com", "127.0.0.1:8001", "[bad]", "999.1.1.1"])
def test_ui_host_refuses_what_docker_cannot_bind(value, capsys) -> None:
    with pytest.raises(typer.Exit) as exc_info:
        logs_cmd._ui_host(value)

    assert exc_info.value.exit_code == 2
    assert "Invalid Datasette host" in capsys.readouterr().out


@pytest.mark.parametrize(("host", "warned"), [("::1", False), ("127.0.0.2", False), ("::", True)])
def test_logs_start_warns_only_beyond_loopback(monkeypatch, host: str, warned: bool) -> None:
    events: list[str] = []
    warnings: list[str] = []
    _patch_common(monkeypatch, events, {"auto_clean": False}, updated=False)
    monkeypatch.setattr(logs_cmd, "warning", warnings.append)

    logs_cmd.logs_start(port=None, no_open=True, host=host)

    assert bool(warnings) is warned


def test_logs_start_refuses_an_invalid_config_host(monkeypatch) -> None:
    events: list[str] = []
    manager = _patch_common(
        monkeypatch,
        events,
        {"auto_clean": False, "logging": {"ui_host": "lan-box"}},
        updated=False,
    )

    with pytest.raises(typer.Exit):
        logs_cmd.logs_start(port=None, no_open=True)

    assert not hasattr(manager, "datasette_kwargs")


def test_ui_host_takes_a_number_from_yaml(capsys) -> None:
    with pytest.raises(typer.Exit):
        logs_cmd._ui_host(127)

    assert "Invalid Datasette host" in capsys.readouterr().out


class _StatusContainer:
    name = "vibepod-datasette"
    status = "running"

    def __init__(self, bindings: list[dict]) -> None:
        self.attrs = {"HostConfig": {"PortBindings": {"8001/tcp": bindings}}}

    def reload(self) -> None:
        pass


@pytest.mark.parametrize(
    ("bindings", "warned"),
    [
        ([{"HostIp": "127.0.0.1", "HostPort": "8001"}], False),
        ([{"HostIp": "", "HostPort": "8001"}], True),
        ([{"HostIp": "::1", "HostPort": "8001"}, {"HostIp": "0.0.0.0", "HostPort": "8001"}], True),
    ],
)
def test_logs_status_shows_where_datasette_is_published(
    monkeypatch,
    bindings: list[dict],
    warned: bool,
) -> None:
    """A container from before the loopback default keeps running until restarted."""
    infos: list[str] = []
    warnings: list[str] = []
    container = _StatusContainer(bindings)
    monkeypatch.setattr(
        logs_cmd,
        "DockerManager",
        lambda: SimpleNamespace(find_datasette=lambda: container),
    )
    monkeypatch.setattr(logs_cmd, "info", infos.append)
    monkeypatch.setattr(logs_cmd, "warning", warnings.append)

    logs_cmd.logs_status()

    assert any(line.startswith("Published on ") for line in infos)
    assert bool(warnings) is warned
    if warned:
        assert "vp logs start" in warnings[0]
