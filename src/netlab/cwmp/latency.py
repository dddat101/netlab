"""CWMP RPC latency parser for GenieACS YAML debug logs."""

from __future__ import annotations

import math
import re
from datetime import datetime
from pathlib import Path

from netlab.exceptions import NetlabError

from .models import CWMP_STATE_SCHEMA_VERSION, RpcLatencySample, RpcLatencySummary

RPC_PAIRS: tuple[tuple[str, str], ...] = (
    ("GetParameterValues", "GetParameterValuesResponse"),
    ("GetParameterNames", "GetParameterNamesResponse"),
    ("SetParameterValues", "SetParameterValuesResponse"),
    ("GetParameterAttributes", "GetParameterAttributesResponse"),
    ("SetParameterAttributes", "SetParameterAttributesResponse"),
    ("AddObject", "AddObjectResponse"),
    ("DeleteObject", "DeleteObjectResponse"),
    ("Download", "DownloadResponse"),
    ("Upload", "UploadResponse"),
    ("Reboot", "RebootResponse"),
    ("Inform", "InformResponse"),
)

_TS_RE = re.compile(r"timestamp:\s*([^\n]+)")
_CWMP_ID_RE = re.compile(r"<(?:[A-Za-z0-9_-]+:)?ID[^>]*>([^<]+)</(?:[A-Za-z0-9_-]+:)?ID>")


def _parse_chunk(chunk: str) -> tuple[datetime | None, str, str | None, str]:
    ts_match = _TS_RE.search(chunk)
    if not ts_match:
        return None, "", None, ""
    ts_raw = ts_match.group(1).strip().strip('"').strip("'")
    try:
        ts = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
    except ValueError:
        return None, "", None, ""

    id_match = _CWMP_ID_RE.search(chunk)
    cwmp_id = id_match.group(1).strip() if id_match else ""
    if not cwmp_id:
        return None, "", None, ""

    found_rpc: str | None = None
    for req_tag, resp_tag in RPC_PAIRS:
        if re.search(rf"<(?:[A-Za-z0-9_-]+:)?{req_tag}(?:[\s>/])", chunk):
            found_rpc = req_tag
            break
        if re.search(rf"<(?:[A-Za-z0-9_-]+:)?{resp_tag}(?:[\s>/])", chunk):
            found_rpc = resp_tag
            break
    return ts, cwmp_id, found_rpc, ts_raw


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = max(0, min(len(sorted_vals) - 1, math.ceil((pct / 100.0) * len(sorted_vals)) - 1))
    return sorted_vals[idx]


def analyze_debug_text(
    content: str,
    *,
    source: str = "<memory>",
    target_rpc: str | None = None,
) -> RpcLatencySummary:
    """Parse GenieACS YAML debug text and compute per-RPC latency statistics in milliseconds."""
    req_by_id: dict[str, tuple[datetime, str, str]] = {}
    resp_to_req = {resp: req for req, resp in RPC_PAIRS}
    req_names = {req for req, _ in RPC_PAIRS}

    samples: list[RpcLatencySample] = []
    grouped: dict[str, list[float]] = {}

    for chunk in re.split(r"(?m)^---\s*$", content):
        ts, cwmp_id, rpc_name, ts_raw = _parse_chunk(chunk)
        if ts is None or not cwmp_id or not rpc_name:
            continue

        if rpc_name in req_names:
            req_by_id[cwmp_id] = (ts, rpc_name, ts_raw)
        elif rpc_name in resp_to_req and cwmp_id in req_by_id:
            req_ts, req_name, req_iso = req_by_id.pop(cwmp_id)
            if resp_to_req[rpc_name] != req_name:
                continue
            if target_rpc and req_name.lower() != target_rpc.lower():
                continue
            latency_ms = max(0.0, (ts - req_ts).total_seconds() * 1000.0)
            samples.append(
                RpcLatencySample(
                    rpc_name=req_name,
                    cwmp_id=cwmp_id,
                    latency_ms=round(latency_ms, 3),
                    request_iso=req_iso,
                    response_iso=ts_raw,
                )
            )
            grouped.setdefault(req_name, []).append(latency_ms)

    per_rpc: dict[str, dict[str, float | int]] = {}
    for rpc_name, values in sorted(grouped.items()):
        ordered = sorted(values)
        per_rpc[rpc_name] = {
            "count": len(ordered),
            "min_ms": round(ordered[0], 3),
            "avg_ms": round(sum(ordered) / len(ordered), 3),
            "p95_ms": round(_percentile(ordered, 95.0), 3),
            "max_ms": round(ordered[-1], 3),
        }

    return RpcLatencySummary(
        schema_version=CWMP_STATE_SCHEMA_VERSION,
        source=source,
        total_pairs=len(samples),
        per_rpc=per_rpc,
        samples=tuple(samples),
    )


def analyze_genieacs_debug_log(log_path: Path, *, target_rpc: str | None = None) -> RpcLatencySummary:
    if not log_path.is_file():
        raise NetlabError(f"CWMP debug log file not found: {log_path}")
    return analyze_debug_text(
        log_path.read_text(encoding="utf-8", errors="replace"),
        source=str(log_path),
        target_rpc=target_rpc,
    )


def format_latency_text(summary: RpcLatencySummary) -> str:
    lines = [f"=== CWMP RPC LATENCY SUMMARY (source={summary.source}, pairs={summary.total_pairs}) ==="]
    if not summary.per_rpc:
        lines.append("  No matched CWMP RPC request/response pairs found.")
        return "\n".join(lines)
    lines.append(f"{'RPC Method':<26} {'Count':>6} {'Min(ms)':>10} {'Avg(ms)':>10} {'P95(ms)':>10} {'Max(ms)':>10}")
    lines.append("-" * 78)
    for rpc_name, stat in summary.per_rpc.items():
        lines.append(
            f"{rpc_name:<26} {int(stat['count']):>6} {float(stat['min_ms']):>10.2f} "
            f"{float(stat['avg_ms']):>10.2f} {float(stat['p95_ms']):>10.2f} {float(stat['max_ms']):>10.2f}"
        )
    return "\n".join(lines)
