"""Offline unit tests for `netlab cwmp` CLI, StateObserver CWMP view, and pytest plugin options."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from netlab.cli.main import main
from netlab.config import load_lab_config
from netlab.infra import NetlinkCli
from netlab.infra.state import StateObserver
from netlab.pytest_plugin import build_cli_overrides
from netlab.runner import FakeCommandRunner, ProcessSupervisor

pytestmark = pytest.mark.unit


def test_cli_cwmp_dry_run_up_down_status_and_latency(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc_up = main(["--work-dir", str(tmp_path), "cwmp", "up", "--backend", "mock", "--mode", "host", "--dry-run", "--json"])
    assert rc_up == 0
    up_payload = json.loads(capsys.readouterr().out)
    assert up_payload["schema_version"] == 1
    assert up_payload["backend"] == "mock"

    rc_st = main(["--work-dir", str(tmp_path), "cwmp", "status", "--backend", "mock", "--json"])
    assert rc_st == 0
    st_payload = json.loads(capsys.readouterr().out)
    assert st_payload["backend"] == "mock"
    assert st_payload["active"] is False

    rc_down = main(["--work-dir", str(tmp_path), "cwmp", "down", "--backend", "mock", "--dry-run", "--json"])
    assert rc_down == 0
    down_payload = json.loads(capsys.readouterr().out)
    assert down_payload["ok"] is True

    debug_yaml = tmp_path / "genieacs-debug.yaml"
    debug_yaml.write_text(
        "---\ntimestamp: 2026-12-18T10:00:00.000Z\nbody: '<cwmp:ID>1</cwmp:ID><cwmp:Inform/>'\n"
        "---\ntimestamp: 2026-12-18T10:00:00.080Z\nbody: '<cwmp:ID>1</cwmp:ID><cwmp:InformResponse/>'\n",
        encoding="utf-8",
    )
    rc_lat = main(["--work-dir", str(tmp_path), "cwmp", "latency", "--log", str(debug_yaml), "--json"])
    assert rc_lat == 0
    lat_payload = json.loads(capsys.readouterr().out)
    assert lat_payload["schema_version"] == 1
    assert lat_payload["total_pairs"] == 1
    assert lat_payload["per_rpc"]["Inform"]["avg_ms"] == pytest.approx(80.0, abs=0.5)


def test_state_observer_reports_cwmp_section_and_plugin_option(tmp_path: Path) -> None:
    cfg = load_lab_config("virtual", work_dir=tmp_path)
    cfg.paths.ensure_dirs()
    fake = FakeCommandRunner()
    obs = StateObserver(cfg, NetlinkCli(fake), ProcessSupervisor(fake, state_dir=cfg.paths.state_dir))
    snap = obs.collect()
    assert "cwmp" in snap
    assert snap["cwmp"]["backend"] == "mock"
    assert snap["cwmp"]["server_ip"] == "10.10.0.10"
    assert "CWMP (mock):" in obs.format_text(snap)

    class _FakePytestConfig:
        def getoption(self, name: str, default: object = None) -> object:
            return "genieacs" if name == "--cwmp-backend" else default

    overrides = build_cli_overrides(_FakePytestConfig())
    assert overrides["cwmp.backend"] == "genieacs"


def test_cli_setup_cwmp_flags_and_cwmp_up_uses_profile_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_setup: list[dict[str, object]] = []
    seen_up: list[dict[str, object]] = []

    def fake_setup(self: object, mode: str | None = None, **kwargs: object) -> object:
        seen_setup.append({"mode": mode, **kwargs})
        from netlab.infra.topology import TopologyState

        return TopologyState(1, True, mode or "virtual", (), (), (), "")

    def fake_up(self: object, **kwargs: object) -> object:
        seen_up.append(dict(kwargs))
        from netlab.cwmp.models import CwmpServiceStatus

        return CwmpServiceStatus(1, "mock", True, "", "10.10.0.10")

    monkeypatch.setattr("netlab.cli.main.TopologyManager.setup", fake_setup)
    monkeypatch.setattr("netlab.cli.main.CwmpServiceManager.up", fake_up)

    assert main(["--work-dir", str(tmp_path), "setup", "--virtual", "--cwmp", "--cwmp-mode", "netns", "--dry-run"]) == 0
    assert main(["--work-dir", str(tmp_path), "setup", "--virtual", "--no-cwmp", "--dry-run"]) == 0
    assert seen_setup[0]["cwmp"] is True
    assert seen_setup[0]["cwmp_mode"] == "netns"
    assert seen_setup[1]["cwmp"] is False

    monkeypatch.setenv("NETLAB_CWMP__MODE", "host")
    assert main(["--work-dir", str(tmp_path), "cwmp", "up", "--backend", "mock", "--dry-run"]) == 0
    assert seen_up[0]["mode"] == "host"


def test_state_observer_prefers_active_genieacs_interconnect_over_default_profile(tmp_path: Path) -> None:
    cfg = load_lab_config("virtual", work_dir=tmp_path)
    cfg.paths.ensure_dirs()
    (cfg.paths.state_dir / "cwmp-genieacs.json").write_text(
        json.dumps({"active": True, "proxy_ip": "10.20.0.10", "server_ip": "10.20.0.10"}),
        encoding="utf-8",
    )
    fake = FakeCommandRunner()
    obs = StateObserver(cfg, NetlinkCli(fake), ProcessSupervisor(fake, state_dir=cfg.paths.state_dir))
    snap = obs.collect()
    assert snap["cwmp"]["active"] is True
    assert snap["cwmp"]["backend"] == "genieacs"
    assert snap["cwmp"]["server_ip"] == "10.20.0.10"
    assert "CWMP (genieacs): ACTIVE (server_ip=10.20.0.10)" in obs.format_text(snap)
