# `netlab` Phase 1 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build `<netlab-root>` as a standalone Python + `pytest` network verification lab with full Linux infrastructure parity (`setup`, `cleanup`, `wan`, `dhcp`, `status`, `diagnose`), a multi-platform DUT abstraction foundation, and `pytest`-driven Wire-Rate Forwarding (`TC-WR-01` Unicast & `TC-WR-02` Multicast) verified offline and end-to-end in `virtual` mode.

**Architecture:** All infrastructure, traffic orchestration, multi-point PCAP capture, DUT adapters, and benchmark evaluation live in a single typed Python package (`src/netlab/`) backed by a mockable `CommandRunner` (`LocalRunner`, `NetnsRunner`, `SshRunner`, `DryRunRunner`, `FakeCommandRunner`) and `ip -j`. A thin `netlab` CLI manages persistent lab infrastructure while `pytest` executes scenarios over the same core library.

**Tech Stack:** Python 3.10+ (tested on 3.14), `setuptools`, `pyyaml`, `pytest`, Linux `iproute2` (`ip -j`, `tc`, `ss`), `iptables`, `nmcli`, `iperf3`, `tcpdump`, `kea-dhcp4`, `kea-dhcp6`, `radvd`, `dnsmasq`, `udhcpc`, `dhclient`.

**Spec:** `<artifact-dir>/2026-12-02-netlab-phase1-design.md` (copied into `docs/superpowers/specs/2026-12-02-netlab-phase1-design.md` in Task 1).

## Global Constraints

- Standalone repo at `<netlab-root>`; zero imports, sourcing, or edits in `<gwlab-root>` or `<gwapi-root>`.
- Runtime dependencies limited strictly to Python stdlib, `pyyaml`, `pytest`, and standard Linux networking binaries (`ip`, `tc`, `ss`, `iptables`, `nmcli`, `iperf3`, `tcpdump`, `kea-dhcp4`, `kea-dhcp6`, `radvd`, `dnsmasq`, `udhcpc`, `dhclient`).
- 100% English and strictly vendor-neutral across all source code, configs, docs, and commits.
- Privilege split: `status`, `diagnose`, `cleanup logs|captures|artifacts|data`, `--dry-run`, and `tests/unit/` must run without root; mutating infra commands and live scenario runs fail fast with `PrivilegeError` when `os.geteuid() != 0`.
- All JSON schemas (`state/topology.json`, `manifest.json`, `Scorecard`) include `"schema_version": 1` and are written atomically (`tempfile` + `os.replace`).
- Default `pytest` runs NEVER create or tear down topology; only `--auto-setup` runs setup/cleanup.

## Review Focus

1. **Host default-route NIC configured as `wan_if`, `lan_if`, `lan2_if`, or `stb_if`:** `assert_safe_test_interface()` must raise `SafetyError` before any network mutation (pinned in Task 3).
2. **Mid-setup failure or `KeyboardInterrupt` during background job supervision:** `TopologyManager` must run its LIFO rollback stack and re-raise the original error; `ProcessSupervisor` must escalate `SIGTERM` -> `SIGKILL` for all tracked jobs (pinned in Tasks 2 & 3).
3. **Kea missing/failing under `backend=auto` with `dual-stack`, or `ManualDutAdapter` called under captured `pytest` stdin:** `WanServiceManager` must fall back to `dnsmasq` with an explicit `IA_PD` warning; `ManualDutAdapter` must raise `ManualActionRequiredError` without hanging on `input()` (pinned in Tasks 4 & 6).
4. **CPU-starved `iperf3` sender reporting 0% loss at low rate, or empty `end.sum` with valid `intervals`:** `WireRateEvaluator` must return `Verdict.FAIL` when `achieved_mbps < min_throughput_ratio * target_mbps`, and aggregate `intervals` cleanly when `end.sum` is empty (pinned in Task 7).
5. **Missing, corrupted, or profile-mismatched `state/topology.json` when running `pytest` without `--auto-setup`:** Session fixture must fail fast with an actionable `sudo netlab setup --<mode>` message without touching any running namespaces (pinned in Task 8).

---

### Task 1: Repository Bootstrap, Exceptions, Config Models & Layered Loader

**Files:**
- Create: `<netlab-root>/.gitignore`, `pyproject.toml`, `README.md`
- Create: `docs/superpowers/specs/2026-12-02-netlab-phase1-design.md`, `docs/superpowers/plans/2026-12-02-netlab-phase1-plan.md`
- Create: `configs/profiles/{base,virtual,physical,coex}.yaml`
- Create: `configs/templates/{kea-dhcp4,kea-dhcp6,radvd}.conf.in`
- Create: `src/netlab/__init__.py`, `src/netlab/exceptions.py`
- Create: `src/netlab/config/__init__.py`, `src/netlab/config/models.py`, `src/netlab/config/loader.py`
- Test: `tests/unit/test_config.py`

**Interfaces:**
- Consumes: None (root package).
- Produces:
  - Exceptions in `netlab.exceptions`: `NetlabError`, `ConfigError`, `PrivilegeError`, `SafetyError`, `CommandError`, `CaptureError`, `ManualActionRequiredError`.
  - Frozen dataclasses in `netlab.config.models`: `LabConfig`, `TopologyConfig`, `WanConfig`, `LanConfig`, `CoexConfig`, `RemoteConfig`, `DutConfig`, `WireRateConfig`, `CaptureConfig`, `RuntimePaths`.
  - Functions in `netlab.config.loader`: `load_lab_config(profile: str | Path = "virtual", *, cli_overrides: Mapping[str, Any] | None = None, env: Mapping[str, str] | None = None, repo_root: Path | None = None) -> LabConfig`, `parse_rate_to_bps(rate: str) -> int`.

- [ ] **Step 1: Initialize repo, package metadata, profiles, templates, and spec/plan copies**

Run `git init` in `<netlab-root>` (branch `main`), create `.gitignore` (ignoring `*.local.yaml`, `state/`, `logs/`, `captures/`, `artifacts/`, `__pycache__/`, `.pytest_cache/`, `*.egg-info/`), `pyproject.toml` (`setuptools.build_meta`, Python `>=3.10`, deps `["pyyaml>=6.0", "pytest>=8.0"]`, console script `netlab = "netlab.cli.main:main"`, `pytest` `testpaths = ["tests"]`, `pythonpath = ["src"]`), copy the approved design doc and this plan into `docs/superpowers/`, add `configs/templates/{kea-dhcp4,kea-dhcp6,radvd}.conf.in`, and create `configs/profiles/{base,virtual,physical,coex}.yaml` with all canonical defaults from Spec Section 6.1 (`10.10.0.1/24`, `2001:db8:10::1/64`, `netlab.test`, `192.168.1.1/24`, `192.168.1.250`, `ns-pc` `.10`, `ns-stb` `.20`, `ns-wlan*` `.31-.33`, `ns-phone*` `.41-.42`, Cell 2 `192.168.2.0/24`).

- [ ] **Step 2: Write failing config tests in `tests/unit/test_config.py`**

```python
def test_layered_precedence_cli_over_env_over_local_over_profile_over_base(tmp_path: Path) -> None:
    # Verify base.yaml -> profile.yaml -> profile.local.yaml -> NETLAB_* env -> cli_overrides
    cfg = load_lab_config("virtual", env={"NETLAB_WIRE_RATE__BITRATE": "500M"}, cli_overrides={"wire_rate.bitrate": "475M"})
    assert cfg.topology.mode == "virtual"
    assert cfg.wire_rate.bitrate == "475M"
    assert cfg.wan.ipv4_ip == "10.10.0.1"
    assert cfg.wan.dns_domain == "netlab.test"

def test_config_rejects_unknown_keys_bad_cidr_bad_port_and_bad_rate(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_lab_config("virtual", cli_overrides={"unknown_section.foo": 1})
    with pytest.raises(ConfigError):
        load_lab_config("virtual", cli_overrides={"wan.ipv4_prefix": 33})
    with pytest.raises(ConfigError):
        load_lab_config("virtual", cli_overrides={"wire_rate.forward_port": 70000})
    with pytest.raises(ConfigError):
        parse_rate_to_bps("fast")

def test_parse_rate_to_bps_handles_units_and_decimals() -> None:
    assert parse_rate_to_bps("950M") == 950_000_000
    assert parse_rate_to_bps("1G") == 1_000_000_000
    assert parse_rate_to_bps("80.0M") == 80_000_000
```

- [ ] **Step 3: Run test to verify it fails**

Run: `cd <netlab-root> && PYTHONPATH=src pytest tests/unit/test_config.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'netlab'`)

- [ ] **Step 4: Implement `exceptions.py`, `config/models.py`, and `config/loader.py`**

Implement strict frozen dataclasses in `src/netlab/config/models.py`, exception hierarchy in `src/netlab/exceptions.py`, and deep-merge layered loader with unknown-key rejection, IP/CIDR/port/rate validation, and `NETLAB_<SECTION>__<FIELD>` env parsing in `src/netlab/config/loader.py`. Install editable package (`pip install --no-build-isolation --no-deps -e .` or verify `PYTHONPATH=src`).

- [ ] **Step 5: Run tests to verify pass**

Run: `cd <netlab-root> && PYTHONPATH=src pytest tests/unit/test_config.py -v`
Expected: PASS

- [ ] **Step 6: Commit**

```bash
cd <netlab-root> && git add -A && git commit -m "feat: bootstrap netlab package, config profiles, templates, and typed loader"
```

---

### Task 2: `CommandRunner` Hierarchy & `ProcessSupervisor`

**Files:**
- Create: `src/netlab/runner/__init__.py`, `src/netlab/runner/command.py`, `src/netlab/runner/supervisor.py`
- Test: `tests/unit/test_runner_and_supervisor.py`

**Interfaces:**
- Consumes: `netlab.exceptions.CommandError`.
- Produces:
  - `CommandResult(argv: tuple[str, ...], returncode: int, stdout: str, stderr: str, duration_s: float)`
  - `CommandRunner` protocol: `run(argv: Sequence[str], *, check: bool = True, timeout_s: float | None = None, env: Mapping[str, str] | None = None, input_text: str | None = None) -> CommandResult`, `format_command(argv: Sequence[str]) -> str`
  - Implementations: `LocalRunner(debug: bool = False)`, `NetnsRunner(namespace: str, inner: CommandRunner)`, `SshRunner(host: str, user: str, port: int = 22, key_path: str = "", ssh_opts: Sequence[str] = (), inner: CommandRunner | None = None)`, `DryRunRunner(logger: Callable[[str], None] | None = None)`, `FakeCommandRunner(responses: ...)`
  - `ManagedJob(job_id: str, pid: int, argv: tuple[str, ...], netns: str | None, pidfile: Path | None, log_path: Path | None)`
  - `ProcessSupervisor(runner: CommandRunner, state_dir: Path)`: `spawn(job_id: str, argv: Sequence[str], *, netns: str | None = None, log_path: Path | None = None, pidfile: Path | None = None) -> ManagedJob`, `wait(job_id: str, timeout_s: float | None = None) -> int`, `stop(job_id: str, grace_s: float = 2.0) -> None`, `stop_all() -> None`, `stop_pidfile(pidfile: Path, grace_s: float = 2.0) -> bool`, `is_pidfile_running(pidfile: Path) -> bool`, `wait_port_listening(netns: str | None, proto: str, port: int, timeout_s: float = 5.0) -> bool` (context manager guarantees `stop_all()` even on `KeyboardInterrupt`).

- [ ] **Step 1: Write failing tests in `tests/unit/test_runner_and_supervisor.py`**

```python
def test_netns_and_ssh_runners_wrap_and_quote_safely() -> None:
    fake = FakeCommandRunner()
    NetnsRunner("ns-wan", fake).run(["ip", "-j", "addr", "show"])
    assert fake.history[-1] == ("ip", "netns", "exec", "ns-wan", "ip", "-j", "addr", "show")
    SshRunner("198.51.100.84", "tester", inner=fake).run(["iperf3", "-c", "10.10.0.1; id"])
    assert "ssh" == fake.history[-1][0]
    assert "'10.10.0.1; id'" in fake.history[-1][-1]

def test_dry_run_runner_logs_without_executing() -> None:
    logged: list[str] = []
    res = DryRunRunner(logger=logged.append).run(["tc", "qdisc", "replace", "dev", "eth0"])
    assert res.returncode == 0
    assert logged == ["tc qdisc replace dev eth0"]

def test_supervisor_cleans_up_children_on_keyboard_interrupt_and_polls_ports(tmp_path: Path) -> None:
    # Real harmless `python3 -c "import time; time.sleep(30)"` child verified terminated on KeyboardInterrupt
    # FakeCommandRunner verifies wait_port_listening polls `ss -lunH sport = :53` until non-empty or timeout
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd <netlab-root> && PYTHONPATH=src pytest tests/unit/test_runner_and_supervisor.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'netlab.runner'`)

- [ ] **Step 3: Implement `command.py` and `supervisor.py`**

Implement `CommandRunner` hierarchy with strict `shlex.join` quoting for `SshRunner`, `CommandError` carrying stdout/stderr/returncode on `check=True`, and `ProcessSupervisor` with `start_new_session=True`, process-group `SIGTERM` -> poll -> `SIGKILL` escalation, `ss -H` port readiness polling (`-ltnH` for tcp, `-lunH` for udp), and `BaseException`-safe `__exit__`.

- [ ] **Step 4: Run tests to verify pass**

Run: `cd <netlab-root> && PYTHONPATH=src pytest tests/unit/test_runner_and_supervisor.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
cd <netlab-root> && git add src/netlab/runner tests/unit/test_runner_and_supervisor.py && git commit -m "feat(runner): add CommandRunner hierarchy and ProcessSupervisor"
```

---

### Task 3: Linux Netlink CLI Wrappers, Host NIC Safety Guard & `TopologyManager`

**Files:**
- Create: `src/netlab/infra/__init__.py`, `src/netlab/infra/netlink_cli.py`, `src/netlab/infra/safety.py`, `src/netlab/infra/topology.py`
- Test: `tests/unit/test_topology_and_safety.py`

**Interfaces:**
- Consumes: `LabConfig`, `CommandRunner`, `NetnsRunner`, `ProcessSupervisor`, `SafetyError`, `PrivilegeError`.
- Produces:
  - `NetlinkCli(runner: CommandRunner)`: `list_netns() -> list[str]`, `netns_exists(name: str) -> bool`, `create_netns(name: str) -> None`, `delete_netns(name: str) -> None`, `list_links(netns: str | None = None) -> list[dict[str, Any]]`, `list_addrs(netns: str | None = None, family: str | None = None) -> list[dict[str, Any]]`, `list_routes(netns: str | None = None, family: str = "4") -> list[dict[str, Any]]`, `create_bridge(name: str, netns: str | None = None) -> None`, `delete_link(name: str, netns: str | None = None) -> None`, `create_veth(...)`, `set_master(...)`, `set_link_up(...)`, `replace_addr(...)`, `replace_route(...)`, `apply_tbf(...)`, `sysctl_set(...)`, `nmcli_set_managed(iface: str, managed: bool) -> None`.
  - `SafetyGuard(netlink: NetlinkCli)`: `require_root() -> None`, `get_default_route_interface() -> str | None`, `assert_safe_test_interface(iface: str, *, allow_default_route: bool = False) -> None`, `find_binary(name: str) -> str | None`.
  - `TopologyState` dataclass (`schema_version=1`, `active`, `mode`, `namespaces`, `bridges`, `physical_ifaces`, `created_at`) + `load_topology_state(state_file: Path) -> TopologyState | None`.
  - `TopologyManager(config: LabConfig, runner: CommandRunner, *, wan_manager=None, dhcp_manager=None)`: `setup(mode: str | None = None, *, wan_dhcp: bool | None = None, lan_dhcp: bool | None = None, dry_run: bool = False, allow_default_route: bool = False) -> TopologyState`, `cleanup(*, restore_interfaces: bool = True, purge_logs: bool = False, purge_captures: bool = False, purge_artifacts: bool = False) -> None`, `purge_data(*, logs: bool = False, captures: bool = False, artifacts: bool = False) -> None`.

- [ ] **Step 1: Write failing tests in `tests/unit/test_topology_and_safety.py`**

```python
def test_safety_guard_blocks_default_route_interface_on_wan_lan_lan2_and_stb() -> None:
    # Mock `ip -j route show default` returning dev="eno1"
    # Assert SafetyError raised before any `ip link` or `nmcli` command runs when wan_if/lan_if/lan2_if/stb_if == "eno1"

def test_topology_setup_rolls_back_in_lifo_order_on_mid_setup_failure(tmp_path: Path) -> None:
    # Inject failure midway through virtual setup; assert rollback deletes created netns/veths in reverse order and re-raises CommandError

def test_topology_virtual_physical_and_coex_wire_expected_namespaces_and_write_atomic_state(tmp_path: Path) -> None:
    # Verify virtual creates 9 namespaces + NAT MASQUERADE + 100M TBF on veth-dut-stb + static client IPs
    # Verify physical bridges wan_if/lan_if/stb_if into br-test-wan/br-test-lan, unmanages NICs, and calls wan_manager + dhcp_manager
    # Verify coex creates ONLY br-test-lan/ns-pc and br-test-lan2/ns-pc2 (no ns-wan/ns-stb)
    # Verify state/topology.json has schema_version == 1

def test_cleanup_restores_nics_deletes_defensive_vlans_and_non_root_purge_works(tmp_path: Path) -> None:
    # Verify purge_data(logs=True) works without root and preserves state/topology.json
    # Verify cleanup(restore_interfaces=True) re-enables nmcli managed yes and deletes vlan_trunk_if.<id>
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd <netlab-root> && PYTHONPATH=src pytest tests/unit/test_topology_and_safety.py -v`
Expected: FAIL (`ModuleNotFoundError`)

- [ ] **Step 3: Implement `netlink_cli.py`, `safety.py`, and `topology.py`**

Implement `ip -j` JSON parsing in `netlink_cli.py`, default-route NIC safety guard in `safety.py`, and `TopologyManager` with a LIFO `_RollbackStack`, atomic JSON `topology.json` persistence, full `virtual`/`physical`/`coex` parity, and idempotent `cleanup` + `purge_data`.

- [ ] **Step 4: Run tests to verify pass**

Run: `cd <netlab-root> && PYTHONPATH=src pytest tests/unit/test_topology_and_safety.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
cd <netlab-root> && git add src/netlab/infra tests/unit/test_topology_and_safety.py && git commit -m "feat(infra): add NetlinkCli, NIC safety guard, and TopologyManager with rollback"
```

---

### Task 4: `WanServiceManager` (Kea / `radvd` / `dnsmasq` Fallback + WAN DNS) & `LanDhcpManager`

**Files:**
- Create: `src/netlab/infra/wan.py`, `src/netlab/infra/dhcp_client.py`
- Test: `tests/unit/test_wan_and_dhcp.py`

**Interfaces:**
- Consumes: `LabConfig`, `CommandRunner`, `NetlinkCli`, `ProcessSupervisor`, `SafetyGuard`, `configs/templates/*.conf.in`.
- Produces:
  - `WanServiceStatus(daemons: dict[str, int | None], leases: list[dict[str, str]], warnings: list[str])`
  - `WanServiceManager(config: LabConfig, runner: CommandRunner, supervisor: ProcessSupervisor, netlink: NetlinkCli)`: `render_template(template_name: str, iface: str, dst: Path) -> Path`, `start(backend: str | None = None) -> WanServiceStatus`, `stop() -> None`, `status() -> WanServiceStatus`.
  - `LanDhcpTarget(namespace: str, key: str, static_ip: str, hostname: str, vendor_id: str)`
  - `LanDhcpManager(config: LabConfig, runner: CommandRunner, supervisor: ProcessSupervisor, netlink: NetlinkCli)`: `resolve_targets(target: str = "all") -> list[LanDhcpTarget]`, `start(target: str = "all") -> list[str]`, `renew(target: str = "all") -> list[str]`, `stop(target: str = "all") -> None`, `release(target: str = "all") -> None`, `status() -> list[dict[str, Any]]`.

- [ ] **Step 1: Write failing tests in `tests/unit/test_wan_and_dhcp.py`**

```python
@pytest.mark.parametrize("v6_mode,expected_flags", [
    ("dual-stack", ("on", "on", "on")),
    ("slaac", ("off", "off", "on")),
    ("stateless", ("off", "on", "on")),
    ("stateful", ("on", "on", "off")),
    ("stateful-pd", ("on", "on", "off")),
    ("pd-only", ("off", "on", "on")),
    ("ds-lite", ("on", "on", "off")),
])
def test_wan_radvd_flags_and_ds_lite_aftr_rendering(tmp_path: Path, v6_mode: str, expected_flags: tuple[str, str, str]) -> None:
    # Verify AdvManagedFlag, AdvOtherConfigFlag, AdvAutonomous and Kea aftr-name rendering

def test_wan_auto_falls_back_to_dnsmasq_with_ia_pd_warning_when_kea_unavailable(tmp_path: Path) -> None:
    # Fake missing kea-dhcp4/kea-dhcp6 -> assert dnsmasq started and status.warnings mentions IA_PD degradation

def test_wan_local_dns_generates_netlab_test_and_invalid_nxdomain_records_and_polls_port_53(tmp_path: Path) -> None:
    # Verify dnsmasq-dns.conf contains port=53, local=/netlab.test/, local=/invalid/, dual-stack host-records, and ss port 53 check

def test_lan_dhcp_generates_udhcpc_hook_falls_back_to_dhclient_and_signals_renew_release(tmp_path: Path) -> None:
    # Verify state/udhcpc_hook.sh is executable, udhcpc passes -x hostname:<h> -V <vendor>, dhclient fallback when udhcpc absent, renew sends SIGUSR1, release sends SIGUSR2
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd <netlab-root> && PYTHONPATH=src pytest tests/unit/test_wan_and_dhcp.py -v`
Expected: FAIL (`ModuleNotFoundError`)

- [ ] **Step 3: Implement `wan.py` and `dhcp_client.py`**

Implement `WanServiceManager` (AppArmor best-effort unload, `/run/kea` prep, Kea v4/v6 + `radvd`, degraded `dnsmasq` fallback with explicit `IA_PD` warning, local WAN DNS on port 53 verified with `supervisor.wait_port_listening`) and `LanDhcpManager` (self-contained `state/udhcpc_hook.sh`, `udhcpc` -> `dhclient` v4 fallback + optional `dhclient -6`, `SIGUSR1` renew, `SIGUSR2` release).

- [ ] **Step 4: Run tests to verify pass**

Run: `cd <netlab-root> && PYTHONPATH=src pytest tests/unit/test_wan_and_dhcp.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
cd <netlab-root> && git add src/netlab/infra/wan.py src/netlab/infra/dhcp_client.py tests/unit/test_wan_and_dhcp.py && git commit -m "feat(infra): add WanServiceManager (Kea/radvd/dnsmasq/DNS) and LanDhcpManager"
```

---

### Task 5: `StateObserver` (`status`), `PreflightDoctor` (`diagnose`) & `netlab` CLI

**Files:**
- Create: `src/netlab/infra/state.py`, `src/netlab/infra/diagnose.py`
- Create: `src/netlab/cli/__init__.py`, `src/netlab/cli/main.py`
- Test: `tests/unit/test_cli_state_diagnose.py`

**Interfaces:**
- Consumes: `load_lab_config`, `TopologyManager`, `WanServiceManager`, `LanDhcpManager`, `NetlinkCli`, `SafetyGuard`.
- Produces:
  - `StateObserver(config: LabConfig, netlink: NetlinkCli, supervisor: ProcessSupervisor)`: `collect(*, wifi_only: bool = False) -> dict[str, Any]` (`schema_version=1`), `format_text(snapshot: Mapping[str, Any]) -> str`.
  - `PreflightDoctor(config: LabConfig, netlink: NetlinkCli, safety: SafetyGuard)`: `run() -> dict[str, Any]` (`schema_version=1`, `checks: list[dict]`, `ok: bool`), `format_text(report: Mapping[str, Any]) -> str`.
  - CLI `main(argv: Sequence[str] | None = None) -> int` supporting:
    - `netlab [--profile P] [--work-dir D] [--debug] setup [--virtual|--physical|--single|--coex] [--wan-dhcp|--no-wan-dhcp] [--lan-dhcp|--static-lan] [--dry-run]`
    - `netlab cleanup [--restore|--down] [--logs] [--captures] [--artifacts] [--all]` and `netlab cleanup {logs|captures|artifacts|data}`
    - `netlab wan {start|stop|status} [--backend auto|kea|dnsmasq]`
    - `netlab dhcp {start|renew|stop|release|status} [target]`
    - `netlab status [--wifi] [--json]`
    - `netlab diagnose [--json]`

- [ ] **Step 1: Write failing tests in `tests/unit/test_cli_state_diagnose.py`**

```python
def test_state_observer_and_diagnose_work_non_root_and_emit_versioned_json(tmp_path: Path) -> None:
    # Verify schema_version == 1, graceful degradation when non-root, and host default-route conflict flagged FAIL in diagnose

def test_cli_setup_dry_run_status_json_diagnose_json_and_non_root_cleanup_logs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--profile", "virtual", "--work-dir", str(tmp_path), "setup", "--dry-run"]) == 0
    assert main(["--profile", "virtual", "--work-dir", str(tmp_path), "status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["schema_version"] == 1
    assert main(["--profile", "virtual", "--work-dir", str(tmp_path), "cleanup", "logs"]) == 0
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd <netlab-root> && PYTHONPATH=src pytest tests/unit/test_cli_state_diagnose.py -v`
Expected: FAIL (`ModuleNotFoundError`)

- [ ] **Step 3: Implement `state.py`, `diagnose.py`, and `cli/main.py`**

Implement `StateObserver` (reading `topology.json`, `ip -j` links/addrs/routes, PID files, host Wi-Fi via `iw` if present), `PreflightDoctor` (core binaries, optional WAN/LAN daemons, NIC default-route safety check), and clean `argparse`-based `netlab` CLI with concise error exit codes (`PrivilegeError`/`SafetyError`/`ConfigError` -> non-zero with clear stderr message).

- [ ] **Step 4: Run tests to verify pass**

Run: `cd <netlab-root> && PYTHONPATH=src pytest tests/unit/test_cli_state_diagnose.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
cd <netlab-root> && git add src/netlab/infra/state.py src/netlab/infra/diagnose.py src/netlab/cli tests/unit/test_cli_state_diagnose.py && git commit -m "feat(cli): add StateObserver, PreflightDoctor, and netlab CLI"
```

---

### Task 6: Multi-Platform DUT Abstraction (`netlab.dut`) & Multi-Point `CaptureManager` (`netlab.capture`)

**Files:**
- Create: `src/netlab/dut/{__init__,capabilities,transport,interface}.py`
- Create: `src/netlab/dut/adapters/{__init__,noop,manual,registry}.py`
- Create: `src/netlab/capture/{__init__,manager}.py`
- Test: `tests/unit/test_dut_abstraction.py`, `tests/unit/test_capture_manager.py`

**Interfaces:**
- Consumes: `DutConfig`, `CaptureConfig`, `CommandRunner`, `SshRunner`, `ProcessSupervisor`, `ManualActionRequiredError`, `CaptureError`.
- Produces:
  - `Capability` enum: `WIFI_CONFIG`, `BAND_STEERING`, `QOS_POLICY`, `DIAGNOSTICS_API`, `TELEMETRY_DUMP`, `REBOOT`.
  - `DutTransport` protocol + `NullTransport`, `SshTransport`.
  - Normalized dataclasses (`StationInfo`, `RadioConfig`, `SsidConfig`) + `DutControl` protocol (`platform: str`, `capabilities: frozenset[Capability]`, `supports(cap: Capability) -> bool`, `require(cap: Capability) -> None`, `wifi`, `system`, `diagnostics`).
  - `NoopDutAdapter`, `ManualDutAdapter(input_fn=input, is_tty_fn=...)`, `create_dut(config: DutConfig) -> DutControl`.
  - `CapturePoint(name: str, netns: str | None, interface: str, bpf: str = "", snaplen: int = 96)`
  - `CaptureRecord` + `CaptureManager(supervisor: ProcessSupervisor, output_dir: Path)`: `start_capture(test_id: str, points: Sequence[CapturePoint]) -> ActiveCapture`, `stop_capture(active: ActiveCapture, *, outcome: str = "passed") -> dict[str, Any]`, `write_manifest() -> Path` (`schema_version=1`, `.pcap` files).

- [ ] **Step 1: Write failing tests in `tests/unit/test_dut_abstraction.py` and `tests/unit/test_capture_manager.py`**

```python
def test_noop_and_manual_dut_adapters_and_non_tty_guard() -> None:
    noop = create_dut(DutConfig(platform="noop"))
    assert not noop.supports(Capability.WIFI_CONFIG)
    manual_non_tty = ManualDutAdapter(is_tty_fn=lambda: False)
    with pytest.raises(ManualActionRequiredError):
        manual_non_tty.wifi.configure_radio(RadioConfig(band="5g", channel=36, width_mhz=80))
    prompts: list[str] = []
    manual_tty = ManualDutAdapter(input_fn=lambda p: prompts.append(p) or "", is_tty_fn=lambda: True)
    manual_tty.wifi.configure_radio(RadioConfig(band="5g", channel=36, width_mhz=80))
    assert len(prompts) == 1

def test_capture_manager_uses_immediate_mode_pcap_and_writes_manifest(tmp_path: Path) -> None:
    # Verify tcpdump argv includes "--immediate-mode", "-s", "96", "-w", "<stem>_wan.pcap" (NOT .pcapng)
    # Verify manifest.json written atomically with schema_version == 1 and entries per test/point
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd <netlab-root> && PYTHONPATH=src pytest tests/unit/test_dut_abstraction.py tests/unit/test_capture_manager.py -v`
Expected: FAIL (`ModuleNotFoundError`)

- [ ] **Step 3: Implement `netlab/dut/*` and `netlab/capture/manager.py`**

Implement `Capability`, `DutTransport`, `DutControl` facades, `NoopDutAdapter`, `ManualDutAdapter` (with non-TTY guard), adapter registry, and `CaptureManager` spawning `tcpdump --immediate-mode -U -n -s <snaplen> -i <iface> -w <file.pcap> [bpf]` via `ProcessSupervisor` and writing atomic `manifest.json`.

- [ ] **Step 4: Run tests to verify pass**

Run: `cd <netlab-root> && PYTHONPATH=src pytest tests/unit/test_dut_abstraction.py tests/unit/test_capture_manager.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
cd <netlab-root> && git add src/netlab/dut src/netlab/capture tests/unit/test_dut_abstraction.py tests/unit/test_capture_manager.py && git commit -m "feat(dut,capture): add multi-platform DUT abstraction and multi-point CaptureManager"
```

---

### Task 7: Traffic Engines (`protocol`, `udp_engine`, `mcast_forwarder`, `iperf3`) & Wire-Rate Evaluator

**Files:**
- Create: `src/netlab/traffic/{__init__,protocol,udp_engine,mcast_forwarder,iperf3}.py`
- Create: `src/netlab/eval/{__init__,scorecard,wire_rate,terminal_card}.py`
- Test: `tests/unit/test_traffic_and_eval.py`

**Interfaces:**
- Consumes: `WireRateConfig`, `RemoteConfig`, `CommandRunner`, `NetnsRunner`, `SshRunner`, `ProcessSupervisor`, `parse_rate_to_bps`.
- Produces:
  - `netlab.traffic.protocol`: `PERF_MAGIC = b"PERF"`, `HEADER_STRUCT = struct.Struct("!4sIId")` (`20` bytes), `HANDSHAKE_STREAM_ID = 0xFFFFFFFF`, `WARMUP_STREAM_ID = 0xFFFFFFFE`, `pack_header(...)`, `unpack_header(...)`, `spin_sleep_until(target_ns: int)`.
  - `netlab.traffic.udp_engine`: runnable module `python3 -m netlab.traffic.udp_engine {unicast-send|unicast-recv|mcast-send|mcast-recv}` (1024B L2 frame -> `982B` UDP payload; multicast receiver tracks `unique_received`, `duplicate_packets`, `out_of_order_packets`, `loss_pct`, `throughput_mbps` and writes JSON atomically).
  - `netlab.traffic.mcast_forwarder`: runnable module `python3 -m netlab.traffic.mcast_forwarder --group-ip ... --port ... --wan-if-ip ... --lan-if-ip ... --duration ...`.
  - `Iperf3Runner(runner: CommandRunner, supervisor: ProcessSupervisor)`: `run_bidirectional(wan_ns: str, wan_ip: str, lan_ns: str, config: WireRateConfig, output_dir: Path, *, remote: RemoteConfig | None = None, use_remote: bool = False, remote_dev: str | None = None) -> tuple[Path, Path]`.
  - `Verdict` enum (`PASS`, `FAIL`, `WARN`, `INCONCLUSIVE`, `INVALID`), `CheckItem`, `Scorecard` (`schema_version=1`, `write_json_atomic(path)`).
  - `parse_iperf3_udp_json(path_or_dict) -> IperfUdpStats`, `evaluate_unicast_bidirectional(fwd_json, rev_json, *, mode: str, target_mbps: float, max_loss_pct: float = 0.0, min_throughput_ratio: float = 0.85) -> Scorecard`, `evaluate_multicast(mcast_json, *, expected_packets: int, max_loss_pct: float = 0.0) -> Scorecard`.
  - `render_terminal_card(scorecard: Scorecard, *, use_color: bool | None = None) -> str`.

- [ ] **Step 1: Write failing tests in `tests/unit/test_traffic_and_eval.py`**

```python
def test_perf_protocol_roundtrip_and_loopback_udp_unicast_and_multicast(tmp_path: Path) -> None:
    raw = pack_header(stream_id=1, seq=42, timestamp=1234.5)
    assert len(raw) == 20
    assert unpack_header(raw) == (1, 42, 1234.5)
    # Run unicast_recv + unicast_send on 127.0.0.1 ephemeral port (50 packets) and assert 0% loss

def test_unicast_evaluator_fails_cpu_starved_low_throughput_even_at_zero_loss_and_uses_interval_fallback() -> None:
    low_rate = {"end": {"sum": {"packets": 1000, "lost_packets": 0, "lost_percent": 0.0, "jitter_ms": 0.1, "bits_per_second": 50e6, "bytes": 6250000}}}
    sc = evaluate_unicast_bidirectional(low_rate, low_rate, mode="sequential", target_mbps=950.0, min_throughput_ratio=0.85)
    assert sc.verdict is Verdict.FAIL
    interval_only = {"intervals": [{"sum": {"packets": 500, "lost_packets": 0, "jitter_ms": 0.2, "bits_per_second": 950e6}}]}
    sc_ok = evaluate_unicast_bidirectional(interval_only, interval_only, mode="sequential", target_mbps=950.0)
    assert sc_ok.verdict is Verdict.PASS
    assert sc_ok.schema_version == 1

def test_multicast_evaluator_tracks_duplicates_and_out_of_order_and_requires_all_unique_packets() -> None:
    sc = evaluate_multicast({"expected_packets": 2000, "unique_received": 2000, "duplicate_packets": 2, "out_of_order_packets": 1, "throughput_mbps": 80.1}, expected_packets=2000)
    assert sc.verdict is Verdict.PASS
    assert sc.metrics["duplicate_packets"] == 2

def test_iperf3_runner_concurrent_remote_uses_per_direction_bitrate_and_bind_dev(tmp_path: Path) -> None:
    # Verify SshRunner receives `-b 950M -l 982 -w 4M --bind-dev eno1 -R -J` on port 5002 and without `-R` on port 5012

def test_terminal_card_renders_plain_text_without_ansi_when_non_tty() -> None:
    card = render_terminal_card(sc, use_color=False)
    assert "\x1b[" not in card and "PASS" in card
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd <netlab-root> && PYTHONPATH=src pytest tests/unit/test_traffic_and_eval.py -v`
Expected: FAIL (`ModuleNotFoundError`)

- [ ] **Step 3: Implement `netlab/traffic/*` and `netlab/eval/*`**

Implement `protocol.py`, `udp_engine.py`, `mcast_forwarder.py`, `iperf3.py` (with `ss` port readiness polling and clean server teardown), `scorecard.py`, `wire_rate.py`, and `terminal_card.py`.

- [ ] **Step 4: Run tests to verify pass**

Run: `cd <netlab-root> && PYTHONPATH=src pytest tests/unit/test_traffic_and_eval.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
cd <netlab-root> && git add src/netlab/traffic src/netlab/eval tests/unit/test_traffic_and_eval.py && git commit -m "feat(traffic,eval): add UDP/iperf3 traffic engines, Scorecard, and Wire-Rate evaluator"
```

---

### Task 8: `pytest` Plugin, Wire-Rate Scenario (`test_wire_rate.py`) & Virtual End-to-End Verification

**Files:**
- Create: `src/netlab/pytest_plugin.py`, `tests/conftest.py`, `tests/scenarios/test_wire_rate.py`, `tests/unit/test_pytest_plugin.py`
- Test: `tests/unit/test_pytest_plugin.py`, `tests/scenarios/test_wire_rate.py`

**Interfaces:**
- Consumes: All modules from Tasks 1–7 (`load_lab_config`, `TopologyManager`, `load_topology_state`, `ProcessSupervisor`, `CaptureManager`, `create_dut`, `Iperf3Runner`, `udp_engine`, `mcast_forwarder`, `evaluate_unicast_bidirectional`, `evaluate_multicast`, `render_terminal_card`).
- Produces:
  - Pytest CLI options: `--profile`, `--auto-setup`, `--work-dir`, `--bitrate`, `--duration`, `--omit`, `--unicast-mode`, `--engine`, `--remote`, `--remote-dev`, `--snaplen`, `--no-capture`, `--dry-run`, `--strict-warnings`.
  - Fixtures: `lab_config`, `lab_topology` (validates `state/topology.json` matches `--profile` by default and fails fast if missing/mismatched; only runs `setup`/`cleanup` when `--auto-setup` is set), `command_runner`, `process_supervisor`, `dut_control`, `capture_manager`, `run_artifact_dir`.
  - Scenarios in `tests/scenarios/test_wire_rate.py`: `test_tc_wr_01_bidirectional_unicast_wire_rate` (markers `scenario`, `wire_rate`, `unicast`), `test_tc_wr_02_multicast_forwarding` (markers `scenario`, `wire_rate`, `multicast`).

- [ ] **Step 1: Write failing plugin tests in `tests/unit/test_pytest_plugin.py`**

```python
def test_topology_guard_fails_fast_when_state_missing_or_mismatched_without_auto_setup(tmp_path: Path) -> None:
    # Missing state/topology.json -> pytest fails with message containing "sudo netlab setup --virtual"
    # Mismatched mode ("physical" in state vs --profile virtual) -> fails fast without running cleanup

def test_auto_setup_runs_setup_and_tears_down_even_on_test_failure(tmp_path: Path) -> None:
    # With auto_setup=True and a failing test body, verify setup() and cleanup() are both called once

def test_verdict_assertion_helper_respects_strict_warnings() -> None:
    # PASS passes, FAIL/INVALID/INCONCLUSIVE fail, WARN passes by default and fails when strict_warnings=True
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd <netlab-root> && PYTHONPATH=src pytest tests/unit/test_pytest_plugin.py -v`
Expected: FAIL (`ModuleNotFoundError`)

- [ ] **Step 3: Implement `src/netlab/pytest_plugin.py`, `tests/conftest.py`, and `tests/scenarios/test_wire_rate.py`**

Implement CLI options, topology lifecycle guard + `--auto-setup`, per-test capture + artifact persistence under `artifacts/<run_id>/`, and both `TC-WR-01` (`sequential`/`concurrent`, local/`--remote`, `iperf3`/Python fallback, `sysctl` buffer tuning, raw JSON retention, Scorecard + Terminal Card) and `TC-WR-02` (virtual `ns-dut` IGMP forwarder + `ns-stb` receiver + `ns-wan` sender with 30 warmup packets, Scorecard + Terminal Card).

- [ ] **Step 4: Run complete offline unit suite (non-root)**

Run: `cd <netlab-root> && PYTHONPATH=src pytest tests/unit -v`
Expected: 100% PASS, 0 skipped, 0 failed.

- [ ] **Step 5: Run real `virtual`-mode end-to-end verification (root, isolated `--work-dir`)**

Note: Check `ip netns list` before running so we do not collide with any active `gwlab` physical namespaces — if `gwlab` physical namespaces are currently active on this host, coordinate or verify carefully using a dedicated test or after checking active netns.
Run:
```bash
cd <netlab-root>
sudo PYTHONPATH=src python3 -m netlab.cli.main --profile virtual setup
PYTHONPATH=src python3 -m netlab.cli.main --profile virtual status
PYTHONPATH=src python3 -m netlab.cli.main --profile virtual diagnose
sudo PYTHONPATH=src pytest tests/scenarios/test_wire_rate.py --profile virtual --bitrate 200M --duration 3 -v
sudo PYTHONPATH=src python3 -m netlab.cli.main --profile virtual cleanup --all
sudo PYTHONPATH=src pytest tests/scenarios/test_wire_rate.py --profile virtual --auto-setup --bitrate 200M --duration 3 -v
```
Expected: Both `TC-WR-01` and `TC-WR-02` PASS in `virtual` mode with `0%` packet loss, valid `.pcap` captures + `manifest.json` + `Scorecard` JSON artifacts, and zero leftover namespaces or background processes after cleanup.

- [ ] **Step 6: Commit**

```bash
cd <netlab-root> && git add src/netlab/pytest_plugin.py tests/ && git commit -m "feat(scenarios): add pytest plugin and 01_wire_rate (TC-WR-01, TC-WR-02) suite"
```
