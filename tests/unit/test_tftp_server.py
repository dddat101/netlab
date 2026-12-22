"""Offline unit tests for netlab.infra.tftp_server (RFC 1350 / RFC 2347)."""

from __future__ import annotations

import socket
import struct
import threading
from pathlib import Path

import pytest

from netlab.infra.tftp_server import (
    ERR_ACCESS_VIOLATION,
    ERR_FILE_NOT_FOUND,
    OPCODE_ACK,
    OPCODE_DATA,
    OPCODE_ERROR,
    OPCODE_OACK,
    OPCODE_RRQ,
    OPCODE_WRQ,
    TftpServer,
    sanitize_tftp_filename,
)


pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("name", "expected_valid"),
    [
        ("syslog.log", True),
        ("gwapi_test-01.log", True),
        ("", False),
        (".", False),
        ("..", False),
        (".hidden", False),
        ("../etc/passwd", False),
        ("dir/file.log", False),
        ("dir\\file.log", False),
        ("foo..bar.log", False),
        ("a" * 256, False),
    ],
)
def test_sanitize_tftp_filename(tmp_path: Path, name: str, expected_valid: bool) -> None:
    resolved = sanitize_tftp_filename(name, tmp_path)
    if expected_valid:
        assert resolved == (tmp_path / name).resolve()
    else:
        assert resolved is None


def _start_server(tmp_path: Path, *, allow_write: bool = True) -> tuple[TftpServer, threading.Thread, tuple[str, int]]:
    server = TftpServer(
        tmp_path,
        bind_addresses=("127.0.0.1",),
        port=0,
        allow_write=allow_write,
        timeout_s=1.0,
        max_retries=2,
    )
    server.bind()
    addr = server.bound_addresses[0]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, addr


def test_tftp_server_wrq_multiblock_duplicate_ack_and_rrq_roundtrip(tmp_path: Path) -> None:
    server, thread, addr = _start_server(tmp_path, allow_write=True)
    client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    client.settimeout(2.0)
    try:
        # Exact 2-block (1024-byte) payload tests EOF 0-byte DATA packet handling too.
        payload = (b"SYSLOG-LINE-" * 100)[:1024]

        wrq = struct.pack("!H", OPCODE_WRQ) + b"dut_upload.log\x00octet\x00"
        client.sendto(wrq, addr)
        ack0, tid = client.recvfrom(512)
        assert struct.unpack("!HH", ack0[:4]) == (OPCODE_ACK, 0)

        # Block 1 (512 bytes)
        pkt1 = struct.pack("!HH", OPCODE_DATA, 1) + payload[:512]
        client.sendto(pkt1, tid)
        ack1, _ = client.recvfrom(512)
        assert struct.unpack("!HH", ack1[:4]) == (OPCODE_ACK, 1)

        # Duplicate block 1 must be re-ACKed without duplicating data
        client.sendto(pkt1, tid)
        ack1_dup, _ = client.recvfrom(512)
        assert struct.unpack("!HH", ack1_dup[:4]) == (OPCODE_ACK, 1)

        # Block 2 (512 bytes) + Block 3 (0-byte EOF)
        client.sendto(struct.pack("!HH", OPCODE_DATA, 2) + payload[512:1024], tid)
        ack2, _ = client.recvfrom(512)
        assert struct.unpack("!HH", ack2[:4]) == (OPCODE_ACK, 2)

        client.sendto(struct.pack("!HH", OPCODE_DATA, 3), tid)
        ack3, _ = client.recvfrom(512)
        assert struct.unpack("!HH", ack3[:4]) == (OPCODE_ACK, 3)

        # Verify uploaded file via RRQ download
        rrq = struct.pack("!H", OPCODE_RRQ) + b"dut_upload.log\x00octet\x00"
        client.sendto(rrq, addr)
        downloaded = bytearray()
        while True:
            data_pkt, rrq_tid = client.recvfrom(1024)
            op, blk = struct.unpack("!HH", data_pkt[:4])
            assert op == OPCODE_DATA
            chunk = data_pkt[4:]
            downloaded.extend(chunk)
            client.sendto(struct.pack("!HH", OPCODE_ACK, blk), rrq_tid)
            if len(chunk) < 512:
                break

        assert bytes(downloaded) == payload
        assert (tmp_path / "dut_upload.log").read_bytes() == payload
    finally:
        client.close()
        server.stop()
        thread.join(timeout=2.0)


def test_tftp_server_wrq_blksize_oack_negotiation(tmp_path: Path) -> None:
    server, thread, addr = _start_server(tmp_path, allow_write=True)
    client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    client.settimeout(2.0)
    try:
        wrq = struct.pack("!H", OPCODE_WRQ) + b"oack.log\x00octet\x00blksize\x001024\x00"
        client.sendto(wrq, addr)
        reply, tid = client.recvfrom(512)
        assert struct.unpack("!H", reply[:2])[0] == OPCODE_OACK
        assert b"blksize\x001024\x00" in reply[2:]

        body = b"A" * 700
        client.sendto(struct.pack("!HH", OPCODE_DATA, 1) + body, tid)
        ack, _ = client.recvfrom(512)
        assert struct.unpack("!HH", ack[:4]) == (OPCODE_ACK, 1)
        assert (tmp_path / "oack.log").read_bytes() == body
    finally:
        client.close()
        server.stop()
        thread.join(timeout=2.0)


def test_tftp_server_rejects_traversal_readonly_write_and_missing_rrq(tmp_path: Path) -> None:
    server, thread, addr = _start_server(tmp_path, allow_write=False)
    client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    client.settimeout(2.0)
    try:
        # Traversal WRQ
        client.sendto(struct.pack("!H", OPCODE_WRQ) + b"../escape.log\x00octet\x00", addr)
        err, _ = client.recvfrom(512)
        assert struct.unpack("!HH", err[:4]) == (OPCODE_ERROR, ERR_ACCESS_VIOLATION)

        # Valid filename WRQ while read-only
        client.sendto(struct.pack("!H", OPCODE_WRQ) + b"blocked.log\x00octet\x00", addr)
        err_ro, _ = client.recvfrom(512)
        assert struct.unpack("!HH", err_ro[:4]) == (OPCODE_ERROR, ERR_ACCESS_VIOLATION)
        assert not (tmp_path / "blocked.log").exists()

        # Missing file RRQ
        client.sendto(struct.pack("!H", OPCODE_RRQ) + b"missing.log\x00octet\x00", addr)
        err_nf, _ = client.recvfrom(512)
        assert struct.unpack("!HH", err_nf[:4]) == (OPCODE_ERROR, ERR_FILE_NOT_FOUND)
    finally:
        client.close()
        server.stop()
        thread.join(timeout=2.0)
