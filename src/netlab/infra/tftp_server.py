"""Minimal RFC 1350 / RFC 2347 dual-stack TFTP server (RRQ + WRQ) for netlab WAN."""

from __future__ import annotations

import argparse
import ipaddress
import os
import selectors
import signal
import socket
import struct
import sys
import tempfile
import threading
from pathlib import Path
from typing import Sequence

from netlab.config.models import preserve_sudo_owner

OPCODE_RRQ = 1
OPCODE_WRQ = 2
OPCODE_DATA = 3
OPCODE_ACK = 4
OPCODE_ERROR = 5
OPCODE_OACK = 6

ERR_UNDEFINED = 0
ERR_FILE_NOT_FOUND = 1
ERR_ACCESS_VIOLATION = 2
ERR_DISK_FULL = 3
ERR_ILLEGAL_OP = 4
ERR_UNKNOWN_TID = 5

DEFAULT_BLKSIZE = 512
MIN_BLKSIZE = 8
MAX_BLKSIZE = 65464
DEFAULT_TIMEOUT_S = 5.0
DEFAULT_MAX_RETRIES = 4
DEFAULT_MAX_FILE_BYTES = 64 * 1024 * 1024


def sanitize_tftp_filename(filename: str, root_dir: Path) -> Path | None:
    """Validate a TFTP filename and return its resolved path strictly under root_dir."""
    if not filename or len(filename) > 255:
        return None
    if "\x00" in filename or "/" in filename or "\\" in filename:
        return None
    if filename in {".", ".."} or filename.startswith(".") or ".." in filename:
        return None
    base = root_dir.resolve()
    candidate = (base / filename).resolve()
    if candidate.parent != base:
        return None
    return candidate


def _build_ack(block: int) -> bytes:
    return struct.pack("!HH", OPCODE_ACK, block & 0xFFFF)


def _build_data(block: int, payload: bytes) -> bytes:
    return struct.pack("!HH", OPCODE_DATA, block & 0xFFFF) + payload


def _build_error(code: int, message: str) -> bytes:
    encoded = message.encode("ascii", errors="replace")
    return struct.pack("!HH", OPCODE_ERROR, code) + encoded + b"\x00"


def _build_oack(options: list[tuple[str, str]]) -> bytes:
    parts = [struct.pack("!H", OPCODE_OACK)]
    for key, val in options:
        parts.append(key.encode("ascii") + b"\x00" + val.encode("ascii") + b"\x00")
    return b"".join(parts)


def _parse_request(packet: bytes) -> tuple[str, str, dict[str, str]] | None:
    """Parse RRQ/WRQ body (after 2-byte opcode) into (filename, mode, options)."""
    fields = packet[2:].split(b"\x00")
    if len(fields) < 3:
        return None
    try:
        filename = fields[0].decode("ascii")
        mode = fields[1].decode("ascii").lower()
    except UnicodeDecodeError:
        return None
    if mode not in {"octet", "netascii"}:
        return None

    options: dict[str, str] = {}
    tail = fields[2:]
    idx = 0
    while idx + 1 < len(tail) and tail[idx]:
        try:
            k = tail[idx].decode("ascii").lower()
            v = tail[idx + 1].decode("ascii")
        except UnicodeDecodeError:
            return None
        options[k] = v
        idx += 2
    return filename, mode, options


class TftpServer:
    """Dual-stack UDP TFTP server supporting RFC 1350 RRQ/WRQ and blksize/tsize OACK."""

    def __init__(
        self,
        root_dir: Path,
        *,
        bind_addresses: Sequence[str] = ("0.0.0.0",),
        port: int = 69,
        allow_write: bool = True,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        max_retries: int = DEFAULT_MAX_RETRIES,
        max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    ) -> None:
        self._root_dir = root_dir.resolve()
        self._bind_addresses = tuple(bind_addresses) if bind_addresses else ("0.0.0.0",)
        self._port = port
        self._allow_write = allow_write
        self._timeout_s = timeout_s
        self._max_retries = max_retries
        self._max_file_bytes = max_file_bytes
        self._stop_event = threading.Event()
        self._sockets: list[tuple[socket.socket, str, int]] = []
        self._bound: list[tuple[str, int]] = []

    @property
    def bound_addresses(self) -> tuple[tuple[str, int], ...]:
        return tuple(self._bound)

    def bind(self) -> None:
        """Create and bind listening UDP sockets on all configured addresses."""
        self._root_dir.mkdir(parents=True, exist_ok=True)
        preserve_sudo_owner(self._root_dir)
        self.close()

        for addr in self._bind_addresses:
            ip_obj = ipaddress.ip_address(addr)
            family = socket.AF_INET6 if ip_obj.version == 6 else socket.AF_INET
            sock = socket.socket(family, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if family == socket.AF_INET6:
                sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            try:
                sock.bind((addr, self._port))
                sock.setblocking(False)
            except OSError:
                sock.close()
                self.close()
                raise
            actual = sock.getsockname()
            self._sockets.append((sock, addr, family))
            self._bound.append((str(actual[0]), int(actual[1])))

    def stop(self) -> None:
        """Signal the serve_forever loop to exit."""
        self._stop_event.set()

    def close(self) -> None:
        for sock, _, _ in self._sockets:
            try:
                sock.close()
            except OSError:
                pass
        self._sockets.clear()
        self._bound.clear()

    def serve_forever(self) -> None:
        """Run the main UDP dispatch loop until stop() is called."""
        if not self._sockets:
            self.bind()

        selector = selectors.DefaultSelector()
        try:
            for sock, local_ip, family in self._sockets:
                selector.register(sock, selectors.EVENT_READ, data=(local_ip, family))

            while not self._stop_event.is_set():
                events = selector.select(timeout=0.2)
                for key, _ in events:
                    sock = key.fileobj
                    assert isinstance(sock, socket.socket)
                    local_ip, family = key.data
                    try:
                        packet, client_addr = sock.recvfrom(4096)
                    except OSError:
                        continue
                    self._dispatch_packet(sock, local_ip, family, packet, client_addr)
        finally:
            selector.close()
            self.close()

    def _dispatch_packet(
        self,
        listen_sock: socket.socket,
        local_ip: str,
        family: int,
        packet: bytes,
        client_addr: tuple[object, ...],
    ) -> None:
        if len(packet) < 4:
            return
        opcode = struct.unpack("!H", packet[:2])[0]
        if opcode not in {OPCODE_RRQ, OPCODE_WRQ}:
            try:
                listen_sock.sendto(_build_error(ERR_ILLEGAL_OP, "Illegal TFTP operation"), client_addr)
            except OSError:
                pass
            return

        parsed = _parse_request(packet)
        if parsed is None:
            try:
                listen_sock.sendto(_build_error(ERR_ILLEGAL_OP, "Malformed TFTP request"), client_addr)
            except OSError:
                pass
            return

        filename, _mode, options = parsed
        target = sanitize_tftp_filename(filename, self._root_dir)
        if target is None:
            try:
                listen_sock.sendto(_build_error(ERR_ACCESS_VIOLATION, "Access violation"), client_addr)
            except OSError:
                pass
            return

        if opcode == OPCODE_WRQ:
            if not self._allow_write:
                try:
                    listen_sock.sendto(_build_error(ERR_ACCESS_VIOLATION, "Write access disabled"), client_addr)
                except OSError:
                    pass
                return
            thread = threading.Thread(
                target=self._handle_wrq,
                args=(local_ip, family, client_addr, target, options),
                daemon=True,
            )
            thread.start()
        else:
            thread = threading.Thread(
                target=self._handle_rrq,
                args=(local_ip, family, client_addr, target, options),
                daemon=True,
            )
            thread.start()

    def _open_transfer_socket(self, local_ip: str, family: int) -> socket.socket:
        sock = socket.socket(family, socket.SOCK_DGRAM)
        if family == socket.AF_INET6:
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        sock.bind((local_ip, 0))
        sock.settimeout(self._timeout_s)
        return sock

    def _negotiate_options(
        self,
        options: dict[str, str],
        *,
        is_wrq: bool,
        file_size: int | None = None,
    ) -> tuple[int, list[tuple[str, str]], str | None]:
        blksize = DEFAULT_BLKSIZE
        oack_pairs: list[tuple[str, str]] = []

        if "blksize" in options:
            try:
                requested = int(options["blksize"])
            except ValueError:
                return blksize, [], "Invalid blksize option"
            blksize = max(MIN_BLKSIZE, min(MAX_BLKSIZE, requested))
            oack_pairs.append(("blksize", str(blksize)))

        if "tsize" in options:
            try:
                req_tsize = int(options["tsize"])
            except ValueError:
                return blksize, [], "Invalid tsize option"
            if is_wrq:
                if req_tsize < 0 or req_tsize > self._max_file_bytes:
                    return blksize, [], "Transfer size exceeds limit"
                oack_pairs.append(("tsize", str(req_tsize)))
            elif file_size is not None:
                oack_pairs.append(("tsize", str(file_size)))

        return blksize, oack_pairs, None

    def _handle_wrq(
        self,
        local_ip: str,
        family: int,
        client_addr: tuple[object, ...],
        target: Path,
        options: dict[str, str],
    ) -> None:
        sock = self._open_transfer_socket(local_ip, family)
        tmp_path: Path | None = None
        try:
            blksize, oack_pairs, opt_err = self._negotiate_options(options, is_wrq=True)
            if opt_err is not None:
                sock.sendto(_build_error(ERR_DISK_FULL, opt_err), client_addr)
                return

            last_reply = _build_oack(oack_pairs) if oack_pairs else _build_ack(0)
            sock.sendto(last_reply, client_addr)

            fd, tmp_name = tempfile.mkstemp(dir=self._root_dir, prefix=".tftp-tmp-")
            tmp_path = Path(tmp_name)
            total_bytes = 0
            expected_block = 1
            last_acked_block = 0
            retries = 0

            with os.fdopen(fd, "wb") as handle:
                while not self._stop_event.is_set():
                    try:
                        pkt, peer = sock.recvfrom(blksize + 64)
                    except socket.timeout:
                        retries += 1
                        if retries > self._max_retries:
                            return
                        sock.sendto(last_reply, client_addr)
                        continue

                    if peer[:2] != client_addr[:2]:
                        sock.sendto(_build_error(ERR_UNKNOWN_TID, "Unknown transfer ID"), peer)
                        continue

                    if len(pkt) < 4:
                        sock.sendto(_build_error(ERR_ILLEGAL_OP, "Short packet"), client_addr)
                        return

                    op, blk = struct.unpack("!HH", pkt[:4])
                    if op == OPCODE_ERROR:
                        return
                    if op != OPCODE_DATA:
                        sock.sendto(_build_error(ERR_ILLEGAL_OP, "Expected DATA"), client_addr)
                        return

                    if blk == last_acked_block:
                        # Duplicate DATA packet; re-send last ACK.
                        sock.sendto(last_reply, client_addr)
                        continue
                    if blk != expected_block:
                        sock.sendto(_build_error(ERR_ILLEGAL_OP, "Unexpected block number"), client_addr)
                        return

                    payload = pkt[4:]
                    if len(payload) > blksize:
                        sock.sendto(_build_error(ERR_ILLEGAL_OP, "Oversized DATA block"), client_addr)
                        return
                    total_bytes += len(payload)
                    if total_bytes > self._max_file_bytes:
                        sock.sendto(_build_error(ERR_DISK_FULL, "File size limit exceeded"), client_addr)
                        return

                    handle.write(payload)
                    retries = 0
                    last_acked_block = blk
                    last_reply = _build_ack(blk)

                    if len(payload) < blksize:
                        handle.flush()
                        os.fsync(handle.fileno())
                        break
                    sock.sendto(last_reply, client_addr)
                    expected_block = (expected_block + 1) & 0xFFFF
                else:
                    return

            os.chmod(tmp_path, 0o644)
            preserve_sudo_owner(tmp_path)
            os.replace(tmp_path, target)
            tmp_path = None
            sock.sendto(last_reply, client_addr)
            print(f"WRQ {client_addr[0]} -> {target.name} ({total_bytes} bytes)", flush=True)
        except OSError:
            pass
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
            sock.close()

    def _handle_rrq(
        self,
        local_ip: str,
        family: int,
        client_addr: tuple[object, ...],
        target: Path,
        options: dict[str, str],
    ) -> None:
        sock = self._open_transfer_socket(local_ip, family)
        try:
            if not target.is_file():
                sock.sendto(_build_error(ERR_FILE_NOT_FOUND, "File not found"), client_addr)
                return

            file_size = target.stat().st_size
            blksize, oack_pairs, opt_err = self._negotiate_options(options, is_wrq=False, file_size=file_size)
            if opt_err is not None:
                sock.sendto(_build_error(ERR_ILLEGAL_OP, opt_err), client_addr)
                return

            if oack_pairs:
                if not self._send_and_wait_ack(sock, client_addr, _build_oack(oack_pairs), expected_ack=0):
                    return

            block = 1
            with target.open("rb") as handle:
                while not self._stop_event.is_set():
                    chunk = handle.read(blksize)
                    pkt = _build_data(block, chunk)
                    if not self._send_and_wait_ack(sock, client_addr, pkt, expected_ack=block):
                        return
                    if len(chunk) < blksize:
                        break
                    block = (block + 1) & 0xFFFF
            print(f"RRQ {client_addr[0]} <- {target.name} ({file_size} bytes)", flush=True)
        except OSError:
            pass
        finally:
            sock.close()

    def _send_and_wait_ack(
        self,
        sock: socket.socket,
        client_addr: tuple[object, ...],
        packet: bytes,
        *,
        expected_ack: int,
    ) -> bool:
        for _ in range(self._max_retries + 1):
            sock.sendto(packet, client_addr)
            while not self._stop_event.is_set():
                try:
                    reply, peer = sock.recvfrom(512)
                except socket.timeout:
                    break
                if peer[:2] != client_addr[:2]:
                    sock.sendto(_build_error(ERR_UNKNOWN_TID, "Unknown transfer ID"), peer)
                    continue
                if len(reply) < 4:
                    continue
                op, blk = struct.unpack("!HH", reply[:4])
                if op == OPCODE_ERROR:
                    return False
                if op == OPCODE_ACK and blk == expected_ack:
                    return True
        return False


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python3 -m netlab.infra.tftp_server")
    parser.add_argument("--root", required=True, help="Root directory for TFTP files.")
    parser.add_argument(
        "--bind",
        action="append",
        dest="bind_addresses",
        default=None,
        help="IPv4 or IPv6 bind address (repeatable; defaults to 0.0.0.0).",
    )
    parser.add_argument("--port", type=int, default=69, help="UDP port to listen on (default: 69).")
    write_grp = parser.add_mutually_exclusive_group()
    write_grp.add_argument("--allow-write", action="store_true", default=True, dest="allow_write")
    write_grp.add_argument("--read-only", action="store_false", dest="allow_write")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S, help="Per-block socket timeout in seconds.")
    parser.add_argument(
        "--max-file-bytes",
        type=int,
        default=DEFAULT_MAX_FILE_BYTES,
        help="Maximum upload size in bytes.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    server = TftpServer(
        Path(args.root),
        bind_addresses=args.bind_addresses or ("0.0.0.0",),
        port=args.port,
        allow_write=args.allow_write,
        timeout_s=args.timeout,
        max_file_bytes=args.max_file_bytes,
    )

    def _handle_signal(_signum: int, _frame: object) -> None:
        server.stop()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    server.bind()
    bound_desc = ", ".join(f"{ip}:{port}" for ip, port in server.bound_addresses)
    print(f"TFTP server listening on {bound_desc} (root={Path(args.root).resolve()}, write={args.allow_write})", flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
