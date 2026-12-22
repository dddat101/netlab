"""Multi-threaded pure-Python Mock File Server (TLS 1.2 / HTTP) for CWMP config/firmware/diag."""

from __future__ import annotations

import argparse
import ssl
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .models import CwmpAuditEvent, append_audit_event

_DEFAULT_CONFIG_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<gateway_config conf_version="1.0">\n'
    '  <firmware_catalog model="GATEWAY">\n'
    '    <firmware_sequence no="1" version="2.00.08" url="https://10.10.0.10:41443/image/firmware_2.00.08.bin" filesize="65536" forcedUpgrade="false"/>\n'
    '  </firmware_catalog>\n'
    '</gateway_config>\n'
).encode("utf-8")


@dataclass(frozen=True)
class MockFileServerConfig:
    host: str = "127.0.0.1"
    port: int = 0
    tls: bool = False
    cert_path: Path | None = None
    key_path: Path | None = None
    config_xml_path: Path | None = None
    files_dir: Path | None = None
    audit_log: Path | None = None


class _ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class MockFileServer:
    """Serves /config.xml, /image/*, and accepts POST /read_gw diagnostic uploads."""

    def __init__(self, config: MockFileServerConfig) -> None:
        self.config = config
        self._lock = threading.Lock()
        self._audit_events: list[CwmpAuditEvent] = []
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send(self, code: int, body: bytes, content_type: str = "application/octet-stream") -> None:
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def do_GET(self) -> None:
                clean_path = self.path.split("?", 1)[0]
                parent._record("GET_REQUEST", {"path": clean_path, "client": self.client_address[0]})

                if clean_path == "/config.xml":
                    if parent.config.config_xml_path and parent.config.config_xml_path.is_file():
                        data = parent.config.config_xml_path.read_bytes()
                    else:
                        data = _DEFAULT_CONFIG_XML
                    parent._record("SERVED_CONFIG_XML", {"bytes": len(data)})
                    self._send(200, data, "application/xml; charset=utf-8")
                    return

                if clean_path.startswith("/image/"):
                    filename = Path(clean_path).name
                    if parent.config.files_dir:
                        candidate = (parent.config.files_dir / "image" / filename).resolve()
                        if candidate.is_file():
                            data = candidate.read_bytes()
                            parent._record("SERVED_FIRMWARE_IMAGE", {"path": clean_path, "bytes": len(data)})
                            self._send(200, data)
                            return
                    synthetic = b"LAB_GATEWAY_FW_HEADER_v2.00.08\x00" + (b"\xFF" * 65536)
                    parent._record("SERVED_FIRMWARE_IMAGE", {"path": clean_path, "bytes": len(synthetic)})
                    self._send(200, synthetic)
                    return

                self._send(404, b"Not Found", "text/plain; charset=utf-8")

            def do_POST(self) -> None:
                clean_path = self.path.split("?", 1)[0]
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length).decode("utf-8", errors="replace") if length > 0 else ""
                parent._record("POST_REQUEST", {"path": clean_path, "client": self.client_address[0], "length": length})
                if clean_path == "/read_gw":
                    parent._record("DIAG_LOG_RECEIVED", {"length": length, "snippet": raw[:200]})
                    self._send(200, b"OK", "text/plain; charset=utf-8")
                    return
                self._send(200, b"OK", "text/plain; charset=utf-8")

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
    def base_url(self) -> str:
        scheme = "https" if self.config.tls else "http"
        return f"{scheme}://{self.config.host}:{self.port}"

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

    def __enter__(self) -> MockFileServer:
        self.start_in_thread()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="netlab Mock CWMP File Server")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=41443)
    parser.add_argument("--tls", action="store_true")
    parser.add_argument("--cert", default=None)
    parser.add_argument("--key", default=None)
    parser.add_argument("--config-xml", default=None)
    parser.add_argument("--files-dir", default=None)
    parser.add_argument("--audit-log", default=None)
    args = parser.parse_args(argv)

    cfg = MockFileServerConfig(
        host=args.host,
        port=args.port,
        tls=args.tls,
        cert_path=Path(args.cert) if args.cert else None,
        key_path=Path(args.key) if args.key else None,
        config_xml_path=Path(args.config_xml) if args.config_xml else None,
        files_dir=Path(args.files_dir) if args.files_dir else None,
        audit_log=Path(args.audit_log) if args.audit_log else None,
    )
    server = MockFileServer(cfg)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
