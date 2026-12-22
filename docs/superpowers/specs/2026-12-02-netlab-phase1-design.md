# `netlab` Phase 1 Design Document — Standalone Multi-Platform Network Verification Lab

- **Date:** 2026-12-02
- **Target Repository:** `<netlab-root>` (greenfield, completely independent from existing lab repositories)
- **Phase 1 Scope:** Full Linux lab infrastructure parity (`setup`, `cleanup`, `wan`, `dhcp`, `status`, `diagnose`) + multi-platform DUT abstraction foundation + `pytest`-driven Wire-Rate Forwarding scenario (`TC-WR-01` Unicast & `TC-WR-02` Multicast)

---

## 1. Intent & Why

Current network verification workflows rely on large legacy Bash scripts (`>38k` lines across dozens of files) coupled to a single hardware vendor's CLI commands. While functional for existing tests, scaling to new device platforms, multi-vantage automated verification, and reliable CI testing hits three structural bottlenecks:

1. **Vendor Lock-In:** DUT control commands are mixed directly into test scenarios, preventing reuse across different chipset SDKs, OpenWrt, or REST-only commercial firmware.
2. **Bash Complexity Ceiling:** Large shell scripts (>1,000 lines) suffer from fragile quoting, `SIGPIPE`/pipeline traps, unstructured state passing, and poor offline unit-testability.
3. **Split Lifecycle Management:** Lab operations (`setup`, `cleanup`, `wan`, `dhcp`) and test execution (`scenarios`, PCAP capture, scoring) lack a unified typed configuration, process supervisor, and structured artifact contract.

`netlab` solves these from day one as a clean, standalone Python codebase that combines the best of both worlds:
- A dedicated **`netlab` CLI** for persistent lab infrastructure operations (`setup`, `cleanup`, `wan`, `dhcp`, `status`, `diagnose`).
- **`pytest`** as the scenario execution engine (lifecycle fixtures, markers, parametrization, teardown guarantees, JUnit/HTML reports) powered by the exact same `src/netlab/` library.

---

## 2. Goals, Non-Goals & Anti-Goals

### Goals (Phase 1)
- **Complete Infrastructure Parity:** Re-implement all Linux lab infrastructure capabilities cleanly in Python:
  - `virtual`, `physical` (`--single`), and `coex` (dual-LAN coexistence) topologies with idempotent setup, automatic rollback on error, and safe NIC restoration on cleanup.
  - Upstream WAN services in `ns-wan`: Kea DHCPv4 + Kea DHCPv6 (`IA_NA` + `IA_PD`) + `radvd` with automatic `dnsmasq` fallback, plus authoritative local WAN DNS (`netlab.test`, `*.invalid` instant `NXDOMAIN`).
  - Non-blocking LAN client DHCP daemons (`udhcpc` with `dhclient` fallback + optional DHCPv6) across LAN namespaces (`ns-pc`, `ns-pc2`, `ns-stb`, `ns-wlan*`, `ns-phone*`).
  - Non-root-friendly `netlab status` runtime inspector and non-destructive `netlab diagnose` pre-flight check (including default-route NIC safety guard).
- **Multi-Platform DUT Foundation:** Establish the `DutControl` / `Capability` / `DutTransport` interfaces plus `NoopDutAdapter` (for virtual/black-box runs) and `ManualDutAdapter` (for zero-day onboarding of any router via interactive prompts).
- **First End-to-End Scenario (`01_wire_rate` in `pytest`):**
  - `TC-WR-01`: 1024B bidirectional unicast wire-rate forwarding (`950 Mbps` per direction default, `0%` loss), supporting `sequential` and `concurrent` modes, local `ns-pc` and remote SSH `iperf3` client (`--remote`), `iperf3` primary engine + native Python UDP fallback, raw JSON retention, Scorecard JSON, and Terminal Card output.
  - `TC-WR-02`: 1024B multicast forwarding (`239.255.0.1:5003`, `80 Mbps`, `2000` packets, `30` warmup packets, `0%` loss) from `ns-wan` to `ns-stb`, with an automated IGMP proxy forwarder in `ns-dut` during `virtual` runs.
- **Deterministic Verification & Multi-Point Capture:**
  - Opt-in per-test multi-point PCAP capture (`tcpdump --immediate-mode`, standard `.pcap` format) across WAN and LAN namespaces with configurable snaplen (`96` bytes default for wire-rate) and structured `manifest.json`.
  - 100% offline unit test coverage using `FakeCommandRunner` (no `sudo` required), plus full `virtual`-mode end-to-end verification on this Linux host.

### Non-Goals (Phase 1)
- Porting legacy Wi-Fi, VoIP, QoS, Band Steering, or Wi-Fi 7 scenarios (`02`–`13`) — deferred to Phase 2+.
- Implementing vendor-specific DUT CLI adapters (e.g., proprietary wireless CLI or OpenWrt `uci` adapter) — Phase 1 defines the contracts and provides `NoopDutAdapter` + `ManualDutAdapter`; vendor adapters plug in during Phase 2.
- Implementing an RFC 6333 DS-Lite AFTR data-plane tunnel (`ip6tnl` + NAT44) inside `ns-wan` — Phase 1 `ds-lite` mode provides DHCPv6 Option 64 (`AFTR-Name`) + DNS AAAA advertisement only.
- Remote host `sysctl` tuning, remote `tcpdump`/SCP capture, or remote Python fallback execution over SSH — Phase 1 `--remote` runs `iperf3` only over SSH (verified offline via unit tests because the remote host is currently offline).
- Integrating REST API test suites from `gwapi` into `netlab` — `gwapi` remains untouched and independent.

### Anti-Goals (Failure Conditions Even If Code Works)
- **Hijacking the Host's Management/Internet NIC:** `netlab setup` must NEVER attach or flush the interface carrying the host's default route unless explicitly overridden by a dedicated unsafe flag.
- **Disrupting Persistent Lab Sessions:** Running `pytest` by default must NEVER tear down or mutate an existing lab topology; it fails fast if topology state is missing or mismatched, and only creates/cleans topology when `--auto-setup` is explicitly passed.
- **Orphaned Processes or Broken Host NICs After Interrupts:** Pressing `Ctrl+C` or hitting an exception during `setup` or a `pytest` run must never leave stray `iperf3`/`tcpdump`/`kea` processes or permanently down host NICs.
- **Hardcoded Vendor Commands in Scenarios:** Scenarios under `tests/scenarios/` must remain 100% vendor-agnostic.
- **Dependency Bloat:** Phase 1 uses only Python 3.10+, `pyyaml`, `pytest`, and standard Linux networking binaries (`ip`, `tc`, `iptables`, `iperf3`, `tcpdump`, `kea`/`dnsmasq`/`radvd`, `udhcpc`/`dhclient`).

---

## 3. Constraints & Operational Guardrails

1. **Independence:** Lives exclusively in `<netlab-root>`; never imports, sources, or modifies files in `<gwlab-root>` or `<gwapi-root>`.
2. **Linux Networking Compatibility:**
   - Uses `ip -j` (`iproute2` JSON output) for structured inspection of links, addresses, routes, and namespaces.
   - Disables IPv6 DAD (`dad_transmits=0`, `nodad`) on `ns-wan` addresses for deterministic instant readiness.
   - Handles Ubuntu AppArmor confinement for Kea (`apparmor_parser -R` best-effort) and configures stdout logging in Kea 3.0 configs to avoid log-path sandbox failures.
   - Uses `tcpdump --immediate-mode` writing standard `.pcap` files so short captures flush all packets before teardown without Linux `TPACKET_V3` 1000 ms block-buffer truncation and without requiring Wireshark/`dumpcap` as a hard dependency *(Design Call)*.
   - Applies host NIC protection: `assert_safe_test_interface()` checks `ip -j route show default` and aborts if a configured `wan_if`/`lan_if`/`lan2_if`/`stb_if` owns the host default route.
   - Manages NetworkManager cleanly (`nmcli dev set <if> managed no` on attach; `managed yes` + link UP + DHCP/reconnect on `cleanup --restore`).
3. **Privilege Model:**
   - `netlab setup`, `netlab cleanup` (topology teardown), `netlab wan start/stop`, `netlab dhcp start/renew/stop/release`, and live `pytest` wire-rate tests require root (`os.geteuid() == 0`), failing fast with a clear remediation message if unprivileged.
   - `netlab status`, `netlab diagnose`, `netlab cleanup logs|captures|artifacts|data`, `--dry-run`, and all unit tests under `tests/unit/` work without root.
4. **Sanitization & Language:** All source code, YAML configs, docs, and commit messages are 100% English and strictly vendor-neutral.

---

## 4. Approaches Considered

| Approach | Summary | Trade-offs | Decision |
| :--- | :--- | :--- | :---: |
| **1. Pure Python + Unified `CommandRunner` (`ip -j`, `tc`, daemons) + `pytest`** | All infra, drivers, traffic, capture, and evaluation live in `src/netlab/`. OS commands execute via a mockable `CommandRunner` (`Local`, `Netns`, `Ssh`, `DryRun`, `Fake`). | Minor subprocess overhead (~3–5 ms/call, ~1–2 s total setup); relies on standard `iproute2` JSON output. Delivers transparent `--dry-run`/`--debug` shell commands, zero heavy dependencies, seamless Remote SSH reuse, and 100% offline unit tests. | **Selected** |
| **2. Pure Netlink Python (`pyroute2`) + `pytest`** | Talks directly to Linux Netlink sockets via `pyroute2` for netns, bridges, veth, IP, and `tc`. | Heavy external dependency with kernel/`tc` quirks; still needs subprocesses for `iptables`, `nmcli`, `kea`, `dnsmasq`, `iperf3`, `tcpdump`; `--dry-run` cannot emit copy-pasteable `ip`/`tc` commands; cannot reuse Netlink for Remote SSH PCs. | Rejected |
| **3. Thin Bash Infra Helpers + Python CLI & `pytest`** | Keeps slimmed-down Bash scripts for `setup`/`wan`/`dhcp` and wraps them in Python CLI and `pytest`. | Preserves dual-language state management, weak rollback error propagation, and poor offline unit-testability of topology and DHCP logic. | Rejected |

**Why Approach 1 Was Selected:** It eliminates Bash maintenance ceilings while staying 100% native to Linux networking tools. Every command executed by `netlab` can be previewed via `--dry-run`, logged via `--debug`, run identically across local host / `ip netns exec` / Remote SSH PC, and unit-tested deterministically offline via `FakeCommandRunner`.

---

## 5. Architecture & Package Layout

```text
<netlab-root>/
├── pyproject.toml                   # Package metadata, console script `netlab`, pytest config
├── README.md
├── configs/
│   ├── profiles/
│   │   ├── base.yaml                # Canonical defaults (IPs, ports, rates, timeouts, namespaces)
│   │   ├── virtual.yaml             # Pure software simulation (ns-wan <-> ns-dut <-> LAN clients)
│   │   ├── physical.yaml            # Single-PC Dual-NIC hardware DUT template
│   │   └── coex.yaml                # Dual-LAN coexistence topology template
│   └── templates/
│       ├── kea-dhcp4.conf.in        # Standard placeholder templates (no external template engine)
│       ├── kea-dhcp6.conf.in
│       └── radvd.conf.in
├── docs/
│   └── superpowers/
│       └── specs/
│           └── 2026-12-02-netlab-phase1-design.md
├── src/netlab/
│   ├── __init__.py
│   ├── exceptions.py                # NetlabError hierarchy
│   ├── config/
│   │   ├── __init__.py
│   │   ├── models.py                # Frozen dataclasses: LabConfig, TopologyConfig, WanConfig, LanConfig, RemoteConfig, DutConfig, WireRateConfig, CaptureConfig
│   │   └── loader.py                # Layered YAML + local override + env + CLI precedence loader & validator
│   ├── runner/
│   │   ├── __init__.py
│   │   ├── command.py               # CommandResult, CommandRunner protocol, LocalRunner, NetnsRunner, SshRunner, DryRunRunner
│   │   └── supervisor.py            # ProcessSupervisor (background jobs, PID files, TERM->KILL escalation, ss port readiness polling)
│   ├── infra/
│   │   ├── __init__.py
│   │   ├── netlink_cli.py           # Typed wrappers around `ip -j`, `tc`, `iptables`, `sysctl`, `nmcli` over CommandRunner
│   │   ├── safety.py                # Default-route NIC guard, binary checks, root privilege checks
│   │   ├── topology.py              # TopologyManager: setup (virtual/physical/coex) with rollback stack, cleanup, atomic state/topology.json
│   │   ├── wan.py                   # WanServiceManager: Kea DHCPv4/v6 + radvd, dnsmasq fallback, authoritative local WAN DNS (port 53)
│   │   ├── dhcp_client.py           # LanDhcpManager: udhcpc (+ generated hook script) / dhclient v4+v6 start/renew/stop/release/status
│   │   ├── state.py                 # StateObserver: non-root runtime table (namespaces, bridges, IPs, daemons, leases, host Wi-Fi, remote)
│   │   └── diagnose.py              # PreflightDoctor: toolchain, daemons, NIC safety, privilege & connectivity report
│   ├── dut/
│   │   ├── __init__.py
│   │   ├── capabilities.py          # Capability enum
│   │   ├── transport.py             # DutTransport protocol + NullTransport, SshTransport
│   │   ├── interface.py             # DutControl, WifiControl, SystemControl, DiagnosticsControl protocols + normalized dataclasses
│   │   └── adapters/
│   │       ├── __init__.py
│   │       ├── noop.py              # NoopDutAdapter (virtual / pure black-box forwarding tests)
│   │       ├── manual.py            # ManualDutAdapter (interactive TTY prompt fallback)
│   │       └── registry.py          # Factory resolving DutConfig.platform -> DutControl instance
│   ├── capture/
│   │   ├── __init__.py
│   │   └── manager.py               # Multi-point tcpdump --immediate-mode CaptureManager (.pcap) + manifest.json
│   ├── traffic/
│   │   ├── __init__.py
│   │   ├── protocol.py              # Internal 20-byte big-endian PERF flow header (!4sIId), NAT hole-punch handshake, spin_sleep_until
│   │   ├── iperf3.py                # Iperf3Runner (server lifecycle, sequential/concurrent bidi, local netns & Remote SSH client)
│   │   ├── udp_engine.py            # Native zero-allocation UDP unicast & multicast sender/receiver (`python -m netlab.traffic.udp_engine`)
│   │   └── mcast_forwarder.py       # Userspace IGMP proxy / multicast forwarder for virtual ns-dut (`python -m netlab.traffic.mcast_forwarder`)
│   ├── eval/
│   │   ├── __init__.py
│   │   ├── scorecard.py             # Versioned Scorecard (schema_version=1), Verdict enum, CheckItem, atomic JSON writer
│   │   ├── wire_rate.py             # Iperf3 bidirectional consolidator + multicast evaluator
│   │   └── terminal_card.py         # Standardized ASCII/ANSI Terminal Card renderer
│   ├── cli/
│   │   ├── __init__.py
│   │   └── main.py                  # `netlab` CLI entry point (setup, cleanup, wan, dhcp, status, diagnose)
│   └── pytest_plugin.py             # Pytest CLI options, session/function fixtures, per-test capture & artifact hooks
└── tests/
    ├── conftest.py                  # Loads netlab.pytest_plugin
    ├── unit/                        # 100% offline, non-root unit tests using FakeCommandRunner
    └── scenarios/
        └── test_wire_rate.py        # [TC-WR-01] Unicast & [TC-WR-02] Multicast
```

---

## 6. Canonical Addressing Plan & Topology Semantics

### 6.1 Addressing Defaults (`configs/profiles/base.yaml`)
- **WAN Segment (`ns-wan`):**
  - IPv4: `10.10.0.1/24` (router `10.10.0.1`, DHCPv4 pool `10.10.0.100 - 10.10.0.200`)
  - IPv6: `2001:db8:10::1/64` + link-local `fe80::1/64` (`nodad`), DHCPv6 `IA_NA` pool `2001:db8:10::1000 - 2001:db8:10::1fff` (configurable down to single pinned IP `2001:db8:10::1000` per profile), DHCPv6 `IA_PD` pool `2001:db8:100::/56` delegated `/60`
  - Authoritative Local WAN DNS (`dnsmasq` port `53`): domain `netlab.test` (`netlab.test`, `wan.netlab.test`, `dual.netlab.test` -> `10.10.0.1` + `2001:db8:10::1`; `ipv4.netlab.test` -> `10.10.0.1`; `ipv6.netlab.test` -> `2001:db8:10::1`; `aftr.example.com` -> `2001:db8:10::1`; instant `NXDOMAIN` for `*.invalid`)
- **LAN Segment (Cell 1):**
  - DUT LAN gateway: `192.168.1.1/24`, IPv6 `2001:db8:100::1/64`
  - Host direct bridge management IP (`br-test-lan` in `physical`/`coex`): `192.168.1.250/24`
  - Endpoints: `ns-pc` (`192.168.1.10`), `ns-stb` (`192.168.1.20`), `ns-wlan2g` (`192.168.1.31`), `ns-wlan5g` (`192.168.1.32`), `ns-wlan6g` (`192.168.1.33`), `ns-phone1` (`192.168.1.41`), `ns-phone2` (`192.168.1.42`)
- **LAN Segment (Cell 2 — `coex` mode only):**
  - Auxiliary AP2 gateway: `192.168.2.1/24`, Host bridge IP (`br-test-lan2`): `192.168.2.250/24`, `ns-pc2` (`192.168.2.10/24`)

### 6.2 Three Topology Modes (`TopologyManager`)
1. **`virtual` (`netlab setup --virtual`):**
   - Pure software simulation creating `ns-wan`, `ns-dut`, `ns-pc`, `ns-stb`, `ns-wlan2g`, `ns-wlan5g`, `ns-wlan6g`, `ns-phone1`, `ns-phone2`.
   - `ns-wan` (`10.10.0.1/24`) <-> `ns-dut:eth-wan` (`10.10.0.100/24`) with 1 Gbps TBF shaping (`burst 512kb, latency 50ms`).
   - `ns-dut:br-lan` (`192.168.1.1/24`) with IPv4/IPv6 forwarding, `iptables MASQUERADE`, and bridge `mcast_snooping 1`.
   - Virtual client namespaces receive **static IPv4 addresses and default routes via `192.168.1.1`** (no LAN DHCP server runs inside `ns-dut`); `veth-dut-pc` has 1 Gbps TBF and `veth-dut-stb` has 100 Mbps TBF (`burst 512kb, limit 4mb, txqueuelen 10000`).
2. **`physical` (`netlab setup --physical` / `--single`):**
   - Validates `wan_if`, `lan_if`, and optional `stb_if` via `assert_safe_test_interface()`.
   - Unmanages physical NICs from NetworkManager; bridges `wan_if` + `v-wan-h` into `br-test-wan` (`ns-wan:eth0`), bridges `lan_if` + client veths (`ns-pc`, `ns-stb` 100M TBF, `ns-wlan*`, `ns-phone*`) into `br-test-lan`.
   - If `stb_if` is configured and exists on host, it is unmanaged and **bridged directly into `br-test-lan`** (matching existing lab wiring).
   - Starts WAN services (`WanServiceManager`) if `wan_dhcp=true` and LAN DHCP clients (`LanDhcpManager`) if `lan_dhcp=true`.
3. **`coex` (`netlab setup --coex`):**
   - Dual-LAN-only topology (no WAN bridge/namespace, no STB/WLAN/Phone namespaces): Cell 1 (`lan_if` -> `br-test-lan` -> `ns-pc`) and Cell 2 (`lan2_if` -> `br-test-lan2` -> `ns-pc2`), isolated in separate Linux bridges and subnets (`192.168.1.0/24` vs `192.168.2.0/24`) with independent per-cell DHCP/static settings.
4. **Defensive VLAN Cleanup:** Phase 1 `setup` does not create 802.1Q VLAN sub-interfaces; `cleanup` defensively deletes configured `vlan_trunk_if.<id>` sub-interfaces if present.

---

## 7. Key Component Contracts

### 7.1 Configuration Precedence (`netlab.config`)
1. `configs/profiles/base.yaml` (built-in defaults)
2. Selected profile YAML (`--profile virtual|physical|coex` or explicit file path)
3. Optional local git-ignored override (`configs/profiles/<profile>.local.yaml` if present)
4. Environment variables (`NETLAB_*`)
5. CLI flags (highest priority)

Runtime directories (`state/`, `logs/`, `captures/`, `artifacts/`) default under the workspace root and are overridable via `--work-dir` for isolated test runs.

### 7.2 `CommandRunner` & `ProcessSupervisor` (`netlab.runner`)
- `LocalRunner`, `NetnsRunner`, `SshRunner` (`ssh -o BatchMode=yes` + strict `shlex.join`), `DryRunRunner`, and `FakeCommandRunner` (for offline unit tests).
- `ProcessSupervisor` tracks spawned background jobs (`job_id`, `pid`, `netns`, `log_path`, `pidfile`), enforces `SIGTERM` -> poll -> `SIGKILL` escalation on context exit or `KeyboardInterrupt`, and offers `wait_port_listening(netns, proto, port, timeout_s)` using `ss -H`.

### 7.3 WAN Services & LAN DHCP (`netlab.infra.wan`, `netlab.infra.dhcp_client`)
- **`WanServiceManager`:**
  - Supports `auto`, `kea`, and `dnsmasq` backends and IPv6 modes `dual-stack`, `slaac`, `stateless`, `stateful`, `stateful-pd`, `pd-only`, and `ds-lite` (Option 64 + DNS AAAA).
  - Under `backend=auto`, tries Kea DHCPv4/DHCPv6 + `radvd` first; if Kea is missing or fails to start, falls back to `dnsmasq` in **degraded mode with an explicit warning** noting that DHCPv6 `IA_PD` is unavailable under `dnsmasq` *(Design Call)*.
  - Starts authoritative local WAN DNS (`dnsmasq` port `53`) inside `ns-wan` and verifies port `53` readiness via `ss`.
- **`LanDhcpManager`:**
  - Writes a self-contained executable `state/udhcpc_hook.sh` to apply leased IPv4 address, netmask, default route, and `resolv.conf` inside target namespaces.
  - Runs `udhcpc` (falling back to `dhclient -4 -nw`) + optional `dhclient -6 -nw` across `all`, `pc`, `pc2`, `stb`, `wlan`, `phone`, or explicit namespace name; supports `start`, `renew` (`SIGUSR1`), `stop`, `release` (`SIGUSR2`), and `status`.

### 7.4 Multi-Platform DUT Abstraction (`netlab.dut`) *(Design Call)*
- Defines `Capability` enum (`WIFI_CONFIG`, `BAND_STEERING`, `QOS_POLICY`, `DIAGNOSTICS_API`, `TELEMETRY_DUMP`, `REBOOT`), `DutTransport` (`NullTransport`, `SshTransport`), and concise Phase 1 protocols (`DutControl`, `WifiControl`, `SystemControl`, `DiagnosticsControl`) with normalized dataclasses (`StationInfo`, `RadioConfig`, `SsidConfig`).
- `NoopDutAdapter`: empty capability set, default for black-box forwarding tests (`01_wire_rate`, `virtual`).
- `ManualDutAdapter`: checks `sys.stdin.isatty()`; if running interactively (`pytest -s`), prompts the operator and waits for confirmation; if running non-interactively / captured stdin (CI), raises `ManualActionRequiredError` / auto-skips cleanly instead of hanging on `input()`.

### 7.5 Lifecycle Ownership Between `netlab` CLI and `pytest` *(User Decision)*
- **Default (`pytest tests/scenarios/test_wire_rate.py --profile <name>`):** Assumes `netlab setup` has already been executed. Session fixture reads `state/topology.json`, validates that `active == True` and `topology_mode` matches the requested profile, and verifies target namespaces exist — **failing fast with an actionable `sudo netlab setup --<mode>` error** if missing or mismatched. Never tears down the lab on exit.
- **Opt-In Auto-Setup (`--auto-setup`):** When explicitly passed (e.g., `sudo pytest tests/scenarios/test_wire_rate.py --profile virtual --auto-setup`), `pytest` runs `TopologyManager.setup()` in session setup and guarantees `TopologyManager.cleanup()` in session teardown (even on test failures or `Ctrl+C`).

### 7.6 Wire-Rate Scenario & Evaluation Contract (`tests/scenarios/test_wire_rate.py`)
- **CLI Options:** `--profile`, `--auto-setup`, `--work-dir`, `--bitrate` (`950M`), `--duration` (`10`), `--omit` (`2`), `--unicast-mode` (`sequential`|`concurrent`), `--engine` (`auto`|`iperf3`|`python`), `--remote`, `--remote-dev` (`eno1`), `--snaplen` (`96`), `--no-capture`, `--dry-run`.
- **`TC-WR-01` (`test_tc_wr_01_bidirectional_unicast_wire_rate`):**
  - Tunes host `net.core.rmem_max` / `wmem_max` (`67108864`).
  - Target bitrate (`--bitrate`, default `950M`) applies **per direction** in both `sequential` and `concurrent` modes (`iperf3 -u -l 982 -w 4M -b <bitrate> -t <duration> -O <omit> -J`).
  - `--remote` executes `iperf3` on the Remote PC via `SshRunner` (`--bind-dev <rem_dev>`); Phase 1 restricts `--remote` to `iperf3` only (no remote `sysctl`, no remote `tcpdump`, no remote Python fallback) *(User Decision + Design Call)*.
  - **Pass Criteria *(Design Call)*:** Both forward (WAN->LAN) and reverse (LAN->WAN) streams must achieve `loss_pct <= max_loss_pct` (default `0.0%`), `packets > 0`, AND `achieved_mbps >= min_throughput_ratio * target_mbps` (default `min_throughput_ratio = 0.85` to prevent CPU-starved senders achieving 0% loss at low rate from falsely passing; overridable in profile YAML, e.g. lower rate in `virtual` mode).
- **`TC-WR-02` (`test_tc_wr_02_multicast_forwarding`):**
  - "1024B packets" means **1024B L2 Ethernet frame** (`982B` UDP payload, matching `TC-WR-01` and `udp_engine.py`).
  - Internal `netlab.traffic.protocol` uses a 20-byte big-endian header (`!4sIId`: `b"PERF"`, `stream_id`, `seq`, `timestamp`) strictly between `netlab`'s own sender and receiver *(Design Call)*.
  - Launches `netlab.traffic.mcast_forwarder` inside `ns-dut` when `ns-dut` exists (`virtual` mode).
  - Receiver in `ns-stb` listens on `239.255.0.1:5003` (`expected=2000`, `timeout=5.0s`); sender in `ns-wan` transmits `2000` packets at `80 Mbps` after `30` warmup packets.
  - **Pass Criteria *(Design Call)*:** `unique_received == expected_packets` (`0%` loss, deduplicated by sequence number; out-of-order and duplicate counts are recorded in `Scorecard.metrics` as informational telemetry).
- **Schemas & Verdict Mapping *(Design Call)*:**
  - All JSON artifacts (`state/topology.json`, `captures/.../manifest.json`, `Scorecard`) are greenfield versioned schemas (`"schema_version": 1`).
  - `Verdict.PASS` -> pytest PASS; `Verdict.FAIL`, `Verdict.INVALID`, `Verdict.INCONCLUSIVE` -> pytest FAIL; `Verdict.WARN` -> logged as warning and passes unless `--strict-warnings` is set.

---

## 8. Verification Strategy

1. **Offline Unit Suite (`pytest tests/unit -v`, non-root):**
   - Verifies YAML config precedence & error validation, `CommandRunner` & `SshRunner` quoting, `ProcessSupervisor` cleanup & readiness, `TopologyManager` (`virtual`/`physical`/`coex`) rollback & default-route NIC guard, `WanServiceManager` Kea/`radvd`/`dnsmasq` rendering & degraded fallback, `LanDhcpManager` lifecycle, `DutControl` capabilities & `ManualDutAdapter` non-TTY guard, `CaptureManager` `.pcap` `--immediate-mode` & manifest, and `wire_rate` evaluator math & Terminal Card output.
2. **Virtual End-to-End Verification (root, primary live gate for Phase 1):**
   - Explicit CLI lifecycle: `sudo netlab setup --virtual` -> `netlab status` -> `netlab diagnose` -> `sudo pytest tests/scenarios/test_wire_rate.py --profile virtual --bitrate 200M --duration 3 -v` -> `sudo netlab cleanup --all`.
   - Auto-setup lifecycle: `sudo pytest tests/scenarios/test_wire_rate.py --profile virtual --auto-setup --bitrate 200M --duration 3 -v` (confirming zero leftover namespaces/processes afterward).

---

## 9. Left to the Builder

The builder has full freedom to choose:
- Python stdlib `argparse` for `netlab.cli` (recommended to minimize third-party dependencies).
- Exact Terminal Card ASCII/ANSI styling (must clearly display direction, throughput Mbps, packet loss %, jitter/counts, and PASS/FAIL verdict, degrading cleanly to plain text when not a TTY).
- `pyproject.toml` build backend (`setuptools` or `hatchling`, matching what is installed in the local Python environment).
- Internal fixture factoring inside `src/netlab/pytest_plugin.py`.
