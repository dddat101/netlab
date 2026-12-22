"""WAN management access control probe (HTTP/UDP Connection Request & management port checks)."""

from __future__ import annotations

import argparse
import http.client
import json
import socket
from dataclasses import asdict, dataclass
from pathlib import Path

from .models import CwmpAuditEvent, append_audit_event
from .soap import build_digest_authorization


@dataclass(frozen=True)
class WanAccessResult:
    mode: str
    target_ip: str
    target_port: int
    source_ip: str | None
    http_status: int | None
    passed: bool
    ssh_open: bool
    telnet_open: bool


def probe_tcp_port(ip: str, port: int, *, timeout_s: float = 2.0, source_ip: str | None = None) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout_s)
    try:
        if source_ip:
            sock.bind((source_ip, 0))
        sock.connect((ip, port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def probe_http_connection_request(
    target_ip: str,
    target_port: int = 7547,
    *,
    path: str = "/cr",
    source_ip: str | None = None,
    timeout_s: float = 3.0,
    username: str | None = None,
    password: str | None = None,
) -> int | None:
    """Issue HTTP GET Connection Request, optionally completing HTTP Digest challenge."""
    source_addr = (source_ip, 0) if source_ip else None
    try:
        conn = http.client.HTTPConnection(target_ip, target_port, timeout=timeout_s, source_address=source_addr)
        try:
            conn.request("GET", path)
            resp = conn.getresponse()
            resp.read()
            status = int(resp.status)
            challenge = resp.getheader("WWW-Authenticate")
        finally:
            conn.close()

        if status == 401 and challenge and username is not None and password is not None:
            auth_hdr = build_digest_authorization(
                challenge,
                method="GET",
                uri=path,
                username=username,
                password=password,
            )
            conn2 = http.client.HTTPConnection(target_ip, target_port, timeout=timeout_s, source_address=source_addr)
            try:
                conn2.request("GET", path, headers={"Authorization": auth_hdr})
                resp2 = conn2.getresponse()
                resp2.read()
                return int(resp2.status)
            finally:
                conn2.close()
        return status
    except OSError:
        return None


def run_wan_access_check(
    target_ip: str,
    *,
    mode: str = "whitelisted",
    target_port: int = 7547,
    path: str = "/cr",
    source_ip: str | None = None,
    timeout_s: float = 2.0,
    check_remote_ports: bool = True,
    audit_log: Path | None = None,
) -> WanAccessResult:
    http_status = probe_http_connection_request(
        target_ip, target_port, path=path, source_ip=source_ip, timeout_s=timeout_s
    )
    if mode == "unauthorized":
        passed = http_status in (403, None)
        action = "TEST_UNAUTHORIZED_HTTP_CR_BLOCKED" if passed else "TEST_UNAUTHORIZED_HTTP_CR_EXPOSED"
    else:
        passed = http_status in (200, 204, 401)
        action = "TEST_WHITELISTED_HTTP_CR_ACCEPTED" if passed else "TEST_WHITELISTED_HTTP_CR_FAILED"

    ssh_open = probe_tcp_port(target_ip, 22, timeout_s=0.5, source_ip=source_ip) if check_remote_ports else False
    telnet_open = probe_tcp_port(target_ip, 23, timeout_s=0.5, source_ip=source_ip) if check_remote_ports else False

    if audit_log is not None:
        append_audit_event(
            audit_log,
            CwmpAuditEvent.create(
                action,
                {
                    "mode": mode,
                    "target": f"{target_ip}:{target_port}",
                    "source_ip": source_ip,
                    "http_status": http_status,
                    "passed": passed,
                },
            ),
        )

    return WanAccessResult(
        mode=mode,
        target_ip=target_ip,
        target_port=target_port,
        source_ip=source_ip,
        http_status=http_status,
        passed=passed,
        ssh_open=ssh_open,
        telnet_open=telnet_open,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="netlab CWMP WAN Access Control Tester")
    parser.add_argument("--dut-ip", required=True)
    parser.add_argument("--port", type=int, default=7547)
    parser.add_argument("--path", default="/cr")
    parser.add_argument("--mode", choices=("whitelisted", "unauthorized"), default="whitelisted")
    parser.add_argument("--source-ip", default=None)
    parser.add_argument("--no-remote-ports", action="store_true")
    parser.add_argument("--audit-log", default=None)
    args = parser.parse_args(argv)

    res = run_wan_access_check(
        args.dut_ip,
        mode=args.mode,
        target_port=args.port,
        path=args.path,
        source_ip=args.source_ip,
        check_remote_ports=not args.no_remote_ports,
        audit_log=Path(args.audit_log) if args.audit_log else None,
    )
    print(json.dumps(asdict(res)))
    return 0 if res.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
