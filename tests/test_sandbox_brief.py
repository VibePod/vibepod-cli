"""Tests for the sandbox description agents get at launch."""

from __future__ import annotations

import pytest

from vibepod.core.agents import get_agent_spec
from vibepod.core.sandbox_brief import (
    MAX_LISTED_HOSTS,
    Mount,
    brief_enabled,
    describe_sandbox,
    launch_brief_arguments,
    mounts_from_volumes,
)


def test_strict_allow_mode_names_the_allowed_hosts_and_the_way_out() -> None:
    text = describe_sandbox(
        config_mount="/claude",
        mounts=[Mount("/data", writable=False), Mount("/cache", writable=True)],
        strict=True,
        filter_mode="allow",
        allow=["api.anthropic.com", "*.github.com"],
    )

    assert "the project is mounted at /workspace (read-write)" in text
    assert "your own settings at /claude" in text
    assert "Also mounted: /data (read-only), /cache (read-write)." in text
    assert "all traffic goes through the VibePod proxy" in text
    assert "there is no other way out" in text
    assert "Only these hosts are allowed: api.anthropic.com, *.github.com." in text
    assert "stop and say so in your answer instead of working around it" in text


def test_open_mode_without_strict_says_http_goes_through_the_proxy() -> None:
    text = describe_sandbox(strict=False, filter_mode="open")

    assert "HTTP and HTTPS traffic goes through the VibePod proxy" in text
    assert "no other way out" not in text
    assert "No host filter is set." in text
    assert "Also mounted" not in text


def test_deny_mode_names_the_blocked_hosts() -> None:
    text = describe_sandbox(filter_mode="deny", deny=["evil.example"])

    assert "These hosts are blocked: evil.example." in text


def test_an_empty_allow_list_allows_no_host() -> None:
    assert "No host is allowed." in describe_sandbox(filter_mode="allow")


def test_without_the_proxy_traffic_is_not_recorded() -> None:
    text = describe_sandbox(proxy=False, strict=False, filter_mode="allow", allow=["x.example"])

    assert "traffic leaves the container directly; no proxy records it" in text
    assert "x.example" not in text


def test_long_host_lists_are_cut_short() -> None:
    hosts = [f"host{number}.example" for number in range(MAX_LISTED_HOSTS + 5)]

    text = describe_sandbox(filter_mode="allow", allow=hosts)

    assert f"host{MAX_LISTED_HOSTS - 1}.example and 5 more." in text
    assert f"host{MAX_LISTED_HOSTS}.example" not in text


def test_an_unknown_filter_is_left_out() -> None:
    text = describe_sandbox(filter_mode=None)

    assert "filter" not in text
    assert "hosts are" not in text


def test_volumes_become_mounts_without_vibepods_own() -> None:
    volumes = [
        ("/home/me/data", "/data", "ro"),
        ("/home/me/out", "/out", "rw,z"),
        ("/home/me/.config/vibepod/skills", "/vibepod/user-skills", "ro"),
    ]

    assert mounts_from_volumes(volumes) == [Mount("/data", False), Mount("/out", True)]


@pytest.mark.parametrize(
    ("config", "agent_cfg", "enabled"),
    [
        ({}, {}, True),
        ({"sandbox_brief": False}, {}, False),
        ({"sandbox_brief": "off"}, {}, False),
        ({"sandbox_brief": False}, {"sandbox_brief": True}, True),
        ({}, {"sandbox_brief": False}, False),
        ({}, {"sandbox_brief": "yes"}, True),
    ],
)
def test_the_setting_turns_it_off_globally_or_per_agent(
    config: dict,
    agent_cfg: dict,
    enabled: bool,
) -> None:
    assert brief_enabled(config, agent_cfg) is enabled


def test_launch_arguments_follow_the_agents_option_and_the_filter() -> None:
    config = {
        "proxy": {"enabled": True, "filter": {"mode": "allow", "allow": ["api.anthropic.com"]}},
    }
    claude = get_agent_spec("claude")

    args = launch_brief_arguments(
        claude,
        config,
        {},
        profile="default",
        strict=True,
        custom_volumes=[("/srv/data", "/data", "ro")],
    )

    assert args[0] == "--append-system-prompt"
    assert len(args) == 2
    assert "Only these hosts are allowed: api.anthropic.com." in args[1]
    assert "Also mounted: /data (read-only)." in args[1]
    assert f"your own settings at {claude.config_mount_path}" in args[1]
    # An agent without such an option, or the setting off, gets nothing.
    assert (
        launch_brief_arguments(get_agent_spec("gemini"), config, {}, profile="default", strict=True)
        == []
    )
    off = {**config, "sandbox_brief": False}
    assert launch_brief_arguments(claude, off, {}, profile="default", strict=True) == []
