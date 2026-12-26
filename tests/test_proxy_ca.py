"""The proxy CA folder that agents mount holds the certificate and nothing else."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from vibepod.core import launch
from vibepod.core.launch import PROXY_CA_FILENAME, public_proxy_ca_dir, publish_proxy_ca

CERT = b"-----BEGIN CERTIFICATE-----\nMIIBcertificate\n-----END CERTIFICATE-----\n"
KEY = b"-----BEGIN PRIVATE KEY-----\nMIIEprivatekey\n-----END PRIVATE KEY-----\n"


@pytest.fixture(autouse=True)
def _config_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = tmp_path / "config"
    monkeypatch.setenv("VP_CONFIG_DIR", str(root))
    return root


def _proxy_ca_dir(tmp_path: Path, cert: bytes = CERT) -> Path:
    ca_dir = tmp_path / "proxy" / "mitmproxy"
    ca_dir.mkdir(parents=True)
    (ca_dir / "mitmproxy-ca.pem").write_bytes(KEY + CERT)
    (ca_dir / "mitmproxy-ca.p12").write_bytes(b"pkcs12 with key")
    (ca_dir / PROXY_CA_FILENAME).write_bytes(cert)
    return ca_dir


def test_publish_copies_only_the_certificate(tmp_path: Path, _config_root: Path) -> None:
    ca_dir = _proxy_ca_dir(tmp_path)

    public_dir, published = publish_proxy_ca(ca_dir)

    assert published
    assert public_dir.parent == _config_root.resolve() / "proxy" / "mitmproxy-public"
    assert public_dir == public_proxy_ca_dir(ca_dir)
    assert sorted(p.name for p in public_dir.iterdir()) == [PROXY_CA_FILENAME]
    assert (public_dir / PROXY_CA_FILENAME).read_bytes() == CERT
    if os.name == "posix":
        mode = stat.S_IMODE((public_dir / PROXY_CA_FILENAME).stat().st_mode)
        assert mode == 0o644


def test_publish_strips_a_key_from_the_certificate_file(tmp_path: Path) -> None:
    ca_dir = _proxy_ca_dir(tmp_path, cert=KEY + CERT)

    public_dir, _ = publish_proxy_ca(ca_dir)

    content = (public_dir / PROXY_CA_FILENAME).read_bytes()
    assert content == CERT
    assert b"PRIVATE KEY" not in content


def test_publish_does_not_write_next_to_a_custom_ca_dir(tmp_path: Path) -> None:
    """A ca_dir whose parent VibePod can't write still gets its certificate published."""
    ca_dir = _proxy_ca_dir(tmp_path / "readonly")
    if os.name == "posix":
        ca_dir.parent.chmod(0o555)
    try:
        public_dir, published = publish_proxy_ca(ca_dir)
    finally:
        ca_dir.parent.chmod(0o755)

    assert published
    assert not public_dir.is_relative_to(ca_dir.parent)


def test_publish_keeps_an_unchanged_copy(tmp_path: Path) -> None:
    ca_dir = _proxy_ca_dir(tmp_path)
    public_dir, _ = publish_proxy_ca(ca_dir)
    target = public_dir / PROXY_CA_FILENAME
    inode = target.stat().st_ino

    publish_proxy_ca(ca_dir)

    assert target.stat().st_ino == inode


def test_publish_replaces_a_renewed_certificate(tmp_path: Path) -> None:
    ca_dir = _proxy_ca_dir(tmp_path)
    public_dir, _ = publish_proxy_ca(ca_dir)
    renewed = CERT.replace(b"certificate", b"renewed")
    (ca_dir / PROXY_CA_FILENAME).write_bytes(renewed)

    publish_proxy_ca(ca_dir)

    assert (public_dir / PROXY_CA_FILENAME).read_bytes() == renewed
    assert sorted(p.name for p in public_dir.iterdir()) == [PROXY_CA_FILENAME]


def test_publish_waits_for_a_half_written_certificate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ca_dir = _proxy_ca_dir(tmp_path, cert=CERT[:30])
    sleeps: list[float] = []

    def _finish_writing(seconds: float) -> None:
        sleeps.append(seconds)
        (ca_dir / PROXY_CA_FILENAME).write_bytes(CERT)

    monkeypatch.setattr(launch.time, "sleep", _finish_writing)

    public_dir, published = publish_proxy_ca(ca_dir)

    assert published
    assert len(sleeps) == 1
    assert (public_dir / PROXY_CA_FILENAME).read_bytes() == CERT


@pytest.mark.parametrize("cert", [None, KEY])
def test_publish_reports_a_missing_certificate(tmp_path: Path, cert: bytes | None) -> None:
    if cert is None:
        ca_dir = tmp_path / "proxy" / "mitmproxy"
        ca_dir.mkdir(parents=True)
    else:
        ca_dir = _proxy_ca_dir(tmp_path, cert=cert)

    public_dir, published = publish_proxy_ca(ca_dir, timeout=0)

    assert not published
    assert public_dir.is_dir()
    assert list(public_dir.iterdir()) == []


def test_exposure_notice_shows_once_for_a_ca_from_before(tmp_path: Path, capsys) -> None:
    ca_dir = _proxy_ca_dir(tmp_path)

    launch.warn_if_proxy_ca_exposed(ca_dir)
    launch.warn_if_proxy_ca_exposed(ca_dir)

    # Rich wraps a long CA path (Windows temp dirs), so lines are joined first.
    out = " ".join(capsys.readouterr().out.split())
    assert out.count("vp proxy rotate-ca") == 1
    assert "earlier VibePod" in out


def test_exposure_notice_skips_a_ca_created_since(tmp_path: Path) -> None:
    ca_dir = tmp_path / "proxy" / "mitmproxy"

    assert not launch.take_proxy_ca_exposure_notice(ca_dir)
    # The proxy creates its CA after the check, under cert-only mounts.
    (ca_dir / "mitmproxy-ca.pem").write_bytes(KEY + CERT)

    assert not launch.take_proxy_ca_exposure_notice(ca_dir)


def test_remove_proxy_ca_keeps_unrelated_files(tmp_path: Path) -> None:
    ca_dir = _proxy_ca_dir(tmp_path)
    (ca_dir / "config.yaml").write_text("ssl_insecure: false\n")
    public_dir, _ = publish_proxy_ca(ca_dir)

    removed = launch.remove_proxy_ca(ca_dir)

    assert {path.name for path in removed} == {
        "mitmproxy-ca.pem",
        "mitmproxy-ca.p12",
        PROXY_CA_FILENAME,
    }
    assert not (public_dir / PROXY_CA_FILENAME).exists()
    assert (ca_dir / "config.yaml").exists()
    # The CA the proxy creates next is new, so it gets no notice.
    (ca_dir / "mitmproxy-ca.pem").write_bytes(KEY + CERT)
    assert not launch.take_proxy_ca_exposure_notice(ca_dir)


def test_exposure_notice_repeats_when_the_marker_cannot_be_written(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ca_dir = _proxy_ca_dir(tmp_path)

    def _read_only(self, *args, **kwargs):
        raise PermissionError("read-only")

    monkeypatch.setattr(Path, "touch", _read_only)

    assert launch.take_proxy_ca_exposure_notice(ca_dir)
    assert launch.take_proxy_ca_exposure_notice(ca_dir)


def test_each_ca_dir_publishes_to_a_folder_of_its_own(tmp_path: Path) -> None:
    """A project with its own proxy.ca_dir must not replace another CA's certificate."""
    ca_a = _proxy_ca_dir(tmp_path / "a")
    other = CERT.replace(b"certificate", b"other")
    ca_b = _proxy_ca_dir(tmp_path / "b", cert=other)

    public_a, _ = publish_proxy_ca(ca_a)
    public_b, _ = publish_proxy_ca(ca_b)

    assert public_a != public_b
    assert (public_a / PROXY_CA_FILENAME).read_bytes() == CERT
    assert (public_b / PROXY_CA_FILENAME).read_bytes() == other


@pytest.mark.parametrize("below", ["", "custom", "0123456789abcdef/nested"])
def test_publish_refuses_a_ca_dir_inside_the_public_folder(
    _config_root: Path,
    below: str,
) -> None:
    """Agents mount folders there, so a CA dir there could hand them the key."""
    ca_dir = launch.public_proxy_ca_root() / below
    ca_dir.mkdir(parents=True, exist_ok=True)
    (ca_dir / "mitmproxy-ca.pem").write_bytes(KEY + CERT)
    (ca_dir / PROXY_CA_FILENAME).write_bytes(CERT)

    with pytest.raises(ValueError, match="inside"):
        publish_proxy_ca(ca_dir)

    assert not public_proxy_ca_dir(ca_dir).exists()
