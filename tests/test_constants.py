"""Constants and default-image mapping tests."""

from __future__ import annotations

from vibepod.constants import get_default_images


def test_default_images_match_documented_registry_defaults(monkeypatch) -> None:
    for key in (
        "VP_IMAGE_NAMESPACE",
        "VP_IMAGE_CLAUDE",
        "VP_IMAGE_GEMINI",
        "VP_IMAGE_OPENCODE",
        "VP_IMAGE_VIBE",
        "VP_IMAGE_DEVSTRAL",
        "VP_IMAGE_AUGGIE",
        "VP_IMAGE_COPILOT",
        "VP_IMAGE_CODEX",
        "VP_IMAGE_PI",
        "VP_IMAGE_AGY",
        "VP_IMAGE_TAU",
        "VP_IMAGE_JCODE",
        "VP_IMAGE_FREEBUFF",
        "VP_IMAGE_QWEN",
        "VP_IMAGE_DSH",
        "VP_IMAGE_HERMES",
        "VP_IMAGE_CLINE",
        "VP_IMAGE_JUNIE",
        "VP_IMAGE_CURSOR",
        "VP_IMAGE_WARP",
        "VP_IMAGE_BLABLADOR",
        "VP_DATASETTE_IMAGE",
        "VP_PROXY_IMAGE",
    ):
        monkeypatch.delenv(key, raising=False)

    images = get_default_images()

    assert images["claude"] == "vibepod/claude:latest"
    assert images["gemini"] == "vibepod/gemini:latest"
    assert images["opencode"] == "vibepod/opencode:latest"
    assert images["vibe"] == "vibepod/devstral:latest"
    assert images["auggie"] == "vibepod/auggie:latest"
    assert images["copilot"] == "vibepod/copilot:latest"
    assert images["codex"] == "vibepod/codex:latest"
    assert images["pi"] == "vibepod/pi:latest"
    assert images["agy"] == "vibepod/agy:latest"
    assert images["tau"] == "vibepod/tau:latest"
    assert images["jcode"] == "vibepod/jcode:latest"
    assert images["freebuff"] == "vibepod/freebuff:latest"
    assert images["qwen"] == "vibepod/qwen:latest"
    assert images["dsh"] == "vibepod/dsh:latest"
    assert images["hermes"] == "vibepod/hermes:latest"
    assert images["cline"] == "vibepod/cline:latest"
    assert images["junie"] == "vibepod/junie:latest"
    assert images["cursor"] == "vibepod/cursor:latest"
    assert images["warp"] == "vibepod/warp:latest"
    assert images["blablador"] == "vibepod/blablador:latest"
    assert images["datasette"] == "vibepod/datasette:latest"
    assert images["proxy"] == "vibepod/proxy:latest"


def test_pi_image_override(monkeypatch) -> None:
    monkeypatch.setenv("VP_IMAGE_PI", "example/pi:dev")

    images = get_default_images()

    assert images["pi"] == "example/pi:dev"


def test_agy_image_override(monkeypatch) -> None:
    monkeypatch.setenv("VP_IMAGE_AGY", "example/agy:dev")

    images = get_default_images()

    assert images["agy"] == "example/agy:dev"


def test_tau_image_override(monkeypatch) -> None:
    monkeypatch.setenv("VP_IMAGE_TAU", "example/tau:dev")

    images = get_default_images()

    assert images["tau"] == "example/tau:dev"


def test_jcode_image_override(monkeypatch) -> None:
    monkeypatch.setenv("VP_IMAGE_JCODE", "example/jcode:dev")

    images = get_default_images()

    assert images["jcode"] == "example/jcode:dev"


def test_freebuff_image_override(monkeypatch) -> None:
    monkeypatch.setenv("VP_IMAGE_FREEBUFF", "example/freebuff:dev")

    images = get_default_images()

    assert images["freebuff"] == "example/freebuff:dev"


def test_qwen_image_override(monkeypatch) -> None:
    monkeypatch.setenv("VP_IMAGE_QWEN", "example/qwen:dev")

    images = get_default_images()

    assert images["qwen"] == "example/qwen:dev"


def test_dsh_image_override(monkeypatch) -> None:
    monkeypatch.setenv("VP_IMAGE_DSH", "example/dsh:dev")

    images = get_default_images()

    assert images["dsh"] == "example/dsh:dev"


def test_hermes_image_override(monkeypatch) -> None:
    monkeypatch.setenv("VP_IMAGE_HERMES", "example/hermes:dev")

    images = get_default_images()

    assert images["hermes"] == "example/hermes:dev"


def test_vibe_image_override_accepts_legacy_name(monkeypatch) -> None:
    monkeypatch.delenv("VP_IMAGE_VIBE", raising=False)
    monkeypatch.setenv("VP_IMAGE_DEVSTRAL", "example/legacy:dev")
    assert get_default_images()["vibe"] == "example/legacy:dev"
    monkeypatch.setenv("VP_IMAGE_VIBE", "example/vibe:dev")
    assert get_default_images()["vibe"] == "example/vibe:dev"


def test_cline_image_override(monkeypatch) -> None:
    monkeypatch.setenv("VP_IMAGE_CLINE", "example/cline:dev")

    images = get_default_images()

    assert images["cline"] == "example/cline:dev"


def test_junie_image_override(monkeypatch) -> None:
    monkeypatch.setenv("VP_IMAGE_JUNIE", "example/junie:dev")

    images = get_default_images()

    assert images["junie"] == "example/junie:dev"


def test_default_images_ignore_unrelated_host_overrides(monkeypatch) -> None:
    """Every agent override is cleared before the registry-defaults check."""
    from vibepod.constants import IMAGE_OVERRIDE_ENV_KEYS

    for key in IMAGE_OVERRIDE_ENV_KEYS:
        monkeypatch.setenv(key, "example/host-override:dev")
    monkeypatch.setenv("VP_IMAGE_NAMESPACE", "example")

    test_default_images_match_documented_registry_defaults(monkeypatch)


def test_cursor_image_override(monkeypatch) -> None:
    monkeypatch.setenv("VP_IMAGE_CURSOR", "example/cursor:dev")

    images = get_default_images()

    assert images["cursor"] == "example/cursor:dev"


def test_warp_image_override(monkeypatch) -> None:
    monkeypatch.setenv("VP_IMAGE_WARP", "example/warp:dev")

    images = get_default_images()

    assert images["warp"] == "example/warp:dev"


def test_blablador_image_override(monkeypatch) -> None:
    monkeypatch.setenv("VP_IMAGE_BLABLADOR", "example/blablador:dev")

    images = get_default_images()

    assert images["blablador"] == "example/blablador:dev"
