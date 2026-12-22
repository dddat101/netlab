# CWMP (TR-069) System & Lab Architecture

This document defines the end-to-end architecture of the CWMP (TR-069) management stack and verification harness across four planes: **Gateway Web UI**, **Gateway Firmware (REST API + TR-181/BDK + CWMP Client)**, **Network Lab & ACS Infrastructure (`netlab.cwmp`)**, and **Automated Verification (`gwapi`, `netlab`, `devflow`)**.

---

## 1. End-to-End Four-Plane Architecture

```mermaid
flowchart TD
    subgraph UI["1. Web Admin UI Plane"]
        CWMPVIEW["CWMP Settings Page (/advanced/cwmp)"]
        ZOD["Schema Validation & Write-Only Password State"]
        CWMPVIEW --> ZOD
    end

    subgraph DUT["2. Gateway Firmware Plane (TR-181 / BDK)"]
        HTTPD["HTTP Daemon (/api/v1/gateway/tr069, /stun)"]
        SCHEMA["JSON Schema Validator (Draft-04)"]
        FAL["CWMP Feature Abstraction Layer"]
        MAL["Gateway Abstraction Library"]
        SYSMGMT["System Management Daemon"]
        REMOBJ["Cross-Component Object Bus"]
        TR69MD["TR-069 Management Daemon (MDM)"]
        TR69C["TR-069 CWMP Client & CR Listener (:30005)"]

        HTTPD --> SCHEMA --> FAL --> MAL --> SYSMGMT
        SYSMGMT <--> REMOBJ <--> TR69MD
        TR69MD <--> TR69C
    end

    subgraph LAB["3. Network Lab & ACS Plane (netlab.cwmp)"]
        NSWAN["ns-wan ISP Core Router (10.10.0.1/24)"]
        MOCK["Pure-Python Mock Backend (ns-wan 10.10.0.10)"]
        TRANSIT["L3 Transit veth (100.64.251.0/30, Zero NAT)"]
        DOCKER["Docker Core Bridge br-netlab-cwmp (10.20.0.0/24)"]
        NGINX["NGINX Unified Proxy (10.20.0.10)"]
        GENIE["GenieACS Server (10.20.0.11)"]
        MONGO["MongoDB 6.0 (10.20.0.12)"]

        NSWAN --- MOCK
        NSWAN <--> TRANSIT <--> DOCKER
        DOCKER --- NGINX
        DOCKER --- GENIE
        DOCKER --- MONGO
        NGINX <--> GENIE <--> MONGO
    end

    subgraph VERIFY["4. Verification & Orchestration Plane"]
        DEVFLOW["devflow Orchestrator"]
        GWAPI["API Verification Suite (TC-CWMP-01..24)"]
        NLABTEST["Protocol & Live E2E Suite (TC-CWMP-01..05, LIVE-01)"]
        NBI["GenieAcsNbiClient (:7557)"]
        CAP["CaptureManager (.pcap) & Scorecard"]

        DEVFLOW --> GWAPI
        DEVFLOW --> NLABTEST
        NLABTEST --> NBI --> GENIE
        NLABTEST --> CAP
    end

    ZOD -- "HTTPS GET/PUT /api/v1/gateway/tr069" --> HTTPD
    GWAPI -- "HTTPS REST API via ns-pc" --> HTTPD
    TR69C -- "CWMP SOAP over WAN (10.10.0.101)" --> NSWAN
```

### Plane Responsibilities

| Plane | Role | Key Contracts |
| :--- | :--- | :--- |
| **Web Admin UI** | Operator configuration under **Advanced -> CWMP (TR-069)** | Read-only `connectionRequest.url` / `port`, write-only password preservation/clear semantics, client-side validation mirroring server constraints |
| **Gateway Firmware** | REST API termination, TR-181 data-model persistence, TR-069 CWMP session engine | Strict Draft-04 schema + runtime validation, cross-component lock-safe MDM access, flash commit, `501 Not Implemented` on disabled STUN |
| **Network Lab (`netlab.cwmp`)** | Deterministic WAN network emulation, DHCP Option 43, DNS, Pure-Python Mock ACS/FS/STUN/CPE, and Pure L3 GenieACS Docker stack | Zero extra pip dependencies, Pure L3 routing (`zero DNAT/SNAT`), isolated `iptables` chains, atomic state persistence, LIFO teardown |
| **Verification & Orchestration** | Automated contract, protocol, security, and live hardware DUT E2E testing | Offline non-root unit tests, virtual protocol parity, live GenieACS NBI assertions, synchronized `.pcap` captures, versioned `Scorecard` JSON |

---

## 2. Gateway Control-Plane Architecture (REST API to TR-069 MDM)

In a distributed TR-181 BDK architecture, the HTTP daemon attaches to the System Management domain while `Device.ManagementServer` and `Tr69cCfg` objects reside exclusively in the TR-069 Management domain.

```mermaid
sequenceDiagram
    autonumber
    participant Client as Web UI / API Test Client
    participant HTTPD as HTTP Daemon + Draft-04 Schema
    participant MAL as Gateway Abstraction Layer
    participant Bus as Cross-Component Object Bus
    participant TR69MD as TR-069 Management Daemon
    participant TR69C as TR-069 CWMP Client

    Client->>HTTPD: PUT /api/v1/gateway/tr069 (JSON payload)
    HTTPD->>HTTPD: Authenticate session + Validate Draft-04 schema
    HTTPD->>MAL: setDeviceManagement(cwmp_cfg)
    MAL->>MAL: Validate ACS URL, interface allowlist, printable ASCII (no backslash)
    Note over MAL,Bus: Local sysmgmt lock MUST NOT be held across remote tr69_md calls
    MAL->>Bus: Get/Set Device.ManagementServer (ACS, PeriodicInform, CR auth/creds)
    Bus->>TR69MD: Remote MDM update
    TR69MD-->>Bus: OK
    MAL->>Bus: Get/Set Tr69cCfg (connectionRequestAuthentication, loggingSOAP)
    Bus->>TR69MD: Remote MDM update
    TR69MD-->>Bus: OK
    MAL->>Bus: Save config to flash (broadcast to TR-069 domain)
    TR69MD->>TR69C: Notify configuration change
    TR69C->>TR69C: Reconcile ACS session / Periodic Inform timer / CR listener
    MAL-->>HTTPD: Success
    HTTPD-->>Client: HTTP 200 OK
```

### REST API Contract Invariants

- **Endpoint `/api/v1/gateway/tr069` (`GET` / `PUT`):**
  - **Write-Only Passwords:** `GET` always returns `acs.password: ""` and `connectionRequest.password: ""` paired with boolean flags `passwordSet: true|false`. On `PUT`, omitting `"password"` preserves the stored secret, a non-empty string overwrites it, and `""` clears it.
  - **Read-Only Connection Request Metadata:** `connectionRequest.url` and `connectionRequest.port` (parsed from `ConnectionRequestURL`, fallback `30005`) are returned on `GET` and rejected on `PUT` (`additionalProperties: false`).
  - **Extended TR-069 Controls:** Exposes `connectionRequest.authEnabled`, `soapDebug`, `periodicInform.{active, interval}` (`1..2147483647`, bounded by 32-bit validator integer limit), and `availableWanInterfaces` dynamically enumerated from active WAN/LAN bindings (`Any_WAN`, active IP interfaces, `LAN`).
  - **Strict Input Hygiene:** ACS URL requires `http://` or `https://` with valid host, no whitespace, and no embedded credentials. Printable ASCII validation rejects control characters (`< 0x20`, `> 0x7E`) and backslash (`\`) to prevent JSON parser double-escape bypasses.
- **Endpoint `/api/v1/gateway/stun` (`GET` / `PUT`):**
  - Unauthenticated requests return `401 Unauthorized`.
  - Authenticated requests return `501 Not Implemented` when STUN support is disabled at build time.

---

## 3. `netlab.cwmp` Subsystem Architecture & Layering

`netlab.cwmp` follows strict one-way import rules with zero circular dependencies and zero external Python dependencies beyond Python 3.10+ stdlib, `pyyaml`, and `pytest`.

```mermaid
flowchart TD
    CLI["netlab.cli (netlab cwmp ...)"] --> SVC["CwmpServiceManager"]
    CLI --> LAT["latency.py"]
    PLUGIN["netlab.pytest_plugin (cwmp_manager, cwmp_nbi)"] --> SVC
    PLUGIN --> NBI["GenieAcsNbiClient"]

    SVC --> GACS["GenieAcsManager"]
    SVC --> CERTS["certs.py"]
    SVC --> MOCKS["Mock Servers (mock_acs, mock_file_server, mock_stun)"]
    GACS --> NBI
    GACS --> CERTS
    GACS --> MODELS["models.py"]

    MOCKS --> SOAP["soap.py"]
    MOCKS --> MODELS
    CPE["mock_cpe.py"] --> SOAP
    CPE --> MOCKS
    PROBES["access_tester.py, snmp_trigger.py"] --> SOAP
    PROBES --> MODELS

    SVC --> RUNNER["netlab.runner (CommandRunner, ProcessSupervisor)"]
    GACS --> RUNNER
    GACS --> INFRA["netlab.infra (NetlinkCli, SafetyGuard)"]
    SVC --> CFG["netlab.config (LabConfig, CwmpConfig)"]
    GACS --> CFG
    TOPO["TopologyManager.cleanup()"] -. "_CwmpCleanupProto (structural)" .-> SVC
```

### Module Breakdown (`src/netlab/cwmp/`)

| Module | Responsibility |
| :--- | :--- |
| `models.py` | Frozen dataclasses (`CwmpAuditEvent`, `GenieAcsInterconnectState`, `CwmpServiceStatus`, `RpcLatencySample`, `RpcLatencySummary`, `GenieAcsDevice`) and atomic `0644` + `preserve_sudo_owner()` JSON persistence. |
| `soap.py` | Pure-Python CWMP SOAP 1.1 envelope/fault builder and `ElementTree` parser, RFC 2617/7616 HTTP Digest challenge/authorization/verifier, and TR-069 URI-encoding helpers. |
| `certs.py` | Self-signed RSA 2048 TLS 1.2 certificate generator invoking `openssl` through `CommandRunner` with SAN support (`dns_hosts`, `proxy_ip`, `genieacs_ip`, `server_ip`, `127.0.0.1`) and zero side effects under `DryRunRunner`. |
| `mock_acs.py` | Multi-threaded `ThreadingHTTPServer` Mock ACS supporting TLS 1.2/HTTP, HTTP Digest, programmable RPC queue (`download_config`, `get_param`, `set_param`, `reboot`), `HoldRequests=1`, HTTP `403`, and fault injection (`8800`, `8801`, `8810`, `8811`). |
| `mock_file_server.py` | Multi-threaded TLS 1.2/HTTP file server serving `/config.xml`, `/image/*`, and `POST /read_gw` diagnostic log uploads. |
| `mock_stun.py` | RFC 3489 STUN Binding Request/Response server and TR-069 Annex G (TR-111) HMAC-SHA1 UDP Connection Request generator and replay-protected verifier. |
| `mock_cpe.py` | Virtual CPE client simulator (Inform, Digest retry, `HoldRequests=1` deferral, URI-encoded parameters, HTTP/UDP CR listeners with IP whitelist, downgrade rejection, and multicast/WAN-traffic IDLE checks). |
| `access_tester.py` & `snmp_trigger.py` | WAN ACL probe (whitelisted vs unauthorized source IP, TCP ports) and ASN.1 BER SNMP SET diagnostic trigger. |
| `genieacs_nbi.py` | Zero-dependency HTTP JSON client for GenieACS Northbound API (`:7557`): device discovery, `wait_for_device`, `getParameterValues`, `setParameterValues`, `trigger_connection_request`, `download`, `reboot`, task and fault inspection. |
| `genieacs_manager.py` | Docker Compose rendering, MongoDB `cwmp.debug` management, and Pure L3 (zero-NAT) routing interconnect with LIFO failure unwind and atomic state persistence. |
| `service_manager.py` | Unified `CwmpServiceManager` dispatching `mock` (supervised in `ns-wan`) or `genieacs` backends and exposing `teardown_if_active()` to `TopologyManager.cleanup()`. |
| `latency.py` | Parser for GenieACS `genieacs-debug.yaml` computing per-RPC `count`, `min_ms`, `avg_ms`, `p95_ms`, and `max_ms` (`schema_version: 1`). |

---

## 4. Network Architecture: Pure L3 Routing (Zero NAT) vs Mock Backend

### 4.1 GenieACS Pure L3 Routing Model (`backend: "genieacs"`)

Instead of applying `DNAT`/`SNAT` in `ns-wan`, `GenieAcsManager` models a realistic ISP core topology where `ns-wan` acts as the ISP router forwarding packets unmodified between the WAN access subnet (`10.10.0.0/24`) and the Docker management core subnet (`10.20.0.0/24` on fixed bridge `br-netlab-cwmp`):

```mermaid
flowchart LR
    LANPC["LAN Client (192.168.1.10)"] --- DUT["DUT Gateway\nLAN: 192.168.1.1\nWAN: 10.10.0.101"]
    DUT --- NSWAN["ns-wan ISP Router\neth0: 10.10.0.1/24\neth-cwmp: 100.64.251.2/30\nroute 10.20.0.0/24 via 100.64.251.1"]
    NSWAN --- HOST["Linux Host\nv-cwmp-host: 100.64.251.1/30\nroute 10.10.0.0/24 via 100.64.251.2\nbr-netlab-cwmp: 10.20.0.1/24"]
    HOST --- PROXY["nginx Unified Proxy\n10.20.0.10\n(:40443, :41443, :7547, :8080, :3000, :7557)"]
    HOST --- GACS["GenieACS Core\n10.20.0.11\n(:7547, :3000, :7557, :7567)"]
    HOST --- MONGO["MongoDB 6.0\n10.20.0.12 (:27017)"]
```

#### Packet Forwarding & Isolation Chains

| Location | Table / Hook | Chain Name | Exact Rule & Purpose |
| :--- | :--- | :--- | :--- |
| Host | `raw` / `PREROUTING` (pos 1) | `NETLAB_CWMP_RAW` | `-i v-cwmp-host -d 10.20.0.0/24 -j ACCEPT` - permits direct L3 ingress from `ns-wan` ahead of Docker 28+ container-IP `DROP` rules while keeping external host NICs (`eno1`) blocked. |
| Host | `filter` / `FORWARD` (pos 1) | `NETLAB_CWMP_FWD` | `v-cwmp-host <-> br-netlab-cwmp` `ACCEPT` - scoped strictly to the CWMP transit and Docker bridge ahead of `DOCKER-USER`/`DOCKER-FORWARD`. |
| Host | `nat` / `POSTROUTING` (pos 1) | `NETLAB_CWMP_NO_NAT` | `-s 10.20.0.0/24 -d 10.10.0.0/24 -o v-cwmp-host -j ACCEPT` - bypasses Docker's default `MASQUERADE` so DUTs receive Connection Requests with true source IP `10.20.0.11`. |
| `ns-wan` | `filter` / `FORWARD` (pos 1) | `NETLAB_CWMP_NS_FWD` | `eth0 <-> eth-cwmp` `ACCEPT` - forwards traffic between DUT WAN and the Core transit link. Zero `DNAT`/`SNAT` rules in `ns-wan`. |

#### End-to-End Packet Paths

1. **DUT Inform -> ACS (`10.10.0.101 -> 10.20.0.10:7547` or `:40443`):**
   - Leaves DUT WAN -> `ns-wan` matches `10.20.0.0/24 via 100.64.251.1` -> Host `NETLAB_CWMP_RAW` + `NETLAB_CWMP_FWD` -> `br-netlab-cwmp` -> NGINX (`10.20.0.10`). NGINX logs true client IP `10.10.0.101` and proxies to GenieACS (`10.20.0.11:7547`).
2. **GenieACS Connection Request -> DUT (`10.20.0.11 -> 10.10.0.101:30005`):**
   - Leaves GenieACS container -> `br-netlab-cwmp` (`10.20.0.1`) -> Host matches `10.10.0.0/24 via 100.64.251.2` -> `NETLAB_CWMP_FWD` + `NETLAB_CWMP_NO_NAT` -> `ns-wan` -> DUT WAN (`10.10.0.101:30005`) with unmodified source IP `10.20.0.11`.
3. **LAN Client -> GenieACS Web UI / NBI (`192.168.1.10 -> 10.20.0.10:3000` or `10.20.0.11:3000`):**
   - NATed by DUT to `10.10.0.101` -> routed L3 through `ns-wan` and Host (`3 hops`, `TTL 61`) directly to GenieACS UI/NBI.
4. **Coexistence with WAN Internet Uplink (`WanInternetManager`):**
   - `wan.internet_transit_cidr` uses `100.64.250.0/30` (`v-wan-inet` / `eth-inet`, chains `NETLAB_WAN_*`).
   - `cwmp.transit_cidr` uses `100.64.251.0/30` (`v-cwmp-host` / `eth-cwmp`, chains `NETLAB_CWMP_*`).
   - Because `10.20.0.0/24` is more specific than `default via 100.64.250.1 dev eth-inet` inside `ns-wan`, CWMP traffic never enters the WAN Internet uplink or `NETLAB_WAN_FWD` private-egress filters.

### 4.2 Pure-Python Mock Backend (`backend: "mock"`)

When `backend: "mock"` is selected, `CwmpServiceManager.start_mock()` spawns `mock_acs`, `mock_file_server`, and `mock_stun` directly inside `ns-wan` via `ProcessSupervisor`, adding secondary IPs `cwmp.server_ip` (`10.10.0.10`) and `cwmp.unauthorized_ip` (`10.10.0.222`) onto `ns-wan:eth0`. No Docker daemon, transit veth, or `iptables` rules are needed.

### 4.3 Zero-Touch Discovery (DHCPv4 Option 43 & Local WAN DNS)

- **DHCPv4 Option 43:** When `wan.dhcp_option43_acs_url` is set, `WanServiceManager` encodes Broadband Forum sub-option 1 (`0x01 <len> <ascii_bytes>`) into both Kea DHCPv4 (`csv-format: false`) and `dnsmasq` fallback (`dhcp-option=43,...`).
- **Authoritative Local WAN DNS (`dnsmasq-dns`):** Publishes `acs.<domain>`, `prov.<domain>`, `file.<domain>`, and `stun.<domain>` resolving to `10.20.0.10` (when `cwmp.backend == "genieacs"`) or `cwmp.server_ip` (`10.10.0.10` when `mock`).

---

## 5. Runtime State, Lifecycle & Failure Recovery

```mermaid
stateDiagram-v2
    [*] --> Inactive
    Inactive --> RuntimePrepared: prepare_runtime_files() + ensure_tls_certificate()
    RuntimePrepared --> ContainersUp: docker compose up -d + NBI readiness poll + cwmp.debug=1
    ContainersUp --> HostOnlyActive: mode=host
    ContainersUp --> L3RoutedActive: link_wan() -> veth + routes + NETLAB_CWMP_* chains + atomic cwmp-genieacs.json
    L3RoutedActive --> ContainersUp: unlink_wan() (idempotent chain/route/veth teardown + restore ip_forward)
    L3RoutedActive --> Inactive: cwmp down OR TopologyManager.cleanup()
    HostOnlyActive --> Inactive: cwmp down
```

### Lifecycle & Safety Invariants

1. **Atomic State Persistence (`state/cwmp-genieacs.json`):** Written via `tempfile.mkstemp` -> `fsync` -> `chmod 0644` -> `preserve_sudo_owner()` -> `os.replace()` with `"schema_version": 1`.
2. **Idempotent Teardown & Partial-Setup Rollback:** If any command fails mid-way during `link_wan()`, the `except BaseException:` block unwinds all created chains, routes, veth interfaces, and created namespaces before re-raising. Re-running `link_wan()` preserves `previous_ip_forward` and refreshes rules cleanly.
3. **Zero Side Effects in `--dry-run`:** Under `DryRunRunner`, no directories, certificates, compose files, state JSON files, or OS signals are executed.
4. **Automatic Cleanup Integration:** `TopologyManager.cleanup()` invokes `cwmp_manager.teardown_if_active()` before deleting `ns-wan`, preventing orphan `v-cwmp-host` links or host `iptables` chains.
5. **Offline Non-Root Testability:** Every OS/Docker/OpenSSL invocation flows through `CommandRunner` (`FakeCommandRunner` / `DryRunRunner`), enabling full unit-test coverage of SOAP/Digest/TLS/STUN/WAN ACL/GenieACS manager/NBI client without root privileges or a running Docker daemon.

---

## 6. Verification Architecture

| Layer | Suite | Execution Mode | Scope |
| :--- | :--- | :--- | :--- |
| **Firmware Unit** | `ApiGateway_test.cpp` | Host / target build | JSON schema & FAL handler validation |
| **REST API Suite (`gwapi`)** | `tests/api/gateway/test_gateway_tr069.py` | Offline mock & live DUT (`ns-pc`) | 105 items (`TC-CWMP-01..24`): auth, schema, CRUD, write-only password, boundary/security, STUN `501`, `tr69_md` live runtime & zombie check |
| **Lab Unit (`netlab`)** | `tests/unit/test_cwmp_*.py` | Offline, non-root, zero Docker | Config validation, Option 43 TLV, SOAP/Digest/TLS 1.2 loopback, STUN/Annex G replay protection, `GenieAcsNbiClient`, `GenieAcsManager` Pure L3 chains, CLI & plugin |
| **Protocol Suite (`netlab`)** | `tests/scenarios/test_cwmp_protocol.py` | Virtual topology (`ns-dut <-> ns-wan`) | `TC-CWMP-01..05`: Bootstrap/TLS Download, HoldRequest + URI encoding, WAN ACL whitelist/reject, Diagnostic log + throttle, Fault `8800`/`8811` + downgrade/IDLE guards |
| **Live Hardware E2E (`netlab` + `devflow`)** | `tests/scenarios/test_cwmp_live_dut.py` | Physical topology + GenieACS Pure L3 | `TC-CWMP-LIVE-01`: Live `tr69c` Inform over Pure L3 (`10.10.0.101 -> 10.20.0.10`), NBI `GetParameterValues` + Connection Request (`10.20.0.11 -> 10.10.0.101:30005`), zero faults, WAN `.pcap` capture, RPC latency telemetry, atomic `Scorecard` JSON |
