# Module: scenarios-plugin

**Source paths:** `src/netlab/pytest_plugin.py tests/scenarios/test_wire_rate.py`
**Last updated:** 2026-12-23
**Overall Status:** `[VERIFIED]`

## 1. Core Execution Flows (Call Graph)
- `[VERIFIED]` **Pytest Option Registration, Config Overrides & Decoupled Artifact Dir** (`pytest tests/unit/test_pytest_plugin.py -v` -> 12 passed, `test_cwmp_cli_and_plugin.py` -> 4 passed at `56ee6e3`):
  - `pytest_addoption()` (`src/netlab/pytest_plugin.py:37`) registers all 17 options: `--profile`, `--auto-setup`, `--work-dir`, `--artifact-dir`, `--bitrate`, `--duration`, `--omit`, `--unicast-mode`, `--engine`, `--remote`, `--remote-dev`, `--snaplen`, `--no-capture`, `--dry-run`, `--strict-warnings`, `--netlab-log`, and `--cwmp-backend`.
  - `pytest_configure()` (`src/netlab/pytest_plugin.py:99`) and `pytest_unconfigure()` (`src/netlab/pytest_plugin.py:118`) manage `--netlab-log` `TeeSession` capture of terminal output.
  - `lab_config()` (`src/netlab/pytest_plugin.py:262`) merges options via `build_cli_overrides()` (`src/netlab/pytest_plugin.py:128`, including `--cwmp-backend` -> `cwmp.backend`) into `load_lab_config()`.
  - `resolve_run_artifact_dir()` (`src/netlab/pytest_plugin.py:336`) resolves `--artifact-dir` directly to `Path(artifact_dir_opt)` without altering `--work-dir` (so `state/topology.json` remains in `lab_config.paths.state_dir`), or falls back to `<work_dir>/artifacts/run_<UTC_stamp>` with `lab_config.paths.ensure_dirs()`. Creates directories with `preserve_sudo_owner()` only when `not dry_run` (zero directories created under `--dry-run`).
- `[VERIFIED]` **Topology Lifecycle Guard vs `--auto-setup`** (`pytest tests/unit/test_pytest_plugin.py -v` -> 12 passed at `56ee6e3`):
  - `lab_topology()` (`src/netlab/pytest_plugin.py:295`) enforces root check when `not dry_run` (raising `PrivilegeError` via clean `pytest.fail(..., pytrace=False)`) and delegates to `managed_topology_session()` (`src/netlab/pytest_plugin.py:226`).
  - Default (`auto_setup=False`): calls `validate_existing_topology()` (`src/netlab/pytest_plugin.py:168`), verifying `state/topology.json` is active, mode matches `--profile`, and mode-required namespaces (`coex`: `[pc, pc2]`; `physical`: `[wan, pc, stb]`; `virtual`: `[wan, dut, pc, stb]`) exist via `_list_existing_netns()` (`src/netlab/pytest_plugin.py:152`). Never creates or tears down namespaces.
  - Opt-in (`auto_setup=True`): instantiates `TopologyManager` (including `WanServiceManager`, `WanInternetManager`, `LanDhcpManager`, and `CwmpServiceManager`) via `_default_topology_manager()` (`src/netlab/pytest_plugin.py:205`), runs `setup()`, and guarantees `cleanup()` in `finally`.
- `[STATIC]` **Wire-Rate Scenarios (`TC-WR-01` & `TC-WR-02`):**
  - `test_tc_wr_01_bidirectional_unicast_wire_rate()` (`tests/scenarios/test_wire_rate.py:215`): calls `_tune_socket_buffers()` (`tests/scenarios/test_wire_rate.py:53`), resolves engine via `_resolve_unicast_engine()` (`tests/scenarios/test_wire_rate.py:60`), starts multi-point captures (`ns-wan`, `ns-pc` unless `--remote`), runs `Iperf3Runner` or `_run_python_unicast_bidirectional()` (`tests/scenarios/test_wire_rate.py:75`), evaluates via `evaluate_unicast_bidirectional()`, writes atomic `scorecard.json` under `run_artifact_dir`, prints Terminal Card, and enforces verdict via `assert_scorecard_verdict()` (`src/netlab/pytest_plugin.py:248`).
  - `test_tc_wr_02_multicast_forwarding()` (`tests/scenarios/test_wire_rate.py:309`): starts captures (`ns-wan`, `ns-stb`), spawns `netlab.traffic.mcast_forwarder` inside `ns-dut` when present (`virtual` mode), resolves live IPv4 on `ns-stb` via `_resolve_ns_ipv4()` (`tests/scenarios/test_wire_rate.py:35`), spawns `udp_engine mcast-recv` in `ns-stb`, runs `udp_engine mcast-send` in `ns-wan` with `PYTHONPATH` from `_python_child_env()` (`tests/scenarios/test_wire_rate.py:30`), evaluates via `evaluate_multicast()`, and tears down all background jobs & captures in `finally`.
  - Live `virtual`/`physical` E2E execution of `test_wire_rate.py`, `--engine python` behind hardware NAT, and `--remote` SSH client were not re-run at `56ee6e3`. (See `.ai/domains/cwmp.md` for `test_cwmp_protocol.py` / `test_cwmp_live_dut.py`.)

## 2. Data Structures & Memory Ownership
- Session-scoped fixtures (`src/netlab/pytest_plugin.py`):
  - `command_runner()` (`src/netlab/pytest_plugin.py:281`): `DryRunRunner` when `--dry-run`, else `LocalRunner`.
  - `process_supervisor()` (`src/netlab/pytest_plugin.py:286`): Context-managed; automatically reaps any leaked child processes at session end.
  - `run_artifact_dir()` (`src/netlab/pytest_plugin.py:357`): Delegates to `resolve_run_artifact_dir()` with `--artifact-dir` option, writing Scorecards directly there (or `artifacts/run_<UTC>/`) with `preserve_sudo_owner()` (skipped under `--dry-run`).
  - `capture_manager()` (`src/netlab/pytest_plugin.py:368`): Writes `<run_artifact_dir>/captures/manifest.json` on session teardown when `capture.enabled and not dry_run`.
  - `dut_control()` (`src/netlab/pytest_plugin.py:324`): Instantiates `DutControl` via `create_dut(lab_config.dut, runner=command_runner, supervisor=process_supervisor)`.
  - `cwmp_manager()` (`src/netlab/pytest_plugin.py:387`): Instantiates `CwmpServiceManager` with `NetlinkCli(command_runner)`.
  - `cwmp_nbi()` (`src/netlab/pytest_plugin.py:396`): Instantiates `GenieAcsNbiClient` targeting `http://127.0.0.1:<genieacs_nbi_port>`.

## 3. Branching Points & Function Pointer Callbacks
- `@pytest.fixture(scope="session")` injection points (`src/netlab/pytest_plugin.py:262-396`), auto-loaded by `tests/conftest.py`.
- `managed_topology_session()` (`src/netlab/pytest_plugin.py:226`): Accepts optional `manager_factory` callback for offline unit testing.
- `assert_scorecard_verdict()` (`src/netlab/pytest_plugin.py:248`): Maps `Verdict.PASS` -> pass, `Verdict.WARN` -> `UserWarning` (or `pytest.fail` with `--strict-warnings`), `FAIL`/`INVALID`/`INCONCLUSIVE` -> `pytest.fail`.

## 4. Symbol Coordinates
### Public API:
- `pytest_addoption()` (`src/netlab/pytest_plugin.py:37`)
- `pytest_configure()` (`src/netlab/pytest_plugin.py:99`)
- `pytest_unconfigure()` (`src/netlab/pytest_plugin.py:118`)
- `build_cli_overrides()` (`src/netlab/pytest_plugin.py:128`)
- `validate_existing_topology()` (`src/netlab/pytest_plugin.py:168`)
- `managed_topology_session()` (`src/netlab/pytest_plugin.py:226`)
- `assert_scorecard_verdict()` (`src/netlab/pytest_plugin.py:248`)
- `lab_config()` (`src/netlab/pytest_plugin.py:262`)
- `strict_warnings()` (`src/netlab/pytest_plugin.py:271`)
- `dry_run()` (`src/netlab/pytest_plugin.py:276`)
- `command_runner()` (`src/netlab/pytest_plugin.py:281`)
- `process_supervisor()` (`src/netlab/pytest_plugin.py:286`)
- `lab_topology()` (`src/netlab/pytest_plugin.py:295`)
- `dut_control()` (`src/netlab/pytest_plugin.py:324`)
- `resolve_run_artifact_dir()` (`src/netlab/pytest_plugin.py:336`)
- `run_artifact_dir()` (`src/netlab/pytest_plugin.py:357`)
- `capture_manager()` (`src/netlab/pytest_plugin.py:368`)
- `cwmp_manager()` (`src/netlab/pytest_plugin.py:387`)
- `cwmp_nbi()` (`src/netlab/pytest_plugin.py:396`)
- `test_tc_wr_01_bidirectional_unicast_wire_rate()` (`tests/scenarios/test_wire_rate.py:215`) [test_case]
- `test_tc_wr_02_multicast_forwarding()` (`tests/scenarios/test_wire_rate.py:309`) [test_case]

### Internal / Static:
- `_list_existing_netns()` (`src/netlab/pytest_plugin.py:152`) [internal]
- `_default_topology_manager()` (`src/netlab/pytest_plugin.py:205`) [internal]
- `_python_child_env()` (`tests/scenarios/test_wire_rate.py:30`) [internal]
- `_resolve_ns_ipv4()` (`tests/scenarios/test_wire_rate.py:35`) [internal]
- `_tune_socket_buffers()` (`tests/scenarios/test_wire_rate.py:53`) [internal]
- `_resolve_unicast_engine()` (`tests/scenarios/test_wire_rate.py:60`) [internal]
- `_run_python_unicast_bidirectional()` (`tests/scenarios/test_wire_rate.py:75`) [internal]
