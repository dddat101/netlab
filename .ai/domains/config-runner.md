# Module: config-runner

> [!WARNING] [NEEDS_REVERIFY]
> Associated source file (`tests/unit/test_cwmp_core.py`) (modified symbols: `test_cert_generation_respects_dry_run_and_existing_files test_cert_regenerates_when_san_ip_changes`) was modified on 2026-12-23. Verify implementation details against actual source code.

**Source paths:** `src/netlab/config src/netlab/runner src/netlab/exceptions.py`
**Last updated:** 2026-12-23
**Overall Status:** `[VERIFIED]`

## 1. Core Execution Flows (Call Graph)
- `[NEEDS_REVERIFY]` **Layered Configuration Loading & Validation** (`pytest tests/unit/test_config.py -v` -> 5 passed after isolating `repo_root=tmp_path` from gitignored `*.local.yaml`; `pytest tests/unit/test_cwmp_core.py -v` -> 12 passed at `56ee6e3`):
  - `load_lab_config()` (`src/netlab/config/loader.py:365`) -> loads `configs/profiles/base.yaml` -> resolves `profile` (direct file `Path` or `configs/profiles/<profile>.yaml`) and optional adjacent `<profile>.local.yaml` via `_deep_merge()` (`src/netlab/config/loader.py:85`) -> applies `NETLAB_<SECTION>__<FIELD>` overrides via `_apply_env_overrides()` (`src/netlab/config/loader.py:122`) and `_coerce_env_value()` (`src/netlab/config/loader.py:99`) -> applies dotted CLI overrides via `_apply_cli_overrides()` (`src/netlab/config/loader.py:141`) -> instantiates 9 frozen dataclasses (`topology`, `wan`, `lan`, `coex`, `remote`, `dut`, `wire_rate`, `capture`, `cwmp`) via `_build_section()` (`src/netlab/config/loader.py:156`) -> validates via `_validate_config()` (`src/netlab/config/loader.py:211`).
  - `_validate_config()` (`src/netlab/config/loader.py:211`) validates:
    - Topology, WAN, LAN, coex, remote, wire_rate, capture, and DUT fields (IPs, CIDRs, prefixes, ports including `wan.tftp_port`, rates, enums, and `dut.ssh_mode` in `{"exec", "stdin-shell"}`).
    - WAN internet settings: `wan.internet_transit_cidr` (IPv4 CIDR, prefix `<= 30`) and `wan.internet_upstream_dns` (tuple of IPv4 strings, non-empty when `internet_enable=True`).
    - `wan.dhcp_option43_acs_url`: must start with `http://` or `https://` and have ASCII-encoded length `<= 253` bytes (DHCP Option 43 TLV limit).
    - `cwmp` section: `backend` (`mock|genieacs`), `mode` (`auto|netns|host`), IPv4 `server_ip`/`unauthorized_ip`, IPv4 `transit_cidr` (prefix `<= 30`), IPv4 `docker_subnet` (prefix `<= 28`), non-empty `docker_bridge`, all 10 service/UI/NBI ports, and IPv4 CIDRs in `cr_allowed_subnets`.
  - No `git diff` exists against `HEAD` (`56ee6e3`, sole initial-release commit); all claims verified directly against source and unit tests.
- `[VERIFIED]` **Command Execution Abstraction** (`pytest tests/unit/test_runner_and_supervisor.py -v` -> 8 passed at `56ee6e3`):
  - `LocalRunner.run()` (`src/netlab/runner/command.py:59`) executes host commands with optional `env` merge, `input_text`, and `timeout_s`; converts `OSError` to `CommandError` (`127`) and `TimeoutExpired` to `CommandError` (`124`), raising `CommandError` (`src/netlab/exceptions.py:22`) when `check=True` and `returncode != 0`.
  - `NetnsRunner.run()` (`src/netlab/runner/command.py:125`) wraps argv with `ip netns exec <ns>` via `_wrap()` (`src/netlab/runner/command.py:119`).
  - `DryRunRunner.run()` (`src/netlab/runner/command.py:253`) logs without OS side effects and records `.history`; `FakeCommandRunner.run()` (`src/netlab/runner/command.py:285`) provides deterministic in-memory responses and records `.history` and `.env_history`.
- `[STATIC]` **Remote SSH Execution:**
  - `SshRunner.run()` (`src/netlab/runner/command.py:222`) builds argv via `build_ssh_argv()` (`src/netlab/runner/command.py:175`) with `shlex.join()` (adding `-T` when `argv` is empty). When `_use_password_auth()` (`src/netlab/runner/command.py:172`) is true (`password` set and `key_path` empty), it uses `sshpass -e ssh`, strips `BatchMode=`/`StrictHostKeyChecking=`/`UserKnownHostsFile=` from `ssh_opts`, and passes `SSHPASS` through `env` instead of argv; otherwise it runs `ssh -o BatchMode=yes ...` with optional `-i <key_path>`. Both branches are unit-tested via `FakeCommandRunner` (`8 passed` at `56ee6e3`); live remote SSH host remains untested.
- `[VERIFIED]` **Process Supervision & Readiness Polling** (`pytest tests/unit/test_runner_and_supervisor.py -v` -> 8 passed at `56ee6e3`):
  - `ProcessSupervisor.spawn()` (`src/netlab/runner/supervisor.py:42`) spawns children in dedicated process groups (`start_new_session=True`), optionally redirects stdout/stderr to `log_path`, writes optional PID files, and tracks `(Popen, ManagedJob, log_handle)` in `_procs` (no-op with `pid=0` under `DryRunRunner`).
  - `ProcessSupervisor.is_job_alive()` (`src/netlab/runner/supervisor.py:147`) reaps exited tracked handles via `proc.poll()` (with optional `settle_s`) and cleans up job files; `is_pidfile_running()` (`src/netlab/runner/supervisor.py:242`) reaps tracked handles via `proc.poll()`, detects zombie state for untracked PIDs via `_is_zombie()` (`src/netlab/runner/supervisor.py:180`), and falls back to `os.kill(pid, 0)`.
  - `ProcessSupervisor.stop()` (`src/netlab/runner/supervisor.py:127`) / `stop_all()` (`src/netlab/runner/supervisor.py:143`) escalate `SIGTERM` -> `SIGKILL` via `_terminate_process_group()` (`src/netlab/runner/supervisor.py:193`), returning immediately when `proc.poll()` reaps the child or `_is_zombie()` matches, and clean up logs/PID files via `_cleanup_job_files()` (`src/netlab/runner/supervisor.py:167`).
  - `ProcessSupervisor.stop_pidfile()` (`src/netlab/runner/supervisor.py:263`) is a no-op under `DryRunRunner` (does not signal or unlink).
  - `ProcessSupervisor.wait_port_listening()` (`src/netlab/runner/supervisor.py:303`) polls `ss -ltnH` / `ss -lunH` until listening or timeout (returns `True` under `DryRunRunner`).

## 2. Data Structures & Memory Ownership
- `class LabConfig` (`src/netlab/config/models.py:249`) & section dataclasses: `RuntimePaths` (`src/netlab/config/models.py:25`), `TopologyConfig` (`src/netlab/config/models.py:45`), `WanConfig` (`src/netlab/config/models.py:78`), `LanConfig` (`src/netlab/config/models.py:126`), `CoexConfig` (`src/netlab/config/models.py:142`), `RemoteConfig` (`src/netlab/config/models.py:151`), `DutConfig` (`src/netlab/config/models.py:169`), `WireRateConfig` (`src/netlab/config/models.py:192`), `CaptureConfig` (`src/netlab/config/models.py:213`), `CwmpConfig` (`src/netlab/config/models.py:220`).
  - Ownership: Immutable (`frozen=True`), created once per CLI invocation or pytest session. `RuntimePaths.ensure_dirs()` (`src/netlab/config/models.py:38`) calls `preserve_sudo_owner()` (`src/netlab/config/models.py:10`) so non-root users own runtime directories created under `sudo`.
- `class CommandResult` (`src/netlab/runner/command.py:18`) & `class ManagedJob` (`src/netlab/runner/supervisor.py:19`): Immutable execution snapshots.
- `class ProcessSupervisor` (`src/netlab/runner/supervisor.py:28`): Owns open child `Popen` handles and log file descriptors in `_procs`; guaranteed teardown via `__enter__()` (`src/netlab/runner/supervisor.py:36`) / `__exit__()` (`src/netlab/runner/supervisor.py:39`).
- Exception hierarchy (`src/netlab/exceptions.py`): `NetlabError` (`src/netlab/exceptions.py:6`) -> `ConfigError` (`src/netlab/exceptions.py:10`), `PrivilegeError` (`src/netlab/exceptions.py:14`), `SafetyError` (`src/netlab/exceptions.py:18`), `CommandError` (`src/netlab/exceptions.py:22`), `CaptureError` (`src/netlab/exceptions.py:43`), `ManualActionRequiredError` (`src/netlab/exceptions.py:47`), `DutConnectivityError` (`src/netlab/exceptions.py:51`), `DutUpgradeError` (`src/netlab/exceptions.py:55`).

## 3. Branching Points & Function Pointer Callbacks
- `class CommandRunner(Protocol)` (`src/netlab/runner/command.py:26`): Structural dispatch boundary between `LocalRunner`, `NetnsRunner`, `SshRunner`, `DryRunRunner`, and `FakeCommandRunner`.
- `FakeCommandRunner.__init__()` (`src/netlab/runner/command.py:271`): Accepts `handler: Callable[[tuple[str, ...]], CommandResult | None]` for unit-test stubbing.
- `DryRunRunner.__init__()` (`src/netlab/runner/command.py:246`): Accepts custom `logger: Callable[[str], None]`.

## 4. Symbol Coordinates
### Public API:
- `load_lab_config()` (`src/netlab/config/loader.py:365`)
- `parse_rate_to_bps()` (`src/netlab/config/loader.py:54`)
- `preserve_sudo_owner()` (`src/netlab/config/models.py:10`)
- `ensure_dirs()` (`src/netlab/config/models.py:38`)
- `topology_state_file()` (`src/netlab/config/models.py:35`)
- `build_ssh_argv()` (`src/netlab/runner/command.py:175`)
- `spawn()` (`src/netlab/runner/supervisor.py:42`)
- `wait()` (`src/netlab/runner/supervisor.py:113`)
- `stop()` (`src/netlab/runner/supervisor.py:127`)
- `stop_all()` (`src/netlab/runner/supervisor.py:143`)
- `is_job_alive()` (`src/netlab/runner/supervisor.py:147`)
- `read_pidfile()` (`src/netlab/runner/supervisor.py:232`)
- `is_pidfile_running()` (`src/netlab/runner/supervisor.py:242`)
- `stop_pidfile()` (`src/netlab/runner/supervisor.py:263`)
- `wait_port_listening()` (`src/netlab/runner/supervisor.py:303`)

### Internal / Static:
- `_deep_merge()` (`src/netlab/config/loader.py:85`) [internal]
- `_coerce_env_value()` (`src/netlab/config/loader.py:99`) [internal]
- `_apply_env_overrides()` (`src/netlab/config/loader.py:122`) [internal]
- `_apply_cli_overrides()` (`src/netlab/config/loader.py:141`) [internal]
- `_build_section()` (`src/netlab/config/loader.py:156`) [internal]
- `_validate_config()` (`src/netlab/config/loader.py:211`) [internal]
- `_use_password_auth()` (`src/netlab/runner/command.py:172`) [internal]
- `_cleanup_job_files()` (`src/netlab/runner/supervisor.py:167`) [internal]
- `_is_zombie()` (`src/netlab/runner/supervisor.py:180`) [internal]
- `_terminate_process_group()` (`src/netlab/runner/supervisor.py:193`) [internal]
