"""Out-of-band SNMP SET diagnostic trigger helper for CWMP emergency log scenarios."""

from __future__ import annotations

import argparse
import socket
from pathlib import Path

from .models import CwmpAuditEvent, append_audit_event

_DIAG_OID_BER = bytes([0x2B, 0x06, 0x01, 0x04, 0x01, 0xDB, 0x11, 0x63, 0x63, 0x02])


def build_snmp_diag_payload(nms_ip: str = "10.10.0.10") -> bytes:
    text_part = f"SNMP_SET:OID=1.3.6.1.4.1.11665.99.99.2;VAL={nms_ip}".encode("utf-8")
    return b"\xA3\x30" + _DIAG_OID_BER + b"\x04" + text_part


def send_snmp_diag_trigger(
    target_ip: str,
    *,
    target_port: int = 161,
    nms_ip: str = "10.10.0.10",
    audit_log: Path | None = None,
) -> bytes:
    payload = build_snmp_diag_payload(nms_ip=nms_ip)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(2.0)
    try:
        sock.sendto(payload, (target_ip, target_port))
    finally:
        sock.close()
    if audit_log is not None:
        append_audit_event(
            audit_log,
            CwmpAuditEvent.create(
                "SNMP_DIAG_TRIGGER_SENT",
                {"target": f"{target_ip}:{target_port}", "nms_ip": nms_ip, "bytes": len(payload)},
            ),
        )
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="netlab SNMP Diagnostic Trigger")
    parser.add_argument("--target-ip", required=True)
    parser.add_argument("--port", type=int, default=161)
    parser.add_argument("--nms-ip", default="10.10.0.10")
    parser.add_argument("--audit-log", default=None)
    args = parser.parse_args(argv)

    send_snmp_diag_trigger(
        args.target_ip,
        target_port=args.port,
        nms_ip=args.nms_ip,
        audit_log=Path(args.audit_log) if args.audit_log else None,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
