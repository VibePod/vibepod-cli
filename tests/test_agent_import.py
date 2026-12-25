"""Tests for the agent configuration import core."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from vibepod.constants import SUPPORTED_AGENTS
from vibepod.core.agent_import import (
    AGENT_ROOTS,
    ALL_CATEGORIES,
    DEFAULT_CATEGORIES,
    IMPORT_SPECS,
    OPT_IN_CATEGORIES,
    SHARED_SKILLS,
    ImportConflictError,
    agent_import_entries,
    apply_import,
    env_root_overrides,
    host_path_warnings,
    plan_import,
    scan_host,
)
from vibepod.core.agents import get_agent_spec


def test_every_supported_agent_has_import_entries() -> None:
    for agent in SUPPORTED_AGENTS:
        entries = agent_import_entries(agent)
        assert entries, f"{agent} has no import entries"


def test_entries_use_relative_paths_only() -> None:
    for agent in SUPPORTED_AGENTS:
        for entry in agent_import_entries(agent):
            assert not entry.source.startswith("/"), (agent, entry.source)
            assert not entry.source.startswith("~"), (agent, entry.source)
            assert not entry.dest.startswith("/"), (agent, entry.dest)
            assert ".." not in entry.source.split("/"), (agent, entry.source)
            assert ".." not in entry.dest.split("/"), (agent, entry.dest)


def test_unsupported_agent_raises() -> None:
    with pytest.raises(ValueError, match="Unsupported agent"):
        agent_import_entries("nope")


def test_default_and_opt_in_categories_are_disjoint() -> None:
    assert not DEFAULT_CATEGORIES & OPT_IN_CATEGORIES


#: Agents whose mount is their own config dir rather than a container HOME.
_CONFIG_DIR_AGENTS = {"claude", "qwen", "freebuff", "hermes"}


def test_home_mounted_agents_keep_home_relative_layout() -> None:
    """For HOME-mounted agents the destination equals the host-home-relative path."""
    for agent in SUPPORTED_AGENTS:
        if agent in _CONFIG_DIR_AGENTS:
            continue
        for entry in agent_import_entries(agent):
            assert entry.dest == entry.source, (
                f"{agent}: {entry.source} -> {entry.dest}; HOME-mounted agents keep "
                "the path relative to HOME, see AGENT_SPECS extra_env"
            )


def test_config_dir_agents_strip_their_host_prefix() -> None:
    """claude/qwen/freebuff/hermes mount the config dir itself, so the prefix is dropped."""
    prefixes = {
        "claude": ".claude/",
        "qwen": ".qwen",
        "freebuff": ".config/manicode",
        "hermes": ".hermes/",
    }
    for agent, prefix in prefixes.items():
        for entry in agent_import_entries(agent):
            if entry == SHARED_SKILLS:
                continue
            assert entry.source.startswith(prefix), (agent, entry.source)
            assert not entry.dest.startswith(prefix), (agent, entry.dest)


def test_config_dir_agents_are_exactly_the_non_home_mounts() -> None:
    """The exemption list matches the specs, so a new agent cannot drift silently."""
    derived = set()
    for agent in SUPPORTED_AGENTS:
        spec = get_agent_spec(agent)
        if spec.extra_env.get("HOME") != spec.config_mount_path:
            derived.add(agent)
    assert derived == _CONFIG_DIR_AGENTS


def _write(path: Path, text: str = "x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def test_plan_maps_sources_onto_destination(tmp_path: Path) -> None:
    home = tmp_path / "home"
    dest = tmp_path / "agents" / "claude"
    _write(home / ".claude" / "settings.json", "{}")
    _write(home / ".claude" / "commands" / "ship.md")

    plan = plan_import("claude", home, dest, DEFAULT_CATEGORIES)

    mapped = {
        (f.source.relative_to(home).as_posix(), f.dest.relative_to(dest).as_posix())
        for f in plan.files
    }
    assert mapped == {
        (".claude/settings.json", "settings.json"),
        (".claude/commands/ship.md", "commands/ship.md"),
    }


def test_plan_skips_categories_not_selected(tmp_path: Path) -> None:
    home = tmp_path / "home"
    dest = tmp_path / "dest"
    _write(home / ".claude" / "settings.json", "{}")
    _write(home / ".claude" / ".credentials.json", "{}")

    plan = plan_import("claude", home, dest, DEFAULT_CATEGORIES)

    assert not any(f.category == "credentials" for f in plan.files)
    assert any("credentials" in s.reason for s in plan.skipped)


#: A known on-disk credential per agent; every agent in the import table is listed.
_KNOWN_CREDENTIALS: dict[str, tuple[str, ...]] = {
    "claude": (".claude/.credentials.json",),
    "opencode": (".local/share/opencode/auth.json",),
    "codex": (".codex/auth.json",),
    "gemini": (".gemini/oauth_creds.json", ".gemini/mcp-oauth-tokens.json", ".gemini/.env"),
    "vibe": (".vibe/.env",),
    "auggie": (".augment/session.json",),
    "copilot": (".copilot/config.json",),
    "pi": (".pi/agent/auth.json",),
    "agy": (".agy/oauth_token.json",),
    "tau": (".tau/credentials.json",),
    "jcode": (
        ".jcode/auth.json",
        ".jcode/openai-auth.json",
        ".config/jcode/auth.json",
        ".config/jcode/openrouter.env",
    ),
    "freebuff": (".config/manicode/credentials.json",),
    "qwen": (".qwen/oauth_creds.json", ".qwen/.env"),
    "dsh": (".dsh/.credentials.yaml",),
    "hermes": (".hermes/.env", ".hermes/auth.json"),
    "cline": (".cline/data/settings/providers.json",),
    "junie": (".junie/secure_credentials.json",),
    "cursor": (".config/cursor/auth.json",),
    # /login writes the keys of key-based providers into config.json.
    "eca": (".config/eca/config.json", ".cache/eca/db.transit.json"),
}

#: Agents that keep no credential file at all: Warp stores its login only in
#: the OS keychain / Secret Service, so there is nothing on disk to opt into.
_KEYCHAIN_ONLY_AGENTS = {"warp"}


def test_known_credentials_cover_every_agent() -> None:
    assert not set(_KNOWN_CREDENTIALS) & _KEYCHAIN_ONLY_AGENTS
    assert set(_KNOWN_CREDENTIALS) | _KEYCHAIN_ONLY_AGENTS == set(IMPORT_SPECS)


@pytest.mark.parametrize(
    ("agent", "credential"),
    [(agent, path) for agent, paths in _KNOWN_CREDENTIALS.items() for path in paths],
)
def test_blanket_entries_leave_credentials_opt_in(
    tmp_path: Path,
    agent: str,
    credential: str,
) -> None:
    """A directory-wide settings entry must not carry the agent's key file along."""
    home = tmp_path / "home"
    dest = tmp_path / "dest"
    _write(home / credential, "{}")

    plan = plan_import(agent, home, dest, DEFAULT_CATEGORIES)
    assert plan.files == []

    plan = plan_import(agent, home, dest, DEFAULT_CATEGORIES | {"credentials"})
    assert [f.category for f in plan.files] == ["credentials"]


_CREDENTIAL_LIKE_NAMES = (
    "oauth_creds.json",
    "mcp-oauth-tokens.json",
    "credentials.json",
    ".credentials.yaml",
    "auth.json",
    "api_token",
    "client_secret.json",
    ".env",
    "private.key",
    "cert.pem",
)


@pytest.mark.parametrize("agent", sorted(IMPORT_SPECS))
def test_credential_named_files_under_any_entry_stay_opt_in(tmp_path: Path, agent: str) -> None:
    """Whatever a directory entry holds, credential-looking files are never default-on."""
    home = tmp_path / "home"
    dest = tmp_path / "dest"
    for entry in agent_import_entries(agent):
        for name in _CREDENTIAL_LIKE_NAMES:
            _write(home / entry.source / "nested" / name, "{}")

    plan = plan_import(agent, home, dest, DEFAULT_CATEGORIES)
    assert plan.files == []

    plan = plan_import(agent, home, dest, DEFAULT_CATEGORIES | {"credentials"})
    assert plan.files
    assert {f.category for f in plan.files} == {"credentials"}


def test_jcode_sessions_and_mcp_are_classified(tmp_path: Path) -> None:
    home, dest = tmp_path / "home", tmp_path / "dest"
    _write(home / ".jcode" / "config.toml", "")
    _write(home / ".jcode" / "mcp.json", "{}")
    _write(home / ".jcode" / "sessions" / "s1.json", "{}")

    plan = plan_import("jcode", home, dest, DEFAULT_CATEGORIES)

    assert {(f.category, f.dest.relative_to(dest).as_posix()) for f in plan.files} == {
        ("settings", ".jcode/config.toml"),
        ("mcp", ".jcode/mcp.json"),
    }
    assert any("--with-sessions" in s.reason for s in plan.skipped)


#: Agents that discover skills in ~/.agents/skills inside their persisted mount.
_SHARED_SKILLS_AGENTS = {
    "codex",
    "opencode",
    "auggie",
    "tau",
    "jcode",
    "dsh",
    "hermes",
    "cline",
    "cursor",
    "warp",
}


def test_shared_skills_are_imported_where_the_agent_reads_them() -> None:
    from vibepod.commands.run import _agent_skill_paths

    for agent in SUPPORTED_AGENTS:
        uses_shared = SHARED_SKILLS in agent_import_entries(agent)
        assert uses_shared == (agent in _SHARED_SKILLS_AGENTS), agent
        if uses_shared:
            mount = get_agent_spec(agent).config_mount_path
            assert f"{mount}/{SHARED_SKILLS.dest}" in _agent_skill_paths(agent), agent


@pytest.mark.parametrize("agent", sorted(_SHARED_SKILLS_AGENTS))
def test_shared_skills_directory_is_imported(tmp_path: Path, agent: str) -> None:
    home, dest = tmp_path / "home", tmp_path / "dest"
    _write(home / ".agents" / "skills" / "review" / "SKILL.md", "---\nname: review\n---\n")

    plan = plan_import(agent, home, dest, {"skills"})

    assert [(f.category, f.dest.relative_to(dest).as_posix()) for f in plan.files] == [
        ("skills", ".agents/skills/review/SKILL.md"),
    ]


def test_shared_skills_alone_do_not_count_as_an_installation(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _write(home / ".agents" / "skills" / "review" / "SKILL.md", "")

    assert scan_host(home) == {}


def test_vibe_config_is_read_from_its_home_directory(tmp_path: Path) -> None:
    """Mistral Vibe keeps its config in ~/.vibe, which the pod reads as /config/.vibe."""
    home, dest = tmp_path / "home", tmp_path / "dest"
    _write(home / ".vibe" / "config.toml", "[[mcp_servers]]\n")
    _write(home / ".vibe" / "AGENTS.md")
    _write(home / ".vibe" / "hooks.toml")
    _write(home / ".vibe" / "agents" / "redteam.toml")
    _write(home / ".vibe" / "prompts" / "redteam.md")
    _write(home / ".vibe" / "skills" / "review" / "SKILL.md")
    _write(home / ".vibe" / "logs" / "session" / "s1.json")
    _write(home / ".vibe" / ".env", "MISTRAL_API_KEY=x")
    _write(home / ".vibe" / "trusted_folders.toml")
    _write(home / ".vibe" / "worktrees" / "repo-1" / "feature" / "main.py")
    _write(home / ".config" / "mistral" / "config.toml")

    plan = plan_import("vibe", home, dest, DEFAULT_CATEGORIES)

    assert sorted((f.category, f.dest.relative_to(dest).as_posix()) for f in plan.files) == [
        ("hooks", ".vibe/hooks.toml"),
        ("memory", ".vibe/AGENTS.md"),
        ("settings", ".vibe/config.toml"),
        ("skills", ".vibe/agents/redteam.toml"),
        ("skills", ".vibe/prompts/redteam.md"),
        ("skills", ".vibe/skills/review/SKILL.md"),
    ]
    assert sorted(s.reason for s in plan.skipped) == [
        "category 'credentials' not selected (--with-credentials)",
        "category 'sessions' not selected (--with-sessions)",
    ]
    assert [p.relative_to(home).as_posix() for p in plan.unclassified] == [
        ".vibe/trusted_folders.toml",
    ]
    assert scan_host(home) == {"vibe": [home / ".vibe"]}


def test_vibe_home_relocates_the_vibe_directory(tmp_path: Path) -> None:
    home, dest = tmp_path / "home", tmp_path / "dest"
    custom = tmp_path / "custom-vibe"
    _write(custom / "config.toml")
    _write(custom / "prompts" / "mine.md")
    home.mkdir()

    overrides = env_root_overrides("vibe", {"VIBE_HOME": str(custom)})
    plan = plan_import("vibe", home, dest, DEFAULT_CATEGORIES, root_overrides=overrides)

    assert overrides == {".vibe": custom.resolve()}
    assert sorted(f.dest.relative_to(dest).as_posix() for f in plan.files) == [
        ".vibe/config.toml",
        ".vibe/prompts/mine.md",
    ]
    assert scan_host(home) == {}
    assert scan_host(home, {"VIBE_HOME": str(custom)}) == {"vibe": [custom.resolve()]}
    assert env_root_overrides("vibe", {}) == {}
    assert env_root_overrides("claude", {"VIBE_HOME": str(custom)}) == {}


def test_pi_models_live_under_the_agent_dir(tmp_path: Path) -> None:
    home = tmp_path / "home"
    dest = tmp_path / "dest"
    _write(home / ".pi" / "agent" / "models.json", "{}")

    plan = plan_import("pi", home, dest, DEFAULT_CATEGORIES)

    assert [(f.category, f.dest.relative_to(dest).as_posix()) for f in plan.files] == [
        ("models", ".pi/agent/models.json"),
    ]


def test_plan_includes_credentials_when_selected(tmp_path: Path) -> None:
    home = tmp_path / "home"
    dest = tmp_path / "dest"
    _write(home / ".claude" / ".credentials.json", "{}")

    plan = plan_import("claude", home, dest, DEFAULT_CATEGORIES | {"credentials"})

    assert [f.dest.name for f in plan.files] == [".credentials.json"]


def test_plan_reports_conflicts_without_touching_disk(tmp_path: Path) -> None:
    home = tmp_path / "home"
    dest = tmp_path / "dest"
    _write(home / ".claude" / "settings.json", "new")
    _write(dest / "settings.json", "old")

    plan = plan_import("claude", home, dest, DEFAULT_CATEGORIES)

    assert [c.dest.name for c in plan.conflicts] == ["settings.json"]
    assert (dest / "settings.json").read_text() == "old"


@pytest.mark.skipif(os.name == "nt", reason="symlinks need extra privileges on Windows")
def test_plan_skips_symlinks(tmp_path: Path) -> None:
    home = tmp_path / "home"
    dest = tmp_path / "dest"
    _write(tmp_path / "outside" / "secret.json", "s")
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / "settings.json").symlink_to(tmp_path / "outside" / "secret.json")

    plan = plan_import("claude", home, dest, DEFAULT_CATEGORIES)

    assert not plan.files
    assert any("symlink" in s.reason for s in plan.skipped)


@pytest.mark.skipif(os.name == "nt", reason="symlinks need extra privileges on Windows")
def test_symlinked_agent_directory_is_followed(tmp_path: Path) -> None:
    """A dotfile manager's symlinked ~/.claude is imported, not skipped file by file."""
    home, dest = tmp_path / "home", tmp_path / "dest"
    dotfiles = tmp_path / "dotfiles" / "claude"
    _write(dotfiles / "settings.json", "{}")
    _write(dotfiles / "commands" / "ship.md", "ship it")
    _write(dotfiles / "ide" / "state.json", "{}")
    home.mkdir()
    (home / ".claude").symlink_to(dotfiles, target_is_directory=True)

    plan = plan_import("claude", home, dest, DEFAULT_CATEGORIES | {"other"})

    assert plan.skipped == []
    assert sorted((f.category, f.dest.relative_to(dest).as_posix()) for f in plan.files) == [
        ("other", "ide/state.json"),
        ("settings", "settings.json"),
        ("skills", "commands/ship.md"),
    ]
    result = apply_import(plan, force=False)
    assert result.copied == 3
    assert (dest / "commands" / "ship.md").read_text() == "ship it"


@pytest.mark.skipif(os.name == "nt", reason="symlinks need extra privileges on Windows")
def test_symlinked_parent_of_the_agent_directory_is_followed(tmp_path: Path) -> None:
    home, dest = tmp_path / "home", tmp_path / "dest"
    _write(tmp_path / "dotfiles" / "config" / "opencode" / "opencode.json", "{}")
    home.mkdir()
    (home / ".config").symlink_to(tmp_path / "dotfiles" / "config", target_is_directory=True)

    plan = plan_import("opencode", home, dest, DEFAULT_CATEGORIES)

    assert [f.dest.relative_to(dest).as_posix() for f in plan.files] == [
        ".config/opencode/opencode.json",
    ]
    assert scan_host(home) == {"opencode": [home / ".config" / "opencode"]}


@pytest.mark.skipif(os.name == "nt", reason="symlinks need extra privileges on Windows")
def test_symlinks_inside_a_followed_agent_directory_are_still_skipped(tmp_path: Path) -> None:
    home, dest = tmp_path / "home", tmp_path / "dest"
    dotfiles = tmp_path / "dotfiles" / "claude"
    _write(tmp_path / "outside" / "secret.json", "s")
    _write(tmp_path / "outside" / "cmds" / "leak.md", "s")
    dotfiles.mkdir(parents=True)
    (dotfiles / "settings.json").symlink_to(tmp_path / "outside" / "secret.json")
    (dotfiles / "commands").symlink_to(tmp_path / "outside" / "cmds", target_is_directory=True)
    (dotfiles / "stray.json").symlink_to(tmp_path / "outside" / "secret.json")
    home.mkdir()
    (home / ".claude").symlink_to(dotfiles, target_is_directory=True)

    plan = plan_import("claude", home, dest, ALL_CATEGORIES)

    assert plan.files == []
    assert len(plan.skipped) == 2
    assert all("symlink" in s.reason for s in plan.skipped)


def test_plan_reports_unclassified_files(tmp_path: Path) -> None:
    home = tmp_path / "home"
    dest = tmp_path / "dest"
    _write(home / ".claude" / "settings.json", "{}")
    _write(home / ".claude" / "brand-new-thing.json", "{}")

    plan = plan_import("claude", home, dest, DEFAULT_CATEGORIES)

    assert [p.name for p in plan.unclassified] == ["brand-new-thing.json"]


def test_with_other_copies_unclassified_files(tmp_path: Path) -> None:
    home, dest = tmp_path / "home", tmp_path / "dest"
    _write(home / ".claude" / "settings.json", "{}")
    _write(home / ".claude" / "ide" / "state.json", "{}")

    plan = plan_import("claude", home, dest, DEFAULT_CATEGORIES | {"other"})

    assert plan.unclassified == []
    assert {(f.category, f.dest.relative_to(dest).as_posix()) for f in plan.files} == {
        ("settings", "settings.json"),
        ("other", "ide/state.json"),
    }
    apply_import(plan, force=False)
    assert (dest / "ide" / "state.json").read_text() == "{}"


def test_with_other_keeps_the_home_relative_layout(tmp_path: Path) -> None:
    home, dest = tmp_path / "home", tmp_path / "dest"
    _write(home / ".config" / "opencode" / "themes" / "dark.json", "{}")

    plan = plan_import("opencode", home, dest, DEFAULT_CATEGORIES | {"other"})

    assert [f.dest.relative_to(dest).as_posix() for f in plan.files] == [
        ".config/opencode/themes/dark.json",
    ]


def test_with_other_reports_conflicts(tmp_path: Path) -> None:
    home, dest = tmp_path / "home", tmp_path / "dest"
    _write(home / ".claude" / "ide" / "state.json", "new")
    _write(dest / "ide" / "state.json", "old")

    plan = plan_import("claude", home, dest, DEFAULT_CATEGORIES | {"other"})

    assert [c.dest.relative_to(dest).as_posix() for c in plan.conflicts] == ["ide/state.json"]


def test_with_other_leaves_credential_named_files_opt_in(tmp_path: Path) -> None:
    home, dest = tmp_path / "home", tmp_path / "dest"
    _write(home / ".claude" / "ide" / "api_token", "t")

    plan = plan_import("claude", home, dest, DEFAULT_CATEGORIES | {"other"})
    assert plan.files == []
    assert any("--with-credentials" in s.reason for s in plan.skipped)

    plan = plan_import("claude", home, dest, DEFAULT_CATEGORIES | {"other", "credentials"})
    assert [f.category for f in plan.files] == ["credentials"]


def test_with_other_skips_the_hermes_installer_checkout(tmp_path: Path) -> None:
    home, dest = tmp_path / "home", tmp_path / "dest"
    _write(home / ".hermes" / "hermes-agent" / "run.py", "")
    _write(home / ".hermes" / "cron" / "jobs.json", "{}")

    plan = plan_import("hermes", home, dest, DEFAULT_CATEGORIES | {"other"})

    assert [f.dest.relative_to(dest).as_posix() for f in plan.files] == ["cron/jobs.json"]


def test_apply_copies_files_and_creates_parents(tmp_path: Path) -> None:
    home, dest = tmp_path / "home", tmp_path / "dest"
    _write(home / ".claude" / "commands" / "ship.md", "body")
    plan = plan_import("claude", home, dest, DEFAULT_CATEGORIES)

    result = apply_import(plan, force=False)

    assert result.copied == 1
    assert not result.failed
    assert (dest / "commands" / "ship.md").read_text() == "body"


def test_apply_refuses_conflicts_without_force(tmp_path: Path) -> None:
    home, dest = tmp_path / "home", tmp_path / "dest"
    _write(home / ".claude" / "settings.json", "new")
    _write(dest / "settings.json", "old")
    plan = plan_import("claude", home, dest, DEFAULT_CATEGORIES)

    with pytest.raises(ImportConflictError):
        apply_import(plan, force=False)
    assert (dest / "settings.json").read_text() == "old"


def test_apply_overwrites_only_planned_files_with_force(tmp_path: Path) -> None:
    home, dest = tmp_path / "home", tmp_path / "dest"
    _write(home / ".claude" / "settings.json", "new")
    _write(dest / "settings.json", "old")
    _write(dest / "untouched.json", "keep")
    plan = plan_import("claude", home, dest, DEFAULT_CATEGORIES)

    apply_import(plan, force=True)

    assert (dest / "settings.json").read_text() == "new"
    assert (dest / "untouched.json").read_text() == "keep"


@pytest.mark.skipif(os.name == "nt", reason="file modes are POSIX-only")
def test_apply_tightens_credential_permissions(tmp_path: Path) -> None:
    home, dest = tmp_path / "home", tmp_path / "dest"
    _write(home / ".claude" / ".credentials.json", "{}")
    plan = plan_import("claude", home, dest, DEFAULT_CATEGORIES | {"credentials"})

    apply_import(plan, force=False)

    mode = stat.S_IMODE((dest / ".credentials.json").stat().st_mode)
    assert mode == 0o600
    assert stat.S_IMODE(dest.stat().st_mode) == 0o700


@pytest.mark.skipif(os.name == "nt", reason="file modes are POSIX-only")
def test_apply_keeps_execute_bits_of_helpers(tmp_path: Path) -> None:
    home, dest = tmp_path / "home", tmp_path / "dest"
    hook = home / ".claude" / "plugins" / "lint.sh"
    _write(hook, "#!/bin/sh\n")
    hook.chmod(0o755)
    _write(home / ".claude" / "plugins" / "README.md", "docs")
    plan = plan_import("claude", home, dest, DEFAULT_CATEGORIES)

    apply_import(plan, force=False)

    assert os.access(dest / "plugins" / "lint.sh", os.X_OK)
    assert stat.S_IMODE((dest / "plugins" / "README.md").stat().st_mode) & 0o111 == 0


@pytest.mark.skipif(os.name == "nt", reason="file modes are POSIX-only")
def test_executable_credential_is_still_private(tmp_path: Path) -> None:
    home, dest = tmp_path / "home", tmp_path / "dest"
    _write(home / ".claude" / ".credentials.json", "{}")
    (home / ".claude" / ".credentials.json").chmod(0o755)
    plan = plan_import("claude", home, dest, DEFAULT_CATEGORIES | {"credentials"})

    apply_import(plan, force=False)

    assert stat.S_IMODE((dest / ".credentials.json").stat().st_mode) == 0o600


@pytest.mark.skipif(os.name == "nt", reason="symlinks need extra privileges on Windows")
def test_dangling_destination_symlink_is_not_written_through(tmp_path: Path) -> None:
    home, dest = tmp_path / "home", tmp_path / "dest"
    _write(home / ".claude" / "settings.json", "new")
    dest.mkdir()
    outside = tmp_path / "outside" / "planted.json"
    (dest / "settings.json").symlink_to(outside)

    plan = plan_import("claude", home, dest, DEFAULT_CATEGORIES)
    assert not plan.files
    assert any("destination" in s.reason and "symlink" in s.reason for s in plan.skipped)

    apply_import(plan, force=True)
    assert not outside.exists()


@pytest.mark.skipif(os.name == "nt", reason="symlinks need extra privileges on Windows")
def test_symlinked_destination_directory_is_refused(tmp_path: Path) -> None:
    home, dest = tmp_path / "home", tmp_path / "dest"
    _write(home / ".claude" / "commands" / "ship.md", "body")
    outside = tmp_path / "outside"
    outside.mkdir()
    dest.mkdir()
    (dest / "commands").symlink_to(outside)

    plan = plan_import("claude", home, dest, DEFAULT_CATEGORIES)
    apply_import(plan, force=True)

    assert list(outside.iterdir()) == []


@pytest.mark.skipif(os.name == "nt", reason="symlinks need extra privileges on Windows")
def test_apply_rechecks_destination_symlinks(tmp_path: Path) -> None:
    """A symlink planted between planning and applying is still refused."""
    home, dest = tmp_path / "home", tmp_path / "dest"
    _write(home / ".claude" / "settings.json", "new")
    plan = plan_import("claude", home, dest, DEFAULT_CATEGORIES)
    dest.mkdir()
    outside = tmp_path / "outside.json"
    (dest / "settings.json").symlink_to(outside)

    result = apply_import(plan, force=True)

    assert result.copied == 0
    assert len(result.failed) == 1
    assert "symlink" in result.failed[0][1]
    assert not outside.exists()
    assert (dest / "settings.json").is_symlink()


def test_failed_copy_leaves_destination_and_no_temp_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, dest = tmp_path / "home", tmp_path / "dest"
    _write(home / ".claude" / "settings.json", "new")
    _write(dest / "settings.json", "old")
    plan = plan_import("claude", home, dest, DEFAULT_CATEGORIES)

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("vibepod.core.agent_import.shutil.copyfileobj", _boom)
    result = apply_import(plan, force=True)

    assert result.copied == 0
    assert (dest / "settings.json").read_text() == "old"
    assert sorted(p.name for p in dest.iterdir()) == ["settings.json"]


@pytest.mark.skipif(os.name == "nt", reason="file modes are POSIX-only")
def test_credential_is_never_visible_with_a_wider_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, dest = tmp_path / "home", tmp_path / "dest"
    _write(home / ".claude" / ".credentials.json", "{}")
    plan = plan_import("claude", home, dest, DEFAULT_CATEGORIES | {"credentials"})
    modes: list[int] = []
    real_replace = os.replace

    def _replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        modes.append(stat.S_IMODE(os.stat(src).st_mode))
        real_replace(src, dst)

    monkeypatch.setattr("vibepod.core.agent_import.os.replace", _replace)
    apply_import(plan, force=False)

    assert modes == [0o600]
    assert (dest / ".credentials.json").read_text() == "{}"


@pytest.mark.skipif(
    os.name == "nt" or os.geteuid() == 0,
    reason="file modes are POSIX-only and root bypasses them",
)
def test_apply_reports_unreadable_sources(tmp_path: Path) -> None:
    home, dest = tmp_path / "home", tmp_path / "dest"
    target = home / ".claude" / "settings.json"
    _write(target, "{}")
    target.chmod(0o000)
    plan = plan_import("claude", home, dest, DEFAULT_CATEGORIES)

    result = apply_import(plan, force=False)

    target.chmod(0o600)  # so tmp_path cleanup works
    assert result.copied == 0
    assert len(result.failed) == 1


def test_scan_host_reports_agents_with_an_installation(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _write(home / ".claude" / "settings.json", "{}")
    _write(home / ".codex" / "config.toml", "")

    found = scan_host(home)

    assert set(found) == {"claude", "codex"}
    assert home / ".claude" in found["claude"]


def test_agent_roots_map_every_entry() -> None:
    """Each entry sits under one agent root and maps onto the root's destination."""
    assert set(AGENT_ROOTS) == set(IMPORT_SPECS)
    for agent, entries in IMPORT_SPECS.items():
        for entry in entries:
            if entry == SHARED_SKILLS:
                continue
            matches = [
                root
                for root in AGENT_ROOTS[agent]
                if entry.source == root.source or entry.source.startswith(f"{root.source}/")
            ]
            assert len(matches) == 1, (agent, entry.source)
            root = matches[0]
            rest = entry.source[len(root.source) :].lstrip("/")
            expected = "/".join(part for part in (root.dest, rest) if part)
            assert entry.dest == expected, (agent, entry.source, entry.dest)


def test_agent_roots_are_agent_specific() -> None:
    for agent, roots in AGENT_ROOTS.items():
        for root in roots:
            assert root.source not in {".config", ".local", ".local/share"}, (agent, root)


def test_scan_host_ignores_unrelated_config_files(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _write(home / ".config" / "git" / "config", "")
    _write(home / ".local" / "share" / "fonts" / "a.ttf", "")

    assert scan_host(home) == {}


def test_scan_host_reports_the_agent_directory(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _write(home / ".config" / "opencode" / "opencode.json", "{}")

    assert scan_host(home) == {"opencode": [home / ".config" / "opencode"]}


def test_unclassified_files_come_from_agent_directories_only(tmp_path: Path) -> None:
    home, dest = tmp_path / "home", tmp_path / "dest"
    _write(home / ".config" / "opencode" / "opencode.json", "{}")
    _write(home / ".config" / "opencode" / "themes" / "dark.json", "{}")
    _write(home / ".config" / "git" / "config", "")

    plan = plan_import("opencode", home, dest, DEFAULT_CATEGORIES)

    assert [p.relative_to(home).as_posix() for p in plan.unclassified] == [
        ".config/opencode/themes/dark.json",
    ]


def test_hermes_installer_checkout_is_not_reported(tmp_path: Path) -> None:
    home, dest = tmp_path / "home", tmp_path / "dest"
    _write(home / ".hermes" / "config.yaml", "")
    _write(home / ".hermes" / "hermes-agent" / "run.py", "")

    plan = plan_import("hermes", home, dest, DEFAULT_CATEGORIES)

    assert plan.unclassified == []


def test_warp_import_takes_only_the_cli_settings(tmp_path: Path) -> None:
    """~/.config/warp-terminal is shared with the Warp terminal app."""
    home, dest = tmp_path / "home", tmp_path / "dest"
    _write(home / ".config" / "warp-terminal" / "cli" / "settings.toml", "[agents]\n")
    _write(home / ".config" / "warp-terminal" / "user_preferences.json", "{}")
    _write(home / ".local" / "state" / "warp-terminal" / "tui" / "warp.sqlite", "db")
    _write(home / ".warp" / "custom_model_routers" / "cheap.yaml", "name: cheap\n")
    _write(home / ".warp" / "themes" / "mine.yaml", "accent: red\n")

    plan = plan_import("warp", home, dest, DEFAULT_CATEGORIES)

    # HOME is the mount, so every file keeps its home-relative path.
    assert sorted((f.category, f.dest.relative_to(dest).as_posix()) for f in plan.files) == [
        ("models", ".warp/custom_model_routers/cheap.yaml"),
        ("settings", ".config/warp-terminal/cli/settings.toml"),
    ]
    # The terminal app's preferences, themes and database are neither copied
    # nor reported as leftovers of the CLI.
    assert plan.unclassified == []


def test_warp_import_never_takes_the_host_keyring(tmp_path: Path) -> None:
    """The pod's keyring path is the host user's whole login keyring."""
    home, dest = tmp_path / "home", tmp_path / "dest"
    _write(home / ".local" / "share" / "keyrings" / "login.keyring", "secrets")

    plan = plan_import("warp", home, dest, DEFAULT_CATEGORIES | {"credentials", "sessions"})

    assert plan.files == []
    assert plan.unclassified == []


def test_eca_import_classifies_its_config_directory(tmp_path: Path) -> None:
    home, dest = tmp_path / "home", tmp_path / "dest"
    eca = home / ".config" / "eca"
    _write(eca / "config.json", '{"providers": {"anthropic": {"key": "sk-ant"}}}')
    _write(eca / "AGENTS.md", "# Global rules\n")
    _write(eca / "rules" / "style.md", "Prefer small diffs.\n")
    _write(eca / "skills" / "lint" / "SKILL.md", "---\nname: lint\n---\n")
    _write(eca / "commands" / "review.md", "Review the diff.\n")
    _write(eca / "agents" / "reviewer.md", "---\nname: reviewer\n---\n")
    _write(eca / "hooks" / "check.sh", "#!/bin/sh\n")
    _write(eca / "modules" / "mine.clj", "(ns mine)\n")

    plan = plan_import("eca", home, dest, DEFAULT_CATEGORIES)

    # HOME is the mount, so every file keeps its home-relative path.
    assert sorted((f.category, f.dest.relative_to(dest).as_posix()) for f in plan.files) == [
        ("hooks", ".config/eca/hooks/check.sh"),
        ("memory", ".config/eca/AGENTS.md"),
        ("memory", ".config/eca/rules/style.md"),
        ("settings", ".config/eca/modules/mine.clj"),
        ("skills", ".config/eca/agents/reviewer.md"),
        ("skills", ".config/eca/commands/review.md"),
        ("skills", ".config/eca/skills/lint/SKILL.md"),
    ]
    # config.json can hold API keys saved by /login, so it waits for the flag.
    assert any(
        s.source == eca / "config.json" and "--with-credentials" in s.reason for s in plan.skipped
    )


def test_eca_import_takes_only_the_logins_from_its_cache(tmp_path: Path) -> None:
    """Chats are keyed by host workspace paths, which a pod at /workspace never matches."""
    home, dest = tmp_path / "home", tmp_path / "dest"
    cache = home / ".cache" / "eca"
    _write(cache / "db.transit.json", "[]")
    _write(cache / "myproject-0a1b2c" / "chats" / "chat-1.transit.json", "[]")
    _write(cache / "eca-cli" / "eca", "binary")
    _write(cache / "plugins" / "some-plugin" / "plugin.json", "{}")

    plan = plan_import("eca", home, dest, ALL_CATEGORIES)

    assert [(f.category, f.dest.relative_to(dest).as_posix()) for f in plan.files] == [
        ("credentials", ".cache/eca/db.transit.json"),
    ]
    assert plan.unclassified == []


def test_eca_logins_alone_count_as_an_installation(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _write(home / ".cache" / "eca" / "db.transit.json", "[]")

    assert scan_host(home) == {"eca": [home / ".cache" / "eca" / "db.transit.json"]}


def test_eca_import_follows_the_host_xdg_base_directories(tmp_path: Path) -> None:
    """ECA reads $XDG_CONFIG_HOME/eca and keeps its logins in $XDG_CACHE_HOME/eca."""
    home, dest = tmp_path / "home", tmp_path / "dest"
    config_home, cache_home = tmp_path / "xdg-config", tmp_path / "xdg-cache"
    _write(config_home / "eca" / "AGENTS.md", "# Global rules\n")
    _write(cache_home / "eca" / "db.transit.json", "[]")
    home.mkdir()
    environ = {"XDG_CONFIG_HOME": str(config_home), "XDG_CACHE_HOME": str(cache_home)}

    overrides = env_root_overrides("eca", environ)
    plan = plan_import("eca", home, dest, ALL_CATEGORIES, root_overrides=overrides)

    assert overrides == {
        ".config/eca": (config_home / "eca").resolve(),
        ".cache/eca/db.transit.json": (cache_home / "eca" / "db.transit.json").resolve(),
    }
    assert sorted((f.category, f.dest.relative_to(dest).as_posix()) for f in plan.files) == [
        ("credentials", ".cache/eca/db.transit.json"),
        ("memory", ".config/eca/AGENTS.md"),
    ]
    assert scan_host(home) == {}
    assert sorted(scan_host(home, environ)["eca"]) == sorted(overrides.values())
    # The XDG spec has a relative base ignored.
    assert env_root_overrides("eca", {"XDG_CONFIG_HOME": "cfg", "XDG_CACHE_HOME": "c"}) == {}


@pytest.mark.skipif(os.name == "nt", reason="symlinks need extra privileges on Windows")
@pytest.mark.parametrize("from_env", [False, True])
def test_a_symlinked_eca_logins_file_is_not_followed(tmp_path: Path, from_env: bool) -> None:
    """The logins file is a root of its own, but still only a file: its link is not followed."""
    home, dest = tmp_path / "home", tmp_path / "dest"
    cache_home = tmp_path / "xdg-cache" if from_env else home / ".cache"
    _write(tmp_path / "outside" / "logins.json", "[]")
    (cache_home / "eca").mkdir(parents=True)
    link = cache_home / "eca" / "db.transit.json"
    link.symlink_to(tmp_path / "outside" / "logins.json")
    environ = {"XDG_CACHE_HOME": str(cache_home)} if from_env else {}

    overrides = env_root_overrides("eca", environ)
    plan = plan_import("eca", home, dest, ALL_CATEGORIES, root_overrides=overrides)

    assert plan.files == []
    assert [(s.source.name, s.reason) for s in plan.skipped] == [
        ("db.transit.json", "symlink, not followed"),
    ]


@pytest.mark.skipif(os.name == "nt", reason="symlinks need extra privileges on Windows")
def test_a_symlinked_eca_cache_directory_is_followed(tmp_path: Path) -> None:
    home, dest = tmp_path / "home", tmp_path / "dest"
    _write(tmp_path / "dotfiles" / "eca-cache" / "db.transit.json", "[]")
    (home / ".cache").mkdir(parents=True)
    (home / ".cache" / "eca").symlink_to(tmp_path / "dotfiles" / "eca-cache")

    plan = plan_import("eca", home, dest, ALL_CATEGORIES)

    assert [f.source for f in plan.files] == [
        (tmp_path / "dotfiles" / "eca-cache" / "db.transit.json").resolve(),
    ]


def test_cursor_ide_extensions_are_not_reported(tmp_path: Path) -> None:
    """~/.cursor is shared with the Cursor IDE; its extensions are not CLI state."""
    home, dest = tmp_path / "home", tmp_path / "dest"
    _write(home / ".cursor" / "cli-config.json", "{}")
    _write(home / ".cursor" / "mcp.json", "{}")
    _write(home / ".cursor" / "extensions" / "ms-python" / "package.json", "{}")

    plan = plan_import("cursor", home, dest, DEFAULT_CATEGORIES)

    assert sorted((f.category, f.dest.relative_to(dest).as_posix()) for f in plan.files) == [
        ("mcp", ".cursor/mcp.json"),
        ("settings", ".cursor/cli-config.json"),
    ]
    assert plan.unclassified == []


def test_junie_home_relocates_the_junie_directory(tmp_path: Path) -> None:
    home, dest = tmp_path / "home", tmp_path / "dest"
    custom = tmp_path / "custom-junie"
    _write(custom / "settings.json", "{}")
    _write(custom / "mcp" / "mcp.json", "{}")
    home.mkdir()

    overrides = env_root_overrides("junie", {"JUNIE_HOME": str(custom)})
    plan = plan_import("junie", home, dest, DEFAULT_CATEGORIES, root_overrides=overrides)

    assert overrides == {".junie": custom.resolve()}
    assert sorted((f.category, f.dest.relative_to(dest).as_posix()) for f in plan.files) == [
        ("mcp", ".junie/mcp/mcp.json"),
        ("settings", ".junie/settings.json"),
    ]


def test_scan_host_ignores_empty_directories(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)

    assert scan_host(home) == {}


def test_host_path_warnings_flags_absolute_host_paths(tmp_path: Path) -> None:
    config = tmp_path / "settings.json"
    _write(config, '{"hook": "/Users/harald/bin/lint.sh"}')

    warnings = host_path_warnings([config])

    assert len(warnings) == 1
    assert "/Users/harald/bin/lint.sh" in warnings[0][1]


@pytest.mark.parametrize(
    "value",
    [
        r'{"hook": "C:\\Users\\me\\bin\\hook.exe"}',
        '{"hook": "C:/Users/me/bin/hook.exe"}',
        "command = 'D:\\tools\\lint.cmd'",
    ],
)
def test_host_path_warnings_flags_windows_drive_paths(tmp_path: Path, value: str) -> None:
    config = tmp_path / "settings.json"
    _write(config, value)

    assert len(host_path_warnings([config])) == 1


def test_host_path_warnings_ignores_urls(tmp_path: Path) -> None:
    config = tmp_path / "settings.json"
    _write(config, '{"url": "https://example.com/a", "s3": "s3://bucket/key"}')

    assert host_path_warnings([config]) == []


def test_host_path_warnings_ignores_binaries_and_clean_config(tmp_path: Path) -> None:
    _write(tmp_path / "clean.json", '{"model": "opus"}')
    (tmp_path / "blob.bin").write_bytes(b"\x00\xff/Users/x")

    assert host_path_warnings([tmp_path / "clean.json", tmp_path / "blob.bin"]) == []


def test_docs_table_matches_the_import_map() -> None:
    """docs/import.md lists every agent; the CI script enforces the detail."""
    docs = (Path(__file__).resolve().parents[1] / "docs" / "import.md").read_text()
    for agent in SUPPORTED_AGENTS:
        assert f"`{agent}`" in docs, f"docs/import.md does not mention {agent}"
