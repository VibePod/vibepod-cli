"""Tests for Docker manager image pulling and parsing helper functions."""

from __future__ import annotations

import io
import os
import socket
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from vibepod.core import docker as docker_mod
from vibepod.core.docker import (
    APIError,
    DockerClientError,
    DockerException,
    DockerManager,
    NotFound,
    _discover_podman_socket,
    bind_mode,
    parse_image_name,
)

requires_af_unix = pytest.mark.skipif(
    not hasattr(socket, "AF_UNIX"),
    reason="AF_UNIX sockets are not available on this platform",
)


# ---------------------------------------------------------------------------
# ACP support: run_agent(start=False/tty=False) and attach_stdio
# ---------------------------------------------------------------------------


class _AcpLowLevelApi:
    def __init__(self) -> None:
        self.create_kwargs: dict | None = None
        self.host_config_kwargs: dict | None = None
        self.started: str | None = None

    def create_host_config(self, **kwargs):
        self.host_config_kwargs = kwargs
        return {"Binds": kwargs["binds"], "AutoRemove": kwargs["auto_remove"]}

    def create_container(self, **kwargs):
        self.create_kwargs = kwargs
        return {"Id": "created"}

    def start(self, container_id: str) -> None:
        self.started = container_id


class _AcpLowLevelClient:
    def __init__(self) -> None:
        self.api = _AcpLowLevelApi()

        class _Containers:
            def get(self, container_id: str):
                return {"id": container_id}

        self.containers = _Containers()


def _run_acp_agent(manager: DockerManager, tmp_path: Path, **overrides):
    kwargs = dict(
        agent="claude",
        image="vibepod/claude:latest",
        workspace=tmp_path / "workspace",
        config_dir=tmp_path / "agents" / "claude",
        config_mount_path="/claude",
        env={},
        command=["npx", "-y", "@agentclientprotocol/claude-agent-acp"],
        auto_remove=True,
        name=None,
        version="test",
    )
    kwargs.update(overrides)
    return manager.run_agent(**kwargs)


def test_run_agent_start_false_creates_without_starting(tmp_path: Path) -> None:
    client = _AcpLowLevelClient()
    manager = object.__new__(DockerManager)
    manager.client = client  # type: ignore[assignment]

    (tmp_path / "workspace").mkdir()
    (tmp_path / "agents" / "claude").mkdir(parents=True)

    container = _run_acp_agent(
        manager,
        tmp_path,
        workspace_mount_path=str(tmp_path / "workspace"),
        start=False,
        tty=False,
    )

    assert container == {"id": "created"}
    assert client.api.started is None
    kwargs = client.api.create_kwargs
    assert kwargs is not None
    assert kwargs["tty"] is False
    assert kwargs["stdin_open"] is True
    assert kwargs["working_dir"] == str(tmp_path / "workspace")
    binds = client.api.host_config_kwargs["binds"]
    assert f"{tmp_path / 'workspace'}:/workspace:rw" in binds
    assert f"{tmp_path / 'workspace'}:{tmp_path / 'workspace'}:rw" in binds


def test_run_agent_workspace_mount_path_sets_working_dir(tmp_path: Path) -> None:
    client = _AcpLowLevelClient()
    manager = object.__new__(DockerManager)
    manager.client = client  # type: ignore[assignment]

    (tmp_path / "workspace").mkdir()
    (tmp_path / "agents" / "claude").mkdir(parents=True)

    _run_acp_agent(
        manager,
        tmp_path,
        workspace_mount_path=str(tmp_path / "workspace"),
        start=False,
    )

    kwargs = client.api.create_kwargs
    assert kwargs is not None
    assert kwargs["working_dir"] == str(tmp_path / "workspace")
    assert kwargs["tty"] is True
    assert "UsernsMode" not in client.api.create_kwargs["host_config"]


def test_run_agent_podman_branch_honors_start_false(tmp_path: Path) -> None:
    client = _AcpLowLevelClient()
    manager = object.__new__(DockerManager)
    manager.client = client  # type: ignore[assignment]

    (tmp_path / "workspace").mkdir()
    (tmp_path / "agents" / "claude").mkdir(parents=True)

    _run_acp_agent(
        manager,
        tmp_path,
        userns_mode="keep-id",
        workspace_mount_path=str(tmp_path / "workspace"),
        start=False,
        tty=False,
    )

    assert client.api.started is None
    kwargs = client.api.create_kwargs
    assert kwargs is not None
    assert kwargs["tty"] is False
    assert kwargs["working_dir"] == str(tmp_path / "workspace")
    binds = client.api.host_config_kwargs["binds"]
    assert f"{tmp_path / 'workspace'}:{tmp_path / 'workspace'}:rw" in binds


class _PreparedContainer:
    def __init__(self, events: list[str], *, fail_start: bool = False, fail_remove: bool = False):
        self.id = "prepared"
        self.name = "vibepod-claude-prepared"
        self.events = events
        self.fail_start = fail_start
        self.fail_remove = fail_remove

    def start(self) -> None:
        self.events.append("start")
        if self.fail_start:
            raise docker_mod.APIError("port is already allocated")

    def remove(self, force: bool = False) -> None:
        self.events.append(f"remove force={force}")
        if self.fail_remove:
            raise docker_mod.APIError("daemon gone")


class _PreparingClient:
    """The high-level docker-py API, as far as run_agent uses it to create and start."""

    def __init__(self, *, missing_image: bool = False, **container: bool) -> None:
        self.events: list[str] = []
        self.missing_image = missing_image
        self.container = _PreparedContainer(self.events, **container)
        client = self

        class _Containers:
            def create(self, **kwargs):
                if client.missing_image:
                    client.missing_image = False
                    raise docker_mod.ImageNotFound("no such image")
                assert kwargs["detach"] is True
                client.events.append("create")
                return client.container

            def run(self, **kwargs):
                raise AssertionError("starts before before_start ran")

        class _Images:
            def pull(self, image, platform=None):
                client.events.append(f"pull {image}")

        self.containers = _Containers()
        self.images = _Images()


def _prepared_manager(tmp_path: Path, client: object) -> DockerManager:
    manager = object.__new__(DockerManager)
    manager.client = client  # type: ignore[assignment]
    (tmp_path / "workspace").mkdir()
    (tmp_path / "agents" / "claude").mkdir(parents=True)
    return manager


def test_run_agent_calls_before_start_between_creating_and_starting(tmp_path: Path) -> None:
    """The redirect watcher must be running before the agent is."""
    client = _PreparingClient(missing_image=True)
    manager = _prepared_manager(tmp_path, client)

    container = _run_acp_agent(
        manager,
        tmp_path,
        before_start=lambda created: client.events.append(f"before_start {created.id}"),
    )

    assert container is client.container
    assert client.events == [
        "pull vibepod/claude:latest",  # as containers.run does for a missing image
        "create",
        "before_start prepared",
        "start",
    ]


def test_run_agent_removes_a_container_whose_before_start_fails(tmp_path: Path) -> None:
    client = _PreparingClient()
    manager = _prepared_manager(tmp_path, client)

    def fail(created: object) -> None:
        raise RuntimeError("no watcher")

    with pytest.raises(RuntimeError, match="no watcher"):
        _run_acp_agent(manager, tmp_path, before_start=fail)

    assert client.events == ["create", "remove force=True"]


def test_run_agent_removes_a_prepared_container_that_does_not_start(tmp_path: Path) -> None:
    """Else the watcher would wait for a container that never runs."""
    client = _PreparingClient(fail_start=True)
    manager = _prepared_manager(tmp_path, client)

    with pytest.raises(DockerClientError, match="port is already allocated"):
        _run_acp_agent(manager, tmp_path, before_start=lambda created: None)

    assert client.events == ["create", "start", "remove force=True"]


def test_a_container_that_cannot_be_removed_after_before_start_failed_is_named(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    client = _PreparingClient(fail_remove=True)
    manager = _prepared_manager(tmp_path, client)

    def fail(created: object) -> None:
        raise RuntimeError("no watcher")

    with pytest.raises(RuntimeError, match="no watcher"):
        _run_acp_agent(manager, tmp_path, before_start=fail)

    assert "start" not in client.events
    captured = capsys.readouterr()
    assert "vibepod-claude-prepared was not started" in captured.out + captured.err


@pytest.mark.parametrize("start", [True, False])
def test_run_agent_calls_before_start_before_the_low_level_start(
    tmp_path: Path,
    start: bool,
) -> None:
    """Podman's keep-id and ACP create the container through the low-level API."""
    client = _AcpLowLevelClient()
    manager = _prepared_manager(tmp_path, client)
    seen: list[object] = []

    def before_start(created: object) -> None:
        seen.append((created, client.api.started))

    _run_acp_agent(manager, tmp_path, userns_mode="keep-id", start=start, before_start=before_start)

    assert seen == [({"id": "created"}, None)]
    assert client.api.started == ("created" if start else None)


# ---------------------------------------------------------------------------
# SELinux bind relabeling
# ---------------------------------------------------------------------------


# Windows host paths carry no `/`, so bind_mode never relabels them (and no
# Windows host has SELinux to begin with).
posix_paths = pytest.mark.skipif(
    os.name == "nt",
    reason="SELinux relabeling only applies to POSIX host paths",
)


def _enforcing_selinux(monkeypatch, tmp_path: Path, *, relabel: bool = True) -> None:
    enforce = tmp_path / "enforce"
    enforce.write_text("1\n")
    monkeypatch.setattr(docker_mod, "_SELINUX_ENFORCE_PATH", str(enforce))
    # Set either way: unset, the global config.yaml of the host decides.
    monkeypatch.setenv("VP_SELINUX_RELABEL", "true" if relabel else "false")


def test_bind_mode_follows_enforce_file(monkeypatch, tmp_path: Path) -> None:
    enforce = tmp_path / "enforce"
    monkeypatch.setattr(docker_mod, "_SELINUX_ENFORCE_PATH", str(enforce))
    monkeypatch.setenv("VP_SELINUX_RELABEL", "true")

    # No SELinux on the host at all.
    assert bind_mode("/home/u/project") == "rw"

    enforce.write_text("0\n")
    assert bind_mode("/home/u/project") == "rw"

    enforce.write_text("1\n")
    assert bind_mode("/home/u/project") == "rw,z"
    assert bind_mode("/home/u/.config/vibepod/proxy", "ro") == "ro,z"


@posix_paths
def test_bind_mode_does_not_relabel_by_default_and_hints_once(
    monkeypatch,
    tmp_path: Path,
    capsys,
) -> None:
    _enforcing_selinux(monkeypatch, tmp_path, relabel=False)

    assert bind_mode("/home/u/project") == "rw"
    assert bind_mode("/home/u/.config/vibepod/proxy", "ro") == "ro"
    docker_mod.report_selinux_relabel()
    docker_mod.report_selinux_relabel()

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.count("SELinux is enforcing") == 1
    assert "VP_SELINUX_RELABEL=true" in captured.err
    assert "permanently" in captured.err


@posix_paths
def test_bind_mode_follows_selinux_relabel_config_and_env(monkeypatch, tmp_path: Path) -> None:
    config_root = tmp_path / "config"
    config_root.mkdir()
    monkeypatch.setenv("VP_CONFIG_DIR", str(config_root))
    monkeypatch.chdir(tmp_path)
    _enforcing_selinux(monkeypatch, tmp_path, relabel=False)
    monkeypatch.delenv("VP_SELINUX_RELABEL")  # config decides; isolated by VP_CONFIG_DIR

    (config_root / "config.yaml").write_text("selinux_relabel: true\n")
    assert bind_mode("/home/u/project") == "rw,z"
    # The env var overrides the config key in both directions.
    monkeypatch.setenv("VP_SELINUX_RELABEL", "false")
    assert bind_mode("/home/u/project") == "rw"

    (config_root / "config.yaml").write_text("selinux_relabel: false\n")
    assert bind_mode("/home/u/project") == "rw"
    monkeypatch.setenv("VP_SELINUX_RELABEL", "true")
    assert bind_mode("/home/u/project") == "rw,z"


@pytest.mark.parametrize("relabel", ["true", "false"])
def test_selinux_relabel_is_inert_without_enforcing_selinux(
    monkeypatch,
    tmp_path: Path,
    capsys,
    relabel: str,
) -> None:
    enforce = tmp_path / "enforce"
    enforce.write_text("0\n")
    monkeypatch.setattr(docker_mod, "_SELINUX_ENFORCE_PATH", str(enforce))
    monkeypatch.setenv("VP_SELINUX_RELABEL", relabel)

    assert bind_mode("/home/u/project") == "rw"
    docker_mod.report_selinux_relabel()

    captured = capsys.readouterr()
    assert captured.out + captured.err == ""


@posix_paths
def test_report_selinux_relabel_lists_each_relabeled_path_once(
    monkeypatch,
    tmp_path: Path,
    capsys,
) -> None:
    _enforcing_selinux(monkeypatch, tmp_path)

    bind_mode("/home/u/project")
    bind_mode("/home/u/project")
    bind_mode("/etc/ssl/certs")
    docker_mod.report_selinux_relabel()
    bind_mode("/home/u/project")
    bind_mode("/home/u/.config/vibepod/proxy", "ro")
    docker_mod.report_selinux_relabel()

    err = capsys.readouterr().err
    assert err.count("/home/u/project") == 1
    assert err.count("/home/u/.config/vibepod/proxy") == 1
    assert "/etc/ssl/certs" not in err
    assert "SELinux is enforcing" not in err


def test_bind_mode_keeps_explicit_relabel_and_named_volumes(monkeypatch, tmp_path: Path) -> None:
    _enforcing_selinux(monkeypatch, tmp_path)

    assert bind_mode("/home/u/data", "rw,Z") == "rw,Z"
    assert bind_mode("/home/u/data", "ro,z") == "ro,z"
    assert bind_mode("/home/u/data", "z") == "z"
    assert bind_mode("cache") == "rw"


@posix_paths
def test_bind_mode_never_relabels_home_or_system_dirs(monkeypatch, tmp_path: Path) -> None:
    home = tmp_path / "home" / "u"
    home.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    _enforcing_selinux(monkeypatch, tmp_path)

    for path in (home, home.parent, tmp_path, "/", "/home", "/tmp", "/usr", "/etc", "/var"):
        assert bind_mode(path) == "rw", path
    assert bind_mode(home / "project") == "rw,z"


@posix_paths
def test_bind_mode_never_relabels_inside_system_trees(monkeypatch, tmp_path: Path) -> None:
    _enforcing_selinux(monkeypatch, tmp_path)

    for path in ("/etc/ssl/certs", "/usr/local/share/vibepod", "/etc/../usr/lib/x"):
        assert bind_mode(path) == "rw", path
    # User projects under other top-level dirs are still relabeled.
    for path in ("/opt/project", "/srv/project", "/var/www/project", "/etc-backup/x"):
        assert bind_mode(path) == "rw,z", path


@posix_paths
def test_bind_mode_never_relabels_on_a_read_only_filesystem(monkeypatch, tmp_path: Path) -> None:
    """A read-only share (Lima's host home, say) cannot take a label: `z` would fail the start."""
    _enforcing_selinux(monkeypatch, tmp_path)
    share = tmp_path / "share"
    share.mkdir()
    real_statvfs = os.statvfs

    def statvfs(path):
        result = real_statvfs(path)
        if Path(path) == share:
            return type("_Stat", (), {"f_flag": result.f_flag | os.ST_RDONLY})()
        return result

    monkeypatch.setattr(docker_mod.os, "statvfs", statvfs)

    assert bind_mode(share, "ro") == "ro"
    assert bind_mode(tmp_path) == "rw,z"
    assert str(share) not in docker_mod._selinux_notices.relabeled


@posix_paths
def test_run_agent_relabels_binds_on_selinux_host(tmp_path: Path, monkeypatch) -> None:
    _enforcing_selinux(monkeypatch, tmp_path)
    client = _AcpLowLevelClient()
    manager = object.__new__(DockerManager)
    manager.client = client  # type: ignore[assignment]

    (tmp_path / "workspace").mkdir()
    (tmp_path / "agents" / "claude").mkdir(parents=True)

    _run_acp_agent(
        manager,
        tmp_path,
        workspace_mount_path=str(tmp_path / "workspace"),
        extra_volumes=[
            ("/tmp/.X11-unix", "/tmp/.X11-unix", "rw"),
            ("/usr/local/bin/herdr", "/usr/local/bin/herdr", "ro"),
            ("/home/u/.ssh", "/x", "ro"),
        ],
        start=False,
    )

    binds = client.api.host_config_kwargs["binds"]
    assert f"{tmp_path / 'workspace'}:/workspace:rw,z" in binds
    assert f"{tmp_path / 'workspace'}:{tmp_path / 'workspace'}:rw,z" in binds
    assert f"{tmp_path / 'agents' / 'claude'}:/claude:rw,z" in binds
    # Host-owned and user volumes keep the mode they were given.
    assert "/tmp/.X11-unix:/tmp/.X11-unix:rw" in binds
    assert "/usr/local/bin/herdr:/usr/local/bin/herdr:ro" in binds
    assert "/home/u/.ssh:/x:ro" in binds


@posix_paths
def test_run_agent_does_not_relabel_by_default_on_selinux_host(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    _enforcing_selinux(monkeypatch, tmp_path, relabel=False)
    client = _AcpLowLevelClient()
    manager = object.__new__(DockerManager)
    manager.client = client  # type: ignore[assignment]

    (tmp_path / "workspace").mkdir()
    (tmp_path / "agents" / "claude").mkdir(parents=True)

    _run_acp_agent(manager, tmp_path, start=False)

    binds = client.api.host_config_kwargs["binds"]
    assert f"{tmp_path / 'workspace'}:/workspace:rw" in binds
    assert f"{tmp_path / 'agents' / 'claude'}:/claude:rw" in binds
    assert not any(bind.endswith(",z") for bind in binds)
    err = capsys.readouterr().err
    assert "SELinux is enforcing" in err
    assert "selinux_relabel: true" in err


@posix_paths
def test_run_agent_warns_instead_of_relabeling_home_workspace(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    home = tmp_path / "home"
    (home / "agents" / "claude").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    _enforcing_selinux(monkeypatch, tmp_path)
    client = _AcpLowLevelClient()
    manager = object.__new__(DockerManager)
    manager.client = client  # type: ignore[assignment]

    _run_acp_agent(
        manager,
        tmp_path,
        workspace=home,
        config_dir=home / "agents" / "claude",
        start=False,
    )

    binds = client.api.host_config_kwargs["binds"]
    assert f"{home}:/workspace:rw" in binds
    assert f"{home / 'agents' / 'claude'}:/claude:rw,z" in binds
    captured = capsys.readouterr()
    assert "SELinux" in captured.out + captured.err


@posix_paths
def test_ensure_proxy_relabels_ca_dir_on_selinux_host(tmp_path: Path, monkeypatch) -> None:
    """Without `z` the CA store is unwritable: mitmdump exits 1 on startup."""

    class _FakeContainers:
        def __init__(self) -> None:
            self.run_kwargs: dict | None = None

        def run(self, **kwargs):
            self.run_kwargs = kwargs
            return {"id": "proxy"}

    class _FakeClient:
        def __init__(self) -> None:
            self.containers = _FakeContainers()

    _enforcing_selinux(monkeypatch, tmp_path)
    manager = object.__new__(DockerManager)
    manager.client = _FakeClient()  # type: ignore[assignment]
    monkeypatch.setattr(DockerManager, "find_proxy", lambda self: None)

    db_path = tmp_path / "proxy" / "proxy.db"
    ca_dir = tmp_path / "proxy" / "mitmproxy"
    manager.ensure_proxy(
        image="vibepod/proxy:latest",
        db_path=db_path,
        ca_dir=ca_dir,
        network="vibepod-network",
    )

    volumes = manager.client.containers.run_kwargs["volumes"]  # type: ignore[union-attr]
    assert volumes[str(db_path.parent)]["mode"] == "rw,z"
    assert volumes[str(ca_dir)]["mode"] == "rw,z"


class _FakeStreamSocket:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)
        self.shutdown_calls: list[int] = []
        self.sent: list[bytes] = []

    def recv(self, _size: int) -> bytes:
        if self._chunks:
            return self._chunks.pop(0)
        return b""

    def shutdown(self, how: int) -> None:
        self.shutdown_calls.append(how)

    def sendall(self, data: bytes) -> None:
        self.sent.append(data)


class _FakeSocketWrapper:
    def __init__(self, sock: _FakeStreamSocket) -> None:
        self._sock = sock

    def close(self) -> None:
        pass


class _AttachClient:
    def __init__(self, chunks: list[bytes], wait_result: dict | None = None) -> None:
        self.wrapper = _FakeSocketWrapper(_FakeStreamSocket(chunks))
        self.wait_result = wait_result
        self.wait_conditions: list[str | None] = []

    @property
    def api(self):
        return self

    def attach_socket(self, _id: str, params: dict) -> _FakeSocketWrapper:
        assert params == {"stdin": 1, "stdout": 1, "stderr": 1, "stream": 1}
        return self.wrapper

    def wait(self, _id: str, timeout: float | None = None, condition: str | None = None) -> dict:
        self.wait_conditions.append(condition)
        if self.wait_result is None:
            raise RuntimeError("wait not scripted for this fake")
        return dict(self.wait_result)


class _AttachContainer:
    id = "abc123"
    attrs = {"State": {"ExitCode": 0}}

    def reload(self) -> None:
        pass

    def stop(self, timeout: int = 0) -> None:
        pass


def _run_attach_stdio(
    monkeypatch,
    chunks: list[bytes],
    *,
    client: _AttachClient | None = None,
    container: Any = None,
    auto_remove: bool = False,
    on_attached: Any = None,
    initial_stdin: bytes = b"",
    select_script: list[Any] | None = None,
) -> tuple[bytes, bytes, int]:
    import types

    from vibepod.core import docker as docker_mod

    out = io.BytesIO()
    err = io.BytesIO()
    fake_stdout = types.SimpleNamespace(buffer=out)
    fake_stderr = types.SimpleNamespace(buffer=err)
    fake_stdin = types.SimpleNamespace(closed=False)

    def _no_fileno() -> int:
        raise ValueError("no fd in test")

    fake_stdin.fileno = _no_fileno

    if client is None:
        client = _AttachClient(chunks)
    manager = object.__new__(DockerManager)
    manager.client = client  # type: ignore[assignment]

    select_calls: list[list[Any]] = []

    def _fake_select(readers, writ, exc, timeout=None):
        select_calls.append(list(readers))
        if select_script:
            return select_script.pop(0)(readers)
        # Always report the stream socket ready; recv() returns b"" once the
        # scripted chunks are drained, which ends the attach loop.
        return ([readers[0]], [], [])

    monkeypatch.setattr(docker_mod.select, "select", _fake_select)
    monkeypatch.setattr(docker_mod.sys, "stdout", fake_stdout)
    monkeypatch.setattr(docker_mod.sys, "stderr", fake_stderr)
    monkeypatch.setattr(docker_mod.sys, "stdin", fake_stdin)

    exit_code = manager.attach_stdio(
        container if container is not None else _AttachContainer(),
        auto_remove=auto_remove,
        on_attached=on_attached,
        initial_stdin=initial_stdin,
    )
    return out.getvalue(), err.getvalue(), exit_code


class _NpipeStreamSocket:
    """docker-py's NpipeSocket over Windows named pipes: no fileno()."""

    def __init__(self, chunks: list[bytes], gate: Any = None) -> None:
        self._chunks = list(chunks)
        self._gate = gate
        self.sent: list[bytes] = []
        self.timeouts: list[float | None] = []

    def settimeout(self, value: float | None) -> None:
        self.timeouts.append(value)

    def recv_into(self, buf: bytearray) -> int:
        if self._gate is not None:
            self._gate()
        if not self._chunks:
            return 0
        chunk = self._chunks.pop(0)
        buf[: len(chunk)] = chunk
        return len(chunk)

    def sendall(self, data: bytes) -> None:
        self.sent.append(data)

    def shutdown(self, how: int) -> None:
        raise AssertionError("NpipeSocket.shutdown closes the whole pipe")


def _run_attach_stdio_npipe(
    monkeypatch,
    sock: Any,
    stdin_fd: int | None,
    container: Any,
    wait_result: dict | None = None,
    out: io.BytesIO | None = None,
) -> tuple[bytes, bytes, int]:
    import types

    from vibepod.core import docker as docker_mod

    def _no_select(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("select() rejects named pipes on Windows")

    out = out if out is not None else io.BytesIO()
    err = io.BytesIO()
    fake_stdin = types.SimpleNamespace(closed=False)
    if stdin_fd is None:

        def _no_fileno() -> int:
            raise ValueError("no fd in test")

        fake_stdin.fileno = _no_fileno
    else:
        fake_stdin.fileno = lambda: stdin_fd

    client = _AttachClient([], wait_result=wait_result)
    client.wrapper = _FakeSocketWrapper(sock)  # type: ignore[arg-type]
    manager = object.__new__(DockerManager)
    manager.client = client  # type: ignore[assignment]
    # docker-py defines NpipeSocket only on Windows; stand in the fake for it.
    monkeypatch.setattr(docker_mod, "_NpipeSocket", _NpipeStreamSocket)
    monkeypatch.setattr(docker_mod.select, "select", _no_select)
    monkeypatch.setattr(docker_mod.sys, "stdout", types.SimpleNamespace(buffer=out))
    monkeypatch.setattr(docker_mod.sys, "stderr", types.SimpleNamespace(buffer=err))
    monkeypatch.setattr(docker_mod.sys, "stdin", fake_stdin)
    exit_code = manager.attach_stdio(container)
    return out.getvalue(), err.getvalue(), exit_code


def test_attach_stdio_over_named_pipe_forwards_both_directions(monkeypatch) -> None:
    """#230 for --acp: Windows named pipes cannot be select()ed."""
    import threading

    frame = b"\x01\x00\x00\x00\x00\x00\x00\x03ok\n"
    stopped = threading.Event()
    sent_seen = threading.Event()

    class _Container(_AttachContainer):
        def stop(self, timeout: int = 0) -> None:
            stopped.set()

    def _gate() -> None:
        # Hold the output stream open until stdin was forwarded and hit EOF
        # (which stops the container, ending the stream).
        if not sock._chunks:
            stopped.wait(5)
        elif len(sock._chunks) == 1:
            sent_seen.wait(5)

    sock = _NpipeStreamSocket([frame], gate=_gate)
    orig_sendall = sock.sendall

    def _sendall(data: bytes) -> None:
        orig_sendall(data)
        sent_seen.set()

    sock.sendall = _sendall  # type: ignore[method-assign]

    read_fd, write_fd = os.pipe()
    os.write(write_fd, b'{"method":"initialize"}\n')
    os.close(write_fd)
    try:
        # The stop's SIGTERM is our stand-in for stdin EOF, not a failure.
        out, _, exit_code = _run_attach_stdio_npipe(
            monkeypatch,
            sock,
            read_fd,
            _Container(),
            wait_result={"StatusCode": 143},
        )
    finally:
        os.close(read_fd)

    assert out == b"ok\n"
    assert sock.sent == [b'{"method":"initialize"}\n']
    # A named pipe cannot be half-closed: stdin EOF stops the container instead.
    assert stopped.is_set()
    assert exit_code == 0
    assert sock.timeouts == [None]


def test_attach_stdio_on_windows_tcp_forwards_stdin_without_select(monkeypatch) -> None:
    """Windows select() rejects the stdin pipe even when the socket is real."""
    import threading

    monkeypatch.setattr(docker_mod, "_can_select_stdin", lambda: False)
    frame = b"\x01\x00\x00\x00\x00\x00\x00\x03ok\n"
    ours, theirs = socket.socketpair()
    received: list[bytes] = []
    stopped: list[int] = []

    class _Container(_AttachContainer):
        def stop(self, timeout: int = 0) -> None:
            stopped.append(timeout)

    def _daemon() -> None:
        got = b""
        while chunk := theirs.recv(1024):
            got += chunk
        # stdin EOF arrived as a half-close; the output still gets through.
        received.append(got)
        theirs.sendall(frame)
        theirs.close()

    daemon = threading.Thread(target=_daemon, daemon=True)
    daemon.start()
    read_fd, write_fd = os.pipe()
    os.write(write_fd, b'{"method":"initialize"}\n')
    os.close(write_fd)
    try:
        out, _, _ = _run_attach_stdio_npipe(monkeypatch, ours, read_fd, _Container())
    finally:
        os.close(read_fd)
        daemon.join(timeout=5)
        ours.close()

    assert out == b"ok\n"
    assert received == [b'{"method":"initialize"}\n']
    assert stopped == []  # a real socket half-closes; no container stop


def test_attach_stdio_over_named_pipe_ends_when_the_eof_stop_fails(monkeypatch) -> None:
    """A failed stop must not leave the session waiting on a stream that stays open."""
    import threading

    from vibepod.utils import console as console_mod

    warnings: list[str] = []
    monkeypatch.setattr(console_mod, "warning", warnings.append)
    release = threading.Event()

    class _Container(_AttachContainer):
        name = "vibepod-claude-acp"

        def stop(self, timeout: int = 0) -> None:
            raise RuntimeError("daemon unreachable")

    # The stream never ends on its own: the adapter got no EOF.
    sock = _NpipeStreamSocket([], gate=lambda: release.wait(5))
    read_fd, write_fd = os.pipe()
    os.close(write_fd)  # the ACP client went away at once
    try:
        _, _, exit_code = _run_attach_stdio_npipe(monkeypatch, sock, read_fd, _Container())
    finally:
        release.set()
        os.close(read_fd)

    assert exit_code == 1
    assert len(warnings) == 1
    assert "daemon unreachable" in warnings[0]
    assert "vp stop vibepod-claude-acp" in warnings[0]


@pytest.mark.parametrize(
    ("running", "stop_error", "stopped", "failed"),
    [
        (True, None, True, False),
        # Exited but not removed yet: docker would answer the stop with 304
        # ("success") although our stop ended nothing, so it is not called.
        (False, None, False, False),
        # Already exited and auto-removed: nothing was stopped, and no failure.
        (True, docker_mod.NotFound("No such container"), False, False),
        (True, RuntimeError("daemon unreachable"), False, True),
    ],
)
def test_forward_stdin_records_the_eof_stop_outcome(
    monkeypatch,
    running: bool,
    stop_error: Exception | None,
    stopped: bool,
    failed: bool,
) -> None:
    # docker-py defines NpipeSocket only on Windows; stand in the fake for it.
    monkeypatch.setattr(docker_mod, "_NpipeSocket", _NpipeStreamSocket)
    stop_calls: list[int] = []

    class _Container(_AttachContainer):
        attrs = {"State": {"Running": running, "ExitCode": 0}}

        def stop(self, timeout: int = 0) -> None:
            stop_calls.append(timeout)
            if stop_error is not None:
                raise stop_error

    eof = docker_mod._EofStop()
    read_fd, write_fd = os.pipe()
    os.close(write_fd)  # stdin EOF at once
    try:
        docker_mod._forward_stdin(read_fd, _NpipeStreamSocket([]), _Container(), eof)
    finally:
        os.close(read_fd)

    assert eof.attempted.is_set()
    assert eof.done.is_set()
    assert eof.stopped is stopped
    assert eof.failure is (stop_error if failed else None)
    assert len(stop_calls) == (1 if running else 0)


def test_attach_stdio_over_named_pipe_keeps_the_kill_status_of_an_exited_container(
    monkeypatch,
) -> None:
    """Regression: the adapter was OOM-killed (137) but not removed yet when the
    client closed stdin. A stop would "succeed" (HTTP 304) without having ended
    anything, so 137 must not become 0."""

    class _Container(_AttachContainer):
        attrs = {"State": {"Running": False, "ExitCode": 137, "OOMKilled": True}}

        def stop(self, timeout: int = 0) -> None:
            pass  # docker answers 304 for an exited container: no error

    sock = _NpipeStreamSocket([])
    read_fd, write_fd = os.pipe()
    os.close(write_fd)
    try:
        _, _, exit_code = _run_attach_stdio_npipe(
            monkeypatch,
            sock,
            read_fd,
            _Container(),
            wait_result={"StatusCode": 137},
        )
    finally:
        os.close(read_fd)

    assert exit_code == 137


def test_attach_stdio_over_named_pipe_waits_for_a_slow_successful_stop(monkeypatch) -> None:
    """docker stop returns only after the container exited, so the stream can end
    first; the exit status may only be judged once the stop call is done."""
    import threading
    import time

    stop_started = threading.Event()
    stream_ended = threading.Event()

    class _Container(_AttachContainer):
        def stop(self, timeout: int = 0) -> None:
            stop_started.set()
            stream_ended.wait(5)
            time.sleep(0.3)  # the API call returns well after the exit

    def _gate() -> None:
        stop_started.wait(5)  # the container exits because of our stop
        stream_ended.set()  # this read returns EOF

    sock = _NpipeStreamSocket([], gate=_gate)
    read_fd, write_fd = os.pipe()
    os.close(write_fd)
    try:
        _, _, exit_code = _run_attach_stdio_npipe(
            monkeypatch,
            sock,
            read_fd,
            _Container(),
            wait_result={"StatusCode": 143},
        )
    finally:
        os.close(read_fd)

    assert exit_code == 0


def test_attach_stdio_over_named_pipe_keeps_the_adapters_kill_status_when_it_was_gone(
    monkeypatch,
) -> None:
    """Regression: the adapter was OOM-killed (137) and auto-removed before the
    client closed stdin. Our stop found nothing, so 137 must not become 0."""
    import threading

    stop_tried = threading.Event()

    class _Container(_AttachContainer):
        def stop(self, timeout: int = 0) -> None:
            stop_tried.set()
            raise docker_mod.NotFound("No such container")

    sock = _NpipeStreamSocket([], gate=lambda: stop_tried.wait(5))
    read_fd, write_fd = os.pipe()
    os.close(write_fd)
    try:
        _, _, exit_code = _run_attach_stdio_npipe(
            monkeypatch,
            sock,
            read_fd,
            _Container(),
            wait_result={"StatusCode": 137},
        )
    finally:
        os.close(read_fd)

    assert exit_code == 137


def test_attach_stdio_over_named_pipe_prefers_a_queued_eof_to_a_failed_stop(
    monkeypatch,
) -> None:
    """The stop failed, but the container ended anyway and its EOF is already
    queued: no warning, and the container's own exit status is reported, even a
    SIGTERM one, since the stop that would explain it never succeeded."""
    import threading
    import time

    from vibepod.utils import console as console_mod

    warnings: list[str] = []
    monkeypatch.setattr(console_mod, "warning", warnings.append)
    stop_tried = threading.Event()
    stop_failed = threading.Event()

    class _Container(_AttachContainer):
        def stop(self, timeout: int = 0) -> None:
            stop_tried.set()
            try:
                raise RuntimeError("stop timed out")
            finally:
                stop_failed.set()

    class _SlowStdout(io.BytesIO):
        def write(self, data: Any) -> int:
            # Hold the main loop on the first chunk until the failure is
            # recorded; meanwhile the reader queues the EOF behind it.
            stop_failed.wait(5)
            time.sleep(0.05)  # let _forward_stdin record the failure
            return super().write(data)

    frame = b"\x01\x00\x00\x00\x00\x00\x00\x03ok\n"
    sock = _NpipeStreamSocket([frame], gate=lambda: stop_tried.wait(5))
    out = _SlowStdout()
    read_fd, write_fd = os.pipe()
    os.close(write_fd)  # the ACP client went away at once
    try:
        _, _, exit_code = _run_attach_stdio_npipe(
            monkeypatch,
            sock,
            read_fd,
            _Container(),
            wait_result={"StatusCode": 143},
            out=out,
        )
    finally:
        os.close(read_fd)

    assert out.getvalue() == b"ok\n"
    # The SIGTERM status is not ours (the stop failed): reported as it is.
    assert exit_code == 143
    assert warnings == []


def test_attach_stdio_over_named_pipe_keeps_a_real_failure_exit_code(monkeypatch) -> None:
    """Without a stdin-EOF stop, a 143 is the adapter's own and is reported."""
    frame = b"\x01\x00\x00\x00\x00\x00\x00\x02{}"
    sock = _NpipeStreamSocket([frame])
    _, _, exit_code = _run_attach_stdio_npipe(
        monkeypatch,
        sock,
        None,
        _AttachContainer(),
        wait_result={"StatusCode": 143},
    )
    assert exit_code == 143


def test_attach_stdio_over_named_pipe_names_the_silence(monkeypatch) -> None:
    import time as time_mod

    from vibepod.core import docker as docker_mod
    from vibepod.utils import console as console_mod

    warnings: list[str] = []
    monkeypatch.setattr(console_mod, "warning", warnings.append)
    monkeypatch.setattr(docker_mod, "_ACP_FIRST_OUTPUT_WARN_SECONDS", 0.05)
    frame = b"\x01\x00\x00\x00\x00\x00\x00\x02{}"
    first = [True]

    def _gate() -> None:
        if first[0]:
            first[0] = False
            time_mod.sleep(0.3)

    sock = _NpipeStreamSocket([frame], gate=_gate)
    out, _, _ = _run_attach_stdio_npipe(monkeypatch, sock, None, _AttachContainer())

    assert out == b"{}"
    assert len(warnings) == 1
    assert "no output from the adapter" in warnings[0]


def test_attach_stdio_replays_initial_stdin_only_after_the_container_starts(
    monkeypatch,
) -> None:
    client = _AttachClient([])
    sock = client.wrapper._sock
    sent_at_start: list[list[bytes]] = []

    def _start() -> None:
        sent_at_start.append(list(sock.sent))

    _run_attach_stdio(
        monkeypatch,
        [],
        client=client,
        on_attached=_start,
        initial_stdin=b'{"method":"initialize"}\n',
    )

    assert sent_at_start == [[]]
    assert sock.sent == [b'{"method":"initialize"}\n']


def test_attach_stdio_names_the_silence_once_when_the_adapter_says_nothing(
    monkeypatch,
) -> None:
    from vibepod.utils import console as console_mod

    warnings: list[str] = []
    monkeypatch.setattr(console_mod, "warning", warnings.append)
    frame = b"\x01\x00\x00\x00\x00\x00\x00\x02{}"
    client = _AttachClient([frame])
    # Two select timeouts, then the socket delivers a frame, then EOF.
    script = [lambda r: ([], [], []), lambda r: ([], [], []), lambda r: ([r[0]], [], [])]

    out, _, _ = _run_attach_stdio(monkeypatch, [frame], client=client, select_script=script)

    assert out == b"{}"
    assert len(warnings) == 1
    assert "no output from the adapter" in warnings[0]
    assert "docker logs abc123" in warnings[0]


def test_attach_stdio_sends_nothing_without_initial_stdin(monkeypatch) -> None:
    client = _AttachClient([])
    _run_attach_stdio(monkeypatch, [], client=client)
    assert client.wrapper._sock.sent == []


def test_attach_stdio_demuxes_split_frames(monkeypatch) -> None:
    header_out = b"\x01\x00\x00\x00" + len(b'{"jsonrpc": "2.0"}\n').to_bytes(4, "big")
    header_err = b"\x02\x00\x00\x00" + len(b"boom\n").to_bytes(4, "big")
    # The stdout frame is split across recv() boundaries.
    chunks = [
        header_out[:5],
        header_out[5:] + b'{"jsonr',
        b'pc": "2.0"}\n' + header_err + b"boom\n",
    ]

    out, err, exit_code = _run_attach_stdio(monkeypatch, chunks)

    assert out == b'{"jsonrpc": "2.0"}\n'
    assert err == b"boom\n"
    assert exit_code == 0


def test_attach_stdio_preserves_null_bytes_and_routes_stderr(monkeypatch) -> None:
    payload = b"a\x00b"
    chunks = [
        b"\x01\x00\x00\x00" + len(payload).to_bytes(4, "big") + payload,
        b"\x02\x00\x00\x00\x00\x00\x00\x00",
    ]

    out, err, _ = _run_attach_stdio(monkeypatch, chunks)

    assert out == payload
    assert err == b""


def test_attach_stdio_takes_the_exit_code_from_a_wait_opened_before_start(monkeypatch) -> None:
    """With AutoRemove the container is gone once the stream closes, so an
    inspect afterwards cannot see the exit code; the wait opened up front can."""

    class _GoneContainer(_AttachContainer):
        def reload(self) -> None:
            raise NotFound("auto-removed")

    client = _AttachClient([], wait_result={"StatusCode": 3})

    _, _, exit_code = _run_attach_stdio(
        monkeypatch,
        [],
        client=client,
        container=_GoneContainer(),
        auto_remove=True,
    )

    assert exit_code == 3
    assert client.wait_conditions == ["removed"]


def test_attach_stdio_waits_for_the_next_exit_without_auto_remove(monkeypatch) -> None:
    client = _AttachClient([], wait_result={"StatusCode": 0})

    _run_attach_stdio(monkeypatch, [], client=client)

    assert client.wait_conditions == ["next-exit"]


def test_attach_stdio_falls_back_to_inspect_without_a_wait_answer(monkeypatch) -> None:
    class _ExitedContainer(_AttachContainer):
        attrs = {"State": {"ExitCode": 5}}

    _, _, exit_code = _run_attach_stdio(monkeypatch, [], container=_ExitedContainer())

    assert exit_code == 5


def test_build_image_streams_output_through_the_console(capsys) -> None:
    """ACP mode reroutes the console to stderr; build logs have to follow it."""
    from vibepod.utils.console import route_to_stderr

    class _BuildApi:
        def build(self, **_kwargs):
            return iter([{"stream": "Step 1/2 : FROM base\n"}, {"stream": " ---> abc\n"}])

    class _BuildClient:
        api = _BuildApi()

    manager = object.__new__(DockerManager)
    manager.client = _BuildClient()  # type: ignore[assignment]
    route_to_stderr()

    manager.build_image(io.BytesIO(b""), "vibepod/overlay:test", {})

    out, err = capsys.readouterr()
    assert out == ""
    assert "Step 1/2 : FROM base" in err
    assert "---> abc" in err


@pytest.fixture()
def socket_dir() -> Iterator[Path]:
    """Short-path directory for binding AF_UNIX sockets.

    sun_path is limited to ~104 chars on macOS and pytest's tmp_path on CI
    runners can exceed it, so keep bound sockets out of tmp_path.
    """
    with tempfile.TemporaryDirectory(prefix="vp-sock-") as tmp:
        yield Path(tmp)


def _bind_unix_socket(path: Path) -> socket.socket:
    sock = socket.socket(socket.AF_UNIX)
    sock.bind(str(path))
    return sock


def test_parse_image_name() -> None:
    assert parse_image_name("vibepod/datasette:latest") == ("vibepod/datasette", "latest")
    assert parse_image_name("vibepod/datasette@sha256:abcd") == (
        "vibepod/datasette",
        "sha256:abcd",
    )
    assert parse_image_name("localhost:5000/vibepod/datasette:latest") == (
        "localhost:5000/vibepod/datasette",
        "latest",
    )
    assert parse_image_name("localhost:5000/vibepod/datasette") == (
        "localhost:5000/vibepod/datasette",
        None,
    )
    assert parse_image_name("ubuntu") == ("ubuntu", None)


@patch("vibepod.core.docker.docker")
def test_pull_image_success(mock_docker) -> None:
    # Set up mocks for DockerManager initialization
    mock_client = MagicMock()
    mock_docker.from_env.return_value = mock_client

    # Define mock response from api.pull stream
    mock_client.api.pull.return_value = [
        {"status": "Pulling from library/ubuntu", "id": "latest"},
        {"status": "Pulling fs layer", "id": "layer1"},
        {"status": "Downloading", "id": "layer1", "progressDetail": {"current": 50, "total": 100}},
        {"status": "Download complete", "id": "layer1"},
        {"status": "Extracting", "id": "layer1", "progressDetail": {"current": 100, "total": 100}},
        {"status": "Pull complete", "id": "layer1"},
        {"status": "Already exists", "id": "layer2"},
    ]

    manager = DockerManager()
    manager.pull_image("vibepod/datasette:latest")

    mock_client.api.pull.assert_called_once_with(
        "vibepod/datasette",
        tag="latest",
        stream=True,
        decode=True,
    )


@patch("vibepod.core.docker.docker")
def test_pull_image_api_error(mock_docker) -> None:
    mock_client = MagicMock()
    mock_docker.from_env.return_value = mock_client

    # api.pull raises APIError
    mock_client.api.pull.side_effect = APIError("Failed")

    manager = DockerManager()
    with pytest.raises(DockerClientError) as exc_info:
        manager.pull_image("vibepod/datasette:latest")
    assert "Failed to pull image" in str(exc_info.value)


@patch("vibepod.core.docker.docker")
def test_pull_image_chunk_error(mock_docker) -> None:
    mock_client = MagicMock()
    mock_docker.from_env.return_value = mock_client

    # api.pull yields an error chunk
    mock_client.api.pull.return_value = [
        {"status": "Pulling fs layer", "id": "layer1"},
        {"error": "Registry returned 404"},
    ]

    manager = DockerManager()
    with pytest.raises(DockerClientError) as exc_info:
        manager.pull_image("vibepod/datasette:latest")
    assert "Registry returned 404" in str(exc_info.value)


def _fake_image(image_id: str, tags: list[str], digests: list[str]):
    """Build a stand-in for a docker-py Image with the attributes the sweep reads."""
    image = MagicMock()
    image.id = image_id
    image.tags = tags
    image.attrs = {"RepoDigests": digests}
    return image


@patch("vibepod.core.docker.docker")
def test_clean_untagged_images_removes_untagged_namespace_images(mock_docker) -> None:
    mock_client = MagicMock()
    mock_docker.from_env.return_value = mock_client

    mock_client.images.list.return_value = [
        _fake_image("sha256:current", ["vibepod/claude:latest"], ["vibepod/claude@sha256:aaa"]),
        _fake_image("sha256:old", [], ["vibepod/claude@sha256:bbb"]),
        _fake_image("sha256:older", [], ["vibepod/codex@sha256:ccc"]),
    ]

    manager = DockerManager()
    removed = manager.clean_untagged_images()

    assert removed == 2
    assert [call.args[0] for call in mock_client.images.remove.call_args_list] == [
        "sha256:old",
        "sha256:older",
    ]


@patch("vibepod.core.docker.docker")
def test_clean_untagged_images_keeps_foreign_and_unattributable_images(mock_docker) -> None:
    """Only images provably in the namespace are touched; anonymous layers stay."""
    mock_client = MagicMock()
    mock_docker.from_env.return_value = mock_client

    mock_client.images.list.return_value = [
        _fake_image("sha256:other", [], ["python@sha256:aaa"]),
        _fake_image("sha256:anonymous", [], []),
        _fake_image("sha256:library", [], ["docker.io/library/python@sha256:bbb"]),
    ]

    manager = DockerManager()
    removed = manager.clean_untagged_images()

    assert removed == 0
    mock_client.images.remove.assert_not_called()


@patch("vibepod.core.docker.docker")
def test_clean_untagged_images_matches_registry_qualified_references(mock_docker) -> None:
    mock_client = MagicMock()
    mock_docker.from_env.return_value = mock_client

    mock_client.images.list.return_value = [
        _fake_image("sha256:old", [], ["ghcr.io/vibepod/claude@sha256:aaa"]),
    ]

    manager = DockerManager()

    assert manager.clean_untagged_images() == 1
    mock_client.images.remove.assert_called_once_with("sha256:old")


@patch("vibepod.core.docker.docker")
def test_clean_untagged_images_keeps_foreign_nested_references(mock_docker) -> None:
    """A third-party repository that merely contains a `vibepod` path segment is not ours."""
    mock_client = MagicMock()
    mock_docker.from_env.return_value = mock_client

    mock_client.images.list.return_value = [
        _fake_image("sha256:foreign", [], ["ghcr.io/acme/vibepod/tool@sha256:aaa"]),
    ]

    manager = DockerManager()

    assert manager.clean_untagged_images() == 0
    mock_client.images.remove.assert_not_called()


@patch("vibepod.core.docker.docker")
def test_clean_untagged_images_skips_images_still_in_use(mock_docker) -> None:
    """A container holding one image must not stop the rest of the sweep."""
    mock_client = MagicMock()
    mock_docker.from_env.return_value = mock_client

    mock_client.images.list.return_value = [
        _fake_image("sha256:in-use", [], ["vibepod/claude@sha256:aaa"]),
        _fake_image("sha256:free", [], ["vibepod/claude@sha256:bbb"]),
    ]
    mock_client.images.remove.side_effect = [
        APIError("conflict: image is being used by stopped container"),
        None,
    ]

    manager = DockerManager()
    removed = manager.clean_untagged_images()

    assert removed == 1
    assert [call.args[0] for call in mock_client.images.remove.call_args_list] == [
        "sha256:in-use",
        "sha256:free",
    ]


@patch("vibepod.core.docker.docker")
def test_clean_untagged_images_survives_list_failure(mock_docker) -> None:
    mock_client = MagicMock()
    mock_docker.from_env.return_value = mock_client

    mock_client.images.list.side_effect = DockerException("connection refused")

    manager = DockerManager()

    assert manager.clean_untagged_images() == 0


@patch("vibepod.core.docker.docker")
def test_pull_image_cleans_untagged_images(mock_docker) -> None:
    mock_client = MagicMock()
    mock_docker.from_env.return_value = mock_client

    mock_client.api.pull.return_value = [{"status": "Downloaded newer image"}]
    mock_client.images.list.return_value = [
        _fake_image("sha256:old", [], ["vibepod/claude@sha256:aaa"]),
    ]

    manager = DockerManager()
    manager.pull_image("vibepod/claude:latest", auto_clean=True)

    mock_client.images.remove.assert_called_once_with("sha256:old")


@patch("vibepod.core.docker.docker")
def test_pull_image_keeps_untagged_images_by_default(mock_docker) -> None:
    mock_client = MagicMock()
    mock_docker.from_env.return_value = mock_client

    mock_client.api.pull.return_value = [{"status": "Downloaded newer image"}]

    manager = DockerManager()
    manager.pull_image("vibepod/claude:latest")

    mock_client.images.list.assert_not_called()
    mock_client.images.remove.assert_not_called()


@patch("vibepod.core.docker.docker")
def test_pull_if_newer_cleans_untagged_images_even_when_up_to_date(mock_docker) -> None:
    """The sweep also clears leftovers from earlier pulls whose removal failed."""
    mock_client = MagicMock()
    mock_docker.from_env.return_value = mock_client

    mock_image = MagicMock()
    mock_image.id = "sha256:same"
    mock_client.images.get.side_effect = [mock_image, mock_image]
    mock_client.api.pull.return_value = [{"status": "Image is up to date"}]
    mock_client.images.list.return_value = [
        _fake_image("sha256:leftover", [], ["vibepod/claude@sha256:aaa"]),
    ]

    manager = DockerManager()
    updated = manager.pull_if_newer("vibepod/claude:latest", auto_clean=True)

    assert updated is False
    mock_client.images.remove.assert_called_once_with("sha256:leftover")


@patch("vibepod.core.docker.docker")
def test_pull_if_newer(mock_docker) -> None:
    mock_client = MagicMock()
    mock_docker.from_env.return_value = mock_client

    # Scenario 1: Image exists and gets updated (old_id != new_id)
    mock_image_old = MagicMock()
    mock_image_old.id = "sha256:old"
    mock_image_new = MagicMock()
    mock_image_new.id = "sha256:new"

    mock_client.images.get.side_effect = [mock_image_old, mock_image_new]
    mock_client.api.pull.return_value = [{"status": "Image is up to date"}]

    manager = DockerManager()
    updated = manager.pull_if_newer("vibepod/datasette:latest")
    assert updated is True

    # Scenario 2: Image is already up to date (old_id == new_id)
    mock_client.images.get.side_effect = [mock_image_old, mock_image_old]
    updated = manager.pull_if_newer("vibepod/datasette:latest")
    assert updated is False

    # Scenario 3: Image not found locally before, but pulled successfully
    mock_client.images.get.side_effect = [NotFound("not found"), mock_image_new]
    updated = manager.pull_if_newer("vibepod/datasette:latest")
    assert updated is True

    # Scenario 4: Pull fails
    mock_client.images.get.side_effect = [NotFound("not found")]
    mock_client.api.pull.side_effect = APIError("Failed")
    updated = manager.pull_if_newer("vibepod/datasette:latest")
    assert updated is False


@patch("vibepod.core.docker.docker")
def test_pull_if_newer_keeps_untagged_images_by_default(mock_docker) -> None:
    mock_client = MagicMock()
    mock_docker.from_env.return_value = mock_client

    mock_image_old = MagicMock()
    mock_image_old.id = "sha256:old"
    mock_image_new = MagicMock()
    mock_image_new.id = "sha256:new"

    mock_client.images.get.side_effect = [mock_image_old, mock_image_new]
    mock_client.api.pull.return_value = [{"status": "Downloaded newer image"}]

    manager = DockerManager()
    updated = manager.pull_if_newer("vibepod/claude:latest")

    assert updated is True
    mock_client.images.list.assert_not_called()
    mock_client.images.remove.assert_not_called()


@patch("vibepod.core.docker.docker")
def test_image_id_returns_none_on_daemon_error(mock_docker) -> None:
    """A daemon hiccup while reading an image id is reported as 'no image'."""
    mock_client = MagicMock()
    mock_docker.from_env.return_value = mock_client

    mock_client.images.get.side_effect = APIError("daemon hiccup")

    manager = DockerManager()

    assert manager.image_id("vibepod/claude:latest") is None


@patch("vibepod.core.docker.docker")
def test_ensure_datasette_pulls_image_when_missing(mock_docker, tmp_path: Path) -> None:
    mock_client = MagicMock()
    mock_docker.from_env.return_value = mock_client

    mock_client.containers.list.return_value = []
    mock_client.images.get.side_effect = NotFound("Image not found")
    mock_client.api.pull.return_value = [{"status": "Pulling"}]

    manager = DockerManager()
    manager.ensure_datasette(
        image="vibepod/datasette:latest",
        logs_db_path=tmp_path / "logs.db",
        proxy_db_path=tmp_path / "proxy.db",
        port=8001,
    )

    mock_client.api.pull.assert_called_once_with(
        "vibepod/datasette",
        tag="latest",
        stream=True,
        decode=True,
    )
    mock_client.containers.run.assert_called_once()


@patch("vibepod.core.docker.docker")
def test_ensure_proxy_pulls_image_when_missing(mock_docker, tmp_path: Path) -> None:
    mock_client = MagicMock()
    mock_docker.from_env.return_value = mock_client

    mock_client.containers.list.return_value = []
    mock_client.images.get.side_effect = NotFound("Image not found")
    mock_client.api.pull.return_value = [{"status": "Pulling"}]

    manager = DockerManager()
    manager.is_rootless_podman = MagicMock(return_value=False)

    manager.ensure_proxy(
        image="vibepod/proxy:latest",
        db_path=tmp_path / "proxy.db",
        ca_dir=tmp_path / "ca",
        network="vibepod-network",
    )

    mock_client.api.pull.assert_called_once_with(
        "vibepod/proxy",
        tag="latest",
        stream=True,
        decode=True,
    )
    mock_client.containers.run.assert_called_once()


def _proxy_labels(schema: str | None = "2", version: str | None = "0.6.0") -> dict[str, str]:
    labels: dict[str, str] = {}
    if schema is not None:
        labels["io.vibepod.proxy.policy-schema"] = schema
    if version is not None:
        labels["io.vibepod.proxy.version"] = version
    return labels


@pytest.mark.parametrize("label", [None, "", "two", "3"])
@patch("vibepod.core.docker.docker")
def test_require_proxy_image_rejects_incompatible_schema(
    mock_docker,
    label: str | None,
) -> None:
    mock_client = MagicMock()
    mock_docker.from_env.return_value = mock_client
    mock_client.images.get.return_value.attrs = {"Config": {"Labels": _proxy_labels(label)}}

    manager = DockerManager()
    with pytest.raises(DockerClientError, match="policy schema 2"):
        manager.require_proxy_image("example/proxy:custom", "2")


@pytest.mark.parametrize("version", [None, "", "latest", "0.5.0", "0.5.9", "0.6"])
@patch("vibepod.core.docker.docker")
def test_require_proxy_image_rejects_old_or_unlabelled_version(
    mock_docker,
    version: str | None,
) -> None:
    mock_client = MagicMock()
    mock_docker.from_env.return_value = mock_client
    mock_client.images.get.return_value.attrs = {
        "Config": {"Labels": _proxy_labels(version=version)},
    }

    manager = DockerManager()
    with pytest.raises(DockerClientError, match="required version 0.6.0 or newer"):
        manager.require_proxy_image("example/proxy:custom", "2")


@pytest.mark.parametrize("version", ["0.6.0", "0.6.1", "0.10.0", "1.0.0", "0.7.0rc1"])
@patch("vibepod.core.docker.docker")
def test_require_proxy_image_accepts_compatible_labels(mock_docker, version: str) -> None:
    mock_client = MagicMock()
    mock_docker.from_env.return_value = mock_client
    mock_client.images.get.return_value.attrs = {
        "Config": {"Labels": _proxy_labels(version=version)},
    }

    manager = DockerManager()
    manager.require_proxy_image("example/proxy:custom", "2")


@patch("vibepod.core.docker.docker")
def test_ensure_proxy_rejects_incompatible_running_container(mock_docker, tmp_path: Path) -> None:
    mock_client = MagicMock()
    mock_docker.from_env.return_value = mock_client
    existing = MagicMock(status="running")
    existing.image.attrs = {"Config": {"Labels": {}}}
    mock_client.containers.list.return_value = [existing]

    manager = DockerManager()
    with pytest.raises(DockerClientError, match="policy schema 2"):
        manager.ensure_proxy(
            image="example/proxy:custom",
            db_path=tmp_path / "proxy.db",
            ca_dir=tmp_path / "ca",
            network="vibepod-network",
            policy_schema="2",
        )


@patch("vibepod.core.docker.docker")
def test_remove_proxy_returns_once_the_target_container_is_gone(mock_docker) -> None:
    mock_client = MagicMock()
    mock_docker.from_env.return_value = mock_client
    existing = MagicMock(id="old")
    mock_client.containers.list.return_value = []

    manager = DockerManager()
    manager.remove_proxy(existing, timeout=1.0)

    existing.remove.assert_called_once_with(force=True)


@patch("vibepod.core.docker.docker")
def test_remove_proxy_returns_when_a_peer_already_created_the_replacement(mock_docker) -> None:
    """A racing launch's new proxy carries the same labels as the old one.

    Waiting for `find_proxy()` to go empty would then never be satisfied, and
    the second launch would abort even though a healthy proxy is up.
    """
    mock_client = MagicMock()
    mock_docker.from_env.return_value = mock_client
    existing = MagicMock(id="old")
    mock_client.containers.list.return_value = [MagicMock(id="new")]

    manager = DockerManager()
    manager.remove_proxy(existing, timeout=1.0)


@patch("vibepod.core.docker.docker")
def test_remove_proxy_tolerates_a_peer_winning_the_removal(mock_docker) -> None:
    mock_client = MagicMock()
    mock_docker.from_env.return_value = mock_client
    mock_client.containers.list.return_value = []

    for error in (
        APIError("409 Client Error: removal of container abc is already in progress"),
        NotFound("404 Client Error: No such container: abc"),
    ):
        existing = MagicMock(id="old")
        existing.remove.side_effect = error
        DockerManager().remove_proxy(existing, timeout=1.0)


@patch("vibepod.core.docker.docker")
def test_remove_proxy_times_out_while_the_target_lingers(mock_docker) -> None:
    mock_client = MagicMock()
    mock_docker.from_env.return_value = mock_client
    existing = MagicMock(id="old")
    mock_client.containers.list.return_value = [existing]

    manager = DockerManager()
    with pytest.raises(DockerClientError, match="Timed out"):
        manager.remove_proxy(existing, timeout=0.5)


def test_discover_podman_socket_skipped_when_docker_host_set(monkeypatch) -> None:
    monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
    assert _discover_podman_socket() is None


@requires_af_unix
def test_discover_podman_socket_uses_machine_inspect(monkeypatch, socket_dir: Path) -> None:
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    socket_path = socket_dir / "podman.sock"
    sock = _bind_unix_socket(socket_path)
    try:
        with (
            patch("vibepod.core.docker.shutil.which", return_value="/usr/bin/podman"),
            patch("vibepod.core.docker.subprocess.run") as mock_run,
        ):
            mock_run.return_value = MagicMock(returncode=0, stdout=f"{socket_path}\n")
            assert _discover_podman_socket() == f"unix://{socket_path}"
    finally:
        sock.close()


@requires_af_unix
def test_discover_podman_socket_strips_unix_prefix(monkeypatch, socket_dir: Path) -> None:
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    socket_path = socket_dir / "podman.sock"
    sock = _bind_unix_socket(socket_path)
    try:
        with (
            patch("vibepod.core.docker.shutil.which", return_value="/usr/bin/podman"),
            patch("vibepod.core.docker.subprocess.run") as mock_run,
        ):
            mock_run.return_value = MagicMock(returncode=0, stdout=f"unix://{socket_path}\n")
            assert _discover_podman_socket() == f"unix://{socket_path}"
    finally:
        sock.close()


def test_discover_podman_socket_ignores_stale_path(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    with (
        patch("vibepod.core.docker.shutil.which", return_value="/usr/bin/podman"),
        patch("vibepod.core.docker.subprocess.run") as mock_run,
    ):
        mock_run.return_value = MagicMock(returncode=0, stdout=f"{tmp_path}/gone.sock\n")
        assert _discover_podman_socket() is None


@requires_af_unix
def test_discover_podman_socket_xdg_runtime_dir(monkeypatch, socket_dir: Path) -> None:
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(socket_dir))
    (socket_dir / "podman").mkdir()
    socket_path = socket_dir / "podman" / "podman.sock"
    sock = _bind_unix_socket(socket_path)
    try:
        with patch("vibepod.core.docker.shutil.which", return_value=None):
            assert _discover_podman_socket() == f"unix://{socket_path}"
    finally:
        sock.close()


def test_discover_podman_socket_none_without_podman(monkeypatch) -> None:
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    with patch("vibepod.core.docker.shutil.which", return_value=None):
        assert _discover_podman_socket() is None


@requires_af_unix
def test_discover_podman_socket_falls_back_to_podman_info(monkeypatch, socket_dir: Path) -> None:
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    socket_path = socket_dir / "podman.sock"
    sock = _bind_unix_socket(socket_path)
    try:
        with (
            patch("vibepod.core.docker.shutil.which", return_value="/usr/bin/podman"),
            patch("vibepod.core.docker.subprocess.run") as mock_run,
        ):
            mock_run.side_effect = [
                MagicMock(returncode=125, stdout=""),
                MagicMock(returncode=0, stdout=f"{socket_path}\n"),
            ]
            assert _discover_podman_socket() == f"unix://{socket_path}"
        assert mock_run.call_count == 2
    finally:
        sock.close()


@requires_af_unix
def test_discover_podman_socket_enumerates_non_default_machines(
    monkeypatch,
    socket_dir: Path,
) -> None:
    """A running non-default machine is found even when the default one is dead."""
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    live_path = socket_dir / "dev.sock"
    sock = _bind_unix_socket(live_path)
    stale_path = socket_dir / "gone.sock"
    try:
        with (
            patch("vibepod.core.docker.shutil.which", return_value="/usr/bin/podman"),
            patch("vibepod.core.docker.subprocess.run") as mock_run,
        ):
            mock_run.side_effect = [
                # `machine list` marks the default machine with a trailing "*".
                MagicMock(returncode=0, stdout="podman-machine-default*\ndev\n"),
                MagicMock(returncode=0, stdout=f"{stale_path}\n{live_path}\n"),
            ]
            assert _discover_podman_socket() == f"unix://{live_path}"
        listed = mock_run.call_args_list[1].args[0]
        assert listed[1:4] == ["machine", "inspect", "podman-machine-default"]
        assert "dev" in listed
    finally:
        sock.close()


def test_discover_podman_socket_skips_podman_info_when_machines_exist(monkeypatch) -> None:
    """`podman info` reports the VM-internal path, so never trust it alongside a machine."""
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    with (
        patch("vibepod.core.docker.shutil.which", return_value="/usr/bin/podman"),
        patch("vibepod.core.docker.subprocess.run") as mock_run,
    ):
        mock_run.side_effect = [
            MagicMock(returncode=0, stdout="podman-machine-default*\n"),
            MagicMock(returncode=0, stdout="/var/folders/xx/gone/podman.sock\n"),
        ]
        assert _discover_podman_socket() is None
    assert mock_run.call_count == 2
    assert all("info" not in call.args[0] for call in mock_run.call_args_list)


@requires_af_unix
def test_discover_podman_socket_survives_subprocess_errors(monkeypatch, socket_dir: Path) -> None:
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(socket_dir))
    (socket_dir / "podman").mkdir()
    socket_path = socket_dir / "podman" / "podman.sock"
    sock = _bind_unix_socket(socket_path)
    try:
        with (
            patch("vibepod.core.docker.shutil.which", return_value="/usr/bin/podman"),
            patch("vibepod.core.docker.subprocess.run") as mock_run,
        ):
            mock_run.side_effect = [
                subprocess.TimeoutExpired(cmd="podman", timeout=10),
                OSError("podman exploded"),
            ]
            assert _discover_podman_socket() == f"unix://{socket_path}"
    finally:
        sock.close()


@requires_af_unix
def test_discover_podman_socket_prefers_podman_over_xdg(monkeypatch, socket_dir: Path) -> None:
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(socket_dir))
    (socket_dir / "podman").mkdir()
    xdg_socket = socket_dir / "podman" / "podman.sock"
    machine_socket = socket_dir / "machine.sock"
    sock_machine = _bind_unix_socket(machine_socket)
    sock_xdg = _bind_unix_socket(xdg_socket)
    try:
        with (
            patch("vibepod.core.docker.shutil.which", return_value="/usr/bin/podman"),
            patch("vibepod.core.docker.subprocess.run") as mock_run,
        ):
            mock_run.return_value = MagicMock(returncode=0, stdout=f"{machine_socket}\n")
            assert _discover_podman_socket() == f"unix://{machine_socket}"
    finally:
        sock_machine.close()
        sock_xdg.close()


@patch("vibepod.core.docker.docker")
def test_init_falls_back_to_podman_socket(mock_docker) -> None:
    mock_docker.from_env.side_effect = DockerException("no socket")
    mock_client = MagicMock()
    mock_docker.DockerClient.return_value = mock_client

    with patch(
        "vibepod.core.docker._discover_podman_socket",
        return_value="unix:///tmp/podman.sock",
    ):
        manager = DockerManager()

    mock_docker.DockerClient.assert_called_once_with(base_url="unix:///tmp/podman.sock")
    assert manager.client is mock_client
    mock_client.ping.assert_called_once()


@patch("vibepod.core.docker.docker")
def test_init_error_includes_podman_hint(mock_docker) -> None:
    mock_docker.from_env.side_effect = DockerException("no socket")

    with patch("vibepod.core.docker._discover_podman_socket", return_value=None):
        with pytest.raises(DockerClientError) as exc_info:
            DockerManager()

    message = str(exc_info.value)
    assert "podman machine start" in message
    assert "DOCKER_HOST" in message


@patch("vibepod.core.docker.docker")
def test_init_fallback_failure_raises(mock_docker) -> None:
    mock_docker.from_env.side_effect = DockerException("no socket")
    mock_docker.DockerClient.side_effect = DockerException("still broken")

    with patch(
        "vibepod.core.docker._discover_podman_socket",
        return_value="unix:///tmp/podman.sock",
    ):
        with pytest.raises(DockerClientError) as exc_info:
            DockerManager()

    assert "Docker is not available" in str(exc_info.value)


@patch("vibepod.core.docker.docker")
def test_build_image_streams_and_succeeds(mock_docker) -> None:
    mock_client = MagicMock()
    mock_docker.from_env.return_value = mock_client
    mock_client.api.build.return_value = iter([{"stream": "Step 1/2\n"}, {"stream": "Done\n"}])

    manager = DockerManager()
    context = io.BytesIO(b"tar")
    manager.build_image(context, tag="vibepod/overlay-claude:abc", labels={"a": "b"})

    mock_client.api.build.assert_called_once_with(
        fileobj=context,
        custom_context=True,
        tag="vibepod/overlay-claude:abc",
        labels={"a": "b"},
        rm=True,
        nocache=False,
        decode=True,
    )


@patch("vibepod.core.docker.docker")
def test_build_image_forwards_nocache(mock_docker) -> None:
    mock_client = MagicMock()
    mock_docker.from_env.return_value = mock_client
    mock_client.api.build.return_value = iter([])

    manager = DockerManager()
    manager.build_image(io.BytesIO(b"tar"), tag="t:1", labels={}, nocache=True)

    assert mock_client.api.build.call_args.kwargs["nocache"] is True


@patch("vibepod.core.docker.docker")
def test_build_image_raises_on_error_chunk(mock_docker) -> None:
    mock_client = MagicMock()
    mock_docker.from_env.return_value = mock_client
    mock_client.api.build.return_value = iter([{"stream": "Step 1/2\n"}, {"error": "boom"}])

    manager = DockerManager()
    with pytest.raises(DockerClientError, match="boom"):
        manager.build_image(io.BytesIO(b"tar"), tag="t:1", labels={})


@patch("vibepod.core.docker.docker")
def test_build_image_skips_non_dict_chunks(mock_docker) -> None:
    mock_client = MagicMock()
    mock_docker.from_env.return_value = mock_client
    mock_client.api.build.return_value = iter(["error: not a dict", {"stream": "Done\n"}])

    manager = DockerManager()
    manager.build_image(io.BytesIO(b"tar"), tag="t:1", labels={})


@patch("vibepod.core.docker.docker")
def test_build_image_wraps_api_error(mock_docker) -> None:
    mock_client = MagicMock()
    mock_docker.from_env.return_value = mock_client
    mock_client.api.build.side_effect = APIError("daemon down")

    manager = DockerManager()
    with pytest.raises(DockerClientError, match="Failed to build image"):
        manager.build_image(io.BytesIO(b"tar"), tag="t:1", labels={})


def _overlay_image(image_id: str, tags: list[str], key: str) -> MagicMock:
    image = MagicMock()
    image.id = image_id
    image.tags = tags
    image.labels = {"vibepod.overlay.key": key}
    return image


@patch("vibepod.core.docker.docker")
def test_remove_stale_overlays_removes_same_key_other_tags(mock_docker) -> None:
    mock_client = MagicMock()
    mock_docker.from_env.return_value = mock_client
    keep = _overlay_image("sha256:keep", ["vibepod/overlay-claude:new1"], "k1")
    stale = _overlay_image("sha256:old", ["vibepod/overlay-claude:old1"], "k1")
    mock_client.images.list.return_value = [keep, stale]

    manager = DockerManager()
    removed = manager.remove_stale_overlays("k1", keep_tag="vibepod/overlay-claude:new1")

    assert removed == 1
    mock_client.images.list.assert_called_once_with(filters={"label": ["vibepod.overlay.key=k1"]})
    mock_client.images.remove.assert_called_once_with("sha256:old")


@patch("vibepod.core.docker.docker")
def test_remove_stale_overlays_survives_remove_failure(mock_docker) -> None:
    mock_client = MagicMock()
    mock_docker.from_env.return_value = mock_client
    stale = _overlay_image("sha256:old", ["vibepod/overlay-claude:old1"], "k1")
    mock_client.images.list.return_value = [stale]
    mock_client.images.remove.side_effect = DockerException("in use")

    manager = DockerManager()
    assert manager.remove_stale_overlays("k1", keep_tag="vibepod/overlay-claude:new1") == 0


@patch("vibepod.core.docker.docker")
def test_remove_stale_overlays_survives_list_failure(mock_docker) -> None:
    mock_client = MagicMock()
    mock_docker.from_env.return_value = mock_client
    mock_client.images.list.side_effect = DockerException("daemon down")

    manager = DockerManager()
    assert manager.remove_stale_overlays("k1", keep_tag="t:1") == 0


def test_stop_agent_matches_legacy_agent_label(monkeypatch) -> None:
    class _Container:
        def __init__(self, name: str, agent: str) -> None:
            self.name = name
            self.labels = {"vibepod.agent": agent}
            self.stopped = False

        def stop(self, timeout: int = 10) -> None:  # noqa: ARG002
            self.stopped = True

    legacy = _Container("vibepod-devstral-old", "devstral")
    current = _Container("vibepod-vibe-new", "vibe")
    other = _Container("vibepod-claude-x", "claude")
    manager = object.__new__(DockerManager)
    monkeypatch.setattr(
        manager,
        "list_managed",
        lambda all_containers=False: [legacy, current, other],  # noqa: ARG005
    )

    assert manager.stop_agent("vibe") == 2
    assert legacy.stopped and current.stopped
    assert not other.stopped
