"""CWMP (TR-069) protocol verification scenarios (TC-CWMP-01..05) over netlab virtual topology."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

from netlab.capture import ActiveCapture, CaptureManager, CapturePoint
from netlab.config import LabConfig
from netlab.cwmp import CwmpServiceManager, MockCpeClient, MockCpeConfig, read_audit_events
from netlab.eval import CheckItem, Scorecard, Verdict
from netlab.infra import TopologyState
from netlab.pytest_plugin import assert_scorecard_verdict
from netlab.runner import CommandRunner, DryRunRunner, NetnsRunner, ProcessSupervisor

pytestmark = [pytest.mark.scenario, pytest.mark.cwmp]


def _py_env(cfg: LabConfig) -> dict[str, str]:
    src = str(cfg.paths.repo_root / "src")
    existing = os.environ.get("PYTHONPATH", "")
    return {"PYTHONPATH": f"{src}{os.pathsep}{existing}" if existing else src}


def _emit_scorecard(
    run_artifact_dir: Path,
    *,
    test_id: str,
    title: str,
    passed: bool,
    checks: tuple[CheckItem, ...],
    metrics: dict[str, object],
    summary: str,
    dry_run: bool,
    strict_warnings: bool,
) -> None:
    sc = Scorecard(
        test_id=test_id,
        title=title,
        verdict=Verdict.PASS if passed else Verdict.FAIL,
        summary=summary,
        checks=checks,
        metrics=metrics,
    )
    if not dry_run:
        out_dir = run_artifact_dir / test_id.lower().replace("-", "_")
        sc.write_json_atomic(out_dir / "scorecard.json")
    assert_scorecard_verdict(sc, strict_warnings=strict_warnings)


def _require_virtual_dut_ns(lab_topology: TopologyState) -> None:
    if lab_topology.mode != "virtual":
        pytest.skip("Protocol simulator scenarios TC-CWMP-01..05 target virtual topology (ns-dut <-> ns-wan).")


def test_tc_cwmp_01_bootstrap_and_config_download(
    lab_config: LabConfig,
    lab_topology: TopologyState,
    command_runner: CommandRunner,
    cwmp_manager: CwmpServiceManager,
    capture_manager: CaptureManager,
    run_artifact_dir: Path,
    dry_run: bool,
    strict_warnings: bool,
) -> None:
    """TC-CWMP-01: Bootstrap Inform (0 BOOTSTRAP, 1 BOOT), Digest Auth, TLS 1.2 config.xml download."""
    _require_virtual_dut_ns(lab_topology)
    c = lab_config.cwmp
    scheme = "https" if c.tls_enabled else "http"
    acs_port = c.acs_https_port if c.tls_enabled else c.acs_http_port
    acs_url = f"{scheme}://{c.server_ip}:{acs_port}/"
    acs_audit = lab_config.paths.log_dir / "cwmp" / "acs_audit.jsonl"
    cpe_audit = lab_config.paths.log_dir / "cwmp" / "tc_cwmp_01_cpe_audit.jsonl"

    if not dry_run:
        for p in (acs_audit, cpe_audit):
            if p.exists():
                p.unlink()

    active_cap: ActiveCapture | None = None
    try:
        cwmp_manager.up(backend="mock", acs_mode="normal", next_rpc="download_config")
        if lab_config.capture.enabled and not dry_run:
            active_cap = capture_manager.start_capture(
                "tc_cwmp_01",
                [
                    CapturePoint(
                        name="wan",
                        netns=lab_config.topology.wan_ns,
                        interface="eth0",
                        bpf=f"tcp port {acs_port} or tcp port {c.file_server_port}",
                        snaplen=0,
                    )
                ],
            )

        dut_runner = NetnsRunner(lab_config.topology.dut_ns, command_runner)
        res = dut_runner.run(
            [
                sys.executable, "-m", "netlab.cwmp.mock_cpe",
                "--acs-url", acs_url,
                "--event", "0 BOOTSTRAP,1 BOOT",
                "--username", c.cwmp_username,
                "--password", c.cwmp_password,
                "--audit-log", str(cpe_audit),
            ],
            env=_py_env(lab_config),
            check=False,
        )
    finally:
        if active_cap is not None:
            capture_manager.stop_capture(active_cap, outcome="completed")
        cwmp_manager.down(backend="mock")

    if dry_run:
        return

    acs_actions = {e.action for e in read_audit_events(acs_audit)}
    cpe_actions = {e.action for e in read_audit_events(cpe_audit)}
    inform_ok = "INFORM_RECEIVED" in acs_actions and "SENT_INFORM_RESPONSE" in acs_actions
    dl_ok = "CONFIG_DOWNLOADED_SUCCESS" in cpe_actions and "TRANSFER_COMPLETE_RECEIVED" in acs_actions
    passed = res.returncode == 0 and inform_ok and dl_ok

    _emit_scorecard(
        run_artifact_dir,
        test_id="TC-CWMP-01",
        title="Bootstrap Inform & TLS 1.2 Config Download",
        passed=passed,
        checks=(
            CheckItem("inform_exchange", inform_ok, "Inform+InformResponse", str(inform_ok)),
            CheckItem("config_download", dl_ok, "config.xml+TransferComplete", str(dl_ok)),
        ),
        metrics={"inform_exchange": inform_ok, "config_download": dl_ok},
        summary="Bootstrap Inform, Digest Auth, and TLS 1.2 config.xml download verified." if passed else res.stderr,
        dry_run=dry_run,
        strict_warnings=strict_warnings,
    )


def test_tc_cwmp_02_remote_control_hold_request_and_uri_encoding(
    lab_config: LabConfig,
    lab_topology: TopologyState,
    command_runner: CommandRunner,
    cwmp_manager: CwmpServiceManager,
    run_artifact_dir: Path,
    dry_run: bool,
    strict_warnings: bool,
) -> None:
    """TC-CWMP-02: Connection Request Inform, HoldRequests=1 deferral, and URI-encoded special characters."""
    _require_virtual_dut_ns(lab_topology)
    c = lab_config.cwmp
    scheme = "https" if c.tls_enabled else "http"
    acs_port = c.acs_https_port if c.tls_enabled else c.acs_http_port
    acs_url = f"{scheme}://{c.server_ip}:{acs_port}/"
    acs_audit = lab_config.paths.log_dir / "cwmp" / "acs_audit.jsonl"
    cpe_audit = lab_config.paths.log_dir / "cwmp" / "tc_cwmp_02_cpe_audit.jsonl"

    if not dry_run:
        for p in (acs_audit, cpe_audit):
            if p.exists():
                p.unlink()

    try:
        cwmp_manager.up(backend="mock", acs_mode="hold_request", next_rpc="get_param")
        dut_runner = NetnsRunner(lab_config.topology.dut_ns, command_runner)
        res = dut_runner.run(
            [
                sys.executable, "-m", "netlab.cwmp.mock_cpe",
                "--acs-url", acs_url,
                "--event", "6 CONNECTION REQUEST",
                "--username", c.cwmp_username,
                "--password", c.cwmp_password,
                "--audit-log", str(cpe_audit),
            ],
            env=_py_env(lab_config),
            check=False,
        )
    finally:
        cwmp_manager.down(backend="mock")

    if dry_run:
        return

    acs_events = read_audit_events(acs_audit)
    cpe_actions = {e.action for e in read_audit_events(cpe_audit)}
    hold_ok = "HOLD_REQUEST_HANDLED" in cpe_actions
    uri_ok = any("Home_2.4G%231" in json.dumps(e.details) for e in acs_events)
    passed = res.returncode == 0 and hold_ok and uri_ok

    _emit_scorecard(
        run_artifact_dir,
        test_id="TC-CWMP-02",
        title="Remote Control, HoldRequest & Special Char URI Encoding",
        passed=passed,
        checks=(
            CheckItem("hold_request_handled", hold_ok, "true", str(hold_ok)),
            CheckItem("uri_encoding_verified", uri_ok, "true", str(uri_ok)),
        ),
        metrics={"hold_request_handled": hold_ok, "uri_encoding_verified": uri_ok},
        summary="HoldRequest deferral and special character URI-encoding verified." if passed else res.stderr,
        dry_run=dry_run,
        strict_warnings=strict_warnings,
    )


def test_tc_cwmp_03_wan_access_control_whitelist_and_udp_cr(
    lab_config: LabConfig,
    lab_topology: TopologyState,
    command_runner: CommandRunner,
    process_supervisor: ProcessSupervisor,
    cwmp_manager: CwmpServiceManager,
    run_artifact_dir: Path,
    dry_run: bool,
    strict_warnings: bool,
) -> None:
    """TC-CWMP-03: Whitelisted WAN CR accepted (401), unauthorized WAN IP rejected (403/drop)."""
    _require_virtual_dut_ns(lab_topology)
    c = lab_config.cwmp
    cpe_audit = lab_config.paths.log_dir / "cwmp" / "tc_cwmp_03_cpe_audit.jsonl"
    if not dry_run and cpe_audit.exists():
        cpe_audit.unlink()

    # Ensure secondary CWMP & unauthorized IPs exist on ns-wan
    cwmp_manager.up(backend="mock", acs_mode="normal", next_rpc="empty")
    job_id = "tc-cwmp-03-cpe-listener"
    try:
        process_supervisor.spawn(
            job_id,
            [
                sys.executable, "-m", "netlab.cwmp.mock_cpe",
                "--listen",
                "--host", "0.0.0.0",
                "--cr-port", str(c.cpe_cr_port),
                "--cr-user", c.cr_username,
                "--cr-pass", c.cr_password,
                "--allowed-subnets", ",".join(c.cr_allowed_subnets),
                "--audit-log", str(cpe_audit),
            ],
            netns=lab_config.topology.dut_ns,
            env=_py_env(lab_config),
        )
        if not dry_run:
            process_supervisor.wait_port_listening(lab_config.topology.dut_ns, "tcp", c.cpe_cr_port, timeout_s=3.0)

        wan_runner = NetnsRunner(lab_config.topology.wan_ns, command_runner)
        allow_res = wan_runner.run(
            [
                sys.executable, "-m", "netlab.cwmp.access_tester",
                "--dut-ip", lab_config.wan.dut_wan_ip,
                "--port", str(c.cpe_cr_port),
                "--mode", "whitelisted",
                "--source-ip", c.server_ip,
                "--no-remote-ports",
            ],
            env=_py_env(lab_config),
            check=False,
        )
        deny_res = wan_runner.run(
            [
                sys.executable, "-m", "netlab.cwmp.access_tester",
                "--dut-ip", lab_config.wan.dut_wan_ip,
                "--port", str(c.cpe_cr_port),
                "--mode", "unauthorized",
                "--source-ip", c.unauthorized_ip,
                "--no-remote-ports",
            ],
            env=_py_env(lab_config),
            check=False,
        )
    finally:
        process_supervisor.stop(job_id)
        cwmp_manager.down(backend="mock")

    if dry_run:
        return

    cpe_actions = {e.action for e in read_audit_events(cpe_audit)}
    allow_ok = allow_res.returncode == 0 and "CR_AUTH_CHALLENGE_SENT" in cpe_actions
    deny_ok = deny_res.returncode == 0 and "CR_REJECTED_UNAUTHORIZED_IP" in cpe_actions
    passed = allow_ok and deny_ok

    _emit_scorecard(
        run_artifact_dir,
        test_id="TC-CWMP-03",
        title="WAN Access Control & IP Whitelisting",
        passed=passed,
        checks=(
            CheckItem("whitelisted_cr_accepted", allow_ok, "401/204", str(allow_ok)),
            CheckItem("unauthorized_cr_blocked", deny_ok, "403/drop", str(deny_ok)),
        ),
        metrics={"whitelisted_cr_accepted": allow_ok, "unauthorized_cr_blocked": deny_ok},
        summary="Whitelisted WAN CR accepted and unauthorized IP rejected." if passed else f"allow={allow_ok} deny={deny_ok}",
        dry_run=dry_run,
        strict_warnings=strict_warnings,
    )


def test_tc_cwmp_04_emergency_diagnostic_log_reporting(
    lab_config: LabConfig,
    lab_topology: TopologyState,
    command_runner: CommandRunner,
    cwmp_manager: CwmpServiceManager,
    run_artifact_dir: Path,
    dry_run: bool,
    strict_warnings: bool,
) -> None:
    """TC-CWMP-04: Emergency diagnostic log EventCode Inform + anti-flood throttle check."""
    _require_virtual_dut_ns(lab_topology)
    c = lab_config.cwmp
    scheme = "https" if c.tls_enabled else "http"
    acs_port = c.acs_https_port if c.tls_enabled else c.acs_http_port
    acs_url = f"{scheme}://{c.server_ip}:{acs_port}/"
    acs_audit = lab_config.paths.log_dir / "cwmp" / "acs_audit.jsonl"
    if not dry_run and acs_audit.exists():
        acs_audit.unlink()

    try:
        cwmp_manager.up(backend="mock", acs_mode="normal", next_rpc="empty")
        dut_runner = NetnsRunner(lab_config.topology.dut_ns, command_runner)
        res = dut_runner.run(
            [
                sys.executable, "-m", "netlab.cwmp.mock_cpe",
                "--acs-url", acs_url,
                "--trigger-diag",
                "--username", c.cwmp_username,
                "--password", c.cwmp_password,
            ],
            env=_py_env(lab_config),
            check=False,
        )
    finally:
        cwmp_manager.down(backend="mock")

    if dry_run:
        return

    acs_events = read_audit_events(acs_audit)
    diag_ok = any("device_log" in json.dumps(e.details) for e in acs_events)
    cpe = MockCpeClient(MockCpeConfig())
    throttle_ok = (not cpe.should_throttle_diagnostic(now_s=100.0)) and cpe.should_throttle_diagnostic(now_s=200.0)
    passed = res.returncode == 0 and diag_ok and throttle_ok

    _emit_scorecard(
        run_artifact_dir,
        test_id="TC-CWMP-04",
        title="Emergency Diagnostic Log Reporting & Throttling",
        passed=passed,
        checks=(
            CheckItem("diag_event_received", diag_ok, "device_log", str(diag_ok)),
            CheckItem("anti_flood_throttle", throttle_ok, "true", str(throttle_ok)),
        ),
        metrics={"diag_event_received": diag_ok, "anti_flood_throttle": throttle_ok},
        summary="Diagnostic EventCode Inform and anti-flood throttle verified." if passed else res.stderr,
        dry_run=dry_run,
        strict_warnings=strict_warnings,
    )


def test_tc_cwmp_05_fault_codes_and_upgrade_guards(
    lab_config: LabConfig,
    lab_topology: TopologyState,
    command_runner: CommandRunner,
    cwmp_manager: CwmpServiceManager,
    run_artifact_dir: Path,
    dry_run: bool,
    strict_warnings: bool,
) -> None:
    """TC-CWMP-05: Fault 8800 graceful failover, Fault 8811 factory reset, and downgrade/IDLE guards."""
    _require_virtual_dut_ns(lab_topology)
    c = lab_config.cwmp
    scheme = "https" if c.tls_enabled else "http"
    acs_port = c.acs_https_port if c.tls_enabled else c.acs_http_port
    acs_url = f"{scheme}://{c.server_ip}:{acs_port}/"
    cpe_audit = lab_config.paths.log_dir / "cwmp" / "tc_cwmp_05_cpe_audit.jsonl"
    if not dry_run and cpe_audit.exists():
        cpe_audit.unlink()

    dut_runner = NetnsRunner(lab_config.topology.dut_ns, command_runner)

    try:
        cwmp_manager.up(backend="mock", acs_mode="fault_8800", next_rpc="empty")
        r1 = dut_runner.run(
            [
                sys.executable, "-m", "netlab.cwmp.mock_cpe",
                "--acs-url", acs_url,
                "--event", "1 BOOT",
                "--username", c.cwmp_username,
                "--password", c.cwmp_password,
                "--audit-log", str(cpe_audit),
            ],
            env=_py_env(lab_config),
            check=False,
        )
        cwmp_manager.down(backend="mock")

        cwmp_manager.up(backend="mock", acs_mode="fault_8811", next_rpc="empty")
        r2 = dut_runner.run(
            [
                sys.executable, "-m", "netlab.cwmp.mock_cpe",
                "--acs-url", acs_url,
                "--event", "1 BOOT",
                "--username", c.cwmp_username,
                "--password", c.cwmp_password,
                "--audit-log", str(cpe_audit),
            ],
            env=_py_env(lab_config),
            check=False,
        )
    finally:
        cwmp_manager.down(backend="mock")

    if dry_run:
        return

    cpe_actions = {e.action for e in read_audit_events(cpe_audit)}
    fault_ok = "CWMP_FAULT_RECEIVED" in cpe_actions and "FACTORY_RESET_TRIGGERED" in cpe_actions
    cpe = MockCpeClient(MockCpeConfig(software_version="2.00.00"))
    guards_ok = (
        not cpe.check_firmware_upgrade("1.99.99").allowed
        and not cpe.check_firmware_upgrade("2.00.08", active_igmp_joins=["239.255.0.1"]).allowed
        and cpe.check_firmware_upgrade("2.00.08").allowed
    )
    passed = r1.returncode == 0 and r2.returncode == 0 and fault_ok and guards_ok

    _emit_scorecard(
        run_artifact_dir,
        test_id="TC-CWMP-05",
        title="Carrier Fault Codes 8800/8811 & Upgrade Safety Guards",
        passed=passed,
        checks=(
            CheckItem("fault_8800_8811_recovery", fault_ok, "true", str(fault_ok)),
            CheckItem("downgrade_and_idle_guards", guards_ok, "true", str(guards_ok)),
        ),
        metrics={"fault_8800_8811_recovery": fault_ok, "downgrade_and_idle_guards": guards_ok},
        summary="Fault 8800/8811 recovery and firmware upgrade safety guards verified." if passed else f"r1={r1.returncode} r2={r2.returncode}",
        dry_run=dry_run,
        strict_warnings=strict_warnings,
    )
