"""Non-destructive pre-flight environment diagnostics for netlab."""

from __future__ import annotations

from typing import Any, Mapping

from netlab.config import LabConfig
from netlab.exceptions import NetlabError, SafetyError

from .netlink_cli import NetlinkCli
from .safety import SafetyGuard
from .wan_internet import WanInternetManager

_SCHEMA_VERSION = 1
_CORE_BINARIES = ("ip", "tc", "iptables", "iperf3", "tcpdump", "ss", "python3")
_OPTIONAL_DAEMONS = ("kea-dhcp4", "kea-dhcp6", "radvd", "dnsmasq", "udhcpc", "dhclient", "iw", "nmcli", "openssl", "docker")


class PreflightDoctor:
    """Checks binaries, optional daemons, privileges, and host NIC safety."""

    def __init__(self, config: LabConfig, netlink: NetlinkCli, safety: SafetyGuard) -> None:
        self._cfg = config
        self._netlink = netlink
        self._safety = safety

    def run(self) -> dict[str, Any]:
        checks: list[dict[str, str]] = []

        for binary in _CORE_BINARIES:
            path = self._safety.find_binary(binary)
            if path:
                checks.append({"name": f"binary:{binary}", "status": "PASS", "detail": path})
            else:
                checks.append({"name": f"binary:{binary}", "status": "FAIL", "detail": "Not found in PATH"})

        for daemon in _OPTIONAL_DAEMONS:
            path = self._safety.find_binary(daemon)
            if path:
                checks.append({"name": f"daemon:{daemon}", "status": "PASS", "detail": path})
            else:
                checks.append(
                    {"name": f"daemon:{daemon}", "status": "WARN", "detail": "Not installed (fallback/optional)"}
                )

        if self._safety.is_root():
            checks.append({"name": "privilege:root", "status": "PASS", "detail": "Running as root"})
        else:
            checks.append(
                {
                    "name": "privilege:root",
                    "status": "WARN",
                    "detail": "Non-root (setup/cleanup/live scenarios require sudo)",
                }
            )

        default_dev = self._safety.get_default_route_interface()
        checks.append(
            {
                "name": "safety:default_route",
                "status": "PASS" if default_dev else "WARN",
                "detail": f"Host default route via {default_dev}" if default_dev else "No host default route",
            }
        )

        t = self._cfg.topology
        for label, iface in (
            ("wan_if", t.wan_if),
            ("lan_if", t.lan_if),
            ("lan2_if", t.lan2_if),
            ("stb_if", t.stb_if),
        ):
            if not iface:
                continue
            try:
                self._safety.assert_safe_test_interface(iface)
                checks.append({"name": f"safety:{label}", "status": "PASS", "detail": f"Safe test NIC: {iface}"})
            except SafetyError as exc:
                checks.append({"name": f"safety:{label}", "status": "FAIL", "detail": str(exc)})

        if self._cfg.wan.internet_enable:
            inet_mgr = WanInternetManager(self._cfg, self._netlink._runner, self._netlink, check_root=False)
            try:
                uplink = inet_mgr.resolve_uplink_interface()
                checks.append(
                    {
                        "name": "wan:internet_uplink",
                        "status": "PASS",
                        "detail": f"WAN internet uplink via {uplink} (transit {self._cfg.wan.internet_transit_cidr})",
                    }
                )
            except NetlabError as exc:
                checks.append({"name": "wan:internet_uplink", "status": "FAIL", "detail": str(exc)})

        ok = not any(c["status"] == "FAIL" for c in checks)
        return {
            "schema_version": _SCHEMA_VERSION,
            "profile": self._cfg.profile,
            "ok": ok,
            "checks": checks,
        }

    def format_text(self, report: Mapping[str, Any]) -> str:
        lines = [f"=== NETLAB PRE-FLIGHT DIAGNOSTICS (profile={report.get('profile')}) ==="]
        for item in report.get("checks", []):
            lines.append(f"  [{item['status']:<4}] {item['name']:<26} {item['detail']}")
        verdict = "READY" if report.get("ok") else "ACTION REQUIRED"
        lines.append(f"\nOverall: {verdict}")
        return "\n".join(lines)
