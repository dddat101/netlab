# Architecture & Topology Guide

This document describes the internal architecture of `netlab`, the three supported Linux network topology modes, the lifecycle ownership contract between the `netlab` CLI and `pytest`, and the safety/privilege invariants enforced across the codebase.

---

## 1. Layered Package Architecture

All infrastructure management, traffic generation, packet capture, DUT control, and benchmark evaluation live in a single typed Python package (`src/netlab/`) with strict one-way dependencies:

```mermaid
flowchart TD
    CLI["netlab CLI (src/netlab/cli)"] --> INFRA["Infra Managers (topology, wan, dhcp_client, state, diagnose)"]
    CLI --> CWMP["CWMP Subsystem (src/netlab/cwmp)"]
    PYTEST["pytest Plugin & Scenarios (src/netlab/pytest_plugin.py, tests/scenarios/)"] --> INFRA
    PYTEST --> CWMP
    PYTEST --> DUT["DUT Abstraction (src/netlab/dut)"]
    PYTEST --> CAP["CaptureManager (src/netlab/capture)"]
    PYTEST --> TRAF["Traffic Engines (src/netlab/traffic)"]
    PYTEST --> EVAL["Evaluator & Scorecard (src/netlab/eval)"]

    INFRA --> RUN["CommandRunner & ProcessSupervisor (src/netlab/runner)"]
    CWMP --> RUN
    CWMP --> INFRA
    CAP --> RUN
    TRAF --> RUN
    DUT --> RUN

    INFRA --> CFG["Layered Config (src/netlab/config)"]
    CWMP --> CFG
    PYTEST --> CFG
    TRAF --> CFG
    DUT --> CFG
```

### Core Subsystems

| Package | Responsibility |
| :--- | :--- |
| `netlab.config` | Frozen dataclasses (`LabConfig`, `RuntimePaths`, and 9 section configs including `CwmpConfig`), 5-layer deep-merge loader, CIDR/port/rate validation, and `SUDO_UID`/`SUDO_GID` ownership helper (`preserve_sudo_owner`). |
| `netlab.runner` | `CommandRunner` protocol (`LocalRunner`, `NetnsRunner`, `SshRunner` with `shlex.join`, `DryRunRunner`, `FakeCommandRunner`) and `ProcessSupervisor` (process-group signal escalation, reap-aware liveness checks, and `ss` port readiness polling). |
| `netlab.infra` | `NetlinkCli` (`ip -j`, `tc`, `iptables`, `sysctl`, `nmcli`), `SafetyGuard`, `TopologyManager`, `WanServiceManager` (including DHCP Option 43 & CWMP DNS), `WanInternetManager`, `LanDhcpManager`, `StateObserver`, and `PreflightDoctor`. |
| `netlab.cwmp` | Pure-Python CWMP (TR-069) SOAP/Digest/TLS/STUN/Annex-G core, multi-threaded Mock ACS/File/STUN/CPE servers, WAN ACL & SNMP probes, `GenieAcsManager` (Docker + Dual-Vantage `NETLAB_CWMP_*` interconnect), `GenieAcsNbiClient`, `CwmpServiceManager`, and RPC latency analyzer. |
| `netlab.dut` | Vendor-neutral `DutControl` protocol (`wifi`, `system`, `diagnostics` facades), `Capability` enum, `DutTransport` (`NullTransport`, `SshTransport`), `NoopDutAdapter`, `ManualDutAdapter`, `SshGenericDutAdapter`, and adapter registry. |
| `netlab.capture` | Multi-point `CaptureManager` running `tcpdump --immediate-mode -U -n` per capture point and persisting atomic `manifest.json` (`schema_version: 1`). |
| `netlab.traffic` | 20-byte `!4sIId` `PERF` header (`protocol.py`), pure-Python unicast/multicast sender & receiver (`udp_engine.py`), virtual DUT multicast forwarder (`mcast_forwarder.py`), and `Iperf3Runner` (`sequential`, `concurrent`, local, and SSH remote). |
| `netlab.eval` | Versioned `Scorecard` (`schema_version: 1`), `Verdict` enum, `WireRateEvaluator` (`evaluate_unicast_bidirectional`, `evaluate_multicast`), and `render_terminal_card`. |
| `netlab.cli` | `argparse`-based standalone CLI (`netlab` / `python3 -m netlab`) for persistent infrastructure, DUT, and CWMP operations. |
| `netlab.pytest_plugin` | Registers 17 CLI options, enforces default topology validation vs `--auto-setup`, and provides session fixtures (`cwmp_manager`, `cwmp_nbi`, etc.) to scenarios. |

---

## 2. Topology Modes

`netlab` supports three topology modes selectable via profile YAML or CLI flags (`--virtual`, `--physical`, `--coex`).

### 2.1 Virtual Mode (`--profile virtual`)

Emulates a full ISP WAN + NAT/Router DUT + 7 LAN clients entirely inside Linux network namespaces on a single host with zero physical test NICs required:

```mermaid
flowchart LR
    WAN["ns-wan (10.10.0.1/24)"] -- "veth (1000mbit TBF)" --> DUT["ns-dut (eth-wan 10.10.0.100, br-lan 192.168.1.1/24, NAT MASQUERADE)"]
    DUT -- "1000mbit TBF" --> PC["ns-pc (192.168.1.10)"]
    DUT -- "100mbit TBF" --> STB["ns-stb (192.168.1.20)"]
    DUT --> WLAN["ns-wlan2g/5g/6g (.31-.33)"]
    DUT --> PHONE["ns-phone1/2 (.41-.42)"]
```

- **Namespaces created (9):** `ns-wan`, `ns-dut`, `ns-pc`, `ns-stb`, `ns-wlan2g`, `ns-wlan5g`, `ns-wlan6g`, `ns-phone1`, `ns-phone2`.
- **DUT emulation (`ns-dut`):** Enables IPv4/IPv6 forwarding and multicast forwarding sysctls, creates `br-lan` (`mcast_snooping=1`), applies `iptables` NAT `MASQUERADE` on `eth-wan`, and routes `224.0.0.0/4` to `br-lan`. During `TC-WR-02`, `netlab.traffic.mcast_forwarder` runs inside `ns-dut` to forward multicast datagrams from `eth-wan` (`10.10.0.100`) to `br-lan` (`192.168.1.1`).
- **Idempotency:** Re-running `sudo netlab --profile virtual setup` detects existing `eth0` interfaces inside namespaces and re-applies addresses, routes, `tc` shapers, and sysctls without tearing down or duplicating links.

### 2.2 Physical Mode (`--profile physical`)

Connects a real hardware gateway DUT between host test NICs bridged to isolated namespaces:

```mermaid
flowchart LR
    WAN["ns-wan (10.10.0.1/24, Kea/radvd/DNS/TFTP)"] --> BRWAN["br-test-wan"]
    BRWAN --> WANIF["topology.wan_if"]
    WANIF --> HDUT["Hardware DUT"]
    HDUT --> LANIF["topology.lan_if"]
    LANIF --> BRLAN["br-test-lan (host 192.168.1.250)"]
    BRLAN --> CLIENTS["ns-pc, ns-wlan2g/5g/6g, ns-phone1/2 (+ ns-stb if stb_if unset)"]
    HDUT -. "optional dedicated port" .-> STBIF["topology.stb_if -> ns-stb"]
```

- **Namespaces created (8):** `ns-wan`, `ns-pc`, `ns-stb`, `ns-wlan2g`, `ns-wlan5g`, `ns-wlan6g`, `ns-phone1`, `ns-phone2` (no `ns-dut`).
- **Bridges created:** `br-test-wan` (attaches `topology.wan_if` and `ns-wan`) and `br-test-lan` (attaches `topology.lan_if`, host management IP `192.168.1.250`, and LAN namespaces). If `topology.stb_if` is set, `ns-stb` receives that physical NIC directly (`ip link set <stb_if> netns ns-stb`); otherwise `ns-stb` attaches to `br-test-lan`.
- **Services:** Automatically starts `WanServiceManager` (when `wan.dhcp_enable=true`) and `LanDhcpManager` (when `lan.dhcp_client=true`).

### 2.3 Coexistence Mode (`--profile coex`)

Creates two isolated LAN cells for multi-cell / multi-AP coexistence testing without a WAN namespace:

- **Namespaces created (2):** `ns-pc` (Cell 1, `br-test-lan`, `192.168.1.0/24`) and `ns-pc2` (Cell 2, `br-test-lan2`, `192.168.2.0/24`).
- **Physical NICs required:** `topology.lan_if` and `topology.lan2_if`.

---

## 3. Canonical Namespace & IP Addressing Plan

| Namespace | Role | Default IPv4 | Default Gateway | `tc` TBF Rate Limit |
| :--- | :--- | :--- | :--- | :--- |
| `ns-wan` | Upstream WAN Simulator | `10.10.0.1/24` | `10.10.0.100` | `1000mbit` (burst `512kb`) |
| `ns-dut` | Virtual DUT Gateway (`virtual` only) | `10.10.0.100/24` (WAN), `192.168.1.1/24` (LAN) | `10.10.0.1` | `1000mbit` (WAN), `1000mbit` (PC), `100mbit` (STB) |
| `ns-pc` | Gigabit Wired PC | `192.168.1.10/24` | `192.168.1.1` | `1000mbit` (burst `512kb`) |
| `ns-pc2` | Cell 2 Wired PC (`coex` only) | `192.168.2.10/24` | `192.168.2.1` | Unshaped |
| `ns-stb` | IPTV STB Client | `192.168.1.20/24` | `192.168.1.1` | `100mbit` (burst `512kb`, limit `4mb`, txqueuelen `10000`) |
| `ns-wlan2g` | Wi-Fi 2.4 GHz Client | `192.168.1.31/24` | `192.168.1.1` | Unshaped |
| `ns-wlan5g` | Wi-Fi 5 GHz Client | `192.168.1.32/24` | `192.168.1.1` | Unshaped |
| `ns-wlan6g` | Wi-Fi 6 GHz Client | `192.168.1.33/24` | `192.168.1.1` | Unshaped |
| `ns-phone1` | VoIP / Phone Client 1 | `192.168.1.41/24` | `192.168.1.1` | Unshaped |
| `ns-phone2` | VoIP / Phone Client 2 | `192.168.1.42/24` | `192.168.1.1` | Unshaped |

IPv6 defaults (`ip_version: "dual"`):
- WAN prefix: `2001:db8:10::/64` (`ns-wan`: `2001:db8:10::1/64`, virtual DUT WAN: `2001:db8:10::2/64`).
- Delegated prefix pool (`IA_PD`): `2001:db8:100::/56` (delegated `/60`), virtual DUT LAN gateway `2001:db8:100::1/64`.
- Authoritative local WAN DNS zone: `netlab.test` (plus NXDOMAIN authoritative zones `invalid` and `example.com`).
- Built-in WAN TFTP server (`tftp-wan`, enabled by default in `physical` profile): binds UDP port `69` on `10.10.0.1` and `2001:db8:10::1` inside `ns-wan`, storing uploaded/served files under `state/tftp/`.
- CWMP (TR-069) management endpoints inside `ns-wan` (see [CWMP Operational Guide](../subsystems/cwmp/README.md)): secondary server IP `10.10.0.10/24` (`cwmp.server_ip`), unauthorized WAN ACL probe IP `10.10.0.222/24` (`cwmp.unauthorized_ip`), and isolated GenieACS Dual-Vantage transit `100.64.251.0/30` (`v-cwmp-host <-> eth-cwmp`, disjoint from `wan.internet_transit_cidr` `100.64.250.0/30`).

---

## 4. Lifecycle Ownership: CLI vs `pytest`

`netlab` enforces a strict separation between infrastructure ownership and test execution:

1. **Default Mode (`pytest tests/scenarios/... --profile <name>`):**
   - Expects the operator to have deployed the topology via `sudo netlab --profile <name> setup`.
   - The session fixture `lab_topology` checks root privileges (unless `--dry-run`), loads `state/topology.json`, confirms `active == true`, confirms `state.mode == cfg.topology.mode`, and verifies every mode-required namespace exists in `ip -j netns list` (`coex`: `ns-pc`, `ns-pc2`; `physical`: `ns-wan`, `ns-pc`, `ns-stb`; `virtual`: `ns-wan`, `ns-dut`, `ns-pc`, `ns-stb`).
   - If anything is missing or mismatched, `pytest` fails fast with an actionable `sudo netlab setup --<mode>` message without touching any running namespaces.
   - Never tears down the topology on test completion.
2. **Ephemeral Auto-Setup Mode (`--auto-setup`):**
   - Runs `TopologyManager.setup()` during session startup and guarantees `TopologyManager.cleanup()` during session teardown (even if tests fail or `Ctrl+C` interrupts execution).

---

## 5. Safety Guardrails & Privilege Model

### Privilege Split

| Operation | Root Required? | Notes |
| :--- | :---: | :--- |
| `netlab status`, `netlab diagnose`, `netlab wan internet status` | No | Read-only inspection; non-root `status` reads `state/topology.json`, `state/wan-internet.json`, host `v-wan-inet`, and namespace presence, while `sudo netlab status` additionally reads per-namespace IPs/gateways via `ip netns exec`. |
| `netlab cleanup logs\|captures\|artifacts\|data` | No | Purges runtime output directories without touching namespaces/bridges. Fails with `PrivilegeError` if directory permissions prevent deletion. |
| `netlab setup --dry-run`, `netlab cleanup --dry-run`, `netlab wan internet on\|off --dry-run` | No | Logs commands without mutating network state, disk config files, or live processes. |
| `pytest tests/unit -v` | No | 100% offline unit suite using `FakeCommandRunner` and `DryRunRunner`. |
| `netlab setup`, `netlab cleanup`, `netlab wan start\|stop`, `netlab wan internet on\|off`, `netlab dhcp start\|renew\|stop\|release` | Yes | Fails fast with `PrivilegeError` when `os.geteuid() != 0`. |
| Live `pytest tests/scenarios/...` (without `--dry-run`) | Yes | Fails fast with `PrivilegeError` in `lab_topology` fixture when `os.geteuid() != 0`. |

### Host Protection & Rollback

- **Default-Route NIC Guard (`SafetyGuard`):** Inspects both IPv4 and IPv6 default routes (`dev` and ECMP `nexthops[].dev`). Attempting to configure a host default-route NIC as `wan_if`, `lan_if`, `lan2_if`, or `stb_if` raises `SafetyError` before any `nmcli` or `ip link` mutation (unless `--allow-default-route` is explicitly passed). `netlab cleanup --down` also skips default-route interfaces so a misconfigured NIC is never brought down.
- **Host WAN Bridge Isolation:** `br-test-wan` and `v-wan-h` always disable host L3 IPv6 (`disable_ipv6=1`) in physical mode so IPv6 Router Advertisements from `ns-wan` never leak addresses or default routes onto the host while L2 IPv6 bridging to the DUT remains intact.
- **Opt-In L3-Isolated WAN Internet Uplink (`WanInternetManager`):** When enabled (`wan.internet_enable: true`, `netlab setup --wan-internet`, or `netlab wan internet on`), `ns-wan` connects to the host via a dedicated L3 point-to-point `veth` (`v-wan-inet` <-> `eth-inet`, default `100.64.250.0/30`, IPv6 disabled on both ends) using double NAT (`ns-wan` `NETLAB_WAN_NS_*` + host `NETLAB_WAN_IN`/`NETLAB_WAN_FWD`/`NETLAB_WAN_NAT` chains inserted at rule position 1 for Docker coexistence). The host external uplink NIC is never bridged or mutated, uplink validity is checked before physical NIC mutation during `setup`, lab DHCP/RA/multicast cannot cross the L3 boundary, host `INPUT` from the lab is dropped, private external ranges are blocked by default (`wan.internet_block_private: true`) while configured `wan.internet_upstream_dns` TCP/UDP 53 remain allowed, `/etc/netns/<wan_ns>/resolv.conf` is managed with a `# Managed by netlab wan-internet` header (unmanaged files are never deleted on teardown), and `dnsmasq-dns` remains bound exclusively to `wan.ipv4_ip` inside `ns-wan` while forwarding external lookups upstream.
- **LIFO Setup Rollback:** `TopologyManager.setup()` maintains a rollback stack covering created namespaces, veth links, bridges, `nmcli` management state, WAN Internet uplink, and started WAN/DHCP daemons. Any `BaseException` (including `KeyboardInterrupt`) unwinds the stack in LIFO order before re-raising.
- **Process Supervision:** `ProcessSupervisor` spawns children in dedicated process groups (`start_new_session=True`), reaps exited children immediately via `proc.poll()` / `/proc/<pid>/stat` zombie detection, and escalates `SIGTERM` -> `SIGKILL` on teardown.
- **Atomic File Persistence & Sudo Ownership:** `topology.json`, `wan-internet.json`, `manifest.json`, `Scorecard` JSON, and `udp_engine` outputs are written via `tempfile.mkstemp` + `fsync` + `chmod 0644` + `preserve_sudo_owner` + `os.replace`.
