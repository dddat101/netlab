"""Offline unit tests for StateObserver, PreflightDoctor, and netlab CLI."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from netlab.cli.main import main
from netlab.config import load_lab_config
from netlab.infra import NetlinkCli, SafetyGuard
from netlab.infra.diagnose import PreflightDoctor
from netlab.infra.state import StateObserver
from netlab.runner import CommandResult, FakeCommandRunner, ProcessSupervisor


pytestmark = pytest.mark.unit


def test_state_observer_and_diagnose_work_non_root_and_emit_versioned_json(tmp_path: Path) -> None:
    def handler(argv: tuple[str, ...]) -> CommandResult | None:
        if argv == ("ip", "-j", "route", "show", "default"):
            return CommandResult(argv, 0, json.dumps([{"dst": "default", "dev": "eno1"}]), "", 0.0)
        if argv == ("ip", "-j", "netns", "list"):
            return CommandResult(argv, 0, json.dumps([{"name": "ns-wan"}, {"name": "ns-pc"}]), "", 0.0)
        if "-j" in argv:
            return CommandResult(argv, 0, "[]", "", 0.0)
        return None

    fake = FakeCommandRunner(handler=handler)
    cfg = load_lab_config(
        "physical",
        cli_overrides={"topology.wan_if": "eno1", "topology.lan_if": "enx2"},
        work_dir=tmp_path,
    )
    nl = NetlinkCli(fake)
    observer = StateObserver(cfg, nl, ProcessSupervisor(fake, state_dir=cfg.paths.state_dir))
    snap = observer.collect()
    assert snap["schema_version"] == 1
    assert "namespaces" in snap
    text = observer.format_text(snap)
    assert "ns-wan" in text

    doctor = PreflightDoctor(
        cfg,
        nl,
        SafetyGuard(nl, euid_fn=lambda: 1000, which_fn=lambda b: f"/usr/sbin/{b}"),
    )
    report = doctor.run()
    assert report["schema_version"] == 1
    assert report["ok"] is False
    assert any(c["status"] == "FAIL" and "eno1" in c["detail"] for c in report["checks"])
    assert "FAIL" in doctor.format_text(report)


def test_cli_setup_dry_run_status_json_diagnose_json_and_non_root_cleanup_logs(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc_setup = main(["--profile", "virtual", "--work-dir", str(tmp_path), "setup", "--dry-run"])
    assert rc_setup == 0
    _ = capsys.readouterr()

    rc_status = main(["--profile", "virtual", "--work-dir", str(tmp_path), "status", "--json"])
    assert rc_status == 0
    status_doc = json.loads(capsys.readouterr().out)
    assert status_doc["schema_version"] == 1

    rc_diag = main(["--profile", "virtual", "--work-dir", str(tmp_path), "diagnose", "--json"])
    assert rc_diag in {0, 1}
    diag_doc = json.loads(capsys.readouterr().out)
    assert diag_doc["schema_version"] == 1

    (tmp_path / "logs").mkdir(parents=True, exist_ok=True)
    (tmp_path / "logs" / "sample.log").write_text("hi", encoding="utf-8")
    rc_clean = main(["--profile", "virtual", "--work-dir", str(tmp_path), "cleanup", "logs"])
    assert rc_clean == 0
    assert not (tmp_path / "logs" / "sample.log").exists()


def test_cli_log_file_option_tees_stdout_and_stderr_before_and_after_subcommand(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. -l before subcommand (tee to terminal AND log file)
    log_before = tmp_path / "nested" / "before.log"
    rc1 = main(["--profile", "virtual", "--work-dir", str(tmp_path), "-l", str(log_before), "setup", "--dry-run"])
    assert rc1 == 0
    captured1 = capsys.readouterr()
    assert "Topology ready" in captured1.out
    assert log_before.is_file()
    content1 = log_before.read_text(encoding="utf-8")
    assert "Topology ready" in content1
    assert "[dry-run]" in content1

    # 2. -l after subcommand (also captures stderr errors cleanly)
    log_after = tmp_path / "after.log"
    rc2 = main(["--profile", "nonexistent_profile", "status", "-l", str(log_after)])
    assert rc2 == 2
    captured2 = capsys.readouterr()
    assert "Error:" in captured2.err
    assert log_after.is_file()
    content2 = log_after.read_text(encoding="utf-8")
    assert "Error:" in content2
    assert "\x1b[" not in content2


def test_cli_setup_wan_internet_dry_run_and_wan_internet_status_json(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc_setup = main(
        ["--profile", "virtual", "--work-dir", str(tmp_path), "setup", "--wan-internet", "--dry-run"]
    )
    assert rc_setup == 0
    out_setup = capsys.readouterr().out
    assert "v-wan-inet" in out_setup
    assert "NETLAB_WAN_FWD" in out_setup

    rc_status = main(
        ["--profile", "physical", "--work-dir", str(tmp_path), "wan", "internet", "status", "--json"]
    )
    assert rc_status == 0
    status_doc = json.loads(capsys.readouterr().out)
    assert status_doc["schema_version"] == 1
    assert status_doc["active"] is False
    assert status_doc["transit_cidr"] == "100.64.250.0/30"

    rc_on = main(
        [
            "--profile",
            "physical",
            "--work-dir",
            str(tmp_path),
            "wan",
            "internet",
            "on",
            "--uplink",
            "eth-ext",
            "--dry-run",
            "--json",
        ]
    )
    assert rc_on == 0
    on_doc = json.loads(capsys.readouterr().out)
    assert on_doc["schema_version"] == 1
    assert on_doc["uplink_if"] == "eth-ext"

    rc_off = main(
        ["--profile", "physical", "--work-dir", str(tmp_path), "wan", "internet", "off", "--dry-run"]
    )
    assert rc_off == 0
    _ = capsys.readouterr()


def test_state_observer_and_preflight_doctor_report_wan_internet(tmp_path: Path) -> None:
    def handler(argv: tuple[str, ...]) -> CommandResult | None:
        if argv == ("ip", "-j", "route", "show", "default"):
            return CommandResult(argv, 0, json.dumps([{"dst": "default", "dev": "eth-ext"}]), "", 0.0)
        if argv == ("ip", "-j", "link", "show"):
            return CommandResult(
                argv,
                0,
                json.dumps([{"ifname": "eth-ext"}, {"ifname": "eth-nodf"}, {"ifname": "enx1"}, {"ifname": "enx2"}]),
                "",
                0.0,
            )
        if argv == ("ip", "-j", "netns", "list"):
            return CommandResult(argv, 0, json.dumps([{"name": "ns-wan"}]), "", 0.0)
        if "-j" in argv:
            return CommandResult(argv, 0, "[]", "", 0.0)
        return None

    fake = FakeCommandRunner(handler=handler)
    nl = NetlinkCli(fake)

    cfg_ok = load_lab_config(
        "physical",
        cli_overrides={
            "topology.wan_if": "enx1",
            "topology.lan_if": "enx2",
            "wan.internet_enable": True,
            "wan.internet_uplink_if": "eth-ext",
        },
        work_dir=tmp_path,
    )
    observer = StateObserver(cfg_ok, nl, ProcessSupervisor(fake, state_dir=cfg_ok.paths.state_dir))
    snap = observer.collect()
    assert "wan_internet" in snap
    assert snap["wan_internet"]["active"] is False
    assert "WAN Internet:" in observer.format_text(snap)

    doc_ok = PreflightDoctor(
        cfg_ok, nl, SafetyGuard(nl, euid_fn=lambda: 0, which_fn=lambda b: f"/usr/sbin/{b}")
    ).run()
    assert any(c["name"] == "wan:internet_uplink" and c["status"] == "PASS" for c in doc_ok["checks"])

    cfg_bad = load_lab_config(
        "physical",
        cli_overrides={
            "topology.wan_if": "enx1",
            "topology.lan_if": "enx2",
            "wan.internet_enable": True,
            "wan.internet_uplink_if": "eth-nodf",
        },
        work_dir=tmp_path,
    )
    doc_bad = PreflightDoctor(
        cfg_bad, nl, SafetyGuard(nl, euid_fn=lambda: 0, which_fn=lambda b: f"/usr/sbin/{b}")
    ).run()
    assert doc_bad["ok"] is False
    assert any(c["name"] == "wan:internet_uplink" and c["status"] == "FAIL" for c in doc_bad["checks"])


def test_cli_wan_start_preserves_live_wan_internet_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from netlab.infra.wan import WanServiceStatus
    from netlab.infra.wan_internet import WanInternetState, save_wan_internet_state

    seen_internet_flags: list[bool | None] = []

    def fake_start(
        self: object,
        backend: str | None = None,
        *,
        internet_enable: bool | None = None,
    ) -> WanServiceStatus:
        seen_internet_flags.append(internet_enable)
        return WanServiceStatus(namespace="ns-wan", interface="eth0", daemons={}, leases=[], warnings=[])

    monkeypatch.setattr("netlab.cli.main.WanServiceManager.start", fake_start)

    state_file = tmp_path / "state" / "wan-internet.json"
    save_wan_internet_state(
        state_file,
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

    rc = main(["--profile", "physical", "--work-dir", str(tmp_path), "wan", "start"])
    assert rc == 0
    assert seen_internet_flags == [True]


def test_cli_wan_start_respects_disabled_live_internet_when_config_enables_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from netlab.infra import TopologyState, save_topology_state
    from netlab.infra.wan import WanServiceStatus

    seen_internet_flags: list[bool | None] = []

    def fake_start(
        self: object,
        backend: str | None = None,
        *,
        internet_enable: bool | None = None,
    ) -> WanServiceStatus:
        seen_internet_flags.append(internet_enable)
        return WanServiceStatus(namespace="ns-wan", interface="eth0", daemons={}, leases=[], warnings=[])

    monkeypatch.setattr("netlab.cli.main.WanServiceManager.start", fake_start)
    monkeypatch.setenv("NETLAB_WAN__INTERNET_ENABLE", "true")

    # Active topology exists, but wan-internet.json was removed by `wan internet off`
    save_topology_state(
        tmp_path / "state" / "topology.json",
        TopologyState(
            schema_version=1,
            active=True,
            mode="physical",
            namespaces=("ns-wan", "ns-pc"),
            bridges=("br-test-wan", "br-test-lan"),
            physical_ifaces=("enx1", "enx2"),
            created_at="2026-12-10T00:00:00+00:00",
        ),
    )

    rc = main(["--profile", "physical", "--work-dir", str(tmp_path), "wan", "start"])
    assert rc == 0
    assert seen_internet_flags == [False]


def test_cli_wan_internet_toggle_warns_when_local_dns_restart_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from netlab.infra.wan import WanServiceStatus
    from netlab.infra.wan_internet import WanInternetState

    monkeypatch.setattr(
        "netlab.cli.main.WanInternetManager.enable",
        lambda self, uplink_if=None: WanInternetState(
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
    monkeypatch.setattr(
        "netlab.cli.main.WanServiceManager.status",
        lambda self: WanServiceStatus(
            namespace="ns-wan",
            interface="eth0",
            daemons={"dnsmasq-dns": 12345},
            leases=[],
            warnings=[],
        ),
    )
    monkeypatch.setattr("netlab.cli.main.WanServiceManager.restart_local_dns", lambda self, *, internet_enable: False)

    rc = main(["--profile", "physical", "--work-dir", str(tmp_path), "wan", "internet", "on"])
    assert rc == 0
    captured = capsys.readouterr()
    assert "[WARN]" in captured.err
    assert "dnsmasq-dns" in captured.err
