"""Tests for container resource limits, hardening and the runtime setting."""

from __future__ import annotations

from pathlib import Path

import pytest

from vibepod.core.docker import DockerClientError, DockerManager
from vibepod.core.limits import (
    DEFAULT_MEMORY,
    DEFAULT_PIDS,
    HARDENED_CAPABILITIES,
    ContainerLimits,
    resolve_limits,
)


def test_defaults_cap_memory_and_processes_but_not_cpus() -> None:
    limits = resolve_limits({}, {})

    assert limits == ContainerLimits(memory=DEFAULT_MEMORY, cpus=None, pids=DEFAULT_PIDS)
    assert limits.host_options() == {"mem_limit": "16g", "pids_limit": 1024}
    assert limits.summary() == "memory 16g, 1024 processes"


def test_agent_settings_win_over_global_ones_and_flags_over_both() -> None:
    config = {"resources": {"memory": "8g", "cpus": 2, "pids": 512}}
    agent_cfg = {"resources": {"memory": "32G", "pids": None}}

    assert resolve_limits(config, agent_cfg) == ContainerLimits(memory="32g", cpus=2.0, pids=512)
    flagged = resolve_limits(config, agent_cfg, memory="4gb", cpus="1.5", pids="0")
    assert flagged == ContainerLimits(memory="4g", cpus=1.5, pids=None)
    assert flagged.host_options() == {"mem_limit": "4g", "nano_cpus": 1_500_000_000}


@pytest.mark.parametrize("off", [0, "0", "none", "", "unlimited"])
def test_limits_can_be_turned_off(off) -> None:
    limits = resolve_limits({"resources": {"memory": off, "pids": off}}, {})

    assert limits.memory is None and limits.pids is None
    assert limits.host_options() == {}
    assert limits.summary() == "no memory limit, no process limit"


@pytest.mark.parametrize(
    ("setting", "message"),
    [
        ({"memory": "lots"}, "Invalid memory limit"),
        ({"cpus": "-1"}, "Invalid CPU limit"),
        ({"cpus": "four"}, "Invalid CPU limit"),
        ({"pids": "1.5"}, "Invalid process limit"),
        ({"memory": True}, "Invalid memory limit"),
    ],
)
def test_values_it_cannot_use_are_refused(setting: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        resolve_limits({"resources": setting}, {})


def test_hardened_drops_capabilities_and_privilege_escalation() -> None:
    limits = resolve_limits({"hardened": True}, {"cap_add": ["cap_net_bind_service"]})

    options = limits.host_options()
    assert options["cap_drop"] == ["ALL"]
    assert options["cap_add"] == sorted({*HARDENED_CAPABILITIES, "NET_BIND_SERVICE"})
    assert options["security_opt"] == ["no-new-privileges:true"]
    assert "hardened" in limits.summary()
    # The agent's own setting wins, and is off by default.
    assert resolve_limits({"hardened": True}, {"hardened": False}).hardened is False
    assert resolve_limits({}, {}).hardened is False
    with pytest.raises(ValueError, match="Invalid capability"):
        resolve_limits({}, {"cap_add": ["NET ADMIN"]})


def test_the_runtime_comes_from_the_flag_the_agent_or_the_config() -> None:
    assert resolve_limits({"runtime": "runsc"}, {}).runtime == "runsc"
    assert resolve_limits({"runtime": "runsc"}, {"runtime": "kata-runtime"}).runtime == (
        "kata-runtime"
    )
    assert resolve_limits({"runtime": "runsc"}, {}, runtime="runc").runtime == "runc"
    assert resolve_limits({}, {}).host_options().get("runtime") is None
    with pytest.raises(ValueError, match="Invalid runtime"):
        resolve_limits({}, {}, runtime="runsc --debug")


class _InfoClient:
    def __init__(self, info: dict) -> None:
        self._info = info

    def info(self) -> dict:
        return self._info


def _manager(info: dict) -> DockerManager:
    manager = object.__new__(DockerManager)
    manager.client = _InfoClient(info)  # type: ignore[assignment]
    return manager


def test_an_unknown_runtime_is_an_error_that_names_the_installed_ones() -> None:
    manager = _manager({"Runtimes": {"runc": {}, "crun": {}}})

    with pytest.raises(DockerClientError, match=r"no runtime 'runsc' \(it has: crun, runc\)"):
        manager.prepare_limits(ContainerLimits(runtime="runsc"))
    assert manager.prepare_limits(ContainerLimits(runtime="crun")).runtime == "crun"
    # An engine that doesn't list its runtimes is left to answer for itself.
    assert _manager({}).prepare_limits(ContainerLimits(runtime="runsc")).runtime == "runsc"


def test_rootless_podman_on_cgroup_v1_starts_without_limits(monkeypatch, capsys) -> None:
    manager = _manager({"CgroupVersion": "1"})
    monkeypatch.setattr(DockerManager, "is_rootless_podman", lambda self: True)

    limits = manager.prepare_limits(ContainerLimits(hardened=True))

    assert limits == ContainerLimits(memory=None, cpus=None, pids=None, hardened=True)
    assert "cgroup v1" in capsys.readouterr().out
    monkeypatch.setattr(DockerManager, "is_rootless_podman", lambda self: False)
    assert manager.prepare_limits(ContainerLimits()) == ContainerLimits()


def _run(manager: DockerManager, tmp_path: Path, **overrides):
    (tmp_path / "workspace").mkdir(exist_ok=True)
    (tmp_path / "agents" / "claude").mkdir(parents=True, exist_ok=True)
    kwargs = dict(
        agent="claude",
        image="vibepod/claude:latest",
        workspace=tmp_path / "workspace",
        config_dir=tmp_path / "agents" / "claude",
        config_mount_path="/claude",
        env={},
        command=["claude"],
        auto_remove=True,
        name=None,
        version="test",
    )
    kwargs.update(overrides)
    return manager.run_agent(**kwargs)


def test_run_agent_passes_the_limits_on_both_create_paths(tmp_path: Path) -> None:
    captured: dict = {}

    class _Api:
        def create_host_config(self, **kwargs):
            captured["host_config"] = kwargs
            return {}

        def create_container(self, **kwargs):
            return {"Id": "created"}

        def start(self, container_id: str) -> None:
            pass

    class _Containers:
        def run(self, **kwargs):
            captured["run"] = kwargs
            return {"id": "run"}

        def get(self, container_id: str):
            return {"id": container_id}

    class _Client:
        api = _Api()
        containers = _Containers()

    manager = object.__new__(DockerManager)
    manager.client = _Client()  # type: ignore[assignment]
    limits = ContainerLimits(memory="8g", cpus=2, pids=256, hardened=True, runtime="runsc")

    _run(manager, tmp_path, limits=limits)
    _run(manager, tmp_path, limits=limits, start=False)

    for options in (captured["run"], captured["host_config"]):
        assert options["mem_limit"] == "8g"
        assert options["nano_cpus"] == 2_000_000_000
        assert options["pids_limit"] == 256
        assert options["cap_drop"] == ["ALL"]
        assert options["security_opt"] == ["no-new-privileges:true"]
        assert options["runtime"] == "runsc"
