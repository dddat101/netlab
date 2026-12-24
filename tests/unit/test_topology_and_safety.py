"""Offline unit tests for NetlinkCli, SafetyGuard, and TopologyManager."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from netlab.config import load_lab_config
from netlab.exceptions import CommandError, PrivilegeError, SafetyError
from netlab.infra import NetlinkCli, SafetyGuard, TopologyManager, load_topology_state
from netlab.runner import CommandResult, FakeCommandRunner


pytestmark = pytest.mark.unit


@pytest.mark.parametrize("bad_field", ["topology.wan_if", "topology.lan_if", "topology.stb_if"])
def test_safety_guard_blocks_default_route_interface_before_mutation(
    tmp_path: Path,
    bad_field: str,
) -> None:
    def handler(argv: tuple[str, ...]) -> CommandResult | None:
        if argv == ("ip", "-j", "route", "show", "default"):
            return CommandResult(
                argv=argv,
                returncode=0,
                stdout=json.dumps([{"dst": "default", "gateway": "192.168.100.1", "dev": "eno1"}]),
                stderr="",
                duration_s=0.0,
            )
        return None

    fake = FakeCommandRunner(handler=handler)
    overrides: dict[str, object] = {
        "topology.wan_if": "eth-wan-safe",
        "topology.lan_if": "eth-lan-safe",
        bad_field: "eno1",
    }
    cfg = load_lab_config("physical", cli_overrides=overrides, work_dir=tmp_path)
    mgr = TopologyManager(cfg, fake, check_root=False)

    with pytest.raises(SafetyError, match="eno1"):
        mgr.setup()

    mutating = [
        cmd
        for cmd in fake.history
        if (cmd[:2] == ("ip", "link") and "add" in cmd) or cmd[0] == "nmcli"
    ]
    assert mutating == []


def test_safety_guard_blocks_default_route_in_coex_lan2(tmp_path: Path) -> None:
    def handler(argv: tuple[str, ...]) -> CommandResult | None:
        if argv == ("ip", "-j", "route", "show", "default"):
            return CommandResult(
                argv=argv,
                returncode=0,
                stdout=json.dumps([{"dst": "default", "dev": "eno1"}]),
                stderr="",
                duration_s=0.0,
            )
        return None

    fake = FakeCommandRunner(handler=handler)
    cfg = load_lab_config(
        "coex",
        cli_overrides={"topology.lan_if": "enx1", "topology.lan2_if": "eno1"},
        work_dir=tmp_path,
    )
    with pytest.raises(SafetyError, match="eno1"):
        TopologyManager(cfg, fake, check_root=False).setup()


def test_topology_setup_rolls_back_in_lifo_order_on_mid_setup_failure(tmp_path: Path) -> None:
    def handler(argv: tuple[str, ...]) -> CommandResult | None:
        if argv == ("ip", "-j", "netns", "list"):
            return CommandResult(argv=argv, returncode=0, stdout="[]", stderr="", duration_s=0.0)
        if argv[:4] == ("ip", "link", "add", "veth-dut-stb"):
            return CommandResult(argv=argv, returncode=1, stdout="", stderr="simulated veth failure", duration_s=0.0)
        return None

    fake = FakeCommandRunner(handler=handler)
    cfg = load_lab_config("virtual", work_dir=tmp_path)
    mgr = TopologyManager(cfg, fake, check_root=False)

    with pytest.raises(CommandError, match="simulated veth failure"):
        mgr.setup()

    del_ns_cmds = [cmd for cmd in fake.history if cmd[:3] == ("ip", "netns", "del")]
    assert len(del_ns_cmds) >= 2
    assert not cfg.paths.topology_state_file.exists()


def test_topology_virtual_physical_and_coex_wire_expected_namespaces_and_state(tmp_path: Path) -> None:
    # 1. Virtual
    fake_v = FakeCommandRunner(
        handler=lambda argv: CommandResult(argv, 0, "[]", "", 0.0) if "-j" in argv else None
    )
    cfg_v = load_lab_config("virtual", work_dir=tmp_path / "virt")
    state_v = TopologyManager(cfg_v, fake_v, check_root=False).setup()
    assert state_v.schema_version == 1
    assert state_v.mode == "virtual"
    assert len(state_v.namespaces) == 9
    assert "ns-dut" in state_v.namespaces
    assert any("MASQUERADE" in cmd for cmd in fake_v.history)
    assert any("tbf" in cmd and "100mbit" in cmd for cmd in fake_v.history)
    loaded = load_topology_state(cfg_v.paths.topology_state_file)
    assert loaded is not None and loaded.mode == "virtual" and loaded.active is True

    # 2. Physical
    wan_started: list[str] = []
    dhcp_started: list[str] = []

    class _StubWan:
        def start(self, backend: str | None = None, *, internet_enable: bool | None = None) -> None:
            wan_started.append(backend or "auto")

        def stop(self) -> None:
            pass

    class _StubDhcp:
        def start(self, target: str = "all") -> None:
            dhcp_started.append(target)

        def release(self, target: str = "all") -> None:
            pass

        def stop(self, target: str = "all") -> None:
            pass

    def phys_handler(argv: tuple[str, ...]) -> CommandResult | None:
        if argv == ("ip", "-j", "route", "show", "default"):
            return CommandResult(argv, 0, json.dumps([{"dst": "default", "dev": "wlp0"}]), "", 0.0)
        if argv == ("ip", "-j", "link", "show"):
            return CommandResult(
                argv,
                0,
                json.dumps([{"ifname": "enxwan"}, {"ifname": "enxlan"}, {"ifname": "enxstb"}]),
                "",
                0.0,
            )
        if "-j" in argv:
            return CommandResult(argv, 0, "[]", "", 0.0)
        return None

    fake_p = FakeCommandRunner(handler=phys_handler)
    cfg_p = load_lab_config(
        "physical",
        cli_overrides={"topology.wan_if": "enxwan", "topology.lan_if": "enxlan", "topology.stb_if": "enxstb"},
        work_dir=tmp_path / "phys",
    )
    state_p = TopologyManager(
        cfg_p, fake_p, wan_manager=_StubWan(), dhcp_manager=_StubDhcp(), check_root=False
    ).setup()
    assert state_p.mode == "physical"
    assert "br-test-wan" in state_p.bridges and "br-test-lan" in state_p.bridges
    assert any(cmd == ("ip", "link", "set", "dev", "enxstb", "master", "br-test-lan") for cmd in fake_p.history)
    assert wan_started == ["auto"]
    assert dhcp_started == ["all"]

    # 3. Coex
    fake_c = FakeCommandRunner(handler=phys_handler)
    cfg_c = load_lab_config(
        "coex",
        cli_overrides={"topology.lan_if": "enxlan", "topology.lan2_if": "enxstb"},
        work_dir=tmp_path / "coex",
    )
    state_c = TopologyManager(cfg_c, fake_c, dhcp_manager=_StubDhcp(), check_root=False).setup()
    assert state_c.mode == "coex"
    assert state_c.namespaces == ("ns-pc", "ns-pc2")
    assert state_c.bridges == ("br-test-lan", "br-test-lan2")
    assert ("sysctl", "-q", "-w", "net.ipv6.conf.br-test-lan.accept_ra=0") in fake_c.history
    assert ("sysctl", "-q", "-w", "net.ipv6.conf.br-test-lan2.accept_ra=0") in fake_c.history


def test_cleanup_restores_nics_deletes_vlans_and_non_root_purge_works(tmp_path: Path) -> None:
    cfg = load_lab_config(
        "physical",
        cli_overrides={
            "topology.wan_if": "enxwan",
            "topology.lan_if": "enxlan",
            "topology.vlan_trunk_if": "eth9",
        },
        work_dir=tmp_path,
    )
    cfg.paths.ensure_dirs()
    (cfg.paths.log_dir / "old.log").write_text("x", encoding="utf-8")
    cfg.paths.topology_state_file.write_text('{"schema_version": 1, "active": true}', encoding="utf-8")

    # Non-root purge_data never calls require_root and keeps topology.json
    fake = FakeCommandRunner(
        handler=lambda argv: CommandResult(
            argv,
            0,
            json.dumps([{"ifname": "enxwan"}, {"ifname": "enxlan"}]) if argv == ("ip", "-j", "link", "show") else "[]",
            "",
            0.0,
        )
        if "-j" in argv
        else None
    )
    mgr = TopologyManager(cfg, fake, check_root=True)
    mgr.purge_data(logs=True)
    assert not (cfg.paths.log_dir / "old.log").exists()
    assert cfg.paths.topology_state_file.exists()

    # Non-root cleanup raises PrivilegeError when check_root=True (assuming test runs non-root)
    if SafetyGuard(NetlinkCli(fake)).is_root() is False:
        with pytest.raises(PrivilegeError):
            mgr.cleanup()

    # Root-allowed cleanup restores NICs and removes VLAN sub-interfaces defensively
    mgr_root = TopologyManager(cfg, fake, check_root=False)
    mgr_root.cleanup(restore_interfaces=True)
    assert any(cmd == ("ip", "link", "del", "dev", "eth9.10") for cmd in fake.history)
    assert any(cmd == ("nmcli", "dev", "set", "enxwan", "managed", "yes") for cmd in fake.history)
    assert not cfg.paths.topology_state_file.exists()


def test_topology_setup_rolls_back_on_keyboard_interrupt_and_stops_wan_dhcp_daemons(tmp_path: Path) -> None:
    cfg = load_lab_config(
        "physical",
        cli_overrides={
            "topology.wan_if": "enxwan",
            "topology.lan_if": "enxlan",
            "wan.dhcp_enable": True,
            "lan.dhcp_client": True,
        },
        work_dir=tmp_path,
    )
    events: list[str] = []

    class _StubWan:
        def start(self, backend: str | None = None, *, internet_enable: bool | None = None) -> object:
            events.append("wan.start")
            return type("S", (), {"warnings": ["degraded warning"]})()

        def stop(self) -> None:
            events.append("wan.stop")

    class _StubDhcp:
        def start(self, target: str = "all") -> list[str]:
            events.append("dhcp.start")
            raise KeyboardInterrupt()

        def release(self, target: str = "all") -> None:
            events.append("dhcp.release")

        def stop(self, target: str = "all") -> None:
            events.append("dhcp.stop")

    def handler(argv: tuple[str, ...]) -> CommandResult | None:
        if argv == ("ip", "-j", "route", "show", "default"):
            return CommandResult(argv, 0, json.dumps([{"dev": "eno1"}]), "", 0.0)
        if argv == ("ip", "-j", "link", "show"):
            return CommandResult(argv, 0, json.dumps([{"ifname": "enxwan"}, {"ifname": "enxlan"}]), "", 0.0)
        if "-j" in argv:
            return CommandResult(argv, 0, "[]", "", 0.0)
        return None

    fake = FakeCommandRunner(handler=handler)
    mgr = TopologyManager(cfg, fake, wan_manager=_StubWan(), dhcp_manager=_StubDhcp(), check_root=False)
    with pytest.raises(KeyboardInterrupt):
        mgr.setup()

    assert "wan.stop" in events
    assert "dhcp.stop" in events
    assert any(cmd[:3] == ("ip", "netns", "del") for cmd in fake.history)


def test_purge_data_raises_privilege_error_on_permission_denied(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = load_lab_config("virtual", work_dir=tmp_path)
    cfg.paths.ensure_dirs()
    locked = cfg.paths.log_dir / "root_owned.log"
    locked.write_text("data", encoding="utf-8")

    orig_unlink = Path.unlink

    def _deny_unlink(self: Path, *args: object, **kwargs: object) -> None:
        if self == locked:
            raise PermissionError("Operation not permitted")
        orig_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", _deny_unlink)
    mgr = TopologyManager(cfg, FakeCommandRunner(), check_root=True)
    with pytest.raises(PrivilegeError, match="Permission denied"):
        mgr.purge_data(logs=True)


def test_safety_guard_detects_ecmp_multipath_and_ipv6_default_routes_and_protects_cleanup_down(
    tmp_path: Path,
) -> None:
    def handler(argv: tuple[str, ...]) -> CommandResult | None:
        if argv == ("ip", "-j", "-4", "route", "show", "default") or argv == ("ip", "-j", "route", "show", "default"):
            return CommandResult(
                argv,
                0,
                json.dumps([{"nexthops": [{"dev": "eno1"}, {"dev": "eno2"}]}]),
                "",
                0.0,
            )
        if argv == ("ip", "-j", "-6", "route", "show", "default"):
            return CommandResult(argv, 0, json.dumps([{"dev": "enp6s0"}]), "", 0.0)
        if argv == ("ip", "-j", "link", "show"):
            return CommandResult(argv, 0, json.dumps([{"ifname": "eno2"}, {"ifname": "enp6s0"}]), "", 0.0)
        if "-j" in argv:
            return CommandResult(argv, 0, "[]", "", 0.0)
        return None

    fake = FakeCommandRunner(handler=handler)
    guard = SafetyGuard(NetlinkCli(fake))
    with pytest.raises(SafetyError):
        guard.assert_safe_test_interface("eno2")
    with pytest.raises(SafetyError):
        guard.assert_safe_test_interface("enp6s0")

    # cleanup --down must NOT flush/down a host default-route interface
    cfg = load_lab_config(
        "physical",
        cli_overrides={"topology.wan_if": "eno2", "topology.lan_if": "enp6s0"},
        work_dir=tmp_path,
    )
    mgr = TopologyManager(cfg, fake, check_root=False)
    mgr.cleanup(restore_interfaces=False)
    assert not any(cmd == ("ip", "link", "set", "eno2", "down") for cmd in fake.history)
    assert not any(cmd == ("ip", "link", "set", "enp6s0", "down") for cmd in fake.history)


def test_virtual_setup_uses_masked_subnet_route_and_is_idempotent(tmp_path: Path) -> None:
    cfg = load_lab_config("virtual", work_dir=tmp_path)
    created_eth0: set[str] = set()

    def handler(argv: tuple[str, ...]) -> CommandResult | None:
        if len(argv) >= 5 and argv[0] == "ip" and argv[1] == "-n" and "name" in argv and "eth0" in argv:
            created_eth0.add(argv[2])
            return CommandResult(argv, 0, "", "", 0.0)
        if argv[:3] == ("ip", "netns", "exec") and argv[4:7] == ("ip", "-j", "link"):
            ns = argv[3]
            ifaces = [{"ifname": "eth0"}] if ns in created_eth0 else []
            return CommandResult(argv, 0, json.dumps(ifaces), "", 0.0)
        if "-j" in argv:
            return CommandResult(argv, 0, "[]", "", 0.0)
        return None

    fake = FakeCommandRunner(handler=handler)
    mgr = TopologyManager(cfg, fake, check_root=False)
    mgr.setup()
    # Route must use properly masked CIDR 192.168.1.0/24, not 192.168.1.1/24
    assert any("route" in cmd and "192.168.1.0/24" in cmd for cmd in fake.history)
    assert not any("route" in cmd and "192.168.1.1/24" in cmd for cmd in fake.history)

    # Second setup call should skip re-renaming existing eth0 links (idempotent)
    before_len = len(fake.history)
    mgr.setup()
    second_cmds = fake.history[before_len:]
    assert not any("veth-wan" in cmd and "name" in cmd and "eth0" in cmd for cmd in second_cmds)


def test_physical_setup_disables_ipv6_on_wan_bridge_and_veth_and_wires_wan_internet_with_rollback(
    tmp_path: Path,
) -> None:
    def phys_handler(argv: tuple[str, ...]) -> CommandResult | None:
        if argv == ("ip", "-j", "route", "show", "default"):
            return CommandResult(argv, 0, json.dumps([{"dst": "default", "dev": "eth-ext"}]), "", 0.0)
        if argv == ("ip", "-j", "link", "show"):
            return CommandResult(
                argv,
                0,
                json.dumps([{"ifname": "enxwan"}, {"ifname": "enxlan"}, {"ifname": "eth-ext"}]),
                "",
                0.0,
            )
        if "-j" in argv:
            return CommandResult(argv, 0, "[]", "", 0.0)
        return None

    events: list[str] = []
    wan_internet_args: list[bool | None] = []

    class _StubWan:
        def start(self, backend: str | None = None, *, internet_enable: bool | None = None) -> None:
            events.append("wan.start")
            wan_internet_args.append(internet_enable)

        def stop(self) -> None:
            events.append("wan.stop")

    class _StubWanInternet:
        def enable(self, uplink_if: str | None = None) -> None:
            events.append("inet.enable")

        def disable(self) -> None:
            events.append("inet.disable")

    class _FailDhcp:
        def start(self, target: str = "all") -> None:
            events.append("dhcp.start")
            raise KeyboardInterrupt()

        def release(self, target: str = "all") -> None:
            pass

        def stop(self, target: str = "all") -> None:
            events.append("dhcp.stop")

    cfg = load_lab_config(
        "physical",
        cli_overrides={"topology.wan_if": "enxwan", "topology.lan_if": "enxlan"},
        work_dir=tmp_path,
    )

    # 1. Even with wan_internet=False, host br-test-wan and v-wan-h have IPv6 disabled
    fake_off = FakeCommandRunner(handler=phys_handler)
    TopologyManager(
        cfg,
        fake_off,
        wan_manager=_StubWan(),
        wan_internet_manager=_StubWanInternet(),
        check_root=False,
    ).setup(wan_internet=False)
    assert ("sysctl", "-q", "-w", "net.ipv6.conf.br-test-wan.disable_ipv6=1") in fake_off.history
    assert ("sysctl", "-q", "-w", "net.ipv6.conf.v-wan-h.disable_ipv6=1") in fake_off.history
    accept_ra_cmd = ("sysctl", "-q", "-w", "net.ipv6.conf.br-test-lan.accept_ra=0")
    attach_lan_cmd = ("ip", "link", "set", "dev", "enxlan", "master", "br-test-lan")
    assert accept_ra_cmd in fake_off.history
    assert fake_off.history.index(accept_ra_cmd) < fake_off.history.index(attach_lan_cmd)
    assert "inet.enable" not in events
    assert wan_internet_args == [False]

    # 2. With wan_internet=True, enable() runs before wan.start(internet_enable=True),
    #    and KeyboardInterrupt rolls back inet.disable in LIFO order
    events.clear()
    wan_internet_args.clear()
    fake_on = FakeCommandRunner(handler=phys_handler)
    mgr_on = TopologyManager(
        cfg,
        fake_on,
        wan_manager=_StubWan(),
        dhcp_manager=_FailDhcp(),
        wan_internet_manager=_StubWanInternet(),
        check_root=False,
    )
    with pytest.raises(KeyboardInterrupt):
        mgr_on.setup(wan_internet=True)
    assert events.index("inet.enable") < events.index("wan.start")
    assert wan_internet_args == [True]
    assert "inet.disable" in events

    # 3. cleanup() always invokes wan_internet_manager.disable() and deletes v-wan-inet
    events.clear()
    mgr_on.cleanup(restore_interfaces=True)
    assert "inet.disable" in events
    assert ("ip", "link", "del", "dev", "v-wan-inet") in fake_on.history


def test_virtual_setup_supports_wan_internet_opt_in(tmp_path: Path) -> None:
    events: list[str] = []

    class _StubWanInternet:
        def enable(self, uplink_if: str | None = None) -> None:
            events.append("inet.enable")

        def disable(self) -> None:
            events.append("inet.disable")

    fake = FakeCommandRunner(
        handler=lambda argv: CommandResult(argv, 0, "[]", "", 0.0) if "-j" in argv else None
    )
    cfg = load_lab_config("virtual", work_dir=tmp_path)
    TopologyManager(cfg, fake, wan_internet_manager=_StubWanInternet(), check_root=False).setup(
        mode="virtual",
        wan_internet=True,
    )
    assert events == ["inet.enable"]


def test_physical_setup_prevalidates_wan_internet_uplink_before_mutating_nics_and_coex_rejects_wan_internet(
    tmp_path: Path,
) -> None:
    from netlab.exceptions import ConfigError
    from netlab.infra import WanInternetManager

    def handler(argv: tuple[str, ...]) -> CommandResult | None:
        if argv == ("ip", "-j", "route", "show", "default"):
            return CommandResult(argv, 0, json.dumps([{"dst": "default", "dev": "eth-ext"}]), "", 0.0)
        if argv == ("ip", "-j", "link", "show"):
            return CommandResult(
                argv,
                0,
                json.dumps([{"ifname": "eth-ext"}, {"ifname": "eth-nodf"}, {"ifname": "enxwan"}, {"ifname": "enxlan"}]),
                "",
                0.0,
            )
        if "-j" in argv:
            return CommandResult(argv, 0, "[]", "", 0.0)
        return None

    fake = FakeCommandRunner(handler=handler)
    cfg_phys = load_lab_config(
        "physical",
        cli_overrides={
            "topology.wan_if": "enxwan",
            "topology.lan_if": "enxlan",
            "wan.internet_enable": True,
            "wan.internet_uplink_if": "eth-nodf",
        },
        work_dir=tmp_path / "phys",
    )
    inet_mgr = WanInternetManager(cfg_phys, fake, NetlinkCli(fake), check_root=False)
    with pytest.raises(ConfigError, match="default route"):
        TopologyManager(cfg_phys, fake, wan_internet_manager=inet_mgr, check_root=False).setup()
    # No bridge creation or nmcli NIC detachment occurred before uplink validation failed
    assert not any(cmd[0] == "nmcli" or (cmd[:2] == ("ip", "link") and "add" in cmd) for cmd in fake.history)

    # Explicit wan_internet=True in coex mode must raise ConfigError
    fake_coex = FakeCommandRunner(handler=handler)
    cfg_coex = load_lab_config(
        "coex",
        cli_overrides={"topology.lan_if": "enxwan", "topology.lan2_if": "enxlan"},
        work_dir=tmp_path / "coex",
    )
    with pytest.raises(ConfigError, match="coex"):
        TopologyManager(cfg_coex, fake_coex, check_root=False).setup(mode="coex", wan_internet=True)


def test_setup_cwmp_auto_start_profile_cli_override_rollback_and_coex_rejection(tmp_path: Path) -> None:
    from netlab.exceptions import ConfigError

    events: list[tuple[str, object]] = []

    class _StubWan:
        def start(self, backend: str | None = None, *, internet_enable: bool | None = None) -> None:
            events.append(("wan.start", backend))

        def stop(self) -> None:
            events.append(("wan.stop", None))

    class _StubCwmp:
        def up(
            self,
            *,
            backend: str | None = None,
            mode: str = "auto",
            target_ns: str = "",
            target_bridge: str = "",
        ) -> object:
            events.append(("cwmp.up", (backend, mode, target_ns)))
            return None

        def down(self, *, backend: str | None = None) -> None:
            events.append(("cwmp.down", backend))

        def teardown_if_active(self) -> None:
            events.append(("cwmp.teardown", None))

    class _FailDhcp:
        def start(self, target: str = "all") -> None:
            raise KeyboardInterrupt

        def release(self, target: str = "all") -> None:
            return None

        def stop(self, target: str = "all") -> None:
            return None

    def phys_handler(argv: tuple[str, ...]) -> CommandResult | None:
        if argv == ("ip", "-j", "route", "show", "default"):
            return CommandResult(argv, 0, json.dumps([{"dst": "default", "dev": "eth-ext"}]), "", 0.0)
        if argv == ("ip", "-j", "link", "show"):
            return CommandResult(
                argv,
                0,
                json.dumps([{"ifname": "eth-ext"}, {"ifname": "enxwan"}, {"ifname": "enxlan"}]),
                "",
                0.0,
            )
        if "-j" in argv:
            return CommandResult(argv, 0, "[]", "", 0.0)
        return None

    # 1. Profile cwmp.enable=True starts CWMP in physical setup after wan.start, rolls back on failure
    cfg_on = load_lab_config(
        "physical",
        cli_overrides={
            "topology.wan_if": "enxwan",
            "topology.lan_if": "enxlan",
            "cwmp.enable": True,
            "cwmp.backend": "genieacs",
            "cwmp.mode": "netns",
        },
        work_dir=tmp_path / "on",
    )
    fake_on = FakeCommandRunner(handler=phys_handler)
    with pytest.raises(KeyboardInterrupt):
        TopologyManager(
            cfg_on,
            fake_on,
            wan_manager=_StubWan(),
            dhcp_manager=_FailDhcp(),
            cwmp_manager=_StubCwmp(),
            check_root=False,
        ).setup()
    assert events.index(("wan.start", "auto")) < events.index(("cwmp.up", ("genieacs", "netns", "ns-wan")))
    assert ("cwmp.down", "genieacs") in events

    # 2. Explicit cwmp=False overrides profile cwmp.enable=True
    events.clear()
    TopologyManager(
        cfg_on,
        FakeCommandRunner(handler=phys_handler),
        wan_manager=_StubWan(),
        cwmp_manager=_StubCwmp(),
        check_root=False,
    ).setup(cwmp=False)
    assert not any(name == "cwmp.up" for name, _ in events)

    # 3. Virtual mode honors cwmp=True and host mode passes empty target_ns
    events.clear()
    cfg_virt = load_lab_config("virtual", work_dir=tmp_path / "virt")
    TopologyManager(
        cfg_virt,
        FakeCommandRunner(handler=phys_handler),
        cwmp_manager=_StubCwmp(),
        check_root=False,
    ).setup(mode="virtual", cwmp=True, cwmp_mode="host")
    assert events == [("cwmp.up", ("mock", "host", ""))]

    # 4. Invalid cwmp_mode and coex + cwmp=True raise ConfigError
    with pytest.raises(ConfigError, match="Invalid cwmp.mode"):
        TopologyManager(cfg_virt, FakeCommandRunner(handler=phys_handler), check_root=False).setup(
            cwmp=True, cwmp_mode="invalid"
        )
    cfg_coex = load_lab_config(
        "coex",
        cli_overrides={"topology.lan_if": "enxwan", "topology.lan2_if": "enxlan"},
        work_dir=tmp_path / "coex",
    )
    with pytest.raises(ConfigError, match="coex"):
        TopologyManager(cfg_coex, FakeCommandRunner(handler=phys_handler), check_root=False).setup(
            mode="coex", cwmp=True
        )


def test_physical_and_coex_setup_restart_stale_dhcp_clients_before_start(tmp_path: Path) -> None:
    calls: list[tuple[str, str]] = []

    class _StubDhcp:
        def start(self, target: str = "all") -> None:
            calls.append(("start", target))

        def release(self, target: str = "all") -> None:
            calls.append(("release", target))

        def stop(self, target: str = "all") -> None:
            calls.append(("stop", target))

    def handler(argv: tuple[str, ...]) -> CommandResult | None:
        if argv == ("ip", "-j", "route", "show", "default"):
            return CommandResult(argv, 0, json.dumps([{"dst": "default", "dev": "eth-ext"}]), "", 0.0)
        if argv == ("ip", "-j", "link", "show"):
            return CommandResult(
                argv,
                0,
                json.dumps([{"ifname": "eth-ext"}, {"ifname": "enxwan"}, {"ifname": "enxlan"}]),
                "",
                0.0,
            )
        if "-j" in argv:
            return CommandResult(argv, 0, "[]", "", 0.0)
        return None

    cfg_phys = load_lab_config(
        "physical",
        cli_overrides={"topology.wan_if": "enxwan", "topology.lan_if": "enxlan", "cwmp.enable": False},
        work_dir=tmp_path / "phys",
    )
    TopologyManager(
        cfg_phys,
        FakeCommandRunner(handler=handler),
        dhcp_manager=_StubDhcp(),
        check_root=False,
    ).setup()
    assert calls == [("stop", "all"), ("start", "all")]

    calls.clear()
    cfg_coex = load_lab_config(
        "coex",
        cli_overrides={"topology.lan_if": "enxwan", "topology.lan2_if": "enxlan", "cwmp.enable": False},
        work_dir=tmp_path / "coex",
    )
    TopologyManager(
        cfg_coex,
        FakeCommandRunner(handler=handler),
        dhcp_manager=_StubDhcp(),
        check_root=False,
    ).setup(mode="coex", lan_dhcp=True)
    assert calls == [("stop", "ns-pc"), ("start", "ns-pc"), ("stop", "ns-pc2"), ("start", "ns-pc2")]
