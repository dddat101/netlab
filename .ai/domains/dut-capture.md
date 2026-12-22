# Module: dut-capture

**Source paths:** `src/netlab/dut src/netlab/capture src/netlab/cli/main.py`
**Last updated:** 2026-12-23
**Overall Status:** `[VERIFIED]`

## 1. Core Execution Flows (Call Graph)
- `[VERIFIED]` **Multi-Platform DUT Adapter Resolution & Capability Checks** (`pytest tests/unit/test_dut_abstraction.py -v` -> 9 passed at `56ee6e3`):
  - `create_dut()` (`src/netlab/dut/adapters/registry.py:38`) normalizes `DutConfig.platform`, dispatches via `_REGISTRY` (`noop`, `manual`, `ssh-generic`, extensible via `register_dut_adapter()` at `src/netlab/dut/adapters/registry.py:30`), and uses `inspect.signature()` to forward optional `runner` and `supervisor` kwargs only when accepted. Unknown platforms raise `ConfigError`.
  - `NoopDutAdapter` (`src/netlab/dut/adapters/noop.py:76`) advertises empty `capabilities`; calling any facade method invokes `BaseDutAdapter.require()` (`src/netlab/dut/interface.py:161`) and fails with `NetlabError`.
  - `ManualDutAdapter` (`src/netlab/dut/adapters/manual.py:100`) advertises all `Capability` values (including `PROBE` and `FIRMWARE_UPGRADE`); every facade delegates to `prompt_operator()` (`src/netlab/dut/adapters/manual.py:118`), which checks `is_tty_fn()` (`_default_is_tty()` at `src/netlab/dut/adapters/manual.py:23`) and raises `ManualActionRequiredError` in non-TTY sessions.
- `[VERIFIED]` **Generic SSH DUT Operations (`ssh-generic`)** (`pytest tests/unit/test_dut_ssh_generic.py -v` -> 23 passed at `56ee6e3`):
  - `SshGenericDutAdapter` (`src/netlab/dut/adapters/ssh_generic.py:264`) advertises `{PROBE, TELEMETRY_DUMP, REBOOT, FIRMWARE_UPGRADE}` and scopes commands into `DutConfig.netns` (or per-request `netns`) via `_scope_for_netns()` (`src/netlab/dut/adapters/ssh_generic.py:304`) wrapping `NetnsRunner` + `SshTransport`.
  - `_probe()` (`src/netlab/dut/adapters/ssh_generic.py:311`) measures ICMP RTT via `ping` and runs `_build_probe_script()` (`src/netlab/dut/adapters/ssh_generic.py:112`) over `SshTransport.execute()`, returning `ProbeResult` (raising `DutConnectivityError` on SSH failure or missing `AUTH:OK`).
  - `_get_boot_state()` (`src/netlab/dut/adapters/ssh_generic.py:355`) executes `DutConfig.bootstate_cmd` and extracts `active_bank` / `sequence` via `_extract_regex()` (`src/netlab/dut/adapters/ssh_generic.py:84`).
  - `_collect_telemetry()` (`src/netlab/dut/adapters/ssh_generic.py:384`) gathers uptime, meminfo, and link summary via `_parse_telemetry_output()` (`src/netlab/dut/adapters/ssh_generic.py:168`) plus optional `boot_state`.
  - `_upgrade_firmware()` (`src/netlab/dut/adapters/ssh_generic.py:571`): validates templates/port/timeout/image via `_validate_upgrade_request()` (`src/netlab/dut/adapters/ssh_generic.py:551`), optionally transforms image via `_run_image_prepare()` (`src/netlab/dut/adapters/ssh_generic.py:464`), captures `pre_boot`, resolves source IP via `_resolve_source_ip()` (`src/netlab/dut/adapters/ssh_generic.py:508`), spawns ephemeral `python3 -m http.server` via `ProcessSupervisor.spawn()` + `wait_port_listening()`, downloads & verifies remote byte size via `_parse_remote_size()` (`src/netlab/dut/adapters/ssh_generic.py:98`), runs `flash_cmd_template` and verifies `flash_success_markers`, cleans up remote temp image and stops HTTP server before optional `_reboot_and_wait()` (`src/netlab/dut/adapters/ssh_generic.py:414`), and enforces bank switch (`post_boot.active_bank != pre_boot.active_bank`) unless `allow_same_bank=True` (raising `DutUpgradeError`). `finally` guarantees cleanup of remote temp file, HTTP server, and prepare temp dir; under `DryRunRunner`, zero filesystem/process side effects occur.
- `[VERIFIED]` **DUT CLI (`netlab dut probe|status|upgrade`)** (`pytest tests/unit/test_cli_dut.py -v` -> 7 passed at `56ee6e3`):
  - `_handle_dut_command()` (`src/netlab/cli/main.py:242`) enforces root privilege when an effective `netns` is non-empty and `not dry_run` (allowing `--host-net` or `--dry-run` non-root), dispatches `probe`, `status`, and `upgrade` (validating `http_port` in `1..65535`, finite `timeout`, and `timeout > 0` when `reboot`), and emits `schema_version: 1` JSON when `--json` is passed.
  - `_classify_dut_error()` (`src/netlab/cli/main.py:231`) maps `NetlabError` subclasses to JSON error `kind` and semantic exit codes: `ConfigError` -> `("config", 2)`, `PrivilegeError` -> `("privilege", 2)`, `DutConnectivityError` -> `("connectivity", 4)`, other `NetlabError` (e.g. `DutUpgradeError`) -> `("execution", 1)`.
  - `_dispatch()` (`src/netlab/cli/main.py:360`) silences `DryRunRunner` stdout logging when `--dry-run --json` is passed for `dut`, `wan`, or `cwmp`.
- `[VERIFIED]` **DUT SSH Transport (`exec` and `stdin-shell`):**
  - `SshTransport.execute()` (`src/netlab/dut/transport.py:142`) wraps `SshRunner` (`inner=runner`, passing `password` for `sshpass` auth when configured). When `ssh_mode == "stdin-shell"`, `_execute_stdin_shell()` (`src/netlab/dut/transport.py:86`) sends the script built by `_build_stdin_payload()` (`src/netlab/dut/transport.py:65`) (with optional `shell_escape_cmd`, default remote `PATH`, and `__NETLAB_START__`/`__NETLAB_EXIT__:`/`__NETLAB_END__` delimiters) over `input_text` with `ssh -T`, parses stdout/exit code, and raises `CommandError` (`65`) if the start marker is missing.
- `[VERIFIED]` **Synchronized Multi-Point Packet Capture** (`pytest tests/unit/test_capture_manager.py -v` -> 1 passed at `56ee6e3`):
  - `CaptureManager.start_capture()` (`src/netlab/capture/manager.py:93`) creates `output_dir` (with `preserve_sudo_owner()`), spawns `tcpdump --immediate-mode -U -n -s <snaplen> -i <iface> -w <stem>_<point>.pcap [bpf]` via `ProcessSupervisor.spawn()` per `CapturePoint`, and rolls back started jobs on error (raising `CaptureError`).
  - `CaptureManager.stop_capture()` (`src/netlab/capture/manager.py:160`) stops each `tcpdump` job and records `CaptureRecord`.
  - `CaptureManager.write_manifest()` (`src/netlab/capture/manager.py:190`) atomically writes `manifest.json` (`schema_version=1`, `0o644`, `preserve_sudo_owner`).

## 2. Data Structures & Memory Ownership
- `class Capability` (`src/netlab/dut/capabilities.py:8`): Enum (`WIFI_CONFIG`, `BAND_STEERING`, `QOS_POLICY`, `DIAGNOSTICS_API`, `TELEMETRY_DUMP`, `REBOOT`, `PROBE`, `FIRMWARE_UPGRADE`).
- `DutConfig` (`src/netlab/config/models.py:169`): Immutable SSH & firmware upgrade config (`platform`, `host`, `user`, `port`, `key_path`, `password`, `ssh_mode`, `shell_escape_cmd`, `netns`, `http_port`, `remote_tmp_dir`, `probe_tools`, `bootstate_cmd`, `bootstate_bank_regex`, `bootstate_seq_regex`, `flash_cmd_template`, `flash_success_markers`, `download_cmd_template`, `image_prepare_cmd`).
- Normalized DUT value objects (`src/netlab/dut/interface.py`): frozen dataclasses `StationInfo` (`src/netlab/dut/interface.py:15`), `RadioConfig` (`src/netlab/dut/interface.py:24`), `SsidConfig` (`src/netlab/dut/interface.py:33`), `ProbeResult` (`src/netlab/dut/interface.py:43`), `BootState` (`src/netlab/dut/interface.py:65`), `UpgradeRequest` (`src/netlab/dut/interface.py:79`), `UpgradeResult` (`src/netlab/dut/interface.py:89`).
- DUT exceptions (`src/netlab/exceptions.py`): `ManualActionRequiredError` (`src/netlab/exceptions.py:47`), `DutConnectivityError` (`src/netlab/exceptions.py:51`), `DutUpgradeError` (`src/netlab/exceptions.py:55`).
- `CapturePoint` (`src/netlab/capture/manager.py:32`), `ActiveCapturePoint` (`src/netlab/capture/manager.py:41`), `ActiveCapture` (`src/netlab/capture/manager.py:49`), `CaptureRecord` (`src/netlab/capture/manager.py:56`), `CaptureManager` (`src/netlab/capture/manager.py:73`).

## 3. Branching Points & Function Pointer Callbacks
- `DutControl` (`src/netlab/dut/interface.py:138`), `WifiFacade` (`src/netlab/dut/interface.py:110`), `SystemFacade` (`src/netlab/dut/interface.py:118`), `DiagnosticsFacade` (`src/netlab/dut/interface.py:130`).
- `DutTransport` (`src/netlab/dut/transport.py:32`): `NullTransport` (`src/netlab/dut/transport.py:40`) vs `SshTransport` (`src/netlab/dut/transport.py:50`).
- `ManualDutAdapter.__init__()` (`src/netlab/dut/adapters/manual.py:106`): Injectable `input_fn` and `is_tty_fn`.
- `SshGenericDutAdapter.__init__()` (`src/netlab/dut/adapters/ssh_generic.py:277`): Injectable `runner`, `supervisor`, `state_dir`, `sleep_fn`, `monotonic_fn`.
- `register_dut_adapter()` (`src/netlab/dut/adapters/registry.py:30`): Runtime plugin registry for platform adapters.

## 4. Symbol Coordinates
### Public API:
- `create_dut()` (`src/netlab/dut/adapters/registry.py:38`)
- `register_dut_adapter()` (`src/netlab/dut/adapters/registry.py:30`)
- `SshGenericDutAdapter` (`src/netlab/dut/adapters/ssh_generic.py:264`)
- `ManualDutAdapter` (`src/netlab/dut/adapters/manual.py:100`)
- `NoopDutAdapter` (`src/netlab/dut/adapters/noop.py:76`)
- `BaseDutAdapter.supports()` (`src/netlab/dut/interface.py:158`)
- `BaseDutAdapter.require()` (`src/netlab/dut/interface.py:161`)
- `ManualDutAdapter.prompt_operator()` (`src/netlab/dut/adapters/manual.py:118`)
- `SshTransport.execute()` (`src/netlab/dut/transport.py:142`)
- `CaptureManager.start_capture()` (`src/netlab/capture/manager.py:93`)
- `CaptureManager.stop_capture()` (`src/netlab/capture/manager.py:160`)
- `CaptureManager.write_manifest()` (`src/netlab/capture/manager.py:190`)
- `CaptureRecord.to_dict()` (`src/netlab/capture/manager.py:63`)

### Internal / Static:
- `_handle_dut_command()` (`src/netlab/cli/main.py:242`) [internal]
- `_classify_dut_error()` (`src/netlab/cli/main.py:231`) [internal]
- `_build_stdin_payload()` (`src/netlab/dut/transport.py:65`) [internal]
- `_execute_stdin_shell()` (`src/netlab/dut/transport.py:86`) [internal]
- `_SshGenericSystemFacade` (`src/netlab/dut/adapters/ssh_generic.py:239`) [internal]
- `_is_connectivity_failure()` (`src/netlab/dut/adapters/ssh_generic.py:54`) [internal]
- `_build_probe_script()` (`src/netlab/dut/adapters/ssh_generic.py:112`) [internal]
- `_parse_probe_output()` (`src/netlab/dut/adapters/ssh_generic.py:138`) [internal]
- `_parse_telemetry_output()` (`src/netlab/dut/adapters/ssh_generic.py:168`) [internal]
- `_default_is_tty()` (`src/netlab/dut/adapters/manual.py:23`) [internal]
- `_sanitize_token()` (`src/netlab/capture/manager.py:26`) [internal]
- `_utc_now_iso()` (`src/netlab/capture/manager.py:22`) [internal]
