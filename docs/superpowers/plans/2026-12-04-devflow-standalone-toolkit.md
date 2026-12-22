# Standalone `devflow` AI-Ready Development Flow Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build `devflow` as a standalone, multi-project, deterministic Python CLI toolkit covering all 5 SDLC stages (`analyze -> plan -> develop -> test -> report`) with independent ad-hoc execution, clean Hexagonal architecture, stdlib `TerminalPresenter` + strict `--json` output, and pluggable adapters integrating seamlessly with `netlab`.

**Architecture:** Organize `../devflow` into strict one-way layers (`cli`/`presentation` -> `application` -> `ports` + `adapters` -> `domain`, supported by `config` and `infra`). Keep core domain and 5-stage state machine pure and I/O-free, validate fixed section keys in `ConfigLoader` while delegating per-adapter `options:` validation to each adapter, and communicate with external tools (`git`, SSH build hosts, `pytest`, `netlab`) exclusively through `CommandRunner` and versioned JSON contracts (`schema_version: 1`).

**Tech Stack:** Python `>= 3.10`, stdlib (`argparse`, `dataclasses`, `json`, `re`, `shlex`, `subprocess`, `tempfile`, `importlib.metadata`), `pyyaml>=6.0`, dev `pytest>=8.0`.

**Spec:** `<netlab-root>/docs/superpowers/specs/2026-12-04-devflow-and-netlab-dut-design.md` (Sections 1–5, 7–9)

## Global Constraints

- Repository location: standalone git repo at `<devflow-root>` (installable via `pip install --no-build-isolation --no-deps -e .`, console script `devflow`).
- Python `>= 3.10`; runtime dependencies strictly limited to Python stdlib + `pyyaml>=6.0` (zero `rich` or heavy UI deps; zero LLM/API dependencies).
- Strict Hexagonal layering: `domain` never imports `infra`, `adapters`, `presentation`, or `cli`; `application` depends on `domain` and `ports`; `TerminalPresenter` and `JsonPresenter` own all console I/O.
- `devflow` always runs non-root; selective root elevation (`use_sudo: "auto" | "always" | "never"`) uses `sudo -n` with explicit binary paths only inside adapters that require it.
- All persistent JSON files (`state.json`, `evidence/*.json`, `05_acceptance_report.json`) and `--json` stdout payloads carry `"schema_version": 1` and use atomic write (`mkstemp` -> `fsync` -> `os.replace`).
- 100% ASCII/English and strictly vendor-neutral across all code, docs, templates, configs, and test fixtures.
- 100% offline, non-root unit and contract test suite (`pytest tests/unit -v`).

## Review Focus

1. **Independent execution when upstream stages are unapproved or no run is active:** `devflow build`, `deploy`, `verify`, and `pipeline` must execute freely without raising `GateBlockedError` even when `analyze`/`plan` are `PENDING` or no run exists, while auto-recording evidence when a run IS active (pinned in Task 6).
2. **Downstream `STALE` invalidation and `--force --reason` override audit:** Running a new `build` or `deploy` after `test` passed—or rejecting an upstream stage—must mark downstream stages `STALE`; `report generate` must exit `3` (`GateBlockedError`) on `STALE`/incomplete stages unless `--force --reason` is passed and recorded in the report warnings (pinned in Task 1 & Task 6).
3. **`--json` stdout purity under errors and verbose mode:** Under `--json`, stdout must parse as a single valid JSON object with zero ANSI codes or stray progress lines across success, `ConfigError` (`2`), `GateBlockedError` (`3`), `ConnectivityError` (`4`), and runtime failure (`1`) (pinned in Task 3 & Task 7).
4. **Non-interactive `sudo -n` failure clarity:** When `use_sudo="auto"` wraps a `netlab`/`pytest` call and `sudo -n` fails due to password requirement, `SudoRunner` must raise `PrivilegeError` (exit code `2`) with an actionable message instead of hanging on a TTY prompt (pinned in Task 3 & Task 5).
5. **Cross-repo `netlab` JSON contract drift protection:** `deploy_netlab_dut` and `verify_netlab` must be verified against golden `schema_version: 1` success and error JSON payloads matching `netlab dut --json`, `Scorecard`, and `captures/manifest.json` (pinned in Task 5).

---

## File Structure

- Create: `../devflow/pyproject.toml`, `../devflow/.gitignore`, `../devflow/README.md`
- Create: `../devflow/src/devflow/__init__.py`
- Create: `../devflow/src/devflow/domain/{__init__.py,exceptions.py,stages.py,models.py}`
- Create: `../devflow/src/devflow/ports/{__init__.py,runner.py,store.py,adapters.py,presenter.py}`
- Create: `../devflow/src/devflow/config/{__init__.py,models.py,loader.py}`
- Create: `../devflow/src/devflow/infra/{__init__.py,runner.py,store.py,logging_utils.py}`
- Create: `../devflow/src/devflow/presentation/{__init__.py,terminal_presenter.py,json_presenter.py,factory.py}`
- Create: `../devflow/src/devflow/adapters/{__init__.py,registry.py,source_git.py,build_command.py,build_remote_ssh.py,deploy_noop.py,deploy_command.py,deploy_netlab_dut.py,verify_command.py,verify_pytest.py,verify_netlab.py,report_standard.py}`
- Create: `../devflow/src/devflow/application/{__init__.py,workflow_service.py,execution_service.py,report_service.py}`
- Create: `../devflow/src/devflow/cli/{__init__.py,main.py}`
- Create: `../devflow/skills/devflow/SKILL.md` and `../devflow/docs/{architecture.md,configuration.md,ai-agent-usage.md}`
- Create: `../devflow/tests/unit/test_*.py`

---

### Task 1: Repository Scaffold, Domain Models, 5-Stage Policy, and Exceptions

**Files:**
- Create: `../devflow/pyproject.toml`
- Create: `../devflow/.gitignore`
- Create: `../devflow/src/devflow/__init__.py`
- Create: `../devflow/src/devflow/domain/{__init__.py,exceptions.py,stages.py,models.py}`
- Test: `../devflow/tests/unit/test_domain_stages.py`

**Interfaces:**
- Consumes: Python stdlib only.
- Produces:
  - `ExitCode` enum (`SUCCESS=0`, `EXECUTION_ERROR=1`, `CONFIG_OR_PRIVILEGE_ERROR=2`, `GATE_BLOCKED=3`, `CONNECTIVITY_ERROR=4`) and exceptions `DevflowError(exit_code: int)`, `ConfigError`, `PrivilegeError`, `GateBlockedError`, `ConnectivityError`, `ExecutionError`, `CommandError` in `devflow.domain.exceptions`.
  - `Stage` (`ANALYZE`, `PLAN`, `DEVELOP`, `TEST`, `REPORT`), `StageStatus` (`PENDING`, `IN_PROGRESS`, `AWAITING_APPROVAL`, `APPROVED`, `PASSED`, `FAILED`, `STALE`, `SKIPPED`), `STAGE_ORDER`, `downstream_stages(stage: Stage) -> tuple[Stage, ...]`, `StagePolicy` in `devflow.domain.stages`.
  - Frozen dataclasses in `devflow.domain.models`: `ApprovalRecord`, `GateOverrideRecord`, `EvidenceRef`, `StageRecord`, `WorkItemState` (`to_dict()` / `from_dict()` with `schema_version=1`), `SourceStatus`, `TriageFinding`, `BuildResult`, `DeployResult`, `VerifyResult`, `AcceptanceReport`.

- [ ] **Step 1: Initialize standalone git repo at `<devflow-root>` and write `pyproject.toml` + `.gitignore`**

Configure `pyproject.toml` (`name = "devflow"`, `requires-python = ">=3.10"`, `dependencies = ["pyyaml>=6.0"]`, `[project.scripts] devflow = "devflow.cli.main:main"`, `testpaths = ["tests"]`, `pythonpath = ["src"]`).

- [ ] **Step 2: Write failing tests in `../devflow/tests/unit/test_domain_stages.py`**

Tests covering:
1. `test_exception_exit_codes_match_spec`: asserts `ConfigError.exit_code == 2`, `PrivilegeError.exit_code == 2`, `GateBlockedError.exit_code == 3`, `ConnectivityError.exit_code == 4`, `ExecutionError.exit_code == 1`.
2. `test_stage_submit_transitions_to_awaiting_approval_or_passed`: `analyze` in `require_approval` -> `AWAITING_APPROVAL`; `develop` not in `require_approval` -> `PASSED`.
3. `test_stage_reject_and_new_build_mark_downstream_stages_stale`: Review Focus #2 — rejecting `plan` marks `develop`/`test`/`report` `STALE` if previously passed/approved; recording new `develop` build after `test` passed marks `test` and `report` `STALE`.
4. `test_report_gate_blocks_on_stale_or_failed_unless_forced`: Review Focus #2 — `StagePolicy.check_report_gate(state)` raises `GateBlockedError` when `test` is `STALE`; with `force=True, reason="hotfix"` returns a `GateOverrideRecord`.
5. `test_work_item_state_roundtrip_json_schema_v1`: `WorkItemState.from_dict(state.to_dict()) == state` and `state.to_dict()["schema_version"] == 1`.

- [ ] **Step 3: Run tests to verify they fail**

Run: `pytest <devflow-root>/tests/unit/test_domain_stages.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'devflow.domain'`).

- [ ] **Step 4: Implement `domain/{exceptions,stages,models}.py`**

Keep all models frozen, serialization deterministic, and zero I/O imports.

- [ ] **Step 5: Run tests and commit**

Run: `pytest <devflow-root>/tests/unit/test_domain_stages.py -v`
Expected: PASS.
Commit in `<devflow-root>`: `feat(domain): scaffold devflow repo with 5-stage state machine and models`.

---

### Task 2: Ports, Atomic `FileStateStore`, and 5-Layer Configuration Loader

**Files:**
- Create: `../devflow/src/devflow/ports/{__init__.py,runner.py,store.py,adapters.py,presenter.py}`
- Create: `../devflow/src/devflow/infra/{__init__.py,store.py}`
- Create: `../devflow/src/devflow/config/{__init__.py,models.py,loader.py}`
- Test: `../devflow/tests/unit/test_state_store.py`, `../devflow/tests/unit/test_config_loader.py`

**Interfaces:**
- Consumes: `devflow.domain.*`.
- Produces:
  - Protocols in `devflow.ports`: `CommandResult`, `CommandRunner`, `StateStore`, `SourceAdapter`, `BuildAdapter`, `DeployAdapter`, `VerifyAdapter`, `ReportRenderer`, `ConsolePresenter`.
  - `FileStateStore(root_dir: Path)`: `create_run(...)`, `load_state(run_id)`, `save_state(state)` (atomic `mkstemp` + `fsync` + `os.replace`), `list_runs()`, `get_active_run_id()`, `set_active_run_id(run_id)`, `write_evidence_json(run_id, name, payload) -> Path`, `write_artifact_text(run_id, filename, content) -> Path`, `evidence_dir(run_id) -> Path`.
  - `DevflowConfig`, `ProjectConfig`, `WorkflowConfig`, `AdapterSectionConfig(adapter: str, enabled: bool = True, options: Mapping[str, Any])`, `VerifyConfig(adapter: str, enabled: bool, options: Mapping[str, Any], default_suite: str = "", suites: Mapping[str, AdapterSectionConfig] = ...)` in `devflow.config.models`.
  - `load_devflow_config(project_root: Path, *, config_path: Path | None = None, env: Mapping[str, str] | None = None, cli_overrides: Mapping[str, Any] | None = None) -> DevflowConfig` in `devflow.config.loader`.

- [ ] **Step 1: Write failing tests in `test_state_store.py` and `test_config_loader.py`**

Tests covering:
1. `test_file_state_store_creates_run_templates_and_tracks_active_run`: verifies `state.json`, `01_requirements.md`, `02_plan.md`, `evidence/` creation and `active_run` pointer.
2. `test_file_state_store_atomic_write_leaves_no_temp_files`: asserts no `*.tmp` files remain and JSON parses with `schema_version == 1`.
3. `test_config_loader_5_layer_precedence_and_options_env_override`: defaults -> `devflow.yaml` -> `devflow.local.yaml` -> `DEVFLOW_BUILD__OPTIONS__HOST=build.example.internal` -> CLI override.
4. `test_config_loader_rejects_unknown_top_level_and_section_keys`: asserts `ConfigError` on typos in sections or fixed keys while preserving nested `options:` mapping for adapter-level strict validation, and validates `verify.suites` + `verify.default_suite` resolution (rejecting unknown `default_suite`).

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest <devflow-root>/tests/unit/test_state_store.py <devflow-root>/tests/unit/test_config_loader.py -v`
Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Implement ports, `FileStateStore`, and `config/{models,loader}.py`**

- Ensure `FileStateStore` writes starter Markdown templates for `01_requirements.md` and `02_plan.md` on `create_run()`.
- Ensure `load_devflow_config()` works cleanly even when `devflow.yaml` is absent (returning safe defaults for ad-hoc commands / `devflow init`).

- [ ] **Step 4: Run tests and commit**

Run: `pytest <devflow-root>/tests/unit/test_state_store.py <devflow-root>/tests/unit/test_config_loader.py -v`
Expected: PASS.
Commit: `feat(core): add ports, atomic FileStateStore, and 5-layer config loader`.

---

### Task 3: Command Runners (`SudoRunner`, `SshRunner`), Log Tee, and Presentation Layer

**Files:**
- Create: `../devflow/src/devflow/infra/{runner.py,logging_utils.py}`
- Create: `../devflow/src/devflow/presentation/{__init__.py,terminal_presenter.py,json_presenter.py,factory.py}`
- Test: `../devflow/tests/unit/test_runner_and_presenter.py`

**Interfaces:**
- Consumes: `CommandRunner`, `CommandResult`, `ConsolePresenter`, `devflow.domain.exceptions`.
- Produces:
  - `LocalRunner`, `SshRunner` (`-o BatchMode=yes`, `shlex.join`), `SudoRunner(inner, mode="auto", non_interactive=True, euid_fn=os.geteuid)`, `DryRunRunner`, `FakeCommandRunner` in `devflow.infra.runner`.
  - `tee_output_to_file(path: Path)` (ANSI-stripped context manager) in `devflow.infra.logging_utils`.
  - `TerminalPresenter(stdout, stderr, *, color: bool = True, verbose: bool = False)`, `JsonPresenter(stdout, stderr, *, verbose: bool = False)`, `create_presenter(*, as_json: bool, no_color: bool, verbose: bool, stdout=None, stderr=None) -> ConsolePresenter`.

- [ ] **Step 1: Write failing tests in `test_runner_and_presenter.py`**

Tests covering:
1. `test_ssh_runner_quotes_arguments_and_sets_batch_mode`: verifies `ssh -o BatchMode=yes ...` argv construction.
2. `test_sudo_runner_auto_mode_wraps_non_root_and_raises_privilege_error_on_password_prompt`: Review Focus #4 — non-root wraps with `sudo -n`; when stderr contains `"a password is required"` / rc `1`, raises `PrivilegeError` with actionable sudoers hint; root skips `sudo`.
3. `test_terminal_presenter_plain_vs_ansi_badges`: `color=False` emits zero `\x1b[` escape sequences and clean flat lines; `color=True` emits ANSI badges.
4. `test_json_presenter_emits_single_valid_json_stdout_on_success_and_error`: Review Focus #3 — asserts `json.loads(stdout)` succeeds with `schema_version == 1`, zero ANSI codes on stdout, and step logs routed strictly to stderr when `verbose=True` (silent otherwise).

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest <devflow-root>/tests/unit/test_runner_and_presenter.py -v`
Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Implement runners, log tee, and Terminal/JSON presenters**

- Keep `TerminalPresenter` flat and copy-paste-friendly (no box-drawing borders wrapping paths).
- Respect `NO_COLOR` env var and `stdout.isatty()` in `create_presenter()`.

- [ ] **Step 4: Run tests and commit**

Run: `pytest <devflow-root>/tests/unit/test_runner_and_presenter.py -v`
Expected: PASS.
Commit: `feat(infra,ui): add command runners, SudoRunner, and Terminal/JSON presenters`.

---

### Task 4: Adapter Registry + Source & Build Adapters (`git`, `command`, `remote_ssh`)

**Files:**
- Create: `../devflow/src/devflow/adapters/{__init__.py,registry.py,source_git.py,build_command.py,build_remote_ssh.py}`
- Test: `../devflow/tests/unit/test_adapters_source_build.py`

**Interfaces:**
- Consumes: `CommandRunner`, `SshRunner`, `SourceAdapter`, `BuildAdapter`, `SourceStatus`, `BuildResult`, `TriageFinding`, `ConfigError`, `ConnectivityError`.
- Produces:
  - `AdapterRegistry` with `register(kind, name, factory)`, `resolve(kind, name, options, **deps)` + `importlib.metadata.entry_points(group=f"devflow.{kind}")` discovery.
  - `GitSourceAdapter` (`"git"`): strict `validate_options()`, local branch/commit/dirty inspection + optional remote SSH connectivity/dirty/latest-log check.
  - `CommandBuildAdapter` (`"command"`): strict `validate_options()`, local clean/build command execution + regex build-log triage.
  - `RemoteSshBuildAdapter` (`"remote_ssh"`): strict `validate_options()` matching Spec Section 5.4 (`host`, `port`, `user`, `key_path`, `remote_source_dir`, `env_bootstrap`, `extra_path`, `default_profile`, `clean_cmd_template`, `build_cmd_template`, `env_map`, `triage_cmd`, `local_artifact_template`, `fetch_mode="local_mount"|"scp"`, `remote_artifact_template`, `local_artifact_dir`), executing clean/build/triage over `SshRunner` and verifying/fetching the artifact.

- [ ] **Step 1: Write failing tests in `test_adapters_source_build.py`**

Tests covering:
1. `test_adapter_registry_resolves_builtin_and_rejects_unknown_name`.
2. `test_adapter_strict_options_validation_rejects_unknown_keys`: asserts `ConfigError` on unknown key inside `options:` for `git`, `command`, and `remote_ssh`.
3. `test_git_source_adapter_reads_local_and_optional_remote_status`: verifies `SourceStatus` fields (`branch`, `last_commit`, `dirty_count`, `remote_online`, `remote_dirty_count`, `latest_remote_log`) via `FakeCommandRunner`.
4. `test_remote_ssh_build_adapter_runs_clean_build_verifies_local_mount_and_parses_triage`: tests `--clean`, `--env dev` mapping, `--extra`, local artifact size check, and `--triage` parsing `error:`/`warning:` lines into `TriageFinding`s while keeping `raw_output`.
5. `test_remote_ssh_build_adapter_scp_fetch_mode`: verifies `scp` invocation when `fetch_mode == "scp"`.
6. `test_remote_ssh_build_adapter_raises_connectivity_error_on_ssh_255`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest <devflow-root>/tests/unit/test_adapters_source_build.py -v`
Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Implement `registry.py`, `source_git.py`, `build_command.py`, `build_remote_ssh.py`**

- Support `{profile}`, `{env_flag}`, `{extra_args}` safe substitution; quote user-supplied values cleanly.

- [ ] **Step 4: Run tests and commit**

Run: `pytest <devflow-root>/tests/unit/test_adapters_source_build.py -v`
Expected: PASS.
Commit: `feat(adapters): add plugin registry, git source, and local/remote SSH build adapters`.

---

### Task 5: Deploy & Verify Adapters (`noop`, `command`, `pytest`, `netlab_dut`, `netlab`) + Golden Contract Tests

**Files:**
- Create: `../devflow/src/devflow/adapters/{deploy_noop.py,deploy_command.py,deploy_netlab_dut.py,verify_command.py,verify_pytest.py,verify_netlab.py}`
- Modify: `../devflow/src/devflow/adapters/registry.py` (register built-in deploy & verify adapters)
- Test: `../devflow/tests/unit/test_adapters_deploy_verify.py`

**Interfaces:**
- Consumes: `CommandRunner`, `SudoRunner`, `DeployAdapter`, `VerifyAdapter`, `DeployResult`, `VerifyResult`, `ConfigError`, `PrivilegeError`, `ConnectivityError`, `ExecutionError`.
- Produces:
  - `NoopDeployAdapter` (`"noop"`), `CommandDeployAdapter` (`"command"`), `NetlabDutDeployAdapter` (`"netlab_dut"`).
  - `CommandVerifyAdapter` (`"command"`), `PytestVerifyAdapter` (`"pytest"`), `NetlabVerifyAdapter` (`"netlab"`).

- [ ] **Step 1: Write failing tests in `test_adapters_deploy_verify.py`**

Include golden `schema_version: 1` JSON fixtures matching `netlab dut probe|status|upgrade --json`, `Scorecard`, and `captures/manifest.json` (Review Focus #4 & #5):
1. `test_deploy_netlab_dut_parses_success_json_and_passes_allow_same_bank_and_sudo`: verifies `sudo -n` wrapping under `use_sudo="auto"` when `--netns ns-pc` is non-root, explicit `netlab_bin` path preserved, and `DeployResult` fields populated.
2. `test_deploy_netlab_dut_maps_json_error_kinds_to_typed_exceptions`: `error.kind == "connectivity"` -> `ConnectivityError`; `"privilege"` -> `PrivilegeError`; `"config"` -> `ConfigError`; `"execution"` -> `ExecutionError`.
3. `test_verify_netlab_probe_and_stats_consume_dut_json_contract`: verifies `--probe` and `--stats` calls to `netlab dut probe|status --json`.
4. `test_verify_netlab_scenario_resolves_target_passes_artifact_dir_and_ingests_scorecard`: tests scenario resolution order (exact path -> `<scenario_root>/<name>` -> `test_<name>.py` -> `-k <name>`), verifies `--work-dir` + `--artifact-dir <evidence_subdir>`, and loads `Scorecard` JSON + `captures/manifest.json` into `VerifyResult`.
5. `test_verify_pytest_supports_external_repo_cwd_netns_junit_xml_and_artifact_placeholders`: verifies `PytestVerifyAdapter` running an external API test repo (`cwd`, `pytest_bin`, `default_args`, `--netns`/`--no-netns` forwarding, `--junitxml` parsing into `passed`/`failed`/`skipped` counts, and `{evidence_dir}` substitution in `artifact_args`) as well as plain single-repo `pytest` without `netlab`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest <devflow-root>/tests/unit/test_adapters_deploy_verify.py -v`
Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Implement all deploy & verify adapters and register them in `registry.py`**

- Enforce strict `validate_options()` on every adapter.
- Use `SudoRunner` only when `use_sudo` activates (`"always"`, or `"auto"` when `--netns` is set or running live `netlab` pytest scenarios).

- [ ] **Step 4: Run tests and commit**

Run: `pytest <devflow-root>/tests/unit/test_adapters_deploy_verify.py -v`
Expected: PASS.
Commit: `feat(adapters): add deploy and verify adapters with netlab JSON contract tests`.

---

### Task 6: Acceptance Report Renderer & Application Services

**Files:**
- Create: `../devflow/src/devflow/adapters/report_standard.py`
- Create: `../devflow/src/devflow/application/{__init__.py,workflow_service.py,execution_service.py,report_service.py}`
- Modify: `../devflow/src/devflow/adapters/registry.py` (register `"standard"` report adapter)
- Test: `../devflow/tests/unit/test_application_services.py`

**Interfaces:**
- Consumes: `devflow.domain.*`, `devflow.ports.*`, `AdapterRegistry`, `DevflowConfig`.
- Produces:
  - `StandardReportRenderer` (`"standard"`): renders `AcceptanceReport` to Markdown (metadata, 5-stage status table, gate override warnings, source/build/deploy/verify evidence summary, verdict) and JSON (`schema_version: 1`).
  - `WorkflowService`: `create_run`, `list_runs`, `use_run`, `get_run`, `start_stage`, `submit_stage`, `approve_stage`, `reject_stage`.
  - `ExecutionService`: `status`, `build`, `deploy`, `verify`, `pipeline` (always executable independently; auto-attaches evidence to active/explicit run if present; marks downstream `test`/`report` `STALE` on new `build`/`deploy`).
  - `ReportService`: `generate(run_id=None, output_dir=None, fmt="both", force=False, reason="") -> AcceptanceReport`.

- [ ] **Step 1: Write failing tests in `test_application_services.py`**

Tests covering:
1. `test_execution_commands_run_freely_without_active_run_and_without_approved_plan`: Review Focus #1 — runs `build`, `deploy`, `verify`, `pipeline` with no active run AND with an active run whose `analyze`/`plan` are `PENDING`; succeeds without `GateBlockedError` and writes `evidence/*.json` when a run is active.
2. `test_new_build_after_passed_test_marks_test_and_report_stale`: Review Focus #2 — passes `develop` & `test`, triggers a new `build`, verifies `test` becomes `STALE` and `report_service.generate()` raises `GateBlockedError`.
3. `test_report_generate_with_force_records_override_and_renders_markdown_and_json`: asserts `05_acceptance_report.md` contains override warning + stage table + evidence links, and `05_acceptance_report.json` has `schema_version == 1`.
4. `test_pipeline_aborts_immediately_when_deploy_fails`: ensures `verify` is never called if `deploy` fails (e.g., hard-fail on unchanged firmware bank).
5. `test_verify_multi_suite_selection_and_all_suites_aggregation`: configures `verify.suites` with `netlab` + `api` suites; verifies `--suite api` runs only `api`, `--all-suites` runs both sequentially and aggregates both evidence records into `05_acceptance_report.md` and `.json`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest <devflow-root>/tests/unit/test_application_services.py -v`
Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Implement `report_standard.py` and `application/{workflow,execution,report}_service.py`**

Keep services cohesive and free of `argparse` or console printing (accept `ConsolePresenter` port for progress notifications only).

- [ ] **Step 4: Run tests and commit**

Run: `pytest <devflow-root>/tests/unit/test_application_services.py -v`
Expected: PASS.
Commit: `feat(app): add workflow, execution, and acceptance report services`.

---

### Task 7: Thin CLI Entrypoint (`devflow`), `init`, `schema`, and Exit-Code Mapping

**Files:**
- Create: `../devflow/src/devflow/cli/{__init__.py,main.py}`
- Test: `../devflow/tests/unit/test_cli.py`

**Interfaces:**
- Consumes: `load_devflow_config`, `FileStateStore`, `AdapterRegistry`, `create_presenter`, `tee_output_to_file`, `WorkflowService`, `ExecutionService`, `ReportService`.
- Produces:
  - `main(argv: Sequence[str] | None = None) -> int` exposing all subcommands in Spec Section 5.5 (`init`, `run create|list|use|show`, `stage start|submit|approve|reject`, `status`, `build`, `deploy`/`upgrade`, `verify` with `--suite`/`--all-suites`, `pipeline` with `--suite`/`--all-suites`, `report generate`, `schema`) and semantic exit codes (`0`, `1`, `2`, `3`, `4`).

- [ ] **Step 1: Write failing tests in `test_cli.py`**

Tests covering:
1. `test_cli_init_generates_valid_devflow_yaml_for_each_preset`: tests `generic`, `python`, `firmware-netlab`, and `firmware-suite` (multi-suite network-lab + API validator) presets; verifies generated YAML loads cleanly via `load_devflow_config()`.
2. `test_cli_schema_emits_valid_json_catalog`: verifies `devflow schema --json` returns stages, exit codes, and command catalog (`schema_version == 1`).
3. `test_cli_full_5_stage_lifecycle_json_output_purity`: Review Focus #3 — runs `run create` -> `stage submit analyze` -> `stage approve analyze` -> `stage submit plan` -> `stage approve plan` -> `build` -> `verify` -> `report generate` all with `--json`; asserts every stdout parses cleanly via `json.loads()` with zero ANSI codes and exit code `0`.
4. `test_cli_maps_errors_to_semantic_exit_codes_under_json`: verifies `ConfigError -> 2`, `GateBlockedError -> 3`, `ConnectivityError -> 4`, `ExecutionError -> 1`, each with clean JSON error payload on stdout.
5. `test_cli_upgrade_alias_and_log_file_strip_ansi`: verifies `devflow upgrade` routes to deploy and `-l <file>` writes ANSI-stripped transcript.

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest <devflow-root>/tests/unit/test_cli.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'devflow.cli'`).

- [ ] **Step 3: Implement `src/devflow/cli/main.py`**

Wire thin `argparse` parser, global flags (`--config`, `--run`, `--json`, `--no-color`, `--dry-run`, `-v`, `-l/--log-file`), service composition root, and `DevflowError` -> presenter error + semantic exit-code handler.

- [ ] **Step 4: Run tests and commit**

Run: `pytest <devflow-root>/tests/unit/test_cli.py -v`
Expected: PASS.
Commit: `feat(cli): add devflow CLI entrypoint, init presets, and schema introspection`.

---

### Task 8: AI Companion `SKILL.md`, Documentation, Cross-Repo Dry-Run Integration, and Full Verification

**Files:**
- Create: `../devflow/skills/devflow/SKILL.md`
- Create: `../devflow/README.md`
- Create: `../devflow/docs/{architecture.md,configuration.md,ai-agent-usage.md}`
- Test: `../devflow/tests/unit/test_integration_dry_run.py`

**Interfaces:**
- Consumes: installed `devflow` CLI + installed `netlab` CLI (from Milestone 1).
- Produces: complete user & AI-agent documentation, verified editable install, and cross-repo dry-run integration test proving `devflow --dry-run` composes cleanly across all 5 stages.

- [ ] **Step 1: Write `test_integration_dry_run.py` verifying end-to-end 5-stage + `pipeline --dry-run` flow**

Run `devflow` in a `tmp_path` project configured with `firmware-netlab` preset (`devflow init --preset firmware-netlab`), execute `run create`, `status --dry-run --json`, `pipeline --dry-run --json`, `stage submit`/`approve`, and `report generate --json`, asserting exit code `0` and complete evidence linkage.

- [ ] **Step 2: Create `skills/devflow/SKILL.md`, `README.md`, and `docs/{architecture,configuration,ai-agent-usage}.md`**

- `SKILL.md`: concise instructions for AI coding agents on discovering capabilities via `devflow schema --json`, invoking independent execution tools (`status`, `build --triage`, `deploy`, `verify`), managing 5-stage artifacts, and pausing on exit code `3` for human approval.
- Ensure 100% English/ASCII and zero vendor/host-specific identifiers.

- [ ] **Step 3: Install editable package and run full test suites across both repos**

Run:
```bash
pip install --no-build-isolation --no-deps -e <devflow-root>
pytest <devflow-root>/tests/unit -v
pytest <netlab-root>/tests/unit -v
devflow schema --json
```
Expected: All unit & contract tests PASS in both repos, and `devflow schema --json` prints valid `schema_version: 1` JSON.

- [ ] **Step 4: Commit**

```bash
git -C <devflow-root> add README.md docs/ skills/ tests/unit/test_integration_dry_run.py
git -C <devflow-root> commit -m "docs: add devflow guides, AI agent skill, and end-to-end dry-run test"
```
