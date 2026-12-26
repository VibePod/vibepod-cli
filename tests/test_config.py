"""Configuration tests."""

from __future__ import annotations

from pathlib import Path

import yaml
from typer.testing import CliRunner

from vibepod.cli import app
from vibepod.constants import DEFAULT_IMAGES, SUPPORTED_AGENTS
from vibepod.core.config import deep_merge, get_config

runner = CliRunner()


def test_deep_merge() -> None:
    base = {"a": 1, "nested": {"x": 1, "y": 2}}
    override = {"nested": {"y": 999, "z": 3}, "b": 2}
    merged = deep_merge(base, override)
    assert merged == {"a": 1, "b": 2, "nested": {"x": 1, "y": 999, "z": 3}}


def test_config_init_creates_project_config(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["config", "init"])
    assert result.exit_code == 0
    project_config = Path(".vibepod/config.yaml")
    assert project_config.exists()
    assert project_config.read_text(encoding="utf-8") == "version: 1\n"


def test_config_init_does_not_overwrite_existing_config_without_force(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    project_config = Path(".vibepod/config.yaml")
    project_config.parent.mkdir(parents=True, exist_ok=True)
    project_config.write_text("default_agent: codex\n", encoding="utf-8")

    result = runner.invoke(app, ["config", "init"])
    assert result.exit_code == 1
    assert "already exists" in result.stdout
    assert project_config.read_text(encoding="utf-8") == "default_agent: codex\n"


def test_config_init_force_overwrites_existing_config(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    project_config = Path(".vibepod/config.yaml")
    project_config.parent.mkdir(parents=True, exist_ok=True)
    project_config.write_text("default_agent: codex\n", encoding="utf-8")

    result = runner.invoke(app, ["config", "init", "--force"])
    assert result.exit_code == 0
    assert project_config.read_text(encoding="utf-8") == "version: 1\n"


def test_config_init_with_agent_creates_project_config_with_agent_block(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["config", "init", "claude"])
    assert result.exit_code == 0

    project_config = Path(".vibepod/config.yaml")
    loaded = yaml.safe_load(project_config.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    assert loaded["version"] == 1
    assert isinstance(loaded.get("agents"), dict)
    assert isinstance(loaded["agents"].get("claude"), dict)
    assert loaded["agents"]["claude"]["enabled"] is True
    assert loaded["agents"]["claude"]["env"] == {}
    assert loaded["agents"]["claude"]["volumes"] == []
    assert loaded["agents"]["claude"]["init"] == []
    assert isinstance(loaded["agents"]["claude"]["image"], str)


def test_config_init_with_agent_appends_to_existing_project_config(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    project_config = Path(".vibepod/config.yaml")
    project_config.parent.mkdir(parents=True, exist_ok=True)
    project_config.write_text("version: 1\ndefault_agent: codex\n", encoding="utf-8")

    result = runner.invoke(app, ["config", "init", "gemini"])
    assert result.exit_code == 0

    loaded = yaml.safe_load(project_config.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    assert loaded["default_agent"] == "codex"
    assert isinstance(loaded.get("agents"), dict)
    assert isinstance(loaded["agents"].get("gemini"), dict)


def test_config_init_with_agent_fails_when_agent_already_configured(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    project_config = Path(".vibepod/config.yaml")
    project_config.parent.mkdir(parents=True, exist_ok=True)
    project_config.write_text(
        "version: 1\nagents:\n  claude:\n    enabled: true\n",
        encoding="utf-8",
    )

    result = runner.invoke(app, ["config", "init", "claude"])
    assert result.exit_code == 1
    assert "already contains agent 'claude'" in result.stdout

    loaded = yaml.safe_load(project_config.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    assert isinstance(loaded.get("agents"), dict)
    assert loaded["agents"]["claude"]["enabled"] is True


def test_config_path_shows_config_dir_and_proxy_db(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["config", "path"])
    assert result.exit_code == 0
    config_root = tmp_path.resolve()
    assert f"Config:  {config_root}" in result.stdout
    assert f"Global:  {config_root / 'config.yaml'}" in result.stdout
    assert f"Project: {config_root / '.vibepod' / 'config.yaml'}" in result.stdout
    assert f"Logs:    {config_root / 'logs.db'}" in result.stdout
    assert f"Proxy:   {config_root / 'proxy' / 'proxy.db'}" in result.stdout


def test_config_path_reports_configured_proxy_db(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    global_config = tmp_path / "config.yaml"
    global_config.write_text(
        f"proxy:\n  db_path: {tmp_path / 'custom' / 'proxy.db'}\n",
        encoding="utf-8",
    )

    result = runner.invoke(app, ["config", "path"])
    assert result.exit_code == 0
    assert f"Proxy:   {tmp_path.resolve() / 'custom' / 'proxy.db'}" in result.stdout


def test_config_path_global_only_prints_single_path(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["config", "path", "--global"])
    assert result.exit_code == 0
    assert result.stdout.strip() == str(tmp_path.resolve() / "config.yaml")


def test_config_path_project_only_prints_single_path(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["config", "path", "--project"])
    assert result.exit_code == 0
    assert result.stdout.strip() == str(tmp_path / ".vibepod" / "config.yaml")


def test_default_config_exposes_agent_init(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path))
    config = get_config()
    agents = config.get("agents", {})
    assert isinstance(agents, dict)

    for agent in SUPPORTED_AGENTS:
        assert agents[agent]["init"] == []


def test_default_config_exposes_agent_ports(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path))
    config = get_config()
    agents = config.get("agents", {})
    assert isinstance(agents, dict)

    for agent in SUPPORTED_AGENTS:
        # dsh is web-first: its Web UI port is published by default.
        expected = ["127.0.0.1:3080:3081"] if agent == "dsh" else []
        assert agents[agent]["ports"] == expected


def test_default_config_exposes_agent_auto_pull(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path))
    config = get_config()
    agents = config.get("agents", {})
    assert isinstance(agents, dict)

    for agent in SUPPORTED_AGENTS:
        assert agents[agent]["auto_pull"] is None


def test_default_config_dsh_publishes_web_port_loopback_only(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path))
    config = get_config()

    assert config["agents"]["dsh"]["ports"] == ["127.0.0.1:3080:3081"]
    assert config["agents"]["dsh"]["enabled"] is True


def test_per_agent_auto_pull_override(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path))
    global_config = tmp_path / "config.yaml"
    global_config.write_text(
        "auto_pull: false\nagents:\n  claude:\n    auto_pull: true\n",
        encoding="utf-8",
    )
    config = get_config()
    assert config["auto_pull"] is False
    assert config["agents"]["claude"]["auto_pull"] is True
    # Other agents should still have None (unset)
    assert config["agents"]["gemini"]["auto_pull"] is None


def test_default_config_includes_llm_section(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    for var in ("VP_LLM_ENABLED", "VP_LLM_BASE_URL", "VP_LLM_API_KEY", "VP_LLM_MODEL"):
        monkeypatch.delenv(var, raising=False)
    config = get_config()
    llm = config.get("llm")
    assert isinstance(llm, dict)
    assert llm["enabled"] is False
    assert llm["base_url"] == ""
    assert llm["api_key"] == ""
    assert llm["model"] == ""


def test_llm_env_overrides(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("VP_LLM_ENABLED", "true")
    monkeypatch.setenv("VP_LLM_BASE_URL", "http://localhost:11434/v1")
    monkeypatch.setenv("VP_LLM_API_KEY", "sk-test")
    monkeypatch.setenv("VP_LLM_MODEL", "llama3")
    config = get_config()
    llm = config["llm"]
    assert llm["enabled"] is True
    assert llm["base_url"] == "http://localhost:11434/v1"
    assert llm["api_key"] == "sk-test"
    assert llm["model"] == "llama3"


# ---------------------------------------------------------------------------
# allow-dir / remove-dir / list-allowed-dirs subcommand tests
# ---------------------------------------------------------------------------


def test_allow_dir_adds_current_directory(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["config", "allow-dir"])
    assert result.exit_code == 0, result.stdout
    assert str(tmp_path) in result.stdout


def test_allow_dir_accepts_explicit_path(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path / "cfg"))
    target = tmp_path / "myproject"
    target.mkdir()

    result = runner.invoke(app, ["config", "allow-dir", str(target)])
    assert result.exit_code == 0, result.stdout
    assert str(target) in result.stdout


def test_allow_dir_rejects_nonexistent_path(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path / "cfg"))

    result = runner.invoke(app, ["config", "allow-dir", str(tmp_path / "nonexistent")])
    assert result.exit_code == 1


def test_allow_dir_rejects_home_directory(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path / "cfg"))
    home = str(Path.home())

    result = runner.invoke(app, ["config", "allow-dir", home])
    assert result.exit_code == 1
    assert "protected" in result.stdout


def test_allow_dir_rejects_root_directory(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path / "cfg"))

    result = runner.invoke(app, ["config", "allow-dir", "/"])
    assert result.exit_code == 1
    assert "protected" in result.stdout


def test_remove_dir_removes_allowed_directory(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path / "cfg"))
    target = tmp_path / "myproject"
    target.mkdir()

    runner.invoke(app, ["config", "allow-dir", str(target)])
    result = runner.invoke(app, ["config", "remove-dir", str(target)])
    assert result.exit_code == 0, result.stdout
    assert str(target) in result.stdout


def test_remove_dir_fails_when_not_in_list(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path / "cfg"))
    target = tmp_path / "myproject"
    target.mkdir()

    result = runner.invoke(app, ["config", "remove-dir", str(target)])
    assert result.exit_code == 1


def test_list_allowed_dirs_shows_added_directories(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path / "cfg"))
    target = tmp_path / "myproject"
    target.mkdir()

    runner.invoke(app, ["config", "allow-dir", str(target)])
    result = runner.invoke(app, ["config", "list-allowed-dirs"])
    assert result.exit_code == 0, result.stdout
    assert str(target) in result.stdout


def test_list_allowed_dirs_empty(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path / "cfg"))

    result = runner.invoke(app, ["config", "list-allowed-dirs"])
    assert result.exit_code == 0
    assert "No directories" in result.stdout


def test_default_config_includes_hermes_agent(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path))
    config = get_config()

    hermes = config["agents"]["hermes"]

    assert hermes["enabled"] is True
    assert hermes["image"] == "vibepod/hermes:latest"
    assert hermes["auto_pull"] is None
    assert hermes["env"] == {}
    assert hermes["volumes"] == []
    # Unlike dsh, this integration publishes nothing.
    assert hermes["ports"] == []
    assert hermes["init"] == []


def test_legacy_devstral_config_merges_as_vibe(monkeypatch, tmp_path: Path) -> None:
    config_root = tmp_path / "global"
    config_root.mkdir()
    monkeypatch.setenv("VP_CONFIG_DIR", str(config_root))
    monkeypatch.chdir(tmp_path)
    (config_root / "config.yaml").write_text(
        "default_agent: devstral\n"
        "agents:\n  devstral:\n    image: custom/legacy:latest\n"
        "    env:\n      LEGACY: preserved\n      SHARED: global\n",
    )
    project = tmp_path / ".vibepod"
    project.mkdir()
    (project / "config.yaml").write_text(
        "agents:\n  devstral:\n    env:\n      SHARED: project\n"
        "  vibe:\n    image: custom/vibe:latest\n",
    )
    config = get_config()
    assert "devstral" not in config["agents"]
    assert config["agents"]["vibe"]["image"] == "custom/vibe:latest"
    assert config["agents"]["vibe"]["env"] == {"LEGACY": "preserved", "SHARED": "project"}


def test_legacy_devstral_herdr_integrations_merge_as_vibe(monkeypatch, tmp_path: Path) -> None:
    config_root = tmp_path / "global"
    config_root.mkdir()
    monkeypatch.setenv("VP_CONFIG_DIR", str(config_root))
    monkeypatch.chdir(tmp_path)
    (config_root / "config.yaml").write_text(
        "herdr:\n  integrations:\n    devstral:\n"
        "      - {source: /legacy.sh, dest: hooks/legacy.sh}\n"
        "    vibe:\n      - {source: /vibe.sh, dest: hooks/vibe.sh}\n",
    )
    integrations = get_config()["herdr"]["integrations"]
    assert "devstral" not in integrations
    assert integrations["vibe"] == [
        {"source": "/legacy.sh", "dest": "hooks/legacy.sh"},
        {"source": "/vibe.sh", "dest": "hooks/vibe.sh"},
    ]


def test_config_init_resolves_legacy_devstral_to_vibe(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["config", "init", "devstral"])
    assert result.exit_code == 0

    loaded = yaml.safe_load(Path(".vibepod/config.yaml").read_text(encoding="utf-8"))
    assert "devstral" not in loaded["agents"]
    assert isinstance(loaded["agents"]["vibe"], dict)


def test_config_init_vibe_fails_when_legacy_devstral_configured(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    project_config = Path(".vibepod/config.yaml")
    project_config.parent.mkdir(parents=True, exist_ok=True)
    project_config.write_text("agents:\n  devstral:\n    env: {}\n", encoding="utf-8")

    result = runner.invoke(app, ["config", "init", "vibe"])
    assert result.exit_code == 1
    assert "already contains agent 'vibe'" in result.stdout


def test_default_config_includes_cline_agent(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path))
    config = get_config()

    cline = config["agents"]["cline"]

    assert cline["enabled"] is True
    assert cline["image"] == "vibepod/cline:latest"
    assert cline["auto_pull"] is None
    assert cline["env"] == {}
    assert cline["volumes"] == []
    assert cline["ports"] == []
    assert cline["init"] == []


def test_default_config_includes_junie_agent(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path))
    config = get_config()

    junie = config["agents"]["junie"]

    assert junie["enabled"] is True
    assert junie["image"] == "vibepod/junie:latest"
    assert junie["auto_pull"] is None
    assert junie["env"] == {}
    assert junie["volumes"] == []
    # Unlike dsh, this integration publishes nothing.
    assert junie["ports"] == []
    assert junie["init"] == []


def test_default_config_includes_cursor_agent(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path))
    # Default images are resolved at import time, so VP_IMAGE_* in the test
    # environment would leak in; pin the entry the config must pick up.
    monkeypatch.setitem(DEFAULT_IMAGES, "cursor", "example/cursor:default")
    config = get_config()

    cursor = config["agents"]["cursor"]

    assert cursor["enabled"] is True
    assert cursor["image"] == "example/cursor:default"
    assert cursor["auto_pull"] is None
    assert cursor["env"] == {}
    assert cursor["volumes"] == []
    # Unlike dsh, this integration publishes nothing.
    assert cursor["ports"] == []
    assert cursor["init"] == []


def test_default_config_includes_warp_agent(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path))
    # Default images are resolved at import time, so VP_IMAGE_* in the test
    # environment would leak in; pin the entry the config must pick up.
    monkeypatch.setitem(DEFAULT_IMAGES, "warp", "example/warp:default")
    config = get_config()

    warp = config["agents"]["warp"]

    assert warp["enabled"] is True
    assert warp["image"] == "example/warp:default"
    assert warp["auto_pull"] is None
    assert warp["env"] == {}
    assert warp["volumes"] == []
    # Unlike dsh, this integration publishes nothing.
    assert warp["ports"] == []
    assert warp["init"] == []


def test_default_config_includes_goose_agent(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path))
    # Default images are resolved at import time, so VP_IMAGE_* in the test
    # environment would leak in; pin the entry the config must pick up.
    monkeypatch.setitem(DEFAULT_IMAGES, "goose", "example/goose:default")
    config = get_config()

    goose = config["agents"]["goose"]

    assert goose["enabled"] is True
    assert goose["image"] == "example/goose:default"
    assert goose["auto_pull"] is None
    assert goose["env"] == {}
    assert goose["volumes"] == []
    # Unlike dsh, this integration publishes nothing.
    assert goose["ports"] == []
    assert goose["init"] == []
