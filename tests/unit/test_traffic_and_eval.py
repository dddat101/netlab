"""Offline unit tests for netlab traffic engines, iperf3 runner, Scorecard, and Wire-Rate evaluator."""

from __future__ import annotations

import json
import socket
import threading
import time
from pathlib import Path

import pytest

from netlab.config import RemoteConfig, WireRateConfig
from netlab.eval import (
    Scorecard,
    Verdict,
    evaluate_multicast,
    evaluate_unicast_bidirectional,
    parse_iperf3_udp_json,
    render_terminal_card,
)
from netlab.runner import CommandResult, FakeCommandRunner, ProcessSupervisor
from netlab.traffic import (
    HEADER_STRUCT,
    HANDSHAKE_STREAM_ID,
    PERF_MAGIC,
    UDP_PAYLOAD_1024B_L2,
    WARMUP_STREAM_ID,
    Iperf3Runner,
    pack_header,
    unpack_header,
)
from netlab.traffic.udp_engine import (
    MulticastStatsTracker,
    run_unicast_recv,
    run_unicast_send,
)


pytestmark = pytest.mark.unit


def _free_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_perf_protocol_roundtrip_and_loopback_udp_unicast_and_multicast(tmp_path: Path) -> None:
    assert HEADER_STRUCT.size == 20
    assert PERF_MAGIC == b"PERF"
    assert UDP_PAYLOAD_1024B_L2 == 982

    raw = pack_header(stream_id=1, seq=42, timestamp=1234.5)
    assert len(raw) == 20
    assert unpack_header(raw) == (1, 42, 1234.5)
    assert unpack_header(b"BAD!" + raw[4:]) is None
    assert unpack_header(b"short") is None

    # Real loopback UDP unicast roundtrip (50 packets on ephemeral port)
    port = _free_udp_port()
    out_json = tmp_path / "unicast_recv.json"
    recv_errors: list[BaseException] = []

    def _recv_worker() -> None:
        try:
            run_unicast_recv(
                bind_ip="127.0.0.1",
                port=port,
                expected_packets=50,
                timeout_s=3.0,
                output_json=out_json,
            )
        except BaseException as exc:  # pragma: no cover - asserted below
            recv_errors.append(exc)

    thread = threading.Thread(target=_recv_worker, daemon=True)
    thread.start()
    time.sleep(0.1)

    sent = run_unicast_send(
        target_ip="127.0.0.1",
        port=port,
        rate_mbps=50.0,
        packet_count=50,
        payload_size=UDP_PAYLOAD_1024B_L2,
        warmup_packets=5,
    )
    thread.join(timeout=5.0)
    assert not thread.is_alive()
    assert not recv_errors
    assert sent["sent_packets"] == 50

    recv_doc = json.loads(out_json.read_text(encoding="utf-8"))
    assert recv_doc["unique_received"] == 50
    assert recv_doc["lost_packets"] == 0
    assert recv_doc["lost_percent"] == 0.0

    # Multicast sequence tracker ignores warmup/handshake, tracks dup & out-of-order
    tracker = MulticastStatsTracker(expected_packets=4)
    tracker.record(WARMUP_STREAM_ID, 0, 982, 1.0)
    tracker.record(HANDSHAKE_STREAM_ID, 0, 982, 1.0)
    tracker.record(1, 0, 982, 1.00)
    tracker.record(1, 2, 982, 1.01)
    tracker.record(1, 1, 982, 1.02)  # out-of-order
    tracker.record(1, 2, 982, 1.03)  # duplicate
    tracker.record(1, 3, 982, 1.04)
    summary = tracker.finalize()
    assert summary["unique_received"] == 4
    assert summary["duplicate_packets"] == 1
    assert summary["out_of_order_packets"] == 1
    assert summary["lost_packets"] == 0
    assert summary["loss_pct"] == 0.0


def test_unicast_evaluator_fails_cpu_starved_low_throughput_even_at_zero_loss_and_uses_interval_fallback(
    tmp_path: Path,
) -> None:
    low_rate = {
        "end": {
            "sum": {
                "packets": 1000,
                "lost_packets": 0,
                "lost_percent": 0.0,
                "jitter_ms": 0.1,
                "bits_per_second": 50e6,
                "bytes": 6250000,
            }
        }
    }
    sc_low = evaluate_unicast_bidirectional(
        low_rate,
        low_rate,
        mode="sequential",
        target_mbps=950.0,
        min_throughput_ratio=0.85,
    )
    assert sc_low.verdict is Verdict.FAIL
    assert sc_low.schema_version == 1

    # Empty end.sum falls back to summing intervals
    interval_only = {
        "end": {"sum": {}},
        "intervals": [
            {"sum": {"packets": 250, "lost_packets": 0, "jitter_ms": 0.15, "bits_per_second": 950e6, "bytes": 245500}},
            {"sum": {"packets": 250, "lost_packets": 0, "jitter_ms": 0.25, "bits_per_second": 950e6, "bytes": 245500}},
        ],
    }
    stats = parse_iperf3_udp_json(interval_only)
    assert stats.packets == 500
    assert stats.lost_packets == 0
    assert stats.throughput_mbps == pytest.approx(950.0, rel=1e-3)

    sc_ok = evaluate_unicast_bidirectional(
        interval_only,
        interval_only,
        mode="sequential",
        target_mbps=950.0,
    )
    assert sc_ok.verdict is Verdict.PASS
    assert sc_ok.schema_version == 1

    out_path = tmp_path / "scorecard.json"
    sc_ok.write_json_atomic(out_path)
    loaded = json.loads(out_path.read_text(encoding="utf-8"))
    assert loaded["schema_version"] == 1
    assert loaded["verdict"] == "PASS"


def test_multicast_evaluator_tracks_duplicates_and_out_of_order_and_requires_all_unique_packets() -> None:
    sc_pass = evaluate_multicast(
        {
            "expected_packets": 2000,
            "unique_received": 2000,
            "duplicate_packets": 2,
            "out_of_order_packets": 1,
            "throughput_mbps": 80.1,
        },
        expected_packets=2000,
    )
    assert sc_pass.verdict is Verdict.PASS
    assert sc_pass.schema_version == 1
    assert sc_pass.metrics["duplicate_packets"] == 2
    assert sc_pass.metrics["out_of_order_packets"] == 1

    sc_fail = evaluate_multicast(
        {
            "expected_packets": 2000,
            "unique_received": 1999,
            "duplicate_packets": 5,
            "out_of_order_packets": 0,
            "throughput_mbps": 79.9,
        },
        expected_packets=2000,
    )
    assert sc_fail.verdict is Verdict.FAIL


def test_iperf3_runner_concurrent_remote_uses_per_direction_bitrate_and_bind_dev(tmp_path: Path) -> None:
    sample_json = json.dumps(
        {
            "end": {
                "sum": {
                    "packets": 1000,
                    "lost_packets": 0,
                    "lost_percent": 0.0,
                    "jitter_ms": 0.1,
                    "bits_per_second": 940e6,
                    "bytes": 982000,
                }
            }
        }
    )

    def _handler(argv: tuple[str, ...]) -> CommandResult:
        if "ss" in argv:
            port = argv[-1].split(":")[-1]
            return CommandResult(
                argv=argv, returncode=0, stdout=f"LISTEN 0 128 0.0.0.0:{port}\n", stderr="", duration_s=0.0
            )
        if argv and argv[0] == "ssh":
            return CommandResult(argv=argv, returncode=0, stdout=sample_json, stderr="", duration_s=0.0)
        return CommandResult(argv=argv, returncode=0, stdout="", stderr="", duration_s=0.0)

    fake = FakeCommandRunner(handler=_handler)
    sup = ProcessSupervisor(fake, state_dir=tmp_path / "state")
    spawned: list[tuple[str, tuple[str, ...], str | None]] = []
    stopped: list[str] = []

    def _fake_spawn(job_id: str, argv: list[str], **kwargs: object) -> object:
        netns = kwargs.get("netns")
        spawned.append((job_id, tuple(argv), str(netns) if netns else None))
        return None

    sup.spawn = _fake_spawn  # type: ignore[method-assign]
    sup.stop = lambda job_id, grace_s=2.0: stopped.append(job_id)  # type: ignore[method-assign]

    cfg = WireRateConfig(
        bitrate="950M",
        duration_s=5,
        omit_s=2,
        unicast_mode="concurrent",
        socket_buffer="4M",
        forward_port=5002,
        reverse_port=5012,
    )
    remote = RemoteConfig(enabled=True, host="192.168.100.20", user="tester", lan_dev="eno1")
    runner = Iperf3Runner(fake, sup)
    fwd_path, rev_path = runner.run_bidirectional(
        wan_ns="ns-wan",
        wan_ip="10.10.0.1",
        lan_ns="ns-pc",
        config=cfg,
        output_dir=tmp_path / "out",
        remote=remote,
        use_remote=True,
        remote_dev="eno1",
    )

    assert fwd_path.is_file()
    assert rev_path.is_file()
    # Two iperf3 servers spawned inside ns-wan (ports 5002 & 5012) and both stopped
    assert len(spawned) == 2
    assert all(ns == "ns-wan" for _, _, ns in spawned)
    assert len(stopped) == 2

    ssh_cmds = [cmd[-1] for cmd in fake.history if cmd and cmd[0] == "ssh"]
    assert len(ssh_cmds) == 2
    fwd_cmd = next(c for c in ssh_cmds if "-p 5002" in c)
    rev_cmd = next(c for c in ssh_cmds if "-p 5012" in c)
    assert "-b 950M" in fwd_cmd and "-l 982" in fwd_cmd and "-w 4M" in fwd_cmd
    assert "--bind-dev eno1" in fwd_cmd and " -R " in f" {fwd_cmd} " and "-J" in fwd_cmd
    assert "-b 950M" in rev_cmd and "-l 982" in rev_cmd and "-w 4M" in rev_cmd
    assert "--bind-dev eno1" in rev_cmd and " -R " not in f" {rev_cmd} " and "-J" in rev_cmd


def test_terminal_card_renders_plain_text_without_ansi_when_non_tty() -> None:
    sc = evaluate_multicast(
        {
            "expected_packets": 2000,
            "unique_received": 2000,
            "duplicate_packets": 0,
            "out_of_order_packets": 0,
            "throughput_mbps": 80.2,
        },
        expected_packets=2000,
    )
    plain = render_terminal_card(sc, use_color=False)
    assert "\x1b[" not in plain
    assert "PASS" in plain
    assert "TC-WR-02" in plain

    colored = render_terminal_card(sc, use_color=True)
    assert "\x1b[" in colored
    assert "PASS" in colored
