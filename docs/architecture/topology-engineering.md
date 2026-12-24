# Topology Engineering & Implementation Guide

This document describes the full `netlab` network topology design across every plane (DUT WAN/LAN, WAN Internet transit, CWMP/GenieACS interconnect, and host management) and the Linux networking and software engineering techniques used to build, isolate, shape, supervise, verify, and tear it down safely.

For high-level package layout and CLI/pytest ownership rules, see [Architecture Overview](overview.md). For CWMP protocol details and SOAP/TLS workflows, see [CWMP Architecture](../subsystems/cwmp/architecture.md). For configuration keys and overrides, see [Configuration Reference](../reference/configuration.md).

---

## 1. Design Goals

Every topology mechanism in `netlab` targets six operational invariants:

1. **Host Isolation:** Lab broadcast, multicast, DHCP, and IPv6 Router Advertisements (RAs) must never pollute host routing tables, DNS, or default-route NICs.
2. **Deterministic Addressing & Reproducibility:** Same namespaces, interface roles, MAC schemes, IP plans, and `tc` shapers on every run, with idempotent re-execution.
3. **Docker Coexistence:** Host firewall and NAT rules must work alongside Docker-managed `raw`, `nat`, and `filter` chains without breaking container traffic or requiring edits to Docker daemon config.
4. **Privilege Split & Non-Root Observability:** Read-only inspection (`status`, `diagnose`), log/capture purging, `--dry-run`, and the offline unit suite must run without `sudo`.
5. **Crash-Safe Rollback:** Any failure or `KeyboardInterrupt` mid-setup must unwind partially created resources in LIFO order and leave no orphan daemons, rules, or state files.
6. **Zero Side Effects Under `--dry-run`:** Every mutating command flows through `CommandRunner`, so `DryRunRunner` emits the exact command sequence without modifying kernel state, files, PIDs, or processes.

---

## 2. Full Topology Architecture

### 2.1 Physical Mode (Full Multi-Plane View)

In `physical` mode with both WAN Internet (`wan.internet_enable=true`) and GenieACS CWMP (`cwmp.enable=true`, `cwmp.backend=genieacs`) active, four isolated planes coexist on the same Linux host:

```mermaid
flowchart TB
    subgraph HOST["Host Root Namespace"]
        UPLINK["<uplink_if> (Host Mgmt / Default Route)"]
        VINET["v-wan-inet (100.64.250.1/30, IPv6 off)"]
        VCWMP["v-cwmp-host (100.64.251.1/30)"]
        BRCWMP["br-netlab-cwmp (10.20.0.1/24)"]
        BRWAN["br-test-wan (L2 only, IPv6 off)"]
        BRLAN["br-test-lan (host_bridge_ip/prefix, accept_ra=0)"]
        WANIF["<wan_if> (no IP, unmanaged)"]
        LANIF["<lan_if> (no IP, unmanaged)"]
        STBIF["<stb_if> (optional dedicated NIC)"]
    end

    subgraph DOCKER["Docker Network (10.20.0.0/24)"]
        PROXY["TLS Proxy (.10)"]
        ACS["GenieACS Server (.11)"]
        MONGO["MongoDB (.12)"]
    end

    subgraph NSWAN["ns-wan (WAN Simulator)"]
        EINET["eth-inet (100.64.250.2/30, default gw)"]
        ECWMP["eth-cwmp (100.64.251.2/30)"]
        WANETH["eth0 (10.10.0.1/24, 2001:db8:10::1/64, fe80::1/64)"]
    end

    subgraph DUTBOX["Hardware DUT"]
        DWAN["DUT WAN Port"]
        DLAN["DUT LAN Port"]
    end

    subgraph LANNS["LAN Client Namespaces"]
        PC["ns-pc (tbf, qlen 10000)"]
        STB["ns-stb (tbf, qlen 10000)"]
        WLAN["ns-wlan2g / 5g / 6g"]
        PHONE["ns-phone1 / 2"]
    end

    UPLINK -- "NAT + FWD (NETLAB_WAN_*)" --> VINET
    VINET <-->|"veth (Double-NAT boundary)"| EINET
    BRCWMP --- PROXY
    BRCWMP --- ACS
    BRCWMP --- MONGO
    BRCWMP -- "Pure L3 (NETLAB_CWMP_*)" --> VCWMP
    VCWMP <-->|"veth (No NAT)"| ECWMP

    WANETH <-->|"v-wan-h (IPv6 off)"| BRWAN
    BRWAN --- WANIF
    WANIF --- DWAN

    DLAN --- LANIF
    LANIF --- BRLAN
    BRLAN <-->|"v-pc-h"| PC
    BRLAN <-->|"v-stb-h (if stb_if unset)"| STB
    BRLAN <-->|"v-w2g/w5g/w6g-h"| WLAN
    BRLAN <-->|"v-ph1/ph2-h"| PHONE
    DLAN -. "optional" .-> STBIF
```

Key architectural boundaries:
- **`<uplink_if>` is never bridged:** It stays under host/NetworkManager control and is only referenced by `iptables` NAT/forwarding rules for `v-wan-inet`.
- **Two disjoint CGNAT transit `/30` links:** `100.64.250.0/30` (WAN Internet, double-NAT) and `100.64.251.0/30` (CWMP GenieACS, pure L3) avoid colliding with lab LAN/WAN RFC1918 ranges and with each other.
- **L2-only WAN bridge on host:** `br-test-wan` carries no host IPv4 or IPv6 address and disables host L3 IPv6.
- **RA-isolated LAN bridge on host:** `br-test-lan` holds `lan.host_bridge_ip/<prefix>` for optional direct host reachability to the DUT LAN while setting `accept_ra=0` so DUT RAs cannot inject host IPv6 addresses or default routes.

### 2.2 Virtual Mode

`virtual` mode requires zero physical test NICs and inserts an emulated Linux router (`ns-dut`) between `ns-wan` and the 7 LAN client namespaces:

```mermaid
flowchart LR
    WAN["ns-wan\neth0: 10.10.0.1/24\n2001:db8:10::1/64"] <-->|"veth (1000mbit TBF)"| DUTWAN["ns-dut eth-wan\n10.10.0.100/24\n2001:db8:10::2/64"]
    subgraph DUT["ns-dut (Router + NAT + Multicast)"]
        DUTWAN --> FWD["ip_forward + mc_forwarding\nMASQUERADE on eth-wan\nroute 224.0.0.0/4 -> br-lan"]
        FWD --> BRLAN["br-lan (mcast_snooping=1)\n192.168.1.1/24\n2001:db8:100::1/64"]
    end
    BRLAN <-->|"1000mbit TBF"| PC["ns-pc (.10)"]
    BRLAN <-->|"100mbit TBF, qlen 10000"| STB["ns-stb (.20)"]
    BRLAN <--> WLAN["ns-wlan2g/5g/6g (.31-.33)"]
    BRLAN <--> PHONE["ns-phone1/2 (.41-.42)"]
```

- `ns-wan` routes the masked LAN subnet (`ip_network(f"{lan.gateway_ip}/{lan.prefix}", strict=False)`) and `default` via `wan.dut_wan_ip`, and `224.0.0.0/4` out `eth0`.
- Optional WAN Internet (`wan_internet=True`) and CWMP (`cwmp=True`) can still attach directly to `ns-wan` in virtual mode.

### 2.3 Coexistence Mode (`coex`)

`coex` creates two isolated LAN cells without a WAN namespace for multi-AP or multi-cell wireless tests:

- **Cell 1:** `<lan_if>` -> `br-test-lan` (`accept_ra=0`, `lan.host_bridge_ip/<prefix>`) <-> `v-pc-h` <-> `ns-pc`.
- **Cell 2:** `<lan2_if>` -> `br-test-lan2` (`accept_ra=0`, `coex.host_bridge_ip/<prefix>`) <-> `v-pc2-h` <-> `ns-pc2`.
- Explicit `wan_internet=True` and `cwmp=True` are rejected with `ConfigError` in `coex` mode because no `ns-wan` exists.

---

## 3. Linux Networking Primitives & Build Techniques

All kernel networking mutations are centralized in `NetlinkCli` (`src/netlab/infra/netlink_cli.py`), which wraps `ip -j`, `tc`, `iptables`, `sysctl`, and `nmcli` over `CommandRunner`. State inspection uses JSON output (`ip -j ...`) rather than brittle text scraping.

### 3.1 Network Namespaces

`NetlinkCli.create_netns()` checks `ip -j netns list` for idempotency before calling `ip netns add <ns>`, then always brings loopback up (`ip -n <ns> link set lo up`).

Role-to-namespace mapping:

| Mode | Created Namespaces |
| :--- | :--- |
| `virtual` (9) | `ns-wan`, `ns-dut`, `ns-pc`, `ns-stb`, `ns-wlan2g`, `ns-wlan5g`, `ns-wlan6g`, `ns-phone1`, `ns-phone2` |
| `physical` (8) | `ns-wan`, `ns-pc`, `ns-stb`, `ns-wlan2g`, `ns-wlan5g`, `ns-wlan6g`, `ns-phone1`, `ns-phone2` |
| `coex` (2) | `ns-pc`, `ns-pc2` |

### 3.2 Veth Pairs & Deterministic MAC Addressing

Two creation patterns are used depending on whether both ends must be renamed:

- **Direct peer placement** (physical/coex & transit links):
  ```bash
  ip link add <host_dev> [address <mac_a>] type veth peer name eth0 [address <mac_b>] netns <target_ns>
  ```
  Avoids an intermediate rename and atomically places the inner endpoint directly into the target namespace.
- **Create-move-rename** (virtual mode links between two non-root namespaces):
  ```bash
  ip link add <dev_a> [address <mac_a>] type veth peer name veth-client [address <mac_b>]
  ip link set <dev_a> netns ns-dut
  ip link set veth-client netns <client_ns>
  ip -n <client_ns> link set veth-client name eth0
  ```

For LAN client veths, `_mac_pair_from_ip()` (`src/netlab/infra/topology.py:132`) derives locally administered unicast MACs from the client's last IPv4 octet (`hex_oct`):
- Host / DUT-side peer (`dev_a`): `02:00:00:00:02:<hex_oct>`
- Client-side `eth0` (`dev_b`): `02:00:00:00:01:<hex_oct>`

This ensures stable DHCP client identification, predictable ARP/FDB entries, and readable packet captures across restarts.

### 3.3 L2 Bridges & Physical NIC Attachment

Bridges are created idempotently with `ip link add name <br> type bridge`. In virtual mode, `ns-dut`'s `br-lan` enables IGMP/MLD snooping (`mcast_snooping 1`) to emulate residential gateway multicast behavior.

Attaching a physical test NIC follows a strict sequence in `_attach_physical_to_bridge()` (`src/netlab/infra/topology.py:447`):

1. `nmcli dev set <iface> managed no` -- prevents NetworkManager from fighting DHCP/IP/routes on the test NIC.
2. Push rollback action to restore `managed yes` and `link up`.
3. `ip addr flush dev <iface>` -- strips any stale host IP addresses before bridging.
4. `ip link set dev <iface> master <bridge>`
5. `ip link set dev <iface> up`

Before step 1 runs, `SafetyGuard.assert_safe_test_interface()` verifies the NIC is not backing any host IPv4, IPv6, or ECMP multipath default route.

### 3.4 IPv6 Configuration, DAD Suppression & Host RA Isolation

IPv6 is handled asymmetrically by design to prevent host route pollution while keeping client namespaces fully IPv6-capable:

| Interface | Sysctl Settings | Purpose |
| :--- | :--- | :--- |
| `br-test-wan` (host) | `disable_ipv6=1` | Blocks `ns-wan` RAs from adding host routes/addresses while preserving L2 IPv6 bridging to the DUT. |
| `v-wan-h` (host) | `disable_ipv6=1` | Same protection at the host peer endpoint of `ns-wan`. |
| `br-test-lan` / `br-test-lan2` (host) | `accept_ra=0` | Prevents DUT LAN RAs (e.g., delegated `IA_PD` prefix) from injecting global IPv6 addresses or a default IPv6 route onto the host. Set *before* attaching the physical LAN NIC to avoid any race window. |
| `v-wan-inet` / `eth-inet` | `disable_ipv6=1` | Guarantees the WAN Internet L3 transit is strictly IPv4-only. |
| `ns-wan:eth0` | `dad_transmits=0`, `accept_dad=0`, `disable_ipv6=0`, `forwarding=1` (on `all`, `default`, `eth0`) | Immediate IPv6 availability (`nodad`) with deterministic link-local router `fe80::1/64` and global prefix (e.g., `2001:db8:10::1/64`). |
| LAN client `eth0` | `accept_ra=2`, `autoconf=1`, `all.forwarding=0` | Allows client namespaces to accept DUT RAs and perform SLAAC even if forwarding defaults vary, while remaining end hosts. |

Why `accept_ra=0` on `br-test-lan` instead of `disable_ipv6=1`? Setting `accept_ra=0` stops `ndisc_router_discovery()` from processing both Prefix Information Options (SLAAC) and Router Lifetimes (default route), while keeping `fe80::/64` link-local usable on the bridge if an operator explicitly runs scoped link-local diagnostics (`%br-test-lan`).

### 3.5 Traffic Shaping (`tc` TBF) & Socket Buffer Tuning

Wire-rate and IPTV emulation rely on Token Bucket Filter (`tbf`) qdiscs applied via `NetlinkCli.apply_tbf()`:

```bash
tc qdisc replace dev <iface> root tbf rate <rate> burst <burst> [limit <limit> | latency 50ms]
```

- When `limit` is explicitly configured (e.g., STB `limit 4mb`), it caps queued bytes directly; otherwise `latency 50ms` is used.
- Rate-limited host veths (`v-pc-h`, `v-stb-h` in physical mode) and virtual STB endpoints (`veth-dut-stb`, `ns-stb:eth0`) raise `txqueuelen` to `10000` to avoid premature packet drops during microbursts.
- High-throughput namespaces (`ns-wan`, `ns-dut` in virtual mode, `ns-pc`, `ns-stb`) apply:
  - `net.core.rmem_max = 16777216` (16 MiB)
  - `net.core.wmem_max = 16777216` (16 MiB)
  - `net.core.netdev_max_backlog = 10000`

---

## 4. L3 Isolation & Firewall Engineering

The two external-facing L3 links attached to `ns-wan` use fundamentally different NAT policies tailored to their jobs.

| Dimension | WAN Internet (`WanInternetManager`) | CWMP / GenieACS (`GenieAcsManager`) |
| :--- | :--- | :--- |
| Transit veth pair | `v-wan-inet` <-> `eth-inet` | `v-cwmp-host` <-> `eth-cwmp` |
| Default transit CIDR | `100.64.250.0/30` (`.1` host, `.2` `ns-wan`) | `100.64.251.0/30` (`.1` host, `.2` `ns-wan`) |
| NAT strategy | **Double-NAT** (`MASQUERADE` in `ns-wan` + host) | **Pure L3** (zero SNAT/DNAT in either direction) |
| Why | Hides lab subnet behind host uplink; works over any upstream ISP/office router with no extra routes. | Preserves real ACS IP (DUT ACLs/TLS) and real CPE IP (Connection Request targeting & forensics). |
| IPv6 on transit | Disabled on both ends | IPv4-only routed plane |
| Host chains | `NETLAB_WAN_IN`, `NETLAB_WAN_FWD`, `NETLAB_WAN_NAT` | `NETLAB_CWMP_RAW`, `NETLAB_CWMP_FWD`, `NETLAB_CWMP_NO_NAT` |
| `ns-wan` chains | `NETLAB_WAN_NS_FWD`, `NETLAB_WAN_NS_OUT`, `NETLAB_WAN_NS_NAT` | `NETLAB_CWMP_NS_FWD` |

### 4.1 WAN Internet Uplink (`Double-NAT` + Isolation)

Implemented in `WanInternetManager` (`src/netlab/infra/wan_internet.py`):

1. **Pre-validation:** Resolves the host IPv4 default-route uplink via `resolve_uplink_interface()` (before mutating any physical test NIC during `setup()`). Derives `host_ip` (network + 1) and `ns_ip` (network + 2) in O(1) via `_derive_transit_endpoints()`, rejecting prefix lengths `> 30`.
2. **Idempotent state tracking:** Reads `previous_ip_forward` from existing `state/wan-internet.json` when re-enabling so the host's *original* `net.ipv4.ip_forward` value is preserved and restored only when disabling.
3. **`ns-wan` egress boundary (`NETLAB_WAN_NS_*`):**
   - `POSTROUTING` position 1 -> `NETLAB_WAN_NS_NAT`: `MASQUERADE` out `eth-inet`.
   - `FORWARD` position 1 -> `NETLAB_WAN_NS_FWD`: drops multicast (`224.0.0.0/4`) and DHCP (`udp/67:68`), permits `wan_lab_iface -> eth-inet` and `ESTABLISHED,RELATED` return traffic, drops everything else.
   - `OUTPUT` position 1 -> `NETLAB_WAN_NS_OUT`: drops locally generated multicast and DHCP packets from leaking onto `eth-inet`.
4. **Host boundary (`NETLAB_WAN_*`):**
   - Inserted at **rule position 1** so rules evaluate before Docker's `DOCKER-USER`/`DOCKER-ISOLATION` chains.
   - `INPUT` -> `NETLAB_WAN_IN`: allows `ESTABLISHED,RELATED` and ICMP echo-request; drops all other traffic originating from the lab toward host services.
   - `FORWARD` -> `NETLAB_WAN_FWD`:
     1. Allows `ESTABLISHED,RELATED` from `<uplink_if>` to `v-wan-inet`.
     2. Drops multicast (`224.0.0.0/4`) and DHCP (`udp/67:68`).
     3. Allows configured `wan.internet_upstream_dns` on TCP/UDP port `53` even when private ranges are blocked (so internal corporate DNS servers still resolve if configured).
     4. When `wan.internet_block_private=true`, drops egress to RFC1918/CGNAT/link-local CIDRs: `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `100.64.0.0/10`, and `169.254.0.0/16`.
     5. Accepts remaining traffic from `transit_cidr` out `<uplink_if>`, followed by a final `DROP`.
   - `POSTROUTING` -> `NETLAB_WAN_NAT`: `MASQUERADE` `transit_cidr` out `<uplink_if>`.
5. **Managed DNS resolution:** Writes `/etc/netns/<wan_ns>/resolv.conf` prefixed with `# Managed by netlab wan-internet`. On `disable()`, unmanaged files without that header are never deleted.
6. **Orphan cleanup:** On teardown, inspects `iptables -S` to discover and remove stale `NETLAB_WAN_*` chains even if `state/wan-internet.json` was lost.

### 4.2 CWMP / GenieACS Interconnect (`Pure L3`, Docker-Safe)

Implemented in `GenieAcsManager` (`src/netlab/cwmp/genieacs_manager.py`):

1. **Docker network topology:** Creates a Compose network backed by Linux bridge `br-netlab-cwmp` (`10.20.0.0/24`) hosting three containers: TLS proxy (`.10`), GenieACS server (`.11`), and MongoDB (`.12`).
2. **Static bidirectional routes (no NAT):**
   - Host: `ip route replace <wan_ipv4_subnet> via 100.64.251.2 dev v-cwmp-host`
   - `ns-wan`: `ip route replace <cwmp_docker_subnet> via 100.64.251.1 dev eth-cwmp`
3. **Bypassing Docker 28+ `raw/PREROUTING` protection:** Newer Docker engines install `PREROUTING` `DROP` rules in the `raw` table for packets destined to container IPs arriving from non-bridge interfaces. `NETLAB_CWMP_RAW` is inserted at position 1 in `raw/PREROUTING`:
   ```bash
   iptables -t raw -A NETLAB_CWMP_RAW -i v-cwmp-host -d 10.20.0.0/24 -j ACCEPT
   ```
4. **Scoped bidirectional `FORWARD` rules:** `NETLAB_CWMP_FWD` (host position 1) permits only `v-cwmp-host <-> br-netlab-cwmp`; `NETLAB_CWMP_NS_FWD` (`ns-wan` position 1) permits only `eth0 <-> eth-cwmp`.
5. **Bypassing Docker's default `MASQUERADE`:** `NETLAB_CWMP_NO_NAT` (`nat/POSTROUTING` position 1) returns `ACCEPT` for `10.20.0.0/24 -> 10.10.0.0/24` going out `v-cwmp-host` so the DUT observes the real ACS source IP rather than the transit IP.

---

## 5. Control-Plane Services & Client Provisioning

### 5.1 WAN Simulator Services (`ns-wan`)

`WanServiceManager` (`src/netlab/infra/wan.py`) runs inside `ns-wan` using templates rendered from `configs/templates/`:

- **DHCPv4 / DHCPv6 / RA:** Prefers `kea-dhcp4`, `kea-dhcp6`, and `radvd`, with automatic fallback to `dnsmasq-wan` under `auto` mode if Kea is unavailable or fails startup (emitting a warning if `IA_PD` support degrades).
- **DHCPv4 Option 43 (Zero-Touch ACS Discovery):** When configured, `encode_dhcp_option43_acs_url()` encodes the ACS URL as TLV `0x01 <length> <ascii>` for both Kea and dnsmasq.
- **Local WAN DNS (`dnsmasq-dns`):** Bound exclusively to `wan.ipv4_ip` inside `ns-wan`. When WAN Internet is enabled, it adds upstream `server=<dns>` forwarders and removes `local=/example.com/` so external domains resolve; toggling `netlab wan internet on|off` live-restarts `dnsmasq-dns`.
- **WAN TFTP (`tftp-wan`):** Pure-Python dual-stack UDP/69 server bound inside `ns-wan`, serving files from `state/tftp/`.

### 5.2 LAN Namespace DHCP Clients

`LanDhcpManager` (`src/netlab/infra/dhcp_client.py`) provisions `eth0` in LAN client namespaces when `lan.dhcp_client=true`:

- Stops stale client processes before starting fresh ones during `physical` and `coex` setup.
- Generates `state/udhcpc_hook.sh` (`0o755`), which **flushes IPv4 only** (`ip -4 addr flush`) on `deconfig`/`renew`/`bound` so SLAAC IPv6 addresses and routes on `eth0` remain intact during DHCPv4 renewals.
- Uses `udhcpc` as primary client (passing per-role hostname and vendor class ID) with `dhclient -4 -nw` fallback, plus optional `dhclient -6 -nw` in dual-stack mode.
- Sets `accept_ra=2`, `autoconf=1`, and `all.forwarding=0` on each client interface prior to starting the daemon.

---

## 6. Lifecycle Safety, Rollback & Persistence

### 6.1 LIFO Rollback on `BaseException`

`TopologyManager.setup()` creates a per-run `_RollbackStack` (`src/netlab/infra/topology.py:138`). Every mutating phase pushes its inverse action immediately (bridge deletion, `nmcli` restore, namespace deletion, veth deletion, WAN Internet `disable()`, WAN daemon `stop()`, CWMP `down()`, DHCP `stop()`). Catching `BaseException` ensures both ordinary failures and `KeyboardInterrupt` unwind in strict LIFO order; individual rollback exceptions are swallowed so cleanup finishes completely before re-raising.

### 6.2 Safe Teardown (`cleanup()`)

`TopologyManager.cleanup()` executes teardown in reverse dependency order:
1. Release and stop LAN DHCP clients.
2. Stop WAN daemons.
3. Call `cwmp_manager.teardown_if_active()` (removes chains, routes, transit veth, and state).
4. Disable WAN Internet (`WanInternetManager.disable()`).
5. Stop tracked PIDs via `ProcessSupervisor`.
6. Remove known veths (including `v-wan-inet`), namespaces, bridges, and defensive VLAN sub-interfaces.
7. Restore physical NICs (`nmcli dev set <if> managed yes` + `up`), or bring them down with `--down` while explicitly skipping default-route interfaces.
8. Unlink `state/topology.json`.

Selective log/capture/artifact deletion (`purge_data()`) never calls `require_root()`, leaves `state/topology.json` intact, and raises `PrivilegeError` rather than ignoring `PermissionError`.

### 6.3 Process Supervision & Atomic State Files

- **`ProcessSupervisor`** spawns children with `start_new_session=True`, reaps exited `Popen` handles via `poll()`, checks `/proc/<pid>/stat` for zombie state (`Z`), and escalates `SIGTERM -> SIGKILL` per process group.
- **Atomic JSON persistence:** `state/topology.json`, `state/wan-internet.json`, and `state/cwmp-genieacs.json` all carry `"schema_version": 1` and are written via `tempfile.mkstemp(..., dir=parent)` -> `flush()` -> `os.fsync()` -> `chmod 0o644` -> `preserve_sudo_owner()` -> `os.replace()`. Restoring `SUDO_UID`/`SUDO_GID` keeps subsequent non-root `status`, `diagnose`, and `cleanup logs|captures|artifacts|data` calls working even after `sudo netlab setup`.

---

## 7. Verification & Troubleshooting Playbook

### 7.1 Standard Inspection Commands

| Goal | Command |
| :--- | :--- |
| Summary (non-root) | `netlab status` |
| Full per-namespace IPs & gateways | `sudo netlab status` |
| Host IPv4 & IPv6 routing (check for RA leaks) | `ip -4 route show && ip -6 route show` |
| `ns-wan` addresses & routes | `sudo ip -n ns-wan a && sudo ip -n ns-wan r && sudo ip -6 -n ns-wan r` |
| Verify LAN bridge RA protection | `sysctl net.ipv6.conf.br-test-lan.accept_ra net.ipv6.conf.br-test-wan.disable_ipv6 net.ipv6.conf.v-wan-h.disable_ipv6` |
| Verify host isolation & NAT chains | `sudo iptables -S \| grep NETLAB_` and `sudo iptables -t nat -S \| grep NETLAB_` and `sudo iptables -t raw -S \| grep NETLAB_` |
| Verify `ns-wan` firewall & NAT chains | `sudo ip netns exec ns-wan iptables -S && sudo ip netns exec ns-wan iptables -t nat -S` |
| Inspect GenieACS Docker containers | `sudo docker ps --filter name=netlab-genieacs` |
| Inspect GenieACS Docker bridge IPs | `sudo docker network inspect cwmp_netlab-genieacs-net` |
| Direct host connectivity check to DUT | `ping -c 2 -W 1 -I br-test-lan <dut_lan_ip>` |

### 7.2 Common Pitfalls & Quick Checks

- **Host gains an unexpected IPv6 default route via `br-test-lan`:** Confirm `net.ipv6.conf.br-test-lan.accept_ra` is `0`. On an already-running legacy topology, fix live without recreating bridges:
  ```bash
  sudo sysctl -w net.ipv6.conf.br-test-lan.accept_ra=0
  sudo ip -6 route del default via <dut_link_local> dev br-test-lan
  sudo ip -6 addr flush dev br-test-lan scope global dynamic
  ```
- **`docker ps --filter network=br-netlab-cwmp` returns empty:** `br-netlab-cwmp` is the Linux bridge name, whereas the Docker network name is prefixed by the Compose project (e.g., `cwmp_netlab-genieacs-net`). Filter by container name (`--filter name=netlab-genieacs`) or inspect the Docker network name directly.
- **`br-test-lan` host IP does not match DUT LAN subnet:** In `physical` mode, `lan.host_bridge_ip` defaults to `192.168.1.250` while clients obtain DHCP from the real DUT. If the DUT serves a different subnet (e.g., `192.168.200.0/24`), override `lan.gateway_ip` and `lan.host_bridge_ip` in `configs/profiles/physical.local.yaml` so host-originated LAN probes reach the DUT directly. (When `dut.netns` is set to `ns-pc`, DUT SSH already originates from `ns-pc`'s DHCP address.)
- **Non-root `netlab status` shows `-` for IPv4/Gateway columns:** Expected behavior because entering namespaces via `ip netns exec` requires root. Re-run with `sudo netlab status` to display per-namespace addressing.
