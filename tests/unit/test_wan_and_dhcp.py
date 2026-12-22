"""Offline unit tests for WanServiceManager and LanDhcpManager."""

from __future__ import annotations

import json
import os
import signal
from pathlib import Path

import pytest

from netlab.config import load_lab_config
from netlab.infra import NetlinkCli
from netlab.infra.dhcp_client import LanDhcpManager
from netlab.infra.wan import WanServiceManager
from netlab.runner import CommandResult, FakeCommandRunner, ProcessSupervisor


pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("v6_mode", "expected_flags"),
    [
        ("dual-stack", ("on", "on", "on")),
        ("slaac", ("off", "off", "on")),
        ("stateless", ("off", "on", "on")),
        ("stateful", ("on", "on", "off")),
        ("stateful-pd", ("on", "on", "off")),
        ("pd-only", ("off", "on", "on")),
        ("ds-lite", ("on", "on", "off")),
    ],
)
def test_wan_radvd_flags_and_ds_lite_aftr_rendering(
    tmp_path: Path,
    v6_mode: str,
    expected_flags: tuple[str, str, str],
) -> None:
    cfg = load_lab_config(
        "physical",
        cli_overrides={"wan.ipv6_mode": v6_mode, "wan.aftr_name": "aftr.lab.test"},
        work_dir=tmp_path,
    )
    cfg.paths.ensure_dirs()
    fake = FakeCommandRunner()
    mgr = WanServiceManager(
        cfg,
        fake,
        ProcessSupervisor(fake, state_dir=cfg.paths.state_dir),
        NetlinkCli(fake),
        check_root=False,
    )
    radvd_dst = mgr.render_template("radvd.conf.in", "eth0", cfg.paths.state_dir / "radvd.conf")
    text = radvd_dst.read_text(encoding="utf-8")
    assert f"AdvManagedFlag {expected_flags[0]};" in text
    assert f"AdvOtherConfigFlag {expected_flags[1]};" in text
    assert f"AdvAutonomous {expected_flags[2]};" in text

    kea6_dst = mgr.render_template("kea-dhcp6.conf.in", "eth0", cfg.paths.state_dir / "kea-dhcp6.conf")
    kea6_text = kea6_dst.read_text(encoding="utf-8")
    assert '"aftr.lab.test"' in kea6_text
    assert '"netlab.test"' in kea6_text


def test_wan_auto_falls_back_to_dnsmasq_with_ia_pd_warning_when_kea_unavailable(tmp_path: Path) -> None:
    cfg = load_lab_config("physical", work_dir=tmp_path)
    cfg.paths.ensure_dirs()
    spawned: list[tuple[str, tuple[str, ...]]] = []

    def handler(argv: tuple[str, ...]) -> CommandResult | None:
        if argv == ("ip", "-j", "netns", "list"):
            return CommandResult(argv, 0, json.dumps([{"name": "ns-wan"}]), "", 0.0)
        if argv == ("ip", "netns", "exec", "ns-wan", "ip", "-j", "link", "show"):
            return CommandResult(argv, 0, json.dumps([{"ifname": "eth0"}]), "", 0.0)
        if "ss" in argv and "sport = :53" in argv:
            return CommandResult(argv, 0, "UNCONN 0 0 10.10.0.1:53 0.0.0.0:*\n", "", 0.0)
        if "ss" in argv and "sport = :69" in argv:
            return CommandResult(argv, 0, "UNCONN 0 0 10.10.0.1:69 0.0.0.0:*\n", "", 0.0)
        return None

    fake = FakeCommandRunner(handler=handler)
    sup = ProcessSupervisor(fake, state_dir=cfg.paths.state_dir)

    def fake_spawn(job_id: str, argv: list[str], **kwargs: object) -> object:
        spawned.append((job_id, tuple(argv)))
        pidfile = kwargs.get("pidfile")
        if isinstance(pidfile, Path):
            pidfile.write_text(f"{os.getpid()}\n", encoding="utf-8")
        return None

    sup.spawn = fake_spawn  # type: ignore[method-assign]

    which_map = {"dnsmasq": "/usr/sbin/dnsmasq"}
    mgr = WanServiceManager(
        cfg,
        fake,
        sup,
        NetlinkCli(fake),
        which_fn=lambda name: which_map.get(name),
        check_root=False,
    )
    status = mgr.start("auto")

    assert any(job == "dnsmasq-wan" for job, _ in spawned)
    assert any("IA_PD" in w for w in status.warnings)


def test_wan_local_dns_generates_netlab_test_and_invalid_nxdomain_and_polls_port_53(
    tmp_path: Path,
) -> None:
    cfg = load_lab_config("physical", work_dir=tmp_path)
    cfg.paths.ensure_dirs()

    def handler(argv: tuple[str, ...]) -> CommandResult | None:
        if argv == ("ip", "-j", "netns", "list"):
            return CommandResult(argv, 0, json.dumps([{"name": "ns-wan"}]), "", 0.0)
        if argv == ("ip", "netns", "exec", "ns-wan", "ip", "-j", "link", "show"):
            return CommandResult(argv, 0, json.dumps([{"ifname": "eth0"}]), "", 0.0)
        if "ss" in argv and "sport = :53" in argv:
            return CommandResult(argv, 0, "UNCONN 0 0 10.10.0.1:53 0.0.0.0:*\n", "", 0.0)
        if "ss" in argv and "sport = :69" in argv:
            return CommandResult(argv, 0, "UNCONN 0 0 10.10.0.1:69 0.0.0.0:*\n", "", 0.0)
        return None

    fake = FakeCommandRunner(handler=handler)
    sup = ProcessSupervisor(fake, state_dir=cfg.paths.state_dir)

    def fake_spawn(job_id: str, argv: list[str], **kwargs: object) -> object:
        pidfile = kwargs.get("pidfile")
        if isinstance(pidfile, Path):
            pidfile.write_text(f"{os.getpid()}\n", encoding="utf-8")
        return None

    sup.spawn = fake_spawn  # type: ignore[method-assign]
    mgr = WanServiceManager(
        cfg,
        fake,
        sup,
        NetlinkCli(fake),
        which_fn=lambda name: f"/usr/sbin/{name}",
        check_root=False,
    )
    mgr.start("dnsmasq")
    dns_conf = (cfg.paths.state_dir / "dnsmasq-dns.conf").read_text(encoding="utf-8")
    assert "port=53" in dns_conf
    assert "local=/netlab.test/" in dns_conf
    assert "local=/invalid/" in dns_conf
    assert "host-record=netlab.test,10.10.0.1,2001:db8:10::1" in dns_conf
    assert any("sport = :53" in cmd for cmd in fake.history)


def test_lan_dhcp_generates_udhcpc_hook_falls_back_to_dhclient_and_signals_renew_release(
    tmp_path: Path,
) -> None:
    cfg = load_lab_config("physical", work_dir=tmp_path)
    cfg.paths.ensure_dirs()

    def handler(argv: tuple[str, ...]) -> CommandResult | None:
        if argv == ("ip", "-j", "netns", "list"):
            return CommandResult(argv, 0, json.dumps([{"name": "ns-pc"}, {"name": "ns-stb"}]), "", 0.0)
        if "-j" in argv and "link" in argv:
            return CommandResult(argv, 0, json.dumps([{"ifname": "eth0"}]), "", 0.0)
        return None

    fake = FakeCommandRunner(handler=handler)
    sup = ProcessSupervisor(fake, state_dir=cfg.paths.state_dir)
    spawned: list[tuple[str, tuple[str, ...]]] = []

    def fake_spawn(job_id: str, argv: list[str], **kwargs: object) -> object:
        spawned.append((job_id, tuple(argv)))
        pidfile = kwargs.get("pidfile")
        if isinstance(pidfile, Path):
            pidfile.write_text("424242\n", encoding="utf-8")
        return None

    sup.spawn = fake_spawn  # type: ignore[method-assign]
    sup.is_pidfile_running = lambda p: p.is_file()  # type: ignore[method-assign]
    sup.stop_pidfile = lambda p, grace_s=2.0: (p.unlink(missing_ok=True) or True)  # type: ignore[method-assign]

    # 1. udhcpc path
    mgr_u = LanDhcpManager(
        cfg,
        fake,
        sup,
        NetlinkCli(fake),
        which_fn=lambda name: "/sbin/udhcpc" if name == "udhcpc" else None,
        check_root=False,
    )
    started = mgr_u.start("pc")
    assert started == ["ns-pc"]
    hook = cfg.paths.state_dir / "udhcpc_hook.sh"
    assert hook.is_file() and os.access(hook, os.X_OK)
    assert any("udhcpc" in argv[0] and "-x" in argv and "hostname:LAN-PC-Giga" in argv for _, argv in spawned)

    # Renew & release signals
    signals_sent: list[tuple[int, int]] = []
    mgr_u._kill_fn = lambda pid, sig: signals_sent.append((pid, sig))
    mgr_u.renew("pc")
    assert (424242, signal.SIGUSR1) in signals_sent
    mgr_u.release("pc")
    assert (424242, signal.SIGUSR2) in signals_sent

    # 2. dhclient fallback when udhcpc unavailable
    spawned.clear()
    (cfg.paths.state_dir / "udhcpc-ns-stb.pid").unlink(missing_ok=True)
    mgr_d = LanDhcpManager(
        cfg,
        fake,
        sup,
        NetlinkCli(fake),
        which_fn=lambda name: "/sbin/dhclient" if name == "dhclient" else None,
        check_root=False,
    )
    mgr_d.start("stb")
    assert any(argv[0] == "dhclient" and "-4" in argv for _, argv in spawned)
    assert any(argv[0] == "dhclient" and "-6" in argv for _, argv in spawned)


def test_wan_auto_falls_back_on_kea_startup_crash_stops_radvd_and_explicit_kea_does_not_fallback(
    tmp_path: Path,
) -> None:
    cfg = load_lab_config(
        "physical",
        cli_overrides={
            "wan.dhcp_backend": "auto",
            "wan.ipv6_mode": "dual-stack",
            "wan.dns_enable": False,
            "wan.tftp_enable": False,
        },
        work_dir=tmp_path,
    )
    cfg.paths.ensure_dirs()
    fake = FakeCommandRunner()
    sup = ProcessSupervisor(fake, state_dir=cfg.paths.state_dir)
    spawned_jobs: list[str] = []
    stopped_pids: list[str] = []

    def fake_spawn(job_id: str, argv: list[str], **kwargs: object) -> object:
        spawned_jobs.append(job_id)
        pidfile = kwargs.get("pidfile")
        if isinstance(pidfile, Path) and not job_id.startswith("kea-"):
            pidfile.write_text("424242\n", encoding="utf-8")
        return None

    sup.spawn = fake_spawn  # type: ignore[method-assign]
    sup.is_job_alive = lambda job_id, settle_s=0.0: not job_id.startswith("kea-")  # type: ignore[method-assign]
    sup.is_pidfile_running = lambda p: p.is_file()  # type: ignore[method-assign]
    sup.stop_pidfile = lambda p, grace_s=2.0: (stopped_pids.append(p.name) or p.unlink(missing_ok=True) or True)  # type: ignore[method-assign]

    mgr = WanServiceManager(
        cfg,
        fake,
        sup,
        NetlinkCli(fake),
        which_fn=lambda name: f"/usr/sbin/{name}",
        check_root=False,
    )
    st = mgr.start("auto")
    assert any("IA_PD" in w for w in st.warnings)
    assert "dnsmasq-wan" in spawned_jobs
    # radvd must be stopped before dnsmasq-wan runs with enable-ra to prevent competing RAs
    assert "radvd.pid" in stopped_pids

    # Explicit --backend kea must NOT silently fall back to dnsmasq
    spawned_jobs.clear()
    from netlab.exceptions import NetlabError

    with pytest.raises(NetlabError, match="kea"):
        mgr.start("kea")
    assert "dnsmasq-wan" not in spawned_jobs


def test_udhcpc_hook_flushes_ipv4_only_preserving_ipv6(tmp_path: Path) -> None:
    cfg = load_lab_config("physical", work_dir=tmp_path)
    cfg.paths.ensure_dirs()
    fake = FakeCommandRunner()
    sup = ProcessSupervisor(fake, state_dir=cfg.paths.state_dir)
    mgr = LanDhcpManager(cfg, fake, sup, NetlinkCli(fake), check_root=False)
    hook_path = mgr._ensure_hook()
    script = hook_path.read_text(encoding="utf-8")
    assert 'ip -4 addr flush dev "$interface"' in script
    assert 'ip addr flush dev "$interface"' not in script


def test_wan_tftp_starts_dual_stack_polls_port_69_reports_status_and_stops(tmp_path: Path) -> None:
    cfg = load_lab_config(
        "physical",
        cli_overrides={"wan.dns_enable": False, "wan.tftp_enable": True},
        work_dir=tmp_path,
    )
    cfg.paths.ensure_dirs()
    spawned: list[tuple[str, tuple[str, ...]]] = []

    def handler(argv: tuple[str, ...]) -> CommandResult | None:
        if argv == ("ip", "-j", "netns", "list"):
            return CommandResult(argv, 0, json.dumps([{"name": "ns-wan"}]), "", 0.0)
        if argv == ("ip", "netns", "exec", "ns-wan", "ip", "-j", "link", "show"):
            return CommandResult(argv, 0, json.dumps([{"ifname": "eth0"}]), "", 0.0)
        if "ss" in argv and "sport = :69" in argv:
            return CommandResult(argv, 0, "UNCONN 0 0 10.10.0.1:69 0.0.0.0:*\n", "", 0.0)
        return None

    fake = FakeCommandRunner(handler=handler)
    sup = ProcessSupervisor(fake, state_dir=cfg.paths.state_dir)

    def fake_spawn(job_id: str, argv: list[str], **kwargs: object) -> object:
        spawned.append((job_id, tuple(argv)))
        pidfile = kwargs.get("pidfile")
        if isinstance(pidfile, Path):
            pidfile.write_text("424242\n", encoding="utf-8")
        return None

    stopped_pids: list[str] = []
    sup.spawn = fake_spawn  # type: ignore[method-assign]
    sup.is_pidfile_running = lambda p: p.is_file()  # type: ignore[method-assign]
    sup.stop_pidfile = lambda p, grace_s=2.0: (stopped_pids.append(p.name) or p.unlink(missing_ok=True) or True)  # type: ignore[method-assign]

    mgr = WanServiceManager(
        cfg,
        fake,
        sup,
        NetlinkCli(fake),
        which_fn=lambda name: f"/usr/bin/{name}",
        check_root=False,
    )
    st = mgr.start("dnsmasq")

    tftp_calls = [argv for job, argv in spawned if job == "tftp-wan"]
    assert len(tftp_calls) == 1
    tftp_argv = tftp_calls[0]
    assert "netlab.infra.tftp_server" in tftp_argv
    assert "--port" in tftp_argv and "69" in tftp_argv
    assert "--bind" in tftp_argv and "10.10.0.1" in tftp_argv and "2001:db8:10::1" in tftp_argv
    assert "--allow-write" in tftp_argv
    assert (cfg.paths.state_dir / "tftp").is_dir()
    assert st.daemons["tftp-wan"] == 424242
    assert any("sport = :69" in cmd for cmd in fake.history)

    stopped_pids.clear()
    mgr.stop()
    assert "tftp-wan.pid" in stopped_pids
    assert any("netlab.infra.tftp_server" in cmd for cmd in fake.history)


def test_wan_local_dns_forwards_upstream_when_internet_enabled_and_supports_live_restart(
    tmp_path: Path,
) -> None:
    cfg = load_lab_config(
        "physical",
        cli_overrides={"wan.tftp_enable": False},
        work_dir=tmp_path,
    )
    cfg.paths.ensure_dirs()

    def handler(argv: tuple[str, ...]) -> CommandResult | None:
        if argv == ("ip", "-j", "netns", "list"):
            return CommandResult(argv, 0, json.dumps([{"name": "ns-wan"}]), "", 0.0)
        if argv == ("ip", "netns", "exec", "ns-wan", "ip", "-j", "link", "show"):
            return CommandResult(argv, 0, json.dumps([{"ifname": "eth0"}]), "", 0.0)
        if "ss" in argv and "sport = :53" in argv:
            return CommandResult(argv, 0, "UNCONN 0 0 10.10.0.1:53 0.0.0.0:*\n", "", 0.0)
        return None

    fake = FakeCommandRunner(handler=handler)
    sup = ProcessSupervisor(fake, state_dir=cfg.paths.state_dir)

    def fake_spawn(job_id: str, argv: list[str], **kwargs: object) -> object:
        pidfile = kwargs.get("pidfile")
        if isinstance(pidfile, Path):
            pidfile.write_text("424242\n", encoding="utf-8")
        return None

    sup.spawn = fake_spawn  # type: ignore[method-assign]
    sup.is_pidfile_running = lambda p: p.is_file()  # type: ignore[method-assign]
    sup.stop_pidfile = lambda p, grace_s=2.0: (p.unlink(missing_ok=True) or True)  # type: ignore[method-assign]

    mgr = WanServiceManager(
        cfg,
        fake,
        sup,
        NetlinkCli(fake),
        which_fn=lambda name: f"/usr/sbin/{name}",
        check_root=False,
    )

    mgr.start("dnsmasq", internet_enable=True)
    dns_conf_on = (cfg.paths.state_dir / "dnsmasq-dns.conf").read_text(encoding="utf-8")
    assert "listen-address=10.10.0.1" in dns_conf_on
    assert "bind-interfaces" in dns_conf_on
    assert "no-resolv" in dns_conf_on
    assert "local=/netlab.test/" in dns_conf_on
    assert "local=/invalid/" in dns_conf_on
    assert "local=/example.com/" not in dns_conf_on
    assert "host-record=aftr.example.com,2001:db8:10::1" in dns_conf_on
    assert "server=8.8.8.8" in dns_conf_on
    assert "server=1.1.1.1" in dns_conf_on

    assert mgr.restart_local_dns(internet_enable=False) is True
    dns_conf_off = (cfg.paths.state_dir / "dnsmasq-dns.conf").read_text(encoding="utf-8")
    assert "local=/example.com/" in dns_conf_off
    assert "server=" not in dns_conf_off
