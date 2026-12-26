"""Run command and Docker mount behavior tests."""

from __future__ import annotations

import builtins
import importlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest
import typer
from typer.testing import CliRunner

from vibepod.cli import app
from vibepod.commands import run as run_cmd
from vibepod.constants import EXIT_DOCKER_NOT_RUNNING, SUPPORTED_AGENTS
from vibepod.core import acp as acp_mod
from vibepod.core import launch, skills_engine
from vibepod.core.acp import AcpClientChannel
from vibepod.core.agents import get_agent_spec, rootless_podman_identity
from vibepod.core.docker import DockerClientError, DockerManager

# ---------------------------------------------------------------------------
# Autouse fixture: allow workspace dirs by default so existing tests still pass
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _allow_all_dirs(monkeypatch):
    """Patch is_dir_allowed to return True so permission prompts don't break unrelated tests."""
    monkeypatch.setattr(run_cmd, "is_dir_allowed", lambda p: True)


def test_docker_module_imports_without_posix_tty_modules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Native Windows lacks termios/tty, but the CLI must still import."""
    import vibepod.core as core_pkg

    original_attr = getattr(core_pkg, "docker", None)
    original_module = sys.modules.pop("vibepod.core.docker", None)
    original_import = builtins.__import__

    def import_without_posix_tty(
        name: str,
        globals: dict[str, object] | None = None,
        locals: dict[str, object] | None = None,
        fromlist: tuple[str, ...] = (),
        level: int = 0,
    ) -> object:
        if name in {"termios", "tty"}:
            raise ModuleNotFoundError(f"No module named '{name}'")
        return original_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", import_without_posix_tty)
    try:
        imported = importlib.import_module("vibepod.core.docker")
    finally:
        sys.modules.pop("vibepod.core.docker", None)
        if original_module is not None:
            sys.modules["vibepod.core.docker"] = original_module
        if original_attr is not None:
            core_pkg.docker = original_attr

    assert imported.DockerManager is not None


def test_host_identity_env_empty_without_posix_user_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delattr(run_cmd.os, "getuid", raising=False)
    monkeypatch.delattr(run_cmd.os, "getgid", raising=False)

    assert run_cmd._host_identity_env() == {}


def test_agent_extra_volumes_for_auggie(tmp_path: Path) -> None:
    config_dir = tmp_path / "agents" / "auggie"
    augment_dir = config_dir / ".augment"

    assert run_cmd._agent_extra_volumes("auggie", config_dir) == [
        (str(augment_dir), "/root/.augment", "rw"),
        (str(augment_dir), "/home/node/.augment", "rw"),
        (str(augment_dir), "/home/auggie/.augment", "rw"),
    ]


def test_agent_extra_volumes_for_other_agents(tmp_path: Path) -> None:
    config_dir = tmp_path / "agents" / "claude"
    # Agents without explicit volume mappings return empty
    for agent in (
        "claude",
        "gemini",
        "codex",
        "vibe",
        "pi",
        "agy",
        "tau",
        "jcode",
        "freebuff",
        "qwen",
        "dsh",
        "cline",
        "junie",
        "cursor",
        "warp",
    ):
        assert run_cmd._agent_extra_volumes(agent, config_dir) == []


def test_agent_extra_volumes_for_copilot(tmp_path: Path) -> None:
    config_dir = tmp_path / "agents" / "copilot"
    config_host = config_dir / ".copilot"

    assert run_cmd._agent_extra_volumes("copilot", config_dir) == [
        (str(config_host), "/root/.copilot", "rw"),
        (str(config_host), "/home/node/.copilot", "rw"),
        (str(config_host), "/home/coder/.copilot", "rw"),
        (str(config_host), "/home/copilot/.copilot", "rw"),
    ]


def test_agent_extra_volumes_for_opencode(tmp_path: Path) -> None:
    config_dir = tmp_path / "agents" / "opencode"
    data_dir = config_dir / ".local" / "share" / "opencode"
    xdg_config_dir = config_dir / ".config" / "opencode"

    assert run_cmd._agent_extra_volumes("opencode", config_dir) == [
        (str(data_dir), "/root/.local/share/opencode", "rw"),
        (str(xdg_config_dir), "/root/.config/opencode", "rw"),
        (str(data_dir), "/home/node/.local/share/opencode", "rw"),
        (str(xdg_config_dir), "/home/node/.config/opencode", "rw"),
    ]


def test_agent_port_bindings_empty_config() -> None:
    assert launch.agent_port_bindings("claude", {}) == {}
    assert launch.agent_port_bindings("claude", {"ports": None}) == {}
    assert launch.agent_port_bindings("claude", {"ports": []}) == {}


def test_agent_port_bindings_supports_docker_publish_syntax() -> None:
    bindings = launch.agent_port_bindings(
        "claude",
        {
            "ports": [
                "8000:8000",
                "127.0.0.1:8080:80",
                "6000:6000/udp",
                9000,
                "127.0.0.1::5000",
            ],
        },
    )
    assert bindings == {
        "8000": ["8000"],
        "80": [("127.0.0.1", "8080")],
        "6000/udp": ["6000"],
        "9000": [None],
        "5000": [("127.0.0.1", None)],
    }


def test_agent_port_bindings_accepts_single_string_and_merges_duplicates() -> None:
    assert launch.agent_port_bindings("claude", {"ports": "8000:80"}) == {"80": [("8000")]}

    bindings = launch.agent_port_bindings("claude", {"ports": ["8000:80", "9000:80"]})
    assert bindings == {"80": ["8000", "9000"]}


def test_agent_port_bindings_rejects_invalid_entries() -> None:
    with pytest.raises(typer.BadParameter, match=r"agents\.claude\.ports\[2\]"):
        launch.agent_port_bindings("claude", {"ports": ["8000:8000", "not-a-port"]})

    with pytest.raises(typer.BadParameter, match=r"agents\.gemini\.ports\[1\]"):
        launch.agent_port_bindings("gemini", {"ports": [""]})

    with pytest.raises(typer.BadParameter, match=r"agents\.claude\.ports\[1\]"):
        launch.agent_port_bindings("claude", {"ports": [{"host": 8000}]})

    with pytest.raises(typer.BadParameter, match=r"agents\.claude\.ports"):
        launch.agent_port_bindings("claude", {"ports": {"8000": 8000}})


def test_agent_port_bindings_rejects_out_of_range_ports() -> None:
    # Container port out of range.
    with pytest.raises(typer.BadParameter, match=r"out of range"):
        launch.agent_port_bindings("claude", {"ports": ["8000:70000"]})

    # Host port out of range.
    with pytest.raises(typer.BadParameter, match=r"out of range"):
        launch.agent_port_bindings("claude", {"ports": ["99999:8000"]})

    # YAML 1.1 sexagesimal surprise: unquoted `3000:30` loads as the int
    # 180030, which must not silently publish container port 180030.
    with pytest.raises(typer.BadParameter, match=r"agents\.claude\.ports\[1\].*out of range"):
        launch.agent_port_bindings("claude", {"ports": [180030]})

    # Port 0 stays valid on the host side (daemon assigns an ephemeral port)
    # but not as a container port.
    assert launch.agent_port_bindings("claude", {"ports": ["0:80"]}) == {"80": ["0"]}
    with pytest.raises(typer.BadParameter, match=r"out of range"):
        launch.agent_port_bindings("claude", {"ports": ["8000:0"]})


def test_skills_mounts_for_agent_ignores_malformed_lockfiles(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    local_root = tmp_path / "local-skills"
    user_root = tmp_path / "user-skills"
    local_root.mkdir()
    user_root.mkdir()
    (local_root / "skills-lock.json").write_text(json.dumps({"skills": []}), encoding="utf-8")
    (user_root / "skills-lock.json").write_text(json.dumps([]), encoding="utf-8")

    monkeypatch.setattr(skills_engine, "local_skills_dir", lambda workspace: local_root)
    monkeypatch.setattr(skills_engine, "user_skills_dir", lambda: user_root)

    assert run_cmd._skills_mounts_for_agent("codex", tmp_path) == []


def test_skills_mounts_for_agent_requires_skill_directories_under_scope_root(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    local_root = tmp_path / "local-skills"
    user_root = tmp_path / "user-skills"
    outside_root = tmp_path / "outside"
    valid_skill = local_root / "installed" / "valid"
    file_skill = local_root / "installed" / "file-skill"
    symlink_skill = local_root / "installed" / "symlink-skill"
    for path in (local_root, user_root, outside_root, valid_skill):
        path.mkdir(parents=True)
    file_skill.write_text("not a directory", encoding="utf-8")
    symlink_skill.symlink_to(outside_root, target_is_directory=True)
    (local_root / "skills-lock.json").write_text(
        json.dumps(
            {
                "skills": {
                    "valid": {"path": "installed/valid"},
                    "valid-name_2": {"path": "installed/valid"},
                    "bad.name": {"path": "installed/valid"},
                    "Upper": {"path": "installed/valid"},
                    "../config": {"path": "installed/valid"},
                    "nested/name": {"path": "installed/valid"},
                    "nested\\name": {"path": "installed/valid"},
                    "bad..name": {"path": "installed/valid"},
                    "traversal": {"path": "../outside"},
                    "absolute": {"path": str(outside_root)},
                    "file": {"path": "installed/file-skill"},
                    "symlink": {"path": "installed/symlink-skill"},
                },
            },
        ),
        encoding="utf-8",
    )
    (user_root / "skills-lock.json").write_text(json.dumps({"skills": {}}), encoding="utf-8")

    monkeypatch.setattr(skills_engine, "local_skills_dir", lambda workspace: local_root)
    monkeypatch.setattr(skills_engine, "user_skills_dir", lambda: user_root)

    assert run_cmd._skills_mounts_for_agent("codex", tmp_path) == [
        (str(valid_skill.resolve()), "/config/.agents/skills/valid", "ro"),
        (str(valid_skill.resolve()), "/config/.agents/skills/valid-name_2", "ro"),
    ]


def test_skills_mounts_for_pi_use_agent_dir_skills_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    local_root = tmp_path / "local-skills"
    user_root = tmp_path / "user-skills"
    skill_dir = local_root / "installed" / "example"
    skill_dir.mkdir(parents=True)
    user_root.mkdir()
    (local_root / "skills-lock.json").write_text(
        json.dumps({"skills": {"example": {"path": "installed/example"}}}),
        encoding="utf-8",
    )
    (user_root / "skills-lock.json").write_text(json.dumps({"skills": {}}), encoding="utf-8")

    monkeypatch.setattr(skills_engine, "local_skills_dir", lambda workspace: local_root)
    monkeypatch.setattr(skills_engine, "user_skills_dir", lambda: user_root)

    assert run_cmd._skills_mounts_for_agent("pi", tmp_path) == [
        (str(skill_dir.resolve()), "/config/.pi/agent/skills/example", "ro"),
    ]


def test_skills_mounts_for_tau_use_agents_skills_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    local_root = tmp_path / "local-skills"
    user_root = tmp_path / "user-skills"
    skill_dir = local_root / "installed" / "example"
    skill_dir.mkdir(parents=True)
    user_root.mkdir()
    (local_root / "skills-lock.json").write_text(
        json.dumps({"skills": {"example": {"path": "installed/example"}}}),
        encoding="utf-8",
    )
    (user_root / "skills-lock.json").write_text(json.dumps({"skills": {}}), encoding="utf-8")

    monkeypatch.setattr(skills_engine, "local_skills_dir", lambda workspace: local_root)
    monkeypatch.setattr(skills_engine, "user_skills_dir", lambda: user_root)

    assert run_cmd._skills_mounts_for_agent("tau", tmp_path) == [
        (str(skill_dir.resolve()), "/config/.agents/skills/example", "ro"),
    ]


def test_skills_mounts_for_jcode_use_agents_skills_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    local_root = tmp_path / "local-skills"
    user_root = tmp_path / "user-skills"
    skill_dir = local_root / "installed" / "example"
    skill_dir.mkdir(parents=True)
    user_root.mkdir()
    (local_root / "skills-lock.json").write_text(
        json.dumps({"skills": {"example": {"path": "installed/example"}}}),
        encoding="utf-8",
    )
    (user_root / "skills-lock.json").write_text(json.dumps({"skills": {}}), encoding="utf-8")

    monkeypatch.setattr(skills_engine, "local_skills_dir", lambda workspace: local_root)
    monkeypatch.setattr(skills_engine, "user_skills_dir", lambda: user_root)

    assert run_cmd._skills_mounts_for_agent("jcode", tmp_path) == [
        (str(skill_dir.resolve()), "/config/.agents/skills/example", "ro"),
    ]


def test_skills_mounts_for_junie_use_junie_home_skills_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    local_root = tmp_path / "local-skills"
    user_root = tmp_path / "user-skills"
    skill_dir = local_root / "installed" / "example"
    skill_dir.mkdir(parents=True)
    user_root.mkdir()
    (local_root / "skills-lock.json").write_text(
        json.dumps({"skills": {"example": {"path": "installed/example"}}}),
        encoding="utf-8",
    )
    (user_root / "skills-lock.json").write_text(json.dumps({"skills": {}}), encoding="utf-8")

    monkeypatch.setattr(skills_engine, "local_skills_dir", lambda workspace: local_root)
    monkeypatch.setattr(skills_engine, "user_skills_dir", lambda: user_root)

    assert run_cmd._skills_mounts_for_agent("junie", tmp_path) == [
        (str(skill_dir.resolve()), "/config/.junie/skills/example", "ro"),
    ]


def test_skills_mounts_for_freebuff_use_agents_skills_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    local_root = tmp_path / "local-skills"
    user_root = tmp_path / "user-skills"
    skill_dir = local_root / "installed" / "example"
    skill_dir.mkdir(parents=True)
    user_root.mkdir()
    (local_root / "skills-lock.json").write_text(
        json.dumps({"skills": {"example": {"path": "installed/example"}}}),
        encoding="utf-8",
    )
    (user_root / "skills-lock.json").write_text(json.dumps({"skills": {}}), encoding="utf-8")

    monkeypatch.setattr(skills_engine, "local_skills_dir", lambda workspace: local_root)
    monkeypatch.setattr(skills_engine, "user_skills_dir", lambda: user_root)

    assert run_cmd._skills_mounts_for_agent("freebuff", tmp_path) == [
        (str(skill_dir.resolve()), "/config/.agents/skills/example", "ro"),
    ]


def test_skills_mounts_for_qwen_use_qwen_skills_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    local_root = tmp_path / "local-skills"
    user_root = tmp_path / "user-skills"
    skill_dir = local_root / "installed" / "example"
    skill_dir.mkdir(parents=True)
    user_root.mkdir()
    (local_root / "skills-lock.json").write_text(
        json.dumps({"skills": {"example": {"path": "installed/example"}}}),
        encoding="utf-8",
    )
    (user_root / "skills-lock.json").write_text(json.dumps({"skills": {}}), encoding="utf-8")

    monkeypatch.setattr(skills_engine, "local_skills_dir", lambda workspace: local_root)
    monkeypatch.setattr(skills_engine, "user_skills_dir", lambda: user_root)

    assert run_cmd._skills_mounts_for_agent("qwen", tmp_path) == [
        (str(skill_dir.resolve()), "/qwen/skills/example", "ro"),
    ]


def test_run_agent_supports_duplicate_host_mounts(tmp_path: Path) -> None:
    class _FakeContainers:
        def __init__(self) -> None:
            self.run_kwargs: dict | None = None

        def run(self, **kwargs):
            self.run_kwargs = kwargs
            return {"id": "agent"}

    class _FakeClient:
        def __init__(self) -> None:
            self.containers = _FakeContainers()

    manager = object.__new__(DockerManager)
    manager.client = _FakeClient()  # type: ignore[assignment]

    workspace = tmp_path / "workspace"
    config_dir = tmp_path / "agents" / "auggie"
    augment_dir = config_dir / ".augment"
    workspace.mkdir(parents=True, exist_ok=True)
    augment_dir.mkdir(parents=True, exist_ok=True)

    manager.run_agent(
        agent="auggie",
        image="vibepod/auggie:latest",
        workspace=workspace,
        config_dir=config_dir,
        config_mount_path="/config",
        env={},
        command=["auggie"],
        auto_remove=True,
        name=None,
        version="0.2.1",
        network="vibepod-network",
        extra_volumes=[
            (str(augment_dir), "/root/.augment", "rw"),
            (str(augment_dir), "/home/node/.augment", "rw"),
        ],
    )

    run_kwargs = manager.client.containers.run_kwargs  # type: ignore[union-attr]
    assert run_kwargs is not None
    volumes = run_kwargs["volumes"]
    assert f"{workspace}:/workspace:rw" in volumes
    assert f"{config_dir}:/config:rw" in volumes
    assert f"{augment_dir}:/root/.augment:rw" in volumes
    assert f"{augment_dir}:/home/node/.augment:rw" in volumes
    assert run_kwargs["extra_hosts"] == {"host.docker.internal": "host-gateway"}


def test_run_agent_forwards_platform_and_user(tmp_path: Path) -> None:
    class _FakeContainers:
        def __init__(self) -> None:
            self.run_kwargs: dict | None = None

        def run(self, **kwargs):
            self.run_kwargs = kwargs
            return {"id": "agent"}

    class _FakeClient:
        def __init__(self) -> None:
            self.containers = _FakeContainers()

    manager = object.__new__(DockerManager)
    manager.client = _FakeClient()  # type: ignore[assignment]

    workspace = tmp_path / "workspace"
    config_dir = tmp_path / "agents" / "devstral"
    workspace.mkdir(parents=True, exist_ok=True)
    config_dir.mkdir(parents=True, exist_ok=True)

    manager.run_agent(
        agent="vibe",
        image="vibepod/devstral:latest",
        workspace=workspace,
        config_dir=config_dir,
        config_mount_path="/config",
        env={},
        command=None,
        auto_remove=True,
        name=None,
        version="0.2.1",
        network="vibepod-network",
        platform="linux/amd64",
        user="1000:1000",
    )

    run_kwargs = manager.client.containers.run_kwargs  # type: ignore[union-attr]
    assert run_kwargs is not None
    assert run_kwargs["platform"] == "linux/amd64"
    assert run_kwargs["user"] == "1000:1000"


def test_run_agent_forwards_entrypoint(tmp_path: Path) -> None:
    class _FakeContainers:
        def __init__(self) -> None:
            self.run_kwargs: dict | None = None

        def run(self, **kwargs):
            self.run_kwargs = kwargs
            return {"id": "agent"}

    class _FakeClient:
        def __init__(self) -> None:
            self.containers = _FakeContainers()

    manager = object.__new__(DockerManager)
    manager.client = _FakeClient()  # type: ignore[assignment]

    workspace = tmp_path / "workspace"
    config_dir = tmp_path / "agents" / "claude"
    workspace.mkdir(parents=True, exist_ok=True)
    config_dir.mkdir(parents=True, exist_ok=True)

    manager.run_agent(
        agent="claude",
        image="vibepod/claude:latest",
        workspace=workspace,
        config_dir=config_dir,
        config_mount_path="/claude",
        env={},
        command=["claude"],
        auto_remove=True,
        name=None,
        version="0.2.1",
        network="vibepod-network",
        entrypoint=["/bin/sh", "-lc", 'echo "init"; exec "$@"', "--"],
    )

    run_kwargs = manager.client.containers.run_kwargs  # type: ignore[union-attr]
    assert run_kwargs is not None
    assert run_kwargs["entrypoint"] == ["/bin/sh", "-lc", 'echo "init"; exec "$@"', "--"]


def test_run_agent_publishes_ports(tmp_path: Path) -> None:
    class _FakeContainers:
        def __init__(self) -> None:
            self.run_kwargs: dict | None = None

        def run(self, **kwargs):
            self.run_kwargs = kwargs
            return {"id": "agent"}

    class _FakeClient:
        def __init__(self) -> None:
            self.containers = _FakeContainers()

    manager = object.__new__(DockerManager)
    manager.client = _FakeClient()  # type: ignore[assignment]

    workspace = tmp_path / "workspace"
    config_dir = tmp_path / "agents" / "codex"
    workspace.mkdir(parents=True, exist_ok=True)
    config_dir.mkdir(parents=True, exist_ok=True)

    manager.run_agent(
        agent="codex",
        image="vibepod/codex:latest",
        workspace=workspace,
        config_dir=config_dir,
        config_mount_path="/config",
        env={},
        command=["codex", "login"],
        auto_remove=True,
        name=None,
        version="0.2.1",
        network="vibepod-network",
        ports={"1456/tcp": 1455},
    )

    run_kwargs = manager.client.containers.run_kwargs  # type: ignore[union-attr]
    assert run_kwargs is not None
    # published callback forwarder, still on the user-defined network
    assert run_kwargs["ports"] == {"1456/tcp": 1455}
    assert run_kwargs["network"] == "vibepod-network"


class _KeepIdApi:
    def __init__(self) -> None:
        self.host_config_kwargs: dict | None = None
        self.host_config: dict | None = None
        self.create_kwargs: dict | None = None
        self.started: str | None = None

    def create_host_config(self, **kwargs):
        self.host_config_kwargs = kwargs
        self.host_config = {"Binds": kwargs["binds"], "AutoRemove": kwargs["auto_remove"]}
        return self.host_config

    def create_container(self, **kwargs):
        self.create_kwargs = kwargs
        return {"Id": "agent123"}

    def start(self, container_id: str) -> None:
        self.started = container_id


class _KeepIdContainers:
    def __init__(self) -> None:
        self.run_called = False

    def run(self, **kwargs):
        del kwargs
        self.run_called = True
        return {"id": "agent"}

    def get(self, container_id: str):
        return {"id": container_id}


class _KeepIdClient:
    def __init__(self) -> None:
        self.api = _KeepIdApi()
        self.containers = _KeepIdContainers()


class _EngineClient:
    def __init__(self, info: dict, version: dict) -> None:
        self.info_calls = 0
        self.version_calls = 0
        self._info = info
        self._version = version

    def info(self) -> dict:
        self.info_calls += 1
        return self._info

    def version(self) -> dict:
        self.version_calls += 1
        return self._version


def test_run_agent_uses_low_level_api_for_podman_keep_id(tmp_path: Path) -> None:
    client = _KeepIdClient()
    manager = object.__new__(DockerManager)
    manager.client = client  # type: ignore[assignment]

    workspace = tmp_path / "workspace"
    config_dir = tmp_path / "agents" / "pi"
    workspace.mkdir(parents=True, exist_ok=True)
    config_dir.mkdir(parents=True, exist_ok=True)

    container = manager.run_agent(
        agent="pi",
        image="vibepod/pi:latest",
        workspace=workspace,
        config_dir=config_dir,
        config_mount_path="/config",
        env={"USER_UID": "0"},
        command=["pi"],
        auto_remove=True,
        name="vibepod-pi-test",
        version="0.14.0",
        network="vibepod-network",
        ports={"1456/tcp": 1455, "6000/udp": ["6000"], "9000": [None]},
        extra_volumes=[(str(config_dir / "extra"), "/extra", "ro")],
        platform="linux/amd64",
        user="1000:1000",
        entrypoint=["/entrypoint.sh"],
        userns_mode="keep-id",
    )

    assert container == {"id": "agent123"}
    assert client.containers.run_called is False
    assert client.api.started == "agent123"
    assert client.api.host_config_kwargs == {
        "binds": [
            f"{workspace}:/workspace:rw",
            f"{config_dir}:/config:rw",
            f"{config_dir / 'extra'}:/extra:ro",
        ],
        "auto_remove": True,
        "network_mode": "vibepod-network",
        "port_bindings": {"1456/tcp": 1455, "6000/udp": ["6000"], "9000": [None]},
        "extra_hosts": {"host.docker.internal": "host-gateway"},
    }
    assert client.api.host_config is not None
    assert client.api.host_config["UsernsMode"] == "keep-id"
    assert client.api.create_kwargs is not None
    assert client.api.create_kwargs["image"] == "vibepod/pi:latest"
    assert client.api.create_kwargs["name"] == "vibepod-pi-test"
    assert client.api.create_kwargs["command"] == ["pi"]
    assert client.api.create_kwargs["labels"]["vibepod.agent"] == "pi"
    assert client.api.create_kwargs["environment"] == {"USER_UID": "0"}
    assert client.api.create_kwargs["working_dir"] == "/workspace"
    # (port, proto) tuples: raw "1456/tcp" strings would be re-suffixed by
    # docker-py's exposed-port normalization into "1456/tcp/tcp".
    assert client.api.create_kwargs["ports"] == [("1456", "tcp"), ("6000", "udp"), ("9000",)]
    assert client.api.create_kwargs["platform"] == "linux/amd64"
    assert client.api.create_kwargs["user"] == "1000:1000"
    assert client.api.create_kwargs["entrypoint"] == ["/entrypoint.sh"]


class _PortCapturingManager:
    """DockerManager stub that records run_agent kwargs for `vp run` wiring tests."""

    def __init__(self) -> None:
        self.run_kwargs: dict | None = None

    def ensure_network(self, name: str) -> None:
        pass

    def networks_with_running_containers(self) -> list[str]:
        return []

    def attach_interactive(self, container, logger=None):  # type: ignore[no-untyped-def]
        return getattr(self, "attach_tail", b"")

    def is_rootless_podman(self) -> bool:
        return False

    def pull_image(self, image: str, auto_clean: bool = False) -> None:
        pass

    def pull_if_newer(self, image: str, auto_clean: bool = False) -> None:
        pass

    def ensure_proxy(self, **kwargs) -> None:
        pass

    def resolve_launch_command(self, image: str, command: list[str] | None) -> list[str]:
        return command or []

    def run_agent(self, **kwargs):
        self.run_kwargs = kwargs
        return type(
            "_Container",
            (),
            {
                "id": "cid123456789012",
                "name": kwargs.get("name") or "vibepod-claude-abcdef",
                "status": "running",
                "attrs": {"NetworkSettings": {"Networks": {}}},
                "reload": lambda self: None,
                "labels": {},
                "logs": lambda self, **kw: b"",
            },
        )()


def _ports_config(agent: str, ports) -> dict:
    agent_cfg: dict = {"env": {}, "init": []}
    if ports is not None:
        agent_cfg["ports"] = ports
    return {
        "default_agent": "claude",
        "auto_pull": False,
        "auto_remove": True,
        "network": "vibepod-network",
        "agents": {agent: agent_cfg},
        "proxy": {"enabled": False, "strict": False},
        "logging": {"enabled": False},
    }


@pytest.fixture
def _tmp_config_root(monkeypatch, tmp_path):
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path / "config"))
    return tmp_path


def test_run_publishes_configured_ports(monkeypatch, _tmp_config_root) -> None:
    workspace = _tmp_config_root / "workspace"
    workspace.mkdir()
    stub = _PortCapturingManager()
    monkeypatch.setattr(
        run_cmd,
        "get_config",
        lambda: _ports_config("claude", ["8000:8000", "6000:6000/udp"]),
    )
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)

    result = CliRunner().invoke(app, ["run", "claude", "-w", str(workspace), "--detach"])

    assert result.exit_code == 0, result.output
    assert stub.run_kwargs is not None
    assert stub.run_kwargs["ports"] == {"8000": ["8000"], "6000/udp": ["6000"]}


def test_run_without_configured_ports_publishes_none(monkeypatch, _tmp_config_root) -> None:
    workspace = _tmp_config_root / "workspace"
    workspace.mkdir()
    stub = _PortCapturingManager()
    monkeypatch.setattr(run_cmd, "get_config", lambda: _ports_config("claude", None))
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)

    result = CliRunner().invoke(app, ["run", "claude", "-w", str(workspace), "--detach"])

    assert result.exit_code == 0, result.output
    assert stub.run_kwargs is not None
    assert stub.run_kwargs["ports"] is None


@pytest.mark.parametrize("invocation", [["run", "cline"], ["cl"]])
@pytest.mark.parametrize("ikwid", [False, True])
def test_cline_launch_preserves_state_and_forwards_arguments(
    monkeypatch,
    _tmp_config_root,
    invocation,
    ikwid,
) -> None:
    """Both entry points launch Cline with persisted HOME and intact arguments."""
    workspace = _tmp_config_root / "workspace"
    workspace.mkdir()
    stub = _PortCapturingManager()
    monkeypatch.setattr(run_cmd, "get_config", lambda: _ports_config("cline", None))
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)

    result = CliRunner().invoke(
        app,
        [
            *invocation,
            "-w",
            str(workspace),
            "--detach",
            *(["--ikwid"] if ikwid else []),
            "--",
            "--id",
            "session-123",
        ],
    )

    assert result.exit_code == 0, result.output
    assert stub.run_kwargs is not None
    assert stub.run_kwargs["command"] == [
        "cline",
        *(["--auto-approve", "true"] if ikwid else []),
        "--id",
        "session-123",
    ]
    assert stub.run_kwargs["config_mount_path"] == "/config"
    assert Path(stub.run_kwargs["config_dir"]) == _tmp_config_root / "config" / "agents" / "cline"
    assert stub.run_kwargs["env"]["HOME"] == "/config"


@pytest.mark.parametrize("invocation", [["run", "cursor"], ["cu"]])
@pytest.mark.parametrize("ikwid", [False, True])
def test_cursor_launch_preserves_state_and_forwards_arguments(
    monkeypatch,
    _tmp_config_root,
    invocation,
    ikwid,
) -> None:
    """Both entry points launch Cursor with persisted HOME and intact arguments."""
    workspace = _tmp_config_root / "workspace"
    workspace.mkdir()
    stub = _PortCapturingManager()
    monkeypatch.setattr(run_cmd, "get_config", lambda: _ports_config("cursor", None))
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)

    result = CliRunner().invoke(
        app,
        [
            *invocation,
            "-w",
            str(workspace),
            "--detach",
            *(["--ikwid"] if ikwid else []),
            "--",
            "--resume",
            "chat-123",
        ],
    )

    assert result.exit_code == 0, result.output
    assert stub.run_kwargs is not None
    assert stub.run_kwargs["command"] == [
        "cursor-agent",
        *(["--force"] if ikwid else []),
        "--resume",
        "chat-123",
    ]
    assert stub.run_kwargs["config_mount_path"] == "/config"
    assert Path(stub.run_kwargs["config_dir"]) == _tmp_config_root / "config" / "agents" / "cursor"
    assert stub.run_kwargs["env"]["HOME"] == "/config"
    assert stub.run_kwargs["env"]["NODE_USE_ENV_PROXY"] == "1"


@pytest.mark.parametrize("invocation", [["run", "warp"], ["w"]])
@pytest.mark.parametrize("ikwid", [False, True])
def test_warp_launch_preserves_state_and_forwards_arguments(
    monkeypatch,
    _tmp_config_root,
    invocation,
    ikwid,
) -> None:
    """Both entry points launch Warp with persisted HOME and intact arguments."""
    workspace = _tmp_config_root / "workspace"
    workspace.mkdir()
    stub = _PortCapturingManager()
    monkeypatch.setattr(run_cmd, "get_config", lambda: _ports_config("warp", None))
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)

    result = CliRunner().invoke(
        app,
        [
            *invocation,
            "-w",
            str(workspace),
            "--detach",
            *(["--ikwid"] if ikwid else []),
            "--",
            "--resume",
            "conversation-123",
        ],
    )

    assert result.exit_code == 0, result.output
    assert stub.run_kwargs is not None
    assert stub.run_kwargs["command"] == [
        "warp",
        *(["--auto-approve"] if ikwid else []),
        "--resume",
        "conversation-123",
    ]
    assert stub.run_kwargs["config_mount_path"] == "/config"
    assert Path(stub.run_kwargs["config_dir"]) == _tmp_config_root / "config" / "agents" / "warp"
    assert stub.run_kwargs["env"]["HOME"] == "/config"
    # The image's baked-in build must not be shadowed by a self-update staged
    # on the persisted mount.
    assert stub.run_kwargs["env"]["WARP_TUI_DISABLE_AUTOUPDATE"] == "1"


def test_warp_acp_is_rejected(monkeypatch, _tmp_config_root) -> None:
    """Warp ships no Agent Client Protocol server, so --acp must abort."""
    workspace = _tmp_config_root / "workspace"
    workspace.mkdir()
    stub = _PortCapturingManager()
    monkeypatch.setattr(run_cmd, "get_config", lambda: _ports_config("warp", None))
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)

    result = CliRunner().invoke(app, ["run", "warp", "-w", str(workspace), "--acp"])

    assert result.exit_code != 0
    assert stub.run_kwargs is None


def test_run_codex_oauth_ports_merge_with_configured_ports(monkeypatch, _tmp_config_root) -> None:
    workspace = _tmp_config_root / "workspace"
    workspace.mkdir()
    stub = _PortCapturingManager()
    monkeypatch.setattr(run_cmd, "get_config", lambda: _ports_config("codex", ["8000:8000"]))
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)

    result = CliRunner().invoke(
        app,
        ["run", "codex", "-w", str(workspace), "--detach", "login"],
    )

    assert result.exit_code == 0, result.output
    assert stub.run_kwargs is not None
    assert stub.run_kwargs["ports"] == {
        "8000": ["8000"],
        f"{run_cmd.CODEX_OAUTH_FORWARD_PORT}/tcp": run_cmd.CODEX_OAUTH_CALLBACK_PORT,
    }


def test_run_rejects_invalid_configured_ports(monkeypatch, _tmp_config_root) -> None:
    workspace = _tmp_config_root / "workspace"
    workspace.mkdir()
    stub = _PortCapturingManager()
    monkeypatch.setattr(run_cmd, "get_config", lambda: _ports_config("claude", ["not-a-port"]))
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)

    result = CliRunner().invoke(app, ["run", "claude", "-w", str(workspace), "--detach"])

    assert result.exit_code != 0
    assert "agents.claude.ports" in result.output
    assert stub.run_kwargs is None


def test_run_publish_flag_replaces_configured_ports(monkeypatch, _tmp_config_root) -> None:
    workspace = _tmp_config_root / "workspace"
    workspace.mkdir()
    stub = _PortCapturingManager()
    monkeypatch.setattr(run_cmd, "get_config", lambda: _ports_config("claude", ["8000:8000"]))
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)

    result = CliRunner().invoke(
        app,
        [
            "run",
            "claude",
            "-w",
            str(workspace),
            "--detach",
            "-p",
            "127.0.0.1:3090:3081",
            "-p",
            "6000:6000/udp",
        ],
    )

    assert result.exit_code == 0, result.output
    assert stub.run_kwargs is not None
    assert stub.run_kwargs["ports"] == {
        "3081": [("127.0.0.1", "3090")],
        "6000/udp": ["6000"],
    }


def test_run_publish_flag_bypasses_invalid_configured_ports(
    monkeypatch,
    _tmp_config_root,
) -> None:
    """A valid --publish override must not evaluate a malformed config list it replaces."""
    workspace = _tmp_config_root / "workspace"
    workspace.mkdir()
    stub = _PortCapturingManager()
    monkeypatch.setattr(run_cmd, "get_config", lambda: _ports_config("claude", ["not-a-port"]))
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)

    result = CliRunner().invoke(
        app,
        ["run", "claude", "-w", str(workspace), "--detach", "-p", "8000:8000"],
    )

    assert result.exit_code == 0, result.output
    assert stub.run_kwargs is not None
    assert stub.run_kwargs["ports"] == {"8000": ["8000"]}


def test_run_publish_flag_rejects_invalid_entry(monkeypatch, _tmp_config_root) -> None:
    workspace = _tmp_config_root / "workspace"
    workspace.mkdir()
    stub = _PortCapturingManager()
    monkeypatch.setattr(run_cmd, "get_config", lambda: _ports_config("claude", None))
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)

    result = CliRunner().invoke(
        app,
        ["run", "claude", "-w", str(workspace), "--detach", "-p", "70000:80"],
    )

    assert result.exit_code != 0
    # Rich's option highlighter may inject color escapes inside "--publish"
    # (e.g. on CI, where color is forced), so match on the de-styled text.
    plain_output = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    assert "--publish" in plain_output
    assert stub.run_kwargs is None


@pytest.mark.skipif(os.name == "nt", reason="same-path shorthand needs an absolute POSIX host path")
def test_parse_volume_same_path_shorthand(tmp_path: Path) -> None:
    host = tmp_path / "data"
    host.mkdir()
    link = tmp_path / "link"
    link.symlink_to(host, target_is_directory=True)
    for path in (host, link):
        assert (
            launch.parse_volume_specs([str(path)], source="--volume", base_dir=tmp_path)
            == launch.parse_volume_specs([f"{path}:{path}"], source="--volume", base_dir=tmp_path)
            == [(str(host), str(path), "rw")]
        )


@pytest.mark.parametrize("entry", ["data", "./data", "~/data", "", "/", "/data:", "/a:/b:rw:ro"])
def test_parse_volume_rejects_invalid_shorthand(tmp_path: Path, entry: str) -> None:
    with pytest.raises(typer.BadParameter, match=r"Invalid --volume\[1\]"):
        launch.parse_volume_specs([entry], source="--volume", base_dir=tmp_path)


def test_agent_custom_volumes_empty_config(tmp_path: Path) -> None:
    for cfg in ({}, {"volumes": None}, {"volumes": []}):
        assert launch.agent_custom_volumes("claude", cfg, base_dir=tmp_path) == []


def test_agent_custom_volumes_parses_paths_and_named_volumes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    (home / "notes").mkdir(parents=True)
    (tmp_path / "data").mkdir()
    monkeypatch.setenv("HOME", str(home))
    # Windows expands `~` from USERPROFILE and ignores HOME.
    monkeypatch.setenv("USERPROFILE", str(home))

    volumes = launch.agent_custom_volumes(
        "claude",
        {
            "volumes": [
                f"{tmp_path / 'data'}:/data",
                "~/notes:/notes:ro",
                "./data:/rel/:rw,z",
                "pgdata:/var/lib/postgresql/data",
            ],
        },
        base_dir=tmp_path,
    )

    assert volumes == [
        (str(tmp_path / "data"), "/data", "rw"),
        (str(home / "notes"), "/notes", "ro"),
        (str(tmp_path / "data"), "/rel", "rw,z"),
        ("pgdata", "/var/lib/postgresql/data", "rw"),
    ]
    assert launch.agent_custom_volumes(
        "claude",
        {"volumes": "cache:/cache"},
        base_dir=tmp_path,
    ) == [
        ("cache", "/cache", "rw"),
    ]


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        ("data", r"shorthand requires an absolute POSIX host path"),
        ("a:b:c:d", r"SOURCE:TARGET"),
        ("cache:relative", r"must be absolute"),
        ("cache:/", r"container root"),
        ("cache:/data:rx", r"mode must be"),
        ("cache:/data:ro,rw", r"mode must be"),
        ("./missing:/data", r"does not exist"),
        ("bad name:/data", r"host path or a Docker named volume"),
    ],
)
def test_agent_custom_volumes_rejects_invalid_entries(
    tmp_path: Path,
    entry: str,
    message: str,
) -> None:
    with pytest.raises(typer.BadParameter, match=rf"agents\.claude\.volumes\[1\].*{message}"):
        launch.agent_custom_volumes("claude", {"volumes": [entry]}, base_dir=tmp_path)


def test_agent_custom_volumes_rejects_non_string_values(tmp_path: Path) -> None:
    with pytest.raises(typer.BadParameter, match=r"agents\.claude\.volumes\[2\]"):
        launch.agent_custom_volumes(
            "claude",
            {"volumes": ["cache:/a", {"src": "b"}]},
            base_dir=tmp_path,
        )
    with pytest.raises(typer.BadParameter, match=r"agents\.claude\.volumes value"):
        launch.agent_custom_volumes("claude", {"volumes": {"a": "/a"}}, base_dir=tmp_path)


@pytest.mark.skipif(os.name == "nt", reason="`c:/data` is a drive path on Windows hosts")
def test_agent_custom_volumes_one_letter_named_volume_off_windows(tmp_path: Path) -> None:
    assert launch.agent_custom_volumes("claude", {"volumes": ["c:/data"]}, base_dir=tmp_path) == [
        ("c", "/data", "rw"),
    ]


def test_agent_custom_volumes_drops_replaced_targets_without_resolving_them(
    tmp_path: Path,
) -> None:
    cfg = {"volumes": ["./missing:/b", "keep:/a", "gone:///c"]}

    assert launch.agent_custom_volumes(
        "claude",
        cfg,
        base_dir=tmp_path,
        replaced_targets=["/b", "/c"],
    ) == [("keep", "/a", "rw")]
    # Replaced entries are still syntax-checked.
    with pytest.raises(typer.BadParameter, match=r"mode must be"):
        launch.agent_custom_volumes(
            "claude",
            {"volumes": ["./missing:/b:bad"]},
            base_dir=tmp_path,
            replaced_targets=["/b"],
        )


def test_agent_custom_volumes_canonicalizes_leading_slashes(tmp_path: Path) -> None:
    assert launch.agent_custom_volumes(
        "claude",
        {"volumes": ["cache://workspace/", "data:///srv//x/../y"]},
        base_dir=tmp_path,
    ) == [("cache", "/workspace", "rw"), ("data", "/srv/y", "rw")]


def test_check_custom_volume_targets_rejects_collisions() -> None:
    launch.check_custom_volume_targets([("a", "/data", "rw")], ["/workspace"])
    with pytest.raises(typer.BadParameter, match=r"'/workspace' is already mounted"):
        launch.check_custom_volume_targets([("a", "/workspace", "rw")], ["/workspace"])
    with pytest.raises(typer.BadParameter, match=r"'/data' is mounted more than once"):
        launch.check_custom_volume_targets([("a", "/data", "rw"), ("b", "/data", "ro")], [])


def _volumes_config(volumes) -> dict:
    config = _ports_config("claude", None)
    config["agents"]["claude"]["volumes"] = volumes
    return config


def test_run_mounts_configured_and_flag_volumes(monkeypatch, _tmp_config_root) -> None:
    workspace = _tmp_config_root / "workspace"
    (workspace / "fixtures").mkdir(parents=True)
    shared = _tmp_config_root / "shared"
    shared.mkdir()
    stub = _PortCapturingManager()
    monkeypatch.setattr(
        run_cmd,
        "get_config",
        lambda: _volumes_config(["./fixtures:/fixtures:ro", "cache:/cache"]),
    )
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)
    monkeypatch.chdir(_tmp_config_root)

    result = CliRunner().invoke(
        app,
        [
            "run",
            "claude",
            "-w",
            str(workspace),
            "--detach",
            "-v",
            "./shared:/shared",
            "--volume",
            "other-cache:/cache:ro",
        ],
    )

    assert result.exit_code == 0, result.output
    assert stub.run_kwargs is not None
    custom = [
        vol
        for vol in stub.run_kwargs["extra_volumes"]
        if vol[1] in {"/fixtures", "/cache", "/shared"}
    ]
    # Config paths resolve against the workspace, flag paths against the cwd;
    # the flag's /cache entry replaces the configured one.
    assert custom == [
        (str(workspace / "fixtures"), "/fixtures", "ro"),
        (str(shared), "/shared", "rw"),
        ("other-cache", "/cache", "ro"),
    ]


@pytest.mark.parametrize("target", ["/workspace", "//workspace", "/workspace/"])
def test_run_rejects_volume_over_managed_mount(monkeypatch, _tmp_config_root, target) -> None:
    workspace = _tmp_config_root / "workspace"
    workspace.mkdir()
    stub = _PortCapturingManager()
    monkeypatch.setattr(run_cmd, "get_config", lambda: _volumes_config(None))
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)

    result = CliRunner().invoke(
        app,
        ["run", "claude", "-w", str(workspace), "--detach", "-v", f"cache:{target}"],
    )

    assert result.exit_code != 0
    assert "already mounted by VibePod" in result.output
    assert stub.run_kwargs is None


def test_run_volume_flag_replaces_configured_entry_with_missing_source(
    monkeypatch,
    _tmp_config_root,
) -> None:
    """A -v override must not resolve the host source of the entry it replaces."""
    workspace = _tmp_config_root / "workspace"
    workspace.mkdir()
    stub = _PortCapturingManager()
    monkeypatch.setattr(
        run_cmd,
        "get_config",
        lambda: _volumes_config(["./missing:/datasets", "cache:/cache"]),
    )
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)

    result = CliRunner().invoke(
        app,
        ["run", "claude", "-w", str(workspace), "--detach", "-v", "datasets://datasets/:ro"],
    )

    assert result.exit_code == 0, result.output
    assert stub.run_kwargs is not None
    custom = [vol for vol in stub.run_kwargs["extra_volumes"] if vol[1] in {"/datasets", "/cache"}]
    assert custom == [("cache", "/cache", "rw"), ("datasets", "/datasets", "ro")]


@pytest.mark.skipif(os.name == "nt", reason="same-path shorthand needs an absolute POSIX host path")
def test_run_same_path_volume_with_explicit_mapping(monkeypatch, _tmp_config_root) -> None:
    workspace = _tmp_config_root / "workspace"
    workspace.mkdir()
    shared = _tmp_config_root / "shared"
    shared.mkdir()
    stub = _PortCapturingManager()
    monkeypatch.setattr(run_cmd, "get_config", lambda: _volumes_config(None))
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)

    result = CliRunner().invoke(
        app,
        [
            "run",
            "claude",
            "-w",
            str(workspace),
            "--detach",
            "--volume",
            str(shared),
            "--volume",
            f"{workspace}:/explicit:ro",
        ],
    )

    assert result.exit_code == 0, result.output
    assert stub.run_kwargs is not None
    assert (str(shared), str(shared), "rw") in stub.run_kwargs["extra_volumes"]
    assert (str(workspace), "/explicit", "ro") in stub.run_kwargs["extra_volumes"]


@pytest.mark.parametrize("entry", ["data", "./data", "~/data", "/", "missing"])
def test_run_rejects_invalid_volume_shorthand(monkeypatch, _tmp_config_root, entry) -> None:
    workspace = _tmp_config_root / "workspace"
    workspace.mkdir()
    stub = _PortCapturingManager()
    monkeypatch.setattr(run_cmd, "get_config", lambda: _volumes_config(None))
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)
    if entry == "missing":
        entry = str(_tmp_config_root / "missing")

    result = CliRunner().invoke(
        app,
        ["run", "claude", "-w", str(workspace), "--detach", "--volume", entry],
    )

    assert result.exit_code != 0
    # Rich may color the error panel (e.g. on CI), so match on the de-styled text.
    plain_output = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    assert "Invalid --volume[1]" in plain_output
    assert stub.run_kwargs is None


def test_run_rejects_invalid_configured_volume(monkeypatch, _tmp_config_root) -> None:
    workspace = _tmp_config_root / "workspace"
    workspace.mkdir()
    stub = _PortCapturingManager()
    monkeypatch.setattr(run_cmd, "get_config", lambda: _volumes_config(["./missing:/data"]))
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)

    result = CliRunner().invoke(app, ["run", "claude", "-w", str(workspace), "--detach"])

    assert result.exit_code != 0
    assert "agents.claude.volumes" in result.output
    assert stub.run_kwargs is None


class _NoSocketMountManager(_PortCapturingManager):
    """Engine that cannot bind-mount a host unix socket (any engine off Linux)."""

    def supports_host_socket_mounts(self) -> bool:
        return False


def _run_in_herdr_pane(monkeypatch, workspace: Path, stub) -> dict:
    """Invoke `vp run` as if inside a herdr pane, returning the wiring calls."""
    calls: dict = {}

    def _fake_apply(agent, config_dir, config, *, no_herdr, mount_socket=True):
        calls["mount_socket"] = mount_socket
        # what apply_herdr_if_enabled returns when the socket cannot be mounted
        return ([], {}) if not mount_socket else ([("/s.sock", "/herdr/herdr.sock", "rw")], {})

    monkeypatch.setenv("HERDR_PANE_ID", "pane-1")
    monkeypatch.setattr(run_cmd, "_reexec_with_herdr_hint", lambda *a, **kw: None)
    monkeypatch.setattr(run_cmd, "_herdr_pane_reporting_enabled", lambda *a, **kw: True)
    monkeypatch.setattr(run_cmd, "_apply_herdr_if_enabled", _fake_apply)
    monkeypatch.setattr(
        run_cmd,
        "_report_herdr_metadata",
        lambda agent: calls.setdefault("reported", agent),
    )
    monkeypatch.setattr(run_cmd, "get_config", lambda: _ports_config("claude", None))
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)

    result = CliRunner().invoke(app, ["run", "claude", "-w", str(workspace), "--detach"])
    assert result.exit_code == 0, result.output
    return calls


def test_run_skips_herdr_socket_mount_on_vm_backed_engine(
    monkeypatch,
    _tmp_config_root,
) -> None:
    workspace = _tmp_config_root / "workspace"
    workspace.mkdir()
    stub = _NoSocketMountManager()

    calls = _run_in_herdr_pane(monkeypatch, workspace, stub)

    assert calls["mount_socket"] is False
    assert stub.run_kwargs is not None
    assert all(dest != "/herdr/herdr.sock" for _, dest, _ in stub.run_kwargs["extra_volumes"])
    # host-side pane identity survives: it never goes through the container
    assert calls["reported"] == "claude"
    assert stub.run_kwargs["extra_labels"]["vibepod.herdr.pane"] == "pane-1"


def test_run_mounts_herdr_socket_on_native_engine(monkeypatch, _tmp_config_root) -> None:
    workspace = _tmp_config_root / "workspace"
    workspace.mkdir()
    stub = _PortCapturingManager()

    calls = _run_in_herdr_pane(monkeypatch, workspace, stub)

    assert calls["mount_socket"] is True
    assert stub.run_kwargs is not None
    assert any(dest == "/herdr/herdr.sock" for _, dest, _ in stub.run_kwargs["extra_volumes"])


def test_run_agent_is_rootless_podman_detects_podman_engine() -> None:
    client = _EngineClient(
        {"Rootless": True, "SecurityOptions": ["name=rootless"]},
        {"Components": [{"Name": "Podman Engine", "Version": "5.7.0"}]},
    )
    manager = object.__new__(DockerManager)
    manager.client = client  # type: ignore[assignment]

    assert manager.is_rootless_podman() is True
    assert manager.is_rootless_podman() is True
    assert client.info_calls == 1
    assert client.version_calls == 1


@pytest.mark.parametrize(
    ("info", "version"),
    [
        (
            {"Rootless": True, "SecurityOptions": ["name=rootless"]},
            {"Components": [{"Name": "Docker Engine"}]},
        ),
        (
            {"Rootless": False, "SecurityOptions": []},
            {"Components": [{"Name": "Podman Engine"}]},
        ),
    ],
)
def test_run_agent_is_rootless_podman_requires_rootless_podman_evidence(
    info: dict,
    version: dict,
) -> None:
    client = _EngineClient(info, version)
    manager = object.__new__(DockerManager)
    manager.client = client  # type: ignore[assignment]

    assert manager.is_rootless_podman() is False


@pytest.mark.parametrize(
    ("platform", "version", "expected"),
    [
        # Every engine off Linux is VM-backed: host paths arrive over a file
        # share that cannot carry the herdr socket (issues #170 and #203).
        ("darwin", {"Components": [{"Name": "Podman Engine"}]}, False),
        ("win32", {"Components": [{"Name": "Podman Engine"}]}, False),
        ("darwin", {"Components": [{"Name": "Docker Engine"}]}, False),
        ("win32", {"Components": [{"Name": "Docker Engine"}]}, False),
        ("linux", {"Components": [{"Name": "Podman Engine"}]}, True),
        ("linux", {"Components": [{"Name": "Docker Engine"}]}, True),
    ],
)
def test_supports_host_socket_mounts(
    monkeypatch,
    platform: str,
    version: dict,
    expected: bool,
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    manager = object.__new__(DockerManager)
    manager.client = _EngineClient({}, version)  # type: ignore[assignment]

    assert manager.supports_host_socket_mounts() is expected


def test_run_agent_is_rootless_podman_treats_sdk_failures_as_false() -> None:
    class _MissingVersionClient:
        def info(self) -> dict:
            return {"Rootless": True, "SecurityOptions": ["name=rootless"]}

    manager = object.__new__(DockerManager)
    manager.client = _MissingVersionClient()  # type: ignore[assignment]

    assert manager.is_rootless_podman() is False


def test_is_codex_oauth_login_detection() -> None:
    assert run_cmd._is_codex_oauth_login("codex", ["login"]) is True
    # device-code and api-key flows don't use the localhost:1455 callback
    assert run_cmd._is_codex_oauth_login("codex", ["login", "--device-auth"]) is False
    assert run_cmd._is_codex_oauth_login("codex", ["login", "--device-auth=true"]) is False
    assert run_cmd._is_codex_oauth_login("codex", ["login", "--with-api-key"]) is False
    assert run_cmd._is_codex_oauth_login("codex", ["login", "--with-api-key=secret"]) is False
    # global options, with or without a separate value, may precede the subcommand
    assert run_cmd._is_codex_oauth_login("codex", ["-c", "a=b", "login"]) is True
    assert run_cmd._is_codex_oauth_login("codex", ["--search", "login"]) is True
    assert run_cmd._is_codex_oauth_login("codex", ["login", "-c", "a=b"]) is True
    # "login" that is not the subcommand, and login invocations without a callback
    assert run_cmd._is_codex_oauth_login("codex", ["exec", "login"]) is False
    assert run_cmd._is_codex_oauth_login("codex", ["mcp", "login", "server"]) is False
    assert run_cmd._is_codex_oauth_login("codex", ["-m", "login"]) is False
    assert run_cmd._is_codex_oauth_login("codex", ["login", "status"]) is False
    assert run_cmd._is_codex_oauth_login("codex", ["login", "--help"]) is False
    # non-login codex invocations and other agents stay on the normal path
    assert run_cmd._is_codex_oauth_login("codex", []) is False
    assert run_cmd._is_codex_oauth_login("claude", ["login"]) is False


def test_x11_volumes_and_env_returns_socket_and_display() -> None:
    volumes, env = run_cmd._x11_volumes_and_env(":0")
    assert ("/tmp/.X11-unix", "/tmp/.X11-unix", "rw") in volumes
    assert env == {"DISPLAY": ":0"}


def test_x11_volumes_and_env_mounts_xauth_file(tmp_path: Path) -> None:
    """When an auth file is prepared, it is mounted read-only and XAUTHORITY is set."""
    auth_file = tmp_path / "Xauthority"
    auth_file.write_bytes(b"cookie")

    volumes, env = run_cmd._x11_volumes_and_env(":0", auth_file)

    assert (str(auth_file), launch.X11_CONTAINER_XAUTH_PATH, "ro") in volumes
    assert env["XAUTHORITY"] == launch.X11_CONTAINER_XAUTH_PATH
    assert env["DISPLAY"] == ":0"


def test_prepare_x11_auth_writes_wildcard_cookie(monkeypatch, tmp_path: Path) -> None:
    """Host cookies are rewritten to FamilyWild (ffff) so they match any hostname."""
    nlist_line = (
        "0100 0004 6d79686f7374 0001 30 0012 "
        "4d49542d4d414749432d434f4f4b49452d31 0010 deadbeefdeadbeef"
    )
    merged: dict = {}

    def fake_run(cmd, **kwargs):
        if "nlist" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=nlist_line + "\n", stderr="")
        if "nmerge" in cmd:
            merged["input"] = kwargs.get("input")
            merged["file"] = cmd[cmd.index("-f") + 1]
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(launch.shutil, "which", lambda name: "/usr/bin/xauth")
    monkeypatch.setattr(launch.subprocess, "run", fake_run)

    result = launch.prepare_x11_auth(":0", tmp_path)

    assert result == tmp_path / "Xauthority"
    assert merged["file"] == str(result)
    assert merged["input"].startswith("ffff ")
    assert merged["input"].strip().endswith("deadbeefdeadbeef")
    if os.name != "nt":  # POSIX file modes are not meaningful on Windows
        assert (result.stat().st_mode & 0o777) == 0o600


def test_prepare_x11_auth_returns_none_without_xauth_binary(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(launch.shutil, "which", lambda name: None)
    assert launch.prepare_x11_auth(":0", tmp_path) is None


def test_prepare_x11_auth_returns_none_on_empty_cookie_list(monkeypatch, tmp_path: Path) -> None:
    """No cookies for the display (e.g. xhost-only setups) → no auth file."""

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(launch.shutil, "which", lambda name: "/usr/bin/xauth")
    monkeypatch.setattr(launch.subprocess, "run", fake_run)

    assert launch.prepare_x11_auth(":0", tmp_path) is None


def test_x11_volumes_and_env_preserves_display_value() -> None:
    volumes, env = run_cmd._x11_volumes_and_env(":1")
    assert env["DISPLAY"] == ":1"


def test_paste_images_flag_adds_x11_volumes_and_env(monkeypatch, tmp_path: Path) -> None:
    """--paste-images injects the X11 socket and DISPLAY into the container."""
    captured: dict = {}

    class _CapturingDockerManager:
        def ensure_network(self, name: str) -> None:
            pass

        def networks_with_running_containers(self) -> list[str]:
            return []

        def pull_image(self, image: str, auto_clean: bool = False) -> None:
            pass

        def ensure_proxy(self, **kwargs) -> None:  # type: ignore[no-untyped-def]
            pass

        def run_agent(self, **kwargs) -> object:  # type: ignore[no-untyped-def]
            captured.update(kwargs)
            container = type(
                "_Container",
                (),
                {
                    "name": "vibepod-claude-test",
                    "id": "abc123",
                    "status": "running",
                    "attrs": {"NetworkSettings": {"Networks": {}}},
                    "reload": lambda self: None,
                    "labels": {},
                    "logs": lambda self, **kw: b"",
                },
            )()
            return container

    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())
    monkeypatch.setattr(run_cmd, "DockerManager", _CapturingDockerManager)

    run_cmd.run(agent="claude", workspace=tmp_path, detach=True, paste_images=True)

    assert ("/tmp/.X11-unix", "/tmp/.X11-unix", "rw") in captured.get(
        "extra_volumes",
        [],
    ), f"X11 socket not found in extra_volumes: {captured.get('extra_volumes')}"


def test_paste_images_flag_mounts_xauth_cookie(monkeypatch, tmp_path: Path) -> None:
    """--paste-images prepares an auth cookie and passes XAUTHORITY to the container."""
    captured: dict = {}

    class _CapturingDockerManager:
        def ensure_network(self, name: str) -> None:
            pass

        def networks_with_running_containers(self) -> list[str]:
            return []

        def pull_image(self, image: str) -> None:
            pass

        def ensure_proxy(self, **kwargs) -> None:  # type: ignore[no-untyped-def]
            pass

        def run_agent(self, **kwargs) -> object:  # type: ignore[no-untyped-def]
            captured.update(kwargs)
            container = type(
                "_Container",
                (),
                {
                    "name": "vibepod-claude-test",
                    "id": "abc123",
                    "status": "running",
                    "attrs": {"NetworkSettings": {"Networks": {}}},
                    "reload": lambda self: None,
                    "labels": {},
                    "logs": lambda self, **kw: b"",
                },
            )()
            return container

    auth_file = tmp_path / "Xauthority"
    auth_file.write_bytes(b"cookie")

    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())
    monkeypatch.setattr(run_cmd, "DockerManager", _CapturingDockerManager)
    monkeypatch.setattr(run_cmd, "_prepare_x11_auth", lambda display, config_dir: auth_file)

    run_cmd.run(agent="claude", workspace=tmp_path, detach=True, paste_images=True)

    assert (str(auth_file), launch.X11_CONTAINER_XAUTH_PATH, "ro") in captured.get(
        "extra_volumes",
        [],
    ), f"Xauthority mount not found in extra_volumes: {captured.get('extra_volumes')}"
    assert captured.get("env", {}).get("XAUTHORITY") == launch.X11_CONTAINER_XAUTH_PATH


def test_paste_images_flag_warns_when_display_not_set(monkeypatch, tmp_path: Path) -> None:
    """--paste-images warns and skips X11 when DISPLAY is unset."""
    captured: dict = {}

    class _CapturingDockerManager:
        def ensure_network(self, name: str) -> None:
            pass

        def networks_with_running_containers(self) -> list[str]:
            return []

        def pull_image(self, image: str, auto_clean: bool = False) -> None:
            pass

        def ensure_proxy(self, **kwargs) -> None:  # type: ignore[no-untyped-def]
            pass

        def run_agent(self, **kwargs) -> object:  # type: ignore[no-untyped-def]
            captured.update(kwargs)
            container = type(
                "_Container",
                (),
                {
                    "name": "vibepod-claude-test",
                    "id": "abc123",
                    "status": "running",
                    "attrs": {"NetworkSettings": {"Networks": {}}},
                    "reload": lambda self: None,
                    "labels": {},
                    "logs": lambda self, **kw: b"",
                },
            )()
            return container

    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())
    monkeypatch.setattr(run_cmd, "DockerManager", _CapturingDockerManager)

    run_cmd.run(agent="claude", workspace=tmp_path, detach=True, paste_images=True)

    x11_vols = [v for v in captured.get("extra_volumes", []) if "/tmp/.X11-unix" in str(v)]
    assert not x11_vols, "X11 socket should not be mounted when DISPLAY is unset"


def test_paste_images_false_does_not_add_x11(monkeypatch, tmp_path: Path) -> None:
    """Default (no --paste-images) does not inject X11 socket."""
    captured: dict = {}

    class _CapturingDockerManager:
        def ensure_network(self, name: str) -> None:
            pass

        def networks_with_running_containers(self) -> list[str]:
            return []

        def pull_image(self, image: str, auto_clean: bool = False) -> None:
            pass

        def ensure_proxy(self, **kwargs) -> None:  # type: ignore[no-untyped-def]
            pass

        def run_agent(self, **kwargs) -> object:  # type: ignore[no-untyped-def]
            captured.update(kwargs)
            container = type(
                "_Container",
                (),
                {
                    "name": "vibepod-claude-test",
                    "id": "abc123",
                    "status": "running",
                    "attrs": {"NetworkSettings": {"Networks": {}}},
                    "reload": lambda self: None,
                    "labels": {},
                    "logs": lambda self, **kw: b"",
                },
            )()
            return container

    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())
    monkeypatch.setattr(run_cmd, "DockerManager", _CapturingDockerManager)

    run_cmd.run(agent="claude", workspace=tmp_path, detach=True, paste_images=False)

    x11_vols = [v for v in captured.get("extra_volumes", []) if "/tmp/.X11-unix" in str(v)]
    assert not x11_vols, "X11 socket should not be mounted when paste_images=False"


def test_agent_init_commands_from_list() -> None:
    commands = run_cmd._agent_init_commands("claude", {"init": ["apk add --no-cache ripgrep"]})
    assert commands == ["apk add --no-cache ripgrep"]


def test_agent_init_commands_from_string() -> None:
    commands = run_cmd._agent_init_commands("claude", {"init": "apk add --no-cache ripgrep"})
    assert commands == ["apk add --no-cache ripgrep"]


def test_agent_init_commands_invalid_type() -> None:
    with pytest.raises(typer.BadParameter):
        run_cmd._agent_init_commands("claude", {"init": {"run": "echo hi"}})


def test_agent_init_commands_invalid_item_type() -> None:
    with pytest.raises(typer.BadParameter):
        run_cmd._agent_init_commands("claude", {"init": ["echo hi", 123]})


def test_init_entrypoint_contains_commands() -> None:
    entrypoint = run_cmd._init_entrypoint(["apk add --no-cache ripgrep", "npm install -g cowsay"])
    assert entrypoint[:2] == ["/bin/sh", "-lc"]
    assert entrypoint[-1] == "--"
    script = entrypoint[2]
    assert "set -e" in script
    assert "apk add --no-cache ripgrep" in script
    assert "npm install -g cowsay" in script
    assert 'exec "$@"' in script


def test_resolve_launch_command_uses_image_defaults_when_no_override() -> None:
    class _FakeImage:
        attrs = {"Config": {"Entrypoint": ["/usr/local/bin/entry"], "Cmd": ["agent", "--help"]}}

    class _FakeImages:
        def get(self, image: str):
            assert image == "example/image:latest"
            return _FakeImage()

    class _FakeClient:
        def __init__(self) -> None:
            self.images = _FakeImages()

    manager = object.__new__(DockerManager)
    manager.client = _FakeClient()  # type: ignore[assignment]

    launch = manager.resolve_launch_command("example/image:latest", None)
    assert launch == ["/usr/local/bin/entry", "agent", "--help"]


def test_resolve_launch_command_applies_override() -> None:
    class _FakeImage:
        attrs = {"Config": {"Entrypoint": ["/usr/local/bin/entry"], "Cmd": ["agent"]}}

    class _FakeImages:
        def get(self, image: str):
            assert image == "example/image:latest"
            return _FakeImage()

    class _FakeClient:
        def __init__(self) -> None:
            self.images = _FakeImages()

    manager = object.__new__(DockerManager)
    manager.client = _FakeClient()  # type: ignore[assignment]

    launch = manager.resolve_launch_command("example/image:latest", ["custom", "--version"])
    assert launch == ["/usr/local/bin/entry", "custom", "--version"]


def test_resolve_launch_command_requires_non_empty_process() -> None:
    class _FakeImage:
        attrs = {"Config": {}}

    class _FakeImages:
        def get(self, image: str):
            assert image == "example/image:latest"
            return _FakeImage()

    class _FakeClient:
        def __init__(self) -> None:
            self.images = _FakeImages()

    manager = object.__new__(DockerManager)
    manager.client = _FakeClient()  # type: ignore[assignment]

    with pytest.raises(DockerClientError):
        manager.resolve_launch_command("example/image:latest", None)


class _StubDockerManager:
    """Minimal DockerManager stub that records pull_image and run_agent calls."""

    def __init__(self, *, rootless_podman: bool = False) -> None:
        self.pulled: list[str] = []
        self.rootless_podman = rootless_podman
        self.run_kwargs: dict | None = None
        self._container = type(
            "_Container",
            (),
            {
                "name": "vibepod-claude-test",
                "id": "abc123",
                "status": "running",
                "attrs": {"NetworkSettings": {"Networks": {}}},
                "reload": lambda self: None,
                "labels": {},
                "logs": lambda self, **kw: b"",
            },
        )()

    def ensure_network(self, name: str) -> None:
        pass

    def is_rootless_podman(self) -> bool:
        return self.rootless_podman

    def pull_image(self, image: str, auto_clean: bool = False) -> None:
        self.pulled.append(image)

    def ensure_proxy(self, **kwargs) -> None:  # type: ignore[no-untyped-def]
        pass

    def run_agent(self, **kwargs) -> object:  # type: ignore[no-untyped-def]
        self.run_kwargs = kwargs
        return self._container

    def networks_with_running_containers(self) -> list[str]:
        return []

    def attach_interactive(self, container, logger=None):  # type: ignore[no-untyped-def]
        return getattr(self, "attach_tail", b"")


def _make_config(
    global_auto_pull: bool = False,
    agent_auto_pull: bool | None = None,
) -> dict:
    agent_cfg: dict = {"env": {}, "init": []}
    if agent_auto_pull is not None:
        agent_cfg["auto_pull"] = agent_auto_pull
    return {
        "default_agent": "claude",
        "auto_pull": global_auto_pull,
        "auto_remove": True,
        "network": "vibepod-network",
        "agents": {"claude": agent_cfg},
        "proxy": {"enabled": False, "strict": False},
        "logging": {"enabled": False},
    }


@pytest.mark.parametrize("agent", [agent for agent in SUPPORTED_AGENTS if agent != "hermes"])
def test_run_uses_keep_id_for_rootless_podman_agents(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    agent: str,
) -> None:
    stub = _StubDockerManager(rootless_podman=True)
    config = _make_config()
    config["agents"][agent] = {"env": {}, "init": []}
    monkeypatch.setattr(run_cmd, "get_config", lambda: config)
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)

    run_cmd.run(agent=agent, workspace=tmp_path, detach=True)

    assert stub.run_kwargs is not None
    env = stub.run_kwargs["env"]
    assert stub.run_kwargs["userns_mode"] == "keep-id"
    assert stub.run_kwargs["user"] is None
    assert env["USER_UID"] == "0"
    assert env["USER_GID"] == "0"


def test_hermes_maps_host_user_onto_runtime_user_on_rootless_podman(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    stub = _StubDockerManager(rootless_podman=True)
    config = _make_config()
    config["agents"]["hermes"] = {"env": {}, "init": []}
    monkeypatch.setattr(run_cmd, "get_config", lambda: config)
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)

    run_cmd.run(agent="hermes", workspace=tmp_path, detach=True)

    assert stub.run_kwargs is not None
    assert stub.run_kwargs["userns_mode"] == "keep-id:uid=10000,gid=10000"
    assert stub.run_kwargs["user"] == "0:0"
    # 0 is ignored by the image's UID hook, so the runtime user stays 10000.
    assert stub.run_kwargs["env"]["USER_UID"] == "0"
    assert stub.run_kwargs["env"]["USER_GID"] == "0"


@pytest.mark.parametrize(
    "override",
    ["HERMES_UID=1000", "PUID=1000", "HERMES_GID=1000", "PGID=1000"],
)
def test_hermes_rejects_conflicting_runtime_id_on_rootless_podman(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    override: str,
) -> None:
    stub = _StubDockerManager(rootless_podman=True)
    config = _make_config()
    config["agents"]["hermes"] = {"env": {}, "init": []}
    monkeypatch.setattr(run_cmd, "get_config", lambda: config)
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)
    monkeypatch.setattr(
        stub,
        "ensure_network",
        lambda name: pytest.fail("must reject before provisioning"),
    )

    with pytest.raises(typer.Exit) as exc:
        run_cmd.run(agent="hermes", workspace=tmp_path, detach=True, env=[override])

    assert exc.value.exit_code == 1
    assert stub.run_kwargs is None
    output = capsys.readouterr()
    assert override in output.out + output.err


@pytest.mark.parametrize(
    ("env", "conflicts"),
    [
        ({"HERMES_UID": ""}, []),
        ({"HERMES_UID": "", "PGID": ""}, []),
        ({"HERMES_UID": "10000", "PUID": "1000"}, []),
        ({"HERMES_UID": "", "PUID": "1000"}, ["PUID=1000"]),
        ({"HERMES_UID": "1000", "PUID": "10000"}, ["HERMES_UID=1000"]),
        ({"HERMES_UID": "1000", "HERMES_GID": "1000"}, ["HERMES_UID=1000", "HERMES_GID=1000"]),
    ],
)
def test_rootless_podman_identity_resolves_aliases_like_the_image(
    env: dict[str, str],
    conflicts: list[str],
) -> None:
    """The first non-empty of HERMES_UID/PUID (and HERMES_GID/PGID) wins, as in stage2-hook."""
    if not conflicts:
        assert rootless_podman_identity("hermes", env) == ("keep-id:uid=10000,gid=10000", "0:0")
        return
    with pytest.raises(ValueError) as exc:
        rootless_podman_identity("hermes", env)
    message = str(exc.value)
    assert all(conflict in message for conflict in conflicts)


def test_hermes_accepts_matching_runtime_id_on_rootless_podman(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    stub = _StubDockerManager(rootless_podman=True)
    config = _make_config()
    config["agents"]["hermes"] = {"env": {"PUID": "10000", "HERMES_GID": "10000"}, "init": []}
    monkeypatch.setattr(run_cmd, "get_config", lambda: config)
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)

    run_cmd.run(agent="hermes", workspace=tmp_path, detach=True)

    assert stub.run_kwargs is not None
    assert stub.run_kwargs["userns_mode"] == "keep-id:uid=10000,gid=10000"


def test_hermes_runtime_id_override_allowed_off_rootless_podman(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    stub = _StubDockerManager(rootless_podman=False)
    config = _make_config()
    config["agents"]["hermes"] = {"env": {}, "init": []}
    monkeypatch.setattr(run_cmd, "get_config", lambda: config)
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)

    run_cmd.run(agent="hermes", workspace=tmp_path, detach=True, env=["HERMES_UID=1000"])

    assert stub.run_kwargs is not None
    assert stub.run_kwargs["env"]["HERMES_UID"] == "1000"


def test_hermes_keeps_default_identity_off_rootless_podman(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    stub = _StubDockerManager(rootless_podman=False)
    config = _make_config()
    config["agents"]["hermes"] = {"env": {}, "init": []}
    monkeypatch.setattr(run_cmd, "get_config", lambda: config)
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)

    run_cmd.run(agent="hermes", workspace=tmp_path, detach=True)

    assert stub.run_kwargs is not None
    assert stub.run_kwargs["userns_mode"] is None
    assert stub.run_kwargs["user"] is None


def test_run_preserves_host_user_for_non_podman_vibe(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    stub = _StubDockerManager(rootless_podman=False)
    config = _make_config()
    config["agents"]["vibe"] = {"env": {}, "init": []}
    monkeypatch.setattr(run_cmd, "get_config", lambda: config)
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)
    monkeypatch.setattr(run_cmd.os, "getuid", lambda: 1234, raising=False)
    monkeypatch.setattr(run_cmd.os, "getgid", lambda: 5678, raising=False)

    run_cmd.run(agent="vibe", workspace=tmp_path, detach=True)

    assert stub.run_kwargs is not None
    env = stub.run_kwargs["env"]
    assert stub.run_kwargs["userns_mode"] is None
    assert stub.run_kwargs["user"] == "1234:5678"
    assert env["USER_UID"] == "1234"
    assert env["USER_GID"] == "5678"


def test_cli_run_forwards_extra_args_to_agent_command(monkeypatch, tmp_path: Path) -> None:
    """Extra args after -- are appended to the agent command as-is."""
    captured: dict = {}

    class _CapturingDockerManager:
        def ensure_network(self, name: str) -> None:
            pass

        def networks_with_running_containers(self) -> list[str]:
            return []

        def pull_image(self, image: str, auto_clean: bool = False) -> None:
            pass

        def ensure_proxy(self, **kwargs) -> None:  # type: ignore[no-untyped-def]
            pass

        def run_agent(self, **kwargs) -> object:  # type: ignore[no-untyped-def]
            captured.update(kwargs)
            container = type(
                "_Container",
                (),
                {
                    "name": "vibepod-claude-test",
                    "id": "abc123",
                    "status": "running",
                    "attrs": {"NetworkSettings": {"Networks": {}}},
                    "reload": lambda self: None,
                    "labels": {},
                    "logs": lambda self, **kw: b"",
                },
            )()
            return container

    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())
    monkeypatch.setattr(run_cmd, "DockerManager", _CapturingDockerManager)

    result = CliRunner().invoke(
        app,
        [
            "run",
            "-d",
            "-w",
            str(tmp_path),
            "claude",
            "--",
            "--model",
            "sonnet",
            "hello world",
        ],
    )

    assert result.exit_code == 0, result.output
    assert captured["command"] == ["claude", "--model", "sonnet", "hello world"]


def test_auto_pull_global_triggers_pull(monkeypatch, tmp_path: Path) -> None:
    """Global auto_pull=true causes image pull on run."""
    stub = _StubDockerManager()
    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config(global_auto_pull=True))
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)

    run_cmd.run(agent="claude", workspace=tmp_path, detach=True)
    assert len(stub.pulled) == 1


def test_auto_pull_global_false_skips_pull(monkeypatch, tmp_path: Path) -> None:
    """Global auto_pull=false skips image pull."""
    stub = _StubDockerManager()
    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config(global_auto_pull=False))
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)

    run_cmd.run(agent="claude", workspace=tmp_path, detach=True)
    assert stub.pulled == []


def test_auto_pull_per_agent_true_overrides_global_false(monkeypatch, tmp_path: Path) -> None:
    """Per-agent auto_pull=true overrides global auto_pull=false."""
    stub = _StubDockerManager()
    monkeypatch.setattr(
        run_cmd,
        "get_config",
        lambda: _make_config(global_auto_pull=False, agent_auto_pull=True),
    )
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)

    run_cmd.run(agent="claude", workspace=tmp_path, detach=True)
    assert len(stub.pulled) == 1


def test_auto_pull_per_agent_false_overrides_global_true(monkeypatch, tmp_path: Path) -> None:
    """Per-agent auto_pull=false overrides global auto_pull=true."""
    stub = _StubDockerManager()
    monkeypatch.setattr(
        run_cmd,
        "get_config",
        lambda: _make_config(global_auto_pull=True, agent_auto_pull=False),
    )
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)

    run_cmd.run(agent="claude", workspace=tmp_path, detach=True)
    assert stub.pulled == []


def test_auto_pull_cli_flag_overrides_config(monkeypatch, tmp_path: Path) -> None:
    """--pull flag forces pull even when config disables it."""
    stub = _StubDockerManager()
    monkeypatch.setattr(
        run_cmd,
        "get_config",
        lambda: _make_config(global_auto_pull=False, agent_auto_pull=False),
    )
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)

    run_cmd.run(agent="claude", workspace=tmp_path, detach=True, pull=True)
    assert len(stub.pulled) == 1


def test_auto_pull_per_agent_none_falls_back_to_global(monkeypatch, tmp_path: Path) -> None:
    """Per-agent auto_pull=None (unset) falls back to global setting."""
    stub = _StubDockerManager()
    monkeypatch.setattr(
        run_cmd,
        "get_config",
        lambda: _make_config(global_auto_pull=True, agent_auto_pull=None),
    )
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)

    run_cmd.run(agent="claude", workspace=tmp_path, detach=True)
    assert len(stub.pulled) == 1


def test_ikwid_appends_args_for_claude(monkeypatch, tmp_path: Path) -> None:
    """--ikwid appends --dangerously-skip-permissions to claude command."""
    captured: dict = {}

    class _CapturingDockerManager:
        def ensure_network(self, name: str) -> None:
            pass

        def networks_with_running_containers(self) -> list[str]:
            return []

        def pull_image(self, image: str, auto_clean: bool = False) -> None:
            pass

        def ensure_proxy(self, **kwargs) -> None:  # type: ignore[no-untyped-def]
            pass

        def run_agent(self, **kwargs) -> object:  # type: ignore[no-untyped-def]
            captured.update(kwargs)
            container = type(
                "_Container",
                (),
                {
                    "name": "vibepod-claude-test",
                    "id": "abc123",
                    "status": "running",
                    "attrs": {"NetworkSettings": {"Networks": {}}},
                    "reload": lambda self: None,
                    "labels": {},
                    "logs": lambda self, **kw: b"",
                },
            )()
            return container

    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())
    monkeypatch.setattr(run_cmd, "DockerManager", _CapturingDockerManager)

    run_cmd.run(agent="claude", workspace=tmp_path, detach=True, ikwid=True)

    assert captured["command"] == ["claude", "--dangerously-skip-permissions"]


def test_ikwid_appends_args_for_codex(monkeypatch, tmp_path: Path) -> None:
    """--ikwid appends --dangerously-bypass-approvals-and-sandbox to codex command."""
    captured: dict = {}

    class _CapturingDockerManager:
        def ensure_network(self, name: str) -> None:
            pass

        def networks_with_running_containers(self) -> list[str]:
            return []

        def pull_image(self, image: str, auto_clean: bool = False) -> None:
            pass

        def ensure_proxy(self, **kwargs) -> None:  # type: ignore[no-untyped-def]
            pass

        def run_agent(self, **kwargs) -> object:  # type: ignore[no-untyped-def]
            captured.update(kwargs)
            container = type(
                "_Container",
                (),
                {
                    "name": "vibepod-codex-test",
                    "id": "abc123",
                    "status": "running",
                    "attrs": {"NetworkSettings": {"Networks": {}}},
                    "reload": lambda self: None,
                    "labels": {},
                    "logs": lambda self, **kw: b"",
                },
            )()
            return container

    cfg = _make_config()
    cfg["agents"]["codex"] = {"env": {}, "init": []}
    monkeypatch.setattr(run_cmd, "get_config", lambda: cfg)
    monkeypatch.setattr(run_cmd, "DockerManager", _CapturingDockerManager)

    run_cmd.run(agent="codex", workspace=tmp_path, detach=True, ikwid=True)

    assert captured["command"] == ["codex", "--dangerously-bypass-approvals-and-sandbox"]


def test_ikwid_appends_args_for_gemini(monkeypatch, tmp_path: Path) -> None:
    """--ikwid appends --approval-mode=yolo to gemini command."""
    captured: dict = {}

    class _CapturingDockerManager:
        def ensure_network(self, name: str) -> None:
            pass

        def networks_with_running_containers(self) -> list[str]:
            return []

        def pull_image(self, image: str, auto_clean: bool = False) -> None:
            pass

        def ensure_proxy(self, **kwargs) -> None:  # type: ignore[no-untyped-def]
            pass

        def run_agent(self, **kwargs) -> object:  # type: ignore[no-untyped-def]
            captured.update(kwargs)
            container = type(
                "_Container",
                (),
                {
                    "name": "vibepod-gemini-test",
                    "id": "abc123",
                    "status": "running",
                    "attrs": {"NetworkSettings": {"Networks": {}}},
                    "reload": lambda self: None,
                    "labels": {},
                    "logs": lambda self, **kw: b"",
                },
            )()
            return container

    cfg = _make_config()
    cfg["agents"]["gemini"] = {"env": {}, "init": []}
    monkeypatch.setattr(run_cmd, "get_config", lambda: cfg)
    monkeypatch.setattr(run_cmd, "DockerManager", _CapturingDockerManager)

    run_cmd.run(agent="gemini", workspace=tmp_path, detach=True, ikwid=True)

    assert captured["command"] == [
        "env",
        "HOME=/config",
        "node",
        "/usr/local/bin/gemini",
        "--approval-mode=yolo",
    ]


def test_ikwid_appends_args_for_copilot(monkeypatch, tmp_path: Path) -> None:
    """--ikwid appends --yolo to copilot command."""
    captured: dict = {}

    class _CapturingDockerManager:
        def ensure_network(self, name: str) -> None:
            pass

        def networks_with_running_containers(self) -> list[str]:
            return []

        def pull_image(self, image: str, auto_clean: bool = False) -> None:
            pass

        def ensure_proxy(self, **kwargs) -> None:  # type: ignore[no-untyped-def]
            pass

        def run_agent(self, **kwargs) -> object:  # type: ignore[no-untyped-def]
            captured.update(kwargs)
            container = type(
                "_Container",
                (),
                {
                    "name": "vibepod-copilot-test",
                    "id": "abc123",
                    "status": "running",
                    "attrs": {"NetworkSettings": {"Networks": {}}},
                    "reload": lambda self: None,
                    "labels": {},
                    "logs": lambda self, **kw: b"",
                },
            )()
            return container

    cfg = _make_config()
    cfg["agents"]["copilot"] = {"env": {}, "init": []}
    monkeypatch.setattr(run_cmd, "get_config", lambda: cfg)
    monkeypatch.setattr(run_cmd, "DockerManager", _CapturingDockerManager)

    run_cmd.run(agent="copilot", workspace=tmp_path, detach=True, ikwid=True)

    assert captured["command"] == ["copilot", "--yolo"]


def test_ikwid_appends_args_for_qwen(monkeypatch, tmp_path: Path) -> None:
    """--ikwid appends --approval-mode=yolo to qwen command."""
    captured: dict = {}

    class _CapturingDockerManager:
        def ensure_network(self, name: str) -> None:
            pass

        def networks_with_running_containers(self) -> list[str]:
            return []

        def pull_image(self, image: str, auto_clean: bool = False) -> None:
            pass

        def ensure_proxy(self, **kwargs) -> None:  # type: ignore[no-untyped-def]
            pass

        def run_agent(self, **kwargs) -> object:  # type: ignore[no-untyped-def]
            captured.update(kwargs)
            container = type(
                "_Container",
                (),
                {
                    "name": "vibepod-qwen-test",
                    "id": "abc123",
                    "status": "running",
                    "attrs": {"NetworkSettings": {"Networks": {}}},
                    "reload": lambda self: None,
                    "labels": {},
                    "logs": lambda self, **kw: b"",
                },
            )()
            return container

    cfg = _make_config()
    cfg["agents"]["qwen"] = {"env": {}, "init": []}
    monkeypatch.setattr(run_cmd, "get_config", lambda: cfg)
    monkeypatch.setattr(run_cmd, "DockerManager", _CapturingDockerManager)

    run_cmd.run(agent="qwen", workspace=tmp_path, detach=True, ikwid=True)

    assert captured["command"] == ["qwen", "--approval-mode=yolo"]


@pytest.mark.parametrize("agent", ["vibe", "devstral", "d"])
def test_ikwid_appends_args_for_vibe(monkeypatch, tmp_path: Path, agent: str) -> None:
    """--ikwid resolves vibe launch command and appends --auto-approve."""
    captured: dict = {}

    class _CapturingDockerManager:
        def ensure_network(self, name: str) -> None:
            pass

        def networks_with_running_containers(self) -> list[str]:
            return []

        def pull_image(self, image: str, auto_clean: bool = False) -> None:
            pass

        def ensure_proxy(self, **kwargs) -> None:  # type: ignore[no-untyped-def]
            pass

        def resolve_launch_command(self, image: str, command: list[str] | None) -> list[str]:
            assert image == "vibepod/devstral:latest"
            assert command is None
            return ["vibe"]

        def run_agent(self, **kwargs) -> object:  # type: ignore[no-untyped-def]
            captured.update(kwargs)
            container = type(
                "_Container",
                (),
                {
                    "name": "vibepod-vibe-test",
                    "id": "abc123",
                    "status": "running",
                    "attrs": {"NetworkSettings": {"Networks": {}}},
                    "reload": lambda self: None,
                    "labels": {},
                    "logs": lambda self, **kw: b"",
                },
            )()
            return container

    cfg = _make_config()
    cfg["agents"]["vibe"] = {"env": {}, "init": []}
    monkeypatch.setattr(run_cmd, "get_config", lambda: cfg)
    monkeypatch.setattr(run_cmd, "DockerManager", _CapturingDockerManager)

    run_cmd.run(agent=agent, workspace=tmp_path, detach=True, ikwid=True)

    assert captured["command"] == ["vibe", "--auto-approve"]


@pytest.mark.parametrize("agent", ["opencode", "freebuff"])
def test_ikwid_ignored_for_unsupported_agent(
    monkeypatch,
    tmp_path: Path,
    agent: str,
) -> None:
    """--ikwid logs warning and proceeds for agents without ikwid_args."""
    captured: dict = {}

    class _CapturingDockerManager:
        def ensure_network(self, name: str) -> None:
            pass

        def networks_with_running_containers(self) -> list[str]:
            return []

        def pull_image(self, image: str, auto_clean: bool = False) -> None:
            pass

        def ensure_proxy(self, **kwargs) -> None:  # type: ignore[no-untyped-def]
            pass

        def run_agent(self, **kwargs) -> object:  # type: ignore[no-untyped-def]
            captured.update(kwargs)
            container = type(
                "_Container",
                (),
                {
                    "name": f"vibepod-{agent}-test",
                    "id": "abc123",
                    "status": "running",
                    "attrs": {"NetworkSettings": {"Networks": {}}},
                    "reload": lambda self: None,
                    "labels": {},
                    "logs": lambda self, **kw: b"",
                },
            )()
            return container

    cfg = _make_config()
    cfg["agents"][agent] = {"env": {}, "init": []}
    monkeypatch.setattr(run_cmd, "get_config", lambda: cfg)
    monkeypatch.setattr(run_cmd, "DockerManager", _CapturingDockerManager)

    run_cmd.run(agent=agent, workspace=tmp_path, detach=True, ikwid=True)

    # Command should be unchanged (no ikwid args appended)
    assert captured["command"] == [agent]


def test_ikwid_false_does_not_modify_command(monkeypatch, tmp_path: Path) -> None:
    """Without --ikwid, command is unchanged."""
    captured: dict = {}

    class _CapturingDockerManager:
        def ensure_network(self, name: str) -> None:
            pass

        def networks_with_running_containers(self) -> list[str]:
            return []

        def pull_image(self, image: str, auto_clean: bool = False) -> None:
            pass

        def ensure_proxy(self, **kwargs) -> None:  # type: ignore[no-untyped-def]
            pass

        def run_agent(self, **kwargs) -> object:  # type: ignore[no-untyped-def]
            captured.update(kwargs)
            container = type(
                "_Container",
                (),
                {
                    "name": "vibepod-claude-test",
                    "id": "abc123",
                    "status": "running",
                    "attrs": {"NetworkSettings": {"Networks": {}}},
                    "reload": lambda self: None,
                    "labels": {},
                    "logs": lambda self, **kw: b"",
                },
            )()
            return container

    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())
    monkeypatch.setattr(run_cmd, "DockerManager", _CapturingDockerManager)

    run_cmd.run(agent="claude", workspace=tmp_path, detach=True, ikwid=False)

    assert captured["command"] == ["claude"]


@pytest.mark.parametrize("acp", [False, True])
@pytest.mark.parametrize("agent", ["hermes"])
def test_hermes_rejects_global_llm_before_docker(monkeypatch, tmp_path, capsys, acp, agent):
    cfg = _make_config()
    cfg["llm"] = {"enabled": True, "model": "proxy-only-model"}
    monkeypatch.setattr(run_cmd, "get_config", lambda: cfg)
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: pytest.fail("must reject before Docker"))
    with pytest.raises(typer.Exit) as exc:
        run_cmd.run(agent=agent, workspace=tmp_path, acp=acp)
    assert exc.value.exit_code == 1
    output = capsys.readouterr()
    assert "Hermes does not support VibePod's global LLM wiring" in output.out + output.err
    if acp:
        assert output.out == ""


def test_hermes_rejects_global_llm_without_persisting_workspace(
    monkeypatch,
    tmp_path: Path,
    capsys,
) -> None:
    """Rejecting Hermes' LLM wiring must happen before the allow-dir side effect.

    With an unspecified + disallowed workspace on an interactive stdin that
    agrees to allow the dir, the old ordering persisted the workspace to the
    allow list and only then rejected Hermes. Validation must run first so a
    launch this run() is about to refuse never trusts new directories.
    """
    allowed_added: list[str] = []
    cfg = _make_config()
    cfg["llm"] = {"enabled": True, "model": "proxy-only-model"}
    monkeypatch.setattr(run_cmd, "get_config", lambda: cfg)
    monkeypatch.setattr(run_cmd, "is_dir_allowed", lambda p: False)
    monkeypatch.setattr(run_cmd, "is_protected_dir", lambda p: False)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(run_cmd, "add_allowed_dir", lambda p: allowed_added.append(str(p)))
    monkeypatch.setattr(run_cmd.Confirm, "ask", lambda *a, **k: True)

    with pytest.raises(typer.Exit) as exc:
        run_cmd.run(agent="hermes", workspace=tmp_path, detach=True)

    assert exc.value.exit_code == 1
    assert allowed_added == []
    output = capsys.readouterr()
    assert "Hermes does not support VibePod's global LLM wiring" in output.out + output.err


def test_llm_enabled_injects_openai_env_vars(monkeypatch, tmp_path: Path) -> None:
    """When llm.enabled=true, OPENAI_BASE_URL/API_KEY/MODEL are injected."""
    captured: dict = {}

    class _CapturingDockerManager:
        def ensure_network(self, name: str) -> None:
            pass

        def networks_with_running_containers(self) -> list[str]:
            return []

        def pull_image(self, image: str, auto_clean: bool = False) -> None:
            pass

        def ensure_proxy(self, **kwargs) -> None:  # type: ignore[no-untyped-def]
            pass

        def run_agent(self, **kwargs) -> object:  # type: ignore[no-untyped-def]
            captured.update(kwargs)
            container = type(
                "_Container",
                (),
                {
                    "name": "vibepod-claude-test",
                    "id": "abc123",
                    "status": "running",
                    "attrs": {"NetworkSettings": {"Networks": {}}},
                    "reload": lambda self: None,
                    "labels": {},
                    "logs": lambda self, **kw: b"",
                },
            )()
            return container

    cfg = _make_config()
    cfg["llm"] = {
        "enabled": True,
        "base_url": "http://localhost:11434/v1",
        "api_key": "sk-test-key",
        "model": "llama3",
    }
    monkeypatch.setattr(run_cmd, "get_config", lambda: cfg)
    monkeypatch.setattr(run_cmd, "DockerManager", _CapturingDockerManager)

    run_cmd.run(agent="claude", workspace=tmp_path, detach=True)

    env = captured["env"]
    assert env["ANTHROPIC_BASE_URL"] == "http://localhost:11434/v1"
    assert env["ANTHROPIC_API_KEY"] == "sk-test-key"
    assert env["ANTHROPIC_AUTH_TOKEN"] == "sk-test-key"
    assert env["ANTHROPIC_MODEL"] == "llama3"
    assert env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "llama3"
    assert env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "llama3"
    assert env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "llama3"
    assert captured["command"] == ["claude", "--model", "llama3"]


def test_llm_enabled_injects_openai_env_vars_for_codex(monkeypatch, tmp_path: Path) -> None:
    """When llm.enabled=true, codex gets OPENAI_* env vars."""
    captured: dict = {}

    class _CapturingDockerManager:
        def ensure_network(self, name: str) -> None:
            pass

        def networks_with_running_containers(self) -> list[str]:
            return []

        def pull_image(self, image: str, auto_clean: bool = False) -> None:
            pass

        def ensure_proxy(self, **kwargs) -> None:  # type: ignore[no-untyped-def]
            pass

        def run_agent(self, **kwargs) -> object:  # type: ignore[no-untyped-def]
            captured.update(kwargs)
            container = type(
                "_Container",
                (),
                {
                    "name": "vibepod-codex-test",
                    "id": "abc123",
                    "status": "running",
                    "attrs": {"NetworkSettings": {"Networks": {}}},
                    "reload": lambda self: None,
                    "labels": {},
                    "logs": lambda self, **kw: b"",
                },
            )()
            return container

    cfg = _make_config()
    cfg["agents"]["codex"] = {"env": {}, "init": []}
    cfg["llm"] = {
        "enabled": True,
        "base_url": "http://localhost:11434/v1",
        "api_key": "sk-test-key",
        "model": "llama3",
    }
    monkeypatch.setattr(run_cmd, "get_config", lambda: cfg)
    monkeypatch.setattr(run_cmd, "DockerManager", _CapturingDockerManager)

    run_cmd.run(agent="codex", workspace=tmp_path, detach=True)

    env = captured["env"]
    assert env["CODEX_OSS_BASE_URL"] == "http://localhost:11434/v1"
    assert "OPENAI_API_KEY" not in env
    assert captured["command"] == ["codex", "--oss", "-m", "llama3"]


def test_llm_disabled_does_not_inject_env_vars(monkeypatch, tmp_path: Path) -> None:
    """When llm.enabled=false, no LLM env vars are injected."""
    captured: dict = {}

    class _CapturingDockerManager:
        def ensure_network(self, name: str) -> None:
            pass

        def networks_with_running_containers(self) -> list[str]:
            return []

        def pull_image(self, image: str, auto_clean: bool = False) -> None:
            pass

        def ensure_proxy(self, **kwargs) -> None:  # type: ignore[no-untyped-def]
            pass

        def run_agent(self, **kwargs) -> object:  # type: ignore[no-untyped-def]
            captured.update(kwargs)
            container = type(
                "_Container",
                (),
                {
                    "name": "vibepod-claude-test",
                    "id": "abc123",
                    "status": "running",
                    "attrs": {"NetworkSettings": {"Networks": {}}},
                    "reload": lambda self: None,
                    "labels": {},
                    "logs": lambda self, **kw: b"",
                },
            )()
            return container

    cfg = _make_config()
    cfg["llm"] = {
        "enabled": False,
        "base_url": "http://localhost:11434/v1",
        "api_key": "sk-test-key",
        "model": "llama3",
    }
    monkeypatch.setattr(run_cmd, "get_config", lambda: cfg)
    monkeypatch.setattr(run_cmd, "DockerManager", _CapturingDockerManager)

    run_cmd.run(agent="claude", workspace=tmp_path, detach=True)

    env = captured["env"]
    assert "ANTHROPIC_BASE_URL" not in env
    assert "ANTHROPIC_API_KEY" not in env
    assert "ANTHROPIC_AUTH_TOKEN" not in env
    assert "ANTHROPIC_DEFAULT_OPUS_MODEL" not in env
    assert "ANTHROPIC_DEFAULT_SONNET_MODEL" not in env
    assert "ANTHROPIC_DEFAULT_HAIKU_MODEL" not in env
    assert "ANTHROPIC_MODEL" not in env


def test_llm_skipped_for_agent_without_mapping(monkeypatch, tmp_path: Path) -> None:
    """Agents without llm_env_map get no LLM env vars even when enabled."""
    captured: dict = {}

    class _CapturingDockerManager:
        def ensure_network(self, name: str) -> None:
            pass

        def networks_with_running_containers(self) -> list[str]:
            return []

        def pull_image(self, image: str, auto_clean: bool = False) -> None:
            pass

        def ensure_proxy(self, **kwargs) -> None:  # type: ignore[no-untyped-def]
            pass

        def run_agent(self, **kwargs) -> object:  # type: ignore[no-untyped-def]
            captured.update(kwargs)
            container = type(
                "_Container",
                (),
                {
                    "name": "vibepod-gemini-test",
                    "id": "abc123",
                    "status": "running",
                    "attrs": {"NetworkSettings": {"Networks": {}}},
                    "reload": lambda self: None,
                    "labels": {},
                    "logs": lambda self, **kw: b"",
                },
            )()
            return container

    cfg = _make_config()
    cfg["agents"]["gemini"] = {"env": {}, "init": []}
    cfg["llm"] = {
        "enabled": True,
        "base_url": "http://localhost:11434/v1",
        "api_key": "sk-test",
        "model": "llama3",
    }
    monkeypatch.setattr(run_cmd, "get_config", lambda: cfg)
    monkeypatch.setattr(run_cmd, "DockerManager", _CapturingDockerManager)

    run_cmd.run(agent="gemini", workspace=tmp_path, detach=True)

    env = captured["env"]
    assert "ANTHROPIC_BASE_URL" not in env
    assert "OPENAI_BASE_URL" not in env


def test_llm_empty_model_not_injected(monkeypatch, tmp_path: Path) -> None:
    """When llm.model is empty, model env var is not set."""
    captured: dict = {}

    class _CapturingDockerManager:
        def ensure_network(self, name: str) -> None:
            pass

        def networks_with_running_containers(self) -> list[str]:
            return []

        def pull_image(self, image: str, auto_clean: bool = False) -> None:
            pass

        def ensure_proxy(self, **kwargs) -> None:  # type: ignore[no-untyped-def]
            pass

        def run_agent(self, **kwargs) -> object:  # type: ignore[no-untyped-def]
            captured.update(kwargs)
            container = type(
                "_Container",
                (),
                {
                    "name": "vibepod-claude-test",
                    "id": "abc123",
                    "status": "running",
                    "attrs": {"NetworkSettings": {"Networks": {}}},
                    "reload": lambda self: None,
                    "labels": {},
                    "logs": lambda self, **kw: b"",
                },
            )()
            return container

    cfg = _make_config()
    cfg["llm"] = {
        "enabled": True,
        "base_url": "http://localhost:11434/v1",
        "api_key": "sk-test",
        "model": "",
    }
    monkeypatch.setattr(run_cmd, "get_config", lambda: cfg)
    monkeypatch.setattr(run_cmd, "DockerManager", _CapturingDockerManager)

    run_cmd.run(agent="claude", workspace=tmp_path, detach=True)

    env = captured["env"]
    assert env["ANTHROPIC_BASE_URL"] == "http://localhost:11434/v1"
    assert "ANTHROPIC_DEFAULT_OPUS_MODEL" not in env
    assert "ANTHROPIC_DEFAULT_SONNET_MODEL" not in env
    assert "ANTHROPIC_DEFAULT_HAIKU_MODEL" not in env
    assert captured["command"] == ["claude"]


def test_llm_per_agent_env_overrides_llm(monkeypatch, tmp_path: Path) -> None:
    """Per-agent env settings take precedence over LLM injection."""
    captured: dict = {}

    class _CapturingDockerManager:
        def ensure_network(self, name: str) -> None:
            pass

        def networks_with_running_containers(self) -> list[str]:
            return []

        def pull_image(self, image: str, auto_clean: bool = False) -> None:
            pass

        def ensure_proxy(self, **kwargs) -> None:  # type: ignore[no-untyped-def]
            pass

        def run_agent(self, **kwargs) -> object:  # type: ignore[no-untyped-def]
            captured.update(kwargs)
            container = type(
                "_Container",
                (),
                {
                    "name": "vibepod-claude-test",
                    "id": "abc123",
                    "status": "running",
                    "attrs": {"NetworkSettings": {"Networks": {}}},
                    "reload": lambda self: None,
                    "labels": {},
                    "logs": lambda self, **kw: b"",
                },
            )()
            return container

    cfg = _make_config()
    cfg["agents"]["claude"]["env"] = {"ANTHROPIC_BASE_URL": "http://custom:9999/v1"}
    cfg["llm"] = {
        "enabled": True,
        "base_url": "http://localhost:11434/v1",
        "api_key": "sk-test",
        "model": "llama3",
    }
    monkeypatch.setattr(run_cmd, "get_config", lambda: cfg)
    monkeypatch.setattr(run_cmd, "DockerManager", _CapturingDockerManager)

    run_cmd.run(agent="claude", workspace=tmp_path, detach=True)

    env = captured["env"]
    assert env["ANTHROPIC_BASE_URL"] == "http://custom:9999/v1"


def test_run_accepts_short_agent_name(monkeypatch, tmp_path: Path) -> None:
    class _UnavailableDockerManager:
        def __init__(self) -> None:
            raise DockerClientError("Docker unavailable")

    monkeypatch.setattr(
        run_cmd,
        "get_config",
        lambda: {"default_agent": "claude", "agents": {"claude": {"env": {}}}},
    )
    monkeypatch.setattr(run_cmd, "DockerManager", _UnavailableDockerManager)

    with pytest.raises(typer.Exit) as exc:
        run_cmd.run(agent="c", workspace=tmp_path)

    assert exc.value.exit_code == EXIT_DOCKER_NOT_RUNNING


def test_run_forwards_host_terminal_env(monkeypatch, tmp_path: Path) -> None:
    captured: dict = {}

    class _CapturingDockerManager:
        def ensure_network(self, name: str) -> None:
            pass

        def networks_with_running_containers(self) -> list[str]:
            return []

        def pull_image(self, image: str, auto_clean: bool = False) -> None:
            pass

        def ensure_proxy(self, **kwargs) -> None:  # type: ignore[no-untyped-def]
            pass

        def run_agent(self, **kwargs) -> object:  # type: ignore[no-untyped-def]
            captured.update(kwargs)
            container = type(
                "_Container",
                (),
                {
                    "name": "vibepod-gemini-test",
                    "id": "abc123",
                    "status": "running",
                    "attrs": {"NetworkSettings": {"Networks": {}}},
                    "reload": lambda self: None,
                    "labels": {},
                    "logs": lambda self, **kw: b"",
                },
            )()
            return container

    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("COLORTERM", "truecolor")
    monkeypatch.setenv("TERM_PROGRAM", "vscode")
    monkeypatch.setenv("TERM_PROGRAM_VERSION", "1.100.0")
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())
    monkeypatch.setattr(run_cmd, "DockerManager", _CapturingDockerManager)

    run_cmd.run(agent="gemini", workspace=tmp_path, detach=True)

    env = captured["env"]
    assert env["TERM"] == "xterm-256color"
    assert env["COLORTERM"] == "truecolor"
    assert env["TERM_PROGRAM"] == "vscode"
    assert env["TERM_PROGRAM_VERSION"] == "1.100.0"
    assert env["LANG"] == "en_US.UTF-8"


def test_run_sets_default_term_when_host_term_missing(monkeypatch, tmp_path: Path) -> None:
    captured: dict = {}

    class _CapturingDockerManager:
        def ensure_network(self, name: str) -> None:
            pass

        def networks_with_running_containers(self) -> list[str]:
            return []

        def pull_image(self, image: str, auto_clean: bool = False) -> None:
            pass

        def ensure_proxy(self, **kwargs) -> None:  # type: ignore[no-untyped-def]
            pass

        def run_agent(self, **kwargs) -> object:  # type: ignore[no-untyped-def]
            captured.update(kwargs)
            container = type(
                "_Container",
                (),
                {
                    "name": "vibepod-gemini-test",
                    "id": "abc123",
                    "status": "running",
                    "attrs": {"NetworkSettings": {"Networks": {}}},
                    "reload": lambda self: None,
                    "labels": {},
                    "logs": lambda self, **kw: b"",
                },
            )()
            return container

    monkeypatch.delenv("TERM", raising=False)
    monkeypatch.delenv("COLORTERM", raising=False)
    monkeypatch.delenv("TERM_PROGRAM", raising=False)
    monkeypatch.delenv("TERM_PROGRAM_VERSION", raising=False)
    monkeypatch.delenv("LANG", raising=False)
    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())
    monkeypatch.setattr(run_cmd, "DockerManager", _CapturingDockerManager)

    run_cmd.run(agent="gemini", workspace=tmp_path, detach=True)

    env = captured["env"]
    assert env["TERM"] == "xterm-256color"


# ---------------------------------------------------------------------------
# Directory permission tests
# ---------------------------------------------------------------------------


def _make_capturing_docker_manager(container_attrs: dict | None = None):
    """Return a Docker manager stub that records run_agent kwargs."""
    captured: dict = {}
    attrs = container_attrs or {"NetworkSettings": {"Networks": {}}}

    class _CapturingDockerManager:
        def ensure_network(self, name: str) -> None:
            pass

        def networks_with_running_containers(self) -> list[str]:
            return []

        def pull_image(self, image: str, auto_clean: bool = False) -> None:
            pass

        def ensure_proxy(self, **kwargs) -> None:  # type: ignore[no-untyped-def]
            pass

        def run_agent(self, **kwargs) -> object:  # type: ignore[no-untyped-def]
            captured.update(kwargs)
            return type(
                "_Container",
                (),
                {
                    "name": "vibepod-claude-test",
                    "id": "abc123",
                    "status": "running",
                    "attrs": attrs,
                    "reload": lambda self: None,
                    "labels": {},
                    "logs": lambda self, **kw: b"",
                },
            )()

    return _CapturingDockerManager, captured


def test_run_aborts_when_dir_not_allowed_and_non_interactive(
    monkeypatch,
    tmp_path: Path,
) -> None:
    """Non-interactive stdin + disallowed dir → Exit(1) with no prompt."""
    monkeypatch.setattr(run_cmd, "is_dir_allowed", lambda p: False)
    monkeypatch.setattr(run_cmd, "is_protected_dir", lambda p: False)
    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)

    with pytest.raises(typer.Exit) as exc:
        run_cmd.run(agent="claude", workspace=tmp_path, detach=True)
    assert exc.value.exit_code == 1


def test_run_aborts_on_protected_dir(monkeypatch, tmp_path: Path) -> None:
    """Protected directory (home/root) → Exit(1) without prompt."""
    monkeypatch.setattr(run_cmd, "is_dir_allowed", lambda p: False)
    monkeypatch.setattr(run_cmd, "is_protected_dir", lambda p: True)
    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())

    with pytest.raises(typer.Exit) as exc:
        run_cmd.run(agent="claude", workspace=tmp_path, detach=True)
    assert exc.value.exit_code == 1


def test_run_prompts_and_proceeds_when_user_accepts(monkeypatch, tmp_path: Path) -> None:
    """Interactive: user accepts the prompt → dir is added and run proceeds."""
    added: list[Path] = []
    monkeypatch.setattr(run_cmd, "is_dir_allowed", lambda p: False)
    monkeypatch.setattr(run_cmd, "is_protected_dir", lambda p: False)
    monkeypatch.setattr(run_cmd, "add_allowed_dir", lambda p: added.append(p))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    # Patch Confirm.ask to always return True (user presses Y)
    _confirm_yes = type("_C", (), {"ask": staticmethod(lambda *a, **kw: True)})()
    monkeypatch.setattr(run_cmd, "Confirm", _confirm_yes)
    _CapturingDockerManager, _ = _make_capturing_docker_manager()
    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())
    monkeypatch.setattr(run_cmd, "DockerManager", _CapturingDockerManager)

    run_cmd.run(agent="claude", workspace=tmp_path, detach=True)

    assert len(added) == 1
    assert added[0] == tmp_path.resolve()


def test_run_aborts_when_user_declines_prompt(monkeypatch, tmp_path: Path) -> None:
    """Interactive: user declines the prompt → Exit(1) and dir NOT added."""
    added: list[Path] = []
    monkeypatch.setattr(run_cmd, "is_dir_allowed", lambda p: False)
    monkeypatch.setattr(run_cmd, "is_protected_dir", lambda p: False)
    monkeypatch.setattr(run_cmd, "add_allowed_dir", lambda p: added.append(p))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    # Patch Confirm.ask to return False (user presses N)
    _confirm_no = type("_C", (), {"ask": staticmethod(lambda *a, **kw: False)})()
    monkeypatch.setattr(run_cmd, "Confirm", _confirm_no)
    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())

    with pytest.raises(typer.Exit) as exc:
        run_cmd.run(agent="claude", workspace=tmp_path, detach=True)

    assert exc.value.exit_code == 1
    assert added == []


def test_run_auto_pull_failure_fallback_to_local_image(monkeypatch, tmp_path: Path) -> None:
    """When auto-pulling a :latest image fails but local image exists, log warning and continue."""
    _CapturingDockerManager, captured = _make_capturing_docker_manager()

    def failing_pull(self, image: str, auto_clean: bool = True) -> None:
        raise DockerClientError(f"Failed to pull image {image}: 404 Not Found")

    _CapturingDockerManager.pull_image = failing_pull
    _CapturingDockerManager.image_id = lambda self, img: "sha256:123456789"

    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config(global_auto_pull=True))
    monkeypatch.setattr(run_cmd, "DockerManager", _CapturingDockerManager)

    warnings: list[str] = []
    monkeypatch.setattr(run_cmd, "warning", lambda msg: warnings.append(msg))

    run_cmd.run(agent="claude", workspace=tmp_path, detach=True)

    assert len(warnings) == 1
    assert "Failed to pull latest image" in warnings[0]
    assert "Using existing local image" in warnings[0]
    assert captured["image"] == "vibepod/claude:latest"


def test_run_explicit_pull_failure_raises(monkeypatch, tmp_path: Path) -> None:
    """When explicit pull=True fails, raise error even if local image exists."""
    _CapturingDockerManager, _ = _make_capturing_docker_manager()

    def failing_pull(self, image: str, auto_clean: bool = True) -> None:
        raise DockerClientError(f"Failed to pull image {image}: 404 Not Found")

    _CapturingDockerManager.pull_image = failing_pull
    _CapturingDockerManager.image_id = lambda self, img: "sha256:123456789"

    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())
    monkeypatch.setattr(run_cmd, "DockerManager", _CapturingDockerManager)

    with pytest.raises(DockerClientError):
        run_cmd.run(agent="claude", workspace=tmp_path, pull=True, detach=True)


def test_run_prints_resume_hint_after_attach(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stub = _StubDockerManager()
    stub.attach_tail = b"Resume this session with:\r\nclaude --resume abc-123\r\n"
    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)

    run_cmd.run(agent="claude", workspace=tmp_path, detach=False)

    assert "vp run claude -- --resume abc-123" in capsys.readouterr().out


def test_skills_mounts_for_dsh_use_agents_skills_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    local_root = tmp_path / "local-skills"
    user_root = tmp_path / "user-skills"
    skill_dir = local_root / "installed" / "example"
    skill_dir.mkdir(parents=True)
    user_root.mkdir()
    (local_root / "skills-lock.json").write_text(
        json.dumps({"skills": {"example": {"path": "installed/example"}}}),
        encoding="utf-8",
    )
    (user_root / "skills-lock.json").write_text(json.dumps({"skills": {}}), encoding="utf-8")

    monkeypatch.setattr(skills_engine, "local_skills_dir", lambda workspace: local_root)
    monkeypatch.setattr(skills_engine, "user_skills_dir", lambda: user_root)

    assert run_cmd._skills_mounts_for_agent("dsh", tmp_path) == [
        (str(skill_dir.resolve()), "/config/.agents/skills/example", "ro"),
    ]


def test_web_ui_url_reads_published_binding() -> None:
    ports = {"3081/tcp": [("127.0.0.1", "3080")]}
    assert run_cmd._web_ui_url(3081, ports) == "http://127.0.0.1:3080"


def test_web_ui_url_handles_bare_port_key_and_single_binding() -> None:
    assert run_cmd._web_ui_url(3081, {"3081": "3080"}) == "http://127.0.0.1:3080"


def test_web_ui_url_none_when_unpublished() -> None:
    assert run_cmd._web_ui_url(3081, {}) is None
    assert run_cmd._web_ui_url(None, {"3081/tcp": [("127.0.0.1", "3080")]}) is None


def test_web_ui_url_none_for_ephemeral_host_ports() -> None:
    # `"0:3081"`-style config is valid (daemon assigns an ephemeral port), but
    # the host port isn't knowable from the bindings dict — print nothing.
    assert run_cmd._web_ui_url(3081, {"3081": [None]}) is None
    assert run_cmd._web_ui_url(3081, {"3081": ["0"]}) is None


def test_web_ui_url_maps_wildcard_bind_address_to_loopback() -> None:
    ports = {"3081": [("0.0.0.0", "3080")]}
    assert run_cmd._web_ui_url(3081, ports) == "http://127.0.0.1:3080"


def test_web_ui_url_parses_inspected_docker_bindings() -> None:
    # docker inspect NetworkSettings.Ports shape: HostIp/HostPort dicts. An
    # ephemeral "0" request resolves to a real daemon-assigned port here.
    ports = {"3081/tcp": [{"HostIp": "0.0.0.0", "HostPort": "53828"}]}
    assert run_cmd._web_ui_url(3081, ports) == "http://127.0.0.1:53828"
    assert run_cmd._web_ui_url(3081, {"3081/tcp": [{"HostIp": "", "HostPort": ""}]}) is None


def test_web_ui_url_brackets_ipv6_hosts() -> None:
    assert run_cmd._web_ui_url(3081, {"3081": [("::1", "3080")]}) == "http://[::1]:3080"
    ports = {"3081/tcp": [{"HostIp": "::1", "HostPort": "3080"}]}
    assert run_cmd._web_ui_url(3081, ports) == "http://[::1]:3080"
    # Wildcard IPv6 stays mapped to loopback, unbracketed.
    assert run_cmd._web_ui_url(3081, {"3081": [("::", "3080")]}) == "http://127.0.0.1:3080"


def test_run_dsh_web_ui_url_prefers_inspected_ephemeral_binding(
    monkeypatch,
    tmp_path: Path,
) -> None:
    """An ephemeral 0-port publish prints the daemon-assigned port from inspect."""
    _CapturingDockerManager, _ = _make_capturing_docker_manager(
        container_attrs={
            "NetworkSettings": {
                "Networks": {},
                "Ports": {"3081/tcp": [{"HostIp": "127.0.0.1", "HostPort": "53828"}]},
            },
        },
    )

    cfg = _make_config()
    cfg["agents"]["dsh"] = {"env": {}, "init": [], "ports": ["127.0.0.1:0:3081"]}
    monkeypatch.setattr(run_cmd, "get_config", lambda: cfg)
    monkeypatch.setattr(run_cmd, "DockerManager", _CapturingDockerManager)

    successes: list[str] = []
    monkeypatch.setattr(run_cmd, "success", lambda msg: successes.append(msg))

    run_cmd.run(agent="dsh", workspace=tmp_path, detach=True)

    assert any("http://127.0.0.1:53828" in msg for msg in successes)


def test_run_dsh_prints_preview_warning_and_web_ui_url(monkeypatch, tmp_path: Path) -> None:
    """`vp run dsh` warns about developer-preview status and prints the Web UI URL."""
    _CapturingDockerManager, _ = _make_capturing_docker_manager()

    cfg = _make_config()
    cfg["agents"]["dsh"] = {"env": {}, "init": [], "ports": ["127.0.0.1:3080:3081"]}
    monkeypatch.setattr(run_cmd, "get_config", lambda: cfg)
    monkeypatch.setattr(run_cmd, "DockerManager", _CapturingDockerManager)

    warnings: list[str] = []
    successes: list[str] = []
    monkeypatch.setattr(run_cmd, "warning", lambda msg: warnings.append(msg))
    monkeypatch.setattr(run_cmd, "success", lambda msg: successes.append(msg))

    run_cmd.run(agent="dsh", workspace=tmp_path, detach=True)

    assert any("developer preview" in msg for msg in warnings)
    assert any("http://127.0.0.1:3080" in msg for msg in successes)


def test_run_materializes_source_policy_and_wires_identity(monkeypatch, tmp_path: Path) -> None:
    """A proxied run receives a launch policy, identity, labels, and source binding."""
    captured: dict[str, dict] = {}

    class _ProxyDockerManager:
        def ensure_network(self, name: str) -> None:
            pass

        def networks_with_running_containers(self) -> list[str]:
            return []

        def pull_image(self, image: str, auto_clean: bool = False) -> None:
            pass

        def find_proxy(self) -> None:
            return None

        def ensure_proxy(self, **kwargs) -> None:  # type: ignore[no-untyped-def]
            captured["proxy"] = kwargs

        def clean_untagged_images(self) -> int:
            return 0

        def run_agent(self, **kwargs) -> object:  # type: ignore[no-untyped-def]
            captured["run"] = kwargs
            return type(
                "_Container",
                (),
                {
                    "name": "vibepod-claude-test",
                    "id": "abc123",
                    "status": "running",
                    "attrs": {
                        "NetworkSettings": {
                            "Networks": {"vibepod-network": {"IPAddress": "172.18.0.3"}},
                        },
                    },
                    "reload": lambda self: None,
                    "labels": {},
                    "logs": lambda self, **kw: b"",
                },
            )()

    config = _make_config()
    config["proxy"] = {
        "enabled": True,
        "strict": False,
        "image": "vibepod/proxy:0.1",
        "db_path": str(tmp_path / "proxy" / "proxy.db"),
    }
    monkeypatch.setattr(run_cmd, "get_config", lambda: config)
    monkeypatch.setattr(run_cmd, "DockerManager", _ProxyDockerManager)
    monkeypatch.setattr("vibepod.core.proxy_identity.new_policy_id", lambda: "1" * 32)
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path / "config"))

    run_cmd.run(agent="claude", workspace=tmp_path, detach=True)

    assert captured["proxy"]["policy_schema"] == "2"
    assert captured["run"]["env"]["HTTP_PROXY"].startswith(f"http://vp-{'1' * 32}:")
    assert captured["run"]["env"]["HTTPS_PROXY"] == captured["run"]["env"]["HTTP_PROXY"]
    assert captured["run"]["extra_labels"]["vibepod.profile"] == "default"
    assert captured["run"]["extra_labels"]["vibepod.proxy-policy"] == "1" * 32
    record = json.loads(
        (tmp_path / "proxy" / "policies" / "containers" / f"{'1' * 32}.json").read_text(),
    )
    assert record["profile"] == "default"
    mapping = json.loads((tmp_path / "proxy" / "containers.json").read_text())
    assert mapping["172.18.0.3"]["policy_id"] == "1" * 32
    assert mapping["172.18.0.3"]["profile"] == "default"


class _CaProxyDockerManager:
    """Engine that records the proxy and agent launch, for the proxy CA tests."""

    def __init__(self, captured: dict[str, dict]) -> None:
        self._captured = captured

    def ensure_network(self, name: str) -> None:
        pass

    def networks_with_running_containers(self) -> list[str]:
        return []

    def pull_image(self, image: str, auto_clean: bool = False) -> None:
        pass

    def find_proxy(self) -> None:
        return None

    def ensure_proxy(self, **kwargs) -> None:  # type: ignore[no-untyped-def]
        self._captured["proxy"] = kwargs

    def clean_untagged_images(self) -> int:
        return 0

    def run_agent(self, **kwargs) -> object:  # type: ignore[no-untyped-def]
        self._captured["run"] = kwargs
        return type(
            "_Container",
            (),
            {
                "name": "vibepod-claude-test",
                "id": "abc123",
                "status": "running",
                "attrs": {"NetworkSettings": {"Networks": {}}},
                "reload": lambda self: None,
                "labels": {},
                "logs": lambda self, **kw: b"",
            },
        )()


_CA_CERT = b"-----BEGIN CERTIFICATE-----\nMIIBcert\n-----END CERTIFICATE-----\n"


def _ca_proxy_setup(
    monkeypatch,
    tmp_path: Path,
    *,
    cert: bytes | None = _CA_CERT,
) -> tuple[dict[str, dict], Path, dict]:
    """Point `vp run` at a proxy CA dir under *tmp_path*; *cert* None leaves it unwritten."""
    captured: dict[str, dict] = {}
    ca_dir = tmp_path / "proxy" / "mitmproxy"
    ca_dir.mkdir(parents=True)
    if cert is not None:
        (ca_dir / "mitmproxy-ca.pem").write_bytes(
            b"-----BEGIN PRIVATE KEY-----\nMIIEkey\n-----END PRIVATE KEY-----\n" + cert,
        )
        (ca_dir / "mitmproxy-ca-cert.pem").write_bytes(cert)
    config = _make_config()
    config["proxy"] = {
        "enabled": True,
        "strict": False,
        "image": "vibepod/proxy:0.1",
        "db_path": str(tmp_path / "proxy" / "proxy.db"),
        "ca_dir": str(ca_dir),
        "ca_path": str(ca_dir / "mitmproxy-ca-cert.pem"),
    }
    monkeypatch.setattr(run_cmd, "get_config", lambda: config)
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: _CaProxyDockerManager(captured))
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path / "config"))
    return captured, ca_dir, config


def test_run_mounts_only_the_proxy_ca_certificate(monkeypatch, tmp_path: Path) -> None:
    """The agent gets a folder with the CA certificate, never the proxy's CA key."""
    captured, ca_dir, _ = _ca_proxy_setup(monkeypatch, tmp_path)

    run_cmd.run(agent="claude", workspace=tmp_path, detach=True)

    public_dir = launch.public_proxy_ca_dir(ca_dir)
    ca_mounts = [
        volume
        for volume in captured["run"]["extra_volumes"]
        if volume[1] == "/etc/vibepod-proxy-ca"
    ]
    assert ca_mounts == [(str(public_dir.resolve()), "/etc/vibepod-proxy-ca", "ro")]
    assert all(volume[0] != str(ca_dir.resolve()) for volume in captured["run"]["extra_volumes"])
    assert sorted(p.name for p in public_dir.iterdir()) == ["mitmproxy-ca-cert.pem"]
    assert (public_dir / "mitmproxy-ca-cert.pem").read_bytes() == _CA_CERT
    assert captured["proxy"]["ca_dir"] == ca_dir.resolve()


@pytest.mark.parametrize("ca_dir_set", [True, False])
def test_run_waits_once_for_a_missing_proxy_ca(
    monkeypatch,
    tmp_path: Path,
    ca_dir_set: bool,
) -> None:
    """Only the certificate copy waits, also when ca_path alone is set."""
    captured, _, config = _ca_proxy_setup(monkeypatch, tmp_path, cert=None)
    if not ca_dir_set:
        config["proxy"]["ca_dir"] = ""
    clock = [1000.0]

    def _sleep(seconds: float) -> None:
        clock[0] += seconds

    monkeypatch.setattr(launch.time, "time", lambda: clock[0])
    monkeypatch.setattr(launch.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(launch.time, "sleep", _sleep)

    run_cmd.run(agent="claude", workspace=tmp_path, detach=True)

    assert "run" in captured
    assert 10 <= clock[0] - 1000.0 <= 11


def test_run_publishes_the_proxy_ca_also_without_a_ca_dir(monkeypatch, tmp_path: Path) -> None:
    """With proxy.ca_dir empty the proxy keeps its CA next to its database; that one is mounted."""
    captured, ca_dir, config = _ca_proxy_setup(monkeypatch, tmp_path)
    config["proxy"]["ca_dir"] = ""

    run_cmd.run(agent="claude", workspace=tmp_path, detach=True)

    assert captured["proxy"]["ca_dir"] == ca_dir.resolve()
    public_dir = launch.public_proxy_ca_dir(ca_dir.resolve())
    assert (str(public_dir.resolve()), "/etc/vibepod-proxy-ca", "ro") in captured["run"][
        "extra_volumes"
    ]
    assert (public_dir / "mitmproxy-ca-cert.pem").read_bytes() == _CA_CERT


@pytest.mark.parametrize("removal_fails", [False, True])
def test_run_cleans_up_when_the_proxy_ca_cannot_be_published(
    monkeypatch,
    tmp_path: Path,
    removal_fails: bool,
) -> None:
    """A launch that stops at the CA copy leaves no launch policy or herdr pane report
    behind, and a policy that can't be removed still lets the herdr cleanup run."""
    captured, _, _ = _ca_proxy_setup(monkeypatch, tmp_path)
    events: list[str] = []

    def _fail_publish(ca_dir: Path) -> tuple[Path, bool]:
        raise OSError("disk full")

    def _remove(config: dict, policy_id: str) -> None:
        events.append(f"remove {policy_id}")
        if removal_fails:
            raise PermissionError("read-only policy dir")

    monkeypatch.setenv("HERDR_PANE_ID", "pane-1")
    monkeypatch.setattr(run_cmd, "_reexec_with_herdr_hint", lambda *a, **kw: None)
    monkeypatch.setattr(run_cmd, "_herdr_pane_reporting_enabled", lambda *a, **kw: True)
    monkeypatch.setattr(run_cmd, "_apply_herdr_if_enabled", lambda *a, **kw: ([], {}))
    monkeypatch.setattr(run_cmd, "_report_herdr_metadata", lambda agent: events.append("report"))
    monkeypatch.setattr(run_cmd, "_release_herdr_agent", lambda agent: events.append("release"))
    monkeypatch.setattr(run_cmd, "_clear_herdr_metadata", lambda agent: events.append("clear"))
    policy_id = "0123456789abcdef0123456789abcdef"
    monkeypatch.setattr(run_cmd, "_materialize_launch_policy", lambda *a, **kw: policy_id)
    monkeypatch.setattr(run_cmd, "remove_container_policy", _remove)
    monkeypatch.setattr(run_cmd, "_publish_proxy_ca", _fail_publish)

    with pytest.raises(typer.Exit) as exc_info:
        run_cmd.run(agent="claude", workspace=tmp_path, detach=True)

    assert exc_info.value.exit_code == 1
    assert "run" not in captured
    assert events == ["report", f"remove {policy_id}", "release", "clear"]


def test_run_checks_the_proxy_ca_dir_before_starting_the_proxy(
    monkeypatch,
    tmp_path: Path,
) -> None:
    """A CA dir in the agents' certificate folder is refused before the proxy writes a key."""
    _, _, config = _ca_proxy_setup(monkeypatch, tmp_path)
    ca_dir = launch.public_proxy_ca_root() / "inside"
    config["proxy"]["ca_dir"] = str(ca_dir)
    provisioned: list[Path] = []
    monkeypatch.setattr(
        run_cmd,
        "_provision_proxy",
        lambda manager, **kwargs: provisioned.append(kwargs["ca_dir"]),
    )

    with pytest.raises(typer.Exit) as exc_info:
        run_cmd.run(agent="claude", workspace=tmp_path, detach=True)

    assert exc_info.value.exit_code == 1
    assert provisioned == []
    assert not ca_dir.exists()


def test_run_recreates_proxy_when_image_updated(monkeypatch, tmp_path: Path) -> None:
    """A pulled newer proxy image must replace the running pre-update container."""
    events: list[str] = []

    class _OldProxyContainer:
        status = "running"

        def remove(self, force: bool = False) -> None:
            events.append("proxy.remove")

    class _UpdatingDockerManager:
        def ensure_network(self, name: str) -> None:
            pass

        def networks_with_running_containers(self) -> list[str]:
            return []

        def pull_image(self, image: str, auto_clean: bool = False) -> None:
            pass

        def pull_if_newer(self, image: str, auto_clean: bool = False) -> bool:
            events.append("pull_if_newer")
            return True

        def require_proxy_image(self, image: object, required: str = "2") -> None:
            pass

        def clean_untagged_images(self) -> int:
            return 0

        def find_proxy(self) -> object:
            return _OldProxyContainer()

        def remove_proxy(self, existing: object) -> None:
            events.append("proxy.remove")

        def ensure_proxy(self, **kwargs) -> None:  # type: ignore[no-untyped-def]
            events.append("ensure_proxy")

        def run_agent(self, **kwargs) -> object:  # type: ignore[no-untyped-def]
            return type(
                "_Container",
                (),
                {
                    "name": "vibepod-claude-test",
                    "id": "abc123",
                    "status": "running",
                    "attrs": {"NetworkSettings": {"Networks": {}}},
                    "reload": lambda self: None,
                    "labels": {},
                    "logs": lambda self, **kw: b"",
                },
            )()

    config = _make_config()
    config["proxy"] = {
        "enabled": True,
        "strict": False,
        "image": "vibepod/proxy:latest",
        "db_path": str(tmp_path / "proxy" / "proxy.db"),
    }
    monkeypatch.setattr(run_cmd, "get_config", lambda: config)
    monkeypatch.setattr(run_cmd, "DockerManager", _UpdatingDockerManager)
    monkeypatch.setattr(run_cmd, "_materialize_launch_policy", lambda *args, **kwargs: "3" * 32)

    run_cmd.run(agent="claude", workspace=tmp_path, detach=True)

    assert events == ["pull_if_newer", "proxy.remove", "ensure_proxy"]


# ---------------------------------------------------------------------------
# ACP mode (--acp)
# ---------------------------------------------------------------------------


class _AcpContainer:
    def __init__(self) -> None:
        self.id = "acp123"
        self.name = "vibepod-claude-acp"
        self.status = "created"
        self.attrs: dict = {"NetworkSettings": {"Ports": {}}}
        self.started = False
        self.removed: list[bool] = []

    def reload(self) -> None:
        pass

    def start(self) -> None:
        self.started = True
        self.status = "running"

    def stop(self, timeout: int = 0) -> None:
        pass

    def remove(self, force: bool = False) -> None:
        self.removed.append(force)


def _make_acp_manager(captured: dict, networks: list[str] | None = None):
    class _AcpCapturingDockerManager:
        def ensure_network(self, name: str) -> None:
            pass

        def networks_with_running_containers(self) -> list[str]:
            return list(networks or [])

        def connect_network(self, container, network: str) -> None:  # type: ignore[no-untyped-def]
            captured["connected_network"] = network

        def pull_image(self, image: str, auto_clean: bool = False) -> None:
            pass

        def resolve_launch_command(self, image: str, command: list[str] | None) -> list[str]:
            return command or ["noop"]

        def run_agent(self, **kwargs) -> object:  # type: ignore[no-untyped-def]
            captured.update(kwargs)
            container = _AcpContainer()
            captured["container"] = container
            return container

        def attach_stdio(  # type: ignore[no-untyped-def]
            self,
            container,
            logger=None,
            on_attached=None,
            auto_remove=False,
            initial_stdin=b"",
        ) -> int:
            captured["attach_stdio_called"] = True
            captured["attach_auto_remove"] = auto_remove
            captured["initial_stdin"] = initial_stdin
            if on_attached is not None:
                on_attached()
                captured["container_started_by_attach"] = container.started
            return 0

    return _AcpCapturingDockerManager


class _FakeSessionLogger:
    def __init__(self, *_args, **_kwargs) -> None:
        pass

    def open_session(self, **_kwargs) -> None:
        pass

    def close_session(self, *_args, **_kwargs) -> None:
        pass


# `--acp` binds the workspace onto its own host path, which a Linux container
# cannot do with a Windows path: run() aborts at _acp_workspace_mount_path
# before any container is created. Windows users run ACP mode from WSL2, where
# the workspace path is POSIX — so these tests exercise the supported host, and
# only native-Windows interpreters skip.
_requires_posix_workspace = pytest.mark.skipif(
    os.name == "nt",
    reason="ACP mode runs from WSL2 on Windows, where workspace paths are POSIX",
)


@pytest.fixture()
def _acp_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Common stubs for ACP run tests; returns the workspace dir."""
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setattr(run_cmd, "SessionLogger", _FakeSessionLogger)
    # No editor on the test's stdin: run() then skips the ACP handshake, as it
    # does when stdin has no fd. Tests that script an editor override this.
    monkeypatch.setattr(run_cmd, "_open_acp_channel", lambda: None)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return workspace


def _acp_line(message: dict) -> bytes:
    return json.dumps(message).encode() + b"\n"


def _acp_initialize(request_id: object = 7, *, form: bool = True) -> bytes:
    capabilities: dict = {"fs": {"readTextFile": True, "writeTextFile": True}}
    if form:
        capabilities["elicitation"] = {"form": {}, "url": {}}
    return _acp_line(
        {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "initialize",
            "params": {"protocolVersion": 1, "clientCapabilities": capabilities},
        },
    )


def _acp_form_answer(content: dict | None, request_id: str = "vp-1") -> bytes:
    result: dict = {"action": "decline"}
    if content is not None:
        result = {"action": "accept", "content": content}
    return _acp_line({"jsonrpc": "2.0", "id": request_id, "result": result})


def _script_acp_editor(
    monkeypatch: pytest.MonkeyPatch,
    script: bytes,
) -> tuple[list[dict], list]:
    """Wire run() to an editor that wrote *script* on a pipe and then hung up.

    Returns the frames vp sends back (parsed) and the exit guards it
    registered, so a test can fire the guard the way interpreter exit would.
    """
    read_fd, write_fd = os.pipe()
    os.write(write_fd, script)
    os.close(write_fd)
    raw: list[bytes] = []
    channel = AcpClientChannel(read_fd, raw.append)
    monkeypatch.setattr(run_cmd, "_open_acp_channel", lambda: channel)
    guards: list = []
    monkeypatch.setattr(acp_mod.atexit, "register", guards.append)

    class _Sent(list):
        def __iter__(self):  # type: ignore[no-untyped-def]
            return iter(json.loads(item) for item in raw)

        def __len__(self) -> int:
            return len(raw)

        def __getitem__(self, index):  # type: ignore[no-untyped-def]
            return json.loads(raw[index])

    return _Sent(), guards


@_requires_posix_workspace
def test_acp_hermes_maps_host_user_onto_runtime_user_on_rootless_podman(
    monkeypatch,
    _acp_env,
) -> None:
    captured: dict = {}
    manager_cls = _make_acp_manager(captured)
    monkeypatch.setattr(manager_cls, "is_rootless_podman", lambda self: True, raising=False)
    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())
    monkeypatch.setattr(run_cmd, "DockerManager", manager_cls)

    run_cmd.run(agent="hermes", workspace=_acp_env, acp=True)

    assert captured["userns_mode"] == "keep-id:uid=10000,gid=10000"
    assert captured["user"] == "0:0"


@_requires_posix_workspace
@pytest.mark.parametrize(
    ("agent", "command"),
    [
        ("claude", ["npx", "-y", "@agentclientprotocol/claude-agent-acp"]),
        ("hermes", ["hermes-acp"]),
        ("cline", ["cline", "--acp"]),
        ("cursor", ["cursor-agent", "acp"]),
    ],
)
def test_acp_uses_acp_command_and_stdio_container(monkeypatch, _acp_env, agent, command) -> None:
    captured: dict = {}
    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())
    monkeypatch.setattr(run_cmd, "DockerManager", _make_acp_manager(captured))

    run_cmd.run(agent=agent, workspace=_acp_env, acp=True)

    assert captured["command"] == command
    assert captured["start"] is False
    assert captured["tty"] is False
    assert captured["workspace_mount_path"] == str(_acp_env)
    assert captured["attach_stdio_called"] is True
    assert captured["container_started_by_attach"] is True
    # The attach needs the AutoRemove setting to pick the right wait condition.
    assert captured["attach_auto_remove"] is True


@_requires_posix_workspace
def test_acp_config_override_wins_over_default(monkeypatch, _acp_env) -> None:
    captured: dict = {}
    config = _make_config()
    config["agents"] = {
        "claude": {"env": {}, "init": [], "acp_command": ["custom-acp", "--serve"]},
    }
    monkeypatch.setattr(run_cmd, "get_config", lambda: config)
    monkeypatch.setattr(run_cmd, "DockerManager", _make_acp_manager(captured))

    run_cmd.run(agent="claude", workspace=_acp_env, acp=True)

    assert captured["command"] == ["custom-acp", "--serve"]


def test_acp_unsupported_agent_aborts(monkeypatch, _acp_env) -> None:
    captured: dict = {}
    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())
    monkeypatch.setattr(run_cmd, "DockerManager", _make_acp_manager(captured))

    with pytest.raises(typer.Exit) as exc:
        run_cmd.run(agent="tau", workspace=_acp_env, acp=True)

    assert exc.value.exit_code == 1
    assert "command" not in captured


def test_acp_detach_aborts(monkeypatch, _acp_env) -> None:
    captured: dict = {}
    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())
    monkeypatch.setattr(run_cmd, "DockerManager", _make_acp_manager(captured))

    with pytest.raises(typer.Exit) as exc:
        run_cmd.run(agent="claude", workspace=_acp_env, acp=True, detach=True)

    assert exc.value.exit_code == 1
    assert "command" not in captured


@_requires_posix_workspace
def test_acp_skips_herdr_hint(monkeypatch, _acp_env) -> None:
    captured: dict = {}
    calls: dict = {}

    def _fake_hint(agent, config, no_herdr=False):
        calls["no_herdr"] = no_herdr

    monkeypatch.setattr(run_cmd, "_reexec_with_herdr_hint", _fake_hint)
    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())
    monkeypatch.setattr(run_cmd, "DockerManager", _make_acp_manager(captured))

    run_cmd.run(agent="claude", workspace=_acp_env, acp=True)

    assert calls["no_herdr"] is True


@_requires_posix_workspace
def test_acp_ignores_ikwid_with_warning(monkeypatch, _acp_env) -> None:
    captured: dict = {}
    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())
    monkeypatch.setattr(run_cmd, "DockerManager", _make_acp_manager(captured))

    run_cmd.run(agent="claude", workspace=_acp_env, acp=True, ikwid=True)

    assert captured["command"] == ["npx", "-y", "@agentclientprotocol/claude-agent-acp"]


@_requires_posix_workspace
def test_acp_replays_the_editor_initialize_into_the_container(monkeypatch, _acp_env) -> None:
    captured: dict = {}
    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())
    monkeypatch.setattr(run_cmd, "DockerManager", _make_acp_manager(captured))
    sent, guards = _script_acp_editor(monkeypatch, _acp_initialize(7))

    run_cmd.run(agent="claude", workspace=_acp_env, acp=True)

    # The adapter gets the untouched request and answers it itself: vp wrote
    # nothing, and its exit guard stays quiet once the container took over.
    assert captured["initial_stdin"] == _acp_initialize(7)
    assert len(sent) == 0
    guards[0]()
    assert len(sent) == 0


@_requires_posix_workspace
def test_acp_asks_the_editor_before_allowing_the_workspace(monkeypatch, _acp_env) -> None:
    captured: dict = {}
    allowed: list[Path] = []
    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())
    monkeypatch.setattr(run_cmd, "DockerManager", _make_acp_manager(captured))
    monkeypatch.setattr(run_cmd, "is_dir_allowed", lambda p: False)
    monkeypatch.setattr(run_cmd, "add_allowed_dir", allowed.append)
    sent, _ = _script_acp_editor(
        monkeypatch,
        _acp_initialize(7) + _acp_form_answer({"decision": "allow_always"}),
    )

    run_cmd.run(agent="claude", workspace=_acp_env, acp=True)

    question = sent[0]
    assert question["method"] == "elicitation/create"
    assert question["params"]["mode"] == "form"
    assert question["params"]["requestId"] == 7
    assert str(_acp_env) in question["params"]["message"]
    decision = question["params"]["requestedSchema"]["properties"]["decision"]
    assert decision["enum"] == ["allow_always", "allow_once", "reject"]
    assert allowed == [_acp_env]
    assert captured["workspace"] == _acp_env
    # The editor's answer was for vp; only initialize reaches the adapter.
    assert captured["initial_stdin"] == _acp_initialize(7)


@_requires_posix_workspace
def test_acp_allow_once_runs_without_touching_the_allow_list(monkeypatch, _acp_env) -> None:
    captured: dict = {}
    allowed: list[Path] = []
    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())
    monkeypatch.setattr(run_cmd, "DockerManager", _make_acp_manager(captured))
    monkeypatch.setattr(run_cmd, "is_dir_allowed", lambda p: False)
    monkeypatch.setattr(run_cmd, "add_allowed_dir", allowed.append)
    _script_acp_editor(
        monkeypatch,
        _acp_initialize() + _acp_form_answer({"decision": "allow_once"}),
    )

    run_cmd.run(agent="claude", workspace=_acp_env, acp=True)

    assert allowed == []
    assert captured["attach_stdio_called"] is True


@_requires_posix_workspace
def test_acp_rejected_workspace_becomes_an_initialize_error(monkeypatch, _acp_env) -> None:
    captured: dict = {}
    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())
    monkeypatch.setattr(run_cmd, "DockerManager", _make_acp_manager(captured))
    monkeypatch.setattr(run_cmd, "is_dir_allowed", lambda p: False)
    sent, guards = _script_acp_editor(monkeypatch, _acp_initialize(7) + _acp_form_answer(None))

    with pytest.raises(typer.Exit) as excinfo:
        run_cmd.run(agent="claude", workspace=_acp_env, acp=True)

    assert excinfo.value.exit_code == 1
    assert "container" not in captured
    guards[0]()  # what interpreter exit does
    reply = sent[1]
    assert reply["id"] == 7
    assert reply["error"]["code"] == -32603
    assert "was not allowed" in reply["error"]["message"]


@_requires_posix_workspace
def test_acp_editor_without_forms_gets_the_allow_dir_hint(monkeypatch, _acp_env) -> None:
    captured: dict = {}
    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())
    monkeypatch.setattr(run_cmd, "DockerManager", _make_acp_manager(captured))
    monkeypatch.setattr(run_cmd, "is_dir_allowed", lambda p: False)
    sent, guards = _script_acp_editor(monkeypatch, _acp_initialize(7, form=False))

    with pytest.raises(typer.Exit):
        run_cmd.run(agent="claude", workspace=_acp_env, acp=True)

    guards[0]()
    assert len(sent) == 1
    assert sent[0]["id"] == 7
    assert f"vp config allow-dir {_acp_env}" in sent[0]["error"]["message"]


@_requires_posix_workspace
def test_acp_compose_network_question_goes_to_the_editor(monkeypatch, _acp_env) -> None:
    captured: dict = {}
    (_acp_env / "compose.yml").write_text("services: {}\n")
    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())
    monkeypatch.setattr(
        run_cmd,
        "DockerManager",
        _make_acp_manager(captured, networks=["web_default", "vibepod-network"]),
    )
    sent, _ = _script_acp_editor(
        monkeypatch,
        _acp_initialize() + _acp_form_answer({"network": "web_default"}),
    )

    run_cmd.run(agent="claude", workspace=_acp_env, acp=True)

    network = sent[0]["params"]["requestedSchema"]["properties"]["network"]
    assert network["enum"] == ["none", "web_default"]
    assert captured["connected_network"] == "web_default"


@_requires_posix_workspace
def test_acp_declined_network_question_connects_nothing(monkeypatch, _acp_env) -> None:
    captured: dict = {}
    (_acp_env / "compose.yml").write_text("services: {}\n")
    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())
    monkeypatch.setattr(run_cmd, "DockerManager", _make_acp_manager(captured, networks=["web"]))
    _script_acp_editor(monkeypatch, _acp_initialize() + _acp_form_answer(None))

    run_cmd.run(agent="claude", workspace=_acp_env, acp=True)

    assert "connected_network" not in captured
    assert captured["attach_stdio_called"] is True


@_requires_posix_workspace
def test_acp_editor_hanging_up_before_initialize_aborts(monkeypatch, _acp_env) -> None:
    captured: dict = {}
    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())
    monkeypatch.setattr(run_cmd, "DockerManager", _make_acp_manager(captured))
    _script_acp_editor(monkeypatch, b"")

    with pytest.raises(typer.Exit):
        run_cmd.run(agent="claude", workspace=_acp_env, acp=True)

    assert "container" not in captured


def test_open_acp_channel_requires_a_real_stdin_fd(monkeypatch) -> None:
    import io
    import types

    class _NoFd:
        def fileno(self) -> int:
            raise ValueError("no fd")

    monkeypatch.setattr(run_cmd.sys, "stdin", _NoFd())
    assert run_cmd._open_acp_channel() is None

    read_fd, write_fd = os.pipe()
    os.write(write_fd, _acp_initialize(5))
    os.close(write_fd)
    out = io.BytesIO()
    monkeypatch.setattr(run_cmd.sys, "stdin", types.SimpleNamespace(fileno=lambda: read_fd))
    monkeypatch.setattr(run_cmd.sys, "stdout", types.SimpleNamespace(buffer=out))
    channel = run_cmd._open_acp_channel()
    assert channel is not None
    assert channel.wait_for_initialize() is True
    channel.fail_initialize("x")
    assert json.loads(out.getvalue())["id"] == 5
    os.close(read_fd)


@_requires_posix_workspace
def test_acp_workspace_mount_path_accepts_a_posix_workspace(tmp_path: Path) -> None:
    spec = get_agent_spec("claude")
    good = run_cmd._acp_workspace_mount_path(tmp_path / "proj", spec)
    assert good == str(tmp_path / "proj")


def test_acp_workspace_mount_path_accepts_wsl_paths() -> None:
    """WSL2 is the supported Windows route, so its paths must pass the guard.

    Both shapes matter: a project on the distro filesystem, and one on a
    Windows drive reached through /mnt (which works for the mount, but is the
    setup that silently mismatches paths — see docs/acp.md).
    """
    spec = get_agent_spec("claude")
    # PurePosixPath, not Path: a native-Windows interpreter would stringify
    # these with backslashes and the assertion would test nothing.
    for wsl_path in ("/home/you/proj", "/mnt/c/dev/proj"):
        assert run_cmd._acp_workspace_mount_path(PurePosixPath(wsl_path), spec) == wsl_path


@pytest.mark.parametrize("workspace", ["/opt/hermes", "/opt/hermes/project", "/opt"])
def test_hermes_acp_rejects_installation_overlap(workspace: str) -> None:
    with pytest.raises(typer.Exit):
        run_cmd._acp_workspace_mount_path(PurePosixPath(workspace), get_agent_spec("hermes"))


@pytest.mark.parametrize(
    ("agent", "workspace"),
    [
        ("claude", "/opt/junie/project"),
        ("claude", "/opt/hermes/project"),
        ("junie", "/opt/hermes"),
        ("hermes", "/opt/junie"),
        ("claude", "/opt/cursor-agent/project"),
        ("cursor", "/opt/junie"),
    ],
)
def test_acp_reserves_install_roots_only_for_their_agent(agent: str, workspace: str) -> None:
    path = PurePosixPath(workspace)
    assert run_cmd._acp_workspace_mount_path(path, get_agent_spec(agent)) == workspace


@pytest.mark.parametrize("agent", ["hermes", "claude"])
def test_acp_allows_unrelated_opt_workspace(agent: str) -> None:
    workspace = PurePosixPath("/opt/hermes-project")
    assert run_cmd._acp_workspace_mount_path(workspace, get_agent_spec(agent)) == str(workspace)


def test_acp_workspace_mount_path_guard(tmp_path: Path) -> None:
    spec = get_agent_spec("claude")

    # On Windows these are rejected by the POSIX check rather than the
    # reserved-path check — a different reason, but the same right outcome.
    for reserved in ("/workspace", "/config", "/etc/vibepod", "/usr/local", "/claude"):
        with pytest.raises(typer.Exit):
            run_cmd._acp_workspace_mount_path(Path(reserved), spec)

    # A host path containing a reserved mount target also collides.
    with pytest.raises(typer.Exit):
        run_cmd._acp_workspace_mount_path(Path("/tmp"), spec)

    # Non-POSIX paths (Windows hosts) are rejected.
    with pytest.raises(typer.Exit):
        run_cmd._acp_workspace_mount_path(Path("C:\\projects\\demo"), spec)


@_requires_posix_workspace
def test_acp_routes_console_to_stderr(monkeypatch, _acp_env) -> None:
    from vibepod.utils import console as console_mod

    captured: dict = {}
    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())
    monkeypatch.setattr(run_cmd, "DockerManager", _make_acp_manager(captured))

    run_cmd.run(agent="claude", workspace=_acp_env, acp=True)

    # The conftest fixture flips the shared console back after the test.
    assert console_mod.console.stderr is True


def test_acp_detach_conflict_is_reported_on_stderr(monkeypatch, _acp_env, capsys) -> None:
    """Even the earliest --acp error must stay off the JSON-RPC stream."""
    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())

    with pytest.raises(typer.Exit):
        run_cmd.run(agent="claude", workspace=_acp_env, acp=True, detach=True)

    out, err = capsys.readouterr()
    assert out == ""
    assert "--detach" in err


@_requires_posix_workspace
def test_acp_init_commands_keep_the_acp_command(monkeypatch, _acp_env) -> None:
    """The init wrapper needs an explicit argv; in ACP mode that is the adapter."""
    captured: dict = {}
    config = _make_config()
    config["agents"]["claude"]["init"] = ["echo hi"]
    monkeypatch.setattr(run_cmd, "get_config", lambda: config)
    monkeypatch.setattr(run_cmd, "DockerManager", _make_acp_manager(captured))

    run_cmd.run(agent="claude", workspace=_acp_env, acp=True)

    assert captured["command"] == ["npx", "-y", "@agentclientprotocol/claude-agent-acp"]
    assert captured["entrypoint"] == run_cmd._init_entrypoint(["echo hi"])


@_requires_posix_workspace
def test_acp_adapter_exit_code_propagates(monkeypatch, _acp_env) -> None:
    captured: dict = {}

    class _CrashingAdapterManager(_make_acp_manager(captured)):
        def attach_stdio(  # type: ignore[no-untyped-def]
            self,
            container,
            logger=None,
            on_attached=None,
            auto_remove=False,
            initial_stdin=b"",
        ) -> int:
            if on_attached is not None:
                on_attached()
            return 7

    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())
    monkeypatch.setattr(run_cmd, "DockerManager", _CrashingAdapterManager)

    with pytest.raises(typer.Exit) as exc:
        run_cmd.run(agent="claude", workspace=_acp_env, acp=True)

    assert exc.value.exit_code == 7


@_requires_posix_workspace
def test_acp_attach_failure_removes_the_created_container(monkeypatch, _acp_env) -> None:
    """AutoRemove never fires for a container that was created but not started."""
    captured: dict = {}

    class _AttachFailsManager(_make_acp_manager(captured)):
        def attach_stdio(  # type: ignore[no-untyped-def]
            self,
            container,
            logger=None,
            on_attached=None,
            auto_remove=False,
            initial_stdin=b"",
        ) -> int:
            raise DockerClientError("attach failed")

    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())
    monkeypatch.setattr(run_cmd, "DockerManager", _AttachFailsManager)

    with pytest.raises(DockerClientError):
        run_cmd.run(agent="claude", workspace=_acp_env, acp=True)

    container = captured["container"]
    assert container.started is False
    assert container.removed == [True]


@_requires_posix_workspace
def test_acp_mounts_the_unresolved_workspace_path_too(monkeypatch, _acp_env) -> None:
    """The editor sends the path as opened, while resolve() follows symlinks."""
    captured: dict = {}
    link = _acp_env.parent / "link"
    link.symlink_to(_acp_env, target_is_directory=True)
    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())
    monkeypatch.setattr(run_cmd, "DockerManager", _make_acp_manager(captured))

    run_cmd.run(agent="claude", workspace=link, acp=True)

    assert captured["workspace_mount_path"] == str(_acp_env)
    assert (str(_acp_env), str(link), "rw") in captured["extra_volumes"]


@_requires_posix_workspace
def test_acp_skips_the_alias_mount_for_a_plain_path(monkeypatch, _acp_env) -> None:
    captured: dict = {}
    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())
    monkeypatch.setattr(run_cmd, "DockerManager", _make_acp_manager(captured))

    run_cmd.run(agent="claude", workspace=_acp_env, acp=True)

    assert all(bind != str(_acp_env) for _, bind, _ in captured["extra_volumes"])


def test_resolve_acp_command_parses_string_overrides_like_a_shell() -> None:
    spec = get_agent_spec("claude")
    quoted = {"acp_command": "my-acp --config '/p/with space.json'"}

    assert run_cmd._resolve_acp_command(spec, quoted) == [
        "my-acp",
        "--config",
        "/p/with space.json",
    ]
    assert run_cmd._resolve_acp_command(spec, {}) == spec.acp_command
    # An empty override is "no adapter", not "run the image default".
    assert run_cmd._resolve_acp_command(spec, {"acp_command": ""}) is None
    assert run_cmd._resolve_acp_command(spec, {"acp_command": []}) is None


def test_cline_skill_paths_use_shared_agents_dir() -> None:
    """Cline reads ~/.agents/skills, and the image sets HOME to /config."""
    from vibepod.commands.run import _agent_skill_paths

    assert _agent_skill_paths("cline") == ["/config/.agents/skills"]


def test_junie_skill_paths_use_junie_home() -> None:
    """Junie reads user skills only from $JUNIE_HOME/skills, not ~/.agents/skills."""
    from vibepod.commands.run import _agent_skill_paths

    assert _agent_skill_paths("junie") == ["/config/.junie/skills"]
    assert _agent_skill_paths("junie", {"JUNIE_HOME": "/data/junie/"}) == ["/data/junie/skills"]
    # A relative JUNIE_HOME has no fixed container location; keep the default.
    assert _agent_skill_paths("junie", {"JUNIE_HOME": "junie"}) == ["/config/.junie/skills"]


def test_junie_skills_follow_junie_home_override(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    stub = _StubDockerManager()
    config = _make_config()
    config["agents"]["junie"] = {"env": {"JUNIE_HOME": "/data/junie"}, "init": []}
    monkeypatch.setattr(run_cmd, "get_config", lambda: config)
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)
    skill_dir = tmp_path / "skill"
    monkeypatch.setattr(
        run_cmd.skills_engine,
        "installed_skills",
        lambda workspace: {"review": type("Skill", (), {"path": skill_dir})()},
    )

    run_cmd.run(agent="junie", workspace=tmp_path, detach=True)

    assert stub.run_kwargs is not None
    assert (str(skill_dir), "/data/junie/skills/review", "ro") in stub.run_kwargs["extra_volumes"]


def test_junie_skills_are_not_mounted_inside_the_workspace(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    stub = _StubDockerManager()
    config = _make_config()
    config["agents"]["junie"] = {"env": {"JUNIE_HOME": "/workspace/.junie"}, "init": []}
    monkeypatch.setattr(run_cmd, "get_config", lambda: config)
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)
    skill_dir = tmp_path / "skill"
    monkeypatch.setattr(
        run_cmd.skills_engine,
        "installed_skills",
        lambda workspace: {"review": type("Skill", (), {"path": skill_dir})()},
    )

    run_cmd.run(agent="junie", workspace=tmp_path, detach=True)

    assert stub.run_kwargs is not None
    targets = [target for _, target, _ in stub.run_kwargs["extra_volumes"]]
    assert not [target for target in targets if target.startswith("/workspace/")]


@pytest.mark.parametrize("workspace", ["/opt/junie", "/opt/junie/project"])
def test_junie_acp_rejects_installation_overlap(workspace: str) -> None:
    with pytest.raises(typer.Exit):
        run_cmd._acp_workspace_mount_path(PurePosixPath(workspace), get_agent_spec("junie"))


@pytest.mark.parametrize("workspace", ["/opt/jcode", "/opt/jcode/project", "/opt"])
def test_jcode_acp_rejects_installation_overlap(workspace: str) -> None:
    with pytest.raises(typer.Exit):
        run_cmd._acp_workspace_mount_path(PurePosixPath(workspace), get_agent_spec("jcode"))


def test_cursor_skill_paths_use_shared_agents_dir() -> None:
    """Cursor reads ~/.agents/skills, and the image sets HOME to /config."""
    from vibepod.commands.run import _agent_skill_paths

    assert _agent_skill_paths("cursor") == ["/config/.agents/skills"]


@pytest.mark.parametrize("workspace", ["/opt/cursor-agent", "/opt/cursor-agent/project"])
def test_cursor_acp_rejects_installation_overlap(workspace: str) -> None:
    with pytest.raises(typer.Exit):
        run_cmd._acp_workspace_mount_path(PurePosixPath(workspace), get_agent_spec("cursor"))


def test_warp_skill_paths_use_shared_agents_dir() -> None:
    """Warp reads ~/.agents/skills, and the image sets HOME to /config."""
    from vibepod.commands.run import _agent_skill_paths

    assert _agent_skill_paths("warp") == ["/config/.agents/skills"]


def test_hermes_skill_paths_use_shared_agents_dir() -> None:
    """Hermes' skills live under the official image's /opt/data state volume."""
    from vibepod.commands.run import _agent_skill_paths

    assert _agent_skill_paths("hermes") == ["/opt/data/.agents/skills"]


def test_extend_write_roots_appends_missing_paths() -> None:
    from vibepod.commands.run import _extend_write_roots

    env = {"HERMES_WRITE_SAFE_ROOT": "/opt/data:/workspace"}
    _extend_write_roots(env, "HERMES_WRITE_SAFE_ROOT", ["/home/me/code", None])

    assert env["HERMES_WRITE_SAFE_ROOT"] == "/opt/data:/workspace:/home/me/code"


def test_extend_write_roots_is_idempotent_and_keeps_user_value() -> None:
    from vibepod.commands.run import _extend_write_roots

    # A user override of the variable must be extended, never replaced.
    env = {"HERMES_WRITE_SAFE_ROOT": "/custom"}
    _extend_write_roots(env, "HERMES_WRITE_SAFE_ROOT", ["/custom", "/home/me/code"])
    _extend_write_roots(env, "HERMES_WRITE_SAFE_ROOT", ["/home/me/code"])

    assert env["HERMES_WRITE_SAFE_ROOT"] == "/custom:/home/me/code"


def test_extend_write_roots_seeds_an_unset_variable() -> None:
    from vibepod.commands.run import _extend_write_roots

    env: dict[str, str] = {}
    _extend_write_roots(env, "HERMES_WRITE_SAFE_ROOT", ["/home/me/code"])

    assert env["HERMES_WRITE_SAFE_ROOT"] == "/home/me/code"


def test_run_passes_image_metadata_to_session_logger(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Attached runs persist image tag, hash, and agent version in the session row."""
    opened: dict = {}

    class _FakeLogger:
        def __init__(self, db_path, *, enabled=True):
            pass

        def open_session(self, **kwargs):
            opened.update(kwargs)
            return "sid"

        def close_session(self, exit_reason="normal"):
            pass

    class _AttachingDockerManager:
        def ensure_network(self, name: str) -> None:
            pass

        def networks_with_running_containers(self) -> list[str]:
            return []

        def pull_image(self, image: str, auto_clean: bool = False) -> None:
            pass

        def attach_interactive(self, container, logger=None) -> None:
            pass

        def run_agent(self, **kwargs) -> object:
            image = type(
                "_Image",
                (),
                {
                    "id": "sha256:" + "e" * 64,
                    "labels": {"vibepod.agent.version": "3.0.1"},
                },
            )()
            return type(
                "_Container",
                (),
                {
                    "name": "vibepod-claude-test",
                    "id": "abc123",
                    "status": "running",
                    "attrs": {"NetworkSettings": {"Networks": {}}},
                    "reload": lambda self: None,
                    "labels": {},
                    "logs": lambda self, **kw: b"",
                    "image": image,
                },
            )()

    config = _make_config()
    config["logging"] = {"enabled": True, "db_path": str(tmp_path / "logs.db")}
    monkeypatch.setattr(run_cmd, "get_config", lambda: config)
    monkeypatch.setattr(run_cmd, "DockerManager", _AttachingDockerManager)
    monkeypatch.setattr(run_cmd, "SessionLogger", _FakeLogger)

    run_cmd.run(agent="claude", workspace=tmp_path, detach=False)

    assert opened["image_tag"] == "latest"
    assert opened["image_hash"] == "sha256:" + "e" * 64
    assert opened["agent_version"] == "3.0.1"


def test_run_skips_image_inspection_when_logging_disabled(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """With logging off, the extra image-inspect API call never happens."""
    inspections = {"count": 0}

    class _CountingContainer:
        name = "vibepod-claude-test"
        id = "abc123"
        status = "running"
        attrs = {"NetworkSettings": {"Networks": {}}}
        labels: dict = {}

        def reload(self) -> None:
            pass

        def logs(self, **kw) -> bytes:
            return b""

        @property
        def image(self) -> object:
            inspections["count"] += 1
            return object()

    class _AttachingDockerManager:
        def ensure_network(self, name: str) -> None:
            pass

        def networks_with_running_containers(self) -> list[str]:
            return []

        def pull_image(self, image: str, auto_clean: bool = False) -> None:
            pass

        def attach_interactive(self, container, logger=None) -> None:
            pass

        def run_agent(self, **kwargs) -> object:
            return _CountingContainer()

    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())
    monkeypatch.setattr(run_cmd, "DockerManager", _AttachingDockerManager)

    run_cmd.run(agent="claude", workspace=tmp_path, detach=False)

    assert inspections["count"] == 0


@pytest.mark.skipif(os.name == "nt", reason="SELinux relabeling only applies to POSIX host paths")
def test_run_relabels_vibepod_mounts_but_not_user_volumes(
    monkeypatch,
    _tmp_config_root,
) -> None:
    """On SELinux hosts VibePod relabels its own dirs; a user's volumes keep their mode."""
    from vibepod.core import docker as docker_mod

    enforce = _tmp_config_root / "enforce"
    enforce.write_text("1\n")
    monkeypatch.setattr(docker_mod, "_SELINUX_ENFORCE_PATH", str(enforce))
    monkeypatch.setenv("VP_SELINUX_RELABEL", "true")
    workspace = _tmp_config_root / "workspace"
    workspace.mkdir()
    shared = _tmp_config_root / "shared"
    shared.mkdir()
    stub = _PortCapturingManager()
    monkeypatch.setattr(run_cmd, "get_config", lambda: _ports_config("opencode", None))
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)

    result = CliRunner().invoke(
        app,
        ["run", "opencode", "-w", str(workspace), "--detach", "-v", f"{shared}:/shared:ro"],
    )

    assert result.exit_code == 0, result.output
    assert stub.run_kwargs is not None
    modes = {target: mode for _, target, mode in stub.run_kwargs["extra_volumes"]}
    assert modes["/root/.config/opencode"] == "rw,z"
    assert modes["/shared"] == "ro"


@pytest.mark.skipif(os.name == "nt", reason="SELinux relabeling only applies to POSIX host paths")
def test_run_does_not_relabel_on_selinux_host_by_default(
    monkeypatch,
    _tmp_config_root,
) -> None:
    """Relabeling is opt-in: without `selinux_relabel` no mount gains `z`."""
    from vibepod.core import docker as docker_mod

    enforce = _tmp_config_root / "enforce"
    enforce.write_text("1\n")
    monkeypatch.setattr(docker_mod, "_SELINUX_ENFORCE_PATH", str(enforce))
    workspace = _tmp_config_root / "workspace"
    workspace.mkdir()
    stub = _PortCapturingManager()
    monkeypatch.setattr(run_cmd, "get_config", lambda: _ports_config("opencode", None))
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)

    result = CliRunner().invoke(app, ["run", "opencode", "-w", str(workspace), "--detach"])

    assert result.exit_code == 0, result.output
    assert stub.run_kwargs is not None
    modes = [mode for _, _, mode in stub.run_kwargs["extra_volumes"]]
    assert modes
    assert not any("z" in mode.split(",") for mode in modes)


# --workspace-system-path: bind the workspace a second time at its host path.

_requires_posix_host_path = pytest.mark.skipif(
    os.name == "nt",
    reason="the host-path mount target must be an absolute POSIX path",
)


def _invoke_system_path_run(monkeypatch, config: dict, args: list[str]):
    stub = _PortCapturingManager()
    monkeypatch.setattr(run_cmd, "get_config", lambda: config)
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)
    result = CliRunner().invoke(app, ["run", *args, "--detach"])
    return stub, result


def _workspace_binds(run_kwargs: dict, workspace: Path) -> list[tuple[str, str, str]]:
    return [vol for vol in run_kwargs["extra_volumes"] if vol[0] == str(workspace)]


def test_run_without_workspace_system_path_keeps_only_workspace_mount(
    monkeypatch,
    _tmp_config_root,
) -> None:
    workspace = _tmp_config_root / "workspace"
    workspace.mkdir()

    stub, result = _invoke_system_path_run(
        monkeypatch,
        _volumes_config(None),
        ["claude", "-w", str(workspace)],
    )

    assert result.exit_code == 0, result.output
    assert stub.run_kwargs is not None
    assert stub.run_kwargs["workspace"] == workspace
    assert stub.run_kwargs["workspace_mount_path"] is None
    assert _workspace_binds(stub.run_kwargs, workspace) == []


@_requires_posix_host_path
def test_run_workspace_system_path_adds_host_path_mount(monkeypatch, _tmp_config_root) -> None:
    workspace = _tmp_config_root / "workspace"
    workspace.mkdir()

    stub, result = _invoke_system_path_run(
        monkeypatch,
        _volumes_config(None),
        ["claude", "-w", str(workspace), "--workspace-system-path"],
    )

    assert result.exit_code == 0, result.output
    assert stub.run_kwargs is not None
    # /workspace stays the primary mount and the working directory.
    assert stub.run_kwargs["workspace"] == workspace
    assert stub.run_kwargs["workspace_mount_path"] is None
    assert _workspace_binds(stub.run_kwargs, workspace) == [
        (str(workspace), str(workspace), "rw"),
    ]


@_requires_posix_host_path
def test_run_workspace_system_path_defaults_to_the_cwd(monkeypatch, _tmp_config_root) -> None:
    workspace = _tmp_config_root / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)

    stub, result = _invoke_system_path_run(
        monkeypatch,
        _volumes_config(None),
        ["claude", "--workspace-system-path"],
    )

    assert result.exit_code == 0, result.output
    assert stub.run_kwargs is not None
    assert _workspace_binds(stub.run_kwargs, workspace) == [
        (str(workspace), str(workspace), "rw"),
    ]


@_requires_posix_host_path
def test_agent_alias_accepts_workspace_system_path(monkeypatch, _tmp_config_root) -> None:
    workspace = _tmp_config_root / "workspace"
    workspace.mkdir()
    stub = _PortCapturingManager()
    monkeypatch.setattr(run_cmd, "get_config", lambda: _volumes_config(None))
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: stub)

    result = CliRunner().invoke(
        app,
        ["claude", "-w", str(workspace), "--workspace-system-path", "--detach"],
    )

    assert result.exit_code == 0, result.output
    assert stub.run_kwargs is not None
    assert (str(workspace), str(workspace), "rw") in stub.run_kwargs["extra_volumes"]


@_requires_posix_host_path
def test_run_workspace_system_path_with_additional_volumes(monkeypatch, _tmp_config_root) -> None:
    workspace = _tmp_config_root / "workspace"
    (workspace / "fixtures").mkdir(parents=True)
    shared = _tmp_config_root / "shared"
    shared.mkdir()
    monkeypatch.chdir(_tmp_config_root)

    stub, result = _invoke_system_path_run(
        monkeypatch,
        _volumes_config(["./fixtures:/fixtures:ro"]),
        [
            "claude",
            "-w",
            str(workspace),
            "--workspace-system-path",
            "-v",
            "./shared:/shared",
            "-v",
            str(shared),
            # Nested under the host-path mount, like /workspace/... nests.
            "-v",
            f"cache:{workspace}/node_modules",
        ],
    )

    assert result.exit_code == 0, result.output
    assert stub.run_kwargs is not None
    volumes = stub.run_kwargs["extra_volumes"]
    assert (str(workspace), str(workspace), "rw") in volumes
    assert (str(workspace / "fixtures"), "/fixtures", "ro") in volumes
    assert (str(shared), "/shared", "rw") in volumes
    assert (str(shared), str(shared), "rw") in volumes
    assert ("cache", f"{workspace}/node_modules", "rw") in volumes


@_requires_posix_host_path
def test_run_workspace_system_path_rejects_volume_at_same_target(
    monkeypatch,
    _tmp_config_root,
) -> None:
    workspace = _tmp_config_root / "workspace"
    workspace.mkdir()

    stub, result = _invoke_system_path_run(
        monkeypatch,
        _volumes_config(None),
        ["claude", "-w", str(workspace), "--workspace-system-path", "-v", str(workspace)],
    )

    assert result.exit_code != 0
    # The message embeds the temp path, so Rich wraps the error panel wherever
    # that path's length puts the 80-column edge (mid-phrase under macOS's
    # /private/var/folders/...). Match on the de-styled, unwrapped text.
    plain_output = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    assert "already mounted by VibePod" in " ".join(plain_output.replace("│", " ").split())
    assert stub.run_kwargs is None


@_requires_posix_host_path
def test_run_workspace_system_path_binds_the_symlinked_spelling_too(
    monkeypatch,
    _tmp_config_root,
) -> None:
    workspace = _tmp_config_root / "workspace"
    workspace.mkdir()
    link = _tmp_config_root / "link"
    link.symlink_to(workspace, target_is_directory=True)

    stub, result = _invoke_system_path_run(
        monkeypatch,
        _volumes_config(None),
        ["claude", "-w", str(link), "--workspace-system-path"],
    )

    assert result.exit_code == 0, result.output
    assert stub.run_kwargs is not None
    assert _workspace_binds(stub.run_kwargs, workspace) == [
        (str(workspace), str(workspace), "rw"),
        (str(workspace), str(link), "rw"),
    ]


@_requires_posix_host_path
def test_run_workspace_system_path_binds_the_shell_cwd_spelling(
    monkeypatch,
    _tmp_config_root,
) -> None:
    workspace = _tmp_config_root / "workspace"
    workspace.mkdir()
    link = _tmp_config_root / "link"
    link.symlink_to(workspace, target_is_directory=True)
    # The process cwd is always physical; the shell keeps the symlinked
    # spelling in $PWD.
    monkeypatch.chdir(link)
    monkeypatch.setenv("PWD", str(link))

    stub, result = _invoke_system_path_run(
        monkeypatch,
        _volumes_config(None),
        ["claude", "--workspace-system-path"],
    )

    assert result.exit_code == 0, result.output
    assert stub.run_kwargs is not None
    assert _workspace_binds(stub.run_kwargs, workspace) == [
        (str(workspace), str(workspace), "rw"),
        (str(workspace), str(link), "rw"),
    ]


@_requires_posix_host_path
def test_run_workspace_system_path_ignores_a_stale_pwd(monkeypatch, _tmp_config_root) -> None:
    workspace = _tmp_config_root / "workspace"
    workspace.mkdir()
    elsewhere = _tmp_config_root / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(workspace)
    monkeypatch.setenv("PWD", str(elsewhere))

    stub, result = _invoke_system_path_run(
        monkeypatch,
        _volumes_config(None),
        ["claude", "--workspace-system-path"],
    )

    assert result.exit_code == 0, result.output
    assert stub.run_kwargs is not None
    assert _workspace_binds(stub.run_kwargs, workspace) == [
        (str(workspace), str(workspace), "rw"),
    ]


@_requires_posix_host_path
@pytest.mark.parametrize(
    ("agent", "host_path"),
    [
        ("claude", "/config/project"),
        ("claude", "/usr/local/src/project"),
        ("claude", "/tmp"),
        ("hermes", "/opt/hermes/project"),
    ],
)
def test_system_workspace_mount_rejects_reserved_paths(agent: str, host_path: str, capsys) -> None:
    path = Path(host_path)

    with pytest.raises(typer.Exit):
        run_cmd._system_workspace_mount_paths(path, path, get_agent_spec(agent))

    assert "--workspace-system-path cannot mount the workspace" in capsys.readouterr().out


def test_system_workspace_mount_rejects_non_posix_paths(capsys) -> None:
    path = PureWindowsPath("C:\\projects\\demo")

    with pytest.raises(typer.Exit):
        run_cmd._acp_workspace_mount_path(
            path,
            get_agent_spec("claude"),
            option="--workspace-system-path",
        )

    output = capsys.readouterr().out
    assert "--workspace-system-path requires a POSIX workspace path" in output
    assert "ACP" not in output


@_requires_posix_host_path
def test_system_workspace_mount_skips_a_workspace_already_at_workspace() -> None:
    path = Path("/workspace")

    assert run_cmd._system_workspace_mount_paths(path, path, get_agent_spec("claude")) == []


@_requires_posix_host_path
def test_acp_with_workspace_system_path_adds_no_duplicate_mount(monkeypatch, _acp_env) -> None:
    captured: dict = {}
    monkeypatch.setattr(run_cmd, "get_config", lambda: _make_config())
    monkeypatch.setattr(run_cmd, "DockerManager", _make_acp_manager(captured))

    run_cmd.run(agent="claude", workspace=_acp_env, acp=True, workspace_system_path=True)

    assert captured["workspace_mount_path"] == str(_acp_env)
    assert all(bind != str(_acp_env) for _, bind, _ in captured["extra_volumes"])
