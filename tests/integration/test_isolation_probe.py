"""Isolation checks against a real container runtime (Docker or Podman).

Each test starts a small container the way `vp run` starts an agent (`run_agent`, with
a workspace and a config dir), looks around from inside, and fails with a message that
says which boundary moved. Deselected by default; run with: pytest -m integration
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from vibepod.core.docker import DockerClientError, DockerException, DockerManager, NotFound
from vibepod.core.launch import prepare_strict_network

pytestmark = pytest.mark.integration

PROBE_IMAGE = "alpine:3.20"
PROBE_AGENT = "integration-probe"

# Mount points every runtime adds on its own: the root filesystem, the kernel's
# pseudo-filesystems and the files it writes for the container's name and DNS.
_RUNTIME_MOUNT_PREFIXES = ("/proc", "/sys", "/dev")
_RUNTIME_MOUNTS = {"/", "/etc/resolv.conf", "/etc/hosts", "/etc/hostname", "/run/.containerenv"}

# The sockets that control a container engine on the host.
_ENGINE_SOCKETS = (
    "/var/run/docker.sock",
    "/run/docker.sock",
    "/run/podman/podman.sock",
    "/var/run/podman/podman.sock",
)


@pytest.fixture()
def manager() -> DockerManager:
    try:
        return DockerManager()
    except DockerClientError as exc:
        pytest.fail(f"Container runtime not reachable: {exc}")


@pytest.fixture()
def host_dirs() -> Iterator[tuple[Path, Path]]:
    """A workspace and a config dir the runtime can bind-mount (see test_runtime_smoke)."""
    base: Path | None = None
    if sys.platform == "darwin":
        base = Path.home() / ".vibepod-integration-tmp"
        base.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=base) as tmp:
        workspace = Path(tmp) / "workspace"
        config_dir = Path(tmp) / "config"
        workspace.mkdir()
        config_dir.mkdir()
        yield workspace, config_dir


@pytest.fixture()
def cleanup(manager: DockerManager) -> Iterator[list[str]]:
    """Removes the probe's containers, and the networks a test lists, afterwards."""
    networks: list[str] = []
    yield networks
    for container in manager.list_managed(all_containers=True):
        if container.labels.get("vibepod.agent") == PROBE_AGENT:
            try:
                container.remove(force=True)
            except (NotFound, DockerException) as exc:
                print(f"cleanup: removing {container.name} failed: {exc}")
    for name in networks:
        try:
            manager.client.networks.get(name).remove()
        except (NotFound, DockerException) as exc:
            print(f"cleanup: removing network {name} failed: {exc}")


def _probe(
    manager: DockerManager,
    host_dirs: tuple[Path, Path],
    script: str,
    **overrides: Any,
) -> str:
    """Runs `script` in a container launched like an agent, waits for it to exit on its
    own (no stop, which rootless Podman can't always do), and returns its output."""
    manager.pull_image(PROBE_IMAGE)
    workspace, config_dir = host_dirs
    options: dict[str, Any] = dict(
        agent=PROBE_AGENT,
        image=PROBE_IMAGE,
        workspace=workspace,
        config_dir=config_dir,
        config_mount_path="/config",
        env={"VIBEPOD_PROBE": "1"},
        command=["sh", "-c", script],
        auto_remove=False,
        name=f"vibepod-{PROBE_AGENT}-{uuid.uuid4().hex[:8]}",
        version="integration-test",
    )
    options.update(overrides)
    container = manager.run_agent(**options)
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        container.reload()
        if container.status in ("exited", "dead"):
            break
        time.sleep(0.5)
    else:
        pytest.fail(f"The probe container did not finish: {container.logs()!r}")
    return str(container.logs().decode("utf-8", errors="replace"))


def _mount_points(mountinfo: str) -> set[str]:
    points = set()
    for line in mountinfo.splitlines():
        fields = line.split()
        if len(fields) > 4:
            points.add(fields[4].replace("\\040", " "))
    return points


def test_only_the_workspace_and_config_dir_come_from_the_host(
    manager: DockerManager,
    host_dirs: tuple[Path, Path],
    cleanup: list[str],
) -> None:
    output = _probe(manager, host_dirs, "cat /proc/self/mountinfo")

    extra = {
        point
        for point in _mount_points(output)
        if point not in _RUNTIME_MOUNTS and not point.startswith(_RUNTIME_MOUNT_PREFIXES)
    }
    assert extra == {"/workspace", "/config"}, (
        f"An agent container should see only /workspace and /config from the host by "
        f"default; it also has: {sorted(extra - {'/workspace', '/config'})}"
    )


def test_no_container_engine_socket_is_mounted(
    manager: DockerManager,
    host_dirs: tuple[Path, Path],
    cleanup: list[str],
) -> None:
    checks = " ".join(f'[ -e "{path}" ] && echo "FOUND {path}";' for path in _ENGINE_SOCKETS)
    output = _probe(manager, host_dirs, f"{checks} echo DONE")

    assert "DONE" in output, output
    found = [line for line in output.splitlines() if line.startswith("FOUND ")]
    assert not found, f"A container engine socket is reachable from the agent: {found}"


def test_the_host_environment_does_not_reach_the_container(
    manager: DockerManager,
    host_dirs: tuple[Path, Path],
    cleanup: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = f"host-only-{uuid.uuid4().hex}"
    monkeypatch.setenv("VIBEPOD_PROBE_HOST_ONLY", secret)

    output = _probe(manager, host_dirs, "env; echo DONE")

    assert "DONE" in output, output
    assert "VIBEPOD_PROBE=1" in output, "The launch's own environment did not arrive"
    assert secret not in output, "A variable of the host's environment reached the container"


def test_strict_network_mode_leaves_no_direct_way_out(
    manager: DockerManager,
    host_dirs: tuple[Path, Path],
    cleanup: list[str],
) -> None:
    network_name = f"vibepod-probe-{uuid.uuid4().hex[:8]}"
    manager.ensure_network(network_name)
    cleanup.append(network_name)
    internal = prepare_strict_network(manager, network_name, extra_network=None)
    cleanup.append(internal)

    # An address rather than a name, so a failed lookup can't pass for a blocked route.
    output = _probe(
        manager,
        host_dirs,
        "if wget -q -T 5 -O /dev/null http://1.1.1.1/; then echo REACHED; else echo BLOCKED; fi",
        network=internal,
    )

    assert "BLOCKED" in output, (
        "A container on the strict network reached the internet directly, without the "
        f"proxy: {output!r}"
    )


@pytest.mark.skipif(
    os.environ.get("VIBEPOD_TEST_RUNTIME") not in {"docker", "podman"},
    reason="set VIBEPOD_TEST_RUNTIME to compare with an unrestricted network",
)
def test_the_regular_network_reaches_out_so_the_strict_check_means_something(
    manager: DockerManager,
    host_dirs: tuple[Path, Path],
    cleanup: list[str],
) -> None:
    network_name = f"vibepod-probe-{uuid.uuid4().hex[:8]}"
    manager.ensure_network(network_name)
    cleanup.append(network_name)

    output = _probe(
        manager,
        host_dirs,
        "if wget -q -T 10 -O /dev/null http://1.1.1.1/ "
        "|| wget -q -T 10 -O /dev/null http://example.com/; "
        "then echo REACHED; else echo BLOCKED; fi",
        network=network_name,
    )

    assert "REACHED" in output, (
        f"The CI runner itself has no way out, so the strict check proves nothing: {output!r}"
    )
