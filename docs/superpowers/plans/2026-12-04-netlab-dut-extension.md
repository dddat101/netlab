# Netlab DUT Operations & Pytest Artifact Extension Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Extend `netlab` with vendor-neutral DUT `probe`, `status`, and dual-bank `upgrade` capabilities (via a config-driven `ssh-generic` adapter and `netlab dut` CLI with structured `--json` error/exit contracts) plus a deterministic `--artifact-dir` option in `pytest_plugin.py` for external orchestrators such as `devflow`.

**Architecture:** Extend existing `netlab.dut` protocols (`Capability`, `SystemFacade`, `DutConfig`) and `netlab.exceptions` without breaking layering or backward compatibility. Implement `SshGenericDutAdapter` over `SshTransport`, `NetnsRunner`, and `ProcessSupervisor` (for ephemeral HTTP firmware serving with guaranteed cleanup), expose it through `netlab dut probe|status|upgrade`, and add `--artifact-dir` to `src/netlab/pytest_plugin.py` decoupled from `--work-dir`.

**Tech Stack:** Python `>= 3.10`, stdlib (`argparse`, `json`, `re`, `tempfile`, `subprocess`, `shlex`), `pyyaml>=6.0`, `pytest>=8.0`.

**Spec:** `docs/superpowers/specs/2026-12-04-devflow-and-netlab-dut-design.md` (Sections 3, 6, 7, 8)

## Global Constraints

- Python `>= 3.10`; runtime dependencies strictly limited to stdlib + `pyyaml>=6.0` + `pytest>=8.0` + Linux networking binaries (no `rich` or extra packages).
- Strict one-way imports per `.ai/conventions.md`: `exceptions` and `config` are leaf layers; `dut` consumes only `config`, `runner`, and `exceptions`; `cli` and `pytest_plugin` are thin orchestration layers.
- All config and value models are `@dataclass(frozen=True)`; all JSON outputs carry `"schema_version": 1`.
- All OS and remote commands flow through `CommandRunner` (`LocalRunner`, `NetnsRunner`, `SshRunner`, `DryRunRunner`, `FakeCommandRunner`); zero side effects under `--dry-run`.
- 100% ASCII/English and strictly vendor-neutral across all code, comments, configs, tests, and commits (no vendor names, model IDs, host IPs, or credentials).
- All unit tests under `tests/unit/` must run 100% offline and non-root.

## Review Focus

1. **Same-bank rollback after reboot:** When `bootstate_cmd` is configured, `reboot=True`, and `pre_boot.active_bank == post_boot.active_bank`, `upgrade_firmware()` must raise `DutUpgradeError` unless `allow_same_bank=True` (pinned in Task 2).
2. **Ephemeral HTTP server & temp dir cleanup on mid-upgrade failure or interrupt:** Transfer size mismatch, flash failure, or `KeyboardInterrupt` must always stop the supervised HTTP server, remove remote temp image, and delete local `image_prepare_cmd` temp directory (pinned in Task 2).
3. **Non-root `--netns` privilege rejection vs `--host-net` non-root allowance:** `netlab dut ... --netns ns-pc` must fail fast with `PrivilegeError` (exit code `2`, structured JSON error when `--json`) when non-root and not `--dry-run`, while `--host-net` executes non-root (pinned in Task 3).
4. **Structured `--json` error stdout purity:** When `netlab dut ... --json` fails (`ConfigError`, `PrivilegeError`, `DutConnectivityError`, `DutUpgradeError`), `stdout` must contain exactly one valid JSON document (`schema_version: 1`, `ok: false`, `error.kind`, `error.message`) with semantic exit code (`1`, `2`, or `4`) (pinned in Task 3).
5. **`--artifact-dir` decoupled from `--work-dir`:** Passing `--artifact-dir` to `pytest` must still validate `state/topology.json` inside `--work-dir` while writing `Scorecard` JSON and `captures/manifest.json` directly into `--artifact-dir` with `preserve_sudo_owner()` (pinned in Task 4).

---

## File Structure

- Modify: `src/netlab/exceptions.py` — add `DutConnectivityError` and `DutUpgradeError`.
- Modify: `src/netlab/dut/capabilities.py` — add `PROBE` and `FIRMWARE_UPGRADE`.
- Modify: `src/netlab/dut/interface.py` — add `ProbeResult`, `BootState`, `UpgradeRequest`, `UpgradeResult` frozen dataclasses and extend `SystemFacade`.
- Modify: `src/netlab/config/models.py` — add optional vendor-neutral DUT operation fields to `DutConfig`.
- Modify: `src/netlab/dut/adapters/noop.py` — implement `probe()`, `get_boot_state()`, `upgrade_firmware()` delegating to `require()`.
- Modify: `src/netlab/dut/adapters/manual.py` — implement `probe()`, `get_boot_state()`, `upgrade_firmware()` via non-TTY-safe `prompt_operator()`.
- Create: `src/netlab/dut/adapters/ssh_generic.py` — vendor-neutral `SshGenericDutAdapter` implementing `PROBE`, `TELEMETRY_DUMP`, `REBOOT`, `FIRMWARE_UPGRADE`.
- Modify: `src/netlab/dut/adapters/registry.py` — register `"ssh-generic"` adapter factory accepting optional `runner` and `supervisor` injection.
- Modify: `src/netlab/dut/adapters/__init__.py` & `src/netlab/dut/__init__.py` — export new models and `SshGenericDutAdapter`.
- Modify: `src/netlab/cli/main.py` — add `netlab dut probe|status|upgrade` subcommands, privilege checks, and structured `--json` error/exit-code handling.
- Modify: `src/netlab/pytest_plugin.py` — add `--artifact-dir` option wired into `run_artifact_dir`.
- Create: `tests/unit/test_dut_ssh_generic.py`, `tests/unit/test_cli_dut.py`.
- Modify: `tests/unit/test_dut_abstraction.py`, `tests/unit/test_pytest_plugin.py`.

---

### Task 1: DUT Exceptions, Capabilities, Models, `DutConfig`, and `Noop`/`Manual` Updates

**Files:**
- Modify: `src/netlab/exceptions.py:1-48`
- Modify: `src/netlab/dut/capabilities.py:1-16`
- Modify: `src/netlab/dut/interface.py:1-90`
- Modify: `src/netlab/config/models.py:158-166`
- Modify: `src/netlab/dut/adapters/noop.py:26-37`
- Modify: `src/netlab/dut/adapters/manual.py:42-55`
- Modify: `src/netlab/dut/__init__.py:1-34`
- Test: `tests/unit/test_dut_abstraction.py`

**Interfaces:**
- Consumes: existing `NetlabError`, `BaseDutAdapter`, `ManualDutAdapter.prompt_operator()`.
- Produces:
  - `DutConnectivityError(NetlabError)`, `DutUpgradeError(NetlabError)` in `src/netlab/exceptions.py`.
  - `Capability.PROBE`, `Capability.FIRMWARE_UPGRADE` in `src/netlab/dut/capabilities.py`.
  - Frozen dataclasses in `src/netlab/dut/interface.py`:
    - `ProbeResult(reachable: bool, rtt_ms: float | None, hostname: str, os_name: str, uname: str, tools_available: tuple[str, ...], tools_missing: tuple[str, ...])` with `.to_dict() -> dict[str, Any]`
    - `BootState(active_bank: str, sequence: str, raw_output: str = "")` with `.to_dict() -> dict[str, Any]`
    - `UpgradeRequest(image_path: Path, http_port: int = 8088, reboot: bool = True, reboot_timeout_s: float = 180.0, netns: str | None = None, allow_same_bank: bool = False)`
    - `UpgradeResult(image_name: str, image_bytes: int, pre_boot: BootState | None, post_boot: BootState | None, bank_switched: bool | None, rebooted: bool, reboot_recovery_s: float | None)` with `.to_dict() -> dict[str, Any]`
  - Extended `SystemFacade` protocol methods: `probe() -> ProbeResult`, `get_boot_state() -> BootState`, `upgrade_firmware(request: UpgradeRequest) -> UpgradeResult`.
  - Extended `DutConfig` fields: `netns`, `http_port`, `remote_tmp_dir`, `probe_tools`, `bootstate_cmd`, `bootstate_bank_regex`, `bootstate_seq_regex`, `flash_cmd_template`, `flash_success_markers`, `download_cmd_template`, `image_prepare_cmd`.

- [ ] **Step 1: Write failing tests in `tests/unit/test_dut_abstraction.py`**

Add tests asserting:
```python
def test_noop_adapter_rejects_probe_and_firmware_upgrade(tmp_path: Path) -> None:
    dut = create_dut(DutConfig(platform="noop"))
    assert not dut.supports(Capability.PROBE)
    assert not dut.supports(Capability.FIRMWARE_UPGRADE)
    with pytest.raises(NetlabError, match="PROBE"):
        dut.system.probe()
    with pytest.raises(NetlabError, match="FIRMWARE_UPGRADE"):
        dut.system.upgrade_firmware(UpgradeRequest(image_path=tmp_path / "fw.img"))

def test_manual_adapter_guards_non_tty_on_probe_and_upgrade(tmp_path: Path) -> None:
    dut = ManualDutAdapter(is_tty_fn=lambda: False)
    assert dut.supports(Capability.PROBE)
    assert dut.supports(Capability.FIRMWARE_UPGRADE)
    with pytest.raises(ManualActionRequiredError):
        dut.system.probe()
    with pytest.raises(ManualActionRequiredError):
        dut.system.upgrade_firmware(UpgradeRequest(image_path=tmp_path / "fw.img"))

def test_dut_config_accepts_new_optional_fields_via_loader(tmp_path: Path) -> None:
    cfg = load_lab_config("virtual", work_dir=tmp_path, cli_overrides={"dut.netns": "ns-pc", "dut.http_port": 8099})
    assert cfg.dut.netns == "ns-pc"
    assert cfg.dut.http_port == 8099
    assert cfg.dut.probe_tools == ("curl", "ip", "ss", "ping")
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/unit/test_dut_abstraction.py -v`
Expected: FAIL (`ImportError` / `AttributeError` for `Capability.PROBE`, `UpgradeRequest`, `dut.netns`).

- [ ] **Step 3: Implement exceptions, capabilities, models, `DutConfig` fields, and `Noop`/`Manual` facade methods**

1. Add `DutConnectivityError(NetlabError)` and `DutUpgradeError(NetlabError)` to `src/netlab/exceptions.py`.
2. Add `PROBE = "PROBE"` and `FIRMWARE_UPGRADE = "FIRMWARE_UPGRADE"` to `src/netlab/dut/capabilities.py`.
3. Add `ProbeResult`, `BootState`, `UpgradeRequest`, `UpgradeResult` (frozen dataclasses with `.to_dict()`) and `SystemFacade` methods (`probe`, `get_boot_state`, `upgrade_firmware`) in `src/netlab/dut/interface.py`, and re-export from `src/netlab/dut/__init__.py`.
4. Add the 11 defaulted fields from Spec Section 6.2 to `DutConfig` in `src/netlab/config/models.py`.
5. Implement `probe()`, `get_boot_state()`, `upgrade_firmware()` in `_NoopSystemFacade` (calling `self._adapter.require(...)`) and `_ManualSystemFacade` (calling `self._adapter.prompt_operator(...)`).

- [ ] **Step 4: Run unit tests to verify they pass**

Run: `pytest tests/unit/test_dut_abstraction.py tests/unit/test_config_loader.py -v`
Expected: PASS (all existing + new tests green).

- [ ] **Step 5: Commit**

```bash
git add src/netlab/exceptions.py src/netlab/dut/capabilities.py src/netlab/dut/interface.py src/netlab/dut/__init__.py src/netlab/dut/adapters/noop.py src/netlab/dut/adapters/manual.py src/netlab/config/models.py tests/unit/test_dut_abstraction.py
git commit -m "feat(dut): add probe and firmware upgrade capabilities, models, and config fields"
```

---

### Task 2: Vendor-Neutral `SshGenericDutAdapter` (`ssh-generic`)

**Files:**
- Create: `src/netlab/dut/adapters/ssh_generic.py`
- Modify: `src/netlab/dut/adapters/registry.py:1-37`
- Modify: `src/netlab/dut/adapters/__init__.py`
- Modify: `src/netlab/dut/__init__.py`
- Test: `tests/unit/test_dut_ssh_generic.py`

**Interfaces:**
- Consumes: `DutConfig`, `Capability`, `ProbeResult`, `BootState`, `UpgradeRequest`, `UpgradeResult`, `SshTransport`, `CommandRunner`, `NetnsRunner`, `DryRunRunner`, `ProcessSupervisor`, `DutConnectivityError`, `DutUpgradeError`, `ConfigError`.
- Produces:
  - `class SshGenericDutAdapter(BaseDutAdapter)`:
    - `__init__(self, config: DutConfig, *, runner: CommandRunner | None = None, supervisor: ProcessSupervisor | None = None, state_dir: Path | None = None, sleep_fn: Callable[[float], None] = time.sleep, monotonic_fn: Callable[[], float] = time.monotonic)`
    - `platform = "ssh-generic"`
    - `capabilities = frozenset({Capability.PROBE, Capability.TELEMETRY_DUMP, Capability.REBOOT, Capability.FIRMWARE_UPGRADE})`
    - `system.probe() -> ProbeResult`
    - `system.collect_telemetry() -> dict[str, Any]`
    - `system.get_boot_state() -> BootState`
    - `system.reboot(*, wait_ready_s: float = 0.0) -> None`
    - `system.upgrade_firmware(request: UpgradeRequest) -> UpgradeResult`
  - Updated `create_dut(config: DutConfig, *, runner: CommandRunner | None = None, supervisor: ProcessSupervisor | None = None) -> DutControl` supporting `"ssh-generic"` while preserving backward compatibility for existing 1-arg calls `create_dut(config)`.

- [ ] **Step 1: Write failing tests in `tests/unit/test_dut_ssh_generic.py`**

Using `FakeCommandRunner` and a lightweight `_FakeSupervisor` stub (recording `spawn`, `wait_port_listening`, `stop` calls without spawning real OS processes) plus injectable `sleep_fn`/`monotonic_fn`, write tests covering:
1. `test_probe_parses_ping_ssh_and_tool_availability`: asserts `ProbeResult(reachable=True, rtt_ms=1.23, hostname="gw-dut", os_name="Linux", tools_available=("curl", "ip"), tools_missing=("ss",))` and verifies `ip netns exec ns-pc` wrapping when `config.netns == "ns-pc"`.
2. `test_probe_raises_dut_connectivity_error_on_ssh_failure`: SSH exits `255` -> raises `DutConnectivityError`.
3. `test_get_boot_state_parses_configured_regexes`: parses `active_bank="A"` and `sequence="10"`; returns `BootState("unknown", "unknown", "")` when `bootstate_cmd` is empty.
4. `test_upgrade_happy_path_switches_bank_and_cleans_up_http_server`: verifies full sequence (pre-bootstate `A`, route-derived host IP `192.168.1.10`, supervisor `spawn` of `python3 -m http.server`, `wait_port_listening`, `curl` download, remote `stat -c %s` byte verification, `flash_cmd_template` + marker check, remote `rm -f`, supervisor `stop`, reboot + poll ping/SSH, post-bootstate `B`, `bank_switched=True`).
5. `test_upgrade_hard_fails_when_bank_does_not_switch_unless_allowed`: Review Focus #1 — `pre_boot.active_bank == post_boot.active_bank == "A"` raises `DutUpgradeError`; re-running with `allow_same_bank=True` returns `UpgradeResult(..., bank_switched=False)`.
6. `test_upgrade_cleans_up_http_server_and_prepare_tmpdir_on_size_mismatch_or_interrupt`: Review Focus #2 — simulates remote byte mismatch AND simulates `KeyboardInterrupt` during flash; asserts `supervisor.stop()` was called, remote temp file removed, and local `image_prepare_cmd` temp directory deleted.
7. `test_upgrade_runs_image_prepare_cmd_and_fails_if_output_missing`: verifies `{input}` and `{output}` substitution; fails with `DutUpgradeError` if hook exits `0` without creating `{output}`.
8. `test_upgrade_no_reboot_skips_reboot_and_polling`: asserts `rebooted=False`, `bank_switched=None`, and no reboot command executed.
9. `test_upgrade_reboot_timeout_raises_dut_connectivity_error`: advances fake clock past `reboot_timeout_s` -> raises `DutConnectivityError`.
10. `test_upgrade_dry_run_has_zero_side_effects`: uses `DryRunRunner()` -> returns synthetic `UpgradeResult` with zero temp files left behind and zero real processes spawned.

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/unit/test_dut_ssh_generic.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'netlab.dut.adapters.ssh_generic'`).

- [ ] **Step 3: Implement `SshGenericDutAdapter` and wire `create_dut` registry**

Create `src/netlab/dut/adapters/ssh_generic.py`:
- Build transport over `NetnsRunner(effective_netns, runner)` when `effective_netns` is non-empty, else `runner` directly.
- Implement `probe()` (best-effort `ping -c 1 -W 2` for RTT + single remote POSIX sh snippet outputting `AUTH:OK`, `HOSTNAME:`, `UNAME:`, `OS_NAME:`, and `TOOL:<name>:AVAILABLE|MISSING`), `collect_telemetry()` (uptime, `/proc/meminfo` summary, `ip -br link`, optional `boot_state`), `get_boot_state()`, `reboot()`, and `upgrade_firmware(request)`.
- Enforce `try/finally` around both `image_prepare_cmd` temporary directory (`tempfile.TemporaryDirectory`) and ephemeral HTTP server (`supervisor.spawn` -> `supervisor.stop`), plus remote temp file deletion.
- Validate `flash_cmd_template` is non-empty before flashing (raise `ConfigError` otherwise).
- Register `"ssh-generic"` in `src/netlab/dut/adapters/registry.py`, updating `create_dut()` to forward optional `runner` and `supervisor` kwargs to factories that accept them (preserving 1-arg custom factory compatibility via `inspect.signature` or wrapper).

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/unit/test_dut_ssh_generic.py tests/unit/test_dut_abstraction.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/netlab/dut/adapters/ssh_generic.py src/netlab/dut/adapters/registry.py src/netlab/dut/adapters/__init__.py src/netlab/dut/__init__.py tests/unit/test_dut_ssh_generic.py
git commit -m "feat(dut): add vendor-neutral ssh-generic adapter with probe and dual-bank upgrade"
```

---

### Task 3: `netlab dut` CLI Subcommands & Structured `--json` Error Contract

**Files:**
- Modify: `src/netlab/cli/main.py:27-225`
- Test: `tests/unit/test_cli_dut.py`

**Interfaces:**
- Consumes: `load_lab_config`, `create_dut`, `UpgradeRequest`, `DutConnectivityError`, `DutUpgradeError`, `ConfigError`, `PrivilegeError`, `NetlabError`, `ProcessSupervisor`.
- Produces:
  - CLI subcommands:
    - `netlab dut probe [--netns <ns> | --host-net] [--dry-run] [--json]`
    - `netlab dut status [--netns <ns> | --host-net] [--dry-run] [--json]`
    - `netlab dut upgrade <image> [--netns <ns> | --host-net] [--port <p>] [--no-reboot] [--allow-same-bank] [--timeout <s>] [--dry-run] [--json]`
  - JSON payloads (all with `"schema_version": 1`):
    - Probe success: `{"schema_version": 1, "ok": true, "probe": {...}, "boot_state": {...}}`
    - Status success: `{"schema_version": 1, "ok": true, "telemetry": {...}, "boot_state": {...}}`
    - Upgrade success: `{"schema_version": 1, "ok": true, "upgrade": {...}}`
    - Error (`--json` on any `netlab dut` failure): `{"schema_version": 1, "ok": false, "error": {"kind": "config|privilege|connectivity|execution", "message": "..."}}`
  - Semantic exit codes for `netlab dut`: `0` success, `1` execution/upgrade failure, `2` config/privilege error, `4` connectivity/auth error.

- [ ] **Step 1: Write failing tests in `tests/unit/test_cli_dut.py`**

Using monkeypatched `create_dut`, `os.geteuid`, and `capsys`:
1. `test_dut_probe_json_success_emits_schema_v1_payload`: asserts exit code `0`, `json.loads(out)` has `schema_version == 1`, `ok is True`, `probe`, `boot_state`.
2. `test_dut_status_json_success_emits_telemetry_and_boot_state`: asserts exit code `0` and structured payload.
3. `test_dut_upgrade_json_success_forwards_flags_and_emits_upgrade_result`: verifies `--port`, `--no-reboot`, `--allow-same-bank`, `--timeout`, `--host-net` forwarding and `schema_version == 1`.
4. `test_dut_netns_requires_root_unless_dry_run_and_host_net_allows_non_root`: Review Focus #3 — non-root with `--netns ns-pc --json` exits `2` with `error.kind == "privilege"` on stdout; `--host-net --json` succeeds non-root; `--netns ns-pc --dry-run --json` succeeds non-root.
5. `test_dut_json_error_mapping_for_config_connectivity_and_upgrade_errors`: Review Focus #4 — asserts `ConfigError -> exit 2, kind="config"`, `DutConnectivityError -> exit 4, kind="connectivity"`, `DutUpgradeError -> exit 1, kind="execution"`, and `stderr == ""` when `--json` is active.

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/unit/test_cli_dut.py -v`
Expected: FAIL (`invalid choice: 'dut'`).

- [ ] **Step 3: Implement `netlab dut` subparser, dispatcher, privilege check, and JSON error helper in `src/netlab/cli/main.py`**

Add helper `_classify_dut_error(exc: NetlabError) -> tuple[str, int]` and `_handle_dut_command(...)` in `src/netlab/cli/main.py`:
- Resolve `effective_netns`: `--host-net` -> `""`, `--netns <ns>` -> `<ns>`, otherwise `cfg.dut.netns`.
- If `effective_netns` is non-empty and not `dry_run` and `os.geteuid() != 0`, raise `PrivilegeError(...)`.
- Apply `dut.netns` override when instantiating `create_dut(...)` with `runner` and `supervisor`.
- On `NetlabError` during `args.command == "dut"`: when `args.as_json` is true, emit single JSON error payload to `stdout` and return mapped exit code (`1`/`2`/`4`); otherwise print error to `stderr` and return mapped exit code.

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/unit/test_cli_dut.py tests/unit/test_cli.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/netlab/cli/main.py tests/unit/test_cli_dut.py
git commit -m "feat(cli): add netlab dut probe, status, and upgrade subcommands with JSON error contract"
```

---

### Task 4: Pytest `--artifact-dir` Option, Full Suite Verification, and `.ai/` Update

**Files:**
- Modify: `src/netlab/pytest_plugin.py:35-85,302-329`
- Modify: `tests/unit/test_pytest_plugin.py`
- Modify: `.ai/domains/dut-capture.md` (document new `SshGenericDutAdapter` & `netlab dut` symbols)
- Modify: `.ai/domains/scenarios-plugin.md` (document `--artifact-dir` option)

**Interfaces:**
- Consumes: `preserve_sudo_owner`, `LabConfig`, `validate_existing_topology`.
- Produces:
  - Pytest CLI option `--artifact-dir <PATH>` in `src/netlab/pytest_plugin.py` overriding `run_artifact_dir` independently of `--work-dir`.

- [ ] **Step 1: Write failing tests in `tests/unit/test_pytest_plugin.py`**

Add tests for Review Focus #5:
1. `test_resolve_artifact_dir_uses_explicit_option_without_changing_work_dir`: asserts `resolve_run_artifact_dir(cfg, artifact_dir_opt=str(custom_dir), dry_run=False)` creates `custom_dir` directly while `cfg.paths.topology_state_file` remains inside `cfg.paths.work_dir`.
2. `test_resolve_artifact_dir_falls_back_to_timestamped_work_dir_subdir`: asserts `artifact_dir_opt=None` preserves `<work_dir>/artifacts/run_<UTC_stamp>` and `--dry-run` creates no directory.

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/unit/test_pytest_plugin.py -v`
Expected: FAIL (`ImportError: cannot import name 'resolve_run_artifact_dir'`).

- [ ] **Step 3: Implement `--artifact-dir` and `resolve_run_artifact_dir()` in `src/netlab/pytest_plugin.py`**

- Add `group.addoption("--artifact-dir", action="store", default=None, metavar="PATH", help="Write run Scorecards and captures directly into PATH without changing --work-dir")` in `pytest_addoption()`.
- Extract pure helper `resolve_run_artifact_dir(lab_config: LabConfig, *, artifact_dir_opt: str | None, dry_run: bool) -> Path` and call it from the `run_artifact_dir` fixture (calling `mkdir(parents=True, exist_ok=True)` and `preserve_sudo_owner(out)` when `not dry_run`).

- [ ] **Step 4: Run full offline unit test suite and update `.ai/` domain docs**

Run: `pytest tests/unit -v`
Expected: PASS (100% of `tests/unit/` passes offline and non-root).
Update `.ai/domains/dut-capture.md` and `.ai/domains/scenarios-plugin.md` with exact verified symbol coordinates.

- [ ] **Step 5: Commit**

```bash
git add src/netlab/pytest_plugin.py tests/unit/test_pytest_plugin.py .ai/domains/dut-capture.md .ai/domains/scenarios-plugin.md
git commit -m "feat(pytest): add --artifact-dir option decoupled from --work-dir"
```
