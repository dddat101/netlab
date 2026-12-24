# Module: cwmp

> [!WARNING] [NEEDS_REVERIFY]
> Associated source file (`src/netlab/cwmp/certs.py`) (modified symbols: `_cert_covers_sans DryRunRunner ensure_tls_certificate`) was modified on 2026-12-23. Verify implementation details against actual source code.

**Source paths:** `src/netlab/cwmp configs/templates/cwmp tests/scenarios/test_cwmp_*.py`
**Last updated:** 2026-12-24
**Overall Status:** `[VERIFIED]`

## 1. Core Execution Flows (Call Graph)
- `[VERIFIED]` **Core Protocol & Persistence** (`pytest tests/unit/test_cwmp_core.py -v`):
  - `soap.py` builds/parses CWMP SOAP 1.1 envelopes/faults via `xml.etree.ElementTree`, verifies/builds RFC 2617/7616 HTTP Digest headers, and URI-encodes TR-069 special characters (`encode_cwmp_param_value()`).
  - `certs.py` (`ensure_tls_certificate()`, `_cert_covers_sans()`, `_cert_verifies_against_ca()`) executes a 4-step Private-CA workflow via `CommandRunner` (`ca.key`/`ca.crt` with `CA:TRUE` + `keyCertSign`/`cRLSign`, `server.key`/`server.csr`, `server.ext` with `CA:FALSE` + `serverAuth` + SANs, `openssl x509 -req` signing `server.crt` with `ca.srl`, `0o600` key perms, CA reuse across SAN rotations, `DryRunRunner` zero-side-effect guard).
  - `latency.py` parses GenieACS YAML debug logs (`analyze_genieacs_debug_log()`, `analyze_debug_text()`) into `RpcLatencySummary` (`schema_version=1`).
  - `wan.py` encodes DHCPv4 Option 43 sub-option 1 (`encode_dhcp_option43_acs_url()`) for Kea and dnsmasq and emits local WAN DNS records for `cwmp.dns_hosts` -> `cwmp.server_ip`.
- `[VERIFIED]` **Pure-Python Mock Services & Probes** (`pytest tests/unit/test_cwmp_mock_services.py -v`):
  - `MockAcsServer`, `MockFileServer`, `MockStunServer`, `MockCpeClient`, `run_wan_access_check()`, and `send_snmp_diag_trigger()` run multi-threaded (`ThreadingHTTPServer`, `allow_reuse_address=True`, zero global state, `port=0` loopback support) and expose `python3 -m netlab.cwmp.<module>` entrypoints for `ProcessSupervisor`.
- `[VERIFIED]` **GenieACS Stack, Dual-Vantage Interconnect & NBI Client** (`pytest tests/unit/test_cwmp_genieacs_and_nbi.py -v`):
  - `GenieAcsManager.up()` renders `state/cwmp/{docker-compose.yml,nginx.conf,files/config.xml,provisions/bootstrap_cpe.js}` on fixed bridge `br-netlab-cwmp` (`cwmp.docker_subnet=10.20.0.0/24`, `.10` proxy, `.11` genieacs, `.12` mongo), ensures TLS certs, starts Docker Compose, configures MongoDB `cwmp.debug`, and sets up Pure L3 routing (`zero DNAT/SNAT`) to `ns-wan` via `v-cwmp-host <-> eth-cwmp` (`cwmp.transit_cidr=100.64.251.0/30`) using `NETLAB_CWMP_RAW`, `NETLAB_CWMP_FWD`, `NETLAB_CWMP_NO_NAT`, and `NETLAB_CWMP_NS_FWD`.
  - `GenieAcsManager.unlink_wan()` idempotently removes chains, routes, secondary IP, veth, and atomic `state/cwmp-genieacs.json`, and restores `previous_ip_forward`.
  - `CwmpServiceManager.teardown_if_active()` is wired into `TopologyManager.cleanup()` via `_CwmpCleanupProto` (no circular imports).
  - `GenieAcsNbiClient` provides zero-dependency HTTP JSON automation over port `7557` (`list_devices`, `wait_for_device`, `get_parameter_values`, `set_parameter_values`, `refresh_object`, `trigger_connection_request`, `download`, `reboot`, `list_tasks`, `clear_device_tasks`, `list_faults`, `clear_device_faults`, `list_presets`, `get_preset`, `put_preset`, `delete_preset`, `get_device_param`).
- `[VERIFIED]` **Per-Test CWMP Flow Capture** (`pytest tests/unit/test_cwmp_flow_capture.py -v`):
  - `flow_capture.py` (`CwmpFlowCapture`, `parse_genieacs_debug_slice`, `format_flow_summary`, `render_flow_mermaid`, `build_cwmp_bpf`) combines WAN `.pcap` capture (CWMP + dynamic Connection Request port), byte-offset slicing of `genieacs-debug.yaml`, and `tshark` packet timeline export (with stdin fallback for AppArmor) into `flow_trace.json`, `flow_summary.txt`, `flow_diagram.mmd`, and `pcap_timeline.txt`.
- `[VERIFIED]` **CLI, Plugin & Scenarios** (`pytest tests/unit/test_cwmp_cli_and_plugin.py -v` + dry-runs + live DUT):
  - `netlab cwmp up|down|status|link-wan|unlink-wan|debug|logs|latency`.
  - `pytest_plugin.py` adds `--cwmp-backend`, `cwmp_manager`, and `cwmp_nbi`.
  - `tests/scenarios/test_cwmp_protocol.py` (`TC-CWMP-01..05`, virtual) and `tests/scenarios/test_cwmp_live_dut.py` (`TC-CWMP-LIVE-01..06`, physical + GenieACS TR-069/TR-181 compliance suite with per-test flow capture).

## 2. Data Structures & Persistence
- `CwmpConfig` (`src/netlab/config/models.py`): Frozen config section (`backend`, `server_ip=10.10.0.10`, `unauthorized_ip=10.10.0.222`, `transit_cidr=100.64.251.0/30`, ports, credentials, `cr_allowed_subnets`, `dns_hosts`).
- `GenieAcsInterconnectState` (`src/netlab/cwmp/models.py`): Atomic JSON snapshot persisted at `state/cwmp-genieacs.json` (`schema_version=1`, `0o644`, `preserve_sudo_owner`).
- `CwmpServiceStatus`, `CwmpAuditEvent`, `RpcLatencySummary`, `GenieAcsDevice` (`src/netlab/cwmp/models.py`).
