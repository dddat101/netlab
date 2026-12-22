# CWMP (TR-069) Subsystem Integration Design for `netlab`

**Date:** 2026-12-18
**Status:** Approved
**Scope:** Full Python rewrite and native integration of CWMP (TR-069) lab services, GenieACS Docker orchestration, NBI REST client, CLI, and `pytest` verification scenarios into `netlab`.

---

## 1. Goals & Architectural Principles

1. **Single Infrastructure Source of Truth:** Eliminate duplicate network namespace, bridge, Kea DHCP/radvd, tcpdump capture, and DUT collector shell scripts by running CWMP directly on `netlab`'s existing `TopologyManager`, `WanServiceManager`, `ProcessSupervisor`, `CaptureManager`, and `DutControl`.
2. **Pure-Python Core (Zero Extra Pip Dependencies):** Keep `netlab` runtime dependencies strictly limited to Python 3.10+ stdlib, `pyyaml`, and `pytest`. All CWMP SOAP/XML, HTTP Digest (RFC 2617/7616), TLS 1.2 mock servers, RFC 3489 STUN, TR-069 Annex G HMAC-SHA1 UDP Connection Request, GenieACS NBI REST client, and latency analyzer use stdlib only.
3. **Dual-Backend Design (`mock` + Optional `genieacs`):**
   - `mock` (default): 100% Python stdlib servers (`MockAcsServer`, `MockFileServer`, `MockStunServer`) requiring no Docker.
   - `genieacs` (optional): Manages Docker Compose (`mongo`, `genieacs`, `nginx` TLS 1.2 proxy) and Dual-Vantage veth + NAT interconnect via `CommandRunner` so DUTs inside `ns-wan` reach ACS at `cwmp.server_ip` (`10.10.0.10`) while operators access GenieACS Web UI (`:3000`) and NBI REST API (`:7557`) on `localhost`. Also supports `--mode host` without requiring `netlab setup`.
4. **Strict Layering & Isolation:**
   - `netlab.cwmp` depends only on `netlab.exceptions`, `netlab.config`, `netlab.runner`, and `netlab.infra.{netlink_cli,safety}`.
   - Never imports `netlab.cli`, `netlab.pytest_plugin`, or sibling repositories (`gwapi`, etc.).
   - `TopologyManager` invokes CWMP interconnect teardown via a structural protocol (`_CwmpCleanupProto`) to prevent circular imports.
5. **100% Offline Non-Root Unit Testability:** Every OS/Docker/openssl call flows through `CommandRunner` (`FakeCommandRunner`, `DryRunRunner`). Mock protocol servers bind ephemeral ports (`127.0.0.1:0`) with `ThreadingHTTPServer` and zero global mutable state.

---

## 2. Addressing, DHCP Option 43, and Isolation Contract

| Component | Address / Port | Notes |
| :--- | :--- | :--- |
| WAN Router / DHCP / DNS (`ns-wan`) | `10.10.0.1/24` (`wan.ipv4_ip`) | Existing `netlab` WAN gateway |
| CWMP Core Server IP (`ns-wan` secondary) | `10.10.0.10/24` (`cwmp.server_ip`) | Added as secondary IP on `ns-wan:eth0` (or `eth-wan`) when CWMP is active |
| Unauthorized WAN Probe IP (`ns-wan` alias) | `10.10.0.222/24` (`cwmp.unauthorized_ip`) | Secondary IP used by WAN ACL rejection scenarios |
| GenieACS Host<->Netns Transit | `100.64.251.0/30` (`cwmp.transit_cidr`) | Disjoint from `wan.internet_transit_cidr` (`100.64.250.0/30`) |
| CWMP HTTPS (TLS 1.2) | TCP `40443` (`cwmp.acs_https_port`) | Primary ACS endpoint |
| CWMP HTTP | TCP `8080` / `7547` (`cwmp.acs_http_port`, `cwmp.cwmp_http_port`) | Plaintext CWMP / standard TR-069 port |
| File Server HTTPS (TLS 1.2) | TCP `41443` (`cwmp.file_server_port`) | Serves `/config.xml`, `/image/*`, `/read_gw` |
| STUN / UDP CR | UDP `3478` (`cwmp.stun_port`) | RFC 3489 Binding + Annex G HMAC-SHA1 UDP CR |
| GenieACS NBI / UI | TCP `7557` / `3000` | Accessible on host `127.0.0.1` |
| Dedicated iptables Chains | `NETLAB_CWMP_FWD`, `NETLAB_CWMP_NS_NAT`, `NETLAB_CWMP_NS_FWD` | Isolated from `NETLAB_WAN_*` chains |
| DHCPv4 Option 43 | `wan.dhcp_option43_acs_url` | Optional hex-encoded sub-option 1 (ACS URL) in Kea DHCPv4 and dnsmasq fallback |
| Local WAN DNS Records | `acs.<domain>`, `prov.<domain>`, `file.<domain>`, `stun.<domain>` | Resolved to `cwmp.server_ip` when `cwmp.server_ip` is configured |

---

## 3. Module Layout

- `src/netlab/config/models.py` & `loader.py` & `configs/profiles/base.yaml`: Frozen `CwmpConfig` + `wan.dhcp_option43_acs_url`.
- `src/netlab/infra/wan.py` & `configs/templates/kea-dhcp4.conf.in`: DHCPv4 Option 43 encoding (TLV sub-option 1) + CWMP host records in `dnsmasq-dns`.
- `src/netlab/cwmp/`:
  - `models.py`: Immutable dataclasses (`CwmpAuditEvent`, `CwmpServiceStatus`, `GenieAcsInterconnectState`, `RpcLatencySummary`, `GenieAcsDevice`).
  - `soap.py`: SOAP 1.1 CWMP envelope/fault builder & parser, RFC 2617/7616 HTTP Digest auth verifier/client, TR-069 parameter URI-encoding helper.
  - `certs.py`: Deterministic self-signed RSA 2048 TLS 1.2 cert generation via `CommandRunner`.
  - `latency.py`: Parser and statistics engine for GenieACS `genieacs-debug.yaml` and JSONL audit logs.
  - `mock_acs.py`: Multi-threaded TLS 1.2/HTTP Mock ACS with programmable RPC queue, fault modes (`8800`, `8801`, `8810`, `8811`), `HoldRequests=true`, Digest Auth, and CLI runner `python3 -m netlab.cwmp.mock_acs`.
  - `mock_file_server.py`: Multi-threaded TLS 1.2/HTTP File Server serving config XML, firmware images, and `/read_gw` diagnostic uploads.
  - `mock_stun.py`: RFC 3489 STUN Binding responder + TR-069 Annex G HMAC-SHA1 UDP Connection Request generator.
  - `mock_cpe.py`: Virtual CPE simulator (Inform, Digest, URI-encoding, HoldRequest, HTTP/UDP CR listeners with IP whitelist & HMAC-SHA1, downgrade & idle checks).
  - `access_tester.py` & `snmp_trigger.py`: WAN ACL probe and SNMP diagnostic trigger.
  - `genieacs_nbi.py`: Pure-Python GenieACS Northbound REST API client (`:7557`).
  - `genieacs_manager.py`: Docker Compose lifecycle, MongoDB `cwmp.debug` filter toggle, Dual-Vantage veth + NAT interconnect with atomic `state/cwmp-genieacs.json` persistence and LIFO unwind.
  - `service_manager.py`: Unified `CwmpServiceManager` orchestrating `mock` or `genieacs` backends via `ProcessSupervisor` and `GenieAcsManager`.
- `src/netlab/cli/main.py`: `netlab cwmp up|down|status|link-wan|unlink-wan|logs|debug|latency`.
- `src/netlab/pytest_plugin.py`: `cwmp` marker and `cwmp_services` / `cwmp_nbi` fixtures.
- `tests/unit/test_cwmp_*.py`: Comprehensive offline non-root unit tests.
- `tests/scenarios/test_cwmp_protocol.py` & `tests/scenarios/test_cwmp_live_dut.py`: Virtual protocol parity (`TC-CWMP-01..05`) and live hardware DUT E2E suite.

---

## 4. Phased Implementation Plan

1. **Phase 1:** `CwmpConfig`, WAN Option 43 + DNS records, `netlab.cwmp.{models,soap,certs,latency}`, templates under `configs/templates/cwmp/`, and offline unit tests.
2. **Phase 2:** Python Mock Servers (`mock_acs`, `mock_file_server`, `mock_stun`, `mock_cpe`, `access_tester`, `snmp_trigger`) and loopback (`127.0.0.1:0`) protocol unit tests.
3. **Phase 3:** `GenieAcsManager`, `GenieAcsNbiClient`, `CwmpServiceManager`, `TopologyManager.cleanup()` hook, and offline unit tests with `FakeCommandRunner`.
4. **Phase 4:** CLI `netlab cwmp`, `StateObserver`/`PreflightDoctor` updates, `pytest_plugin.py` fixtures, and `tests/scenarios/test_cwmp_protocol.py` verified under `--virtual`.
5. **Phase 5:** `tests/scenarios/test_cwmp_live_dut.py` live hardware DUT E2E verification, `devflow` integration check, documentation (`.ai/domains/cwmp.md`, `docs/`), and clean git commit(s).
