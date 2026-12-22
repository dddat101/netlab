"""LAN namespace DHCP client manager (udhcpc primary + dhclient fallback + optional IPv6)."""

from __future__ import annotations

import os
import shutil
import signal
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from netlab.config import LabConfig
from netlab.runner import CommandRunner, DryRunRunner, ProcessSupervisor

from .netlink_cli import NetlinkCli
from .safety import SafetyGuard

_UDHCPC_HOOK_SCRIPT = """#!/bin/sh
set -e
[ -z "$1" ] && exit 1
case "$1" in
  deconfig)
    ip -4 addr flush dev "$interface" 2>/dev/null || true
    ip link set "$interface" up 2>/dev/null || true
    ;;
  renew|bound)
    ip -4 addr flush dev "$interface" 2>/dev/null || true
    ip -4 addr add "$ip/${mask:-24}" dev "$interface"
    if [ -n "$router" ]; then
      for r in $router; do
        ip -4 route replace default via "$r" dev "$interface" 2>/dev/null || true
        break
      done
    fi
    if [ -n "$dns" ] && [ -n "$NETLAB_NS" ]; then
      mkdir -p "/etc/netns/$NETLAB_NS" 2>/dev/null || true
      : > "/etc/netns/$NETLAB_NS/resolv.conf" 2>/dev/null || true
      for d in $dns; do
        echo "nameserver $d" >> "/etc/netns/$NETLAB_NS/resolv.conf" 2>/dev/null || true
      done
    fi
    ;;
esac
exit 0
"""


@dataclass(frozen=True)
class LanDhcpTarget:
    namespace: str
    key: str
    static_ip: str
    hostname: str
    vendor_id: str


class LanDhcpManager:
    """Manages non-blocking DHCP client daemons inside LAN namespaces."""

    def __init__(
        self,
        config: LabConfig,
        runner: CommandRunner,
        supervisor: ProcessSupervisor,
        netlink: NetlinkCli,
        *,
        which_fn: Callable[[str], str | None] = shutil.which,
        kill_fn: Callable[[int, int], None] = os.kill,
        check_root: bool = True,
    ) -> None:
        self._cfg = config
        self._runner = runner
        self._supervisor = supervisor
        self._netlink = netlink
        self._which = which_fn
        self._kill_fn = kill_fn
        self._safety = SafetyGuard(netlink, which_fn=which_fn)
        self._check_root = check_root

    def resolve_targets(self, target: str = "all") -> list[LanDhcpTarget]:
        t = self._cfg.topology
        lan = self._cfg.lan
        coex = self._cfg.coex
        catalog = {
            "pc": [LanDhcpTarget(t.pc_ns, "pc", lan.pc_ip, "LAN-PC-Giga", "PC_x86_64")],
            "pc2": [LanDhcpTarget(t.pc2_ns, "pc2", coex.pc2_ip, "LAN-PC2-Giga", "PC2_x86_64")],
            "stb": [LanDhcpTarget(t.stb_ns, "stb", lan.stb_ip, "IPTV-STB-LivingRoom", "IPTV_STB_4K")],
            "phone": [
                LanDhcpTarget(t.phone1_ns, "phone1", lan.phone1_ip, "VoIP-Phone-1", "VoIP_SIP_G711"),
                LanDhcpTarget(t.phone2_ns, "phone2", lan.phone2_ip, "VoIP-Phone-2", "VoIP_SIP_G711"),
            ],
            "wlan": [
                LanDhcpTarget(t.wlan2g_ns, "wlan2g", lan.wlan2g_ip, "WiFi-Client-2G", "WiFi_80211"),
                LanDhcpTarget(t.wlan5g_ns, "wlan5g", lan.wlan5g_ip, "WiFi-Client-5G", "WiFi_80211"),
                LanDhcpTarget(t.wlan6g_ns, "wlan6g", lan.wlan6g_ip, "WiFi-Client-6G", "WiFi_80211"),
            ],
        }
        if target in catalog:
            return catalog[target]
        if target == "all":
            items = catalog["pc"] + catalog["stb"] + catalog["wlan"] + catalog["phone"]
            if self._netlink.netns_exists(t.pc2_ns):
                items.extend(catalog["pc2"])
            return items
        return [LanDhcpTarget(target, "custom", lan.pc_ip, "Generic-Client", "Client_Generic")]

    def _ensure_udhcpc_hook(self) -> Path:
        hook = self._cfg.paths.state_dir / "udhcpc_hook.sh"
        if not isinstance(self._runner, DryRunRunner):
            hook.parent.mkdir(parents=True, exist_ok=True)
            hook.write_text(_UDHCPC_HOOK_SCRIPT, encoding="utf-8")
            hook.chmod(0o755)
        return hook

    _ensure_hook = _ensure_udhcpc_hook

    def _ns_iface(self, ns: str) -> str:
        if self._netlink.link_exists("eth0", netns=ns):
            return "eth0"
        for link in self._netlink.list_links(netns=ns):
            name = str(link.get("ifname", ""))
            if name and name != "lo":
                return name
        return "eth0"

    def _is_ipv6_enabled(self) -> bool:
        return self._cfg.topology.ip_version.lower() not in {"4", "v4", "ipv4"}

    def start(self, target: str = "all") -> list[str]:
        is_dry = isinstance(self._runner, DryRunRunner)
        if not is_dry and self._check_root:
            self._safety.require_root("netlab dhcp start")
        if not is_dry:
            self._cfg.paths.ensure_dirs()

        hook = self._ensure_udhcpc_hook()
        started_ns: list[str] = []
        state = self._cfg.paths.state_dir
        logs = self._cfg.paths.log_dir

        for item in self.resolve_targets(target):
            if not self._netlink.netns_exists(item.namespace):
                continue
            iface = self._ns_iface(item.namespace)
            self._netlink.set_link_up(iface, netns=item.namespace)
            self._netlink.sysctl_set(f"net.ipv6.conf.{iface}.accept_ra", 2, netns=item.namespace)
            self._netlink.sysctl_set(f"net.ipv6.conf.{iface}.autoconf", 1, netns=item.namespace)
            self._netlink.sysctl_set("net.ipv6.conf.all.forwarding", 0, netns=item.namespace)

            u_pid = state / f"udhcpc-{item.namespace}.pid"
            d_pid = state / f"dhclient-{item.namespace}.pid"
            if self._supervisor.is_pidfile_running(u_pid) or self._supervisor.is_pidfile_running(d_pid):
                started_ns.append(item.namespace)
                continue

            started = False
            if self._which("udhcpc"):
                self._supervisor.spawn(
                    f"udhcpc-{item.namespace}",
                    [
                        "udhcpc",
                        "-f",
                        "-i",
                        iface,
                        "-p",
                        str(u_pid),
                        "-s",
                        str(hook),
                        "-x",
                        f"hostname:{item.hostname}",
                        "-F",
                        item.hostname,
                        "-V",
                        item.vendor_id,
                    ],
                    netns=item.namespace,
                    pidfile=u_pid,
                    log_path=logs / f"udhcpc-{item.namespace}.log",
                    env={"NETLAB_NS": item.namespace},
                )
                started = True
            elif self._which("dhclient"):
                self._supervisor.spawn(
                    f"dhclient-{item.namespace}",
                    [
                        "dhclient",
                        "-4",
                        "-nw",
                        "-lf",
                        str(state / f"dhclient-{item.namespace}.leases"),
                        "-pf",
                        str(d_pid),
                        iface,
                    ],
                    netns=item.namespace,
                    pidfile=d_pid,
                    log_path=logs / f"dhclient-{item.namespace}.log",
                )
                started = True

            if self._is_ipv6_enabled() and self._which("dhclient"):
                d6_pid = state / f"dhclient6-{item.namespace}.pid"
                if not self._supervisor.is_pidfile_running(d6_pid):
                    self._supervisor.spawn(
                        f"dhclient6-{item.namespace}",
                        [
                            "dhclient",
                            "-6",
                            "-nw",
                            "-lf",
                            str(state / f"dhclient6-{item.namespace}.leases"),
                            "-pf",
                            str(d6_pid),
                            iface,
                        ],
                        netns=item.namespace,
                        pidfile=d6_pid,
                        log_path=logs / f"dhclient6-{item.namespace}.log",
                    )

            if started:
                started_ns.append(item.namespace)
        return started_ns

    def renew(self, target: str = "all") -> list[str]:
        is_dry = isinstance(self._runner, DryRunRunner)
        if not is_dry and self._check_root:
            self._safety.require_root("netlab dhcp renew")
        renewed: list[str] = []
        state = self._cfg.paths.state_dir
        for item in self.resolve_targets(target):
            if not self._netlink.netns_exists(item.namespace):
                continue
            u_pid = state / f"udhcpc-{item.namespace}.pid"
            pid = self._supervisor.read_pidfile(u_pid)
            if pid is not None:
                if is_dry:
                    self._runner.run(["#kill", "-USR1", str(pid)], check=False)
                    renewed.append(item.namespace)
                else:
                    try:
                        self._kill_fn(pid, signal.SIGUSR1)
                        renewed.append(item.namespace)
                    except OSError:
                        pass
        return renewed

    def release(self, target: str = "all") -> None:
        is_dry = isinstance(self._runner, DryRunRunner)
        if not is_dry and self._check_root:
            self._safety.require_root("netlab dhcp release")
        state = self._cfg.paths.state_dir
        for item in self.resolve_targets(target):
            u_pid = state / f"udhcpc-{item.namespace}.pid"
            pid = self._supervisor.read_pidfile(u_pid)
            if pid is not None:
                if is_dry:
                    self._runner.run(["#kill", "-USR2", str(pid)], check=False)
                else:
                    try:
                        self._kill_fn(pid, signal.SIGUSR2)
                    except OSError:
                        pass
            self._supervisor.stop_pidfile(u_pid)
            d_pid = state / f"dhclient-{item.namespace}.pid"
            d6_pid = state / f"dhclient6-{item.namespace}.pid"
            if not is_dry and self._which("dhclient") and self._netlink.netns_exists(item.namespace):
                iface = self._ns_iface(item.namespace)
                if d_pid.is_file():
                    self._runner.run(
                        ["ip", "netns", "exec", item.namespace, "dhclient", "-4", "-r", "-pf", str(d_pid), iface],
                        check=False,
                    )
                if d6_pid.is_file():
                    self._runner.run(
                        ["ip", "netns", "exec", item.namespace, "dhclient", "-6", "-r", "-pf", str(d6_pid), iface],
                        check=False,
                    )
            self._supervisor.stop_pidfile(d_pid)
            self._supervisor.stop_pidfile(d6_pid)

    def stop(self, target: str = "all") -> None:
        if not isinstance(self._runner, DryRunRunner) and self._check_root:
            self._safety.require_root("netlab dhcp stop")
        state = self._cfg.paths.state_dir
        for item in self.resolve_targets(target):
            self._supervisor.stop_pidfile(state / f"udhcpc-{item.namespace}.pid")
            self._supervisor.stop_pidfile(state / f"dhclient-{item.namespace}.pid")
            self._supervisor.stop_pidfile(state / f"dhclient6-{item.namespace}.pid")

    def status(self) -> list[dict[str, Any]]:
        state = self._cfg.paths.state_dir
        rows: list[dict[str, Any]] = []
        for item in self.resolve_targets("all"):
            exists = self._netlink.netns_exists(item.namespace)
            u_pid = state / f"udhcpc-{item.namespace}.pid"
            d_pid = state / f"dhclient-{item.namespace}.pid"
            d6_pid = state / f"dhclient6-{item.namespace}.pid"
            daemon = "stopped"
            pid: int | None = None
            if self._supervisor.is_pidfile_running(u_pid):
                daemon = "udhcpc"
                pid = self._supervisor.read_pidfile(u_pid)
            elif self._supervisor.is_pidfile_running(d_pid):
                daemon = "dhclient"
                pid = self._supervisor.read_pidfile(d_pid)
            rows.append(
                {
                    "namespace": item.namespace,
                    "exists": exists,
                    "daemon": daemon,
                    "pid": pid,
                    "ipv6_dhcp_running": self._supervisor.is_pidfile_running(d6_pid),
                }
            )
        return rows
