"""Tests for launch.apply_proxy_env: the proxy variables an agent container gets."""

from __future__ import annotations

import pytest

from vibepod.core import launch
from vibepod.core.launch import apply_proxy_env
from vibepod.core.proxy_identity import identified_proxy_url

POLICY_ID = "3" * 32
PROXY_URL = identified_proxy_url(POLICY_ID)


@pytest.fixture
def warnings(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []
    monkeypatch.setattr(launch, "warning", seen.append)
    return seen


def test_sets_both_cased_forms(warnings: list[str]) -> None:
    env: dict[str, str] = {}

    apply_proxy_env(env, POLICY_ID)

    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        assert env[key] == PROXY_URL
    assert env["NO_PROXY"] == env["no_proxy"] == "localhost,127.0.0.1,::1"
    assert warnings == []


def test_explicit_no_proxy_applies_to_both_forms(warnings: list[str]) -> None:
    env = {"NO_PROXY": "localhost,127.0.0.1,::1,litellm"}

    apply_proxy_env(env, POLICY_ID)

    assert env["no_proxy"] == "localhost,127.0.0.1,::1,litellm"
    assert warnings == []


def test_explicit_uppercase_proxy_applies_to_both_forms_and_warns(warnings: list[str]) -> None:
    env = {"HTTP_PROXY": "http://elsewhere:3128"}

    apply_proxy_env(env, POLICY_ID)

    assert env["http_proxy"] == "http://elsewhere:3128"
    assert env["https_proxy"] == env["HTTPS_PROXY"] == PROXY_URL
    assert len(warnings) == 1


def test_explicit_lowercase_proxy_is_kept_and_warns(warnings: list[str]) -> None:
    env = {"http_proxy": "http://elsewhere:3128", "no_proxy": "*"}

    apply_proxy_env(env, POLICY_ID)

    assert env["http_proxy"] == "http://elsewhere:3128"
    assert env["no_proxy"] == "*"
    assert env["HTTP_PROXY"] == PROXY_URL
    assert len(warnings) == 1
