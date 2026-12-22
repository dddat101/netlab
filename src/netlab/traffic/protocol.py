"""Binary packet header and high-precision pacing helpers for netlab UDP traffic."""

from __future__ import annotations

import struct
import time

PERF_MAGIC = b"PERF"
HEADER_STRUCT = struct.Struct("!4sIId")  # 20 bytes: magic(4), stream_id(4), seq(4), timestamp(8)
HANDSHAKE_STREAM_ID = 0xFFFFFFFF
WARMUP_STREAM_ID = 0xFFFFFFFE

# 14B Ethernet + 20B IPv4 + 8B UDP = 42B L2/L3/L4 header overhead (excluding 4B FCS)
L2_IPV4_UDP_OVERHEAD_BYTES = 42
UDP_PAYLOAD_1024B_L2 = 1024 - L2_IPV4_UDP_OVERHEAD_BYTES  # 982 bytes


def udp_payload_for_l2_frame(l2_frame_bytes: int) -> int:
    """Convert target L2 Ethernet frame size (bytes) into UDP payload length."""
    payload = l2_frame_bytes - L2_IPV4_UDP_OVERHEAD_BYTES
    if payload < HEADER_STRUCT.size:
        raise ValueError(
            f"L2 frame size {l2_frame_bytes} is too small; minimum payload is {HEADER_STRUCT.size} bytes"
        )
    return payload


def pack_header(stream_id: int, seq: int, timestamp: float) -> bytes:
    """Pack the 20-byte big-endian PERF header."""
    return HEADER_STRUCT.pack(PERF_MAGIC, stream_id & 0xFFFFFFFF, seq & 0xFFFFFFFF, float(timestamp))


def unpack_header(data: bytes) -> tuple[int, int, float] | None:
    """Unpack the 20-byte PERF header, returning (stream_id, seq, timestamp) or None if invalid."""
    if len(data) < HEADER_STRUCT.size:
        return None
    magic, stream_id, seq, timestamp = HEADER_STRUCT.unpack_from(data, 0)
    if magic != PERF_MAGIC:
        return None
    return (stream_id, seq, timestamp)


def spin_sleep_until(target_ns: int) -> None:
    """Sleep accurately until `time.perf_counter_ns() >= target_ns`."""
    while True:
        remaining_ns = target_ns - time.perf_counter_ns()
        if remaining_ns <= 0:
            return
        if remaining_ns > 1_500_000:  # > 1.5 ms: yield CPU coarsely
            time.sleep((remaining_ns - 1_000_000) / 1_000_000_000.0)
