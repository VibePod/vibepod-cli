"""Task command tests."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
import typer
from typer.testing import CliRunner

from vibepod.cli import app
from vibepod.commands import task as task_cmd
from vibepod.core import git_guard
from vibepod.core.agents import AGENT_SPECS
from vibepod.core.docker import DockerClientError
from vibepod.core.tasks import TaskStore

# ---------------------------------------------------------------------------
# Autouse: allow workspace dirs so prompts don't block
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _allow_all_dirs(monkeypatch):
    monkeypatch.setattr(task_cmd, "is_dir_allowed", lambda p: True)
    monkeypatch.setattr(
        task_cmd,
        "_start_timeout_watcher",
        lambda task_id, timeout_seconds: None,
    )
    monkeypatch.setattr(task_cmd, "start_redirect_watcher", lambda *args: None)


@pytest.fixture
def tmp_task_store(tmp_path, monkeypatch):
    """Redirect the task store to a fresh tmp path."""
    db_path = tmp_path / "tasks.db"
    monkeypatch.setattr(task_cmd, "_task_store", lambda: TaskStore(db_path))
    return TaskStore(db_path)


@pytest.fixture
def fake_ctx():
    """Minimal ctx stand-in for direct task_run() calls (no passthrough args)."""
    import types

    return types.SimpleNamespace(args=[])


def _make_config() -> dict:
    return {
        "default_agent": "claude",
        "auto_pull": False,
        "auto_remove": True,
        "network": "vibepod-network",
        "agents": {
            "claude": {"env": {}, "init": []},
            "codex": {"env": {}, "init": []},
            "auggie": {"env": {}, "init": []},
            "gemini": {"env": {}, "init": []},
        },
        "proxy": {"enabled": False, "strict": False},
        "logging": {"enabled": False},
    }


class _CapturingDockerManager:
    """Docker manager stub that records run_agent kwargs."""

    def __init__(self) -> None:
        self.run_kwargs: dict | None = None
        self.started = False

    def ensure_network(self, name: str) -> None:
        pass

    def networks_with_running_containers(self) -> list[str]:
        return []

    def pull_image(self, image: str, auto_clean: bool = False) -> None:
        pass

    def find_proxy(self) -> None:
        return None

    def ensure_proxy(self, **kwargs) -> None:
        pass

    def clean_untagged_images(self) -> int:
        return 0

    def resolve_launch_command(self, image: str, command: list[str] | None) -> list[str]:
        # Tests that exercise init commands or a None command can mock this;
        # the happy-path tests never hit it.
        return command or []

    def run_agent(self, **kwargs):
        self.run_kwargs = kwargs
        container = type(
            "_Container",
            (),
            {
                "id": "cid123456789012",
                "name": kwargs.get("name") or "vibepod-task-abcdef",
                "status": "running",
                "attrs": {"NetworkSettings": {"Networks": {}}},
                "reload": lambda self: None,
                "labels": {},
                "logs": lambda self, **kw: b"",
            },
        )()
        if kwargs.get("before_start") is not None:
            kwargs["before_start"](container)  # raises: the container never starts
        self.started = True
        return container


class _NoSocketMountManager(_CapturingDockerManager):
    """Engine that cannot bind-mount a host unix socket (any engine off Linux)."""

    def supports_host_socket_mounts(self) -> bool:
        return False


# ---------------------------------------------------------------------------
# AgentSpec.headless_prefix wiring
# ---------------------------------------------------------------------------


def test_headless_prefix_set_for_supported_agents() -> None:
    assert AGENT_SPECS["claude"].headless_prefix == ["-p"]
    assert AGENT_SPECS["codex"].headless_prefix == ["exec"]
    assert AGENT_SPECS["auggie"].headless_prefix == ["--print"]
    assert AGENT_SPECS["tau"].headless_prefix == ["-p"]
    assert AGENT_SPECS["jcode"].headless_prefix == ["run"]
    assert AGENT_SPECS["qwen"].headless_prefix == ["-p"]
    assert AGENT_SPECS["hermes"].headless_prefix == ["-z"]
    assert AGENT_SPECS["pi"].headless_prefix == ["--mode", "json"]
    assert AGENT_SPECS["cline"].headless_prefix == ["--act"]
    assert AGENT_SPECS["junie"].headless_prefix == ["--task"]
    assert AGENT_SPECS["cursor"].headless_prefix == ["--trust", "-p"]


def test_headless_prefix_none_for_unsupported_agents() -> None:
    assert AGENT_SPECS["gemini"].headless_prefix is None
    assert AGENT_SPECS["opencode"].headless_prefix is None
    assert AGENT_SPECS["vibe"].headless_prefix is None
    assert AGENT_SPECS["copilot"].headless_prefix is None
    assert AGENT_SPECS["warp"].headless_prefix is None


# ---------------------------------------------------------------------------
# task create — agent validation
# ---------------------------------------------------------------------------


def test_task_create_rejects_unknown_agent(monkeypatch, tmp_path, tmp_task_store) -> None:
    monkeypatch.setattr(task_cmd, "get_config", _make_config)

    with pytest.raises(typer.Exit) as exc:
        task_cmd.task_create(agent="nosuchthing", prompt="hi", workspace=tmp_path)
    assert exc.value.exit_code == 1


def test_task_create_rejects_agent_without_headless_prefix(
    monkeypatch,
    tmp_path,
    tmp_task_store,
) -> None:
    monkeypatch.setattr(task_cmd, "get_config", _make_config)

    with pytest.raises(typer.Exit) as exc:
        task_cmd.task_create(agent="gemini", prompt="hi", workspace=tmp_path)
    assert exc.value.exit_code == 1


# ---------------------------------------------------------------------------
# task create — happy path, command shape
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("agent", ["hermes"])
def test_hermes_rejects_global_llm_before_task_creation(
    monkeypatch,
    tmp_path,
    tmp_task_store,
    capsys,
    agent,
):
    cfg = _make_config()
    cfg["llm"] = {"enabled": True, "model": "proxy-only-model"}
    monkeypatch.setattr(task_cmd, "get_config", lambda: cfg)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: pytest.fail("must reject before Docker"))
    with pytest.raises(typer.Exit) as exc:
        task_cmd.task_create(agent=agent, prompt="hello", workspace=tmp_path)
    assert exc.value.exit_code == 1
    output = capsys.readouterr()
    assert "Hermes does not support VibePod's global LLM wiring" in output.out + output.err
    assert tmp_task_store.list() == []


def test_task_create_claude_builds_headless_command(monkeypatch, tmp_path, tmp_task_store) -> None:
    stub = _CapturingDockerManager()
    monkeypatch.setattr(task_cmd, "get_config", _make_config)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    task_cmd.task_create(agent="claude", prompt="do the thing", workspace=tmp_path)

    assert stub.run_kwargs is not None
    assert stub.run_kwargs["command"] == ["claude", "-p", "do the thing"]
    assert stub.run_kwargs["auto_remove"] is False
    assert stub.run_kwargs["agent"] == "claude"


def test_task_create_publishes_configured_ports(monkeypatch, tmp_path, tmp_task_store) -> None:
    stub = _CapturingDockerManager()
    cfg = _make_config()
    cfg["agents"]["claude"]["ports"] = ["8000:8000", "6000:6000/udp"]
    monkeypatch.setattr(task_cmd, "get_config", lambda: cfg)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    task_cmd.task_create(agent="claude", prompt="do the thing", workspace=tmp_path)

    assert stub.run_kwargs is not None
    assert stub.run_kwargs["ports"] == {"8000": ["8000"], "6000/udp": ["6000"]}


def test_task_create_skips_herdr_socket_mount_on_vm_backed_engine(
    monkeypatch,
    tmp_path,
    tmp_task_store,
) -> None:
    """A VM-backed engine can't bind-mount the herdr socket, but the run must not
    die and must still report the pane identity from the host."""
    stub = _NoSocketMountManager()
    monkeypatch.setattr(task_cmd, "get_config", _make_config)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)
    calls: dict = {}

    def _fake_apply(agent, config_dir, config, *, no_herdr, mount_socket=True):
        calls["mount_socket"] = mount_socket
        return ([], {}) if not mount_socket else ([("/s.sock", "/herdr/herdr.sock", "rw")], {})

    monkeypatch.setattr(task_cmd, "apply_herdr_if_enabled", _fake_apply)
    monkeypatch.setattr(task_cmd, "pane_reporting_enabled", lambda *a, **kw: True)
    monkeypatch.setattr(
        task_cmd,
        "report_pane_metadata",
        lambda agent: calls.setdefault("reported", agent),
    )
    monkeypatch.setenv("HERDR_PANE_ID", "pane-1")

    task_cmd.task_create(agent="claude", prompt="do the thing", workspace=tmp_path)

    assert calls["mount_socket"] is False
    assert stub.run_kwargs is not None
    assert all(dest != "/herdr/herdr.sock" for _, dest, _ in stub.run_kwargs["extra_volumes"])
    # host-side pane identity survives: it never goes through the container
    assert calls["reported"] == "claude"
    assert stub.run_kwargs["extra_labels"]["vibepod.herdr.pane"] == "pane-1"


def test_task_create_mounts_herdr_socket_on_native_engine(
    monkeypatch,
    tmp_path,
    tmp_task_store,
) -> None:
    stub = _CapturingDockerManager()
    monkeypatch.setattr(task_cmd, "get_config", _make_config)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)
    calls: dict = {}

    def _fake_apply(agent, config_dir, config, *, no_herdr, mount_socket=True):
        calls["mount_socket"] = mount_socket
        return ([], {}) if not mount_socket else ([("/s.sock", "/herdr/herdr.sock", "rw")], {})

    monkeypatch.setattr(task_cmd, "apply_herdr_if_enabled", _fake_apply)
    monkeypatch.setattr(task_cmd, "pane_reporting_enabled", lambda *a, **kw: True)
    monkeypatch.setattr(
        task_cmd,
        "report_pane_metadata",
        lambda agent: calls.setdefault("reported", agent),
    )
    monkeypatch.setenv("HERDR_PANE_ID", "pane-1")

    task_cmd.task_create(agent="claude", prompt="do the thing", workspace=tmp_path)

    assert calls["mount_socket"] is True
    assert stub.run_kwargs is not None
    assert any(dest == "/herdr/herdr.sock" for _, dest, _ in stub.run_kwargs["extra_volumes"])
    assert calls["reported"] == "claude"
    assert stub.run_kwargs["extra_labels"]["vibepod.herdr.pane"] == "pane-1"


def test_task_create_lacks_herdr_report_when_disabled(
    monkeypatch,
    tmp_path,
    tmp_task_store,
) -> None:
    """When herdr is disabled, no pane identity is reported and no label set."""
    stub = _CapturingDockerManager()
    monkeypatch.setattr(task_cmd, "get_config", _make_config)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)
    calls: dict = {}

    def _fake_apply(agent, config_dir, config, *, no_herdr, mount_socket=True):
        calls["mount_socket"] = mount_socket
        return ([], {})

    monkeypatch.setattr(task_cmd, "apply_herdr_if_enabled", _fake_apply)
    monkeypatch.setattr(task_cmd, "pane_reporting_enabled", lambda *a, **kw: False)
    monkeypatch.setattr(
        task_cmd,
        "report_pane_metadata",
        lambda agent: calls.setdefault("reported", agent),
    )
    monkeypatch.setenv("HERDR_PANE_ID", "pane-1")

    task_cmd.task_create(agent="claude", prompt="do the thing", workspace=tmp_path)

    assert stub.run_kwargs is not None
    assert "reported" not in calls
    assert "vibepod.herdr.pane" not in stub.run_kwargs["extra_labels"]


@pytest.mark.parametrize("herdr_enabled", [True, False])
@pytest.mark.parametrize(
    "failure",
    ["proxy", "launch", "reload", "exited", "store", "interrupt", None],
)
def test_task_create_cleans_up_herdr_only_on_failure(
    monkeypatch,
    tmp_path,
    tmp_task_store,
    herdr_enabled,
    failure,
) -> None:
    from unittest.mock import Mock

    stub = _NoSocketMountManager()
    container = stub.run_agent()
    container.stop = Mock()
    container.remove = Mock()
    stub.stop_container = Mock()
    stub.run_agent = Mock(return_value=container)
    config = _make_config()
    expected_error = typer.Exit
    if failure == "proxy":
        config["proxy"] = {
            "enabled": True,
            "strict": False,
            "db_path": str(tmp_path / "proxy.db"),
        }
        monkeypatch.setattr(
            task_cmd,
            "provision_proxy",
            Mock(side_effect=ValueError("proxy failed")),
        )
    elif failure == "launch":
        stub.run_agent.side_effect = RuntimeError("launch failed")
        expected_error = RuntimeError
    elif failure == "reload":
        container.reload = Mock(side_effect=RuntimeError("reload failed"))
        expected_error = RuntimeError
    elif failure == "exited":
        container.status = "exited"
    elif failure == "store":
        monkeypatch.setattr(
            tmp_task_store,
            "create",
            Mock(side_effect=RuntimeError("store failed")),
        )
        monkeypatch.setattr(task_cmd, "_task_store", lambda: tmp_task_store)
    elif failure == "interrupt":
        stub.run_agent.side_effect = KeyboardInterrupt
        expected_error = KeyboardInterrupt

    monkeypatch.setattr(task_cmd, "get_config", lambda: config)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)
    monkeypatch.setattr(task_cmd, "apply_herdr_if_enabled", lambda *a, **kw: ([], {}))
    monkeypatch.setattr(task_cmd, "pane_reporting_enabled", lambda *a, **kw: herdr_enabled)
    monkeypatch.setenv("HERDR_PANE_ID", "pane-1")
    report = Mock()
    release = Mock()
    clear = Mock()
    monkeypatch.setattr(task_cmd, "report_pane_metadata", report)
    monkeypatch.setattr(task_cmd, "release_agent", release)
    monkeypatch.setattr(task_cmd, "clear_pane_metadata", clear)

    if failure is None:
        task_cmd.task_create(agent="claude", prompt="test", workspace=tmp_path)
    else:
        with pytest.raises(expected_error):
            task_cmd.task_create(agent="claude", prompt="test", workspace=tmp_path)

    assert report.call_count == int(herdr_enabled)
    if herdr_enabled and failure is not None:
        release.assert_called_once_with("claude")
        clear.assert_called_once_with("claude")
    else:
        release.assert_not_called()
        clear.assert_not_called()


def test_task_create_rejects_invalid_ports_before_docker(
    monkeypatch,
    tmp_path,
    tmp_task_store,
) -> None:
    stub = _CapturingDockerManager()
    cfg = _make_config()
    cfg["agents"]["claude"]["ports"] = ["not-a-port"]
    monkeypatch.setattr(task_cmd, "get_config", lambda: cfg)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    with pytest.raises(typer.BadParameter, match=r"agents\.claude\.ports\[1\]"):
        task_cmd.task_create(agent="claude", prompt="do the thing", workspace=tmp_path)

    assert stub.run_kwargs is None
    assert tmp_task_store.list() == []


def test_task_create_mounts_configured_volumes(monkeypatch, tmp_path, tmp_task_store) -> None:
    (tmp_path / "fixtures").mkdir()
    stub = _CapturingDockerManager()
    cfg = _make_config()
    cfg["agents"]["claude"]["volumes"] = ["./fixtures:/fixtures:ro", "cache:/cache"]
    monkeypatch.setattr(task_cmd, "get_config", lambda: cfg)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    task_cmd.task_create(agent="claude", prompt="do the thing", workspace=tmp_path)

    assert stub.run_kwargs is not None
    extra_volumes = stub.run_kwargs["extra_volumes"]
    assert (str(tmp_path / "fixtures"), "/fixtures", "ro") in extra_volumes
    assert ("cache", "/cache", "rw") in extra_volumes


def test_task_create_refuses_a_writable_volume_with_the_workspace_git_metadata(
    monkeypatch,
    tmp_path,
    tmp_task_store,
) -> None:
    """The project config can name volumes, and the agent can write it."""
    clean = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True, env=clean)
    # The global config could turn the protection off.
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path / "vp"))
    monkeypatch.delenv("VP_PROTECT_GIT", raising=False)
    stub = _CapturingDockerManager()
    cfg = _make_config()
    cfg["agents"]["claude"]["volumes"] = [".:/alias"]
    monkeypatch.setattr(task_cmd, "get_config", lambda: cfg)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    with pytest.raises(typer.Exit):
        task_cmd.task_create(agent="claude", prompt="do the thing", workspace=tmp_path)

    assert stub.run_kwargs is None
    assert tmp_task_store.list() == []


def test_a_board_clone_refuses_a_writable_volume_with_its_protected_git_files(
    monkeypatch,
    tmp_path,
    tmp_task_store,
) -> None:
    """`vp board work` mounts the clone's git files read-only itself; a volume must not undo it."""
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path / "vp"))
    monkeypatch.delenv("VP_PROTECT_GIT", raising=False)
    clone = tmp_path / "clone"
    (clone / ".git" / "hooks").mkdir(parents=True)
    (clone / ".git" / "config").write_text("")
    board_mounts = [
        (str(clone / ".git" / "config"), "/workspace/.git/config", "ro"),
        (str(clone / ".git" / "hooks"), "/workspace/.git/hooks", "ro"),
    ]
    stub = _CapturingDockerManager()
    cfg = _make_config()
    cfg["agents"]["claude"]["volumes"] = [".:/alias"]
    monkeypatch.setattr(task_cmd, "get_config", lambda: cfg)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    with pytest.raises(typer.Exit):
        task_cmd.launch_task(
            agent="claude",
            prompt="do the thing",
            workspace=clone,
            extra_mounts=board_mounts,
        )
    assert stub.run_kwargs is None

    cfg["agents"]["claude"]["volumes"] = [".:/alias:ro"]
    task_cmd.launch_task(
        agent="claude",
        prompt="do the thing",
        workspace=clone,
        extra_mounts=board_mounts,
    )
    assert stub.run_kwargs is not None


def test_task_create_rejects_volume_over_managed_mount(
    monkeypatch,
    tmp_path,
    tmp_task_store,
) -> None:
    stub = _CapturingDockerManager()
    cfg = _make_config()
    cfg["agents"]["claude"]["volumes"] = ["cache:/workspace"]
    monkeypatch.setattr(task_cmd, "get_config", lambda: cfg)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    with pytest.raises(typer.BadParameter, match=r"already mounted by VibePod"):
        task_cmd.task_create(agent="claude", prompt="do the thing", workspace=tmp_path)

    assert stub.run_kwargs is None
    assert tmp_task_store.list() == []


def test_task_create_without_configured_ports_publishes_none(
    monkeypatch,
    tmp_path,
    tmp_task_store,
) -> None:
    stub = _CapturingDockerManager()
    monkeypatch.setattr(task_cmd, "get_config", _make_config)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    task_cmd.task_create(agent="claude", prompt="do the thing", workspace=tmp_path)

    assert stub.run_kwargs is not None
    assert stub.run_kwargs["ports"] is None


def test_task_create_codex_uses_exec_subcommand(monkeypatch, tmp_path, tmp_task_store) -> None:
    stub = _CapturingDockerManager()
    monkeypatch.setattr(task_cmd, "get_config", _make_config)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    task_cmd.task_create(agent="codex", prompt="refactor auth", workspace=tmp_path)

    assert stub.run_kwargs["command"] == ["codex", "exec", "refactor auth"]


def test_task_create_codex_aliases_openai_api_key(monkeypatch, tmp_path, tmp_task_store) -> None:
    stub = _CapturingDockerManager()
    cfg = _make_config()
    cfg["agents"]["codex"] = {
        "env": {"OPENAI_API_KEY": "sk-test-key"},
        "init": [],
    }
    monkeypatch.setattr(task_cmd, "get_config", lambda: cfg)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    task_cmd.task_create(agent="codex", prompt="say ok", workspace=tmp_path)

    env = stub.run_kwargs["env"]
    assert env["OPENAI_API_KEY"] == "sk-test-key"
    assert env["CODEX_API_KEY"] == "sk-test-key"


def test_task_create_auggie_uses_print_flag(monkeypatch, tmp_path, tmp_task_store) -> None:
    stub = _CapturingDockerManager()
    monkeypatch.setattr(task_cmd, "get_config", _make_config)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    task_cmd.task_create(agent="auggie", prompt="run tests", workspace=tmp_path)

    assert stub.run_kwargs["command"] == ["auggie", "--print", "run tests"]


def test_task_create_qwen_uses_prompt_flag(monkeypatch, tmp_path, tmp_task_store) -> None:
    stub = _CapturingDockerManager()
    monkeypatch.setattr(task_cmd, "get_config", _make_config)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    task_cmd.task_create(agent="qwen", prompt="run tests", workspace=tmp_path)

    assert stub.run_kwargs["command"] == ["qwen", "-p", "run tests"]


def test_task_create_pi_uses_json_mode(monkeypatch, tmp_path, tmp_task_store) -> None:
    stub = _CapturingDockerManager()
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setattr(task_cmd, "get_config", _make_config)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    task_cmd.task_create(agent="pi", prompt="run tests", workspace=tmp_path, ikwid=True)

    assert stub.run_kwargs["command"] == ["pi", "--approve", "--mode", "json", "--", "run tests"]


def test_task_create_pi_ends_options_before_prompt(monkeypatch, tmp_path, tmp_task_store) -> None:
    stub = _CapturingDockerManager()
    monkeypatch.setattr(task_cmd, "get_config", _make_config)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    task_cmd.task_create(
        agent="pi",
        prompt="- fix the bug",
        workspace=tmp_path,
        passthrough_args=["--thinking", "high"],
    )

    assert stub.run_kwargs["command"] == [
        "pi",
        "--mode",
        "json",
        "--thinking",
        "high",
        "--",
        "- fix the bug",
    ]


def test_task_create_pi_does_not_touch_settings(monkeypatch, tmp_path, tmp_task_store) -> None:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setattr(task_cmd, "get_config", _make_config)
    monkeypatch.setattr(task_cmd, "DockerManager", _CapturingDockerManager)

    task_cmd.task_create(agent="pi", prompt="go", workspace=tmp_path)

    assert not (task_cmd.agent_config_dir("pi") / ".pi" / "agent" / "settings.json").exists()


@pytest.mark.parametrize("ikwid", [False, True])
def test_task_create_cline_forces_act_mode_and_keeps_prompt_intact(
    monkeypatch,
    tmp_path,
    tmp_task_store,
    ikwid,
) -> None:
    """--act is always passed so a persisted plan mode cannot make a task read-only.

    Only --ikwid adds --auto-approve true.
    """
    stub = _CapturingDockerManager()
    monkeypatch.setattr(task_cmd, "get_config", _make_config)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    task_cmd.task_create(agent="cline", prompt="fix the tests", workspace=tmp_path, ikwid=ikwid)

    assert stub.run_kwargs["command"] == [
        "cline",
        *(["--auto-approve", "true"] if ikwid else []),
        "--act",
        "fix the tests",
    ]
    assert stub.run_kwargs["env"]["HOME"] == "/config"


@pytest.mark.parametrize("ikwid", [False, True])
def test_task_create_cursor_trusts_workspace_and_keeps_prompt_intact(
    monkeypatch,
    tmp_path,
    tmp_task_store,
    ikwid,
) -> None:
    """--trust is always passed (a detached task cannot answer the trust prompt).

    Only --ikwid adds --force, the actual command-approval bypass.
    """
    stub = _CapturingDockerManager()
    monkeypatch.setattr(task_cmd, "get_config", _make_config)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    task_cmd.task_create(agent="cursor", prompt="fix the tests", workspace=tmp_path, ikwid=ikwid)

    assert stub.run_kwargs["command"] == [
        "cursor-agent",
        *(["--force"] if ikwid else []),
        "--trust",
        "-p",
        "fix the tests",
    ]
    assert stub.run_kwargs["env"]["HOME"] == "/config"
    assert stub.run_kwargs["env"]["NODE_USE_ENV_PROXY"] == "1"


def test_task_create_ikwid_appends_ikwid_args_before_headless_prefix(
    monkeypatch,
    tmp_path,
    tmp_task_store,
) -> None:
    stub = _CapturingDockerManager()
    monkeypatch.setattr(task_cmd, "get_config", _make_config)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    task_cmd.task_create(agent="claude", prompt="do it", workspace=tmp_path, ikwid=True)

    assert stub.run_kwargs["command"] == [
        "claude",
        "--dangerously-skip-permissions",
        "-p",
        "do it",
    ]


def test_task_create_passthrough_args_appended_after_prompt(
    monkeypatch,
    tmp_path,
    tmp_task_store,
) -> None:
    """Extra args after `--` are appended to the agent's command after the prompt."""
    stub = _CapturingDockerManager()
    monkeypatch.setattr(task_cmd, "get_config", _make_config)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    result = CliRunner().invoke(
        app,
        [
            "task",
            "create",
            "-w",
            str(tmp_path),
            "claude",
            "summarize",
            "--",
            "--output-format",
            "json",
        ],
    )
    assert result.exit_code == 0, result.output
    assert stub.run_kwargs["command"] == [
        "claude",
        "-p",
        "summarize",
        "--output-format",
        "json",
    ]


def test_task_run_alias_still_starts_task(monkeypatch, tmp_path, tmp_task_store) -> None:
    stub = _CapturingDockerManager()
    monkeypatch.setattr(task_cmd, "get_config", _make_config)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    result = CliRunner().invoke(
        app,
        ["task", "run", "-w", str(tmp_path), "claude", "summarize"],
    )

    assert result.exit_code == 0, result.output
    assert "deprecated" in result.output
    assert stub.run_kwargs is not None
    assert stub.run_kwargs["command"] == ["claude", "-p", "summarize"]


def test_task_create_records_task_in_store(monkeypatch, tmp_path, tmp_task_store) -> None:
    stub = _CapturingDockerManager()
    monkeypatch.setattr(task_cmd, "get_config", _make_config)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    task_cmd.task_create(agent="claude", prompt="do a thing", workspace=tmp_path)

    rows = tmp_task_store.list()
    assert len(rows) == 1
    assert rows[0].agent == "claude"
    assert rows[0].prompt == "do a thing"
    assert rows[0].container_id == "cid123456789012"
    assert rows[0].status == "running"


def test_task_create_starts_default_timeout_watcher(monkeypatch, tmp_path, tmp_task_store) -> None:
    stub = _CapturingDockerManager()
    launched: list[tuple[str, int]] = []
    monkeypatch.setattr(task_cmd, "get_config", _make_config)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)
    monkeypatch.setattr(
        task_cmd,
        "_start_timeout_watcher",
        lambda task_id, timeout_seconds: launched.append((task_id, timeout_seconds)),
    )

    task_cmd.task_create(agent="claude", prompt="do a thing", workspace=tmp_path)

    rows = tmp_task_store.list()
    assert launched == [(rows[0].id, 7200)]


def test_task_create_accepts_timeout_override(monkeypatch, tmp_path, tmp_task_store) -> None:
    stub = _CapturingDockerManager()
    launched: list[tuple[str, int]] = []
    monkeypatch.setattr(task_cmd, "get_config", _make_config)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)
    monkeypatch.setattr(
        task_cmd,
        "_start_timeout_watcher",
        lambda task_id, timeout_seconds: launched.append((task_id, timeout_seconds)),
    )

    task_cmd.task_create(
        agent="claude",
        prompt="do a thing",
        workspace=tmp_path,
        timeout="30m",
    )

    rows = tmp_task_store.list()
    assert launched == [(rows[0].id, 1800)]


def _protect(monkeypatch, protected: bool = True) -> list[tuple[str, Path, list[Path]]]:
    """Pretend the workspace has git metadata to protect; returns the watchers started."""
    started: list[tuple[str, Path, list[Path]]] = []

    def mounts(workspace, targets, existing=(), volumes=(), found=None):
        if not protected:
            return []
        if found is not None:
            found.append(workspace / ".git")
        return [(str(workspace / ".git/config"), "/workspace/.git/config", "ro")]

    monkeypatch.setattr(task_cmd, "git_guard_mounts", mounts)
    monkeypatch.setattr(
        task_cmd,
        "start_redirect_watcher",
        lambda container_id, workspace, known=(): started.append(
            (container_id, workspace, list(known)),
        ),
    )
    return started


@pytest.mark.parametrize("protected", [True, False])
def test_a_task_disarms_git_redirects_when_it_exits(
    monkeypatch,
    tmp_path,
    tmp_task_store,
    protected: bool,
) -> None:
    """Nothing waits for a task, so a watcher takes out the `commondir` it leaves."""
    stub = _CapturingDockerManager()
    monkeypatch.setattr(task_cmd, "get_config", _make_config)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)
    started = _protect(monkeypatch, protected)

    task_cmd.task_create(agent="claude", prompt="do a thing", workspace=tmp_path)

    workspace = tmp_path.resolve()
    expected = [("cid123456789012", workspace, [workspace / ".git"])]
    assert started == (expected if protected else [])


@pytest.mark.parametrize("failure", ["exited at once", "no task record"])
def test_the_watcher_starts_with_the_container_before_the_launch_can_fail(
    monkeypatch,
    tmp_path,
    tmp_task_store,
    failure: str,
) -> None:
    """An init command can plant a `commondir` and exit before the task is recorded."""

    class _Manager(_CapturingDockerManager):
        def run_agent(self, **kwargs):
            container = super().run_agent(**kwargs)
            if failure == "exited at once":
                type(container).status = "exited"
            return container

        def stop_container(self, container_id, force=False):
            pass

    def no_record(**kwargs):
        raise RuntimeError("disk full")

    if failure == "no task record":
        monkeypatch.setattr(tmp_task_store, "create", no_record)
        monkeypatch.setattr(task_cmd, "_task_store", lambda: tmp_task_store)
    monkeypatch.setattr(task_cmd, "get_config", _make_config)
    monkeypatch.setattr(task_cmd, "DockerManager", _Manager)
    started = _protect(monkeypatch)

    with pytest.raises(typer.Exit):
        task_cmd.task_create(agent="claude", prompt="do a thing", workspace=tmp_path)

    assert [container_id for container_id, _, _ in started] == ["cid123456789012"]


def test_the_watcher_runs_before_the_task_does(monkeypatch, tmp_path, tmp_task_store) -> None:
    managers: list[_CapturingDockerManager] = []

    class _Manager(_CapturingDockerManager):
        def __init__(self) -> None:
            super().__init__()
            managers.append(self)

    task_started: list[bool] = []
    monkeypatch.setattr(task_cmd, "get_config", _make_config)
    monkeypatch.setattr(task_cmd, "DockerManager", _Manager)
    _protect(monkeypatch)
    monkeypatch.setattr(
        task_cmd,
        "start_redirect_watcher",
        lambda container_id, workspace, known=(): task_started.append(managers[-1].started),
    )

    task_cmd.task_create(agent="claude", prompt="do a thing", workspace=tmp_path)

    assert task_started == [False]


def test_a_task_without_its_watcher_never_starts(monkeypatch, tmp_path, tmp_task_store) -> None:
    managers: list[_CapturingDockerManager] = []

    class _Manager(_CapturingDockerManager):
        def __init__(self) -> None:
            super().__init__()
            managers.append(self)

    def no_watcher(container_id, workspace, known=()):
        raise git_guard.WatcherNotStarted("Resource temporarily unavailable")

    monkeypatch.setattr(task_cmd, "get_config", _make_config)
    monkeypatch.setattr(task_cmd, "DockerManager", _Manager)
    _protect(monkeypatch)
    monkeypatch.setattr(task_cmd, "start_redirect_watcher", no_watcher)

    with pytest.raises(typer.Exit) as exc_info:
        task_cmd.task_create(agent="claude", prompt="do a thing", workspace=tmp_path)

    assert exc_info.value.exit_code == 1
    assert managers[-1].started is False
    assert tmp_task_store.list() == []


class _WatchedContainer:
    def __init__(self, statuses: list[str], *, gone_on: str = "") -> None:
        self.statuses = statuses
        self.status = "running"
        self.gone_on = gone_on
        self.waited = 0

    def wait(self) -> dict[str, int]:
        self.waited += 1
        if self.gone_on == "wait":
            raise task_cmd.NotFound("removed")
        return {"StatusCode": 0}

    def reload(self) -> None:
        if self.gone_on == "reload":
            raise task_cmd.NotFound("removed")
        self.status = self.statuses.pop(0)


@pytest.mark.parametrize(
    ("container", "exited"),
    [
        (_WatchedContainer(["exited"]), True),
        (_WatchedContainer(["dead"]), True),
        # A wait returns at once for a container that has not started, as in `vp run --acp`.
        (_WatchedContainer(["created"]), False),
        (_WatchedContainer(["running"]), False),
        (_WatchedContainer([], gone_on="wait"), True),
        (_WatchedContainer([], gone_on="reload"), True),
    ],
)
def test_the_exit_of_a_container_is_established_by_its_state(
    monkeypatch,
    container: _WatchedContainer,
    exited: bool,
) -> None:
    class _Manager:
        def get_container(self, container_id: str):
            assert container_id == "cid123"
            return container

    monkeypatch.setattr(task_cmd, "DockerManager", _Manager)
    assert task_cmd._container_exited("cid123") is exited


def test_a_container_that_is_gone_has_exited_but_a_daemon_that_cannot_say_is_asked_again(
    monkeypatch,
) -> None:
    def lookup(error: DockerClientError):
        class _Manager:
            def get_container(self, container_id: str):
                raise error

        monkeypatch.setattr(task_cmd, "DockerManager", _Manager)

    gone = DockerClientError("Container 'cid123' not found")
    gone.__cause__ = task_cmd.NotFound("No such container")
    lookup(gone)
    assert task_cmd._container_exited("cid123") is True

    lookup(DockerClientError("Failed to look up container 'cid123': timed out"))
    with pytest.raises(DockerClientError):
        task_cmd._container_exited("cid123")


def test_the_disarm_helper_waits_for_the_task_container(monkeypatch, tmp_path) -> None:
    calls: list[tuple[bool, Path, list[Path]]] = []
    monkeypatch.setattr(task_cmd, "_container_exited", lambda container_id: container_id == "cid")

    def fake_disarm(wait_for_exit, workspace, known):
        calls.append((wait_for_exit(), workspace, list(known)))
        return []

    monkeypatch.setattr(task_cmd, "disarm_after_exit", fake_disarm)

    result = CliRunner().invoke(
        app,
        ["task", "_disarm-git", "cid", str(tmp_path), str(tmp_path / ".git")],
    )

    assert result.exit_code == 0, result.output
    assert calls == [(True, tmp_path, [tmp_path / ".git"])]


def test_task_create_timeout_none_disables_watcher(monkeypatch, tmp_path, tmp_task_store) -> None:
    stub = _CapturingDockerManager()
    monkeypatch.setattr(task_cmd, "get_config", _make_config)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)
    monkeypatch.setattr(
        task_cmd,
        "_start_timeout_watcher",
        lambda task_id, timeout_seconds: pytest.fail("watcher should not start"),
    )

    task_cmd.task_create(
        agent="claude",
        prompt="do a thing",
        workspace=tmp_path,
        timeout="none",
    )


def test_timeout_watcher_stops_running_container_and_marks_failed(
    monkeypatch,
    tmp_task_store,
) -> None:
    record = tmp_task_store.create(
        agent="claude",
        prompt="run forever",
        workspace="/ws",
        container_id="running",
        container_name="vibepod-task-running",
        image="vibepod/claude:latest",
        vibepod_version="0.11.0",
    )

    class _RunningContainer:
        status = "running"
        attrs = {"State": {"Status": "running"}}

        def __init__(self) -> None:
            self.stop_timeout: int | None = None

        def reload(self) -> None:
            pass

        def stop(self, timeout: int = 10) -> None:
            self.stop_timeout = timeout

    container = _RunningContainer()

    class _Manager:
        def get_container(self, name_or_id: str):
            assert name_or_id == "running"
            return container

    monkeypatch.setattr(task_cmd, "DockerManager", lambda: _Manager())

    task_cmd._enforce_task_timeout(record.id, 30, sleep=lambda seconds: None)

    updated = tmp_task_store.get(record.id)
    assert container.stop_timeout == 10
    assert updated is not None
    assert updated.status == "failed"
    assert updated.finished_at is not None


# ---------------------------------------------------------------------------
# task list / logs / status / rm
# ---------------------------------------------------------------------------


def test_task_list_shows_recorded_tasks(monkeypatch, tmp_task_store) -> None:
    tmp_task_store.create(
        agent="claude",
        prompt="do a",
        workspace="/ws",
        container_id="aaaaaa",
        container_name="vibepod-task-a",
        image="vibepod/claude:latest",
        vibepod_version="0.11.0",
    )
    # Make DockerManager unavailable so list uses persisted task state (no network calls).
    from vibepod.core.docker import DockerClientError

    class _Unavailable:
        def __init__(self) -> None:
            raise DockerClientError("no docker")

    monkeypatch.setattr(task_cmd, "DockerManager", _Unavailable)

    result = CliRunner().invoke(app, ["task", "list", "--json"])
    assert result.exit_code == 0, result.output
    assert '"agent": "claude"' in result.output
    assert '"prompt": "do a"' in result.output


def test_task_status_persists_terminal_container_state(monkeypatch, tmp_task_store) -> None:
    record = tmp_task_store.create(
        agent="claude",
        prompt="done",
        workspace="/ws",
        container_id="exited",
        container_name="vibepod-task-exited",
        image="vibepod/claude:latest",
        vibepod_version="0.11.0",
    )

    class _ExitedContainer:
        attrs = {
            "State": {
                "Status": "exited",
                "ExitCode": 0,
                "StartedAt": "2026-06-11T14:00:00Z",
                "FinishedAt": "2026-06-11T14:05:00Z",
            },
        }

        def reload(self) -> None:
            pass

    class _Manager:
        def get_container(self, name_or_id: str):
            assert name_or_id == "exited"
            return _ExitedContainer()

    monkeypatch.setattr(task_cmd, "DockerManager", lambda: _Manager())

    result = CliRunner().invoke(app, ["task", "status", record.id, "--json"])

    assert result.exit_code == 0, result.output
    updated = tmp_task_store.get(record.id)
    assert updated is not None
    assert updated.status == "completed"
    assert updated.exit_code == 0
    assert updated.started_at == "2026-06-11T14:00:00Z"
    assert updated.finished_at == "2026-06-11T14:05:00Z"
    assert '"status": "completed"' in result.output


def test_task_status_uses_persisted_terminal_state_when_container_removed(
    monkeypatch,
    tmp_task_store,
) -> None:
    record = tmp_task_store.create(
        agent="claude",
        prompt="done",
        workspace="/ws",
        container_id="gone",
        container_name="vibepod-task-gone",
        image="vibepod/claude:latest",
        vibepod_version="0.11.0",
    )
    tmp_task_store.update(
        record.id,
        status="failed",
        exit_code=2,
        started_at="2026-06-11T14:00:00Z",
        finished_at="2026-06-11T14:05:00Z",
    )

    class _Manager:
        def get_container(self, name_or_id: str):
            from vibepod.core.docker import DockerClientError

            raise DockerClientError("gone")

    monkeypatch.setattr(task_cmd, "DockerManager", lambda: _Manager())

    result = CliRunner().invoke(app, ["task", "status", record.id[:12], "--json"])

    assert result.exit_code == 0, result.output
    assert '"status": "failed"' in result.output
    assert '"exit_code": 2' in result.output


def test_task_list_persists_terminal_container_state(monkeypatch, tmp_task_store) -> None:
    record = tmp_task_store.create(
        agent="claude",
        prompt="done",
        workspace="/ws",
        container_id="exited",
        container_name="vibepod-task-exited",
        image="vibepod/claude:latest",
        vibepod_version="0.11.0",
    )

    class _ExitedContainer:
        attrs = {"State": {"Status": "exited", "ExitCode": 1}}

        def reload(self) -> None:
            pass

    class _Manager:
        def get_container(self, name_or_id: str):
            assert name_or_id == "exited"
            return _ExitedContainer()

    monkeypatch.setattr(task_cmd, "DockerManager", lambda: _Manager())

    result = CliRunner().invoke(app, ["task", "list", "--json"])

    assert result.exit_code == 0, result.output
    updated = tmp_task_store.get(record.id)
    assert updated is not None
    assert updated.status == "failed"
    assert updated.exit_code == 1
    assert '"status": "failed"' in result.output


def test_task_list_uses_removed_status_when_container_removed(monkeypatch, tmp_task_store) -> None:
    tmp_task_store.create(
        agent="claude",
        prompt="removed task",
        workspace="/ws",
        container_id="gone",
        container_name="vibepod-task-gone",
        image="vibepod/claude:latest",
        vibepod_version="0.11.0",
    )

    class _Manager:
        def get_container(self, name_or_id: str):
            from vibepod.core.docker import DockerClientError

            raise DockerClientError("gone")

    monkeypatch.setattr(task_cmd, "DockerManager", lambda: _Manager())

    result = CliRunner().invoke(app, ["task", "list", "--json"])

    assert result.exit_code == 0, result.output
    assert '"status": "removed"' in result.output


def test_task_cancel_stops_running_container_and_keeps_record(monkeypatch, tmp_task_store) -> None:
    record = tmp_task_store.create(
        agent="claude",
        prompt="stop me",
        workspace="/ws",
        container_id="running",
        container_name="vibepod-task-running",
        image="vibepod/claude:latest",
        vibepod_version="0.11.0",
    )

    class _RunningContainer:
        status = "running"
        attrs = {"State": {"Status": "running"}}

        def __init__(self) -> None:
            self.stop_timeout: int | None = None
            self.remove_called = False

        def reload(self) -> None:
            pass

        def stop(self, timeout: int = 10) -> None:
            self.stop_timeout = timeout

        def remove(self, force: bool = False) -> None:  # pragma: no cover
            self.remove_called = True

    container = _RunningContainer()

    class _Manager:
        def get_container(self, name_or_id: str):
            assert name_or_id == "running"
            return container

    monkeypatch.setattr(task_cmd, "DockerManager", lambda: _Manager())

    task_cmd.task_cancel(task_id=record.id[:12])

    updated = tmp_task_store.get(record.id)
    assert container.stop_timeout == 10
    assert container.remove_called is False
    assert updated is not None
    assert updated.status == "cancelled"
    assert updated.finished_at is not None


def test_task_cancel_noops_for_already_finished_task(monkeypatch, tmp_task_store) -> None:
    record = tmp_task_store.create(
        agent="claude",
        prompt="done",
        workspace="/ws",
        container_id="done",
        container_name="vibepod-task-done",
        image="vibepod/claude:latest",
        vibepod_version="0.11.0",
    )
    tmp_task_store.update(
        record.id,
        status="completed",
        exit_code=0,
        started_at="2026-06-11T14:00:00Z",
        finished_at="2026-06-11T14:05:00Z",
    )

    class _Manager:
        def get_container(self, name_or_id: str):  # pragma: no cover
            raise AssertionError("finished tasks should not query Docker")

    monkeypatch.setattr(task_cmd, "DockerManager", lambda: _Manager())

    task_cmd.task_cancel(task_id=record.id[:12])

    updated = tmp_task_store.get(record.id)
    assert updated is not None
    assert updated.status == "completed"
    assert updated.exit_code == 0


def test_task_list_and_status_preserve_cancelled_status(monkeypatch, tmp_task_store) -> None:
    record = tmp_task_store.create(
        agent="claude",
        prompt="cancelled task",
        workspace="/ws",
        container_id="cancelled-ctr",
        container_name="vibepod-task-cancelled",
        image="vibepod/claude:latest",
        vibepod_version="0.11.0",
    )
    tmp_task_store.update(
        record.id,
        status="cancelled",
        exit_code=None,
        started_at="2026-06-11T14:00:00Z",
        finished_at="2026-06-11T14:05:00Z",
    )

    class _Manager:
        def get_container(self, name_or_id: str):
            raise AssertionError("cancelled tasks should not query Docker")

    monkeypatch.setattr(task_cmd, "DockerManager", lambda: _Manager())

    # 1. Test task list
    result_list = CliRunner().invoke(app, ["task", "list", "--json"])
    assert result_list.exit_code == 0, result_list.output
    assert '"status": "cancelled"' in result_list.output

    # 2. Test task status
    result_status = CliRunner().invoke(app, ["task", "status", record.id[:12], "--json"])
    assert result_status.exit_code == 0, result_status.output
    assert '"status": "cancelled"' in result_status.output


def test_task_cancel_handles_created_container_by_removing_it(monkeypatch, tmp_task_store) -> None:
    record = tmp_task_store.create(
        agent="claude",
        prompt="stuck created",
        workspace="/ws",
        container_id="created-ctr",
        container_name="vibepod-task-created",
        image="vibepod/claude:latest",
        vibepod_version="0.11.0",
    )

    class _CreatedContainer:
        status = "created"
        attrs = {"State": {"Status": "created"}}

        def __init__(self) -> None:
            self.remove_called = False

        def reload(self) -> None:
            pass

        def stop(self, timeout: int = 10) -> None:
            raise AssertionError("should not stop a created container")

        def remove(self, force: bool = False) -> None:
            self.remove_called = True

    container = _CreatedContainer()

    class _Manager:
        def get_container(self, name_or_id: str):
            assert name_or_id == "created-ctr"
            return container

    monkeypatch.setattr(task_cmd, "DockerManager", lambda: _Manager())

    task_cmd.task_cancel(task_id=record.id[:12])

    updated = tmp_task_store.get(record.id)
    assert container.remove_called is True
    assert updated is not None
    assert updated.status == "cancelled"


def test_task_cancel_handles_missing_container_gracefully(monkeypatch, tmp_task_store) -> None:
    record = tmp_task_store.create(
        agent="claude",
        prompt="missing container",
        workspace="/ws",
        container_id="missing-ctr",
        container_name="vibepod-task-missing",
        image="vibepod/claude:latest",
        vibepod_version="0.11.0",
    )

    class _Manager:
        def get_container(self, name_or_id: str):
            from vibepod.core.docker import DockerClientError

            raise DockerClientError("Container not found")

    monkeypatch.setattr(task_cmd, "DockerManager", lambda: _Manager())

    with pytest.raises(typer.Exit) as exc_info:
        task_cmd.task_cancel(task_id=record.id[:12])

    assert exc_info.value.exit_code == 0
    updated = tmp_task_store.get(record.id)
    assert updated is not None
    assert updated.status == "failed"


def test_task_cancel_ignores_stop_exception_if_container_reaches_terminal_state(
    monkeypatch,
    tmp_task_store,
) -> None:
    record = tmp_task_store.create(
        agent="claude",
        prompt="race condition",
        workspace="/ws",
        container_id="race-ctr",
        container_name="vibepod-task-race",
        image="vibepod/claude:latest",
        vibepod_version="0.11.0",
    )

    class _RaceContainer:
        status = "running"
        attrs = {"State": {"Status": "running"}}

        def __init__(self) -> None:
            self.stop_called = False

        def reload(self) -> None:
            if self.stop_called:
                self.status = "exited"
                self.attrs = {"State": {"Status": "exited", "ExitCode": 1}}

        def stop(self, timeout: int = 10) -> None:
            self.stop_called = True
            raise RuntimeError("Container is not running")

    container = _RaceContainer()

    class _Manager:
        def get_container(self, name_or_id: str):
            assert name_or_id == "race-ctr"
            return container

    monkeypatch.setattr(task_cmd, "DockerManager", lambda: _Manager())

    task_cmd.task_cancel(task_id=record.id[:12])

    updated = tmp_task_store.get(record.id)
    assert updated is not None
    assert updated.status == "failed"


def test_task_rm_deletes_store_row_when_container_gone(monkeypatch, tmp_task_store) -> None:

    record = tmp_task_store.create(
        agent="claude",
        prompt="gone",
        workspace="/ws",
        container_id="zzzz",
        container_name="vibepod-task-z",
        image="vibepod/claude:latest",
        vibepod_version="0.11.0",
    )

    class _ManagerContainerMissing:
        def get_container(self, name_or_id: str):
            from vibepod.core.docker import DockerClientError

            raise DockerClientError(f"Container '{name_or_id}' not found")

    monkeypatch.setattr(task_cmd, "DockerManager", lambda: _ManagerContainerMissing())

    task_cmd.task_rm(task_id=record.id[:10], force=False)

    assert tmp_task_store.get(record.id) is None


def test_task_rm_refuses_running_container_without_force(monkeypatch, tmp_task_store) -> None:
    record = tmp_task_store.create(
        agent="claude",
        prompt="still going",
        workspace="/ws",
        container_id="rrr",
        container_name="vibepod-task-r",
        image="vibepod/claude:latest",
        vibepod_version="0.11.0",
    )

    class _FakeContainer:
        status = "running"

        def reload(self) -> None:
            pass

        def remove(self, force: bool = False) -> None:  # pragma: no cover
            raise AssertionError("should not remove without --force")

    class _Manager:
        def get_container(self, name_or_id: str):
            return _FakeContainer()

    monkeypatch.setattr(task_cmd, "DockerManager", lambda: _Manager())

    with pytest.raises(typer.Exit) as exc:
        task_cmd.task_rm(task_id=record.id, force=False)
    assert exc.value.exit_code == 1
    # Row is NOT deleted because rm was refused.
    assert tmp_task_store.get(record.id) is not None


def test_task_rm_requires_id_or_all(tmp_task_store) -> None:
    with pytest.raises(typer.BadParameter):
        task_cmd.task_rm(task_id=None, all_tasks=False, force=False)


def test_task_rm_all_rejects_task_id(tmp_task_store) -> None:
    with pytest.raises(typer.BadParameter):
        task_cmd.task_rm(task_id="abc123", all_tasks=True, force=False)


def test_task_rm_all_refuses_running_containers_without_force(monkeypatch, tmp_task_store) -> None:
    running = tmp_task_store.create(
        agent="claude",
        prompt="still going",
        workspace="/ws",
        container_id="running",
        container_name="vibepod-task-running",
        image="vibepod/claude:latest",
        vibepod_version="0.11.0",
    )
    stopped = tmp_task_store.create(
        agent="codex",
        prompt="done",
        workspace="/ws",
        container_id="stopped",
        container_name="vibepod-task-stopped",
        image="vibepod/codex:latest",
        vibepod_version="0.11.0",
    )

    class _FakeContainer:
        def __init__(self, status: str) -> None:
            self.status = status
            self.removed = False

        def reload(self) -> None:
            pass

        def remove(self, force: bool = False) -> None:  # pragma: no cover
            self.removed = True

    containers = {
        "running": _FakeContainer("running"),
        "stopped": _FakeContainer("exited"),
    }

    class _Manager:
        def get_container(self, name_or_id: str):
            return containers[name_or_id]

    monkeypatch.setattr(task_cmd, "DockerManager", lambda: _Manager())

    with pytest.raises(typer.Exit) as exc:
        task_cmd.task_rm(task_id=None, all_tasks=True, force=False)

    assert exc.value.exit_code == 1
    assert tmp_task_store.get(running.id) is not None
    assert tmp_task_store.get(stopped.id) is not None
    assert not containers["running"].removed
    assert not containers["stopped"].removed


def test_task_rm_all_force_removes_all_records_and_containers(monkeypatch, tmp_task_store) -> None:
    running = tmp_task_store.create(
        agent="claude",
        prompt="still going",
        workspace="/ws",
        container_id="running",
        container_name="vibepod-task-running",
        image="vibepod/claude:latest",
        vibepod_version="0.11.0",
    )
    missing = tmp_task_store.create(
        agent="codex",
        prompt="already gone",
        workspace="/ws",
        container_id="missing",
        container_name="vibepod-task-missing",
        image="vibepod/codex:latest",
        vibepod_version="0.11.0",
    )

    class _FakeContainer:
        status = "running"

        def __init__(self) -> None:
            self.remove_force: bool | None = None

        def reload(self) -> None:
            pass

        def remove(self, force: bool = False) -> None:
            self.remove_force = force

    running_container = _FakeContainer()

    class _Manager:
        def get_container(self, name_or_id: str):
            from vibepod.core.docker import DockerClientError

            if name_or_id == "missing":
                raise DockerClientError("missing")
            return running_container

    monkeypatch.setattr(task_cmd, "DockerManager", lambda: _Manager())

    task_cmd.task_rm(task_id=None, all_tasks=True, force=True)

    assert running_container.remove_force is True
    assert tmp_task_store.get(running.id) is None
    assert tmp_task_store.get(missing.id) is None


def test_task_resolve_ambiguous_prefix_errors(monkeypatch, tmp_task_store) -> None:
    # Seed many tasks to increase the chance of prefix collision at a single char.
    for i in range(3):
        tmp_task_store.create(
            agent="claude",
            prompt=f"t{i}",
            workspace="/ws",
            container_id=f"c{i}",
            container_name=f"vibepod-task-{i}",
            image="vibepod/claude:latest",
            vibepod_version="0.11.0",
        )
    # "" is rejected as invalid; but a single character that matches multiple ids
    # is rare (first byte of uuid4 hex). Find one deterministically.
    rows = tmp_task_store.list()
    first_chars = [r.id[0] for r in rows]
    # Find a char that appears in at least 2 ids
    candidates = [c for c in set(first_chars) if first_chars.count(c) >= 2]
    if not candidates:
        pytest.skip("No ambiguous single-char prefix in this random sample")

    class _Manager:
        def get_container(self, name_or_id: str):  # pragma: no cover
            raise AssertionError("should not reach docker when resolve fails")

    monkeypatch.setattr(task_cmd, "DockerManager", lambda: _Manager())

    with pytest.raises(typer.Exit) as exc:
        task_cmd.task_rm(task_id=candidates[0], force=False)
    assert exc.value.exit_code == 1


def test_task_resolve_unknown_id_errors(monkeypatch, tmp_task_store) -> None:
    class _Manager:
        def get_container(self, name_or_id: str):  # pragma: no cover
            raise AssertionError

    monkeypatch.setattr(task_cmd, "DockerManager", lambda: _Manager())

    with pytest.raises(typer.Exit) as exc:
        task_cmd.task_rm(task_id="deadbeef", force=False)
    assert exc.value.exit_code == 1


def test_task_create_uses_keep_id_on_rootless_podman(monkeypatch, tmp_path, tmp_task_store) -> None:
    class _PodmanDockerManager(_CapturingDockerManager):
        def is_rootless_podman(self) -> bool:
            return True

    stub = _PodmanDockerManager()
    monkeypatch.setattr(task_cmd, "get_config", _make_config)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    task_cmd.task_create(agent="claude", prompt="do the thing", workspace=tmp_path)

    assert stub.run_kwargs is not None
    assert stub.run_kwargs["userns_mode"] == "keep-id"
    assert stub.run_kwargs["user"] is None
    assert stub.run_kwargs["env"]["USER_UID"] == "0"
    assert stub.run_kwargs["env"]["USER_GID"] == "0"


def test_task_hermes_maps_host_user_onto_runtime_user_on_rootless_podman(
    monkeypatch,
    tmp_path,
    tmp_task_store,
) -> None:
    stub = _CapturingDockerManager()
    monkeypatch.setattr(stub, "is_rootless_podman", lambda: True, raising=False)
    monkeypatch.setattr(task_cmd, "get_config", _make_config)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    task_cmd.task_create(agent="hermes", prompt="hello", workspace=tmp_path)

    assert stub.run_kwargs is not None
    assert stub.run_kwargs["userns_mode"] == "keep-id:uid=10000,gid=10000"
    assert stub.run_kwargs["user"] == "0:0"
    assert stub.run_kwargs["env"]["USER_UID"] == "0"
    assert stub.run_kwargs["env"]["USER_GID"] == "0"


def test_task_hermes_rejects_conflicting_runtime_id_on_rootless_podman(
    monkeypatch,
    tmp_path,
    tmp_task_store,
    capsys,
) -> None:
    stub = _CapturingDockerManager()
    monkeypatch.setattr(stub, "is_rootless_podman", lambda: True, raising=False)
    monkeypatch.setattr(
        stub,
        "ensure_network",
        lambda name: pytest.fail("must reject before provisioning"),
    )
    monkeypatch.setattr(task_cmd, "get_config", _make_config)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    with pytest.raises(typer.Exit) as exc:
        task_cmd.task_create(
            agent="hermes",
            prompt="hello",
            workspace=tmp_path,
            env=["PGID=1000"],
        )

    assert exc.value.exit_code == 1
    assert stub.run_kwargs is None
    assert tmp_task_store.list() == []
    output = capsys.readouterr()
    assert "PGID=1000" in output.out + output.err


def test_task_create_preserves_host_user_for_non_podman(
    monkeypatch,
    tmp_path,
    tmp_task_store,
) -> None:
    import os

    class _DockerDockerManager(_CapturingDockerManager):
        def is_rootless_podman(self) -> bool:
            return False

    stub = _DockerDockerManager()
    monkeypatch.setattr(task_cmd, "get_config", _make_config)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    import dataclasses

    original_get_agent_spec = task_cmd.get_agent_spec
    spec = original_get_agent_spec("claude")
    modified_spec = dataclasses.replace(spec, run_as_host_user=True)
    monkeypatch.setattr(
        task_cmd,
        "get_agent_spec",
        lambda agent: modified_spec if agent == "claude" else original_get_agent_spec(agent),
    )
    monkeypatch.setattr(os, "getuid", lambda: 1234, raising=False)
    monkeypatch.setattr(os, "getgid", lambda: 5678, raising=False)

    task_cmd.task_create(agent="claude", prompt="do the thing", workspace=tmp_path)

    assert stub.run_kwargs["userns_mode"] is None
    assert stub.run_kwargs["user"] == "1234:5678"
    assert stub.run_kwargs["env"]["USER_UID"] == "1234"
    assert stub.run_kwargs["env"]["USER_GID"] == "5678"


def test_task_create_auto_pull_failure_fallback_to_local_image(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    tmp_task_store: Any,
) -> None:
    class _FailingPullDockerManager(_CapturingDockerManager):
        def pull_image(self, image: str, auto_clean: bool = True) -> None:
            raise task_cmd.DockerClientError(f"Failed to pull image {image}: 404 Not Found")

        def image_id(self, image: str) -> str | None:
            return "sha256:123456789"

    stub = _FailingPullDockerManager()
    monkeypatch.setattr(task_cmd, "get_config", lambda: {**_make_config(), "auto_pull": True})
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    warnings: list[str] = []
    monkeypatch.setattr(task_cmd, "warning", lambda msg: warnings.append(msg))

    task_cmd.task_create(agent="claude", prompt="do task", workspace=tmp_path)

    assert len(warnings) == 1
    assert "Failed to pull latest image" in warnings[0]
    assert "Using existing local image" in warnings[0]
    assert stub.run_kwargs is not None


# ---------------------------------------------------------------------------
# AgentSpec.headless_command wiring (dsh)
# ---------------------------------------------------------------------------


def test_headless_command_set_for_dsh() -> None:
    assert AGENT_SPECS["dsh"].headless_prefix is None
    assert AGENT_SPECS["dsh"].headless_command == ["dsh", "--profile", "headless"]


def test_task_create_dsh_uses_headless_profile(monkeypatch, tmp_path, tmp_task_store) -> None:
    stub = _CapturingDockerManager()
    monkeypatch.setattr(task_cmd, "get_config", _make_config)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    warnings: list[str] = []
    monkeypatch.setattr(task_cmd, "warning", lambda msg: warnings.append(msg))

    task_cmd.task_create(agent="dsh", prompt="run tests", workspace=tmp_path)

    assert stub.run_kwargs["command"] == ["dsh", "--profile", "headless", "run tests"]
    assert any("developer preview" in m for m in warnings)


def test_task_create_dsh_skips_web_port_publish(monkeypatch, tmp_path, tmp_task_store) -> None:
    """Headless dsh tasks must not publish the Web UI port or start the forwarder.

    A concurrently running `vp run dsh` holds host 3080; publishing it from a
    task container would fail with port-already-allocated.
    """
    stub = _CapturingDockerManager()
    cfg = _make_config()
    cfg["agents"]["dsh"] = {"env": {}, "init": [], "ports": ["127.0.0.1:3080:3081"]}
    monkeypatch.setattr(task_cmd, "get_config", lambda: cfg)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    task_cmd.task_create(agent="dsh", prompt="run tests", workspace=tmp_path)

    assert stub.run_kwargs is not None
    assert stub.run_kwargs["ports"] is None
    assert "VIBEPOD_WEB_FORWARD_PORT" not in stub.run_kwargs["env"]


def test_task_create_dsh_keeps_user_extra_ports(monkeypatch, tmp_path, tmp_task_store) -> None:
    """Only the web port binding is dropped; user-configured extras survive."""
    stub = _CapturingDockerManager()
    cfg = _make_config()
    cfg["agents"]["dsh"] = {
        "env": {},
        "init": [],
        "ports": ["127.0.0.1:9999:9999", "127.0.0.1:3080:3081"],
    }
    monkeypatch.setattr(task_cmd, "get_config", lambda: cfg)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    task_cmd.task_create(agent="dsh", prompt="run tests", workspace=tmp_path)

    assert stub.run_kwargs is not None
    ports = stub.run_kwargs["ports"]
    assert ports is not None
    assert all(key.split("/", 1)[0] != "3081" for key in ports)
    assert any(key.split("/", 1)[0] == "9999" for key in ports)


def test_task_create_materializes_source_policy_and_wires_identity(
    monkeypatch,
    tmp_path,
    tmp_task_store,
) -> None:
    """A proxied task receives a launch policy, identity, labels, and schema check."""
    stub = _CapturingDockerManager()
    proxy_calls: list[dict] = []
    stub.ensure_proxy = lambda **kwargs: proxy_calls.append(kwargs)  # type: ignore[method-assign]
    config = _make_config()
    config["proxy"] = {
        "enabled": True,
        "strict": False,
        "image": "vibepod/proxy:0.1",
        "db_path": str(tmp_path / "proxy" / "proxy.db"),
    }
    monkeypatch.setattr(task_cmd, "get_config", lambda: config)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)
    monkeypatch.setattr("vibepod.core.proxy_identity.new_policy_id", lambda: "2" * 32)
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path / "config"))

    task_cmd.task_create(agent="claude", prompt="hi", workspace=tmp_path)

    assert proxy_calls[0]["policy_schema"] == "2"
    assert stub.run_kwargs is not None
    assert stub.run_kwargs["env"]["HTTP_PROXY"].startswith(f"http://vp-{'2' * 32}:")
    assert stub.run_kwargs["extra_labels"]["vibepod.profile"] == "default"
    assert stub.run_kwargs["extra_labels"]["vibepod.proxy-policy"] == "2" * 32
    record = json.loads(
        (tmp_path / "proxy" / "policies" / "containers" / f"{'2' * 32}.json").read_text(),
    )
    assert record["profile"] == "default"


def test_hermes_headless_command_is_not_overridden() -> None:
    # -z/--oneshot takes the prompt as its value, so the generic
    # base_command + ikwid + headless_prefix + [prompt] path is correct and no
    # headless_command override is needed.
    assert AGENT_SPECS["hermes"].headless_command is None


def test_task_create_hermes_places_yolo_before_oneshot(
    monkeypatch,
    tmp_path,
    tmp_task_store,
) -> None:
    """`-z` consumes the next token as its value, so --yolo must come first."""
    stub = _CapturingDockerManager()
    monkeypatch.setattr(task_cmd, "get_config", _make_config)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    task_cmd.task_create(
        agent="hermes",
        prompt="summarize this repository",
        workspace=tmp_path,
        ikwid=True,
    )

    assert stub.run_kwargs["command"] == [
        "hermes",
        "--yolo",
        "-z",
        "summarize this repository",
    ]


def test_task_create_junie_places_brave_before_task_option(
    monkeypatch,
    tmp_path,
    tmp_task_store,
) -> None:
    """`--task` consumes the next token as its value, so --brave must come first."""
    stub = _CapturingDockerManager()
    monkeypatch.setattr(task_cmd, "get_config", _make_config)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    task_cmd.task_create(
        agent="junie",
        prompt="--explain the build with spaces",
        workspace=tmp_path,
        ikwid=True,
    )

    assert stub.run_kwargs["command"] == [
        "junie",
        "--brave",
        "--task",
        "--explain the build with spaces",
    ]


@pytest.fixture
def provider_registry(tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("provider store is POSIX-only")
    from vibepod.core.providers import Provider, save_provider

    monkeypatch.setenv("VP_PROVIDERS_DIR", str(tmp_path / "providers"))
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path / "config"))
    save_provider(
        Provider(
            "hosted",
            "openai-chat",
            "https://example.com/v1",
            auth="key",
            models=("m",),
            default_model="m",
        ),
        key="secret",
    )
    return tmp_path


def _task_config_with(agent: str) -> dict:
    config = _make_config()
    config["agents"][agent] = {"env": {}, "init": []}
    return config


def test_task_create_qwen_provider_injects_env_and_label(
    monkeypatch,
    tmp_path,
    tmp_task_store,
    provider_registry,
) -> None:
    stub = _CapturingDockerManager()
    monkeypatch.setattr(task_cmd, "get_config", lambda: _task_config_with("qwen"))
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    task_cmd.task_create(
        agent="qwen",
        prompt="run tests",
        workspace=tmp_path,
        provider_names=["hosted"],
    )

    kwargs = stub.run_kwargs
    assert kwargs is not None
    assert kwargs["env"]["OPENAI_API_KEY"] == "secret"
    assert kwargs["env"]["OPENAI_MODEL"] == "m"
    assert kwargs["extra_labels"]["vibepod.provider"] == "hosted"
    assert kwargs["command"] == ["qwen", "-p", "run tests"]


def test_task_create_tau_provider_wraps_command_and_mounts_bootstrap(
    monkeypatch,
    tmp_path,
    tmp_task_store,
    provider_registry,
) -> None:
    stub = _CapturingDockerManager()
    monkeypatch.setattr(task_cmd, "get_config", lambda: _task_config_with("tau"))
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    task_cmd.task_create(
        agent="tau",
        prompt="run tests",
        workspace=tmp_path,
        provider_names=["hosted"],
    )

    kwargs = stub.run_kwargs
    assert kwargs is not None
    assert kwargs["env"]["VIBEPOD_PROVIDER_KEY_0"] == "secret"
    assert kwargs["extra_labels"]["vibepod.provider"] == "hosted"
    assert kwargs["command"][0:2] == ["python3", "/opt/vibepod/provider-bootstrap.py"]
    wrapped = json.loads(kwargs["env"]["VIBEPOD_PROVIDER_COMMAND"])
    assert wrapped == ["tau", "-p", "--provider", "hosted", "--model", "m", "run tests"]
    mounts = [v for v in kwargs["extra_volumes"] if "/provider-bootstrap." in v[1]]
    assert len(mounts) == 1 and mounts[0][2] == "ro"


def test_task_create_provider_supersedes_legacy_llm(
    monkeypatch,
    tmp_path,
    tmp_task_store,
    provider_registry,
) -> None:
    stub = _CapturingDockerManager()
    config = _task_config_with("qwen")
    config["llm"] = {
        "enabled": True,
        "base_url": "https://old",
        "api_key": "old",
        "model": "old",
    }
    monkeypatch.setattr(task_cmd, "get_config", lambda: config)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    task_cmd.task_create(
        agent="qwen",
        prompt="go",
        workspace=tmp_path,
        provider_names=["hosted"],
    )

    kwargs = stub.run_kwargs
    assert kwargs is not None
    assert kwargs["env"]["OPENAI_BASE_URL"] == "https://example.com/v1"
    assert "old" not in kwargs["env"].values()


def test_task_create_provider_conflict_fails_before_docker(
    monkeypatch,
    tmp_path,
    tmp_task_store,
    provider_registry,
) -> None:
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: (_ for _ in ()).throw(AssertionError()))

    with pytest.raises(typer.Exit):
        task_cmd.task_create(
            agent="qwen",
            prompt="go",
            workspace=tmp_path,
            provider_names=["hosted"],
            env=["OPENAI_BASE_URL=https://conflict"],
        )


def test_task_create_pi_provider_wraps_json_mode_command(
    monkeypatch,
    tmp_path,
    tmp_task_store,
    provider_registry,
) -> None:
    stub = _CapturingDockerManager()
    monkeypatch.setattr(task_cmd, "get_config", lambda: _task_config_with("pi"))
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    task_cmd.task_create(
        agent="pi",
        prompt="run tests",
        workspace=tmp_path,
        provider_names=["hosted"],
    )

    kwargs = stub.run_kwargs
    assert kwargs is not None
    wrapped = json.loads(kwargs["env"]["VIBEPOD_PROVIDER_COMMAND"])
    assert wrapped == [
        "pi",
        "--mode",
        "json",
        "--provider",
        "hosted",
        "--model",
        "m",
        "--",
        "run tests",
    ]


def _save_second_provider() -> None:
    from vibepod.core.providers import Provider, save_provider

    save_provider(
        Provider(
            "other",
            "openai-chat",
            "https://example.org/v1",
            auth="key",
            models=("n",),
            default_model="n",
        ),
        key="secret",
    )


def test_task_create_pi_rejects_providers_without_model(
    monkeypatch,
    tmp_path,
    tmp_task_store,
    provider_registry,
) -> None:
    _save_second_provider()
    stub = _CapturingDockerManager()
    monkeypatch.setattr(task_cmd, "get_config", lambda: _task_config_with("pi"))
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    with pytest.raises(typer.Exit):
        task_cmd.task_create(
            agent="pi",
            prompt="go",
            workspace=tmp_path,
            provider_names=["hosted", "other"],
        )
    assert stub.run_kwargs is None


def test_task_create_pi_providers_accept_explicit_model(
    monkeypatch,
    tmp_path,
    tmp_task_store,
    provider_registry,
) -> None:
    _save_second_provider()
    stub = _CapturingDockerManager()
    monkeypatch.setattr(task_cmd, "get_config", lambda: _task_config_with("pi"))
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    task_cmd.task_create(
        agent="pi",
        prompt="go",
        workspace=tmp_path,
        provider_names=["hosted", "other"],
        passthrough_args=["--model", "other/n"],
    )

    wrapped = json.loads(stub.run_kwargs["env"]["VIBEPOD_PROVIDER_COMMAND"])
    assert wrapped == ["pi", "--mode", "json", "--model", "other/n", "--", "go"]


def test_task_create_opencode_provider_rejected_no_headless(
    monkeypatch,
    tmp_path,
    tmp_task_store,
    provider_registry,
) -> None:
    with pytest.raises(typer.Exit):
        task_cmd.task_create(
            agent="opencode",
            prompt="go",
            workspace=tmp_path,
            provider_names=["hosted"],
        )


def test_task_create_provider_wrapper_follows_native_entrypoint_with_init(
    monkeypatch,
    tmp_path,
    tmp_task_store,
    provider_registry,
) -> None:
    stub = _CapturingDockerManager()
    stub.resolve_launch_command = lambda image, command: ["native-entrypoint", *(command or [])]
    config = _task_config_with("tau")
    config["agents"]["tau"]["init"] = ["echo initialization"]
    monkeypatch.setattr(task_cmd, "get_config", lambda: config)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    task_cmd.task_create(
        agent="tau",
        prompt="run tests",
        workspace=tmp_path,
        provider_names=["hosted"],
        passthrough_args=["--model", "other"],
    )

    kwargs = stub.run_kwargs
    assert kwargs is not None
    # UID mapping (native entrypoint) runs first, the bootstrap after it.
    assert kwargs["command"] == [
        "native-entrypoint",
        "python3",
        "/opt/vibepod/provider-bootstrap.py",
    ]
    assert kwargs["entrypoint"] is not None
    wrapped = json.loads(kwargs["env"]["VIBEPOD_PROVIDER_COMMAND"])
    # Explicit passthrough model wins; the routing flag survives.
    assert wrapped == ["tau", "-p", "--provider", "hosted", "run tests", "--model", "other"]


class _MetadataDockerManager(_CapturingDockerManager):
    """Stub whose containers expose a resolved image with id and labels."""

    def run_agent(self, **kwargs):
        container = super().run_agent(**kwargs)
        container.image = type(
            "_Image",
            (),
            {
                "id": "sha256:" + "d" * 64,
                "labels": {"vibepod.agent.version": "2.1.0"},
            },
        )()
        return container


def test_task_create_records_image_metadata(monkeypatch, tmp_path, tmp_task_store) -> None:
    stub = _MetadataDockerManager()
    monkeypatch.setattr(task_cmd, "get_config", _make_config)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    task_cmd.task_create(agent="claude", prompt="do a thing", workspace=tmp_path)

    rows = tmp_task_store.list()
    assert len(rows) == 1
    assert rows[0].image_tag == "latest"
    assert rows[0].image_hash == "sha256:" + "d" * 64
    assert rows[0].agent_version == "2.1.0"


def test_task_create_survives_missing_image_metadata(
    monkeypatch,
    tmp_path,
    tmp_task_store,
) -> None:
    stub = _CapturingDockerManager()
    monkeypatch.setattr(task_cmd, "get_config", _make_config)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: stub)

    task_cmd.task_create(agent="claude", prompt="do a thing", workspace=tmp_path)

    rows = tmp_task_store.list()
    assert len(rows) == 1
    assert rows[0].image_tag == "latest"
    assert rows[0].image_hash is None
    assert rows[0].agent_version is None
