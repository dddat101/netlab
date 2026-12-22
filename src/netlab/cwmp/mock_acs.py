"""Multi-threaded pure-Python Mock TR-069 ACS server (TLS 1.2 / HTTP, Digest Auth, SOAP RPC)."""

from __future__ import annotations

import argparse
import json
import ssl
import threading
import time
from collections import deque
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .models import CwmpAuditEvent, append_audit_event
from .soap import (
    build_digest_challenge,
    build_download_xml,
    build_get_parameter_values_xml,
    build_inform_response_xml,
    build_reboot_xml,
    build_set_parameter_values_xml,
    build_soap_fault,
    build_transfer_complete_response_xml,
    parse_cwmp_message,
    verify_digest_auth,
)

_FAULT_STRINGS: dict[str, tuple[int, str]] = {
    "fault_8800": (8800, "Unregistered Device"),
    "fault_8801": (8801, "Ambiguous Device Identity"),
    "fault_8810": (8810, "Service Paused"),
    "fault_8811": (8811, "Terminated Device"),
}


@dataclass(frozen=True)
class MockAcsConfig:
    host: str = "127.0.0.1"
    port: int = 0
    tls: bool = False
    cert_path: Path | None = None
    key_path: Path | None = None
    mode: str = "normal"
    next_rpc: str = "download_config"
    auth_required: bool = True
    username: str = "gateway-00%3a11%3a22%3a33%3a44%3a55"
    password: str = "Password123!"
    realm: str = "LAB_CWMP"
    file_server_url: str = "https://10.10.0.10:41443/config.xml"
    audit_log: Path | None = None
    state_file: Path | None = None


class _ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class MockAcsServer:
    """Thread-safe, zero-global-state TR-069 Mock ACS server."""

    def __init__(self, config: MockAcsConfig) -> None:
        self.config = config
        self._lock = threading.Lock()
        self._nonce = f"lab_nonce_{int(time.time())}"
        self._audit_events: list[CwmpAuditEvent] = []
        self._recorded_events: list[str] = []
        self._received_parameters: dict[str, str] = {}
        self._rpc_queue: deque[str] = deque()
        if config.next_rpc and config.next_rpc != "empty":
            self._rpc_queue.append(config.next_rpc)
        self._session_dispatched: bool = False

        parent = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_bytes(self, status: int, body: bytes, *, content_type: str = "text/xml; charset=utf-8", extra_headers: dict[str, str] | None = None) -> None:
                self.send_response(status)
                if content_type and body:
                    self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                for k, v in (extra_headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw_body = self.rfile.read(length).decode("utf-8", errors="replace") if length > 0 else ""

                if parent.config.mode == "forbidden_403":
                    parent._record("HTTP_403_FORBIDDEN", {"client": self.client_address[0]})
                    self._send_bytes(403, b"", content_type="")
                    return

                if parent.config.auth_required:
                    auth_hdr = self.headers.get("Authorization")
                    ok = verify_digest_auth(
                        auth_hdr,
                        method="POST",
                        expected_username=parent.config.username,
                        expected_password=parent.config.password,
                        default_realm=parent.config.realm,
                        expected_nonce=parent._nonce,
                    )
                    if not ok:
                        challenge = build_digest_challenge(realm=parent.config.realm, nonce=parent._nonce)
                        parent._record("AUTH_CHALLENGE", {"client": self.client_address[0], "nonce": parent._nonce})
                        self._send_bytes(401, b"", content_type="", extra_headers={"WWW-Authenticate": challenge})
                        return

                # Empty POST solicits queued ACS RPCs or ends the session with 204
                if not raw_body.strip():
                    rpc_xml = parent._pop_next_rpc_xml()
                    if rpc_xml is None:
                        parent._record("SESSION_CLOSED_204", {"client": self.client_address[0]})
                        self._send_bytes(204, b"", content_type="")
                    else:
                        self._send_bytes(200, rpc_xml.encode("utf-8"))
                    return

                msg = parse_cwmp_message(raw_body)
                if msg is None:
                    parent._record("MALFORMED_SOAP", {"snippet": raw_body[:160]})
                    self._send_bytes(400, b"", content_type="")
                    return

                if msg.rpc_name == "Inform":
                    with parent._lock:
                        parent._recorded_events.extend(msg.events)
                        parent._received_parameters.update(msg.parameters)
                        parent._session_dispatched = False
                    parent._record(
                        "INFORM_RECEIVED",
                        {
                            "serial_number": msg.serial_number,
                            "events": list(msg.events),
                            "parameters": dict(msg.parameters),
                        },
                    )
                    parent._persist_state()

                    if parent.config.mode in _FAULT_STRINGS:
                        code, fstr = _FAULT_STRINGS[parent.config.mode]
                        fault_xml = build_soap_fault(code, fstr, cwmp_id=msg.cwmp_id)
                        parent._record("SENT_CARRIER_FAULT", {"fault_code": code, "fault_string": fstr})
                        self._send_bytes(200, fault_xml.encode("utf-8"))
                        return

                    hold = parent.config.mode == "hold_request"
                    resp_xml = build_inform_response_xml(cwmp_id=msg.cwmp_id, hold_requests=hold)
                    parent._record("SENT_INFORM_RESPONSE", {"cwmp_id": msg.cwmp_id, "hold_requests": hold})
                    self._send_bytes(200, resp_xml.encode("utf-8"))
                    return

                if msg.rpc_name == "TransferComplete":
                    parent._record("TRANSFER_COMPLETE_RECEIVED", {"command_key": msg.command_key, "fault_code": msg.fault_code})
                    resp_xml = build_transfer_complete_response_xml(cwmp_id=msg.cwmp_id)
                    self._send_bytes(200, resp_xml.encode("utf-8"))
                    return

                if msg.rpc_name == "DownloadResponse":
                    parent._record("DOWNLOAD_RESPONSE_RECEIVED", {"cwmp_id": msg.cwmp_id})
                    self._send_bytes(204, b"", content_type="")
                    return

                if msg.rpc_name == "GetParameterValuesResponse":
                    with parent._lock:
                        parent._received_parameters.update(msg.parameters)
                    parent._record("GET_PARAM_VALUES_RESPONSE", {"parameters": dict(msg.parameters)})
                    parent._persist_state()
                    self._send_bytes(204, b"", content_type="")
                    return

                if msg.rpc_name == "SetParameterValuesResponse":
                    parent._record("SET_PARAM_VALUES_RESPONSE", {"cwmp_id": msg.cwmp_id})
                    self._send_bytes(204, b"", content_type="")
                    return

                if msg.rpc_name == "RebootResponse":
                    parent._record("REBOOT_RESPONSE_RECEIVED", {"cwmp_id": msg.cwmp_id})
                    self._send_bytes(204, b"", content_type="")
                    return

                parent._record("UNHANDLED_RPC", {"rpc_name": msg.rpc_name})
                self._send_bytes(204, b"", content_type="")

        self._httpd = _ReusableThreadingHTTPServer((config.host, config.port), _Handler)
        if config.tls:
            if not config.cert_path or not config.key_path:
                raise ValueError("TLS mode requires both cert_path and key_path")
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.load_cert_chain(certfile=str(config.cert_path), keyfile=str(config.key_path))
            self._httpd.socket = ctx.wrap_socket(self._httpd.socket, server_side=True)

        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return int(self._httpd.server_address[1])

    @property
    def url(self) -> str:
        scheme = "https" if self.config.tls else "http"
        return f"{scheme}://{self.config.host}:{self.port}/"

    @property
    def audit_events(self) -> list[CwmpAuditEvent]:
        with self._lock:
            return list(self._audit_events)

    @property
    def recorded_events(self) -> list[str]:
        with self._lock:
            return list(self._recorded_events)

    @property
    def received_parameters(self) -> dict[str, str]:
        with self._lock:
            return dict(self._received_parameters)

    def enqueue_rpc(self, rpc_name: str) -> None:
        with self._lock:
            self._rpc_queue.append(rpc_name)

    def _record(self, action: str, details: dict[str, Any]) -> None:
        ev = CwmpAuditEvent.create(action, details)
        with self._lock:
            self._audit_events.append(ev)
        if self.config.audit_log is not None:
            append_audit_event(self.config.audit_log, ev)

    def _persist_state(self) -> None:
        if self.config.state_file is None:
            return
        with self._lock:
            payload = {
                "mode": self.config.mode,
                "recorded_events": list(self._recorded_events),
                "received_parameters": dict(self._received_parameters),
            }
        self.config.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.config.state_file.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    def _pop_next_rpc_xml(self) -> str | None:
        with self._lock:
            if not self._rpc_queue:
                if self._session_dispatched or not self.config.next_rpc or self.config.next_rpc == "empty":
                    return None
                rpc = self.config.next_rpc
            else:
                rpc = self._rpc_queue.popleft()
            self._session_dispatched = True

        if rpc == "download_config":
            xml = build_download_xml(url=self.config.file_server_url, cwmp_id="rpc_dl_1")
            self._record("SENT_RPC_DOWNLOAD", {"url": self.config.file_server_url})
            return xml
        if rpc == "get_param":
            names = [
                "Device.WiFi.SSID.1.SSID",
                "Device.WiFi.AccessPoint.1.Security.KeyPassphrase",
                "Device.DeviceInfo.DeviceLog",
            ]
            xml = build_get_parameter_values_xml(names, cwmp_id="rpc_gpv_1")
            self._record("SENT_RPC_GET_PARAM_VALUES", {"names": names})
            return xml
        if rpc == "set_param":
            params = {"Device.ManagementServer.PeriodicInformInterval": "3600"}
            xml = build_set_parameter_values_xml(params, cwmp_id="rpc_spv_1")
            self._record("SENT_RPC_SET_PARAM_VALUES", {"parameters": params})
            return xml
        if rpc == "reboot":
            xml = build_reboot_xml(cwmp_id="rpc_reboot_1")
            self._record("SENT_RPC_REBOOT", {})
            return xml
        return None

    def start_in_thread(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._httpd.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        self._thread.start()

    def serve_forever(self) -> None:
        try:
            self._httpd.serve_forever(poll_interval=0.2)
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None

    def __enter__(self) -> MockAcsServer:
        self.start_in_thread()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="netlab Mock TR-069 ACS Server")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=40443)
    parser.add_argument("--tls", action="store_true")
    parser.add_argument("--cert", default=None)
    parser.add_argument("--key", default=None)
    parser.add_argument("--mode", default="normal")
    parser.add_argument("--rpc", default="download_config")
    parser.add_argument("--no-auth", action="store_true")
    parser.add_argument("--username", default="gateway-00%3a11%3a22%3a33%3a44%3a55")
    parser.add_argument("--password", default="Password123!")
    parser.add_argument("--file-server-url", default="https://10.10.0.10:41443/config.xml")
    parser.add_argument("--audit-log", default=None)
    parser.add_argument("--state-file", default=None)
    args = parser.parse_args(argv)

    cfg = MockAcsConfig(
        host=args.host,
        port=args.port,
        tls=args.tls,
        cert_path=Path(args.cert) if args.cert else None,
        key_path=Path(args.key) if args.key else None,
        mode=args.mode,
        next_rpc=args.rpc,
        auth_required=not args.no_auth,
        username=args.username,
        password=args.password,
        file_server_url=args.file_server_url,
        audit_log=Path(args.audit_log) if args.audit_log else None,
        state_file=Path(args.state_file) if args.state_file else None,
    )
    server = MockAcsServer(cfg)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
