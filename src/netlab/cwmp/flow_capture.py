"""Per-test CWMP flow capture combining WAN PCAP, GenieACS SOAP trace, and Mermaid diagrams."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import tempfile
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

import yaml

from netlab.capture import ActiveCapture, CaptureManager, CapturePoint
from netlab.config.models import preserve_sudo_owner
from netlab.runner import CommandRunner, DryRunRunner

from .models import CWMP_STATE_SCHEMA_VERSION
from .soap import parse_cwmp_message

_PARAM_PATH_RE = re.compile(r"<(?:[A-Za-z0-9_-]+:)?ParameterPath[^>]*>([^<]*)</(?:[A-Za-z0-9_-]+:)?ParameterPath>")
_PARAM_INFO_RE = re.compile(r"<(?:[A-Za-z0-9_-]+:)?ParameterInfoStruct\b")
_SPV_STATUS_RE = re.compile(r"<(?:[A-Za-z0-9_-]+:)?Status[^>]*>([^<]+)</(?:[A-Za-z0-9_-]+:)?Status>")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _write_text_atomic(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    preserve_sudo_owner(path.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, 0o644)
        preserve_sudo_owner(Path(tmp_name))
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    return path


def _sanitize_mermaid_label(text: str) -> str:
    cleaned = re.sub(r"[\r\n\t]+", " ", text)
    cleaned = cleaned.replace(";", ",").replace('"', "'")
    return cleaned.strip()


def extract_port_from_url(url: str) -> int | None:
    """Extract an explicit TCP port from an HTTP/HTTPS URL, or return None."""
    if not url:
        return None
    try:
        parsed = urllib.parse.urlparse(url)
        return parsed.port
    except ValueError:
        return None


def build_cwmp_bpf(
    *,
    ports: Sequence[int],
    connection_request_url: str = "",
) -> str:
    """Build a deduplicated tcpdump BPF expression covering CWMP and Connection Request ports."""
    unique_ports: set[int] = {int(p) for p in ports if int(p) > 0}
    cr_port = extract_port_from_url(connection_request_url)
    if cr_port and cr_port > 0:
        unique_ports.add(cr_port)
    if not unique_ports:
        return ""
    return " or ".join(f"tcp port {port}" for port in sorted(unique_ports))


@dataclass(frozen=True)
class CwmpFlowStep:
    index: int
    timestamp: str
    direction: str
    event: str
    device_id: str = ""
    client_ip: str = ""
    method: str = ""
    url: str = ""
    status_code: int | None = None
    rpc_name: str = ""
    cwmp_id: str = ""
    events: tuple[str, ...] = ()
    parameter_names: tuple[str, ...] = ()
    parameter_count: int = 0
    parameter_value_lengths: dict[str, int] = field(default_factory=dict)
    parameter_path: str = ""
    spv_status: str = ""
    fault_code: int | None = None
    fault_string: str = ""
    has_auth_header: bool = False
    has_www_authenticate: bool = False
    has_session_cookie: bool = False
    content_length: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "timestamp": self.timestamp,
            "direction": self.direction,
            "event": self.event,
            "device_id": self.device_id,
            "client_ip": self.client_ip,
            "method": self.method,
            "url": self.url,
            "status_code": self.status_code,
            "rpc_name": self.rpc_name,
            "cwmp_id": self.cwmp_id,
            "events": list(self.events),
            "parameter_names": list(self.parameter_names),
            "parameter_count": self.parameter_count,
            "parameter_value_lengths": dict(self.parameter_value_lengths),
            "parameter_path": self.parameter_path,
            "spv_status": self.spv_status,
            "fault_code": self.fault_code,
            "fault_string": self.fault_string,
            "has_auth_header": self.has_auth_header,
            "has_www_authenticate": self.has_www_authenticate,
            "has_session_cookie": self.has_session_cookie,
            "content_length": self.content_length,
        }


@dataclass(frozen=True)
class CwmpFlowTrace:
    test_id: str
    started_at: str
    stopped_at: str
    device_id: str = ""
    pcap_path: str = ""
    steps: tuple[CwmpFlowStep, ...] = ()
    rpc_counts: dict[str, int] = field(default_factory=dict)
    event_codes: tuple[str, ...] = ()
    fault_codes: tuple[int, ...] = ()
    schema_version: int = CWMP_STATE_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "test_id": self.test_id,
            "started_at": self.started_at,
            "stopped_at": self.stopped_at,
            "device_id": self.device_id,
            "pcap_path": self.pcap_path,
            "step_count": len(self.steps),
            "rpc_counts": dict(self.rpc_counts),
            "event_codes": list(self.event_codes),
            "fault_codes": list(self.fault_codes),
            "steps": [step.to_dict() for step in self.steps],
        }


@dataclass(frozen=True)
class CwmpFlowArtifacts:
    test_id: str
    trace: CwmpFlowTrace
    pcap_path: Path | None = None
    pcap_size_bytes: int = 0
    trace_json_path: Path | None = None
    summary_txt_path: Path | None = None
    diagram_mmd_path: Path | None = None
    pcap_timeline_path: Path | None = None

    def as_scorecard_artifacts(self) -> dict[str, str]:
        out: dict[str, str] = {}
        if self.pcap_path is not None:
            out["pcap"] = str(self.pcap_path)
        if self.trace_json_path is not None:
            out["flow_trace_json"] = str(self.trace_json_path)
        if self.summary_txt_path is not None:
            out["flow_summary_txt"] = str(self.summary_txt_path)
        if self.diagram_mmd_path is not None:
            out["flow_diagram_mmd"] = str(self.diagram_mmd_path)
        if self.pcap_timeline_path is not None:
            out["pcap_timeline_txt"] = str(self.pcap_timeline_path)
        return out


def _normalize_headers(raw_headers: Any) -> dict[str, str]:
    if not isinstance(raw_headers, dict):
        return {}
    return {str(k).lower(): str(v) for k, v in raw_headers.items()}


def _coerce_timestamp(raw_ts: Any) -> str:
    if isinstance(raw_ts, datetime):
        return raw_ts.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return str(raw_ts or "").strip()


def _parse_int_or_none(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def parse_genieacs_debug_slice(
    debug_text: str,
    *,
    device_id: str | None = None,
) -> list[CwmpFlowStep]:
    """Parse a slice of GenieACS YAML debug log into ordered CwmpFlowStep entries."""
    steps: list[CwmpFlowStep] = []
    if not debug_text.strip():
        return steps

    for chunk in re.split(r"(?m)^---\s*$", debug_text):
        stripped = chunk.strip()
        if not stripped:
            continue
        try:
            doc = yaml.safe_load(stripped)
        except yaml.YAMLError:
            continue
        if not isinstance(doc, dict):
            continue

        event = str(doc.get("event", "")).strip()
        if event not in {"incoming HTTP request", "outgoing HTTP response"}:
            continue

        doc_device_id = str(doc.get("deviceId", "")).strip()
        if device_id and doc_device_id and doc_device_id != device_id:
            continue

        headers = _normalize_headers(doc.get("headers"))
        direction = "DUT -> ACS" if event == "incoming HTTP request" else "ACS -> DUT"
        client_ip = headers.get("x-real-ip") or str(doc.get("remoteAddress", "")).strip()
        method = str(doc.get("method", "")).strip()
        url = str(doc.get("url", "")).strip()
        status_code = _parse_int_or_none(doc.get("statusCode"))
        body_raw = doc.get("body", "")
        body = body_raw if isinstance(body_raw, str) else str(body_raw or "")
        body_stripped = body.strip()
        content_len = _parse_int_or_none(headers.get("content-length"))
        if content_len is None:
            content_len = len(body.encode("utf-8"))

        has_auth_header = "authorization" in headers
        has_www_authenticate = "www-authenticate" in headers
        has_session_cookie = ("cookie" in headers) or ("set-cookie" in headers)

        rpc_name = ""
        cwmp_id = ""
        events: tuple[str, ...] = ()
        parameter_names: tuple[str, ...] = ()
        parameter_count = 0
        parameter_value_lengths: dict[str, int] = {}
        parameter_path = ""
        spv_status = ""
        fault_code: int | None = None
        fault_string = ""

        if event == "incoming HTTP request" and not body_stripped:
            rpc_name = "EMPTY_POST"
        elif event == "outgoing HTTP response" and status_code == 401:
            rpc_name = "HTTP_401_CHALLENGE"
        elif event == "outgoing HTTP response" and status_code == 204:
            rpc_name = "HTTP_204_END"
        elif body_stripped.startswith("<"):
            parsed = parse_cwmp_message(body_stripped)
            if parsed is not None:
                rpc_name = parsed.rpc_name
                cwmp_id = parsed.cwmp_id
                events = parsed.events
                fault_code = parsed.fault_code
                fault_string = parsed.fault_string
                if parsed.parameter_names:
                    parameter_names = parsed.parameter_names
                    parameter_count = len(parsed.parameter_names)
                elif parsed.parameters:
                    parameter_names = tuple(parsed.parameters.keys())
                    parameter_count = len(parsed.parameters)
                    parameter_value_lengths = {k: len(v) for k, v in parsed.parameters.items()}
                if rpc_name == "GetParameterNames":
                    m_path = _PARAM_PATH_RE.search(body_stripped)
                    if m_path:
                        parameter_path = m_path.group(1).strip()
                elif rpc_name == "GetParameterNamesResponse":
                    parameter_count = len(_PARAM_INFO_RE.findall(body_stripped))
                elif rpc_name == "SetParameterValuesResponse":
                    m_status = _SPV_STATUS_RE.search(body_stripped)
                    if m_status:
                        spv_status = m_status.group(1).strip()

        if not rpc_name:
            if status_code is not None:
                rpc_name = f"HTTP_{status_code}"
            else:
                rpc_name = method or "HTTP"

        steps.append(
            CwmpFlowStep(
                index=len(steps) + 1,
                timestamp=_coerce_timestamp(doc.get("timestamp")),
                direction=direction,
                event=event,
                device_id=doc_device_id,
                client_ip=client_ip,
                method=method,
                url=url,
                status_code=status_code,
                rpc_name=rpc_name,
                cwmp_id=cwmp_id,
                events=events,
                parameter_names=parameter_names,
                parameter_count=parameter_count,
                parameter_value_lengths=parameter_value_lengths,
                parameter_path=parameter_path,
                spv_status=spv_status,
                fault_code=fault_code,
                fault_string=fault_string,
                has_auth_header=has_auth_header,
                has_www_authenticate=has_www_authenticate,
                has_session_cookie=has_session_cookie,
                content_length=content_len,
            )
        )
    return steps


def build_flow_trace(
    *,
    test_id: str,
    started_at: str,
    stopped_at: str,
    steps: Sequence[CwmpFlowStep],
    device_id: str = "",
    pcap_path: str = "",
) -> CwmpFlowTrace:
    rpc_counts: dict[str, int] = {}
    seen_events: list[str] = []
    seen_faults: list[int] = []
    resolved_device = device_id

    for step in steps:
        if not resolved_device and step.device_id:
            resolved_device = step.device_id
        rpc_counts[step.rpc_name] = rpc_counts.get(step.rpc_name, 0) + 1
        for ev in step.events:
            if ev not in seen_events:
                seen_events.append(ev)
        if step.fault_code is not None and step.fault_code not in seen_faults:
            seen_faults.append(step.fault_code)

    return CwmpFlowTrace(
        test_id=test_id,
        started_at=started_at,
        stopped_at=stopped_at,
        device_id=resolved_device,
        pcap_path=pcap_path,
        steps=tuple(steps),
        rpc_counts=rpc_counts,
        event_codes=tuple(seen_events),
        fault_codes=tuple(seen_faults),
    )


def _step_detail_text(step: CwmpFlowStep) -> str:
    parts: list[str] = []
    if step.events:
        parts.append("events=[" + ", ".join(step.events) + "]")
    if step.parameter_path:
        parts.append(f"path={step.parameter_path}")
    if step.parameter_count > 0:
        if step.parameter_count <= 2 and step.parameter_names:
            parts.append("params=" + ",".join(step.parameter_names))
        else:
            parts.append(f"params={step.parameter_count}")
    if step.spv_status:
        parts.append(f"status={step.spv_status}")
    if step.fault_code is not None:
        fault_desc = f"fault={step.fault_code}"
        if step.fault_string:
            fault_desc += f" ({step.fault_string})"
        parts.append(fault_desc)
    if step.has_www_authenticate:
        parts.append("Digest challenge")
    elif step.has_auth_header:
        parts.append("Digest auth")
    if step.has_session_cookie:
        parts.append("Cookie")
    return "; ".join(parts)


def format_flow_summary(trace: CwmpFlowTrace) -> str:
    """Format a CwmpFlowTrace as a pure-ASCII human-readable timeline table."""
    lines = [
        f"=== CWMP FLOW TRACE: {trace.test_id} ===",
        f"Device    : {trace.device_id or 'unknown'}",
        f"Window    : {trace.started_at} -> {trace.stopped_at}",
        f"Steps     : {len(trace.steps)}",
        f"Events    : {', '.join(trace.event_codes) if trace.event_codes else 'none'}",
        f"Faults    : {', '.join(str(c) for c in trace.fault_codes) if trace.fault_codes else 'none'}",
        f"PCAP      : {trace.pcap_path or 'none'}",
    ]
    if trace.rpc_counts:
        counts_str = ", ".join(f"{k}={v}" for k, v in sorted(trace.rpc_counts.items()))
        lines.append(f"RPC Counts: {counts_str}")
    lines.append("")
    if not trace.steps:
        lines.append("  (No CWMP HTTP/SOAP steps captured in this window.)")
        return "\n".join(lines) + "\n"

    lines.append(f"{'#':>3}  {'Timestamp':<24}  {'Dir':<10}  {'HTTP':<6}  {'RPC / Action':<28}  {'ID':<8}  Detail")
    lines.append("-" * 116)
    for step in trace.steps:
        http_col = str(step.status_code) if step.status_code is not None else (step.method or "-")
        ts_short = step.timestamp[-12:] if len(step.timestamp) > 24 else step.timestamp
        lines.append(
            f"{step.index:>3}  {ts_short:<24}  {step.direction:<10}  {http_col:<6}  "
            f"{step.rpc_name:<28}  {(step.cwmp_id or '-'):<8}  {_step_detail_text(step)}"
        )
    return "\n".join(lines) + "\n"


def render_flow_mermaid(trace: CwmpFlowTrace) -> str:
    """Render a CwmpFlowTrace as a pure-ASCII Mermaid sequenceDiagram."""
    lines = [
        "sequenceDiagram",
        "    participant DUT as DUT (CWMP Client)",
        "    participant ACS as ACS (GenieACS)",
    ]
    if not trace.steps:
        lines.append("    Note over DUT,ACS: No CWMP steps captured")
        return "\n".join(lines) + "\n"

    for step in trace.steps:
        arrow = "DUT->>ACS" if step.direction == "DUT -> ACS" else "ACS-->>DUT"
        prefix = f"HTTP {step.status_code}" if step.status_code is not None else f"{step.method or 'POST'} {step.url or '/'}"
        detail = _step_detail_text(step)
        id_suffix = f" [id={step.cwmp_id}]" if step.cwmp_id else ""
        label = f"{prefix}: {step.rpc_name}{id_suffix}"
        if detail:
            label += f" ({detail})"
        lines.append(f"    {arrow}: {_sanitize_mermaid_label(label)}")
    return "\n".join(lines) + "\n"


class CwmpFlowCapture:
    """Per-test capture controller combining WAN PCAP, GenieACS YAML trace slicing, and tshark timeline."""

    def __init__(
        self,
        *,
        test_id: str,
        output_dir: Path,
        capture_manager: CaptureManager,
        runner: CommandRunner,
        wan_ns: str,
        wan_iface: str = "eth0",
        debug_log_path: Path | None = None,
        bpf: str = "",
        capture_enabled: bool = True,
        dry_run: bool = False,
        which_fn: Callable[[str], str | None] = shutil.which,
    ) -> None:
        self.test_id = test_id
        self.output_dir = output_dir
        self._capture_manager = capture_manager
        self._runner = runner
        self._wan_ns = wan_ns
        self._wan_iface = wan_iface
        self._debug_log_path = debug_log_path
        self._bpf = bpf
        self._capture_enabled = capture_enabled
        self._dry_run = dry_run or isinstance(runner, DryRunRunner)
        self._which = which_fn

        self._started_at: str = ""
        self._start_offset: int = 0
        self._active_capture: ActiveCapture | None = None
        self._artifacts: CwmpFlowArtifacts | None = None

    @property
    def artifacts(self) -> CwmpFlowArtifacts | None:
        return self._artifacts

    def start(self) -> None:
        self._started_at = _utc_now_iso()
        if self._dry_run:
            return
        if self._debug_log_path is not None and self._debug_log_path.is_file():
            try:
                self._start_offset = self._debug_log_path.stat().st_size
            except OSError:
                self._start_offset = 0
        else:
            self._start_offset = 0

        if self._capture_enabled:
            self._active_capture = self._capture_manager.start_capture(
                self.test_id,
                [
                    CapturePoint(
                        name="wan",
                        netns=self._wan_ns,
                        interface=self._wan_iface,
                        bpf=self._bpf,
                        snaplen=0,
                    )
                ],
            )

    def _read_debug_slice(self) -> str:
        if self._debug_log_path is None or not self._debug_log_path.is_file():
            return ""
        try:
            size = self._debug_log_path.stat().st_size
            offset = self._start_offset if size >= self._start_offset else 0
            with self._debug_log_path.open("rb") as handle:
                handle.seek(offset)
                raw = handle.read()
            return raw.decode("utf-8", errors="replace")
        except OSError:
            return ""

    def _export_pcap_timeline(self, pcap_path: Path) -> Path | None:
        if self._which("tshark") is None:
            return None
        display_filter = "http or tcp.flags.syn==1 or tcp.flags.fin==1 or tcp.flags.reset==1"
        res = self._runner.run(
            ["tshark", "-n", "-r", str(pcap_path), "-Y", display_filter],
            timeout_s=15.0,
            check=False,
        )
        if res.returncode != 0:
            # Fallback via stdin redirection when OS AppArmor restricts tshark direct file opens under /home
            res = self._runner.run(
                [
                    "sh",
                    "-c",
                    f"tshark -n -r - -Y {shlex.quote(display_filter)} < {shlex.quote(str(pcap_path))}",
                ],
                timeout_s=15.0,
                check=False,
            )
        if res.returncode != 0:
            return None
        timeline_path = self.output_dir / "pcap_timeline.txt"
        cleaned = res.stdout.replace("\u2192", "->").encode("ascii", errors="replace").decode("ascii")
        body = cleaned if cleaned.strip() else "(No HTTP or TCP control packets matched filter.)\n"
        return _write_text_atomic(timeline_path, body)

    def stop(
        self,
        *,
        outcome: str = "passed",
        device_id: str | None = None,
    ) -> CwmpFlowArtifacts:
        stopped_at = _utc_now_iso()
        if self._dry_run:
            empty_trace = build_flow_trace(
                test_id=self.test_id,
                started_at=self._started_at or stopped_at,
                stopped_at=stopped_at,
                steps=(),
                device_id=device_id or "",
            )
            self._artifacts = CwmpFlowArtifacts(test_id=self.test_id, trace=empty_trace)
            return self._artifacts

        pcap_path: Path | None = None
        pcap_size = 0
        if self._active_capture is not None:
            cap_record = self._capture_manager.stop_capture(self._active_capture, outcome=outcome)
            self._active_capture = None
            wan_info = cap_record.get("files", {}).get("wan", {})
            if isinstance(wan_info, dict) and wan_info.get("path"):
                pcap_path = Path(str(wan_info["path"]))
                pcap_size = int(wan_info.get("size_bytes", 0))

        debug_slice = self._read_debug_slice()
        steps = parse_genieacs_debug_slice(debug_slice, device_id=device_id)
        trace = build_flow_trace(
            test_id=self.test_id,
            started_at=self._started_at or stopped_at,
            stopped_at=stopped_at,
            steps=steps,
            device_id=device_id or "",
            pcap_path=str(pcap_path) if pcap_path is not None else "",
        )

        trace_json_path = _write_text_atomic(
            self.output_dir / "flow_trace.json",
            json.dumps(trace.to_dict(), indent=2, sort_keys=True) + "\n",
        )
        summary_txt_path = _write_text_atomic(
            self.output_dir / "flow_summary.txt",
            format_flow_summary(trace),
        )
        diagram_mmd_path = _write_text_atomic(
            self.output_dir / "flow_diagram.mmd",
            render_flow_mermaid(trace),
        )

        pcap_timeline_path: Path | None = None
        if pcap_path is not None and pcap_path.is_file() and pcap_size > 24:
            pcap_timeline_path = self._export_pcap_timeline(pcap_path)

        self._artifacts = CwmpFlowArtifacts(
            test_id=self.test_id,
            trace=trace,
            pcap_path=pcap_path,
            pcap_size_bytes=pcap_size,
            trace_json_path=trace_json_path,
            summary_txt_path=summary_txt_path,
            diagram_mmd_path=diagram_mmd_path,
            pcap_timeline_path=pcap_timeline_path,
        )
        return self._artifacts
