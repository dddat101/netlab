"""Multi-point tcpdump capture manager producing standard .pcap files and manifest.json."""

from __future__ import annotations

import json
import os
import re
import shlex
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from netlab.config.models import preserve_sudo_owner
from netlab.exceptions import CaptureError
from netlab.runner import ProcessSupervisor

CAPTURE_MANIFEST_SCHEMA_VERSION = 1


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sanitize_token(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("_")
    return cleaned or "capture"


@dataclass(frozen=True)
class CapturePoint:
    name: str
    netns: str | None
    interface: str
    bpf: str = ""
    snaplen: int = 96


@dataclass(frozen=True)
class ActiveCapturePoint:
    point: CapturePoint
    job_id: str
    pcap_path: Path
    log_path: Path


@dataclass(frozen=True)
class ActiveCapture:
    test_id: str
    started_at: str
    points: tuple[ActiveCapturePoint, ...]


@dataclass(frozen=True)
class CaptureRecord:
    test_id: str
    started_at: str
    stopped_at: str
    outcome: str
    files: dict[str, dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "test_id": self.test_id,
            "started_at": self.started_at,
            "stopped_at": self.stopped_at,
            "outcome": self.outcome,
            "files": self.files,
        }


class CaptureManager:
    """Starts and stops synchronized multi-point tcpdump captures per test case."""

    def __init__(
        self,
        supervisor: ProcessSupervisor,
        *,
        output_dir: Path,
        immediate_mode: bool = True,
    ) -> None:
        self._supervisor = supervisor
        self._output_dir = output_dir
        self._immediate_mode = immediate_mode
        self._records: list[CaptureRecord] = []
        self._counter = 0

    @property
    def output_dir(self) -> Path:
        return self._output_dir

    def start_capture(
        self,
        test_id: str,
        points: Sequence[CapturePoint],
    ) -> ActiveCapture:
        if not points:
            raise CaptureError("At least one CapturePoint is required to start capture")
        self._output_dir.mkdir(parents=True, exist_ok=True)
        preserve_sudo_owner(self._output_dir)
        self._counter += 1
        stem = _sanitize_token(test_id)
        started_at = _utc_now_iso()
        active_points: list[ActiveCapturePoint] = []

        try:
            for point in points:
                point_token = _sanitize_token(point.name)
                pcap_path = self._output_dir / f"{stem}_{point_token}.pcap"
                log_path = self._output_dir / f"{stem}_{point_token}.tcpdump.log"
                job_id = f"cap-{self._counter}-{stem}-{point_token}"

                argv: list[str] = ["tcpdump"]
                if self._immediate_mode:
                    argv.append("--immediate-mode")
                argv.extend(
                    [
                        "-U",
                        "-n",
                        "-s",
                        str(point.snaplen),
                        "-i",
                        point.interface,
                        "-w",
                        str(pcap_path),
                    ]
                )
                if point.bpf.strip():
                    argv.extend(shlex.split(point.bpf))

                self._supervisor.spawn(
                    job_id,
                    argv,
                    netns=point.netns,
                    log_path=log_path,
                )
                active_points.append(
                    ActiveCapturePoint(
                        point=point,
                        job_id=job_id,
                        pcap_path=pcap_path,
                        log_path=log_path,
                    )
                )
        except Exception as exc:
            for started in reversed(active_points):
                try:
                    self._supervisor.stop(started.job_id, grace_s=1.0)
                except Exception:
                    pass
            raise CaptureError(f"Failed to start capture for {test_id}: {exc}") from exc

        return ActiveCapture(
            test_id=test_id,
            started_at=started_at,
            points=tuple(active_points),
        )

    def stop_capture(
        self,
        active: ActiveCapture,
        *,
        outcome: str = "passed",
        grace_s: float = 2.0,
    ) -> dict[str, Any]:
        files: dict[str, dict[str, Any]] = {}
        for item in active.points:
            self._supervisor.stop(item.job_id, grace_s=grace_s)
            size_bytes = item.pcap_path.stat().st_size if item.pcap_path.is_file() else 0
            files[item.point.name] = {
                "path": str(item.pcap_path),
                "netns": item.point.netns,
                "interface": item.point.interface,
                "bpf": item.point.bpf,
                "snaplen": item.point.snaplen,
                "size_bytes": size_bytes,
            }

        record = CaptureRecord(
            test_id=active.test_id,
            started_at=active.started_at,
            stopped_at=_utc_now_iso(),
            outcome=outcome,
            files=files,
        )
        self._records.append(record)
        return record.to_dict()

    def write_manifest(self) -> Path:
        self._output_dir.mkdir(parents=True, exist_ok=True)
        preserve_sudo_owner(self._output_dir)
        manifest_path = self._output_dir / "manifest.json"
        payload = {
            "schema_version": CAPTURE_MANIFEST_SCHEMA_VERSION,
            "generated_at": _utc_now_iso(),
            "entries": [rec.to_dict() for rec in self._records],
        }
        serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            prefix=".manifest.",
            suffix=".tmp",
            dir=str(self._output_dir),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_name, 0o644)
            preserve_sudo_owner(Path(tmp_name))
            os.replace(tmp_name, manifest_path)
        finally:
            if os.path.exists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
        return manifest_path
