"""L3-isolated double-NAT IPv4 Internet uplink manager for the WAN namespace."""

from __future__ import annotations

import ipaddress
import json
import os
import shlex
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

from netlab.config import LabConfig
from netlab.config.models import preserve_sudo_owner
from netlab.exceptions import ConfigError, NetlabError, SafetyError
from netlab.runner import CommandRunner, DryRunRunner, NetnsRunner

from .netlink_cli import NetlinkCli
from .safety import SafetyGuard

_STATE_SCHEMA_VERSION = 1

WAN_INTERNET_HOST_VETH = "v-wan-inet"
WAN_INTERNET_NS_IFACE = "eth-inet"
MANAGED_RESOLV_HEADER = "# Managed by netlab wan-internet"

_HOST_CHAIN_IN = "NETLAB_WAN_IN"
_HOST_CHAIN_FWD = "NETLAB_WAN_FWD"
_HOST_CHAIN_NAT = "NETLAB_WAN_NAT"

_NS_CHAIN_FWD = "NETLAB_WAN_NS_FWD"
_NS_CHAIN_OUT = "NETLAB_WAN_NS_OUT"
_NS_CHAIN_NAT = "NETLAB_WAN_NS_NAT"

_PRIVATE_EGRESS_CIDRS: tuple[str, ...] = (
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "100.64.0.0/10",
    "169.254.0.0/16",
)


@dataclass(frozen=True)
class WanInternetState:
    schema_version: int
    active: bool
    uplink_if: str
    transit_cidr: str
    host_ip: str
    ns_ip: str
    block_private: bool
    upstream_dns: tuple[str, ...]
    previous_ip_forward: int | None
    updated_at: str


def save_wan_internet_state(path: Path, state: WanInternetState) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = asdict(state)
    payload["upstream_dns"] = list(state.upstream_dns)
    fd, tmp_name = tempfile.mkstemp(prefix=".wan-internet.", suffix=".tmp", dir=str(path.parent))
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


def load_wan_internet_state(path: Path) -> WanInternetState | None:
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    prev_raw = raw.get("previous_ip_forward")
    prev_ip_forward: int | None
    if prev_raw is None:
        prev_ip_forward = None
    else:
        try:
            prev_ip_forward = int(prev_raw)
        except (TypeError, ValueError):
            prev_ip_forward = None
    try:
        return WanInternetState(
            schema_version=int(raw.get("schema_version", _STATE_SCHEMA_VERSION)),
            active=bool(raw.get("active", False)),
            uplink_if=str(raw.get("uplink_if", "")),
            transit_cidr=str(raw.get("transit_cidr", "")),
            host_ip=str(raw.get("host_ip", "")),
            ns_ip=str(raw.get("ns_ip", "")),
            block_private=bool(raw.get("block_private", True)),
            upstream_dns=tuple(str(x) for x in raw.get("upstream_dns", ())),
            previous_ip_forward=prev_ip_forward,
            updated_at=str(raw.get("updated_at", "")),
        )
    except (TypeError, ValueError):
        return None


def _derive_transit_endpoints(transit_cidr: str) -> tuple[str, str, str, int]:
    net = ipaddress.IPv4Network(transit_cidr, strict=False)
    if net.prefixlen > 30:
        raise ConfigError(
            f"Invalid prefix length for wan.internet_transit_cidr: {transit_cidr!r} (expected <= 30)"
        )
    host_ip = str(net.network_address + 1)
    ns_ip = str(net.network_address + 2)
    return str(net), host_ip, ns_ip, net.prefixlen


class WanInternetManager:
    """Manages an L3 transit veth, double NAT, and firewall isolation for ns-wan Internet access."""

    def __init__(
        self,
        config: LabConfig,
        runner: CommandRunner,
        netlink: NetlinkCli,
        *,
        check_root: bool = True,
        resolv_dir: Path | None = None,
        euid_fn: Callable[[], int] = os.geteuid,
    ) -> None:
        self._cfg = config
        self._runner = runner
        self._netlink = netlink
        self._safety = SafetyGuard(netlink, euid_fn=euid_fn)
        self._check_root = check_root
        self._resolv_dir = resolv_dir if resolv_dir is not None else Path("/etc/netns")

    def state_file(self) -> Path:
        return self._cfg.paths.state_dir / "wan-internet.json"

    def _resolv_path(self) -> Path:
        return self._resolv_dir / self._cfg.topology.wan_ns / "resolv.conf"

    def _wan_lab_iface(self) -> str:
        ns = self._cfg.topology.wan_ns
        if self._netlink.netns_exists(ns):
            if self._netlink.link_exists("eth0", netns=ns):
                return "eth0"
            if self._netlink.link_exists("eth-wan", netns=ns):
                return "eth-wan"
        return "eth0"

    def _ipv4_default_route_devs(self) -> set[str]:
        devs: set[str] = set()
        for route in self._netlink.default_routes(family="4"):
            dev = route.get("dev")
            if isinstance(dev, str) and dev:
                devs.add(dev)
            nexthops = route.get("nexthops")
            if isinstance(nexthops, list):
                for nh in nexthops:
                    if isinstance(nh, dict):
                        nh_dev = nh.get("dev")
                        if isinstance(nh_dev, str) and nh_dev:
                            devs.add(nh_dev)
        return devs

    def _first_ipv4_default_route_dev(self) -> str | None:
        for route in self._netlink.default_routes(family="4"):
            dev = route.get("dev")
            if isinstance(dev, str) and dev:
                return dev
            nexthops = route.get("nexthops")
            if isinstance(nexthops, list):
                for nh in nexthops:
                    if isinstance(nh, dict):
                        nh_dev = nh.get("dev")
                        if isinstance(nh_dev, str) and nh_dev:
                            return nh_dev
        return None

    def resolve_uplink_interface(self, uplink_if: str | None = None, *, dry_run: bool = False) -> str:
        t = self._cfg.topology
        candidate = (uplink_if if uplink_if is not None else self._cfg.wan.internet_uplink_if).strip()
        if not candidate:
            detected = self._first_ipv4_default_route_dev()
            if detected:
                candidate = detected
            elif dry_run:
                return "<host-default-uplink>"
            else:
                raise NetlabError(
                    "Cannot enable WAN internet: no host IPv4 default-route interface detected. "
                    "Set wan.internet_uplink_if or pass --uplink explicitly."
                )

        forbidden = {
            x
            for x in (
                t.wan_bridge,
                t.lan_bridge,
                t.lan2_bridge,
                WAN_INTERNET_HOST_VETH,
                t.wan_if,
                t.lan_if,
                t.lan2_if,
                t.stb_if,
                t.vlan_trunk_if,
            )
            if x
        }
        if candidate in forbidden:
            raise SafetyError(
                f"Refusing to use lab interface or bridge '{candidate}' as WAN internet uplink."
            )

        if not dry_run:
            if not self._netlink.link_exists(candidate):
                raise ConfigError(
                    f"Configured WAN internet uplink interface '{candidate}' does not exist on host."
                )
            v4_default_devs = self._ipv4_default_route_devs()
            if candidate not in v4_default_devs:
                raise ConfigError(
                    f"Configured WAN internet uplink interface '{candidate}' has no host IPv4 default route. "
                    "Secondary non-default uplinks are not supported."
                )
        return candidate

    def _run_iptables(self, args: Sequence[str], *, netns: str | None = None, check: bool = True) -> None:
        target: CommandRunner = NetnsRunner(netns, self._runner) if netns else self._runner
        target.run(["iptables", *args], check=check)

    def _cleanup_chains(
        self,
        specs: Sequence[tuple[str, str, str]],
        *,
        netns: str | None = None,
    ) -> None:
        target: CommandRunner = NetnsRunner(netns, self._runner) if netns else self._runner
        seen_chains: set[tuple[str, str]] = set()
        for table, parent_chain, target_chain in specs:
            table_prefix = ["-t", table] if table != "filter" else []
            res = target.run(["iptables", *table_prefix, "-S", parent_chain], check=False)
            if res.returncode == 0 and res.stdout:
                for line in res.stdout.splitlines():
                    try:
                        tokens = shlex.split(line)
                    except ValueError:
                        continue
                    if (
                        len(tokens) >= 4
                        and tokens[0] == "-A"
                        and tokens[1] == parent_chain
                        and tokens[-2:] == ["-j", target_chain]
                    ):
                        target.run(["iptables", *table_prefix, "-D", parent_chain, *tokens[2:]], check=False)
            seen_chains.add((table, target_chain))

        for table, target_chain in sorted(seen_chains):
            table_prefix = ["-t", table] if table != "filter" else []
            target.run(["iptables", *table_prefix, "-F", target_chain], check=False)
            target.run(["iptables", *table_prefix, "-X", target_chain], check=False)

    def _cleanup_host_chains(self) -> None:
        self._cleanup_chains(
            (
                ("filter", "INPUT", _HOST_CHAIN_IN),
                ("filter", "FORWARD", _HOST_CHAIN_FWD),
                ("nat", "POSTROUTING", _HOST_CHAIN_NAT),
            )
        )

    def _cleanup_ns_chains(self) -> None:
        wan_ns = self._cfg.topology.wan_ns
        if not isinstance(self._runner, DryRunRunner) and not self._netlink.netns_exists(wan_ns):
            return
        self._cleanup_chains(
            (
                ("filter", "FORWARD", _NS_CHAIN_FWD),
                ("filter", "OUTPUT", _NS_CHAIN_OUT),
                ("nat", "POSTROUTING", _NS_CHAIN_NAT),
            ),
            netns=wan_ns,
        )

    def _read_host_ip_forward(self) -> int | None:
        res = self._runner.run(["sysctl", "-n", "net.ipv4.ip_forward"], check=False)
        if res.returncode != 0:
            return None
        raw = res.stdout.strip()
        if raw in {"0", "1"}:
            return int(raw)
        return None

    def _write_managed_resolv(self) -> None:
        if isinstance(self._runner, DryRunRunner):
            return
        path = self._resolv_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = [MANAGED_RESOLV_HEADER]
        for dns_ip in self._cfg.wan.internet_upstream_dns:
            lines.append(f"nameserver {dns_ip}")
        content = "\n".join(lines) + "\n"
        fd, tmp_name = tempfile.mkstemp(prefix=".resolv.", suffix=".tmp", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_name, 0o644)
            os.replace(tmp_name, path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def _remove_managed_resolv(self) -> None:
        if isinstance(self._runner, DryRunRunner):
            return
        path = self._resolv_path()
        if not path.is_file():
            return
        try:
            first_line = path.read_text(encoding="utf-8", errors="replace").splitlines()[0]
        except (OSError, IndexError):
            return
        if first_line.strip() == MANAGED_RESOLV_HEADER:
            try:
                path.unlink()
            except OSError:
                pass

    def _unwind_partial(self, *, previous_ip_forward: int | None) -> None:
        try:
            self._cleanup_host_chains()
        except Exception:
            pass
        try:
            self._cleanup_ns_chains()
        except Exception:
            pass
        try:
            self._netlink.delete_link(WAN_INTERNET_HOST_VETH)
        except Exception:
            pass
        try:
            self._remove_managed_resolv()
        except Exception:
            pass
        if not isinstance(self._runner, DryRunRunner):
            try:
                self.state_file().unlink(missing_ok=True)
            except OSError:
                pass
        if previous_ip_forward == 0:
            try:
                self._netlink.sysctl_set("net.ipv4.ip_forward", 0)
            except Exception:
                pass

    def enable(self, uplink_if: str | None = None) -> WanInternetState:
        is_dry = isinstance(self._runner, DryRunRunner)
        if not is_dry and self._check_root:
            self._safety.require_root("netlab wan internet on")

        wan_ns = self._cfg.topology.wan_ns
        if not is_dry and not self._netlink.netns_exists(wan_ns):
            raise NetlabError(f"WAN namespace '{wan_ns}' does not exist. Run 'netlab setup' first.")

        uplink = self.resolve_uplink_interface(uplink_if, dry_run=is_dry)
        w = self._cfg.wan
        transit_cidr, host_ip, ns_ip, prefixlen = _derive_transit_endpoints(w.internet_transit_cidr)

        if not is_dry:
            self._cfg.paths.ensure_dirs()

        prev_state = None if is_dry else load_wan_internet_state(self.state_file())
        if prev_state is not None and prev_state.previous_ip_forward is not None:
            previous_ip_forward: int | None = prev_state.previous_ip_forward
        elif is_dry:
            previous_ip_forward = None
        else:
            previous_ip_forward = self._read_host_ip_forward()

        # Idempotent clean before re-applying rules and links
        self._cleanup_host_chains()
        self._cleanup_ns_chains()
        self._netlink.delete_link(WAN_INTERNET_HOST_VETH)

        try:
            nl = self._netlink
            nl.create_veth(WAN_INTERNET_HOST_VETH, WAN_INTERNET_NS_IFACE, netns_b=wan_ns)
            nl.sysctl_set(f"net.ipv6.conf.{WAN_INTERNET_HOST_VETH}.disable_ipv6", 1)
            nl.sysctl_set(f"net.ipv6.conf.{WAN_INTERNET_NS_IFACE}.disable_ipv6", 1, netns=wan_ns)

            nl.replace_addr(f"{host_ip}/{prefixlen}", WAN_INTERNET_HOST_VETH)
            nl.set_link_up(WAN_INTERNET_HOST_VETH)

            nl.replace_addr(f"{ns_ip}/{prefixlen}", WAN_INTERNET_NS_IFACE, netns=wan_ns)
            nl.set_link_up(WAN_INTERNET_NS_IFACE, netns=wan_ns)

            # ns-wan routing, NAT, and egress isolation
            nl.sysctl_set("net.ipv4.ip_forward", 1, netns=wan_ns)
            nl.replace_route("default", WAN_INTERNET_NS_IFACE, via=host_ip, netns=wan_ns)

            wan_lab_iface = self._wan_lab_iface()
            self._run_iptables(["-t", "nat", "-N", _NS_CHAIN_NAT], netns=wan_ns)
            self._run_iptables(
                ["-t", "nat", "-A", _NS_CHAIN_NAT, "-o", WAN_INTERNET_NS_IFACE, "-j", "MASQUERADE"],
                netns=wan_ns,
            )
            self._run_iptables(
                ["-t", "nat", "-I", "POSTROUTING", "1", "-o", WAN_INTERNET_NS_IFACE, "-j", _NS_CHAIN_NAT],
                netns=wan_ns,
            )

            self._run_iptables(["-N", _NS_CHAIN_FWD], netns=wan_ns)
            self._run_iptables(
                ["-A", _NS_CHAIN_FWD, "-o", WAN_INTERNET_NS_IFACE, "-d", "224.0.0.0/4", "-j", "DROP"],
                netns=wan_ns,
            )
            self._run_iptables(
                ["-A", _NS_CHAIN_FWD, "-o", WAN_INTERNET_NS_IFACE, "-p", "udp", "--dport", "67:68", "-j", "DROP"],
                netns=wan_ns,
            )
            self._run_iptables(
                ["-A", _NS_CHAIN_FWD, "-o", WAN_INTERNET_NS_IFACE, "-p", "udp", "--sport", "67:68", "-j", "DROP"],
                netns=wan_ns,
            )
            self._run_iptables(
                ["-A", _NS_CHAIN_FWD, "-i", wan_lab_iface, "-o", WAN_INTERNET_NS_IFACE, "-j", "ACCEPT"],
                netns=wan_ns,
            )
            self._run_iptables(
                [
                    "-A",
                    _NS_CHAIN_FWD,
                    "-i",
                    WAN_INTERNET_NS_IFACE,
                    "-o",
                    wan_lab_iface,
                    "-m",
                    "conntrack",
                    "--ctstate",
                    "ESTABLISHED,RELATED",
                    "-j",
                    "ACCEPT",
                ],
                netns=wan_ns,
            )
            self._run_iptables(["-A", _NS_CHAIN_FWD, "-j", "DROP"], netns=wan_ns)
            self._run_iptables(["-I", "FORWARD", "1", "-o", WAN_INTERNET_NS_IFACE, "-j", _NS_CHAIN_FWD], netns=wan_ns)
            self._run_iptables(["-I", "FORWARD", "1", "-i", WAN_INTERNET_NS_IFACE, "-j", _NS_CHAIN_FWD], netns=wan_ns)

            self._run_iptables(["-N", _NS_CHAIN_OUT], netns=wan_ns)
            self._run_iptables(
                ["-A", _NS_CHAIN_OUT, "-o", WAN_INTERNET_NS_IFACE, "-d", "224.0.0.0/4", "-j", "DROP"],
                netns=wan_ns,
            )
            self._run_iptables(
                ["-A", _NS_CHAIN_OUT, "-o", WAN_INTERNET_NS_IFACE, "-p", "udp", "--sport", "67:68", "-j", "DROP"],
                netns=wan_ns,
            )
            self._run_iptables(
                ["-A", _NS_CHAIN_OUT, "-o", WAN_INTERNET_NS_IFACE, "-p", "udp", "--dport", "67:68", "-j", "DROP"],
                netns=wan_ns,
            )
            self._run_iptables(["-A", _NS_CHAIN_OUT, "-j", "RETURN"], netns=wan_ns)
            self._run_iptables(["-I", "OUTPUT", "1", "-o", WAN_INTERNET_NS_IFACE, "-j", _NS_CHAIN_OUT], netns=wan_ns)

            # Host forwarding, isolation, and NAT
            nl.sysctl_set("net.ipv4.ip_forward", 1)

            self._run_iptables(["-N", _HOST_CHAIN_IN])
            self._run_iptables(
                ["-A", _HOST_CHAIN_IN, "-m", "conntrack", "--ctstate", "ESTABLISHED,RELATED", "-j", "ACCEPT"]
            )
            self._run_iptables(["-A", _HOST_CHAIN_IN, "-p", "icmp", "--icmp-type", "echo-request", "-j", "ACCEPT"])
            self._run_iptables(["-A", _HOST_CHAIN_IN, "-j", "DROP"])
            self._run_iptables(["-I", "INPUT", "1", "-i", WAN_INTERNET_HOST_VETH, "-j", _HOST_CHAIN_IN])

            self._run_iptables(["-N", _HOST_CHAIN_FWD])
            self._run_iptables(
                [
                    "-A",
                    _HOST_CHAIN_FWD,
                    "-i",
                    uplink,
                    "-o",
                    WAN_INTERNET_HOST_VETH,
                    "-m",
                    "conntrack",
                    "--ctstate",
                    "ESTABLISHED,RELATED",
                    "-j",
                    "ACCEPT",
                ]
            )
            self._run_iptables(["-A", _HOST_CHAIN_FWD, "-i", WAN_INTERNET_HOST_VETH, "-d", "224.0.0.0/4", "-j", "DROP"])
            self._run_iptables(
                ["-A", _HOST_CHAIN_FWD, "-i", WAN_INTERNET_HOST_VETH, "-p", "udp", "--dport", "67:68", "-j", "DROP"]
            )
            self._run_iptables(
                ["-A", _HOST_CHAIN_FWD, "-i", WAN_INTERNET_HOST_VETH, "-p", "udp", "--sport", "67:68", "-j", "DROP"]
            )
            for dns_ip in w.internet_upstream_dns:
                self._run_iptables(
                    [
                        "-A",
                        _HOST_CHAIN_FWD,
                        "-i",
                        WAN_INTERNET_HOST_VETH,
                        "-o",
                        uplink,
                        "-d",
                        f"{dns_ip}/32",
                        "-p",
                        "udp",
                        "--dport",
                        "53",
                        "-j",
                        "ACCEPT",
                    ]
                )
                self._run_iptables(
                    [
                        "-A",
                        _HOST_CHAIN_FWD,
                        "-i",
                        WAN_INTERNET_HOST_VETH,
                        "-o",
                        uplink,
                        "-d",
                        f"{dns_ip}/32",
                        "-p",
                        "tcp",
                        "--dport",
                        "53",
                        "-j",
                        "ACCEPT",
                    ]
                )
            if w.internet_block_private:
                for private_cidr in _PRIVATE_EGRESS_CIDRS:
                    self._run_iptables(
                        [
                            "-A",
                            _HOST_CHAIN_FWD,
                            "-i",
                            WAN_INTERNET_HOST_VETH,
                            "-o",
                            uplink,
                            "-d",
                            private_cidr,
                            "-j",
                            "DROP",
                        ]
                    )
            self._run_iptables(
                [
                    "-A",
                    _HOST_CHAIN_FWD,
                    "-i",
                    WAN_INTERNET_HOST_VETH,
                    "-o",
                    uplink,
                    "-s",
                    transit_cidr,
                    "-j",
                    "ACCEPT",
                ]
            )
            self._run_iptables(["-A", _HOST_CHAIN_FWD, "-j", "DROP"])
            self._run_iptables(["-I", "FORWARD", "1", "-i", WAN_INTERNET_HOST_VETH, "-j", _HOST_CHAIN_FWD])
            self._run_iptables(["-I", "FORWARD", "1", "-o", WAN_INTERNET_HOST_VETH, "-j", _HOST_CHAIN_FWD])

            self._run_iptables(["-t", "nat", "-N", _HOST_CHAIN_NAT])
            self._run_iptables(
                ["-t", "nat", "-A", _HOST_CHAIN_NAT, "-s", transit_cidr, "-o", uplink, "-j", "MASQUERADE"]
            )
            self._run_iptables(
                ["-t", "nat", "-I", "POSTROUTING", "1", "-s", transit_cidr, "-o", uplink, "-j", _HOST_CHAIN_NAT]
            )

            self._write_managed_resolv()

            state = WanInternetState(
                schema_version=_STATE_SCHEMA_VERSION,
                active=True,
                uplink_if=uplink,
                transit_cidr=transit_cidr,
                host_ip=host_ip,
                ns_ip=ns_ip,
                block_private=w.internet_block_private,
                upstream_dns=w.internet_upstream_dns,
                previous_ip_forward=previous_ip_forward,
                updated_at=datetime.now(timezone.utc).isoformat(),
            )
            if not is_dry:
                save_wan_internet_state(self.state_file(), state)
            return state
        except BaseException:
            self._unwind_partial(previous_ip_forward=previous_ip_forward)
            raise

    def disable(self) -> None:
        is_dry = isinstance(self._runner, DryRunRunner)
        if not is_dry and self._check_root:
            self._safety.require_root("netlab wan internet off")

        saved = None if is_dry else load_wan_internet_state(self.state_file())
        self._cleanup_host_chains()
        self._cleanup_ns_chains()
        if is_dry or self._netlink.netns_exists(self._cfg.topology.wan_ns):
            self._netlink.delete_link(WAN_INTERNET_NS_IFACE, netns=self._cfg.topology.wan_ns)
        self._netlink.delete_link(WAN_INTERNET_HOST_VETH)
        self._remove_managed_resolv()

        if saved is not None and saved.previous_ip_forward == 0:
            self._netlink.sysctl_set("net.ipv4.ip_forward", 0)

        if not is_dry:
            try:
                self.state_file().unlink(missing_ok=True)
            except OSError:
                pass

    def status(self) -> dict[str, Any]:
        saved = load_wan_internet_state(self.state_file())
        host_veth_up = self._netlink.link_exists(WAN_INTERNET_HOST_VETH)
        wan_ns = self._cfg.topology.wan_ns
        wan_ns_exists = self._netlink.netns_exists(wan_ns)
        if not host_veth_up or not wan_ns_exists:
            active = False
        elif self._safety.is_root():
            active = self._netlink.link_exists(WAN_INTERNET_NS_IFACE, netns=wan_ns)
        else:
            # Non-root cannot enter network namespaces via `ip netns exec`; combine live host veth,
            # namespace presence, and persisted state so non-root inspection remains accurate.
            active = bool(saved is not None and saved.active)
        transit_cidr, host_ip, ns_ip, _ = _derive_transit_endpoints(self._cfg.wan.internet_transit_cidr)
        return {
            "schema_version": _STATE_SCHEMA_VERSION,
            "active": active,
            "uplink_if": saved.uplink_if if saved is not None else self._cfg.wan.internet_uplink_if,
            "transit_cidr": saved.transit_cidr if saved is not None and saved.transit_cidr else transit_cidr,
            "host_ip": saved.host_ip if saved is not None and saved.host_ip else host_ip,
            "ns_ip": saved.ns_ip if saved is not None and saved.ns_ip else ns_ip,
            "block_private": saved.block_private if saved is not None else self._cfg.wan.internet_block_private,
            "upstream_dns": list(saved.upstream_dns if saved is not None else self._cfg.wan.internet_upstream_dns),
        }
