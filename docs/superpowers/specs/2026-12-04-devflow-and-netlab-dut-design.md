# Design Document: Standalone AI-Ready Development Flow (`devflow`) and `netlab` DUT Operations Extension

**Date:** 2026-12-04  
**Status:** Ready for Approval (Builder Check Completed)  
**Scope:** Two-repository coordinated architecture — new standalone `devflow` repository + targeted `netlab` DUT & pytest artifact-output extension.

---

## 1. Intent & Why

Firmware and systems engineering workflows currently rely on ad-hoc, platform-bound shell scripts that couple source inspection, remote builds, image flashing, and verification into a single repository. That coupling creates two problems:

1. **No reusability across projects:** Every new firmware, service, or application repository must re-implement build orchestration, log triage, deployment, verification, and acceptance reporting.
2. **Not ready for AI-assisted SDLC:** Ad-hoc shell logs are hard for AI coding agents to parse reliably, lack stage/artifact state tracking, and provide no structured handoff between human engineers and AI agents across the full lifecycle.

The goal is a **deterministic, composable, AI-ready, human-usable development workflow toolkit** covering all five software development lifecycle (SDLC) stages:

```text
[1. Analyze] -> [2. Plan] -> [3. Develop] -> [4. Test] -> [5. Report]
```

- **Toolkit-first composability:** Every capability (`status`, `build`, `triage`, `deploy`/`upgrade`, `verify`, `pipeline`, `report`) can be invoked independently at any time by either a human developer or an AI agent without forcing a rigid sequence.
- **Human-first without AI dependency:** A developer can operate every command manually from the terminal with clean, scannable console output (conditional ANSI color, copy-paste-friendly flat formatting) and zero LLM/API requirement.
- **AI-agent-ready by contract:** Any external AI coding agent can drive the exact same CLI using structured `--json` output (`schema_version: 1`), semantic exit codes, persisted stage state, and standardized Markdown/JSON artifacts.
- **Clean domain boundary with `netlab`:** `netlab` remains a focused, vendor-neutral network verification lab and DUT runtime; `devflow` lives as an independent, lightweight orchestration project that consumes `netlab` (and other tools like `pytest` or shell commands) via CLI and versioned JSON contracts.

---

## 2. Goals, Non-Goals, and Anti-Goals

### Goals
- Build `devflow` as a standalone Python `>= 3.10` CLI package reusable across diverse projects (embedded firmware, REST/backend services, Linux daemons, Python/C++ libraries) through declarative project configuration (`devflow.yaml` + gitignored `devflow.local.yaml`) and pluggable adapters.
- Support cross-repository project topologies cleanly (for example, building firmware in one workspace path while running API or network verification suites from another path or from `netlab`).
- Provide first-class state and artifact management across all 5 SDLC stages from day one, including non-blocking independent execution, explicit formal checkpoints (`submit`/`approve`/`reject`), downstream `STALE` invalidation, and full evidence traceability into an Acceptance Report.
- Deliver a clean, maintainable, extensible, and easily testable architecture (Hexagonal / Ports-and-Adapters with strict one-way layering, frozen domain models, injected command runners, and 100% offline non-root unit tests).
- Provide a clean, stdlib-only `TerminalPresenter` in `devflow` (conditional ANSI color, flat copy-paste-friendly tables/headers without box-wrapping noise) behind a `ConsolePresenter` port, while preserving strict ANSI-free `--json` stdout and `--log-file` transcripts.
- Extend `netlab` cleanly at its `DutControl`, CLI (`netlab dut probe|status|upgrade`), and `pytest_plugin` (`--artifact-dir`) boundaries to reuse `netlab`'s existing `CommandRunner`, `NetnsRunner`, `SshTransport`, and `ProcessSupervisor` without duplicating network namespace or process-supervision logic in `devflow`.
- Achieve full functional parity with legacy firmware workflow orchestration (`status`, remote SSH `build` + `--triage`, dual-bank HTTP-bridge `upgrade` in host or `netns`, `verify` probe/stats/scenario, and end-to-end `pipeline`) while remaining 100% vendor-neutral.

### Non-Goals
- Embedding LLM API clients, model routers, or autonomous prompt loops inside `devflow` core. External AI agents invoke `devflow`; `devflow` remains strictly deterministic.
- Replacing `git`, `pytest`, CI/CD servers, or `netlab`.
- Shipping vendor-proprietary flashers, decryption keys, hardware identifiers, or credentials in tracked source code or default configs.
- Building a web dashboard or persistent background daemon service in v1 (CLI + local file store only).

### Anti-Goals
- **Coupling `devflow` to `netlab` or Linux namespaces:** Using `devflow` on a plain Python or web repository must not require `netlab`, root privileges, or Linux networking tools.
- **Blocking ad-hoc developer/AI execution behind rigid stage locks:** A developer or AI agent asking to run `devflow build` or `devflow deploy` must never be blocked merely because an upstream requirements/plan stage was skipped or not formally approved.
- **Polluting `--json` stdout:** ANSI escape codes, step banners, or diagnostic text must never leak onto stdout when `--json` is active.
- **Silent dual-bank rollback false positives:** A firmware upgrade that reboots back into the unchanged partition bank must fail hard by default so pipelines never verify stale firmware.
- **Silent state corruption or leaked background processes:** Interrupted commands (`Ctrl+C`) or failed upgrades must never leave corrupted `state.json` files or orphaned ephemeral HTTP servers.
- **Root or live-hardware dependency for unit tests:** Every unit test in both repos must run offline and non-root.

---

## 3. Constraints

- **Language & Runtime:** Python `>= 3.10` in both repositories.
- **`devflow` Dependencies:** Python stdlib + `pyyaml>=6.0` (dev: `pytest>=8.0`). Zero extra presentation dependencies so `devflow` installs cleanly in offline lab environments and matches `netlab`'s minimal footprint.
- **`netlab` Dependencies:** Keep `netlab`'s existing minimal dependency policy (`pyyaml>=6.0`, `pytest>=8.0`, stdlib + Linux networking binaries) unchanged per `.ai/conventions.md`.
- **Privilege Model (architect call):** `devflow` always runs **non-root** so user SSH keys, local git identity, and `.devflow/` file ownership stay intact. Only privileged `netlab` / live `pytest` sub-invocations elevate selectively via adapter-configured `sudo` (`use_sudo: "auto" | "always" | "never"`, default `"auto"`).
- **Sanitization & Language:** All code, docs, configs, comments, commit messages, and test fixtures must be 100% ASCII/English and strictly free of vendor names, customer names, credentials, or host-specific identifiers.
- **`netlab` Engineering Invariants:** All additions to `netlab` must conform to `.ai/conventions.md` (one-way imports, frozen dataclasses, `CommandRunner` execution, `ProcessSupervisor` reaping, atomic JSON with `preserve_sudo_owner()`, `schema_version: 1`, non-TTY safety).

---

## 4. Approaches Considered

| Approach | Summary | Tradeoffs | Verdict |
| :--- | :--- | :--- | :--- |
| **A. Fully standalone `devflow`, untouched `netlab`** | Put all SDLC orchestration and all DUT SSH/netns/HTTP-flash logic inside `devflow` adapters; leave `netlab` untouched. | Zero changes to `netlab`, but duplicates `NetnsRunner`, `SshRunner`, `ProcessSupervisor`, and DUT lifecycle logic already owned by `netlab`. | Rejected |
| **B. Monorepo extension inside `netlab`** | Add `devflow` as a second package/CLI inside the `netlab` repository sharing internal modules. | Fastest initial start, but violates `netlab`'s focused scope as a network verification harness and burdens non-network projects with Linux networking context. | Rejected |
| **C. Standalone `devflow` + targeted `netlab` DUT extension** | Build `devflow` as an independent, lightweight SDLC toolkit; extend `netlab`'s `DutControl`, `netlab dut` CLI, and `pytest` `--artifact-dir`; connect them via CLI + versioned JSON contracts. | Coordinates two repositories for firmware/gateway workflows, but achieves the cleanest separation of concerns, zero code duplication for `netns`/DUT operations, and true multi-project reusability for `devflow`. | **Selected** |

---

## 5. Architecture — Part 1: `devflow` (Standalone Repository)

### 5.1 Repository Location & Packaging (Architect Call)
- **Proposed path:** Sibling repository at `../devflow` (separate git repository from `netlab`).
- **Package & CLI name:** `devflow` (`pyproject.toml` with `setuptools`, `src/devflow/`, console script `devflow = "devflow.cli.main:main"`).
- **Plugin discovery:** Built-in adapter registry plus optional Python entry points under groups `devflow.source`, `devflow.build`, `devflow.deploy`, `devflow.verify`, `devflow.report`.

### 5.2 Clean Layered Architecture (Hexagonal / Ports-and-Adapters)

Strict one-way dependency rule (inner layers never import outer layers):

```text
cli / presentation (TerminalPresenter, JSON serializer, argparse)
        |
        v
application (WorkflowService, ExecutionService, ReportService)
        |
        +-----------------------+
        v                       v
    ports (Protocols)     adapters (git, command, remote_ssh, pytest, netlab, report)
        |                       |
        +-----------+-----------+
                    v
         domain (frozen dataclasses, state machine, policies, exceptions)
                    ^
                    |
         config (5-layer YAML/env/CLI loader) & infra (CommandRunner, AtomicJsonStore)
```

Directory structure:

```text
devflow/
├── pyproject.toml
├── README.md
├── docs/
│   ├── architecture.md
│   ├── configuration.md
│   └── ai-agent-usage.md
├── skills/
│   └── devflow/
│       └── SKILL.md                 # Companion guide for AI coding agents driving devflow
├── src/devflow/
│   ├── domain/
│   │   ├── models.py                # Frozen dataclasses: WorkItemState, StageRecord, Evidence, Report
│   │   ├── stages.py                # Stage/StageStatus enums & pure StagePolicy / invalidation logic
│   │   └── exceptions.py            # Typed exception hierarchy mapped to semantic exit codes
│   ├── ports/
│   │   ├── runner.py                # CommandRunner Protocol & CommandResult
│   │   ├── store.py                 # StateStore Protocol
│   │   ├── adapters.py              # SourceAdapter, BuildAdapter, DeployAdapter, VerifyAdapter, ReportRenderer
│   │   └── presenter.py             # ConsolePresenter Protocol
│   ├── config/
│   │   ├── models.py                # Frozen config sections with fixed common fields + adapter options dict
│   │   └── loader.py                # 5-layer precedence + strict core validation (adapter options validated by adapter)
│   ├── infra/
│   │   ├── runner.py                # LocalRunner, SshRunner, SudoRunner, DryRunRunner, FakeCommandRunner
│   │   ├── store.py                 # FileStateStore (atomic temp+fsync+replace JSON & Markdown artifacts)
│   │   └── logging_utils.py         # ANSI-stripped file tee and structured log bridge
│   ├── adapters/
│   │   ├── registry.py              # AdapterRegistry + entry-point loader
│   │   ├── source_git.py            # Local git + optional remote SSH working-tree/log inspector
│   │   ├── build_command.py         # Generic local command build + regex log triage
│   │   ├── build_remote_ssh.py      # Remote SSH/container build + log triage + local_mount/scp artifact check
│   │   ├── deploy_noop.py           # No-op deploy for libraries / pure software repos
│   │   ├── deploy_command.py        # Generic shell/script deploy adapter
│   │   ├── deploy_netlab_dut.py     # Invokes `netlab dut upgrade --json` (with selective sudo handling)
│   │   ├── verify_command.py        # Generic command verify adapter
│   │   ├── verify_pytest.py         # Generic pytest verify adapter
│   │   ├── verify_netlab.py         # Invokes `netlab dut probe/status --json` & `pytest --artifact-dir`
│   │   └── report_standard.py       # Markdown + JSON AcceptanceReport renderer
│   ├── application/
│   │   ├── workflow_service.py      # Run lifecycle, independent stage updates, formal gates, approvals, invalidation
│   │   ├── execution_service.py     # status, build, triage, deploy, verify, pipeline + auto evidence recording
│   │   └── report_service.py        # Aggregates stage docs + execution evidence -> AcceptanceReport
│   ├── presentation/
│   │   ├── terminal_presenter.py    # Stdlib ANSI-aware flat tables, headers, status badges, and step logs
│   │   ├── json_presenter.py        # Strict single-JSON stdout serializer (schema_version: 1)
│   │   └── factory.py               # Selects Terminal vs JSON presenter based on CLI flags & TTY
│   └── cli/
│       └── main.py                  # Thin argparse CLI entrypoint + exit code mapper
└── tests/
    └── unit/                        # 100% offline, non-root unit + contract tests
```

### 5.3 Five-Stage SDLC State Machine, Independent Execution & Artifact Store

Every work item ("run") lives in `.devflow/runs/<run_id>/` inside the target project directory (configurable via `workflow.state_dir`, default `.devflow`):

```text
.devflow/
├── active_run                       # Plaintext run_id of currently active work item
└── runs/
    └── <run_id>/
        ├── state.json               # schema_version: 1, authoritative stage machine state
        ├── 01_requirements.md       # Stage 1 (analyze) template & content
        ├── 02_plan.md               # Stage 2 (plan) template & content
        ├── evidence/
        │   ├── status_<ts>.json
        │   ├── build_<ts>.json
        │   ├── build_<ts>.log
        │   ├── triage_<ts>.json
        │   ├── deploy_<ts>.json
        │   ├── verify_<ts>.json
        │   └── netlab_<ts>/         # Scorecard JSON + captures/manifest.json from pytest --artifact-dir
        ├── 05_acceptance_report.md  # Stage 5 rendered human acceptance report
        └── 05_acceptance_report.json # Stage 5 structured machine report (schema_version: 1)
```

**Stages & Statuses:**
- `Stage`: `ANALYZE`, `PLAN`, `DEVELOP`, `TEST`, `REPORT`.
- `StageStatus`: `PENDING`, `IN_PROGRESS`, `AWAITING_APPROVAL`, `APPROVED`, `PASSED`, `FAILED`, `STALE`, `SKIPPED`.

**Execution Freedom vs. Formal Gates (Decided by User + Architect Call):**
1. **Independent, non-blocking execution:** Commands `status`, `build`, `deploy` (`upgrade`), `verify`, and `pipeline` **never block on upstream stage gates** — whether or not a run is active, and regardless of whether `analyze` or `plan` is approved. Developers and AI agents can invoke any tool step directly at any time.
2. **Automatic evidence capture when a run is active:** When an active run exists (or `--run <id>` is specified), execution commands automatically persist structured evidence under `evidence/` and update the corresponding stage (`develop` for `build`, `test` for `deploy`/`verify`).
3. **Formal gates apply only to lifecycle checkpoints:**
   - `stage submit <stage>`: validates that the stage's own artifact/evidence exists (e.g., non-empty `01_requirements.md` for `analyze`, passing build evidence for `develop`, passing verify evidence for `test`); transitions to `AWAITING_APPROVAL` if `<stage>` is in `workflow.require_approval` (default `["analyze", "plan"]`), otherwise `PASSED`.
   - `report generate`: verifies that required stages are satisfied and not `STALE` or `FAILED`. If incomplete or `STALE`, `report generate` fails with exit code `3` (`GateBlockedError`) unless `--force --reason "<why>"` is passed — in which case the report is generated with an explicit `gate_overrides` warning banner and audit entry in `state.json`.
4. **Downstream `STALE` invalidation (architect call):**
   - Running `stage reject <stage>` transitions `<stage>` back to `IN_PROGRESS` (recording the rejection reason) and marks any previously completed downstream stages as `STALE`.
   - Running a new `build` or `deploy` after `test` (or `report`) had already `PASSED` marks downstream `test` and `report` as `STALE`, ensuring acceptance reports clearly flag when verification evidence predates the latest build/flash. Execution commands themselves still remain unblocked.

### 5.4 Configuration Layering & Strict Plugin Validation (Architect Call)

5-layer precedence:
1. Built-in defaults
2. `<project_root>/devflow.yaml` (tracked, vendor/machine-neutral project profile)
3. `<project_root>/devflow.local.yaml` (gitignored, host-specific paths, SSH hosts, credentials, hardware profiles)
4. Environment variables (`DEVFLOW_<SECTION>__<FIELD>`, and `DEVFLOW_<SECTION>__OPTIONS__<KEY>` for adapter options)
5. CLI flags

**Fixed Common Fields + Adapter-Validated `options:` Pattern:**
Each adapter section (`source`, `build`, `deploy`, `verify`, `report`) has fixed core fields (`adapter: str`, `enabled: bool = True`, and a nested `options: dict[str, Any]` mapping).
- `ConfigLoader` strictly validates all top-level and common section keys (unknown keys raise `ConfigError`) without depending on `AdapterRegistry`.
- When an adapter is instantiated, its `validate_options(raw_options)` method strictly validates the `options:` mapping into a frozen adapter-specific options dataclass and raises `ConfigError` on unknown or invalid keys.
- This preserves 100% strict validation while allowing third-party entry-point plugins to define arbitrary typed options without modifying `devflow/config/models.py`.

**Built-in Adapter Option Contracts:**
- **`source` (`git`):**
  - `repo_path`: local git repository path (defaults to `"."`; supports sibling repos such as `"../firmware-repo"`).
  - Optional remote inspection: `remote_host`, `remote_port` (default `22`), `remote_user`, `remote_key_path`, `remote_repo_path`, `remote_log_glob` (e.g., `"build_logs/build_*.log"`).
- **`build` (`remote_ssh`):**
  - `host`, `port` (default `22`), `user`, `key_path`, `remote_source_dir`.
  - `env_bootstrap`: shell snippet sourced before build/clean/triage (e.g., `"source ~/.fw_build_env.sh"`), `extra_path` (optional `PATH` prefix).
  - `default_profile`: default build profile token.
  - `clean_cmd_template`: e.g. `"mk_clean {profile}"`.
  - `build_cmd_template`: e.g. `"mk_profile --cwd {profile} {env_flag} {extra_args}"`.
  - `env_map`: mapping of `--env` names to flags (e.g., `{"dev": "BUILD_ENV=dev", "prod": "BUILD_ENV=prod"}`).
  - `triage_cmd`: remote triage command run inside `remote_source_dir` (e.g., `"mk_triage --cwd"`). `build_remote_ssh` executes it, captures raw stdout/stderr, and parses structured `TriageFinding(severity, file, line, message)` entries via configurable regex rules while always preserving `raw_output` in `triage_<ts>.json`.
  - `local_artifact_template`: path template to expected built artifact (e.g., `"../firmware-repo/targets/{profile}/firmware_update.img"`).
  - `fetch_mode`: `"local_mount"` (default — verifies already-mounted CIFS/NFS file locally) or `"scp"` (fetches `remote_artifact_template` to local `local_artifact_dir`).
- **`deploy` (`netlab_dut`):**
  - `netlab_bin`: path or executable name (default `"netlab"`).
  - `netlab_profile`: profile name passed via `--profile` (default `"physical"`).
  - `netlab_work_dir`: optional `--work-dir` pointing to the active `netlab` state directory.
  - `default_netns`: default DUT namespace (e.g., `"ns-pc"`, or `""` for host network).
  - `http_port` (default `8088`), `reboot_timeout_s` (default `180`), `allow_same_bank` (default `False`).
  - `use_sudo`: `"auto" | "always" | "never"` (default `"auto"`: wraps with `sudo -n` when `--netns` is non-empty and `os.geteuid() != 0`, preserving explicit `netlab_bin` path so virtualenv `$PATH` is never lost; fails with actionable `PrivilegeError` if `sudo -n` requires interactive password).
- **`verify` (`pytest`):**
  - Generic pytest runner suitable for both local test suites and external verification frameworks (e.g., an API validation repository running against the DUT over `netns`).
  - Options: `pytest_bin` (default `"pytest"`), `cwd` (working directory, default `"."`), `default_args` (list of extra CLI args such as profile/marker flags), `netns_arg` / `host_net_arg` (optional flag templates such as `"--netns"` / `"--no-netns"` forwarded when `--netns`/`--host-net` is passed), `use_sudo` (`"auto" | "always" | "never"`, default `"never"`), `junit_xml` (default `True` — passes `--junitxml=<evidence_dir>/junit_<ts>.xml` and parses `tests`/`passed`/`failed`/`errors`/`skipped` into `VerifyResult`), `artifact_args` (optional flag templates supporting `{evidence_dir}` placeholder for HTML reports, PCAP bundles, or session logs), and `test_root` (base directory for `--scenario <name>` resolution).
- **`verify` Multi-Suite Support (`verify.suites`):**
  - Single-suite projects configure `verify.adapter` + `verify.options` directly.
  - Multi-repository projects (such as a firmware workflow combining a network-lab suite and a REST API suite) may also declare `verify.default_suite` and `verify.suites.<name>` (each with its own `adapter`, `enabled`, and `options`).
  - `devflow verify --suite <name>` runs a specific suite; `devflow verify --all-suites` runs all enabled suites sequentially and attaches every suite's structured evidence into the same work-item run and Acceptance Report.
- **`verify` (`netlab`):**
  - `netlab_bin`, `pytest_bin` (default `"pytest"`), `netlab_profile`, `netlab_work_dir`, `default_netns`, `use_sudo` (default `"auto"`).
  - `scenario_root`: directory containing scenario tests (resolved relative to project root or absolute path, e.g., `"../netlab/tests/scenarios"`).
  - Scenario name resolution for `--scenario <name>`: (1) exact existing path -> (2) `<scenario_root>/<name>` -> (3) `<scenario_root>/test_<name>.py` -> (4) `<scenario_root>` filtered with `-k <name>`.
  - Passes `--artifact-dir <run_evidence_dir>/netlab_<ts>` to `pytest` so `netlab` reads `state/topology.json` from `--work-dir` while writing `Scorecard` JSON and `captures/manifest.json` deterministically into `devflow`'s evidence directory.

Example `devflow.yaml` (generic, sanitized, showing multi-suite firmware + network-lab + API verification):

```yaml
schema_version: 1
project:
  name: "gateway-firmware"
  type: "firmware"

workflow:
  state_dir: ".devflow"
  require_approval: ["analyze", "plan"]

source:
  adapter: "git"
  options:
    repo_path: "../firmware-repo"

build:
  adapter: "remote_ssh"
  options:
    default_profile: "default"
    clean_cmd_template: "fw_clean {profile}"
    build_cmd_template: "fw_build --cwd {profile} {env_flag} {extra_args}"
    triage_cmd: "fw_triage --cwd"
    fetch_mode: "local_mount"
    local_artifact_template: "../firmware-repo/targets/{profile}/firmware_update.img"

deploy:
  adapter: "netlab_dut"
  options:
    netlab_profile: "physical"
    netlab_work_dir: "../netlab"
    default_netns: "ns-pc"
    use_sudo: "auto"
    http_port: 8088
    reboot_timeout_s: 180

verify:
  default_suite: "netlab"
  suites:
    netlab:
      adapter: "netlab"
      options:
        netlab_profile: "physical"
        netlab_work_dir: "../netlab"
        default_netns: "ns-pc"
        scenario_root: "../netlab/tests/scenarios"
        use_sudo: "auto"
    api:
      adapter: "pytest"
      options:
        cwd: "../api-validator"
        pytest_bin: "../api-validator/.venv/bin/pytest"
        test_root: "tests/api"
        default_args: ["-m", "api", "--profile", "dut.local"]
        netns_arg: "--netns"
        host_net_arg: "--no-netns"
        junit_xml: true
        artifact_args: ["--html", "{evidence_dir}/api_report.html", "--self-contained-html"]

report:
  adapter: "standard"
  options:
    formats: ["markdown", "json"]
```

Machine-specific SSH host/port/user/key and credentials stay strictly in gitignored `devflow.local.yaml`. For a pure Python or REST API repository, `devflow.yaml` simply selects `build.adapter: "command"`, `deploy.adapter: "noop"`, and `verify.adapter: "pytest"` with zero code changes.

### 5.5 CLI Surface & Exit Codes

**Global flags:**
- `--config <path>` (override `devflow.yaml`)
- `--run <id>` (target specific run instead of active run)
- `--json` (emit strict single JSON payload on stdout)
- `--no-color` (disable ANSI styling)
- `--dry-run` / `-n` (preview commands without side effects)
- `-v` / `--verbose` (detailed command/debug logging)
- `-l` / `--log-file <path>` (write ANSI-stripped transcript)

**Subcommands:**
- **Project setup:** `devflow init [--preset generic|python|firmware-netlab]`
- **5-Stage Run & Artifact Management:**
  - `devflow run create <title> [--id <id>]`
  - `devflow run list` / `devflow run use <id>` / `devflow run show [<id>]`
  - `devflow stage start <stage>`
  - `devflow stage submit <stage> [--artifact <path>] [--note <text>] [--force --reason <why>]`
  - `devflow stage approve <stage> [--by <reviewer>] [--note <text>]`
  - `devflow stage reject <stage> --reason <text>`
- **Independent Execution & Verification (auto-records evidence if a run is active):**
  - `devflow status [--netns <ns> | --host-net]`
  - `devflow build [--profile <p>] [--clean] [--env <e>] [--triage] [--extra <args>]`
  - `devflow deploy [--image <path>] [--no-reboot] [--allow-same-bank] [--timeout <s>] [--port <p>] [--netns <ns> | --host-net]` (alias: `upgrade`)
  - `devflow verify [--suite <name> | --all-suites] [--probe | --stats | --scenario <name>] [--netns <ns> | --host-net] [--extra <args>]`
  - `devflow pipeline [--profile <p>] [--clean] [--skip-deploy] [--allow-same-bank] [--suite <name> | --all-suites] [--scenario <name>] [--netns <ns> | --host-net]`
- **Reporting & AI Introspection:**
  - `devflow report generate [--output <dir>] [--format md|json|both] [--force --reason <why>]`
  - `devflow schema` (emits JSON schema version, stage list, exit code map, and command catalog for AI agents)

**Semantic Exit Codes:**
- `0`: Success
- `1`: Execution failure (build failed, deploy/bank-switch failed, verification failed, unexpected runtime error)
- `2`: Configuration, privilege, or CLI usage error (`ConfigError`, `PrivilegeError`)
- `3`: Workflow gate blocked or human approval required (`GateBlockedError`)
- `4`: Target or remote host unreachable / authentication error (`ConnectivityError`)

### 5.6 Console Presentation & Logging Architecture

- All terminal rendering flows exclusively through the `ConsolePresenter` port (`TerminalPresenter` vs `JsonPresenter`). Domain and application services **never** call `print()` directly.
- **`TerminalPresenter` (stdlib-only):**
  - Renders clean, flat, copy-paste-friendly status summaries, 5-stage progress lists, triage findings, and acceptance cards without box-drawing characters that break long file paths or command output.
  - Emits concise conditional ANSI color badges (`PASS`, `FAIL`, `WARN`, `STALE`, `INFO`) when stdout/stderr is a TTY and `NO_COLOR` / `--no-color` is not set; automatically degrades to plain text when piped or redirected.
  - Routes structured views to stdout and live step progress/streaming diagnostics to stderr.
- **`JsonPresenter`:**
  - Buffers structured command outcome and prints exactly one valid JSON document (`{"schema_version": 1, "command": "...", "ok": true|false, "exit_code": 0, "data": {...}, "warnings": [...], "error": null|{...}}`) to stdout.
  - Suppresses human banners completely; optional `--verbose` diagnostics go strictly to stderr.

---

## 6. Architecture — Part 2: `netlab` Targeted DUT & Pytest Extension

All additions strictly obey `.ai/conventions.md` (layering, frozen dataclasses, `CommandRunner`, `ProcessSupervisor`, `preserve_sudo_owner()`, `schema_version: 1`, vendor-neutrality).

### 6.1 Capability & Protocol Extensions
- **`src/netlab/dut/capabilities.py`:** Add `PROBE = "PROBE"` and `FIRMWARE_UPGRADE = "FIRMWARE_UPGRADE"`.
- **`src/netlab/dut/interface.py`:** Add frozen value objects:
  - `ProbeResult(reachable, rtt_ms, hostname, os_name, uname, tools_available, tools_missing)`
  - `BootState(active_bank, sequence, raw_output)`
  - `UpgradeRequest(image_path, http_port=8088, reboot=True, reboot_timeout_s=180.0, netns=None, allow_same_bank=False)`
  - `UpgradeResult(image_name, image_bytes, pre_boot, post_boot, bank_switched, rebooted, reboot_recovery_s)`
  - Extend `SystemFacade` protocol with `probe()`, `get_boot_state()`, and `upgrade_firmware(request: UpgradeRequest)`.
  - Update `NoopDutAdapter` (fails clearly via `require()`) and `ManualDutAdapter` (delegates to non-TTY-safe `prompt_operator()`).
- **`src/netlab/exceptions.py`:** Add `DutConnectivityError(NetlabError)` and `DutUpgradeError(NetlabError)` so the CLI can classify connectivity vs execution failures cleanly without parsing strings.

### 6.2 Config-Driven `DutConfig` & `ssh-generic` Adapter
- **`src/netlab/config/models.py` (`DutConfig`):** Extend with optional, vendor-neutral fields (all defaulted for 100% backward compatibility):
  - `netns: str = ""`
  - `http_port: int = 8088`
  - `remote_tmp_dir: str = "/var/tmp"`
  - `probe_tools: tuple[str, ...] = ("curl", "ip", "ss", "ping")`
  - `bootstate_cmd: str = ""`
  - `bootstate_bank_regex: str = ""`
  - `bootstate_seq_regex: str = ""`
  - `flash_cmd_template: str = ""`
  - `flash_success_markers: tuple[str, ...] = ()`
  - `download_cmd_template: str = "rm -f {remote_image} && curl -f -s -S -o {remote_image} {url}"`
  - `image_prepare_cmd: str = ""` (optional local preprocessor hook using `{input}` and `{output}` placeholders; `netlab` creates a managed temp directory for `{output}`, serves `{output}` if present, fails clearly if `{output}` is not created, and cleans up the temp directory in `finally`).
- **`src/netlab/dut/adapters/ssh_generic.py` (`SshGenericDutAdapter`, registered as `"ssh-generic"`):**
  - Wraps `SshTransport` over either `NetnsRunner(inner=runner, netns=...)` or `runner` directly (host network).
  - **`probe()`:** Runs ICMP ping (best-effort RTT) + SSH probe payload verifying auth, `uname`, `hostname`, OS release, and availability of `probe_tools`; raises `DutConnectivityError` if SSH auth/reachability fails.
  - **`collect_telemetry()`:** Collects uptime/load, memory summary, interface link/counters, and optional `get_boot_state()`.
  - **`get_boot_state()`:** Executes `bootstate_cmd` and parses `active_bank` + `sequence` using configured regexes.
  - **`upgrade_firmware(request)`:**
    1. Validate local image exists and is non-empty; if `image_prepare_cmd` is configured, invoke it with `{input}` and managed `{output}` temp path (cleanup guaranteed in `finally`).
    2. Inspect `pre_boot = get_boot_state()` (if `bootstate_cmd` configured).
    3. Resolve host source IP routed to `dut.host` (`ip -4 route get <dut.host>`) inside target `netns` or host.
    4. Spawn transient `python3 -m http.server <port> --directory <serve_dir>` via `ProcessSupervisor`, wait until listening (`wait_port_listening`), wrapped in `try/finally` so the server is always terminated and reaped on errors or `Ctrl+C`.
    5. Transfer image via `download_cmd_template` and verify exact byte size on DUT (`stat -c %s` with `ls -l` fallback).
    6. Execute `flash_cmd_template` and verify at least one `flash_success_markers` matches (if configured); remove remote temp image and stop HTTP server immediately.
    7. If `request.reboot` is true: trigger `sync; sync; reboot`, wait grace window, poll ICMP + SSH readiness until `reboot_timeout_s` (raising `DutConnectivityError` on timeout), then inspect `post_boot` and evaluate `bank_switched`.
    8. **Hard-fail on unchanged bank (decided by user):** When `bootstate_cmd` is configured, `request.reboot` is true, and `pre_boot.active_bank == post_boot.active_bank` (both known), raise `DutUpgradeError` unless `request.allow_same_bank` is true.
  - Under `--dry-run`, zero files are modified, no HTTP daemon is spawned, and no SSH commands execute remotely.

### 6.3 `netlab dut` CLI Subcommand & Structured JSON Error Contract (Architect Call)
Add `dut` subcommand group in `src/netlab/cli/main.py`:
- `netlab dut probe [--netns <ns> | --host-net] [--json]`
- `netlab dut status [--netns <ns> | --host-net] [--json]`
- `netlab dut upgrade <image> [--netns <ns> | --host-net] [--port <p>] [--no-reboot] [--allow-same-bank] [--timeout <s>] [--dry-run] [--json]`

**Privilege behavior:** When `--netns <ns>` is active, require root (`PrivilegeError` fast-fail unless `--dry-run`); when `--host-net` is active, non-root execution is allowed.

**Structured `--json` Error & Exit-Code Contract (for `netlab dut ... --json`):**
On any `NetlabError` when `--json` is set, emit a single JSON document to `stdout`:
```json
{
  "schema_version": 1,
  "ok": false,
  "error": {
    "kind": "config | privilege | connectivity | execution",
    "message": "Human-readable error description"
  }
}
```
Exit codes for `netlab dut`:
- `0`: Success
- `1`: Execution / upgrade failure (`DutUpgradeError`, generic `NetlabError`)
- `2`: Config or privilege error (`ConfigError`, `PrivilegeError`)
- `4`: DUT unreachable or SSH authentication/timeout error (`DutConnectivityError`)

### 6.4 `netlab` Pytest `--artifact-dir` Option (Architect Call)
Extend `src/netlab/pytest_plugin.py` with an optional `--artifact-dir <path>` CLI flag:
- Preserves existing behavior when omitted (`<work_dir>/artifacts/run_<UTC_stamp>/`).
- When provided, `validate_existing_topology()` still reads `state/topology.json` from `--work-dir`, while `run_artifact_dir` writes `Scorecard` JSON and `captures/manifest.json` directly into `<artifact_dir>` (with `preserve_sudo_owner()`).
- Gives `devflow verify --scenario` a race-free, deterministic artifact directory without scanning shared `artifacts/run_*` folders.

---

## 7. Cross-Repo Integration Contract (`devflow` <-> `netlab`)

`devflow` never imports `netlab` internals. Integration occurs strictly through CLI invocation and versioned JSON contracts (`schema_version: 1`):

1. **DUT Probe (`devflow status` & `devflow verify --probe`):**
   - Calls `netlab --profile <p> [--work-dir <d>] dut probe [--netns <ns>|--host-net] --json`.
   - Consumes `{"schema_version": 1, "ok": bool, "probe": {...}, "boot_state": {...}, "error": ...}`.
2. **DUT Telemetry (`devflow verify --stats`):**
   - Calls `netlab --profile <p> [--work-dir <d>] dut status [--netns <ns>|--host-net] --json`.
   - Consumes `{"schema_version": 1, "ok": bool, "telemetry": {...}, "boot_state": {...}, "error": ...}`.
3. **DUT Firmware Upgrade (`devflow deploy` / `upgrade`):**
   - Calls `netlab --profile <p> [--work-dir <d>] dut upgrade <image> [--netns <ns>|--host-net] [--port <p>] [--no-reboot] [--allow-same-bank] [--timeout <s>] --json`.
   - Consumes `{"schema_version": 1, "ok": bool, "upgrade": {"image_name": ..., "image_bytes": ..., "pre_boot": ..., "post_boot": ..., "bank_switched": bool, "rebooted": bool, "reboot_recovery_s": float}, "error": ...}`.
4. **Scenario Verification (`devflow verify --scenario <name>`):**
   - Calls `pytest <resolved_target> --profile <p> [--work-dir <d>] --artifact-dir <evidence_dir>/netlab_<ts> ...` via `CommandRunner` (with `SudoRunner` when `use_sudo` activates).
   - Reads the resulting `Scorecard` JSON (`schema_version: 1`) and `captures/manifest.json` (`schema_version: 1`) directly from `<evidence_dir>/netlab_<ts>`.

---

## 8. Testing & Verification Strategy

- **Offline Non-Root Unit Suites (`pytest tests/unit -v`):**
  - `netlab`: unit tests for `SshGenericDutAdapter` (probe parsing, telemetry, bootstate parsing, `image_prepare_cmd` temp cleanup, upgrade happy path, size mismatch cleanup, flash marker failure, hard-fail on unchanged bank, `--allow-same-bank`, reboot timeout, `--no-reboot`, `--dry-run`), `netlab dut` CLI JSON success/error payloads & exit codes, `pytest_plugin` `--artifact-dir` isolation, and `Noop`/`Manual` adapter updates.
  - `devflow`: unit tests for 5-stage state machine (non-blocking execution, formal checkpoint gates, `STALE` downstream invalidation, `--force --reason` override logging), atomic `FileStateStore`, 5-layer config loader & per-adapter strict `options` validation, `SudoRunner` non-interactive handling, `TerminalPresenter` (TTY color vs `--no-color` plain output), `JsonPresenter` (strict `json.loads()` with zero ANSI leakage), every built-in adapter (`git`, `command`, `remote_ssh`, `noop`, `pytest`, `netlab`, `netlab_dut`, `report_standard`), and end-to-end CLI dispatch with `FakeCommandRunner`.
- **Contract Tests:** Golden `schema_version: 1` JSON fixtures (success and error payloads) verifying `devflow`'s `netlab` adapters against exact `netlab dut --json`, `Scorecard`, and `manifest.json` shapes without live hardware.
- **TDD Discipline:** Every module starts with failing unit tests before implementation.

---

## 9. Decisions Made vs. Left to the Builder

### Decided by User
- Approach C: separate standalone `devflow` repository + targeted DUT operations extension in `netlab`.
- Full 5-stage SDLC state and artifact management (`analyze -> plan -> develop -> test -> report`) from v1.
- Deterministic core operable manually by humans without AI, while providing an AI-agent-friendly CLI/JSON contract.
- Independent, composable command execution (execution commands never blocked by upstream stage gates).
- Hard-fail when DUT fails to switch partition bank after upgrade + reboot (with `--allow-same-bank` override).
- Keep console logging simple, lightweight, and easy to read/parse (stdlib-only presentation rather than `rich`).
- Emphasize clean software architecture for maintainability, extensibility, and testability.

### Architect Calls (Please Review & Override If Desired)
1. **New repository path & name:** `../devflow` (package and CLI command: `devflow`).
2. **CLI framework & minimal deps:** Python stdlib `argparse` and stdlib `TerminalPresenter` in `devflow` (runtime dependency: `pyyaml>=6.0` only, matching `netlab`).
3. **Privilege boundary:** `devflow` always runs non-root; `netlab` / `netlab_dut` adapters use selective `sudo -n` (`use_sudo: "auto"`) with explicit `netlab_bin`/`pytest_bin` paths when root is required.
4. **Config schema for plugins:** Fixed common fields + nested `options:` mapping validated strictly by each selected adapter (`DEVFLOW_<SECTION>__OPTIONS__<KEY>` env overrides).
5. **Formal gate & `STALE` defaults:** `require_approval: ["analyze", "plan"]` enforced only on formal `stage submit` / `report generate` (overridable via `--force --reason`), with automatic downstream `STALE` marking after `stage reject` or a newer `build`/`deploy`.
6. **`netlab` pytest `--artifact-dir` & `dut --json` error schema:** Add `--artifact-dir` to `netlab`'s `pytest_plugin.py` for deterministic `Scorecard`/capture discovery, and emit structured `{"schema_version": 1, "ok": false, "error": {...}}` JSON + exit codes (`1`/`2`/`4`) from `netlab dut --json`.
7. **`image_prepare_cmd` contract:** Managed `{input}` -> `{output}` temp directory in `netlab`, always cleaned in `finally`.
8. **Implementation order:**
   - **Milestone 1:** `netlab` DUT capabilities, `ssh-generic` adapter, `netlab dut` CLI, `pytest_plugin` `--artifact-dir` + unit tests.
   - **Milestone 2:** `devflow` standalone repository (core domain/state machine, config, Terminal/JSON presenters, all built-in adapters, CLI, companion `SKILL.md`, unit & contract tests).
   - **Milestone 3:** End-to-end integration validation & sample project config connecting `devflow` to `netlab`.

### Left to the Builder
- Exact Markdown templates for `01_requirements.md`, `02_plan.md`, and `05_acceptance_report.md` (must include metadata headers, stage status table, evidence links, and gate-override warnings).
- Internal helper decomposition inside individual adapters and ANSI color/alignment formatting inside `TerminalPresenter`.
- Default regex presets for build-log triage when `triage_command` is not configured.
