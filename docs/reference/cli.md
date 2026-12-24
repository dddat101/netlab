# CLI & Pytest Reference

`netlab` provides two complementary entry points sharing the same core library:
- **`netlab` CLI** (`netlab` or `PYTHONPATH=src python3 -m netlab`): persistent lab infrastructure lifecycle.
- **`pytest` plugin** (`src/netlab/pytest_plugin.py`, auto-loaded via `tests/conftest.py`): deterministic test execution with fixture injection and Scorecard assertions.

---

## 1. `netlab` CLI Global Options

```bash
netlab [--profile <name|path>] [--work-dir <dir>] [--debug|-v] [-l|--log-file <path>] <command> [options]
```

| Flag | Default | Description |
| :--- | :--- | :--- |
| `--profile` | `virtual` | Built-in profile name (`virtual`, `physical`, `coex`) or path to a custom YAML file. |
| `--work-dir` | Repo root | Overrides the base directory for `state/`, `logs/`, `captures/`, and `artifacts/`. |
| `--debug`, `-v` | `false` | Prints every executed OS command to stderr. |
| `-l`, `--log-file <path>` | `None` | Tees all `stdout` and `stderr` output (ANSI-stripped, `0644`, sudo ownership preserved) to a log file. Accepted both before and after any subcommand. |

---

## 2. `netlab` Subcommands

### `netlab setup`

Deploys the configured network topology (`virtual`, `physical`, or `coex`) and writes `state/topology.json` atomically. Requires root unless `--dry-run` is set.

```bash
sudo netlab [--profile <profile>] setup [options]
```

| Flag | Description |
| :--- | :--- |
| `--virtual` / `--physical` (`--single`) / `--coex` | Override `topology.mode` from the profile. |
| `--wan-dhcp` / `--no-wan-dhcp` | Override `wan.dhcp_enable` for this setup. |
| `--lan-dhcp` (`--dhcp-client`) / `--no-lan-dhcp` (`--static-lan`) | Override `lan.dhcp_client` for this setup. |
| `--wan-internet` / `--no-wan-internet` | Override `wan.internet_enable` to attach or omit the L3-isolated double-NAT IPv4 Internet uplink for `ns-wan`. Pre-validates uplink safety before mutating physical NICs; passing `--wan-internet` in `coex` mode raises `ConfigError`. |
| `--dry-run`, `-n` | Preview commands without mutating namespaces, links, files, or processes (non-root allowed). |
| `--allow-default-route` | **Unsafe override:** allow attaching the host's default-route interface. |

### `netlab cleanup`

Tears down the topology (requires root unless `--dry-run`) **or** selectively purges runtime output directories (non-root allowed, leaves topology intact).

```bash
# Non-root data purge (keeps running topology intact)
netlab cleanup {logs|captures|artifacts|data}

# Full topology teardown (requires root unless --dry-run)
sudo netlab [--profile <profile>] cleanup [options]
```

| Flag / Argument | Description |
| :--- | :--- |
| `logs` / `captures` / `artifacts` / `data` | Optional positional target for non-root data purge (`data` purges all three directories). |
| `--restore`, `-r` | Return physical NICs to NetworkManager (`managed yes`, `up`). |
| `--down`, `-d`, `--no-restore` | Flush and set physical test NICs `down` (host default-route NICs are always skipped). |
| `--logs`, `--captures`, `--artifacts` | Also purge the specified output directory during teardown. |
| `--all`, `-a` | Tear down topology and purge `logs/`, `captures/`, and `artifacts/`. |
| `--dry-run`, `-n` | Preview cleanup commands without killing processes or deleting links/files. |

### `netlab wan`

Manages upstream WAN DHCPv4, DHCPv6, Router Advertisement (`radvd`), authoritative local WAN DNS (`dnsmasq` port `53`), the built-in dual-stack TFTP server (`tftp-wan`, UDP port `69`), and the opt-in L3-isolated WAN Internet uplink (`v-wan-inet` <-> `eth-inet`) inside `ns-wan`.

```bash
sudo netlab [--profile physical] wan start [--backend auto|kea|dnsmasq] [--json]
sudo netlab [--profile physical] wan stop
netlab [--profile physical] wan status [--json]
sudo netlab [--profile physical] wan internet on [--uplink <iface>] [--dry-run] [--json]
sudo netlab [--profile physical] wan internet off [--dry-run] [--json]
netlab [--profile physical] wan internet status [--json]
```

Toggling `wan internet on|off` validates that `--uplink` (or the auto-detected uplink) holds a host IPv4 default route and does not collide with lab NICs/bridges, and automatically restarts `dnsmasq-dns` if it is running (emitting `[WARN]` on `stderr` and `"warnings"` in `--json` if DNS restart fails) so upstream DNS forwarding updates live without tearing down the topology. `netlab wan internet status` runs non-root. `netlab wan start` preserves live WAN Internet state (`state/wan-internet.json` or active topology status) when present.

### `netlab dhcp`

Manages LAN DHCP client daemons (`udhcpc` primary with generated `state/udhcpc_hook.sh`, `dhclient` fallback, optional IPv6 `dhclient -6`) inside client namespaces.

```bash
sudo netlab [--profile physical] dhcp {start|renew|stop|release} [target] [--json]
netlab [--profile physical] dhcp status [--json]
```

Supported `target` values: `all` (default), `pc`, `pc2`, `stb`, `wlan`, `phone`, or an explicit namespace name (e.g., `ns-pc`).

### `netlab status`

Read-only inspection of `state/topology.json`, namespaces, IPv4/gateway addresses (when run with `sudo`), WAN daemon PIDs, and WAN Internet uplink state (`ACTIVE` / `INACTIVE`). Non-root supported.

```bash
netlab [--profile virtual] status [--wifi|-w] [--json]
```

| Flag | Description |
| :--- | :--- |
| `--wifi`, `-w` | Filter namespace table to wireless client namespaces (`ns-wlan*`, `ns-phone*`). |
| `--json` | Emit machine-readable JSON with `"schema_version": 1`. |

### `netlab diagnose`

Non-destructive pre-flight check verifying core networking binaries (`ip`, `tc`, `iptables`, `iperf3`, `tcpdump`, `ss`, `python3`), optional WAN/LAN daemons, root status, host default-route NIC safety, and (when `wan.internet_enable: true`) WAN Internet uplink interface readiness (`wan:internet_uplink`). Non-root supported.

```bash
netlab [--profile physical] diagnose [--json]
```

### `netlab dut`

Vendor-neutral DUT connectivity probe, runtime telemetry, and dual-bank firmware upgrade commands backed by `DutControl` (including the config-driven `ssh-generic` adapter).

```bash
netlab [--profile physical] dut probe   [--netns <ns> | --host-net] [--dry-run|-n] [--json]
netlab [--profile physical] dut status  [--netns <ns> | --host-net] [--dry-run|-n] [--json]
netlab [--profile physical] dut upgrade <image> [--netns <ns> | --host-net] [--port <p>] [--no-reboot] [--allow-same-bank] [--timeout <sec>] [--dry-run|-n] [--json]
```

| Flag | Description |
| :--- | :--- |
| `--netns <ns>` | Reach DUT via Linux network namespace (requires root unless `--dry-run`). |
| `--host-net` | Reach DUT directly over the host network stack (non-root supported). |
| `--port <p>` | Ephemeral HTTP deployment server port (overrides `dut.http_port`). |
| `--no-reboot` | Flash inactive bank and commit without triggering DUT reboot. |
| `--allow-same-bank` | Do not fail if the active boot bank remains unchanged after reboot. |
| `--timeout <sec>` | Post-reboot ICMP/SSH recovery timeout in seconds (default: `180`). |
| `--dry-run`, `-n` | Preview commands without SSH execution, HTTP server startup, or disk mutations. |
| `--json` | Emit a single `schema_version: 1` JSON document on `stdout` (`ok: true\|false`); errors emit `{"schema_version": 1, "ok": false, "error": {"kind": "...", "message": "..."}}` with empty `stderr`. |

Semantic exit codes for `netlab dut`: `0` (success), `1` (execution / `DutUpgradeError`), `2` (`ConfigError` / `PrivilegeError`), `4` (`DutConnectivityError`).

### `netlab cwmp`
Manage pure-Python CWMP mock servers, GenieACS Docker stack + Dual-Vantage WAN interconnect, debug filters, logs, and RPC latency analysis (see [CWMP Operational Guide](../subsystems/cwmp/README.md)):

```bash
sudo netlab cwmp up [--backend mock|genieacs] [--mode auto|netns|host] [--dry-run] [--json]
sudo netlab cwmp down [--backend mock|genieacs|all] [--dry-run] [--json]
netlab cwmp status [--backend mock|genieacs] [--json]
sudo netlab cwmp link-wan [--ns <name>] [--bridge <name>] [--dry-run] [--json]
sudo netlab cwmp unlink-wan [--dry-run] [--json]
netlab cwmp debug [status|on|off|<filter>] [--json]
netlab cwmp logs [cwmp|proxy|mock|clean] [--lines 50]
netlab cwmp latency [--log <path>] [--rpc <name>] [--json]
```

---

## 3. `pytest` Plugin Reference

### CLI Options

| Option | Default | Effect |
| :--- | :--- | :--- |
| `--profile <name\|path>` | `virtual` | Lab profile name or YAML path. |
| `--auto-setup` | `false` | Run `TopologyManager.setup()` before the session and guarantee `cleanup()` afterward. Without this flag, `pytest` validates `state/topology.json` and fails fast if missing or mismatched. |
| `--work-dir <dir>` | Repo root | Override runtime directory for state, logs, captures, and artifacts. |
| `--artifact-dir <dir>` | `None` | Write run Scorecards and `captures/manifest.json` directly into `<dir>` while keeping `state/topology.json` resolution inside `--work-dir`. |
| `--bitrate <rate>` | Profile default | Override `wire_rate.bitrate` (e.g., `200M`, `950M`, `1G`). |
| `--duration <sec>` | Profile default | Override `wire_rate.duration_s`. |
| `--omit <sec>` | Profile default | Override `wire_rate.omit_s` (`iperf3 -O`). |
| `--unicast-mode <mode>` | Profile default | `sequential` or `concurrent`. |
| `--engine <engine>` | Profile default | `auto`, `iperf3`, or `python`. |
| `--remote` | `false` | Execute LAN `iperf3` client on `remote.host` over SSH (`iperf3` only in Phase 1). |
| `--remote-dev <iface>` | Profile default | Override `remote.lan_dev` passed to `iperf3 --bind-dev`. |
| `--snaplen <bytes>` | Profile default | Override `capture.snaplen` (`0` for full packets). |
| `--no-capture` | `false` | Disable `tcpdump` captures for the session. |
| `--dry-run` | `false` | Use `DryRunRunner` (no OS mutations, no root required, no artifacts written). |
| `--strict-warnings` | `false` | Treat `Verdict.WARN` Scorecards as test failures instead of warnings. |
| `--netlab-log <path>` | `None` | Tees full pytest session output (`stdout`, `stderr`, terminal report, Terminal Cards, ANSI-stripped) to a log file. (`-l` and `--log-file` remain pytest built-ins.) |
| `--cwmp-backend <mock\|genieacs>` | Profile default | Override `cwmp.backend` for CWMP scenarios. |

### Markers

Defined in `pyproject.toml`:

- `unit`: Offline non-root unit tests (`pytest -m unit` or `pytest tests/unit`).
- `scenario`: Live or virtual lab test scenarios (`pytest -m scenario`).
- `wire_rate`: Wire-Rate suite (`TC-WR-01` and `TC-WR-02`).
- `unicast`: Bidirectional UDP unicast scenario (`TC-WR-01`).
- `multicast`: IPv4 multicast forwarding scenario (`TC-WR-02`).
- `url_filtering`: Live HTTP/HTTPS TLS SNI/DNS URL filtering data-plane scenario.
- `cwmp`: CWMP (TR-069) protocol (`TC-CWMP-01..05`) and live DUT interworking (`TC-CWMP-LIVE-01`) scenarios.

### Session Fixtures

| Fixture | Type | Purpose |
| :--- | :--- | :--- |
| `lab_config` | `LabConfig` | Merged, validated immutable configuration for the session. |
| `command_runner` | `CommandRunner` | `DryRunRunner` when `--dry-run`, otherwise `LocalRunner`. |
| `process_supervisor` | `ProcessSupervisor` | Context-managed supervisor guaranteeing all spawned children are reaped on exit. |
| `lab_topology` | `TopologyState` | Enforces root check (unless `--dry-run`) and validates existing topology or manages `--auto-setup`. |
| `dut_control` | `DutControl` | Vendor-neutral DUT adapter instantiated via `create_dut(lab_config.dut, runner=command_runner, supervisor=process_supervisor)`. |
| `run_artifact_dir` | `Path` | Per-run directory `artifacts/run_<YYYYMMDDTHHMMSSZ>/` or explicit `--artifact-dir` (ownership preserved under `sudo`). |
| `capture_manager` | `CaptureManager` | Multi-point `tcpdump` capture manager writing `captures/manifest.json` on teardown. |
| `cwmp_manager` | `CwmpServiceManager` | Unified mock/GenieACS CWMP service controller. |
| `cwmp_nbi` | `GenieAcsNbiClient` | Pure-Python GenieACS Northbound REST API client (`:7557`). |
| `dry_run`, `strict_warnings` | `bool` | Parsed boolean flags for scenario logic and verdict assertions. |

---

## 4. Error Hierarchy & Exit Codes

All domain errors inherit from `NetlabError` (`src/netlab/exceptions.py`). When raised in the `netlab` CLI, the error message is printed cleanly to stderr and the process exits with a non-zero status:

- `ConfigError`: Invalid YAML key, CIDR, port, bitrate, or unknown DUT platform.
- `PrivilegeError`: Mutating operation, `--netns` DUT call without root, or non-root purge permission failure requiring `sudo`.
- `SafetyError`: Host default-route NIC safety guardrail violation.
- `DutConnectivityError`: DUT SSH/ICMP unreachable, authentication failure, or reboot recovery timeout (exit code `4` on `netlab dut`).
- `DutUpgradeError`: Firmware transfer mismatch, flash failure, missing prepare output, or unchanged partition bank rollback (exit code `1` on `netlab dut`).
- `CommandError`: Underlying OS or SSH command exited non-zero (retains `argv`, `returncode`, `stdout`, `stderr`).
- `CaptureError`: Failed `tcpdump` start/stop or empty `CapturePoint` list.
- `ManualActionRequiredError`: `ManualDutAdapter` invoked in a non-TTY session.
