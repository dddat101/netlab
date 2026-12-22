"""Lightweight userspace IPv4 multicast forwarder for virtual DUT namespace (ns-dut)."""

from __future__ import annotations

import argparse
import signal
import socket
import struct
import time
from typing import Sequence


def run_forwarder(
    *,
    group_ip: str,
    port: int,
    wan_if_ip: str,
    lan_if_ip: str,
    duration_s: float = 30.0,
    ttl: int = 4,
    buf_bytes: int = 16 * 1024 * 1024,
) -> int:
    """Join multicast group on WAN interface and forward datagrams out LAN interface."""
    stop_flag = False

    def _handle_stop(_signum: int, _frame: object) -> None:
        nonlocal stop_flag
        stop_flag = True

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    forwarded = 0
    with (
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP) as rx_sock,
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP) as tx_sock,
    ):
        rx_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        for sock, opt in ((rx_sock, socket.SO_RCVBUF), (tx_sock, socket.SO_SNDBUF)):
            try:
                sock.setsockopt(socket.SOL_SOCKET, opt, buf_bytes)
            except OSError:
                pass

        rx_sock.bind(("", port))
        mreq = struct.pack("4s4s", socket.inet_aton(group_ip), socket.inet_aton(wan_if_ip))
        rx_sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        rx_sock.settimeout(0.25)

        tx_sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(lan_if_ip))
        tx_sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, struct.pack("b", ttl))
        tx_sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 0)

        deadline = time.monotonic() + max(0.5, duration_s)
        dest = (group_ip, port)
        try:
            while not stop_flag and time.monotonic() < deadline:
                try:
                    data, _ = rx_sock.recvfrom(65535)
                except socket.timeout:
                    continue
                tx_sock.sendto(data, dest)
                forwarded += 1
        finally:
            try:
                rx_sock.setsockopt(socket.IPPROTO_IP, socket.IP_DROP_MEMBERSHIP, mreq)
            except OSError:
                pass
    return forwarded


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m netlab.traffic.mcast_forwarder")
    parser.add_argument("--group-ip", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--wan-if-ip", required=True)
    parser.add_argument("--lan-if-ip", required=True)
    parser.add_argument("--duration", type=float, default=30.0)
    parser.add_argument("--ttl", type=int, default=4)
    args = parser.parse_args(argv)
    run_forwarder(
        group_ip=args.group_ip,
        port=args.port,
        wan_if_ip=args.wan_if_ip,
        lan_if_ip=args.lan_if_ip,
        duration_s=args.duration,
        ttl=args.ttl,
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
