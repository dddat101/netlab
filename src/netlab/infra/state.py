"""Non-root-friendly runtime state observer for netlab."""

from __future__ import annotations

import json
from dataclasses import asdict
from typing import Any, Mapping

from netlab.config import LabConfig
from netlab.runner import ProcessSupervisor

from .netlink_cli import NetlinkCli
from .topology import load_topology_state
from .wan import WanServiceManager
from .wan_internet import WAN_INTERNET_NS_IFACE, WanInternetManager

_SCHEMA_VERSION = 1


class StateObserver:
    """Inspects namespaces, bridges, IP addresses, daemons, leases, and host Wi-Fi."""

    def __init__(
        self,
        config: LabConfig,
        netlink: NetlinkCli,
        supervisor: ProcessSupervisor,
    ) -> None:
        self._cfg = config
        self._netlink = netlink
        self._supervisor = supervisor

    def _extract_ipv4(self, ns: str) -> str:
        for entry in self._netlink.list_addrs(netns=ns, family="4"):
            if entry.get("ifname") in {"lo", WAN_INTERNET_NS_IFACE}:
                continue
            for info in entry.get("addr_info", []):
                local = info.get("local")
                if isinstance(local, str) and local:
                    return local
        return "-"

    def _extract_default_gw(self, ns: str) -> str:
        for route in self._netlink.default_routes(netns=ns, family="4"):
            gw = route.get("gateway")
            if isinstance(gw, str) and gw:
                return gw
        return "-"

    def collect(self, *, wifi_only: bool = False) -> dict[str, Any]:
        t = self._cfg.topology
        state = load_topology_state(self._cfg.paths.topology_state_file)
        active_ns = set(self._netlink.list_netns())

        endpoints = [
            (t.wan_ns, "WAN Simulator", False),
            (t.dut_ns, "Virtual DUT Gateway", False),
            (t.pc_ns, "Gigabit Wired PC", False),
            (t.pc2_ns, "Gigabit Wired PC 2", False),
            (t.stb_ns, "IPTV STB (100M)", False),
            (t.wlan2g_ns, "Wi-Fi 2.4G Station", True),
            (t.wlan5g_ns, "Wi-Fi 5G Station", True),
            (t.wlan6g_ns, "Wi-Fi 6G Station", True),
            (t.phone1_ns, "Wi-Fi Phone 1", True),
            (t.phone2_ns, "Wi-Fi Phone 2", True),
        ]

        ns_rows: list[dict[str, Any]] = []
        for ns_name, role, is_wifi in endpoints:
            if wifi_only and not is_wifi:
                continue
            exists = ns_name in active_ns
            ns_rows.append(
                {
                    "namespace": ns_name,
                    "role": role,
                    "is_wifi": is_wifi,
                    "active": exists,
                    "ipv4": self._extract_ipv4(ns_name) if exists else "-",
                    "gateway": self._extract_default_gw(ns_name) if exists else "-",
                }
            )

        wan_mgr = WanServiceManager(
            self._cfg,
            self._netlink._runner,
            self._supervisor,
            self._netlink,
            check_root=False,
        )
        wan_status = wan_mgr.status()
        wan_internet = WanInternetManager(
            self._cfg,
            self._netlink._runner,
            self._netlink,
            check_root=False,
        ).status()

        cwmp_daemons: dict[str, int | None] = {}
        for name, pid_name in (
            ("cwmp-mock-acs", "cwmp-mock-acs.pid"),
            ("cwmp-mock-fs", "cwmp-mock-fs.pid"),
            ("cwmp-mock-stun", "cwmp-mock-stun.pid"),
        ):
            pid_file = self._cfg.paths.state_dir / pid_name
            if self._supervisor.is_pidfile_running(pid_file):
                try:
                    cwmp_daemons[name] = int(pid_file.read_text(encoding="utf-8").strip())
                except (OSError, ValueError):
                    cwmp_daemons[name] = None
            else:
                cwmp_daemons[name] = None

        genieacs_state_path = self._cfg.paths.state_dir / "cwmp-genieacs.json"
        genieacs_interconnect: dict[str, Any] = {"active": False}
        if genieacs_state_path.is_file():
            try:
                raw_cwmp = json.loads(genieacs_state_path.read_text(encoding="utf-8"))
                if isinstance(raw_cwmp, dict):
                    genieacs_interconnect = raw_cwmp
            except (OSError, json.JSONDecodeError):
                pass

        mock_active = any(pid is not None for pid in cwmp_daemons.values())
        genieacs_active = bool(genieacs_interconnect.get("active"))
        effective_backend = self._cfg.cwmp.backend
        effective_server_ip = self._cfg.cwmp.server_ip
        if genieacs_active and not mock_active:
            effective_backend = "genieacs"
            effective_server_ip = str(
                genieacs_interconnect.get("proxy_ip")
                or genieacs_interconnect.get("server_ip")
                or effective_server_ip
            )
        elif mock_active and not genieacs_active:
            effective_backend = "mock"

        cwmp_snap = {
            "backend": effective_backend,
            "server_ip": effective_server_ip,
            "mock_daemons": cwmp_daemons,
            "genieacs_interconnect": genieacs_interconnect,
            "active": mock_active or genieacs_active,
        }

        return {
            "schema_version": _SCHEMA_VERSION,
            "profile": self._cfg.profile,
            "topology_state": asdict(state) if state is not None else None,
            "namespaces": ns_rows,
            "wan_daemons": wan_status.daemons,
            "wan_leases": wan_status.leases,
            "wan_internet": wan_internet,
            "cwmp": cwmp_snap,
        }

    def format_text(self, snapshot: Mapping[str, Any]) -> str:
        lines: list[str] = []
        topo = snapshot.get("topology_state")
        mode = topo.get("mode", "inactive") if isinstance(topo, Mapping) else "inactive"
        lines.append(f"=== NETLAB RUNTIME STATE (profile={snapshot.get('profile')}, topology={mode}) ===")
        lines.append(f"{'Namespace':<16} {'Role':<22} {'Active':<8} {'IPv4':<16} {'Gateway':<16}")
        lines.append("-" * 82)
        for row in snapshot.get("namespaces", []):
            active_str = "UP" if row.get("active") else "DOWN"
            lines.append(
                f"{row['namespace']:<16} {row['role']:<22} {active_str:<8} {row['ipv4']:<16} {row['gateway']:<16}"
            )
        daemons = snapshot.get("wan_daemons", {})
        if isinstance(daemons, Mapping):
            lines.append("\nWAN Daemons:")
            for name, pid in daemons.items():
                status = f"RUNNING (PID {pid})" if pid else "STOPPED"
                lines.append(f"  {name:<16} {status}")
        inet = snapshot.get("wan_internet")
        if isinstance(inet, Mapping):
            if inet.get("active"):
                lines.append(
                    f"\nWAN Internet: ACTIVE (uplink={inet.get('uplink_if') or '-'}, "
                    f"transit={inet.get('transit_cidr')}, block_private={inet.get('block_private')})"
                )
            else:
                lines.append("\nWAN Internet: INACTIVE")
        cwmp = snapshot.get("cwmp")
        if isinstance(cwmp, Mapping):
            cwmp_state = "ACTIVE" if cwmp.get("active") else "INACTIVE"
            lines.append(
                f"\nCWMP ({cwmp.get('backend', 'mock')}): {cwmp_state} (server_ip={cwmp.get('server_ip', '-')})"
            )
        return "\n".join(lines)
