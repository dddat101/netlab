"""Wire-Rate evaluation logic for TC-WR-01 (Unicast) and TC-WR-02 (Multicast)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .scorecard import CheckItem, Scorecard, Verdict


@dataclass(frozen=True)
class IperfUdpStats:
    packets: int
    lost_packets: int
    lost_percent: float
    jitter_ms: float
    bits_per_second: float
    throughput_mbps: float
    bytes_total: int
    source: str


def _load_json_input(path_or_dict: Path | str | Mapping[str, Any]) -> Mapping[str, Any]:
    if isinstance(path_or_dict, Mapping):
        return path_or_dict
    path = Path(path_or_dict)
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, Mapping):
        raise ValueError(f"Expected JSON object in {path}")
    return data


def parse_iperf3_udp_json(path_or_dict: Path | str | Mapping[str, Any]) -> IperfUdpStats:
    """Parse iperf3 UDP JSON output with interval fallback when end.sum is empty."""
    doc = _load_json_input(path_or_dict)

    # Support Python UDP engine summary format seamlessly as well
    if "unique_received" in doc and "end" not in doc:
        unique_rx = int(doc.get("unique_received") or 0)
        lost = int(doc.get("lost_packets", 0))
        lost_pct = float(doc.get("lost_percent", doc.get("loss_pct", 0.0)))
        bps = float(doc.get("bits_per_second", float(doc.get("throughput_mbps", 0.0)) * 1_000_000.0))
        return IperfUdpStats(
            packets=unique_rx,
            lost_packets=lost,
            lost_percent=lost_pct,
            jitter_ms=float(doc.get("jitter_ms", 0.0)),
            bits_per_second=bps,
            throughput_mbps=round(bps / 1_000_000.0, 3),
            bytes_total=int(doc.get("total_payload_bytes", 0)),
            source="udp_engine",
        )

    end = doc.get("end")
    end_sum = None
    if isinstance(end, Mapping):
        candidate = end.get("sum")
        if isinstance(candidate, Mapping) and int(candidate.get("packets", 0)) > 0:
            end_sum = candidate
        else:
            candidate_rx = end.get("sum_received")
            if isinstance(candidate_rx, Mapping) and int(candidate_rx.get("packets", 0)) > 0:
                end_sum = candidate_rx

    if end_sum is not None:
        packets = int(end_sum.get("packets", 0))
        lost_packets = int(end_sum.get("lost_packets", 0))
        if "lost_percent" in end_sum:
            lost_percent = float(end_sum["lost_percent"])
        else:
            lost_percent = (lost_packets / packets * 100.0) if packets > 0 else 100.0
        bps = float(end_sum.get("bits_per_second", 0.0))
        return IperfUdpStats(
            packets=packets,
            lost_packets=lost_packets,
            lost_percent=round(lost_percent, 6),
            jitter_ms=round(float(end_sum.get("jitter_ms", 0.0)), 4),
            bits_per_second=bps,
            throughput_mbps=round(bps / 1_000_000.0, 3),
            bytes_total=int(end_sum.get("bytes", 0)),
            source="end.sum",
        )

    intervals = doc.get("intervals")
    if isinstance(intervals, list) and intervals:
        total_packets = 0
        total_lost = 0
        total_bytes = 0
        jitter_values: list[float] = []
        weighted_bits = 0.0
        total_seconds = 0.0
        bps_values: list[float] = []
        for entry in intervals:
            if not isinstance(entry, Mapping):
                continue
            item = entry.get("sum")
            if not isinstance(item, Mapping):
                continue
            if item.get("omitted"):
                continue
            total_packets += int(item.get("packets", 0))
            total_lost += int(item.get("lost_packets", 0))
            total_bytes += int(item.get("bytes", 0))
            if "jitter_ms" in item:
                jitter_values.append(float(item["jitter_ms"]))
            if "bits_per_second" in item:
                bps_val = float(item["bits_per_second"])
                bps_values.append(bps_val)
                secs = float(item.get("seconds", 0.0))
                if secs > 0:
                    weighted_bits += bps_val * secs
                    total_seconds += secs
        if total_seconds > 0:
            avg_bps = weighted_bits / total_seconds
        else:
            avg_bps = sum(bps_values) / len(bps_values) if bps_values else 0.0
        avg_jitter = sum(jitter_values) / len(jitter_values) if jitter_values else 0.0
        lost_pct = (total_lost / total_packets * 100.0) if total_packets > 0 else 100.0
        return IperfUdpStats(
            packets=total_packets,
            lost_packets=total_lost,
            lost_percent=round(lost_pct, 6),
            jitter_ms=round(avg_jitter, 4),
            bits_per_second=avg_bps,
            throughput_mbps=round(avg_bps / 1_000_000.0, 3),
            bytes_total=total_bytes,
            source="intervals.fallback",
        )

    return IperfUdpStats(
        packets=0,
        lost_packets=0,
        lost_percent=100.0,
        jitter_ms=0.0,
        bits_per_second=0.0,
        throughput_mbps=0.0,
        bytes_total=0,
        source="empty",
    )


def evaluate_unicast_bidirectional(
    fwd_json: Path | str | Mapping[str, Any],
    rev_json: Path | str | Mapping[str, Any],
    *,
    mode: str,
    target_mbps: float,
    max_loss_pct: float = 0.0,
    min_throughput_ratio: float = 0.85,
    test_id: str = "TC-WR-01",
    artifacts: Mapping[str, str] | None = None,
) -> Scorecard:
    """Evaluate bidirectional UDP unicast wire-rate forwarding against loss and throughput floors."""
    fwd = parse_iperf3_udp_json(fwd_json)
    rev = parse_iperf3_udp_json(rev_json)
    min_mbps = round(target_mbps * min_throughput_ratio, 3)

    checks: list[CheckItem] = []
    for label, stats in (("forward", fwd), ("reverse", rev)):
        checks.append(
            CheckItem(
                name=f"{label}_packets",
                passed=stats.packets > 0,
                expected="> 0 packets",
                actual=f"{stats.packets} packets",
            )
        )
        checks.append(
            CheckItem(
                name=f"{label}_loss_pct",
                passed=stats.packets > 0 and stats.lost_percent <= max_loss_pct,
                expected=f"<= {max_loss_pct:.4f}%",
                actual=f"{stats.lost_percent:.4f}% ({stats.lost_packets}/{stats.packets})",
            )
        )
        checks.append(
            CheckItem(
                name=f"{label}_throughput_mbps",
                passed=stats.throughput_mbps >= min_mbps,
                expected=f">= {min_mbps:.2f} Mbps ({min_throughput_ratio:.0%} of {target_mbps:.1f} Mbps)",
                actual=f"{stats.throughput_mbps:.2f} Mbps",
            )
        )

    all_passed = all(c.passed for c in checks)
    verdict = Verdict.PASS if all_passed else Verdict.FAIL
    summary = (
        f"Unicast {mode}: FWD {fwd.throughput_mbps:.2f} Mbps ({fwd.lost_percent:.4f}% loss), "
        f"REV {rev.throughput_mbps:.2f} Mbps ({rev.lost_percent:.4f}% loss)"
    )

    metrics = {
        "mode": mode,
        "target_mbps": round(target_mbps, 3),
        "min_throughput_ratio": min_throughput_ratio,
        "min_throughput_mbps": min_mbps,
        "max_loss_pct": max_loss_pct,
        "forward": {
            "packets": fwd.packets,
            "lost_packets": fwd.lost_packets,
            "lost_percent": fwd.lost_percent,
            "jitter_ms": fwd.jitter_ms,
            "throughput_mbps": fwd.throughput_mbps,
            "source": fwd.source,
        },
        "reverse": {
            "packets": rev.packets,
            "lost_packets": rev.lost_packets,
            "lost_percent": rev.lost_percent,
            "jitter_ms": rev.jitter_ms,
            "throughput_mbps": rev.throughput_mbps,
            "source": rev.source,
        },
        "aggregate_mbps": round(fwd.throughput_mbps + rev.throughput_mbps, 3),
    }

    return Scorecard(
        test_id=test_id,
        title="Bidirectional Unicast Wire-Rate Forwarding",
        verdict=verdict,
        summary=summary,
        checks=tuple(checks),
        metrics=metrics,
        artifacts=dict(artifacts or {}),
    )


def evaluate_multicast(
    mcast_json: Path | str | Mapping[str, Any],
    *,
    expected_packets: int,
    max_loss_pct: float = 0.0,
    test_id: str = "TC-WR-02",
    artifacts: Mapping[str, str] | None = None,
) -> Scorecard:
    """Evaluate IPv4 multicast forwarding requiring full unique packet delivery."""
    doc = _load_json_input(mcast_json)
    expected = int(expected_packets)
    unique_received = int(doc.get("unique_received", 0))
    duplicate_packets = int(doc.get("duplicate_packets", 0))
    out_of_order_packets = int(doc.get("out_of_order_packets", 0))
    throughput_mbps = float(doc.get("throughput_mbps", 0.0))

    lost_packets = max(0, expected - unique_received) if expected > 0 else 0
    loss_pct = (lost_packets / expected * 100.0) if expected > 0 else 100.0

    delivery_ok = expected > 0 and unique_received > 0 and (
        unique_received >= expected if max_loss_pct == 0.0 else loss_pct <= max_loss_pct
    )
    checks = (
        CheckItem(
            name="multicast_unique_delivery",
            passed=delivery_ok,
            expected=f"{expected} unique packets (<= {max_loss_pct:.4f}% loss)",
            actual=f"{unique_received}/{expected} unique ({loss_pct:.4f}% loss)",
        ),
    )

    verdict = Verdict.PASS if delivery_ok else Verdict.FAIL
    summary = (
        f"Multicast: {unique_received}/{expected} unique packets "
        f"({loss_pct:.4f}% loss, {throughput_mbps:.2f} Mbps, "
        f"dup={duplicate_packets}, ooo={out_of_order_packets})"
    )
    metrics = {
        "expected_packets": expected,
        "unique_received": unique_received,
        "lost_packets": lost_packets,
        "loss_pct": round(loss_pct, 6),
        "duplicate_packets": duplicate_packets,
        "out_of_order_packets": out_of_order_packets,
        "throughput_mbps": round(throughput_mbps, 3),
    }

    return Scorecard(
        test_id=test_id,
        title="IPv4 Multicast Forwarding (1024B L2)",
        verdict=verdict,
        summary=summary,
        checks=checks,
        metrics=metrics,
        artifacts=dict(artifacts or {}),
    )
