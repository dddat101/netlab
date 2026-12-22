"""Pytest plugin providing netlab CLI options, topology lifecycle guard, and scenario fixtures."""

from __future__ import annotations

import json
import os
import warnings
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

import pytest

from netlab.capture import CaptureManager
from netlab.config import LabConfig, load_lab_config
from netlab.config.models import preserve_sudo_owner
from netlab.cwmp import CwmpServiceManager, GenieAcsNbiClient
from netlab.dut import DutControl, create_dut
from netlab.eval import Scorecard, Verdict
from netlab.exceptions import NetlabError, PrivilegeError
from netlab.infra import (
    LanDhcpManager,
    NetlinkCli,
    TopologyManager,
    TopologyState,
    WanInternetManager,
    WanServiceManager,
    load_topology_state,
)
from netlab.logging_utils import TeeSession
from netlab.runner import CommandRunner, DryRunRunner, LocalRunner, ProcessSupervisor

_LOG_SESSION_KEY: pytest.StashKey[tuple[TeeSession, Any, Any]] = pytest.StashKey()


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("netlab", "Network verification lab options")
    group.addoption("--profile", action="store", default="virtual", help="Lab config profile (virtual|physical|coex)")
    group.addoption(
        "--auto-setup",
        action="store_true",
        default=False,
        help="Automatically run netlab setup before session and cleanup afterward",
    )
    group.addoption("--work-dir", action="store", default=None, help="Override runtime state/logs/artifacts directory")
    group.addoption(
        "--artifact-dir",
        action="store",
        default=None,
        metavar="PATH",
        help="Write run Scorecards and captures directly into PATH without changing --work-dir",
    )
    group.addoption("--bitrate", action="store", default=None, help="Override Wire-Rate target UDP bitrate (e.g. 950M)")
    group.addoption("--duration", action="store", type=int, default=None, help="Override Wire-Rate duration in seconds")
    group.addoption("--omit", action="store", type=int, default=None, help="Override iperf3 omit warmup seconds")
    group.addoption(
        "--unicast-mode",
        action="store",
        choices=("sequential", "concurrent"),
        default=None,
        help="Unicast test direction scheduling mode",
    )
    group.addoption(
        "--engine",
        action="store",
        choices=("auto", "iperf3", "python"),
        default=None,
        help="Unicast traffic engine selection",
    )
    group.addoption("--remote", action="store_true", default=False, help="Run LAN iperf3 client on remote host via SSH")
    group.addoption("--remote-dev", action="store", default=None, help="Remote host interface for iperf3 --bind-dev")
    group.addoption("--snaplen", action="store", type=int, default=None, help="Packet capture snaplen in bytes")
    group.addoption("--no-capture", action="store_true", default=False, help="Disable per-test tcpdump captures")
    group.addoption("--dry-run", action="store_true", default=False, help="Log OS commands without mutating network state")
    group.addoption(
        "--strict-warnings",
        action="store_true",
        default=False,
        help="Fail tests whose Scorecard verdict is WARN",
    )
    group.addoption(
        "--netlab-log",
        action="store",
        default=None,
        metavar="PATH",
        help="Tee full pytest session output (ANSI-stripped) to a log file",
    )
    group.addoption(
        "--cwmp-backend",
        action="store",
        choices=("mock", "genieacs"),
        default=None,
        help="Override CWMP backend (mock|genieacs)",
    )


@pytest.hookimpl(trylast=True)
def pytest_configure(config: pytest.Config) -> None:
    log_opt = config.getoption("--netlab-log", default=None)
    if not log_opt:
        return
    session = TeeSession(
        Path(str(log_opt)),
        header=f"=== netlab pytest log started at {datetime.now(timezone.utc).isoformat()} ===",
    )
    session.start()
    tr = config.pluginmanager.get_plugin("terminalreporter")
    orig_tw_file = None
    if tr is not None and hasattr(tr, "_tw") and hasattr(tr._tw, "_file"):
        orig_tw_file = tr._tw._file
        if orig_tw_file is not None:
            tr._tw._file = session.wrap_stream(orig_tw_file)
    config.stash[_LOG_SESSION_KEY] = (session, tr, orig_tw_file)


@pytest.hookimpl(trylast=True)
def pytest_unconfigure(config: pytest.Config) -> None:
    entry = config.stash.get(_LOG_SESSION_KEY, None)
    if entry is None:
        return
    session, tr, orig_tw_file = entry
    if tr is not None and hasattr(tr, "_tw") and orig_tw_file is not None:
        tr._tw._file = orig_tw_file
    session.stop()


def build_cli_overrides(config: Any) -> dict[str, Any]:
    """Extract dotted LabConfig overrides from parsed pytest options."""
    overrides: dict[str, Any] = {}
    mapping = (
        ("--bitrate", "wire_rate.bitrate"),
        ("--duration", "wire_rate.duration_s"),
        ("--omit", "wire_rate.omit_s"),
        ("--unicast-mode", "wire_rate.unicast_mode"),
        ("--engine", "wire_rate.engine"),
        ("--remote-dev", "remote.lan_dev"),
        ("--snaplen", "capture.snaplen"),
        ("--cwmp-backend", "cwmp.backend"),
    )
    for opt, key in mapping:
        val = config.getoption(opt, default=None)
        if val is not None:
            overrides[key] = val
    if config.getoption("--remote", default=False):
        overrides["remote.enabled"] = True
    if config.getoption("--no-capture", default=False):
        overrides["capture.enabled"] = False
    return overrides


def _list_existing_netns(runner: CommandRunner) -> set[str]:
    res = runner.run(["ip", "-j", "netns", "list"], check=False)
    if res.returncode != 0 or not res.stdout.strip():
        return set()
    try:
        entries = json.loads(res.stdout)
    except json.JSONDecodeError:
        return set()
    names: set[str] = set()
    if isinstance(entries, list):
        for item in entries:
            if isinstance(item, dict) and item.get("name"):
                names.add(str(item["name"]))
    return names


def validate_existing_topology(cfg: LabConfig, runner: CommandRunner) -> TopologyState:
    """Validate that an active, mode-matched topology is already deployed before running scenarios."""
    mode = cfg.topology.mode
    state_path = cfg.paths.topology_state_file
    state = load_topology_state(state_path)
    if state is None or not state.active:
        raise NetlabError(
            f"Active netlab topology state not found at {state_path}. "
            f"Run `sudo netlab setup --{mode}` first (or pass `--auto-setup`)."
        )
    if state.mode != mode:
        raise NetlabError(
            f"Topology mode mismatch: active state is '{state.mode}', "
            f"but profile '{cfg.profile}' requires '{mode}'. "
            f"Run `sudo netlab cleanup` and then `sudo netlab setup --{mode}`."
        )

    if isinstance(runner, DryRunRunner):
        return state

    present = _list_existing_netns(runner)
    if mode == "coex":
        required = [cfg.topology.pc_ns, cfg.topology.pc2_ns]
    elif mode == "virtual":
        required = [cfg.topology.wan_ns, cfg.topology.dut_ns, cfg.topology.pc_ns, cfg.topology.stb_ns]
    else:
        required = [cfg.topology.wan_ns, cfg.topology.pc_ns, cfg.topology.stb_ns]

    missing = [ns for ns in required if ns not in present]
    if missing:
        raise NetlabError(
            f"Topology state is active ({mode}) but required namespaces are missing: {', '.join(missing)}. "
            f"Run `sudo netlab setup --{mode}` to rebuild."
        )
    return state


def _default_topology_manager(
    cfg: LabConfig,
    runner: CommandRunner,
    supervisor: ProcessSupervisor,
) -> TopologyManager:
    netlink = NetlinkCli(runner)
    wan_mgr = WanServiceManager(cfg, runner, supervisor, netlink)
    wan_internet_mgr = WanInternetManager(cfg, runner, netlink)
    dhcp_mgr = LanDhcpManager(cfg, runner, supervisor, netlink)
    cwmp_mgr = CwmpServiceManager(cfg, runner, supervisor, netlink)
    return TopologyManager(
        cfg,
        runner,
        wan_manager=wan_mgr,
        dhcp_manager=dhcp_mgr,
        wan_internet_manager=wan_internet_mgr,
        cwmp_manager=cwmp_mgr,
    )


@contextmanager
def managed_topology_session(
    cfg: LabConfig,
    runner: CommandRunner,
    supervisor: ProcessSupervisor,
    *,
    auto_setup: bool,
    manager_factory: Callable[[LabConfig, CommandRunner, ProcessSupervisor], Any] | None = None,
) -> Iterator[TopologyState]:
    """Context manager implementing default guard vs opt-in --auto-setup lifecycle."""
    if not auto_setup:
        yield validate_existing_topology(cfg, runner)
        return

    factory = manager_factory or _default_topology_manager
    mgr = factory(cfg, runner, supervisor)
    state = mgr.setup(mode=cfg.topology.mode, dry_run=isinstance(runner, DryRunRunner))
    try:
        yield state
    finally:
        mgr.cleanup(restore_interfaces=cfg.topology.restore_interfaces_on_cleanup)


def assert_scorecard_verdict(scorecard: Scorecard, *, strict_warnings: bool = False) -> None:
    """Map a netlab Scorecard Verdict to pytest pass/warn/fail semantics."""
    if scorecard.verdict is Verdict.PASS:
        return
    if scorecard.verdict is Verdict.WARN:
        msg = f"{scorecard.test_id} [WARN]: {scorecard.summary}"
        if strict_warnings:
            pytest.fail(msg)
        warnings.warn(msg, UserWarning, stacklevel=2)
        return
    pytest.fail(f"{scorecard.test_id} [{scorecard.verdict.value}]: {scorecard.summary}")


@pytest.fixture(scope="session")
def lab_config(request: pytest.FixtureRequest) -> LabConfig:
    profile = str(request.config.getoption("--profile"))
    work_dir_opt = request.config.getoption("--work-dir")
    work_dir = Path(work_dir_opt) if work_dir_opt else None
    overrides = build_cli_overrides(request.config)
    return load_lab_config(profile=profile, work_dir=work_dir, cli_overrides=overrides)


@pytest.fixture(scope="session")
def strict_warnings(request: pytest.FixtureRequest) -> bool:
    return bool(request.config.getoption("--strict-warnings"))


@pytest.fixture(scope="session")
def dry_run(request: pytest.FixtureRequest) -> bool:
    return bool(request.config.getoption("--dry-run"))


@pytest.fixture(scope="session")
def command_runner(dry_run: bool) -> CommandRunner:
    return DryRunRunner() if dry_run else LocalRunner()


@pytest.fixture(scope="session")
def process_supervisor(
    lab_config: LabConfig,
    command_runner: CommandRunner,
) -> Iterator[ProcessSupervisor]:
    with ProcessSupervisor(command_runner, state_dir=lab_config.paths.state_dir) as sup:
        yield sup


@pytest.fixture(scope="session")
def lab_topology(
    request: pytest.FixtureRequest,
    lab_config: LabConfig,
    command_runner: CommandRunner,
    process_supervisor: ProcessSupervisor,
    dry_run: bool,
) -> Iterator[TopologyState]:
    auto_setup = bool(request.config.getoption("--auto-setup"))
    err_msg: str | None = None
    try:
        if not dry_run and os.geteuid() != 0:
            raise PrivilegeError(
                "Live netlab scenarios require root privileges (ip netns exec / tcpdump). "
                "Re-run with sudo or pass --dry-run."
            )
        with managed_topology_session(
            lab_config,
            command_runner,
            process_supervisor,
            auto_setup=auto_setup,
        ) as state:
            yield state
    except NetlabError as exc:
        err_msg = str(exc)
    if err_msg is not None:
        pytest.fail(err_msg, pytrace=False)


@pytest.fixture(scope="session")
def dut_control(
    lab_config: LabConfig,
    command_runner: CommandRunner,
    process_supervisor: ProcessSupervisor,
) -> DutControl:
    return create_dut(
        lab_config.dut,
        runner=command_runner,
        supervisor=process_supervisor,
    )


def resolve_run_artifact_dir(
    lab_config: LabConfig,
    *,
    artifact_dir_opt: str | None,
    dry_run: bool,
) -> Path:
    """Resolve (and create unless dry-run) the session artifact output directory."""
    if artifact_dir_opt:
        out = Path(artifact_dir_opt)
    else:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        out = lab_config.paths.artifact_dir / f"run_{stamp}"
        if not dry_run:
            lab_config.paths.ensure_dirs()
    if not dry_run:
        out.mkdir(parents=True, exist_ok=True)
        preserve_sudo_owner(out)
    return out


@pytest.fixture(scope="session")
def run_artifact_dir(
    request: pytest.FixtureRequest,
    lab_config: LabConfig,
    dry_run: bool,
) -> Path:
    opt = request.config.getoption("--artifact-dir", default=None)
    artifact_dir_opt = str(opt) if opt else None
    return resolve_run_artifact_dir(lab_config, artifact_dir_opt=artifact_dir_opt, dry_run=dry_run)


@pytest.fixture(scope="session")
def capture_manager(
    lab_config: LabConfig,
    process_supervisor: ProcessSupervisor,
    run_artifact_dir: Path,
    dry_run: bool,
) -> Iterator[CaptureManager]:
    mgr = CaptureManager(
        process_supervisor,
        output_dir=run_artifact_dir / "captures",
        immediate_mode=lab_config.capture.immediate_mode,
    )
    try:
        yield mgr
    finally:
        if lab_config.capture.enabled and not dry_run:
            mgr.write_manifest()


@pytest.fixture(scope="session")
def cwmp_manager(
    lab_config: LabConfig,
    command_runner: CommandRunner,
    process_supervisor: ProcessSupervisor,
) -> CwmpServiceManager:
    return CwmpServiceManager(lab_config, command_runner, process_supervisor, NetlinkCli(command_runner))


@pytest.fixture(scope="session")
def cwmp_nbi(lab_config: LabConfig) -> GenieAcsNbiClient:
    return GenieAcsNbiClient(f"http://127.0.0.1:{lab_config.cwmp.genieacs_nbi_port}")
