"""Offline unit tests for WanInternetManager L3 transit, double NAT, and isolation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from netlab.config import load_lab_config
from netlab.exceptions import CommandError, ConfigError, SafetyError
from netlab.infra import NetlinkCli
from netlab.infra.wan_internet import (
    MANAGED_RESOLV_HEADER,
    WAN_INTERNET_HOST_VETH,
    WAN_INTERNET_NS_IFACE,
    WanInternetManager,
    load_wan_internet_state,
)
from netlab.runner import CommandResult, DryRunRunner, FakeCommandRunner


pytestmark = pytest.mark.unit


def test_wan_internet_enable_wires_veth_double_nat_firewall_resolv_and_state(tmp_path: Path) -> None:
    def handler(argv: tuple[str, ...]) -> CommandResult | None:
        if argv == ("ip", "-j", "netns", "list"):
            return CommandResult(argv, 0, json.dumps([{"name": "ns-wan"}]), "", 0.0)
        if argv == ("ip", "-j", "route", "show", "default"):
            return CommandResult(
                argv, 0, json.dumps([{"dst": "default", "gateway": "192.0.2.1", "dev": "eth-ext"}]), "", 0.0
            )
        if argv == ("ip", "-j", "link", "show"):
            return CommandResult(argv, 0, json.dumps([{"ifname": "eth-ext"}]), "", 0.0)
        if argv == ("sysctl", "-n", "net.ipv4.ip_forward"):
            return CommandResult(argv, 0, "0\n", "", 0.0)
        if "-j" in argv:
            return CommandResult(argv, 0, "[]", "", 0.0)
        return None

    fake = FakeCommandRunner(handler=handler)
    cfg = load_lab_config(
        "physical",
        cli_overrides={"topology.wan_if": "enxwan", "topology.lan_if": "enxlan"},
        work_dir=tmp_path,
    )
    resolv_root = tmp_path / "etc_netns"
    mgr = WanInternetManager(cfg, fake, NetlinkCli(fake), check_root=False, resolv_dir=resolv_root)

    state = mgr.enable()

    assert state.schema_version == 1
    assert state.active is True
    assert state.uplink_if == "eth-ext"
    assert state.transit_cidr == "100.64.250.0/30"
    assert state.host_ip == "100.64.250.1"
    assert state.ns_ip == "100.64.250.2"
    assert state.block_private is True
    assert state.previous_ip_forward == 0

    loaded = load_wan_internet_state(mgr.state_file())
    assert loaded == state

    # Transit veth and IPv6 disabled on both ends
    assert any(
        cmd[:5] == ("ip", "link", "add", WAN_INTERNET_HOST_VETH, "type")
        and WAN_INTERNET_NS_IFACE in cmd
        and "ns-wan" in cmd
        for cmd in fake.history
    )
    assert ("sysctl", "-q", "-w", f"net.ipv6.conf.{WAN_INTERNET_HOST_VETH}.disable_ipv6=1") in fake.history
    assert (
        "ip",
        "netns",
        "exec",
        "ns-wan",
        "sysctl",
        "-q",
        "-w",
        f"net.ipv6.conf.{WAN_INTERNET_NS_IFACE}.disable_ipv6=1",
    ) in fake.history
    assert ("ip", "addr", "replace", "100.64.250.1/30", "dev", WAN_INTERNET_HOST_VETH) in fake.history
    assert (
        "ip",
        "-n",
        "ns-wan",
        "addr",
        "replace",
        "100.64.250.2/30",
        "dev",
        WAN_INTERNET_NS_IFACE,
    ) in fake.history
    assert (
        "ip",
        "-n",
        "ns-wan",
        "route",
        "replace",
        "default",
        "via",
        "100.64.250.1",
        "dev",
        WAN_INTERNET_NS_IFACE,
    ) in fake.history

    # ns-wan NAT and egress isolation
    assert any(
        cmd[:4] == ("ip", "netns", "exec", "ns-wan")
        and "NETLAB_WAN_NS_NAT" in cmd
        and "MASQUERADE" in cmd
        for cmd in fake.history
    )
    assert any(
        cmd[:4] == ("ip", "netns", "exec", "ns-wan")
        and "NETLAB_WAN_NS_FWD" in cmd
        and "224.0.0.0/4" in cmd
        for cmd in fake.history
    )
    assert any(
        cmd[:4] == ("ip", "netns", "exec", "ns-wan")
        and "NETLAB_WAN_NS_OUT" in cmd
        and "67:68" in cmd
        for cmd in fake.history
    )

    # Host isolation chains inserted at position 1
    assert ("iptables", "-I", "INPUT", "1", "-i", WAN_INTERNET_HOST_VETH, "-j", "NETLAB_WAN_IN") in fake.history
    assert ("iptables", "-I", "FORWARD", "1", "-i", WAN_INTERNET_HOST_VETH, "-j", "NETLAB_WAN_FWD") in fake.history
    assert ("iptables", "-I", "FORWARD", "1", "-o", WAN_INTERNET_HOST_VETH, "-j", "NETLAB_WAN_FWD") in fake.history
    assert (
        "iptables",
        "-t",
        "nat",
        "-I",
        "POSTROUTING",
        "1",
        "-s",
        "100.64.250.0/30",
        "-o",
        "eth-ext",
        "-j",
        "NETLAB_WAN_NAT",
    ) in fake.history
    assert (
        "iptables",
        "-t",
        "nat",
        "-A",
        "NETLAB_WAN_NAT",
        "-s",
        "100.64.250.0/30",
        "-o",
        "eth-ext",
        "-j",
        "MASQUERADE",
    ) in fake.history

    # Upstream DNS allowlist appears before private RFC1918 drop rules
    fwd_adds = [cmd for cmd in fake.history if cmd[:3] == ("iptables", "-A", "NETLAB_WAN_FWD")]
    dns_idx = next(i for i, c in enumerate(fwd_adds) if "8.8.8.8/32" in c and "53" in c)
    priv_idx = next(i for i, c in enumerate(fwd_adds) if "192.168.0.0/16" in c and "DROP" in c)
    accept_idx = next(i for i, c in enumerate(fwd_adds) if "100.64.250.0/30" in c and "ACCEPT" in c)
    assert dns_idx < priv_idx < accept_idx
    assert fwd_adds[-1] == ("iptables", "-A", "NETLAB_WAN_FWD", "-j", "DROP")

    # External uplink interface itself is NEVER mutated
    for cmd in fake.history:
        if cmd[0] == "nmcli":
            assert "eth-ext" not in cmd
        if cmd[:2] == ("ip", "link") and "set" in cmd:
            assert "eth-ext" not in cmd
        if cmd[:2] == ("ip", "addr") and ("flush" in cmd or "replace" in cmd):
            assert "eth-ext" not in cmd

    # Managed resolv.conf created for ns-wan
    resolv_path = resolv_root / "ns-wan" / "resolv.conf"
    assert resolv_path.is_file()
    resolv_text = resolv_path.read_text(encoding="utf-8")
    assert resolv_text.startswith(MANAGED_RESOLV_HEADER)
    assert "nameserver 8.8.8.8" in resolv_text
    assert "nameserver 1.1.1.1" in resolv_text


def test_wan_internet_idempotent_enable_preserves_initial_ip_forward_and_disable_restores_zero_only_when_changed(
    tmp_path: Path,
) -> None:
    ip_forward_val = {"v": "0"}

    def handler(argv: tuple[str, ...]) -> CommandResult | None:
        if argv == ("ip", "-j", "netns", "list"):
            return CommandResult(argv, 0, json.dumps([{"name": "ns-wan"}]), "", 0.0)
        if argv == ("ip", "-j", "route", "show", "default"):
            return CommandResult(argv, 0, json.dumps([{"dst": "default", "dev": "eth-ext"}]), "", 0.0)
        if argv == ("ip", "-j", "link", "show"):
            return CommandResult(argv, 0, json.dumps([{"ifname": "eth-ext"}]), "", 0.0)
        if argv == ("sysctl", "-n", "net.ipv4.ip_forward"):
            return CommandResult(argv, 0, f"{ip_forward_val['v']}\n", "", 0.0)
        if argv == ("sysctl", "-q", "-w", "net.ipv4.ip_forward=1"):
            ip_forward_val["v"] = "1"
            return CommandResult(argv, 0, "", "", 0.0)
        if "-j" in argv:
            return CommandResult(argv, 0, "[]", "", 0.0)
        return None

    fake = FakeCommandRunner(handler=handler)
    cfg = load_lab_config("physical", work_dir=tmp_path / "case0")
    resolv_root = tmp_path / "resolv0"
    mgr = WanInternetManager(cfg, fake, NetlinkCli(fake), check_root=False, resolv_dir=resolv_root)

    first = mgr.enable()
    second = mgr.enable()
    assert first.previous_ip_forward == 0
    assert second.previous_ip_forward == 0

    mgr.disable()
    assert ("sysctl", "-q", "-w", "net.ipv4.ip_forward=0") in fake.history
    assert not mgr.state_file().exists()
    assert not (resolv_root / "ns-wan" / "resolv.conf").exists()

    # When host already had ip_forward=1, disable() must NOT set ip_forward=0
    ip_forward_val["v"] = "1"
    fake2 = FakeCommandRunner(handler=handler)
    cfg2 = load_lab_config("physical", work_dir=tmp_path / "case1")
    mgr2 = WanInternetManager(cfg2, fake2, NetlinkCli(fake2), check_root=False, resolv_dir=tmp_path / "resolv1")
    st2 = mgr2.enable()
    assert st2.previous_ip_forward == 1
    mgr2.disable()
    assert ("sysctl", "-q", "-w", "net.ipv4.ip_forward=0") not in fake2.history


def test_wan_internet_disable_cleans_orphan_chains_without_state_file_and_preserves_unmanaged_resolv(
    tmp_path: Path,
) -> None:
    def handler(argv: tuple[str, ...]) -> CommandResult | None:
        if argv == ("ip", "-j", "netns", "list"):
            return CommandResult(argv, 0, json.dumps([{"name": "ns-wan"}]), "", 0.0)
        if argv == ("iptables", "-S", "INPUT"):
            return CommandResult(argv, 0, "-P INPUT ACCEPT\n-A INPUT -i v-wan-inet -j NETLAB_WAN_IN\n", "", 0.0)
        if argv == ("iptables", "-S", "FORWARD"):
            return CommandResult(
                argv,
                0,
                "-P FORWARD DROP\n-A FORWARD -i v-wan-inet -j NETLAB_WAN_FWD\n-A FORWARD -o v-wan-inet -j NETLAB_WAN_FWD\n",
                "",
                0.0,
            )
        if argv == ("iptables", "-t", "nat", "-S", "POSTROUTING"):
            return CommandResult(
                argv,
                0,
                "-P POSTROUTING ACCEPT\n-A POSTROUTING -s 100.64.250.0/30 -o eth-old -j NETLAB_WAN_NAT\n",
                "",
                0.0,
            )
        if "-j" in argv:
            return CommandResult(argv, 0, "[]", "", 0.0)
        return None

    fake = FakeCommandRunner(handler=handler)
    cfg = load_lab_config("physical", work_dir=tmp_path)
    resolv_root = tmp_path / "etc_netns"
    custom_resolv = resolv_root / "ns-wan" / "resolv.conf"
    custom_resolv.parent.mkdir(parents=True, exist_ok=True)
    custom_resolv.write_text("# Custom operator resolv.conf\nnameserver 9.9.9.9\n", encoding="utf-8")

    mgr = WanInternetManager(cfg, fake, NetlinkCli(fake), check_root=False, resolv_dir=resolv_root)
    mgr.disable()

    assert ("iptables", "-D", "INPUT", "-i", "v-wan-inet", "-j", "NETLAB_WAN_IN") in fake.history
    assert ("iptables", "-D", "FORWARD", "-i", "v-wan-inet", "-j", "NETLAB_WAN_FWD") in fake.history
    assert ("iptables", "-D", "FORWARD", "-o", "v-wan-inet", "-j", "NETLAB_WAN_FWD") in fake.history
    assert (
        "iptables",
        "-t",
        "nat",
        "-D",
        "POSTROUTING",
        "-s",
        "100.64.250.0/30",
        "-o",
        "eth-old",
        "-j",
        "NETLAB_WAN_NAT",
    ) in fake.history
    assert ("iptables", "-X", "NETLAB_WAN_IN") in fake.history
    assert ("iptables", "-X", "NETLAB_WAN_FWD") in fake.history
    assert ("iptables", "-t", "nat", "-X", "NETLAB_WAN_NAT") in fake.history
    assert ("ip", "link", "del", "dev", WAN_INTERNET_HOST_VETH) in fake.history
    assert custom_resolv.is_file()


def test_wan_internet_rejects_colliding_or_non_default_uplink_and_rolls_back_mid_enable_failure(
    tmp_path: Path,
) -> None:
    def base_handler(argv: tuple[str, ...]) -> CommandResult | None:
        if argv == ("ip", "-j", "netns", "list"):
            return CommandResult(argv, 0, json.dumps([{"name": "ns-wan"}]), "", 0.0)
        if argv == ("ip", "-j", "route", "show", "default"):
            return CommandResult(argv, 0, json.dumps([{"dst": "default", "dev": "eth-ext"}]), "", 0.0)
        if argv == ("ip", "-j", "link", "show"):
            return CommandResult(
                argv,
                0,
                json.dumps([{"ifname": "eth-ext"}, {"ifname": "eth-secondary"}, {"ifname": "enxwan"}, {"ifname": "br-test-wan"}]),
                "",
                0.0,
            )
        if argv == ("sysctl", "-n", "net.ipv4.ip_forward"):
            return CommandResult(argv, 0, "1\n", "", 0.0)
        if "-j" in argv:
            return CommandResult(argv, 0, "[]", "", 0.0)
        return None

    cfg = load_lab_config(
        "physical",
        cli_overrides={"topology.wan_if": "enxwan", "topology.lan_if": "enxlan"},
        work_dir=tmp_path,
    )

    # 1. Colliding bridge/lab NIC rejected before mutation
    fake_bad = FakeCommandRunner(handler=base_handler)
    mgr_bad = WanInternetManager(cfg, fake_bad, NetlinkCli(fake_bad), check_root=False, resolv_dir=tmp_path / "r1")
    with pytest.raises(SafetyError):
        mgr_bad.enable(uplink_if="br-test-wan")
    with pytest.raises(SafetyError):
        mgr_bad.enable(uplink_if="enxwan")
    # 2. Secondary interface without default route rejected before mutation
    with pytest.raises(ConfigError, match="default route"):
        mgr_bad.enable(uplink_if="eth-secondary")
    assert not any(cmd[:2] == ("ip", "link") and "add" in cmd for cmd in fake_bad.history)

    # 3. Mid-enable iptables failure rolls back veth and does not leave state/resolv
    def fail_handler(argv: tuple[str, ...]) -> CommandResult | None:
        if argv[:3] == ("iptables", "-t", "nat") and "MASQUERADE" in argv:
            return CommandResult(argv, 1, "", "simulated nat failure", 0.0)
        return base_handler(argv)

    fake_fail = FakeCommandRunner(handler=fail_handler)
    resolv_root = tmp_path / "r_fail"
    mgr_fail = WanInternetManager(cfg, fake_fail, NetlinkCli(fake_fail), check_root=False, resolv_dir=resolv_root)
    with pytest.raises(CommandError, match="simulated nat failure"):
        mgr_fail.enable()
    assert ("ip", "link", "del", "dev", WAN_INTERNET_HOST_VETH) in fake_fail.history
    assert not mgr_fail.state_file().exists()
    assert not (resolv_root / "ns-wan" / "resolv.conf").exists()


def test_wan_internet_dry_run_has_zero_side_effects_and_status_is_non_root(tmp_path: Path) -> None:
    cfg = load_lab_config("physical", work_dir=tmp_path)
    dry_logs: list[str] = []
    dry = DryRunRunner(logger=dry_logs.append)
    resolv_root = tmp_path / "dry_resolv"
    mgr_dry = WanInternetManager(cfg, dry, NetlinkCli(dry), check_root=True, resolv_dir=resolv_root)

    st_dry = mgr_dry.enable(uplink_if="eth-ext")
    assert st_dry.uplink_if == "eth-ext"
    assert not mgr_dry.state_file().exists()
    assert not (resolv_root / "ns-wan" / "resolv.conf").exists()
    assert any("v-wan-inet" in line for line in dry_logs)

    mgr_dry.disable()
    assert not mgr_dry.state_file().exists()

    # Non-root status() works with check_root=True
    def status_handler(argv: tuple[str, ...]) -> CommandResult | None:
        if argv == ("ip", "-j", "link", "show"):
            return CommandResult(argv, 0, "[]", "", 0.0)
        if argv == ("ip", "-j", "netns", "list"):
            return CommandResult(argv, 0, "[]", "", 0.0)
        return None

    fake = FakeCommandRunner(handler=status_handler)
    mgr_ro = WanInternetManager(cfg, fake, NetlinkCli(fake), check_root=True, resolv_dir=resolv_root)
    snap = mgr_ro.status()
    assert snap["schema_version"] == 1
    assert snap["active"] is False
    assert snap["transit_cidr"] == "100.64.250.0/30"
    assert snap["block_private"] is True


def test_wan_internet_status_reports_active_for_non_root_when_netns_exec_fails(tmp_path: Path) -> None:
    from netlab.infra.wan_internet import WanInternetState, save_wan_internet_state

    def non_root_handler(argv: tuple[str, ...]) -> CommandResult | None:
        if argv == ("ip", "-j", "link", "show"):
            return CommandResult(argv, 0, json.dumps([{"ifname": WAN_INTERNET_HOST_VETH}]), "", 0.0)
        if argv == ("ip", "-j", "netns", "list"):
            return CommandResult(argv, 0, json.dumps([{"name": "ns-wan"}]), "", 0.0)
        if argv[:4] == ("ip", "netns", "exec", "ns-wan"):
            return CommandResult(argv, 1, "", "Operation not permitted", 0.0)
        return None

    cfg = load_lab_config("physical", work_dir=tmp_path)
    save_wan_internet_state(
        cfg.paths.state_dir / "wan-internet.json",
        WanInternetState(
            schema_version=1,
            active=True,
            uplink_if="eth-ext",
            transit_cidr="100.64.250.0/30",
            host_ip="100.64.250.1",
            ns_ip="100.64.250.2",
            block_private=True,
            upstream_dns=("8.8.8.8", "1.1.1.1"),
            previous_ip_forward=1,
            updated_at="2026-12-10T00:00:00+00:00",
        ),
    )

    fake = FakeCommandRunner(handler=non_root_handler)
    mgr = WanInternetManager(
        cfg,
        fake,
        NetlinkCli(fake),
        check_root=True,
        resolv_dir=tmp_path / "r_ro",
        euid_fn=lambda: 1000,
    )
    snap = mgr.status()
    assert snap["active"] is True
    assert snap["uplink_if"] == "eth-ext"


def test_wan_internet_failed_reenable_clears_stale_state_and_managed_resolv(tmp_path: Path) -> None:
    should_fail = {"flag": False}

    def handler(argv: tuple[str, ...]) -> CommandResult | None:
        if argv == ("ip", "-j", "netns", "list"):
            return CommandResult(argv, 0, json.dumps([{"name": "ns-wan"}]), "", 0.0)
        if argv == ("ip", "-j", "route", "show", "default"):
            return CommandResult(argv, 0, json.dumps([{"dst": "default", "dev": "eth-ext"}]), "", 0.0)
        if argv == ("ip", "-j", "link", "show"):
            return CommandResult(argv, 0, json.dumps([{"ifname": "eth-ext"}]), "", 0.0)
        if argv == ("sysctl", "-n", "net.ipv4.ip_forward"):
            return CommandResult(argv, 0, "1\n", "", 0.0)
        if should_fail["flag"] and argv[:3] == ("iptables", "-t", "nat") and "MASQUERADE" in argv:
            return CommandResult(argv, 1, "", "simulated re-enable failure", 0.0)
        if "-j" in argv:
            return CommandResult(argv, 0, "[]", "", 0.0)
        return None

    fake = FakeCommandRunner(handler=handler)
    cfg = load_lab_config("physical", work_dir=tmp_path)
    resolv_root = tmp_path / "r_reenable"
    mgr = WanInternetManager(cfg, fake, NetlinkCli(fake), check_root=False, resolv_dir=resolv_root)

    mgr.enable()
    assert mgr.state_file().is_file()
    assert (resolv_root / "ns-wan" / "resolv.conf").is_file()

    should_fail["flag"] = True
    with pytest.raises(CommandError, match="simulated re-enable failure"):
        mgr.enable()
    assert not mgr.state_file().exists()
    assert not (resolv_root / "ns-wan" / "resolv.conf").exists()


def test_wan_internet_derive_endpoints_is_o1_and_ipv6_only_host_reports_clear_no_ipv4_error(
    tmp_path: Path,
) -> None:
    from netlab.exceptions import NetlabError
    from netlab.infra.wan_internet import _derive_transit_endpoints

    assert _derive_transit_endpoints("10.0.0.0/8") == ("10.0.0.0/8", "10.0.0.1", "10.0.0.2", 8)

    def v6_only_handler(argv: tuple[str, ...]) -> CommandResult | None:
        if argv == ("ip", "-j", "route", "show", "default"):
            return CommandResult(argv, 0, "[]", "", 0.0)
        if argv == ("ip", "-j", "-6", "route", "show", "default"):
            return CommandResult(argv, 0, json.dumps([{"dst": "default", "dev": "eth6"}]), "", 0.0)
        if argv == ("ip", "-j", "link", "show"):
            return CommandResult(argv, 0, json.dumps([{"ifname": "eth6"}]), "", 0.0)
        if "-j" in argv:
            return CommandResult(argv, 0, "[]", "", 0.0)
        return None

    fake = FakeCommandRunner(handler=v6_only_handler)
    cfg = load_lab_config("physical", work_dir=tmp_path)
    mgr = WanInternetManager(cfg, fake, NetlinkCli(fake), check_root=False)
    with pytest.raises(NetlabError, match="no host IPv4 default-route interface detected"):
        mgr.resolve_uplink_interface()
