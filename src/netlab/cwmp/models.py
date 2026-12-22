"""Typed immutable data models and atomic persistence helpers for netlab.cwmp."""

from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from netlab.config.models import preserve_sudo_owner

CWMP_STATE_SCHEMA_VERSION = 1


@dataclass(frozen=True)
class CwmpAuditEvent:
    timestamp: float
    time_iso: str
    action: str
    details: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def create(cls, action: str, details: Mapping[str, Any] | None = None) -> CwmpAuditEvent:
        now = time.time()
        iso = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return cls(timestamp=now, time_iso=iso, action=action, details=dict(details or {}))

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "time_iso": self.time_iso,
            "action": self.action,
            "details": dict(self.details),
        }


def append_audit_event(path: Path, event: CwmpAuditEvent) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    preserve_sudo_owner(path.parent)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(event.to_dict(), sort_keys=True) + "\n")
    try:
        os.chmod(path, 0o644)
        preserve_sudo_owner(path)
    except OSError:
        pass


def read_audit_events(path: Path) -> list[CwmpAuditEvent]:
    if not path.is_file():
        return []
    events: list[CwmpAuditEvent] = []
    for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue
        events.append(
            CwmpAuditEvent(
                timestamp=float(data.get("timestamp", 0.0)),
                time_iso=str(data.get("time_iso", "")),
                action=str(data.get("action", "")),
                details=data.get("details", {}) if isinstance(data.get("details"), dict) else {},
            )
        )
    return events


@dataclass(frozen=True)
class GenieAcsInterconnectState:
    schema_version: int
    active: bool
    mode: str
    wan_ns: str
    wan_iface: str
    server_ip: str
    server_prefix: int
    wan_subnet: str
    host_veth: str
    ns_veth: str
    br_veth: str
    transit_cidr: str
    host_ip: str
    ns_ip: str
    ports: tuple[int, ...]
    added_server_ip: bool
    created_ns: bool
    previous_ip_forward: int | None
    updated_at: str
    docker_subnet: str = "10.20.0.0/24"
    docker_bridge: str = "br-netlab-cwmp"
    proxy_ip: str = "10.20.0.10"
    genieacs_ip: str = "10.20.0.11"
    mongo_ip: str = "10.20.0.12"
    routing_mode: str = "l3_no_nat"


def save_interconnect_state(path: Path, state: GenieAcsInterconnectState) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    preserve_sudo_owner(path.parent)
    payload = asdict(state)
    payload["ports"] = list(state.ports)
    fd, tmp_name = tempfile.mkstemp(prefix=".cwmp-genieacs.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, 0o644)
        preserve_sudo_owner(Path(tmp_name))
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load_interconnect_state(path: Path) -> GenieAcsInterconnectState | None:
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    prev_raw = raw.get("previous_ip_forward")
    prev_ip_forward: int | None
    if prev_raw is None:
        prev_ip_forward = None
    else:
        try:
            prev_ip_forward = int(prev_raw)
        except (TypeError, ValueError):
            prev_ip_forward = None
    try:
        return GenieAcsInterconnectState(
            schema_version=int(raw.get("schema_version", CWMP_STATE_SCHEMA_VERSION)),
            active=bool(raw.get("active", False)),
            mode=str(raw.get("mode", "host")),
            wan_ns=str(raw.get("wan_ns", "")),
            wan_iface=str(raw.get("wan_iface", "")),
            server_ip=str(raw.get("server_ip", "")),
            server_prefix=int(raw.get("server_prefix", 24)),
            wan_subnet=str(raw.get("wan_subnet", "")),
            host_veth=str(raw.get("host_veth", "")),
            ns_veth=str(raw.get("ns_veth", "")),
            br_veth=str(raw.get("br_veth", "")),
            transit_cidr=str(raw.get("transit_cidr", "")),
            host_ip=str(raw.get("host_ip", "")),
            ns_ip=str(raw.get("ns_ip", "")),
            ports=tuple(int(p) for p in raw.get("ports", ())),
            added_server_ip=bool(raw.get("added_server_ip", False)),
            created_ns=bool(raw.get("created_ns", False)),
            previous_ip_forward=prev_ip_forward,
            updated_at=str(raw.get("updated_at", "")),
            docker_subnet=str(raw.get("docker_subnet", "10.20.0.0/24")),
            docker_bridge=str(raw.get("docker_bridge", "br-netlab-cwmp")),
            proxy_ip=str(raw.get("proxy_ip", "10.20.0.10")),
            genieacs_ip=str(raw.get("genieacs_ip", "10.20.0.11")),
            mongo_ip=str(raw.get("mongo_ip", "10.20.0.12")),
            routing_mode=str(raw.get("routing_mode", "l3_no_nat")),
        )
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class CwmpServiceStatus:
    schema_version: int
    backend: str
    active: bool
    namespace: str
    server_ip: str
    daemons: dict[str, int | None] = field(default_factory=dict)
    containers: list[dict[str, str]] = field(default_factory=list)
    interconnect: dict[str, Any] = field(default_factory=dict)
    endpoints: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RpcLatencySample:
    rpc_name: str
    cwmp_id: str
    latency_ms: float
    request_iso: str
    response_iso: str


@dataclass(frozen=True)
class RpcLatencySummary:
    schema_version: int
    source: str
    total_pairs: int
    per_rpc: dict[str, dict[str, float | int]]
    samples: tuple[RpcLatencySample, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "source": self.source,
            "total_pairs": self.total_pairs,
            "per_rpc": self.per_rpc,
            "samples": [asdict(s) for s in self.samples],
        }


@dataclass(frozen=True)
class GenieAcsDevice:
    device_id: str
    manufacturer: str
    oui: str
    product_class: str
    serial_number: str
    software_version: str
    connection_request_url: str
    last_inform: str
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False)
