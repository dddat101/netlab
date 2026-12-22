"""RFC 3489 Mock STUN server and TR-069 Annex G (TR-111) UDP Connection Request helpers."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import os
import re
import socket
import struct
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .models import CwmpAuditEvent, append_audit_event

STUN_BINDING_REQUEST = 0x0001
STUN_BINDING_RESPONSE = 0x0101
STUN_ATTR_MAPPED_ADDRESS = 0x0001

_UDP_CR_QUERY_RE = re.compile(r"GET\s+\S+\?([^\s]+)\s+HTTP/1\.[01]", re.IGNORECASE)


def build_stun_binding_request(trans_id: bytes | None = None) -> tuple[bytes, bytes]:
    tid = trans_id if trans_id is not None else os.urandom(16)
    if len(tid) != 16:
        raise ValueError("STUN transaction ID must be 16 bytes")
    return struct.pack("!HH", STUN_BINDING_REQUEST, 0) + tid, tid


def parse_stun_message(data: bytes) -> dict[str, Any] | None:
    if len(data) < 20:
        return None
    msg_type, msg_len = struct.unpack("!HH", data[:4])
    trans_id = data[4:20]
    mapped: tuple[str, int] | None = None
    pos = 20
    end = min(len(data), 20 + msg_len)
    while pos + 4 <= end:
        attr_type, attr_len = struct.unpack("!HH", data[pos : pos + 4])
        pos += 4
        if attr_type == STUN_ATTR_MAPPED_ADDRESS and attr_len >= 8 and pos + 8 <= end:
            _, family, port = struct.unpack("!BBH", data[pos : pos + 4])
            if family == 0x01:
                ip_str = socket.inet_ntoa(data[pos + 4 : pos + 8])
                mapped = (ip_str, port)
        pos += attr_len
    return {"type": msg_type, "length": msg_len, "trans_id": trans_id, "mapped_address": mapped}


def build_stun_binding_response(trans_id: bytes, client_ip: str, client_port: int) -> bytes:
    if len(trans_id) != 16:
        raise ValueError("STUN transaction ID must be 16 bytes")
    attr_val = struct.pack("!BBH", 0x00, 0x01, client_port) + socket.inet_aton(client_ip)
    attr_data = struct.pack("!HH", STUN_ATTR_MAPPED_ADDRESS, len(attr_val)) + attr_val
    return struct.pack("!HH", STUN_BINDING_RESPONSE, len(attr_data)) + trans_id + attr_data


def compute_udp_cr_signature(*, timestamp: int, msg_id: str | int, username: str, password: str) -> str:
    """Compute TR-069 Annex G.2.2.3 HMAC-SHA1 signature over <ts><id><un>."""
    text = f"{timestamp}{msg_id}{username}".encode("utf-8")
    return hmac.new(password.encode("utf-8"), text, hashlib.sha1).hexdigest().upper()


def generate_udp_connection_request(
    target_ip: str,
    target_port: int,
    *,
    username: str,
    password: str,
    msg_id: str | int = 1,
    timestamp: int | None = None,
    cnonce: str = "",
) -> tuple[bytes, str, int]:
    ts = int(time.time()) if timestamp is None else int(timestamp)
    sig = compute_udp_cr_signature(timestamp=ts, msg_id=msg_id, username=username, password=password)
    query = f"ts={ts}&id={msg_id}&un={username}"
    if cnonce:
        query += f"&cn={cnonce}"
    query += f"&sig={sig}"
    uri = f"http://{target_ip}:{target_port}?{query}"
    packet = (
        f"GET {uri} HTTP/1.1\r\n"
        f"Host: {target_ip}:{target_port}\r\n"
        "User-Agent: Netlab_ACS\r\n"
        "Content-Length: 0\r\n\r\n"
    )
    return packet.encode("ascii"), sig, ts


def verify_udp_connection_request(
    packet: bytes,
    *,
    expected_username: str,
    expected_password: str,
    last_timestamp: int = 0,
) -> tuple[bool, dict[str, Any]]:
    """Verify TR-069 Annex G UDP Connection Request signature and monotonic timestamp."""
    text = packet.decode("ascii", errors="replace")
    match = _UDP_CR_QUERY_RE.search(text)
    if not match:
        return False, {"reason": "malformed_request_line"}
    params: dict[str, str] = {}
    for pair in match.group(1).split("&"):
        if "=" in pair:
            k, v = pair.split("=", 1)
            params[k] = v

    un = params.get("un", "")
    sig = params.get("sig", "").upper()
    msg_id = params.get("id", "")
    ts_raw = params.get("ts", "")
    try:
        ts = int(ts_raw)
    except ValueError:
        return False, {"reason": "invalid_timestamp"}

    if un != expected_username:
        return False, {"reason": "username_mismatch", "username": un}
    if ts <= last_timestamp:
        return False, {"reason": "replayed_timestamp", "ts": ts, "last_ts": last_timestamp}

    expected_sig = compute_udp_cr_signature(
        timestamp=ts, msg_id=msg_id, username=un, password=expected_password
    )
    if not hmac.compare_digest(sig, expected_sig):
        return False, {"reason": "invalid_signature", "ts": ts}
    return True, {"ts": ts, "id": msg_id, "username": un, "sig": sig}


@dataclass(frozen=True)
class MockStunConfig:
    host: str = "127.0.0.1"
    port: int = 0
    audit_log: Path | None = None


class MockStunServer:
    """Thread-safe RFC 3489 STUN Binding responder."""

    def __init__(self, config: MockStunConfig) -> None:
        self.config = config
        self._lock = threading.Lock()
        self._audit_events: list[CwmpAuditEvent] = []
        self._stop_event = threading.Event()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind((config.host, config.port))
        self._sock.settimeout(0.2)
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return int(self._sock.getsockname()[1])

    @property
    def audit_events(self) -> list[CwmpAuditEvent]:
        with self._lock:
            return list(self._audit_events)

    def _record(self, action: str, details: dict[str, Any]) -> None:
        ev = CwmpAuditEvent.create(action, details)
        with self._lock:
            self._audit_events.append(ev)
        if self.config.audit_log is not None:
            append_audit_event(self.config.audit_log, ev)

    def _serve_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                data, addr = self._sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                break
            if not data:
                continue
            if data[0] in (0x00, 0x01):
                parsed = parse_stun_message(data)
                if parsed and parsed["type"] == STUN_BINDING_REQUEST:
                    resp = build_stun_binding_response(parsed["trans_id"], addr[0], addr[1])
                    self._sock.sendto(resp, addr)
                    self._record(
                        "STUN_BINDING_PROCESSED",
                        {"client_ip": addr[0], "client_port": addr[1], "trans_id_hex": parsed["trans_id"].hex()},
                    )
            else:
                self._record(
                    "NON_STUN_UDP_PACKET",
                    {"client": addr[0], "snippet": data[:60].decode("ascii", errors="replace")},
                )

    def start_in_thread(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._serve_loop, daemon=True)
        self._thread.start()

    def serve_forever(self) -> None:
        try:
            self._serve_loop()
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()

    def stop(self) -> None:
        self._stop_event.set()
        try:
            self._sock.close()
        except OSError:
            pass
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None

    def __enter__(self) -> MockStunServer:
        self.start_in_thread()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="netlab Mock STUN Server & UDP CR Generator")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=3478)
    parser.add_argument("--audit-log", default=None)
    parser.add_argument("--send-cr", action="store_true")
    parser.add_argument("--target-ip", default="10.10.0.100")
    parser.add_argument("--target-port", type=int, default=7547)
    parser.add_argument("--cr-user", default="cr_user")
    parser.add_argument("--cr-pass", default="cr_password_secret")
    args = parser.parse_args(argv)

    if args.send_cr:
        packet, sig, ts = generate_udp_connection_request(
            args.target_ip, args.target_port, username=args.cr_user, password=args.cr_pass
        )
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.sendto(packet, (args.target_ip, args.target_port))
        finally:
            sock.close()
        if args.audit_log:
            append_audit_event(
                Path(args.audit_log),
                CwmpAuditEvent.create(
                    "SENT_UDP_CONNECTION_REQUEST",
                    {"target": f"{args.target_ip}:{args.target_port}", "ts": ts, "sig": sig},
                ),
            )
        return 0

    server = MockStunServer(
        MockStunConfig(host=args.host, port=args.port, audit_log=Path(args.audit_log) if args.audit_log else None)
    )
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
