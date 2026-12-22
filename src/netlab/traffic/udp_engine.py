"""Pure-Python UDP unicast and multicast sender/receiver using the PERF protocol."""

from __future__ import annotations

import argparse
import json
import os
import socket
import struct
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

from netlab.config.models import preserve_sudo_owner

from .protocol import (
    HANDSHAKE_STREAM_ID,
    HEADER_STRUCT,
    L2_IPV4_UDP_OVERHEAD_BYTES,
    UDP_PAYLOAD_1024B_L2,
    WARMUP_STREAM_ID,
    pack_header,
    spin_sleep_until,
    unpack_header,
)


def write_json_atomic(path: Path, payload: Mapping[str, Any]) -> Path:
    """Atomically persist JSON output to disk."""
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, 0o644)
        preserve_sudo_owner(Path(tmp_name))
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    return path


class MulticastStatsTracker:
    """Tracks unique sequence numbers, duplicates, out-of-order packets, and throughput."""

    def __init__(self, expected_packets: int) -> None:
        self.expected_packets = max(0, int(expected_packets))
        self.seen_seqs: set[int] = set()
        self.max_seq: int = -1
        self.received_total: int = 0
        self.duplicate_packets: int = 0
        self.out_of_order_packets: int = 0
        self.warmup_packets: int = 0
        self.total_payload_bytes: int = 0
        self.first_rx_ts: float | None = None
        self.last_rx_ts: float | None = None

    def record(self, stream_id: int, seq: int, payload_len: int, rx_ts: float) -> bool:
        """Record a parsed PERF datagram. Returns True if packet is counted as data."""
        if stream_id in (WARMUP_STREAM_ID, HANDSHAKE_STREAM_ID):
            self.warmup_packets += 1
            return False

        self.received_total += 1
        self.total_payload_bytes += payload_len
        if self.first_rx_ts is None:
            self.first_rx_ts = rx_ts
        self.last_rx_ts = rx_ts

        if seq in self.seen_seqs:
            self.duplicate_packets += 1
        else:
            if seq < self.max_seq:
                self.out_of_order_packets += 1
            else:
                self.max_seq = seq
            self.seen_seqs.add(seq)
        return True

    @property
    def unique_received(self) -> int:
        return len(self.seen_seqs)

    def finalize(self) -> dict[str, Any]:
        unique = self.unique_received
        expected = self.expected_packets
        lost = max(0, expected - unique) if expected > 0 else 0
        loss_pct = (lost / expected * 100.0) if expected > 0 else 0.0
        duration_s = 0.0
        if self.first_rx_ts is not None and self.last_rx_ts is not None:
            duration_s = max(0.0, self.last_rx_ts - self.first_rx_ts)

        # Compute L2 wire throughput using received unique/total bytes + L2 overhead
        l2_bytes = self.total_payload_bytes + (self.received_total * L2_IPV4_UDP_OVERHEAD_BYTES)
        throughput_mbps = (l2_bytes * 8.0 / duration_s / 1_000_000.0) if duration_s > 0 else 0.0
        return {
            "expected_packets": expected,
            "unique_received": unique,
            "received_total": self.received_total,
            "warmup_packets": self.warmup_packets,
            "duplicate_packets": self.duplicate_packets,
            "out_of_order_packets": self.out_of_order_packets,
            "lost_packets": lost,
            "loss_pct": round(loss_pct, 6),
            "lost_percent": round(loss_pct, 6),
            "duration_s": round(duration_s, 6),
            "total_payload_bytes": self.total_payload_bytes,
            "throughput_mbps": round(throughput_mbps, 3),
            "bits_per_second": round(throughput_mbps * 1_000_000.0, 2),
        }


def _configure_socket_buffer(sock: socket.socket, opt: int, size_bytes: int) -> None:
    try:
        sock.setsockopt(socket.SOL_SOCKET, opt, size_bytes)
    except OSError:
        pass


def _receive_perf_loop(
    sock: socket.socket,
    *,
    expected_packets: int,
    timeout_s: float,
    output_json: Path | None,
) -> dict[str, Any]:
    tracker = MulticastStatsTracker(expected_packets=expected_packets)
    sock.settimeout(min(0.25, max(0.05, timeout_s)))
    idle_deadline = time.monotonic() + timeout_s
    max_deadline = time.monotonic() + max(timeout_s * 4.0, timeout_s + 10.0)

    while True:
        now = time.monotonic()
        if expected_packets > 0 and tracker.unique_received >= expected_packets:
            break
        if now >= idle_deadline or now >= max_deadline:
            break
        try:
            data, _ = sock.recvfrom(65535)
        except socket.timeout:
            continue

        parsed = unpack_header(data)
        if parsed is None:
            continue
        stream_id, seq, _ = parsed
        rx_ts = time.perf_counter()
        if tracker.record(stream_id, seq, len(data), rx_ts):
            idle_deadline = time.monotonic() + timeout_s

    summary = tracker.finalize()
    if output_json is not None:
        write_json_atomic(output_json, summary)
    return summary


def run_unicast_recv(
    *,
    bind_ip: str,
    port: int,
    expected_packets: int,
    timeout_s: float = 5.0,
    output_json: Path | None = None,
    handshake_target: tuple[str, int] | None = None,
    rcvbuf: int = 16 * 1024 * 1024,
) -> dict[str, Any]:
    """Receive PERF unicast UDP packets (with optional NAT hole-punch handshake) and write JSON."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        _configure_socket_buffer(sock, socket.SO_RCVBUF, rcvbuf)
        sock.bind((bind_ip or "0.0.0.0", port))
        if handshake_target is not None:
            hs_pkt = pack_header(HANDSHAKE_STREAM_ID, 0, time.perf_counter())
            for _ in range(5):
                sock.sendto(hs_pkt, handshake_target)
                time.sleep(0.02)
        return _receive_perf_loop(
            sock,
            expected_packets=expected_packets,
            timeout_s=timeout_s,
            output_json=output_json,
        )


def _send_paced_packets(
    sock: socket.socket,
    dest: tuple[str, int],
    *,
    rate_mbps: float,
    packet_count: int,
    payload_size: int,
    warmup_packets: int,
    stream_id: int,
) -> dict[str, Any]:
    if payload_size < HEADER_STRUCT.size:
        raise ValueError(f"payload_size ({payload_size}) must be >= {HEADER_STRUCT.size}")
    padding = b"\x5a" * (payload_size - HEADER_STRUCT.size)

    # Warmup burst to prime ARP/FDB/IGMP forwarding state before measurement
    for seq in range(max(0, warmup_packets)):
        pkt = pack_header(WARMUP_STREAM_ID, seq, time.perf_counter()) + padding
        sock.sendto(pkt, dest)
        if warmup_packets > 0:
            time.sleep(0.001)

    l2_frame_bits = (payload_size + L2_IPV4_UDP_OVERHEAD_BYTES) * 8
    interval_ns = int(l2_frame_bits / (rate_mbps * 1_000_000.0) * 1_000_000_000.0) if rate_mbps > 0 else 0

    start_ns = time.perf_counter_ns()
    next_send_ns = start_ns
    for seq in range(max(0, packet_count)):
        if interval_ns > 0 and seq > 0:
            next_send_ns += interval_ns
            spin_sleep_until(next_send_ns)
        pkt = pack_header(stream_id, seq, time.perf_counter()) + padding
        sock.sendto(pkt, dest)
    elapsed_s = max(1e-9, (time.perf_counter_ns() - start_ns) / 1_000_000_000.0)
    achieved_mbps = (packet_count * l2_frame_bits) / elapsed_s / 1_000_000.0
    return {
        "sent_packets": packet_count,
        "warmup_packets": warmup_packets,
        "payload_size": payload_size,
        "target_rate_mbps": rate_mbps,
        "achieved_send_mbps": round(achieved_mbps, 3),
        "elapsed_s": round(elapsed_s, 6),
    }


def run_unicast_send(
    *,
    target_ip: str,
    port: int,
    rate_mbps: float,
    packet_count: int,
    payload_size: int = UDP_PAYLOAD_1024B_L2,
    warmup_packets: int = 0,
    stream_id: int = 1,
    bind_ip: str = "",
    wait_handshake_port: int = 0,
    handshake_timeout_s: float = 5.0,
    sndbuf: int = 16 * 1024 * 1024,
) -> dict[str, Any]:
    """Send paced PERF unicast UDP packets (optionally waiting for NAT handshake peer)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        _configure_socket_buffer(sock, socket.SO_SNDBUF, sndbuf)
        dest: tuple[str, int] = (target_ip, port)
        if wait_handshake_port > 0:
            sock.bind((bind_ip or "0.0.0.0", wait_handshake_port))
            sock.settimeout(handshake_timeout_s)
            deadline = time.monotonic() + handshake_timeout_s
            while time.monotonic() < deadline:
                try:
                    data, peer = sock.recvfrom(4096)
                except socket.timeout:
                    break
                parsed = unpack_header(data)
                if parsed is not None and parsed[0] == HANDSHAKE_STREAM_ID:
                    dest = peer
                    break
            sock.settimeout(None)
        elif bind_ip:
            sock.bind((bind_ip, 0))
        return _send_paced_packets(
            sock,
            dest,
            rate_mbps=rate_mbps,
            packet_count=packet_count,
            payload_size=payload_size,
            warmup_packets=warmup_packets,
            stream_id=stream_id,
        )


def run_mcast_recv(
    *,
    group_ip: str,
    port: int,
    iface_ip: str = "0.0.0.0",
    expected_packets: int = 2000,
    timeout_s: float = 5.0,
    output_json: Path | None = None,
    rcvbuf: int = 16 * 1024 * 1024,
) -> dict[str, Any]:
    """Join an IPv4 multicast group, receive PERF packets, and write summary JSON."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        _configure_socket_buffer(sock, socket.SO_RCVBUF, rcvbuf)
        sock.bind(("", port))
        mreq = struct.pack("4s4s", socket.inet_aton(group_ip), socket.inet_aton(iface_ip or "0.0.0.0"))
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        try:
            return _receive_perf_loop(
                sock,
                expected_packets=expected_packets,
                timeout_s=timeout_s,
                output_json=output_json,
            )
        finally:
            try:
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_DROP_MEMBERSHIP, mreq)
            except OSError:
                pass


def run_mcast_send(
    *,
    group_ip: str,
    port: int,
    iface_ip: str = "",
    rate_mbps: float = 80.0,
    packet_count: int = 2000,
    payload_size: int = UDP_PAYLOAD_1024B_L2,
    warmup_packets: int = 30,
    ttl: int = 4,
    stream_id: int = 1,
    sndbuf: int = 16 * 1024 * 1024,
) -> dict[str, Any]:
    """Send paced PERF IPv4 multicast UDP packets."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP) as sock:
        _configure_socket_buffer(sock, socket.SO_SNDBUF, sndbuf)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, struct.pack("B", max(1, min(255, ttl))))
        if iface_ip:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(iface_ip))
        return _send_paced_packets(
            sock,
            (group_ip, port),
            rate_mbps=rate_mbps,
            packet_count=packet_count,
            payload_size=payload_size,
            warmup_packets=warmup_packets,
            stream_id=stream_id,
        )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python3 -m netlab.traffic.udp_engine")
    sub = parser.add_subparsers(dest="mode", required=True)

    u_recv = sub.add_parser("unicast-recv")
    u_recv.add_argument("--bind-ip", default="0.0.0.0")
    u_recv.add_argument("--port", type=int, required=True)
    u_recv.add_argument("--expected", type=int, required=True)
    u_recv.add_argument("--timeout", type=float, default=5.0)
    u_recv.add_argument("--handshake-ip", default="")
    u_recv.add_argument("--handshake-port", type=int, default=0)
    u_recv.add_argument("--output-json", required=True)

    u_send = sub.add_parser("unicast-send")
    u_send.add_argument("--target-ip", required=True)
    u_send.add_argument("--port", type=int, required=True)
    u_send.add_argument("--rate-mbps", type=float, required=True)
    u_send.add_argument("--packets", type=int, required=True)
    u_send.add_argument("--payload-size", type=int, default=UDP_PAYLOAD_1024B_L2)
    u_send.add_argument("--warmup", type=int, default=0)
    u_send.add_argument("--bind-ip", default="")
    u_send.add_argument("--wait-handshake-port", type=int, default=0)
    u_send.add_argument("--output-json", default="")

    m_recv = sub.add_parser("mcast-recv")
    m_recv.add_argument("--group-ip", required=True)
    m_recv.add_argument("--port", type=int, required=True)
    m_recv.add_argument("--iface-ip", default="0.0.0.0")
    m_recv.add_argument("--expected", type=int, default=2000)
    m_recv.add_argument("--timeout", type=float, default=5.0)
    m_recv.add_argument("--output-json", required=True)

    m_send = sub.add_parser("mcast-send")
    m_send.add_argument("--group-ip", required=True)
    m_send.add_argument("--port", type=int, required=True)
    m_send.add_argument("--iface-ip", default="")
    m_send.add_argument("--rate-mbps", type=float, default=80.0)
    m_send.add_argument("--packets", type=int, default=2000)
    m_send.add_argument("--payload-size", type=int, default=UDP_PAYLOAD_1024B_L2)
    m_send.add_argument("--warmup", type=int, default=30)
    m_send.add_argument("--ttl", type=int, default=4)
    m_send.add_argument("--output-json", default="")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.mode == "unicast-recv":
        hs_target = (args.handshake_ip, args.handshake_port) if args.handshake_ip and args.handshake_port else None
        res = run_unicast_recv(
            bind_ip=args.bind_ip,
            port=args.port,
            expected_packets=args.expected,
            timeout_s=args.timeout,
            output_json=Path(args.output_json),
            handshake_target=hs_target,
        )
    elif args.mode == "unicast-send":
        res = run_unicast_send(
            target_ip=args.target_ip,
            port=args.port,
            rate_mbps=args.rate_mbps,
            packet_count=args.packets,
            payload_size=args.payload_size,
            warmup_packets=args.warmup,
            bind_ip=args.bind_ip,
            wait_handshake_port=args.wait_handshake_port,
        )
        if args.output_json:
            write_json_atomic(Path(args.output_json), res)
    elif args.mode == "mcast-recv":
        res = run_mcast_recv(
            group_ip=args.group_ip,
            port=args.port,
            iface_ip=args.iface_ip,
            expected_packets=args.expected,
            timeout_s=args.timeout,
            output_json=Path(args.output_json),
        )
    elif args.mode == "mcast-send":
        res = run_mcast_send(
            group_ip=args.group_ip,
            port=args.port,
            iface_ip=args.iface_ip,
            rate_mbps=args.rate_mbps,
            packet_count=args.packets,
            payload_size=args.payload_size,
            warmup_packets=args.warmup,
            ttl=args.ttl,
        )
        if args.output_json:
            write_json_atomic(Path(args.output_json), res)
    else:  # pragma: no cover
        return 2
    sys.stdout.write(json.dumps(res) + "\n")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
