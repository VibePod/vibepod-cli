"""Tests for scripts/update_acp_adapters.py (no network)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from vibepod.core.agents import ACP_ADAPTER_PACKAGES

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "update_acp_adapters.py"


@pytest.fixture
def script():
    spec = importlib.util.spec_from_file_location("update_acp_adapters", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_pins_parses_every_adapter_in_agents_py(script) -> None:
    found = {
        match["agent"]: f"{match['name']}@{match['version']}"
        for _, match in script.pins(script.AGENTS_FILE.read_text())
    }
    assert found == ACP_ADAPTER_PACKAGES


def test_rewrites_only_outdated_pins(script, tmp_path, monkeypatch, capsys) -> None:
    copy = tmp_path / "agents.py"
    copy.write_text(script.AGENTS_FILE.read_text())
    monkeypatch.setattr(script, "AGENTS_FILE", copy)
    latest = {"@agentclientprotocol/claude-agent-acp": "9.9.9"}
    monkeypatch.setattr(
        script,
        "latest_version",
        lambda name: latest.get(name) or ACP_ADAPTER_PACKAGES_VERSION[name],
    )
    monkeypatch.setattr(sys, "argv", ["update_acp_adapters.py"])

    assert script.main() == 0

    text = copy.read_text()
    assert '"claude": "@agentclientprotocol/claude-agent-acp@9.9.9",' in text
    assert f'"codex": "{ACP_ADAPTER_PACKAGES["codex"]}",' in text
    assert "claude: @agentclientprotocol/claude-agent-acp@" in capsys.readouterr().out


def test_check_reports_without_writing(script, tmp_path, monkeypatch) -> None:
    copy = tmp_path / "agents.py"
    original = script.AGENTS_FILE.read_text()
    copy.write_text(original)
    monkeypatch.setattr(script, "AGENTS_FILE", copy)
    monkeypatch.setattr(script, "latest_version", lambda name: "9.9.9")
    monkeypatch.setattr(sys, "argv", ["update_acp_adapters.py", "--check"])

    assert script.main() == 1
    assert copy.read_text() == original


ACP_ADAPTER_PACKAGES_VERSION = {
    package.rsplit("@", 1)[0]: package.rsplit("@", 1)[1]
    for package in ACP_ADAPTER_PACKAGES.values()
}
