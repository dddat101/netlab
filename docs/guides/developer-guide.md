# Developer & Troubleshooting Guide

This guide explains how to extend `netlab` with new DUT platform adapters and test scenarios, how to write fast offline unit tests, and how to diagnose common operational issues.

---

## 1. Adding a Custom Multi-Platform DUT Adapter

Scenarios depend strictly on the vendor-neutral `DutControl` protocol (`src/netlab/dut/interface.py`) and query capabilities via `dut.supports(Capability.X)` or `dut.require(Capability.X)` rather than hardcoding device commands.

### Built-In Adapters

- `noop` (`NoopDutAdapter`): Empty capability set; default for black-box forwarding tests (`01_wire_rate`, `virtual` mode).
- `manual` (`ManualDutAdapter`): Advertises all capabilities and prompts the operator interactively when `sys.stdin.isatty()` is `True`. In non-interactive / CI runs (`pytest` with captured stdin), immediately raises `ManualActionRequiredError` instead of hanging on `input()`.

### Implementing & Registering a New Adapter

1. Subclass `BaseDutAdapter` and declare its `platform` name and `capabilities` (`frozenset[Capability]`):

```python
from typing import Any

from netlab.config import DutConfig
from netlab.dut import (
    BaseDutAdapter,
    Capability,
    RadioConfig,
    SshTransport,
    SsidConfig,
    StationInfo,
    register_dut_adapter,
)
from netlab.runner import LocalRunner


class GenericSshWifiFacade:
    def __init__(self, transport: SshTransport) -> None:
        self._transport = transport

    def configure_radio(self, config: RadioConfig) -> None:
        # Translate normalized RadioConfig into platform-specific commands
        ...

    def configure_ssid(self, config: SsidConfig) -> None:
        ...

    def list_stations(self) -> list[StationInfo]:
        return []


class GenericSshDutAdapter(BaseDutAdapter):
    platform = "generic_ssh"
    capabilities = frozenset({Capability.WIFI_CONFIG, Capability.REBOOT})

    def __init__(self, config: DutConfig) -> None:
        self._transport = SshTransport(config, LocalRunner())
        self.wifi = GenericSshWifiFacade(self._transport)
        self.system = ...
        self.diagnostics = ...


register_dut_adapter("generic_ssh", GenericSshDutAdapter)
```

2. Add the platform identifier to `_VALID_DUT_PLATFORMS` in `src/netlab/config/loader.py` if it should be selectable directly via YAML `dut.platform`.

---

## 2. Adding a New `pytest` Scenario

Place new scenario suites under `tests/scenarios/test_<name>.py`, mark them with `pytest.mark.scenario`, and consume the standard session fixtures injected by `netlab.pytest_plugin`:

```python
from pathlib import Path
import pytest

from netlab.capture import CaptureManager, CapturePoint
from netlab.config import LabConfig
from netlab.dut import Capability, DutControl
from netlab.eval import CheckItem, Scorecard, Verdict, render_terminal_card
from netlab.infra import TopologyState
from netlab.pytest_plugin import assert_scorecard_verdict
from netlab.runner import CommandRunner, ProcessSupervisor

pytestmark = [pytest.mark.scenario]


def test_example_forwarding_check(
    lab_config: LabConfig,
    lab_topology: TopologyState,
    command_runner: CommandRunner,
    process_supervisor: ProcessSupervisor,
    dut_control: DutControl,
    capture_manager: CaptureManager,
    run_artifact_dir: Path,
    dry_run: bool,
    strict_warnings: bool,
) -> None:
    if not dut_control.supports(Capability.WIFI_CONFIG):
        pytest.skip("Scenario requires WIFI_CONFIG capability")

    tc_dir = run_artifact_dir / "tc_example"
    active = None
    if lab_config.capture.enabled and not dry_run:
        active = capture_manager.start_capture(
            "tc_example",
            [CapturePoint(name="wan", netns=lab_config.topology.wan_ns, interface="eth0")],
        )
    outcome = "failed"
    try:
        if dry_run:
            outcome = "dry-run"
            return
        # Run test steps, evaluate results, persist atomic Scorecard
        sc = Scorecard(
            test_id="TC-EX-01",
            title="Example Verification",
            verdict=Verdict.PASS,
            summary="All checks passed",
            checks=(CheckItem("example", True, "expected", "actual"),),
        )
        sc.write_json_atomic(tc_dir / "scorecard.json")
        print("\n" + render_terminal_card(sc))
        assert_scorecard_verdict(sc, strict_warnings=strict_warnings)
        outcome = "passed"
    finally:
        if active is not None:
            capture_manager.stop_capture(active, outcome=outcome)
```

---

## 3. Offline Unit Testing Patterns

All tests under `tests/unit/` must run **without root privileges** and **without mutating host network state**:

- Use `FakeCommandRunner(handler=...)` to simulate `ip -j`, `ss`, `ssh`, and `nmcli` responses and assert exact command histories via `fake.history`.
- Use `DryRunRunner(logger=lambda _m: None)` to verify dry-run paths perform zero OS/filesystem side effects.
- Pass `work_dir=tmp_path` into `load_lab_config(...)` so state, logs, captures, and artifacts stay isolated inside pytest's temporary directory.
- Never write `os.getpid()` into synthetic PID files when testing `stop_pidfile`; use a non-existent synthetic PID and stub `is_pidfile_running` / `stop_pidfile`.

Run the offline suite:

```bash
pytest tests/unit -v
```

---

## 4. Troubleshooting

### `Active netlab topology state not found at .../state/topology.json`
- **Cause:** You ran `pytest tests/scenarios/...` without first running `netlab setup`, or `state/topology.json` is inactive/corrupted.
- **Fix:** Run `sudo netlab --profile <mode> setup` first, or pass `--auto-setup` to `pytest` for an ephemeral run.

### `Topology mode mismatch: active state is 'physical', but profile 'virtual' requires 'virtual'`
- **Cause:** A lab of another mode is already running on the host. `pytest` refuses to tear it down automatically to protect active sessions.
- **Fix:** Match `--profile` to the running topology, or explicitly tear down first with `sudo netlab cleanup` before running `sudo netlab setup --<new-mode>`.

### `SafetyError: Refusing to attach host default-route interface '<iface>'`
- **Cause:** `topology.wan_if`, `lan_if`, `lan2_if`, or `stb_if` matches the host's IPv4, IPv6, or ECMP default-route NIC.
- **Fix:** Check `netlab diagnose` to identify the host default-route interface, and configure dedicated USB/PCIe test NICs in `configs/profiles/<profile>.local.yaml`. Only use `--allow-default-route` on a console-attached test bench where losing host connectivity is acceptable.

### `[WARN] Degraded mode: falling back to dnsmasq for IPv6 (...); DHCPv6 Prefix Delegation (IA_PD) is unavailable`
- **Cause:** Under `wan.dhcp_backend: auto`, `kea-dhcp4` or `kea-dhcp6` was missing from `PATH` or exited immediately on startup. `WanServiceManager` stopped `radvd` and fell back to `dnsmasq-wan`.
- **Fix:** Inspect `logs/kea-dhcp4.log` and `logs/kea-dhcp6.log`. Confirm `kea-dhcp4` and `kea-dhcp6` are installed (`netlab diagnose`) and that AppArmor profiles are unloaded (`apparmor_parser -R`). Pass `--backend kea` if you want startup to fail hard instead of falling back.

### `ManualActionRequiredError: Manual DUT action required in non-TTY session`
- **Cause:** `dut.platform: manual` was invoked while `pytest` captured stdin (default pytest behavior) or inside a non-interactive CI job.
- **Fix:** Re-run interactively with `pytest -s`, or switch to `dut.platform: noop` / an automated adapter.

### `PrivilegeError: Permission denied purging ...` during non-root `netlab cleanup artifacts`
- **Cause:** Runtime directories were created manually as `root` outside `sudo` (without `SUDO_UID`/`SUDO_GID`).
- **Fix:** Run `sudo netlab cleanup --all` once; subsequent runs invoked via `sudo` automatically preserve `SUDO_UID`/`SUDO_GID` ownership on `state/`, `logs/`, `captures/`, and `artifacts/`.

### `TC-WR-01` fails with `0.0000%` loss but `Verdict.FAIL`
- **Cause:** Achieved throughput was below `min_throughput_ratio * target_mbps` (CPU-starved sender or link bottleneck).
- **Fix:** Check `artifacts/run_*/tc_wr_01/scorecard.json` to compare `actual` vs `expected` Mbps. On virtual hosts or slower CPUs, lower `--bitrate` (e.g., `--bitrate 200M`) or tune `wire_rate.min_throughput_ratio` in your profile YAML.

### `ConfigError: Configured WAN internet uplink interface '<iface>' has no host IPv4 default route`
- **Cause:** `wan.internet_uplink_if` or `--uplink` points to an interface without a host IPv4 default route (secondary non-default uplinks are rejected rather than silently dropping forwarded packets).
- **Fix:** Omit `--uplink` / leave `wan.internet_uplink_if: ""` to auto-detect the host IPv4 default-route NIC, or point it to an interface shown by `ip -4 route show default`.

### `NetlabError: Cannot enable WAN internet: no host IPv4 default-route interface detected`
- **Cause:** The host currently has no IPv4 default route (for example, offline or IPv6-only host connectivity).
- **Fix:** Verify host IPv4 connectivity (`ip -4 route show default`) before enabling WAN Internet.

### Public Internet works, but lab endpoints cannot reach internal corporate LAN servers or DNS
- **Cause:** `wan.internet_block_private: true` intentionally blocks lab egress to RFC 1918, RFC 6598 CGNAT, and link-local ranges on the host uplink to protect external internal networks.
- **Fix:** If your upstream DNS server lives on a private corporate IP, list it in `wan.internet_upstream_dns` in `configs/profiles/<profile>.local.yaml` (`NETLAB_WAN_FWD` explicitly permits TCP/UDP 53 to configured upstream DNS IPs before blocking private ranges). Only set `wan.internet_block_private: false` if lab access to external private subnets is intentionally required.
