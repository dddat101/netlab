"""Live hardware DUT CWMP (TR-069 / TR-181) compliance scenarios with per-test flow capture."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from netlab.capture import CaptureManager
from netlab.config import LabConfig
from netlab.cwmp import (
    CwmpFlowArtifacts,
    CwmpFlowCapture,
    CwmpServiceManager,
    GenieAcsDevice,
    GenieAcsNbiClient,
    build_cwmp_bpf,
    get_device_param,
)
from netlab.eval import CheckItem, Scorecard, Verdict
from netlab.exceptions import NetlabError
from netlab.infra import TopologyState
from netlab.pytest_plugin import assert_scorecard_verdict
from netlab.runner import CommandRunner

pytestmark = [pytest.mark.scenario, pytest.mark.cwmp]

_CAPTURE_SETTLE_S = 0.25
_DEBUG_LOG_FLUSH_S = 0.35


def _require_physical_topology(lab_topology: TopologyState) -> None:
    if lab_topology.mode != "physical":
        pytest.skip("Live hardware CWMP E2E scenarios require physical topology (`--profile physical`).")


def _require_genieacs_ready(lab_config: LabConfig, cwmp_nbi: GenieAcsNbiClient) -> GenieAcsDevice:
    if not cwmp_nbi.is_ready(timeout_s=2.0):
        pytest.skip(
            "GenieACS NBI is not running on localhost:"
            f"{lab_config.cwmp.genieacs_nbi_port}. "
            "Run `sudo netlab --profile physical cwmp up --backend genieacs` first."
        )
    return cwmp_nbi.wait_for_device(timeout_s=30.0, poll_interval_s=1.0)


def _create_flow_capture(
    *,
    test_slug: str,
    lab_config: LabConfig,
    cwmp_manager: CwmpServiceManager,
    capture_manager: CaptureManager,
    command_runner: CommandRunner,
    run_artifact_dir: Path,
    dry_run: bool,
    connection_request_url: str = "",
) -> CwmpFlowCapture:
    c = lab_config.cwmp
    bpf = build_cwmp_bpf(
        ports=[c.acs_https_port, c.cwmp_http_port, c.acs_http_port, c.file_server_port],
        connection_request_url=connection_request_url,
    )
    return CwmpFlowCapture(
        test_id=test_slug,
        output_dir=run_artifact_dir / test_slug,
        capture_manager=capture_manager,
        runner=command_runner,
        wan_ns=lab_config.topology.wan_ns,
        wan_iface="eth0",
        debug_log_path=cwmp_manager.genieacs.debug_log_path,
        bpf=bpf,
        capture_enabled=lab_config.capture.enabled,
        dry_run=dry_run,
    )


def _probe_cr_http(
    command_runner: CommandRunner,
    wan_ns: str,
    url: str,
    *,
    username: str | None = None,
    password: str | None = None,
) -> tuple[int, str]:
    """Send an HTTP GET Connection Request from ns-wan and return (status_code, response_headers)."""
    argv = [
        "ip",
        "netns",
        "exec",
        wan_ns,
        "curl",
        "-sS",
        "-D",
        "-",
        "-o",
        "/dev/null",
        "--max-time",
        "8",
    ]
    if username is not None and password is not None:
        argv.extend(["--digest", "-u", f"{username}:{password}"])
    argv.append(url)
    res = command_runner.run(argv, timeout_s=12.0, check=False)
    status_code = 0
    for line in res.stdout.splitlines():
        if line.startswith("HTTP/"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                status_code = int(parts[1])
    return status_code, res.stdout


def test_tc_cwmp_live_01_inform_and_mandatory_tr181_gpv(
    lab_config: LabConfig,
    lab_topology: TopologyState,
    cwmp_manager: CwmpServiceManager,
    cwmp_nbi: GenieAcsNbiClient,
    capture_manager: CaptureManager,
    command_runner: CommandRunner,
    run_artifact_dir: Path,
    dry_run: bool,
    strict_warnings: bool,
) -> None:
    """TC-CWMP-LIVE-01: Verify TR-069 session lifecycle, 6 CONNECTION REQUEST Inform, and mandatory TR-181 GPV."""
    _require_physical_topology(lab_topology)
    if dry_run:
        cwmp_manager.up(backend="genieacs", mode="netns", wait_ready_s=0.0)
        return

    dev = _require_genieacs_ready(lab_config, cwmp_nbi)
    flow_cap = _create_flow_capture(
        test_slug="tc_cwmp_live_01",
        lab_config=lab_config,
        cwmp_manager=cwmp_manager,
        capture_manager=capture_manager,
        command_runner=command_runner,
        run_artifact_dir=run_artifact_dir,
        dry_run=dry_run,
        connection_request_url=dev.connection_request_url,
    )

    mandatory_params = [
        "Device.DeviceInfo.SoftwareVersion",
        "Device.DeviceInfo.HardwareVersion",
        "Device.DeviceInfo.UpTime",
        "Device.ManagementServer.PeriodicInformEnable",
        "Device.ManagementServer.PeriodicInformInterval",
        "Device.ManagementServer.ConnectionRequestURL",
    ]

    passed = False
    flow_arts: CwmpFlowArtifacts | None = None
    gpv_status = 0
    rpc_ms = 0.0
    faults: list[dict[str, object]] = []
    refreshed_dev: GenieAcsDevice | None = None

    flow_cap.start()
    time.sleep(_CAPTURE_SETTLE_S)
    try:
        t0 = time.monotonic()
        gpv_res = cwmp_nbi.get_parameter_values(dev.device_id, mandatory_params, connection_request=True)
        rpc_ms = round((time.monotonic() - t0) * 1000.0, 2)
        gpv_status = int(gpv_res["status"])
        faults = cwmp_nbi.list_faults(dev.device_id)
        refreshed_dev = cwmp_nbi.get_device(dev.device_id)
        time.sleep(_DEBUG_LOG_FLUSH_S)
    finally:
        flow_arts = flow_cap.stop(outcome="passed" if gpv_status in (200, 202) else "failed", device_id=dev.device_id)

    trace = flow_arts.trace
    rpcs = set(trace.rpc_counts.keys())
    has_cr_event = "6 CONNECTION REQUEST" in trace.event_codes
    has_session_flow = {"Inform", "InformResponse", "EMPTY_POST", "GetParameterValues", "GetParameterValuesResponse", "HTTP_204_END"}.issubset(rpcs)
    sw_val = get_device_param(refreshed_dev, "Device.DeviceInfo.SoftwareVersion") if refreshed_dev else None
    hw_val = get_device_param(refreshed_dev, "Device.DeviceInfo.HardwareVersion") if refreshed_dev else None
    uptime_val = get_device_param(refreshed_dev, "Device.DeviceInfo.UpTime") if refreshed_dev else None
    mandatory_ok = bool(sw_val) and bool(hw_val) and uptime_val is not None and bool(dev.connection_request_url)
    pcap_ok = (not lab_config.capture.enabled) or (flow_arts.pcap_size_bytes > 24)
    cr_ok = gpv_status in (200, 202)
    no_faults = len(faults) == 0
    passed = bool(dev.device_id) and cr_ok and no_faults and has_cr_event and has_session_flow and mandatory_ok and pcap_ok

    sc = Scorecard(
        test_id="TC-CWMP-LIVE-01",
        title="TR-069 Session Lifecycle, Connection Request Inform & Mandatory TR-181 GPV",
        verdict=Verdict.PASS if passed else Verdict.FAIL,
        summary=(
            f"Device {dev.device_id} (SW={sw_val}, HW={hw_val}) completed GPV+CR in {rpc_ms} ms "
            f"(steps={len(trace.steps)}, events={list(trace.event_codes)}, faults={len(faults)})."
        ),
        checks=(
            CheckItem("device_registered", bool(dev.device_id), "non-empty device_id", dev.device_id or "none"),
            CheckItem("gpv_connection_request", cr_ok, "HTTP 200/202", f"HTTP {gpv_status} ({rpc_ms} ms)"),
            CheckItem("event_6_connection_request", has_cr_event, "6 CONNECTION REQUEST", str(list(trace.event_codes))),
            CheckItem("tr069_session_state_machine", has_session_flow, "Inform->InformResponse->EMPTY_POST->GPV->GPVR->204", str(sorted(rpcs))),
            CheckItem("mandatory_tr181_values", mandatory_ok, "SW, HW, UpTime, CR URL populated", f"SW={sw_val}, HW={hw_val}, UpTime={uptime_val}"),
            CheckItem("genieacs_fault_count", no_faults, "0", str(len(faults))),
            CheckItem("pcap_captured", pcap_ok, "> 24 bytes", f"{flow_arts.pcap_size_bytes} bytes"),
        ),
        metrics={
            "device_id": dev.device_id,
            "software_version": str(sw_val or ""),
            "hardware_version": str(hw_val or ""),
            "gpv_connection_request_ms": rpc_ms,
            "genieacs_fault_count": len(faults),
            "flow_step_count": len(trace.steps),
            "pcap_size_bytes": flow_arts.pcap_size_bytes,
        },
        artifacts=flow_arts.as_scorecard_artifacts(),
    )
    sc.write_json_atomic(run_artifact_dir / "tc_cwmp_live_01" / "scorecard.json")
    assert_scorecard_verdict(sc, strict_warnings=strict_warnings)


def test_tc_cwmp_live_02_spv_roundtrip_and_persistence(
    lab_config: LabConfig,
    lab_topology: TopologyState,
    cwmp_manager: CwmpServiceManager,
    cwmp_nbi: GenieAcsNbiClient,
    capture_manager: CaptureManager,
    command_runner: CommandRunner,
    run_artifact_dir: Path,
    dry_run: bool,
    strict_warnings: bool,
) -> None:
    """TC-CWMP-LIVE-02: Verify TR-069 SetParameterValues (Status=0), readback persistence, and clean restoration."""
    _require_physical_topology(lab_topology)
    if dry_run:
        cwmp_manager.up(backend="genieacs", mode="netns", wait_ready_s=0.0)
        return

    dev = _require_genieacs_ready(lab_config, cwmp_nbi)
    # Device.DeviceInfo.ProvisioningCode is a standard TR-181 writable string not overwritten by GenieACS inform preset
    param_path = "Device.DeviceInfo.ProvisioningCode"
    cwmp_nbi.get_parameter_values(dev.device_id, [param_path], connection_request=True)
    dev_before = cwmp_nbi.get_device(dev.device_id)
    orig_raw = get_device_param(dev_before, param_path) if dev_before else None
    orig_code = str(orig_raw) if orig_raw is not None else ""
    target_code = "NETLAB_SPV_TEST_02" if orig_code != "NETLAB_SPV_TEST_02" else "NETLAB_SPV_TEST_02B"

    flow_cap = _create_flow_capture(
        test_slug="tc_cwmp_live_02",
        lab_config=lab_config,
        cwmp_manager=cwmp_manager,
        capture_manager=capture_manager,
        command_runner=command_runner,
        run_artifact_dir=run_artifact_dir,
        dry_run=dry_run,
        connection_request_url=dev.connection_request_url,
    )

    spv_status = 0
    readback_val: str | None = None
    restored_val: str | None = None
    faults: list[dict[str, object]] = []
    flow_arts: CwmpFlowArtifacts | None = None

    flow_cap.start()
    time.sleep(_CAPTURE_SETTLE_S)
    try:
        try:
            spv_res = cwmp_nbi.set_parameter_values(
                dev.device_id,
                {param_path: (target_code, "xsd:string")},
                connection_request=True,
            )
            spv_status = int(spv_res["status"])
            cwmp_nbi.get_parameter_values(dev.device_id, [param_path], connection_request=True)
            dev_mid = cwmp_nbi.get_device(dev.device_id)
            mid_raw = get_device_param(dev_mid, param_path) if dev_mid else None
            readback_val = str(mid_raw) if mid_raw is not None else None
        finally:
            # Always restore original ProvisioningCode so DUT configuration remains unchanged
            cwmp_nbi.set_parameter_values(
                dev.device_id,
                {param_path: (orig_code, "xsd:string")},
                connection_request=True,
            )
            cwmp_nbi.get_parameter_values(dev.device_id, [param_path], connection_request=True)
            dev_after = cwmp_nbi.get_device(dev.device_id)
            after_raw = get_device_param(dev_after, param_path) if dev_after else None
            restored_val = str(after_raw) if after_raw is not None else None
            faults = cwmp_nbi.list_faults(dev.device_id)
            time.sleep(_DEBUG_LOG_FLUSH_S)
    finally:
        flow_arts = flow_cap.stop(
            outcome="passed" if (readback_val == target_code and restored_val == orig_code) else "failed",
            device_id=dev.device_id,
        )

    trace = flow_arts.trace
    spv_resp_steps = [s for s in trace.steps if s.rpc_name == "SetParameterValuesResponse"]
    spv_soap_ok = bool(spv_resp_steps) and all(s.spv_status in ("0", "1", "") for s in spv_resp_steps)
    readback_ok = readback_val == target_code
    restored_ok = restored_val == orig_code
    no_faults = len(faults) == 0
    pcap_ok = (not lab_config.capture.enabled) or (flow_arts.pcap_size_bytes > 24)
    passed = (spv_status in (200, 202)) and spv_soap_ok and readback_ok and restored_ok and no_faults and pcap_ok

    sc = Scorecard(
        test_id="TC-CWMP-LIVE-02",
        title="TR-069 SetParameterValues Round-Trip Persistence & Restoration",
        verdict=Verdict.PASS if passed else Verdict.FAIL,
        summary=(
            f"Changed {param_path} {orig_code!r} -> {target_code!r} (readback={readback_val!r}, "
            f"restored={restored_val!r}, faults={len(faults)}, steps={len(trace.steps)})."
        ),
        checks=(
            CheckItem("spv_http_ok", spv_status in (200, 202), "HTTP 200/202", f"HTTP {spv_status}"),
            CheckItem("spv_soap_response", spv_soap_ok, "SetParameterValuesResponse Status=0", str([s.spv_status for s in spv_resp_steps])),
            CheckItem("gpv_readback_matches", readback_ok, repr(target_code), repr(readback_val)),
            CheckItem("original_value_restored", restored_ok, repr(orig_code), repr(restored_val)),
            CheckItem("genieacs_fault_count", no_faults, "0", str(len(faults))),
            CheckItem("pcap_captured", pcap_ok, "> 24 bytes", f"{flow_arts.pcap_size_bytes} bytes"),
        ),
        metrics={
            "param_path": param_path,
            "orig_code": orig_code,
            "target_code": target_code,
            "readback_code": readback_val,
            "restored_code": restored_val,
            "flow_step_count": len(trace.steps),
            "pcap_size_bytes": flow_arts.pcap_size_bytes,
        },
        artifacts=flow_arts.as_scorecard_artifacts(),
    )
    sc.write_json_atomic(run_artifact_dir / "tc_cwmp_live_02" / "scorecard.json")
    assert_scorecard_verdict(sc, strict_warnings=strict_warnings)


def test_tc_cwmp_live_03_connection_request_provisioning_and_digest_auth(
    lab_config: LabConfig,
    lab_topology: TopologyState,
    cwmp_manager: CwmpServiceManager,
    cwmp_nbi: GenieAcsNbiClient,
    capture_manager: CaptureManager,
    command_runner: CommandRunner,
    run_artifact_dir: Path,
    dry_run: bool,
    strict_warnings: bool,
) -> None:
    """TC-CWMP-LIVE-03: Verify BBF TR-069 sec 3.2.2 CR credential provisioning, Digest auth, and write-only secret."""
    _require_physical_topology(lab_topology)
    if dry_run:
        cwmp_manager.up(backend="genieacs", mode="netns", wait_ready_s=0.0)
        return

    dev = _require_genieacs_ready(lab_config, cwmp_nbi)
    cr_url = dev.connection_request_url
    assert cr_url, "DUT must report Device.ManagementServer.ConnectionRequestURL"

    user_param = "Device.ManagementServer.ConnectionRequestUsername"
    pass_param = "Device.ManagementServer.ConnectionRequestPassword"
    acs_user = str(get_device_param(dev, user_param) or dev.device_id)
    acs_pass = str(get_device_param(dev, pass_param) or "")
    wrong_pass = "wrong_password_probe"

    flow_cap = _create_flow_capture(
        test_slug="tc_cwmp_live_03",
        lab_config=lab_config,
        cwmp_manager=cwmp_manager,
        capture_manager=capture_manager,
        command_runner=command_runner,
        run_artifact_dir=run_artifact_dir,
        dry_run=dry_run,
        connection_request_url=cr_url,
    )

    spv_status = 0
    unauth_status = 0
    unauth_has_digest = False
    wrong_status = 0
    valid_status = 0
    valid_triggered_inform = False
    faults: list[dict[str, object]] = []
    flow_arts: CwmpFlowArtifacts | None = None

    flow_cap.start()
    time.sleep(_CAPTURE_SETTLE_S)
    try:
        # 1. Verify ACS SetParameterValues for CR credentials succeeds with Status=0
        spv_payload: dict[str, tuple[str, str]] = {user_param: (acs_user, "xsd:string")}
        if acs_pass:
            spv_payload[pass_param] = (acs_pass, "xsd:string")
        spv_res = cwmp_nbi.set_parameter_values(dev.device_id, spv_payload, connection_request=True)
        spv_status = int(spv_res["status"])

        # Refresh active credentials from ACS in case inform provision updated them
        dev_synced = cwmp_nbi.get_device(dev.device_id) or dev
        active_user = str(get_device_param(dev_synced, user_param) or acs_user)
        active_pass = str(get_device_param(dev_synced, pass_param) or acs_pass)

        # 2. Unauthenticated HTTP GET to CR URL must challenge with 401 + Digest
        unauth_status, unauth_hdrs = _probe_cr_http(command_runner, lab_config.topology.wan_ns, cr_url)
        unauth_has_digest = "www-authenticate:" in unauth_hdrs.lower() and "digest" in unauth_hdrs.lower()

        # 3. Wrong Digest password must be rejected with 401
        wrong_status, _ = _probe_cr_http(
            command_runner,
            lab_config.topology.wan_ns,
            cr_url,
            username=active_user,
            password=wrong_pass,
        )

        # 4. Valid ACS-provisioned Digest credentials must succeed (200/204) and trigger 6 CONNECTION REQUEST
        dev_pre = cwmp_nbi.get_device(dev.device_id)
        prev_inform = dev_pre.last_inform if dev_pre else ""
        valid_status, _ = _probe_cr_http(
            command_runner,
            lab_config.topology.wan_ns,
            cr_url,
            username=active_user,
            password=active_pass,
        )
        if valid_status in (200, 204):
            dev_post = cwmp_nbi.wait_for_device(
                serial_number=dev.serial_number,
                after_inform=prev_inform,
                timeout_s=15.0,
                poll_interval_s=0.5,
            )
            valid_triggered_inform = dev_post.last_inform > prev_inform

        # 5. TR-181 write-only password check: inspect DUT's actual SOAP GetParameterValuesResponse
        cwmp_nbi.get_parameter_values(dev.device_id, [user_param, pass_param], connection_request=True)
        faults = cwmp_nbi.list_faults(dev.device_id)
        time.sleep(_DEBUG_LOG_FLUSH_S)
    finally:
        flow_arts = flow_cap.stop(
            outcome="passed" if valid_triggered_inform else "failed",
            device_id=dev.device_id,
        )

    trace = flow_arts.trace
    # Inspect the captured SOAP GetParameterValuesResponse directly (before any GenieACS provision re-sync)
    gpvr_pw_steps = [
        s for s in trace.steps
        if s.rpc_name == "GetParameterValuesResponse" and pass_param in s.parameter_value_lengths
    ]
    write_only_empty = bool(gpvr_pw_steps) and all(s.parameter_value_lengths[pass_param] == 0 for s in gpvr_pw_steps)
    username_readable = bool(gpvr_pw_steps) and any(s.parameter_value_lengths.get(user_param, 0) > 0 for s in gpvr_pw_steps)

    unauth_ok = unauth_status == 401 and unauth_has_digest
    wrong_ok = wrong_status == 401
    valid_ok = valid_status in (200, 204) and valid_triggered_inform
    no_faults = len(faults) == 0
    pcap_ok = (not lab_config.capture.enabled) or (flow_arts.pcap_size_bytes > 24)
    passed = (
        (spv_status in (200, 202))
        and unauth_ok
        and wrong_ok
        and valid_ok
        and write_only_empty
        and username_readable
        and no_faults
        and pcap_ok
    )

    sc = Scorecard(
        test_id="TC-CWMP-LIVE-03",
        title="TR-069 Connection Request Credential Provisioning, Digest Auth & Write-Only Secret",
        verdict=Verdict.PASS if passed else Verdict.FAIL,
        summary=(
            f"CR Digest auth verified on {cr_url}: unauth={unauth_status}, wrong={wrong_status}, "
            f"valid={valid_status}, inform_triggered={valid_triggered_inform}, "
            f"password_write_only={write_only_empty}."
        ),
        checks=(
            CheckItem("acs_spv_cr_credentials", spv_status in (200, 202), "HTTP 200/202", f"HTTP {spv_status}"),
            CheckItem("cr_unauth_digest_challenge", unauth_ok, "HTTP 401 + WWW-Authenticate: Digest", f"HTTP {unauth_status} (digest={unauth_has_digest})"),
            CheckItem("cr_wrong_password_rejected", wrong_ok, "HTTP 401", f"HTTP {wrong_status}"),
            CheckItem("cr_valid_digest_triggers_inform", valid_ok, "HTTP 200/204 + 6 CONNECTION REQUEST Inform", f"HTTP {valid_status} (inform={valid_triggered_inform})"),
            CheckItem("tr181_password_write_only", write_only_empty, "len(ConnectionRequestPassword) == 0 in SOAP GPVR", str([s.parameter_value_lengths.get(pass_param) for s in gpvr_pw_steps])),
            CheckItem("tr181_username_readable", username_readable, "len(ConnectionRequestUsername) > 0 in SOAP GPVR", str([s.parameter_value_lengths.get(user_param) for s in gpvr_pw_steps])),
            CheckItem("genieacs_fault_count", no_faults, "0", str(len(faults))),
            CheckItem("pcap_captured", pcap_ok, "> 24 bytes", f"{flow_arts.pcap_size_bytes} bytes"),
        ),
        metrics={
            "cr_unauth_status": unauth_status,
            "cr_wrong_password_status": wrong_status,
            "cr_valid_digest_status": valid_status,
            "password_write_only": write_only_empty,
            "flow_step_count": len(trace.steps),
            "pcap_size_bytes": flow_arts.pcap_size_bytes,
        },
        artifacts=flow_arts.as_scorecard_artifacts(),
    )
    sc.write_json_atomic(run_artifact_dir / "tc_cwmp_live_03" / "scorecard.json")
    assert_scorecard_verdict(sc, strict_warnings=strict_warnings)


def test_tc_cwmp_live_04_get_parameter_names_subtree_refresh(
    lab_config: LabConfig,
    lab_topology: TopologyState,
    cwmp_manager: CwmpServiceManager,
    cwmp_nbi: GenieAcsNbiClient,
    capture_manager: CaptureManager,
    command_runner: CommandRunner,
    run_artifact_dir: Path,
    dry_run: bool,
    strict_warnings: bool,
) -> None:
    """TC-CWMP-LIVE-04: Verify TR-069 GetParameterNames subtree discovery (refreshObject Device.DeviceInfo)."""
    _require_physical_topology(lab_topology)
    if dry_run:
        cwmp_manager.up(backend="genieacs", mode="netns", wait_ready_s=0.0)
        return

    dev = _require_genieacs_ready(lab_config, cwmp_nbi)
    # GenieACS NBI refreshObject expects objectName without a trailing dot
    target_subtree = "Device.DeviceInfo"
    flow_cap = _create_flow_capture(
        test_slug="tc_cwmp_live_04",
        lab_config=lab_config,
        cwmp_manager=cwmp_manager,
        capture_manager=capture_manager,
        command_runner=command_runner,
        run_artifact_dir=run_artifact_dir,
        dry_run=dry_run,
        connection_request_url=dev.connection_request_url,
    )

    refresh_status = 0
    refresh_ms = 0.0
    faults: list[dict[str, object]] = []
    flow_arts: CwmpFlowArtifacts | None = None

    flow_cap.start()
    time.sleep(_CAPTURE_SETTLE_S)
    try:
        t0 = time.monotonic()
        res = cwmp_nbi.refresh_object(dev.device_id, target_subtree, connection_request=True, timeout_s=30.0)
        refresh_ms = round((time.monotonic() - t0) * 1000.0, 2)
        refresh_status = int(res["status"])
        faults = cwmp_nbi.list_faults(dev.device_id)
        time.sleep(_DEBUG_LOG_FLUSH_S)
    finally:
        flow_arts = flow_cap.stop(
            outcome="passed" if (refresh_status in (200, 202) and len(faults) == 0) else "failed",
            device_id=dev.device_id,
        )

    trace = flow_arts.trace
    gpn_req_steps = [s for s in trace.steps if s.rpc_name == "GetParameterNames"]
    gpn_resp_steps = [s for s in trace.steps if s.rpc_name == "GetParameterNamesResponse"]
    discovered_count = sum(s.parameter_count for s in gpn_resp_steps)
    gpn_ok = bool(gpn_req_steps) and bool(gpn_resp_steps) and discovered_count > 0
    clean_close = trace.rpc_counts.get("HTTP_204_END", 0) > 0
    no_faults = len(faults) == 0
    pcap_ok = (not lab_config.capture.enabled) or (flow_arts.pcap_size_bytes > 24)
    passed = (refresh_status in (200, 202)) and gpn_ok and clean_close and no_faults and pcap_ok

    sc = Scorecard(
        test_id="TC-CWMP-LIVE-04",
        title="TR-069 GetParameterNames Subtree Discovery (refreshObject)",
        verdict=Verdict.PASS if passed else Verdict.FAIL,
        summary=(
            f"Refreshed {target_subtree} in {refresh_ms} ms: HTTP {refresh_status}, "
            f"discovered {discovered_count} parameter entries, faults={len(faults)}."
        ),
        checks=(
            CheckItem("refresh_object_http_ok", refresh_status in (200, 202), "HTTP 200/202", f"HTTP {refresh_status} ({refresh_ms} ms)"),
            CheckItem("gpn_request_response_seen", gpn_ok, "GetParameterNames -> GetParameterNamesResponse (>0 items)", f"reqs={len(gpn_req_steps)}, resps={len(gpn_resp_steps)}, items={discovered_count}"),
            CheckItem("session_closed_204", clean_close, "HTTP 204 No Content", f"count={trace.rpc_counts.get('HTTP_204_END', 0)}"),
            CheckItem("genieacs_fault_count", no_faults, "0", str(len(faults))),
            CheckItem("pcap_captured", pcap_ok, "> 24 bytes", f"{flow_arts.pcap_size_bytes} bytes"),
        ),
        metrics={
            "target_subtree": target_subtree,
            "refresh_ms": refresh_ms,
            "discovered_parameter_entries": discovered_count,
            "flow_step_count": len(trace.steps),
            "pcap_size_bytes": flow_arts.pcap_size_bytes,
        },
        artifacts=flow_arts.as_scorecard_artifacts(),
    )
    sc.write_json_atomic(run_artifact_dir / "tc_cwmp_live_04" / "scorecard.json")
    assert_scorecard_verdict(sc, strict_warnings=strict_warnings)


def test_tc_cwmp_live_05_standard_cpe_soap_fault_9007_and_recovery(
    lab_config: LabConfig,
    lab_topology: TopologyState,
    cwmp_manager: CwmpServiceManager,
    cwmp_nbi: GenieAcsNbiClient,
    capture_manager: CaptureManager,
    command_runner: CommandRunner,
    run_artifact_dir: Path,
    dry_run: bool,
    strict_warnings: bool,
) -> None:
    """TC-CWMP-LIVE-05: Verify standard TR-069 CPE SOAP Fault 9003/9007 (Invalid parameter value) and recovery."""
    _require_physical_topology(lab_topology)
    if dry_run:
        cwmp_manager.up(backend="genieacs", mode="netns", wait_ready_s=0.0)
        return

    dev = _require_genieacs_ready(lab_config, cwmp_nbi)
    # TR-181 specifies Device.ManagementServer.PeriodicInformInterval as unsignedInt[1:] (0 must be rejected with 9003/9007)
    target_param = "Device.ManagementServer.PeriodicInformInterval"
    flow_cap = _create_flow_capture(
        test_slug="tc_cwmp_live_05",
        lab_config=lab_config,
        cwmp_manager=cwmp_manager,
        capture_manager=capture_manager,
        command_runner=command_runner,
        run_artifact_dir=run_artifact_dir,
        dry_run=dry_run,
        connection_request_url=dev.connection_request_url,
    )

    recorded_fault_codes: list[str] = []
    recovery_status = 0
    post_faults: list[dict[str, object]] = []
    flow_arts: CwmpFlowArtifacts | None = None

    flow_cap.start()
    time.sleep(_CAPTURE_SETTLE_S)
    try:
        try:
            try:
                cwmp_nbi.set_parameter_values(
                    dev.device_id,
                    {target_param: (0, "xsd:unsignedInt")},
                    connection_request=True,
                    timeout_s=15.0,
                )
            except NetlabError:
                pass
            time.sleep(0.5)
            recorded_fault_codes = [str(f.get("code", "")) for f in cwmp_nbi.list_faults(dev.device_id)]
        finally:
            # Clear the intentional fault and task, then prove immediate DUT session recovery
            cwmp_nbi.clear_device_faults(dev.device_id)
            cwmp_nbi.clear_device_tasks(dev.device_id)
            try:
                rec_res = cwmp_nbi.get_parameter_values(
                    dev.device_id,
                    ["Device.DeviceInfo.UpTime"],
                    connection_request=True,
                    timeout_s=15.0,
                )
                recovery_status = int(rec_res["status"])
            except NetlabError:
                recovery_status = 0
            post_faults = cwmp_nbi.list_faults(dev.device_id)
            time.sleep(_DEBUG_LOG_FLUSH_S)
    finally:
        flow_arts = flow_cap.stop(
            outcome="passed" if (recovery_status in (200, 202) and len(post_faults) == 0) else "failed",
            device_id=dev.device_id,
        )

    trace = flow_arts.trace
    has_standard_fault = any(code in (9003, 9007) for code in trace.fault_codes)
    recovery_ok = recovery_status in (200, 202) and len(post_faults) == 0
    clean_close = trace.rpc_counts.get("HTTP_204_END", 0) > 0
    pcap_ok = (not lab_config.capture.enabled) or (flow_arts.pcap_size_bytes > 24)
    passed = has_standard_fault and recovery_ok and clean_close and pcap_ok

    sc = Scorecard(
        test_id="TC-CWMP-LIVE-05",
        title="TR-069 Standard CPE SOAP Fault 9003/9007 Compliance & Post-Fault Recovery",
        verdict=Verdict.PASS if passed else Verdict.FAIL,
        summary=(
            f"Sent invalid value {target_param}=0: SOAP fault_codes={list(trace.fault_codes)}, "
            f"ACS faults={recorded_fault_codes}, recovery HTTP={recovery_status}, remaining_faults={len(post_faults)}."
        ),
        checks=(
            CheckItem("soap_fault_9003_9007_returned", has_standard_fault, "FaultCode 9003/9007 (Invalid arguments/value)", f"SOAP={list(trace.fault_codes)}, ACS={recorded_fault_codes}"),
            CheckItem("session_closed_cleanly", clean_close, "HTTP 204 No Content", f"count={trace.rpc_counts.get('HTTP_204_END', 0)}"),
            CheckItem("post_fault_recovery_ok", recovery_ok, "HTTP 200/202 & 0 faults", f"HTTP {recovery_status}, faults={len(post_faults)}"),
            CheckItem("pcap_captured", pcap_ok, "> 24 bytes", f"{flow_arts.pcap_size_bytes} bytes"),
        ),
        metrics={
            "target_param": target_param,
            "observed_soap_fault_codes": list(trace.fault_codes),
            "observed_acs_fault_codes": recorded_fault_codes,
            "recovery_status": recovery_status,
            "flow_step_count": len(trace.steps),
            "pcap_size_bytes": flow_arts.pcap_size_bytes,
        },
        artifacts=flow_arts.as_scorecard_artifacts(),
    )
    sc.write_json_atomic(run_artifact_dir / "tc_cwmp_live_05" / "scorecard.json")
    assert_scorecard_verdict(sc, strict_warnings=strict_warnings)


def test_tc_cwmp_live_06_autonomous_periodic_inform(
    lab_config: LabConfig,
    lab_topology: TopologyState,
    cwmp_manager: CwmpServiceManager,
    cwmp_nbi: GenieAcsNbiClient,
    capture_manager: CaptureManager,
    command_runner: CommandRunner,
    run_artifact_dir: Path,
    dry_run: bool,
    strict_warnings: bool,
) -> None:
    """TC-CWMP-LIVE-06: Verify autonomous TR-069 '2 PERIODIC' Inform firing without any Connection Request."""
    _require_physical_topology(lab_topology)
    if dry_run:
        cwmp_manager.up(backend="genieacs", mode="netns", wait_ready_s=0.0)
        return

    dev = _require_genieacs_ready(lab_config, cwmp_nbi)
    enable_param = "Device.ManagementServer.PeriodicInformEnable"
    interval_param = "Device.ManagementServer.PeriodicInformInterval"
    cwmp_nbi.get_parameter_values(dev.device_id, [enable_param, interval_param], connection_request=True)
    dev_before = cwmp_nbi.get_device(dev.device_id)
    orig_enable_raw = get_device_param(dev_before, enable_param) if dev_before else None
    orig_interval_raw = get_device_param(dev_before, interval_param) if dev_before else None
    orig_enable = bool(orig_enable_raw) if orig_enable_raw is not None else True
    orig_interval = int(orig_interval_raw) if orig_interval_raw is not None else 300

    test_interval = 10
    flow_cap = _create_flow_capture(
        test_slug="tc_cwmp_live_06",
        lab_config=lab_config,
        cwmp_manager=cwmp_manager,
        capture_manager=capture_manager,
        command_runner=command_runner,
        run_artifact_dir=run_artifact_dir,
        dry_run=dry_run,
        connection_request_url=dev.connection_request_url,
    )

    periodic_arrived = False
    wait_s = 0.0
    faults: list[dict[str, object]] = []
    flow_arts: CwmpFlowArtifacts | None = None
    saved_inform_preset = cwmp_nbi.get_preset("inform")

    try:
        # Temporarily suspend GenieACS's built-in 'inform' preset so it does not overwrite our 10s test interval
        if saved_inform_preset is not None:
            cwmp_nbi.delete_preset("inform")

        # Configure short periodic interval first, then start flow capture strictly for the passive wait window
        cwmp_nbi.set_parameter_values(
            dev.device_id,
            {
                enable_param: (True, "xsd:boolean"),
                interval_param: (test_interval, "xsd:unsignedInt"),
            },
            connection_request=True,
        )
        time.sleep(0.5)
        dev_base = cwmp_nbi.get_device(dev.device_id)
        baseline_inform = dev_base.last_inform if dev_base else ""

        flow_cap.start()
        time.sleep(_CAPTURE_SETTLE_S)
        try:
            t0 = time.monotonic()
            dev_periodic = cwmp_nbi.wait_for_device(
                serial_number=dev.serial_number,
                after_inform=baseline_inform,
                timeout_s=float(test_interval + 18),
                poll_interval_s=0.5,
            )
            wait_s = round(time.monotonic() - t0, 2)
            periodic_arrived = dev_periodic.last_inform > baseline_inform
            time.sleep(_DEBUG_LOG_FLUSH_S)
        except NetlabError:
            periodic_arrived = False
        finally:
            flow_arts = flow_cap.stop(
                outcome="passed" if periodic_arrived else "failed",
                device_id=dev.device_id,
            )
    finally:
        # Always restore GenieACS 'inform' preset and original periodic inform settings
        if saved_inform_preset is not None:
            cwmp_nbi.put_preset("inform", saved_inform_preset)
        cwmp_nbi.set_parameter_values(
            dev.device_id,
            {
                enable_param: (orig_enable, "xsd:boolean"),
                interval_param: (orig_interval, "xsd:unsignedInt"),
            },
            connection_request=True,
        )
        faults = cwmp_nbi.list_faults(dev.device_id)

    assert flow_arts is not None
    trace = flow_arts.trace
    has_periodic_event = "2 PERIODIC" in trace.event_codes
    no_cr_event = "6 CONNECTION REQUEST" not in trace.event_codes
    session_complete = {"Inform", "InformResponse", "EMPTY_POST", "HTTP_204_END"}.issubset(set(trace.rpc_counts.keys()))
    no_faults = len(faults) == 0
    pcap_ok = (not lab_config.capture.enabled) or (flow_arts.pcap_size_bytes > 24)
    passed = periodic_arrived and has_periodic_event and no_cr_event and session_complete and no_faults and pcap_ok

    sc = Scorecard(
        test_id="TC-CWMP-LIVE-06",
        title="TR-069 Autonomous Periodic Inform ('2 PERIODIC') Compliance",
        verdict=Verdict.PASS if passed else Verdict.FAIL,
        summary=(
            f"Autonomous Periodic Inform (interval={test_interval}s) arrived in {wait_s}s: "
            f"events={list(trace.event_codes)}, steps={len(trace.steps)}, faults={len(faults)}."
        ),
        checks=(
            CheckItem("autonomous_inform_arrived", periodic_arrived, f"within {test_interval + 18}s", f"{wait_s}s"),
            CheckItem("event_2_periodic_present", has_periodic_event, "2 PERIODIC", str(list(trace.event_codes))),
            CheckItem("no_connection_request_used", no_cr_event, "no 6 CONNECTION REQUEST", str(list(trace.event_codes))),
            CheckItem("periodic_session_complete", session_complete, "Inform->InformResponse->EMPTY_POST->204", str(sorted(trace.rpc_counts.keys()))),
            CheckItem("genieacs_fault_count", no_faults, "0", str(len(faults))),
            CheckItem("pcap_captured", pcap_ok, "> 24 bytes", f"{flow_arts.pcap_size_bytes} bytes"),
        ),
        metrics={
            "test_interval_s": test_interval,
            "observed_wait_s": wait_s,
            "restored_enable": orig_enable,
            "restored_interval_s": orig_interval,
            "flow_step_count": len(trace.steps),
            "pcap_size_bytes": flow_arts.pcap_size_bytes,
        },
        artifacts=flow_arts.as_scorecard_artifacts(),
    )
    sc.write_json_atomic(run_artifact_dir / "tc_cwmp_live_06" / "scorecard.json")
    assert_scorecard_verdict(sc, strict_warnings=strict_warnings)
