# Project Engineering & Architectural Conventions

This file documents cross-cutting engineering conventions, ownership invariants, privilege/safety guardrails, process supervision rules, and testing standards for `netlab`.

## 1. Layering & Dependency Direction
- **Strict One-Way Imports:**
  - `netlab.exceptions` and `netlab.config` are leaf layers with zero internal dependencies.
  - `netlab.runner` depends only on `netlab.exceptions`.
  - `netlab.infra`, `netlab.dut`, `netlab.capture`, `netlab.traffic`, and `netlab.eval` consume `config`, `runner`, and `exceptions`, and never import `netlab.cli` or `netlab.pytest_plugin`.
  - `netlab.cli` and `netlab.pytest_plugin` are thin orchestration layers over the core library.
  - `TopologyManager` accepts optional `wan_manager` and `dhcp_manager` via structural protocols (`_WanManagerProto`, `_DhcpManagerProto`) to avoid circular imports inside `netlab.infra`.
- **Runtime Dependencies:** Restrict runtime dependencies to Python 3.10+ stdlib, `pyyaml`, `pytest`, and standard Linux networking binaries (`ip`, `tc`, `ss`, `iptables`, `nmcli`, `iperf3`, `tcpdump`, `kea-dhcp4`, `kea-dhcp6`, `radvd`, `dnsmasq`, `udhcpc`, `dhclient`).
- **Standalone Isolation:** Never import, source, or mutate sibling repositories or external lab scripts.

## 2. Configuration, Validation & Local Overrides
- **Immutable Models:** All configuration sections (`src/netlab/config/models.py`) are `@dataclass(frozen=True)`. Never mutate config instances after load.
- **5-Layer Precedence:** `configs/profiles/base.yaml` -> `<profile>.yaml` -> `<profile>.local.yaml` (gitignored) -> `NETLAB_<SECTION>__<FIELD>` env vars -> CLI/pytest overrides.
- **Strict Validation:** Unknown sections or field keys must raise `ConfigError` immediately (`load_lab_config()` in `src/netlab/config/loader.py:282`). Never silently ignore typos.
- **Machine-Specific Hardware Isolation:** Hardware NIC names (e.g., MAC-derived `enx*` interfaces), host SSH targets, and lab-specific credentials belong exclusively in gitignored `configs/profiles/*.local.yaml`, never in tracked YAML profiles.

## 3. Command Execution & Process Supervision
- **No Raw Subprocess Bypass:** All OS and remote commands must flow through `CommandRunner` (`LocalRunner`, `NetnsRunner`, `SshRunner`, `DryRunRunner`, `FakeCommandRunner`) so `--dry-run` and offline unit tests intercept every command uniformly.
- **SSH Safety:** `SshRunner` (`src/netlab/runner/command.py:143`) must always pass `-o BatchMode=yes` and quote remote arguments with `shlex.join()`.
- **Process Group Ownership & Immediate Reaping:**
  - `ProcessSupervisor.spawn()` (`src/netlab/runner/supervisor.py:42`) starts every child with `start_new_session=True` and registers it in `_procs`.
  - Always clean up supervised children via context manager (`with ProcessSupervisor(...)`) or `try/finally` calling `stop()` / `stop_all()`.
  - Liveness and termination checks (`is_job_alive()`, `is_pidfile_running()`, `_terminate_process_group()`) must reap exited `Popen` handles via `proc.poll()` and inspect `/proc/<pid>/stat` for zombie state (`'Z'`) before assuming a PID is alive.
- **Zero Side Effects in `--dry-run`:** Under `DryRunRunner`, never write config/hook/artifact/manifest files, never send OS signals (`os.kill`), and never unlink PID files.

## 4. Host Network Safety & Lifecycle Ownership
- **Privilege Split:**
  - Non-root allowed: `status`, `diagnose`, `cleanup logs|captures|artifacts|data`, `--dry-run`, and `tests/unit/`.
  - Root required: `setup`, `cleanup` (topology teardown), `wan start|stop`, `dhcp start|renew|stop|release`, and live `tests/scenarios/` (unless `--dry-run`). Fail fast with `PrivilegeError` when `os.geteuid() != 0`.
- **Default-Route NIC Guard:** Every physical interface attachment (`wan_if`, `lan_if`, `lan2_if`, `stb_if`) must pass `SafetyGuard.assert_safe_test_interface()` (`src/netlab/infra/safety.py:64`) covering IPv4, IPv6, and ECMP multipath `nexthops` before any `nmcli` or `ip link` mutation. `cleanup --down` must skip default-route interfaces.
- **LIFO Rollback on `BaseException`:** `TopologyManager.setup()` (`src/netlab/infra/topology.py:188`) must catch `BaseException` (including `KeyboardInterrupt`), unwind `_RollbackStack` in LIFO order (including stopping started WAN/DHCP daemons and restoring physical NIC state), and re-raise.
- **CLI vs `pytest` Topology Contract:**
  - Default `pytest` runs NEVER create or tear down topology; `validate_existing_topology()` (`src/netlab/pytest_plugin.py:111`) validates `state/topology.json` mode and required namespaces per mode (`virtual`, `physical`, `coex`) and fails fast if missing or mismatched.
  - Only explicit `--auto-setup` runs `setup()` and guarantees `cleanup()` in `finally`.

## 5. Atomic Persistence, Permissions & Versioned Schemas
- **Atomic Writes + Sudo Ownership:** Every persistent JSON artifact (`state/topology.json`, `captures/manifest.json`, `Scorecard`, `udp_engine` JSON) must use `tempfile.mkstemp(..., dir=path.parent)` -> `flush()` + `os.fsync()` -> `os.chmod(tmp, 0o644)` -> `preserve_sudo_owner()` (`src/netlab/config/models.py:10`) -> `os.replace()`.
- **Directory Ownership Under `sudo`:** `RuntimePaths.ensure_dirs()`, `run_artifact_dir`, `CaptureManager`, and scenario output directories must call `preserve_sudo_owner()` so non-root `netlab cleanup logs|captures|artifacts|data` succeeds without `sudo`.
- **Never Swallow `PermissionError`:** `TopologyManager.purge_data()` (`src/netlab/infra/topology.py:624`) must raise `PrivilegeError` on `PermissionError` rather than reporting false success.
- **Schema Versioning:** All JSON outputs (`topology.json`, `manifest.json`, `Scorecard`, `status --json`, `diagnose --json`) must carry `"schema_version": 1`.

## 6. Multi-Platform DUT Abstraction & Traffic Evaluation
- **Capability-Driven Scenarios:** Scenarios consume `DutControl` (`src/netlab/dut/interface.py:63`) and check `dut.supports(Capability.X)` / `dut.require(Capability.X)` rather than branching on platform names.
- **Non-TTY Safety:** Interactive manual prompts (`ManualDutAdapter.prompt_operator()` in `src/netlab/dut/adapters/manual.py:91`) must check `is_tty_fn()` and raise `ManualActionRequiredError` in non-TTY sessions instead of hanging on `input()`.
- **Wire-Rate Anti-False-Pass Floor:** Bidirectional unicast evaluation (`evaluate_unicast_bidirectional()` in `src/netlab/eval/wire_rate.py:144`) must verify `packets > 0`, `lost_percent <= max_loss_pct`, AND `throughput_mbps >= min_throughput_ratio * target_mbps` in both directions.
- **Capture Format:** `CaptureManager` (`src/netlab/capture/manager.py:73`) uses `tcpdump --immediate-mode -U -n` writing standard `.pcap` files (no `dumpcap`/`.pcapng` dependency).

## 7. Testing, Language & Sanitization Standards
- **Offline Non-Root Unit Suite:** `tests/unit/` must run 100% offline and non-root using `FakeCommandRunner`, `DryRunRunner`, and `work_dir=tmp_path`. Never write `os.getpid()` into synthetic PID files under test.
- **TDD Discipline:** Every bug fix or feature starts with a failing test before implementation and passes the full `pytest tests/unit -v` suite before commit.
- **English & Vendor-Neutral Outputs:** All code, comments, configs, docs, commit messages, and `.ai/` knowledge must be 100% ASCII/English and strictly free of vendor names, customer names, credentials, or host-specific hardware identifiers.
