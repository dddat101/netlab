# netlab

`netlab` is a standalone, multi-platform network verification lab and `pytest` benchmark harness written in typed Python. It separates persistent Linux network infrastructure management (`netlab` CLI) from deterministic scenario execution (`pytest`), backed by a unified core library.

## Key Capabilities

- **Standalone Infrastructure CLI (`netlab`):** Deploys and manages isolated Linux network namespaces, bridges, `tc` TBF rate shapers, upstream WAN services (Kea DHCPv4/DHCPv6, `radvd`, `dnsmasq` fallback, authoritative local WAN DNS, built-in dual-stack TFTP server), opt-in L3-isolated double-NAT WAN Internet uplink (`netlab wan internet on|off`), and LAN DHCP clients (`udhcpc` / `dhclient`) across `virtual`, `physical`, and `coex` topologies.
- **Safe Lifecycle Ownership:** By default, `pytest` validates that a matching topology is already active (`state/topology.json`) and fails fast without mutating or tearing down a live lab session. Opt-in `--auto-setup` enables one-command ephemeral setup and guaranteed teardown.
- **Host Safety Guardrails:** Blocks attaching host IPv4/IPv6/ECMP default-route interfaces before any network mutation, disables host L3 IPv6 on `br-test-wan` to prevent IPv6 RA leakage onto the host, isolates optional WAN Internet access via dedicated L3 `veth` + double-NAT `iptables` chains (no L2 bridge to external NICs), rolls back mid-setup failures (including `Ctrl+C`) in LIFO order, and preserves `SUDO_UID`/`SUDO_GID` ownership so non-root users can inspect artifacts and run `netlab cleanup logs|captures|artifacts|data`.
- **Multi-Platform DUT Abstraction:** Vendor-neutral `DutControl` protocol with capability discovery (`Capability`), `NoopDutAdapter`, and `ManualDutAdapter` (with non-TTY guard).
- **Wire-Rate Verification & Multi-Point Capture:** `TC-WR-01` (bidirectional UDP unicast via `iperf3` or pure-Python `PERF` engine, local or SSH `--remote`) and `TC-WR-02` (IPv4 multicast forwarding), with synchronized `tcpdump --immediate-mode` `.pcap` captures, `manifest.json`, versioned `Scorecard` JSON (`schema_version: 1`), and plain/ANSI terminal summary cards.
- **Native CWMP (TR-069) Verification Subsystem (`netlab cwmp`):** Dual-backend CWMP verification supporting pure-Python TLS 1.2/HTTP mock servers (`MockAcsServer`, `MockFileServer`, `MockStunServer`, `MockCpeClient`, WAN ACL & SNMP probes — zero Docker) and optional GenieACS Docker orchestration with Dual-Vantage `ns-wan` interconnect (`NETLAB_CWMP_*` chains), DHCPv4 Option 43 ACS discovery, pure-Python NBI REST client (`:7557`), RPC latency analysis, and `TC-CWMP-01..05` + `TC-CWMP-LIVE-01` scenarios.

## Requirements

- **OS:** Linux with `iproute2` (`ip -j`, `tc`, `ss`), `iptables`, `tcpdump`, and `iperf3`.
- **Python:** Python `>= 3.10` with `pyyaml>=6.0` and `pytest>=8.0`.
- **Optional Daemons (for `physical` / `coex` DHCP, WAN & CWMP services):** `kea-dhcp4`, `kea-dhcp6`, `radvd`, `dnsmasq`, `udhcpc`, `dhclient`, `nmcli`, `iw`, `openssl`, `docker`.

Run `netlab diagnose` (no root required) at any time to verify installed host binaries and host default-route NIC safety.

## Installation

Editable install (exposes the `netlab` console command directly):

```bash
pip install --no-build-isolation --no-deps -e .
```

Or run directly from source without installing:

```bash
PYTHONPATH=src python3 -m netlab --help
```

## Quick Start

### 1. Offline Unit Suite (Non-Root)

```bash
pytest tests/unit -v
```

### 2. Virtual Mode — Explicit CLI Lifecycle (Recommended for Interactive Labs)

```bash
# Deploy the 9-namespace virtual topology (ns-wan <-> ns-dut <-> LAN clients)
sudo netlab --profile virtual setup

# Inspect state and pre-flight host readiness (non-root supported)
netlab --profile virtual status
netlab --profile virtual diagnose

# Run Wire-Rate scenarios (TC-WR-01 Unicast + TC-WR-02 Multicast)
sudo pytest tests/scenarios/test_wire_rate.py --profile virtual --bitrate 200M --duration 3 -v -s

# Purge runtime artifacts without sudo (leaves topology running)
netlab cleanup artifacts

# Tear down topology and purge all runtime outputs
sudo netlab --profile virtual cleanup --all
```

### 3. Virtual Mode — Ephemeral Single-Command Run (`--auto-setup`)

```bash
sudo pytest tests/scenarios/test_wire_rate.py --profile virtual --auto-setup --bitrate 200M --duration 3 -v -s
```

### 4. Physical Hardware DUT Mode

Create a gitignored local override file `configs/profiles/physical.local.yaml` with your dedicated test NICs (never your host management/default-route NIC):

```yaml
topology:
  wan_if: "enx001122334455"
  lan_if: "enx66778899aabb"
  stb_if: "enxccddeeff0011"
```

Then deploy and run:

```bash
netlab --profile physical diagnose
sudo netlab --profile physical setup
sudo pytest tests/scenarios/test_wire_rate.py --profile physical -v -s
sudo netlab --profile physical cleanup --restore
```

### 5. Optional L3-Isolated WAN Internet Uplink

By default, `ns-wan` is completely isolated from external networks. When a test requires real IPv4 Internet access behind the simulated WAN without exposing the external LAN to lab DHCP, IPv6 RA, DNS, or multicast traffic, enable the L3-isolated double-NAT uplink at setup time or toggle it live:

```bash
# Enable at setup time (auto-detects host IPv4 default-route uplink)
sudo netlab --profile physical setup --wan-internet

# Or toggle live on an already-running topology without tearing it down
sudo netlab --profile physical wan internet on
netlab --profile physical wan internet status
sudo netlab --profile physical wan internet off
```

### 6. CWMP (TR-069) Verification (Mock & Live GenieACS)

```bash
# Virtual mode: run TC-CWMP-01..05 with pure-Python mock servers (zero Docker)
sudo pytest tests/scenarios/test_cwmp_protocol.py --profile virtual --auto-setup -v

# Physical hardware DUT mode: start GenieACS + Dual-Vantage interconnect in ns-wan (10.10.0.10)
sudo netlab --profile physical cwmp up --backend genieacs --mode netns
sudo pytest tests/scenarios/test_cwmp_live_dut.py --profile physical -v
netlab --profile physical cwmp latency --json
sudo netlab --profile physical cwmp down --backend genieacs
```

## Documentation

See [docs/README.md](docs/README.md) for the full documentation index and layout conventions.

| Guide | Description |
| :--- | :--- |
| [Architecture Overview](docs/architecture/overview.md) | Package layout, `virtual`/`physical`/`coex` topologies, IP plan, lifecycle contract, and safety guardrails. |
| [Topology Engineering](docs/architecture/topology-engineering.md) | Deep dive into multi-plane topology diagrams, Linux primitives, IPv6 RA isolation, double-NAT vs pure L3 firewalls, and verification playbook. |
| [Configuration Reference](docs/reference/configuration.md) | Layered precedence, profiles, all 9 YAML config sections (including `cwmp`), environment variables, and IPv6 WAN modes. |
| [CLI & Pytest Reference](docs/reference/cli.md) | Complete reference for `netlab` subcommands (including `netlab cwmp`), `pytest` flags, markers, fixtures, and exit semantics. |
| [Wire-Rate Scenarios & Schemas](docs/scenarios/wire-rate.md) | `TC-WR-01` & `TC-WR-02` methodology, `PERF` protocol, `.pcap` capture, and `schema_version: 1` JSON schemas. |
| [CWMP (TR-069) Docs](docs/subsystems/cwmp/README.md) | Operational guide for `mock` & GenieACS backends, DHCP Option 43, `netlab cwmp` CLI, `TC-CWMP-01..05` & `TC-CWMP-LIVE-01`, plus [Architecture](docs/subsystems/cwmp/architecture.md) and [Troubleshooting](docs/subsystems/cwmp/troubleshooting.md). |
| [Developer & Troubleshooting Guide](docs/guides/developer-guide.md) | Writing custom DUT adapters, adding scenarios, offline unit testing patterns, and troubleshooting. |

## Repository Layout

```text
netlab/
├── configs/
│   ├── profiles/        # base.yaml, virtual.yaml, physical.yaml, coex.yaml (+ gitignored *.local.yaml)
│   └── templates/       # kea-dhcp4.conf.in, kea-dhcp6.conf.in, radvd.conf.in, cwmp/*
├── docs/                # User, reference, architecture, CWMP, and developer documentation
├── src/netlab/
│   ├── cli/             # Standalone `netlab` CLI entry point
│   ├── config/          # Frozen config dataclasses & 5-layer YAML/env/CLI loader
│   ├── runner/          # CommandRunner hierarchy & ProcessSupervisor
│   ├── infra/           # NetlinkCli, SafetyGuard, TopologyManager, WAN, WAN Internet, LAN DHCP, State, Diagnose
│   ├── cwmp/            # Pure-Python CWMP SOAP/Digest/STUN/Mock servers, GenieACS manager, NBI client, latency analyzer
│   ├── dut/             # Vendor-neutral DUT control protocols & built-in adapters (noop, manual, ssh-generic)
│   ├── capture/         # Multi-point tcpdump CaptureManager (.pcap + manifest.json)
│   ├── traffic/         # PERF protocol, udp_engine, mcast_forwarder, Iperf3Runner
│   ├── eval/            # Versioned Scorecard, Wire-Rate evaluator, TerminalCard
│   └── pytest_plugin.py # Pytest options, topology lifecycle guard, and fixtures
└── tests/
    ├── unit/            # Offline non-root unit tests
    └── scenarios/       # Live/virtual pytest verification scenarios (wire_rate, url_filtering, cwmp)
```
