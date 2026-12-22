# WAN Internet Uplink Design (`netlab`)

**Date:** 2026-12-10
**Repository:** `netlab`
**Status:** Implemented (merged to `main` at `5d4e7f4`)

## 1. Intent and Problem Statement

`netlab` builds isolated Linux network-namespace topologies (`ns-wan`, `ns-dut`, `ns-pc`, `ns-stb`, Wi-Fi station namespaces) to test gateway devices under deterministic conditions. Today `ns-wan` has only a single interface (`eth0`) facing `br-test-wan` (physical mode) or `ns-dut` (virtual mode) and no upstream path to the Internet, while its local DNS server (`dnsmasq-dns`) runs with `no-resolv` and no upstream forwarders.

Operators occasionally need real Internet connectivity behind the simulated WAN (for DUT firmware/cloud checks, NTP, DNS resolution, and client browsing tests) **without** compromising the outside network. Specifically, lab services (`kea-dhcp4`, `kea-dhcp6`, `radvd`, `dnsmasq-wan`, `dnsmasq-dns`, `tftp-wan`) and lab broadcast/multicast traffic must never leak onto the host's external uplink interface, nor should lab endpoints be able to reach host services or private external LAN subnets by default.

In addition, live host inspection revealed an existing host-isolation gap in physical mode: `br-test-wan` currently accepts IPv6 Router Advertisements (RAs) from `radvd` inside `ns-wan`, installing a lab IPv6 address and default route on the host itself. This design closes that gap unconditionally.

## 2. Goals, Non-Goals, and Anti-Goals

### Goals
- Provide opt-in IPv4 Internet access from the host's external uplink interface (e.g., auto-detected IPv4 default-route NIC or explicitly configured interface) into `ns-wan`, enabling `ns-wan`, the DUT, and LAN clients to reach public Internet hosts and resolve external DNS names.
- Enforce strict L2 and L3 isolation between the lab and the external network:
  - Never bridge, move, or mutate the host's external uplink interface.
  - Guarantee zero DHCPv4, DHCPv6, IPv6 RA/NDP, ARP, mDNS, or multicast leakage onto the external network.
  - Keep `dnsmasq-dns`, DHCP, RA, and TFTP daemons bound strictly to `eth0` / `wan.ipv4_ip` inside `ns-wan` (never listening on the transit link or host).
  - Block lab-to-host service access (`INPUT`) and, by default, block lab-to-private-LAN egress (RFC 1918, RFC 6598 CGNAT, link-local) on the external uplink, while allowing configured upstream DNS servers.
  - Prevent IPv6 RA leakage from `ns-wan` onto the host's `br-test-wan` interface in physical mode (always on, regardless of whether WAN Internet is enabled).
- Support both setup-time activation (`wan.internet_enable`, `netlab setup --wan-internet/--no-wan-internet`) and runtime toggling on an active topology (`netlab wan internet on|off|status`) without tearing down the topology.
- Support both `physical` and `virtual` topology modes, coexist cleanly with Docker/existing host `iptables` rules, unwind cleanly on `BaseException` rollback, and tear down idempotently in `netlab cleanup`.
- Keep WAN Internet **disabled by default** (`wan.internet_enable: false`) so existing offline deterministic tests (`TC-WR-01`, `TC-WR-02`, unit suites) behave identically.

### Non-Goals
- IPv6 Internet / NAT66 uplink (host external uplinks in lab environments are typically IPv4-only; IPv6 remains lab-local).
- Inbound port forwarding from the external network into lab namespaces or the DUT.
- Host policy routing (`ip rule` / alternate routing tables) for secondary non-default uplinks: `wan.internet_uplink_if` / `--uplink` is strictly for pinning/disambiguating an interface that already holds a host IPv4 default route (builder/architect call; avoids mutating host policy routing rules).
- Modifying `coex` mode (which has no `ns-wan`).
- Migrating `netlab` away from `iptables` to raw `nft` (aligns with existing `NetlinkCli.iptables` and runtime dependency list).

### Anti-Goals (Failure Conditions Even If Internet Works)
- Any lab DHCPv4/DHCPv6 offer, IPv6 RA, ARP, or multicast packet appearing on the host's external uplink interface.
- Any modification to the host uplink interface's IP address, NetworkManager state, bridge membership, or default route.
- Flushing or breaking unrelated host `iptables` rules (e.g., Docker chains) or resetting an already-enabled host `net.ipv4.ip_forward=1` to `0` on cleanup.
- Side effects under `--dry-run` (no file writes, no kernel mutations).

## 3. Constraints

- Must obey all `netlab/.ai/conventions.md` layering and safety rules:
  - All OS commands flow through `CommandRunner` / `NetlinkCli` (no raw `subprocess` bypass).
  - `WanConfig` remains `@dataclass(frozen=True)`; unknown config keys raise `ConfigError`.
  - Root required for mutating operations (`SafetyGuard.require_root()`), non-root allowed for `status`, `diagnose`, `--dry-run`, and `tests/unit/`.
  - Persistent state JSON uses atomic temp-file write + `fsync` + `0o644` + `preserve_sudo_owner()` + `schema_version: 1`.
  - Offline non-root unit tests with `FakeCommandRunner` / `DryRunRunner`.
- Host may run Docker (`FORWARD` default policy `DROP`), so host forwarding rules must explicitly accept the transit <-> uplink flow using dedicated jump rules inserted at the top of `INPUT`, `FORWARD`, and `nat/POSTROUTING`.

## 4. Approaches Considered

### Ruled Out: L2 Bridge or `macvlan` on External Uplink
Attaching the host uplink NIC to `br-test-wan` or creating a `macvlan` sub-interface on it for `ns-wan` exposes the external L2 broadcast domain to lab DHCP/RA/ARP/multicast traffic, risks triggering corporate switch port-security, and conflicts with `SafetyGuard`.

### Approach 1 (Selected): L3 Transit `veth` + Double NAT (`ns-wan` NAT + Host NAT)
Connect `ns-wan` to the host via a dedicated L3 point-to-point `veth` pair (`v-wan-inet` on host <-> `eth-inet` in `ns-wan`) using a small RFC 6598 CGNAT transit subnet (default `100.64.250.0/30`: `.1` host, `.2` `ns-wan`). `ns-wan` routes default traffic to `.1` and `MASQUERADE`s out `eth-inet`; the host forwards `v-wan-inet` <-> `<uplink_if>` via dedicated `NETLAB_WAN_*` `iptables` chains and `MASQUERADE`s `100.64.250.0/30` out `<uplink_if>`.
- **Trade-offs:** Adds one extra NAT hop (host sees `100.64.250.2` rather than `10.10.0.100`, though captures inside `ns-wan` still see full DUT WAN IPs).
- **Why selected:** The host routing table never learns `wan.ipv4_subnet` (`10.10.0.0/24`), eliminating any possibility of subnet collision with corporate networks using `10.x`. Cleanup and rollback are completely self-contained.

### Approach 2 (Rejected): L3 Transit `veth` + Single NAT on Host (Host Static Route)
Same transit `veth` and firewall chains, but omits NAT in `ns-wan` and adds a host static route for `wan.ipv4_subnet` via `100.64.250.2`.
- **Trade-offs:** One fewer NAT hop and direct host visibility of DUT WAN IPs, but injects `10.10.0.0/24` into the host's main routing table, creating subnet-collision risk with external networks.

## 5. Architecture and Component Design

### 5.1 Data Path Overview

```text
[LAN Clients] -> [DUT (NAT)] -> br-test-wan -> (eth0: 10.10.0.1/24) [ns-wan]
                                                                      | (NAT MASQUERADE)
                                                         (eth-inet: 100.64.250.2/30, IPv6 disabled)
                                                                      | L3 point-to-point veth
                                                       (v-wan-inet: 100.64.250.1/30, IPv6 disabled)
                                                                 [Host Root Netns]
                                                                      | NETLAB_WAN_IN / NETLAB_WAN_FWD / NETLAB_WAN_NAT
                                                               (<uplink_if> untouched) ---> Internet
```

### 5.2 Configuration Schema (`WanConfig` & `configs/profiles/base.yaml`)

Add five fields to `WanConfig` in `src/netlab/config/models.py` (with matching defaults in `configs/profiles/base.yaml`):

| Field | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `internet_enable` | `bool` | `False` | Enable IPv4 Internet uplink for `ns-wan` during `setup` and DNS forwarding. |
| `internet_uplink_if` | `str` | `""` | Explicit host uplink interface name; empty string auto-detects host IPv4 default-route interface. |
| `internet_transit_cidr` | `str` | `"100.64.250.0/30"` | IPv4 transit subnet for `v-wan-inet` (`.1`) <-> `eth-inet` (`.2`). |
| `internet_upstream_dns` | `tuple[str, ...]` | `("8.8.8.8", "1.1.1.1")` | Upstream IPv4 DNS servers used by `dnsmasq-dns` when WAN Internet is enabled. |
| `internet_block_private` | `bool` | `True` | Block lab egress to RFC 1918 / RFC 6598 / link-local ranges on `<uplink_if>` (configured `internet_upstream_dns` IPs remain allowed on TCP/UDP 53). |

Validation in `src/netlab/config/loader.py`:
- `wan.internet_transit_cidr`: parse with `ipaddress.IPv4Network(val, strict=False)` (after checking valid IPv4 CIDR); require `prefixlen <= 30` so at least two usable host addresses exist (`hosts[0]` = host IP, `hosts[1]` = `ns-wan` IP). Raise `ConfigError` otherwise.
- `wan.internet_upstream_dns`: every entry must be a valid non-empty IPv4 address (`_validate_ipv4`).

### 5.3 Dedicated Manager: `WanInternetManager` (`src/netlab/infra/wan_internet.py`)

Create `WanInternetManager` (exported from `netlab.infra`) accepting `(config, runner, netlink, *, check_root=True)`.

**Constants & Identifiers:**
- Host transit veth: `"v-wan-inet"` (also added to `TopologyManager._all_known_veths()`).
- Namespace transit interface: `"eth-inet"`.
- Host `iptables` chains: `NETLAB_WAN_IN` (`filter`), `NETLAB_WAN_FWD` (`filter`), `NETLAB_WAN_NAT` (`nat`).
- `ns-wan` `iptables` chains: `NETLAB_WAN_NS_FWD` (`filter`), `NETLAB_WAN_NS_OUT` (`filter`), `NETLAB_WAN_NS_NAT` (`nat`).
- Runtime state file: `config.paths.state_dir / "wan-internet.json"` (`schema_version: 1`, atomic write, `0o644`, `preserve_sudo_owner`). Stores `active`, `uplink_if`, `transit_cidr`, `host_ip`, `ns_ip`, `block_private`, `previous_ip_forward`, `updated_at`.

**`enable(uplink_if: str | None = None) -> WanInternetState`:**
1. Enforce `SafetyGuard.require_root("netlab wan internet on")` (unless `DryRunRunner` or `check_root=False`).
2. Verify `ns-wan` exists (unless `DryRunRunner`); if not, raise `NetlabError("WAN namespace 'ns-wan' does not exist. Run 'netlab setup' first.")`.
3. Resolve `uplink_if`: explicit argument -> `cfg.wan.internet_uplink_if` -> `SafetyGuard.get_default_route_interface()`.
   - Validate non-empty, exists on host, and has a host IPv4 default route (via `netlink.default_routes(family="4")`, unless `DryRunRunner`) so operators receive a clear error instead of silent packet drops if a non-default interface is passed (architect call).
   - Refuse (`SafetyError` / `ConfigError`) if `uplink_if` matches any lab bridge (`wan_bridge`, `lan_bridge`, `lan2_bridge`), `"v-wan-inet"`, or configured physical lab interfaces (`wan_if`, `lan_if`, `lan2_if`, `stb_if`).
4. Read current host `net.ipv4.ip_forward` value (`0` or `1`) before modifying; if a previous `wan-internet.json` already recorded `previous_ip_forward`, preserve that original baseline so repeated `enable()` calls are idempotent.
5. Clean any stale `NETLAB_WAN_*` chains and `v-wan-inet` / `eth-inet` links first (making `enable()` fully idempotent).
6. Create transit `veth` pair (`v-wan-inet` <-> `eth-inet` in `ns-wan`):
   - Disable IPv6 on both ends (`net.ipv6.conf.v-wan-inet.disable_ipv6=1` on host, `net.ipv6.conf.eth-inet.disable_ipv6=1` in `ns-wan`) so zero IPv6 link-local/RA/DHCPv6 frames cross the transit link.
   - Assign `<host_ip>/<prefixlen>` to `v-wan-inet` and bring UP; assign `<ns_ip>/<prefixlen>` to `eth-inet` in `ns-wan` and bring UP.
7. Configure routing and NAT/isolation inside `ns-wan`:
   - `sysctl net.ipv4.ip_forward=1` in `ns-wan`.
   - `ip -n ns-wan route replace default via <host_ip> dev eth-inet`.
   - Create `NETLAB_WAN_NS_NAT` (`-o eth-inet -j MASQUERADE`), `NETLAB_WAN_NS_FWD` (drop `224.0.0.0/4`, drop UDP `67:68`, accept `eth0 -> eth-inet`, accept `eth-inet -> eth0 ESTABLISHED,RELATED`, final `DROP`), and `NETLAB_WAN_NS_OUT` (drop `-o eth-inet -d 224.0.0.0/4`, drop `-o eth-inet -p udp --sport 67:68`, drop `-o eth-inet -p udp --dport 67:68`, `RETURN`). Jump from `POSTROUTING`, `FORWARD`, and `OUTPUT` at rule position 1.
8. Configure host forwarding, NAT, and isolation:
   - `sysctl net.ipv4.ip_forward=1` on host.
   - `NETLAB_WAN_IN` (jumped via `INPUT 1 -i v-wan-inet -j NETLAB_WAN_IN`):
     - `-m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT`
     - `-p icmp --icmp-type echo-request -j ACCEPT` (allows transit gateway ping diagnostics)
     - `-j DROP` (blocks all lab access to host services: SSH, SMB, host DNS, DHCP, etc.)
   - `NETLAB_WAN_FWD` (jumped via `FORWARD 1 -i v-wan-inet -j NETLAB_WAN_FWD` and `FORWARD 1 -o v-wan-inet -j NETLAB_WAN_FWD`):
     - `-i <uplink_if> -o v-wan-inet -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT`
     - `-i v-wan-inet -d 224.0.0.0/4 -j DROP`
     - `-i v-wan-inet -p udp --dport 67:68 -j DROP`
     - `-i v-wan-inet -p udp --sport 67:68 -j DROP`
     - For each `dns_ip` in `cfg.wan.internet_upstream_dns`:
       - `-i v-wan-inet -o <uplink_if> -d <dns_ip>/32 -p udp --dport 53 -j ACCEPT`
       - `-i v-wan-inet -o <uplink_if> -d <dns_ip>/32 -p tcp --dport 53 -j ACCEPT`
     - If `cfg.wan.internet_block_private`:
       - For each cidr in `("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "169.254.0.0/16")`:
         - `-i v-wan-inet -o <uplink_if> -d <cidr> -j DROP`
     - `-i v-wan-inet -o <uplink_if> -s <transit_cidr> -j ACCEPT`
     - `-j DROP` (prevents forwarding from `v-wan-inet` to `br-test-lan`, `docker0`, or any non-uplink interface)
   - `NETLAB_WAN_NAT` (`nat` table, jumped via `POSTROUTING 1 -s <transit_cidr> -o <uplink_if> -j NETLAB_WAN_NAT`):
     - `-s <transit_cidr> -o <uplink_if> -j MASQUERADE`
9. Manage `/etc/netns/<wan_ns>/resolv.conf` (architect call, skipped in `DryRunRunner`): write `nameserver <dns_ip>` entries from `cfg.wan.internet_upstream_dns` (with a `# Managed by netlab wan-internet` header) so commands executed directly inside `ns-wan` (e.g., `ip netns exec ns-wan curl ...`) resolve public DNS names even when the host uses a loopback stub resolver (`127.0.0.53`). Do not write `/etc/netns/<ns>/resolv.conf` for LAN namespaces here (LAN clients obtain DNS via DHCP -> DUT -> `dnsmasq-dns` in physical mode, or use explicit DNS in static/virtual mode).
10. Persist `state/wan-internet.json` atomically (unless `DryRunRunner`).
11. On any failure mid-`enable()`, unwind partial host rules, `/etc/netns/<wan_ns>/resolv.conf` (if created by `netlab`), and links before re-raising.

**`disable() -> None`:**
1. Enforce root (unless `DryRunRunner` or `check_root=False`).
2. Load `state/wan-internet.json` if present (to recover exact `uplink_if`, `transit_cidr`, and `previous_ip_forward`).
3. Remove jump rules referencing `NETLAB_WAN_IN`, `NETLAB_WAN_FWD`, `NETLAB_WAN_NAT` from host `INPUT`/`FORWARD`/`nat POSTROUTING` (discovering and deleting matching jump rules even if state file is missing or uplink changed), then flush (`-F`) and delete (`-X`) those three chains.
4. If `ns-wan` exists: remove `NETLAB_WAN_NS_*` jumps/chains and delete `eth-inet` inside `ns-wan`.
5. Delete `v-wan-inet` on host (`check=False`).
6. Remove `/etc/netns/<wan_ns>/resolv.conf` if it exists and carries the `# Managed by netlab wan-internet` header (unless `DryRunRunner`).
7. If `previous_ip_forward == 0` was recorded in `wan-internet.json`, restore host `net.ipv4.ip_forward=0`. Never set `ip_forward=0` if it was already `1` or unknown.
8. Remove `state/wan-internet.json` (unless `DryRunRunner`).

**`status() -> dict[str, Any]` (non-root safe):**
- Inspects `state/wan-internet.json` and checks whether `v-wan-inet` exists on the host (via `netlink.link_exists("v-wan-inet")`) and whether `eth-inet` exists in `ns-wan` when `ns-wan` exists. Returns structured dict `{active, uplink_if, transit_cidr, host_ip, ns_ip, block_private, upstream_dns}`.

### 5.4 Host `br-test-wan` IPv6 RA Isolation (`src/netlab/infra/topology.py`)

In `_setup_physical()`, immediately after creating `t.wan_bridge` and `v-wan-h`:
- Set `net.ipv6.conf.<wan_bridge>.disable_ipv6=1` on the host.
- Set `net.ipv6.conf.v-wan-h.disable_ipv6=1` on the host.

This disables the host's L3 IPv6 stack on the WAN bridge (blocking RA acceptance and rogue host IPv6 default routes) while leaving L2 bridging of IPv6 Ethernet frames between `v-wan-h` and `wan_if` completely intact.

### 5.5 DNS Forwarding (`src/netlab/infra/wan.py`)

Update `WanServiceManager.start(backend: str | None = None, *, internet_enable: bool | None = None)` and add a focused helper `restart_local_dns(*, internet_enable: bool)` (for live runtime toggling):
- Resolve `use_internet = self._cfg.wan.internet_enable if internet_enable is None else internet_enable`.
- In `_start_local_dns(iface, *, is_v4, is_v6, internet_enable=False)`:
  - Keep `port=53`, `no-dhcp-interface=<iface>`, `no-resolv`, `no-hosts`, `bind-interfaces`, and `listen-address=<w.ipv4_dns>` (+ `<w.ipv6_dns>` if v6) — `dnsmasq-dns` NEVER binds to `eth-inet` or the host.
  - Keep `local=/<w.dns_domain>/`, `local=/invalid/`, and all authoritative `host-record=` entries (including `aftr_name`).
  - When `internet_enable` is `False`: keep `local=/example.com/` and emit no `server=` lines (100% backwards-compatible).
  - When `internet_enable` is `True`: omit `local=/example.com/` (so `example.com` can resolve upstream while `host-record=aftr.example.com,...` still resolves locally) and append `server=<dns_ip>` for each entry in `w.internet_upstream_dns`.

### 5.6 `TopologyManager`, CLI, StateObserver, and PreflightDoctor Integration

- **`TopologyManager`** (`src/netlab/infra/topology.py`):
  - Accept optional `wan_internet_manager: _WanInternetManagerProto | None = None` via structural protocol (matching `_WanManagerProto` / `_DhcpManagerProto`).
  - `setup(..., wan_internet: bool | None = None)`:
    - `use_wan_internet = self._cfg.wan.internet_enable if wan_internet is None else wan_internet`.
    - In `_setup_physical()`: if `use_wan_internet` and `wan_internet_manager` is provided, push `wan_internet_manager.disable` to `rollback` and call `wan_internet_manager.enable()`; pass `internet_enable=use_wan_internet` to `wan_manager.start(...)`.
    - In `_setup_virtual()`: if `use_wan_internet` and `wan_internet_manager` is provided, push `wan_internet_manager.disable` to `rollback` and call `wan_internet_manager.enable()` (which sets `ns-wan` default route via `eth-inet`, while keeping `<lan_subnet> via <dut_wan_ip> dev eth0`).
  - `cleanup()`: always call `wan_internet_manager.disable()` (if provided) before deleting links/namespaces so all host `NETLAB_WAN_*` iptables chains and `v-wan-inet` are removed cleanly even if `wan.internet_enable` is currently `False`.
- **CLI** (`src/netlab/cli/main.py`):
  - `netlab setup`: add mutually exclusive `--wan-internet` / `--no-wan-internet` (default `None`).
  - `netlab wan`: extend `action` choices to `("start", "stop", "status", "internet")` and add optional positional `internet_action` (`nargs="?"`, choices `("on", "off", "status")`, validated when `action == "internet"`, defaulting to `"status"`). Also add optional `--uplink <iface>` on `netlab wan` for overriding `wan.internet_uplink_if` during `netlab wan internet on`.
    - `netlab wan start`: inspect live `wan_internet_mgr.status()["active"]` when `wan-internet.json` exists so reloading WAN services preserves runtime `wan internet on|off` state instead of silently reverting to `cfg.wan.internet_enable` (architect call; keeps `WanServiceManager.start()` decoupled for unit tests).
    - `netlab wan internet on [--uplink IFACE] [--json]`: calls `wan_internet_mgr.enable(uplink_if=...)`; if `dnsmasq-dns` is currently running, calls `wan_mgr.restart_local_dns(internet_enable=True)`.
    - `netlab wan internet off [--json]`: calls `wan_internet_mgr.disable()`; if `dnsmasq-dns` is currently running, calls `wan_mgr.restart_local_dns(internet_enable=False)`.
    - `netlab wan internet status [--json]`: non-root safe, prints status.
- **`StateObserver`** (`src/netlab/infra/state.py`):
  - Add `"wan_internet"` key to `collect()` snapshot (keeps `"schema_version": 1`) and display a concise `WAN Internet: ACTIVE (uplink=..., transit=...)` or `INACTIVE` section in `format_text()`.
- **`PreflightDoctor`** (`src/netlab/infra/diagnose.py`):
  - When `cfg.wan.internet_enable` is `True`, add a `wan:internet_uplink` check confirming the resolved uplink interface exists, carries a host IPv4 default route, and does not collide with lab interfaces.

## 6. Decisions Left to the Builder

- Exact helper structure for idempotent `iptables` jump-rule discovery/deletion (e.g., querying `iptables -S <chain>` vs bounded `-C`/`-D` loop) in `NetlinkCli` or `WanInternetManager`.
- Exact error message wording and CLI text formatting details (must preserve existing `--json` schemas and exit codes).
- Unit test fixtures and assertions covering config validation, `WanInternetManager` enable/disable/idempotency/rollback/dry-run, `dnsmasq-dns` forwarding vs offline configs, `br-test-wan` IPv6 disable, CLI flags, and `StateObserver`.
- Updating `netlab/docs/` (`cli-reference.md`, `configuration.md`, `architecture.md`) and `netlab/.ai/domains/infra.md` after implementation and live verification.
