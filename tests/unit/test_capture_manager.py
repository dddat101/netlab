"""Offline unit tests for multi-point CaptureManager (.pcap + --immediate-mode + manifest)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from netlab.capture import CaptureManager, CapturePoint
from netlab.runner import FakeCommandRunner, ProcessSupervisor


pytestmark = pytest.mark.unit


def test_capture_manager_uses_immediate_mode_pcap_and_writes_manifest(tmp_path: Path) -> None:
    fake = FakeCommandRunner()
    sup = ProcessSupervisor(fake, state_dir=tmp_path / "state")
    spawned: list[tuple[str, tuple[str, ...], str | None]] = []

    def fake_spawn(job_id: str, argv: list[str], **kwargs: object) -> object:
        netns = kwargs.get("netns")
        spawned.append((job_id, tuple(argv), str(netns) if netns else None))
        w_idx = argv.index("-w")
        Path(argv[w_idx + 1]).write_bytes(b"\xd4\xc3\xb2\xa1" + b"\x00" * 20)
        return None

    sup.spawn = fake_spawn  # type: ignore[method-assign]
    sup.stop = lambda job_id, grace_s=2.0: None  # type: ignore[method-assign]

    mgr = CaptureManager(sup, output_dir=tmp_path / "captures")
    active = mgr.start_capture(
        "tc_wr_01_unicast",
        [
            CapturePoint(name="wan", netns="ns-wan", interface="eth0", bpf="udp port 5002", snaplen=96),
            CapturePoint(name="lan", netns="ns-pc", interface="eth0", bpf="udp port 5002", snaplen=96),
        ],
    )
    record = mgr.stop_capture(active, outcome="passed")
    manifest_path = mgr.write_manifest()

    assert len(spawned) == 2
    for _, argv, _ in spawned:
        assert argv[0] == "tcpdump"
        assert "--immediate-mode" in argv
        assert "-s" in argv and "96" in argv
        w_path = argv[argv.index("-w") + 1]
        assert w_path.endswith(".pcap") and not w_path.endswith(".pcapng")

    assert record["outcome"] == "passed"
    assert set(record["files"].keys()) == {"wan", "lan"}
    doc = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert doc["schema_version"] == 1
    assert len(doc["entries"]) == 1
    assert doc["entries"][0]["test_id"] == "tc_wr_01_unicast"
