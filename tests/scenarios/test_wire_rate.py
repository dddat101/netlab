"""Wire-Rate Forwarding Scenarios (TC-WR-01 Bidirectional Unicast & TC-WR-02 Multicast)."""

from __future__ import annotations

import json
import shutil
import sys
import time
from pathlib import Path

import pytest

from netlab.capture import CaptureManager, CapturePoint
from netlab.config import LabConfig, parse_rate_to_bps
from netlab.config.models import preserve_sudo_owner
from netlab.eval import (
    evaluate_multicast,
    evaluate_unicast_bidirectional,
    render_terminal_card,
)
from netlab.exceptions import ConfigError
from netlab.infra import TopologyState
from netlab.pytest_plugin import assert_scorecard_verdict
from netlab.runner import CommandRunner, DryRunRunner, NetnsRunner, ProcessSupervisor
from netlab.traffic import Iperf3Runner, udp_payload_for_l2_frame

pytestmark = [pytest.mark.scenario, pytest.mark.wire_rate]


def _python_child_env(cfg: LabConfig) -> dict[str, str]:
    src_dir = str(cfg.paths.repo_root / "src")
    return {"PYTHONPATH": src_dir}


def _resolve_ns_ipv4(runner: CommandRunner, netns: str, iface: str, fallback: str) -> str:
    """Read live IPv4 address from a namespace interface (supports DHCP-assigned leases)."""
    if isinstance(runner, DryRunRunner):
        return fallback
    res = NetnsRunner(netns, runner).run(["ip", "-j", "-4", "addr", "show", "dev", iface], check=False)
    if res.returncode == 0 and res.stdout.strip():
        try:
            items = json.loads(res.stdout)
            for item in items:
                for addr in item.get("addr_info", []):
                    local = addr.get("local")
                    if isinstance(local, str) and local:
                        return local
        except (json.JSONDecodeError, TypeError):
            pass
    return fallback


def _tune_socket_buffers(runner: CommandRunner) -> None:
    if isinstance(runner, DryRunRunner):
        return
    for key in ("net.core.rmem_max=67108864", "net.core.wmem_max=67108864"):
        runner.run(["sysctl", "-w", key], check=False)


def _resolve_unicast_engine(cfg: LabConfig) -> str:
    requested = cfg.wire_rate.engine.strip().lower()
    if cfg.remote.enabled and requested == "python":
        raise ConfigError("Remote mode (--remote) supports iperf3 only in Phase 1; python fallback is not supported")
    if requested == "iperf3":
        return "iperf3"
    if requested == "python":
        return "python"
    if shutil.which("iperf3"):
        return "iperf3"
    if cfg.remote.enabled:
        return "iperf3"
    return "python"


def _run_python_unicast_bidirectional(
    cfg: LabConfig,
    runner: CommandRunner,
    supervisor: ProcessSupervisor,
    out_dir: Path,
) -> tuple[Path, Path]:
    """Pure-Python fallback for bidirectional UDP unicast wire-rate."""
    out_dir.mkdir(parents=True, exist_ok=True)
    fwd_json = out_dir / "python_forward.json"
    rev_json = out_dir / "python_reverse.json"
    env = _python_child_env(cfg)

    wr = cfg.wire_rate
    rate_mbps = parse_rate_to_bps(wr.bitrate) / 1_000_000.0
    payload_size = udp_payload_for_l2_frame(wr.packet_size)
    l2_bits = wr.packet_size * 8
    packet_count = max(100, int((rate_mbps * 1_000_000.0 * wr.duration_s) / l2_bits))
    timeout_s = max(3.0, float(wr.duration_s) + 3.0)

    # Forward: WAN -> LAN (ns-pc punches NAT hole to ns-wan, ns-wan sends to observed peer)
    fwd_send_job = "py-unicast-fwd-send"
    fwd_recv_job = "py-unicast-fwd-recv"
    supervisor.spawn(
        fwd_send_job,
        [
            sys.executable,
            "-m",
            "netlab.traffic.udp_engine",
            "unicast-send",
            "--target-ip",
            _resolve_ns_ipv4(runner, cfg.topology.pc_ns, "eth0", cfg.lan.pc_ip),
            "--port",
            str(wr.forward_port),
            "--bind-ip",
            cfg.wan.ipv4_ip,
            "--wait-handshake-port",
            str(wr.forward_port),
            "--rate-mbps",
            str(rate_mbps),
            "--packets",
            str(packet_count),
            "--payload-size",
            str(payload_size),
            "--warmup",
            "10",
        ],
        netns=cfg.topology.wan_ns,
        log_path=out_dir / "python_forward_send.log",
        env=env,
    )
    try:
        supervisor.wait_port_listening(cfg.topology.wan_ns, "udp", wr.forward_port, timeout_s=3.0)
        supervisor.spawn(
            fwd_recv_job,
            [
                sys.executable,
                "-m",
                "netlab.traffic.udp_engine",
                "unicast-recv",
                "--bind-ip",
                "0.0.0.0",
                "--port",
                str(wr.forward_port),
                "--handshake-ip",
                cfg.wan.ipv4_ip,
                "--handshake-port",
                str(wr.forward_port),
                "--expected",
                str(packet_count),
                "--timeout",
                str(timeout_s),
                "--output-json",
                str(fwd_json),
            ],
            netns=cfg.topology.pc_ns,
            log_path=out_dir / "python_forward_recv.log",
            env=env,
        )
        supervisor.wait(fwd_send_job, timeout_s=timeout_s + 10.0)
        supervisor.wait(fwd_recv_job, timeout_s=timeout_s + 5.0)
    finally:
        supervisor.stop(fwd_recv_job, grace_s=1.0)
        supervisor.stop(fwd_send_job, grace_s=1.0)

    # Reverse: LAN -> WAN (ns-pc sends to ns-wan)
    rev_job = "py-unicast-rev-recv"
    supervisor.spawn(
        rev_job,
        [
            sys.executable,
            "-m",
            "netlab.traffic.udp_engine",
            "unicast-recv",
            "--bind-ip",
            cfg.wan.ipv4_ip,
            "--port",
            str(wr.reverse_port),
            "--expected",
            str(packet_count),
            "--timeout",
            str(timeout_s),
            "--output-json",
            str(rev_json),
        ],
        netns=cfg.topology.wan_ns,
        log_path=out_dir / "python_reverse_recv.log",
        env=env,
    )
    try:
        supervisor.wait_port_listening(cfg.topology.wan_ns, "udp", wr.reverse_port, timeout_s=3.0)
        NetnsRunner(cfg.topology.pc_ns, runner).run(
            [
                sys.executable,
                "-m",
                "netlab.traffic.udp_engine",
                "unicast-send",
                "--target-ip",
                cfg.wan.ipv4_ip,
                "--port",
                str(wr.reverse_port),
                "--rate-mbps",
                str(rate_mbps),
                "--packets",
                str(packet_count),
                "--payload-size",
                str(payload_size),
                "--warmup",
                "10",
            ],
            check=True,
            env=env,
        )
        supervisor.wait(rev_job, timeout_s=timeout_s + 5.0)
    finally:
        supervisor.stop(rev_job, grace_s=1.0)

    return fwd_json, rev_json


@pytest.mark.unicast
def test_tc_wr_01_bidirectional_unicast_wire_rate(
    lab_config: LabConfig,
    lab_topology: TopologyState,
    command_runner: CommandRunner,
    process_supervisor: ProcessSupervisor,
    capture_manager: CaptureManager,
    run_artifact_dir: Path,
    dry_run: bool,
    strict_warnings: bool,
) -> None:
    """TC-WR-01: Bidirectional UDP unicast wire-rate forwarding (WAN <-> LAN)."""
    _tune_socket_buffers(command_runner)
    wr = lab_config.wire_rate
    tc_dir = run_artifact_dir / "tc_wr_01"
    if not dry_run:
        tc_dir.mkdir(parents=True, exist_ok=True)
        preserve_sudo_owner(tc_dir)
    engine = _resolve_unicast_engine(lab_config)

    active_capture = None
    if lab_config.capture.enabled and not dry_run:
        bpf = f"udp port {wr.forward_port} or udp port {wr.reverse_port}"
        points = [
            CapturePoint(
                name="wan",
                netns=lab_config.topology.wan_ns,
                interface="eth0",
                bpf=bpf,
                snaplen=lab_config.capture.snaplen,
            )
        ]
        if not lab_config.remote.enabled:
            points.append(
                CapturePoint(
                    name="lan",
                    netns=lab_config.topology.pc_ns,
                    interface="eth0",
                    bpf=bpf,
                    snaplen=lab_config.capture.snaplen,
                )
            )
        active_capture = capture_manager.start_capture("tc_wr_01_unicast", points)
        time.sleep(0.2)

    outcome = "failed"
    try:
        if dry_run:
            outcome = "dry-run"
            return

        if engine == "iperf3":
            iperf = Iperf3Runner(command_runner, process_supervisor)
            fwd_path, rev_path = iperf.run_bidirectional(
                wan_ns=lab_config.topology.wan_ns,
                wan_ip=lab_config.wan.ipv4_ip,
                lan_ns=lab_config.topology.pc_ns,
                config=wr,
                output_dir=tc_dir,
                remote=lab_config.remote if lab_config.remote.enabled else None,
                use_remote=lab_config.remote.enabled,
                remote_dev=lab_config.remote.lan_dev if lab_config.remote.enabled else None,
            )
        else:
            fwd_path, rev_path = _run_python_unicast_bidirectional(
                lab_config,
                command_runner,
                process_supervisor,
                tc_dir,
            )

        target_mbps = parse_rate_to_bps(wr.bitrate) / 1_000_000.0
        scorecard = evaluate_unicast_bidirectional(
            fwd_path,
            rev_path,
            mode=wr.unicast_mode,
            target_mbps=target_mbps,
            max_loss_pct=wr.max_loss_pct,
            min_throughput_ratio=wr.min_throughput_ratio,
            artifacts={
                "forward_raw": str(fwd_path),
                "reverse_raw": str(rev_path),
                "scorecard": str(tc_dir / "scorecard.json"),
            },
        )
        scorecard.write_json_atomic(tc_dir / "scorecard.json")
        print("\n" + render_terminal_card(scorecard))
        assert_scorecard_verdict(scorecard, strict_warnings=strict_warnings)
        outcome = "passed"
    finally:
        if active_capture is not None:
            capture_manager.stop_capture(active_capture, outcome=outcome)


@pytest.mark.multicast
def test_tc_wr_02_multicast_forwarding(
    lab_config: LabConfig,
    lab_topology: TopologyState,
    command_runner: CommandRunner,
    process_supervisor: ProcessSupervisor,
    capture_manager: CaptureManager,
    run_artifact_dir: Path,
    dry_run: bool,
    strict_warnings: bool,
) -> None:
    """TC-WR-02: IPv4 multicast forwarding (1024B L2 frames, WAN -> STB)."""
    _tune_socket_buffers(command_runner)
    wr = lab_config.wire_rate
    tc_dir = run_artifact_dir / "tc_wr_02"
    if not dry_run:
        tc_dir.mkdir(parents=True, exist_ok=True)
        preserve_sudo_owner(tc_dir)
    mcast_json = tc_dir / "multicast_recv.json"
    payload_size = udp_payload_for_l2_frame(wr.packet_size)
    env = _python_child_env(lab_config)

    active_capture = None
    if lab_config.capture.enabled and not dry_run:
        bpf = f"udp port {wr.mcast_port}"
        points = [
            CapturePoint(
                name="wan",
                netns=lab_config.topology.wan_ns,
                interface="eth0",
                bpf=bpf,
                snaplen=lab_config.capture.snaplen,
            ),
            CapturePoint(
                name="stb",
                netns=lab_config.topology.stb_ns,
                interface="eth0",
                bpf=bpf,
                snaplen=lab_config.capture.snaplen,
            ),
        ]
        active_capture = capture_manager.start_capture("tc_wr_02_multicast", points)
        time.sleep(0.2)

    fwd_job: str | None = None
    recv_job = "mcast-stb-recv"
    outcome = "failed"
    try:
        if dry_run:
            outcome = "dry-run"
            return

        # In virtual mode, run userspace multicast forwarder inside ns-dut
        if lab_config.topology.dut_ns in lab_topology.namespaces:
            fwd_job = "mcast-dut-forwarder"
            process_supervisor.spawn(
                fwd_job,
                [
                    sys.executable,
                    "-m",
                    "netlab.traffic.mcast_forwarder",
                    "--group-ip",
                    wr.mcast_group,
                    "--port",
                    str(wr.mcast_port),
                    "--wan-if-ip",
                    lab_config.wan.dut_wan_ip,
                    "--lan-if-ip",
                    lab_config.lan.gateway_ip,
                    "--duration",
                    str(wr.mcast_timeout_s + 20.0),
                ],
                netns=lab_config.topology.dut_ns,
                log_path=tc_dir / "mcast_forwarder.log",
                env=env,
            )
            process_supervisor.wait_port_listening(
                lab_config.topology.dut_ns,
                "udp",
                wr.mcast_port,
                timeout_s=3.0,
            )

        # Start multicast receiver inside ns-stb (resolving live DHCP/static IP dynamically)
        stb_ip = _resolve_ns_ipv4(command_runner, lab_config.topology.stb_ns, "eth0", lab_config.lan.stb_ip)
        process_supervisor.spawn(
            recv_job,
            [
                sys.executable,
                "-m",
                "netlab.traffic.udp_engine",
                "mcast-recv",
                "--group-ip",
                wr.mcast_group,
                "--port",
                str(wr.mcast_port),
                "--iface-ip",
                stb_ip,
                "--expected",
                str(wr.mcast_packets),
                "--timeout",
                str(wr.mcast_timeout_s),
                "--output-json",
                str(mcast_json),
            ],
            netns=lab_config.topology.stb_ns,
            log_path=tc_dir / "mcast_recv.log",
            env=env,
        )
        process_supervisor.wait_port_listening(
            lab_config.topology.stb_ns,
            "udp",
            wr.mcast_port,
            timeout_s=3.0,
        )
        # Brief settle for IGMP report propagation
        time.sleep(0.3)

        # Send multicast burst from ns-wan
        NetnsRunner(lab_config.topology.wan_ns, command_runner).run(
            [
                sys.executable,
                "-m",
                "netlab.traffic.udp_engine",
                "mcast-send",
                "--group-ip",
                wr.mcast_group,
                "--port",
                str(wr.mcast_port),
                "--iface-ip",
                lab_config.wan.ipv4_ip,
                "--rate-mbps",
                str(wr.mcast_rate_mbps),
                "--packets",
                str(wr.mcast_packets),
                "--payload-size",
                str(payload_size),
                "--warmup",
                str(wr.mcast_warmup_packets),
                "--output-json",
                str(tc_dir / "multicast_send.json"),
            ],
            check=True,
            timeout_s=max(30.0, wr.mcast_timeout_s + 20.0),
            env=env,
        )

        process_supervisor.wait(recv_job, timeout_s=wr.mcast_timeout_s + 10.0)

        scorecard = evaluate_multicast(
            mcast_json,
            expected_packets=wr.mcast_packets,
            max_loss_pct=wr.max_loss_pct,
            artifacts={
                "multicast_recv": str(mcast_json),
                "multicast_send": str(tc_dir / "multicast_send.json"),
                "scorecard": str(tc_dir / "scorecard.json"),
            },
        )
        scorecard.write_json_atomic(tc_dir / "scorecard.json")
        print("\n" + render_terminal_card(scorecard))
        assert_scorecard_verdict(scorecard, strict_warnings=strict_warnings)
        outcome = "passed"
    finally:
        process_supervisor.stop(recv_job, grace_s=1.0)
        if fwd_job is not None:
            process_supervisor.stop(fwd_job, grace_s=1.0)
        if active_capture is not None:
            capture_manager.stop_capture(active_capture, outcome=outcome)
