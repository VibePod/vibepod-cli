"""Strict network mode: agents on an internal network, the proxy as the only way out."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import typer
from docker.errors import APIError, NotFound
from typer.testing import CliRunner

from vibepod.cli import app
from vibepod.commands import list_cmd
from vibepod.commands import proxy as proxy_cmd
from vibepod.commands import run as run_cmd
from vibepod.commands import task as task_cmd
from vibepod.core import config as config_mod
from vibepod.core import launch
from vibepod.core.docker import DockerClientError, DockerManager
from vibepod.core.tasks import TaskStore

NETWORK = "vibepod-network"
INTERNAL = "vibepod-network-internal"


# ---------------------------------------------------------------------------
# Launch helpers
# ---------------------------------------------------------------------------


def test_strict_is_on_by_default() -> None:
    assert launch.strict_network_requested({"proxy": {"enabled": True}}) is True
    assert launch.strict_network_requested({}) is True


def test_strict_follows_the_config_key() -> None:
    assert launch.strict_network_requested({"proxy": {"strict": True}}) is True
    assert launch.strict_network_requested({"proxy": {"strict": False}}) is False


@pytest.mark.parametrize(("flag", "configured"), [(True, False), (False, True)])
def test_strict_flag_wins_over_config(flag: bool, configured: bool) -> None:
    assert launch.strict_network_requested({"proxy": {"strict": configured}}, flag) is flag


@pytest.mark.parametrize("value", ["true", "false", 1, None, []])
def test_strict_rejects_non_boolean_config(value: Any) -> None:
    with pytest.raises(ValueError, match="proxy.strict"):
        launch.strict_network_requested({"proxy": {"strict": value}})


def test_strict_network_name_derives_from_the_agent_network() -> None:
    assert launch.strict_network_name(NETWORK) == INTERNAL
    assert launch.strict_network_name("team") == "team-internal"


def test_strict_launch_needs_the_proxy() -> None:
    with pytest.raises(ValueError, match="proxy"):
        launch.check_strict_launch(proxy_enabled=False, ports=None)


def test_strict_launch_refuses_published_ports() -> None:
    with pytest.raises(ValueError, match="8000"):
        launch.check_strict_launch(proxy_enabled=True, ports={"8000/tcp": ["8000"]})


def test_strict_launch_without_ports_is_accepted() -> None:
    launch.check_strict_launch(proxy_enabled=True, ports=None)
    launch.check_strict_launch(proxy_enabled=True, ports={})


@pytest.mark.parametrize(
    ("version", "leaks"),
    [
        ("20.10.24", True),
        ("23.0.10", True),
        ("23.0.11", False),
        ("24.0.9", True),
        ("25.0.4", True),
        ("25.0.5", False),
        ("26.0.0", False),
        ("27.3.1", False),
        ("24.0.7-0ubuntu4", True),
        ("28.0.0-rc.1", False),
    ],
)
def test_engine_dns_leak_by_version(version: str, leaks: bool) -> None:
    assert launch.engine_forwards_internal_dns(version) is leaks


@pytest.mark.parametrize("version", ["", "dev", "unknown", None])
def test_engine_dns_leak_is_unknown_for_unparseable_versions(version: Any) -> None:
    assert launch.engine_forwards_internal_dns(version) is None


@pytest.mark.parametrize(
    ("version", "isolates"),
    [
        ("27.5.1", False),
        ("28.0.0", True),
        ("28.3.2", True),
        ("29.0.0-rc.1", True),
        ("dev", False),
        (None, False),
    ],
)
def test_engine_gateway_isolation_by_version(version: Any, isolates: bool) -> None:
    assert launch.engine_isolates_internal_gateway(version) is isolates


def test_vp_proxy_strict_env_maps_to_config(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("VP_PROXY_STRICT", "true")
    assert config_mod.get_config()["proxy"]["strict"] is True
    monkeypatch.setenv("VP_PROXY_STRICT", "false")
    assert config_mod.get_config()["proxy"]["strict"] is False


@pytest.mark.parametrize("value", ["TRUE", " true "])
def test_vp_proxy_strict_env_ignores_case_and_padding(monkeypatch, tmp_path: Path, value) -> None:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("VP_PROXY_STRICT", value)
    assert launch.strict_network_requested(config_mod.get_config()) is True


@pytest.mark.parametrize("value", ["1", "yes", "on", "0", ""])
def test_vp_proxy_strict_env_rejects_anything_but_true_or_false(
    monkeypatch,
    tmp_path: Path,
    value: str,
) -> None:
    """`VP_PROXY_STRICT=1` must not quietly start the container without strict mode."""
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("VP_PROXY_STRICT", value)
    with pytest.raises(ValueError, match="proxy.strict"):
        launch.strict_network_requested(config_mod.get_config())


def test_strict_defaults_to_true_in_config(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("VP_PROXY_STRICT", raising=False)
    assert config_mod.get_config()["proxy"]["strict"] is True


# ---------------------------------------------------------------------------
# DockerManager: internal network + idempotent attach
# ---------------------------------------------------------------------------


ISOLATED_OPTIONS = {
    "com.docker.network.bridge.gateway_mode_ipv4": "isolated",
    "com.docker.network.bridge.gateway_mode_ipv6": "isolated",
}


class _Network:
    def __init__(
        self,
        name: str,
        *,
        internal: bool,
        options: dict[str, str] | None = None,
        fail_connect: Exception | None = None,
        ipv6: bool = False,
    ) -> None:
        self.name = name
        self.attrs = {"Internal": internal, "Options": dict(options or {}), "EnableIPv6": ipv6}
        self.connect_calls: list[tuple[Any, dict[str, Any]]] = []
        self._fail_connect = fail_connect

    def connect(self, container: Any, **kwargs: Any) -> None:
        self.connect_calls.append((container, kwargs))
        if self._fail_connect is not None:
            # A concurrent launch attached the proxy between our check and call.
            container.attached.add(self.name)
            raise self._fail_connect
        container.attached.add(self.name)


IPV6_GATEWAY_MODE = "com.docker.network.bridge.gateway_mode_ipv6"


class _Networks:
    def __init__(
        self,
        *networks: _Network,
        rejects_options: bool = False,
        rejects_ipv6_option: bool = False,
        lost_race_to: _Network | None = None,
        get_error: Exception | None = None,
    ) -> None:
        self.by_name = {network.name: network for network in networks}
        self.created: list[tuple[str, dict[str, Any]]] = []
        self.rejects_options = rejects_options
        self.rejects_ipv6_option = rejects_ipv6_option
        self.lost_race_to = lost_race_to
        self.get_error = get_error

    def get(self, name: str) -> _Network:
        if self.get_error is not None:
            raise self.get_error
        try:
            return self.by_name[name]
        except KeyError:
            raise NotFound(f"network {name} not found") from None

    def create(self, name: str, **kwargs: Any) -> _Network:
        if self.lost_race_to is not None:
            # Another launch created the network between our lookup and create.
            self.by_name[name] = self.lost_race_to
            raise APIError(f"network with name {name} already exists")
        if self.rejects_options and kwargs.get("options"):
            raise APIError("invalid gateway mode")
        if self.rejects_ipv6_option and IPV6_GATEWAY_MODE in (kwargs.get("options") or {}):
            raise APIError("gateway mode needs IPv6")
        self.created.append((name, kwargs))
        network = _Network(
            name,
            internal=bool(kwargs.get("internal")),
            options=kwargs.get("options"),
        )
        self.by_name[name] = network
        return network


class _AttachedContainer:
    def __init__(self, *attached: str) -> None:
        self.attached = set(attached)
        self.reloads = 0

    @property
    def attrs(self) -> dict[str, Any]:
        return {"NetworkSettings": {"Networks": {name: {} for name in self.attached}}}

    def reload(self) -> None:
        self.reloads += 1


def _manager(
    *networks: _Network,
    version: dict[str, Any] | None = None,
    **network_behavior: Any,
) -> DockerManager:
    manager = object.__new__(DockerManager)
    client = type("_Client", (), {})()
    client.networks = _Networks(*networks, **network_behavior)
    client.version = lambda: version if version is not None else {"Version": "27.3.1"}
    manager.client = client  # type: ignore[assignment]
    return manager


def test_ensure_internal_network_creates_it_without_a_route_out() -> None:
    manager = _manager()

    isolated = manager.ensure_internal_network(INTERNAL)

    ((name, kwargs),) = manager.client.networks.created
    assert name == INTERNAL
    assert kwargs["internal"] is True
    assert kwargs["labels"] == {"vibepod.managed": "true"}
    assert "options" not in kwargs
    assert isolated is False


def test_ensure_internal_network_can_cut_the_bridge_off_from_the_host() -> None:
    """Gateway mode `isolated` leaves the bridge without an address on the host."""
    manager = _manager()

    isolated = manager.ensure_internal_network(INTERNAL, isolate_gateway=True)

    ((_, kwargs),) = manager.client.networks.created
    assert kwargs["internal"] is True
    assert kwargs["options"] == ISOLATED_OPTIONS
    assert isolated is True


def test_ensure_internal_network_falls_back_when_the_engine_rejects_isolation() -> None:
    manager = _manager(rejects_options=True)

    isolated = manager.ensure_internal_network(INTERNAL, isolate_gateway=True)

    ((_, kwargs),) = manager.client.networks.created
    assert kwargs["internal"] is True
    assert "options" not in kwargs
    assert isolated is False


def test_ensure_internal_network_isolates_ipv4_when_the_ipv6_option_is_refused() -> None:
    manager = _manager(rejects_ipv6_option=True)

    isolated = manager.ensure_internal_network(INTERNAL, isolate_gateway=True)

    ((_, kwargs),) = manager.client.networks.created
    assert kwargs["internal"] is True
    assert kwargs["options"] == {"com.docker.network.bridge.gateway_mode_ipv4": "isolated"}
    assert isolated is True


def test_ensure_internal_network_accepts_a_network_created_by_a_concurrent_launch() -> None:
    winner = _Network(INTERNAL, internal=True, options=ISOLATED_OPTIONS)
    manager = _manager(lost_race_to=winner)

    assert manager.ensure_internal_network(INTERNAL, isolate_gateway=True) is True
    assert manager.client.networks.created == []


def test_ensure_internal_network_rejects_a_routed_network_from_a_concurrent_create() -> None:
    manager = _manager(lost_race_to=_Network(INTERNAL, internal=False))

    with pytest.raises(DockerClientError, match="not internal"):
        manager.ensure_internal_network(INTERNAL)


def test_ensure_internal_network_reports_engine_errors_cleanly() -> None:
    manager = _manager(get_error=APIError("daemon unavailable"))

    with pytest.raises(DockerClientError, match="daemon unavailable"):
        manager.ensure_internal_network(INTERNAL)


def test_ensure_internal_network_reports_the_state_of_an_existing_network() -> None:
    isolated = _manager(_Network(INTERNAL, internal=True, options=ISOLATED_OPTIONS))
    plain = _manager(_Network(INTERNAL, internal=True))

    assert isolated.ensure_internal_network(INTERNAL, isolate_gateway=True) is True
    assert plain.ensure_internal_network(INTERNAL, isolate_gateway=True) is False
    assert plain.client.networks.created == []


def test_ensure_internal_network_keeps_an_existing_internal_one() -> None:
    manager = _manager(_Network(INTERNAL, internal=True))

    manager.ensure_internal_network(INTERNAL)

    assert manager.client.networks.created == []


def test_ensure_internal_network_rejects_an_existing_routed_network() -> None:
    manager = _manager(_Network(INTERNAL, internal=False))

    with pytest.raises(DockerClientError, match="not internal"):
        manager.ensure_internal_network(INTERNAL)


def test_a_dual_stack_network_needs_both_gateways_isolated() -> None:
    """Docker keeps the IPv6 bridge address on the host unless that mode is isolated too."""
    ipv4_only = {"com.docker.network.bridge.gateway_mode_ipv4": "isolated"}
    half = _manager(_Network(INTERNAL, internal=True, options=ipv4_only, ipv6=True))
    both = _manager(_Network(INTERNAL, internal=True, options=ISOLATED_OPTIONS, ipv6=True))

    assert half.ensure_internal_network(INTERNAL, isolate_gateway=True) is False
    assert both.ensure_internal_network(INTERNAL, isolate_gateway=True) is True


def test_an_ipv4_only_network_needs_only_the_ipv4_gateway_isolated() -> None:
    ipv4_only = {"com.docker.network.bridge.gateway_mode_ipv4": "isolated"}
    manager = _manager(_Network(INTERNAL, internal=True, options=ipv4_only))

    assert manager.ensure_internal_network(INTERNAL, isolate_gateway=True) is True


def test_network_gateway_isolated_reports_the_three_states() -> None:
    manager = _manager(
        _Network("cut", internal=True, options=ISOLATED_OPTIONS),
        _Network("plain", internal=True),
    )

    assert manager.network_gateway_isolated("cut") is True
    assert manager.network_gateway_isolated("plain") is False
    assert manager.network_gateway_isolated("missing") is None


def test_network_is_internal_reports_the_three_states() -> None:
    manager = _manager(_Network("closed", internal=True), _Network("open", internal=False))

    assert manager.network_is_internal("closed") is True
    assert manager.network_is_internal("open") is False
    assert manager.network_is_internal("missing") is None


def test_ensure_connected_attaches_with_aliases() -> None:
    network = _Network(INTERNAL, internal=True)
    manager = _manager(network)
    proxy = _AttachedContainer(NETWORK)

    attached = manager.ensure_connected(proxy, INTERNAL, aliases=["vibepod-proxy"])

    assert attached is True
    assert network.connect_calls == [(proxy, {"aliases": ["vibepod-proxy"]})]
    assert proxy.reloads >= 1  # membership is read from a fresh inspect


def test_ensure_connected_is_a_no_op_when_already_attached() -> None:
    network = _Network(INTERNAL, internal=True)
    manager = _manager(network)
    proxy = _AttachedContainer(NETWORK, INTERNAL)

    assert manager.ensure_connected(proxy, INTERNAL) is False
    assert network.connect_calls == []


def test_ensure_connected_tolerates_a_concurrent_attach() -> None:
    network = _Network(INTERNAL, internal=True, fail_connect=APIError("endpoint already exists"))
    manager = _manager(network)
    proxy = _AttachedContainer(NETWORK)

    assert manager.ensure_connected(proxy, INTERNAL) is False


def test_ensure_connected_reports_a_real_failure() -> None:
    class _Refusing(_Network):
        def connect(self, container: Any, **kwargs: Any) -> None:
            raise APIError("boom")

    manager = _manager(_Refusing(INTERNAL, internal=True))

    with pytest.raises(DockerClientError, match=INTERNAL):
        manager.ensure_connected(_AttachedContainer(NETWORK), INTERNAL)


def test_engine_version_reads_the_daemon_version() -> None:
    assert _manager(version={"Version": "25.0.3"}).engine_version() == "25.0.3"
    assert _manager(version={}).engine_version() is None


# ---------------------------------------------------------------------------
# A manager stand-in for the launch paths
# ---------------------------------------------------------------------------


class _StrictManager:
    """Records what a launch asks of the engine; networks map name -> internal."""

    def __init__(
        self,
        *,
        networks: dict[str, bool] | None = None,
        version: str | None = "28.3.2",
        podman: bool = False,
    ) -> None:
        self.networks: dict[str, bool] = dict(networks or {})
        self.version = version
        self.podman = podman
        # Names of networks whose bridge has no address on the host.
        self.isolated: set[str] = set()
        self.isolation_requests: list[bool] = []
        self.proxy = object()
        self.proxy_kwargs: dict[str, Any] | None = None
        self.proxy_attached: list[tuple[Any, str, list[str] | None]] = []
        self.agent_connected: list[str] = []
        self.run_kwargs: dict[str, Any] | None = None

    def ensure_network(self, name: str) -> None:
        self.networks.setdefault(name, False)

    def ensure_internal_network(self, name: str, isolate_gateway: bool = False) -> bool:
        self.isolation_requests.append(isolate_gateway)
        if name not in self.networks:
            self.networks[name] = True
            if isolate_gateway:
                self.isolated.add(name)
        if self.networks[name] is not True:
            raise DockerClientError(f"Network {name} exists but is not internal")
        return name in self.isolated

    def network_is_internal(self, name: str) -> bool | None:
        return self.networks.get(name)

    def network_gateway_isolated(self, name: str) -> bool | None:
        return None if name not in self.networks else name in self.isolated

    def ensure_connected(
        self,
        container: Any,
        network_name: str,
        aliases: list[str] | None = None,
    ) -> bool:
        self.proxy_attached.append((container, network_name, aliases))
        return True

    def connect_network(self, container: Any, network_name: str) -> None:
        self.agent_connected.append(network_name)

    def networks_with_running_containers(self) -> list[str]:
        return []

    def engine_version(self) -> str | None:
        return self.version

    def is_podman(self) -> bool:
        return self.podman

    def is_rootless_podman(self) -> bool:
        return False

    def pull_image(self, image: str, auto_clean: bool = False) -> None:
        pass

    def pull_if_newer(self, image: str, auto_clean: bool = False) -> bool:
        return False

    def clean_untagged_images(self) -> int:
        return 0

    def find_proxy(self) -> Any:
        return None

    def ensure_proxy(self, **kwargs: Any) -> Any:
        self.proxy_kwargs = kwargs
        return self.proxy

    def resolve_launch_command(self, image: str, command: list[str] | None) -> list[str]:
        return command or []

    def attach_interactive(self, container: Any, logger: Any = None) -> bytes:
        return b""

    def run_agent(self, **kwargs: Any) -> Any:
        self.run_kwargs = kwargs
        return type(
            "_Container",
            (),
            {
                "id": "cid123456789012",
                "name": kwargs.get("name") or "vibepod-claude-abcdef",
                "status": "running",
                "attrs": {
                    "NetworkSettings": {
                        "Networks": {
                            NETWORK: {"IPAddress": "172.18.0.3"},
                            INTERNAL: {"IPAddress": "172.30.0.3"},
                        },
                    },
                },
                "reload": lambda self: None,
                "labels": {},
                "logs": lambda self, **kw: b"",
            },
        )()


def _config(tmp_path: Path, *, strict: Any = True, proxy_enabled: bool = True) -> dict[str, Any]:
    proxy: dict[str, Any] = {
        "enabled": proxy_enabled,
        "image": "vibepod/proxy:0.1",
        "db_path": str(tmp_path / "proxy" / "proxy.db"),
    }
    if strict is not None:
        proxy["strict"] = strict
    return {
        "default_agent": "claude",
        "auto_pull": False,
        "auto_remove": True,
        "network": NETWORK,
        "agents": {
            "claude": {"env": {}, "init": []},
            "codex": {"env": {}, "init": []},
        },
        "proxy": proxy,
        "logging": {"enabled": False},
    }


# ---------------------------------------------------------------------------
# provision_proxy
# ---------------------------------------------------------------------------


def _provision(manager: Any, *, strict: bool) -> Any:
    return launch.provision_proxy(
        manager,
        image="vibepod/proxy:0.1",
        db_path=Path("/tmp/proxy.db"),
        ca_dir=Path("/tmp/ca"),
        network=NETWORK,
        auto_clean=False,
        strict=strict,
    )


def test_strict_proxy_joins_both_networks() -> None:
    manager = _StrictManager()

    _provision(manager, strict=True)

    assert manager.proxy_kwargs is not None
    assert manager.proxy_kwargs["network"] == NETWORK  # the proxy keeps its way out
    assert manager.networks[INTERNAL] is True
    assert manager.proxy_attached == [(manager.proxy, INTERNAL, ["vibepod-proxy"])]


def test_strict_proxy_creates_the_network_isolated_on_engines_that_can() -> None:
    """`vp proxy start` can be the first to create the network."""
    manager = _StrictManager(version="28.3.2")

    _provision(manager, strict=True)

    assert manager.isolation_requests == [True]
    assert INTERNAL in manager.isolated


def test_open_launch_reattaches_the_proxy_to_an_existing_internal_network() -> None:
    """A proxy recreated by an open launch must keep serving running strict agents."""
    manager = _StrictManager(networks={INTERNAL: True})

    _provision(manager, strict=False)

    assert manager.proxy_attached == [(manager.proxy, INTERNAL, ["vibepod-proxy"])]


def test_open_launch_never_creates_the_internal_network() -> None:
    manager = _StrictManager()

    _provision(manager, strict=False)

    assert INTERNAL not in manager.networks
    assert manager.proxy_attached == []


def test_open_launch_only_warns_when_the_reattach_fails(monkeypatch) -> None:
    manager = _StrictManager(networks={INTERNAL: True})

    def refuse(*args: Any, **kwargs: Any) -> bool:
        raise DockerClientError("cannot attach")

    manager.ensure_connected = refuse  # type: ignore[method-assign]
    warnings: list[str] = []
    monkeypatch.setattr(launch, "warning", warnings.append)

    _provision(manager, strict=False)

    assert any("cannot attach" in message for message in warnings)


class _ReplacingManager(_StrictManager):
    """A newer `:latest` proxy image is available, so the running proxy is replaced."""

    def __init__(self, old_proxy_networks: list[str], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.old_proxy = type(
            "_Proxy",
            (),
            {"attrs": {"NetworkSettings": {"Networks": dict.fromkeys(old_proxy_networks, {})}}},
        )()
        self.removed: list[Any] = []

    def pull_if_newer(self, image: str, auto_clean: bool = False) -> bool:
        return True

    def require_proxy_image(self, image: str, policy_schema: str) -> None:
        pass

    def find_proxy(self) -> Any:
        return self.old_proxy

    def remove_proxy(self, existing: Any, timeout: float = 15.0) -> None:
        self.removed.append(existing)


def _provision_latest(manager: Any, *, network: str, strict: bool) -> Any:
    return launch.provision_proxy(
        manager,
        image="vibepod/proxy:latest",
        db_path=Path("/tmp/proxy.db"),
        ca_dir=Path("/tmp/ca"),
        network=network,
        auto_clean=False,
        strict=strict,
    )


@pytest.mark.parametrize("strict", [True, False])
def test_a_replaced_proxy_rejoins_the_internal_networks_of_other_projects(strict: bool) -> None:
    """A strict agent on team-a keeps its way out when a team-b launch replaces the proxy."""
    manager = _ReplacingManager(
        ["team-a", "team-a-internal", "team-b"],
        networks={"team-a-internal": True},
    )

    _provision_latest(manager, network="team-b", strict=strict)

    assert manager.removed == [manager.old_proxy]
    attached = [name for _, name, _ in manager.proxy_attached]
    assert "team-a-internal" in attached
    assert attached.count("team-b-internal") == (1 if strict else 0)
    assert "team-b" not in attached  # only internal networks are restored


@pytest.mark.parametrize("image", ["vibepod/proxy:latest", "vibepod/proxy:0.1"])
def test_a_restarted_proxy_rejoins_the_internal_networks_of_other_projects(image: str) -> None:
    """`ensure_proxy` replaces a stopped proxy even when no newer image was pulled."""
    manager = _ReplacingManager(["team-a-internal"], networks={"team-a-internal": True})
    manager.pull_if_newer = lambda image, auto_clean=False: False  # type: ignore[method-assign]
    ensure_proxy = manager.ensure_proxy

    def replace_stopped(**kwargs: Any) -> Any:
        manager.old_proxy = None  # the old container, and its memberships, are gone
        return ensure_proxy(**kwargs)

    manager.ensure_proxy = replace_stopped  # type: ignore[method-assign]

    launch.provision_proxy(
        manager,
        image=image,
        db_path=Path("/tmp/proxy.db"),
        ca_dir=Path("/tmp/ca"),
        network="team-b",
        auto_clean=False,
        strict=True,
    )

    assert manager.removed == []  # left to ensure_proxy
    attached = [name for _, name, _ in manager.proxy_attached]
    assert attached == ["team-a-internal", "team-b-internal"]


def test_a_replaced_proxy_does_not_recreate_a_removed_internal_network() -> None:
    manager = _ReplacingManager(["team-a-internal"])

    _provision_latest(manager, network="team-b", strict=False)

    assert manager.proxy_attached == []
    assert "team-a-internal" not in manager.networks


def test_a_replaced_proxy_rejoins_its_own_internal_network_once() -> None:
    manager = _ReplacingManager([NETWORK, INTERNAL], networks={INTERNAL: True})

    _provision_latest(manager, network=NETWORK, strict=True)

    assert manager.proxy_attached == [(manager.proxy, INTERNAL, ["vibepod-proxy"])]


def _strict_agent(network: str) -> Any:
    labels = {"vibepod.strict-network": "true", "vibepod.strict-network.name": network}
    return type("_Agent", (), {"labels": labels})()


@pytest.mark.parametrize("strict", [True, False])
def test_any_launch_repairs_the_links_of_running_strict_agents(strict: bool) -> None:
    """The proxy knows nothing of team-a, as after a restore that failed or was missed."""
    manager = _StrictManager(networks={"team-a-internal": True})
    manager.list_managed = lambda: [_strict_agent("team-a-internal"), _Listed("open", {})]

    _provision(manager, strict=strict)

    attached = [name for _, name, _ in manager.proxy_attached]
    assert attached == ["team-a-internal", *([INTERNAL] if strict else [])]


def test_provisioning_survives_a_failed_container_listing(monkeypatch) -> None:
    manager = _StrictManager()
    warnings: list[str] = []
    monkeypatch.setattr(launch, "warning", warnings.append)

    def fail() -> list[Any]:
        raise DockerClientError("cannot list")

    manager.list_managed = fail

    _provision(manager, strict=True)

    assert any("cannot list" in message for message in warnings)
    assert [name for _, name, _ in manager.proxy_attached] == [INTERNAL]


def test_other_projects_are_restored_even_if_the_current_network_cannot_be_joined() -> None:
    manager = _ReplacingManager(
        ["team-a-internal"],
        networks={"team-a-internal": True, "team-b-internal": False},
    )

    with pytest.raises(DockerClientError, match="not internal"):
        _provision_latest(manager, network="team-b", strict=True)

    assert [name for _, name, _ in manager.proxy_attached] == ["team-a-internal"]


def test_strict_launch_fails_when_the_proxy_cannot_join() -> None:
    manager = _StrictManager()

    def refuse(*args: Any, **kwargs: Any) -> bool:
        raise DockerClientError("cannot attach")

    manager.ensure_connected = refuse  # type: ignore[method-assign]

    with pytest.raises(DockerClientError, match="cannot attach"):
        _provision(manager, strict=True)


def test_strict_launch_refuses_an_internal_network_name_that_is_routed() -> None:
    manager = _StrictManager(networks={INTERNAL: False})

    with pytest.raises(DockerClientError, match="not internal"):
        _provision(manager, strict=True)


# ---------------------------------------------------------------------------
# prepare_strict_network
# ---------------------------------------------------------------------------


def test_prepare_strict_network_returns_the_internal_network() -> None:
    manager = _StrictManager()

    assert launch.prepare_strict_network(manager, NETWORK, extra_network=None) == INTERNAL
    assert manager.networks[INTERNAL] is True


def test_prepare_strict_network_accepts_an_internal_extra_network() -> None:
    manager = _StrictManager(networks={"db-internal": True})

    assert launch.prepare_strict_network(manager, NETWORK, extra_network="db-internal") == INTERNAL


def test_prepare_strict_network_warns_about_an_extra_network_reaching_the_host(
    monkeypatch,
) -> None:
    warnings: list[str] = []
    monkeypatch.setattr(launch, "warning", warnings.append)
    manager = _StrictManager(networks={"db-internal": True})

    launch.prepare_strict_network(manager, NETWORK, extra_network="db-internal")

    assert len(warnings) == 1
    assert "db-internal" in warnings[0]
    assert "gateway_mode_ipv4=isolated" in warnings[0]


def test_prepare_strict_network_accepts_an_isolated_extra_network_quietly(monkeypatch) -> None:
    warnings: list[str] = []
    monkeypatch.setattr(launch, "warning", warnings.append)
    manager = _StrictManager(networks={"db-internal": True})
    manager.isolated.add("db-internal")

    launch.prepare_strict_network(manager, NETWORK, extra_network="db-internal")

    assert warnings == []


@pytest.mark.parametrize("networks", [{"compose_default": False}, {}])
def test_prepare_strict_network_refuses_a_routed_or_missing_extra_network(
    networks: dict[str, bool],
) -> None:
    manager = _StrictManager(networks=networks)

    with pytest.raises(ValueError, match="compose_default"):
        launch.prepare_strict_network(manager, NETWORK, extra_network="compose_default")

    assert INTERNAL not in manager.networks  # refused before anything is created


def test_prepare_strict_network_warns_about_dns_forwarding_engines(monkeypatch) -> None:
    monkeypatch.setenv("VP_PROXY_ACCEPT_STRICT_GAPS", "true")
    warnings: list[str] = []
    monkeypatch.setattr(launch, "warning", warnings.append)

    launch.prepare_strict_network(_StrictManager(version="24.0.7"), NETWORK, extra_network=None)

    dns = [message for message in warnings if "CVE-2024-29018" in message]
    assert len(dns) == 1
    assert "24.0.7" in dns[0]


def test_prepare_strict_network_isolates_the_gateway_on_engines_that_can(monkeypatch) -> None:
    warnings: list[str] = []
    monkeypatch.setattr(launch, "warning", warnings.append)
    manager = _StrictManager(version="28.3.2")

    launch.prepare_strict_network(manager, NETWORK, extra_network=None)

    assert manager.isolation_requests == [True]
    assert warnings == []


def test_prepare_strict_network_warns_that_older_engines_leave_the_host_reachable(
    monkeypatch,
) -> None:
    monkeypatch.setenv("VP_PROXY_ACCEPT_STRICT_GAPS", "true")
    warnings: list[str] = []
    monkeypatch.setattr(launch, "warning", warnings.append)
    manager = _StrictManager(version="27.3.1")

    launch.prepare_strict_network(manager, NETWORK, extra_network=None)

    assert manager.isolation_requests == [False]
    assert len(warnings) == 1
    assert "host" in warnings[0]
    assert "27.3.1" in warnings[0]
    assert "28.0" in warnings[0]


def test_prepare_strict_network_warns_about_a_network_created_without_isolation(
    monkeypatch,
) -> None:
    """A network from before an engine upgrade keeps its bridge address on the host."""
    monkeypatch.setenv("VP_PROXY_ACCEPT_STRICT_GAPS", "true")
    warnings: list[str] = []
    monkeypatch.setattr(launch, "warning", warnings.append)
    manager = _StrictManager(version="28.3.2", networks={INTERNAL: True})

    launch.prepare_strict_network(manager, NETWORK, extra_network=None)

    assert len(warnings) == 1
    assert f"docker network rm {INTERNAL}" in warnings[0]
    # Docker removes no network with a container on it, and the proxy is on this one.
    assert "`vp stop --all`" in warnings[0]


def test_prepare_strict_network_says_so_when_the_engine_version_is_unknown(monkeypatch) -> None:
    """Without a version there is no telling whether lookups leak: say that."""
    monkeypatch.setenv("VP_PROXY_ACCEPT_STRICT_GAPS", "true")
    warnings: list[str] = []
    monkeypatch.setattr(launch, "warning", warnings.append)

    launch.prepare_strict_network(_StrictManager(version=None), NETWORK, extra_network=None)

    dns = [message for message in warnings if "CVE-2024-29018" in message]
    assert len(dns) == 1
    assert "version" in dns[0]


def test_prepare_strict_network_makes_no_docker_claims_about_podman(monkeypatch) -> None:
    """Podman reports its own version numbers; the Docker ranges do not apply."""
    warnings: list[str] = []
    monkeypatch.setattr(launch, "warning", warnings.append)
    manager = _StrictManager(version="4.9.3", podman=True)

    launch.prepare_strict_network(manager, NETWORK, extra_network=None)

    assert manager.isolation_requests == [False]
    assert len(warnings) == 1
    assert "not verified on Podman" in warnings[0]
    assert "Docker Engine" not in warnings[0]


@pytest.mark.parametrize(
    ("version", "networks", "reason"),
    [
        ("24.0.7", {}, "CVE-2024-29018"),
        ("27.3.1", {}, "28.0 or newer"),
        ("28.3.2", {INTERNAL: True}, "docker network rm"),
    ],
)
def test_prepare_strict_network_refuses_an_engine_with_gaps(
    monkeypatch,
    tmp_path: Path,
    version: str,
    networks: dict[str, bool],
    reason: str,
) -> None:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("VP_PROXY_ACCEPT_STRICT_GAPS", raising=False)
    manager = _StrictManager(version=version, networks=networks)

    with pytest.raises(ValueError, match=reason) as refused:
        launch.prepare_strict_network(manager, NETWORK, extra_network=None)

    assert "accept_strict_gaps: true" in str(refused.value)
    # A network made by an old engine would stay without isolation after an upgrade.
    assert manager.networks == networks


@pytest.mark.parametrize(
    ("text", "env", "accepted"),
    [
        ("", None, False),
        ("proxy:\n  accept_strict_gaps: true\n", None, True),
        ("proxy:\n  accept_strict_gaps: true\n", "false", False),
        ("", "true", True),
    ],
)
def test_only_the_user_accepts_strict_gaps(
    monkeypatch,
    tmp_path: Path,
    text: str,
    env: str | None,
    accepted: bool,
) -> None:
    root = tmp_path / "global"
    root.mkdir()
    (root / "config.yaml").write_text(text, encoding="utf-8")
    monkeypatch.setenv("VP_CONFIG_DIR", str(root))
    monkeypatch.delenv("VP_PROXY_ACCEPT_STRICT_GAPS", raising=False)
    if env is not None:
        monkeypatch.setenv("VP_PROXY_ACCEPT_STRICT_GAPS", env)
    project = tmp_path / "project"
    (project / ".vibepod").mkdir(parents=True)
    (project / ".vibepod" / "config.yaml").write_text("proxy:\n  accept_strict_gaps: true\n")
    monkeypatch.chdir(project)

    assert launch.strict_gaps_accepted() is accepted


# ---------------------------------------------------------------------------
# vp run
# ---------------------------------------------------------------------------


@pytest.fixture
def run_env(monkeypatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.delenv("VP_PROXY_FILTER_MODE", raising=False)
    monkeypatch.setattr(run_cmd, "is_dir_allowed", lambda path: True)
    monkeypatch.setattr("vibepod.core.proxy_identity.new_policy_id", lambda: "1" * 32)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return workspace


def _run(monkeypatch, config: dict[str, Any], manager: _StrictManager, *args: str) -> Any:
    monkeypatch.setattr(run_cmd, "get_config", lambda: config)
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: manager)
    return CliRunner().invoke(app, ["run", *args])


def _plain(output: str) -> str:
    return " ".join(output.split())


def test_strict_run_puts_the_agent_on_the_internal_network_only(
    monkeypatch,
    tmp_path: Path,
    run_env: Path,
) -> None:
    manager = _StrictManager()

    result = _run(monkeypatch, _config(tmp_path), manager, "claude", "-w", str(run_env), "-d")

    assert result.exit_code == 0, result.output
    assert manager.run_kwargs is not None
    assert manager.run_kwargs["network"] == INTERNAL
    assert manager.run_kwargs["extra_labels"]["vibepod.strict-network"] == "true"
    assert manager.agent_connected == []
    assert manager.proxy_attached == [(manager.proxy, INTERNAL, ["vibepod-proxy"])]


def test_strict_run_binds_the_policy_to_the_internal_address(
    monkeypatch,
    tmp_path: Path,
    run_env: Path,
) -> None:
    """The proxy sees the agent's internal-network IP, so that is the one to map."""
    manager = _StrictManager()

    result = _run(monkeypatch, _config(tmp_path), manager, "claude", "-w", str(run_env), "-d")

    assert result.exit_code == 0, result.output
    mapping = json.loads((tmp_path / "proxy" / "containers.json").read_text())
    assert list(mapping) == ["172.30.0.3"]
    assert mapping["172.30.0.3"]["policy_id"] == "1" * 32


def test_open_run_is_unchanged(monkeypatch, tmp_path: Path, run_env: Path) -> None:
    manager = _StrictManager()
    config = _config(tmp_path, strict=False)

    result = _run(monkeypatch, config, manager, "claude", "-w", str(run_env), "-d")

    assert result.exit_code == 0, result.output
    assert manager.run_kwargs is not None
    assert manager.run_kwargs["network"] == NETWORK
    assert "vibepod.strict-network" not in manager.run_kwargs["extra_labels"]
    assert INTERNAL not in manager.networks
    mapping = json.loads((tmp_path / "proxy" / "containers.json").read_text())
    assert list(mapping) == ["172.18.0.3"]


def test_strict_run_is_the_default(monkeypatch, tmp_path: Path, run_env: Path) -> None:
    manager = _StrictManager()

    result = _run(
        monkeypatch,
        _config(tmp_path, strict=None),
        manager,
        "claude",
        "-w",
        str(run_env),
        "-d",
    )

    assert result.exit_code == 0, result.output
    assert manager.run_kwargs is not None
    assert manager.run_kwargs["network"] == INTERNAL


def test_strict_flag_enables_strict_mode(monkeypatch, tmp_path: Path, run_env: Path) -> None:
    manager = _StrictManager()
    config = _config(tmp_path, strict=False)

    result = _run(
        monkeypatch,
        config,
        manager,
        "claude",
        "-w",
        str(run_env),
        "-d",
        "--strict-network",
    )

    assert result.exit_code == 0, result.output
    assert manager.run_kwargs is not None
    assert manager.run_kwargs["network"] == INTERNAL


def test_no_strict_flag_overrides_the_config(monkeypatch, tmp_path: Path, run_env: Path) -> None:
    manager = _StrictManager()

    result = _run(
        monkeypatch,
        _config(tmp_path),
        manager,
        "claude",
        "-w",
        str(run_env),
        "-d",
        "--no-strict-network",
    )

    assert result.exit_code == 0, result.output
    assert manager.run_kwargs is not None
    assert manager.run_kwargs["network"] == NETWORK


def test_strict_flag_works_on_agent_shortcuts(monkeypatch, tmp_path: Path, run_env: Path) -> None:
    manager = _StrictManager()
    config = _config(tmp_path, strict=None)
    monkeypatch.setattr(run_cmd, "get_config", lambda: config)
    monkeypatch.setattr(run_cmd, "DockerManager", lambda: manager)

    result = CliRunner().invoke(app, ["c", "-w", str(run_env), "-d", "--strict-network"])

    assert result.exit_code == 0, result.output
    assert manager.run_kwargs is not None
    assert manager.run_kwargs["network"] == INTERNAL


def test_strict_run_refuses_a_disabled_proxy(monkeypatch, tmp_path: Path, run_env: Path) -> None:
    manager = _StrictManager()
    config = _config(tmp_path, proxy_enabled=False)

    result = _run(monkeypatch, config, manager, "claude", "-w", str(run_env), "-d")

    assert result.exit_code == 1
    assert "proxy" in _plain(result.output)
    assert manager.run_kwargs is None


def test_strict_run_refuses_published_ports(monkeypatch, tmp_path: Path, run_env: Path) -> None:
    manager = _StrictManager()

    result = _run(
        monkeypatch,
        _config(tmp_path),
        manager,
        "claude",
        "-w",
        str(run_env),
        "-d",
        "-p",
        "8000:8000",
    )

    assert result.exit_code == 1
    assert "--no-strict-network" in _plain(result.output)
    assert manager.run_kwargs is None
    assert manager.proxy_kwargs is None  # refused before anything is provisioned


def test_strict_run_refuses_codex_login(monkeypatch, tmp_path: Path, run_env: Path) -> None:
    manager = _StrictManager()

    result = _run(
        monkeypatch,
        _config(tmp_path),
        manager,
        "codex",
        "-w",
        str(run_env),
        "login",
    )

    assert result.exit_code == 1
    assert "codex login" in _plain(result.output)
    assert manager.run_kwargs is None


def test_strict_run_allows_codex_logins_that_need_no_callback_port(
    monkeypatch,
    tmp_path: Path,
    run_env: Path,
) -> None:
    manager = _StrictManager()

    result = _run(
        monkeypatch,
        _config(tmp_path),
        manager,
        "codex",
        "-w",
        str(run_env),
        "-d",
        "--",
        "login",
        "--device-auth",
    )

    assert result.exit_code == 0, result.output
    assert manager.run_kwargs is not None
    assert manager.run_kwargs["network"] == INTERNAL
    assert manager.run_kwargs["ports"] is None


def test_strict_run_refuses_a_routed_extra_network(
    monkeypatch,
    tmp_path: Path,
    run_env: Path,
) -> None:
    manager = _StrictManager(networks={"compose_default": False})

    result = _run(
        monkeypatch,
        _config(tmp_path),
        manager,
        "claude",
        "-w",
        str(run_env),
        "-d",
        "--network",
        "compose_default",
    )

    assert result.exit_code == 1
    assert "compose_default" in _plain(result.output)
    assert manager.run_kwargs is None


def test_strict_run_connects_an_internal_extra_network(
    monkeypatch,
    tmp_path: Path,
    run_env: Path,
) -> None:
    manager = _StrictManager(networks={"db-internal": True})

    result = _run(
        monkeypatch,
        _config(tmp_path),
        manager,
        "claude",
        "-w",
        str(run_env),
        "-d",
        "--network",
        "db-internal",
    )

    assert result.exit_code == 0, result.output
    assert manager.agent_connected == ["db-internal"]


def test_strict_run_skips_the_compose_network_prompt(
    monkeypatch,
    tmp_path: Path,
    run_env: Path,
) -> None:
    """The prompt offers routed compose networks, which would reopen the exit."""
    manager = _StrictManager(networks={"compose_default": False})
    prompts: list[str] = []

    def pick_compose_network(*args: Any, **kwargs: Any) -> str:
        prompts.append("asked")
        return "compose_default"

    monkeypatch.setattr(run_cmd, "_maybe_select_network", pick_compose_network)

    result = _run(monkeypatch, _config(tmp_path), manager, "claude", "-w", str(run_env), "-d")

    assert result.exit_code == 0, result.output
    assert prompts == []
    assert manager.agent_connected == []


def test_strict_run_rejects_a_non_boolean_setting(
    monkeypatch,
    tmp_path: Path,
    run_env: Path,
) -> None:
    manager = _StrictManager()
    config = _config(tmp_path, strict="false")

    result = _run(monkeypatch, config, manager, "claude", "-w", str(run_env), "-d")

    assert result.exit_code == 1
    assert "proxy.strict" in _plain(result.output)
    assert manager.run_kwargs is None


# ---------------------------------------------------------------------------
# vp task / vp board work (both go through launch_task)
# ---------------------------------------------------------------------------


@pytest.fixture
def task_env(monkeypatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.delenv("VP_PROXY_FILTER_MODE", raising=False)
    monkeypatch.setattr(task_cmd, "is_dir_allowed", lambda path: True)
    monkeypatch.setattr(task_cmd, "_task_store", lambda: TaskStore(tmp_path / "tasks.db"))
    monkeypatch.setattr("vibepod.core.proxy_identity.new_policy_id", lambda: "2" * 32)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return workspace


def test_strict_task_runs_on_the_internal_network(
    monkeypatch,
    tmp_path: Path,
    task_env: Path,
) -> None:
    manager = _StrictManager()
    monkeypatch.setattr(task_cmd, "get_config", lambda: _config(tmp_path))
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: manager)

    task_cmd.launch_task(agent="claude", prompt="hi", workspace=task_env)

    assert manager.run_kwargs is not None
    assert manager.run_kwargs["network"] == INTERNAL
    assert manager.run_kwargs["extra_labels"]["vibepod.strict-network"] == "true"
    assert manager.proxy_attached == [(manager.proxy, INTERNAL, ["vibepod-proxy"])]
    mapping = json.loads((tmp_path / "proxy" / "containers.json").read_text())
    assert list(mapping) == ["172.30.0.3"]


def test_open_task_is_unchanged(monkeypatch, tmp_path: Path, task_env: Path) -> None:
    manager = _StrictManager()
    monkeypatch.setattr(task_cmd, "get_config", lambda: _config(tmp_path, strict=False))
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: manager)

    task_cmd.launch_task(agent="claude", prompt="hi", workspace=task_env)

    assert manager.run_kwargs is not None
    assert manager.run_kwargs["network"] == NETWORK
    assert "vibepod.strict-network" not in manager.run_kwargs["extra_labels"]


@pytest.mark.parametrize(
    ("configured", "flag", "network"),
    [
        (None, [], INTERNAL),
        (None, ["--no-strict-network"], NETWORK),
        (False, ["--strict-network"], INTERNAL),
    ],
)
def test_task_create_takes_the_strict_flag(
    monkeypatch,
    tmp_path: Path,
    task_env: Path,
    configured: bool | None,
    flag: list[str],
    network: str,
) -> None:
    manager = _StrictManager()
    monkeypatch.setattr(task_cmd, "get_config", lambda: _config(tmp_path, strict=configured))
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: manager)

    result = CliRunner().invoke(
        app,
        ["task", "create", "claude", "hi", "-w", str(task_env), "--timeout", "none", *flag],
    )

    assert result.exit_code == 0, result.output
    assert manager.run_kwargs is not None
    assert manager.run_kwargs["network"] == network


def test_strict_task_refuses_published_ports(monkeypatch, tmp_path: Path, task_env: Path) -> None:
    manager = _StrictManager()
    config = _config(tmp_path)
    config["agents"]["claude"]["ports"] = ["8000:8000"]
    monkeypatch.setattr(task_cmd, "get_config", lambda: config)
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: manager)
    errors: list[str] = []
    monkeypatch.setattr(task_cmd, "error", errors.append)

    with pytest.raises(typer.Exit):
        task_cmd.launch_task(agent="claude", prompt="hi", workspace=task_env)

    assert any("8000" in message for message in errors)
    assert manager.run_kwargs is None


def test_strict_task_refuses_a_routed_extra_network(
    monkeypatch,
    tmp_path: Path,
    task_env: Path,
) -> None:
    manager = _StrictManager(networks={"compose_default": False})
    monkeypatch.setattr(task_cmd, "get_config", lambda: _config(tmp_path))
    monkeypatch.setattr(task_cmd, "DockerManager", lambda: manager)
    errors: list[str] = []
    monkeypatch.setattr(task_cmd, "error", errors.append)

    with pytest.raises(typer.Exit):
        task_cmd.launch_task(
            agent="claude",
            prompt="hi",
            workspace=task_env,
            network="compose_default",
        )

    assert any("compose_default" in message for message in errors)
    assert manager.run_kwargs is None


# ---------------------------------------------------------------------------
# vp proxy start
# ---------------------------------------------------------------------------


def test_proxy_start_joins_the_internal_network_when_strict(monkeypatch, tmp_path: Path) -> None:
    manager = _StrictManager()
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setattr(proxy_cmd, "get_config", lambda: _config(tmp_path))
    monkeypatch.setattr(proxy_cmd, "DockerManager", lambda: manager)

    result = CliRunner().invoke(app, ["proxy", "start"])

    assert result.exit_code == 0, result.output
    assert manager.proxy_attached == [(manager.proxy, INTERNAL, ["vibepod-proxy"])]


def test_proxy_start_stays_on_one_network_by_default(monkeypatch, tmp_path: Path) -> None:
    manager = _StrictManager()
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setattr(proxy_cmd, "get_config", lambda: _config(tmp_path, strict=False))
    monkeypatch.setattr(proxy_cmd, "DockerManager", lambda: manager)

    result = CliRunner().invoke(app, ["proxy", "start"])

    assert result.exit_code == 0, result.output
    assert manager.proxy_attached == []
    assert INTERNAL not in manager.networks


def test_proxy_start_fails_when_another_project_stays_offline_and_can_be_retried(
    monkeypatch,
    tmp_path: Path,
) -> None:
    manager = _StrictManager(networks={"team-a-internal": True})
    manager.list_managed = lambda: [_strict_agent("team-a-internal")]
    attach = manager.ensure_connected

    def refuse_team_a(container: Any, name: str, aliases: list[str] | None = None) -> bool:
        if name == "team-a-internal":
            raise DockerClientError("cannot attach")
        return attach(container, name, aliases)

    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("COLUMNS", "300")
    monkeypatch.setattr(proxy_cmd, "get_config", lambda: _config(tmp_path))
    monkeypatch.setattr(proxy_cmd, "DockerManager", lambda: manager)

    manager.ensure_connected = refuse_team_a  # type: ignore[method-assign]
    failed = CliRunner().invoke(app, ["proxy", "start"])

    assert failed.exit_code == 1
    assert "could not rejoin team-a-internal" in _plain(failed.output)
    assert [name for _, name, _ in manager.proxy_attached] == [INTERNAL]

    manager.ensure_connected = attach  # type: ignore[method-assign]
    retried = CliRunner().invoke(app, ["proxy", "start"])

    assert retried.exit_code == 0, retried.output
    assert "team-a-internal" in [name for _, name, _ in manager.proxy_attached]


def test_open_proxy_start_fails_when_its_own_strict_agents_stay_offline() -> None:
    manager = _StrictManager(networks={INTERNAL: True})

    def refuse(*args: Any, **kwargs: Any) -> bool:
        raise DockerClientError("cannot attach")

    manager.ensure_connected = refuse  # type: ignore[method-assign]

    with pytest.raises(DockerClientError, match=f"could not rejoin {INTERNAL}"):
        launch.provision_proxy(
            manager,
            image="vibepod/proxy:0.1",
            db_path=Path("/tmp/proxy.db"),
            ca_dir=Path("/tmp/ca"),
            network=NETWORK,
            auto_clean=False,
            strict=False,
            require_restore=True,
        )


@pytest.mark.parametrize("command", ["run", "task"])
def test_a_refused_strict_launch_does_not_allow_the_workspace(
    monkeypatch,
    tmp_path: Path,
    command: str,
) -> None:
    """The allow-dir prompt persists its answer, so the refusal has to come first."""
    module: Any = run_cmd if command == "run" else task_cmd
    allowed: list[Any] = []
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setattr(module, "get_config", lambda: _config(tmp_path, proxy_enabled=False))
    monkeypatch.setattr(module, "is_dir_allowed", lambda path: False)
    monkeypatch.setattr(module, "is_protected_dir", lambda path: False)
    monkeypatch.setattr(module.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(module.Confirm, "ask", lambda *args, **kwargs: True)
    monkeypatch.setattr(module, "add_allowed_dir", allowed.append)
    monkeypatch.setattr(module, "DockerManager", _StrictManager)

    with pytest.raises(typer.Exit):
        if command == "run":
            run_cmd.run(agent="claude", workspace=tmp_path, detach=True)
        else:
            task_cmd.launch_task(agent="claude", prompt="hi", workspace=tmp_path)

    assert allowed == []


# ---------------------------------------------------------------------------
# vp list
# ---------------------------------------------------------------------------


class _Listed:
    def __init__(self, name: str, labels: dict[str, str]) -> None:
        self.name = name
        self.status = "running"
        self.labels = {"vibepod.agent": "claude", **labels}


class _ListManager:
    def list_managed(self, all_containers: bool = True) -> list[_Listed]:  # noqa: ARG002
        return [
            _Listed("a-strict", {"vibepod.strict-network": "true"}),
            _Listed("b-open", {}),
        ]


def test_list_reports_the_network_mode(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(list_cmd, "DockerManager", _ListManager)

    result = CliRunner().invoke(app, ["list", "--running", "--json"])

    assert result.exit_code == 0, result.output
    rows = json.loads(result.stdout)["running"]
    assert [(row["container"], row["network"]) for row in rows] == [
        ("a-strict", "strict"),
        ("b-open", "-"),
    ]


def test_list_table_has_a_network_column(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("VP_CONFIG_DIR", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.setattr(list_cmd, "DockerManager", _ListManager)

    result = CliRunner().invoke(app, ["list", "--running"])

    assert result.exit_code == 0, result.output
    assert "NETWORK" in result.stdout
    assert "strict" in result.stdout
