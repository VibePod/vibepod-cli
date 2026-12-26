"""Doctor command smoke tests."""

from __future__ import annotations

import json
import time
from pathlib import Path

from typer.testing import CliRunner

from vibepod.cli import app

runner = CliRunner()


def test_engine_mounts_host_sockets_assumes_capable_when_engine_unreachable(monkeypatch) -> None:
    """A dead engine must not read as a capability skip, so the probe reports the
    real connection error instead of a misleading 'skipped' message."""
    from vibepod.commands import doctor as doctor_cmd

    class _UnreachableEngine:
        def __init__(self) -> None:
            raise RuntimeError("engine not reachable")

    monkeypatch.setattr("vibepod.core.docker.DockerManager", _UnreachableEngine)
    assert doctor_cmd._engine_mounts_host_sockets() is True


def test_herdr_doctor_vm_backed_engine_skips_injected_file_failures(
    monkeypatch,
    tmp_path: Path,
    capsys,
) -> None:
    """On a VM-backed engine the deliberately-uninjected hook files and unregistered
    settings are reported as expected, not counted as failures."""
    from vibepod.commands import doctor as doctor_cmd

    _herdr_doctor_env(monkeypatch, tmp_path, global_config="herdr: true\n")
    monkeypatch.setattr(doctor_cmd, "_engine_mounts_host_sockets", lambda: False)

    # A VM-backed engine can't inject hooks, so this must NOT raise typer.Exit(1)
    # even though no hook files or settings registration exist yet.
    doctor_cmd.herdr_doctor(agent="claude")

    # Rich wraps long paths (macOS temp dirs), so compare with the lines joined
    out = " ".join(capsys.readouterr().out.split())
    assert "run `vp run claude` inside a pane to inject" not in out
    assert "absent (expected: engine can't mount the herdr socket" in out


class _RecordingEngine:
    """DockerManager stand-in that records the containers the doctor starts."""

    runs: list[dict] = []

    def __init__(self) -> None:
        engine = self

        class _Containers:
            def run(self, image: str, **kwargs) -> bytes:
                engine.runs.append({"image": image, **kwargs})
                return b""

        class _Client:
            containers = _Containers()

        self.client = _Client()


def _herdr_doctor_env(monkeypatch, tmp_path: Path, *, global_config: str) -> Path:
    """A herdr pane with a socket, the given global config and an empty claude config dir."""
    from vibepod.commands import doctor as doctor_cmd

    root = tmp_path / "vp-config"
    root.mkdir()
    (root / "config.yaml").write_text(global_config, encoding="utf-8")
    monkeypatch.setenv("VP_CONFIG_DIR", str(root))
    monkeypatch.setenv("HERDR_ENV", "1")
    monkeypatch.setenv("HERDR_PANE_ID", "pane-1")
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()

    monkeypatch.setattr(doctor_cmd, "agent_config_dir", lambda _agent, _profile="default": cfg_dir)
    monkeypatch.setattr(doctor_cmd, "resolve_profile", lambda _profile, _config: "default")
    monkeypatch.setattr("vibepod.core.herdr.resolve_socket", lambda: Path("/fake/herdr.sock"))
    monkeypatch.setattr("vibepod.core.herdr.resolve_binary", lambda: None)
    monkeypatch.setattr("vibepod.core.herdr.release_agent", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(doctor_cmd, "_engine_mounts_host_sockets", lambda: True)
    _RecordingEngine.runs = []
    monkeypatch.setattr("vibepod.core.docker.DockerManager", _RecordingEngine)
    return cfg_dir


def _inject_claude_hook(cfg_dir: Path) -> None:
    """What an earlier opted-in run left behind, and an agent could have edited since."""
    hooks = cfg_dir / "hooks"
    hooks.mkdir()
    for name in ("herdr-agent-state.sh", "herdr-report.js"):
        (hooks / name).write_bytes(b"#!/bin/sh\n")
        (hooks / name).chmod(0o755)
    (cfg_dir / "settings.json").write_text('{"hooks": "herdr-agent-state.sh"}', encoding="utf-8")


def test_herdr_doctor_skips_container_probe_without_opt_in(
    monkeypatch,
    tmp_path: Path,
    capsys,
) -> None:
    """Without `herdr: true` the probe must not mount the socket or run the config dir's hook."""
    from vibepod.commands import doctor as doctor_cmd

    cfg_dir = _herdr_doctor_env(monkeypatch, tmp_path, global_config="")
    _inject_claude_hook(cfg_dir)

    doctor_cmd.herdr_doctor(agent="claude")

    assert _RecordingEngine.runs == []
    assert "skipped: container wiring is off" in capsys.readouterr().out


def test_herdr_doctor_ignores_the_opt_in_from_the_project_config(
    monkeypatch,
    tmp_path: Path,
) -> None:
    """The workspace's .vibepod/config.yaml can't enable the probe either."""
    from vibepod.commands import doctor as doctor_cmd

    cfg_dir = _herdr_doctor_env(monkeypatch, tmp_path, global_config="")
    _inject_claude_hook(cfg_dir)
    project = tmp_path / "project"
    (project / ".vibepod").mkdir(parents=True)
    (project / ".vibepod" / "config.yaml").write_text("herdr: true\n", encoding="utf-8")
    monkeypatch.chdir(project)

    doctor_cmd.herdr_doctor(agent="claude")

    assert _RecordingEngine.runs == []


def test_herdr_doctor_without_opt_in_expects_no_injected_hooks(
    monkeypatch,
    tmp_path: Path,
    capsys,
) -> None:
    """vp run injects nothing without the opt-in, so absent hooks are not a problem."""
    from vibepod.commands import doctor as doctor_cmd

    _herdr_doctor_env(monkeypatch, tmp_path, global_config="")

    doctor_cmd.herdr_doctor(agent="claude")

    # Rich wraps long paths (macOS temp dirs), so compare with the lines joined
    out = " ".join(capsys.readouterr().out.split())
    assert "inside a pane to inject" not in out
    assert "absent (expected: container wiring is off" in out
    assert "not registered (container wiring is off)" in out


def test_herdr_doctor_runs_container_probe_with_opt_in(monkeypatch, tmp_path: Path) -> None:
    from vibepod.commands import doctor as doctor_cmd

    cfg_dir = _herdr_doctor_env(monkeypatch, tmp_path, global_config="herdr: true\n")
    _inject_claude_hook(cfg_dir)

    doctor_cmd.herdr_doctor(agent="claude")

    assert len(_RecordingEngine.runs) == 1
    assert str(Path("/fake/herdr.sock")) in _RecordingEngine.runs[0]["volumes"]


def test_doctor_missing_dir(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        "vibepod.commands.doctor.agent_config_dir",
        lambda _agent, _profile="default": tmp_path / "does-not-exist",
    )
    result = runner.invoke(app, ["doctor", "claude"])
    assert result.exit_code == 1


def test_doctor_valid_token(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        "vibepod.commands.doctor.agent_config_dir",
        lambda _agent, _profile="default": tmp_path,
    )
    future_ms = int((time.time() + 3600) * 1000)
    (tmp_path / ".credentials.json").write_text(
        json.dumps(
            {
                "claudeAiOauth": {
                    "accessToken": "a",
                    "refreshToken": "r",
                    "expiresAt": future_ms,
                    "scopes": ["user:inference"],
                },
            },
        ),
    )
    result = runner.invoke(app, ["doctor", "claude"])
    assert result.exit_code == 0
    assert "refreshToken:  present" in result.stdout
    assert "accessToken:   present" in result.stdout


def test_doctor_expired_token(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        "vibepod.commands.doctor.agent_config_dir",
        lambda _agent, _profile="default": tmp_path,
    )
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    past_ms = int((time.time() - 3600) * 1000)
    (tmp_path / ".credentials.json").write_text(
        json.dumps(
            {
                "claudeAiOauth": {
                    "accessToken": "a",
                    "refreshToken": "r",
                    "expiresAt": past_ms,
                },
            },
        ),
    )
    result = runner.invoke(app, ["doctor", "claude"])
    assert result.exit_code == 2
    assert "EXPIRED" in result.stdout


def test_doctor_expired_creds_but_stored_token_is_ok(tmp_path: Path, monkeypatch) -> None:
    """Expired credentials.json should NOT exit 2 when a stored token covers auth."""
    monkeypatch.setattr(
        "vibepod.commands.doctor.agent_config_dir",
        lambda _agent, _profile="default": tmp_path,
    )
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    past_ms = int((time.time() - 3600) * 1000)
    (tmp_path / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"accessToken": "a", "expiresAt": past_ms}}),
    )
    (tmp_path / "oauth-token").write_text("sk-stored\n", encoding="utf-8")
    result = runner.invoke(app, ["doctor", "claude"])
    assert result.exit_code == 0
    assert "stored long-lived token" in result.stdout


def test_doctor_missing_refresh_token(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        "vibepod.commands.doctor.agent_config_dir",
        lambda _agent, _profile="default": tmp_path,
    )
    future_ms = int((time.time() + 3600) * 1000)
    (tmp_path / ".credentials.json").write_text(
        json.dumps(
            {
                "claudeAiOauth": {
                    "accessToken": "a",
                    "expiresAt": future_ms,
                },
            },
        ),
    )
    result = runner.invoke(app, ["doctor", "claude"])
    assert result.exit_code == 0
    assert "refreshToken:  MISSING" in result.stdout


def test_doctor_reports_stored_token_mode(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        "vibepod.commands.doctor.agent_config_dir",
        lambda _agent, _profile="default": tmp_path,
    )
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    (tmp_path / "oauth-token").write_text("sk-xyz\n", encoding="utf-8")
    result = runner.invoke(app, ["doctor", "claude"])
    assert result.exit_code == 0
    assert "stored long-lived token" in result.stdout


def test_doctor_reports_host_env_mode(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        "vibepod.commands.doctor.agent_config_dir",
        lambda _agent, _profile="default": tmp_path,
    )
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "host-token-abc")
    result = runner.invoke(app, ["doctor", "claude"])
    assert result.exit_code == 0
    assert "CLAUDE_CODE_OAUTH_TOKEN" in result.stdout
    assert "passed from host env" in result.stdout
