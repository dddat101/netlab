"""Topology lifecycle manager supporting virtual, physical, and coex modes with rollback."""

from __future__ import annotations

import ipaddress
import json
import os
import shutil
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Protocol

from netlab.config import LabConfig
from netlab.config.models import preserve_sudo_owner
from netlab.exceptions import ConfigError, PrivilegeError
from netlab.runner import CommandRunner, DryRunRunner, ProcessSupervisor

from .netlink_cli import NetlinkCli
from .safety import SafetyGuard

_STATE_SCHEMA_VERSION = 1


class _WanManagerProto(Protocol):
    def start(self, backend: str | None = None, *, internet_enable: bool | None = None) -> Any:
        ...

    def stop(self) -> None:
        ...


class _WanInternetManagerProto(Protocol):
    def enable(self, uplink_if: str | None = None) -> Any:
        ...

    def disable(self) -> None:
        ...


class _DhcpManagerProto(Protocol):
    def start(self, target: str = "all") -> Any:
        ...

    def release(self, target: str = "all") -> None:
        ...

    def stop(self, target: str = "all") -> None:
        ...


class _CwmpManagerProto(Protocol):
    def up(
        self,
        *,
        backend: str | None = None,
        mode: str = "auto",
        target_ns: str = "",
        target_bridge: str = "",
    ) -> Any:
        ...

    def down(self, *, backend: str | None = None) -> None:
        ...

    def teardown_if_active(self) -> None:
        ...


_CwmpCleanupProto = _CwmpManagerProto


@dataclass(frozen=True)
class TopologyState:
    schema_version: int
    active: bool
    mode: str
    namespaces: tuple[str, ...]
    bridges: tuple[str, ...]
    physical_ifaces: tuple[str, ...]
    created_at: str


def save_topology_state(path: Path, state: TopologyState) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = asdict(state)
    payload["namespaces"] = list(state.namespaces)
    payload["bridges"] = list(state.bridges)
    payload["physical_ifaces"] = list(state.physical_ifaces)
    fd, tmp_name = tempfile.mkstemp(prefix=".topology.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, 0o644)
        preserve_sudo_owner(Path(tmp_name))
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load_topology_state(path: Path) -> TopologyState | None:
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    try:
        return TopologyState(
            schema_version=int(raw.get("schema_version", _STATE_SCHEMA_VERSION)),
            active=bool(raw.get("active", False)),
            mode=str(raw.get("mode", "")),
            namespaces=tuple(str(x) for x in raw.get("namespaces", ())),
            bridges=tuple(str(x) for x in raw.get("bridges", ())),
            physical_ifaces=tuple(str(x) for x in raw.get("physical_ifaces", ())),
            created_at=str(raw.get("created_at", "")),
        )
    except (TypeError, ValueError):
        return None


def _mac_pair_from_ip(ip_addr: str) -> tuple[str, str]:
    last_octet = int(ip_addr.rsplit(".", 1)[-1]) if "." in ip_addr else 10
    hex_oct = f"{last_octet:02x}"
    return (f"02:00:00:00:02:{hex_oct}", f"02:00:00:00:01:{hex_oct}")


class _RollbackStack:
    def __init__(self) -> None:
        self._actions: list[Callable[[], None]] = []

    def push(self, fn: Callable[[], None]) -> None:
        self._actions.append(fn)

    def unwind(self) -> None:
        while self._actions:
            fn = self._actions.pop()
            try:
                fn()
            except Exception:
                pass


class TopologyManager:
    """Deploys and tears down virtual, physical, and coex Linux network topologies."""

    def __init__(
        self,
        config: LabConfig,
        runner: CommandRunner,
        *,
        wan_manager: _WanManagerProto | None = None,
        dhcp_manager: _DhcpManagerProto | None = None,
        wan_internet_manager: _WanInternetManagerProto | None = None,
        cwmp_manager: _CwmpManagerProto | None = None,
        check_root: bool = True,
    ) -> None:
        self._cfg = config
        self._runner = runner
        self._netlink = NetlinkCli(runner)
        self._safety = SafetyGuard(self._netlink)
        self._supervisor = ProcessSupervisor(runner, state_dir=config.paths.state_dir)
        self._wan_manager = wan_manager
        self._dhcp_manager = dhcp_manager
        self._wan_internet_manager = wan_internet_manager
        self._cwmp_manager = cwmp_manager
        self._check_root = check_root
        self.last_warnings: list[str] = []

    def _is_ipv6_enabled(self) -> bool:
        return self._cfg.topology.ip_version.lower() not in {"4", "v4", "ipv4"}

    def _all_known_namespaces(self) -> tuple[str, ...]:
        t = self._cfg.topology
        return (
            t.wan_ns,
            t.dut_ns,
            t.pc_ns,
            t.pc2_ns,
            t.stb_ns,
            t.wlan2g_ns,
            t.wlan5g_ns,
            t.wlan6g_ns,
            t.phone1_ns,
            t.phone2_ns,
        )

    def _all_known_veths(self) -> tuple[str, ...]:
        return (
            "v-wan-h",
            "v-wan-inet",
            "v-pc-h",
            "v-pc2-h",
            "v-stb-h",
            "v-w2g-h",
            "v-w5g-h",
            "v-w6g-h",
            "v-ph1-h",
            "v-ph2-h",
            "veth-wan",
            "veth-dutwan",
            "veth-dut-pc",
            "veth-dut-stb",
            "veth-dut-w2g",
            "veth-dut-w5g",
            "veth-dut-w6g",
            "veth-dut-ph1",
            "veth-dut-ph2",
            "veth-client",
        )

    def setup(
        self,
        mode: str | None = None,
        *,
        wan_dhcp: bool | None = None,
        lan_dhcp: bool | None = None,
        wan_internet: bool | None = None,
        cwmp: bool | None = None,
        cwmp_mode: str | None = None,
        dry_run: bool = False,
        allow_default_route: bool = False,
    ) -> TopologyState:
        target_mode = mode or self._cfg.topology.mode
        if target_mode not in {"virtual", "physical", "coex"}:
            raise ConfigError(f"Unsupported topology mode: {target_mode!r}")

        effective_cwmp_mode = cwmp_mode or self._cfg.cwmp.mode
        if effective_cwmp_mode not in {"auto", "netns", "host"}:
            raise ConfigError(
                f"Invalid cwmp.mode: {effective_cwmp_mode!r} (expected 'auto', 'netns', or 'host')"
            )

        is_dry = dry_run or isinstance(self._runner, DryRunRunner)
        if not is_dry and self._check_root:
            self._safety.require_root("netlab setup")

        if not is_dry:
            self._cfg.paths.ensure_dirs()

        self.last_warnings = []
        rollback = _RollbackStack()
        try:
            if target_mode == "virtual":
                state = self._setup_virtual(
                    rollback,
                    wan_internet=wan_internet,
                    cwmp=cwmp,
                    cwmp_mode=effective_cwmp_mode,
                )
            elif target_mode == "coex":
                if wan_internet is True:
                    raise ConfigError("WAN internet uplink is not supported in 'coex' mode (no ns-wan namespace).")
                if cwmp is True:
                    raise ConfigError("CWMP auto-start is not supported in 'coex' mode (no ns-wan namespace).")
                state = self._setup_coex(
                    rollback,
                    lan_dhcp=lan_dhcp,
                    allow_default_route=allow_default_route,
                )
            else:
                state = self._setup_physical(
                    rollback,
                    wan_dhcp=wan_dhcp,
                    lan_dhcp=lan_dhcp,
                    wan_internet=wan_internet,
                    cwmp=cwmp,
                    cwmp_mode=effective_cwmp_mode,
                    allow_default_route=allow_default_route,
                )
        except BaseException:
            rollback.unwind()
            raise

        if not is_dry:
            save_topology_state(self._cfg.paths.topology_state_file, state)
        return state

    def _start_cwmp_if_enabled(
        self,
        rollback: _RollbackStack,
        *,
        cwmp: bool | None,
        cwmp_mode: str,
        target_ns: str,
    ) -> None:
        use_cwmp = self._cfg.cwmp.enable if cwmp is None else cwmp
        if not use_cwmp or self._cwmp_manager is None:
            return
        cwmp_backend = self._cfg.cwmp.backend
        rollback.push(lambda b=cwmp_backend: self._cwmp_manager.down(backend=b) if self._cwmp_manager else None)
        cwmp_st = self._cwmp_manager.up(
            backend=cwmp_backend,
            mode=cwmp_mode,
            target_ns="" if cwmp_mode == "host" else target_ns,
        )
        if cwmp_st is not None and getattr(cwmp_st, "warnings", None):
            self.last_warnings.extend(str(msg) for msg in cwmp_st.warnings)

    def _setup_virtual(
        self,
        rollback: _RollbackStack,
        *,
        wan_internet: bool | None = None,
        cwmp: bool | None = None,
        cwmp_mode: str = "auto",
    ) -> TopologyState:
        t = self._cfg.topology
        w = self._cfg.wan
        lan = self._cfg.lan
        nl = self._netlink

        for stale in ("veth-wan", "veth-dutwan", "veth-dut-pc", "veth-dut-stb", "veth-dut-w2g", "veth-dut-w5g", "veth-dut-w6g", "veth-dut-ph1", "veth-dut-ph2", "veth-client"):
            nl.delete_link(stale)

        ns_list = (
            t.wan_ns,
            t.dut_ns,
            t.pc_ns,
            t.stb_ns,
            t.wlan2g_ns,
            t.wlan5g_ns,
            t.wlan6g_ns,
            t.phone1_ns,
            t.phone2_ns,
        )
        for ns in ns_list:
            nl.create_netns(ns)
            rollback.push(lambda n=ns: nl.delete_netns(n))

        # WAN link: ns-wan <-> ns-dut (idempotent if already wired)
        if not nl.link_exists("eth0", netns=t.wan_ns):
            nl.create_veth("veth-wan", "veth-dutwan")
            rollback.push(lambda: nl.delete_link("veth-wan"))
            nl.move_link_to_netns("veth-wan", t.wan_ns)
            nl.move_link_to_netns("veth-dutwan", t.dut_ns)
            nl.rename_link("veth-wan", "eth0", netns=t.wan_ns)
            nl.rename_link("veth-dutwan", "eth-wan", netns=t.dut_ns)

        lan_subnet = str(ipaddress.ip_network(f"{lan.gateway_ip}/{lan.prefix}", strict=False))
        nl.set_link_up("eth0", netns=t.wan_ns)
        nl.replace_addr(f"{w.ipv4_ip}/{w.ipv4_prefix}", "eth0", netns=t.wan_ns)
        if self._is_ipv6_enabled():
            nl.replace_addr(w.ipv6_cidr, "eth0", netns=t.wan_ns, family="6", nodad=True, check=False)
        nl.replace_route(lan_subnet, "eth0", via=w.dut_wan_ip, netns=t.wan_ns, check=False)
        nl.replace_route("default", "eth0", via=w.dut_wan_ip, netns=t.wan_ns, check=False)
        nl.replace_route("224.0.0.0/4", "eth0", netns=t.wan_ns, check=False)

        nl.set_link_up("eth-wan", netns=t.dut_ns)
        nl.replace_addr(f"{w.dut_wan_ip}/{w.ipv4_prefix}", "eth-wan", netns=t.dut_ns)
        if self._is_ipv6_enabled():
            nl.replace_addr(w.dut_wan_ipv6, "eth-wan", netns=t.dut_ns, family="6", nodad=True, check=False)
        nl.replace_route("default", "eth-wan", via=w.ipv4_ip, netns=t.dut_ns)

        nl.apply_tbf("eth0", rate=t.wan_rate_limit, burst=t.wan_burst_buffer, netns=t.wan_ns)
        nl.apply_tbf("eth-wan", rate=t.wan_rate_limit, burst=t.wan_burst_buffer, netns=t.dut_ns)

        # DUT LAN bridge + NAT + Multicast forwarding
        nl.create_bridge("br-lan", netns=t.dut_ns, mcast_snooping=True)
        nl.replace_addr(f"{lan.gateway_ip}/{lan.prefix}", "br-lan", netns=t.dut_ns)
        if self._is_ipv6_enabled():
            nl.replace_addr(lan.gateway_ipv6, "br-lan", netns=t.dut_ns, family="6", nodad=True, check=False)

        for key in (
            "net.ipv4.ip_forward",
            "net.ipv6.conf.all.forwarding",
            "net.ipv4.conf.all.mc_forwarding",
            "net.ipv4.conf.br-lan.mc_forwarding",
            "net.ipv4.conf.eth-wan.mc_forwarding",
        ):
            nl.sysctl_set(key, 1, netns=t.dut_ns)

        nl.iptables(["-F"], netns=t.dut_ns)
        nl.iptables(["-t", "nat", "-F"], netns=t.dut_ns)
        nl.iptables(["-t", "nat", "-A", "POSTROUTING", "-o", "eth-wan", "-j", "MASQUERADE"], netns=t.dut_ns)
        nl.iptables(["-P", "FORWARD", "ACCEPT"], netns=t.dut_ns)
        nl.iptables(["-A", "FORWARD", "-j", "ACCEPT"], netns=t.dut_ns)
        nl.replace_route("224.0.0.0/4", "br-lan", netns=t.dut_ns, check=False)

        def connect_virtual_client(client_ns: str, dut_dev: str, ip_addr: str) -> None:
            if not nl.link_exists("eth0", netns=client_ns):
                nl.delete_link(dut_dev)
                dut_mac, cli_mac = _mac_pair_from_ip(ip_addr)
                nl.create_veth(dut_dev, "veth-client", mac_a=dut_mac, mac_b=cli_mac)
                rollback.push(lambda d=dut_dev: nl.delete_link(d))
                nl.move_link_to_netns(dut_dev, t.dut_ns)
                nl.move_link_to_netns("veth-client", client_ns)
                nl.rename_link("veth-client", "eth0", netns=client_ns)
            nl.set_master(dut_dev, "br-lan", netns=t.dut_ns)
            nl.set_link_up(dut_dev, netns=t.dut_ns)
            nl.set_link_up("eth0", netns=client_ns)
            nl.replace_addr(f"{ip_addr}/{lan.prefix}", "eth0", netns=client_ns)
            nl.replace_route("default", "eth0", via=lan.gateway_ip, netns=client_ns)

        connect_virtual_client(t.pc_ns, "veth-dut-pc", lan.pc_ip)
        nl.apply_tbf("veth-dut-pc", rate=t.pc_rate_limit, burst=t.pc_burst_buffer, netns=t.dut_ns)

        connect_virtual_client(t.stb_ns, "veth-dut-stb", lan.stb_ip)
        nl.apply_tbf(
            "veth-dut-stb",
            rate=t.stb_rate_limit,
            burst=t.stb_burst_buffer,
            limit=t.stb_queue_limit,
            netns=t.dut_ns,
        )
        nl.set_txqueuelen("veth-dut-stb", 10000, netns=t.dut_ns)
        nl.set_txqueuelen("eth0", 10000, netns=t.stb_ns)

        connect_virtual_client(t.wlan2g_ns, "veth-dut-w2g", lan.wlan2g_ip)
        connect_virtual_client(t.wlan5g_ns, "veth-dut-w5g", lan.wlan5g_ip)
        connect_virtual_client(t.wlan6g_ns, "veth-dut-w6g", lan.wlan6g_ip)
        connect_virtual_client(t.phone1_ns, "veth-dut-ph1", lan.phone1_ip)
        connect_virtual_client(t.phone2_ns, "veth-dut-ph2", lan.phone2_ip)

        for ns in (t.wan_ns, t.dut_ns, t.pc_ns, t.stb_ns):
            nl.sysctl_set("net.core.rmem_max", 16777216, netns=ns)
            nl.sysctl_set("net.core.wmem_max", 16777216, netns=ns)
            nl.sysctl_set("net.core.netdev_max_backlog", 10000, netns=ns)

        use_wan_internet = w.internet_enable if wan_internet is None else wan_internet
        if use_wan_internet and self._wan_internet_manager is not None:
            rollback.push(self._wan_internet_manager.disable)
            self._wan_internet_manager.enable()

        self._start_cwmp_if_enabled(rollback, cwmp=cwmp, cwmp_mode=cwmp_mode, target_ns=t.wan_ns)

        return TopologyState(
            schema_version=_STATE_SCHEMA_VERSION,
            active=True,
            mode="virtual",
            namespaces=ns_list,
            bridges=("br-lan",),
            physical_ifaces=(),
            created_at=datetime.now(timezone.utc).isoformat(),
        )

    def _attach_physical_to_bridge(self, iface: str, bridge: str, rollback: _RollbackStack) -> None:
        nl = self._netlink
        nl.nmcli_set_managed(iface, False)
        rollback.push(lambda i=iface: (nl.nmcli_set_managed(i, True), nl.set_link_up(i)))
        nl.flush_addrs(iface)
        nl.set_master(iface, bridge)
        nl.set_link_up(iface)

    def _attach_lan_client_to_bridge(
        self,
        *,
        client_ns: str,
        host_dev: str,
        bridge: str,
        client_ip: str,
        gateway_ip: str,
        prefix: int,
        dhcp_client: bool,
        rollback: _RollbackStack,
        rate_limit: str = "",
        burst_buffer: str = "512kb",
        queue_limit: str | None = None,
    ) -> None:
        nl = self._netlink
        nl.create_netns(client_ns)
        rollback.push(lambda n=client_ns: nl.delete_netns(n))
        if not nl.link_exists("eth0", netns=client_ns):
            nl.delete_link(host_dev)
            host_mac, cli_mac = _mac_pair_from_ip(client_ip)
            nl.create_veth(host_dev, "eth0", mac_a=host_mac, mac_b=cli_mac, netns_b=client_ns)
            rollback.push(lambda d=host_dev: nl.delete_link(d))
        nl.set_master(host_dev, bridge)
        nl.set_link_up(host_dev)
        nl.set_link_up("eth0", netns=client_ns)

        if dhcp_client:
            nl.flush_addrs("eth0", netns=client_ns, family="4")
            nl.flush_addrs("eth0", netns=client_ns, family="6", scope="global")
        elif client_ip:
            nl.replace_addr(f"{client_ip}/{prefix}", "eth0", netns=client_ns)
            if gateway_ip:
                nl.replace_route("default", "eth0", via=gateway_ip, netns=client_ns, check=False)

        nl.sysctl_set("net.ipv6.conf.eth0.accept_ra", 2, netns=client_ns)
        nl.sysctl_set("net.ipv6.conf.eth0.autoconf", 1, netns=client_ns)
        nl.sysctl_set("net.ipv6.conf.all.forwarding", 0, netns=client_ns)

        if rate_limit:
            nl.apply_tbf(host_dev, rate=rate_limit, burst=burst_buffer, limit=queue_limit)
            nl.set_txqueuelen(host_dev, 10000)
            nl.set_txqueuelen("eth0", 10000, netns=client_ns)

    def _setup_physical(
        self,
        rollback: _RollbackStack,
        *,
        wan_dhcp: bool | None,
        lan_dhcp: bool | None,
        wan_internet: bool | None = None,
        cwmp: bool | None = None,
        cwmp_mode: str = "auto",
        allow_default_route: bool,
    ) -> TopologyState:
        t = self._cfg.topology
        w = self._cfg.wan
        lan = self._cfg.lan
        nl = self._netlink

        if not t.wan_if:
            raise ConfigError("topology.wan_if must be configured for physical mode")
        if not t.lan_if:
            raise ConfigError("topology.lan_if must be configured for physical mode")

        # Safety checks BEFORE any mutation
        self._safety.assert_safe_test_interface(t.wan_if, allow_default_route=allow_default_route)
        self._safety.assert_safe_test_interface(t.lan_if, allow_default_route=allow_default_route)
        if t.stb_if:
            self._safety.assert_safe_test_interface(t.stb_if, allow_default_route=allow_default_route)

        use_wan_internet = w.internet_enable if wan_internet is None else wan_internet
        if use_wan_internet and self._wan_internet_manager is not None:
            resolver = getattr(self._wan_internet_manager, "resolve_uplink_interface", None)
            if callable(resolver):
                resolver(dry_run=isinstance(self._runner, DryRunRunner))

        phys_ifaces: list[str] = [t.wan_if, t.lan_if]

        # 1. WAN bridge + ns-wan
        nl.create_bridge(t.wan_bridge)
        rollback.push(lambda: nl.delete_link(t.wan_bridge))
        # Disable host L3 IPv6 on the WAN bridge so ns-wan RAs cannot leak routes onto the host
        nl.sysctl_set(f"net.ipv6.conf.{t.wan_bridge}.disable_ipv6", 1)
        self._attach_physical_to_bridge(t.wan_if, t.wan_bridge, rollback)

        nl.create_netns(t.wan_ns)
        rollback.push(lambda: nl.delete_netns(t.wan_ns))
        if not nl.link_exists("eth0", netns=t.wan_ns):
            nl.delete_link("v-wan-h")
            nl.create_veth("v-wan-h", "eth0", netns_b=t.wan_ns)
            rollback.push(lambda: nl.delete_link("v-wan-h"))
        nl.sysctl_set("net.ipv6.conf.v-wan-h.disable_ipv6", 1)
        nl.set_master("v-wan-h", t.wan_bridge)
        nl.set_link_up("v-wan-h")
        nl.set_link_up("eth0", netns=t.wan_ns)

        nl.flush_addrs("eth0", netns=t.wan_ns, family="4")
        nl.replace_addr(f"{w.ipv4_ip}/{w.ipv4_prefix}", "eth0", netns=t.wan_ns)

        if self._is_ipv6_enabled():
            for key in (
                "net.ipv6.conf.all.dad_transmits",
                "net.ipv6.conf.default.dad_transmits",
                "net.ipv6.conf.eth0.dad_transmits",
                "net.ipv6.conf.eth0.disable_ipv6",
                "net.ipv6.conf.eth0.accept_dad",
            ):
                nl.sysctl_set(key, 0, netns=t.wan_ns)
            nl.flush_addrs("eth0", netns=t.wan_ns, family="6", scope="global")
            nl.replace_addr(w.ipv6_cidr, "eth0", netns=t.wan_ns, family="6", nodad=True, check=False)
            nl.replace_addr("fe80::1/64", "eth0", netns=t.wan_ns, family="6", nodad=True, check=False)
            if w.ipv6_dns2 and w.ipv6_dns2 != w.ipv6_dns:
                nl.replace_addr(f"{w.ipv6_dns2}/64", "eth0", netns=t.wan_ns, family="6", nodad=True, check=False)
            for key in (
                "net.ipv6.conf.all.forwarding",
                "net.ipv6.conf.default.forwarding",
                "net.ipv6.conf.eth0.forwarding",
            ):
                nl.sysctl_set(key, 1, netns=t.wan_ns)
        nl.sysctl_set("net.ipv4.ip_forward", 1, netns=t.wan_ns)

        # 2. LAN bridge + endpoints
        nl.create_bridge(t.lan_bridge)
        rollback.push(lambda: nl.delete_link(t.lan_bridge))
        # Ignore DUT IPv6 RAs on the host LAN bridge to prevent route leaks onto the host
        nl.sysctl_set(f"net.ipv6.conf.{t.lan_bridge}.accept_ra", 0)
        self._attach_physical_to_bridge(t.lan_if, t.lan_bridge, rollback)
        nl.replace_addr(f"{lan.host_bridge_ip}/{lan.prefix}", t.lan_bridge, check=False)

        use_lan_dhcp = lan.dhcp_client if lan_dhcp is None else lan_dhcp
        self._attach_lan_client_to_bridge(
            client_ns=t.pc_ns,
            host_dev="v-pc-h",
            bridge=t.lan_bridge,
            client_ip=lan.pc_ip,
            gateway_ip=lan.gateway_ip,
            prefix=lan.prefix,
            dhcp_client=use_lan_dhcp,
            rollback=rollback,
            rate_limit=t.pc_rate_limit,
            burst_buffer=t.pc_burst_buffer,
        )
        self._attach_lan_client_to_bridge(
            client_ns=t.stb_ns,
            host_dev="v-stb-h",
            bridge=t.lan_bridge,
            client_ip=lan.stb_ip,
            gateway_ip=lan.gateway_ip,
            prefix=lan.prefix,
            dhcp_client=use_lan_dhcp,
            rollback=rollback,
            rate_limit=t.stb_rate_limit,
            burst_buffer=t.stb_burst_buffer,
            queue_limit=t.stb_queue_limit,
        )
        if t.stb_if and nl.link_exists(t.stb_if):
            self._attach_physical_to_bridge(t.stb_if, t.lan_bridge, rollback)
            phys_ifaces.append(t.stb_if)

        for ns, veth, ip_addr in (
            (t.wlan2g_ns, "v-w2g-h", lan.wlan2g_ip),
            (t.wlan5g_ns, "v-w5g-h", lan.wlan5g_ip),
            (t.wlan6g_ns, "v-w6g-h", lan.wlan6g_ip),
            (t.phone1_ns, "v-ph1-h", lan.phone1_ip),
            (t.phone2_ns, "v-ph2-h", lan.phone2_ip),
        ):
            self._attach_lan_client_to_bridge(
                client_ns=ns,
                host_dev=veth,
                bridge=t.lan_bridge,
                client_ip=ip_addr,
                gateway_ip=lan.gateway_ip,
                prefix=lan.prefix,
                dhcp_client=use_lan_dhcp,
                rollback=rollback,
            )

        for ns in (t.wan_ns, t.pc_ns, t.stb_ns):
            nl.sysctl_set("net.core.rmem_max", 16777216, netns=ns)
            nl.sysctl_set("net.core.wmem_max", 16777216, netns=ns)
            nl.sysctl_set("net.core.netdev_max_backlog", 10000, netns=ns)

        if use_wan_internet and self._wan_internet_manager is not None:
            rollback.push(self._wan_internet_manager.disable)
            self._wan_internet_manager.enable()

        use_wan_dhcp = w.dhcp_enable if wan_dhcp is None else wan_dhcp
        if use_wan_dhcp and self._wan_manager is not None:
            rollback.push(self._wan_manager.stop)
            wan_st = self._wan_manager.start(w.dhcp_backend, internet_enable=use_wan_internet)
            if wan_st is not None and getattr(wan_st, "warnings", None):
                self.last_warnings.extend(str(msg) for msg in wan_st.warnings)
        self._start_cwmp_if_enabled(rollback, cwmp=cwmp, cwmp_mode=cwmp_mode, target_ns=t.wan_ns)
        if use_lan_dhcp and self._dhcp_manager is not None:
            rollback.push(lambda: self._dhcp_manager.stop("all") if self._dhcp_manager else None)
            self._dhcp_manager.stop("all")
            self._dhcp_manager.start("all")

        return TopologyState(
            schema_version=_STATE_SCHEMA_VERSION,
            active=True,
            mode="physical",
            namespaces=(t.wan_ns, t.pc_ns, t.stb_ns, t.wlan2g_ns, t.wlan5g_ns, t.wlan6g_ns, t.phone1_ns, t.phone2_ns),
            bridges=(t.wan_bridge, t.lan_bridge),
            physical_ifaces=tuple(phys_ifaces),
            created_at=datetime.now(timezone.utc).isoformat(),
        )

    def _setup_coex(
        self,
        rollback: _RollbackStack,
        *,
        lan_dhcp: bool | None,
        allow_default_route: bool,
    ) -> TopologyState:
        t = self._cfg.topology
        lan = self._cfg.lan
        coex = self._cfg.coex
        nl = self._netlink

        if not t.lan_if or not t.lan2_if:
            raise ConfigError("topology.lan_if and topology.lan2_if must be configured for coex mode")

        self._safety.assert_safe_test_interface(t.lan_if, allow_default_route=allow_default_route)
        self._safety.assert_safe_test_interface(t.lan2_if, allow_default_route=allow_default_route)

        nl.create_bridge(t.lan_bridge)
        rollback.push(lambda: nl.delete_link(t.lan_bridge))
        nl.sysctl_set(f"net.ipv6.conf.{t.lan_bridge}.accept_ra", 0)
        self._attach_physical_to_bridge(t.lan_if, t.lan_bridge, rollback)
        nl.replace_addr(f"{lan.host_bridge_ip}/{lan.prefix}", t.lan_bridge, check=False)

        use_lan1_dhcp = lan.dhcp_client if lan_dhcp is None else lan_dhcp
        self._attach_lan_client_to_bridge(
            client_ns=t.pc_ns,
            host_dev="v-pc-h",
            bridge=t.lan_bridge,
            client_ip=lan.pc_ip,
            gateway_ip=lan.gateway_ip,
            prefix=lan.prefix,
            dhcp_client=use_lan1_dhcp,
            rollback=rollback,
        )

        nl.create_bridge(t.lan2_bridge)
        rollback.push(lambda: nl.delete_link(t.lan2_bridge))
        nl.sysctl_set(f"net.ipv6.conf.{t.lan2_bridge}.accept_ra", 0)
        self._attach_physical_to_bridge(t.lan2_if, t.lan2_bridge, rollback)
        nl.replace_addr(f"{coex.host_bridge_ip}/{coex.prefix}", t.lan2_bridge, check=False)

        use_lan2_dhcp = coex.lan2_dhcp_client if lan_dhcp is None else lan_dhcp
        self._attach_lan_client_to_bridge(
            client_ns=t.pc2_ns,
            host_dev="v-pc2-h",
            bridge=t.lan2_bridge,
            client_ip=coex.pc2_ip,
            gateway_ip=coex.gateway_ip,
            prefix=coex.prefix,
            dhcp_client=use_lan2_dhcp,
            rollback=rollback,
        )

        if self._dhcp_manager is not None:
            if use_lan1_dhcp:
                rollback.push(lambda: self._dhcp_manager.stop(t.pc_ns) if self._dhcp_manager else None)
                self._dhcp_manager.stop(t.pc_ns)
                self._dhcp_manager.start(t.pc_ns)
            if use_lan2_dhcp:
                rollback.push(lambda: self._dhcp_manager.stop(t.pc2_ns) if self._dhcp_manager else None)
                self._dhcp_manager.stop(t.pc2_ns)
                self._dhcp_manager.start(t.pc2_ns)

        return TopologyState(
            schema_version=_STATE_SCHEMA_VERSION,
            active=True,
            mode="coex",
            namespaces=(t.pc_ns, t.pc2_ns),
            bridges=(t.lan_bridge, t.lan2_bridge),
            physical_ifaces=(t.lan_if, t.lan2_if),
            created_at=datetime.now(timezone.utc).isoformat(),
        )

    def purge_data(
        self,
        *,
        logs: bool = False,
        captures: bool = False,
        artifacts: bool = False,
    ) -> None:
        """Non-root selective cleanup of runtime output directories without altering topology."""
        targets: list[Path] = []
        if logs:
            targets.append(self._cfg.paths.log_dir)
        if captures:
            targets.append(self._cfg.paths.capture_dir)
        if artifacts:
            targets.append(self._cfg.paths.artifact_dir)
        for directory in targets:
            if not directory.is_dir():
                continue
            try:
                children = list(directory.iterdir())
            except PermissionError as exc:
                raise PrivilegeError(
                    f"Permission denied listing {directory}. Re-run with sudo or fix ownership."
                ) from exc
            for child in children:
                try:
                    if child.is_dir():
                        shutil.rmtree(child)
                    else:
                        child.unlink()
                except PermissionError as exc:
                    raise PrivilegeError(
                        f"Permission denied purging {child}. Re-run with sudo or fix ownership."
                    ) from exc
                except FileNotFoundError:
                    pass

    def cleanup(
        self,
        *,
        restore_interfaces: bool | None = None,
        purge_logs: bool = False,
        purge_captures: bool = False,
        purge_artifacts: bool = False,
    ) -> None:
        is_dry = isinstance(self._runner, DryRunRunner)
        if not is_dry and self._check_root:
            self._safety.require_root("netlab cleanup")

        restore = (
            self._cfg.topology.restore_interfaces_on_cleanup
            if restore_interfaces is None
            else restore_interfaces
        )
        t = self._cfg.topology
        nl = self._netlink

        if self._dhcp_manager is not None:
            self._dhcp_manager.release("all")
        if self._wan_manager is not None:
            self._wan_manager.stop()
        if self._cwmp_manager is not None:
            self._cwmp_manager.teardown_if_active()
        if self._wan_internet_manager is not None:
            self._wan_internet_manager.disable()

        if self._cfg.paths.state_dir.is_dir():
            for pidfile in sorted(self._cfg.paths.state_dir.glob("*.pid")):
                self._supervisor.stop_pidfile(pidfile)

        existing_ns = set(nl.list_netns())
        for ns in self._all_known_namespaces():
            if ns in existing_ns:
                for proc in ("tcpdump", "iperf3", "udhcpc", "dhclient", "dnsmasq", "kea-dhcp4", "kea-dhcp6", "radvd"):
                    self._runner.run(["ip", "netns", "exec", ns, "pkill", "-TERM", proc], check=False)

        for veth in self._all_known_veths():
            nl.delete_link(veth)

        for ns in self._all_known_namespaces():
            if ns in existing_ns:
                nl.delete_netns(ns)

        for br in (t.wan_bridge, t.lan_bridge, t.lan2_bridge):
            nl.set_link_down(br)
            nl.delete_link(br)

        if t.vlan_trunk_if:
            for vid in t.vlan_ids:
                nl.delete_link(f"{t.vlan_trunk_if}.{vid}")

        saved = load_topology_state(self._cfg.paths.topology_state_file)
        candidate_ifaces: list[str] = []
        for iface in (
            *(saved.physical_ifaces if saved else ()),
            t.wan_if,
            t.lan_if,
            t.lan2_if,
            t.stb_if,
            t.vlan_trunk_if,
        ):
            if iface and iface not in candidate_ifaces and nl.link_exists(iface):
                candidate_ifaces.append(iface)

        default_devs = self._safety.get_default_route_interfaces()
        for iface in candidate_ifaces:
            if restore:
                nl.nmcli_set_managed(iface, True)
                nl.set_link_up(iface)
            else:
                if iface in default_devs:
                    continue
                nl.flush_addrs(iface)
                nl.set_link_down(iface)

        if not is_dry:
            try:
                self._cfg.paths.topology_state_file.unlink(missing_ok=True)
            except OSError:
                pass
            self.purge_data(logs=purge_logs, captures=purge_captures, artifacts=purge_artifacts)
