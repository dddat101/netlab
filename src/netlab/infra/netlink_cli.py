"""Typed wrappers around Linux iproute2 (`ip -j`), tc, iptables, sysctl, and nmcli."""

from __future__ import annotations

import json
from typing import Any, Sequence

from netlab.runner import CommandRunner, NetnsRunner


class NetlinkCli:
    """Structured Linux networking operations over a mockable CommandRunner."""

    def __init__(self, runner: CommandRunner) -> None:
        self._runner = runner

    def _run_json(self, argv: Sequence[str], *, netns: str | None = None) -> list[dict[str, Any]]:
        target: CommandRunner = NetnsRunner(netns, self._runner) if netns else self._runner
        res = target.run(argv, check=False)
        if res.returncode != 0 or not res.stdout.strip():
            return []
        try:
            parsed = json.loads(res.stdout)
        except json.JSONDecodeError:
            return []
        return parsed if isinstance(parsed, list) else []

    def list_netns(self) -> list[str]:
        rows = self._run_json(["ip", "-j", "netns", "list"])
        names: list[str] = []
        for row in rows:
            name = row.get("name")
            if isinstance(name, str) and name:
                names.append(name)
        return names

    def netns_exists(self, name: str) -> bool:
        return name in self.list_netns()

    def create_netns(self, name: str) -> None:
        if not self.netns_exists(name):
            self._runner.run(["ip", "netns", "add", name])
        self._runner.run(["ip", "-n", name, "link", "set", "lo", "up"], check=False)

    def delete_netns(self, name: str) -> None:
        self._runner.run(["ip", "netns", "del", name], check=False)

    def list_links(self, *, netns: str | None = None) -> list[dict[str, Any]]:
        return self._run_json(["ip", "-j", "link", "show"], netns=netns)

    def link_exists(self, iface: str, *, netns: str | None = None) -> bool:
        return any(row.get("ifname") == iface for row in self.list_links(netns=netns))

    def list_addrs(
        self,
        *,
        netns: str | None = None,
        family: str | None = None,
    ) -> list[dict[str, Any]]:
        cmd = ["ip", "-j"]
        if family in {"4", "6"}:
            cmd.append(f"-{family}")
        cmd.extend(["addr", "show"])
        return self._run_json(cmd, netns=netns)

    def list_routes(self, *, netns: str | None = None, family: str = "4") -> list[dict[str, Any]]:
        return self._run_json(["ip", "-j", f"-{family}", "route", "show"], netns=netns)

    def default_routes(self, *, netns: str | None = None, family: str = "4") -> list[dict[str, Any]]:
        return self._run_json(
            ["ip", "-j", "route", "show", "default"]
            if family == "4"
            else ["ip", "-j", "-6", "route", "show", "default"],
            netns=netns,
        )

    def create_bridge(self, name: str, *, netns: str | None = None, mcast_snooping: bool = False) -> None:
        prefix = ["ip", "-n", netns] if netns else ["ip"]
        if not self.link_exists(name, netns=netns):
            self._runner.run([*prefix, "link", "add", "name", name, "type", "bridge"])
        if mcast_snooping:
            self._runner.run(
                [*prefix, "link", "set", name, "type", "bridge", "mcast_snooping", "1"],
                check=False,
            )
        self._runner.run([*prefix, "link", "set", name, "up"])

    def delete_link(self, name: str, *, netns: str | None = None) -> None:
        prefix = ["ip", "-n", netns] if netns else ["ip"]
        self._runner.run([*prefix, "link", "del", "dev", name], check=False)

    def create_veth(
        self,
        dev_a: str,
        dev_b: str,
        *,
        mac_a: str | None = None,
        mac_b: str | None = None,
        netns_b: str | None = None,
    ) -> None:
        cmd: list[str] = ["ip", "link", "add", dev_a]
        if mac_a:
            cmd.extend(["address", mac_a])
        cmd.extend(["type", "veth", "peer", "name", dev_b])
        if mac_b:
            cmd.extend(["address", mac_b])
        if netns_b:
            cmd.extend(["netns", netns_b])
        self._runner.run(cmd)

    def move_link_to_netns(self, iface: str, netns: str) -> None:
        self._runner.run(["ip", "link", "set", iface, "netns", netns])

    def rename_link(self, old_name: str, new_name: str, *, netns: str | None = None) -> None:
        prefix = ["ip", "-n", netns] if netns else ["ip"]
        self._runner.run([*prefix, "link", "set", old_name, "name", new_name])

    def set_master(self, iface: str, bridge: str, *, netns: str | None = None) -> None:
        prefix = ["ip", "-n", netns] if netns else ["ip"]
        self._runner.run([*prefix, "link", "set", "dev", iface, "master", bridge])

    def set_link_up(self, iface: str, *, netns: str | None = None) -> None:
        prefix = ["ip", "-n", netns] if netns else ["ip"]
        self._runner.run([*prefix, "link", "set", "dev", iface, "up"])

    def set_link_down(self, iface: str, *, netns: str | None = None) -> None:
        prefix = ["ip", "-n", netns] if netns else ["ip"]
        self._runner.run([*prefix, "link", "set", "dev", iface, "down"], check=False)

    def set_txqueuelen(self, iface: str, length: int, *, netns: str | None = None) -> None:
        prefix = ["ip", "-n", netns] if netns else ["ip"]
        self._runner.run([*prefix, "link", "set", "dev", iface, "txqueuelen", str(length)], check=False)

    def flush_addrs(
        self,
        iface: str,
        *,
        netns: str | None = None,
        family: str | None = None,
        scope: str | None = None,
    ) -> None:
        cmd = ["ip", "-n", netns] if netns else ["ip"]
        if family in {"4", "6"}:
            cmd.append(f"-{family}")
        cmd.extend(["addr", "flush", "dev", iface])
        if scope:
            cmd.extend(["scope", scope])
        self._runner.run(cmd, check=False)

    def replace_addr(
        self,
        cidr: str,
        iface: str,
        *,
        netns: str | None = None,
        family: str | None = None,
        nodad: bool = False,
        check: bool = True,
    ) -> None:
        cmd = ["ip", "-n", netns] if netns else ["ip"]
        if family in {"4", "6"}:
            cmd.append(f"-{family}")
        cmd.extend(["addr", "replace", cidr, "dev", iface])
        if nodad:
            cmd.append("nodad")
        self._runner.run(cmd, check=check)

    def replace_route(
        self,
        destination: str,
        iface: str,
        *,
        via: str | None = None,
        netns: str | None = None,
        family: str = "4",
        check: bool = True,
    ) -> None:
        cmd = ["ip", "-n", netns] if netns else ["ip"]
        if family == "6":
            cmd.append("-6")
        cmd.extend(["route", "replace", destination])
        if via:
            cmd.extend(["via", via])
        cmd.extend(["dev", iface])
        self._runner.run(cmd, check=check)

    def apply_tbf(
        self,
        iface: str,
        *,
        rate: str,
        burst: str,
        limit: str | None = None,
        latency: str = "50ms",
        netns: str | None = None,
    ) -> None:
        target: CommandRunner = NetnsRunner(netns, self._runner) if netns else self._runner
        cmd = ["tc", "qdisc", "replace", "dev", iface, "root", "tbf", "rate", rate, "burst", burst]
        if limit:
            cmd.extend(["limit", limit])
        else:
            cmd.extend(["latency", latency])
        target.run(cmd, check=False)

    def sysctl_set(self, key: str, value: str | int, *, netns: str | None = None) -> None:
        target: CommandRunner = NetnsRunner(netns, self._runner) if netns else self._runner
        target.run(["sysctl", "-q", "-w", f"{key}={value}"], check=False)

    def iptables(self, args: Sequence[str], *, netns: str | None = None) -> None:
        target: CommandRunner = NetnsRunner(netns, self._runner) if netns else self._runner
        target.run(["iptables", *args], check=False)

    def nmcli_set_managed(self, iface: str, managed: bool) -> None:
        state = "yes" if managed else "no"
        self._runner.run(["nmcli", "dev", "set", iface, "managed", state], check=False)
