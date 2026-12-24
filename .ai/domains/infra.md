# Module: infra

**Source paths:** `src/netlab/infra src/netlab/cli`
**Last updated:** 2026-12-24
**Overall Status:** `[VERIFIED]`

## 1. Core Execution Flows (Call Graph)
- `[VERIFIED]` **CLI Entry & Dispatch** (`pytest tests/unit/test_cli_state_diagnose.py -v` -> 8 passed, `test_cwmp_cli_and_plugin.py` -> 4 passed at `56ee6e3`):
  - `main()` (`src/netlab/cli/main.py:351`) parses flags via `_build_parser()` (`src/netlab/cli/main.py:35`), wraps optional `--log-file` teeing, and calls `_dispatch()` (`src/netlab/cli/main.py:360`).
  - `_dispatch()` loads `LabConfig`, silences `DryRunRunner` stdout logging when `--dry-run --json` is used on `dut`, `wan`, or `cwmp`, instantiates `NetlinkCli`, `ProcessSupervisor`, `WanServiceManager`, `WanInternetManager`, `LanDhcpManager`, `CwmpServiceManager`, and `TopologyManager`, and dispatches `setup` (including `--wan-internet`/`--no-wan-internet`, `--cwmp`/`--no-cwmp`, `--cwmp-mode`), `cleanup`, `wan` (`start|stop|status|internet [on|off|status]`), `dhcp`, `status`, `diagnose`, `dut`, and `cwmp` (`up|down|status|link-wan|unlink-wan|debug|logs|latency`).
  - `wan start` preserves live WAN Internet state (`state/wan-internet.json` or active topology status); `wan internet on|off` live-restarts `dnsmasq-dns` when running and emits `[WARN]` / `"warnings"` if restart fails.
  - Lazy `__getattr__()` (`src/netlab/cli/__init__.py:10`) prevents `runpy` warnings when running `python3 -m netlab.cli.main`.
- `[VERIFIED]` **Topology Setup, Safety & LIFO Rollback** (`pytest tests/unit/test_topology_and_safety.py -v` -> 16 passed, full `pytest tests/unit -v` -> 159 passed):
  - `TopologyManager.setup()` (`src/netlab/infra/topology.py:222`) validates `mode` and `cwmp_mode` (`auto|netns|host`), enforces root via `SafetyGuard.require_root()` (`src/netlab/infra/safety.py:31`) -> creates `_RollbackStack` (`src/netlab/infra/topology.py:138`) -> dispatches to `_setup_virtual()` (`src/netlab/infra/topology.py:310`), `_setup_physical()` (`src/netlab/infra/topology.py:499`), or `_setup_coex()` (`src/netlab/infra/topology.py:664`, rejecting explicit `wan_internet=True` and `cwmp=True`) -> catches `BaseException` (including `KeyboardInterrupt`) to unwind rollback in LIFO order -> persists `state/topology.json` atomically via `save_topology_state()` (`src/netlab/infra/topology.py:85`).
  - `_setup_physical()` pre-validates `WanInternetManager.resolve_uplink_interface()` alongside `SafetyGuard.assert_safe_test_interface()` before mutating physical NICs, sets `disable_ipv6=1` on `br-test-wan` and `v-wan-h` and `accept_ra=0` on `br-test-lan` (and on `br-test-lan`/`br-test-lan2` in `_setup_coex()`) before attaching physical NICs to prevent host IPv6 RA/default-route leakage, and calls `_start_cwmp_if_enabled()` (`src/netlab/infra/topology.py:289`), which pushes `cwmp_manager.down(backend=...)` onto `rollback`, calls `cwmp_manager.up(...)`, and appends returned warnings to `last_warnings`.
  - `TopologyManager.cleanup()` (`src/netlab/infra/topology.py:775`) releases DHCP, stops WAN services, calls `cwmp_manager.teardown_if_active()`, disables WAN Internet (`WanInternetManager.disable()`), stops PIDs, removes veths (including `v-wan-inet`)/namespaces/bridges/VLANs, restores or downs NICs (skipping default-route interfaces when `--down`), deletes `state/topology.json`, and delegates selective deletion to `purge_data()` (`src/netlab/infra/topology.py:738`).
- `[VERIFIED]` **WAN Services, Option 43, TFTP & LAN DHCP** (`pytest tests/unit/test_wan_and_dhcp.py -v` -> 14 passed, `test_tftp_server.py` -> 14 passed at `56ee6e3`):
  - `WanServiceManager.start()` (`src/netlab/infra/wan.py:444`) accepts optional `internet_enable`, renders templates via `render_template()` (`src/netlab/infra/wan.py:100`) with RA flags from `_resolve_ra_flags()` (`src/netlab/infra/wan.py:91`) and optional DHCPv4 Option 43 ACS URL encoded by `encode_dhcp_option43_acs_url()` (`src/netlab/infra/wan.py:32`, TLV `0x01 <len> <ascii>`) -> starts `_start_kea_v4()`, `_start_radvd()`, `_start_kea_v6()` (with `dnsmasq-wan` fallback under `auto`) -> starts local WAN DNS via `_start_local_dns()` (`src/netlab/infra/wan.py:283`, adding `server=<dns>` forwarders and omitting `local=/example.com/` only when `internet_enable=True`) and optional TFTP (`_start_local_tftp()` at `src/netlab/infra/wan.py:381`). `restart_local_dns()` (`src/netlab/infra/wan.py:434`) updates `dnsmasq-dns` live on `wan internet on|off`.
  - `LanDhcpManager.start()` (`src/netlab/infra/dhcp_client.py:129`) writes IPv4-safe `state/udhcpc_hook.sh` via `_ensure_udhcpc_hook()` (`src/netlab/infra/dhcp_client.py:107`) and runs `udhcpc` (falling back to `dhclient -4 -nw`) + optional `dhclient -6 -nw`.
- `[VERIFIED]` **WAN Internet Uplink & Host Isolation** (`pytest tests/unit/test_wan_internet.py -v` -> 8 passed at `56ee6e3`):
  - `WanInternetManager` (`src/netlab/infra/wan_internet.py:128`) resolves a host IPv4 default-route uplink via `resolve_uplink_interface()` (`src/netlab/infra/wan_internet.py:192`), derives O(1) endpoints via `_derive_transit_endpoints()` (`src/netlab/infra/wan_internet.py:117`), wires `v-wan-inet` <-> `eth-inet` with IPv6 disabled on both ends, installs double NAT (`NETLAB_WAN_NS_*` in `ns-wan` + Docker-safe position-1 host chains `NETLAB_WAN_IN`/`NETLAB_WAN_FWD`/`NETLAB_WAN_NAT`), manages `/etc/netns/<wan_ns>/resolv.conf` with `# Managed by netlab wan-internet` header, persists atomic `state/wan-internet.json`, preserves original `previous_ip_forward` across idempotent re-enables, unwinds cleanly on failure (`_unwind_partial()`), discovers and deletes orphan chains via `iptables -S` on `disable()`, and supports accurate non-root `status()`.
- `[VERIFIED]` **Runtime State & Preflight Diagnostics** (`pytest tests/unit/test_cli_state_diagnose.py -v` -> 8 passed at `56ee6e3`):
  - `StateObserver.collect()` (`src/netlab/infra/state.py:50`) + `format_text()` (`src/netlab/infra/state.py:157`) report `schema_version: 1` state including `"wan_internet"` and `"cwmp"` (`backend`, `server_ip`, `mock_daemons`, `genieacs_interconnect`, `active`). `_extract_ipv4()` (`src/netlab/infra/state.py:33`) skips `lo` and `WAN_INTERNET_NS_IFACE`.
  - `PreflightDoctor.run()` (`src/netlab/infra/diagnose.py:27`) checks core binaries, optional daemons (including `openssl` and `docker`), root status, NIC default-route safety, and `"wan:internet_uplink"` when `wan.internet_enable=True`.
- `[STATIC]` **Untested Live Hardware Paths:** Live `coex` hardware attachment, live `dhclient` fallback on hardware DUT, and live `netlab cwmp` GenieACS interconnect remain verified via unit mocks only.

## 2. Data Structures & Memory Ownership
- `class TopologyState` (`src/netlab/infra/topology.py:75`): Frozen state snapshot serialized to `state/topology.json` (`schema_version=1`, `0o644`, `preserve_sudo_owner`). Loaded via `load_topology_state()` (`src/netlab/infra/topology.py:109`).
- `class WanInternetState` (`src/netlab/infra/wan_internet.py:47`): Frozen runtime snapshot serialized to `state/wan-internet.json` (`schema_version=1`, `0o644`, `preserve_sudo_owner`) recording `uplink_if`, `transit_cidr`, `host_ip`, `ns_ip`, `block_private`, `upstream_dns`, and `previous_ip_forward`. Loaded via `load_wan_internet_state()` (`src/netlab/infra/wan_internet.py:82`).
- `class _RollbackStack` (`src/netlab/infra/topology.py:138`): Ephemeral per-`setup()` LIFO stack (`push()` / `unwind()`), swallows rollback sub-errors so full unwinding completes.
- `class WanServiceStatus` (`src/netlab/infra/wan.py:44`): Immutable daemon PIDs, lease rows, and degradation warnings (propagated into `TopologyManager.last_warnings`).
- `class LanDhcpTarget` (`src/netlab/infra/dhcp_client.py:49`): Target namespace metadata (`hostname`, `vendor_id`, `static_ip`).
- `class NetlinkCli` (`src/netlab/infra/netlink_cli.py:11`): Stateless wrapper over `CommandRunner` parsing `ip -j` JSON via `_run_json()` (`src/netlab/infra/netlink_cli.py:17`).

## 3. Branching Points & Function Pointer Callbacks
- `class _WanManagerProto(Protocol)` (`src/netlab/infra/topology.py:26`), `class _WanInternetManagerProto(Protocol)` (`src/netlab/infra/topology.py:34`), `class _DhcpManagerProto(Protocol)` (`src/netlab/infra/topology.py:42`), and `class _CwmpManagerProto(Protocol)` (`src/netlab/infra/topology.py:53`): Optional injected collaborators in `TopologyManager.__init__()` (`src/netlab/infra/topology.py:157`).
- `SafetyGuard.__init__()` (`src/netlab/infra/safety.py:17`) & `WanInternetManager.__init__()` (`src/netlab/infra/wan_internet.py:131`): Injectable `euid_fn` (and `resolv_dir` on `WanInternetManager`) for offline non-root unit testing.
- `LanDhcpManager.__init__()` (`src/netlab/infra/dhcp_client.py:60`): Injectable `which_fn` and `kill_fn` for offline signal testing.

## 4. Symbol Coordinates
### Public API:
- `main()` (`src/netlab/cli/main.py:351`)
- `setup()` (`src/netlab/infra/topology.py:222`)
- `cleanup()` (`src/netlab/infra/topology.py:775`)
- `purge_data()` (`src/netlab/infra/topology.py:738`)
- `save_topology_state()` (`src/netlab/infra/topology.py:85`)
- `load_topology_state()` (`src/netlab/infra/topology.py:109`)
- `save_wan_internet_state()` (`src/netlab/infra/wan_internet.py:60`)
- `load_wan_internet_state()` (`src/netlab/infra/wan_internet.py:82`)
- `WanInternetManager.resolve_uplink_interface()` (`src/netlab/infra/wan_internet.py:192`)
- `WanInternetManager.enable()` (`src/netlab/infra/wan_internet.py:374`)
- `WanInternetManager.disable()` (`src/netlab/infra/wan_internet.py:619`)
- `WanInternetManager.status()` (`src/netlab/infra/wan_internet.py:641`)
- `assert_safe_test_interface()` (`src/netlab/infra/safety.py:64`)
- `get_default_route_interfaces()` (`src/netlab/infra/safety.py:35`)
- `require_root()` (`src/netlab/infra/safety.py:31`)
- `encode_dhcp_option43_acs_url()` (`src/netlab/infra/wan.py:32`)
- `render_template()` (`src/netlab/infra/wan.py:100`)
- `restart_local_dns()` (`src/netlab/infra/wan.py:434`)
- `start()` (`src/netlab/infra/wan.py:444`)
- `stop()` (`src/netlab/infra/wan.py:516`)
- `status()` (`src/netlab/infra/wan.py:531`)
- `resolve_targets()` (`src/netlab/infra/dhcp_client.py:80`)
- `start()` (`src/netlab/infra/dhcp_client.py:129`)
- `renew()` (`src/netlab/infra/dhcp_client.py:225`)
- `release()` (`src/netlab/infra/dhcp_client.py:248`)
- `collect()` (`src/netlab/infra/state.py:50`)
- `format_text()` (`src/netlab/infra/state.py:157`)
- `run()` (`src/netlab/infra/diagnose.py:27`)
- `create_bridge()` (`src/netlab/infra/netlink_cli.py:77`)
- `create_veth()` (`src/netlab/infra/netlink_cli.py:92`)
- `apply_tbf()` (`src/netlab/infra/netlink_cli.py:187`)

### Internal / Static:
- `_build_parser()` (`src/netlab/cli/main.py:35`) [internal]
- `_dispatch()` (`src/netlab/cli/main.py:360`) [internal]
- `_start_cwmp_if_enabled()` (`src/netlab/infra/topology.py:289`) [internal]
- `_setup_virtual()` (`src/netlab/infra/topology.py:310`) [internal]
- `_setup_physical()` (`src/netlab/infra/topology.py:499`) [internal]
- `_setup_coex()` (`src/netlab/infra/topology.py:664`) [internal]
- `_derive_transit_endpoints()` (`src/netlab/infra/wan_internet.py:117`) [internal]
- `_cleanup_chains()` (`src/netlab/infra/wan_internet.py:244`) [internal]
- `_unwind_partial()` (`src/netlab/infra/wan_internet.py:346`) [internal]
- `_attach_physical_to_bridge()` (`src/netlab/infra/topology.py:447`) [internal]
- `_attach_lan_client_to_bridge()` (`src/netlab/infra/topology.py:455`) [internal]
- `_resolve_ra_flags()` (`src/netlab/infra/wan.py:91`) [internal]
- `_is_daemon_alive()` (`src/netlab/infra/wan.py:165`) [internal]
- `_prepare_kea_runtime()` (`src/netlab/infra/wan.py:175`) [internal]
- `_start_kea_v4()` (`src/netlab/infra/wan.py:188`) [internal]
- `_start_kea_v6()` (`src/netlab/infra/wan.py:205`) [internal]
- `_start_radvd()` (`src/netlab/infra/wan.py:222`) [internal]
- `_start_dnsmasq_dhcp()` (`src/netlab/infra/wan.py:238`) [internal]
- `_start_local_dns()` (`src/netlab/infra/wan.py:283`) [internal]
- `_start_local_tftp()` (`src/netlab/infra/wan.py:381`) [internal]
- `_ensure_udhcpc_hook()` (`src/netlab/infra/dhcp_client.py:107`) [internal]
- `_run_json()` (`src/netlab/infra/netlink_cli.py:17`) [internal]
