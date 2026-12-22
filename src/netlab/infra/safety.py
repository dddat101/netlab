"""Host network safety guardrails, privilege checks, and binary discovery."""

from __future__ import annotations

import os
import shutil
from typing import Callable

from netlab.exceptions import PrivilegeError, SafetyError

from .netlink_cli import NetlinkCli


class SafetyGuard:
    """Prevents destructive operations on host management NICs and enforces privileges."""

    def __init__(
        self,
        netlink: NetlinkCli,
        *,
        euid_fn: Callable[[], int] = os.geteuid,
        which_fn: Callable[[str], str | None] = shutil.which,
    ) -> None:
        self._netlink = netlink
        self._euid_fn = euid_fn
        self._which_fn = which_fn

    def is_root(self) -> bool:
        return self._euid_fn() == 0

    def require_root(self, action: str = "This operation") -> None:
        if not self.is_root():
            raise PrivilegeError(f"{action} requires root privileges. Re-run with sudo.")

    def get_default_route_interfaces(self) -> set[str]:
        devs: set[str] = set()
        for family in ("4", "6"):
            for route in self._netlink.default_routes(family=family):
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

    def get_default_route_interface(self) -> str | None:
        for route in self._netlink.default_routes(family="4"):
            dev = route.get("dev")
            if isinstance(dev, str) and dev:
                return dev
            nexthops = route.get("nexthops")
            if isinstance(nexthops, list):
                for nh in nexthops:
                    if isinstance(nh, dict) and isinstance(nh.get("dev"), str) and nh["dev"]:
                        return str(nh["dev"])
        devs = sorted(self.get_default_route_interfaces())
        return devs[0] if devs else None

    def assert_safe_test_interface(self, iface: str, *, allow_default_route: bool = False) -> None:
        if not iface or not iface.strip():
            raise SafetyError("Test interface name must not be empty.")
        if allow_default_route:
            return
        default_devs = self.get_default_route_interfaces()
        if iface in default_devs:
            raise SafetyError(
                f"Refusing to attach host default-route interface '{iface}'. "
                "Configure a dedicated test NIC or pass --allow-default-route explicitly."
            )

    def find_binary(self, name: str) -> str | None:
        return self._which_fn(name)
