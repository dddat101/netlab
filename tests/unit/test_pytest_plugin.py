"""Offline unit tests for netlab.pytest_plugin lifecycle guard, --auto-setup, and Verdict assertions."""

from __future__ import annotations

import json
import warnings
from pathlib import Path
from types import SimpleNamespace

import pytest

from netlab.config import load_lab_config
from netlab.eval import Scorecard, Verdict
from netlab.exceptions import NetlabError
from netlab.infra import TopologyState, save_topology_state
from netlab.pytest_plugin import (
    assert_scorecard_verdict,
    build_cli_overrides,
    managed_topology_session,
    pytest_addoption,
    resolve_run_artifact_dir,
    validate_existing_topology,
)
from netlab.runner import CommandResult, DryRunRunner, FakeCommandRunner, ProcessSupervisor


pytestmark = pytest.mark.unit


def _make_netns_runner(present_namespaces: list[str]) -> FakeCommandRunner:
    payload = json.dumps([{"name": n} for n in present_namespaces])

    def _handler(argv: tuple[str, ...]) -> CommandResult:
        if argv == ("ip", "-j", "netns", "list"):
            return CommandResult(argv=argv, returncode=0, stdout=payload, stderr="", duration_s=0.0)
        return CommandResult(argv=argv, returncode=0, stdout="", stderr="", duration_s=0.0)

    return FakeCommandRunner(handler=_handler)


def test_topology_guard_fails_fast_when_state_missing_or_mismatched_without_auto_setup(tmp_path: Path) -> None:
    cfg = load_lab_config(profile="virtual", work_dir=tmp_path)
    runner = _make_netns_runner(["ns-wan", "ns-dut", "ns-pc", "ns-stb"])

    # 1. Missing topology.json -> fails fast with actionable CLI command
    with pytest.raises(NetlabError, match=r"sudo netlab setup --virtual"):
        validate_existing_topology(cfg, runner)

    # 2. Corrupted JSON -> fails fast
    cfg.paths.state_dir.mkdir(parents=True, exist_ok=True)
    cfg.paths.topology_state_file.write_text("{broken json", encoding="utf-8")
    with pytest.raises(NetlabError, match=r"sudo netlab setup --virtual"):
        validate_existing_topology(cfg, runner)

    # 3. Mismatched mode ("physical" in state vs profile "virtual") -> fails fast without mutating
    save_topology_state(
        cfg.paths.topology_state_file,
        TopologyState(
            schema_version=1,
            active=True,
            mode="physical",
            namespaces=("ns-wan", "ns-pc", "ns-stb"),
            bridges=("br-test-wan", "br-test-lan"),
            physical_ifaces=(),
            created_at="2026-12-02T00:00:00Z",
        ),
    )
    with pytest.raises(NetlabError, match=r"physical.*virtual|mismatch"):
        validate_existing_topology(cfg, runner)
    # Ensure no destructive ip/cleanup command was ever executed
    assert all("del" not in cmd for cmd in runner.history)

    # 4. Matching state but missing required namespace -> fails fast
    save_topology_state(
        cfg.paths.topology_state_file,
        TopologyState(
            schema_version=1,
            active=True,
            mode="virtual",
            namespaces=("ns-wan", "ns-dut", "ns-pc", "ns-stb"),
            bridges=(),
            physical_ifaces=(),
            created_at="2026-12-02T00:00:00Z",
        ),
    )
    missing_ns_runner = _make_netns_runner(["ns-wan"])
    with pytest.raises(NetlabError, match=r"ns-pc"):
        validate_existing_topology(cfg, missing_ns_runner)

    # 5. Matching state and all required namespaces present -> succeeds
    state = validate_existing_topology(cfg, runner)
    assert state.active is True
    assert state.mode == "virtual"


def test_auto_setup_runs_setup_and_tears_down_even_on_test_failure(tmp_path: Path) -> None:
    cfg = load_lab_config(profile="virtual", work_dir=tmp_path)
    runner = _make_netns_runner(["ns-wan", "ns-dut", "ns-pc", "ns-stb"])
    sup = ProcessSupervisor(runner, state_dir=cfg.paths.state_dir)
    events: list[str] = []

    class _StubTopoManager:
        def setup(self, mode: str | None = None, **kwargs: object) -> TopologyState:
            events.append(f"setup:{mode}")
            return TopologyState(
                schema_version=1,
                active=True,
                mode=mode or "virtual",
                namespaces=("ns-wan", "ns-dut", "ns-pc", "ns-stb"),
                bridges=(),
                physical_ifaces=(),
                created_at="2026-12-02T00:00:00Z",
            )

        def cleanup(self, **kwargs: object) -> None:
            events.append("cleanup")

    with pytest.raises(RuntimeError, match="scenario boom"):
        with managed_topology_session(
            cfg,
            runner,
            sup,
            auto_setup=True,
            manager_factory=lambda _c, _r, _s: _StubTopoManager(),
        ) as state:
            assert state.mode == "virtual"
            raise RuntimeError("scenario boom")

    assert events == ["setup:virtual", "cleanup"]

    # Also verify real default TopologyManager wiring works cleanly under DryRunRunner
    dry_runner = DryRunRunner(logger=lambda _m: None)
    dry_sup = ProcessSupervisor(dry_runner, state_dir=cfg.paths.state_dir)
    with managed_topology_session(cfg, dry_runner, dry_sup, auto_setup=True) as dry_state:
        assert dry_state.mode == "virtual"
    assert any("netns" in cmd for cmd in dry_runner.history)


def test_verdict_assertion_helper_respects_strict_warnings() -> None:
    sc_pass = Scorecard(test_id="T1", title="Pass", verdict=Verdict.PASS, summary="ok")
    assert_scorecard_verdict(sc_pass, strict_warnings=False)
    assert_scorecard_verdict(sc_pass, strict_warnings=True)

    for bad in (Verdict.FAIL, Verdict.INVALID, Verdict.INCONCLUSIVE):
        sc_bad = Scorecard(test_id="T2", title="Bad", verdict=bad, summary="bad")
        with pytest.raises(pytest.fail.Exception):
            assert_scorecard_verdict(sc_bad, strict_warnings=False)

    sc_warn = Scorecard(test_id="T3", title="Warn", verdict=Verdict.WARN, summary="minor issue")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert_scorecard_verdict(sc_warn, strict_warnings=False)
    assert len(caught) == 1

    with pytest.raises(pytest.fail.Exception):
        assert_scorecard_verdict(sc_warn, strict_warnings=True)


def test_build_cli_overrides_maps_pytest_options() -> None:
    opts = {
        "--bitrate": "500M",
        "--duration": 5,
        "--omit": 1,
        "--unicast-mode": "concurrent",
        "--engine": "iperf3",
        "--remote": True,
        "--remote-dev": "eth9",
        "--snaplen": 128,
        "--no-capture": True,
    }
    fake_cfg = SimpleNamespace(getoption=lambda key, default=None: opts.get(key, default))
    overrides = build_cli_overrides(fake_cfg)
    assert overrides["wire_rate.bitrate"] == "500M"
    assert overrides["wire_rate.duration_s"] == 5
    assert overrides["wire_rate.omit_s"] == 1
    assert overrides["wire_rate.unicast_mode"] == "concurrent"
    assert overrides["wire_rate.engine"] == "iperf3"
    assert overrides["remote.enabled"] is True
    assert overrides["remote.lan_dev"] == "eth9"
    assert overrides["capture.snaplen"] == 128
    assert overrides["capture.enabled"] is False


def test_validate_existing_topology_coex_only_requires_pc_and_pc2(tmp_path: Path) -> None:
    cfg = load_lab_config("coex", work_dir=tmp_path)
    save_topology_state(
        cfg.paths.topology_state_file,
        TopologyState(
            schema_version=1,
            active=True,
            mode="coex",
            namespaces=("ns-pc", "ns-pc2"),
            bridges=("br-test-lan", "br-test-lan2"),
            physical_ifaces=(),
            created_at="2026-12-02T00:00:00Z",
        ),
    )
    runner = _make_netns_runner(["ns-pc", "ns-pc2"])
    state = validate_existing_topology(cfg, runner)
    assert state.mode == "coex"
    assert state.namespaces == ("ns-pc", "ns-pc2")


def test_tee_output_strips_ansi_and_pytest_netlab_log_captures_full_session(tmp_path: Path) -> None:
    import subprocess
    import sys

    from netlab.logging_utils import strip_ansi, tee_output_to_file

    assert strip_ansi("\x1b[1;32m[PASS]\x1b[0m ok") == "[PASS] ok"

    unit_log = tmp_path / "unit_tee.log"
    with tee_output_to_file(unit_log):
        print("\x1b[32mcolored stdout line\x1b[0m")
        print("\x1b[31mcolored stderr line\x1b[0m", file=sys.stderr)
    written = unit_log.read_text(encoding="utf-8")
    assert "colored stdout line" in written
    assert "colored stderr line" in written
    assert "\x1b[" not in written

    # Run a real pytest subprocess with --netlab-log and verify session output is teed without ANSI
    session_log = tmp_path / "pytest_session.log"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "tests/unit/test_config.py",
            "-k",
            "test_parse_rate_to_bps_handles_units_and_decimals",
            "--netlab-log",
            str(session_log),
            "-v",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "1 passed" in proc.stdout
    assert session_log.is_file()
    log_text = session_log.read_text(encoding="utf-8")
    assert "test_parse_rate_to_bps_handles_units_and_decimals" in log_text
    assert "1 passed" in log_text
    assert "\x1b[" not in log_text


def test_pytest_addoption_registers_artifact_dir() -> None:
    class _FakeGroup:
        def __init__(self) -> None:
            self.options: dict[str, dict[str, object]] = {}

        def addoption(self, *names: str, **kwargs: object) -> None:
            for name in names:
                self.options[name] = kwargs

    class _FakeParser:
        def __init__(self) -> None:
            self.groups: dict[str, _FakeGroup] = {}

        def getgroup(self, name: str, description: str = "") -> _FakeGroup:
            return self.groups.setdefault(name, _FakeGroup())

    parser = _FakeParser()
    pytest_addoption(parser)  # type: ignore[arg-type]
    netlab_opts = parser.groups["netlab"].options
    assert "--artifact-dir" in netlab_opts
    assert netlab_opts["--artifact-dir"]["action"] == "store"
    assert netlab_opts["--artifact-dir"]["default"] is None
    assert netlab_opts["--artifact-dir"]["metavar"] == "PATH"


def test_resolve_artifact_dir_uses_explicit_option_without_changing_work_dir(tmp_path: Path) -> None:
    work_dir = tmp_path / "work"
    custom_dir = tmp_path / "custom-artifacts"
    cfg = load_lab_config(profile="virtual", work_dir=work_dir)

    dry_resolved = resolve_run_artifact_dir(cfg, artifact_dir_opt=str(custom_dir), dry_run=True)
    assert dry_resolved == custom_dir
    assert not custom_dir.exists()
    assert not work_dir.exists()

    resolved = resolve_run_artifact_dir(cfg, artifact_dir_opt=str(custom_dir), dry_run=False)
    assert resolved == custom_dir
    assert custom_dir.is_dir()
    assert cfg.paths.topology_state_file == work_dir / "state" / "topology.json"
    assert cfg.paths.topology_state_file.parent.parent == work_dir
    assert not (work_dir / "artifacts").exists()


def test_resolve_artifact_dir_falls_back_to_timestamped_work_dir_subdir(tmp_path: Path) -> None:
    import re

    work_dir = tmp_path / "work"
    cfg = load_lab_config(profile="virtual", work_dir=work_dir)

    dry_out = resolve_run_artifact_dir(cfg, artifact_dir_opt=None, dry_run=True)
    assert dry_out.parent == work_dir / "artifacts"
    assert re.fullmatch(r"run_\d{8}T\d{6}Z", dry_out.name)
    assert not dry_out.exists()
    assert not (work_dir / "artifacts").exists()

    live_out = resolve_run_artifact_dir(cfg, artifact_dir_opt=None, dry_run=False)
    assert live_out.parent == work_dir / "artifacts"
    assert re.fullmatch(r"run_\d{8}T\d{6}Z", live_out.name)
    assert live_out.is_dir()


def test_pytest_artifact_dir_fixture_writes_to_custom_dir_while_reading_work_dir_state(
    tmp_path: Path,
) -> None:
    import subprocess
    import sys

    work_dir = tmp_path / "work"
    custom_dir = tmp_path / "custom_out"
    cfg = load_lab_config(profile="virtual", work_dir=work_dir)
    save_topology_state(
        cfg.paths.topology_state_file,
        TopologyState(
            schema_version=1,
            active=True,
            mode="virtual",
            namespaces=("ns-wan", "ns-dut", "ns-pc", "ns-stb"),
            bridges=(),
            physical_ifaces=(),
            created_at="2026-12-04T00:00:00Z",
        ),
    )

    dummy_test = tmp_path / "test_artifact_wiring.py"
    dummy_test.write_text(
        "\n".join(
            [
                "from pathlib import Path",
                "from netlab.pytest_plugin import validate_existing_topology",
                "from netlab.runner import DryRunRunner",
                "",
                "def test_wiring(lab_config, run_artifact_dir: Path, capture_manager) -> None:",
                "    state = validate_existing_topology(lab_config, DryRunRunner(logger=lambda _m: None))",
                "    assert state.active is True",
                "    (run_artifact_dir / 'scorecard.json').write_text('{\"verdict\": \"PASS\"}', encoding='utf-8')",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            str(dummy_test),
            "-c",
            str(Path(__file__).resolve().parents[2] / "pyproject.toml"),
            "-p",
            "netlab.pytest_plugin",
            "--profile",
            "virtual",
            "--work-dir",
            str(work_dir),
            "--artifact-dir",
            str(custom_dir),
            "-q",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (custom_dir / "scorecard.json").is_file()
    assert (custom_dir / "captures" / "manifest.json").is_file()
    assert not (work_dir / "artifacts").exists()


def test_pytest_dut_control_receives_dry_run_runner_and_supervisor_without_subprocesses(
    tmp_path: Path,
) -> None:
    import os
    import subprocess
    import sys

    work_dir = tmp_path / "work"
    dummy_test = tmp_path / "test_dut_control_dry_run.py"
    dummy_test.write_text(
        "\n".join(
            [
                "import subprocess",
                "from netlab.dut import SshGenericDutAdapter",
                "from netlab.runner import DryRunRunner",
                "",
                "def test_dut_control_wiring(dut_control, command_runner, process_supervisor, monkeypatch) -> None:",
                "    monkeypatch.setattr(",
                "        subprocess,",
                "        'run',",
                "        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError('subprocess.run called under --dry-run')),",
                "    )",
                "    monkeypatch.setattr(",
                "        subprocess,",
                "        'Popen',",
                "        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError('subprocess.Popen called under --dry-run')),",
                "    )",
                "    assert isinstance(command_runner, DryRunRunner)",
                "    assert isinstance(dut_control, SshGenericDutAdapter)",
                "    assert dut_control._runner is command_runner",
                "    assert dut_control._supervisor is process_supervisor",
                "    probe = dut_control.system.probe()",
                "    assert probe.reachable is True",
                "    assert probe.os_name == 'dry-run'",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    env = dict(os.environ)
    env["NETLAB_DUT__PLATFORM"] = "ssh-generic"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            str(dummy_test),
            "-c",
            str(Path(__file__).resolve().parents[2] / "pyproject.toml"),
            "-p",
            "netlab.pytest_plugin",
            "--profile",
            "virtual",
            "--work-dir",
            str(work_dir),
            "--dry-run",
            "-q",
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "1 passed" in proc.stdout


def test_default_topology_manager_wires_wan_internet_manager(tmp_path: Path) -> None:
    from netlab.pytest_plugin import _default_topology_manager

    logs: list[str] = []
    dry = DryRunRunner(logger=logs.append)
    cfg = load_lab_config(
        "virtual",
        cli_overrides={"wan.internet_enable": True, "wan.internet_uplink_if": "eth-ext"},
        work_dir=tmp_path,
    )
    sup = ProcessSupervisor(dry, state_dir=cfg.paths.state_dir)
    mgr = _default_topology_manager(cfg, dry, sup)
    assert mgr._wan_internet_manager is not None

    with managed_topology_session(cfg, dry, sup, auto_setup=True):
        assert any("NETLAB_WAN_FWD" in line for line in logs)
    assert any("-X NETLAB_WAN_FWD" in line for line in logs)
