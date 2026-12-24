# Codebase Knowledge Routing Table (Tier 1)

> **Agent Instruction:** Read this table FIRST before searching the source code. Only load the specific domain markdown file needed.

| Domain / Module | Keywords & Symptoms | Knowledge File | Status |
| :--- | :--- | :--- | :--- |
| `template_example` | Reference sample and structure for domain knowledge | `.ai/domains/_template.md` | `[TEMPLATE]` |
| `conventions` | Layering, config precedence, privilege split, NIC safety, atomic JSON, sudo ownership, TDD rules | `.ai/conventions.md` | `[ACTIVE]` |
| `config-runner` | `LabConfig`, YAML profiles, `NETLAB_*` env, `ConfigError`, `wan.internet_*`, `CommandRunner`, `SshRunner`, `ProcessSupervisor`, zombie reaping, `wait_port_listening` | `.ai/domains/config-runner.md` | `[NEEDS_REVERIFY]` |
| `infra` | `netlab` CLI, `TopologyManager` (`virtual`/`physical`/`coex`), LIFO rollback, `SafetyGuard`, `WanServiceManager` (Kea/radvd/dnsmasq/DNS/TFTP), `WanInternetManager` (L3 transit/double-NAT/isolation), `LanDhcpManager` (`udhcpc`/`dhclient`), `StateObserver`, `PreflightDoctor` | `.ai/domains/infra.md` | `[VERIFIED]` |
| `dut-capture` | `DutControl`, `Capability`, `NoopDutAdapter`, `ManualDutAdapter` (non-TTY guard), `SshTransport`, `CaptureManager`, `tcpdump --immediate-mode`, `.pcap`, `manifest.json` | `.ai/domains/dut-capture.md` | `[VERIFIED]` |
| `traffic-eval` | `PERF` 20B protocol, `udp_engine`, NAT handshake, `mcast_forwarder`, `Iperf3Runner` (`sequential`/`concurrent`/`--remote`), `Scorecard`, `WireRateEvaluator`, `TerminalCard` | `.ai/domains/traffic-eval.md` | `[VERIFIED]` |
| `scenarios-plugin` | `pytest_plugin.py`, 17 pytest CLI options, `lab_topology` guard, `--auto-setup` (`WanInternetManager`), `cwmp_manager`, `cwmp_nbi`, `assert_scorecard_verdict`, `TC-WR-01`, `TC-WR-02`, `TC-CWMP-01..05` | `.ai/domains/scenarios-plugin.md` | `[VERIFIED]` |
| `cwmp` | `CwmpConfig`, DHCP Option 43, `soap.py`, `MockAcsServer`, `MockFileServer`, `MockStunServer`, `MockCpeClient`, `GenieAcsManager`, `GenieAcsNbiClient`, `CwmpServiceManager`, `netlab cwmp`, `NETLAB_CWMP_*` | `.ai/domains/cwmp.md` | `[NEEDS_REVERIFY]` |
