# CWMP (TR-069) Verification Guide

`netlab` provides a native, pure-Python CWMP (TR-069) verification subsystem (`src/netlab/cwmp/`) with zero extra Python package dependencies beyond `netlab`'s baseline (`pyyaml`, `pytest`). It replaces standalone Bash CWMP labs by running directly on top of `netlab`'s topology, WAN DHCP/DNS, `ProcessSupervisor`, `CaptureManager`, `Scorecard`, and `devflow` orchestration.

For full system, control-plane, module layering, and Pure L3 packet-flow details, see [CWMP (TR-069) Architecture](cwmp-architecture.md). For bottom-up debugging, NGINX/Docker pitfalls, and self-service diagnostics, see [CWMP Troubleshooting Guide](cwmp-troubleshooting.md).

---

## 1. Architecture & Dual-Backend Design

The CWMP subsystem supports two backends selectable via `cwmp.backend` or `--backend`:

| Backend | Dependencies | Use Case |
| :--- | :--- | :--- |
| **`mock`** *(default)* | Python 3.10+ stdlib (+ `openssl` for TLS 1.2) | Offline unit tests, CI/CD, virtual topology protocol suite (`TC-CWMP-01..05`), programmable fault injection (`8800`/`8811`), `HoldRequests=1`, STUN/UDP CR, WAN ACL testing. Zero Docker required. |
| **`genieacs`** *(optional)* | Docker + Docker Compose (`mongo:6.0`, `drumsergio/genieacs`, `nginx:alpine`) | Real ACS interworking against live hardware DUTs (`tr69c`), interactive Web UI (`:3000`), Northbound REST API automation (`:7557`), and YAML SOAP transaction tracing (`cwmp.debug`). |

### Pure L3 Routing Interconnect Topology (`--backend genieacs --mode netns`, Zero NAT)

When running GenieACS alongside a `netlab` topology, `GenieAcsManager` deploys the Docker stack onto a dedicated management core subnet (`cwmp.docker_subnet`, default `10.20.0.0/24` on bridge `br-netlab-cwmp`) and connects it to `ns-wan` using **Pure L3 static routing (zero DNAT/SNAT)** over `v-cwmp-host <-> eth-cwmp` (`100.64.251.0/30`). A single `NETLAB_CWMP_NO_NAT` bypass rule on host `POSTROUTING` prevents Docker from masquerading packets destined for `10.10.0.0/24`, so DUT and ACS see each other's true IP addresses in both directions:

```mermaid
flowchart LR
    subgraph Host["Linux Host"]
        UI["Browser / pytest NBI<br/>localhost:3000 / :7557"] --> BR["br-netlab-cwmp (10.20.0.1/24)<br/>nginx: 10.20.0.10 | genieacs: 10.20.0.11 | mongo: 10.20.0.12"]
        BR --- VHOST["v-cwmp-host 100.64.251.1/30<br/>route 10.10.0.0/24 via 100.64.251.2<br/>NETLAB_CWMP_FWD + NETLAB_CWMP_NO_NAT"]
    end
    subgraph NSWAN["ns-wan (ISP Core Router)"]
        VNS["eth-cwmp 100.64.251.2/30<br/>route 10.20.0.0/24 via 100.64.251.1<br/>NETLAB_CWMP_NS_FWD (Zero NAT)"] --- ETH0["eth0<br/>Gateway: 10.10.0.1/24<br/>Mock CWMP IP: 10.10.0.10/24"]
    end
    VHOST <--> VNS
    ETH0 --- BRWAN["br-test-wan / WAN_IF"]
    BRWAN --- DUT["Hardware DUT (10.10.0.101)<br/>tr69c + LAN Clients (192.168.1.x)"]
```

### Protocol Exchange Overview

```mermaid
sequenceDiagram
    autonumber
    participant DUT as Gateway DUT (tr69c / MockCPE)
    participant ACS as ACS (MockAcsServer or GenieACS)
    participant FS as File Server (:41443)

    DUT->>ACS: HTTP/HTTPS POST Inform (0 BOOTSTRAP / 1 BOOT / 6 CONNECTION REQUEST)
    ACS-->>DUT: HTTP 401 Unauthorized (Digest challenge)
    DUT->>ACS: HTTP/HTTPS POST Inform + Authorization: Digest
    ACS-->>DUT: HTTP 200 OK InformResponse (optional HoldRequests=1)
    DUT->>ACS: HTTP Empty POST
    ACS-->>DUT: SOAP RPC (Download / GetParameterValues / SetParameterValues / Reboot)
    opt Download RPC
        DUT->>FS: HTTPS GET /config.xml (TLS 1.2)
        FS-->>DUT: HTTP 200 OK config.xml
        DUT->>ACS: SOAP TransferComplete
        ACS-->>DUT: SOAP TransferCompleteResponse
    end
    DUT->>ACS: HTTP Empty POST
    ACS-->>DUT: HTTP 204 No Content
```

---

## 2. Addressing, Ports, DHCP Option 43 & Isolation

| Component | Default Address / Port | Purpose |
| :--- | :--- | :--- |
| WAN Router / DHCP / DNS (`ns-wan`) | `10.10.0.1/24` (`wan.ipv4_ip`) | Existing `netlab` WAN gateway & DNS |
| Mock CWMP Server IP (`ns-wan` secondary) | `10.10.0.10/24` (`cwmp.server_ip`) | Used by pure-Python `mock` backend inside `ns-wan` |
| Unauthorized WAN Probe IP (`ns-wan` alias) | `10.10.0.222/24` (`cwmp.unauthorized_ip`) | Untrusted source IP for WAN ACL rejection tests (`TC-CWMP-03`) |
| GenieACS Core Subnet (`br-netlab-cwmp`) | `10.20.0.0/24` (`cwmp.docker_subnet`) | Pure L3 routed Docker network: `10.20.0.1` (gw), `10.20.0.10` (NGINX unified proxy), `10.20.0.11` (GenieACS direct), `10.20.0.12` (MongoDB) |
| GenieACS Transit Link | `100.64.251.0/30` (`cwmp.transit_cidr`) | Point-to-point `v-cwmp-host` (`.1`) <-> `eth-cwmp` (`.2`), disjoint from `wan.internet_transit_cidr` (`100.64.250.0/30`) |
| CWMP HTTPS (TLS 1.2) | TCP `40443` (`cwmp.acs_https_port`) | Primary TLS 1.2 ACS endpoint (`10.20.0.10:40443` GenieACS / `10.10.0.10:40443` Mock) |
| CWMP HTTP | TCP `7547` (`cwmp.cwmp_http_port`) / `8080` (`cwmp.acs_http_port`) | Standard TR-069 HTTP and alternative HTTP ACS ports |
| File Server (TLS 1.2) | TCP `41443` (`cwmp.file_server_port`) | Serves `/config.xml`, `/image/*`, and `POST /read_gw` |
| STUN / UDP CR | UDP `3478` (`cwmp.stun_port`) | RFC 3489 Binding responder & TR-069 Annex G HMAC-SHA1 UDP CR |
| GenieACS NBI / UI / FS | TCP `7557` / `3000` / `7567` | Accessible on `127.0.0.1` (Host) and `10.20.0.10` / `10.20.0.11` (via Pure L3 from LAN clients behind DUT) |
| Isolated `iptables` Chains | `NETLAB_CWMP_RAW`, `NETLAB_CWMP_FWD`, `NETLAB_CWMP_NO_NAT`, `NETLAB_CWMP_NS_FWD` | Pure L3 forwarding + Docker raw/MASQUERADE bypass (zero DNAT/SNAT); automatically cleaned up on `unlink-wan`, `cwmp down`, and `netlab cleanup` |

### DHCPv4 Option 43 (Zero-Touch ACS Discovery) & Local WAN DNS

Set `wan.dhcp_option43_acs_url` in your profile (or `configs/profiles/physical.local.yaml`) to advertise the ACS URL via Broadband Forum DHCPv4 Option 43 sub-option 1 (`TLV: 0x01 <len> <ascii>`):

```yaml
wan:
  dhcp_enable: true
  dhcp_option43_acs_url: "http://10.10.0.10:7547/"
```

Both Kea DHCPv4 (`kea-dhcp4.conf`) and the `dnsmasq` fallback emit the encoded Option 43 automatically. Local WAN DNS (`dnsmasq-dns`) also publishes `acs.<domain>`, `prov.<domain>`, `file.<domain>`, and `stun.<domain>` pointing to `cwmp.server_ip`.

---

## 3. Step-by-Step Operational Workflows

### 3.1 Offline Unit Verification (Non-Root, Zero Docker)

Run the full offline unit suite (includes loopback TLS 1.2/SOAP/Digest/STUN/WAN ACL tests and `FakeCommandRunner` GenieACS manager tests):

```bash
pytest tests/unit/test_cwmp_*.py -v
```

### 3.2 Virtual Topology Protocol Suite (`TC-CWMP-01..05`, Zero Docker)

Validate all 5 protocol flows across `ns-dut <-> ns-wan` without physical hardware:

```bash
# Option A: Explicit topology lifecycle
sudo netlab --profile virtual setup
sudo pytest tests/scenarios/test_cwmp_protocol.py --profile virtual -v
sudo netlab --profile virtual cleanup

# Option B: Single-command ephemeral run
sudo pytest tests/scenarios/test_cwmp_protocol.py --profile virtual --auto-setup -v

# Option C: Dry-run (non-root, zero host mutations)
pytest tests/scenarios/test_cwmp_protocol.py --profile virtual --auto-setup --dry-run -v
```

### 3.3 Live Hardware DUT with GenieACS (`--profile physical`)

1. **Verify host readiness (non-root):**
   ```bash
   netlab --profile physical diagnose
   ```
   Confirm `daemon:openssl` and `daemon:docker` report `PASS`.

2. **Ensure physical topology is running:**
   ```bash
   netlab --profile physical status
   # If inactive:
   sudo netlab --profile physical setup
   ```

3. **Start GenieACS and establish Pure L3 routing via `ns-wan` (`10.20.0.0/24`, zero NAT):**
   ```bash
   sudo netlab --profile physical cwmp up --backend genieacs --mode netns
   ```
   - DUT CWMP HTTP endpoint: `http://10.20.0.10:7547/` (via NGINX proxy) or `http://10.20.0.11:7547/` (direct GenieACS)
   - DUT CWMP TLS 1.2 endpoint: `https://10.20.0.10:40443/`
   - DUT File Server endpoint: `https://10.20.0.10:41443/config.xml`
   - GenieACS Web UI (Host / LAN client via WAN): `http://127.0.0.1:3000/`, `http://10.20.0.10:3000/`, or `http://10.20.0.11:3000/`
   - GenieACS NBI REST API (Host / LAN client via WAN): `http://127.0.0.1:7557/`, `http://10.20.0.10:7557/`, or `http://10.20.0.11:7557/`

4. **Point the hardware DUT to GenieACS** using any of:
   - Gateway Web UI: **Advanced -> CWMP** (`/advanced/cwmp`), set ACS URL to `http://10.20.0.10:7547/` (or `https://10.20.0.10:40443/` if CA is trusted) and enable CWMP.
   - Gateway REST API: `PUT /api/v1/gateway/tr069` with `acs.url: "http://10.20.0.10:7547/"` and `active: true`.
   - Zero-touch DHCP: configure `wan.dhcp_option43_acs_url: "http://10.20.0.10:7547/"` and renew WAN DHCP on the DUT.

5. **Run the live DUT E2E scenario (directly or via `devflow`):**
   ```bash
   # Direct pytest execution
   sudo pytest tests/scenarios/test_cwmp_live_dut.py --profile physical -v

   # Or via workspace devflow orchestration (writes evidence under .devflow/runs/<id>/evidence/)
   devflow verify --suite netlab --scenario test_tc_cwmp_live_01 --json
   ```

6. **Inspect live SOAP traces, logs, and RPC latency:**
   ```bash
   netlab --profile physical cwmp status --backend genieacs --json
   netlab --profile physical cwmp debug status
   netlab --profile physical cwmp logs cwmp --lines 80
   netlab --profile physical cwmp logs proxy --lines 50
   netlab --profile physical cwmp latency
   netlab --profile physical cwmp latency --json
   ```

7. **Clean teardown:**
   ```bash
   # Stop GenieACS containers and remove veth + NETLAB_CWMP_* chains (keeps netlab physical topology intact)
   sudo netlab --profile physical cwmp down --backend genieacs

   # Or unlink interconnect only while leaving Docker containers running
   sudo netlab --profile physical cwmp unlink-wan
   ```

### 3.4 Standalone Host-Only Mode (No `netlab setup` Required)

Start GenieACS on host ports only without touching network namespaces:

```bash
netlab cwmp up --backend genieacs --mode host
netlab cwmp status --backend genieacs --json
netlab cwmp down --backend genieacs
```

---

## 4. CLI Command Reference (`netlab cwmp`)

| Command | Root Required | Description |
| :--- | :---: | :--- |
| `netlab cwmp up [--backend mock\|genieacs] [--mode auto\|netns\|host] [--acs-mode ...] [--rpc ...] [--ns <ns>] [--bridge <br>] [--wait-ready <sec>] [--dry-run] [--json]` | Only for `netns` | Starts Mock CWMP daemons (`cwmp-mock-acs`, `cwmp-mock-fs`, `cwmp-mock-stun`) or GenieACS Docker stack + Dual-Vantage interconnect. |
| `netlab cwmp down [--backend mock\|genieacs\|all] [--dry-run] [--json]` | Only if unlinking `netns` | Stops CWMP mock daemons and/or tears down GenieACS containers and `NETLAB_CWMP_*` interconnect. |
| `netlab cwmp status [--backend mock\|genieacs] [--json]` | No | Reports active daemons/containers, interconnect state, and endpoint URLs (`schema_version: 1`). |
| `netlab cwmp link-wan [--ns <ns>] [--bridge <br>] [--dry-run] [--json]` | Yes | Links an already-running GenieACS stack into `ns-wan` (or creates a dedicated namespace on the WAN bridge). |
| `netlab cwmp unlink-wan [--dry-run] [--json]` | Yes | Idempotently tears down `v-cwmp-host`, host route, `NETLAB_CWMP_*` chains, secondary IP (if added), and `state/cwmp-genieacs.json`. |
| `netlab cwmp debug [status\|on\|off\|<filter>] [--json]` | No | Inspects or configures GenieACS MongoDB `cwmp.debug` tracing filter (e.g., `on` sets `"1"` for all devices). |
| `netlab cwmp logs [cwmp\|proxy\|mock\|clean] [--lines N]` | No | Displays tail lines from `genieacs-debug.yaml`, `cwmp_access.log`, `acs_audit.jsonl`, or truncates log files (`clean`). |
| `netlab cwmp latency [--log <path>] [--rpc <name>] [--json]` | No | Computes per-RPC latency statistics (`count`, `min_ms`, `avg_ms`, `p95_ms`, `max_ms`) from GenieACS YAML debug logs. |

---

## 5. Scenario Catalog & Artifacts

### Protocol Suite (`tests/scenarios/test_cwmp_protocol.py` - Virtual Mode)

| Test ID | Function | Scope & Pass Criteria |
| :--- | :--- | :--- |
| **TC-CWMP-01** | `test_tc_cwmp_01_bootstrap_and_config_download` | `0 BOOTSTRAP` + `1 BOOT` Inform, HTTP Digest Auth, TLS 1.2 `Download` (`config.xml`), `TransferComplete`, and WAN `.pcap` capture. |
| **TC-CWMP-02** | `test_tc_cwmp_02_remote_control_hold_request_and_uri_encoding` | `6 CONNECTION REQUEST` Inform, `HoldRequests=1` deferral via empty POST, and URI-encoded special characters (`#`, `&`, `@`, `!`) in `GetParameterValuesResponse`. |
| **TC-CWMP-03** | `test_tc_cwmp_03_wan_access_control_whitelist_and_udp_cr` | Whitelisted WAN IP (`10.10.0.10`) receives HTTP `401` challenge; unauthorized WAN IP (`10.10.0.222`) receives HTTP `403` / drop. |
| **TC-CWMP-04** | `test_tc_cwmp_04_emergency_diagnostic_log_reporting` | Out-of-band diagnostic event (`device_log`) delivered in Inform + anti-flood throttle interval check. |
| **TC-CWMP-05** | `test_tc_cwmp_05_fault_codes_and_upgrade_guards` | Fault `8800` graceful failover, Fault `8811` factory reset preserving active firmware, plus downgrade rejection and active-multicast/WAN-traffic IDLE guards. |

### Live Hardware DUT Compliance Suite (`tests/scenarios/test_cwmp_live_dut.py` - Physical Mode)

Each live compliance test case automatically captures full bidirectional WAN packets (CWMP + Connection Request ports) and slices the exact GenieACS SOAP debug trace for that test window via `CwmpFlowCapture`, producing `scorecard.json`, `flow_trace.json`, `flow_summary.txt`, `flow_diagram.mmd`, `pcap_timeline.txt`, and `captures/<test_id>_wan.pcap`. All mutating tests restore DUT parameters and GenieACS presets cleanly in `finally`.

| Test ID | Function | TR-069 / TR-181 Standard Proven |
| :--- | :--- | :--- |
| **TC-CWMP-LIVE-01** | `test_tc_cwmp_live_01_inform_and_mandatory_tr181_gpv` | TR-069 session state machine (`Inform` -> `401` Digest -> `InformResponse` -> Empty POST -> `GetParameterValues` -> `GetParameterValuesResponse` -> `204`), `6 CONNECTION REQUEST` event code, and mandatory TR-181 parameters (`SoftwareVersion`, `HardwareVersion`, `UpTime`, `ConnectionRequestURL`). |
| **TC-CWMP-LIVE-02** | `test_tc_cwmp_live_02_spv_roundtrip_and_persistence` | `SetParameterValues` (`Status=0`) write, subsequent `GetParameterValues` readback persistence on `Device.DeviceInfo.ProvisioningCode`, and clean restoration to original value. |
| **TC-CWMP-LIVE-03** | `test_tc_cwmp_live_03_connection_request_provisioning_and_digest_auth` | BBF TR-069 sec 3.2.2 Connection Request HTTP Digest authentication (`401` + `WWW-Authenticate: Digest` unauthenticated, `401` wrong password, `200`/`204` + `6 CONNECTION REQUEST` Inform on valid ACS-provisioned credentials) and TR-181 write-only password enforcement (`ConnectionRequestPassword` returned as empty `""` in SOAP `GetParameterValuesResponse`). |
| **TC-CWMP-LIVE-04** | `test_tc_cwmp_live_04_get_parameter_names_subtree_refresh` | `GetParameterNames` subtree discovery via `refreshObject` (`Device.DeviceInfo`), validating `GetParameterNames` -> `GetParameterNamesResponse` (>0 entries), clean `204` close, and zero faults. |
| **TC-CWMP-LIVE-05** | `test_tc_cwmp_live_05_standard_cpe_soap_fault_9007_and_recovery` | Standard CPE SOAP Fault handling (`9003`/`9007` when attempting `SetParameterValues` with invalid `PeriodicInformInterval=0`), clean session close without crash, fault clearing, and immediate post-fault session recovery. |
| **TC-CWMP-LIVE-06** | `test_tc_cwmp_live_06_autonomous_periodic_inform` | Autonomous `2 PERIODIC` Inform timer firing without any Connection Request (temporarily suspends GenieACS `inform` preset during the test window, sets `PeriodicInformInterval=10`, captures autonomous `2 PERIODIC` session, and restores preset + original interval in `finally`). |

Run the live compliance suite with flow capture:

```bash
# Direct execution (physical topology + GenieACS already running)
sudo pytest tests/scenarios/test_cwmp_live_dut.py --profile physical -v

# Or via devflow from the workspace hub
devflow verify --suite netlab --scenario test_tc_cwmp_live --json
```

### Persisted State & Artifacts (`schema_version: 1`)

- `state/cwmp-genieacs.json`: Atomic interconnect snapshot (saved with `0644` and `preserve_sudo_owner`).
- `state/cwmp/`: Rendered `docker-compose.yml`, `nginx.conf`, `certs/server.{crt,key}`, `files/config.xml`, `provisions/bootstrap_cpe.js`.
- `logs/cwmp/genieacs/genieacs-debug.yaml`: Full SOAP YAML transaction trace for `netlab cwmp latency` and `CwmpFlowCapture`.
- `logs/cwmp/nginx/cwmp_access.log`: TLS reverse proxy access logs (cipher, protocol, status).
- `artifacts/run_<timestamp>/tc_cwmp_live_*/`:
  - `scorecard.json`: Versioned test verdict, check items, metrics, and linked artifact paths.
  - `flow_trace.json`: Machine-readable CWMP HTTP/SOAP step timeline (`schema_version: 1`, zero credentials).
  - `flow_summary.txt`: Human-readable ASCII timeline table (direction, HTTP status, RPC, `cwmp:ID`, events, faults).
  - `flow_diagram.mmd`: Ready-to-render Mermaid `sequenceDiagram` of the captured session.
  - `pcap_timeline.txt`: Pure-ASCII `tshark` summary of TCP handshake + HTTP Connection Request + CWMP packets.
- `artifacts/run_<timestamp>/captures/`: Per-test full-payload `.pcap` files (`tc_cwmp_live_*_wan.pcap`) and `manifest.json`.

---

## 6. Programmatic Usage (`GenieAcsNbiClient` & Mock Servers)

Write custom CWMP scenarios using the session fixtures (`cwmp_manager`, `cwmp_nbi`) or import directly from `netlab.cwmp`:

```python
from netlab.cwmp import GenieAcsNbiClient, MockAcsConfig, MockAcsServer

# Automate a live DUT registered in GenieACS
nbi = GenieAcsNbiClient("http://127.0.0.1:7557")
device = nbi.wait_for_device(timeout_s=30.0)
nbi.set_parameter_values(
    device.device_id,
    {
        "Device.ManagementServer.PeriodicInformEnable": True,
        "Device.ManagementServer.PeriodicInformInterval": 300,
    },
    connection_request=True,
)
assert nbi.list_faults(device.device_id) == []

# Or spin up an isolated loopback Mock ACS in unit tests (ephemeral port 0)
with MockAcsServer(MockAcsConfig(host="127.0.0.1", port=0, mode="hold_request", next_rpc="get_param")) as acs:
    print(acs.url)
```

---

## 7. Troubleshooting

- **DUT does not register in GenieACS:**
  1. Check `netlab --profile physical cwmp status --backend genieacs --json` and verify `interconnect.active` is `true` and all 3 containers are `Up`.
  2. If using HTTPS (`https://10.10.0.10:40443/`), confirm whether the DUT's `tr69c` trusts the self-signed certificate in `state/cwmp/certs/server.crt`. For initial bring-up without CA provisioning, use plaintext `http://10.10.0.10:7547/`.
  3. Check `netlab cwmp logs cwmp --lines 50` and `netlab cwmp logs proxy --lines 50` to verify packets reach GenieACS.
- **Connection Request fails or times out:**
  - Verify the DUT's `ConnectionRequestURL` is reachable from `10.10.0.10` inside `ns-wan` (`sudo ip netns exec ns-wan curl -v http://<dut_wan_ip>:30005/`).
  - If the DUT enforces HTTP Digest auth on Connection Requests, configure matching credentials in GenieACS or disable Connection Request auth during initial testing.
- **`netlab cwmp latency` reports 0 matched pairs:**
  - Run `netlab cwmp debug status`; if `DISABLED`, enable tracing with `netlab cwmp debug on` and trigger a new Inform / RPC.
- **Docker permission error when running non-root:**
  - Add your user to the `docker` group (`sudo usermod -aG docker $USER && newgrp docker`) or run `sudo netlab cwmp ...`.
- **Port conflict (`3000`, `7547`, `7557`, `40443`) on `cwmp up`:**
  - Check `docker ps -a` for legacy containers from older standalone labs and stop them before running `netlab cwmp up --backend genieacs`.
